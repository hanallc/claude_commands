"""Exercise durable cloud gates with private files and a fake AWS transport."""
from __future__ import annotations

from scripts.production import list_records
from scripts.lib.process_supervisor import ManagedProcess, launch as launch_process

from collections.abc import Callable, Generator, Iterable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager, nullcontext, redirect_stderr, redirect_stdout, suppress
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from functools import cached_property, partial
from hashlib import sha256
from io import BytesIO, StringIO, TextIOWrapper
from http.client import HTTPConnection, IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from scripts.aws_target.s3_presign import Reader
import base64
import errno
import faulthandler
import fcntl
import gzip
import inspect
import json
import os
import re
import selectors
import shlex
import signal
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
import threading
import time
import tracemalloc
from types import SimpleNamespace
from typing import BinaryIO, Literal, TextIO, cast, final, override
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from weakref import ReferenceType, ref

from scripts.aws_target import aws_trial, cloud_gate, cloud_gate_run, gate_availability, gate_box, gate_dispatch, gate_source, ledger, run_cost, s3_presign
from scripts.aws_target.aws_target import USAGE_ONLY, AwsCli, AwsUnavailable, fetch_account_charges
from scripts.aws_target.cloud_gate_test_support import (FakeGateAws, FixtureArtifacts, fixture_deployment, fixture_pack,
                                                        fixture_request, fixture_result)
from scripts.aws_target.config import AwsOn, CloudGateDisabled, SpotPolicy, gate_spot_policy, read_settings
from scripts.aws_target import gate_wait, launch_watch, machines, style_tools
from scripts.aws_target.test_gate_box import unpack_boot_script
from scripts.aws_target.test_machines import machine_entries
from scripts.aws_target.controller_lock import account_stack_lock, control_lock
from scripts.aws_target.daily_limit import COUNTED_IN_DAILY_LIMIT, OUTSIDE_DAILY_LIMIT, OutsideDailyLimit
from scripts.aws_target.gate_pin import BOX_TYPE_PIN, REGION_PIN, GatePin, gate_pin
from scripts.aws_target.ledger_test_support import (
    CostFixture, account_fixture_path, account_reply, charge_readings, install_aws_fixture_settings, install_cost_settings, instant,
    numeric_settings, override_fixture_settings, text_setting,
)
from scripts.build_queue import admission_client, admission_wire, admission_protocol as wire, cloud_progress, execution_identity, placement, progress_profile, queue_place
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, GateJobNotRecorded, ItemRecord, StepJob
from scripts.build_queue.admission_wire import CloudGroup, Owner, ReservedCloudSlot
from scripts.build_queue.admission_test_support import AdmissionFixture, caller_admission
from scripts.build_queue.placement_test_support import PlacementFixture, assignment_for, aws_gate_request, read_aws_gate_evidence
from scripts.buildlog import aws_costs, aws_report, index, store, treekey
from scripts.build_targets import target_config
from scripts.production import affected_modules
from scripts.production import change_review, gate, nightly_run, the_list
from scripts.production.gate_modules import GateRefused
from scripts.production.gate_routes import GatePlacementIncomplete, GateTookNoRun
from scripts.direct.wait_for_test_state import wait_until
from scripts.copies import copies
from scripts.lib import atomic_file, cancellation, conf, file_lock, limit_stops, process_stop, waits
from scripts.lib.build_steps import (
    CLAIM_FAILURE_SUFFIX, GATE_MACHINE_FAILURE_STATUS, GATE_PRELAUNCH_REFUSED_STATUS, GATE_UNSETTLED_LAUNCH_STATUS,
    gate_job_for_command,
)
from scripts.lib.checkout_test_support import copy_runtime, write_stdlib_tool
from scripts.lib.file_lock import LockAvailability, LockResult, exclusive, probe_existing_exclusive, wait_limit
from scripts.lib.git_test_support import commit_repository
from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib.fork_test_support import forked_main
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.process_group import send_process_group
from scripts.lib.process_start import Gone, Started, Unreadable, process_start
from scripts.build_hold.build_hold_test_support import IsolatedBuildHoldTest, invoke_hold, write_holder
from scripts.build_hold.owning_session import NoOwningSession, OwningSession, owning_session
from scripts.build_queue import admission_records, queue_evidence, remote_use
from scripts.mac_test.claim_state import WHOLE_MAC
from scripts.message.unit_labels import OwnerRole, UnitLabels
from scripts.test_times import gate_record


read_controller_unit = process_stop.read_user_unit


def service_environment(command: Sequence[str]) -> dict[str, str]:
    """Read the environment assignments from a service command."""
    return dict(argument.removeprefix('--setenv=').split('=', 1)
                for argument in command if argument.startswith('--setenv='))



TRIAL_GROUP_LEADER = """import subprocess, sys

with subprocess.Popen(sys.argv[1:], stdout=subprocess.PIPE) as coordinator:
    while chunk := coordinator.stdout.read1(65536):
        sys.stdout.buffer.write(chunk)
        sys.stdout.buffer.flush()
    status = coordinator.wait()
sys.exit(status if status >= 0 else 128 - status)
"""
WATCHDOG_RESULT_TIMEOUT_SECS = TEST_HANG_GUARD_SECS / 2


def stop_trial_group(process: ManagedProcess[bytes]) -> None:
    if process.poll() is None:
        with suppress(ProcessLookupError):
            send_process_group(process.pid, signal.SIGKILL)


@dataclass(frozen=True)
class TrialDiagnostics:
    stderr: BinaryIO
    worker_stacks: tuple[Path, ...]

    def read(self) -> str:
        output: list[bytes] = []
        with suppress(OSError, ValueError):
            output.append(os.pread(self.stderr.fileno(), 64 * 1024, 0))
        for path in self.worker_stacks:
            with suppress(OSError), path.open('rb') as worker:
                output.append(worker.read(64 * 1024))
        return b''.join(output).decode(errors='replace')


class CloudGateFixtureWatchdog:
    """Report a blocked test and stop the child processes before it exits."""

    def __init__(self, name: str, limit_seconds: float) -> None:
        self.name: str = name
        self.limit_seconds: float = limit_seconds
        self.deadline: float = float('inf')
        self.trials: dict[ManagedProcess[bytes], TrialDiagnostics] = {}
        self.trials_lock: threading.Lock = threading.Lock()

    @contextmanager
    def watch(self, *, report_fd: int = 2) -> Generator[None]:
        self.deadline = time.monotonic() + self.limit_seconds
        watchdog = threading.Timer(self.limit_seconds, self.expire, (report_fd,))
        watchdog.daemon = True
        watchdog.start()
        try:
            yield
        finally:
            watchdog.cancel()
            watchdog.join()

    def expire(self, report_fd: int) -> None:
        with self.trials_lock:
            for process in self.trials:
                stop_trial_group(process)
            for process in self.trials:
                with suppress(subprocess.TimeoutExpired):
                    _ = process.wait(timeout=WATCHDOG_RESULT_TIMEOUT_SECS)
            reports = [diagnostics.read() for diagnostics in self.trials.values()]
        _ = os.write(report_fd, f'{self.name}: cloud gate fixture watchdog expired\n'.encode())
        for report in reports:
            _ = os.write(report_fd, report.encode())
        faulthandler.dump_traceback(file=report_fd, all_threads=True)
        os._exit(1)

    @contextmanager
    def trial(self, command: Sequence[str], *, reap_timeout: float,
              worker_stacks: tuple[Path, ...] = ()) -> Generator[tuple[ManagedProcess[bytes], TrialDiagnostics]]:
        with TemporaryFile() as errors:
            with self.trials_lock:
                process = launch_process(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors)
                diagnostics = TrialDiagnostics(errors, worker_stacks)
                self.trials[process] = diagnostics
            with process:
                try:
                    yield process, diagnostics
                finally:
                    with self.trials_lock:
                        try:
                            stop_trial_group(process)
                            _ = process.wait(timeout=reap_timeout)
                        finally:
                            del self.trials[process]

    def run_trial(self, command: Sequence[str], worker_stacks: tuple[Path, ...]) -> subprocess.CompletedProcess[str]:
        started = time.monotonic()
        remaining = max(0, self.deadline - started)
        # Keep the group leader alive until the workers close the coordinator's stdout pipe.
        command = [sys.executable, '-c', TRIAL_GROUP_LEADER, *command, str(started + remaining / 4)]
        stop_at = started + remaining / 2
        output = bytearray()
        with (self.trial(command, reap_timeout=remaining / 4, worker_stacks=worker_stacks) as (process, diagnostics),
              selectors.DefaultSelector() as stdout_ready):
            assert process.stdout is not None
            _ = stdout_ready.register(process.stdout, selectors.EVENT_READ)
            try:
                while True:
                    seconds = stop_at - time.monotonic()
                    if seconds <= 0 or not stdout_ready.select(seconds):
                        raise subprocess.TimeoutExpired(command, remaining / 2)
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    output.extend(chunk)
                # Serialize reaping with the watchdog's check and group stop.
                with self.trials_lock:
                    status = process.wait(timeout=max(0, stop_at - time.monotonic()))
            except subprocess.TimeoutExpired:
                with self.trials_lock:
                    stop_trial_group(process)
                    with suppress(subprocess.TimeoutExpired):
                        _ = process.wait(timeout=remaining / 4)
                raise AssertionError('The cancellation fixture did not exit.\n'
                                     + output.decode(errors='replace') + diagnostics.read()) from None
            return subprocess.CompletedProcess(command, status, output.decode(errors='replace'), diagnostics.read())


class S3Reply(BytesIO):
    def __init__(self, status: int, body: bytes, *, short: bool = False) -> None:
        super().__init__(body)
        self.status: int = status
        self.length: int = len(body) + int(short)

    def getheader(self, name: str) -> str:
        return str(self.length) if name == 'Content-Length' else ''


@final
class ArtifactReadTests(unittest.TestCase):
    def credentials(self) -> s3_presign.SigningKey:
        self.exports += 1
        return s3_presign.SigningKey(f'access{self.exports}', 'secret', 'token')

    def __init__(self, methodName: str = 'runTest') -> None:
        super().__init__(methodName)
        self.exports = 0
        self.folder = Path()
        self.reader = s3_presign.Reader(AwsCli('fixture', 'us-east-1', 5), self.credentials)
        self.replies: list[S3Reply | Exception] = []
        self.requests: list[str] = []
        self.connections = 0
        self.first = threading.Event()
        self.second = threading.Event()

    @override
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        _ = self.enterContext(mock.patch.object(s3_presign, 'HTTPSConnection', self.connect))

    def connect(self, host: str, timeout: float) -> SimpleNamespace:
        self.connections += 1

        def request(method: str, target: str) -> None:
            self.assertEqual(method, 'GET')
            self.requests.append(target)

        def reply() -> S3Reply:
            if len(self.requests) == 2 and self.requests[1].startswith('/x?'):
                self.first.set()
                _ = self.second.wait(2)
            result = self.replies.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        return SimpleNamespace(host=host, timeout=timeout, sock=mock.Mock(), request=request, getresponse=reply, close=lambda: None)

    def test_signed_listing_and_concurrent_downloads_share_a_connection(self) -> None:
        url = s3_presign.presign('GET', 'bucket.s3.us-east-1.amazonaws.com', '', 'us-east-1',
            s3_presign.SigningKey('access', 'secret', 'token'), datetime(2026, 1, 15, tzinfo=UTC), 60,
            query_fields=(('prefix', 'a b/'), ('list-type', '2')))
        self.assertTrue(url.endswith('X-Amz-Signature=d636fcf462db6e3b52330d4f76e10951f35e87621293169197816520e1c4a4c2'))
        body = b'<ListBucketResult xmlns="urn:s3"><Contents><Key>a b/x</Key><ETag>"1"</ETag></Contents></ListBucketResult>'
        self.replies = [S3Reply(200, body), S3Reply(200, b'x' * 150000), S3Reply(200, b'y')]
        self.assertEqual(self.reader.etags('bucket', 'a b/'), {'a b/x': '"1"'})
        self.assertIn('list-type=2&prefix=a%20b%2F', self.requests[0])
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(self.reader.download, 'bucket', 'x', self.folder / 'x')]
            self.assertTrue(self.first.wait(2))
            started = threading.Event()

            def second_read() -> bool:
                started.set()
                return self.reader.download('bucket', 'y', self.folder / 'y')

            jobs.append(pool.submit(second_read))
            self.assertTrue(started.wait(2))
            self.assertFalse(jobs[1].done() or self.second.wait(.1) or len(self.requests) > 2)
            self.second.set()
            self.assertTrue(all(job.result() for job in jobs))
        for target, expected in zip(self.requests[1:], (b'x' * 150000, b'y'), strict=True):
            self.assertEqual((self.folder / target[1]).read_bytes(), expected)
        self.assertEqual((self.connections, self.exports), (1, 1))

    def test_closed_idle_connection_and_missing_object(self) -> None:
        path = self.folder / 'log'
        self.replies = [S3Reply(404, b''), ConnectionResetError('token'), S3Reply(200, b'ok')]
        self.assertFalse(self.reader.download('bucket', 'key', path))
        self.assertTrue(self.reader.download('bucket', 'key', path))
        self.assertEqual((self.connections, self.exports, len(self.requests)), (2, 1, 3))

    def test_refusal_refreshes_credentials_only_once(self) -> None:
        self.replies = [S3Reply(403, b'<Error><Code>ExpiredToken</Code></Error>') for _ in range(2)]
        with self.assertRaises(cloud_gate.AwsServiceFailure) as refused:
            _ = self.reader.etags('bucket', 'prefix')
        self.assertEqual(str(refused.exception), 'list-objects-v2: ExpiredToken')
        self.assertEqual(self.exports, 2)
        self.assertIn('Credential=access1%2F', self.requests[0])
        self.assertIn('Credential=access2%2F', self.requests[1])

    def test_unknown_refusal_hides_signature_and_previous_access_key(self) -> None:
        signature = 'd636fcf462db6e3b52330d4f76e10951f35e87621293169197816520e1c4a4c2'
        for code in ('X' + signature, 'Badaccess1Value'):
            with self.subTest(code=code):
                self.replies = [S3Reply(403, f'<Error><Code>{code}</Code></Error>'.encode())]
                if code.startswith('Bad'):
                    self.replies.insert(0, S3Reply(403, b'<Error><Code>ExpiredToken</Code></Error>'))
                with self.assertRaises(cloud_gate.AwsServiceFailure) as caught:
                    _ = self.reader.etags('bucket', 'prefix')
                self.check_chain(caught.exception)
                self.assertEqual(str(caught.exception), 'list-objects-v2: 403')
                self.assertIsNone(caught.exception.__context__)
                self.assertIsNone(caught.exception.__cause__)

    def test_lock_timeout_leaves_the_active_connection_open(self) -> None:
        self.replies = [S3Reply(404, b''), S3Reply(200, b'first'), S3Reply(200, b'<ListBucketResult/>')]
        self.assertFalse(self.reader.download('bucket', 'key', self.folder / 'missing'))
        with ThreadPoolExecutor(max_workers=1) as pool:
            active = pool.submit(self.reader.download, 'bucket', 'x', self.folder / 'x')
            self.assertTrue(self.first.wait(2))
            connection = self.reader.connection
            try:
                with mock.patch.object(self.reader.api, 'timeout_s', .15):
                    start = time.monotonic()
                    with self.assertRaises(subprocess.TimeoutExpired):
                        _ = self.reader.etags('bucket', 'prefix')
                    self.assertGreaterEqual(time.monotonic() - start, .12)
                    self.assertLess(time.monotonic() - start, 1)
                self.assertIs(self.reader.connection, connection)
                self.assertEqual(len(self.requests), 2)
            finally:
                self.second.set()
            self.assertTrue(active.result())
        self.assertEqual((self.folder / 'x').read_bytes(), b'first')
        self.assertEqual(self.reader.etags('bucket', 'prefix'), {})
        self.assertEqual(self.connections, 1)

    def test_reader_helpers_block_cancellation_signals(self) -> None:
        masks: list[frozenset[int]] = []

        def mask() -> None:
            masks.append(frozenset(signal.pthread_sigmask(signal.SIG_BLOCK, set())))

        def credentials() -> s3_presign.SigningKey:
            mask()
            return self.credentials()

        def header(_name: str) -> str:
            mask()
            return str(reply.length)

        self.reader.credentials = credentials
        reply = S3Reply(200, b'<ListBucketResult/>')
        self.replies = [reply]
        previous = signal.pthread_sigmask(signal.SIG_UNBLOCK, cancellation.CANCELLATION_SIGNALS)
        try:
            with mock.patch.object(reply, 'getheader', side_effect=header):
                _ = self.reader.etags('bucket', 'prefix')
        finally:
            _ = signal.pthread_sigmask(signal.SIG_SETMASK, previous)
        self.assertEqual(len(masks), 2)
        for blocked in masks:
            self.assertTrue(set(cancellation.CANCELLATION_SIGNALS) <= blocked)

    def test_fresh_connection_after_close_gets_three_attempts(self) -> None:
        self.replies = [S3Reply(404, b''), *(ConnectionResetError() for _ in range(3)), S3Reply(200, b'ok')]
        path = self.folder / 'log'
        self.assertFalse(self.reader.download('bucket', 'key', path))
        connection = self.reader.connection
        assert connection is not None
        connection.sock = None  # HTTPConnection clears the socket after Connection: close.
        with self.assertRaises(AwsUnavailable):
            _ = self.reader.download('bucket', 'key', path)
        self.assertEqual(len(self.requests), 4)
        self.assertFalse(path.exists())

    def test_retries_share_the_budget_except_for_an_idle_reset(self) -> None:
        path = self.folder / 'log'
        for status in (500, 502, 503, 504):
            with self.subTest(status=status):
                self.replies = [S3Reply(404, b''), ConnectionResetError(), S3Reply(status, b''),
                                S3Reply(status, b''), S3Reply(200, b'ok')]
                self.assertFalse(self.reader.download('bucket', 'key', path))
                self.assertTrue(self.reader.download('bucket', 'key', path))
                self.assertFalse(self.replies)
        self.reader.close()
        self.replies = [ConnectionResetError() for _ in range(3)]
        with self.assertRaises(AwsUnavailable):
            _ = self.reader.etags('bucket', 'prefix')
        self.assertFalse(self.replies)

    def test_export_outage_preserves_classification_and_hides_credentials(self) -> None:
        self.reader.credentials = mock.Mock(side_effect=AwsUnavailable('EndpointConnectionError secret'))
        with self.assertRaises(AwsUnavailable) as caught:
            _ = self.reader.etags('bucket', 'prefix')
        self.check_chain(caught.exception)
        self.assertTrue(cloud_gate.aws_down(str(caught.exception)))

    def check_chain(self, error: BaseException) -> None:
        self.assertNotRegex(repr(error), 'access|secret|token|private|X-Amz|d636fcf462db6e3b')
        for other in (error.__cause__, error.__context__):
            if other is not None:
                self.check_chain(other)

    def test_local_error(self) -> None:
        path = self.folder / 'log'
        self.replies = [S3Reply(200, b'body')]
        with mock.patch.object(Path, 'open', side_effect=OSError('disk full')), self.assertRaisesRegex(OSError, 'disk full'):
            _ = self.reader.download('bucket', 'key', path)
        self.assertEqual(len(self.requests), 1)

    def test_cut_refusal(self) -> None:
        path = self.folder / 'log'
        cut = S3Reply(403, b'')
        self.replies = [cut]
        with (mock.patch.object(cut, 'read', side_effect=IncompleteRead(b'secret')),
              mock.patch.object(cut, 'read1', side_effect=IncompleteRead(b'secret')),
              self.assertRaises(cloud_gate.AwsServiceFailure) as caught):
            _ = self.reader.download('bucket', 'key', path)
        self.assertEqual(caught.exception.code, '403')
        self.check_chain(caught.exception)

    def test_http_framing_and_slow_server(self) -> None:
        class Server(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                with suppress(OSError):
                    if mode == 'headers':
                        for byte in b'HTTP/1.1 200 OK':
                            _ = self.wfile.write(bytes([byte]))
                            time.sleep(.06)
                        return
                    self.send_response(403 if mode == 'error' else 200)
                    if mode == 'chunked':
                        self.send_header('Transfer-Encoding', 'chunked')
                    elif mode != 'close':
                        self.send_header('Content-Length', str(len(b'<ListBucketResult/>')))
                    self.end_headers()
                    if mode in ('chunked', 'close'):
                        _ = self.wfile.write(b'2\r\nok\r\n0\r\n\r\n' if mode == 'chunked' else b'ok')
                    else:
                        for byte in b'<ListBucketResult/>':
                            _ = self.wfile.write(bytes([byte]))
                            time.sleep(.06)

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        with ThreadingHTTPServer(('127.0.0.1', 0), Server) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                for mode in ('chunked', 'close', 'headers', 'listing', 'download', 'error'):
                    reader = Reader(AwsCli('fixture', 'us-east-1', .3), self.credentials)
                    path = self.folder / mode
                    connection = HTTPConnection('127.0.0.1', server.server_port)
                    with self.subTest(mode=mode), mock.patch.object(s3_presign, 'HTTPSConnection', return_value=connection):
                        if mode == 'close':
                            _ = path.write_bytes(b'previous')
                            with self.assertRaises(AwsUnavailable):
                                _ = reader.download('bucket', 'key', path)
                            self.assertEqual(path.read_bytes(), b'previous')
                        elif mode == 'chunked':
                            self.assertTrue(reader.download('bucket', 'key', path))
                            self.assertEqual(path.read_bytes(), b'ok')
                        else:
                            start = time.monotonic()
                            with self.assertRaises(subprocess.TimeoutExpired):
                                if mode == 'download':
                                    _ = reader.download('bucket', 'key', path)
                                else:
                                    _ = reader.etags('bucket', 'prefix')
                            self.assertLess(time.monotonic() - start, .8)
                    reader.close()
            finally:
                server.shutdown()

    def test_failures_hide_the_request_and_preserve_the_destination(self) -> None:
        path = self.folder / 'log'
        _ = path.write_bytes(b'previous')
        for failure, message in (
            (S3Reply(403, b'<Error><Code>AccessDenied</Code><Message>secret</Message></Error>'), 'AccessDenied'),
            (S3Reply(403, b'<Error><Code>Badaccess1Value</Code></Error>'), '403'),
            (S3Reply(503, b'token'), 'ServiceUnavailable'), (S3Reply(200, b'x', short=True), 'EndpointConnectionError'),
            (OSError('access token secret X-Amz-Signature'), 'EndpointConnectionError'),
            (TimeoutError('secret'), 'timed out')):
            with self.subTest(message=message):
                self.reader.close()
                self.replies = [failure]
                if message == 'ServiceUnavailable':
                    self.replies.extend(S3Reply(503, b'token') for _ in range(2))
                elif isinstance(failure, OSError) and not isinstance(failure, TimeoutError):
                    self.replies.extend([failure, failure])
                with self.assertRaises((AwsUnavailable, subprocess.TimeoutExpired)) as caught:
                    _ = self.reader.download('bucket', 'private', path)
                self.assertIn(message, str(caught.exception))
                self.assertNotRegex(repr(caught.exception), 'access|secret|token|private|X-Amz')
                self.check_chain(caught.exception)
                self.assertEqual(path.read_bytes(), b'previous')
        self.assertEqual(self.exports, 1)


def killed_worker_main() -> int:
    """Run a gate worker that a signal stops at one AWS call; the test reads the state it leaves."""
    folder, state, configuration = map(Path, sys.argv[1:4])
    at, number, during_launch = float(sys.argv[4]), int(sys.argv[5]), int(sys.argv[6])
    fake = FakeGateAws()
    fake.has_result = False
    handlers = {name: signal.getsignal(name) for name in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}

    def execute(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
        assert handlers == {name: signal.getsignal(name) for name in handlers}
        reply = fake(arguments, **options)
        raise_now = ('put-object' in arguments if during_launch < 0
                     else 'run-instances' in arguments if during_launch else 'list-objects-v2' in arguments)
        if raise_now:
            signal.raise_signal(number)
        return reply

    api = AwsCli('build-scaler', 'fixture-region', 1, execute=execute)
    with mock.patch.object(s3_presign, 'Reader', FixtureArtifacts):
        worker = cloud_gate.GateWorker(api, ledger.CostLedger(state), configuration, folder / 'reservation.cgroup',
                                       clock=lambda: at)
    with (mock.patch.object(cloud_gate, 'AwsCli', return_value=api),
          mock.patch.object(cloud_gate, 'GateWorker', return_value=worker),
          mock.patch.object(signal, 'signal', side_effect=AssertionError('handler')),
          mock.patch.object(sys, 'argv', ['cloud-gate', '--worker', str(folder), '--directory', str(state),
                                          '--sidecar', str(folder / 'reservation.cgroup'),
                                          '--settings', str(configuration)])):
        return cloud_gate.main()


class CloudGateHangGuard(unittest.TestCase):
    @cached_property
    def launch_watch_starts(self) -> list[Path]:
        return []

    @cached_property
    def watchdog(self) -> CloudGateFixtureWatchdog:
        # The 600-second limit gives one test time to finish under load.
        return CloudGateFixtureWatchdog(self.id(), TEST_HANG_GUARD_SECS)

    @override
    def run(self, result: unittest.TestResult | None = None) -> unittest.TestResult | None:
        # A real launch watch can write aws-launch-causes.json after the fixture removes its state folder.
        with (self.watchdog.watch(), mock.patch.object(cloud_gate, 'alert_gate_fault'),
              mock.patch.object(s3_presign, 'Reader', FixtureArtifacts),
              mock.patch.object(launch_watch, 'start', self.launch_watch_starts.append)):
            return super().run(result)


class GuestResultTests(unittest.TestCase):
    def test_read_gzip_restores_json_for_recovery(self) -> None:
        path = Path(self.enterContext(TemporaryDirectory())) / cloud_gate.RESULT_FILE
        raw = b'{"tests": 3}'
        _ = path.write_bytes(gzip.compress(raw))
        self.assertEqual(cloud_gate.read_guest_result(path, len(raw)), {'tests': 3})
        self.assertEqual(path.read_bytes(), raw)

    def test_read_legacy_json_keeps_the_original_bytes(self) -> None:
        path = Path(self.enterContext(TemporaryDirectory())) / cloud_gate.RESULT_FILE
        raw = b'{"tests": 4}\n'
        _ = path.write_bytes(raw)
        self.assertEqual(cloud_gate.read_guest_result(path), {'tests': 4})
        self.assertEqual(path.read_bytes(), raw)

    def test_limit_applies_to_the_decompressed_result(self) -> None:
        path = Path(self.enterContext(TemporaryDirectory())) / cloud_gate.RESULT_FILE
        raw = b'{"tests": 5}' + b' ' * 4096
        packed = gzip.compress(raw)
        self.assertLess(len(packed), len(raw) - 1)
        _ = path.write_bytes(packed)
        with self.assertRaisesRegex(ValueError, 'exceeds the size limit'):
            _ = cloud_gate.read_guest_result(path, len(raw) - 1)
        self.assertEqual(path.read_bytes(), packed)

    def gate_result(self, output: str = 'line "one"\n{[é') -> dict[str, object]:
        job = {'suite': 'aws_target', 'module': 'test_ok.py', 'returncode': 0, 'seconds': 1.5, 'output': output,
               'times': {'tests_run': 2, 'tests': [{'name': 'a', 'seconds': 0.5}]}, 'restart': ''}
        check = {**job, 'times': {'reason': 'no tests'}, 'output': ''}
        return {'attempt': 'attempt', 'gate_s': 12, 'gate': {'jobs': [job, check], 'executions': [job], 'seconds': 2.5},
                'record': {'id': 'gate-attempt', 'modules': [{'output': output}, {}], 'status': 0}, 'empty': {}, 'none': None}

    def kept_fields(self, row: dict[str, object]) -> dict[str, object]:
        """Reduce a whole result to the fields that the row reader keeps."""
        kept = deepcopy(row)
        gate = kept.get('gate')
        for key in ('jobs', 'executions'):
            if isinstance(gate, dict) and isinstance(jobs := cast(dict[str, object], gate).get(key), list):
                for job in cast(list[dict[str, object]], jobs):
                    if 'output' in job:
                        job['output'] = ''
                    if 'times' in job:
                        times = ledger.mapping(job['times'])
                        job['times'] = {name: times[name] for name in ('tests_run', 'reason') if name in times}
        record = kept.get('record')
        if isinstance(record, dict) and 'modules' in record:
            record['modules'] = []
        return kept

    def test_gate_result_reader_agrees_with_a_whole_read_for_each_damage(self) -> None:
        path = Path(self.enterContext(TemporaryDirectory())) / cloud_gate.RESULT_FILE
        raw = json.dumps(self.gate_result(), ensure_ascii=False)
        cut = [raw[:end] for end in range(len(raw))]
        without_one = [raw[:at] + raw[at + 1:] for at in range(len(raw))]
        extra_comma = [raw[:at] + ',' + raw[at:] for at in range(len(raw) + 1)]
        refused = 0
        for characters in (5, cloud_gate.RESULT_READ_CHARACTERS):
            with mock.patch.object(cloud_gate, 'RESULT_READ_CHARACTERS', characters):
                for text in (raw, raw + ' \n', raw + '{}', '[]', *cut, *without_one, *extra_comma):
                    _ = path.write_text(text, encoding='utf-8')
                    try:
                        whole = cloud_gate.read(path)
                    except ValueError:
                        refused += 1
                        with self.assertRaises(ValueError, msg=text):
                            _ = cloud_gate.read_guest_result(path, decode=cloud_gate.read_gate_result)
                    else:
                        self.assertEqual(cloud_gate.read_guest_result(path, decode=cloud_gate.read_gate_result),
                                         self.kept_fields(whole), text)
        self.assertGreater(refused, 2 * len(cut))

    def test_gate_result_reader_accepts_a_number_at_each_read_boundary(self) -> None:
        path = Path(self.enterContext(TemporaryDirectory())) / cloud_gate.RESULT_FILE
        result = {**self.gate_result(), 'gate_s': 12.5, 'small': 1.5e-7, 'large': 1e+30, 'negative': -0.25}
        raw = json.dumps(result)
        _ = path.write_text(raw, encoding='utf-8')
        for characters in range(1, len(raw) + 2):
            with (self.subTest(characters=characters),
                  mock.patch.object(cloud_gate, 'RESULT_READ_CHARACTERS', characters)):
                self.assertEqual(cloud_gate.read_guest_result(path, decode=cloud_gate.read_gate_result),
                                 self.kept_fields(result))

    def test_gate_result_reader_refuses_a_damaged_compressed_result(self) -> None:
        path = Path(self.enterContext(TemporaryDirectory())) / cloud_gate.RESULT_FILE
        raw = json.dumps(self.gate_result()).encode()
        packed = gzip.compress(raw)
        for data in (b'', packed[:-4], packed[:len(packed) // 2], gzip.compress(b''), gzip.compress(raw[:-1]),
                     raw.replace(b'line', b'l\xffne'), gzip.compress(raw.replace(b'line', b'l\xffne'))):
            with self.subTest(size=len(data)):
                _ = path.write_bytes(data)
                with self.assertRaises(ValueError):
                    _ = cloud_gate.read_guest_result(path, decode=cloud_gate.read_gate_result)
                self.assertEqual(path.read_bytes(), data)
        _ = path.write_bytes(packed)
        self.assertEqual(cloud_gate.read_guest_result(path, decode=cloud_gate.read_gate_result),
                         self.kept_fields(self.gate_result()))
        self.assertEqual(path.read_bytes(), raw)

    def test_gate_result_reader_does_not_hold_the_test_output(self) -> None:
        path = Path(self.enterContext(TemporaryDirectory())) / cloud_gate.RESULT_FILE
        result = self.gate_result()
        gate_row = ledger.mapping(result['gate'])
        job, *_ = ledger.rows(gate_row, 'jobs')
        gate_row['jobs'] = [{**job, 'output': 'x' * 100_000}] * 80
        ledger.mapping(result['record'])['modules'] = [{'output': 'x' * 100_000}] * 80
        cloud_gate.save(path, result)
        size = path.stat().st_size
        self.assertGreater(size, 15_000_000)
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        _ = cloud_gate.read_guest_result(path, decode=cloud_gate.read_gate_result)
        cloud_gate.save_result_receipt(path, 5.0)
        self.assertLess(tracemalloc.get_traced_memory()[1], size / 4)

    def test_result_receipt_adds_only_the_receipt_time(self) -> None:
        path = Path(self.enterContext(TemporaryDirectory())) / cloud_gate.RESULT_FILE
        result = self.gate_result()
        for end in ('', '\n', ' \r\n\t '):
            with self.subTest(end=end):
                _ = path.write_text(json.dumps(result) + end)
                path.chmod(0o640)
                cloud_gate.save_result_receipt(path, 1766483912.25)
                self.assertEqual(cloud_gate.read(path), {**result, 'result_received_at': 1766483912.25})
                self.assertEqual(path.stat().st_mode & 0o777, 0o640)
                self.assertEqual([entry.name for entry in path.parent.iterdir()], [path.name])
        _ = path.write_text('damaged')
        with self.assertRaises(ValueError):
            cloud_gate.save_result_receipt(path, 1.0)
        self.assertEqual(path.read_text(), 'damaged')


class LaunchErrorCodeTests(unittest.TestCase):
    def test_reads_aws_codes_from_launch_reasons(self) -> None:
        for reason, expected in (
            ('aws: [ERROR]: An error occurred (UnauthorizedOperation) when calling the RunInstances operation: denied',
             'UnauthorizedOperation'),
            ('An error occurred (InvalidAMIID.NotFound)', 'InvalidAMIID.NotFound'),
            ('An error occurred (Unsupported)', 'Unsupported'),
            ('An error occurred (503)', '503'),
            ('MaxSpotInstanceCountExceeded: quota reached', 'MaxSpotInstanceCountExceeded'),
            ('EndpointConnectionError', 'EndpointConnectionError'),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(cloud_gate.launch_error_code(reason), expected)

    def test_ignores_plain_text_and_non_aws_code_words(self) -> None:
        for reason in ('The result differs from the current attempt', 'candidate predates guest entry point',
                       'Unsupported instance choice (retry)', 'daily_limit', 'UnexpectedWord: fixture', ''):
            with self.subTest(reason=reason):
                self.assertEqual(cloud_gate.launch_error_code(reason), '')


class CloudWorkerHoldTests(CloudGateHangGuard, IsolatedBuildHoldTest):
    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        install_aws_fixture_settings(cls.seed)

    def test_forwarded_worker_session_cannot_pass_another_sessions_hold(self) -> None:
        configuration = conf.read(self.scratch / 'cloud_gate.conf')
        for paired in (False, True):
            with (self.subTest(paired=paired), mock.patch.dict(os.environ,
                  {'CLAUDE_CODE_SESSION_ID': 'fixture-caller', 'CODEX_THREAD_ID': ''}),
                  mock.patch.object(cloud_gate, 'settings', return_value=configuration)):
                command = cloud_gate.controller_service_command('scripts.aws_target.aws_trial',
                    ['--paired-worker', str(self.scratch / 'trial')], 'fixture', paired=paired,
                    stop_timeout=cloud_gate.controller_stop_timeout(configuration))
                environment = {**os.environ, **service_environment(command)}
                self.assertEqual(owning_session(environment), OwningSession('fixture-caller'))
                holders = Path(environment['BUILD_HOLD_DIR'])
                holders.mkdir(exist_ok=True)
                path = write_holder(holders, 'fixture-other', '2026-11-13T12:00:00+00:00', 'fixture work')
                result = invoke_hold(['wait'], environment)
                self.assertEqual(result.returncode, 10, result.stdout + result.stderr)
                self.assertIn('fixture-other', result.stdout)
                path.unlink()


def aws_gate_assignment(attempt: str = 'attempt') -> gate.AwsGateAssignment:
    return gate.AwsGateAssignment(placement.PlacementAssignment('episode', attempt,
        placement.PlacementDestination('scaler', 'aws', 'fixture', WHOLE_MAC),
        execution_identity.SourceKeyKnown('tree'), placement.SubmittingOwner('fixture', 1, '1'),
        NoOwningSession(), 1.0))


def assigned_cloud_fixture(fixture: PlacementFixture, book: ledger.CostLedger, command: Sequence[str], *,
                           source: Path | None = None
                           ) -> tuple[placement.PlacementAssignment, gate_dispatch.GateDispatchBinding, Path]:
    """Grant a real queue assignment with private AWS evidence."""
    start = process_start(os.getpid())
    assert isinstance(start, Started)
    owner = fixture.fixture_owner(os.getpid(), start.start)
    request = aws_gate_request(fixture)
    constraints = replace(request.constraints, command=tuple(command))
    if source is not None:
        key = treekey.tree_key(str(source))
        assert key is not None
        constraints = replace(constraints, source_key=execution_identity.SourceKeyKnown(key))
    request = replace(request, owner=placement.SubmittingOwner(fixture.server.host, owner.pid, owner.start_time),
        run=wire.RunIdentity(owner.pid, owner.start_time), constraints=constraints)
    book.record_inventory(ledger.ResourceInventory(int(fixture.clock.now()), (), 'fixture', builder_removed=True))
    _ = read_aws_gate_evidence(fixture, request)
    assignment = assignment_for(fixture, request)
    assert isinstance(request.local, wire.LocalAdmissionContext)
    sidecar = Path(request.local.sidecar)
    binding = gate_dispatch.GateDispatchBinding.read(gate_dispatch.gate_dispatch_binding_path(sidecar))
    assert binding.directory == book.directory
    return assignment, binding, sidecar


class CloudGateTests(CloudGateHangGuard, CostFixture):
    now: float = 0
    book: ledger.CostLedger = ledger.CostLedger(Path())
    fake: FakeGateAws = FakeGateAws()
    folder: Path = Path()
    request: dict[str, object] = {}
    deployment: dict[str, object] = {}

    def write_scaler_binding(self, assignment: placement.PlacementAssignment) -> tuple[gate_dispatch.GateDispatchBinding, Path]:
        claim = placement.assigned_claim_reference(assignment)
        sidecar = self.root / 'gate-progress'
        binding = gate_dispatch.GateDispatchBinding(claim, self.root / 'queue' / f'{claim.claim_id}.json',
            self.state, conf.path('build_targets'), self.settings)
        binding.publish(gate_dispatch.gate_dispatch_binding_path(sidecar))
        return binding, sidecar

    def test_scaler_assignment_consumes_once_and_retains_pending_launch(self) -> None:
        with (PlacementFixture() as fixture,
              mock.patch.object(target_config, 'ssh_target_state_directory', return_value=self.state),
              mock.patch.dict(os.environ, {'HOME': str(self.root)}),
              mock.patch.object(store, 'host_name', return_value=fixture.server.host)):
            fixture.clock.epoch = self.now
            fixture.configure_cloud_lanes(1)
            assignment, binding, sidecar = assigned_cloud_fixture(fixture, self.book, ('gate.py', '--tests-only'))
            claim = binding.claim
            self.assertEqual(binding.account_settings, self.settings)

            def consume(message: wire.ConsumePermission) -> wire.FirstAuthorization | wire.DispatchStatus:
                self.assertEqual(message.claim, claim)
                saved = gate_dispatch.GateDispatchJournal(binding.journal).read()
                self.assertEqual((saved.binding, saved.holder), (binding, message.holder))
                reply, = fixture.server.handle_request(message)
                assert isinstance(reply, (wire.FirstAuthorization, wire.DispatchStatus)), reply
                return reply

            def launch(_repo: Path, *, attempt: cloud_gate_run.CloudAttempt, **_options: object) -> cloud_gate.CloudDeclined:
                assert isinstance(attempt.dispatch, cloud_gate_run.AssignedCloudGate)
                self.assertEqual(attempt.dispatch.binding, binding)
                attempt.dispatch.journal.register(claim, attempt.dispatch.holder, self.folder)
                booking = replace(ledger.gate_booking(cloud_gate.settings(), self.folder.name, int(self.now),
                    ledger.instant(self.request, 'expires')), placement_claim=claim.claim_id)
                self.assertIsInstance(self.book.reserve_gate(self.settings, booking), ledger.GateReserved)
                cloud_gate.save(self.folder / 'launch.json', {'arguments': {'ClientToken': 'fixture'}})
                return cloud_gate.CloudDeclined('The launch reply is unavailable')

            with (mock.patch.dict(os.environ, {'BUILDLOG_PLACEMENT_SIDECAR': str(sidecar)}),
                  mock.patch.object(admission_client, 'consume_permission', side_effect=consume) as authorize,
                  mock.patch.object(admission_client, 'report_execution') as report,
                  mock.patch.object(cloud_gate_run, 'run_cloud', side_effect=launch) as start_launch,
                  mock.patch.object(cloud_gate, 'AwsCli', side_effect=AssertionError('Use the fake AWS transport'))):
                route = partial(cloud_gate_run.route, self.root, mode=gate.SuiteMode.GATE, full=False,
                                module_time_limit_s=30, assignment=assignment)
                with self.assertRaisesRegex(gate.AwsGateLaunchPending, 'remains open'):
                    _ = route()
                consume_request = cast(wire.ConsumePermission, authorize.call_args.args[0])
                replay, = fixture.server.handle_request(replace(consume_request, request_id='replay'))
                assert isinstance(replay, wire.DispatchStatus), replay
                self.assertIsInstance(replay.permission, placement.PermissionConsumed)
                with self.assertRaisesRegex(gate.AwsGateLaunchPending, 'permission was consumed'):
                    _ = route()
                self.assertEqual(authorize.call_count, 2)

            start_launch.assert_called_once()
            report.assert_called_once()
            sent = cast(wire.ExecutionReport, report.call_args.args[0])
            self.assertEqual((sent.assignment, sent.claim), (assignment, claim))
            self.assertIsInstance(sent.path, placement.DispatchPathPending)
            self.assertEqual(sent.outcome, placement.AttemptDeclined('The launch reply is unavailable'))
            journal = gate_dispatch.GateDispatchJournal(binding.journal)
            holder = consume_request.holder
            assert isinstance(holder, placement.ClaimHolderIdentity)
            self.assertIsInstance(journal.settle(claim, holder), placement.DispatchPathPending)
            booked, = self.book.gate_claim_reservations(claim.claim_id)
            self.assertEqual(booked.attempt, self.folder.name)
            self.assertEqual(booked.placement_claim, claim.claim_id)
            self.assertIsInstance(booked.state, ledger.GateLaunchPending)

    def test_assigned_worker_refuses_when_the_saved_bill_crosses_the_cap(self) -> None:
        attempt = ledger.text(self.request, 'attempt')
        self.request['placement_claim'] = attempt
        cloud_gate.save(self.folder / 'request.json', self.request)
        booking = replace(ledger.gate_booking(cloud_gate.settings(), attempt, int(self.now),
            ledger.instant(self.request, 'expires')), placement_claim=attempt)
        self.assertIsInstance(self.book.reserve_gate(self.settings, booking), ledger.GateReserved)

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            reply = self.fake(arguments, **options)
            if 'get-cost-and-usage' in arguments:
                return subprocess.CompletedProcess(list(arguments), 0, json.dumps(account_reply(arguments, '5000')), '')
            return reply

        # The hourly refresh saves the bill; the gate start reads only the saved bill.
        reader = AwsCli('build-scaler', 'fixture-region', 1, execute=transport)
        _ = self.book.refresh_charges(self.settings, int(self.now), lambda start, end: fetch_account_charges(
            reader, start, end, int(self.now), Decimal('.01')))
        self.fake.commands.clear()
        worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['status'], 'fallback')
        self.assertIn(outcome['reason'], ('daily_limit', 'monthly_limit'))
        self.assertEqual(self.fake.launches, [])
        self.assertFalse(any('get-cost-and-usage' in command for command in self.fake.commands))
        self.assertFalse(any('put-object' in command for command in self.fake.commands))
        booking, = self.book.gate_claim_reservations(attempt)
        self.assertIsInstance(booking.state, ledger.GateAbsent)

    def test_assigned_worker_rechecks_a_lower_cap_after_upload(self) -> None:
        attempt = ledger.text(self.request, 'attempt')
        self.request['placement_claim'] = attempt
        cloud_gate.save(self.folder / 'request.json', self.request)
        booking = replace(ledger.gate_booking(cloud_gate.settings(), attempt, int(self.now),
            ledger.instant(self.request, 'expires')), placement_claim=attempt)
        self.assertIsInstance(self.book.reserve_gate(self.settings, booking), ledger.GateReserved)

        lowered = threading.Lock()

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            reply = self.fake(arguments, **options)
            # The uploads run at the same time; one of them lowers the cap.
            if 'put-object' in arguments and lowered.acquire(blocking=False):
                numeric_settings(self.settings, {'daily_limit_usd': '0.01'})
            return reply

        worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)

        def dispatch_notice(settings: Path, now: int, *, daemon: bool) -> None:
            self.assertEqual((settings, now, daemon), (self.settings, int(self.now), False))
            with (self.state / 'cost-ledger.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                event, = self.book.read_snapshot().events
                self.assertEqual(event.event_id, 'daily:2026-01-15')

        with mock.patch.object(self.book, 'start_limit_notice_delivery', side_effect=dispatch_notice) as dispatch:
            self.assertEqual(worker.execute(self.folder, self.request, self.deployment),
                             {'status': 'fallback', 'reason': 'daily_limit'})
        dispatch.assert_called_once()
        self.assertTrue(any('put-object' in command for command in self.fake.commands))
        self.assertEqual(self.fake.launches, [])
        self.assertNotIn('arguments', cloud_gate.read(self.folder / 'launch.json'))
        booking, = self.book.gate_claim_reservations(attempt)
        self.assertIsInstance(booking.state, ledger.GateAbsent)
        self.assertEqual(booking.region, worker.box_region)
        self.assertEqual(self.limit_notices, [])
        self.book.deliver_limit_notices(self.settings, self.now)
        self.assertEqual([notice.event_id for notice in self.limit_notices], ['daily:2026-01-15'])

    def test_assigned_worker_saves_copy_settlement_when_booking_expires_during_launch(self) -> None:
        attempt = ledger.text(self.request, 'attempt')
        expires = ledger.instant(self.request, 'expires')
        self.request['placement_claim'] = attempt
        cloud_gate.save(self.folder / 'request.json', self.request)
        copy = ledger.GpuClosureCopy('copy', ledger.GateTrialBudget('trial', Decimal(2)), 'bucket', 'key',
            ledger.GpuBundleTransfer(100, Decimal('.10')), expires - 1, COUNTED_IN_DAILY_LIMIT,
            state=ledger.GpuClosureCopyPending(100))
        with self.book.transaction() as state:
            state.gpu_closure_copies.append(copy)

        worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)

        def expire() -> None:
            self.assertLess(self.now, expires)
            self.now = expires
            save.reset_mock()

        path = self.folder / 'outcome.json'
        with (mock.patch.object(worker, 'publish_use', side_effect=expire),
              mock.patch.object(ledger, 'write_text_atomic', wraps=atomic_file.write_text_atomic) as save):
            outcome = worker.execute(self.folder, self.request, self.deployment, outcome_path=path)
            save.assert_called_once()
            self.assertEqual(save.call_args.args[0], self.book.path)
        self.assertEqual(outcome, {'status': 'fallback', 'reason': 'The gate booking cannot launch a box'})
        self.assertEqual(self.fake.launches, [])
        self.assertCountEqual(ledger.rows(cloud_gate.read(path), 'dropped_offers'), [
            {'region': 'fixture-region', 'instance_type': size, 'zone': zone, 'reason': 'launch_deadline'}
            for size in ('m7a.8xlarge', 'm7a.4xlarge') for zone in ('a', 'b')])
        state = self.book.read_snapshot()
        booking, = state.gate_reservations
        settled, = state.gpu_closure_copies
        self.assertEqual(booking.state, ledger.GateAbsent(expires))
        self.assertEqual(settled.state, ledger.GpuClosureCopyCompleted(expires))

    def test_confirmed_scaler_decline_closes_the_booking_without_a_terminal_report(self) -> None:
        assignment = aws_gate_assignment().assignment
        binding, sidecar = self.write_scaler_binding(assignment)
        first = wire.FirstAuthorization(assignment, binding.claim)

        def decline(_repo: Path, *, attempt: cloud_gate_run.CloudAttempt, **_options: object) -> cloud_gate.CloudDeclined:
            assert isinstance(attempt.dispatch, cloud_gate_run.AssignedCloudGate)
            attempt.dispatch.journal.register(binding.claim, attempt.dispatch.holder, self.folder)
            booking = replace(ledger.gate_booking(cloud_gate.settings(), self.folder.name, int(self.now),
                ledger.instant(self.request, 'expires')), placement_claim=binding.claim.claim_id)
            self.assertIsInstance(self.book.reserve_gate(self.settings, booking), ledger.GateReserved)
            return cloud_gate.CloudDeclined('capacity')

        with (mock.patch.dict(os.environ, {'BUILDLOG_PLACEMENT_SIDECAR': str(sidecar)}),
              mock.patch.object(admission_client, 'consume_permission', return_value=first),
              mock.patch.object(admission_client, 'report_execution', side_effect=wire.AdmissionUnavailable('fixture')),
              mock.patch.object(cloud_gate_run, 'run_cloud', side_effect=decline),
              self.assertRaisesRegex(gate.AwsGateTookNoRun, 'capacity')):
            _ = cloud_gate_run.route(self.root, mode=gate.SuiteMode.GATE, full=False, module_time_limit_s=30,
                                 assignment=assignment)
        booked, = self.book.gate_claim_reservations(binding.claim.claim_id)
        self.assertIsInstance(booked.state, ledger.GateAbsent)
        self.assertEqual(gate_dispatch.GateDispatchJournal(binding.journal).read().state, 'no launch')

    def test_dispatch_closes_an_unsent_compact_booking_and_keeps_a_prepared_token(self) -> None:
        now = int(self.now)
        folder = self.root / 'compact'
        self.book.stage_gate_start(folder, self.settings, now)
        _ = fixture_pack(folder)
        book = ledger.CostLedger(folder)
        assigned, _ = self.write_scaler_binding(aws_gate_assignment().assignment)
        for token in ('', 'prepared-token'):
            with self.subTest(token=token):
                attempt = self.root / (token or 'unsent')
                attempt.mkdir()
                cloud_gate.save(attempt / 'request.json', {**self.request, 'attempt': attempt.name})
                binding = replace(assigned, directory=folder, journal=attempt / 'dispatch.json')
                journal = gate_dispatch.GateDispatchJournal(binding.journal)
                holder = placement.ClaimHolderIdentity('fixture', 1, 'start')
                journal.begin(binding, holder)
                journal.register(binding.claim, holder, attempt)
                booking = ledger.gate_booking(cloud_gate.settings(), attempt.name, now, now + 1200)
                self.assertIsInstance(book.reserve_gate(self.settings, booking), ledger.GateReserved)
                if token:
                    with book.gate_launch_transaction(attempt.name, 'us-east-2', self.settings, client_token=token):
                        pass
                with mock.patch.object(time, 'time', return_value=self.now):
                    result = journal.settle(binding.claim, holder)
                saved = book.read_gate_booking(attempt.name)
                assert saved is not None
                if token:
                    self.assertIsInstance(result, placement.DispatchPathPending)
                    self.assertIsInstance(saved.state, ledger.GateLaunchPending)
                    self.assertEqual(saved.client_token, token)
                else:
                    self.assertEqual(result, 'no launch')
                    self.assertEqual(saved.state, ledger.GateAbsent(now))

    def test_scaler_permission_refusal_does_not_launch_and_closes_the_booking(self) -> None:
        assignment = aws_gate_assignment().assignment
        binding, sidecar = self.write_scaler_binding(assignment)
        refusal = wire.DispatchStatus(assignment, placement.CurrentAssignment(), placement.PermissionAvailable(), 'refused')
        with (mock.patch.dict(os.environ, {'BUILDLOG_PLACEMENT_SIDECAR': str(sidecar)}),
              mock.patch.object(admission_client, 'consume_permission', return_value=refusal),
              mock.patch.object(cloud_gate_run, 'run_cloud') as start_launch,
              self.assertRaisesRegex(gate.AwsGateTookNoRun, 'permission. refused')):
            _ = cloud_gate_run.route(self.root, mode=gate.SuiteMode.GATE, full=False, module_time_limit_s=30,
                                 assignment=assignment)
        start_launch.assert_not_called()
        self.assertEqual(gate_dispatch.GateDispatchJournal(binding.journal).read().state, 'no launch')
        self.assertEqual(self.book.gate_claim_reservations(binding.claim.claim_id), ())

    def test_stop_cleanup_terminates_an_instance_found_by_client_token(self) -> None:
        attempt = ledger.text(self.request, 'attempt')
        self.request['placement_claim'] = attempt
        cloud_gate.save(self.folder / 'request.json', self.request)
        booking = replace(ledger.gate_booking(cloud_gate.settings(), attempt, int(self.now),
            ledger.instant(self.request, 'expires')), placement_claim=attempt)
        self.assertIsInstance(self.book.reserve_gate(self.settings, booking), ledger.GateReserved)
        self.fake.launch_timeouts = 1
        self.assertEqual(self.execute()['status'], 'fallback')
        self.fake.commands.clear()
        api = AwsCli('fixture', 'fixture-region', 1, execute=self.fake)
        cleanup = ['--cleanup', str(self.folder), '--directory', str(self.state),
                   '--sidecar', str(self.folder / 'reservation.cgroup'), '--settings', str(self.settings)]
        with (mock.patch.object(cloud_gate, 'AwsCli', return_value=api),
              mock.patch.object(cloud_gate, 'GateWorker', wraps=partial(cloud_gate.GateWorker, clock=lambda: self.now)),
              mock.patch.object(sys, 'argv', ['cloud_gate', *cleanup]),
              mock.patch.object(subprocess, 'run') as schedule):
            self.assertEqual(cloud_gate.main(), 0)
        schedule.assert_not_called()
        first, *_ = self.fake.commands
        self.assertIn('describe-instances', first)
        self.assertIn(f'Name=client-token,Values={attempt}-0', first)
        booking, = self.book.gate_claim_reservations(attempt)
        self.assertIsInstance(booking.state, ledger.GateTerminated)

    def test_queue_reconciles_only_a_due_expired_booking(self) -> None:
        episode = 'episode'
        claim = execution_identity.assigned_claim_id(episode, f'{10:032x}')
        expires = int(self.now) + 1200
        self.request.update(attempt=claim, placement_claim=claim, expires=expires)
        cloud_gate.save(self.folder / 'request.json', self.request)
        booking = replace(ledger.gate_booking(cloud_gate.settings(), claim, int(self.now), expires),
                          placement_claim=claim)
        self.assertIsInstance(self.book.reserve_gate(self.settings, booking), ledger.GateReserved)
        self.fake.launch_timeouts = 1
        self.fake.has_instance = False
        self.assertEqual(self.execute()['status'], 'fallback')
        self.fake.commands.clear()
        api = AwsCli('fixture', 'fixture-region', 1, execute=self.fake)
        cleanup = ['--cleanup', str(self.folder), '--directory', str(self.state),
                   '--sidecar', str(self.folder / 'reservation.cgroup'), '--settings', str(self.settings)]

        def start_reconcile(command: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertIn('--no-block', command)
            self.assertNotIn('--wait', command)
            self.assertIn('--unit=cloud-gate-reconcile', command)
            environment = cast(dict[str, str], _options['env'])
            self.assertEqual(environment['XDG_RUNTIME_DIR'], f'/run/user/{os.getuid()}')
            with mock.patch.object(sys, 'argv', ['cloud_gate', *command[command.index('--reconcile'):]]):
                status = cloud_gate.main()
            return subprocess.CompletedProcess(list(command), status, '', '')

        with (mock.patch.dict(os.environ),
              mock.patch.object(target_config, 'ssh_target_state_directory', return_value=self.state),
              mock.patch.object(cloud_gate, 'account_settings_path', return_value=self.settings),
              mock.patch.object(cloud_gate, 'AwsCli', return_value=api),
              mock.patch.object(cloud_gate, 'GateWorker', wraps=partial(cloud_gate.GateWorker, clock=lambda: self.now)),
              mock.patch.object(time, 'time', side_effect=lambda: self.now),
              mock.patch.object(sys, 'argv', ['cloud_gate', *cleanup]),
              mock.patch.object(subprocess, 'run', side_effect=start_reconcile) as start):
            _ = os.environ.pop('XDG_RUNTIME_DIR', None)
            self.assertEqual(cloud_gate.main(), 1)
            saved, = self.book.gate_claim_reservations(claim)
            assert isinstance(saved.owner, ledger.GateWorkerOwner)
            with mock.patch.object(cloud_gate, 'process_start', return_value=Gone()):
                self.assertIsNone(cloud_gate_run.reconcile_expired(episode, 10))
            start.assert_not_called()
            self.advance(1201)
            self.assertIsInstance(cloud_gate_run.settlement(episode, 10), placement.Pending)
            self.assertIsNone(cloud_gate_run.reconcile_expired(episode, 11))
            with mock.patch.object(cloud_gate, 'process_start', return_value=Started(saved.owner.start)):
                self.assertIsNone(cloud_gate_run.reconcile_expired(episode, 10))
            start.assert_not_called()
            self.fake.describe_errors = [subprocess.TimeoutExpired('describe-instances', 1)]
            with mock.patch.object(cloud_gate, 'process_start', return_value=Gone()):
                self.assertIsNone(cloud_gate_run.reconcile_expired(episode, 10))
                start.assert_called_once()
                self.assertIsInstance(cloud_gate_run.settlement(episode, 10), placement.Pending)
                start.assert_called_once()
                self.assertIsInstance(self.book.gate_claim_reservations(claim)[0].state, ledger.GateLaunchPending)
                self.assertIsNone(cloud_gate_run.reconcile_expired(episode, 10))
                self.assertEqual(cloud_gate_run.settlement(episode, 10), placement.Settled())
                self.assertIsNone(cloud_gate_run.reconcile_expired(episode, 10))
                self.assertEqual(start.call_count, 2)
        self.assertEqual(len(self.fake.commands), 3)
        self.assertTrue(all('describe-instances' in row for row in self.fake.commands))

    def test_reconcile_expired_warns_once_per_attempt_and_retries_the_start(self) -> None:
        episode = 'reconcile-failure'
        now = int(self.now)
        claims = [execution_identity.assigned_claim_id(episode, f'{attempt:032x}') for attempt in (10, 11)]
        with self.book.transaction() as state:
            for claim in claims:
                state.gate_reservations.append(ledger.GateReservation(
                    claim, now - 120, now - 1, Decimal('.8'), Decimal(0), placement_claim=claim))
        failed = subprocess.CompletedProcess(['systemd-run'], 1, '', 'Failed to connect to bus\nNo user session')
        warnings: set[tuple[str, int]] = set()
        with (mock.patch.dict(os.environ, {'XDG_RUNTIME_DIR': '/fixture/user'}),
              mock.patch.object(target_config, 'ssh_target_state_directory', return_value=self.state),
              mock.patch.object(cloud_gate, 'account_settings_path', return_value=self.settings),
              mock.patch.object(cloud_gate_run, '_reconcile_start_warnings', warnings),
              mock.patch.object(time, 'time', return_value=self.now),
              mock.patch.object(subprocess, 'run', side_effect=[failed, OSError('start refused'), failed]) as start):
            with redirect_stderr(StringIO()) as first:
                self.assertIsNone(cloud_gate_run.reconcile_expired(episode, 10))
            self.assertEqual(first.getvalue(),
                             'The cloud gate reconcile did not start: Failed to connect to bus No user session\n')
            with redirect_stderr(StringIO()) as repeat:
                self.assertIsNone(cloud_gate_run.reconcile_expired(episode, 10))
            self.assertEqual(repeat.getvalue(), '')
            with redirect_stderr(StringIO()) as next_attempt:
                self.assertIsNone(cloud_gate_run.reconcile_expired(episode, 11))
            self.assertEqual(next_attempt.getvalue(), first.getvalue())
        self.assertEqual(start.call_count, 3)
        self.assertEqual(start.call_args.kwargs['env']['XDG_RUNTIME_DIR'], '/fixture/user')
        self.assertTrue(all(ledger.gate_is_open(row) for row in self.book.read_snapshot().gate_reservations))

    def test_reconcile_expired_rechecks_a_booking_that_settles_before_service_start(self) -> None:
        episode, attempt = 'settling', 12
        claim = execution_identity.assigned_claim_id(episode, f'{attempt:032x}')
        now = int(self.now)
        with self.book.transaction() as state:
            state.gate_reservations.append(ledger.GateReservation(
                claim, now - 120, now - 1, Decimal('.8'), Decimal(0), placement_claim=claim))
        reconcile_command = cloud_gate.reconcile_command

        def after_settlement(directory: Path, *, start_only: bool = False) -> list[str]:
            self.book.resolve_gate(claim, ledger.GateAbsent(now))
            return reconcile_command(directory, start_only=start_only)

        with (mock.patch.object(target_config, 'ssh_target_state_directory', return_value=self.state),
              mock.patch.object(cloud_gate, 'account_settings_path', return_value=self.settings),
              mock.patch.object(cloud_gate, 'reconcile_command', side_effect=after_settlement) as command,
              mock.patch.object(time, 'time', return_value=self.now),
              mock.patch.object(subprocess, 'run',
                                side_effect=AssertionError('A settled booking must not start a service')) as start):
            cloud_gate_run.reconcile_expired(episode, attempt)
        command.assert_called_once_with(self.state, start_only=True)
        start.assert_not_called()

    def test_settlement_uses_only_the_exact_claim_and_its_retries(self) -> None:
        episode = 'episode'
        attempt = '0000000000000000000000000000000a'
        claim = execution_identity.assigned_claim_id(episode, attempt)
        now = int(self.now)
        booking = ledger.GateReservation(claim, now, now + 60, Decimal('.8'), Decimal(0), placement_claim=claim)
        retry = replace(booking, attempt='retry', state=ledger.GateRunning('fixture-instance'))
        with (mock.patch.object(target_config, 'ssh_target_state_directory', return_value=self.state),
              mock.patch.object(time, 'time', return_value=self.now),
              mock.patch.object(subprocess, 'run') as start,
              mock.patch.object(cloud_gate, 'AwsCli', side_effect=AssertionError('Settlement uses local files'))):
            self.assertEqual(cloud_gate_run.settlement(episode, 10), placement.Settled())
            with self.book.transaction() as state:
                unrelated = replace(booking, attempt='unrelated', placement_claim='', at=now - 120, expires=now - 1)
                state.gate_reservations.extend((booking, retry, unrelated))
            before = self.book.path.read_bytes()
            with mock.patch.object(ledger.CostLedger, '_locked') as lock:
                self.assertIsInstance(cloud_gate_run.settlement(episode, 10), placement.Pending)
            lock.assert_not_called()
            self.assertEqual(self.book.path.read_bytes(), before)
            self.book.resolve_gate(claim, ledger.GateAbsent(now))
            self.assertIsInstance(cloud_gate_run.settlement(episode, 10), placement.Pending)
            self.book.resolve_gate(retry.attempt, ledger.GateTerminated(now, 'fixture-instance'))
            self.assertEqual(cloud_gate_run.settlement(episode, 10), placement.Settled())
            _ = self.book.path.write_text('unreadable')
            self.assertIsInstance(cloud_gate_run.settlement(episode, 10), placement.Pending)
            self.assertIsNone(cloud_gate_run.reconcile_expired(episode, 10))

        start.assert_not_called()

    def test_availability_uses_only_local_evidence(self) -> None:
        directory = self.state
        deployment = directory / 'gate-deployment.json'
        quotas = directory / 'spot-prices.json'
        region = 'us-east-2'
        row = {'region': region, 'read_at': int(self.now), 'standard_vcpus': '16', 'gpu_vcpus': '0'}
        with (mock.patch.object(target_config, 'ssh_target_state_directory', return_value=directory),
              mock.patch.object(cloud_gate, 'account_settings_path', return_value=self.settings),
              mock.patch.object(time, 'time', return_value=self.now),
              mock.patch.object(cloud_gate, 'AwsCli', side_effect=AssertionError('Availability uses local files'))):
            path = self.root / 'build_targets.conf'
            override_fixture_settings(path, 'enabled.claude-aws=off')
            self.assertIn('off', self.unavailable_reason())
            override_fixture_settings(path, 'enabled.claude-aws=on')
            self.assertIn('image or stack is absent', self.unavailable_reason())
            regional = {**ledger.rows(self.deployment, 'regions')[0], 'region': region, 'image': 'fixture-image'}
            cloud_gate.save(deployment, {**self.deployment, 'regions': [regional]})
            self.assertIn('quota', self.unavailable_reason())
            cloud_gate.save(quotas, {'regions': [{**row, 'read_at': 0}]})
            self.assertIn('quota', self.unavailable_reason())
            cloud_gate.save(quotas, {'regions': [{**row, 'standard_vcpus': '15'}]})
            self.assertIn('quota', self.unavailable_reason())
            cloud_gate.save(quotas, {'regions': [row]})
            numeric_settings(self.settings, {'daily_limit_usd': '0.01'})
            before_refusal = self.book.read_snapshot()
            self.assertEqual(self.unavailable_reason(), 'daily_limit')
            after_refusal = self.book.read_snapshot()
            self.assertEqual(replace(after_refusal, events=before_refusal.events), before_refusal)
            self.assertEqual(self.limit_notices, [])
            outside = OutsideDailyLimit('run the ten box trials')
            self.assertIsInstance(gate_availability.availability(daily_limit=outside), gate_availability.Available)
            numeric_settings(self.settings, {'daily_limit_usd': '100', 'monthly_limit_usd': '0.01'})
            self.assertIn('monthly_limit', self.unavailable_reason())
            outside_monthly = gate_availability.availability(daily_limit=outside)
            assert isinstance(outside_monthly, gate_availability.Unavailable)
            self.assertIn('monthly_limit', outside_monthly.reason)
            events = self.book.read_snapshot().events
            self.assertEqual([(event.event_id, event.delivery) for event in events], [
                ('daily:2026-01-15', ledger.DeliveryState.PENDING),
                ('monthly:2026-01', ledger.DeliveryState.PENDING),
            ])
            self.assertEqual(self.limit_notices, [])
            _ = self.book.refresh_charges(self.settings, int(self.now),
                                          lambda start, end: charge_readings(start, end, Decimal(0), Decimal(0)))
            self.assertEqual([event.delivery for event in self.book.read_snapshot().events],
                             [ledger.DeliveryState.DELIVERED, ledger.DeliveryState.DELIVERED])
            self.assertEqual([notice.event_id for notice in self.limit_notices], ['daily:2026-01-15', 'monthly:2026-01'])
            numeric_settings(self.settings, {'monthly_limit_usd': '500'})
            with self.book.transaction() as state:
                state.observations.clear()
            before = self.book.path.read_bytes()
            with mock.patch.object(ledger.CostLedger, 'launches', side_effect=AssertionError('Availability uses the cache')):
                self.assertIsInstance(gate_availability.availability(), gate_availability.Available)
            self.assertEqual(self.book.path.read_bytes(), before)
            now = int(self.now)
            booking = ledger.gate_booking(cloud_gate.settings(), 'fixture-booking', now,
                                              now + cloud_gate.settings().whole('lifetime_minutes') * 60)
            self.assertIsInstance(self.book.reserve_gate(self.settings, booking), ledger.GateReserved)
            self.book.resolve_gate(booking.attempt, ledger.GateAbsent(now))
            with self.book.transaction() as state:
                state.gate_reservations.append(ledger.GateReservation('fixture', int(self.now), int(self.now) + 1200,
                    Decimal('.8'), Decimal(0), state=ledger.GateRunning('i-fixture'),
                    region=region, instance_type='m7a.4xlarge'))
            self.assertIn('quota', self.unavailable_reason())
            self.book.resolve_gate('fixture', ledger.GateAbsent(int(self.now)))
            self.book.record_gate_quota_refusal(ledger.SpotQuotaPool(region, ledger.SpotQuotaClass.STANDARD), self.now)
            self.assertIn('quota', self.unavailable_reason())

    def unavailable_reason(self) -> str:
        result = gate_availability.availability()
        assert isinstance(result, gate_availability.Unavailable)
        return result.reason

    def test_availability_waits_for_spot_pauses(self) -> None:
        directory = self.state
        region = 'us-east-2'
        self.advance(0.25)
        config = self.root / 'cloud_gate.conf'
        override_fixture_settings(config, 'machines=m7a.4xlarge cpu 16')
        numeric_settings(config, {'capacity_pause.maximum_seconds': '30'})
        regional = {**ledger.rows(self.deployment, 'regions')[0], 'region': region, 'image': 'fixture-image'}
        cloud_gate.save(directory / 'gate-deployment.json', {**self.deployment, 'regions': [regional]})
        cloud_gate.save(directory / 'spot-prices.json', {'regions': [
            {'region': region, 'read_at': int(self.now), 'standard_vcpus': '16', 'gpu_vcpus': '0'}]})
        with self.book.transaction() as state:
            state.observations.clear()
        with (mock.patch.object(target_config, 'ssh_target_state_directory', return_value=directory),
              mock.patch.object(cloud_gate, 'account_settings_path', return_value=self.settings),
              mock.patch.object(time, 'time', side_effect=lambda: self.now),
              mock.patch.object(cloud_gate, 'AwsCli', side_effect=AssertionError('Availability uses local files'))):
            for zone, result, code in (('a', 'refused', 'InsufficientInstanceCapacity'),
                                       ('b', run_cost.SPOT_INTERRUPTED_RESULT, 'Server.SpotInstanceTermination')):
                self.assertIsInstance(gate_availability.availability(), gate_availability.Available)
                cloud_gate.append_launch(directory, {'time': self.now, 'result': result, 'region': region,
                    'instance_type': 'm7a.4xlarge', 'availability_zone': zone, 'error_code': code},
                    gate_job=GATE_JOB_NOT_RECORDED)
            self.assertIn('zone pause', self.unavailable_reason())
            self.advance(29)
            self.assertIn('zone pause', self.unavailable_reason())
            self.advance(1)
            self.assertIsInstance(gate_availability.availability(), gate_availability.Available)

    def test_the_quota_check_of_each_gate_choice_reads_no_settings_file(self) -> None:
        # List 2074: each choice read the settings file two times, so one answer read it 152 times.
        directory = self.state
        region = 'us-east-2'
        override_fixture_settings(self.root / 'cloud_gate.conf', 'machines=m7a.4xlarge cpu 16, m7a.8xlarge cpu 32')
        regional = {**ledger.rows(self.deployment, 'regions')[0], 'region': region, 'image': 'fixture-image'}
        cloud_gate.save(directory / 'gate-deployment.json', {**self.deployment, 'regions': [regional]})
        cloud_gate.save(directory / 'spot-prices.json', {'regions': [
            {'region': region, 'read_at': int(self.now), 'standard_vcpus': '16', 'gpu_vcpus': '0'}]})
        with self.book.transaction() as state:
            state.observations.clear()
        quota_fit = gate_availability.GateQuotaCapacity.fit
        full: dict[str, bool] = {}

        def fit_without_a_read(quotas: gate_availability.GateQuotaCapacity, variant: gate_availability.GateLaunchVariant,
                               values: conf.ConfigRead | None = None) -> gate_availability.GateQuotaFit:
            with mock.patch.object(Path, 'read_text', side_effect=AssertionError('The quota check read a file')):
                fit = quota_fit(quotas, variant, values)
            full[variant.instance_type] = fit.full
            return fit

        with (mock.patch.object(target_config, 'ssh_target_state_directory', return_value=directory),
              mock.patch.object(cloud_gate, 'account_settings_path', return_value=self.settings),
              mock.patch.object(time, 'time', return_value=self.now),
              mock.patch.object(gate_availability.GateQuotaCapacity, 'fit', fit_without_a_read)):
            self.assertIsInstance(gate_availability.availability(), gate_availability.Available)
        self.assertEqual(full, {'m7a.4xlarge': False, 'm7a.8xlarge': True})

    def test_availability_of_a_pinned_run_reads_only_its_rows(self) -> None:
        # List 931: a pinned run waits until its own type and region have room.
        directory = self.state
        region = 'us-east-2'
        self.advance(0.25)
        override_fixture_settings(self.root / 'cloud_gate.conf', 'machines=m7a.4xlarge cpu 16')
        regional = {**ledger.rows(self.deployment, 'regions')[0], 'region': region, 'image': 'fixture-image'}
        cloud_gate.save(directory / 'gate-deployment.json', {**self.deployment, 'regions': [regional]})
        cloud_gate.save(directory / 'spot-prices.json', {'regions': [
            {'region': region, 'read_at': int(self.now), 'standard_vcpus': '16', 'gpu_vcpus': '0'}]})
        with self.book.transaction() as state:
            state.observations.clear()
        with (mock.patch.object(target_config, 'ssh_target_state_directory', return_value=directory),
              mock.patch.object(cloud_gate, 'account_settings_path', return_value=self.settings),
              mock.patch.object(time, 'time', side_effect=lambda: self.now),
              mock.patch.object(cloud_gate, 'AwsCli', side_effect=AssertionError('Availability uses local files'))):
            self.assertIsInstance(gate_availability.availability(pin=gate_pin('m7a.4xlarge', region)), gate_availability.Available)
            self.assertEqual(gate_availability.availability(pin=gate_pin('', 'us-west-2')),
                             gate_availability.Unavailable('No deployed gate subnet matches --region us-west-2'))

    def test_availability_reuses_a_large_unindexed_journal_tail(self) -> None:
        directory = self.state
        region = 'us-east-2'
        regional = {**ledger.rows(self.deployment, 'regions')[0], 'region': region, 'image': 'fixture-image'}
        cloud_gate.save(directory / 'gate-deployment.json', {**self.deployment, 'regions': [regional]})
        cloud_gate.save(directory / 'spot-prices.json', {'regions': [
            {'region': region, 'read_at': int(self.now), 'standard_vcpus': '16', 'gpu_vcpus': '0'}]})
        index = self.book.launch_history_path.with_suffix('.index.sqlite')
        seen: list[ReferenceType[ledger.GateLaunchHistory]] = []
        read_timing = run_cost.read_gate_timing
        with self.book.launch_history_path.open('a') as stream:
            for number in range(8000):
                row = {'time': self.now - 365 * 86400, 'result': 'finished', 'attempt': f'{number}-' + 'x' * 256}
                _ = stream.write(json.dumps(row) + '\n')

        def remember(journal: ledger.GateLaunchHistory, now: float, policy: conf.ConfigRead) -> run_cost.GateTiming:
            seen.append(ref(journal))
            return read_timing(journal, now, policy)

        with (mock.patch.object(target_config, 'ssh_target_state_directory', return_value=directory),
              mock.patch.object(cloud_gate, 'account_settings_path', return_value=self.settings),
              mock.patch.object(time, 'time', return_value=self.now),
              mock.patch.object(run_cost, 'read_gate_timing', remember)):
            self.assertIsInstance(gate_availability.availability(), gate_availability.Available)
            first = seen[0]()
            assert first is not None
            with closing(first.records.store.copied_memory()) as tail:
                pages = cast(int, tail.execute('PRAGMA page_count').fetchone()[0])
                page_size = cast(int, tail.execute('PRAGMA page_size').fetchone()[0])
                self.assertGreater(page_size * pages, 4 * 1024**2)
            self.assertIsInstance(gate_availability.availability(), gate_availability.Available)
            self.assertIs(seen[1](), first)
        self.assertFalse(index.exists())

    def test_availability_gives_no_answer_while_a_cost_file_changes_during_the_check(self) -> None:
        directory = self.state
        region = 'us-east-2'
        regional = {**ledger.rows(self.deployment, 'regions')[0], 'region': region, 'image': 'fixture-image'}
        cloud_gate.save(directory / 'gate-deployment.json', {**self.deployment, 'regions': [regional]})
        cloud_gate.save(directory / 'spot-prices.json', {'regions': [
            {'region': region, 'read_at': int(self.now), 'standard_vcpus': '16', 'gpu_vcpus': '0'}]})
        with self.book.transaction() as state:
            state.observations.clear()
        input_versions = ledger.CostLedger.gate_start_inputs
        lock_states: list[LockAvailability] = []

        def check_versions(book: ledger.CostLedger, settings_path: Path) -> ledger._GateStartInputs:  # pyright: ignore[reportPrivateUsage]
            access = probe_existing_exclusive(directory / ledger.LAUNCH_JOURNAL_LOCK)
            lock_states.append(access)
            if access is LockAvailability.HELD:
                row = {'time': self.now, 'result': 'finished', 'attempt': 'peer'}
                store.append_line(book.launch_history_path, row)
            return input_versions(book, settings_path)

        with (mock.patch.object(target_config, 'ssh_target_state_directory', return_value=directory),
              mock.patch.object(gate_availability, 'account_settings_path', return_value=self.settings),
              mock.patch.object(time, 'time', side_effect=lambda: self.now),
              mock.patch.object(cloud_gate, 'AwsCli', side_effect=AssertionError('Availability uses local files'))):
            self.assertIsInstance(gate_availability.availability(), gate_availability.Available)
            with mock.patch.object(ledger.CostLedger, 'gate_start_inputs', check_versions):
                self.assertEqual(gate_availability.availability(),
                                 placement.EvidenceNeeded('Cost files changed during the spending check'))
            self.assertEqual(lock_states, [LockAvailability.AVAILABLE, LockAvailability.HELD])
            self.assertIsInstance(gate_availability.availability(), gate_availability.Available)
            numeric_settings(self.settings, {'daily_limit_usd': '0.01'})
            self.assertIn('daily_limit', self.unavailable_reason())

    def test_availability_applies_the_mode_time_limit_before_spot_pauses(self) -> None:
        directory = self.state
        region = 'us-east-2'
        fast, slow = 'm7a.4xlarge', 'm7a.8xlarge'
        config = self.root / 'cloud_gate.conf'
        numeric_settings(config, {'capacity_pause.maximum_seconds': '30'})
        cap = conf.read(config).whole('max_gate_minutes') * 60
        regional = {**ledger.rows(self.deployment, 'regions')[0], 'region': region, 'image': 'fixture-image'}
        cloud_gate.save(directory / 'gate-deployment.json', {**self.deployment, 'regions': [regional]})
        cloud_gate.save(directory / 'spot-prices.json', {'regions': [
            {'region': region, 'read_at': int(self.now), 'standard_vcpus': '32', 'gpu_vcpus': '0'}]})
        with self.book.transaction() as state:
            state.observations.clear()
        self.gate_history([(fast, region, cap), (slow, region, cap + 60)])
        for zone in ('a', 'b'):
            cloud_gate.append_launch(directory, {'time': self.now, 'result': 'refused', 'region': region,
                'instance_type': fast, 'availability_zone': zone, 'error_code': 'InsufficientInstanceCapacity'},
                gate_job=GATE_JOB_NOT_RECORDED)
        with (mock.patch.object(target_config, 'ssh_target_state_directory', return_value=directory),
              mock.patch.object(cloud_gate, 'account_settings_path', return_value=self.settings),
              mock.patch.object(time, 'time', side_effect=lambda: self.now),
              mock.patch.object(cloud_gate, 'AwsCli', side_effect=AssertionError('Availability uses local files'))):
            self.assertIn('zone pause', self.unavailable_reason())
            self.assertIsInstance(gate_availability.availability(gate.SuiteMode.TARGETED), gate_availability.Available)
            self.advance(31)
            self.assertIsInstance(gate_availability.availability(), gate_availability.Available)

    def lifetime_stops(self) -> list[tuple[str, float]]:
        """The work and value of each lifetime_minutes line in the fixture limit stop record."""
        path = self.root / 'state-home' / limit_stops.RECORD_NAME
        lines = [ledger.mapping(cast(object, json.loads(line))) for line in path.read_text().splitlines()] if path.exists() else []
        return [(str(line['work']), float(str(line['value']))) for line in lines
                if line['limit'] == 'cloud_gate.conf lifetime_minutes']

    @override
    def setUp(self) -> None:
        super().setUp()
        # A limit stop line goes to the fixture state folder, never to the live record.
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"BUILDLOG_DIR": str(self.root / "buildlog"),
                                                                      "XDG_STATE_HOME": str(self.root / "state-home"),
                                                                      "BUILD_TARGETS_STATE_DIR": str(self.root / "build-targets")})))
        override_fixture_settings(self.root / "gate.conf", "gate_time_limit_factor=2\nwhole_machine_jobs_per_cpu=1.0")
        override_fixture_settings(self.root / "test_times.conf", "slowest.claude_commands.runs=3\ngate_failure_log_kib=4")
        # The fixture keeps two sizes, so the shipped type list can change without these cases.
        override_fixture_settings(self.root / 'cloud_gate.conf',
            'machines=m7a.8xlarge cpu 32, m7a.4xlarge cpu 16\n'
            + 'attempt_allowance_usd=0.02\nlaunch_reply_tries=2\n')
        self.now = float(instant('2026-01-15T01:00:00+00:00'))
        self.book = ledger.CostLedger(self.state)
        self.book.record_inventory(ledger.ResourceInventory(int(self.now) - 1,
            (ledger.PricedResource('fixture-fixed', Decimal(0)),), 'fixture'))
        self.book.observe(ledger.InstanceObservation(int(self.now) - 1, 'stopped', 'fixture'))
        self.fake = FakeGateAws()
        self.folder = self.root / 'attempt'
        self.folder.mkdir()
        _ = (self.folder / 'source.bundle').write_bytes(b'private bundle')
        _ = fixture_pack(self.state)
        self.request = fixture_request(self.now)
        cloud_gate.save(self.folder / 'request.json', self.request)
        self.deployment = fixture_deployment()
        self.fake.result = self.result()

    def record_gate_startup(self, seconds: float = 60) -> None:
        import sqlite3
        started = self.now - 120
        cloud_gate.append_launch(self.state, {'attempt': 'startup-history', 'result': 'launched',
            'time': started - seconds, 'region': 'fixture-region', 'instance_type': 'm7a.8xlarge', 'mode': 'gate'},
            gate_job=GATE_JOB_NOT_RECORDED)
        _ = index.update()
        with closing(sqlite3.connect(index.index_path())) as connection, connection:
            connection.execute('INSERT INTO gate_runs (id, started_at) VALUES (?, ?)',
                ('gate-startup-history', datetime.fromtimestamp(started, UTC).isoformat())).close()

    def test_gate_startup_skips_a_blob_timestamp(self) -> None:
        import sqlite3
        self.record_gate_startup(seconds=90)
        cloud_gate.append_launch(self.state, {'attempt': 'startup-history', 'result': 'launched',
            'time': self.now - 180, 'region': 'fixture-region', 'instance_type': 'm7a.8xlarge', 'mode': 'gate'},
            gate_job=GATE_JOB_NOT_RECORDED)
        cloud_gate.append_launch(self.state, {'attempt': 'bad-startup', 'result': 'launched',
            'time': self.now - 180, 'region': 'fixture-region', 'instance_type': 'm7a.8xlarge', 'mode': 'gate'},
            gate_job=GATE_JOB_NOT_RECORDED)
        with closing(sqlite3.connect(index.index_path())) as connection, connection:
            connection.execute('INSERT INTO gate_runs (id, started_at) VALUES (?, ?)',
                ('gate-bad-startup', b'2026-01-15T00:58:00+00:00')).close()

        self.assertEqual(cloud_gate.gate_startup_seconds(self.state, self.now, 1200), 60)

    def test_gate_keeps_startup_reserve_when_the_journal_grows_during_read(self) -> None:
        self.record_gate_startup()
        override_fixture_settings(self.root / 'cloud_gate.conf', 'machines=m7a.8xlarge cpu 32')
        margin = cloud_gate.settings().number('result_margin_s')
        self.request['expires'] = int(self.now + 400 + 30 + margin + 1)
        cloud_gate.save(self.folder / 'request.json', self.request)
        path = self.book.launch_history_path
        journal = path.stat()
        fstat = os.fstat
        append_pending = False
        appended = {'time': self.now, 'result': 'refused'}

        def history(*_arguments: object) -> gate_record.GateTimeLimit:
            nonlocal append_pending
            store.append_line(path, {'time': self.now - 1, 'result': 'refused'})
            append_pending = True
            return gate_record.GateTimeLimit(800, 2.0)

        def append_before_stat(fd: int) -> os.stat_result:
            nonlocal append_pending
            status = fstat(fd)
            if append_pending and (status.st_dev, status.st_ino) == (journal.st_dev, journal.st_ino):
                append_pending = False
                store.append_line(path, appended)
                return fstat(fd)
            return status

        with (mock.patch.object(gate_record, 'read_time_limit', side_effect=history) as read_history,
              mock.patch.object(os, 'fstat', side_effect=append_before_stat),
              mock.patch.object(ledger, 'gate_launches_newest_first', side_effect=AssertionError('Full journal read'))):
            outcome = self.execute()

        read_history.assert_called_once()
        self.assertFalse(append_pending)
        self.assertEqual(outcome, {'status': gate_dispatch.RUN_WORD_REFUSED,
            'reason': 'The one-box estimate is 400 s plus 121 s of reserve. The box lifetime is 1200 s with 491 s left.'})
        self.assertEqual(self.fake.launches, [])
        self.assertEqual(self.lifetime_stops(), [(f"cloud gate attempt {self.request['attempt']}: launch refused", 20)])
        self.assertEqual(ledger.GateSpendingReader(self.state).read_launch_history().records[-1], appended)

    def reserve_gate_for_ranking(self) -> None:
        reservation = ledger.gate_booking(cloud_gate.settings(), ledger.text(self.request, 'attempt'),
                                          int(self.now), ledger.instant(self.request, 'expires'))
        self.assertIsInstance(self.book.reserve_gate(self.settings, reservation), ledger.GateReserved)

    def test_live_launch_uses_a_zone_refusal_added_during_the_journal_read(self) -> None:
        self.reserve_gate_for_ranking()
        override_fixture_settings(self.root / 'cloud_gate.conf', 'machines=m7a.8xlarge cpu 32')
        refused_at = self.now
        path = self.book.launch_history_path
        store.append_line(path, {'time': self.now - 1, 'result': 'refused'})
        journal = path.stat()
        fstat = os.fstat
        appended = False

        def append_before_stat(fd: int) -> os.stat_result:
            nonlocal appended
            status = fstat(fd)
            if not appended and (status.st_dev, status.st_ino) == (journal.st_dev, journal.st_ino):
                appended = True
                store.append_line(path, {'time': refused_at, 'result': 'refused',
                    'region': 'fixture-region', 'instance_type': 'm7a.8xlarge', 'availability_zone': 'a',
                    'error_code': 'InsufficientInstanceCapacity'})
                return fstat(fd)
            return status

        with mock.patch.object(os, 'fstat', side_effect=append_before_stat):
            outcome = self.execute()

        self.assertTrue(appended)
        self.assertEqual(outcome['status'], 'complete')
        launch, = self.fake.launches
        self.assertEqual(launch['NetworkInterfaces'], [{'DeviceIndex': 0, 'SubnetId': 'fixture-b',
            'Groups': ['fixture-group'], 'AssociatePublicIpAddress': True}])
        saved = cloud_gate.read(self.folder / 'launch.json')
        self.assertEqual([variant['zone'] for variant in ledger.rows(saved, 'variants')], ['b', 'a'])
        launched, = (row for row in self.book.launches() if row.get('result') == 'launched')
        seconds = cloud_gate.settings().whole('capacity_pause.initial_seconds')
        self.assertEqual((launched['cheapest_zone'], launched['availability_zone']), ('a', 'b'))
        self.assertEqual(launched['skipped_capacity_pauses'], [{'region': 'fixture-region', 'instance_type': 'm7a.8xlarge',
            'availability_zone': 'a', 'pause_seconds': seconds, 'pause_ends_at': refused_at + seconds}])

    def test_gate_ranking_refuses_a_replaced_or_shorter_journal(self) -> None:
        path = self.book.launch_history_path
        fstat = os.fstat

        for change in ('replace', 'shrink'):
            with self.subTest(change=change):
                self.request['attempt'] = f'attempt-{change}'
                cloud_gate.save(self.folder / 'request.json', self.request)
                self.reserve_gate_for_ranking()
                store.append_line(path, {'time': self.now, 'result': 'refused'})
                journal = path.stat()
                changed = False

                def change_before_stat(fd: int) -> os.stat_result:
                    nonlocal changed
                    status = fstat(fd)
                    if not changed and (status.st_dev, status.st_ino) == (journal.st_dev, journal.st_ino):
                        changed = True
                        if change == 'replace':
                            replacement = path.with_suffix('.replacement')
                            store.append_line(replacement, {'time': self.now, 'result': 'refused', 'attempt': 'other'})
                            _ = replacement.replace(path)
                        else:
                            _ = path.write_bytes(b'')
                        return fstat(fd)
                    return status

                with mock.patch.object(os, 'fstat', side_effect=change_before_stat):
                    outcome = self.execute()

                self.assertEqual(outcome, {'status': 'fallback',
                    'reason': 'cloud-gate-launches.jsonl changed during the spending check'})
                self.assertEqual(self.fake.launches, [])

    def test_gate_stops_ranking_at_expiry_when_every_read_grows_the_journal(self) -> None:
        expires = ledger.instant(self.request, 'expires')
        self.reserve_gate_for_ranking()
        path = self.book.launch_history_path
        store.append_line(path, {'time': self.now, 'result': 'refused'})
        journal = path.stat()
        fstat = os.fstat
        read_times: list[float] = []

        def append_before_stat(fd: int) -> os.stat_result:
            status = fstat(fd)
            if (self.now < expires and (status.st_dev, status.st_ino) == (journal.st_dev, journal.st_ino)
                    and (fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE) == os.O_RDONLY):
                read_times.append(self.now)
                self.now = expires - 1 if len(read_times) == 1 else expires
                store.append_line(path, {'time': self.now, 'result': 'refused'})
                return fstat(fd)
            return status

        started = self.now
        with mock.patch.object(os, 'fstat', side_effect=append_before_stat):
            outcome = self.execute()

        self.assertEqual(read_times, [started, expires - 1])
        self.assertEqual(outcome, {'status': 'fallback',
            'reason': 'cloud-gate-launches.jsonl changed during the spending check'})
        self.assertEqual(self.fake.launches, [])

    def test_gate_startup_skips_rows_that_spending_rejects(self) -> None:
        self.record_gate_startup()
        path = self.book.launch_history_path
        content = path.read_bytes()
        reader = ledger.GateSpendingReader(self.state)
        for damaged in (b'{\n', b'[]\n', b'\xff\n', b'{"time":"broken","result":"launched"}\n'):
            with self.subTest(damaged=damaged):
                _ = path.write_bytes(content)
                _ = reader.read_snapshot()
                with path.open('ab') as stream:
                    _ = stream.write(damaged)
                self.assertEqual(cloud_gate.gate_startup_seconds(self.state, self.now, 1200), 60)
                with self.assertRaises(ledger.LedgerUnavailable):
                    _ = reader.read_snapshot()

    def test_gate_skips_variants_that_do_not_fit_and_launches_the_next(self) -> None:
        self.record_gate_startup()
        started = self.now
        self.request['expires'] = int(started + 420)
        override_fixture_settings(self.root / 'cloud_gate.conf',
            'machines=m7a.16xlarge cpu 64, m7a.8xlarge cpu 32, m7a.4xlarge cpu 16')
        self.request['retry_launch'] = {'variant': 0, 'variants': [
            dict(region='fixture-region', instance_type=f'm7a.{size}xlarge', subnet_id='fixture-a', zone='a')
            for size in (16, 8, 4)]}
        cloud_gate.save(self.folder / 'request.json', self.request)
        history_limits = {64: 1200, 32: 580, 16: 400}

        def history(vcpus: int, *_arguments: object) -> gate_record.GateTimeLimit:
            return gate_record.GateTimeLimit(history_limits[vcpus], 2.0)

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'export-credentials' in arguments and self.now == started:
                self.advance(30)
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        with mock.patch.object(gate_record, 'read_time_limit', side_effect=history) as read_history:
            self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')
        self.assertEqual(read_history.call_args_list,
                         [mock.call(vcpus, self.request['modules'], vcpus, False) for vcpus in (64, 32, 16)])
        self.assertEqual([row['InstanceType'] for row in self.fake.launches], ['m7a.4xlarge'])
        saved = cloud_gate.read(self.folder / 'launch.json')
        self.assertEqual(saved['variant'], 2)
        self.assertEqual(ledger.rows(saved, 'dropped_offers'), tuple(
            {'region': 'fixture-region', 'instance_type': f'm7a.{size}xlarge', 'zone': 'a', 'reason': 'launch_deadline'}
            for size in (16, 8)))
        launched, = (row for row in self.book.launches() if row.get('attempt') == 'attempt' and row['result'] == 'launched')
        self.assertEqual(launched['dropped_offers'], saved['dropped_offers'])

    def test_gate_stops_when_a_history_read_crosses_request_expiry(self) -> None:
        started = self.now
        self.request['retry_launch'] = {'variant': 0, 'variants': [
            dict(region='fixture-region', instance_type=f'm7a.{size}xlarge', subnet_id='fixture-a', zone='a')
            for size in (8, 4)]}
        cloud_gate.save(self.folder / 'request.json', self.request)

        def history(vcpus: int, *_arguments: object) -> gate_record.GateTimeLimit:
            self.advance(1201 if vcpus == 32 else 175)
            return gate_record.GateTimeLimit(200, 2.0)

        with (mock.patch.object(gate_record, 'read_time_limit', side_effect=history) as read_history,
              mock.patch.object(cloud_gate, 'gate_startup_seconds') as read_startup):
            outcome = self.execute()

        self.assertEqual(outcome, {'status': 'fallback', 'reason': 'The gate request expired before launch'})
        read_history.assert_called_once_with(32, self.request['modules'], 32, False)
        read_startup.assert_not_called()
        self.assertEqual(self.now, started + 1201)
        self.assertEqual(self.fake.launches, [])
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent(int(self.now)))

    def test_refusal_wait_leaves_no_time_for_another_launch(self) -> None:
        self.record_gate_startup()
        regional = ledger.rows(self.deployment, 'regions')[0]
        self.deployment['regions'] = [regional, {**regional, 'region': 'fixture-other-region'}]
        self.fake.refusals = ['An error occurred (MaxSpotInstanceCountExceeded)']

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'run-instances' in arguments:
                self.advance(800)
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        with (mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.GateTimeLimit(889, 2.0)) as history,
              redirect_stdout(StringIO())):
            outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(history.call_args_list,
                         [mock.call(vcpus, self.request['modules'], vcpus, False) for vcpus in (32, 16)])
        self.assertEqual(outcome, {'status': 'fallback', 'reason': 'The gate request expired before launch'})
        self.assertEqual(len(self.fake.launches), 1)
        self.assertNotIn('arguments', cloud_gate.read(self.folder / 'launch.json'))
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent(int(self.now)))

    def test_gate_launches_when_the_expected_run_and_startup_fit(self) -> None:
        self.record_gate_startup()
        margin = cloud_gate.settings().number('result_margin_s')
        self.request['expires'] = int(self.now + 400 + 60 + margin + 1)
        cloud_gate.save(self.folder / 'request.json', self.request)
        with mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.GateTimeLimit(800, 2.0)):
            self.assertEqual(self.execute()['status'], 'complete')
        self.assertEqual(len(self.fake.launches), 1)
        self.assertEqual(cloud_gate.read(self.folder / 'launch.json')['gate_time_limit_s'], 800)

    def test_admission_uses_the_slowest_recent_pass_for_each_module(self) -> None:
        override_fixture_settings(self.root / 'test_times.conf', 'slowest.claude_commands.runs=5')
        _ = index.update()
        modules = [f'test_{number}.py' for number in range(3)]
        samples = [(2, 0, 1000), (2, 0, 11), (2, 0, 16), (2, 0, 12), (2, 0, 13), (2, 0, 14),
                   (4, 0, 1000), (2, 1, 1000)]
        with closing(sqlite3.connect(index.index_path())) as connection, connection:
            for number, (vcpus, status, seconds) in enumerate(samples):
                run_id = f'run-{number}'
                connection.execute('INSERT INTO gate_runs (id, vcpus, status, aborted, selection) VALUES (?, ?, ?, 0, ?)',
                                   (run_id, vcpus, status, 'full')).close()
                connection.executemany('''INSERT INTO gate_modules
                    (run_id, started_at, suite, module, attempt, restart, wall_s, status) VALUES (?, ?, ?, ?, 1, ?, ?, 0)''',
                    [(run_id, f'2026-01-0{number + 1}', 'fixture', module, '', seconds) for module in modules]).close()
        selected = [f'scripts/fixture/{module}' for module in modules]
        times = cloud_gate.slow_module_seconds([*selected, 'scripts/fixture/test_missing.py'], 2)
        self.assertEqual(times, dict.fromkeys(selected, 16))
        self.assertEqual(cloud_gate.module_run_estimate(list(times.values()), 2, 1), 24)
        self.assertEqual(cloud_gate.module_run_estimate([times[selected[0]]], 2, 1.25), 20)

    def _launch_with_full_history(self, step: str, remaining: int) -> str | cloud_gate.CloudDeclined:
        affected = step == 'test-affected'
        self.configure_gate('machines=c7a.4xlarge cpu 16' if affected else 'machines=c7a.4xlarge cpu 16, c7a.8xlarge cpu 32')
        override_fixture_settings(self.root / 'test_times.conf', 'slowest.claude_commands.runs=5')
        self.fake.spot_history['fixture-region'] = [
            dict(InstanceType=size, AvailabilityZone='a', SpotPrice=price,
                 Timestamp=datetime.fromtimestamp(self.now, UTC).isoformat())
            for size, price in (('c7a.4xlarge', '0.13'), ('c7a.8xlarge', '0.29'))]
        modules = [f'test_{number}.py' for number in range(1173)]
        selected = [f'scripts/fixture/{module}' for module in (modules[:733] if affected else modules)]
        self.request.update(mode='test-affected' if affected else 'gate', full=False, modules=selected,
                            expires=int(self.now) + remaining,
                            gate_job={'kind': 'StepJob', 'step': step, 'unit': '', 'branch': '', 'modules': 0})
        cloud_gate.save(self.folder / 'request.json', self.request)
        self.record_gate_startup(46.276)
        # Distribute the peaks across the runs. The 733 selected modules total about 20,096 seconds.
        def peak(position: int) -> float:
            if not affected:
                return 19.1
            if position == 0:
                return 363.3
            return 26.958 if position < 733 else 4.69

        with closing(sqlite3.connect(index.index_path())) as connection, connection:
            for number, wall in enumerate((972.042, 974.714, 980.288, 984.018, 985.780)):
                run_id = f'run-{number}'
                started = f'2026-01-0{number + 1}'
                connection.execute("""INSERT INTO gate_runs
                    (id, src, started_at, vcpus, max_jobs, status, aborted, selection, step, wall_s, modules_run)
                    VALUES (?, 'aws/gate.jsonl', ?, 16, 16, 0, 0, 'full', 'gate', ?, ?)""",
                    (run_id, started, wall, len(modules))).close()
                connection.executemany("""INSERT INTO gate_modules
                    (run_id, started_at, module_started_at, suite, module, attempt, restart, wall_s, status)
                    VALUES (?, ?, ?, 'fixture', ?, 1, '', ?, 0)""",
                    [(run_id, started, started, module, peak(position) if position % 5 == number else min(11.7, peak(position)))
                     for position, module in enumerate(modules)]).close()
        slow = cloud_gate.slow_module_seconds(selected, 16)
        self.assertEqual(len(slow), len(selected))
        self.assertGreater(cloud_gate.module_run_estimate(list(slow.values()), 16, 1.25), 1487)
        self.reserve_gate_for_ranking()
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        return worker.launch(self.folder, self.request, self.deployment)

    def test_full_gate_uses_the_cheaper_box_when_measured_runs_fit(self) -> None:
        self.assertEqual(self._launch_with_full_history('test-all', 1487), 'i-fixture')
        self.assertEqual([row['InstanceType'] for row in self.fake.launches], ['c7a.4xlarge'])

    def test_733_affected_modules_fit_one_measured_box(self) -> None:
        self.assertEqual(self._launch_with_full_history('test-affected', 1487), 'i-fixture')
        self.assertEqual([row['InstanceType'] for row in self.fake.launches], ['c7a.4xlarge'])

    def test_affected_modules_refuse_when_the_measured_time_exceeds_the_budget(self) -> None:
        outcome = self._launch_with_full_history('test-affected', 900)
        assert isinstance(outcome, cloud_gate.CloudDeclined)
        self.assertEqual(outcome.decline_kind, 'run_ends')
        self.assertRegex(outcome.reason, r'The one-box estimate is \d+ s plus 108 s of reserve. The box lifetime is 1200 s with 900 s left.')
        self.assertEqual(self.fake.launches, [])

    def test_gate_fixture_has_estimate_headroom(self) -> None:
        fixture = Path(__file__).with_name('fixtures') / 'cloud_gate.conf'
        self.assertIn('estimate_headroom_percent=25', fixture.read_text(encoding='utf-8').splitlines())

    def test_one_slow_module_launches_in_the_pass_without_headroom(self) -> None:
        self.configure_gate('result_margin_s=218.79')
        module, = cast(list[str], self.request['modules'])
        with (mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.GateTimeLimit(2000, 2.0)),
              mock.patch.object(cloud_gate, 'slow_module_seconds', return_value={module: 900.0}),
              mock.patch.object(cloud_gate, 'gate_startup_seconds', return_value=cloud_gate.GateStartupUnmeasured())):
            outcome = self.execute()

        self.assertEqual(outcome['status'], 'complete')
        self.assertEqual(len(self.fake.launches), 1)

    def test_capacity_refusal_preserves_other_offers_without_headroom(self) -> None:
        for second_seconds, status, sizes in (
            (1000.0, 'fallback', ['m7a.8xlarge']),
            (900.0, 'complete', ['m7a.8xlarge', 'm7a.4xlarge']),
        ):
            with self.subTest(second_seconds=second_seconds):
                fixture = CloudGateTests()
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                fixture.configure_gate('result_margin_s=218.79')
                fixture.fake.spot_history['fixture-region'] = [
                    dict(InstanceType=size, AvailabilityZone='a', SpotPrice=price,
                         Timestamp=datetime.fromtimestamp(fixture.now, UTC).isoformat())
                    for size, price in (('m7a.8xlarge', '0.20'), ('m7a.4xlarge', '0.30'))]
                fixture.fake.refusals = ['InsufficientInstanceCapacity']

                def slow_times(modules: Sequence[str], vcpus: int) -> dict[str, float]:
                    return dict.fromkeys(modules, 700.0 if vcpus == 32 else second_seconds)

                with (mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.GateTimeLimit(2000, 2.0)),
                      mock.patch.object(cloud_gate, 'slow_module_seconds', side_effect=slow_times),
                      mock.patch.object(cloud_gate, 'gate_startup_seconds', return_value=cloud_gate.GateStartupUnmeasured())):
                    outcome = fixture.execute()

                self.assertEqual(outcome['status'], status)
                self.assertEqual([launch['InstanceType'] for launch in fixture.fake.launches], sizes)
                self.assertEqual(cloud_gate.read(fixture.folder / 'launch.json')['variant'], 1)

    def test_gate_without_a_history_limit_does_not_check_startup(self) -> None:
        self.request['expires'] = int(self.now + 20)
        cloud_gate.save(self.folder / 'request.json', self.request)
        with (mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.NoGateTimeLimit('fixture')),
              mock.patch.object(cloud_gate, 'gate_startup_seconds', side_effect=AssertionError('Startup history read')),
              redirect_stdout(StringIO())):
            self.assertEqual(self.execute()['status'], 'complete')
        self.assertEqual(len(self.fake.launches), 1)
        self.assertEqual(cloud_gate.read(self.folder / 'launch.json')['gate_time_limit_s'], 0)

    def worker_at_the_daily_limit(self, words: str | None) -> dict[str, object]:
        """Run the worker at a reached daily limit, with nate's words in the request or none."""
        numeric_settings(self.settings, {'daily_limit_usd': '0.01'})
        if words is not None:
            self.request[OUTSIDE_DAILY_LIMIT] = words
        cloud_gate.save(self.folder / 'request.json', self.request)
        with (mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.NoGateTimeLimit('fixture')),
              redirect_stdout(StringIO())):
            return self.execute()

    def test_worker_refuses_a_counted_run_at_the_daily_limit(self) -> None:
        self.assertEqual(self.worker_at_the_daily_limit(None), {'status': 'fallback', 'reason': 'daily_limit'})
        self.assertEqual(self.fake.launches, [])

    def test_worker_books_a_run_outside_the_daily_limit_with_its_words(self) -> None:
        self.assertEqual(self.worker_at_the_daily_limit('run the ten box trials')['status'], 'complete')
        self.assertEqual(len(self.fake.launches), 1)
        booking, = self.book.read_snapshot().gate_reservations
        self.assertEqual(booking.daily_limit, OutsideDailyLimit('run the ten box trials'))

    def test_gate_with_no_startup_measurement_reserves_run_time_and_margins(self) -> None:
        margin = cloud_gate.settings().number('result_margin_s')
        self.request['expires'] = int(self.now + 400 + margin + 1)
        cloud_gate.save(self.folder / 'request.json', self.request)
        with mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.GateTimeLimit(800, 2.0)):
            self.assertEqual(self.execute()['status'], 'complete')
        self.assertEqual(len(self.fake.launches), 1)
        self.assertEqual(cloud_gate.read(self.folder / 'launch.json')['gate_time_limit_s'], 800)

    def test_both_saved_requests_decline_at_the_launch_reply(self) -> None:
        override_fixture_settings(self.root / 'gate.conf', 'gate_time_limit_factor=5.0')
        for name, limit, startup, remaining in (
            ('named-upload', 0.0, 0.0, 1.0),
            ('booking-upload', 500.0, 60.0, 1000.0),
            ('queue-affected', 1866.356, 60.016, 269.194),
            ('verify-affected', 1977.200, 60.024, 222.045),
        ):
            with self.subTest(case=name):
                folder = self.root / name
                folder.mkdir()
                if name != 'named-upload':
                    self.advance(1200)
                expires = int(self.now) + 1200
                request = {**self.request, 'attempt': name, 'source_key': '', 'expires': expires}
                book = self.book
                upload = name in ('named-upload', 'booking-upload')
                if upload:
                    self.fake.commands.clear()
                    staging = self.root / ('staged-' + name)
                    self.book.stage_gate_start(staging, self.settings, int(self.now))
                    _ = fixture_pack(staging)
                    book = ledger.CostLedger(staging)
                    request.update(placement_claim=name)
                    if name == 'named-upload':
                        request.update(named_modules=True)
                    else:
                        saved = ledger.gate_booking(cloud_gate.settings(), name, int(self.now), expires - 600)
                        self.assertIsInstance(book.reserve_gate(self.settings, replace(saved, placement_claim=name)),
                                              ledger.GateReserved)
                cloud_gate.save(folder / 'request.json', request)

                def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
                    if 'put-object' in arguments and upload:
                        self.now = float(expires if name == 'named-upload' else expires - 599)
                    return self.fake(arguments, **options)

                worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 30, execute=transport),
                    book, self.settings, folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
                self.now = expires - remaining
                path = folder / 'outcome.json'
                with (mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.GateTimeLimit(limit, 5.0)),
                      mock.patch.object(cloud_gate, 'gate_startup_seconds', return_value=startup)):
                    outcome = worker.execute(folder, request, self.deployment, outcome_path=path)
                if upload:
                    self.assertEqual(outcome, {'status': 'fallback', 'reason': 'The gate request expired before launch'})
                else:
                    estimate = 374 if name == 'queue-affected' else 396
                    self.assertEqual(outcome, {'status': gate_dispatch.RUN_WORD_REFUSED,
                        'reason': f'The one-box estimate is {estimate} s plus 151 s of reserve. '
                                  + f'The box lifetime is 1200 s with {int(remaining)} s left.'})
                self.assertCountEqual(ledger.rows(cloud_gate.read(path), 'dropped_offers'), [
                    {'region': 'fixture-region', 'instance_type': size, 'zone': zone, 'reason': 'launch_deadline'}
                    for size in ('m7a.8xlarge', 'm7a.4xlarge') for zone in ('a', 'b')])
                if upload:
                    self.assertTrue(any('put-object' in command for command in self.fake.commands))
                    self.assertEqual(book.read_open_gate_evidence().gate_reservations, [])
                    self.assertNotIn('arguments', cloud_gate.read(folder / 'launch.json'))
                booking = next(row for row in book.read_snapshot().gate_reservations if row.attempt == name)
                if name == 'booking-upload':
                    self.assertLess(booking.expires, self.now)
                    self.assertLess(self.now, expires)
                self.assertEqual(booking.state, ledger.GateAbsent(int(self.now)))
        self.assertEqual(self.fake.launches, [])

    def test_gate_reads_history_once_for_several_tries_of_each_vcpu_count(self) -> None:
        self.record_gate_startup()
        variants = [dict(region='fixture-region', instance_type=f'm7a.{size}xlarge', subnet_id=f'fixture-{zone}', zone=zone)
                    for size in (8, 4) for zone in ('a', 'b')]
        self.request['retry_launch'] = {'variant': 0, 'variants': variants}
        self.fake.refusals = ['InsufficientInstanceCapacity'] * 3

        with mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.GateTimeLimit(200, 2.0)) as history:
            self.assertEqual(self.execute()['status'], 'complete')

        self.assertEqual([launch['InstanceType'] for launch in self.fake.launches],
                         ['m7a.8xlarge', 'm7a.8xlarge', 'm7a.4xlarge', 'm7a.4xlarge'])
        self.assertEqual(history.call_args_list, [mock.call(32, self.request['modules'], 32, False),
                                                  mock.call(16, self.request['modules'], 16, False)])

    def test_absolute_expiry_stops_an_uncertain_retry_and_keeps_its_booking(self) -> None:
        self.record_gate_startup()
        self.fake.refusals = ['An error occurred (InternalFailure)']

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            reply = self.fake(arguments, **options)
            if 'run-instances' in arguments:
                self.advance(1200)
            return reply

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        path = self.folder / 'outcome.json'
        with (mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.NoGateTimeLimit('fixture')),
              redirect_stdout(StringIO())):
            outcome = worker.execute(self.folder, self.request, self.deployment, outcome_path=path)
        self.assertEqual(outcome, {'status': 'fallback', 'reason': 'The gate request expired before launch'})
        self.assertEqual(len(self.fake.launches), 1)
        self.assertIn('arguments', cloud_gate.read(self.folder / 'launch.json'))
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)
        saved = cloud_gate.read(path)
        self.assertEqual(saved['dropped_offers'], [])
        self.assertEqual(saved['launch_unknown'], {'region': 'fixture-region', 'instance_type': 'm7a.8xlarge', 'zone': 'a'})

    def test_short_window_stops_an_uncertain_retry_and_keeps_its_booking(self) -> None:
        self.record_gate_startup()
        self.fake.refusals = ['An error occurred (InternalFailure)']

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            reply = self.fake(arguments, **options)
            if 'run-instances' in arguments:
                self.advance(800)
            return reply

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        path = self.folder / 'outcome.json'
        with (mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.GateTimeLimit(889, 2.0)),
              redirect_stdout(StringIO())):
            outcome = worker.execute(self.folder, self.request, self.deployment, outcome_path=path)
        self.assertEqual(outcome, {'status': 'fallback', 'reason': 'The gate request expired before launch'})
        self.assertEqual(len(self.fake.launches), 1)
        self.assertIn('arguments', cloud_gate.read(self.folder / 'launch.json'))
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)
        saved = cloud_gate.read(path)
        self.assertEqual(saved['dropped_offers'], [])
        self.assertEqual(saved['launch_unknown'], {'region': 'fixture-region', 'instance_type': 'm7a.8xlarge', 'zone': 'a'})

    def test_time_limit_requires_a_complete_result_and_ends_the_box(self) -> None:
        import sqlite3
        self.record_gate_startup()
        journal = self.book.launch_history_path
        startup_history = journal.read_bytes()
        with closing(sqlite3.connect(index.index_path())) as connection, connection:
            connection.execute("""INSERT INTO gate_runs
                (id, started_at, step, vcpus, max_jobs, status, aborted, selection, wall_s, modules_run)
                VALUES ('normal', '2026-01-01', 'gate', 32, 32, 0, 0, 'full', 7, 1)""").close()
        modules = ['scripts/fixture/test_ok.py', 'scripts/fixture/nested/test_busy.py']
        log = ('Runner: 2 modules, whole machine, 32 CPUs\n'
               'Starting module: fixture/test_ok.py\n'
               '--- fixture/test_ok.py exit=1 ---\n'
               'Traceback (most recent call last):\nAssertionError: fixture red\n'
               '--- end module failure ---\n'
               'fixture/test_ok.py exit=1 seconds=0.50\n'
               'Starting module: fixture/nested/test_busy.py\n')
        config = self.root / 'cloud_gate.conf'
        for attempt in ('time-limit', 'result-timeout', 'spot-deadline', 'list-timeout', 'spot-list-timeout',
                        'spot-during-list', 'spot-boot-log-timeout', 'ec2-recovered', 'double-jobs'):
            with self.subTest(attempt=attempt):
                if attempt == 'double-jobs':
                    override_fixture_settings(self.root / 'gate.conf', 'whole_machine_jobs_per_cpu=2.0')
                    with closing(sqlite3.connect(index.index_path())) as connection, connection:
                        connection.execute("UPDATE gate_runs SET wall_s = 100 WHERE id = 'normal'").close()
                        connection.execute('''INSERT INTO gate_runs
                            (id, started_at, step, vcpus, max_jobs, status, aborted, selection, wall_s, modules_run)
                            VALUES ('double', '2026-01-01', 'gate', 32, 64, 0, 0, 'full', 7, 1)''').close()
                _ = journal.write_bytes(startup_history)
                folder = self.root / attempt
                folder.mkdir()
                request = {**self.request, 'attempt': attempt, 'modules': modules, 'source_key': ''}
                cloud_gate.save(folder / 'request.json', request)
                fake = FakeGateAws()
                fake.has_result = False
                fake.log = log
                if attempt == 'result-timeout':
                    fake.log = ('Runner: 2 modules, whole machine, 32 CPUs\n'
                                'fixture/test_ok.py exit=0 seconds=0.50\n'
                                'fixture/nested/test_busy.py exit=0 seconds=0.50\n')
                stopped = attempt in ('spot-deadline', 'spot-list-timeout', 'spot-boot-log-timeout')
                started = self.now
                poll_s = {'spot-during-list': '13', 'ec2-recovered': '3'}.get(attempt, '15')
                numeric_settings(config, {'result_poll_s': poll_s, 'observe_outage_s': '10', 'result_margin_s': '10'})
                if attempt == 'ec2-recovered':
                    _ = config.write_text(re.sub(r'(?m)^instance_check_s=.*$', 'instance_check_s=3', config.read_text()))

                def advance_to_deadline(seconds: float) -> None:
                    if stopped:
                        self.advance(1)
                        fake.state = 'shutting-down'
                        fake.state_reason = {'Code': 'Server.SpotInstanceTermination'}
                        seconds -= 1
                    self.advance(seconds)
                    if attempt == 'spot-list-timeout' or (attempt in ('list-timeout', 'ec2-recovered')
                                                          and self.now - started >= 24):
                        fake.read_timeouts = ['list-objects-v2']
                    if attempt == 'result-timeout' and self.now - started >= 24:
                        fake.has_result = True
                        fake.read_timeouts = ['get-object']
                    if attempt == 'spot-boot-log-timeout':
                        fake.log += 'fixture boot failed\n'
                        fake.boot_error = 'fixture boot failed'
                    if attempt == 'ec2-recovered' and self.now - started < 15:
                        fake.describe_errors = [AwsUnavailable('Could not connect to the endpoint')]

                def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
                    if (attempt == 'spot-boot-log-timeout' and self.now > started and 'get-object' in arguments
                            and arguments[arguments.index('--key') + 1].endswith('/gate.log')):
                        fake.read_timeouts = ['get-object']
                    reply = fake(arguments, **options)
                    if 'list-objects-v2' in arguments:
                        elapsed = self.now - started
                        if attempt == 'spot-during-list' and elapsed == 13:
                            self.advance(2)
                            fake.state = 'shutting-down'
                            fake.state_reason = {'Code': 'Server.SpotInstanceTermination'}
                        if attempt == 'ec2-recovered' and elapsed == 15:
                            self.assertIn('describe-instances', fake.commands[-2])
                            return subprocess.CompletedProcess(list(arguments), 255, '', 'Could not connect to the endpoint')
                    return reply

                worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=transport),
                    self.book, self.settings, folder / 'reservation.cgroup', clock=lambda: self.now, pause=advance_to_deadline)
                with (mock.patch.object(time, 'monotonic', side_effect=lambda: self.now),
                      mock.patch.object(limit_stops, 'save_stop', wraps=limit_stops.save_stop) as stop,
                      redirect_stdout(StringIO()) as output):
                    outcome = worker.execute(folder, request, self.deployment)
                self.assertTrue(fake.terminated)
                self.assertFalse(fake.read_timeouts)
                self.assertEqual(sum('list-objects-v2' in command for command in fake.commands),
                                 9 if attempt == 'ec2-recovered' else 2 if stopped else 3)
                if attempt == 'spot-boot-log-timeout':
                    stop.assert_not_called()
                    self.assertEqual(outcome, {'status': 'box-failed', 'reason': 'fixture boot failed'})
                    downloads = [command[command.index('--key') + 1].rsplit('/', 1)[-1]
                                 for command in fake.commands if 'get-object' in command]
                    self.assertEqual(downloads, ['gate.log', 'boot-error.json', 'gate.log'])
                    continue
                if stopped or attempt == 'spot-during-list':
                    stop.assert_not_called()
                    self.assertEqual(outcome, {
                        'status': 'interrupted', 'interruption_code': 'Server.SpotInstanceTermination',
                        'reason': 'The instance stopped without a final result (Server.SpotInstanceTermination)'})
                    self.assertFalse((folder / cloud_gate.RESULT_FILE).exists())
                    continue
                if attempt == 'ec2-recovered':
                    self.assertEqual(output.getvalue().count('Cloud gate poll skipped:'), 5)
                self.assertEqual(outcome['status'], 'machine-lost')
                if attempt in ('list-timeout', 'result-timeout', 'ec2-recovered'):
                    self.assertEqual(outcome['reason'], 'Artifact transfer failed at the gate deadline')
                    stop.assert_not_called()
                else:
                    self.assertEqual(outcome['reason'], 'The gate reached its time limit without a complete result')
                    stop.assert_called_once_with(limit_stops.ConfigLimit('gate', 'gate_time_limit_factor'), 2.0, 'gate commit')
                self.assertEqual((folder / 'gate.log').read_text(), fake.log)
                self.assertFalse((folder / cloud_gate.RESULT_FILE).exists())
                self.assertFalse((folder / 'outcome.json').exists())

    def test_failed_stop_records_allow_the_next_gate_to_finish(self) -> None:
        blocked = self.root / 'state-home' / Path(limit_stops.RECORD_NAME).parent
        blocked.parent.mkdir(exist_ok=True)
        _ = blocked.write_text('not a folder')
        errors = StringIO()
        errors.close()
        numeric_settings(self.root / 'cloud_gate.conf', {'result_margin_s': '10'})
        for kind, limit, reason in (
            ('history', 'gate.conf gate_time_limit_factor', 'The gate reached its time limit without a complete result'),
            ('lifetime', 'cloud_gate.conf lifetime_minutes', 'The instance expired without a final result'),
        ):
            for writable in (False, True):
                attempt = kind + ('-saved' if writable else '-blocked')
                state = self.root / attempt / 'state' if writable else blocked.parent
                folder = self.root / attempt
                folder.mkdir()
                request = {**self.request, 'attempt': attempt, 'source_key': '', 'expires': int(self.now) + 60}
                cloud_gate.save(folder / 'request.json', request)
                fake = FakeGateAws()
                fake.has_result = False
                fake.log = 'Runner: 1 module, whole machine, 32 CPUs\n'
                history = gate_record.GateTimeLimit(7, 2.0) if kind == 'history' else gate_record.NoGateTimeLimit('fixture')
                worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=fake),
                    self.book, self.settings, folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
                with (mock.patch.dict(os.environ, {'XDG_STATE_HOME': str(state)}),
                      mock.patch.object(time, 'monotonic', side_effect=lambda: self.now),
                      mock.patch.object(gate_record, 'read_time_limit', return_value=history),
                      mock.patch.object(cloud_gate, 'alert_gate_fault') as alert,
                      redirect_stdout(StringIO()), redirect_stderr(errors)):
                    outcome = worker.execute(folder, request, self.deployment)
                self.assertEqual(outcome, {'status': 'machine-lost', 'reason': reason})
                self.assertTrue(fake.terminated)
                if writable:
                    alert.assert_not_called()
                    saved = ledger.mapping(cast(object, json.loads((state / limit_stops.RECORD_NAME).read_text())))
                    self.assertEqual(saved['limit'], limit)
                    continue
                alert.assert_called_once()
                key, message = cast(tuple[str, str], alert.call_args.args)
                self.assertIn(attempt, key)
                self.assertIn(attempt, message)
                self.assertIn(limit, message)
                self.assertIn(str(blocked), message)
        with redirect_stdout(StringIO()):
            self.assertEqual(self.execute()['status'], 'complete')

    def test_a_box_that_expires_without_a_result_writes_an_expired_row(self) -> None:
        folder = self.root / 'expires'
        folder.mkdir()
        request = {**self.request, 'attempt': 'expires', 'source_key': '', 'expires': int(self.now) + 60}
        cloud_gate.save(folder / 'request.json', request)
        fake = FakeGateAws()
        fake.has_result = False
        fake.log = 'Runner: 1 module, whole machine, 32 CPUs\n'
        worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=fake),
            self.book, self.settings, folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        with mock.patch.object(time, 'monotonic', side_effect=lambda: self.now), redirect_stdout(StringIO()):
            outcome = worker.execute(folder, request, self.deployment)
        self.assertEqual(outcome, {'status': 'machine-lost', 'reason': 'The instance expired without a final result'})
        self.assertEqual(self.lifetime_stops(), [('cloud gate attempt expires: box stopped without a final result', 20)])
        rows = [ledger.mapping(cast(object, json.loads(line)))
                for line in (self.state / 'cloud-gate-launches.jsonl').read_text().splitlines()]
        launched, expired = (next(row for row in rows if row['result'] == result) for result in ('launched', 'expired'))
        self.assertEqual((expired['attempt'], expired['instance_type']), ('expires', launched['instance_type']))
        self.assertGreaterEqual(float(str(expired['time'])), ledger.instant(request, 'expires'))

    def test_final_poll_keeps_a_verdict_uploaded_before_box_expiry(self) -> None:
        folder = self.root / 'expiry-result'
        folder.mkdir()
        expires = int(self.now) + 60
        upload_at = expires - 1
        request = {**self.request, 'attempt': folder.name, 'source_key': '', 'expires': expires}
        fake = FakeGateAws()
        fake.has_result = False
        fake.log = 'Runner: 1 module, whole machine, 32 CPUs\n'
        fake.result = {**self.result(), 'attempt': folder.name}
        ledger.mapping(fake.result['record'])['id'] = 'gate-' + folder.name
        numeric_settings(self.root / 'cloud_gate.conf', {'result_poll_s': '11'})
        artifact_reads: list[float] = []

        def advance(seconds: float) -> None:
            if self.now < upload_at <= self.now + seconds:
                self.assertFalse(fake.terminated)
                fake.has_result = True
            self.advance(seconds)

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'list-objects-v2' in arguments:
                artifact_reads.append(self.now)
            return fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=transport),
            self.book, self.settings, folder / 'reservation.cgroup', clock=lambda: self.now, pause=advance)
        with mock.patch.object(time, 'monotonic', side_effect=lambda: self.now), redirect_stdout(StringIO()):
            outcome = worker.execute(folder, request, self.deployment)
        self.assertLess(artifact_reads[-2], upload_at)
        self.assertEqual([at for at in artifact_reads if at >= expires], [expires + 6])
        self.assertTrue(fake.terminated)
        self.assertEqual(outcome['status'], 'complete')
        result = cloud_gate_run.outcome_result(folder, outcome)
        cloud_gate.validate_result(result, request)
        self.assertTrue(gate_box.decode_run(result['gate']).passed)
        self.assertEqual(self.lifetime_stops(), [])

    def test_slow_result_and_changed_log_each_get_a_full_timeout_at_expiry(self) -> None:
        self.fake.has_result = False
        available = 0
        finished: dict[threading.Thread, int] = {}
        connection = threading.Lock()

        def expire(_seconds: float) -> None:
            self.now = ledger.instant(self.request, 'expires')
            self.fake.has_result = True
            self.fake.log += 'Final output\n'

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            nonlocal available
            if self.fake.has_result and 'get-object' in arguments:
                key = arguments[arguments.index('--key') + 1]
                # Each caller starts at expiry. Only the connection can serve one read at a time.
                caller = threading.current_thread()
                with connection:
                    start = finished.get(caller, 0)
                    available = max(start, available) + (25 if key.endswith('/gate.log') else 8)
                    if available - start > 30:
                        raise subprocess.TimeoutExpired('get-object', 30)
                    finished[caller] = available
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 30, execute=transport),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=expire)
        outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['status'], 'complete', outcome.get('reason'))
        self.assertEqual(cloud_gate_run.outcome_result(self.folder, outcome), self.fake.result)
        self.assertEqual((self.folder / 'gate.log').read_text(), self.fake.log)
        self.assertEqual(available, 33)

    def test_result_upload_can_finish_after_the_guest_time_limit(self) -> None:
        attempt = 'late-result'
        folder = self.root / attempt
        folder.mkdir()
        request = {**self.request, 'attempt': attempt, 'source_key': ''}
        fake = FakeGateAws()
        fake.has_result = False
        fake.log = 'Runner: 1 module, whole machine, 32 CPUs\n'
        fake.result = {**self.result(124), 'attempt': attempt, 'history_limit_stopped': True}
        ledger.mapping(fake.result['record'])['id'] = 'gate-' + attempt
        ledger.mapping(fake.result['gate'])['time_limit_report'] = 'time limit: fixture/test_ok.py'
        guest_limit = 2
        started = self.now
        numeric_settings(self.root / 'cloud_gate.conf', {'result_poll_s': '3', 'result_margin_s': '10'})
        _ = write_config_fixture(self.root / 'build_targets.conf', f'{target_config.UNREACHABLE_WAIT_KEY}=4\n')

        def upload(seconds: float) -> None:
            self.advance(seconds)
            self.assertFalse(fake.terminated)
            fake.has_result = self.now >= started + 9

        worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=fake),
            self.book, self.settings, folder / 'reservation.cgroup', clock=lambda: self.now, pause=upload)
        with (mock.patch.object(time, 'monotonic', side_effect=lambda: self.now),
              mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.GateTimeLimit(guest_limit, 2.0)),
              mock.patch.object(limit_stops, 'save_stop', wraps=limit_stops.save_stop) as stop, redirect_stdout(StringIO())):
            outcome = worker.execute(folder, request, self.deployment)
        self.assertEqual(self.now - started, 9)
        self.assertTrue(fake.terminated)
        self.assertEqual(outcome['status'], 'complete')
        result = cloud_gate_run.outcome_result(folder, outcome)
        cloud_gate.validate_result(result, request)
        self.assertEqual(gate_box.decode_run(result['gate']).jobs[0].returncode, 124)
        stop.assert_called_once_with(limit_stops.ConfigLimit('gate', 'gate_time_limit_factor'), 2.0, 'gate commit')

    def test_final_listing_retries_503_at_expiry(self) -> None:
        def expire(_seconds: float) -> None:
            self.now = ledger.instant(self.request, 'expires')

        worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 2, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=expire)
        worker.artifacts = Reader(worker.api, worker.artifacts.credentials)
        listing = b'<ListBucketResult><Contents><Key>artifacts/attempt/result.json</Key><ETag>1</ETag></Contents></ListBucketResult>'
        replies = [S3Reply(200, b'<ListBucketResult/>'), S3Reply(503, b''), S3Reply(200, listing),
                   S3Reply(200, json.dumps(self.fake.result).encode()), S3Reply(200, b'complete')]
        connection = mock.Mock(host='fixture-bucket.s3.fixture-region.amazonaws.com', getresponse=mock.Mock(side_effect=replies))
        with mock.patch.object(s3_presign, 'HTTPSConnection', return_value=connection):
            outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['status'], 'complete', outcome.get('reason'))
        self.assertEqual(cloud_gate_run.outcome_result(self.folder, outcome), self.fake.result)

    def test_finished_result_wins_when_polling_crosses_the_time_limit(self) -> None:
        import sqlite3
        self.record_gate_startup()
        journal = self.book.launch_history_path
        startup_history = journal.read_bytes()
        with closing(sqlite3.connect(index.index_path())) as connection, connection:
            connection.execute("""INSERT INTO gate_runs
                (id, started_at, step, vcpus, max_jobs, status, aborted, selection, wall_s, modules_run)
                VALUES ('normal', '2026-01-01', 'gate', 32, 32, 0, 0, 'full', 1, 1)""").close()
        for arrival in ('before-poll', 'during-final-log', 'both-changed', 'at-stop', 'at-stop-log-timeout', 'ec2-timeout', 'at-deadline',
                        'ec2-outage-limit', 'boot-and-result', 'box-lifetime', 'rounded-lifetime', 'box-time-limit'):
            with self.subTest(arrival=arrival):
                _ = journal.write_bytes(startup_history)
                folder = self.root / arrival
                folder.mkdir()
                request = {**self.request, 'attempt': arrival, 'source_key': '', 'expires': int(self.now) + 1200}
                cloud_gate.save(folder / 'request.json', request)
                fake = FakeGateAws()
                fake.has_result = False
                fake.log = 'Runner: 1 modules, whole machine, 32 CPUs\nStarting module: fixture/test_ok.py\n'
                box_stopped = arrival in ('box-lifetime', 'rounded-lifetime', 'box-time-limit')
                fake.result = {**self.result(124 if box_stopped else 0), 'attempt': arrival}
                ledger.mapping(fake.result['record'])['id'] = 'gate-' + arrival
                if box_stopped:
                    limit = {'box-lifetime': 1, 'rounded-lifetime': 1.999999, 'box-time-limit': 2}[arrival]
                    fake.result['history_limit_stopped'] = arrival == 'box-time-limit'
                    ledger.mapping(fake.result['gate'])['time_limit_report'] = (
                        f'time limit: limit {limit:g} s; elapsed 2.000 s; running modules: fixture/test_ok.py')
                poll_s = 12 if arrival == 'ec2-outage-limit' else 3
                numeric_settings(self.root / 'cloud_gate.conf', {'result_poll_s': str(poll_s), 'observe_outage_s': '10'})
                if arrival == 'ec2-outage-limit':
                    fake.describe_errors = [AwsUnavailable('Could not connect to the endpoint')]
                pauses: list[float] = []

                def result_arrives(seconds: float) -> None:
                    self.advance(seconds)
                    pauses.append(seconds)
                    if arrival in ('during-final-log', 'both-changed'):
                        fake.log += '\nCloud gate: uploading\n\nUTC: 2026-01-15T01:00:03Z\n'
                        fake.has_result = arrival == 'both-changed'
                    if arrival in ('before-poll', 'ec2-timeout', 'ec2-outage-limit', 'boot-and-result'):
                        fake.has_result = True
                    if box_stopped:
                        fake.has_result = True
                    if arrival == 'ec2-timeout':
                        fake.describe_errors = [subprocess.TimeoutExpired('aws ec2 describe-instances', 1)]
                    if arrival == 'ec2-outage-limit':
                        fake.describe_errors = [AwsUnavailable('Could not connect to the endpoint')]
                    if arrival == 'boot-and-result':
                        fake.boot_error = 'fixture boot failed'
                        fake.log += 'fixture boot failed\n'
                    if arrival in ('at-stop', 'at-stop-log-timeout'):
                        fake.state = 'shutting-down'
                        fake.state_reason = {'Code': 'Server.SpotInstanceTermination'}
                    if arrival == 'at-stop-log-timeout':
                        fake.log += 'fixture/test_ok.py exit=0 seconds=1.00\n'

                def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
                    if (arrival == 'at-stop-log-timeout' and pauses and 'get-object' in arguments
                            and arguments[arguments.index('--key') + 1].endswith('/gate.log')
                            and not (folder / cloud_gate.RESULT_FILE).exists()):
                        raise subprocess.TimeoutExpired('aws s3api get-object', 1)
                    reply = fake(arguments, **options)
                    if pauses and arrival == 'during-final-log' and 'get-object' in arguments:
                        fake.has_result = True
                    if pauses and arrival != 'during-final-log' and not fake.terminated and 'describe-instances' in arguments:
                        fake.has_result = True
                    if arrival == 'at-deadline' and fake.has_result and 'list-objects-v2' in arguments:
                        self.now = float(ledger.instant(request, 'expires'))
                    return reply

                worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=transport),
                    self.book, self.settings, folder / 'reservation.cgroup', clock=lambda: self.now, pause=result_arrives)
                read_time_limit = gate_record.read_time_limit

                def read_before_config_edit(vcpus: int, modules: Sequence[str], jobs: int,
                                            targeted: bool) -> gate_record.GateTimeLimit | gate_record.NoGateTimeLimit:
                    budget = read_time_limit(vcpus, modules, jobs, targeted)
                    if arrival == 'box-time-limit':
                        override_fixture_settings(self.root / 'gate.conf', 'gate_time_limit_factor=3')
                    return budget

                with (mock.patch.object(time, 'monotonic', side_effect=lambda: self.now),
                      mock.patch.object(gate_record, 'read_time_limit', side_effect=read_before_config_edit),
                      mock.patch.object(limit_stops, 'save_stop', wraps=limit_stops.save_stop) as stop):
                    outcome = worker.execute(folder, request, self.deployment)
                self.assertEqual(pauses, [poll_s])
                if arrival in ('during-final-log', 'both-changed'):
                    keys = [Path(command[command.index('--key') + 1]).name for command in fake.commands if 'get-object' in command]
                    self.assertCountEqual(keys, ['gate.log', 'gate.log', 'result.json'])
                    if arrival == 'both-changed':
                        self.assertEqual(keys, ['gate.log', 'result.json', 'gate.log'])
                    self.assertEqual((folder / 'gate.log').read_text(), fake.log)
                self.assertFalse(fake.describe_errors)
                self.assertEqual(sum('list-objects-v2' in command for command in fake.commands), 2)
                self.assertTrue(fake.terminated)
                if arrival == 'box-time-limit':
                    stop.assert_called_once_with(limit_stops.ConfigLimit('gate', 'gate_time_limit_factor'), 2.0, 'gate commit')
                elif box_stopped:
                    stop.assert_called_once_with(cloud_gate.LIFETIME_LIMIT, cloud_gate.settings().whole('lifetime_minutes'),
                                                 f'cloud gate attempt {arrival}: box stopped with a final result')
                else:
                    stop.assert_not_called()
                if arrival == 'boot-and-result':
                    self.assertEqual(outcome, {'status': 'box-failed', 'reason': 'fixture boot failed'})
                    self.assertFalse((folder / cloud_gate.RESULT_FILE).exists())
                    self.assertEqual((folder / 'gate.log').read_text(), fake.log)
                    continue
                self.assertEqual(outcome['status'], 'complete')
                result = cloud_gate_run.outcome_result(folder, outcome)
                cloud_gate.validate_result(result, request)
                run = gate_box.decode_run(result['gate'])
                if box_stopped:
                    self.assertFalse(run.passed)
                    self.assertEqual(run.jobs[0].returncode, 124)
                    continue
                self.assertTrue(run.passed, run.time_limit_report)
                self.assertEqual(run.time_limit_report, '')
                if arrival in ('at-stop', 'at-stop-log-timeout'):
                    listing = next(i for i, command in reversed(list(enumerate(fake.commands))) if 'list-objects-v2' in command)
                    self.assertTrue(all('describe-instances' in command for command in fake.commands[listing - 2:listing]))

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def result(self, status: int = 0, *, commit: str = 'commit', tree: str = 'tree') -> dict[str, object]:
        return fixture_result(self.now, status, commit=commit, tree=tree)

    def execute(self) -> dict[str, object]:
        worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        return worker.execute(self.folder, self.request, self.deployment)

    def run_poll_command(self, phase: str, folder: Path, book: ledger.CostLedger,
                         controller: process_stop.GateController, expected: int, *,
                         pause: Callable[[float], None] | None = None) -> subprocess.CompletedProcess[str]:
        sidecar = folder / 'reservation.cgroup'
        arguments = ['cloud_gate.py', phase, str(folder), '--directory', str(book.directory),
                     '--sidecar', str(sidecar), '--settings', str(self.settings)]
        environment = {**os.environ, process_stop.GATE_CONTROLLER_ENV: str(controller.record), 'INVOCATION_ID': 'a' * 32}

        def main() -> int:
            api = AwsCli('fixture', 'fixture-region', 1, execute=self.fake)
            worker = cloud_gate.GateWorker(api, book, self.settings, sidecar, clock=lambda: self.now,
                                           pause=pause or self.advance)
            with (mock.patch.object(cloud_gate, 'AwsCli', return_value=api),
                  mock.patch.object(cloud_gate, 'GateWorker', return_value=worker),
                  mock.patch.object(time, 'monotonic', side_effect=lambda: self.now)):
                return cloud_gate.main()

        result = forked_main(main, arguments, environment, Path.cwd(), timeout=TEST_HANG_GUARD_SECS,
                             fork_guard=self.watchdog.trials_lock)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def test_worker_preserves_deadlines_silence_and_spot_retry(self) -> None:
        _ = write_config_fixture(self.root / 'build_targets.conf', f'{target_config.UNREACHABLE_WAIT_KEY}=30\n')
        self.fake.has_result = False
        started = self.now
        for event in ('lifetime', 'history', 'silence', 'spot'):
            with self.subTest(event=event):
                self.now = started
                self.fake.state = 'running'
                self.fake.state_reason = {}
                refusal = 'InsufficientInstanceCapacity'
                self.fake.refusals = [f'An error occurred ({refusal})']
                folder = self.root / event / self.folder.name
                folder.mkdir(parents=True)
                _ = (folder / 'source.bundle').write_bytes((self.folder / 'source.bundle').read_bytes())
                cloud_gate.save(folder / 'request.json', self.request)
                cloud_gate.save(folder / 'deployment.json', self.deployment)
                directory = self.root / (event + '-ledger')
                self.book.stage_gate_start(directory, self.settings, int(started))
                _ = fixture_pack(directory)
                book = ledger.CostLedger(directory)
                controller = process_stop.GateController.register(cloud_gate_run.gate_unit(folder), 10, folder)
                self.fake.log = 'starting'

                def advance_poll(_seconds: float) -> None:
                    if event == 'lifetime':
                        self.now = ledger.instant(self.request, 'expires')
                    elif event == 'history':
                        launch = folder / 'launch.json'
                        cloud_gate.save(launch, {**cloud_gate.read(launch), 'gate_time_limit_s': 10})
                        self.fake.log = 'Runner: fixture\n'
                        self.now += 10
                    elif event == 'silence':
                        self.now += 31
                    else:
                        self.now += cloud_gate.settings().whole('instance_check_s')
                        self.fake.state = 'shutting-down'
                        self.fake.state_reason = {'Code': 'Server.SpotInstanceTermination'}

                _ = self.run_poll_command('--worker', folder, book, controller, 0, pause=advance_poll)
                _ = self.run_poll_command('--cleanup', folder, book, controller, 0)
                self.assertEqual(controller.record.with_suffix('.clean').read_text(), 'a' * 32 + '\n')
                outcome = cloud_gate.read(folder / 'outcome.json')
                launch = cloud_gate.read(folder / 'launch.json')
                self.assertEqual(outcome['spot_price_reads'], launch['spot_price_reads'])
                drops = ledger.rows(outcome, 'dropped_offers')
                self.assertEqual(drops, ledger.rows(launch, 'dropped_offers'))
                self.assertIn(refusal, [row['reason'] for row in drops])
                if event == 'spot':
                    self.assertEqual(cloud_gate_run.retryable_cloud_failure(outcome), cloud_gate.RetryableCloudFailure.SPOT)
                else:
                    self.assertEqual(outcome['status'], 'machine-lost')
                if event == 'lifetime':
                    self.assertEqual(outcome['reason'], 'The instance expired without a final result')
                if event == 'history':
                    self.assertEqual(outcome['reason'], 'The gate reached its time limit without a complete result')
                if event == 'silence':
                    self.assertIn('unreachable', ledger.text(outcome, 'reason'))
                booking, = book.read_snapshot().gate_reservations
                self.assertIsInstance(booking.state, ledger.GateTerminated)

    def steering_fixture(self) -> tuple[cloud_gate.GateWorker, list[cloud_gate.GateLaunchVariant]]:
        types = ('m7a.8xlarge', 'c7a.8xlarge', 'm7a.4xlarge')
        text_setting(self.root / 'cloud_gate.conf', 'machines', machine_entries(types))
        numeric_settings(self.root / 'cloud_gate.conf', {'remote_region_transfer_usd': '0',
            'gate_wait_usd_per_minute': '0'})
        path = self.root / 'cloud_gate.conf'
        _ = path.write_text(re.sub(r'(?m)^spot_price_live_read_timeout_s=.*$',
                                  'spot_price_live_read_timeout_s=30', path.read_text()))
        text_setting(self.root / 'cloud_gate.conf', 'region_extra_gate_seconds', '{}')
        self.deployment['regions'] = [{**ledger.rows(self.deployment, 'regions')[0], 'region': region,
            'subnets': [{'id': region + suffix, 'zone': region + suffix} for suffix in ('a', 'b')]}
            for region in ('us-east-2', 'us-west-2')]
        variants = [cloud_gate.GateLaunchVariant(region, size, region + suffix, region + suffix)
                    for region in ('us-east-2', 'us-west-2') for size in types for suffix in ('a', 'b')]
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 1, execute=self.fake), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        self.assertIsInstance(self.book.reserve_gate(self.settings, ledger.GateReservation(
            'attempt', int(self.now), int(self.now) + 1200, Decimal('.8'), Decimal('.02'))), ledger.GateReserved)
        return worker, variants

    def variant_prices(self, variants: Sequence[cloud_gate.GateLaunchVariant],
                       rates: dict[tuple[str, str, str], str], *, age: int = 0) -> None:
        ledger.write_spot_prices(self.state, [ledger.RegionalSpotPrice(row.region, row.zone, row.instance_type,
            Decimal(rates.get((row.region, row.instance_type, row.zone), '.5')), int(self.now) - age) for row in variants])

    def west_quota(self, standard_vcpus: int, *, gpu_vcpus: int = 0, age: int = 0) -> None:
        path = self.state / 'spot-prices.json'
        document = cloud_gate.read(path)
        document['regions'] = [{'region': 'us-west-2', 'read_at': int(self.now) - age,
                                'standard_vcpus': str(standard_vcpus), 'gpu_vcpus': str(gpu_vcpus)}]
        cloud_gate.save(path, document)

    def record_running_gate(self, attempt: str, instance_type: str, region: str) -> None:
        self.assertIsInstance(self.book.reserve_gate(self.settings, ledger.GateReservation(
            attempt, int(self.now), int(self.now) + 1200, Decimal('.8'), Decimal('.02'),
            region=region)), ledger.GateReserved)
        with mock.patch.object(time, 'time', return_value=self.now):
            self.book.resolve_gate(attempt, ledger.GateRunning('i-' + attempt), instance_type=instance_type)

    def live_price_fixture(self) -> tuple[cloud_gate.GateWorker, list[cloud_gate.GateLaunchVariant]]:
        worker, variants = self.steering_fixture()
        regions = ('us-east-2', 'us-west-2', 'eu-north-1', 'eu-south-2')
        regional = ledger.rows(self.deployment, 'regions')[0]
        self.deployment['regions'] = [{**regional, 'region': region,
            'subnets': [{'id': region + suffix, 'zone': region + suffix} for suffix in ('a', 'b')]}
            for region in regions]
        types = tuple(dict.fromkeys(row.instance_type for row in variants))
        variants = [cloud_gate.GateLaunchVariant(region, size, region + suffix, region + suffix)
                    for region in regions for size in types for suffix in ('a', 'b')]
        self.variant_prices(variants, {(row.region, row.instance_type, row.zone):
            '.1' if row.region == 'us-east-2' else '.5' for row in variants})
        for region in regions:
            self.fake.spot_history[region] = [dict(InstanceType=row.instance_type, AvailabilityZone=row.zone,
                SpotPrice='.04' if region == 'eu-south-2' else '.6', Timestamp='2026-01-15T00:59:00Z')
                for row in variants if row.region == region]
        return worker, variants

    def test_live_prices_change_launch_order_without_replacing_the_hourly_file(self) -> None:
        worker, _ = self.live_price_fixture()
        hourly = (self.state / 'spot-prices.json').read_bytes()
        self.assertEqual(worker.launch(self.folder, self.request, self.deployment), 'i-fixture')
        saved = cloud_gate.read(self.folder / 'launch.json')
        self.assertEqual(ledger.rows(saved, 'variants')[0]['region'], 'eu-south-2')
        self.assertEqual(saved['region'], 'eu-south-2')
        self.assertEqual((self.state / 'spot-prices.json').read_bytes(), hourly)
        reads = ledger.rows(saved, 'spot_price_reads')
        self.assertEqual([row['region'] for row in reads], ['us-east-2', 'us-west-2', 'eu-north-1', 'eu-south-2'])
        self.assertTrue(all(row['used'] and float(str(row['seconds'])) >= 0 for row in reads))
        launch = self.book.launches()[0]
        self.assertEqual(launch['spot_price_reads'], list(reads))
        calls = [args for args in self.fake.commands if 'describe-spot-price-history' in args]
        self.assertEqual(len(calls), 4)
        for args in calls:
            self.assertEqual(args[args.index('--instance-types') + 1:args.index('--product-descriptions')],
                             ['m7a.8xlarge', 'c7a.8xlarge', 'm7a.4xlarge'])
            self.assertEqual(args[args.index('--product-descriptions') + 1], 'Linux/UNIX')

    def test_final_spending_recheck_serializes_two_peer_launch_appends(self) -> None:
        worker, _ = self.live_price_fixture()
        attempt = ledger.text(self.request, 'attempt')
        self.request['placement_claim'] = attempt
        now = int(self.now)
        booking = self.book.read_gate_booking(attempt)
        assert booking is not None
        peers = ('worker-peer-1', 'worker-peer-2')
        with self.book.transaction() as state:
            state.gate_reservations.extend(replace(booking, attempt=peer, at=now - 120) for peer in peers)
        folder = self.root / 'compact'
        self.book.stage_gate_start(folder, self.settings, now)
        _ = fixture_pack(folder)
        worker.book = ledger.CostLedger(folder)
        journal_lock = folder / ledger.LAUNCH_JOURNAL_LOCK
        timeout = WATCHDOG_RESULT_TIMEOUT_SECS

        def append_peer(peer: str, checked: threading.Event) -> LockAvailability:
            access = probe_existing_exclusive(journal_lock)
            if access is LockAvailability.HELD:
                checked.set()
            with wait_limit(timeout):
                cloud_gate.append_launch(folder, {'result': 'launched', 'time': now - 3, 'launched_at': now - 3,
                    'attempt': peer, 'instance_type': 'm7a.8xlarge', 'mode': 'test-affected'},
                    gate_job=GATE_JOB_NOT_RECORDED)
            checked.set()
            return access

        price = ledger.CostLedger.priced_reservation_breach
        futures: list[Future[LockAvailability]] = []
        tokens: list[str] = []

        def start_peers(state: ledger.LedgerEvidence, *_args: object, **_kwargs: object) -> object:
            token = next(row.client_token for row in state.gate_reservations if row.attempt == attempt)
            if token:
                self.assertIs(probe_existing_exclusive(folder / 'cost-ledger.lock'), LockAvailability.HELD)
                tokens.append(token)
                if not futures:
                    for peer in peers:
                        checked = threading.Event()
                        futures.append(pool.submit(append_peer, peer, checked))
                        self.assertTrue(checked.wait(timeout))
            return cast(object, mock.DEFAULT)

        with ThreadPoolExecutor(max_workers=2) as pool:
            with mock.patch.object(ledger.CostLedger, 'priced_reservation_breach', wraps=price, side_effect=start_peers):
                self.assertEqual(worker.launch(self.folder, self.request, self.deployment), 'i-fixture')
            self.assertEqual([future.result(timeout) for future in futures], [LockAvailability.HELD] * len(peers))

        self.assertEqual(len(tokens), 1)
        self.assertEqual(len(self.fake.launches), 1)
        self.assertCountEqual([row['attempt'] for row in worker.book.launches() if row['result'] == 'launched'],
                              [attempt, *peers])

    def test_live_launch_records_the_interrupted_cheapest_zone(self) -> None:
        worker, variants = self.live_price_fixture()
        cheapest, selected = [row for row in variants if row.region == 'eu-south-2'][:2]
        cloud_gate.append_launch(self.state, {'attempt': 'earlier', 'time': self.now - 1,
            'result': run_cost.SPOT_INTERRUPTED_RESULT, 'region': cheapest.region,
            'instance_type': cheapest.instance_type, 'availability_zone': cheapest.zone,
            'error_code': 'Server.SpotInstanceTermination'}, gate_job=GATE_JOB_NOT_RECORDED)

        self.assertEqual(worker.launch(self.folder, self.request, self.deployment), 'i-fixture')

        launched, = (row for row in self.book.launches() if row.get('result') == 'launched')
        self.assertEqual((launched['cheapest_zone'], launched['availability_zone']), (cheapest.zone, selected.zone))
        saved = cloud_gate.read(self.folder / 'launch.json')
        self.assertIn({'region': cheapest.region, 'instance_type': cheapest.instance_type,
            'zone': cheapest.zone, 'reason': 'interrupted_zone'}, ledger.rows(saved, 'dropped_offers'))

    def test_launch_saves_the_aws_launch_time_from_the_reply(self) -> None:
        worker, _ = self.live_price_fixture()
        launch_time = '2026-01-15T00:01:00Z'
        self.fake.launch_reply = {'Instances': [{'InstanceId': 'i-fixture', 'LaunchTime': launch_time}]}
        self.assertEqual(worker.launch(self.folder, self.request, self.deployment), 'i-fixture')
        saved = cloud_gate.read(self.folder / 'launch.json')
        self.assertEqual((saved['instance'], saved['launched_at']), ('i-fixture', 1768435260))
        launch, = self.book.launches()
        self.assertEqual(launch['launched_at'], saved['launched_at'])
        pair = ledger.text(launch, 'region'), ledger.text(launch, 'instance_type'), ledger.text(launch, 'availability_zone')
        cloud_gate.append_launch(self.state, {'attempt': 'other', 'time': self.now - 1, 'result': 'refused',
            'region': pair[0], 'instance_type': pair[1], 'availability_zone': pair[2],
            'error_code': 'InsufficientInstanceCapacity'}, gate_job=GATE_JOB_NOT_RECORDED)
        history = run_cost.read_placement_run_history(
            self.state, self.now, cloud_gate.settings(), conf.read(self.settings), worker.api.region)
        self.assertIn(pair, history.capacity_pauses)
        booking, = self.book.read_snapshot().gate_reservations
        self.assertIsNone(booking.running_started_at)
        self.assertFalse(any('describe-instances' in args for args in self.fake.commands))

    def test_first_instance_check_fills_a_missing_launch_time(self) -> None:
        path = self.folder / 'launch.json'
        acceptance_ns = 1768435300_000_000_000
        checked_at = int(self.now) + 10
        checks = 0
        self.fake.launch_reply = {'Instances': [{'InstanceId': 'i-fixture'}]}
        self.fake.state_reason = {'Code': 'Client.UserInitiatedShutdown'}

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            nonlocal checks
            if 'describe-instances' in arguments and not self.fake.terminated:
                checks += 1
                self.assertIn('i-fixture', arguments)
                self.assertNotIn('launched_at', cloud_gate.read(path))
                os.utime(path, ns=(acceptance_ns, acceptance_ns))
                self.advance(10)
            if 'terminate-instances' in arguments:
                self.advance(2)
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')
        self.assertEqual(checks, 1)
        self.assertEqual(cloud_gate.read(path)['launched_at'], 1768435200)
        self.assertEqual(path.stat().st_mtime_ns, acceptance_ns)
        booking, = self.book.read_snapshot().gate_reservations
        self.assertEqual(booking.running_started_at, checked_at)
        self.assertEqual(booking.termination_observed_at, int(self.now))
        self.assertEqual(booking.termination_reason_code, 'Client.UserInitiatedShutdown')
        assert isinstance(booking.state, ledger.GateTerminated)
        self.assertLess(booking.state.at, int(self.now))

    def test_a_box_that_ends_while_pending_counts_no_running_time(self) -> None:
        self.fake.launch_reply = {'Instances': [{
            'InstanceId': 'i-fixture', 'State': {'Name': 'pending'}, 'LaunchTime': '2026-01-15T00:00:00Z',
        }]}
        self.fake.has_result = False
        self.fake.state = 'pending'
        expires = ledger.instant(self.request, 'expires')

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'describe-instances' in arguments and not self.fake.terminated:
                self.advance(expires - self.now)
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'machine-lost')
        booking, = self.book.read_snapshot().gate_reservations
        self.assertIsInstance(booking.state, ledger.GateTerminated)
        self.assertIsNone(booking.running_started_at)
        self.assertIsNone(run_cost.counted_gate_running_interval(booking))

    def test_runtime_write_failure_does_not_end_a_healthy_gate(self) -> None:
        def record(_attempt: str, _instance: str, observed: ledger.GateRuntimeObservation) -> None:
            if observed.state == 'running':
                self.assertFalse(self.fake.terminated)
                raise OSError(errno.ENOSPC, 'fixture disk full')

        with (mock.patch.object(self.book, 'record_gate_runtime', side_effect=record),
              redirect_stderr(StringIO()) as errors):
            outcome = self.execute()
        self.assertEqual(outcome['status'], 'complete')
        self.assertIn('Cloud gate could not record runtime for attempt', errors.getvalue())
        self.assertTrue(self.fake.terminated)

    def test_live_price_timeout_keeps_hourly_rows_and_bounds_the_whole_read(self) -> None:
        worker, variants = self.live_price_fixture()
        hourly = (self.state / 'spot-prices.json').read_bytes()
        release = threading.Event()
        started = threading.Event()
        stopped = threading.Event()
        read_limit_s = .1
        now = 0.0
        path = self.root / 'cloud_gate.conf'
        _ = path.write_text(re.sub(r'(?m)^spot_price_live_read_timeout_s=.*$',
                                  f'spot_price_live_read_timeout_s={read_limit_s}', path.read_text()))
        timeouts: list[float] = []
        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'describe-spot-price-history' in arguments and 'us-east-2' in arguments:
                timeouts.append(float(str(options['timeout'])))
                started.set()
                try:
                    self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
                    raise subprocess.TimeoutExpired('fixture price read', read_limit_s)
                finally:
                    stopped.set()
            return self.fake(arguments, **options)
        def wait_for_deadline(futures: Iterable[Future[cloud_gate.RegionalLiveSpotRead]], *, timeout: float):
            nonlocal now
            pending = tuple(futures)
            self.assertEqual(len(pending), 4)
            self.assertEqual(timeout, read_limit_s)
            self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
            self.assertFalse(wait(pending[1:], timeout=TEST_HANG_GUARD_SECS).not_done)
            now += timeout
            return wait(pending, timeout=0)
        worker.api = AwsCli('fixture', 'us-east-2', 1, execute=transport)
        try:
            with (mock.patch.object(cloud_gate, 'time', SimpleNamespace(monotonic=lambda: now)),
                  mock.patch.object(cloud_gate, 'wait', side_effect=wait_for_deadline)):
                reads = worker.live_spot_prices(variants)
            self.assertFalse(stopped.is_set())
            east = next(row for row in reads if row.region == 'us-east-2')
            self.assertFalse(east.used)
            self.assertEqual(east.prices, ())
            prices = [price for reading in reads for price in reading.prices]
            ranked = worker.rank_variants(variants, 'gate', prices)
            # The live price makes even a 16-vCPU eu-south-2 run cheaper than a 32-vCPU us-east-2 run.
            self.assertEqual([row.region for row in ranked[:8]], ['eu-south-2'] * 6 + ['us-east-2'] * 2)
            self.assertEqual((self.state / 'spot-prices.json').read_bytes(), hourly)
        finally:
            release.set()
            self.assertTrue(stopped.wait(TEST_HANG_GUARD_SECS))
        self.assertEqual(len(timeouts), 1)
        self.assertGreater(timeouts[0], 0)
        self.assertLessEqual(timeouts[0], read_limit_s)

    def test_all_live_price_failures_refuse_to_launch(self) -> None:
        worker, _ = self.live_price_fixture()
        calls: list[str] = []
        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'describe-spot-price-history' in arguments:
                calls.append(arguments[arguments.index('--region') + 1])
                raise AwsUnavailable('An error occurred (AccessDenied): fixture refusal')
            return self.fake(arguments, **options)
        worker.api = AwsCli('fixture', 'us-east-2', 1, execute=transport)
        self.assertIsInstance(worker.launch(self.folder, self.request, self.deployment), cloud_gate.CloudDeclined)
        self.assertEqual(len(calls), 4)
        self.assertEqual(self.fake.launches, [])

    def test_unavailable_offers_include_the_live_reads_and_reasons(self) -> None:
        worker, variants = self.steering_fixture()
        east, west = 'us-east-2', 'us-west-2'
        large, slow, small = 'm7a.8xlarge', 'c7a.8xlarge', 'm7a.4xlarge'
        limit = cloud_gate.settings().whole('max_gate_minutes') * 60
        self.gate_history([(slow, east, limit + 1), (slow, west, limit - 1)])
        self.variant_prices(variants, {})
        self.west_quota(31)
        expired = {'attempt': 'expired', 'mode': 'gate', 'region': east, 'instance_type': large,
                   'availability_zone': east + 'a'}
        cloud_gate.append_launch(self.state, {**expired, 'time': self.now - limit, 'result': 'launched'},
                                 gate_job=StepJob('test-all'))
        cloud_gate.append_launch(self.state, {**expired, 'time': self.now - 1, 'result': 'expired'},
                                 gate_job=GATE_JOB_NOT_RECORDED)
        for event, size, zone, code in (
            (run_cost.SPOT_INTERRUPTED_RESULT, small, east + 'b', 'Server.SpotInstanceTermination'),
            ('refused', small, east + 'a', 'InsufficientInstanceCapacity'),
        ):
            cloud_gate.append_launch(self.state, {'attempt': event, 'time': self.now - 1, 'mode': 'gate',
                'result': event, 'region': east, 'instance_type': size, 'availability_zone': zone, 'error_code': code},
                gate_job=GATE_JOB_NOT_RECORDED)
        cap = gate_spot_policy(cloud_gate.settings()).cap
        for region in (east, west):
            self.fake.spot_history[region] = [
                {'InstanceType': variant.instance_type, 'AvailabilityZone': variant.zone,
                 'SpotPrice': str(cap + 1 if variant.instance_type == small else cap),
                 'Timestamp': datetime.fromtimestamp(self.now, UTC).isoformat()}
                for variant in variants if variant.region == region and (region != west or variant.instance_type != small)
            ]
        path = self.folder / 'outcome.json'
        with redirect_stdout(StringIO()):
            outcome = worker.execute(self.folder, self.request, self.deployment, outcome_path=path)
        self.assertEqual(outcome['status'], 'fallback')
        self.assertFalse(self.fake.launches)
        saved = cloud_gate.read(path)
        reads = ledger.rows(saved, 'spot_price_reads')
        self.assertEqual([(row['region'], row['used']) for row in reads], [(east, True), (west, True)])
        self.assertTrue(all(float(str(row['seconds'])) >= 0 for row in reads))
        offers = ledger.rows(saved, 'dropped_offers')
        self.assertEqual(len(offers), len(variants))
        self.assertCountEqual([
            (row['region'], row['instance_type'], row['zone'], row['reason'], row.get('capacity_cooldown'))
            for row in offers
        ], [(east, large, east + suffix, 'expired_run', None) for suffix in ('a', 'b')]
            + [(east, slow, east + suffix, 'slow_median', None) for suffix in ('a', 'b')]
            + [(east, small, east + 'a', 'price_cap', True), (east, small, east + 'b', 'interrupted_zone', None)]
            + [(west, size, west + suffix, 'quota', None) for size in (large, slow) for suffix in ('a', 'b')]
            + [(west, small, west + suffix, 'no_live_price', None) for suffix in ('a', 'b')])

    def test_spot_ranking_at_the_deadline_closes_the_unsent_booking(self) -> None:
        worker, _ = self.live_price_fixture()
        staging = self.root / 'staged'
        self.book.stage_gate_start(staging, self.settings, int(self.now))
        _ = fixture_pack(staging)
        worker.book = ledger.CostLedger(staging)
        expires = ledger.instant(self.request, 'expires')

        def rank(*_args: object, **_kwargs: object) -> tuple[()]:
            self.now = expires
            return ()

        with (mock.patch.object(worker, 'live_spot_prices', return_value=()),
              mock.patch.object(worker, 'rank_variants', side_effect=rank),
              mock.patch.object(worker.book, 'resolve_gate', wraps=worker.book.resolve_gate) as close):
            outcome = worker.launch(self.folder, self.request, self.deployment)

        close.assert_called_once()
        self.assertEqual(outcome, cloud_gate.CloudDeclined(cloud_gate.GATE_REQUEST_EXPIRED_BEFORE_LAUNCH))
        self.assertEqual(worker.book.read_open_gate_evidence().gate_reservations, [])
        booking, = worker.book.read_snapshot().gate_reservations
        self.assertEqual(booking.state, ledger.GateAbsent(expires))
        self.assertFalse(self.fake.launches)

    def test_prelaunch_declines_keep_their_reason_after_a_close_conflict(self) -> None:
        worker, _ = self.live_price_fixture()
        attempt = ledger.text(self.request, 'attempt')
        for pin_off, persistent in ((True, False), (False, True)):
            with self.subTest(pin_off=pin_off, persistent=persistent):
                poll = cloud_gate.settings().number('result_poll_s')
                request = {**self.request, 'expires': int(self.now + 2 * poll + 1)}
                reason = 'The pinned type is off' if pin_off else (
                    'No gate variant has a live Spot offer within the cap and available capacity')
                staging = self.root / f'staged-{pin_off}'
                self.book.stage_gate_start(staging, self.settings, int(self.now))
                _ = fixture_pack(staging)
                worker.book = ledger.CostLedger(staging)
                close = worker.book.resolve_gate
                calls = 0

                def conflict(*_args: object, **_kwargs: object) -> object:
                    nonlocal calls
                    calls += 1
                    if persistent or calls == 1:
                        raise ledger.SpendingInputsChanged('The bill changed')
                    return cast(object, mock.DEFAULT)

                with (mock.patch.object(GatePin, 'off_box_refusal', return_value=reason if pin_off else None),
                      mock.patch.object(worker, 'live_spot_prices', return_value=()),
                      mock.patch.object(worker, 'rank_variants', return_value=()),
                      mock.patch.object(worker.book, 'resolve_gate', wraps=close, side_effect=conflict)):
                    outcome = worker.launch(self.folder, request, self.deployment)

                self.assertIsInstance(outcome, cloud_gate.CloudDeclined)
                assert isinstance(outcome, cloud_gate.CloudDeclined)
                self.assertEqual(outcome.reason, reason)
                self.assertGreater(calls, 1)
                booking = worker.book.read_gate_booking(attempt)
                assert booking is not None
                self.assertIsInstance(booking.state, ledger.GateLaunchPending if persistent else ledger.GateAbsent)
                self.assertFalse(self.fake.launches)

    def test_prelaunch_close_checks_new_launch_evidence_after_a_conflict(self) -> None:
        worker, _ = self.live_price_fixture()
        attempt = ledger.text(self.request, 'attempt')
        close = worker.book.resolve_gate

        def launched_during_close(_attempt: str, outcome: ledger.GateAbsent | ledger.GateRunning,
                                  **_kwargs: object) -> object:
            if isinstance(outcome, ledger.GateAbsent) and isinstance(
                    worker.book.read_open_gate_evidence().gate_reservations[0].state, ledger.GateLaunchPending):
                close(attempt, ledger.GateRunning('i-new'))
                raise ledger.SpendingInputsChanged('The booking changed')
            return cast(object, mock.DEFAULT)

        with (mock.patch.object(GatePin, 'off_box_refusal', return_value='The pinned type is off'),
              mock.patch.object(worker.book, 'resolve_gate', wraps=close, side_effect=launched_during_close)):
            outcome = worker.launch(self.folder, self.request, self.deployment)

        self.assertEqual(outcome, cloud_gate.CloudDeclined('The pinned type is off', 'aws_closed'))
        booking = worker.book.read_gate_booking(attempt)
        assert booking is not None
        self.assertEqual(booking.state, ledger.GateRunning('i-new'))
        self.assertFalse(self.fake.launches)

    def test_resumed_launch_keeps_live_price_evidence_and_does_not_read_again(self) -> None:
        worker, _ = self.live_price_fixture()
        self.fake.launch_timeouts = 1
        with self.assertRaises(subprocess.TimeoutExpired):
            _ = worker.launch(self.folder, self.request, self.deployment)
        saved = cloud_gate.read(self.folder / 'launch.json')
        size = ledger.text(ledger.mapping(saved['arguments']), 'InstanceType')
        pair = ledger.text(saved, 'region'), size, ledger.text(saved, 'zone')
        cloud_gate.append_launch(self.state, {'attempt': 'other', 'time': self.now - 1, 'result': 'refused',
            'region': pair[0], 'instance_type': pair[1], 'availability_zone': pair[2],
            'error_code': 'InsufficientInstanceCapacity'}, gate_job=GATE_JOB_NOT_RECORDED)
        with mock.patch.object(worker, 'live_spot_prices', side_effect=AssertionError('The resume must not read prices')):
            self.assertEqual(worker.launch(self.folder, self.request, self.deployment), 'i-fixture')
        current = cloud_gate.read(self.folder / 'launch.json')
        self.assertEqual(current['variants'], saved['variants'])
        self.assertEqual(current['spot_price_reads'], saved['spot_price_reads'])
        launched, = (row for row in self.book.launches() if row.get('result') == 'launched')
        for key in ('spot_price_reads', 'cheapest_zone', 'skipped_capacity_pauses', 'dropped_offers'):
            self.assertEqual(launched[key], saved[key])
        self.assertEqual(launched['launched_at'], current['launched_at'])
        history = run_cost.read_placement_run_history(
            self.state, self.now, cloud_gate.settings(), conf.read(self.settings), worker.api.region)
        self.assertIn(pair, history.capacity_pauses)

    def test_resumed_instance_collects_its_result_with_malformed_price_evidence(self) -> None:
        attempt = ledger.text(self.request, 'attempt')
        size = 'm7a.8xlarge'
        self.record_running_gate(attempt, size, 'fixture-region')
        cloud_gate.save(self.folder / 'launch.json', {'instance': 'i-' + attempt, 'region': 'fixture-region',
            'zone': 'a', 'arguments': {'ClientToken': attempt + '-0', 'InstanceType': size},
            'spot_price_reads': 'invalid', 'dropped_offers': ['invalid']})

        outcome = self.execute()

        self.assertEqual(outcome['status'], 'complete')
        cloud_gate.validate_result(cloud_gate_run.outcome_result(self.folder, outcome), self.request)
        self.assertEqual(self.fake.launches, [])
        self.assertEqual(self.fake.terminated_instances, {'i-' + attempt})
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateTerminated)

    def test_region_maps_refuse_a_negative_number(self) -> None:
        path = self.root / 'cloud_gate.conf'
        for key in ('region_transfer_usd', 'unmeasured_region_extra_seconds', 'region_extra_gate_seconds'):
            with self.subTest(key=key):
                text_setting(path, key, '{"us-west-2": -1}')
                with self.assertRaisesRegex(ValueError, key):
                    _ = run_cost.region_numbers(conf.read(path), key)
                text_setting(path, key, '{}')

    def wait_for_price_reads(self, futures: Iterable[Future[cloud_gate.RegionalLiveSpotRead]], **_options: float):
        reads = wait(futures, timeout=TEST_HANG_GUARD_SECS)
        self.assertFalse(reads.not_done, 'Price reads did not finish before the test timeout')
        return reads

    def test_live_price_reads_run_concurrently(self) -> None:
        worker, variants = self.live_price_fixture()
        completed = threading.Event()
        barrier = threading.Barrier(4, action=completed.set, timeout=TEST_HANG_GUARD_SECS)
        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'describe-spot-price-history' in arguments:
                _ = barrier.wait()
            return self.fake(arguments, **options)

        worker.api = AwsCli('fixture', 'us-east-2', 1, execute=transport)
        with (mock.patch.object(cloud_gate, 'time', SimpleNamespace(monotonic=lambda: 0.0)),
              mock.patch.object(cloud_gate, 'wait', new=self.wait_for_price_reads)):
            reads = worker.live_spot_prices(variants)
        self.assertTrue(completed.is_set())
        self.assertEqual(len(reads), 4)
        self.assertTrue(all(row.used for row in reads))

    def test_worker_records_each_concurrent_price_read_once(self) -> None:
        worker, variants = self.live_price_fixture()
        regions = tuple(dict.fromkeys(row.region for row in variants))
        durations = {region: index / 8 for index, region in enumerate(regions, 1)}
        barrier = threading.Barrier(len(regions), timeout=TEST_HANG_GUARD_SECS)
        thread_times: dict[int, float] = {}
        started_at = self.now
        operation = 'describe-spot-price-history'

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if arguments[6] == operation:
                _ = barrier.wait()
                thread_times[threading.get_ident()] = durations[arguments[4]]
            return self.fake(arguments, **options)

        worker.api = AwsCli('fixture', 'us-east-2', 1, execute=transport)
        clock = SimpleNamespace(monotonic=lambda: thread_times.get(threading.get_ident(), 0.0))
        with (mock.patch.object(cloud_gate, 'time', clock),
              mock.patch.object(cloud_gate, 'wait', new=self.wait_for_price_reads)):
            self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')

        recorded = [call for batch in ledger.offline_gate_aws_cli_calls(self.state)
                    for call in batch.calls if call.operation == operation]
        self.assertCountEqual(recorded, [ledger.GateAwsCliCall('ec2', operation, started_at, started_at + duration)
                                         for duration in durations.values()])

    def test_launch_ranks_live_cpu_offers_and_refuses_prices_above_the_cap(self) -> None:
        worker, variants = self.steering_fixture()
        first, second, third = variants[0], variants[1], variants[2]
        prices = tuple(ledger.RegionalSpotPrice(row.region, row.zone, row.instance_type, Decimal(price), int(self.now))
                       for row, price in ((first, '0.81'), (second, '0.80'), (third, '0.40')))
        policy = SpotPolicy(machines.listed('cpu'), Decimal('0.80'))
        self.assertEqual(worker.rank_variants(variants, 'gate', prices, live_policy=policy), [third, second])
        self.assertEqual(worker.rank_variants(variants, 'gate', prices[:1], live_policy=policy), [])
        self.assertEqual(worker.rank_variants(variants, 'gate', live_policy=policy), [])

    def test_live_offers_in_a_capacity_pause_keep_price_order_at_the_end(self) -> None:
        worker, variants = self.steering_fixture()
        cheapest, dearer, cheaper, next_cheapest = variants[:4]
        for attempt, variant in enumerate((cheapest, next_cheapest)):
            cloud_gate.append_launch(self.state, {'attempt': f'earlier-{attempt}', 'time': self.now, 'result': 'refused',
                'region': variant.region, 'instance_type': variant.instance_type, 'availability_zone': variant.zone,
                'error_code': 'InsufficientInstanceCapacity'}, gate_job=GATE_JOB_NOT_RECORDED)
        prices = tuple(ledger.RegionalSpotPrice(variant.region, variant.zone, variant.instance_type,
                                               Decimal(price), int(self.now))
                       for variant, price in ((cheapest, '.10'), (dearer, '.50'), (cheaper, '.30'), (next_cheapest, '.20')))
        policy = SpotPolicy(machines.listed('cpu'), Decimal('0.80'))

        with redirect_stdout(StringIO()) as output:
            self.assertEqual(worker.rank_variants(variants, 'gate', prices, live_policy=policy),
                             [cheaper, dearer, cheapest, next_cheapest])
        self.assertEqual(output.getvalue().splitlines(), [
            f'Cloud gate tries {variant.instance_type} in {variant.zone} last during the capacity pause.'
            for variant in (cheapest, next_cheapest)])

        self.advance(cloud_gate.settings().whole('capacity_pause.initial_seconds'))
        self.assertEqual(worker.rank_variants(variants, 'gate', prices, live_policy=policy),
                         [cheapest, next_cheapest, cheaper, dearer])

    def test_saved_placement_ranks_without_the_launch_history(self) -> None:
        worker, variants = self.steering_fixture()
        cheapest, dearer, cheaper, next_cheapest = variants[:4]
        cloud_gate.append_launch(self.state, {'attempt': 'earlier', 'time': self.now, 'result': 'refused',
            'region': cheapest.region, 'instance_type': cheapest.instance_type, 'availability_zone': cheapest.zone,
            'error_code': 'InsufficientInstanceCapacity'}, gate_job=GATE_JOB_NOT_RECORDED)
        prices = tuple(ledger.RegionalSpotPrice(variant.region, variant.zone, variant.instance_type,
                                               Decimal(price), int(self.now))
                       for variant, price in ((cheapest, '.10'), (dearer, '.50'), (cheaper, '.30'), (next_cheapest, '.20')))
        policy = SpotPolicy(machines.listed('cpu'), Decimal('0.80'))
        saved = cloud_gate.controller_placement(self.state, self.deployment, 'gate', worker.settings_path, self.now)
        placement = run_cost.GatePlacement.from_payload(ledger.mapping(cast(object, json.loads(json.dumps(saved.payload())))))
        self.assertEqual(placement, saved)
        with (mock.patch.object(ledger.GateSpendingReader, 'read_launch_history', side_effect=AssertionError),
              mock.patch.object(ledger.GateSpendingReader, 'read_ranking_launch_history', side_effect=AssertionError),
              redirect_stdout(StringIO())):
            self.assertEqual(worker.rank_variants(variants, 'gate', prices, live_policy=policy, placement=placement),
                             [next_cheapest, cheaper, dearer, cheapest])
            self.advance(cloud_gate.settings().whole('capacity_pause.initial_seconds'))
            self.assertEqual(worker.rank_variants(variants, 'gate', prices, live_policy=policy, placement=placement),
                             [cheapest, next_cheapest, cheaper, dearer])

    def test_live_launch_uses_the_only_offer_during_its_capacity_pause(self) -> None:
        worker, variants = self.steering_fixture()
        variant = variants[0]
        self.deployment['instance_types'] = [variant.instance_type]
        region = ledger.rows(self.deployment, 'regions')[0]
        self.deployment['regions'] = [{**region, 'subnets': [{'id': variant.subnet_id, 'zone': variant.zone}]}]
        cloud_gate.append_launch(self.state, {'attempt': 'earlier', 'time': self.now, 'result': 'refused',
            'region': variant.region, 'instance_type': variant.instance_type, 'availability_zone': variant.zone,
            'error_code': 'InsufficientInstanceCapacity'}, gate_job=GATE_JOB_NOT_RECORDED)

        with redirect_stdout(StringIO()):
            self.assertEqual(worker.launch(self.folder, self.request, self.deployment), 'i-fixture')
        launch, = self.fake.launches
        interface, = ledger.rows(launch, 'NetworkInterfaces')
        self.assertEqual((launch['InstanceType'], interface['SubnetId']), (variant.instance_type, variant.subnet_id))
        launched, = (row for row in self.book.launches() if row.get('result') == 'launched')
        self.assertEqual((launched['cheapest_zone'], launched['availability_zone']), (variant.zone, variant.zone))
        self.assertEqual(launched['skipped_capacity_pauses'], [])

    def test_refused_launch_records_the_pauses_that_affected_placement(self) -> None:
        worker, variants = self.steering_fixture()
        cheapest, selected = variants[:2]
        refused_at = self.now - 1
        cloud_gate.append_launch(self.state, {'attempt': 'earlier', 'time': refused_at, 'result': 'refused',
            'region': cheapest.region, 'instance_type': cheapest.instance_type, 'availability_zone': cheapest.zone,
            'error_code': 'InsufficientInstanceCapacity'}, gate_job=GATE_JOB_NOT_RECORDED)
        self.fake.refusals = ['An error occurred (InvalidParameterValue) when calling the RunInstances operation: fixture']
        self.assertIsInstance(worker.launch(self.folder, self.request, self.deployment), cloud_gate.CloudDeclined)
        _, refusal = self.book.launches()
        seconds = cloud_gate.settings().whole('capacity_pause.initial_seconds')
        self.assertEqual((refusal['cheapest_zone'], refusal['availability_zone']), (cheapest.zone, selected.zone))
        self.assertEqual(refusal['skipped_capacity_pauses'], [
            {'region': cheapest.region, 'instance_type': cheapest.instance_type, 'availability_zone': cheapest.zone,
             'pause_seconds': seconds, 'pause_ends_at': refused_at + seconds}])

    def test_live_gate_offers_skip_a_spot_interruption_zone_until_the_pause_ends(self) -> None:
        worker, variants = self.steering_fixture()
        cheaper, dearer, other_type = variants[:3]
        prices = tuple(ledger.RegionalSpotPrice(row.region, row.zone, row.instance_type, Decimal(price), int(self.now))
                       for row, price in ((cheaper, '0.10'), (other_type, '0.15'), (dearer, '0.20')))
        policy = SpotPolicy(machines.listed('cpu'), Decimal('0.80'))
        cloud_gate.append_launch(self.state, {'attempt': 'earlier', 'time': self.now,
            'result': run_cost.SPOT_INTERRUPTED_RESULT, 'region': cheaper.region,
            'instance_type': cheaper.instance_type, 'availability_zone': cheaper.zone,
            'error_code': 'Server.SpotInstanceTermination'}, gate_job=GATE_JOB_NOT_RECORDED)

        self.assertEqual(worker.rank_variants(variants, 'gate', prices, live_policy=policy), [dearer])
        self.advance(cloud_gate.settings().whole('capacity_pause.maximum_seconds'))
        self.assertEqual(worker.rank_variants(variants, 'gate', prices, live_policy=policy), [dearer])
        self.advance(1)
        self.assertEqual(worker.rank_variants(variants, 'gate', prices, live_policy=policy), [cheaper, other_type, dearer])

    def test_retry_can_launch_in_a_previously_cooled_zone(self) -> None:
        text_setting(self.root / 'cloud_gate.conf', 'machines', machine_entries(('m7a.8xlarge',)))
        numeric_settings(self.root / 'cloud_gate.conf', {'capacity_pause.maximum_seconds': '30'})
        cloud_gate.append_launch(self.state, {'attempt': 'earlier', 'time': self.now,
            'result': run_cost.SPOT_INTERRUPTED_RESULT, 'region': 'fixture-region', 'availability_zone': 'a',
            'instance_type': 'm7a.8xlarge', 'error_code': 'Server.SpotInstanceTermination'},
            gate_job=GATE_JOB_NOT_RECORDED)
        self.fake.has_result = False
        self.fake.state = 'terminated'
        self.assertEqual(self.execute()['status'], 'machine-lost')
        first = cloud_gate.read(self.folder / 'launch.json')
        self.assertEqual(first['zone'], 'b')
        self.assertEqual([row['zone'] for row in ledger.rows(first, 'variants')], ['b', 'a'])

        self.advance(31)
        self.fake.terminated = False
        folder = self.root / 'retry'
        folder.mkdir()
        request = {**self.request, 'attempt': 'retry',
            'retry_launch': {'variants': first['variants'], 'variant': ledger.instant(first, 'variant') + 1}}
        cloud_gate.save(folder / 'request.json', request)
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        self.assertEqual(worker.execute(folder, request, self.deployment)['status'], 'machine-lost')
        second = cloud_gate.read(folder / 'launch.json')
        self.assertEqual((second['zone'], second['variant']), ('a', 1))
        self.assertEqual([row['ClientToken'] for row in self.fake.launches], ['attempt-0', 'retry-1'])

    def test_variant_prices_prefer_the_cheapest_zone_and_preserve_equal_price_order(self) -> None:
        worker, variants = self.steering_fixture()
        self.variant_prices(variants, {})
        self.assertEqual(worker.rank_variants(variants, 'gate')[:4], [variants[0], variants[1], variants[6], variants[7]])
        self.variant_prices(variants, {('us-west-2', 'm7a.8xlarge', 'us-west-2b'): '.1'})
        ranked = worker.rank_variants(variants, 'gate')
        self.assertEqual(ranked[:2], [variants[7], variants[0]])
        self.assertFalse(any('describe-spot-price-history' in command for command in self.fake.commands))

    def gate_history(self, runs: Sequence[tuple[str, str, int]], refusals: Sequence[tuple[str, str, int]] = (), *,
                     steps: Sequence[str] = ()) -> None:
        """Write finished runs (type, region, box seconds) and refused requests before each launch."""
        rows: list[dict[str, object]] = []
        for index, (size, region, box_s) in enumerate(runs):
            row: dict[str, object] = {'attempt': f'run-{index}', 'instance_type': size, 'region': region, 'mode': 'gate'}
            step = steps[index] if steps else 'test-all'
            if step:
                row['gate_job'] = {'kind': 'StepJob', 'step': step, 'unit': '', 'branch': '', 'modules': 0}
            rows.extend(({**row, 'time': self.now - 7200 - box_s, 'result': 'launched'},
                         {**row, 'time': self.now - 7200, 'result': 'finished', 'gate_s': box_s - 60}))
        for index, (size, region, count) in enumerate(refusals):
            for step in range(count):
                rows.append({'attempt': f'refused-{index}', 'instance_type': size, 'region': region, 'mode': 'gate',
                             'time': self.now - 9000 + step * 6, 'result': 'refused', 'error_code': 'InsufficientInstanceCapacity'})
            rows.append({'attempt': f'refused-{index}', 'instance_type': size, 'region': region, 'mode': 'gate',
                         'time': self.now - 9000 + count * 6, 'result': 'launched'})
        _ = (self.state / 'cloud-gate-launches.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))

    def test_a_type_with_few_runs_of_the_kind_takes_the_next_run(self) -> None:
        worker, variants = self.steering_fixture()
        override_fixture_settings(self.root / 'cloud_gate.conf', '# whole: 0..100\nmin_runs_per_instance_type=5')
        # The 16 CPU type is the cheapest, and the window has only 16 CPU runs.
        self.variant_prices(variants, {(row.region, row.instance_type, row.zone): rate for row in variants
            for size, rate in (('m7a.4xlarge', '.1'), ('c7a.8xlarge', '.3')) if row.instance_type == size})
        small = [('m7a.4xlarge', 'us-east-2', 600)] * 5
        other = [('c7a.8xlarge', 'us-east-2', 600)] * 5 + [('m7a.8xlarge', 'us-east-2', 600)] * 5
        self.gate_history(small + other, steps=['test-nightly', *(['test-all'] * 4),
                                               *(['test-modules'] * 5), *([''] * 5)])
        with redirect_stdout(StringIO()) as output:
            ranked = worker.rank_variants(variants, 'gate')
        self.assertEqual((ranked[0].instance_type, ranked[1].instance_type), ('c7a.8xlarge', 'c7a.8xlarge'))
        self.assertEqual(ranked[-2:], [row for row in variants if row.instance_type == 'm7a.4xlarge'
                                       and row.region == 'us-west-2'])
        self.assertIn('Cloud gate places this run on c7a.8xlarge: it has 0 finished test all runs in run_cost_days; '
                      + 'min_runs_per_instance_type=5.', output.getvalue())
        # A run outside the daily limit keeps the price order.
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(worker.rank_variants(variants, 'gate', outside_daily_limit=True)[0].instance_type,
                             'm7a.4xlarge')
        self.assertNotIn('places this run', output.getvalue())
        # Gate runs do not count for another kind: no type has a test-affected run, so price decides.
        with redirect_stdout(StringIO()):
            self.assertEqual(worker.rank_variants(variants, 'test-affected')[0].instance_type, 'm7a.4xlarge')
            self.assertEqual(worker.rank_variants(variants, 'gate', gate_job=StepJob('test-modules'))[0].instance_type,
                             'm7a.4xlarge')
        # Each type at the minimum returns to the price order.
        large = [(size, 'us-east-2', 600) for size in ('c7a.8xlarge', 'm7a.8xlarge') for _ in range(5)]
        self.gate_history(small + large)
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(worker.rank_variants(variants, 'gate')[0].instance_type, 'm7a.4xlarge')
        self.assertNotIn('places this run', output.getvalue())

    def test_a_type_and_region_above_max_gate_minutes_is_not_tried(self) -> None:
        worker, variants = self.steering_fixture()
        first, second, third = machines.listed('cpu', conf.read(self.root / 'cloud_gate.conf'))
        cap = conf.read(self.root / 'cloud_gate.conf').whole('max_gate_minutes') * 60
        # The third type is the cheapest per run, but its median gate time is one minute above the cap.
        self.variant_prices(variants, {(row.region, row.instance_type, row.zone): '.1' if row.instance_type == third else '.5'
                                       for row in variants})
        self.gate_history([(first, 'us-east-2', cap - 60), (third, 'us-east-2', cap + 60),
                           (third, 'us-east-2', 60), (third, 'us-east-2', 60)],
                          steps=['test-all', 'test-nightly', 'test-modules', ''])
        with redirect_stdout(StringIO()) as output:
            ranked = worker.rank_variants(variants, 'gate')
        # us-west-2 has no runs of the third type, so it uses the type's time in us-east-2 and is skipped too.
        self.assertEqual({row.instance_type for row in ranked}, {first, second})
        self.assertEqual(ranked[0].instance_type, first)
        self.assertEqual(output.getvalue().count(f'Cloud gate skips {third} in '), 2)
        # A median at the cap is still tried; a type without runs is never skipped.
        self.gate_history([(first, 'us-east-2', cap), (third, 'us-east-2', cap)])
        with redirect_stdout(StringIO()):
            self.assertEqual(len(worker.rank_variants(variants, 'gate')), len(variants))

    def test_a_region_whose_spot_quota_is_below_one_box_stays_in_the_order(self) -> None:
        worker, variants = self.steering_fixture()
        self.variant_prices(variants, {('us-west-2', 'm7a.8xlarge', 'us-west-2b'): '.1'})
        self.west_quota(31)
        ranked = worker.rank_variants(variants, 'gate')
        self.assertCountEqual(ranked, variants)
        self.assertCountEqual(ranked[-4:], variants[6:10])
        # One box fits at equality. An expired snapshot does not set the order.
        for west, age in ((32, 0), (0, conf.read(self.settings).whole('price_max_age_seconds') + 1)):
            with self.subTest(west=west, age=age):
                self.west_quota(west, age=age)
                self.assertEqual(worker.rank_variants(variants, 'gate')[0], variants[7])

    def test_every_type_above_max_gate_minutes_falls_back_before_launch(self) -> None:
        cap = conf.read(self.root / 'cloud_gate.conf').whole('max_gate_minutes') * 60
        self.gate_history([(size, ledger.text(region, 'region'), cap + 60)
                           for size in machines.listed('cpu', conf.read(self.root / 'cloud_gate.conf'))
                           for region in ledger.rows(self.deployment, 'regions')])
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(self.execute()['status'], 'fallback')
        self.assertIn('Cloud gate skips ', output.getvalue())
        self.assertEqual(self.fake.launches, [])
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent)

    def test_the_lowest_spot_price_per_hour_wins_over_a_lower_cost_per_run(self) -> None:
        worker, variants = self.steering_fixture()
        first, _second, third = machines.listed('cpu', conf.read(self.root / 'cloud_gate.conf'))
        # The third type costs less per hour but runs twice as long, so it costs more per run.
        self.variant_prices(variants, {(row.region, row.instance_type, row.zone): '.3' if row.instance_type == third else '.5'
                                       for row in variants})
        for runs in ([(first, 'us-east-2', 300), (third, 'us-east-2', 600)],
                     [(first, 'us-east-2', 900), (third, 'us-east-2', 600)]):
            with self.subTest(runs=runs):
                self.gate_history(runs)
                ranked = worker.rank_variants(variants, 'gate')
                self.assertEqual([row.instance_type for row in ranked[:4]], [third] * 4)

    def test_a_full_cheapest_region_falls_to_the_next_cheapest(self) -> None:
        worker, variants = self.steering_fixture()
        first, second, _third = machines.listed('cpu', conf.read(self.root / 'cloud_gate.conf'))
        self.variant_prices(variants, {(row.region, row.instance_type, row.zone):
            '.1' if row.region == 'us-west-2' else '.2' if row.instance_type == second else '.3' for row in variants})
        self.west_quota(64)
        self.assertEqual({row.region for row in worker.rank_variants(variants, 'gate')[:6]}, {'us-west-2'})
        # With no room for one box in us-west-2, the cheapest region with room comes first.
        self.west_quota(8)
        ranked = worker.rank_variants(variants, 'gate')
        self.assertEqual([(row.region, row.instance_type) for row in ranked[:4]],
                         [('us-east-2', second)] * 2 + [('us-east-2', first)] * 2)
        self.assertEqual({row.region for row in ranked[-6:]}, {'us-west-2'})

    def test_equal_cost_per_run_keeps_the_configured_type_order(self) -> None:
        worker, variants = self.steering_fixture()
        self.variant_prices(variants, {})
        ranked = worker.rank_variants(variants, 'gate')
        types = machines.listed('cpu', conf.read(self.root / 'cloud_gate.conf'))
        self.assertEqual([row.instance_type for row in ranked if row.region == 'us-east-2'], [size for size in types for _ in range(2)])

    def test_absent_stale_or_invalid_prices_preserve_configured_order(self) -> None:
        worker, variants = self.steering_fixture()
        self.assertEqual(worker.rank_variants(variants, 'gate'), variants)
        self.variant_prices(variants, {}, age=7201)
        self.assertEqual(worker.rank_variants(variants, 'gate'), variants)
        _ = (self.state / 'spot-prices.json').write_text('{')
        self.assertEqual(worker.rank_variants(variants, 'gate'), variants)

    def test_missing_prices_follow_priced_variants_of_the_same_size(self) -> None:
        worker, variants = self.steering_fixture()
        self.variant_prices([variants[6]], {})
        ranked = worker.rank_variants(variants, 'gate')
        self.assertEqual(ranked[0], variants[6])
        self.assertEqual(ranked[1:4], [variants[0], variants[1], variants[7]])
        self.assertEqual(ranked[-4:], [variants[4], variants[5], variants[10], variants[11]])

    def test_capacity_pause_ends_after_the_configured_first_pause(self) -> None:
        worker, variants = self.steering_fixture()
        self.variant_prices(variants, {('us-west-2', 'm7a.8xlarge', 'us-west-2b'): '.1',
                                      ('us-west-2', 'm7a.8xlarge', 'us-west-2a'): '.2'})
        seconds = cloud_gate.settings().whole('capacity_pause.initial_seconds')
        for code in ('InsufficientInstanceCapacity', 'InsufficientSpotCapacity', 'SpotMaxPriceTooLow'):
            with self.subTest(code=code):
                _ = (self.state / 'cloud-gate-launches.jsonl').write_text(json.dumps(dict(
                    time=self.now - seconds + 1, result='refused', region='us-west-2', instance_type='m7a.8xlarge',
                    availability_zone='us-west-2b', error_code=code)) + '\n')
                ranked = worker.rank_variants(variants, 'gate')
                self.assertEqual(ranked[0], variants[6])
                self.assertEqual(ranked[-1], variants[7])
        self.advance(1)
        self.assertEqual(worker.rank_variants(variants, 'gate')[0], variants[7])

    def test_quota_refusal_does_not_cool_a_region_after_a_box_ends(self) -> None:
        worker, variants = self.steering_fixture()
        self.record_running_gate('ended', 'm7a.8xlarge', 'us-west-2')
        self.advance(600)
        self.variant_prices(variants, {('us-west-2', 'm7a.8xlarge', 'us-west-2b'): '.1'})
        self.west_quota(32)
        self.book.resolve_gate('ended', ledger.GateTerminated(int(self.now), 'i-ended'))
        for code in ('MaxSpotInstanceCountExceeded', 'VcpuLimitExceeded'):
            with self.subTest(code=code):
                _ = (self.state / 'cloud-gate-launches.jsonl').write_text(json.dumps(dict(
                    time=self.now - 300, result='refused', region='us-west-2', instance_type='m7a.8xlarge',
                    availability_zone='us-west-2b', error_code=code)) + '\n')
                ranked = worker.rank_variants(variants, 'gate')
                self.assertEqual(ranked[0], variants[7])
                self.assertCountEqual(ranked, variants)
        self.variant_prices(variants, {('us-west-2', 'm7a.8xlarge', 'us-west-2b'): '.1'})
        self.assertEqual(worker.rank_variants(variants, 'gate')[0], variants[7])

    def test_live_gate_vcpus_rank_a_full_region_after_regions_with_room(self) -> None:
        worker, variants = self.steering_fixture()
        east, full, fits = variants[0], variants[7], variants[10]
        gpu = replace(full, instance_type='g6.xlarge')
        variants = [full, east, fits, gpu]
        self.record_running_gate('standard', 'm7a.4xlarge', 'us-west-2')
        self.record_running_gate('gpu', 'g6.2xlarge', 'us-west-2')
        self.record_running_gate('east', 'm7a.8xlarge', 'us-east-2')
        for priced in (True, False):
            with self.subTest(priced=priced):
                self.variant_prices(variants if priced else [], {
                    (full.region, full.instance_type, full.zone): '.1',
                    (fits.region, fits.instance_type, fits.zone): '.2',
                    (gpu.region, gpu.instance_type, gpu.zone): '.3'})
                self.west_quota(32, gpu_vcpus=12)
                ranked = worker.rank_variants(variants, 'gate')
                self.assertEqual(ranked[-1], full)
                self.assertCountEqual(ranked[:-1], [east, fits, gpu])
        self.advance(1200)
        self.variant_prices(variants, {(full.region, full.instance_type, full.zone): '.1'})
        self.west_quota(32, gpu_vcpus=12)
        self.assertEqual(worker.rank_variants(variants, 'gate')[0], full)

    def test_full_gpu_quota_preserves_the_standard_variant_with_room(self) -> None:
        worker, variants = self.steering_fixture()
        east, standard = variants[0], variants[7]
        gpu = replace(standard, instance_type='g6.xlarge')
        graphics_trial = 'g6.8xlarge'
        text_setting(self.root / 'cloud_gate.conf', 'test_machines', 'g6.xlarge gpu 4, g6.8xlarge gpu 32')
        self.record_running_gate('graphics', graphics_trial, 'us-west-2')
        self.variant_prices([east, standard, gpu], {
            (standard.region, standard.instance_type, standard.zone): '.2',
            (gpu.region, gpu.instance_type, gpu.zone): '.1'})
        self.west_quota(32, gpu_vcpus=32)
        self.assertEqual(worker.rank_variants([east, standard, gpu], 'gate'), [standard, east, gpu])

    def test_launch_quota_refusal_holds_until_a_later_launch_in_its_pool(self) -> None:
        worker, variants = self.steering_fixture()
        numeric_settings(self.root / 'cloud_gate.conf', {'capacity_pause.maximum_seconds': '30'})
        west = variants[7]
        self.record_running_gate('other', west.instance_type, west.region)
        self.variant_prices(variants, {(west.region, west.instance_type, west.zone): '.1'})
        self.fake.spot_history[west.region] = [dict(InstanceType=west.instance_type,
            AvailabilityZone=west.zone, SpotPrice='.1', Timestamp=datetime.fromtimestamp(self.now, UTC).isoformat())]
        self.west_quota(256)
        self.assertEqual(worker.rank_variants(variants, 'gate')[0], west)
        cloud_gate.append_launch(self.state, {'time': self.now, 'result': 'launched', 'region': west.region,
            'instance_type': west.instance_type}, gate_job=GATE_JOB_NOT_RECORDED)
        self.fake.refusals = ['MaxSpotInstanceCountExceeded']
        with mock.patch.object(time, 'time', return_value=self.now):
            self.assertEqual(worker.launch(self.folder, self.request, self.deployment), 'i-fixture')
        launches = [command for command in self.fake.commands if 'run-instances' in command]
        self.assertEqual([command[command.index('--region') + 1] for command in launches], ['us-west-2', 'us-east-2'])
        pool = ledger.SpotQuotaPool(west.region, ledger.SpotQuotaClass.STANDARD)
        self.assertEqual(self.book.read_snapshot().gate_quota_refusals, [ledger.GateQuotaRefusal(pool, 32, int(self.now))])
        ranked = worker.rank_variants(variants, 'gate')
        self.assertEqual(ranked[:6], variants[:6])
        self.assertCountEqual(ranked[6:], variants[6:])
        self.book.resolve_gate('other', ledger.GateTerminated(int(self.now) + 1, 'i-other'))
        self.advance(1)
        self.assertEqual(self.book.read_snapshot().gate_quota_refusals, [ledger.GateQuotaRefusal(pool, 32, int(self.now) - 1)])
        cloud_gate.append_launch(self.state, {'time': self.now, 'result': 'launched', 'region': west.region,
            'instance_type': 'g6.8xlarge'}, gate_job=GATE_JOB_NOT_RECORDED)
        self.assertEqual(worker.rank_variants(variants, 'gate')[0], variants[0])
        self.fake.spot_history[west.region].append(dict(InstanceType='c7a.8xlarge',
            AvailabilityZone=west.zone, SpotPrice='.2', Timestamp=datetime.fromtimestamp(self.now, UTC).isoformat()))
        for case in ('earlier send', 'same second', 'token recovery', 'uncertain retry', 'later send'):
            with self.subTest(case=case):
                attempt = case.replace(' ', '-')
                folder = self.root / attempt
                folder.mkdir()
                request = {**self.request, 'attempt': attempt}
                variant = replace(west, instance_type='c7a.8xlarge')
                launch: dict[str, object] = {'variant': 0, 'variants': [asdict(variant)]}
                if case == 'token recovery':
                    launch.update(region=west.region, zone=west.zone,
                                  arguments={'ClientToken': attempt + '-0', 'InstanceType': variant.instance_type})
                cloud_gate.save(folder / 'launch.json', launch)
                self.assertIsInstance(self.book.reserve_gate(self.settings, ledger.GateReservation(
                    attempt, int(self.now), int(self.now) + 1200, Decimal('.8'), Decimal('.02'))), ledger.GateReserved)
                sent: list[float] = []

                def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
                    if 'run-instances' in arguments:
                        sent.append(self.now)
                        if len(sent) == 1 and case in ('earlier send', 'same second', 'uncertain retry'):
                            self.advance(.25 if case == 'same second' else 1)
                            self.book.record_gate_quota_refusal(pool, self.now)
                            self.advance(.25 if case == 'same second' else 1)
                    return self.fake(arguments, **options)

                if case == 'uncertain retry':
                    self.fake.refusals = ['An error occurred (InternalFailure)']
                launch_worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 1, execute=transport), self.book,
                    self.settings, folder / 'reservation', clock=lambda: self.now, pause=self.advance)
                with mock.patch.object(time, 'time', side_effect=lambda: self.now):
                    self.assertEqual(launch_worker.launch(folder, request, self.deployment), 'i-fixture')
                self.assertEqual(len(sent), {'token recovery': 0, 'uncertain retry': 2}.get(case, 1))
                if case != 'later send':
                    refusal, = self.book.read_snapshot().gate_quota_refusals
                    self.assertEqual(refusal.pool, pool)
                    self.assertEqual(worker.rank_variants(variants, 'gate')[0], variants[0])
                self.advance(1)
        self.assertEqual(self.book.read_snapshot().gate_quota_refusals, [])
        self.assertEqual(worker.rank_variants(variants, 'gate')[0], west)
        self.record_running_gate('replacement', west.instance_type, west.region)
        self.assertEqual(worker.rank_variants(variants, 'gate')[0], west)

    def test_quota_refusal_at_zero_live_vcpus_expires_when_the_pause_ends(self) -> None:
        worker, variants = self.steering_fixture()
        numeric_settings(self.root / 'cloud_gate.conf', {'capacity_pause.maximum_seconds': '30'})
        east, west = variants[0], variants[7]
        variants = [east, west]
        self.variant_prices(variants, {(west.region, west.instance_type, west.zone): '.1'})
        self.assertEqual(worker.rank_variants(variants, 'gate'), [west, east])
        pool = ledger.SpotQuotaPool(west.region, ledger.SpotQuotaClass.STANDARD)
        self.book.record_gate_quota_refusal(pool, self.now)
        self.assertEqual(self.book.read_snapshot().gate_quota_refusals, [ledger.GateQuotaRefusal(pool, 0, int(self.now))])
        self.advance(29)
        self.assertEqual(worker.rank_variants(variants, 'gate'), [east, west])
        self.advance(1)
        self.assertEqual(worker.rank_variants(variants, 'gate'), [west, east])
        self.book.resolve_gate('attempt', ledger.GateAbsent(int(self.now)))
        self.assertEqual(self.book.read_snapshot().gate_quota_refusals, [])

    def test_resume_ranks_unsent_variants_again_without_reusing_a_token(self) -> None:
        worker, variants = self.steering_fixture()
        sent, second, third = variants[:3]
        cloud_gate.save(self.folder / 'launch.json', {'variant': 1, 'variants': [asdict(row) for row in variants]})
        self.fake.spot_history[sent.region] = [
            dict(InstanceType=row.instance_type, AvailabilityZone=row.zone, SpotPrice=price,
                 Timestamp=datetime.fromtimestamp(self.now, UTC).isoformat())
            for row, price in ((sent, '.01'), (second, '.81'), (third, '.10'))]
        self.assertEqual(worker.launch(self.folder, self.request, self.deployment), 'i-fixture')
        resumed, = self.fake.launches
        self.assertEqual(resumed['ClientToken'], 'attempt-1')
        self.assertEqual(resumed['InstanceType'], third.instance_type)
        journal = cloud_gate.read(self.folder / 'launch.json')
        self.assertEqual(ledger.rows(journal, 'variants')[:2], (asdict(sent), asdict(third)))

    def test_old_variant_offset_still_preserves_the_sent_request_index(self) -> None:
        worker, variants = self.steering_fixture()
        self.variant_prices(variants, {('us-west-2', 'm7a.8xlarge', 'us-west-2b'): '.1'})
        cloud_gate.save(self.folder / 'launch.json', {'variant': 1})
        self.assertEqual(worker.launch(self.folder, self.request, self.deployment), 'i-fixture')
        self.assertEqual(self.fake.launches[-1]['ClientToken'], 'attempt-1')
        self.assertEqual(self.fake.launches[-1]['NetworkInterfaces'], [{'DeviceIndex': 0, 'SubnetId': 'us-east-2b',
            'Groups': ['fixture-group'], 'AssociatePublicIpAddress': True}])
        self.assertEqual(cloud_gate.read(self.folder / 'launch.json')['variant'], 1)

    def test_remote_transfer_does_not_change_the_per_hour_order(self) -> None:
        worker, variants = self.steering_fixture()
        numeric_settings(self.root / 'cloud_gate.conf', {'remote_region_transfer_usd': '.005'})
        self.variant_prices(variants, {('us-west-2', 'm7a.8xlarge', 'us-west-2b'): '.46'})
        self.assertEqual(worker.rank_variants(variants, 'gate')[0], variants[7])
        # Short box times make the transfer cost larger than the price gap; the lowest USD per hour still wins.
        self.gate_history([('other.8xlarge', 'us-east-2', duration) for duration in (240, 300, 360)])
        self.assertEqual(worker.rank_variants(variants, 'gate')[0], variants[7])

    def test_regions_try_home_types_and_zones_before_west_and_keep_home_transfers(self) -> None:
        self.fake.spot_history['us-west-2'] = [
            dict(InstanceType=size, AvailabilityZone=zone, SpotPrice='.3',
                 Timestamp=datetime.fromtimestamp(self.now, UTC).isoformat())
            for size in ('m7a.8xlarge', 'm7a.4xlarge') for zone in ('a', 'b', 'us-west-2a', 'us-west-2b')]
        self.deployment['regions'] = [{**ledger.rows(self.deployment, 'regions')[0], 'region': region, 'image': 'ami-' + suffix,
            'template': 'template-' + suffix} for region, suffix in (('us-east-2', 'home'), ('us-west-2', 'west'))]
        ledger.rows(self.deployment, 'regions')[0]['cpu_image'] = 'ami-cpu-home'
        self.deployment['cpu_gate_packages'] = list(cloud_gate.settings().words('packages'))
        cloud_gate.save(self.state / 'gate-deployment.json', self.deployment)
        self.fake.refusals = ['InsufficientInstanceCapacity'] * 4
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 1, execute=self.fake), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        reply = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(reply['status'], 'complete')
        launches = [command for command in self.fake.commands if 'run-instances' in command]
        self.assertEqual([command[command.index('--region') + 1] for command in launches], ['us-east-2'] * 4 + ['us-west-2'])
        self.assertEqual([row['InstanceType'] for row in self.fake.launches],
                         ['m7a.8xlarge'] * 2 + ['m7a.4xlarge'] * 2 + ['m7a.8xlarge'])
        self.assertEqual([row['ImageId'] for row in self.fake.launches], ['ami-cpu-home'] * 4 + ['ami-west'])
        for row in self.fake.launches[:-1]:
            data = ledger.text(row, 'UserData')
            self.assertNotIn('nix-command flakes', data)
            _, boot = unpack_boot_script(data)
            self.assertIn('/etc/gate-tools/profile/bin', boot)
            self.assertNotIn('nix-command flakes', boot)
        _, boot = unpack_boot_script(ledger.text(self.fake.launches[-1], 'UserData'))
        self.assertIn('#git', boot)
        later = [command for command in self.fake.commands if 'terminate-instances' in command or 'describe-instances' in command]
        self.assertTrue(all(command[command.index('--region') + 1] == 'us-west-2' for command in later))
        transfers = [command for command in self.fake.commands if 's3api' in command]
        self.assertTrue(all(command[command.index('--region') + 1] == 'us-east-2' for command in transfers))
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].region, 'us-west-2')
        self.assertEqual(cloud_gate.read(self.folder / 'launch.json')['region'], 'us-west-2')
        self.assertTrue(all(row['region'] in ('us-east-2', 'us-west-2') for row in self.book.launches()))

    def current_files_fixture(self) -> None:
        repo = self.root / 'current-files-repo'
        repo.mkdir()
        _ = gate_source.git(repo, 'init', '-q')
        _ = gate_source.git(repo, 'config', 'user.name', 'Fixture')
        _ = gate_source.git(repo, 'config', 'user.email', 'fixture@example.invalid')
        _ = gate_source.git(repo, 'commit', '--allow-empty', '-qm', 'Fixture main')
        main = gate_source.git(repo, 'rev-parse', 'HEAD')
        _ = (repo / 'candidate').write_text('Current file')
        _ = gate_source.git(repo, 'add', 'candidate')
        _ = gate_source.git(repo, 'commit', '-qm', 'Fixture candidate')
        commit = gate_source.git(repo, 'rev-parse', 'HEAD')
        tree = gate_source.git(repo, 'rev-parse', 'HEAD^{tree}')
        gate_source.archive(repo, self.folder, (commit, main))
        self.request.update(commit=commit, tree=tree, origin_main=main,
                            origin_main_tree=gate_source.git(repo, 'rev-parse', main + '^{tree}'),
                            source_form=gate_source.SOURCE_FORM, source_key='')
        cloud_gate.save(self.folder / 'request.json', self.request)
        self.deployment['source_tool_paths'] = ['/nix/store/' + 'a' * 32 + '-fixture']
        regional = ledger.rows(self.deployment, 'regions')[0]
        self.deployment['regions'] = [{**regional, 'region': region}
                                      for region in ('us-east-2', 'us-west-2')]
        cloud_gate.save(self.state / 'gate-deployment.json', self.deployment)
        self.fake.result = self.result(commit=commit, tree=tree)

    def copy_source_upload_attempt(self, attempt: str) -> tuple[Path, dict[str, object]]:
        folder = self.root / attempt
        folder.mkdir()
        _ = (folder / gate_source.SOURCE_ARCHIVE).write_bytes((self.folder / gate_source.SOURCE_ARCHIVE).read_bytes())
        request = {**self.request, 'attempt': attempt}
        cloud_gate.save(folder / 'request.json', request)
        return folder, request

    def test_hung_pack_upload_uses_the_remaining_launch_budget_and_releases_the_lock(self) -> None:
        self.current_files_fixture()
        lock_path = self.root / 'build-targets' / cloud_gate.GATE_SOURCE_UPLOAD_LOCK
        timeouts: dict[str, object] = {}

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'put-object' not in arguments:
                return self.fake(arguments, **options)
            key = arguments[arguments.index('--key') + 1]
            timeouts[key] = options['timeout']
            if key.startswith('source/') and key.endswith('.pack'):
                with file_lock.exclusive(lock_path, wait=False) as access:
                    self.assertIs(access, LockResult.BUSY)
                timeout = cast(float, options['timeout'])
                self.advance(timeout)
                raise subprocess.TimeoutExpired('fixture pack upload', timeout)
            return self.fake(arguments, **options)

        for wait_s, timeout in ((20, 100.0), (110, 30.0)):
            with self.subTest(wait_s=wait_s):
                start = int(self.now)
                self.now = float(start)
                attempt = f'pack-{wait_s}'
                folder, request = self.copy_source_upload_attempt(attempt)
                request['expires'] = start + 250
                cloud_gate.save(folder / 'request.json', request)

                @contextmanager
                def acquire_after_wait(path: Path, seconds: float) -> Generator[LockResult]:
                    self.assertEqual(seconds, 120)
                    self.advance(wait_s)
                    with file_lock.exclusive_within(path, seconds - wait_s) as access:
                        yield access

                worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 30, execute=transport), self.book,
                    self.settings, folder / 'reservation', clock=lambda: self.now, pause=self.advance)
                with (mock.patch.object(cloud_gate, 'exclusive_within', side_effect=acquire_after_wait),
                      mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.GateTimeLimit(80, 2.0)),
                      mock.patch.object(cloud_gate, 'gate_startup_seconds', return_value=cloud_gate.GateStartupUnmeasured())):
                    outcome = worker.execute(folder, request, self.deployment)
                self.assertEqual(outcome['status'], 'fallback')
                self.assertIn("Command 'fixture pack upload' timed out", ledger.text(outcome, 'reason'))
                self.assertEqual(self.now, start + wait_s + timeout)
                self.assertEqual(timeouts[f'source/{attempt}.pack'], timeout)
                self.assertEqual(timeouts[f'requests/{attempt}.json'], 30)
                self.assertEqual(timeouts[f'requests/{attempt}.guest.py'], 30)
                with file_lock.exclusive(lock_path, wait=False) as access:
                    self.assertIs(access, LockResult.ACQUIRED)
                self.assertEqual(self.fake.launches, [])

    def test_current_files_uploads_serialize_across_workers(self) -> None:
        self.current_files_fixture()
        folder, request = self.copy_source_upload_attempt('second')
        lock_path = self.root / 'build-targets' / cloud_gate.GATE_SOURCE_UPLOAD_LOCK
        lock_path.parent.mkdir()
        lock_path.touch()
        lock_inode = lock_path.stat().st_ino
        flock = fcntl.flock
        first_started = threading.Event()
        release_first = threading.Event()
        second_checked = threading.Event()
        order: list[str] = []

        def observe_lock(file: int | TextIO, operation: int) -> None:
            try:
                flock(file, operation)
            except BlockingIOError:
                if os.fstat(file if isinstance(file, int) else file.fileno()).st_ino == lock_inode:
                    second_checked.set()
                raise

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'source/attempt.pack' in arguments:
                order.append('first starts')
                first_started.set()
                self.assertTrue(release_first.wait(TEST_HANG_GUARD_SECS))
                order.append('first ends')
            elif 'source/second.pack' in arguments:
                order.append('second starts')
                second_checked.set()
                order.append('second ends')
            else:
                return self.fake(arguments, **options)
            return subprocess.CompletedProcess(arguments, 1, '', 'The fixture stops after the upload')

        def run(attempt_folder: Path, attempt_request: dict[str, object]) -> dict[str, object]:
            worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 30, execute=transport), self.book,
                self.settings, attempt_folder / 'reservation', clock=lambda: self.now, pause=self.advance)
            return worker.execute(attempt_folder, attempt_request, self.deployment)

        with (mock.patch.object(fcntl, 'flock', side_effect=observe_lock), ThreadPoolExecutor(max_workers=2) as pool):
            first = pool.submit(run, self.folder, self.request)
            try:
                self.assertTrue(first_started.wait(TEST_HANG_GUARD_SECS))
                second = pool.submit(run, folder, request)
                self.assertTrue(second_checked.wait(TEST_HANG_GUARD_SECS))
            finally:
                release_first.set()
            for job in (first, second):
                self.assertEqual(job.result(timeout=TEST_HANG_GUARD_SECS),
                                 {'status': 'fallback', 'reason': 'The fixture stops after the upload'})
        self.assertEqual(order, ['first starts', 'first ends', 'second starts', 'second ends'])

    def test_style_failure_wins_over_source_expiry(self) -> None:
        self.current_files_fixture()
        worker = self.pack_worker()
        style_failed = threading.Event()
        remaining_s = 60

        def upload(_bucket: str, item: cloud_gate.Upload, _remaining_s: float) -> None:
            if item.kind == 'cargo-style':
                style_failed.set()
                raise AwsUnavailable('style upload refused')

        @contextmanager
        def expire_in_lock_wait(_path: Path, _seconds: float) -> Generator[LockResult]:
            nonlocal remaining_s
            self.assertTrue(style_failed.wait(TEST_HANG_GUARD_SECS))
            remaining_s = 0
            yield LockResult.BUSY

        with (mock.patch.object(worker, 'upload', side_effect=upload),
              mock.patch.object(cloud_gate, 'exclusive_within', side_effect=expire_in_lock_wait),
              self.assertRaisesRegex(AwsUnavailable, 'style upload refused')):
            _ = worker.upload_current_files(self.folder, self.request, self.deployment, lambda: remaining_s)

    def test_style_upload_does_not_start_without_launch_time(self) -> None:
        self.current_files_fixture()
        with self.assertRaisesRegex(AwsUnavailable, 'No launch time remains for the cargo-style upload'):
            _ = self.pack_worker().upload_current_files(self.folder, self.request, self.deployment, lambda: 0)
        self.assertFalse(any('source/attempt.style.tar.gz' in command for command in self.fake.commands))

    def style_upload_outcomes(self, transport: Callable[..., subprocess.CompletedProcess[str]], *, estimate_s: int = 0
                              ) -> dict[str, dict[str, object]]:
        """Run one attempt for each launch form that uploads the cargo-style pack. The request ends after 1200 s."""
        self.configure_gate('result_margin_s=60')
        budget = gate_record.GateTimeLimit(2 * estimate_s, 2.0) if estimate_s else gate_record.NoGateTimeLimit('fixture')
        outcomes: dict[str, dict[str, object]] = {}
        for attempt, region in (('bundle', 'fixture-region'), ('assigned-bundle', 'fixture-region'), ('pack', 'us-east-2')):
            if estimate_s and attempt == 'bundle':
                # Without an assignment, the upload limit is the request expiry and does not use the estimate.
                continue
            if attempt == 'pack':
                self.current_files_fixture()
                folder, request = self.copy_source_upload_attempt(attempt)
            else:
                folder = self.root / attempt
                folder.mkdir()
                _ = (folder / 'source.bundle').write_bytes(b'private bundle')
                request = {**self.request, 'attempt': attempt}
                if attempt == 'assigned-bundle':
                    request['placement_claim'] = attempt
            request['expires'] = int(self.now) + 1200
            cloud_gate.save(folder / 'request.json', request)
            worker = cloud_gate.GateWorker(AwsCli('fixture', region, 30, execute=transport), self.book,
                self.settings, folder / 'reservation', clock=lambda: self.now, pause=self.advance)
            with (mock.patch.object(gate_record, 'read_time_limit', return_value=budget),
                  mock.patch.object(cloud_gate, 'slow_module_seconds', return_value={})):
                outcomes[attempt] = worker.execute(folder, request, self.deployment)
        self.assertEqual(self.fake.launches, [])
        return outcomes

    def test_style_upload_gets_the_remaining_launch_time(self) -> None:
        timeouts: dict[str, float] = {}

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'put-object' in arguments:
                timeouts[arguments[arguments.index('--key') + 1]] = cast(float, options['timeout'])
                return subprocess.CompletedProcess(arguments, 1, '', 'The fixture stops after the upload')
            return self.fake(arguments, **options)

        for attempt in self.style_upload_outcomes(transport):
            with self.subTest(attempt=attempt):
                self.assertAlmostEqual(timeouts[f'source/{attempt}.style.tar.gz'], 1200, places=3)
                self.assertEqual(timeouts[f'requests/{attempt}.json'], 30)
                self.assertEqual(timeouts[f'requests/{attempt}.guest.py'], 30)

    def test_failed_style_upload_allows_fallback(self) -> None:
        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'put-object' in arguments and arguments[arguments.index('--key') + 1].endswith('.style.tar.gz'):
                return subprocess.CompletedProcess(arguments, 1, '',
                    'An error occurred (SlowDown) when calling the PutObject operation: fixture')
            return self.fake(arguments, **options)

        for attempt, outcome in self.style_upload_outcomes(transport).items():
            with self.subTest(attempt=attempt):
                self.assertEqual(outcome['status'], 'fallback')
                reason = ledger.text(outcome, 'reason')
                self.assertIn('cargo-style', reason)
                self.assertEqual(cloud_gate.launch_error_code(reason), 'SlowDown')

    def test_late_style_upload_allows_fallback(self) -> None:
        upload_s = 20

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'put-object' in arguments and arguments[arguments.index('--key') + 1].endswith('.style.tar.gz'):
                timeout = cast(float, options['timeout'])
                self.advance(min(upload_s, timeout))
                if timeout < upload_s:
                    raise subprocess.TimeoutExpired('fixture upload', timeout)
            return self.fake(arguments, **options)

        # The estimate and the reserve of 90 s leave 10 s for the upload.
        for attempt, outcome in self.style_upload_outcomes(transport, estimate_s=1100).items():
            with self.subTest(attempt=attempt):
                self.assertEqual(outcome['status'], 'fallback')
                self.assertRegex(ledger.text(outcome, 'reason'), 'timed out after .* seconds .*cargo-style')

    def test_small_inputs_upload_in_parallel_while_the_source_pack_lock_is_held(self) -> None:
        self.current_files_fixture()
        lock_path = self.root / 'build-targets' / cloud_gate.GATE_SOURCE_UPLOAD_LOCK
        lock_path.parent.mkdir()
        real_access = gate_source.source_write_access
        for attempt, lifetime, elapsed, grant in (
            ('request-expiry', 1, 1, False),
            ('latest-launch-lock-held', 250, 120, False),
            ('latest-launch-lock-granted', 250, 120, True),
        ):
            with self.subTest(attempt=attempt):
                start = int(self.now)
                self.now = float(start)
                folder, request = self.copy_source_upload_attempt(attempt)
                request.update(expires=start + lifetime, retry_launch={'variant': 0, 'variants': [
                    dict(region='us-east-2', instance_type='m7a.8xlarge', subnet_id='fixture-a', zone='a')]})
                cloud_gate.save(folder / 'request.json', request)
                inputs_ready = threading.Barrier(3, timeout=TEST_HANG_GUARD_SECS)
                inputs_released = threading.Barrier(4, timeout=TEST_HANG_GUARD_SECS)
                input_threads: set[int] = set()
                keys: list[str] = []
                waits: list[float] = []

                @contextmanager
                def track_access(directory: Path, deployment_id: str) -> Generator[None]:
                    with real_access(directory, deployment_id):
                        yield
                    if threading.get_ident() in input_threads:
                        _ = inputs_released.wait()

                def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
                    if 'put-object' in arguments:
                        key = arguments[arguments.index('--key') + 1]
                        keys.append(key)
                        if key.startswith('requests/') or key == f'source/{attempt}.style.tar.gz':
                            input_threads.add(threading.get_ident())
                            _ = inputs_ready.wait()
                    return self.fake(arguments, **options)

                budget = (gate_record.NoGateTimeLimit('fixture') if lifetime == 1
                          else gate_record.GateTimeLimit(80, 2.0))
                worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 30, execute=transport), self.book,
                    self.settings, folder / 'reservation', clock=lambda: self.now, pause=self.advance)
                with lock_path.open('a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)

                    def advance_lock_wait(seconds: float) -> None:
                        waits.append(seconds)
                        if len(waits) == 1:
                            _ = inputs_released.wait()
                            with account_stack_lock(self.state) as access:
                                self.assertIs(access, LockResult.ACQUIRED)
                            self.advance(elapsed)
                        if grant or len(waits) > 1:
                            fcntl.flock(lock, fcntl.LOCK_UN)

                    clock = SimpleNamespace(monotonic=lambda: self.now, sleep=advance_lock_wait)
                    with (mock.patch.object(file_lock, 'time', clock),
                          mock.patch.object(cloud_gate, 'exclusive_within', wraps=file_lock.exclusive_within) as wait_for_lock,
                          mock.patch.object(gate_source, 'source_write_access', side_effect=track_access),
                          mock.patch.object(gate_record, 'read_time_limit', return_value=budget),
                          mock.patch.object(cloud_gate, 'gate_startup_seconds', return_value=cloud_gate.GateStartupUnmeasured())):
                        outcome = worker.execute(folder, request, self.deployment)
                wait_for_lock.assert_called_once_with(lock_path, elapsed)
                self.assertEqual(len(waits), 1)
                self.assertEqual(self.now, start + elapsed)
                self.assertCountEqual(keys, [f'requests/{attempt}.json', f'requests/{attempt}.guest.py',
                                             f'source/{attempt}.style.tar.gz'])
                if lifetime == elapsed:
                    self.assertEqual(outcome, {'status': 'fallback',
                        'reason': 'The gate request expired before the source pack upload'})
                else:
                    box_s = cloud_gate.settings().whole('lifetime_minutes') * 60
                    self.assertEqual(outcome, {'status': gate_dispatch.RUN_WORD_REFUSED,
                        'reason': 'The one-box estimate is 40 s plus 90 s of reserve. '
                                  + f'The box lifetime is {box_s} s with 130 s left.'})
                self.assertEqual(self.fake.launches, [])
                booking = next(row for row in self.book.read_snapshot().gate_reservations if row.attempt == attempt)
                self.assertIsInstance(booking.state, ledger.GateAbsent)

    def test_launch_reads_the_current_result_margin_after_the_pack_wait(self) -> None:
        self.current_files_fixture()
        self.configure_gate('result_margin_s=60')
        self.request['expires'] = int(self.now) + 180
        cloud_gate.save(self.folder / 'request.json', self.request)

        @contextmanager
        def wait_for_pack(_path: Path, _seconds: float) -> Generator[LockResult]:
            self.advance(30)
            self.configure_gate('result_margin_s=100')
            yield LockResult.ACQUIRED

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 30, execute=self.fake), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        with (mock.patch.object(cloud_gate, 'exclusive_within', side_effect=wait_for_pack),
              mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.GateTimeLimit(80, 2.0))):
            outcome = worker.execute(self.folder, self.request, self.deployment)

        self.assertFalse(any('put-object' in call and 'source/attempt.pack' in call for call in self.fake.commands))
        lifetime = cloud_gate.settings().whole('lifetime_minutes') * 60
        self.assertEqual(outcome, {'status': gate_dispatch.RUN_WORD_REFUSED,
            'reason': 'The one-box estimate is 40 s plus 130 s of reserve. '
                      + f'The box lifetime is {lifetime} s with 150 s left.'})
        self.assertEqual(self.fake.launches, [])

    def test_pack_lock_wait_retries_when_the_result_margin_falls(self) -> None:
        self.current_files_fixture()
        self.configure_gate('result_margin_s=100')
        self.request['expires'] = int(self.now) + 250
        cloud_gate.save(self.folder / 'request.json', self.request)
        waits: list[float] = []

        @contextmanager
        def wait_for_pack(_path: Path, seconds: float) -> Generator[LockResult]:
            waits.append(seconds)
            if len(waits) == 1:
                self.advance(seconds)
                self.configure_gate('result_margin_s=60')
                yield LockResult.BUSY
            else:
                yield LockResult.ACQUIRED

        with (mock.patch.object(cloud_gate, 'exclusive_within', side_effect=wait_for_pack),
              mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.GateTimeLimit(80, 2.0)),
              mock.patch.object(cloud_gate, 'gate_startup_seconds', return_value=cloud_gate.GateStartupUnmeasured())):
            outcome = self.pack_worker().execute(self.folder, self.request, self.deployment)

        self.assertEqual(waits, [80, 40])
        self.assertEqual(sum('put-object' in call and 'source/attempt.pack' in call for call in self.fake.commands), 1)
        self.assertEqual(len(self.fake.launches), 1)
        self.assertEqual(outcome['status'], 'complete', outcome)

    def pack_worker(self) -> cloud_gate.GateWorker:
        return cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 30, execute=self.fake), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)

    def test_resumed_pack_launch_keeps_the_reserved_cap(self) -> None:
        self.current_files_fixture()
        self.assert_resumed_launch_keeps_the_reserved_cap('us-east-2')

    def test_resumed_bundle_launch_keeps_the_reserved_cap(self) -> None:
        self.assert_resumed_launch_keeps_the_reserved_cap('fixture-region')

    def assert_resumed_launch_keeps_the_reserved_cap(self, region: str) -> None:
        self.configure_gate('machines=m7a.8xlarge cpu 32')
        self.configure_targets('cap.claude-aws.claude_commands=0.80')
        self.reserve_gate_for_ranking()
        cloud_gate.save(self.folder / 'launch.json', {'variant': 0, 'variants': [
            dict(region=region, instance_type='m7a.8xlarge', subnet_id='fixture-a', zone='a')]})
        self.configure_targets('cap.claude-aws.claude_commands=1.20')
        self.fake.spot_history[region] = [dict(InstanceType='m7a.8xlarge', AvailabilityZone='a',
            SpotPrice='1.00', Timestamp=datetime.fromtimestamp(self.now, UTC).isoformat())]
        outcome = self.pack_worker().execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome, {'status': 'fallback', 'reason': cloud_gate.NO_LIVE_SPOT_OFFER})
        self.assertEqual(self.fake.launches, [])

    def test_pack_upload_ends_an_oversized_run_without_module_history(self) -> None:
        self.current_files_fixture()
        self.configure_gate('result_margin_s=60')
        for estimate, elapsed in ((1140, 0), (1100, 20)):
            with self.subTest(estimate=estimate):
                folder, request = self.copy_source_upload_attempt(f'oversized-{estimate}')

                def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
                    if 'put-object' in arguments and f'source/oversized-{estimate}.pack' in arguments:
                        self.advance(elapsed)
                    return self.fake(arguments, **options)

                worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 30, execute=transport), self.book,
                    self.settings, folder / 'reservation', clock=lambda: self.now, pause=self.advance)
                start = self.now
                with (mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.GateTimeLimit(2 * estimate, 2.0)),
                      mock.patch.object(cloud_gate, 'slow_module_seconds', return_value={})):
                    outcome = worker.execute(folder, request, self.deployment)
                self.assertEqual(self.now, start + elapsed)
                self.assertEqual(any(f'source/oversized-{estimate}.pack' in args for args in self.fake.commands), elapsed > 0)
                self.assertEqual(outcome['status'], gate_dispatch.RUN_WORD_REFUSED)
                self.assertIn(f'{estimate} s plus 90 s of reserve', ledger.text(outcome, 'reason'))
                self.assertEqual(self.fake.launches, [])

    def test_pack_upload_reports_all_excluded_variants(self) -> None:
        self.current_files_fixture()
        saved = run_cost.GatePlacement({}, frozenset(),
            frozenset(('m7a.4xlarge', region) for region in ('us-east-2', 'us-west-2')),
            {('m7a.8xlarge', region): Decimal(5000) for region in ('us-east-2', 'us-west-2')}, {})
        self.request[cloud_gate.GATE_PLACEMENT] = saved.payload()
        worker = self.pack_worker()
        outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome, {'status': 'fallback', 'reason': cloud_gate.NO_LIVE_SPOT_OFFER})
        self.assertEqual({row['reason'] for row in worker.dropped_offer_evidence.values()}, {'expired_run', 'slow_median'})
        self.assertFalse(any('put-object' in args for args in self.fake.commands))

    def test_pack_upload_stops_history_reads_at_request_expiry(self) -> None:
        self.current_files_fixture()

        def expire(*_args: object) -> gate_record.GateTimeLimit:
            self.advance(1200)
            return gate_record.GateTimeLimit(80, 2.0)

        with (mock.patch.object(gate_record, 'read_time_limit', side_effect=expire),
              mock.patch.object(cloud_gate, 'slow_module_seconds', return_value={}) as slow,
              mock.patch.object(cloud_gate, 'gate_startup_seconds', return_value=0.0) as startup):
            outcome = self.pack_worker().execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome, {'status': 'fallback', 'reason': cloud_gate.GATE_REQUEST_EXPIRED_BEFORE_LAUNCH})
        slow.assert_not_called()
        startup.assert_not_called()

    def test_slow_stop_alert_preserves_the_launch_refusal(self) -> None:
        self.current_files_fixture()
        blocked = self.root / 'blocked-state'
        _ = blocked.write_text('not a folder')

        def slow_alert(_key: str, _message: str) -> None:
            self.advance(200)

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'put-object' in arguments and any(arg.endswith('.pack') for arg in arguments):
                self.configure_gate('result_margin_s=100')
            return self.fake(arguments, **options)

        for stage, seconds in (('before-upload', 100), ('after-upload', 150), ('placement', 100)):
            with self.subTest(stage=stage):
                outcomes: list[dict[str, object]] = []
                for writable in (True, False):
                    self.configure_gate('result_margin_s=60')
                    attempt = stage + ('-saved' if writable else '-blocked')
                    folder, request = self.copy_source_upload_attempt(attempt)
                    if stage == 'placement':
                        request = {**fixture_request(self.now), 'attempt': attempt, 'source_key': ''}
                    request['expires'] = int(self.now) + seconds
                    cloud_gate.save(folder / 'request.json', request)
                    state = folder / 'state' if writable else blocked
                    worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 30, execute=transport), self.book,
                        self.settings, folder / 'reservation', clock=lambda: self.now, pause=self.advance)
                    with (mock.patch.dict(os.environ, {'XDG_STATE_HOME': str(state)}),
                          mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.GateTimeLimit(80, 2.0)),
                          mock.patch.object(cloud_gate, 'alert_gate_fault', side_effect=slow_alert) as alert,
                          redirect_stderr(StringIO())):
                        outcomes.append(worker.execute(folder, request, self.deployment))
                    if writable:
                        alert.assert_not_called()
                    else:
                        alert.assert_called_once()
                        self.assertGreater(self.now, ledger.instant(request, 'expires'))
                saved, failed = outcomes
                self.assertEqual(saved['status'], gate_dispatch.RUN_WORD_REFUSED)
                self.assertEqual(failed, saved)
                self.assertEqual(self.fake.launches, [])

    def test_pack_launch_reads_the_result_margin_after_spot_prices(self) -> None:
        self.current_files_fixture()
        self.configure_gate('result_margin_s=60')
        self.request['expires'] = int(self.now) + 180
        worker = self.pack_worker()
        save = cloud_gate.save

        def save_ranking(path: Path, row: dict[str, object]) -> None:
            save(path, row)
            if path == self.folder / 'launch.json':
                self.configure_gate('result_margin_s=100')

        with (mock.patch.object(cloud_gate, 'save', side_effect=save_ranking),
              mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.GateTimeLimit(160, 2.0))):
            outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['status'], gate_dispatch.RUN_WORD_REFUSED)
        self.assertIn('80 s plus 130 s of reserve', ledger.text(outcome, 'reason'))
        self.assertEqual(self.fake.launches, [])

    def test_pack_upload_refuses_when_only_an_excluded_variant_has_time(self) -> None:
        self.current_files_fixture()
        self.configure_gate('result_margin_s=60')
        self.request['expires'] = int(self.now) + 100
        cloud_gate.save(self.folder / 'request.json', self.request)
        self.deployment['regions'] = list(ledger.rows(self.deployment, 'regions')[:1])
        cloud_gate.save(self.state / 'gate-deployment.json', self.deployment)
        prior = {'attempt': 'prior-expiry', 'mode': 'gate', 'instance_type': 'm7a.4xlarge', 'region': 'us-east-2'}
        cloud_gate.append_launch(self.state, {**prior, 'time': self.now - 120, 'result': 'launched'},
                                 gate_job=StepJob('test-all'))
        cloud_gate.append_launch(self.state, {**prior, 'time': self.now - 60, 'result': 'expired'},
                                 gate_job=GATE_JOB_NOT_RECORDED)

        def history(vcpus: int, *_arguments: object) -> gate_record.GateTimeLimit | gate_record.NoGateTimeLimit:
            if vcpus == 16:
                return gate_record.NoGateTimeLimit('no passing history')
            return gate_record.GateTimeLimit(80, 2.0)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 30, execute=self.fake), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        with mock.patch.object(gate_record, 'read_time_limit', side_effect=history):
            outcome = worker.execute(self.folder, self.request, self.deployment)

        lifetime = cloud_gate.settings().whole('lifetime_minutes') * 60
        self.assertEqual(outcome, {'status': gate_dispatch.RUN_WORD_REFUSED,
            'reason': 'The one-box estimate is 40 s plus 90 s of reserve. '
                      + f'The box lifetime is {lifetime} s with 100 s left.'})
        self.assertFalse(any('put-object' in call for call in self.fake.commands))
        self.assertEqual(self.fake.launches, [])

    def test_pack_launch_uses_the_result_margin_set_during_the_upload(self) -> None:
        self.current_files_fixture()
        self.configure_gate('result_margin_s=60')
        self.request['expires'] = int(self.now) + 180
        cloud_gate.save(self.folder / 'request.json', self.request)

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'put-object' in arguments and 'source/attempt.pack' in arguments:
                self.advance(30)
                self.configure_gate('result_margin_s=100')
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 30, execute=transport), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        with mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.GateTimeLimit(80, 2.0)):
            outcome = worker.execute(self.folder, self.request, self.deployment)

        self.assertTrue(any('put-object' in call and 'source/attempt.pack' in call for call in self.fake.commands))
        lifetime = cloud_gate.settings().whole('lifetime_minutes') * 60
        self.assertEqual(outcome, {'status': gate_dispatch.RUN_WORD_REFUSED,
            'reason': 'The one-box estimate is 40 s plus 130 s of reserve. '
                      + f'The box lifetime is {lifetime} s with 150 s left.'})
        self.assertEqual(self.fake.launches, [])

    def test_pack_launch_uses_startup_history_recorded_during_the_upload(self) -> None:
        self.current_files_fixture()
        self.configure_gate('result_margin_s=60')
        self.request['expires'] = int(self.now) + 180
        cloud_gate.save(self.folder / 'request.json', self.request)

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'put-object' in arguments and 'source/attempt.pack' in arguments:
                self.advance(30)
                self.record_gate_startup(30)
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 30, execute=transport), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        with mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.GateTimeLimit(100, 2.0)):
            outcome = worker.execute(self.folder, self.request, self.deployment)

        self.assertTrue(any('put-object' in call and 'source/attempt.pack' in call for call in self.fake.commands))
        lifetime = cloud_gate.settings().whole('lifetime_minutes') * 60
        self.assertEqual(outcome, {'status': gate_dispatch.RUN_WORD_REFUSED,
            'reason': 'The one-box estimate is 50 s plus 120 s of reserve. '
                      + f'The box lifetime is {lifetime} s with 150 s left.'})
        self.assertEqual(self.fake.launches, [])

    def test_pack_launch_refuses_an_offer_above_the_cap_after_the_wait(self) -> None:
        self.current_files_fixture()
        self.configure_gate('machines=m7a.8xlarge cpu 32')
        self.configure_targets('cap.claude-aws.claude_commands=0.80')
        self.deployment['regions'] = list(ledger.rows(self.deployment, 'regions')[:1])
        cloud_gate.save(self.state / 'gate-deployment.json', self.deployment)
        offer: dict[str, object] = dict(InstanceType='m7a.8xlarge', AvailabilityZone='a', SpotPrice='0.90',
                                       Timestamp=datetime.fromtimestamp(self.now, UTC).isoformat())
        self.fake.spot_history['us-east-2'] = [offer]

        @contextmanager
        def wait_for_pack(_path: Path, _seconds: float) -> Generator[LockResult]:
            self.advance(30)
            self.configure_targets('cap.claude-aws.claude_commands=0.60')
            offer.update(SpotPrice='0.70', Timestamp=datetime.fromtimestamp(self.now, UTC).isoformat())
            yield LockResult.ACQUIRED

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 30, execute=self.fake), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        with mock.patch.object(cloud_gate, 'exclusive_within', side_effect=wait_for_pack):
            outcome = worker.execute(self.folder, self.request, self.deployment)

        self.assertEqual(outcome, {'status': 'fallback',
                                  'reason': 'No gate variant has a live Spot offer within the cap and available capacity'})
        self.assertTrue(any('put-object' in call and 'source/attempt.pack' in call for call in self.fake.commands))
        self.assertEqual(self.fake.launches, [])

    def test_pack_launch_uses_a_zone_that_becomes_affordable_during_the_wait(self) -> None:
        self.current_files_fixture()
        self.configure_gate('machines=m7a.8xlarge cpu 32')
        self.configure_targets('cap.claude-aws.claude_commands=0.80')
        self.deployment['regions'] = list(ledger.rows(self.deployment, 'regions')[:1])
        cloud_gate.save(self.state / 'gate-deployment.json', self.deployment)
        prices: list[dict[str, object]] = [
            dict(InstanceType='m7a.8xlarge', AvailabilityZone=zone, SpotPrice=price,
                 Timestamp=datetime.fromtimestamp(self.now, UTC).isoformat())
            for zone, price in (('a', '0.20'), ('b', '1.00'))]
        self.fake.spot_history['us-east-2'] = prices
        self.fake.refusals = ['InsufficientInstanceCapacity']

        @contextmanager
        def wait_for_pack(_path: Path, _seconds: float) -> Generator[LockResult]:
            self.advance(30)
            self.configure_targets('cap.claude-aws.claude_commands=1.20')
            prices[1].update(SpotPrice='0.30', Timestamp=datetime.fromtimestamp(self.now, UTC).isoformat())
            yield LockResult.ACQUIRED

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 30, execute=self.fake), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        with mock.patch.object(cloud_gate, 'exclusive_within', side_effect=wait_for_pack):
            outcome = worker.execute(self.folder, self.request, self.deployment)

        self.assertEqual(outcome['status'], 'complete')
        self.assertEqual([ledger.rows(launch, 'NetworkInterfaces')[0]['SubnetId'] for launch in self.fake.launches],
                         ['fixture-a', 'fixture-b'])
        for launch in self.fake.launches:
            market = ledger.mapping(launch['InstanceMarketOptions'])
            self.assertEqual(ledger.mapping(market['SpotOptions'])['MaxPrice'], '0.80')
        pack = next(i for i, call in enumerate(self.fake.commands) if 'put-object' in call and 'source/attempt.pack' in call)
        read, = (i for i, call in enumerate(self.fake.commands) if 'describe-spot-price-history' in call)
        self.assertLess(pack, read)

    def check_style_upload(self, region: str) -> None:
        commit = 'b' * 40
        self.request['style_commits'] = {'style': commit}
        pack = style_tools.path(self.state, commit)
        _ = pack.write_bytes(b'fixture style pack')
        worker = cloud_gate.GateWorker(AwsCli('fixture', region, 30, execute=self.fake), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')
        key = 'source/attempt.style.tar.gz'
        self.assertTrue(any('put-object' in args and key in args for args in self.fake.commands))
        boot = unpack_boot_script(ledger.text(self.fake.launches[0], 'UserData'))[1]
        self.assertIn(key, boot)
        self.assertIn(sha256(pack.read_bytes()).hexdigest(), boot)
        self.assertIn('nix-store --import', boot)
        self.assertNotIn('PATH="$box_dir/style:', boot)

    def test_clone_style_upload(self) -> None:
        self.check_style_upload('fixture-region')

    def test_pack_style_upload(self) -> None:
        self.current_files_fixture()
        self.check_style_upload('us-east-2')

    def test_missing_style_pack_stops_launch(self) -> None:
        style_tools.path(self.state, 'b' * 40).unlink()
        with mock.patch.object(style_tools, 'pack', side_effect=AssertionError('build after admission')):
            outcome = self.pack_worker().execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['status'], gate_dispatch.RUN_WORD_REFUSED)
        self.assertIn('Missing cargo-style pack', str(outcome))
        self.assertFalse(self.fake.launches)

    def test_missing_style_pin_stops_launch(self) -> None:
        del self.request['style_commits']
        outcome = self.execute()
        self.assertEqual(outcome['status'], gate_dispatch.RUN_WORD_REFUSED)
        self.assertIn('style_commits', str(outcome))
        self.assertFalse(self.fake.launches)

    def test_style_boot_failures_end_the_run(self) -> None:
        for cause in ('download', 'sha256', 'unpack', 'setup', 'import'):
            with self.subTest(cause=cause):
                folder = self.root / cause
                folder.mkdir()
                request = {**self.request, 'attempt': cause, 'source_key': ''}
                cloud_gate.save(folder / 'request.json', request)
                fake = FakeGateAws()
                fake.has_result = False
                reason = f'The box failed at stage cargo-style {cause} failed (exit 1)'
                fake.boot_error = reason
                worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 30, execute=fake), self.book,
                    self.settings, folder / 'reservation', clock=lambda: self.now, pause=self.advance)
                self.assertEqual(worker.execute(folder, request, self.deployment),
                                 {'status': gate_dispatch.RUN_WORD_REFUSED, 'reason': reason})

    def test_current_files_upload_once_and_use_a_signed_home_get_in_the_fallback_region(self) -> None:
        self.fake.spot_history['us-west-2'] = [
            dict(InstanceType=size, AvailabilityZone=zone, SpotPrice='.3',
                 Timestamp=datetime.fromtimestamp(self.now, UTC).isoformat())
            for size in ('m7a.8xlarge', 'm7a.4xlarge') for zone in ('a', 'b', 'us-west-2a', 'us-west-2b')]
        self.current_files_fixture()
        archive = self.folder / gate_source.SOURCE_ARCHIVE
        contents = archive.read_bytes()
        uploads: dict[str, bytes] = {}
        self.fake.refusals = ['InsufficientInstanceCapacity'] * 4
        started = int(self.now)

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'put-object' in arguments or 'run-instances' in arguments:
                with account_stack_lock(self.state) as access:
                    self.assertIs(access, LockResult.BUSY)
            if 'put-object' in arguments:
                key = arguments[arguments.index('--key') + 1]
                self.assertNotIn(key, uploads)
                self.assertEqual(arguments[arguments.index('--region') + 1], 'us-east-2')
                self.assertEqual(arguments[arguments.index('--bucket') + 1], 'fixture-bucket')
                uploads[key] = Path(arguments[arguments.index('--body') + 1]).read_bytes()
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 1, execute=transport), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')
        self.assertEqual(worker.box_region, 'us-west-2')
        key = 'source/attempt.pack'
        self.assertEqual(uploads, {key: contents, 'source/attempt.style.tar.gz': b'fixture style pack',
                                   'requests/attempt.json': (self.folder / 'request.json').read_bytes(),
                                   'requests/attempt.guest.py': gate_box.GUEST.encode()})
        expected = s3_presign.presign('GET', 'fixture-bucket.s3.us-east-2.amazonaws.com', key, 'us-east-2',
            s3_presign.SigningKey('fixture-access', 'fixture-secret', 'fixture-token'),
            datetime.fromtimestamp(started, UTC), ledger.instant(self.request, 'expires') - started)
        for launch in self.fake.launches:
            data = ledger.text(launch, 'UserData')
            _, boot = unpack_boot_script(data)
            self.assertIn(expected, boot)
            self.assertIn(sha256(contents).hexdigest(), boot)
            self.assertLess(len(data.encode()), 16 * 1024)
        saved = (self.folder / 'launch.json').read_text()
        self.assertNotIn('X-Amz-Signature=', saved)
        self.assertNotIn('UserData', saved)

    def test_cargo_box_checks_the_result_and_settles_the_booking(self) -> None:
        self.current_files_fixture()
        for attempt in ('passed', 'wrong-tree', 'lost', 'failed-log', 'passed-log'):
            with self.subTest(attempt=attempt):
                folder = self.root / attempt
                (folder / 'cargo').mkdir(parents=True)
                task = {**self.request, 'task': 'cargo', 'attempt': attempt, 'cargo_commit': 'local',
                        'cargo_tree': 'tree', 'arguments': ['--workspace'], 'nextest_version': '0.9.143', 'modules': []}
                cloud_gate.save(folder / 'request.json', task)
                for source in (folder, folder / 'cargo'):
                    _ = (source / gate_source.SOURCE_ARCHIVE).write_bytes(b'pack')
                fake = FakeGateAws()
                fake.result = {**task, 'verdict': 'pass', 'exit_code': 0, 'passed': 1, 'failed': 0, 'skipped': 0,
                               'crates': {'one': dict(passed=1, failed=0, skipped=0)}, 'memory_peak_bytes': 1,
                               'gate_s': 3, 'preparation_s': 1, 'build_s': 1, 'test_s': 1}
                if attempt.endswith('-log'):
                    fake.result['log_error'] = 'The log upload failed'
                    if attempt == 'failed-log':
                        fake.result.update(verdict='fail', exit_code=100, passed=0, failed=1,
                                           crates={'one': dict(passed=0, failed=1, skipped=0)})
                if attempt == 'wrong-tree':
                    fake.result['cargo_tree'] = 'other'
                if attempt == 'lost':
                    fake.has_result = False
                    fake.state = 'terminated'
                worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 1, execute=fake), self.book,
                    self.settings, folder / 'reservation', clock=lambda: self.now, pause=self.advance)
                outcome = worker.execute(folder, task, self.deployment)
                self.assertEqual(outcome['status'], 'complete' if attempt == 'passed' or attempt.endswith('-log') else 'machine-lost', outcome)
                if attempt.endswith('-log'):
                    row = cloud_gate_run.outcome_result(folder, outcome)
                    self.assertEqual(row['exit_code'], 100 if attempt == 'failed-log' else 0)
                self.assertTrue(fake.terminated)
                self.assertTrue(any(gate_source.cargo_key(task) in args for args in fake.commands))
                self.assertNotIn('.style.tar.gz', unpack_boot_script(ledger.text(fake.launches[0], 'UserData'))[1])
                self.assertIn(gate_source.cargo_key(task), unpack_boot_script(ledger.text(fake.launches[0], 'UserData'))[1])
                self.assertIsInstance(next(row.state for row in self.book.read_snapshot().gate_reservations
                                           if row.attempt == attempt), ledger.GateTerminated)
                self.assertFalse((folder / 'cargo' / gate_source.SOURCE_ARCHIVE).exists())

    def test_current_files_launch_refuses_while_teardown_has_the_lock(self) -> None:
        self.current_files_fixture()
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 1, execute=self.fake), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        with account_stack_lock(self.state) as access:
            self.assertIs(access, LockResult.ACQUIRED)
            result = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(result['status'], 'fallback')
        self.assertIn('account stack is busy', ledger.text(result, 'reason'))
        self.assertFalse(any('put-object' in args or 'run-instances' in args for args in self.fake.commands))

    def test_launch_timeout_hides_signed_links_and_keeps_the_booking_open(self) -> None:
        self.current_files_fixture()

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'run-instances' in arguments:
                payload = arguments[arguments.index('--cli-input-json') + 1]
                row = ledger.mapping(cast(object, json.loads(payload)))
                _, boot = unpack_boot_script(ledger.text(row, 'UserData'))
                self.assertIn('X-Amz-Signature=', boot)
                raise subprocess.TimeoutExpired(arguments, 1.5)
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 1, execute=transport), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        result = worker.execute(self.folder, self.request, self.deployment)
        reason = "Command 'ec2 run-instances' timed out after 1.5 seconds"
        self.assertEqual(result, {'status': 'fallback', 'reason': reason})
        history = self.book.launch_history_path.read_text()
        self.assertIn('TimeoutExpired: ' + reason, history)
        self.assertNotIn('X-Amz-Signature=', history)
        self.assertTrue(ledger.gate_is_open(self.book.read_snapshot().gate_reservations[0]))
        self.assertTrue((self.folder / gate_source.SOURCE_ARCHIVE).is_file())

    def test_launch_error_redacts_a_signed_url_and_its_query(self) -> None:
        self.current_files_fixture()

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'run-instances' in arguments:
                payload = arguments[arguments.index('--cli-input-json') + 1]
                row = ledger.mapping(cast(object, json.loads(payload)))
                _, boot = unpack_boot_script(ledger.text(row, 'UserData'))
                url = next(word.strip('"') for word in boot.split()
                           if word.startswith('"https://') and '/source/attempt.pack?' in word)
                self.assertIn('X-Amz-Signature=', url)
                return subprocess.CompletedProcess(arguments, 1, '', 'Launch reply: ' + url + ' ' + url.partition('?')[2])
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 1, execute=transport), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        result = worker.execute(self.folder, self.request, self.deployment)
        reason = 'Launch reply: [URL removed] [URL removed]'
        self.assertEqual(result, {'status': 'fallback', 'reason': reason})
        history = self.book.launch_history_path.read_text()
        self.assertIn(reason, history)
        self.assertNotIn('X-Amz-Signature=', history)
        self.assertTrue(ledger.gate_is_open(self.book.read_snapshot().gate_reservations[0]))

    def test_current_files_archive_remains_until_an_uncertain_launch_settles(self) -> None:
        self.current_files_fixture()
        self.fake.launch_timeouts = 1
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 1, execute=self.fake), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        archive = self.folder / gate_source.SOURCE_ARCHIVE
        self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'fallback')
        self.assertTrue(archive.is_file())
        self.assertTrue(ledger.gate_is_open(self.book.read_snapshot().gate_reservations[0]))
        self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')
        self.assertFalse(ledger.gate_is_open(self.book.read_snapshot().gate_reservations[0]))
        self.assertFalse(archive.exists())
        self.assertEqual(sum('put-object' in args and 'source/attempt.pack' in args for args in self.fake.commands), 1)
        self.assertEqual(len(self.fake.launches), 1)
        self.assertTrue(any('Name=client-token,Values=attempt-0' in args for args in self.fake.commands))

    def test_saved_west_launch_uses_its_region_and_token_after_type_change(self) -> None:
        self.fake.spot_history['us-west-2'] = [
            dict(InstanceType=size, AvailabilityZone=zone, SpotPrice='.3',
                 Timestamp=datetime.fromtimestamp(self.now, UTC).isoformat())
            for size in ('m7a.8xlarge', 'm7a.4xlarge') for zone in ('a', 'b', 'us-west-2a', 'us-west-2b')]
        regional = ledger.rows(self.deployment, 'regions')[0]
        self.deployment['regions'] = [{**regional, 'region': region} for region in ('us-east-2', 'us-west-2')]
        self.fake.refusals = ['InsufficientInstanceCapacity'] * 4
        interrupted = False
        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            nonlocal interrupted
            reply = self.fake(arguments, **options)
            if 'run-instances' in arguments and arguments[arguments.index('--region') + 1] == 'us-west-2' and not interrupted:
                interrupted = True
                raise subprocess.TimeoutExpired('aws run-instances', 1)
            return reply
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 1, execute=transport), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'fallback')
        saved = cloud_gate.read(self.folder / 'launch.json')
        self.assertEqual(saved['region'], 'us-west-2')
        self.assertNotIn('instance', saved)
        self.assertEqual(saved['arguments'], {'ClientToken': 'attempt-4', 'InstanceType': 'm7a.8xlarge'})
        path = self.root / 'cloud_gate.conf'
        _ = path.write_text(re.sub(r'(?m)^machines=.*$', 'machines=m7a.4xlarge cpu 16', path.read_text()))
        self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')
        query, = (args for args in self.fake.commands if 'Name=client-token,Values=attempt-4' in args)
        self.assertEqual(query[query.index('--region') + 1], 'us-west-2')
        self.assertEqual(len(self.fake.launches), 5)
        self.assertEqual(cloud_gate.read(self.folder / 'launch.json'),
                         {**saved, 'instance': 'i-fixture', 'launched_at': 1768435200})

    def test_launch_journal_keeps_only_metadata_and_recovers_a_legacy_token(self) -> None:
        self.current_files_fixture()
        self.fake.launch_timeouts = 1
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 1, execute=self.fake), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        path = self.folder / 'launch.json'
        self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'fallback')
        journal = cloud_gate.read(path)
        arguments, = self.fake.launches
        _, boot = unpack_boot_script(ledger.text(arguments, 'UserData'))
        self.assertIn('X-Amz-Signature=', boot)
        self.assertEqual(journal['arguments'], {'ClientToken': 'attempt-0', 'InstanceType': 'm7a.8xlarge'})
        self.assertNotIn('X-Amz-Signature=', path.read_text())

        cloud_gate.save(path, {**journal, 'arguments': arguments})
        self.fake.has_instance = False
        self.assertEqual(worker.execute(self.folder, self.request, self.deployment),
                         {'status': 'fallback', 'reason': 'The launch remains unconfirmed'})
        self.assertEqual(cloud_gate.read(path), journal)
        self.assertTrue(ledger.gate_is_open(self.book.read_snapshot().gate_reservations[0]))

        self.fake.has_instance = True
        self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')
        self.assertEqual(cloud_gate.read(path),
                         {**journal, 'instance': 'i-fixture', 'launched_at': 1768435200})
        queries = [row for row in self.fake.commands if 'Name=client-token,Values=attempt-0' in row]
        self.assertEqual(len(queries), 2)
        self.assertEqual(self.fake.launches, [arguments])

    def test_regional_reservations_share_one_daily_cap(self) -> None:
        numeric_settings(self.settings, {'daily_limit_usd': '.5'})
        first = self.book.reserve_gate(self.settings, ledger.GateReservation(
            'east', int(self.now), int(self.now) + 1200, Decimal('.8'), Decimal('.02'), region='us-east-2'))
        second = self.book.reserve_gate(self.settings, ledger.GateReservation(
            'west', int(self.now), int(self.now) + 1200, Decimal('.8'), Decimal('.02'), region='us-west-2'))
        self.assertIsInstance(first, ledger.GateReserved)
        self.assertIsInstance(second, ledger.GateCapReached)
        self.assertEqual([row.region for row in self.book.read_snapshot().gate_reservations], ['us-east-2'])

    def test_all_regions_refuse_before_local_fallback(self) -> None:
        self.deployment['regions'] = [{**ledger.rows(self.deployment, 'regions')[0], 'region': region} for region in ('us-east-2', 'us-west-2')]
        self.fake.refusals = ['InsufficientInstanceCapacity'] * 8
        reply = self.execute()
        self.assertEqual(reply['status'], 'fallback')
        self.assertEqual(len(self.fake.launches), 8)
        self.assertFalse(self.fake.terminated)

    def test_unsupported_type_skips_to_next_variant(self) -> None:
        self.fake.refusals = ['An error occurred (Unsupported): instance type is not supported'] * 2
        self.assertEqual(self.execute()['status'], 'complete')
        self.assertEqual(self.fake.launches[-1]['InstanceType'], 'm7a.4xlarge')

    def test_type_outside_the_deployed_stack_is_skipped(self) -> None:
        self.deployment['instance_types'] = ['m7a.4xlarge']
        self.assertEqual(self.execute()['status'], 'complete')
        self.assertEqual({launch['InstanceType'] for launch in self.fake.launches}, {'m7a.4xlarge'})

    def test_pinned_run_launches_only_its_type_and_saves_the_pin_in_each_launch_row(self) -> None:
        # List 931: a refused pinned type never moves the run to another type.
        self.request[BOX_TYPE_PIN] = 'm7a.8xlarge'
        self.fake.refusals = ['An error occurred (UnauthorizedOperation) when calling the RunInstances operation: fixture']
        with redirect_stdout(StringIO()):
            self.assertEqual(self.execute()['status'], gate_dispatch.AWS_CLOSED)
        self.assertEqual([launch['InstanceType'] for launch in self.fake.launches], ['m7a.8xlarge'])
        rows = [ledger.mapping(cast(object, json.loads(line)))
                for line in (self.state / 'cloud-gate-launches.jsonl').read_text().splitlines()]
        self.assertTrue(rows)
        self.assertEqual({row.get(BOX_TYPE_PIN) for row in rows}, {'m7a.8xlarge'})
        self.assertNotIn(REGION_PIN, rows[0])

    def test_a_merge_run_refuses_a_gpu_pin(self) -> None:
        override_fixture_settings(self.root / 'cloud_gate.conf',
                                  'machines=m7a.8xlarge cpu 32, m7a.4xlarge cpu 16\ntest_machines=g6.2xlarge gpu 8\n')
        self.request[BOX_TYPE_PIN] = 'g6.2xlarge'
        self.assertEqual(self.execute()['status'], gate_dispatch.AWS_CLOSED)
        self.assertEqual(self.fake.launches, [])

    def test_only_the_cpu_trial_worker_launches_an_extra_type(self) -> None:
        self.deployment['instance_types'] = ['c7a.large', 'm7a.8xlarge']
        region = {**ledger.rows(self.deployment, 'regions')[0], 'region': 'eu-west-1'}
        self.deployment['regions'] = [{**region, 'region': 'ap-south-1'}, region]
        cloud_gate.save(self.state / 'gate-deployment.json', self.deployment)
        self.request.update({BOX_TYPE_PIN: 'c7a.large', aws_trial.CPU_TRIAL_TYPE: 'c7a.large', 'named_modules': True})
        cloud_gate.save(self.folder / 'request.json', self.request)

        booking = ledger.gate_booking(cloud_gate.settings(), self.folder.name, int(self.now),
                                      ledger.instant(self.request, 'expires'))
        self.assertIsInstance(self.book.reserve_gate(self.settings, booking), ledger.GateReserved)
        api = AwsCli('build-scaler', 'fixture-region', 1, execute=self.fake)
        worker = cloud_gate.GateWorker(api, self.book, self.settings, self.folder / 'reservation.cgroup',
                                      clock=lambda: self.now, pause=self.advance, cpu_trial_type='c7a.large')
        with redirect_stdout(StringIO()):
            self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')
        launch, = self.fake.launches
        self.assertEqual(launch['InstanceType'], 'c7a.large')
        self.assertEqual(worker.size_vcpus, 2)
        self.assertEqual(worker.box_region, 'eu-west-1')
        market = ledger.mapping(launch['InstanceMarketOptions'])
        self.assertEqual(market['MarketType'], 'spot')
        self.assertEqual(ledger.mapping(market['SpotOptions'])['MaxPrice'], '0.80')
        for specification in ledger.rows(launch, 'TagSpecifications'):
            tags = {row['Key']: row['Value'] for row in ledger.rows(specification, 'Tags')}
            self.assertEqual(tags['Workload'], 'cloud-claude-gate')
            self.assertEqual(tags['ExpiresAt'], str(self.request['expires']))

        self.folder = self.root / 'regular'
        self.folder.mkdir()
        self.request.update(attempt=self.folder.name, source_key='')
        cloud_gate.save(self.folder / 'request.json', self.request)
        self.assertEqual(self.execute()['status'], gate_dispatch.AWS_CLOSED)
        self.assertEqual(self.fake.launches, [launch])

    def test_cpu_trial_prices_each_type_at_the_offer_for_the_box_it_launched(self) -> None:
        sizes = ('c7a.large', 'c7a.xlarge', 'c7a.4xlarge')
        override_fixture_settings(self.root / 'cloud_gate.conf', 'machines=c7a.4xlarge cpu 16')
        region = {**ledger.rows(self.deployment, 'regions')[0], 'region': 'eu-west-1'}
        self.deployment.update(regions=[region], instance_types=list(sizes))
        cloud_gate.save(self.state / 'gate-deployment.json', self.deployment)
        for size, price in zip(sizes, ('0.03', '0.06', '0.20'), strict=True):
            with self.subTest(size=size):
                folder = self.root / size
                folder.mkdir()
                request = {**self.request, 'attempt': size, BOX_TYPE_PIN: size, 'source_key': '', 'named_modules': True}
                cloud_gate.save(folder / 'request.json', request)
                booking = ledger.GateReservation(size, int(self.now), ledger.instant(request, 'expires'),
                    Decimal('.80'), Decimal('.02'), instance_type=size, mode=aws_trial.cpu_trial_scope('fixture'))
                self.assertIsInstance(self.book.reserve_gate(self.settings, booking), ledger.GateReserved)
                fake = FakeGateAws()
                fake.result = self.result()
                fake.result['attempt'] = size
                ledger.mapping(fake.result['record'])['id'] = 'gate-' + size
                launched = datetime.fromtimestamp(self.now, UTC).isoformat()
                fake.launch_reply = {'Instances': [{'InstanceId': 'i-fixture', 'LaunchTime': launched}]}
                fake.spot_history['eu-west-1'] = [
                    {'InstanceType': size, 'AvailabilityZone': 'a', 'SpotPrice': '0.001', 'Timestamp': launched},
                    {'InstanceType': size, 'AvailabilityZone': 'b', 'SpotPrice': price, 'Timestamp': launched},
                ]
                fake.refusals = ['InsufficientInstanceCapacity']
                worker = cloud_gate.GateWorker(AwsCli('fixture', 'eu-west-1', 1, execute=fake), self.book,
                    self.settings, folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance, cpu_trial_type=size)
                with redirect_stdout(StringIO()):
                    self.assertEqual(worker.execute(folder, request, self.deployment)['status'], 'complete')
                launch = cloud_gate.read(folder / 'launch.json')
                self.assertEqual(launch['zone'], 'b')
                self.assertEqual(launch[cloud_gate.CPU_TRIAL_OFFER_RATE], price)
                cost, settled = aws_trial.trial_cost(self.book, {size}, self.settings, int(self.now))
                self.assertTrue(settled)
                self.assertEqual(cost, Decimal(price) / 60 + Decimal('.02'))
                del launch[cloud_gate.CPU_TRIAL_OFFER_RATE]
                cloud_gate.save(folder / 'launch.json', launch)
                self.assertEqual(aws_trial.trial_cost(self.book, {size}, self.settings, int(self.now))[0],
                                 Decimal('.80') / 60 + Decimal('.02'))

    def test_cpu_trial_expiry_and_quota_refusal_leave_normal_placement_unchanged(self) -> None:
        size = 'm7a.4xlarge'
        regions = ('us-east-2', 'eu-west-1')
        regional = ledger.rows(self.deployment, 'regions')[0]
        self.deployment.update(regions=[{**regional, 'region': region} for region in regions], instance_types=[size])
        cloud_gate.save(self.state / 'gate-deployment.json', self.deployment)
        request = {**self.request, 'mode': gate.SuiteMode.TARGETED.value, 'named_modules': True,
                   BOX_TYPE_PIN: size, 'source_key': '', 'expires': int(self.now) + 60}
        cloud_gate.save(self.folder / 'request.json', request)
        booking = ledger.gate_booking(cloud_gate.settings(), self.folder.name, int(self.now),
                                      ledger.instant(request, 'expires'))
        self.assertIsInstance(self.book.reserve_gate(self.settings, booking), ledger.GateReserved)
        self.fake.refusals = ['VcpuLimitExceeded']
        self.fake.has_result = False
        self.fake.log = 'Runner: 1 module, whole machine, 16 CPUs\n'
        api = AwsCli('fixture', regions[0], 1, execute=self.fake)
        trial_worker = cloud_gate.GateWorker(api, self.book, self.settings, self.folder / 'trial-progress',
            clock=lambda: self.now, pause=self.advance, cpu_trial_type=size)
        normal_worker = cloud_gate.GateWorker(api, self.book, self.settings, self.folder / 'normal-progress',
            clock=lambda: self.now)
        variants = [cloud_gate.GateLaunchVariant(region, size, 'fixture-a', 'a') for region in regions]
        prices = [ledger.RegionalSpotPrice(region, 'a', size, Decimal('.20'), int(self.now)) for region in regions]
        mode = gate.SuiteMode.TARGETED.value
        policy = cloud_gate.cpu_trial_policy(cloud_gate.settings(), size)
        before = normal_worker.rank_variants(variants, mode, prices, live_policy=policy)
        with mock.patch.object(time, 'monotonic', side_effect=lambda: self.now), redirect_stdout(StringIO()):
            outcome = trial_worker.execute(self.folder, request, self.deployment)
        self.assertEqual(outcome, {'status': 'machine-lost', 'reason': 'The instance expired without a final result'})
        self.assertEqual(normal_worker.rank_variants(variants, mode, prices, live_policy=policy), before)
        self.assertEqual(len(before), 2)
        self.assertEqual(self.book.launches(), ())
        self.assertEqual(self.book.read_snapshot().gate_quota_refusals, [])
        rows = [ledger.mapping(cast(object, json.loads(line)))
                for line in (self.state / 'cpu-gate-trial-launches.jsonl').read_text().splitlines()]
        self.assertEqual([row['result'] for row in rows], ['refused', 'launched', 'expired'])
        self.assertEqual({row['mode'] for row in rows}, {cloud_gate.CPU_TRIAL_MODE})

    def test_a_pinned_run_launches_a_configured_cpu_type(self) -> None:
        override_fixture_settings(self.root / 'cloud_gate.conf',
                                  'machines=m7a.8xlarge cpu 32, m7a.4xlarge cpu 16\ntest_machines=g6.2xlarge gpu 8\n')
        self.request[BOX_TYPE_PIN] = 'm7a.4xlarge'
        with redirect_stdout(StringIO()):
            self.assertEqual(self.execute()['status'], 'complete')
        self.assertEqual({launch['InstanceType'] for launch in self.fake.launches}, {'m7a.4xlarge'})

    def test_the_gate_skips_an_off_type_that_the_stack_allows(self) -> None:
        override_fixture_settings(self.root / 'cloud_gate.conf',
                                  'machines=m7a.8xlarge cpu 32 off, m7a.4xlarge cpu 16')
        self.deployment['instance_types'] = ['m7a.8xlarge', 'm7a.4xlarge']
        with redirect_stdout(StringIO()):
            self.assertEqual(self.execute()['status'], 'complete')
        self.assertEqual([launch['InstanceType'] for launch in self.fake.launches], ['m7a.4xlarge'])

    def test_pin_with_no_deployed_row_declines_before_launch(self) -> None:
        self.request[REGION_PIN] = 'fixture-other-region'
        self.assertEqual(self.execute(), {'status': gate_dispatch.AWS_CLOSED,
                                          'reason': 'No deployed gate subnet matches --region fixture-other-region'})
        self.assertEqual(self.fake.launches, [])
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent)

    def test_unauthorized_type_is_skipped_for_the_next_type(self) -> None:
        self.fake.refusals = ['An error occurred (UnauthorizedOperation) when calling the RunInstances operation: fixture']
        self.assertEqual(self.execute()['status'], 'complete')
        self.assertEqual([launch['InstanceType'] for launch in self.fake.launches], ['m7a.8xlarge', 'm7a.4xlarge'])
        self.assertEqual(cloud_gate.read(self.folder / 'launch.json')['unauthorized_types'], ['m7a.8xlarge'])

    def test_unauthorized_last_type_falls_back(self) -> None:
        self.fake.refusals = ['An error occurred (UnauthorizedOperation) when calling the RunInstances operation: fixture'] * 2
        self.assertEqual(self.execute()['status'], gate_dispatch.AWS_CLOSED)
        self.assertEqual([launch['InstanceType'] for launch in self.fake.launches], ['m7a.8xlarge', 'm7a.4xlarge'])

    def test_unauthorized_variant_leaves_the_deferred_variant_available_without_headroom(self) -> None:
        denied = 'An error occurred (UnauthorizedOperation) when calling the RunInstances operation'
        capacity = 'InsufficientInstanceCapacity'
        refused = gate_dispatch.RUN_WORD_REFUSED
        large, small = 'm7a.8xlarge', 'm7a.4xlarge'
        for price_32, price_16 in (('0.20', '0.30'), ('0.30', '0.20')):
            order = (large, small) if price_32 < price_16 else (small, large)
            for seconds_32, seconds_16, refusals, status, calls in (
                (700, 100, (), 'complete', order[:1]),
                (700, 100, (capacity,), 'complete', order),
                (700, 100, (denied,), 'complete', order),
                (1000, 100, (), 'complete', (small,)),
                (1000, 100, (capacity,), 'complete', (small, large)),
                (1000, 100, (denied,), 'complete', (small, large)),
                (1000, 950, (denied,), 'complete', order),
                (1200, 100, (), 'complete', (small,)),
                (1200, 100, (capacity,), 'fallback', (small,)),
                (1200, 100, (denied,), refused, (small,)),
                (1200, 950, (denied,), refused, (small,)),
                (1200, 1200, (), refused, ()),
                (700, 100, (denied, capacity), 'fallback', order),
                (700, 100, (capacity, denied), 'fallback', order),
                (700, 100, (denied, denied), gate_dispatch.AWS_CLOSED, order),
            ):
                with self.subTest(order=order, seconds=(seconds_32, seconds_16), refusals=refusals):
                    fixture = CloudGateTests()
                    self.addCleanup(fixture.doCleanups)
                    fixture.setUp()
                    fixture.fake.spot_history['fixture-region'] = [
                        dict(InstanceType=size, AvailabilityZone='a', SpotPrice=price,
                             Timestamp=datetime.fromtimestamp(fixture.now, UTC).isoformat())
                        for size, price in (('m7a.8xlarge', price_32), ('m7a.4xlarge', price_16))]
                    module, = cast(list[str], fixture.request['modules'])
                    fixture.fake.refusals = list(refusals)

                    def slow_times(_modules: Sequence[str], vcpus: int) -> dict[str, float]:
                        return {module: seconds_32 if vcpus == 32 else seconds_16}

                    with (mock.patch.object(cloud_gate, 'slow_module_seconds', side_effect=slow_times),
                          mock.patch.object(gate_record, 'read_time_limit', return_value=gate_record.GateTimeLimit(200, 2.0)),
                          redirect_stdout(StringIO()) as output):
                        outcome = fixture.execute()
                    self.assertEqual(outcome['status'], status)
                    self.assertEqual([launch['InstanceType'] for launch in fixture.fake.launches], list(calls))
                    if status == refused:
                        self.assertEqual(outcome['reason'], 'The one-box estimate is 1200 s plus 61 s of reserve. '
                                         + 'The box lifetime is 1200 s with 1200 s left.')
                    self.assertNotIn('Use the previous admission check.', output.getvalue())

    def test_stack_without_a_configured_type_falls_back_before_launch(self) -> None:
        self.deployment['instance_types'] = ['c7a.4xlarge']
        self.assertEqual(self.execute()['status'], gate_dispatch.AWS_CLOSED)
        self.assertEqual(self.fake.launches, [])
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent)

    def test_expired_pending_sweep_searches_both_regions(self) -> None:
        path = self.root / 'cloud_gate.conf'
        _ = path.write_text(re.sub(r'(?m)^(regions|spot_candidate_regions)=.*$',
                                  r'\1=us-east-2 us-west-2', path.read_text()))
        _ = self.book.reserve_gate(self.settings, ledger.GateReservation(
            'lost', int(self.now), int(self.now) + 1, Decimal('.8'), Decimal('.02')))
        self.advance(2)
        self.fake.has_instance = False
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 1, execute=self.fake), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now)
        with mock.patch.object(cloud_gate, 'process_start', return_value=Gone()):
            worker.reconcile()
        calls = [command for command in self.fake.commands if 'describe-instances' in command]
        self.assertEqual([command[command.index('--region') + 1] for command in calls], ['us-east-2', 'us-west-2'])
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent)

    def test_complete_result_keeps_log_and_confirms_termination(self) -> None:
        outcome = self.execute()
        self.assertEqual(outcome['status'], 'complete')
        self.assertEqual((self.folder / 'gate.log').read_text(), 'fixture cloud output\n')
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateTerminated)
        self.assertTrue(self.fake.terminated)

    def test_box_end_uses_result_receipt_only_with_a_valid_final_result(self) -> None:
        for result_state in ('valid', 'absent', 'invalid', 'receipt write failed', 'receipt warning failed'):
            with self.subTest(result_state=result_state):
                stderr_closed = result_state == 'receipt warning failed'
                receipt_write_failed = result_state == 'receipt write failed' or stderr_closed
                valid_result = result_state == 'valid' or receipt_write_failed
                attempt = 'end-' + result_state
                folder = self.root / attempt
                folder.mkdir()
                request = {**self.request, 'attempt': attempt, 'source_key': ''}
                cloud_gate.save(folder / 'request.json', request)
                self.fake = FakeGateAws()
                self.fake.result = {**self.result(1 if receipt_write_failed else 0), 'attempt': attempt}
                ledger.mapping(self.fake.result['record'])['id'] = 'gate-' + attempt
                self.fake.has_result = result_state != 'absent'
                if result_state == 'invalid':
                    self.fake.result['tree'] = 'other-tree'
                self.fake.state = 'running' if valid_result else 'shutting-down'
                received_at = int(self.now)
                if receipt_write_failed:
                    self.fake.result['result_put_started_at'] = received_at - 1

                def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
                    if 'terminate-instances' in arguments:
                        pending = self.book.read_gate_booking(attempt)
                        assert pending is not None and isinstance(pending.cleanup, ledger.GateCleanupPending)
                        self.assertEqual(pending.cleanup.result_seen_at,
                                         received_at if valid_result else ledger.GATE_RESULT_NOT_RECEIVED)
                        self.advance(16)
                    return self.fake(arguments, **options)

                def replacement(path: Path, content: str | bytes, *, mode: int) -> AbstractContextManager[Path]:
                    if path == folder / cloud_gate.RESULT_FILE:
                        raise OSError(errno.ENOSPC, 'fixture receipt write')
                    return atomic_file.prepared_replacement(path, content, mode=mode)

                worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=transport),
                    self.book, self.settings, folder / 'reservation', clock=lambda: self.now, pause=self.advance)
                with redirect_stderr(StringIO()) as errors, ExitStack() as fault:
                    if receipt_write_failed:
                        _ = fault.enter_context(mock.patch.object(cloud_gate, 'prepared_replacement', new=replacement))
                    if stderr_closed:
                        reader, writer = os.pipe()
                        os.close(reader)
                        pipe = fault.enter_context(TextIOWrapper(os.fdopen(writer, 'wb', buffering=0), write_through=True))
                        _ = fault.enter_context(redirect_stderr(pipe))
                    outcome = worker.execute(folder, request, self.deployment)
                self.assertEqual(outcome['status'], 'complete' if valid_result else 'machine-lost')
                reservation = next(row for row in self.book.read_snapshot().gate_reservations if row.attempt == attempt)
                self.assertEqual(reservation.state, ledger.GateTerminated(received_at, 'i-fixture'))
                self.assertEqual(reservation.termination_observed_at, received_at + 16)
                self.assertTrue(self.fake.terminated)
                if result_state == 'receipt write failed':
                    self.assertIn('Cannot save the cloud gate result receipt.', errors.getvalue())
                    self.assertIn('fixture receipt write', errors.getvalue())
                if receipt_write_failed:
                    self.assertEqual(cloud_gate_run.outcome_result(folder, outcome), self.fake.result)
                    self.assertEqual((folder / 'gate.log').read_text(), self.fake.log)
                    self.assertEqual(self.book.launches()[-1]['result'], 'finished')

    def test_saved_image_changes_only_the_launch_image(self) -> None:
        self.assertEqual(self.execute()['status'], 'complete')
        official = self.fake.launches[-1]
        ledger.rows(self.deployment, 'regions')[0]['image'] = 'ami-saved-gate'
        self.folder = self.root / 'saved-image-attempt'
        self.folder.mkdir()
        self.request = {**self.request, 'attempt': self.folder.name, 'source_key': ''}
        self.fake.result = {**self.result(), 'attempt': self.folder.name}
        ledger.mapping(self.fake.result['record'])['id'] = 'gate-' + self.folder.name
        self.assertEqual(self.execute()['status'], 'complete')
        saved = self.fake.launches[-1]
        self.assertEqual(saved['ImageId'], 'ami-saved-gate')
        self.assertEqual({key: value for key, value in saved.items() if key not in ('ImageId', 'ClientToken', 'UserData', 'TagSpecifications')},
                         {key: value for key, value in official.items() if key not in ('ImageId', 'ClientToken', 'UserData', 'TagSpecifications')})

    def test_poll_read_timeout_retries_and_completes(self) -> None:
        self.fake.read_timeouts = ['list-objects-v2', 'get-object']
        self.assertEqual(self.execute()['status'], 'complete')
        self.assertEqual(sum('list-objects-v2' in command for command in self.fake.commands), 3)
        reads = [command[command.index('--key') + 1] for command in self.fake.commands if 'get-object' in command]
        self.assertEqual(reads, ['artifacts/attempt/' + name
                                for name in ('result.json', 'result.json', 'gate.log')])
        self.assertEqual(len(self.fake.launches), 1)
        self.assertTrue(self.fake.terminated)

    def outage_worker(self, outage: Callable[[list[str]], bool]) -> cloud_gate.GateWorker:
        """A worker whose AWS calls fail with a connect error while outage(arguments) is true."""
        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if outage(list(arguments)):
                self.fake.commands.append(list(arguments))
                region = arguments[arguments.index('--region') + 1]
                return subprocess.CompletedProcess(list(arguments), 255, '',
                    f'Could not connect to the endpoint URL: "https://ec2.{region}.amazonaws.com/"')
            return self.fake(arguments, **options)
        return cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)

    def test_short_poll_outage_keeps_the_box_and_completes(self) -> None:
        self.fake.has_result = False
        failed = 0
        def outage(arguments: list[str]) -> bool:
            nonlocal failed
            if 'list-objects-v2' not in arguments or failed == 3:
                return False
            failed += 1
            self.fake.has_result = failed == 3
            return True
        with redirect_stdout(StringIO()) as output:
            outcome = self.outage_worker(outage).execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['status'], 'complete')
        self.assertEqual(output.getvalue().count('Cloud gate poll skipped:'), 3)
        self.assertEqual(len(self.fake.launches), 1)
        self.assertTrue(self.fake.terminated)

    def test_long_poll_outage_ends_the_cloud_try_after_observe_outage_s(self) -> None:
        for operation, interval in (('describe-instances', 30), ('list-objects-v2', 2)):
            with self.subTest(operation=operation):
                self.fake = FakeGateAws()
                self.fake.has_result = False
                self.folder = self.root / operation
                self.folder.mkdir()
                request = {**self.request, 'attempt': operation, 'source_key': ''}
                cloud_gate.save(self.folder / 'request.json', request)
                started = self.now
                failed_checks: list[float] = []
                instance_checks: list[float] = []

                def outage(arguments: list[str]) -> bool:
                    if self.fake.terminated:
                        return False
                    if 'describe-instances' in arguments:
                        instance_checks.append(self.now - started)
                    if operation not in arguments:
                        return False
                    failed_checks.append(self.now - started)
                    return True

                with redirect_stdout(StringIO()), mock.patch.object(time, 'monotonic', side_effect=lambda: self.now):
                    outcome = self.outage_worker(outage).execute(self.folder, request, self.deployment)
                self.assertEqual(failed_checks, list(range(0, 181, interval)))
                self.assertEqual(instance_checks, list(range(0, 181, 30)))
                self.assertEqual(outcome['status'], 'machine-lost')
                self.assertIn('Could not connect to the endpoint', str(outcome['reason']))
                self.assertGreaterEqual(self.now - started, cloud_gate.settings().number('observe_outage_s'))
                self.assertTrue(self.fake.terminated)
                reservation = next(row for row in self.book.read_snapshot().gate_reservations if row.attempt == operation)
                self.assertIsInstance(reservation.state, ledger.GateTerminated)

    def test_termination_repeats_through_an_outage(self) -> None:
        failed = False
        def outage(arguments: list[str]) -> bool:
            nonlocal failed
            if 'terminate-instances' in arguments and not failed:
                failed = True
                return True
            return False
        with redirect_stderr(StringIO()) as errors:
            outcome = self.outage_worker(outage).execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['status'], 'complete')
        self.assertIn('paired cleanup: terminate-instances: AwsUnavailable', errors.getvalue())
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateTerminated)

    def test_termination_timeout_retries_after_saving_the_verdict(self) -> None:
        stops = 0

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            nonlocal stops
            if 'terminate-instances' in arguments:
                stops += 1
                saved = cloud_gate.read(self.folder / 'outcome.json')
                self.assertTrue(gate_box.decode_run(cloud_gate_run.outcome_result(self.folder, saved)['gate']).passed)
                if stops == 1:
                    raise subprocess.TimeoutExpired('terminate-instances', 1)
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        with mock.patch.object(cloud_gate, 'alert_gate_fault') as alert:
            outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['status'], 'complete')
        self.assertEqual(stops, 2)
        self.assertIn('describe-instances', self.fake.commands[-1])
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateTerminated)
        alert.assert_not_called()

    def test_termination_errors_omit_aws_response_text(self) -> None:
        private_detail = 'i-private arn:aws:iam::' + '1234' + '56789012' + ':role/fixture'
        error_codes = iter(('ServiceUnavailable', 'UnauthorizedOperation'))

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'describe-instances' in arguments and self.fake.terminated:
                code = next(error_codes)
                return subprocess.CompletedProcess(arguments, 255, '',
                    f'An error occurred ({code}) when calling the DescribeInstances operation: {private_detail}')
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        with (redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors,
              mock.patch.object(cloud_gate, 'alert_gate_fault') as alert):
            outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['status'], 'complete')
        self.assertTrue(gate_box.decode_run(cloud_gate_run.outcome_result(self.folder, outcome)['gate']).passed)
        alert.assert_called_once_with('aws-gate-stop-attempt',
            'AWS gate attempt: termination of i-fixture in fixture-region is unconfirmed.')
        self.assertIn('paired cleanup: describe-instances: ServiceUnavailable\n', errors.getvalue())
        for channel in (output.getvalue(), errors.getvalue()):
            self.assertNotIn('i-private', channel)
            self.assertNotIn('arn:aws:', channel)
        booking, = self.book.read_snapshot().gate_reservations
        self.assertIsInstance(booking.cleanup, ledger.GateCleanupPending)

    def test_termination_traceback_omits_aws_response_text(self) -> None:
        private_detail = 'i-private arn:aws:iam::fixture-account:role/fixture'
        read = cloud_gate.read

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'describe-instances' in arguments and self.fake.terminated:
                return subprocess.CompletedProcess(arguments, 255, '',
                    'An error occurred (UnauthorizedOperation) when calling the DescribeInstances operation: '
                    + private_detail)
            return self.fake(arguments, **options)

        def read_launch(path: Path) -> dict[str, object]:
            if path == self.folder / 'launch.json' and self.fake.terminated:
                raise OSError('The launch record is unavailable')
            return read(path)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        with mock.patch.object(cloud_gate, 'read', side_effect=read_launch), redirect_stderr(StringIO()) as errors:
            outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['status'], 'complete')
        self.assertIn('termination not confirmed', errors.getvalue())
        self.assertIn('paired cleanup: describe-instances: UnauthorizedOperation', errors.getvalue())
        self.assertNotIn('i-private', errors.getvalue())
        self.assertNotIn('arn:aws:', errors.getvalue())

    def test_unconfirmed_termination_omits_private_s3_details_from_the_retry(self) -> None:
        private_detail = 'arn:aws:s3:::fixture-private-bucket'
        self.fake.state = 'shutting-down'
        self.fake.confirm_termination = False

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'list-objects-v2' in arguments:
                return subprocess.CompletedProcess(arguments, 255, '',
                    'An error occurred (AccessDenied) when calling the ListObjectsV2 operation: ' + private_detail)
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        with redirect_stderr(StringIO()) as errors:
            outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['status'], 'machine-lost')
        self.assertIn('Termination is unconfirmed; the expiry function still owns cleanup', errors.getvalue())
        self.assertNotIn(private_detail, errors.getvalue())
        self.assertNotIn(private_detail, str(outcome['reason']))

    def test_unreachable_region_moves_the_launch_to_the_next_region(self) -> None:
        self.deployment['regions'] = [{**ledger.rows(self.deployment, 'regions')[0], 'region': region}
                                      for region in ('us-east-2', 'us-west-2')]
        def outage(arguments: list[str]) -> bool:
            return 'run-instances' in arguments and arguments[arguments.index('--region') + 1] == 'us-east-2'
        with redirect_stdout(StringIO()) as output:
            outcome = self.outage_worker(outage).execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['status'], 'complete')
        launches = [command[command.index('--region') + 1] for command in self.fake.commands if 'run-instances' in command]
        self.assertEqual(launches, ['us-east-2', 'us-east-2', 'us-west-2'])
        self.assertIn('Cloud gate skips us-east-2:', output.getvalue())
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].region, 'us-west-2')

    def test_a_gate_quota_refusal_does_not_try_a_gpu_type(self) -> None:
        self.fake.refusals = ['VcpuLimitExceeded']
        self.assertEqual(self.execute()['status'], 'fallback')
        self.assertEqual([row['InstanceType'] for row in self.fake.launches], ['m7a.8xlarge'])

    def test_connect_failure_after_an_uncertain_launch_keeps_the_first_token(self) -> None:
        regional = ledger.rows(self.deployment, 'regions')[0]
        self.deployment['regions'] = [{**regional, 'region': region} for region in ('us-east-2', 'us-west-2')]
        self.fake.refusals = ['An error occurred (InternalFailure)', 'EndpointConnectionError']
        self.assertEqual(self.execute()['status'], 'fallback')
        first = cloud_gate.read(self.folder / 'launch.json')
        self.assertEqual(first['region'], 'us-east-2')
        self.assertEqual(len(self.fake.launches), 2)
        self.assertEqual(self.fake.launches[0], self.fake.launches[1])
        self.assertEqual(self.fake.launches[0]['ClientToken'], ledger.mapping(first['arguments'])['ClientToken'])
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)

        self.fake.has_instance = False
        self.assertEqual(self.execute(), {'status': 'fallback', 'reason': 'The launch remains unconfirmed'})
        self.assertEqual(cloud_gate.read(self.folder / 'launch.json'), first)
        self.assertEqual(len(self.fake.launches), 2)
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)

        self.fake.has_instance = True
        self.assertEqual(self.execute()['status'], 'complete')
        self.assertEqual(len(self.fake.launches), 2)
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateTerminated)

    def test_worker_checks_the_lane_and_switch_at_the_launch_boundary(self) -> None:
        registry = self.root / 'build_targets.conf'
        _ = write_config_fixture(registry, 'targets=claude-aws\nkind.claude-aws=scaler\n'
            + 'settings.claude-aws=cloud_gate.conf\nenabled.claude-aws=on\n')
        claim = placement.ProviderClaimReference('scaler', 'claude-aws', WHOLE_MAC, 'claim', 'episode', 'attempt')
        binding = gate_dispatch.GateDispatchBinding(claim, self.root / 'journal.json', self.book.directory, registry, self.settings)
        dispatch = gate_dispatch.GateDispatchRecord(binding, placement.ClaimHolderIdentity('host', 1, '1'))
        for switch, value in (('lanes.claude-aws.claude_commands', '0'), ('enabled.claude-aws', 'off')):
            with self.subTest(switch=switch):
                folder = self.root / switch
                folder.mkdir()
                self.configure_targets('enabled.claude-aws=on\nlanes.claude-aws.claude_commands=8\n')
                request = {**self.request, 'attempt': folder.name, 'source_key': '', 'placement_claim': claim.claim_id}
                cloud_gate.save(folder / 'request.json', request)

                def disable_at_launch(_sidecar: Path, progress: cloud_progress.CloudProgress) -> None:
                    if progress.stage == 'launch':
                        override_fixture_settings(registry, f'{switch}={value}\n')

                worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
                    self.book, self.settings, folder / 'progress', clock=lambda: self.now, pause=self.advance,
                    dispatch=dispatch)
                with mock.patch.object(cloud_progress, 'publish', side_effect=disable_at_launch):
                    outcome = worker.execute(folder, request, self.deployment)
                self.assertEqual(outcome['status'], gate_dispatch.AWS_CLOSED)
                self.assertIn('off', str(outcome['reason']))
                self.assertEqual(self.fake.launches, [])
                booking = next(row for row in self.book.read_snapshot().gate_reservations if row.attempt == folder.name)
                self.assertIsInstance(booking.state, ledger.GateAbsent)

    def cargo_upload_worker(self) -> cloud_gate.GateWorker:
        self.configure_targets('enabled.cargo-aws=on\nlanes.cargo-aws.cargo-liner=4\ncap.cargo-aws.cargo-liner=0.30')
        self.current_files_fixture()
        self.request.update(task='cargo', placement_claim='a' * 32, cargo_commit='local', cargo_tree='tree',
                            arguments=['--workspace'], nextest_version='0.9.143', modules=[])
        cloud_gate.save(self.folder / 'request.json', self.request)
        (self.folder / 'cargo').mkdir()
        _ = (self.folder / 'cargo' / gate_source.SOURCE_ARCHIVE).write_bytes(b'pack')
        return cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'progress', clock=lambda: self.now, pause=self.advance)

    def test_cargo_cap_after_upload(self) -> None:
        worker = self.cargo_upload_worker()

        @contextmanager
        def reduce(_path: Path, _seconds: float) -> Generator[LockResult]:
            self.configure_targets('enabled.cargo-aws=on\nlanes.cargo-aws.cargo-liner=4\ncap.cargo-aws.cargo-liner=0.21')
            yield LockResult.ACQUIRED

        with mock.patch.object(cloud_gate, 'exclusive_within', side_effect=reduce):
            _ = worker.execute(self.folder, self.request, self.deployment)
        market = ledger.mapping(self.fake.launches[0]['InstanceMarketOptions'])
        self.assertEqual(ledger.mapping(market['SpotOptions'])['MaxPrice'], '0.21')

    def test_cargo_no_offer_after_upload(self) -> None:
        worker = self.cargo_upload_worker()

        @contextmanager
        def reduce(_path: Path, _seconds: float) -> Generator[LockResult]:
            self.configure_targets('enabled.cargo-aws=on\nlanes.cargo-aws.cargo-liner=4\ncap.cargo-aws.cargo-liner=0.19')
            yield LockResult.ACQUIRED

        with mock.patch.object(cloud_gate, 'exclusive_within', side_effect=reduce):
            outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['reason'], cloud_gate.NO_LIVE_SPOT_OFFER)
        self.assertEqual(self.fake.launches, [])

    def test_cargo_key_refusal_at_pack_lock(self) -> None:
        from scripts.aws_target import key_refusal

        worker = self.cargo_upload_worker()

        @contextmanager
        def refuse(_path: Path, _seconds: float) -> Generator[LockResult]:
            key_refusal.write(self.book.directory, key_refusal.KeyRefused('refused', int(self.now), False))
            yield LockResult.ACQUIRED

        with mock.patch.object(cloud_gate, 'exclusive_within', side_effect=refuse):
            outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['reason'], key_refusal.REFUSED_REASON)
        self.assertEqual(outcome['status'], gate_dispatch.AWS_CLOSED)
        for key in (gate_source.object_key(self.request), gate_source.cargo_key(self.request)):
            self.assertFalse(any('put-object' in call and key in call for call in self.fake.commands))

    def test_cargo_key_refusal_precedes_price_reads(self) -> None:
        from scripts.aws_target import config, gpu_trial_records, key_refusal

        self.configure_targets('enabled.cargo-aws=on\nlanes.cargo-aws.cargo-liner=4')
        refusal = key_refusal.KeyRefused('refused', int(self.now), False)
        key_refusal.write(self.book.directory, refusal)
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'progress', clock=lambda: self.now, pause=self.advance)
        request = {**self.request, 'task': 'cargo', 'placement_claim': 'a' * 32}
        self.assertEqual(worker.launch_switch(request), cloud_gate.CloudDeclined(key_refusal.REFUSED_REASON, 'aws_closed'))
        outcome = worker.execute(self.folder, request, self.deployment)
        self.assertEqual(outcome['reason'], key_refusal.REFUSED_REASON)
        self.assertEqual(self.fake.commands, [])

        from scripts.mac_test import claim_state, mac_test

        self.configure_targets('enabled.cargo-aws=on\nlanes.cargo-aws.cargo-liner=4\ncap.cargo-aws.cargo-liner=0.30')
        self.current_files_fixture()
        for retry in (False, True):
            with self.subTest(refused='before retry' if retry else 'during upload'):
                key_refusal.clear(self.book.directory)
                claim = ('b' if retry else 'a') * 32
                folder = self.root / claim
                (folder / 'cargo').mkdir(parents=True)
                (folder / 'controller.lock').touch()
                request.update(self.request, attempt=claim, placement_claim=claim, cargo_commit='local', cargo_tree='tree',
                               arguments=['--workspace'], nextest_version='0.9.143', modules=[])
                cloud_gate.save(folder / 'request.json', request)
                for source in (folder, folder / 'cargo'):
                    _ = (source / gate_source.SOURCE_ARCHIVE).write_bytes(b'pack')
                fake = FakeGateAws()
                if retry:
                    fake.refusals = ['ServiceUnavailable']
                worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=fake),
                    self.book, self.settings, folder / 'progress', clock=lambda: self.now, pause=self.advance)
                upload = worker.upload_current_files
                switch = worker.launch_switch
                calls = -1

                def refuse() -> None:
                    nonlocal calls
                    calls = len(fake.commands)
                    key_refusal.write(self.book.directory, refusal)

                def send(directory: Path, task: dict[str, object], deployment: dict[str, object],
                         remaining: Callable[[], float]) -> bool:
                    uploaded = upload(directory, task, deployment, remaining)
                    if not retry:
                        refuse()
                    return uploaded

                def check(task: dict[str, object]) -> AwsOn | cloud_gate.CloudDeclined:
                    permission = switch(task)
                    if retry and fake.launches:
                        refuse()
                    return permission

                with (mock.patch.object(worker, 'upload_current_files', side_effect=send) as sent,
                      mock.patch.object(worker, 'launch_switch', side_effect=check)):
                    outcome = worker.execute(folder, request, self.deployment)
                    self.assertEqual(outcome['reason'], key_refusal.REFUSED_REASON, outcome)
                    sent.assert_called_once()
                launch = cloud_gate.read(folder / 'launch.json')
                booking = self.book.read_gate_booking(claim)
                assert booking is not None
                if retry:
                    self.assertEqual(len(fake.launches), 1)
                    self.assertIn('arguments', launch)
                    self.assertEqual(ledger.mapping(launch['arguments'])['ClientToken'], fake.launches[0]['ClientToken'])
                    self.assertIsInstance(booking.state, ledger.GateLaunchPending)
                else:
                    self.assertEqual(fake.launches, [])
                    self.assertNotIn('arguments', launch)
                    self.assertTrue(cloud_gate.cleanup_folder(folder, worker))
                    self.assertIsInstance(booking.state, ledger.GateAbsent)
                    with (mock.patch.object(target_config, 'ssh_target_state_directory', return_value=self.state),
                          mock.patch.object(config, 'gpu_trial_root', return_value=self.root)):
                        paths = claim_state.state_paths('cargo-aws')
                        path = mac_test.claim_path(paths, claim_state.RepositoryScope('cargo-liner', 'cargo-liner'))
                        path.parent.mkdir(parents=True, exist_ok=True)
                        _ = path.write_text(json.dumps(dict(claim_id=claim, episode='episode', attempt=claim,
                            submitting_session='', pid=os.getpid(), proc_start='other', what='Cargo test',
                            worktree=str(self.root), since='2026-12-21T00:00:00+00:00', repo_name='cargo-liner',
                            repo_key='cargo-liner', remote_host='cargo-aws', instance_generation='source',
                            gpu_region='', gpu_region_pin='', cleanup_pending=True)))
                        with claim_state.locked(paths.lock):
                            self.assertEqual(gpu_trial_records.live_gpu_claims(paths), ())
                        self.assertFalse(path.exists())
                self.assertEqual(len(fake.commands), calls)

    def test_worker_with_earlier_permission_makes_no_aws_call_after_scaler_removal(self) -> None:
        registry = self.root / 'build_targets.conf'
        _ = write_config_fixture(registry, 'targets=natedev,claude-aws\nkind.claude-aws=scaler\n'
            + 'settings.claude-aws=cloud_gate.conf\nenabled.claude-aws=on\n')
        self.configure_targets('enabled.claude-aws=on\n')
        claim = placement.ProviderClaimReference('scaler', 'claude-aws', WHOLE_MAC, 'claim', 'episode', 'attempt')
        journal = gate_dispatch.GateDispatchJournal(self.root / 'journal.json')
        binding = gate_dispatch.GateDispatchBinding(claim, journal.path, self.book.directory, registry, self.settings)
        holder = placement.ClaimHolderIdentity('host', 1, '1')
        journal.begin(binding, holder)
        journal.register(claim, holder, self.folder)
        _ = registry.write_text('targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n'
                                + "# whole: 1..2147483647\nstall_timeout_seconds=120\n")
        execute = mock.Mock(side_effect=AssertionError('An absent scaler must make no AWS call'))
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=execute),
            self.book, self.settings, self.folder / 'progress', dispatch=journal.read())
        outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['status'], 'fallback')
        self.assertIn('absent from the target registry', str(outcome['reason']))
        execute.assert_not_called()
        self.assertFalse((self.folder / 'launch.json').exists())
        self.assertEqual(self.book.read_snapshot().gate_reservations, [])

    def test_unreachable_last_region_still_falls_back(self) -> None:
        def outage(arguments: list[str]) -> bool:
            return 'run-instances' in arguments
        with redirect_stdout(StringIO()):
            outcome = self.outage_worker(outage).execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['status'], 'fallback')
        self.assertFalse(self.fake.terminated)
        self.assertEqual(sum('run-instances' in command for command in self.fake.commands),
                         cloud_gate.settings().whole('launch_reply_tries'))

    def test_worker_kills_recover_through_cleanup_or_the_next_start(self) -> None:
        _ = self.book.reserve_gate(self.settings, ledger.GateReservation(
            'other-live', int(self.now), int(self.now) + 1200, Decimal('.8'), Decimal('.02')))
        identity = process_start(os.getpid())
        self.assertIsInstance(identity, Started)
        assert isinstance(identity, Started)
        self.book.gate_owner('other-live', ledger.GateWorkerOwner(os.getpid(), identity.start, str(self.root / 'other-live')))
        self.book.resolve_gate('other-live', ledger.GateRunning('i-other-live'))
        for number, during_launch in ((signal.SIGTERM, -1), (signal.SIGTERM, False), (signal.SIGTERM, True),
                                      (signal.SIGKILL, False), (signal.SIGKILL, True)):
            with self.subTest(number=number, during_launch=during_launch):
                folder = self.root / f'killed-{number}-{during_launch}'
                folder.mkdir()
                attempt = folder.name
                request = {**self.request, 'attempt': attempt}
                cloud_gate.save(folder / 'request.json', request)
                cloud_gate.save(folder / 'deployment.json', self.deployment)
                # The hang guard timer is the only other thread; it takes this lock before it stops trials.
                reply = forked_main(killed_worker_main, ['cloud-gate-worker', str(folder), str(self.state),
                    str(self.settings), str(self.now), str(number), str(int(during_launch))], dict(os.environ),
                    Path.cwd(), timeout=TEST_HANG_GUARD_SECS, fork_guard=self.watchdog.trials_lock)
                self.assertEqual(reply.returncode, -number, reply.stderr)
                reservation = next(row for row in self.book.read_snapshot().gate_reservations if row.attempt == attempt)
                self.assertIsInstance(reservation.owner, ledger.GateWorkerOwner)
                self.assertIsInstance(reservation.state, ledger.GateLaunchPending if during_launch else ledger.GateRunning)
                fake = FakeGateAws()
                api = AwsCli('fixture', 'fixture-region', 1, execute=fake)
                worker = cloud_gate.GateWorker(api, self.book, self.settings, folder / 'reservation',
                    clock=lambda: self.now, pause=self.advance)
                command = ['cloud-gate', '--cleanup', str(folder), '--directory', str(self.state),
                           '--sidecar', str(folder / 'reservation'), '--settings', str(self.settings)]
                with (mock.patch.object(cloud_gate, 'AwsCli', return_value=api),
                      mock.patch.object(cloud_gate, 'GateWorker', return_value=worker),
                      mock.patch.object(signal, 'signal', side_effect=AssertionError('handler'))):
                    if number == signal.SIGKILL:
                        outcome = worker.execute(folder, request, self.deployment)
                        self.assertEqual(outcome['status'], 'fallback')
                    else:
                        with mock.patch.object(sys, 'argv', command):
                            self.assertEqual(cloud_gate.main(), 0)
                    before = len(fake.commands)
                    with mock.patch.object(sys, 'argv', command):
                        self.assertEqual(cloud_gate.main(), 0)
                    self.assertEqual(len(fake.commands), before)
                reservation = next(row for row in self.book.read_snapshot().gate_reservations if row.attempt == attempt)
                self.assertIsInstance(reservation.state, ledger.GateAbsent if during_launch == -1 else ledger.GateTerminated)
                self.assertEqual(fake.terminated, during_launch != -1)
                self.assertFalse((folder / 'outcome.json').exists())
                if during_launch == -1:
                    self.assertFalse((folder / 'launch.json').exists())
                    before_restart = len(fake.commands)
                    self.assertEqual(worker.execute(folder, request, self.deployment),
                        {'status': 'fallback', 'reason': 'The saved attempt has ended'})
                    self.assertEqual(len(fake.commands), before_restart)
                other = next(row for row in self.book.read_snapshot().gate_reservations if row.attempt == 'other-live')
                self.assertEqual(other.state, ledger.GateRunning('i-other-live'))
                self.assertNotIn('i-other-live', fake.terminated_instances)

    def test_empty_launch_lookup_must_start_at_or_after_expiry(self) -> None:
        worker = self.worker_with_pending_gate()
        booking, = self.book.read_snapshot().gate_reservations
        self.fake.has_instance = False
        cloud_gate.save(self.folder / 'request.json', {'attempt': booking.attempt})
        cloud_gate.save(self.folder / 'launch.json', {'region': 'fixture-region',
                        'arguments': {'ClientToken': 'fixture-token'}})

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            self.assertIn('Name=client-token,Values=fixture-token', arguments)
            self.advance(1)
            return self.fake(arguments, **options)

        worker.apis.clear()
        worker.api = AwsCli('fixture', 'fixture-region', 1, execute=transport)
        self.advance(booking.expires - self.now - 1)
        self.assertFalse(cloud_gate.cleanup_folder(self.folder, worker))
        self.assertEqual(self.now, booking.expires)
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)
        self.assertTrue(cloud_gate.cleanup_folder(self.folder, worker))
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent)
        self.assertEqual(len(self.fake.commands), 2)

    def test_reconcile_skips_a_damaged_launch_journal_and_closes_the_other_booking(self) -> None:
        worker = self.worker_with_pending_gate()
        self.book.gate_owner('orphan', ledger.GateWorkerOwner(os.getpid(), 'fixture-start', str(self.folder)))
        path = self.folder / 'launch.json'
        _ = path.write_text('{"incomplete":')
        self.record_running_gate('expired', 'm7a.8xlarge', 'fixture-region')
        self.advance(1200)
        with (mock.patch.object(cloud_gate, 'process_start', return_value=Gone()),
              redirect_stderr(StringIO()) as errors):
            worker.reconcile()
        messages = errors.getvalue().splitlines()
        self.assertEqual(len(messages), 1)
        self.assertIn(str(path), messages[0])
        states = {row.attempt: row.state for row in self.book.read_snapshot().gate_reservations}
        self.assertIsInstance(states['orphan'], ledger.GateLaunchPending)
        self.assertEqual(states['expired'], ledger.GateTerminated(int(self.now), 'i-expired'))
        self.assertEqual(self.fake.terminated_instances, {'i-expired'})

    def test_reconcile_skips_a_deep_launch_journal_and_closes_the_next_booking(self) -> None:
        worker = self.worker_with_pending_gate()
        self.book.gate_owner('orphan', ledger.GateWorkerOwner(os.getpid(), 'fixture-start', str(self.folder)))
        path = self.folder / 'launch.json'
        depth = 10_000
        _ = path.write_text('{"deep":' + '[' * depth + '0' + ']' * depth + '}')
        self.record_running_gate('expired', 'm7a.8xlarge', 'fixture-region')
        self.advance(1200)
        with (mock.patch.object(cloud_gate, 'process_start', return_value=Gone()),
              redirect_stderr(StringIO()) as errors):
            worker.reconcile()
        self.assertIn(f'Gate cleanup could not read {path}', errors.getvalue())
        states = {row.attempt: row.state for row in self.book.read_snapshot().gate_reservations}
        self.assertIsInstance(states['orphan'], ledger.GateLaunchPending)
        self.assertEqual(states['expired'], ledger.GateTerminated(int(self.now), 'i-expired'))
        self.assertEqual(self.fake.terminated_instances, {'i-expired'})

    def test_reconcile_preserves_live_and_unreadable_worker_owners(self) -> None:
        worker = self.worker_with_pending_gate()
        owner = ledger.GateWorkerOwner(os.getpid(), 'fixture-start', str(self.folder))
        self.book.gate_owner('orphan', owner)
        self.advance(1201)
        for identity in (Started(owner.start), Unreadable('fixture outage')):
            with mock.patch.object(cloud_gate, 'process_start', return_value=identity):
                worker.reconcile()
        self.assertEqual(self.fake.commands, [])
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)

    def test_reconcile_skips_a_booking_that_changes_owner_after_selection(self) -> None:
        read = cloud_gate.read
        for launch_form in ('recorded', 'discovered', 'absent'):
            with self.subTest(launch_form=launch_form):
                attempt = 'resumed-' + launch_form
                other = 'expired-' + launch_form
                folder = self.root / attempt
                folder.mkdir()
                if launch_form == 'recorded':
                    self.record_running_gate(attempt, 'm7a.8xlarge', 'fixture-region')
                    launch: dict[str, object] = {'instance': 'i-' + attempt}
                else:
                    reservation = ledger.GateReservation(attempt, int(self.now), int(self.now) + 1200,
                                                        Decimal('.8'), Decimal('.02'))
                    self.assertIsInstance(self.book.reserve_gate(self.settings, reservation), ledger.GateReserved)
                    launch = {'arguments': {'ClientToken': attempt}} if launch_form == 'discovered' else {}
                old_owner = ledger.GateWorkerOwner(101, 'old-start', str(folder))
                new_owner = ledger.GateWorkerOwner(102, 'new-start', str(folder))
                self.book.gate_owner(attempt, old_owner)
                self.record_running_gate(other, 'm7a.8xlarge', 'fixture-region')
                cloud_gate.save(folder / 'request.json', {'attempt': attempt})
                journal = folder / 'launch.json'
                cloud_gate.save(journal, launch)
                self.advance(1200)
                self.fake = FakeGateAws()
                termination_locks: list[bool] = []

                def read_launch(path: Path) -> dict[str, object]:
                    record = read(path)
                    if path == journal and launch_form != 'discovered':
                        self.book.gate_owner(attempt, new_owner)
                    return record

                def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
                    if f'Name=client-token,Values={attempt}' in arguments:
                        self.book.gate_owner(attempt, new_owner)
                    if 'terminate-instances' in arguments:
                        with (self.state / 'cost-ledger.lock').open('a') as lock:
                            try:
                                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            except BlockingIOError:
                                termination_locks.append(True)
                            else:
                                termination_locks.append(False)
                    return self.fake(arguments, **options)

                def owner_identity(pid: int) -> Gone | Started:
                    return Started(new_owner.start) if pid == new_owner.pid else Gone()

                worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
                    self.book, self.settings, folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
                with (mock.patch.object(cloud_gate, 'read', side_effect=read_launch),
                      mock.patch.object(cloud_gate, 'process_start', side_effect=owner_identity),
                      redirect_stderr(StringIO()) as errors):
                    worker.reconcile()

                self.assertEqual(self.fake.terminated_instances, {'i-' + other})
                by_attempt = {row.attempt: row for row in self.book.read_snapshot().gate_reservations}
                self.assertEqual(by_attempt[attempt].owner, new_owner)
                self.assertTrue(ledger.gate_is_open(by_attempt[attempt]))
                self.assertEqual(by_attempt[other].state, ledger.GateTerminated(int(self.now), 'i-' + other))
                self.assertIn(f'Skipped gate cleanup for {attempt}: the booking owner changed', errors.getvalue())
                self.assertEqual(termination_locks, [False])

    def test_cleanup_refuses_resume_while_aws_terminates_the_box(self) -> None:
        attempt = ledger.text(self.request, 'attempt')
        self.record_running_gate(attempt, 'm7a.8xlarge', 'fixture-region')
        cloud_gate.save(self.folder / 'request.json', self.request)
        cloud_gate.save(self.folder / 'launch.json', {'instance': 'i-' + attempt, 'region': 'fixture-region'})
        owner = ledger.GateWorkerOwner(os.getpid(), 'resume-start', str(self.folder))
        resume = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        checked_resume = False

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            nonlocal checked_resume
            if 'describe-instances' in arguments:
                self.assertIn('i-' + attempt, self.fake.terminated_instances)
                with self.assertRaisesRegex(ledger.LedgerUnavailable, 'booking is in cleanup'):
                    self.book.gate_owner(attempt, owner)
                with self.assertRaisesRegex(ledger.LedgerUnavailable, 'booking is in cleanup'):
                    _ = resume.launch(self.folder, self.request, self.deployment)
                checked_resume = True
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        self.assertTrue(cloud_gate.cleanup_folder(self.folder, worker))
        self.assertTrue(checked_resume)
        self.assertEqual(self.fake.launches, [])
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].state,
                         ledger.GateTerminated(int(self.now), 'i-' + attempt))

    def test_paired_cleanup_accepts_a_concurrent_confirmation_for_the_same_box(self) -> None:
        attempt = ledger.text(self.request, 'attempt')
        self.record_running_gate(attempt, 'm7a.8xlarge', 'fixture-region')
        cloud_gate.save(self.folder / 'request.json', self.request)
        launch = self.folder / 'launch.json'
        cloud_gate.save(launch, {'instance': 'i-' + attempt})
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        read = cloud_gate.read

        disk_full = OSError(errno.ENOSPC, 'fixture disk full')
        with ExitStack() as stack:
            def confirm_after_selection(path: Path) -> dict[str, object]:
                if path == launch:
                    with mock.patch.object(cloud_gate, 'read', read):
                        self.assertTrue(aws_trial.cleanup_trial(self.folder, worker))
                    _ = stack.enter_context(mock.patch.object(ledger, 'write_text_atomic', side_effect=disk_full))
                return read(path)

            with mock.patch.object(cloud_gate, 'read', side_effect=confirm_after_selection):
                self.assertTrue(aws_trial.cleanup_trial(self.folder, worker))
            _ = worker.terminate(attempt, 'i-' + attempt, ledger.GateWorkerOwner(101, 'fixture-start', str(self.folder)))
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].state,
                         ledger.GateTerminated(int(self.now), 'i-' + attempt))
        calls = [command[command.index('--instance-ids') - 1] for command in self.fake.commands]
        self.assertEqual(calls, ['terminate-instances', 'describe-instances'])

    def test_gpu_hours_match_the_bill_during_slow_shutdown(self) -> None:
        attempt, instance = 'gpu', 'i-gpu'
        with self.book.transaction() as state:
            state.gate_reservations.append(ledger.GateReservation(
                attempt, 1797990493, 1797994093, Decimal(1), Decimal(0), ledger.GateRunning(instance),
                instance_type='g6.2xlarge', region='fixture-region'))
        self.book.record_gate_runtime(attempt, instance, ledger.GateRuntimeObservation(1797990510, 'running'))
        reply: dict[str, object] = {'TerminatingInstances': [{'InstanceId': instance, 'CurrentState': {'Name': 'shutting-down'}}]}
        for observed in cloud_gate.termination_observations(reply, 1797992339).values():
            self.book.record_gate_runtime(attempt, instance, observed)
        self.book.resolve_gate(attempt, ledger.GateTerminated(1797992737, instance),
                               observation=ledger.GateRuntimeObservation(1797992737, 'terminated'))
        booking, = self.book.read_snapshot().gate_reservations
        interval = run_cost.counted_gate_running_interval(booking)
        assert interval is not None
        start, end = interval
        self.assertLess(abs((end - start) / 3600 - 0.508), 0.15 * 0.508)

    def test_billing_stop_uses_the_first_valid_stop_time(self) -> None:
        booking = ledger.GateReservation('stop', 1797990493, 1797994093, Decimal(1), Decimal(0))
        for state, reason, expected in (
            ('stopping', 'User initiated (2026-12-23 02:18:59 GMT)', 1797992339),
            ('stopped', '', 1797992400),
            ('shutting-down', 'User initiated (2026-12-32 02:18:59 GMT)', 1797992400),
            ('terminated', 'User initiated (2026-12-23 02:21:00 GMT)', 1797992400),
            ('terminated', 'User initiated (2026-12-22 02:18:59 GMT)', 1797992400),
            ('terminated', '', 1797992400),
        ):
            with self.subTest(state=state, reason=reason):
                row: dict[str, object] = {'State': {'Name': state}, 'StateTransitionReason': reason}
                observation = cloud_gate.runtime_observation(row, 1797992400)
                assert observation is not None
                self.assertEqual(booking.with_runtime_observation(observation).billing_stopped_at, expected)

    def test_cleanup_retry_syncs_pending_ledger_before_termination(self) -> None:
        for retry_in_batch in (False, True):
            with self.subTest(retry_in_batch=retry_in_batch):
                self.fake = FakeGateAws()
                attempt = 'batch' if retry_in_batch else 'direct'
                instance = 'i-' + attempt
                region = 'fixture-region'
                owner = ledger.GateWorkerOwner(101, 'fixture-start', str(self.folder))
                self.record_running_gate(attempt, 'm7a.8xlarge', region)
                self.book.gate_owner(attempt, owner)
                stopped_at = int(self.now)
                synced: list[int] = []
                fsync = os.fsync
                file_inode = 0

                def record_sync(fd: int) -> None:
                    fsync(fd)
                    synced.append(os.fstat(fd).st_ino)

                def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
                    if 'terminate-instances' in arguments:
                        self.assertEqual(self.book.path.stat().st_ino, file_inode)
                        self.assertEqual(synced, [file_inode, self.book.path.parent.stat().st_ino])
                        result = self.fake(arguments, **options)
                        reply = {'TerminatingInstances': [{'InstanceId': instance, 'CurrentState': {'Name': 'shutting-down'}}]}
                        result.stdout = json.dumps(reply)
                        return result
                    if 'describe-instances' in arguments:
                        pending = self.book.read_gate_booking(attempt)
                        assert pending is not None
                        self.assertTrue(ledger.gate_is_open(pending))
                        self.assertIsNone(pending.termination_observed_at)
                        self.advance(5)
                    return self.fake(arguments, **options)

                worker = cloud_gate.GateWorker(AwsCli('fixture', region, 1, execute=transport),
                    self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
                with (mock.patch.object(atomic_file, 'sync_folder', side_effect=OSError('fixture sync failed')),
                      self.assertRaises(atomic_file.AtomicDurabilityUnconfirmed)):
                    _ = worker.terminate(attempt, instance, owner)
                self.assertEqual(self.fake.commands, [])
                saved = next(row for row in self.book.read_snapshot().gate_reservations if row.attempt == attempt)
                self.assertIsInstance(saved.cleanup, ledger.GateCleanupPending)
                file_inode = self.book.path.stat().st_ino

                with mock.patch.object(os, 'fsync', side_effect=record_sync):
                    if retry_in_batch:
                        box = cloud_gate.GateTermination(attempt, ledger.GateCleanupTargets(region, (instance,)), owner)
                        deadline = self.now + 60
                        progress = worker.request_terminations((box,), deadline)
                        self.assertEqual(progress, cloud_gate.GateTerminationProgress([box], False))
                        self.assertEqual(worker.confirm_terminations(progress.pending, deadline),
                                         cloud_gate.GateTerminationProgress([], False))
                    else:
                        _ = worker.terminate(attempt, instance, owner)
                self.assertEqual(self.fake.terminated_instances, {instance})
                closed = self.book.read_gate_booking(attempt)
                assert closed is not None
                self.assertEqual(closed.state, ledger.GateTerminated(stopped_at, instance))
                self.assertEqual(closed.termination_observed_at, stopped_at + 5)

    def test_cleanup_confirmation_requires_the_same_region_and_instance_set(self) -> None:
        self.record_running_gate('group', 'm7a.8xlarge', 'fixture-region')
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        owner = ledger.GateOwnerUnknown()
        instances = ('i-group', 'i-extra')
        targets = ledger.GateCleanupTargets('fixture-region', instances)
        box = cloud_gate.GateTermination('group', targets, owner)
        deadline = self.now + 60
        progress = worker.request_terminations((box,), deadline)
        self.assertEqual(progress, cloud_gate.GateTerminationProgress([box], False))
        self.assertEqual(worker.confirm_terminations(progress.pending, deadline), cloud_gate.GateTerminationProgress([], False))
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].state,
                         ledger.GateTerminated(int(self.now), 'i-group', ('i-extra',)))
        saved_calls = list(self.fake.commands)

        same = replace(box, targets=replace(targets, instances=instances[::-1]))
        self.assertEqual(worker.request_terminations((same,), deadline), cloud_gate.GateTerminationProgress([], False))
        outcome = ledger.GateTerminated(int(self.now) + 1, 'i-group')
        self.book.resolve_gate(box.attempt, outcome, cleanup=same.targets)
        for different in (replace(targets, region='other-region'), replace(targets, instances=('i-group',))):
            with self.subTest(targets=different), redirect_stderr(StringIO()):
                self.assertEqual(worker.request_terminations((replace(box, targets=different),), deadline),
                                 cloud_gate.GateTerminationProgress([], True))
                with self.assertRaises(ledger.GateCleanupSuperseded):
                    self.book.resolve_gate(box.attempt, outcome, cleanup=different)
        self.assertEqual(self.fake.commands, saved_calls)
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].state,
                         ledger.GateTerminated(int(self.now), 'i-group', ('i-extra',)))

    def test_confirmed_cleanup_retries_only_the_local_close(self) -> None:
        region = 'fixture-region'
        self.record_running_gate('cleanup', 'm7a.8xlarge', region)
        staging = self.root / 'staged-cleanup'
        self.book.stage_gate_start(staging, self.settings, int(self.now))
        _ = fixture_pack(staging)
        book = ledger.CostLedger(staging)
        worker = cloud_gate.GateWorker(AwsCli('fixture', region, 1, execute=self.fake),
            book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        box = cloud_gate.GateTermination('cleanup', ledger.GateCleanupTargets(region, ('i-cleanup',)),
                                        ledger.GateOwnerUnknown())
        deadline = self.now + 60
        progress = worker.request_terminations((box,), deadline)
        close = book.resolve_gate

        def conflict(*_args: object, **_kwargs: object) -> object:
            if self.now == started:
                raise ledger.SpendingInputsChanged('The bill changed')
            return cast(object, mock.DEFAULT)

        started = self.now
        with mock.patch.object(book, 'resolve_gate', wraps=close, side_effect=conflict) as resolve:
            self.assertEqual(worker.confirm_terminations(progress.pending, deadline), cloud_gate.GateTerminationProgress([], False))
        self.assertEqual(resolve.call_count, 2)
        self.assertEqual(sum('describe-instances' in call for call in self.fake.commands), 1)
        booking = book.read_gate_booking('cleanup')
        assert booking is not None
        self.assertEqual(booking.state, ledger.GateTerminated(int(started), 'i-cleanup'))

    def test_stop_reports_booking_end_only_after_an_empty_launch_lookup(self) -> None:
        override_fixture_settings(self.root / 'cloud_gate.conf', 'termination_timeout_s=4\nresult_poll_s=2')
        region = 'fixture-region'
        expires = int(self.now) + 1020
        reservation = ledger.GateReservation('attempt', int(self.now), expires, Decimal('.8'), Decimal('.02'),
                                             region=region)
        self.assertIsInstance(self.book.reserve_gate(self.settings, reservation), ledger.GateReserved)
        cloud_gate.save(self.folder / 'launch.json', {'region': region, 'arguments': {'ClientToken': 'fixture-token'}})
        sidecar = self.folder / 'sidecar'
        worker = cloud_gate.GateWorker(AwsCli('fixture', region, 1, execute=self.fake), self.book,
            self.settings, sidecar, clock=lambda: self.now, pause=self.advance)
        unit = cloud_gate_run.gate_unit(self.folder)
        arguments = ['cloud_gate', '--cleanup', str(self.folder), '--directory', str(self.state),
                     '--sidecar', str(sidecar), '--settings', str(self.settings)]
        gone = process_stop.UserUnitReading(process_stop.UserUnitState.GONE, '', '')
        for lookups in (('empty',), ('error',), ('empty', 'found')):
            with self.subTest(lookups=lookups):
                controller = process_stop.GateController.register(unit, 10, self.folder)
                self.fake.confirm_termination = False
                self.fake.commands.clear()
                with (mock.patch.dict(os.environ, {process_stop.GATE_CONTROLLER_ENV: str(controller.record),
                                                  'INVOCATION_ID': 'a' * 32, 'USER_ZONE': 'Asia/Bangkok'}),
                      mock.patch.object(sys, 'argv', arguments), redirect_stderr(StringIO()),
                      mock.patch.object(cloud_gate, 'GateWorker', return_value=worker)):
                    self.assertTrue(process_stop.start_gate_controller())
                    for lookup in lookups:
                        self.fake.has_instance = lookup == 'found'
                        if lookup == 'error':
                            self.fake.describe_errors = [AwsUnavailable('lookup failed')]
                        self.assertEqual(cloud_gate.main(), 1)
                self.assertTrue(any('Name=client-token,Values=fixture-token' in call for call in self.fake.commands))
                self.assertEqual(self.fake.terminated, 'found' in lookups)
                self.assertFalse(controller.record.with_suffix('.clean').exists())
                with (mock.patch.object(process_stop, 'read_user_unit', return_value=gone),
                      mock.patch.object(time, 'time', return_value=self.now),
                      self.assertRaises(process_stop.GateControllerCleanupUnconfirmed) as stop):
                    controller.stop()
                expected = ('No machine was found. The booking stays until 08:17.' if lookups == ('empty',) else
                            'No cleanup receipt: the cleanup did not finish. Its cause is in the cleanup log: '
                            + f'{unit}. Read {controller.log_path}.')
                self.assertEqual(str(stop.exception), expected)
                booking, = self.book.read_snapshot().gate_reservations
                self.assertTrue(ledger.gate_is_open(booking))

    def test_cleanup_reports_spending_changes_without_writing_the_receipt(self) -> None:
        override_fixture_settings(self.root / 'cloud_gate.conf', 'termination_timeout_s=4\nresult_poll_s=2')
        attempt, region = ledger.text(self.request, 'attempt'), 'fixture-region'
        self.record_running_gate(attempt, 'm7a.8xlarge', region)
        cloud_gate.save(self.folder / 'request.json', self.request)
        sidecar = self.folder / 'sidecar'
        worker = cloud_gate.GateWorker(AwsCli('fixture', region, 1, execute=self.fake), self.book,
            self.settings, sidecar, clock=lambda: self.now, pause=self.advance)
        unit = cloud_gate_run.gate_unit(self.folder)
        controller = process_stop.GateController.register(unit, 10, self.folder)
        invocation = 'a' * 32
        arguments = ['cloud_gate', '--cleanup', str(self.folder), '--directory', str(self.state),
                     '--sidecar', str(sidecar), '--settings', str(self.settings)]
        with (mock.patch.dict(os.environ, {process_stop.GATE_CONTROLLER_ENV: str(controller.record),
                                          'INVOCATION_ID': invocation}),
              mock.patch.object(sys, 'argv', arguments), mock.patch.object(cloud_gate, 'GateWorker', return_value=worker),
              mock.patch.object(self.book, 'resolve_gate', side_effect=ledger.SpendingInputsChanged('The bill changed')),
              redirect_stderr(StringIO()) as errors):
            self.assertTrue(process_stop.start_gate_controller())
            self.assertEqual(cloud_gate.main(), 1)
        cause = 'spending inputs changed through the cleanup deadline'
        self.assertIn('AWS cleanup is confirmed. The booking close is pending: ' + cause + '.', errors.getvalue())
        self.assertEqual(self.fake.terminated_instances, {'i-' + attempt})
        self.assertEqual({path.suffix for path in self.folder.glob(f'{controller.record.stem}.*')},
                         {'.controller', '.started'})
        gone = process_stop.UserUnitReading(process_stop.UserUnitState.GONE, '', '')
        with (mock.patch.object(process_stop, 'read_user_unit', return_value=gone),
              self.assertRaises(process_stop.GateControllerCleanupUnconfirmed) as stop):
            controller.stop()
        self.assertEqual(str(stop.exception),
                         'No cleanup receipt: the cleanup did not finish. Its cause is in the cleanup log: '
                         + f"{unit}. Read {controller.record.with_suffix('.log')}.")
        booking, = self.book.read_snapshot().gate_reservations
        self.assertTrue(ledger.gate_is_open(booking))

    def test_settle_reports_the_lock_wait_and_holder_at_the_deadline(self) -> None:
        region = 'fixture-region'
        worker = cloud_gate.GateWorker(AwsCli('fixture', region, 1, execute=self.fake), self.book,
            self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        path = self.state / 'cost-ledger.lock'
        with (exclusive(path), mock.patch.object(time, 'monotonic', side_effect=[0.0, 2.0, 120.4]),
              mock.patch.object(time, 'sleep') as wait,
              mock.patch.object(ledger, 'lock_holder', return_value=820) as holder):
            self.assertEqual(worker.settle_gate('fixture', ledger.GateTerminated(int(self.now), 'i-fixture'),
                ledger.GateOwnerUnknown(), self.now + 120), 'The AWS cost ledger lock remains busy after 118 s (holder PID 820)')
        wait.assert_called_once()
        holder.assert_called_once_with(str(path))

    def test_settle_reports_the_deadline_before_it_attempts_to_close(self) -> None:
        region = 'fixture-region'
        worker = cloud_gate.GateWorker(AwsCli('fixture', region, 1, execute=self.fake), self.book,
            self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        with mock.patch.object(self.book, 'resolve_gate') as close:
            self.assertEqual(worker.settle_gate('fixture', ledger.GateTerminated(int(self.now), 'i-fixture'),
                ledger.GateOwnerUnknown(), self.now), 'the cleanup deadline expired before the booking could close')
        close.assert_not_called()

    def test_compact_cleanup_writes_receipt_during_another_gate_heartbeat(self) -> None:
        attempt = ledger.text(self.request, 'attempt')
        region = 'fixture-region'
        self.record_running_gate(attempt, 'm7a.8xlarge', region)
        self.record_running_gate('other', 'm7a.8xlarge', region)
        cloud_gate.save(self.folder / 'request.json', self.request)
        staging = self.root / 'compact-cleanup'
        self.book.stage_gate_start(staging, self.settings, int(self.now))
        _ = fixture_pack(staging)
        book = ledger.CostLedger(staging)
        api = AwsCli('fixture', region, 1, execute=self.fake)
        sidecar = self.folder / 'sidecar'
        worker = cloud_gate.GateWorker(api, book, self.settings, sidecar, clock=lambda: self.now, pause=self.advance)
        invocation = 'a' * 32
        controller = self.folder / 'controller.json'
        cloud_gate.save(controller, {})
        open_path = cast(Callable[..., object], Path.open)
        heartbeat = ledger.GateGuestRuntime(int(self.now), int(self.now) + 1)
        checked_locks = threading.Event()
        peers: list[Future[tuple[LockAvailability, LockAvailability]]] = []

        def write_heartbeat() -> tuple[LockAvailability, LockAvailability]:
            locks = (probe_existing_exclusive(staging / 'cost-ledger.lock'),
                     probe_existing_exclusive(staging / ledger.LAUNCH_JOURNAL_LOCK))
            checked_locks.set()
            book.record_gate_runtime('other', 'i-other', heartbeat)
            return locks

        def open_with_heartbeat(path: Path, mode: str = 'r', **options: object) -> object:
            if path == book.path and mode == 'rb' and not peers:
                self.assertEqual(self.fake.terminated_instances, {'i-' + attempt})
                peer = writers.submit(write_heartbeat)
                peers.append(peer)
                self.assertTrue(checked_locks.wait(TEST_HANG_GUARD_SECS))
                self.assertFalse(peer.done())
            return open_path(path, mode, **options)

        def close_with_heartbeat(*args: object, **kwargs: object) -> None:
            with mock.patch.object(Path, 'open', autospec=True, side_effect=open_with_heartbeat):
                close(*args, **kwargs)

        close = cast(Callable[..., None], book.resolve_gate)
        arguments = ['cloud_gate', '--cleanup', str(self.folder), '--directory', str(staging),
                     '--sidecar', str(sidecar), '--settings', str(self.settings)]
        with (ThreadPoolExecutor(max_workers=1) as writers,
              mock.patch.dict(os.environ, {process_stop.GATE_CONTROLLER_ENV: str(controller), 'INVOCATION_ID': invocation}),
              mock.patch.object(sys, 'argv', arguments), mock.patch.object(cloud_gate, 'AwsCli', return_value=api),
              mock.patch.object(cloud_gate, 'GateWorker', return_value=worker),
              mock.patch.object(book, 'resolve_gate', side_effect=close_with_heartbeat) as resolve):
            self.assertEqual(cloud_gate.main(), 0)
            self.assertEqual(controller.with_suffix('.clean').read_text(), invocation + '\n')
            peer, = peers
            self.assertEqual(peer.result(timeout=TEST_HANG_GUARD_SECS), (LockAvailability.HELD, LockAvailability.HELD))

        resolve.assert_called_once()
        bookings = {row.attempt: row for row in book.read_snapshot().gate_reservations}
        self.assertEqual(bookings[attempt].state, ledger.GateTerminated(int(self.now), 'i-' + attempt))
        self.assertEqual(bookings['other'].instance_last_seen_at, heartbeat.last_seen_at)

    def test_unsent_fallback_cleanup_writes_receipt_during_another_gate_heartbeat(self) -> None:
        attempt = ledger.text(self.request, 'attempt')
        region = 'fixture-region'
        self.record_running_gate('other', 'm7a.8xlarge', region)
        staging = self.root / 'compact-cleanup'
        self.book.stage_gate_start(staging, self.settings, int(self.now))
        _ = fixture_pack(staging)
        book = ledger.CostLedger(staging)
        api = AwsCli('fixture', region, 1, execute=self.fake)
        sidecar = self.folder / 'sidecar'
        worker = cloud_gate.GateWorker(api, book, self.settings, sidecar, clock=lambda: self.now, pause=self.advance)
        controller = process_stop.GateController.register(cloud_gate_run.gate_unit(self.folder), 10, self.folder)
        invocation = 'a' * 32
        self.fake.upload_error = 'EndpointConnectionError'
        open_path = cast(Callable[..., object], Path.open)
        heartbeat = ledger.GateGuestRuntime(int(self.now), int(self.now) + 1)
        recorded = False

        def open_with_heartbeat(path: Path, mode: str = 'r', **options: object) -> object:
            nonlocal recorded
            stream = open_path(path, mode, **options)
            if path == book.path and mode == 'r' and not recorded:
                recorded = True
                book.record_gate_runtime('other', 'i-other', heartbeat)
            return stream

        arguments = ['cloud_gate.py', '--cleanup', str(self.folder), '--directory', str(staging),
                     '--sidecar', str(sidecar), '--settings', str(self.settings)]
        with mock.patch.dict(os.environ, {process_stop.GATE_CONTROLLER_ENV: str(controller.record),
                                          'INVOCATION_ID': invocation}):
            self.assertTrue(process_stop.start_gate_controller())
            outcome = worker.execute(self.folder, self.request, self.deployment)
            self.assertEqual(outcome['status'], 'fallback')
            self.assertEqual(self.fake.launches, [])
            self.assertFalse((self.folder / 'launch.json').exists())
            booking = book.read_gate_booking(attempt)
            assert booking is not None
            self.assertEqual(booking.state, ledger.GateAbsent(int(self.now)))

            self.fake.commands.clear()
            with (mock.patch.object(sys, 'argv', arguments), mock.patch.object(cloud_gate, 'AwsCli', return_value=api),
                  mock.patch.object(cloud_gate, 'GateWorker', return_value=worker),
                  mock.patch.object(Path, 'open', autospec=True, side_effect=open_with_heartbeat)):
                self.assertEqual(cloud_gate.main(), 0)
            self.assertEqual(controller.record.with_suffix('.clean').read_text(), invocation + '\n')

        gone = process_stop.UserUnitReading(process_stop.UserUnitState.GONE, '', '')
        with mock.patch.object(process_stop, 'read_user_unit', return_value=gone), redirect_stderr(StringIO()) as errors:
            controller.stop()
        self.assertEqual(errors.getvalue(), '')
        self.assertFalse(controller.record.exists())
        self.assertTrue(recorded)
        self.assertEqual(self.fake.commands, [])
        bookings = {row.attempt: row for row in book.read_snapshot().gate_reservations}
        self.assertEqual(bookings[attempt].state, booking.state)
        self.assertEqual(bookings['other'].instance_last_seen_at, heartbeat.last_seen_at)

    def test_cleanup_reports_last_states_without_instance_ids(self) -> None:
        region = 'fixture-region'
        instances = ('i-shutting-down', 'i-stopping')
        box = cloud_gate.GateTermination('fixture', ledger.GateCleanupTargets(region, instances), ledger.GateOwnerUnknown())
        reads = 0

        def transport(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            nonlocal reads
            self.assertIn('describe-instances', arguments)
            reads += 1
            states = ('running', 'running') if reads == 1 else ('shutting-down', 'stopping')
            reply = {'Reservations': [{'Instances': [{'InstanceId': instance, 'State': {'Name': state}}
                                                     for instance, state in zip(instances, states, strict=True)]}]}
            return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')

        worker = cloud_gate.GateWorker(AwsCli('fixture', region, 1, execute=transport),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        timeout = cloud_gate.settings().number('termination_timeout_s')
        with redirect_stderr(StringIO()) as errors:
            self.assertFalse(worker.confirm_terminations((box,), self.now + timeout).termination_confirmed)
        self.assertGreater(reads, 1)
        self.assertEqual(errors.getvalue(), f'gate cleanup: termination not confirmed in {timeout:g} s in {region}; '
                         + 'last state: shutting-down, stopping\n')

    def test_cleanup_reports_unknown_when_describe_times_out(self) -> None:
        region = 'fixture-region'
        box = cloud_gate.GateTermination('fixture', ledger.GateCleanupTargets(region, ('i-private',)),
                                         ledger.GateOwnerUnknown())

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            timeout = cast(float, options['timeout'])
            self.advance(timeout)
            raise subprocess.TimeoutExpired(arguments, timeout)

        worker = cloud_gate.GateWorker(AwsCli('fixture', region, 1, execute=transport),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        timeout = cloud_gate.settings().number('termination_timeout_s')
        with redirect_stderr(StringIO()) as errors:
            self.assertFalse(worker.confirm_terminations((box,), self.now + timeout).termination_confirmed)
        self.assertIn('describe-instances: TimeoutExpired', errors.getvalue())
        self.assertIn(f'gate cleanup: termination not confirmed in {timeout:g} s in {region}; last state: unknown\n',
                      errors.getvalue())
        self.assertNotIn('i-private', errors.getvalue())

    def test_cleanup_does_not_describe_with_less_than_one_poll_left(self) -> None:
        region = 'fixture-region'
        box = cloud_gate.GateTermination('fixture', ledger.GateCleanupTargets(region, ('i-fixture',)),
                                         ledger.GateOwnerUnknown())
        worker = cloud_gate.GateWorker(AwsCli('fixture', region, 1, execute=self.fake),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        poll_seconds = cloud_gate.settings().number('result_poll_s')
        with redirect_stderr(StringIO()):
            self.assertFalse(worker.confirm_terminations((box,), self.now + poll_seconds - 0.25).termination_confirmed)
        self.assertEqual(self.fake.commands, [])

    def test_lost_launch_lookup_stops_with_less_than_one_poll_left(self) -> None:
        override_fixture_settings(self.root / 'cloud_gate.conf', 'termination_timeout_s=10\nresult_poll_s=2')
        reservations = [ledger.GateReservation(attempt, int(self.now) - 100, int(self.now) - 1,
            Decimal('.8'), Decimal('.02'), region='fixture-region') for attempt in ('first', 'second')]
        with self.book.transaction() as snapshot:
            snapshot.gate_reservations = reservations
        attempts = [cloud_gate.GateCleanupAttempt(row, {}, False) for row in reservations]
        lookups: list[str] = []

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            self.assertIn('describe-instances', arguments)
            lookups.append(arguments[arguments.index('--filters') + 1])
            timeout = cast(float, options['timeout'])
            self.assertEqual(timeout, 10)
            self.advance(timeout - 1)
            return subprocess.CompletedProcess(arguments, 0, '{"Reservations":[]}', '')

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        self.assertFalse(cloud_gate.cleanup_attempts(attempts, worker))
        self.assertEqual(lookups, ['Name=tag:GateAttempt,Values=first'])
        first, second = self.book.read_snapshot().gate_reservations
        self.assertIsInstance(first.state, ledger.GateAbsent)
        self.assertIsInstance(second.state, ledger.GateLaunchPending)

    def test_lost_launch_lookup_error_omits_aws_response_text(self) -> None:
        worker = self.worker_with_pending_gate()
        self.fake.describe_errors = [AwsUnavailable(
            'An error occurred (UnauthorizedOperation) when calling the DescribeInstances operation: '
            + 'i-private arn:aws:iam::' + '1234' + '56789012' + ':role/fixture')]
        reservation, = self.book.read_snapshot().gate_reservations
        attempt = cloud_gate.GateCleanupAttempt(reservation, {}, False)
        with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors:
            self.assertFalse(cloud_gate.cleanup_attempts((attempt,), worker))
        self.assertEqual(output.getvalue(), '')
        self.assertEqual(errors.getvalue(), 'paired cleanup: describe-instances: UnauthorizedOperation\n')
        self.assertEqual(self.book.read_snapshot().gate_reservations, [reservation])

    def test_lost_launch_lookup_reports_the_parsed_service_error_code(self) -> None:
        worker = self.worker_with_pending_gate()
        self.fake.describe_errors = [cloud_gate.AwsServiceFailure(
            'describe-instances', 'UnauthorizedOperation', first_attempt=False)]
        reservation, = self.book.read_snapshot().gate_reservations
        attempt = cloud_gate.GateCleanupAttempt(reservation, {}, False)
        with redirect_stderr(StringIO()) as errors:
            self.assertFalse(cloud_gate.cleanup_attempts((attempt,), worker))
        self.assertEqual(errors.getvalue(), 'paired cleanup: describe-instances: UnauthorizedOperation\n')

    def test_worker_confirms_termination_after_the_request_times_out(self) -> None:
        region = 'us-east-1'
        self.record_running_gate('fixture', 'm7a.8xlarge', region)
        owner = ledger.GateWorkerOwner(os.getpid(), 'fixture-start', str(self.folder))
        self.book.gate_owner('fixture', owner)

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            reply = self.fake(arguments, **options)
            if 'terminate-instances' in arguments:
                timeout = cast(float, options['timeout'])
                self.advance(timeout)
                raise subprocess.TimeoutExpired(arguments, timeout)
            return reply

        worker = cloud_gate.GateWorker(AwsCli('fixture', region, 1, execute=transport),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        with redirect_stderr(StringIO()):
            _ = worker.terminate('fixture', 'i-fixture', owner)
        self.assertEqual([command[command.index('ec2') + 1:command.index('--output')]
                          for command in self.fake.commands], [
            ['terminate-instances', '--instance-ids', 'i-fixture'],
            ['describe-instances', '--instance-ids', 'i-fixture'],
        ])
        booking, = self.book.read_snapshot().gate_reservations
        self.assertEqual(booking.state, ledger.GateTerminated(int(self.now), 'i-fixture'))

    def test_worker_termination_stops_with_less_than_one_poll_left(self) -> None:
        override_fixture_settings(self.root / 'cloud_gate.conf', 'termination_timeout_s=10\nresult_poll_s=2')
        region, instance = 'fixture-region', 'i-private'
        self.assertIsInstance(self.book.reserve_gate(self.settings, ledger.GateReservation(
            'private', int(self.now), int(self.now) + 1200, Decimal('.8'), Decimal('.02'),
            region=region)), ledger.GateReserved)
        owner = ledger.GateWorkerOwner(os.getpid(), 'fixture-start', str(self.folder))
        self.book.gate_owner('private', owner)
        self.book.resolve_gate('private', ledger.GateRunning(instance))
        operations: list[str] = []

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            operation = arguments[arguments.index('ec2') + 1]
            operations.append(operation)
            self.assertEqual(options['timeout'], 10)
            if operation == 'terminate-instances':
                return subprocess.CompletedProcess(arguments, 0, '{}', '')
            self.advance(7)
            reply = {'Reservations': [{'Instances': [
                {'InstanceId': instance, 'LaunchTime': 'fixture', 'State': {'Name': 'shutting-down'}}]}]}
            return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')

        worker = cloud_gate.GateWorker(AwsCli('fixture', region, 1, execute=transport),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        with redirect_stderr(StringIO()) as errors, self.assertRaisesRegex(AwsUnavailable, 'Termination is unconfirmed'):
            _ = worker.terminate('private', instance, owner)
        self.assertEqual(operations, ['terminate-instances', 'describe-instances'])
        self.assertEqual(errors.getvalue(), f'gate cleanup: termination not confirmed in 10 s in {region}; '
                         + 'last state: shutting-down\n')
        booking, = self.book.read_snapshot().gate_reservations
        self.assertIsInstance(booking.cleanup, ledger.GateCleanupPending)

    def test_restart_closes_runtime_at_the_termination_reply_or_last_seen(self) -> None:
        region = 'fixture-region'
        for attempt in ('terminate-reply', 'describe-reply', 'not-found'):
            with self.subTest(attempt=attempt):
                instance = 'i-' + attempt
                launched_at = int(self.now)
                self.record_running_gate(attempt, 'm7a.8xlarge', region)
                self.advance(10)
                started_at = int(self.now)
                self.book.record_gate_runtime(attempt, instance, ledger.GateRuntimeObservation(started_at, 'running'))
                self.advance(120)
                last_seen_at = int(self.now)
                self.book.record_gate_runtime(attempt, instance, ledger.GateRuntimeObservation(last_seen_at, 'running'))
                self.advance(1200)
                recovered_at = int(self.now)

                def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
                    if 'terminate-instances' in arguments and attempt == 'terminate-reply':
                        self.advance(1)
                        reply = {'TerminatingInstances': [{'InstanceId': instance, 'CurrentState': {'Name': 'terminated'}}]}
                        return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')
                    if 'describe-instances' in arguments:
                        self.advance(5)
                        if attempt != 'describe-reply':
                            raise AwsUnavailable('InvalidInstanceID.NotFound')
                    return self.fake(arguments, **options)

                book = ledger.CostLedger(self.state)
                worker = cloud_gate.GateWorker(AwsCli('fixture', region, 1, execute=transport),
                    book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
                worker.reconcile()
                booking, = book.gate_claim_reservations(attempt)
                self.assertIsInstance(booking.state, ledger.GateTerminated)
                expected_end = {'terminate-reply': recovered_at + 1, 'describe-reply': recovered_at + 5,
                                'not-found': last_seen_at}[attempt]
                self.assertEqual(booking.termination_observed_at, expected_end)
                self.assertEqual(run_cost.counted_gate_running_interval(booking), (launched_at, expected_end))

    def test_restart_keeps_the_first_spot_stop_observation(self) -> None:
        override_fixture_settings(self.root / 'cloud_gate.conf', 'termination_timeout_s=10\nresult_poll_s=2')
        attempt, instance, region = 'spot-stop', 'i-spot-stop', 'fixture-region'
        self.record_running_gate(attempt, 'm7a.8xlarge', region)
        owner = ledger.GateWorkerOwner(os.getpid(), 'fixture-start', str(self.folder))
        self.book.gate_owner(attempt, owner)
        started_at = int(self.now)
        self.book.record_gate_runtime(attempt, instance, ledger.GateRuntimeObservation(started_at, 'running'))
        self.advance(3599)
        interrupted_at = int(self.now)
        confirmed_at = started_at + 3660
        code = 'Server.SpotInstanceTermination'

        def transport(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            if 'describe-instances' in arguments:
                state = 'shutting-down' if self.now < confirmed_at else 'terminated'
                reply = {'Reservations': [{'Instances': [
                    {'InstanceId': instance, 'State': {'Name': state}, 'StateReason': {'Code': code}}]}]}
                return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')
            self.assertIn('terminate-instances', arguments)
            return subprocess.CompletedProcess(arguments, 0, '{}', '')

        api = AwsCli('fixture', region, 1, execute=transport)
        worker = cloud_gate.GateWorker(api, self.book, self.settings, self.folder / 'sidecar',
                                       clock=lambda: self.now, pause=self.advance)
        with redirect_stderr(StringIO()), self.assertRaises(cloud_gate.GateTerminationUnconfirmed):
            _ = worker.terminate(attempt, instance, owner)

        self.advance(confirmed_at - self.now)
        book = ledger.CostLedger(self.state)
        pending, = book.gate_claim_reservations(attempt)
        self.assertIsInstance(pending.cleanup, ledger.GateCleanupPending)
        self.assertEqual(pending.spot_interruption_observed_at, interrupted_at)
        self.assertIsNone(pending.termination_observed_at)
        recovered = cloud_gate.GateWorker(api, book, self.settings, self.folder / 'sidecar',
                                          clock=lambda: self.now, pause=self.advance)
        recovered.reconcile()
        booking, = ledger.CostLedger(self.state).gate_claim_reservations(attempt)
        self.assertEqual(booking.state, ledger.GateTerminated(interrupted_at, instance))
        self.assertEqual(booking.termination_observed_at, confirmed_at)
        self.assertEqual(booking.spot_interruption_observed_at, interrupted_at)
        self.assertIsNone(run_cost.counted_gate_running_interval(booking))

    def test_reconcile_resolves_a_lost_termination_reply(self) -> None:
        received_at = int(self.now)
        # Let the reconciler prove the end after the worker uses its cleanup deadline.
        def lose_termination_reply(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            result = self.fake(arguments, **options)
            if 'terminate-instances' in arguments:
                self.advance(cloud_gate.settings().number('termination_timeout_s'))
                raise subprocess.TimeoutExpired('terminate-instances', 1)
            return result

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=lose_termination_reply),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        with mock.patch.object(cloud_gate, 'process_start', return_value=Started('fixture-start')):
            self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')
        self.assertEqual(self.fake.terminated_instances, {'i-fixture'})
        booking, = self.book.read_snapshot().gate_reservations
        self.assertTrue(ledger.gate_is_open(booking))
        self.assertLess(self.now, booking.expires)
        _ = (self.folder / 'launch.json').write_text('{')

        recovered = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        with mock.patch.object(cloud_gate, 'process_start', return_value=Unreadable('fixture outage')):
            recovered.reconcile()
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].state,
                         ledger.GateTerminated(received_at, 'i-fixture'))

    def test_pending_cleanup_uses_a_ledger_version_that_old_writers_refuse(self) -> None:
        legacy = cloud_gate.read(self.book.path)
        cloud_gate.save(self.book.path, {**legacy, 'version': 1})
        attempt = ledger.text(self.request, 'attempt')
        self.record_running_gate(attempt, 'm7a.8xlarge', 'fixture-region')
        cloud_gate.save(self.folder / 'launch.json', {'instance': 'i-' + attempt})
        self.fake.confirm_termination = False
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)

        self.assertFalse(cloud_gate.cleanup_folder(self.folder, worker))
        document = cloud_gate.read(self.book.path)
        self.assertEqual(document['version'], 2)
        pending = ledger.mapping(ledger.rows(document, 'gate_reservations')[0]['cleanup'])

        saved = self.book.path.read_bytes()
        inode = self.book.path.stat().st_ino
        with (mock.patch.object(ledger, 'LEDGER_VERSION', 1),
              self.assertRaisesRegex(ledger.LedgerUnavailable, 'unsupported ledger version')):
            self.record_running_gate('old-writer', 'm7a.8xlarge', 'fixture-region')
        self.assertEqual(self.book.path.stat().st_ino, inode)
        self.assertEqual(self.book.path.read_bytes(), saved)

        self.record_running_gate('other', 'm7a.8xlarge', 'fixture-region')
        document = cloud_gate.read(self.book.path)
        self.assertEqual(document['version'], 2)
        self.assertEqual(ledger.rows(document, 'gate_reservations')[0]['cleanup'], pending)

    def test_reconcile_first_confirm_preserves_the_valid_result_time(self) -> None:
        received_at = int(self.now)
        confirmed_ledgers: list[bytes] = []
        recovery = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)

        def confirm_through_reconcile(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            reply = self.fake(arguments, **options)
            if 'terminate-instances' in arguments:
                self.advance(120)
                recovery.reconcile()
                self.assertEqual(self.book.read_snapshot().gate_reservations[0].state,
                                 ledger.GateTerminated(received_at, 'i-fixture'))
                confirmed_ledgers.append(self.book.path.read_bytes())
                self.advance(60)
            return reply

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=confirm_through_reconcile),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        with mock.patch.object(cloud_gate, 'process_start', return_value=Started('fixture-start')):
            self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')
        self.assertEqual(confirmed_ledgers, [self.book.path.read_bytes()])

    def test_reconcile_during_termination_describe_timeout_keeps_the_complete_result(self) -> None:
        received_at = int(self.now)
        confirmed_ledgers: list[bytes] = []
        recovery = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'describe-instances' in arguments and self.fake.terminated:
                recovery.reconcile()
                self.assertEqual(self.book.read_snapshot().gate_reservations[0].state,
                                 ledger.GateTerminated(received_at, 'i-fixture'))
                confirmed_ledgers.append(self.book.path.read_bytes())
                timeout = cast(float, options['timeout'])
                self.advance(timeout)
                raise subprocess.TimeoutExpired(arguments, timeout)
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        with (mock.patch.object(cloud_gate, 'process_start', return_value=Started('fixture-start')),
              redirect_stderr(StringIO()) as errors):
            outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['status'], 'complete', outcome)
        self.assertEqual(cloud_gate_run.outcome_result(self.folder, outcome), self.fake.result)
        self.assertEqual(confirmed_ledgers, [self.book.path.read_bytes()])
        self.assertNotIn('termination not confirmed', errors.getvalue())

    def test_reconcile_command_ends_an_expired_gate_and_launches_no_box(self) -> None:
        self.record_running_gate('expired', 'm7a.8xlarge', 'us-east-2')
        api = AwsCli('fixture', 'us-east-2', 1, execute=self.fake)
        arguments = ['cloud_gate', '--reconcile', '--directory', str(self.state), '--settings', str(self.settings)]
        with mock.patch.object(sys, 'argv', arguments), mock.patch.object(cloud_gate, 'AwsCli', return_value=api):
            self.assertEqual(cloud_gate.main(), 0)
        worker = ['cloud_gate', '--worker', str(self.folder), '--directory', str(self.state)]
        with (mock.patch.object(sys, 'argv', worker), redirect_stderr(StringIO()) as error,
              self.assertRaises(SystemExit) as refused):
            _ = cloud_gate.main()
        self.assertEqual(refused.exception.code, 2)
        self.assertIn('--worker and --cleanup require --sidecar', error.getvalue())
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateTerminated)
        operations = {command[command.index('--region') + 3] for command in self.fake.commands}
        self.assertEqual(operations, {'terminate-instances', 'describe-instances'})
        self.assertEqual(self.fake.launches, [])

    def test_reconcile_closes_the_missing_box_in_a_batch(self) -> None:
        worker, _ = self.steering_fixture()
        timeout = cloud_gate.settings().number('termination_timeout_s')
        pause: Callable[[float], None] = lambda _seconds: self.advance(timeout)
        worker.pause = pause
        self.record_running_gate('missing', 'm7a.8xlarge', 'us-west-2')
        self.record_running_gate('present', 'm7a.8xlarge', 'us-west-2')
        self.advance(1200)
        self.fake.confirm_termination = False

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'describe-instances' in arguments and 'i-missing' in arguments:
                raise AwsUnavailable('An error occurred (InvalidInstanceID.NotFound) when calling the DescribeInstances operation')
            return self.fake(arguments, **options)

        worker.apis.clear()
        worker.api = AwsCli('fixture', 'us-east-2', 1, execute=transport)
        worker.reconcile()
        by_attempt = {row.attempt: row.state for row in self.book.read_snapshot().gate_reservations}
        self.assertIsInstance(by_attempt['missing'], ledger.GateTerminated)
        self.assertEqual(by_attempt['present'], ledger.GateRunning('i-present'))
        self.assertIn('i-present', self.fake.terminated_instances)

    def test_trial_sweep_preserves_an_expired_trial_with_a_live_worker(self) -> None:
        worker = self.worker_with_pending_gate()
        current = self.root / 'trials' / 'current'
        previous = current.parent / 'previous' / 'orphan'
        current.mkdir(parents=True)
        previous.mkdir(parents=True)
        cloud_gate.save(previous / 'request.json', {'attempt': 'orphan', 'expires': int(self.now) + 1200})
        cloud_gate.save(previous / 'launch.json', {'instance': 'i-live'})
        self.book.gate_owner('orphan', ledger.GateWorkerOwner(os.getpid(), 'fixture-start', str(previous)))
        self.advance(1201)
        with mock.patch.object(cloud_gate, 'process_start', return_value=Started('fixture-start')):
            aws_trial.sweep_trial_resources(current, worker)
        self.assertEqual(self.fake.commands, [])
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)

    def test_trial_sweep_terminates_only_the_dead_owner_in_an_expired_trial(self) -> None:
        worker = self.worker_with_pending_gate()
        self.assertIsInstance(self.book.reserve_gate(self.settings, ledger.GateReservation(
            'live', int(self.now), int(self.now) + 1200, Decimal('.8'), Decimal(0))), ledger.GateReserved)
        current = self.root / 'trials' / 'current'
        current.mkdir(parents=True)
        for attempt, pid, instance in (('orphan', 9001, 'i-dead'), ('live', 9002, 'i-live')):
            folder = current.parent / 'previous' / attempt
            folder.mkdir(parents=True)
            cloud_gate.save(folder / 'request.json', {'attempt': attempt, 'expires': int(self.now) + 1200})
            cloud_gate.save(folder / 'launch.json', {'instance': instance})
            self.book.gate_owner(attempt, ledger.GateWorkerOwner(pid, 'fixture-start', str(folder)))
            self.book.resolve_gate(attempt, ledger.GateRunning(instance))
        self.advance(1201)
        def owner_state(pid: int) -> Gone | Started:
            return Gone() if pid == 9001 else Started('fixture-start')
        with mock.patch.object(cloud_gate, 'process_start', side_effect=owner_state):
            aws_trial.sweep_trial_resources(current, worker)
        self.assertEqual(self.fake.terminated_instances, {'i-dead'})
        states = {row.attempt: row.state for row in self.book.read_snapshot().gate_reservations}
        self.assertEqual(states['orphan'], ledger.GateTerminated(int(self.now), 'i-dead'))
        self.assertEqual(states['live'], ledger.GateRunning('i-live'))

    def test_cleanup_failure_retains_booking_and_retry_closes_it(self) -> None:
        worker = self.worker_with_pending_gate()
        cloud_gate.save(self.folder / 'request.json', {'attempt': 'orphan', 'expires': int(self.now) + 1200})
        cloud_gate.save(self.folder / 'launch.json', {'instance': 'i-fixture'})
        self.book.resolve_gate('orphan', ledger.GateRunning('i-fixture'))
        self.fake.describe_errors = [AwsUnavailable('fixture outage')]
        self.fake.confirm_termination = False
        self.assertFalse(cloud_gate.cleanup_folder(self.folder, worker))
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateRunning)
        self.fake.confirm_termination = True
        self.assertTrue(cloud_gate.cleanup_folder(self.folder, worker))
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateTerminated)

    def test_each_log_download_publishes_module_progress(self) -> None:
        config = self.root / 'cloud_gate.conf'
        _ = config.write_text(re.sub(r'(?m)^instance_check_s=.*$', 'instance_check_s=6', config.read_text()))
        self.fake.has_log = False
        self.fake.has_result = False
        self.fake.log = 'Runner: 1 modules, whole machine, 32 CPUs\n'
        started = self.now
        polls: dict[float, list[str]] = {}

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            elapsed = self.now - started
            if 'list-objects-v2' in arguments:
                self.assertEqual(arguments[arguments.index('--prefix') + 1], 'artifacts/attempt/')
                self.assertEqual(arguments[arguments.index('--bucket') + 1], 'fixture-bucket')
                polls.setdefault(elapsed, []).append('list-objects-v2')
            elif 'get-object' in arguments:
                polls[elapsed].append(arguments[arguments.index('--key') + 1].rsplit('/', 1)[-1])
            elif 'describe-instances' in arguments and self.fake.launches and not self.fake.terminated:
                polls.setdefault(elapsed, []).append('describe-instances')
            return self.fake(arguments, **options)

        def advance_poll(seconds: float) -> None:
            self.advance(seconds)
            elapsed = self.now - started
            self.fake.has_log = elapsed >= 2
            if elapsed == 6:
                self.fake.log += 'fixture/test_ok.py exit=0 seconds=1.00\n'
                # The box log push: the guest gate pid, then two timeline lines; the newest memory use counts.
                self.fake.log += 'gate_pid=4321\n' + ''.join(
                    f'2026-11-29T05:00:0{index}Z loadavg=1.00 1.00 1.00 1/200 300 MemAvailable:    1024 kB '
                    + f'processes=200 cpu_busy_percent=50.00 memory_used_bytes={used}\n'
                    for index, used in enumerate((1 << 30, 2 << 30)))
            self.fake.has_result = elapsed >= 10

        sidecar = self.folder / 'reservation.cgroup'
        worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=transport),
            self.book, self.settings, sidecar, clock=lambda: self.now, pause=advance_poll)
        with (mock.patch.object(time, 'monotonic', side_effect=lambda: self.now),
              mock.patch.object(progress_profile, 'publish_counter', wraps=progress_profile.publish_counter) as publish):
            self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')
        self.assertEqual(polls, {
            0: ['describe-instances', 'list-objects-v2'],
            2: ['list-objects-v2', 'gate.log'],
            4: ['list-objects-v2'],
            6: ['describe-instances', 'list-objects-v2', 'gate.log'],
            8: ['list-objects-v2'],
            10: ['list-objects-v2', 'result.json', 'gate.log'],
        })
        started_counter = progress_profile.ProgressCounter('modules', 0, 1)
        finished_counter = progress_profile.ProgressCounter('modules', 1, 1)
        self.assertEqual(progress_profile.read_counter(sidecar), finished_counter)
        self.assertEqual(publish.call_args_list, [mock.call(sidecar, counter)
            for counter in (started_counter, finished_counter, finished_counter)])
        use = remote_use.read(sidecar)
        assert isinstance(use, remote_use.RemoteUse)
        self.assertEqual((use.vcpus, use.used, use.pid, use.at, use.region, use.cpu),
                         (worker.size_vcpus, 2 << 30, 4321, self.now, worker.box_region, remote_use.BoxCpu(50.0, 50.0)))
        self.assertGreater(worker.size_vcpus, 0)
        self.assertTrue(worker.box_region)

    def test_box_use_reads_the_newest_memory_line_the_gate_pid_and_the_cpu_or_reports_them_unknown(self) -> None:
        self.assertEqual(cloud_gate.log_box_use(''),
                         (remote_use.UnknownUse(), remote_use.PidNotReported(), remote_use.CpuNotReported()))
        text = ('2026-11-29T05:00:00Z stage=tests start\ngate_pid=77\n'
                + '2026-11-29T05:00:05Z loadavg=1 processes=9 cpu_busy_percent=1.00 memory_used_bytes=100\n'
                + '2026-11-29T05:00:10Z loadavg=1 processes=9 cpu_busy_percent=88.00 memory_used_bytes=300\n'
                + ' 12  0.1  900 python3 gate_pid=5 memory_used_bytes=9\n')
        self.assertEqual(cloud_gate.log_box_use(text), (300, 77, remote_use.BoxCpu(88.0, 44.5)))

    def test_request_publishes_module_count_before_the_box_starts(self) -> None:
        sidecar = self.root / 'first-counter.cgroup'
        cloud_gate_run.publish_first_counter(sidecar, {'modules': ['scripts/a/test_a.py', 'scripts/b/test_b.py']})
        self.assertEqual(progress_profile.read_counter(sidecar), progress_profile.ProgressCounter('modules', 0, 2))
        retry = progress_profile.ProgressCounter('modules', 1, 2)
        progress_profile.publish_counter(sidecar, retry)
        cloud_gate_run.publish_first_counter(sidecar, {'modules': ['scripts/a/test_a.py', 'scripts/b/test_b.py']})
        self.assertEqual(progress_profile.read_counter(sidecar), retry)

    def test_the_row_counter_keeps_the_modules_that_passed_on_a_box_that_aws_ended(self) -> None:
        sidecar = self.root / 'kept-counter.cgroup'
        worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1), self.book, self.settings, sidecar)
        worker.kept_modules = 2
        _ = (self.folder / 'gate.log').write_text('Runner: 3 modules, whole machine, 8 CPUs\nfixture/test_ok.py exit=0 seconds=1.00\n')
        _ = worker.publish_log(self.folder)
        self.assertEqual(progress_profile.read_counter(sidecar), progress_profile.ProgressCounter('modules', 3, 5))

    def test_a_lost_box_keeps_only_modules_with_no_red_or_stopped_result(self) -> None:
        text = ('fixture/test_a.py exit=0 seconds=1.50\nfixture/test_b.py exit=1 seconds=2.00\n'
                + 'fixture/test_b.py exit=0 seconds=2.00\nfixture/test_c.py exit=0 seconds=3.00 stopped\n'
                + 'other/test_d.py exit=0 seconds=4.00\n')
        modules = ['scripts/fixture/test_a.py', 'scripts/fixture/test_b.py', 'scripts/fixture/test_c.py']
        self.assertEqual(cloud_gate_run.lost_box_passes(StringIO(text), modules), {'scripts/fixture/test_a.py': 1.5})

    def test_a_request_keeps_lost_passes_but_never_drops_every_module(self) -> None:
        box: dict[str, object] = {'attempt': 'lost', 'kept': [{'module': 'scripts/a/test_a.py', 'seconds': 1.5}]}
        request: dict[str, object] = {'modules': ['scripts/a/test_a.py', 'scripts/b/test_b.py']}
        cloud_gate_run.keep_lost_passes(request, [box])
        self.assertEqual(request['modules'], ['scripts/b/test_b.py'])
        self.assertEqual(cloud_gate.kept_passes(request), {'scripts/a/test_a.py': ('lost', 1.5)})
        jobs = cloud_gate_run.kept_jobs(request)
        self.assertEqual([(job.suite, job.module, job.returncode, job.seconds) for job in jobs], [('a', 'test_a.py', 0, 1.5)])
        every: dict[str, object] = {'modules': ['scripts/a/test_a.py']}
        cloud_gate_run.keep_lost_passes(every, [box])
        self.assertEqual(every['modules'], ['scripts/a/test_a.py'])
        self.assertEqual(cloud_gate_run.kept_jobs(every), ())

    def test_module_progress_counts_each_module_once(self) -> None:
        text = ('Runner: 2 modules, whole machine, 16 CPUs\n'
                + 'fixture/test_one.py exit=1 seconds=1.00\n'
                + 'fixture/test_two.py exit=-15 seconds=2.00 stopped\n'
                + 'fixture/test_one.py exit=0 seconds=1.00\n')
        self.assertEqual(cloud_gate.log_progress(text), progress_profile.ProgressCounter('modules', 2, 2))
        self.assertIsInstance(cloud_gate.log_progress('Preparing tools\n'), progress_profile.NoCounter)
        self.assertIsInstance(cloud_gate.log_progress('Runner: 0 modules, whole machine, 32 CPUs\n'),
                              progress_profile.NoCounter)

    def test_module_progress_counts_a_path_with_a_space(self) -> None:
        log = ('Runner: 1 modules, whole machine, 16 CPUs\n'
               + 'fixture/test_has space.py exit=0 seconds=1.00\n')
        self.assertEqual(cloud_gate.log_progress(log), progress_profile.ProgressCounter('modules', 1, 1))

    def test_module_progress_ignores_indented_results(self) -> None:
        log = ('Runner: 2 modules, whole machine, 16 CPUs\n'
               + '--- fixture/test_one.py exit=1 ---\n'
               + '  nested/test_other.py exit=0 seconds=1.00\n'
               + '--- end module failure ---\n'
               + 'fixture/test_one.py exit=1 seconds=2.00\n')
        self.assertEqual(cloud_gate.log_progress(log), progress_profile.ProgressCounter('modules', 1, 2))

    def test_module_progress_excludes_the_type_check(self) -> None:
        log = ('Runner: 2 modules, whole machine, 16 CPUs\n'
               + 'fixture/test_one.py exit=0 seconds=1.00\n'
               + 'types/basedpyright exit=1 seconds=2.00\n')
        self.assertEqual(cloud_gate.log_progress(log), progress_profile.ProgressCounter('modules', 1, 2))

    def test_module_progress_ignores_malformed_numbers(self) -> None:
        oversized = '9' * 5000
        log = ('Runner: 2 modules, whole machine, 16 CPUs\n'
               + f'Runner: {oversized} modules, whole machine, 16 CPUs\n'
               + f'Runner: 1 modules, whole machine, {oversized} CPUs\n'
               + 'fixture/test_one.py exit=0 seconds=1.00\n'
               + f'fixture/test_two.py exit={oversized} seconds=1.00\n'
               + 'fixture/test_three.py exit=0 seconds=unavailable\n')
        self.assertEqual(cloud_gate.log_progress(log), progress_profile.ProgressCounter('modules', 1, 2))

    def test_each_log_download_publishes_cloud_state_and_latest_failures(self) -> None:
        self.fake.log = ('Runner: 2 modules, whole machine, 16 CPUs\n'
                        + 'fixture/test_one.py exit=1 seconds=1.00\n'
                        + 'fixture/test_two.py exit=-15 seconds=2.00 stopped\n'
                        + 'fixture/test_one.py exit=0 seconds=1.00\n'
                        + 'Cloud gate: uploading\n')
        sidecar = self.folder / 'reservation.cgroup'

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'run-instances' in arguments:
                self.assertEqual(cloud_progress.read(sidecar),
                    cloud_progress.CloudProgress('requesting', 32, 0, self.now, stage='launch'))
            elif not self.fake.launches:
                self.assertIsInstance(cloud_progress.read(sidecar), cloud_progress.NoCloudProgress)
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=transport),
            self.book, self.settings, sidecar, clock=lambda: self.now, pause=self.advance)
        with mock.patch.object(cloud_progress, 'publish', wraps=cloud_progress.publish) as publish:
            self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')
        expected = cloud_progress.CloudProgress('uploading', 16, 1, self.now,
            stage='uploading', region='fixture-region', zone='a')
        self.assertEqual(cloud_progress.read(sidecar), expected)
        self.assertEqual(publish.call_args_list[-1], mock.call(sidecar, expected))
        states = [cast(cloud_progress.CloudProgress, call.args[1]).state for call in publish.call_args_list]
        self.assertEqual(states, ['requesting', 'requesting', 'uploading'])

    def test_paired_log_uses_the_last_stage_without_changing_merge_failure_counts(self) -> None:
        boot = ('2026-11-12T13:57:00Z stage=boot\n'
                '2026-11-12T13:57:01Z stage=tools ready\n'
                '2026-11-12T13:57:02Z stage=tools checked\n'
                '2026-11-12T13:57:03Z stage=source ready\n')
        cases = (
            (boot, 'setup', 'source ready'),
            (boot + '2026-11-12T13:57:04Z stage=warm-up base\n', 'setup', 'warm-up base'),
            (boot + '2026-11-12T13:57:04Z stage=round 2 of 3 base\n', 'running', 'round 2 of 3 base'),
            (boot + '2026-11-12T13:57:04Z stage=round 2 of 3 base\n2026-11-12T13:57:05Z stage=finish\n',
             'running', 'finish'),
        )
        for log, state, stage in cases:
            with self.subTest(stage=stage):
                result = cloud_gate.log_cloud_progress(log, 32, 100)
                self.assertEqual((result.state, result.stage, result.failed_modules), (state, stage, 0))

    def test_merge_log_clears_stages_after_the_runner_and_keeps_its_counter(self) -> None:
        log = ('2026-11-12T13:57:00Z stage=tests start\n'
               'Runner: 3 modules, whole machine, 16 CPUs\n'
               'fixture/test_one.py exit=1 seconds=1.0\n'
               'fixture/test_two.py exit=0 seconds=1.0\n'
               '2026-11-12T13:57:01Z stage=round 2 of 3 base\n')
        result = cloud_gate.log_cloud_progress(log, 32, 100)
        self.assertEqual(result, cloud_progress.CloudProgress('running', 16, 1, 100))
        self.assertEqual(cloud_gate.log_progress(log), progress_profile.ProgressCounter('modules', 2, 3))
        result = cloud_gate.log_cloud_progress(log + 'Cloud gate: uploading\n', 32, 101)
        self.assertEqual(result, cloud_progress.CloudProgress('uploading', 16, 1, 101, stage='uploading'))

    def test_empty_log_shows_launch_until_the_first_box_stage(self) -> None:
        self.assertEqual(cloud_gate.log_cloud_progress('', 32, 100),
                         cloud_progress.CloudProgress('requesting', 32, 0, 100, stage='launch'))
        self.assertEqual(cloud_gate.log_cloud_progress('2026-11-12T13:57:00Z stage=boot\n', 32, 101),
                         cloud_progress.CloudProgress('setup', 32, 0, 101, stage='boot'))

    def test_launched_gate_publishes_its_region_and_zone_after_launch(self) -> None:
        worker, _ = self.steering_fixture()
        self.fake.refusals = ['InsufficientInstanceCapacity'] * 6
        self.fake.log = '2026-11-12T13:57:00Z stage=round 2 of 3 base\n'
        with mock.patch.object(cloud_progress, 'publish', wraps=cloud_progress.publish) as publish:
            self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')
        updates = [cast(cloud_progress.CloudProgress, call.args[1]) for call in publish.call_args_list]
        self.assertTrue(all((row.region, row.zone) == ('', '') for row in updates[:-2]))
        self.assertEqual(updates[-2], cloud_progress.CloudProgress('requesting', 32, 0, self.now,
            stage='launch', region='us-west-2', zone='us-west-2a'))
        final = updates[-1]
        self.assertEqual((final.region, final.zone, final.stage), ('us-west-2', 'us-west-2a', 'round 2 of 3 base'))
        saved = cloud_gate.read(self.folder / 'launch.json')
        self.assertEqual((saved['region'], saved['zone']), ('us-west-2', 'us-west-2a'))

    def test_cloud_state_tracks_setup_running_and_capacity_fallback_size(self) -> None:
        self.assertEqual(cloud_gate.log_cloud_progress('Preparing tools\n', 32, 1),
                         cloud_progress.CloudProgress('setup', 32, 0, 1))
        self.assertEqual(cloud_gate.log_cloud_progress('Runner: 3 modules, whole machine, 16 CPUs\n', 32, 2),
                         cloud_progress.CloudProgress('running', 16, 0, 2))
        self.fake.refusals = ['An error occurred (InsufficientInstanceCapacity) when calling the RunInstances operation: fixture'] * 3
        with mock.patch.object(cloud_progress, 'publish', wraps=cloud_progress.publish) as publish:
            self.assertEqual(self.execute()['status'], 'complete')
        sizes = [cast(cloud_progress.CloudProgress, call.args[1]).size_vcpus for call in publish.call_args_list]
        self.assertEqual(sizes, [32, 32, 16, 16, 16, 16])

    def test_instance_and_volume_tags_use_the_machine_name(self) -> None:
        self.assertEqual(self.execute()['status'], 'complete')
        for resource in ledger.rows(self.fake.launches[0], 'TagSpecifications'):
            tags = {str(row['Key']): row['Value'] for row in ledger.rows(resource, 'Tags')}
            self.assertEqual(tags['Name'], 'cloud-claude-gate')
            self.assertEqual(tags['Workload'], 'cloud-claude-gate')

    def test_first_hourly_read_after_a_gate_reconciles_the_period_before_deployment(self) -> None:
        self.assertEqual(self.execute()['status'], 'complete')
        # List 950: the gate makes no Cost Explorer read; the hourly refresh reads.
        self.assertFalse(any('get-cost-and-usage' in command for command in self.fake.commands))
        reader = AwsCli('build-scaler', 'fixture-region', 1, execute=self.fake)
        def hourly(at: int) -> None:
            _ = self.book.refresh_charges(self.settings, at, lambda start, end: fetch_account_charges(
                reader, start, end, at, Decimal('.01')))
        hourly(int(self.now))
        charge_files = list((self.state / 'charges').glob('*.json'))
        self.assertEqual(len(charge_files), 1)
        reading = ledger.read_charge(charge_files[0])
        self.assertLess(reading.period_end, self.book.read_snapshot().inventories[0].at)
        self.assertEqual(reading.estimated_usd, Decimal(0))
        self.assertEqual(reading.actual_usd, Decimal(0))
        commands = [row for row in self.fake.commands if 'get-cost-and-usage' in row]
        self.assertEqual(commands[0][commands[0].index('--filter') + 1], USAGE_ONLY)
        self.assertEqual(commands[0][commands[0].index('--group-by') + 1], 'Type=DIMENSION,Key=USAGE_TYPE')
        self.fake.billing_pages = [account_reply(commands[0], '-0.0000036')]
        hourly(int(self.now) + 86400)
        self.assertLess(min(row.usd for row in self.book.read_snapshot().reconciliations), Decimal(0))
        # A failed hourly read raises after it saves the failure with its fee; the saved bill stays.
        self.fake.billing_pages = [{'ResultsByTime': []}]
        with self.assertRaisesRegex(ledger.ChargeReadError, 'daily reply is unavailable'):
            hourly(int(self.now) + 172800)
        failure, = self.book.read_snapshot().charge_read_failures
        self.assertEqual((failure.reason, failure.query_usd), ('Cost Explorer daily reply is unavailable', Decimal('0.01')))

    def test_remote_failure_remains_red_without_fallback(self) -> None:
        self.fake.result = self.result(1)
        outcome = self.execute()
        self.assertEqual(outcome['status'], 'complete')
        # The outcome names the downloaded result and holds no second copy.
        self.assertEqual(outcome.get('result_file'), cloud_gate.RESULT_FILE)
        self.assertNotIn('result', outcome)
        result = cloud_gate_run.outcome_result(self.folder, outcome)
        self.assertFalse(gate_box.decode_run(result['gate']).passed)
        self.assertEqual(self.book.launches()[-1]['result'], 'finished')

    def test_invalid_result_does_not_record_finished_time(self) -> None:
        self.fake.result['tree'] = 'other-tree'
        self.assertEqual(self.execute()['status'], 'machine-lost')
        self.assertEqual([row['result'] for row in self.book.launches()], ['launched'])

    def test_capacity_tries_every_zone_before_the_smaller_size(self) -> None:
        self.fake.refusals = ['An error occurred (InsufficientInstanceCapacity) when calling the RunInstances operation: fixture'] * 3
        self.assertEqual(self.execute()['status'], 'complete')
        choices = [(row['InstanceType'], ledger.rows(row, 'NetworkInterfaces')[0]['SubnetId'])
                   for row in self.fake.launches]
        self.assertEqual(choices, [('m7a.8xlarge', 'fixture-a'), ('m7a.8xlarge', 'fixture-b'),
                                   ('m7a.4xlarge', 'fixture-a'), ('m7a.4xlarge', 'fixture-b')])
        self.assertEqual(self.book.launches()[-1], {'time': self.now, 'attempt': 'attempt',
            'instance_type': 'm7a.4xlarge', 'vcpus': 16, 'result': 'finished', 'gate_s': 1.0, 'mode': 'gate',
            'region': 'fixture-region', 'gate_job': {'kind': 'GateJobNotRecorded'}})
        spends = self.book.spend_days(read_settings(self.settings), int(self.now))
        self.assertEqual(sum(day.runs for day in spends), 1)
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].instance_type, 'm7a.4xlarge')

    def test_targeted_run_records_mode_and_gate_job_in_every_event(self) -> None:
        self.request['mode'] = gate.SuiteMode.TARGETED.value
        job_record = {'kind': 'StepJob', 'step': 'test-affected', 'unit': '', 'branch': '', 'modules': 0}
        self.request['gate_job'] = job_record
        cloud_gate.save(self.folder / 'request.json', self.request)
        self.fake.refusals = ['An error occurred (InsufficientInstanceCapacity) when calling the RunInstances operation: fixture']
        self.assertEqual(self.execute()['status'], 'complete')
        rows = self.book.launches()
        self.assertEqual([row['result'] for row in rows], ['refused', 'launched', 'finished'])
        self.assertTrue(all(row['mode'] == gate.SuiteMode.TARGETED.value for row in rows))
        self.assertEqual([row['gate_job'] for row in rows], [job_record] * 3)

    def test_worker_completes_when_the_request_job_is_unreadable(self) -> None:
        jobs: tuple[tuple[str, object], ...] = (
            ('unknown', {'kind': 'FutureGateJob'}),
            ('damaged', {'kind': 'StepJob', 'step': 'test-all', 'modules': []}),
        )
        for attempt, job in jobs:
            with self.subTest(attempt=attempt):
                folder = self.root / attempt
                folder.mkdir()
                request = {**self.request, 'attempt': attempt, 'gate_job': job, 'source_key': ''}
                cloud_gate.save(folder / 'request.json', request)
                fake = FakeGateAws()
                fake.result = {**self.result(), 'attempt': attempt}
                ledger.mapping(fake.result['record'])['id'] = 'gate-' + attempt
                worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=fake),
                    self.book, self.settings, folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
                with mock.patch.object(worker, 'reconcile', wraps=worker.reconcile) as reconcile:
                    self.assertEqual(worker.execute(folder, request, self.deployment)['status'], 'complete')
                reconcile.assert_called_once_with()
                rows = [row for row in self.book.launches() if row['attempt'] == attempt]
                self.assertEqual([row['result'] for row in rows], ['launched', 'finished'])
                self.assertEqual([row['gate_job'] for row in rows], [{'kind': 'GateJobNotRecorded'}] * 2)

    def test_all_capacity_refusals_allow_local_fallback(self) -> None:
        code = 'InsufficientInstanceCapacity'
        high_offer = ('m7a.4xlarge', 'b')
        region = 'fixture-region'
        cap = gate_spot_policy(cloud_gate.settings()).cap
        self.fake.spot_history[region] = [
            {'InstanceType': size, 'AvailabilityZone': zone,
             'SpotPrice': str(cap + 1 if (size, zone) == high_offer else cap),
             'Timestamp': datetime.fromtimestamp(self.now, UTC).isoformat()}
            for size in ('m7a.8xlarge', 'm7a.4xlarge') for zone in ('a', 'b')]
        self.fake.refusals = [f'An error occurred ({code}) when calling the RunInstances operation: fixture'] * 3
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        path = self.folder / 'outcome.json'
        with redirect_stdout(StringIO()) as output:
            outcome = worker.execute(self.folder, self.request, self.deployment, outcome_path=path)
        self.assertEqual(outcome, {'status': 'fallback', 'reason': 'Spot capacity is unavailable in every configured region'})
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent)
        rows = [ledger.mapping(cast(object, json.loads(line)))
                for line in (self.state / 'cloud-gate-launches.jsonl').read_text().splitlines()]
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row['mode'] == 'gate' for row in rows))
        self.assertTrue(all(row['result'] == 'refused' for row in rows))
        self.assertEqual(output.getvalue().count('Cloud gate refused:'), 3)
        saved = cloud_gate.read(path)
        readings = ledger.rows(saved, 'spot_price_reads')
        self.assertEqual([(row['region'], row['used']) for row in readings], [(region, True)])
        self.assertEqual(saved['spot_price_reads'], rows[0]['spot_price_reads'])
        self.assertCountEqual(ledger.rows(saved, 'dropped_offers'), [
            {'region': row['region'], 'instance_type': row['instance_type'],
             'zone': row['availability_zone'], 'reason': code} for row in rows]
            + [{'region': region, 'instance_type': high_offer[0], 'zone': high_offer[1], 'reason': 'price_cap'}])

    def test_refusal_evidence_survives_a_worker_restart(self) -> None:
        code = 'InsufficientInstanceCapacity'
        self.fake.refusals = [f'An error occurred ({code}) when calling the RunInstances operation: fixture'] * 4
        launch_path = self.folder / 'launch.json'
        save = cloud_gate.save

        def stop_after_advance(path: Path, row: dict[str, object]) -> None:
            save(path, row)
            if path == launch_path and row.get('variant') == 1:
                raise SystemExit('fixture worker stopped after saving the next offer')

        with (mock.patch.object(cloud_gate, 'save', side_effect=stop_after_advance),
              self.assertRaisesRegex(SystemExit, 'fixture worker stopped'), redirect_stdout(StringIO())):
            _ = self.execute()

        first, = ledger.rows(cloud_gate.read(launch_path), 'dropped_offers')
        self.assertEqual(first['reason'], code)
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        path = self.folder / 'outcome.json'
        with redirect_stdout(StringIO()):
            outcome = worker.execute(self.folder, self.request, self.deployment, outcome_path=path)

        self.assertEqual(outcome['reason'], 'Spot capacity is unavailable in every configured region')
        self.assertEqual([row['ClientToken'] for row in self.fake.launches], [f'attempt-{i}' for i in range(4)])
        drops = ledger.rows(cloud_gate.read(path), 'dropped_offers')
        self.assertEqual(len(drops), 4)
        self.assertEqual(drops[0], first)
        self.assertTrue(all(row['reason'] == code for row in drops))

    def test_saved_offers_require_a_reason(self) -> None:
        offer = {'region': 'fixture-region', 'instance_type': 'm7a.8xlarge', 'zone': 'a', 'reason': 'launch_deadline'}
        incomplete = {**offer, 'zone': 'b'}
        del incomplete['reason']
        launch: dict[str, object] = {'dropped_offers': [offer, incomplete, None,
            {**offer, 'reason': 42}, {**offer, 'reason': ''}, {**offer, 'reason': '  '}]}

        self.assertEqual(cloud_gate.saved_dropped_offers(launch), {('fixture-region', 'm7a.8xlarge', 'a'): offer})

    def test_rejected_parameter_falls_back_and_records_a_refusal(self) -> None:
        reason = ('An error occurred (InvalidParameterValue) when calling the RunInstances operation: '
                  + 'Encoded User data is limited to 25600 bytes; account 123456789012 subnet-fixture i-private')
        self.fake.refusals = [reason]
        with redirect_stdout(StringIO()) as output:
            outcome = self.execute()
        self.assertEqual(outcome['status'], gate_dispatch.AWS_CLOSED)
        self.assertIn('InvalidParameterValue', str(outcome['reason']))
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent)
        rows = self.book.launches()
        evidence = cloud_gate.read(self.folder / 'launch.json')['spot_price_reads']
        self.assertEqual(rows, ({'time': self.now, 'attempt': 'attempt', 'instance_type': 'm7a.8xlarge',
            'vcpus': 32, 'availability_zone': 'a', 'result': 'refused', 'mode': 'gate', 'error_code': 'InvalidParameterValue',
            'reason': reason, 'region': 'fixture-region', 'spot_price_reads': evidence,
            'cheapest_zone': 'a', 'skipped_capacity_pauses': [], 'dropped_offers': [],
            'gate_job': {'kind': 'GateJobNotRecorded'}},))
        self.assertEqual(output.getvalue(), 'Cloud gate refused: m7a.8xlarge in a: InvalidParameterValue\n')
        for private in ('123456789012', 'subnet-fixture', 'i-private', 'RED'):
            self.assertNotIn(private, output.getvalue() + str(outcome))

    def test_launched_box_records_vcpus_and_download_links(self) -> None:
        self.assertEqual(self.execute()['status'], 'complete')
        rows = self.book.launches()
        evidence = cloud_gate.read(self.folder / 'launch.json')['spot_price_reads']
        self.assertEqual(rows, ({'time': self.now, 'attempt': 'attempt', 'instance_type': 'm7a.8xlarge',
            'vcpus': 32, 'availability_zone': 'a', 'result': 'launched', 'error_code': '', 'reason': '', 'mode': 'gate',
            'region': 'fixture-region', 'spot_price_reads': evidence, 'cheapest_zone': 'a',
            'skipped_capacity_pauses': [], 'dropped_offers': [], 'launch_confirmed': True,
            'gate_job': {'kind': 'GateJobNotRecorded'}},
            {'time': self.now, 'attempt': 'attempt', 'instance_type': 'm7a.8xlarge',
             'vcpus': 32, 'result': 'finished', 'gate_s': 1.0, 'mode': 'gate', 'region': 'fixture-region',
             'gate_job': {'kind': 'GateJobNotRecorded'}}))
        data = ledger.text(self.fake.launches[0], 'UserData')
        self.assertTrue(data.startswith('#!/bin/sh\n'))
        _, boot = unpack_boot_script(data)
        link_rows = boot.split("<<'GATE_LINKS'\n", 1)[1].split('\nGATE_LINKS', 1)[0]
        links: dict[str, object] = {}
        for line in link_rows.splitlines():
            name, _, _, value = line.split('\t', 3)
            links[cast(str, json.loads(name))] = cast(object, json.loads(value))
        for key in ('guest', 'request', 'source', 'log', 'result', 'boot_error'):
            parsed = urlsplit(ledger.text(links, key))
            query = parse_qs(parsed.query)
            self.assertEqual(parsed.scheme, 'https')
            self.assertEqual(query['X-Amz-Expires'], ['1200'])
            self.assertEqual(query['X-Amz-Security-Token'], ['fixture-token'])
            self.assertTrue(query['X-Amz-Credential'][0].startswith('fixture-access/'))
        self.assertEqual(urlsplit(ledger.text(links, 'log')).path, '/artifacts/attempt/gate.log')
        for payload in (data, boot):
            self.assertNotIn('fixture-secret', payload)
            self.assertNotIn('s3://', payload)
            self.assertNotIn('test_module_0000.py', payload)
        self.assertLess(len(base64.b64encode(data.encode())), 25600)
        self.assertIn('requests/attempt.guest.py', boot)
        self.assertIn('requests/attempt.json', boot)
        self.assertEqual((self.folder / 'guest.py').read_text(), gate_box.GUEST)

    def test_box_receives_module_seconds_and_starts_the_slowest_module_first(self) -> None:
        """List 859: since 28a052da16 no sender gave the box module times, so it ran the modules in name order."""
        self.request['modules'] = ['scripts/fixture/test_fast.py', 'scripts/fixture/test_new.py', 'scripts/fixture/test_slow.py']
        cloud_gate.save(self.folder / 'request.json', self.request)
        run = gate.GateRun(tuple(gate.GateJobResult('fixture', name, 0, 1, 'OK')
                                 for name in ('test_fast.py', 'test_new.py', 'test_slow.py')), 1, 2)
        self.fake.result = {**self.result(), 'gate': gate_box.encode_run(run), 'record': gate_box.completion_record(
            run, 'attempt', 'commit', 'tree', 'fixture-guest', self.now, self.now + 1, 'gate')}
        _ = index.update()
        with closing(sqlite3.connect(index.index_path())) as connection, connection:
            for place, module, wall in (('aws', 'test_fast.py', 10.0), ('aws', 'test_slow.py', 300.0), ('natedev', 'test_fast.py', 900.0)):
                connection.execute('INSERT INTO gate_modules (run_id, src, started_at, suite, module, attempt, restart, wall_s, status)'
                    + " VALUES (?, ?, '2026-01-15T00:00:00+00:00', 'fixture', ?, 1, '', ?, 0)",
                    ('gate-' + place, place + '/2026-01.jsonl', module, wall)).close()
        uploads: dict[str, bytes] = {}

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'put-object' in arguments:
                uploads[arguments[arguments.index('--key') + 1]] = Path(arguments[arguments.index('--body') + 1]).read_bytes()
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertIn('requests/attempt.module_seconds.json', uploads, outcome)
        timings = cast(dict[str, float], json.loads(uploads['requests/attempt.module_seconds.json']))
        self.assertEqual(timings, {'fixture/test_fast.py': 10.0, 'fixture/test_slow.py': 300.0})
        _, boot = unpack_boot_script(ledger.text(self.fake.launches[0], 'UserData'))
        self.assertIn('/requests/attempt.module_seconds.json?', boot)
        repo = self.root / 'repo'
        modules = [('fixture', repo / 'scripts/fixture' / name) for name in ('test_fast.py', 'test_new.py', 'test_slow.py')]
        self.assertEqual([path.name for _, path in gate.module_order(modules, timings, repo)],
                         ['test_new.py', 'test_slow.py', 'test_fast.py'])
        self.assertEqual(outcome['status'], 'complete', outcome)

    def test_gate_times_come_from_the_older_complete_index_during_a_rebuild(self) -> None:
        override_fixture_settings(self.root / 'test_times.conf', 'slowest.claude_commands.runs=5')
        module = 'scripts/fixture/test_slow.py'
        self.record_gate_startup()
        with closing(sqlite3.connect(index.index_path())) as connection, connection:
            connection.execute("""INSERT INTO gate_runs
                (id, src, started_at, step, vcpus, max_jobs, wall_s, modules_run, status, aborted, selection)
                VALUES ('full', 'aws/2026-01.jsonl', '2026-01-15', 'gate', 16, 16, 300, 1, 0, 0, 'full')""").close()
            connection.execute("""INSERT INTO gate_modules
                (run_id, src, started_at, module_started_at, suite, module, attempt, restart, wall_s, status)
                VALUES ('full', 'aws/2026-01.jsonl', '2026-01-15', '2026-01-15', 'fixture', 'test_slow.py', 1, '', 300, 0)""").close()

        def times() -> tuple[object, ...]:
            return (cloud_gate.gate_startup_seconds(self.state, self.now, 1200), cloud_gate.recorded_module_seconds([module]),
                    cloud_gate.slow_module_seconds([module], 16), cloud_gate._full_gate_seconds(16, {}))  # pyright: ignore[reportPrivateUsage]

        complete = index.index_path()
        expected = (60, {module.removeprefix('scripts/'): 300}, {module: 300}, 300)
        self.assertEqual(times(), expected)
        rebuild = 'CREATE INDEX IF NOT EXISTS fixture_index ON steps (status)'
        with mock.patch.object(index, 'COST_INDEXES', (*index.COST_INDEXES, rebuild)):
            self.assertNotEqual(index.index_path(), complete)
            self.assertFalse(index.index_path().exists())
            self.assertEqual(times(), expected)
            with closing(index.open_for_update(index.index_path())) as connection:
                self.assertEqual(times(), expected)
                connection.execute("INSERT INTO meta (key, value) VALUES ('updated_at', '100')").close()
            # The new index is complete and has no gate rows.
            self.assertEqual(times(), (cloud_gate.GateStartupUnmeasured(), {}, {}, 0.0))
        self.assertEqual(times(), expected)
        # The new index replaces the selected one before the open.
        with mock.patch.object(index, 'complete_gate_index_in', side_effect=[self.root / 'removed.sqlite', complete]):
            self.assertEqual(cloud_gate.slow_module_seconds([module], 16), {module: 300})

    def test_aws_outage_before_launch_allows_fallback(self) -> None:
        self.fake.upload_error = 'EndpointConnectionError'
        self.assertEqual(self.execute()['status'], 'fallback')
        self.assertEqual(self.fake.launches, [])
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent(int(self.now)))

    def test_fallback_after_launch_preparation_releases_the_daily_reserve(self) -> None:
        for ledger_format, final_check in (('compact', False), ('compact', True), ('legacy', True)):
            with self.subTest(ledger_format=ledger_format, final_check=final_check):
                if ledger_format == 'legacy':
                    self.assert_legacy_booking_refusal_before_upload()
                else:
                    self.assert_booking_refusal_before_upload(final_check)

    def assert_legacy_booking_refusal_before_upload(self) -> None:
        book = ledger.CostLedger(self.state)
        folder = self.root / 'legacy'
        folder.mkdir()
        request = {**self.request, 'attempt': folder.name, 'placement_claim': folder.name}
        cloud_gate.save(folder / 'request.json', request)
        _ = (folder / 'source.bundle').write_bytes(b'private bundle')
        fake = FakeGateAws()

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'export-credentials' in arguments:
                numeric_settings(self.settings, {'daily_limit_usd': '0.01'})
            return fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            book, self.settings, folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        self.assertEqual(worker.execute(folder, request, self.deployment),
                         {'status': 'fallback', 'reason': 'daily_limit'})
        self.assertTrue(any('export-credentials' in command for command in fake.commands))
        self.assertFalse(any('put-object' in command for command in fake.commands))
        self.assertFalse(fake.launches)
        booking, = book.gate_claim_reservations(folder.name)
        self.assertEqual(booking.state, ledger.GateAbsent(int(self.now)))

    def assert_booking_refusal_before_upload(self, final_check: bool) -> None:
        self.costs({'daily_limit_usd': '0.50'})
        staging = self.root / ('final' if final_check else 'initial')
        ledger.CostLedger(self.state).stage_gate_start(staging, self.settings, int(self.now))
        _ = fixture_pack(staging)
        self.book = ledger.CostLedger(staging)
        attempt = ledger.text(self.request, 'attempt')
        self.request['placement_claim'] = attempt
        cloud_gate.save(self.folder / 'request.json', self.request)
        # Only the price read and credential export overlap the first booking check.
        ready = threading.Barrier(3, timeout=TEST_HANG_GUARD_SECS)

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if arguments[6] in ('describe-spot-price-history', 'export-credentials'):
                _ = ready.wait()
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        reader = ledger.GateSpendingReader(staging)
        proposal = ledger.gate_booking(cloud_gate.settings(), 'replacement', int(self.now), int(self.now) + 1200)
        reason = 'Cost files changed during the spending check'
        recheck = self.book.recheck_gate_booking
        checks: list[tuple[bool, str]] = []

        def conflict(settings_path: Path, booking_attempt: str, now: int) -> str:
            booking = self.book.read_gate_booking(booking_attempt)
            assert booking is not None
            final = bool(booking.client_token)
            checks.append((final, booking.client_token))
            if not final:
                _ = ready.wait()
                if not final_check:
                    return reason
                return recheck(settings_path, booking_attempt, now)
            self.assertEqual(booking.client_token, attempt + '-0')
            self.assertIsInstance(booking.owner, ledger.GateWorkerOwner)
            self.assertEqual(booking.allowance_usd, Decimal('.02'))
            self.assertEqual(reader.gate_booking_refusal(reader.read_snapshot(), self.settings, proposal), 'daily_limit')
            self.advance(1)
            raise ledger.SpendingInputsChanged(reason)

        with mock.patch.object(self.book, 'recheck_gate_booking', side_effect=conflict):
            self.assertEqual(worker.execute(self.folder, self.request, self.deployment),
                             {'status': 'fallback', 'reason': reason})

        self.assertFalse(any('put-object' in command for command in self.fake.commands))
        if not final_check:
            self.assertEqual(checks, [(False, '')])
            self.assertFalse(self.fake.launches)
            self.assertEqual(self.book.read_open_gate_evidence().gate_reservations, [])
            return
        self.assertEqual(checks, [(False, ''), (True, attempt + '-0')])
        self.assertFalse(self.fake.launches)
        self.assertFalse(any('run-instances' in command for command in self.fake.commands))
        self.assertNotIn('arguments', cloud_gate.read(self.folder / 'launch.json'))
        self.assertEqual(self.book.read_open_gate_evidence().gate_reservations, [])
        with closing(sqlite3.connect(staging / ledger.GATE_BOOKING_HISTORY_NAME)) as history:
            with closing(history.execute('SELECT outcome, usage_end FROM bookings WHERE attempt = ?', (attempt,))) as rows:
                self.assertEqual(rows.fetchall(), [('absent', int(self.now))])
        self.assertIsInstance(self.book.reserve_gate(self.settings, proposal), ledger.GateReserved)

    def test_upload_permission_decline_survives_a_close_conflict(self) -> None:
        reason = 'The AWS switch closed before upload'
        self.request['source_form'] = gate_source.SOURCE_FORM
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        close = self.book.resolve_gate
        with (mock.patch.object(worker, '_launch_access', return_value=nullcontext()),
              mock.patch.object(worker, 'launch_switch', return_value=cloud_gate.CloudDeclined(reason, 'aws_closed')),
              mock.patch.object(self.book, 'resolve_gate', wraps=close,
                side_effect=[ledger.SpendingInputsChanged('The bill changed'), cast(object, mock.DEFAULT)]) as settle):
            outcome = worker.execute(self.folder, self.request, self.deployment)

        self.assertEqual(outcome, {'status': gate_dispatch.AWS_CLOSED, 'reason': reason})
        self.assertEqual(settle.call_count, 2)
        self.assertEqual(settle.call_args_list[0].args, settle.call_args_list[1].args)
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent)
        self.assertFalse(any('put-object' in command for command in self.fake.commands))

    def test_upload_decline_releases_stack_lock_during_compact_settlement_retries(self) -> None:
        staging = self.root / 'staged'
        self.book.stage_gate_start(staging, self.settings, int(self.now))
        _ = fixture_pack(staging)
        self.book = ledger.CostLedger(staging)
        cloud_gate.save(staging / 'gate-deployment.json', self.deployment)
        self.request['source_form'] = gate_source.SOURCE_FORM
        expires = ledger.instant(self.request, 'expires')
        poll = cloud_gate.settings().number('result_poll_s')
        reason = 'The AWS switch closed before upload'
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)

        def decline(_request: dict[str, object]) -> cloud_gate.CloudDeclined:
            with account_stack_lock(staging) as access:
                self.assertIs(access, LockResult.BUSY)
            self.now = expires - poll - 1
            return cloud_gate.CloudDeclined(reason, 'aws_closed')

        def conflict(*_args: object, **_kwargs: object) -> None:
            with account_stack_lock(staging) as access:
                self.assertIs(access, LockResult.ACQUIRED)
            raise ledger.SpendingInputsChanged('The bill changed')

        with (mock.patch.object(worker, 'launch_switch', side_effect=decline),
              mock.patch.object(self.book, 'resolve_gate', side_effect=conflict) as settle):
            outcome = worker.execute(self.folder, self.request, self.deployment)

        self.assertEqual(settle.call_count, 2)
        self.assertEqual(self.now, expires)
        self.assertEqual(outcome, {'status': gate_dispatch.AWS_CLOSED, 'reason': reason})
        booking, = self.book.read_open_gate_evidence().gate_reservations
        self.assertIsInstance(booking.state, ledger.GateLaunchPending)
        self.assertFalse(any('put-object' in command or 'run-instances' in command for command in self.fake.commands))

    def test_upload_error_saves_the_original_outcome_if_close_conflicts_persist(self) -> None:
        reason = 'The upload failed'
        expires = ledger.instant(self.request, 'expires')
        poll = cloud_gate.settings().number('result_poll_s')
        output = self.folder / 'outcome.json'
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)

        def fail_upload(*_args: object) -> None:
            self.now = expires - poll - 1
            raise OSError(reason)

        with (mock.patch.object(worker, 'upload_all', side_effect=fail_upload),
              mock.patch.object(self.book, 'resolve_gate',
                side_effect=ledger.SpendingInputsChanged('The bill changed')) as settle):
            outcome = worker.execute(self.folder, self.request, self.deployment, outcome_path=output)

        self.assertEqual(settle.call_count, 2)
        self.assertEqual(self.now, expires)
        self.assertEqual(outcome, {'status': 'fallback', 'reason': reason})
        self.assertEqual(cloud_gate.read(output)['reason'], reason)
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)
        self.assertFalse(self.fake.launches)

    def test_saved_variant_without_arguments_records_absence_before_launch(self) -> None:
        self.fake.launch_timeouts = 1
        self.assertEqual(self.execute()['status'], 'fallback')
        cloud_gate.save(self.folder / 'launch.json', {'variant': 1})
        self.fake.launches.clear()
        with mock.patch.object(s3_presign, 'presign', side_effect=OSError('Cannot prepare the launch')):
            self.assertEqual(self.execute()['status'], 'fallback')
        self.assertEqual(self.fake.launches, [])
        self.assertEqual(cloud_gate.read(self.folder / 'launch.json')['variant'], 1)
        self.assertNotIn('arguments', cloud_gate.read(self.folder / 'launch.json'))
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent(int(self.now)))

    def test_missing_image_allows_fallback(self) -> None:
        self.fake.refusals = ['An error occurred (InvalidAMIID.NotFound) when calling the RunInstances operation: fixture']
        self.assertEqual(self.execute()['status'], gate_dispatch.AWS_CLOSED)

    def test_access_denial_allows_local_fallback(self) -> None:
        self.fake.upload_error = 'AccessDenied'
        self.assertEqual(self.execute()['status'], 'fallback')
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent)

    def test_upload_timeout_allows_local_fallback(self) -> None:
        self.fake.upload_timeout = True
        outcome = self.execute()
        self.assertEqual(outcome['status'], 'fallback')
        self.assertIn('timed out after 30 seconds', str(outcome['reason']))
        self.assertEqual(self.fake.launches, [])
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent)
        self.assertFalse(self.book.launch_history_path.exists())

    def test_worker_journals_cli_call_times_for_uploads_and_launch_retries(self) -> None:
        self.fake.refusals = ['EndpointConnectionError']
        issued: list[ledger.GateAwsCliCall] = []

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            started = self.now
            try:
                return self.fake(arguments, **options)
            finally:
                self.advance(.125)
                if arguments[0] == 'aws':
                    issued.append(ledger.GateAwsCliCall(arguments[5], arguments[6], started, self.now))

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 30, execute=transport),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        with mock.patch.object(cloud_gate, 'time', SimpleNamespace(monotonic=lambda: self.now)):
            self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')
        batches = tuple(ledger.offline_gate_aws_cli_calls(self.state))
        self.assertTrue(all(batch.attempt == self.request['attempt'] for batch in batches))
        recorded = [call for batch in reversed(batches) for call in batch.calls]
        self.assertEqual([call.operation for call in issued[-2:]], ['terminate-instances', 'describe-instances'])
        self.assertEqual(recorded, issued[:-2])
        self.assertFalse(any(call.operation in ('list-objects-v2', 'get-object') for call in issued))
        self.assertTrue(all(call.ended_at - call.started_at == .125 for call in recorded))
        operations = [call.operation for call in recorded]
        selected = [name for name in operations if name in ('put-object', 'export-credentials', 'run-instances')]
        self.assertEqual(selected, ['put-object', 'put-object', 'put-object', 'put-object', 'export-credentials',
                                    'run-instances', 'run-instances'])
        normal_rows = self.book.launches()
        self.assertEqual([row['result'] for row in normal_rows], ['refused', 'launched', 'finished'])
        first, retry, finished = [ledger.mapping(cast(object, json.loads(line)))
            for line in self.book.launch_history_path.read_text().splitlines()]
        self.assertEqual([sample['step'] for sample in ledger.rows(first, ledger.GATE_COST_LEDGER_LOCKS_FIELD)],
                         ['prepare_gate_booking', 'prepare_gate_launch'])
        self.assertNotIn(ledger.GATE_COST_LEDGER_LOCKS_FIELD, retry)
        self.assertNotIn(ledger.GATE_COST_LEDGER_LOCKS_FIELD, finished)
        self.assertTrue(all(ledger.GATE_COST_LEDGER_LOCKS_FIELD not in row for row in normal_rows))
        self.assertTrue(all(ledger.GATE_CLI_CALLS_FIELD not in row for row in normal_rows))
        self.assertEqual(ledger.all_gate_launches(self.state), tuple(reversed(normal_rows)))
        cached_rows = ledger.GateSpendingReader(self.state).read_snapshot().recent_launches(0, self.now)
        self.assertEqual(tuple(dict(row) for row in cached_rows), tuple(reversed(normal_rows)))

    def test_worker_writes_the_launch_inputs_at_the_same_time(self) -> None:
        for assigned in (True, False):
            with self.subTest(assigned=assigned):
                self.assert_parallel_uploads(assigned)

    def assert_parallel_uploads(self, assigned: bool) -> None:
        book = self.book
        folder = self.folder
        request = self.request
        if assigned:
            staging = self.root / 'staged'
            self.book.stage_gate_start(staging, self.settings, int(self.now))
            _ = fixture_pack(staging)
            book = ledger.CostLedger(staging)
            folder = staging / self.folder.name
            folder.mkdir()
            request = {**self.request, 'placement_claim': folder.name}
            cloud_gate.save(folder / 'request.json', request)
            _ = (folder / 'source.bundle').write_bytes(b'private bundle')
        self.fake = FakeGateAws()
        self.fake.result = self.result()
        barrier = threading.Barrier(4, timeout=TEST_HANG_GUARD_SECS)
        writers: set[int] = set()

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if arguments[6] == 'put-object':
                writers.add(threading.get_ident())
                # A sequential write never fills the barrier and breaks it.
                _ = barrier.wait()
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 30, execute=transport),
            book, self.settings, folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        self.assertEqual(worker.execute(folder, request, self.deployment)['status'], 'complete')
        self.assertNotIn('uploads_pending', cloud_gate.read(folder / 'launch.json'))
        self.assertEqual(len(writers), 4)
        keys = [command[command.index('--key') + 1] for command in self.fake.commands if 'put-object' in command]
        attempt = ledger.text(self.request, 'attempt')
        self.assertCountEqual(keys, [ledger.text(self.request, 'source_key'), f'source/{attempt}.style.tar.gz', f'requests/{attempt}.json',
                                     f'requests/{attempt}.guest.py'])

    def test_launch_rows_record_the_attempt_start_before_the_first_aws_call(self) -> None:
        started_at = self.now

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            self.advance(.5)
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 30, execute=transport),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        reconcile = worker.reconcile

        def local_work() -> None:
            # The local checks before the first AWS call take 2 s.
            self.advance(2)
            reconcile()

        with (mock.patch.object(cloud_gate, 'time', SimpleNamespace(monotonic=lambda: self.now)),
              mock.patch.object(worker, 'reconcile', side_effect=local_work)):
            self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')
        batches = tuple(ledger.offline_gate_aws_cli_calls(self.state))
        self.assertTrue(batches)
        self.assertTrue(all(batch.attempt_started_at == started_at for batch in batches))
        first = min(call.started_at for batch in batches for call in batch.calls)
        self.assertEqual(first - started_at, 2)
        self.assertTrue(all(ledger.GATE_ATTEMPT_STARTED_FIELD not in row for row in self.book.launches()))

    def test_launch_rows_name_each_local_step_before_the_box_starts(self) -> None:
        self.request['placement_claim'] = self.request['attempt']
        cloud_gate.save(self.folder / 'request.json', self.request)

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            self.advance(.5)
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 30, execute=transport),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        reconcile = worker.reconcile

        def local_work() -> None:
            # The cleanup scan takes 3 s.
            self.advance(3)
            reconcile()

        with (mock.patch.object(cloud_gate, 'time', SimpleNamespace(monotonic=lambda: self.now)),
              mock.patch.object(worker, 'reconcile', side_effect=local_work)):
            self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')
        steps = [step for batch in reversed(tuple(ledger.offline_gate_aws_cli_calls(self.state))) for step in batch.local_steps]
        names = [step.name for step in steps]
        self.assertEqual(names[:2], ['reconcile', 'read_snapshot'])
        self.assertIn('reserve_gate', names)
        self.assertIn('launch_access', names)
        self.assertIn('read_launch_history', names)
        launch_step, = (step for step in steps if step.name == 'prepare_gate_launch')
        calls = [call for batch in reversed(tuple(ledger.offline_gate_aws_cli_calls(self.state))) for call in batch.calls]
        credentials, = (call for call in calls if call.operation == 'export-credentials')
        launch, = (call for call in calls if call.operation == 'run-instances')
        self.assertLessEqual(credentials.ended_at, launch_step.started_at)
        self.assertLessEqual(launch_step.ended_at, launch.started_at)
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(steps[0].ended_at - steps[0].started_at, 3)
        self.assertTrue(all(ledger.GATE_LOCAL_STEPS_FIELD not in row for row in self.book.launches()))
        self.assertTrue(all(ledger.GATE_LOCAL_STEPS_FIELD not in row for _, row in ledger.gate_launches_newest_first(self.state)))
        locks = tuple(ledger.gate_cost_ledger_locks(self.state, self.now - 60, self.now))
        self.assertEqual([sample.step for sample in locks],
                         ['prepare_gate_booking', 'prepare_gate_launch', 'check_booking_after_upload'])

    def test_worker_takes_one_ledger_lock_for_each_local_launch_group(self) -> None:
        self.request['placement_claim'] = self.request['attempt']
        cloud_gate.save(self.folder / 'request.json', self.request)
        lock_path = str(self.state / 'cost-ledger.lock')
        flock = fcntl.flock
        acquired = 0
        held = False
        at_upload: list[int] = []
        before_launch = (0, 0)
        at_launch: list[tuple[int, int, int]] = []

        def record_lock(handle: int | TextIOWrapper, operation: int) -> None:
            nonlocal acquired, held
            flock(handle, operation)
            if isinstance(handle, TextIOWrapper) and handle.name == lock_path:
                if operation == fcntl.LOCK_EX:
                    acquired += 1
                    held = True
                elif operation == fcntl.LOCK_UN:
                    held = False

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            nonlocal before_launch
            self.assertFalse(held)
            if 'put-object' in arguments:
                at_upload.append(acquired)
            if 'export-credentials' in arguments:
                before_launch = (launchable.call_count, save.call_count)
            if 'run-instances' in arguments:
                at_launch.append((acquired, launchable.call_count - before_launch[0], save.call_count - before_launch[1]))
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        with (mock.patch.object(fcntl, 'flock', side_effect=record_lock),
              mock.patch.object(self.book, 'require_gate_launchable', wraps=self.book.require_gate_launchable) as launchable,
              mock.patch.object(ledger, 'write_text_atomic', wraps=atomic_file.write_text_atomic) as save):
            self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')
        # The worker checks the booking before and after upload. Each check takes one lock.
        self.assertEqual(at_upload, [2, 2, 2, 2])
        self.assertEqual(at_launch, [(3, 2, 1)])

    def test_worker_records_elapsed_time_when_the_wall_clock_goes_back(self) -> None:
        started_at = self.now
        monotonic = 10.0

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            nonlocal monotonic
            if arguments[6] == 'run-instances':
                self.advance(-1)
                monotonic += .375
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        with mock.patch.object(cloud_gate, 'time', SimpleNamespace(monotonic=lambda: monotonic)):
            self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')

        _, launched = ledger.offline_gate_aws_cli_calls(self.state)
        call, = (call for call in launched.calls if call.operation == 'run-instances')
        self.assertEqual(self.now, started_at - 1)
        self.assertEqual(call.started_at, started_at)
        self.assertEqual(call.ended_at - call.started_at, .375)

    def test_cli_call_completed_during_append_goes_in_the_next_row(self) -> None:
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        write_launch_row = cloud_gate.write_launch_row

        def append_with_price_reply(directory: Path, row: dict[str, object], *,
                                    gate_job: StepJob | GateJobNotRecorded) -> bool:
            if row['result'] == 'launched':
                _ = worker.api.call('describe-spot-price-history')
            return write_launch_row(directory, row, gate_job=gate_job)

        with mock.patch.object(cloud_gate, 'write_launch_row', side_effect=append_with_price_reply):
            self.assertEqual(worker.execute(self.folder, self.request, self.deployment)['status'], 'complete')

        finished, _launched = ledger.offline_gate_aws_cli_calls(self.state)
        self.assertEqual([call.operation for call in finished.calls].count('describe-spot-price-history'), 1)

    def test_lost_launch_reply_reuses_exact_arguments_and_token(self) -> None:
        self.fake.refusals = ['EndpointConnectionError']
        self.assertEqual(self.execute()['status'], 'complete')
        self.assertEqual(len(self.fake.launches), 2)
        self.assertEqual(self.fake.launches[0], self.fake.launches[1])

    def test_uncertain_launch_keeps_reservation_before_local_fallback(self) -> None:
        staging = self.root / 'staged'
        self.book.stage_gate_start(staging, self.settings, int(self.now))
        _ = fixture_pack(staging)
        self.book = ledger.CostLedger(staging)
        self.fake.launch_timeouts = 1
        self.assertEqual(self.execute()['status'], 'fallback')
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)
        self.assertIn('arguments', cloud_gate.read(self.folder / 'launch.json'))
        self.assertEqual(self.execute()['status'], 'complete')
        self.assertEqual(len(self.fake.launches), 1)
        self.assertTrue(any('Name=client-token,Values=attempt-0' in args for args in self.fake.commands))
        self.assertEqual(len(self.book.read_snapshot().gate_reservations), 1)

    def test_uncertain_launch_subprocess_error_keeps_reservation(self) -> None:
        self.fake.launch_errors = [subprocess.CalledProcessError(1, 'aws run-instances')]
        self.assertEqual(self.execute()['status'], 'fallback')
        self.assertEqual(len(self.fake.launches), 1)
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)
        self.assertFalse(self.fake.terminated)
        refusal, = self.book.launches()
        self.assertEqual(refusal['cheapest_zone'], 'a')
        self.assertEqual(refusal['skipped_capacity_pauses'], [])

    def test_uncertain_launch_cli_error_keeps_reservation(self) -> None:
        reasons = [('Read timeout on endpoint URL: "https://fixture"', 1), ('run-instances: invalid reply', 1)]
        reasons.extend((f'An error occurred ({code}) when calling the RunInstances operation: fixture',
                        cloud_gate.settings().whole('launch_reply_tries'))
                       for code in ('InternalFailure', 'ServerInternal', 'Unavailable'))
        for index, (reason, tries) in enumerate(reasons):
            with self.subTest(reason=reason):
                folder = self.root / f'cli-error-{index}'
                folder.mkdir()
                request = {**self.request, 'attempt': folder.name}
                cloud_gate.save(folder / 'request.json', request)
                worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake), self.book,
                    self.settings, folder / 'reservation', clock=lambda: self.now, pause=self.advance)
                self.fake.refusals = [reason] * tries
                self.fake.launches.clear()
                self.assertEqual(worker.execute(folder, request, self.deployment), {'status': 'fallback', 'reason': reason})
                self.assertEqual(len(self.fake.launches), tries)
                self.assertIsInstance(self.book.read_snapshot().gate_reservations[-1].state, ledger.GateLaunchPending)
                self.assertFalse(self.fake.terminated)

    def test_uncertain_launch_reply_keeps_reservation(self) -> None:
        replies: tuple[dict[str, object], ...] = (
            {}, {'Instances': []}, {'Instances': [{}]},
            {'Instances': [{'InstanceId': 'i-first'}, {'InstanceId': 'i-second'}]})
        for index, reply in enumerate(replies):
            with self.subTest(reply=reply):
                folder = self.root / f'launch-reply-{index}'
                folder.mkdir()
                request = {**self.request, 'attempt': folder.name}
                cloud_gate.save(folder / 'request.json', request)
                worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake), self.book,
                    self.settings, folder / 'reservation', clock=lambda: self.now, pause=self.advance)
                self.fake.launch_reply = reply
                self.assertEqual(worker.execute(folder, request, self.deployment)['status'], 'fallback')
                self.assertIsInstance(self.book.read_snapshot().gate_reservations[-1].state, ledger.GateLaunchPending)
                self.assertFalse(self.fake.terminated)
                launched, = [row for row in self.book.launches() if row['attempt'] == folder.name
                             and row['result'] == 'launched']
                self.assertEqual(launched['instance_type'], self.fake.launches[-1]['InstanceType'])
        self.assertEqual(len(self.fake.launches), len(replies))

    def test_uncertain_launch_log_write_error_keeps_reservation(self) -> None:
        with mock.patch.object(cloud_gate.GateWorker, 'record_launch', side_effect=OSError('Cannot write the launch log')):
            self.assertEqual(self.execute()['status'], 'fallback')
        self.assertEqual(len(self.fake.launches), 1)
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)
        self.assertFalse(self.fake.terminated)

    def test_uncertain_launch_outage_reconciles_a_running_instance_at_expiry(self) -> None:
        tries = cloud_gate.settings().whole('launch_reply_tries')
        self.fake.refusals = ['EndpointConnectionError'] * tries
        self.assertEqual(self.execute()['status'], 'fallback')
        self.assertEqual(len(self.fake.launches), tries)
        self.assertTrue(all(row == self.fake.launches[0] for row in self.fake.launches))
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)
        self.advance(1200)
        worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        with mock.patch.object(cloud_gate, 'process_start', return_value=Gone()):
            worker.reconcile()
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].state, ledger.GateTerminated(int(self.now), 'i-fixture'))
        queries = [command for command in self.fake.commands if '--filters' in command]
        self.assertTrue(queries)

    def test_uncertain_launch_timeout_reconciles_no_instance_at_expiry(self) -> None:
        self.fake.launch_timeouts = 1
        self.assertEqual(self.execute()['status'], 'fallback')
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)
        self.fake.has_instance = False
        self.advance(1200)
        worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        with mock.patch.object(cloud_gate, 'process_start', return_value=Gone()):
            worker.reconcile()
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent(int(self.now)))
        queries = [command for command in self.fake.commands if '--filters' in command]
        self.assertTrue(queries)

    def test_expired_uncertain_launch_keeps_reservation_until_reconciliation(self) -> None:
        self.fake.launch_timeouts = 1
        self.assertEqual(self.execute()['status'], 'fallback')
        self.fake.has_instance = False
        self.advance(1200)
        outcome = self.execute()
        self.assertEqual(outcome, {'status': 'fallback', 'reason': 'The expired launch remains unconfirmed'})
        self.assertEqual(len(self.fake.launches), 1)
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)
        for error in (subprocess.TimeoutExpired('aws describe-instances', 1),
                      AwsUnavailable('EndpointConnectionError')):
            with self.subTest(error=type(error).__name__):
                self.fake.describe_errors = [error]
                self.assertEqual(self.execute()['status'], 'fallback')
                self.assertEqual(len(self.fake.launches), 1)
                self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)

    def test_unauthorized_launch_records_absence_at_once(self) -> None:
        # With no other type left, the refusal ends the launch.
        text_setting(self.root / 'cloud_gate.conf', 'machines', 'm7a.4xlarge cpu 16')
        self.fake.refusals = ['An error occurred (UnauthorizedOperation) when calling the RunInstances operation: fixture']
        self.assertEqual(self.execute()['status'], gate_dispatch.AWS_CLOSED)
        self.assertEqual(len(self.fake.launches), 1)
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent(int(self.now)))

    def test_unauthorized_launch_closes_the_prepared_token_in_a_compact_ledger(self) -> None:
        text_setting(self.root / 'cloud_gate.conf', 'machines', 'm7a.4xlarge cpu 16')
        self.fake.refusals = ['An error occurred (UnauthorizedOperation) when calling the RunInstances operation: fixture']
        staging = self.root / 'staged'
        self.book.stage_gate_start(staging, self.settings, int(self.now))
        _ = fixture_pack(staging)
        self.book = ledger.CostLedger(staging)

        self.assertEqual(self.execute()['status'], gate_dispatch.AWS_CLOSED)
        self.assertEqual(len(self.fake.launches), 1)
        booking, = self.book.read_snapshot().gate_reservations
        self.assertEqual(booking.state, ledger.GateAbsent(int(self.now)))
        self.assertEqual(booking.client_token, 'attempt-0')

    def test_invalid_result_identity_verdict_or_modules_is_rejected(self) -> None:
        for field, value in (('attempt', 'other'), ('tree', 'other'), ('commit', 'other'),
                             ('host', ''), ('verdict', 'fail')):
            with self.subTest(field=field):
                row = {**self.result(), field: value}
                with self.assertRaises(ValueError):
                    cloud_gate.validate_result(row, self.request)
        run = gate.GateRun((gate.GateJobResult('fixture', 'test_other.py', 0, 1, ''),), 1, 1)
        with self.assertRaises(ValueError):
            cloud_gate.validate_result({**self.result(), 'gate': gate_box.encode_run(run)}, self.request)

    def test_result_carries_a_type_check_only_when_the_request_names_type_dirs(self) -> None:
        test = gate.GateJobResult('fixture', 'test_ok.py', 0, 1, 'OK')
        check = gate.GateJobResult('types', 'basedpyright', 0, 1, '', kind=gate.GateJobKind.TYPE_CHECK)
        typed = {**self.request, 'type_dirs': ['scripts']}
        for jobs, request, accepted in (((test, check), typed, True), ((test,), typed, True),
                                        ((test, check), self.request, False), ((test, check, check), typed, False)):
            with self.subTest(jobs=len(jobs), type_dirs='type_dirs' in request):
                run = gate.GateRun(jobs, 1, 1)
                if accepted:
                    cloud_gate.validate_run_modules(run, request)
                else:
                    with self.assertRaisesRegex(ValueError, 'The result has a different module list'):
                        cloud_gate.validate_run_modules(run, request)

    def test_only_a_failed_fast_gate_can_omit_modules(self) -> None:
        failed = gate.GateJobResult('fixture', 'test_ok.py', 1, 1, 'Failed')
        passed = gate.GateJobResult('fixture', 'test_ok.py', 0, 1, 'OK')
        extra = gate.GateJobResult('fixture', 'test_extra.py', 0, 1, 'OK')
        check = gate.GateJobResult('imports', 'python', 0, 1, '', kind=gate.GateJobKind.IMPORT_CHECK)
        request = {**self.request, 'modules': ['scripts/fixture/test_ok.py', 'scripts/fixture/test_pending.py']}
        fast = {**request, 'fail_fast': True}
        imports = {**fast, 'imports': ['scripts/fixture/item.py']}
        for jobs, settings, accepted in (
            ((failed,), fast, True),
            ((failed,), request, False),
            ((passed,), fast, False),
            ((failed, extra), fast, False),
            ((failed, failed), fast, False),
            ((failed,), imports, True),
            ((failed, check), imports, True),
            ((failed, check, check), imports, False),
            ((failed, check), fast, False),
        ):
            with self.subTest(jobs=jobs, request=settings):
                run = gate.GateRun(jobs, 1, 1)
                if accepted:
                    cloud_gate.validate_run_modules(run, settings)
                else:
                    with self.assertRaises(ValueError):
                        cloud_gate.validate_run_modules(run, settings)

    def test_result_requires_the_requested_import_check(self) -> None:
        test = gate.GateJobResult('fixture', 'test_ok.py', 0, 1, 'OK')
        check = gate.GateJobResult('imports', 'python', 1, 1, 'Import failed', kind=gate.GateJobKind.IMPORT_CHECK)
        request = {**self.request, 'imports': ['scripts/fixture/item.py']}
        run = gate_box.decode_run(gate_box.encode_run(gate.GateRun((test, check), 1, 1)))
        cloud_gate.validate_run_modules(run, request)
        self.assertFalse(run.passed)
        for jobs in ((test,), (test, check, check)):
            with self.subTest(jobs=jobs):
                with self.assertRaisesRegex(ValueError, 'different Python import job list'):
                    cloud_gate.validate_run_modules(gate.GateRun(jobs, 1, 1), request)

    def test_missing_final_log_uses_the_machine_loss_retry(self) -> None:
        self.fake.has_log = False
        self.assertEqual(self.execute()['status'], 'machine-lost')
        self.assertTrue(self.fake.terminated)

    def test_dead_instance_without_result_uses_the_machine_loss_retry(self) -> None:
        self.fake.has_result = False
        self.fake.state = 'terminated'
        self.assertEqual(self.execute(), {'status': 'machine-lost', 'reason': 'The instance stopped without a final result'})
        self.assertTrue(self.fake.terminated)

    def test_confirmed_termination_keeps_machine_loss_when_settlement_is_pending(self) -> None:
        self.fake.has_result = False
        self.fake.state = 'terminated'
        with mock.patch.object(cloud_gate.GateWorker, 'settle_gate', return_value=False) as settle:
            outcome = self.execute()

        self.assertEqual(outcome, {'status': 'machine-lost', 'reason': 'The instance stopped without a final result'})
        self.assertTrue(self.fake.terminated)
        settle.assert_called_once()
        booking, = self.book.read_snapshot().gate_reservations
        self.assertIsInstance(booking.cleanup, ledger.GateCleanupPending)

    def test_a_silent_box_ends_as_unreachable_and_frees_its_place(self) -> None:
        _ = write_config_fixture(self.root / 'build_targets.conf', f'{target_config.UNREACHABLE_WAIT_KEY}=30\n')
        self.fake.has_result = False
        started = self.now
        with mock.patch.object(time, 'monotonic', side_effect=lambda: self.now):
            outcome = self.execute()
        self.assertEqual(outcome['status'], 'machine-lost')
        self.assertRegex(str(outcome['reason']),
                         r'^unreachable: the box sent no log for 3\d seconds \(unreachable_wait_seconds=30\)$')
        self.assertLess(self.now - started, 40)
        self.assertTrue(self.fake.terminated)

    def test_a_box_that_keeps_sending_its_log_is_not_unreachable(self) -> None:
        _ = write_config_fixture(self.root / 'build_targets.conf', f'{target_config.UNREACHABLE_WAIT_KEY}=30\n')
        self.fake.has_result = False
        started = self.now

        def pause(seconds: float) -> None:
            # The box pushes a heartbeat line each pause and its result after 90 seconds.
            self.now += seconds
            self.fake.log += 'heartbeat\n'
            self.fake.has_result = self.now - started >= 90

        worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=pause)
        with (mock.patch.object(time, 'monotonic', side_effect=lambda: self.now),
              redirect_stdout(StringIO())):
            outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['status'], 'complete')
        self.assertGreaterEqual(self.now - started, 90)

    def test_a_paired_trial_that_pauses_its_log_is_not_unreachable(self) -> None:
        # A paired trial stops its log pushes while it measures; only the EC2 state shows that it lives.
        _ = write_config_fixture(self.root / 'build_targets.conf', f'{target_config.UNREACHABLE_WAIT_KEY}=30\n')
        request = self.request
        request.update(task='paired', base={'commit': 'base', 'tree': 'base-tree'},
                       changed={'commit': 'commit', 'tree': 'tree'}, module='fixture/test_ok.py', rounds=1)
        sample = {'module': 'fixture/test_ok.py', 'variant': 'base', 'round': 1, 'cpu_s': 1.0,
                  'peak_mib': 1.0, 'wall_s': 1.0, 'status': 0, 'tests': 1, 'failures': 0, 'errors': 0,
                  'instance_type': 'g4dn.2xlarge', 'box': ''}
        self.fake.result = {**request, 'runs': [sample, {**sample, 'variant': 'changed'}], 'verdict': 'pass',
                            'gate_s': 2.0}
        cloud_gate.save(self.folder / 'request.json', request)
        self.fake.has_result = False
        started = self.now

        def pause(seconds: float) -> None:
            self.now += seconds
            self.fake.has_result = self.now - started >= 90

        worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=pause)
        with (mock.patch.object(time, 'monotonic', side_effect=lambda: self.now),
              redirect_stdout(StringIO())):
            outcome = worker.execute(self.folder, request, self.deployment)
        self.assertEqual(outcome['status'], 'complete')
        self.assertGreaterEqual(self.now - started, 90)

    def test_time_when_s3_cannot_be_read_is_not_silence(self) -> None:
        _ = write_config_fixture(self.root / 'build_targets.conf', f'{target_config.UNREACHABLE_WAIT_KEY}=30\n')
        self.fake.has_result = False
        started = self.now

        def pause(seconds: float) -> None:
            # S3 lists time out for 60 seconds; the box pushes again after S3 recovers and then sends its result.
            self.now += seconds
            elapsed = self.now - started
            if elapsed < 60:
                self.fake.read_timeouts = ['list-objects-v2']
            elif elapsed >= 70:
                self.fake.log += 'heartbeat\n'
                self.fake.has_result = elapsed >= 80

        worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=pause)
        with (mock.patch.object(time, 'monotonic', side_effect=lambda: self.now),
              redirect_stdout(StringIO())):
            outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['status'], 'complete')

    def test_a_bad_unreachable_wait_launches_no_box(self) -> None:
        _ = write_config_fixture(self.root / 'build_targets.conf', f'{target_config.UNREACHABLE_WAIT_KEY}=0\n')
        outcome = self.execute()
        self.assertEqual(outcome['status'], 'fallback')
        self.assertIn(target_config.UNREACHABLE_WAIT_KEY, str(outcome['reason']))
        self.assertEqual(self.fake.launches, [])

    def test_stopped_instance_reports_a_confirmed_spot_interruption(self) -> None:
        self.fake.has_result = False
        self.fake.state = 'shutting-down'
        code = 'Server.SpotInstanceTermination'
        message = 'Server.SpotInstanceTermination: Spot instance termination'
        self.fake.state_reason = {'Code': code, 'Message': message}
        self.assertEqual(self.execute(), {
            'status': 'interrupted', 'interruption_code': code,
            'reason': f'The instance stopped without a final result ({code}: {message})'})
        self.assert_spot_pause_recorded(code)
        descriptions = [command for command in self.fake.commands if 'describe-instances' in command]
        self.assertEqual(len(descriptions), 3)
        self.assertTrue(self.fake.terminated)

    def test_first_spot_stop_survives_a_not_found_reply(self) -> None:
        self.fake.has_result = False
        self.fake.state = 'shutting-down'
        code = 'Server.SpotInstanceTermination'
        self.fake.state_reason = {'Code': code}
        descriptions = 0

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            nonlocal descriptions
            if 'describe-instances' in arguments:
                descriptions += 1
                if descriptions > 1:
                    raise AwsUnavailable('InvalidInstanceID.NotFound')
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        self.assertEqual(worker.execute(self.folder, self.request, self.deployment), {
            'status': 'interrupted', 'interruption_code': code,
            'reason': f'The instance stopped without a final result ({code})'})
        self.assertEqual(descriptions, 3)
        self.assert_spot_pause_recorded(code)

    def test_resumed_worker_keeps_the_first_spot_pause_time(self) -> None:
        self.fake.has_result = False
        self.fake.state = 'shutting-down'
        code = 'Server.SpotInstanceTermination'
        self.fake.state_reason = {'Code': code}
        with (mock.patch.object(cloud_gate.GateWorker, 'terminate', side_effect=SystemExit),
              self.assertRaises(SystemExit)):
            _ = self.execute()
        self.assert_spot_pause_recorded(code)
        stopped_at = self.now
        self.advance(10)

        self.assertEqual(self.execute()['status'], 'interrupted')
        self.assert_spot_pause_recorded(code)
        self.assertEqual([row['time'] for row in self.book.launches()
                          if row['result'] == run_cost.SPOT_INTERRUPTED_RESULT], [stopped_at])

    def test_duplicate_spot_pause_keeps_timings_for_the_finished_row(self) -> None:
        self.fake.has_result = False
        self.fake.state = 'shutting-down'
        code = 'Server.SpotInstanceTermination'
        self.fake.state_reason = {'Code': code}
        with (mock.patch.object(cloud_gate.GateWorker, 'terminate', side_effect=SystemExit),
              self.assertRaises(SystemExit)):
            _ = self.execute()
        self.assert_spot_pause_recorded(code)
        self.advance(10)
        self.fake.has_result = True

        self.assertEqual(self.execute()['status'], 'complete')
        self.assertEqual([row['result'] for row in self.book.launches()],
                         ['launched', run_cost.SPOT_INTERRUPTED_RESULT, 'finished'])
        finished = next(ledger.offline_gate_aws_cli_calls(self.state))
        self.assertEqual([call.operation for call in finished.calls].count('describe-instances'), 2)
        self.assertIn('gate_owner', [step.name for step in finished.local_steps])

    def test_confirmed_spot_stop_records_the_pause_before_a_mismatched_result(self) -> None:
        self.fake.state = 'terminated'
        code = 'Server.SpotInstanceTermination'
        self.fake.state_reason = {'Code': code}
        self.fake.result['attempt'] = 'other-attempt'

        self.assertEqual(self.execute(), {'status': 'interrupted', 'interruption_code': code,
                                        'reason': 'The result differs from the current attempt'})
        self.assert_spot_pause_recorded(code)

    def test_cleanup_keeps_the_spot_reason_when_the_instance_disappears(self) -> None:
        self.fake.has_result = False
        self.fake.state = 'shutting-down'
        code = 'Server.SpotInstanceTermination'
        self.fake.state_reason = {'Code': code}

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'describe-instances' in arguments and self.fake.terminated:
                raise AwsUnavailable('InvalidInstanceID.NotFound')
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual((outcome['status'], outcome['interruption_code']), ('interrupted', code))
        booking, = self.book.read_snapshot().gate_reservations
        self.assertIsInstance(booking.state, ledger.GateTerminated)
        self.assertEqual(booking.termination_reason_code, code)

    def test_cleanup_records_the_first_confirmed_spot_stop(self) -> None:
        self.fake.has_result = False
        self.fake.log += gate_box.SPOT_NOTICE_PREFIX + '{"action": "terminate"}\n'
        code = 'Server.SpotInstanceTermination'

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'terminate-instances' in arguments:
                self.assertEqual([row['result'] for row in self.book.launches()], ['launched'])
                self.fake.state_reason = {'Code': code}
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(outcome['status'], 'interrupted')
        self.assert_spot_pause_recorded(code)

    def test_batch_cleanup_records_a_spot_stop_in_the_saved_zone(self) -> None:
        attempt = ledger.text(self.request, 'attempt')
        region = 'fixture-region'
        size = 'm7a.8xlarge'
        self.record_running_gate(attempt, size, region)
        self.book.gate_owner(attempt, ledger.GateWorkerOwner(101, 'fixture-start', str(self.folder)))
        cloud_gate.save(self.folder / 'launch.json', {'instance': 'i-' + attempt, 'region': region, 'zone': 'a',
            'arguments': {'InstanceType': size}})
        code = 'Server.SpotInstanceShutdown'
        self.fake.state_reason = {'Code': code}

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'other-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        self.assertTrue(cloud_gate.cleanup_folder(self.folder, worker))
        self.assert_spot_pause_recorded(code)

    def test_resumed_batch_cleanup_records_the_saved_spot_stop_for_an_absent_box(self) -> None:
        attempt = ledger.text(self.request, 'attempt')
        instance = 'i-' + attempt
        region = 'fixture-region'
        size = 'm7a.8xlarge'
        owner = ledger.GateWorkerOwner(101, 'fixture-start', str(self.folder))
        code = 'Server.SpotInstanceShutdown'
        self.record_running_gate(attempt, size, region)
        self.book.gate_owner(attempt, owner)
        cloud_gate.save(self.folder / 'launch.json', {'instance': instance, 'region': region, 'zone': 'a',
            'arguments': {'InstanceType': size}})
        with self.book.gate_cleanup_transaction() as transaction:
            _ = transaction.mark(attempt, owner, ledger.GateCleanupTargets(region, (instance,)),
                                 observation=ledger.GateRuntimeObservation(int(self.now), 'shutting-down', code))
        self.assertEqual(self.book.launches(), ())

        def transport(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertIn('terminate-instances', arguments)
            raise AwsUnavailable('InvalidInstanceID.NotFound')

        worker = cloud_gate.GateWorker(AwsCli('fixture', region, 1, execute=transport),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        self.assertTrue(cloud_gate.cleanup_folder(self.folder, worker))
        self.assertTrue(cloud_gate.cleanup_folder(self.folder, worker))
        self.assert_spot_pause_recorded(code)
        booking, = self.book.read_snapshot().gate_reservations
        self.assertIsInstance(booking.state, ledger.GateTerminated)

    def test_spot_pause_write_failure_preserves_a_valid_result(self) -> None:
        self.fake.state = 'terminated'
        self.fake.state_reason = {'Code': 'Server.SpotInstanceTermination'}
        write_launch_row = cloud_gate.write_launch_row

        def append_event(directory: Path, row: dict[str, object], *, gate_job: StepJob | GateJobNotRecorded) -> bool:
            if row.get('result') == run_cost.SPOT_INTERRUPTED_RESULT:
                raise OSError('fixture Spot pause write failed')
            return write_launch_row(directory, row, gate_job=gate_job)

        with (mock.patch.object(cloud_gate, 'write_launch_row', side_effect=append_event),
              redirect_stderr(StringIO()) as errors):
            outcome = self.execute()
        self.assertEqual(outcome['status'], 'complete')
        self.assertTrue(gate_box.decode_run(cloud_gate_run.outcome_result(self.folder, outcome)['gate']).passed)
        self.assertEqual([row['result'] for row in self.book.launches()], ['launched', 'finished'])
        self.assertIn('fixture Spot pause write failed', errors.getvalue())

    def test_a_spot_notice_in_the_box_log_can_start_a_retry_without_cooling_the_zone(self) -> None:
        self.fake.has_result = False
        self.fake.log += gate_box.SPOT_NOTICE_PREFIX + '{"action": "terminate", "time": "2026-11-30T19:00:00Z"}\n'
        code = 'Server.SpotInstanceTermination'
        self.assertEqual(self.execute(), {'status': 'interrupted', 'interruption_code': code,
            'reason': f'The box received the AWS Spot interruption notice ({code})'})
        self.assertEqual([row['result'] for row in self.book.launches()], ['launched'])
        self.assertTrue(self.fake.terminated)
        self.assertEqual(cloud_gate.spot_notice_code('Spot notice: {"action": "stop"}\n'), 'Server.SpotInstanceShutdown')
        self.assertEqual(cloud_gate.spot_notice_code('Spot notice: not json\nfixture/test_a.py exit=0 seconds=1.00\n'), '')

    def assert_spot_pause_recorded(self, code: str) -> None:
        launch = cloud_gate.read(self.folder / 'launch.json')
        event, = (row for row in self.book.launches() if row['result'] == run_cost.SPOT_INTERRUPTED_RESULT)
        self.assertEqual((event['attempt'], event['region'], event['availability_zone'], event['error_code']),
                         (self.request['attempt'], launch['region'], launch['zone'], code))
        history = run_cost.read_placement_run_history(self.state, self.now, cloud_gate.settings(),
                                                     conf.read(self.settings), 'fixture-region')
        self.assertEqual(history.interrupted_zones, {(launch['region'], launch['zone'])})

    def test_a_spot_warning_keeps_the_controller_termination_reason(self) -> None:
        self.fake.has_result = False
        self.fake.log += gate_box.SPOT_NOTICE_PREFIX + '{"action": "terminate"}\n'
        code = 'Client.UserInitiatedShutdown'

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'terminate-instances' in arguments:
                booking, = self.book.read_snapshot().gate_reservations
                self.assertEqual(booking.termination_reason_code, '')
                self.fake.state_reason = {'Code': code}
            return self.fake(arguments, **options)

        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=transport),
            self.book, self.settings, self.folder / 'sidecar', clock=lambda: self.now, pause=self.advance)
        outcome = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual((outcome['status'], outcome['interruption_code']), ('interrupted', 'Server.SpotInstanceTermination'))
        booking, = self.book.read_snapshot().gate_reservations
        self.assertIsInstance(booking.state, ledger.GateTerminated)
        self.assertEqual(booking.termination_reason_code, code)

    def test_spot_shutdown_uses_the_code_and_requires_confirmed_cleanup(self) -> None:
        self.fake.has_result = False
        self.fake.state = 'shutting-down'
        self.fake.state_reason = {'Code': 'Server.SpotInstanceShutdown'}
        self.fake.confirm_termination = False
        with redirect_stderr(StringIO()) as errors:
            outcome = self.execute()
        self.assertEqual(outcome['status'], 'interrupted')
        self.assertEqual(outcome['interruption_code'], 'Server.SpotInstanceShutdown')
        self.assertIn('Termination is unconfirmed; the expiry function still owns cleanup', errors.getvalue())
        self.assertNotIsInstance(self.book.read_snapshot().gate_reservations[-1].state, ledger.GateTerminated)

    def test_a_spot_message_without_a_spot_code_requests_a_machine_loss_retry(self) -> None:
        self.fake.has_result = False
        self.fake.state = 'terminated'
        self.fake.state_reason = {'Code': 'Client.UserInitiatedShutdown', 'Message': 'Server.SpotInstanceTermination'}
        self.assertEqual(self.execute()['status'], 'machine-lost')
        self.assertEqual([row['result'] for row in self.book.launches()], ['launched'])

    def test_a_final_failure_has_priority_over_the_spot_state_reason(self) -> None:
        self.fake.result = self.result(1)
        self.fake.state = 'terminated'
        self.fake.state_reason = {'Code': 'Server.SpotInstanceTermination'}
        outcome = self.execute()
        self.assertEqual(outcome['status'], 'complete')
        self.assertFalse(gate_box.decode_run(cloud_gate_run.outcome_result(self.folder, outcome)['gate']).passed)
        self.assert_spot_pause_recorded('Server.SpotInstanceTermination')

    def test_expired_instance_without_result_uses_the_machine_loss_retry(self) -> None:
        self.fake.has_result = False
        self.request['expires'] = int(self.now) + 1
        self.assertEqual(self.execute()['status'], 'machine-lost')
        self.assertTrue(self.fake.terminated)

    def test_unconfirmed_termination_keeps_charging(self) -> None:
        self.fake.confirm_termination = False
        self.assertEqual(self.execute()['status'], 'complete')
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateRunning)
        before = self.book.estimate(read_settings(self.settings), int(self.now)).monthly.usd
        self.advance(60)
        self.assertGreater(self.book.estimate(read_settings(self.settings), int(self.now)).monthly.usd, before)

    def worker_with_pending_gate(self) -> cloud_gate.GateWorker:
        reservation = ledger.GateReservation('orphan', int(self.now), int(self.now) + 1200, Decimal('.8'), Decimal(0))
        self.assertIsInstance(self.book.reserve_gate(self.settings, reservation), ledger.GateReserved)
        return cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)

    def test_expired_pending_gate_without_instance_stops_charging(self) -> None:
        path = self.root / 'cloud_gate.conf'
        _ = path.write_text(re.sub(r'(?m)^(regions|spot_candidate_regions)=.*$',
                                  r'\1=us-east-2 us-west-2', path.read_text()))
        worker = self.worker_with_pending_gate()
        self.fake.has_instance = False
        self.advance(8 * 3600)
        self.assertGreater(self.book.estimate(read_settings(self.settings), int(self.now)).monthly.usd, Decimal(0))
        with mock.patch.object(cloud_gate, 'process_start', return_value=Gone()):
            worker.reconcile()
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent(int(self.now)))
        self.assertEqual(self.book.estimate(read_settings(self.settings), int(self.now)).monthly.usd, Decimal(0))
        self.advance(3600)
        self.assertEqual(self.book.estimate(read_settings(self.settings), int(self.now)).monthly.usd, Decimal(0))
        self.assertEqual(len(self.fake.commands), 2)
        for query in self.fake.commands:
            self.assertEqual(query[query.index('--filters') + 1], 'Name=tag:GateAttempt,Values=orphan')

    def service_cleanup_worker(self) -> cloud_gate.GateWorker:
        worker = self.worker_with_pending_gate()
        worker.launch_cleanup = cloud_gate.SERVICE_CLEANUP
        self.fake.has_instance = False
        return worker

    def test_service_cleanup_starts_the_reconcile_service_and_does_not_wait(self) -> None:
        worker = self.service_cleanup_worker()
        self.advance(8 * 3600)
        with (mock.patch.object(cloud_gate, 'process_start', return_value=Gone()),
              mock.patch.object(cloud_gate, 'start_reconcile_service') as start):
            worker.start_reconcile()
        command = cast(list[str], start.call_args.args[0])
        self.assertIn('--no-block', command)
        self.assertEqual(command[command.index('--reconcile'):command.index('--reconcile') + 5],
                         ['--reconcile', '--directory', str(self.book.directory), '--settings', str(self.settings)])
        self.assertEqual(start.call_args.kwargs, {'existing_unit': 'cloud-gate-reconcile'})
        self.assertEqual(self.fake.commands, [])
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)

    def test_service_cleanup_cleans_in_process_when_the_service_does_not_start(self) -> None:
        worker = self.service_cleanup_worker()
        self.advance(8 * 3600)
        with (mock.patch.object(cloud_gate, 'process_start', return_value=Gone()),
              mock.patch.object(cloud_gate, 'start_reconcile_service', side_effect=OSError('No user session')),
              redirect_stderr(StringIO()) as stderr):
            worker.start_reconcile()
        self.assertEqual(stderr.getvalue(), 'The cloud gate reconcile did not start: No user session\n')
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent(int(self.now)))

    def test_service_cleanup_starts_nothing_without_a_due_cleanup(self) -> None:
        worker = self.service_cleanup_worker()
        with mock.patch.object(cloud_gate, 'start_reconcile_service', side_effect=AssertionError('started')):
            worker.start_reconcile()
        self.assertEqual(self.fake.commands, [])

    def test_expired_pending_gate_with_terminated_instance_stops_charging(self) -> None:
        worker = self.worker_with_pending_gate()
        self.fake.state = 'terminated'
        self.advance(1200)
        with mock.patch.object(cloud_gate, 'process_start', return_value=Gone()):
            worker.reconcile()
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].state,
                         ledger.GateTerminated(int(self.now), 'i-fixture'))
        charged = self.book.estimate(read_settings(self.settings), int(self.now)).monthly.usd
        self.advance(3600)
        self.assertEqual(self.book.estimate(read_settings(self.settings), int(self.now)).monthly.usd, charged)

    def test_expired_pending_gate_with_live_instance_is_observed_next_time(self) -> None:
        worker = self.worker_with_pending_gate()
        self.advance(1200)
        with mock.patch.object(cloud_gate, 'process_start', return_value=Gone()):
            worker.reconcile()
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].state, ledger.GateTerminated(int(self.now), 'i-fixture'))
        self.fake.state = 'terminated'
        with mock.patch.object(cloud_gate, 'process_start', return_value=Gone()):
            worker.reconcile()
        self.assertEqual(self.book.read_snapshot().gate_reservations[0].state,
                         ledger.GateTerminated(int(self.now), 'i-fixture'))
        self.assertIn('--instance-ids', self.fake.commands[-1])

    def test_pending_gate_before_expiry_is_unchanged(self) -> None:
        worker = self.worker_with_pending_gate()
        self.advance(1199)
        with mock.patch.object(cloud_gate, 'process_start', return_value=Gone()):
            worker.reconcile()
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)
        self.assertEqual(self.fake.commands, [])

    def test_combined_rust_cost_refuses_gate_before_launch(self) -> None:
        self.book.observe(ledger.InstanceObservation(int(self.now), 'running', 'fixture'))
        self.advance(20 * 3600)
        self.request['expires'] = int(self.now) + 1200
        self.assertEqual(self.execute(), {'status': 'fallback', 'reason': 'daily_limit'})
        self.assertEqual(self.fake.launches, [])

    def test_parallel_admissions_share_one_cost_reservation_lock(self) -> None:
        self.costs({'daily_limit_usd': '1'})
        def reserve(index: int) -> ledger.GateReserved | ledger.GateCapReached | ledger.GateAttemptEnded:
            return self.book.reserve_gate(self.settings, ledger.GateReservation(
                str(index), int(self.now), int(self.now) + 3600, Decimal('.6'), Decimal(0)))
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, range(2)))
        self.assertEqual(sum(isinstance(row, ledger.GateReserved) for row in results), 1)
        self.assertEqual(len(self.book.read_snapshot().gate_reservations), 1)

    def test_future_reservation_checks_the_next_day_and_month(self) -> None:
        self.costs({'daily_limit_usd': '1', 'monthly_limit_usd': '1'})
        boundary = instant('2026-01-31T23:59:59+00:00')
        result = self.book.reserve_gate(self.settings, ledger.GateReservation(
            'boundary', boundary, boundary + 3600, Decimal('1.1'), Decimal(0)))
        self.assertIsInstance(result, ledger.GateCapReached)
        self.assertEqual(self.book.read_snapshot().gate_reservations, [])

    def test_gate_reservation_also_restricts_rust_admission(self) -> None:
        self.costs({'daily_limit_usd': '1'})
        _ = self.book.reserve_gate(self.settings, ledger.GateReservation(
            'busy', int(self.now), int(self.now) + 3600, Decimal('.99'), Decimal(0)))
        self.book.observe(ledger.InstanceObservation(int(self.now), 'running', 'fixture'))
        decision = self.book.guard(self.settings, 'admission', int(self.now) + 60, notify=lambda _event: True)
        self.assertIsInstance(decision, ledger.SpendingRefused)

    def test_import_files_under_aws_keeps_remote_host_and_appends_once(self) -> None:
        buildlog = self.root / 'buildlog'
        destination = buildlog / 'fixture-guest.jsonl'
        destination.parent.mkdir()
        traceback = 'Traceback (most recent call last):\nAssertionError: retained cloud failure\n'
        for retried in (False, True):
            with self.subTest(retried=retried):
                passed = gate.GateJobResult('fixture', 'test_ok.py', 0, 1, 'OK')
                failed = gate.GateJobResult('fixture', 'test_ok.py', 1, 2, traceback)
                run = gate.GateRun((passed,), 3, 2, executions=(failed, passed) if retried else (passed,))
                result = self.result()
                result['gate'] = gate_box.encode_run(run)
                result['record'] = gate_box.completion_record(run, 'attempt', 'commit', 'tree', 'fixture-guest',
                                                             self.now, self.now + 3, 'gate')
                _ = destination.write_text('{"interrupted":')
                cloud_gate.save(self.folder / cloud_gate.RESULT_FILE, result)
                with (mock.patch.dict(os.environ, {'BUILDLOG_DIR': str(buildlog)}),
                      mock.patch.object(store, 'host_file', return_value=destination) as host_file):
                    _ = cloud_gate_run.import_record(self.folder, result)
                    _ = cloud_gate_run.import_record(self.folder, result)
                self.assertEqual(host_file.call_args.args[0], 'aws')
                # The result leaves the gate copy for the store, beside the gate run record.
                self.assertFalse((self.folder / cloud_gate.RESULT_FILE).exists())
                kept_result = ledger.text(cloud_gate.read(self.folder / 'imported.json'), 'result')
                self.assertTrue(kept_result.startswith('aws/results/'))
                if not retried:
                    # The store keeps the first result of a record id, as it keeps the first record.
                    self.assertEqual(json.loads(gzip.decompress((buildlog / kept_result).read_bytes())),
                                     {name: value for name, value in result.items() if name != 'record'})
                records = [ledger.mapping(cast(object, json.loads(line))) for line in destination.read_text().splitlines()]
                self.assertEqual([row['id'] for row in records], ['gate-attempt'])
                self.assertEqual(records[0], result['record'])
                self.assertEqual((records[0]['host'], records[0]['step']), ('fixture-guest', 'gate'))
                modules = ledger.rows(records[0], 'modules')
                if retried:
                    first, second = modules
                    self.assertNotEqual(first['log'], '')
                    kept = gzip.decompress((buildlog / ledger.text(first, 'log')).read_bytes()).decode('utf-8')
                    self.assertIn(traceback, kept)
                    self.assertEqual((first['attempt'], first['status']), (1, 1))
                    self.assertEqual((second['attempt'], second['status'], second['log']), (2, 0, ''))
                else:
                    self.assertEqual(modules[0]['log'], '')
        # A store that cannot keep the result leaves it in the gate copy.
        result = self.result()
        cloud_gate.save(self.folder / cloud_gate.RESULT_FILE, result)
        with (mock.patch.dict(os.environ, {'BUILDLOG_DIR': str(buildlog)}),
              mock.patch.object(store, 'host_file', return_value=destination),
              mock.patch('scripts.buildlog.record.keep_result', side_effect=OSError('fixture store is full')),
              mock.patch('scripts.test_times.gate_record.report_not_written') as reported):
            _ = cloud_gate_run.import_record(self.folder, result)
        self.assertTrue((self.folder / cloud_gate.RESULT_FILE).exists())
        self.assertNotIn('result', cloud_gate.read(self.folder / 'imported.json'))
        reported.assert_called_once()

    def test_first_import_skips_existing_rows(self) -> None:
        destination = store.host_file('aws', self.now)
        destination.parent.mkdir(parents=True)
        prefix = b'{"id":"older-record"}\n' * 10000 + b'invalid JSON\n'
        _ = destination.write_bytes(prefix)

        _ = cloud_gate_run.import_record(self.folder, self.result())

        saved = cloud_gate.read(self.folder / 'import-boundary.json')
        self.assertEqual(saved, {'id': 'gate-attempt', 'destination': str(destination), 'offset': len(prefix)})
        contents = destination.read_bytes()
        self.assertEqual(contents[:len(prefix)], prefix)
        self.assertEqual(len(contents[len(prefix):].splitlines()), 1)
        self.assertEqual(ledger.mapping(cast(object, json.loads(contents[len(prefix):])))['id'], 'gate-attempt')

    def test_import_retries_after_append_without_appending_again(self) -> None:
        destination = store.host_file('aws', self.now)
        result_path = self.folder / cloud_gate.RESULT_FILE
        imported = self.folder / 'imported.json'
        result = self.result()
        cloud_gate.save(result_path, result)
        save = cloud_gate.save

        def interrupt_imported_save(path: Path, row: dict[str, object]) -> None:
            if path == imported:
                raise OSError('fixture interrupted the import')
            save(path, row)

        with mock.patch('scripts.test_times.gate_record.keep_failure_logs') as keep_failure_logs:
            with mock.patch.object(cloud_gate, 'save', side_effect=interrupt_imported_save):
                with self.assertRaisesRegex(OSError, 'fixture interrupted'):
                    _ = cloud_gate_run.import_record(self.folder, result)
            self.assertFalse(imported.exists())
            store.append_line(destination, {'id': 'another-record'})
            contents = destination.read_bytes()
            _ = cloud_gate_run.import_record(self.folder, cloud_gate.read(result_path))

        keep_failure_logs.assert_called_once()
        self.assertEqual(destination.read_bytes(), contents)
        self.assertEqual(cloud_gate.read(imported)['id'], 'gate-attempt')
        self.assertFalse(result_path.exists())

    def test_reused_import_folder_ignores_the_previous_record_marker(self) -> None:
        destination = store.host_file('aws', self.now)
        _ = cloud_gate_run.import_record(self.folder, self.result())
        first_end = destination.stat().st_size
        result = self.result()
        result['attempt'] = 'next-attempt'
        ledger.mapping(result['record'])['id'] = 'gate-next-attempt'

        _ = cloud_gate_run.import_record(self.folder, result)

        self.assertEqual([row['id'] for row in store.locked_rows(destination)], ['gate-attempt', 'gate-next-attempt'])
        self.assertEqual(cloud_gate.read(self.folder / 'import-boundary.json'),
                         {'id': 'gate-next-attempt', 'destination': str(destination), 'offset': first_end})

    def test_import_saves_the_offset_after_tail_repair(self) -> None:
        destination = store.host_file('aws', self.now)
        store.append_line(destination, {'id': 'older-record'})
        whole_end = destination.stat().st_size
        with destination.open('ab') as handle:
            _ = handle.write(b'{"id":"unfinished')

        _ = cloud_gate_run.import_record(self.folder, self.result())
        _ = cloud_gate_run.import_record(self.folder, self.result())

        self.assertEqual(cloud_gate.read(self.folder / 'import-boundary.json')['offset'], whole_end)
        rows = [ledger.mapping(cast(object, json.loads(line))) for line in destination.read_bytes().splitlines()]
        self.assertEqual([row['id'] for row in rows], ['older-record', 'gate-attempt'])

    def gate_checkout(self) -> Path:
        repo = self.root / 'repo'
        repo.mkdir()
        _ = gate.checked_git(repo, 'init', '-q')
        _ = commit_repository(repo, 'Fixture checkout', allow_empty=True)
        return repo

    def test_remote_red_never_calls_the_local_runner(self) -> None:
        repo = self.gate_checkout()
        remote = gate.GateRun((gate.GateJobResult('fixture', 'test_ok.py', 1, 1, ''),), 1, 1)
        for mode, full in ((gate.SuiteMode.GATE, False), (gate.SuiteMode.TARGETED, True)):
            with (self.subTest(mode=mode, full=full),
                  mock.patch.object(cloud_gate_run, 'route', return_value=remote) as run,
                  mock.patch.object(gate, 'select_affected', side_effect=AssertionError('The full suite needs no selection')),
                  mock.patch.object(gate, 'run_suites') as local):
                self.assertEqual(gate.run_gate_suites(repo, mode=mode, full=full, target=aws_gate_assignment()), remote)
                local.assert_not_called()
                run.assert_called_once()
                self.assertIsInstance(cast(object, run.call_args.kwargs['selected']), gate.AllModules)

    def test_unassigned_gate_calls_the_local_runner(self) -> None:
        repo = self.gate_checkout()
        with (mock.patch.object(cloud_gate_run, 'run') as cloud,
              mock.patch.object(gate, 'run_suites') as local, redirect_stdout(StringIO())):
            _ = gate.run_gate_suites(repo, full=True, mode=gate.SuiteMode.TARGETED, target=gate.NO_GATE_ASSIGNMENT)
        cloud.assert_not_called()
        self.assertTrue(local.call_args.kwargs['full'])
        self.assertEqual(local.call_args.kwargs['mode'], gate.SuiteMode.TARGETED)

    def test_an_aws_refusal_does_not_run_the_local_runner(self) -> None:
        repo = self.gate_checkout()
        with (mock.patch.object(cloud_gate_run, 'route', return_value='AWS is down'),
              mock.patch.object(gate, 'run_suites') as local,
              self.assertRaisesRegex(GateRefused, 'AWS is down')):
            _ = gate.run_gate_suites(repo, full=True, mode=gate.SuiteMode.TARGETED, target=aws_gate_assignment())
        local.assert_not_called()

    def test_paired_result_uses_shared_worker_and_confirms_cleanup(self) -> None:
        request = self.request
        request.update(task='paired', base={'commit': 'base', 'tree': 'base-tree'},
                       changed={'commit': 'commit', 'tree': 'tree'}, module='fixture/test_ok.py', rounds=1)
        sample = {'module': 'fixture/test_ok.py', 'variant': 'base', 'round': 1, 'cpu_s': 1.0,
                  'peak_mib': 1.0, 'wall_s': 1.0, 'status': 0, 'tests': 1, 'failures': 0, 'errors': 0,
                  'instance_type': 'g4dn.2xlarge', 'box': ''}
        self.fake.result = {**request, 'runs': [sample, {**sample, 'variant': 'changed'}], 'verdict': 'pass',
                            'gate_s': 2.0, 'log_error': 'The log PUT timed out'}
        cloud_gate.save(self.folder / 'request.json', request)
        reply = self.execute()
        self.assertEqual(reply['status'], 'complete')
        self.assertTrue(self.fake.terminated)
        result = cloud_gate_run.outcome_result(self.folder, reply)
        self.assertTrue(all(row['box'] == 'i-fixture' for row in ledger.rows(result, 'runs')))
        self.assertNotIn('record', result)

    def test_paired_recovery_after_corrupt_gzip(self) -> None:
        self.check_rejected_trial_result(gzip.compress(b'{}')[:-4], 'Invalid compressed cloud gate result')

    def test_paired_recovery_after_oversized_gzip(self) -> None:
        self.check_rejected_trial_result(gzip.compress(b'{}' + b' ' * 4096), 'The cloud gate result exceeds the size limit')

    def check_rejected_trial_result(self, payload: bytes, reason: str) -> None:
        from contextlib import redirect_stdout
        cohort = self.root / 'trials' / 'cohort'
        cohort.mkdir(parents=True)
        self.folder = self.folder.rename(cohort / 'attempt')
        self.request.update(task='paired', base={'commit': 'base', 'tree': 'base-tree'},
                            changed={'commit': 'commit', 'tree': 'tree'}, module='fixture/test_ok.py', rounds=1)
        cloud_gate.save(self.folder / 'request.json', self.request)
        sample = {'module': 'fixture/test_ok.py', 'variant': 'base', 'round': 1, 'cpu_s': 1.0,
                  'peak_mib': 1.0, 'wall_s': 1.0, 'status': 0, 'tests': 1, 'failures': 0, 'errors': 0,
                  'instance_type': 'g4dn.2xlarge', 'box': 'i-fixture'}
        self.fake.log = json.dumps(sample) + '\n'
        _ = (self.folder / 'gate.log').write_text(self.fake.log)
        downloads: list[Path] = []
        download = cloud_gate.GateWorker.download

        def transfer(worker: cloud_gate.GateWorker, bucket: str, key: str, path: Path) -> bool:
            if key.endswith('/result.json'):
                downloads.append(path)
                _ = path.write_bytes(payload)
                return True
            return download(worker, bucket, key, path)

        with (mock.patch.object(cloud_gate.GateWorker, 'download', new=transfer),
              mock.patch.object(cloud_gate, 'read_guest_result', new=partial(cloud_gate.read_guest_result, limit=128))):
            outcome = self.execute()
        self.assertEqual(outcome, {'status': 'fallback', 'reason': reason})
        self.assertTrue(self.fake.terminated)
        self.assertFalse((self.folder / cloud_gate.RESULT_FILE).exists())
        pending, = downloads
        self.assertFalse(pending.exists())
        cloud_gate.save(self.folder / 'outcome.json', outcome)
        slot = cloud_gate_run.CloudReservation(self.folder / 'reservation.cgroup')
        with (mock.patch.object(cloud_gate_run, 'cloud_reservation', return_value=nullcontext(slot)),
              mock.patch.object(cloud_gate.GateWorker, 'charges'), mock.patch.object(cloud_gate.GateWorker, 'reconcile'),
              mock.patch.object(time, 'time', return_value=self.now), redirect_stdout(StringIO()) as output):
            self.assertEqual(aws_trial.coordinate_trial(cohort, self.state, self.settings), 1)
        recovered, module, summary = [ledger.mapping(cast(object, json.loads(line))) for line in output.getvalue().splitlines()]
        self.assertEqual(recovered, sample)
        self.assertIs(module['all_passed'], False)
        self.assertEqual(set(summary), {'total_cost_usd', 'cost_basis', 'cleanup_complete'})
        self.assertIs(summary['cleanup_complete'], True)

    def check_cancelled_poll(self, request: dict[str, object], failure: Exception) -> None:
        cloud_gate.save(self.folder / 'launch.json', {'instance': 'i-attempt', 'region': 'fixture-region',
                                                       'arguments': {'InstanceType': 'm7a.8xlarge'}})
        self.record_running_gate('attempt', 'm7a.8xlarge', 'fixture-region')
        outcome = self.folder / 'outcome.json'
        pause = mock.Mock(side_effect=KeyboardInterrupt('stop poll'))
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=pause)
        with (mock.patch.object(worker, 'observe_box', return_value=None),
              mock.patch.object(worker, 'terminate', side_effect=failure) as terminate,
              self.assertRaisesRegex(KeyboardInterrupt, 'stop poll')):
            _ = worker.execute(self.folder, request, self.deployment, outcome_path=outcome)
        pause.assert_called_once()
        terminate.assert_called_once()
        self.assertFalse(outcome.exists())

    def test_the_wait_for_the_box_keeps_no_spending_reads(self) -> None:
        """List 2697: the waiting run kept the reads of its launch check in memory."""
        cloud_gate.save(self.folder / 'launch.json', {'instance': 'i-attempt', 'region': 'fixture-region',
                                                       'arguments': {'InstanceType': 'm7a.8xlarge'}})
        self.record_running_gate('attempt', 'm7a.8xlarge', 'fixture-region')
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now,
            pause=mock.Mock(side_effect=KeyboardInterrupt('stop poll')))
        launch_reads = ledger._gate_spending_cache  # pyright: ignore[reportPrivateUsage]
        observed: list[tuple[bool, int]] = []

        def observe(*_: object) -> None:
            kept = ledger._gate_spending_cache is launch_reads  # pyright: ignore[reportPrivateUsage]
            observed.append((kept, release.call_count))

        with (mock.patch.object(cloud_gate, 'release_free_memory') as release,
              mock.patch.object(worker, 'observe_box', side_effect=observe),
              mock.patch.object(worker, 'terminate', side_effect=ledger.LedgerUnavailable('ledger failed')),
              self.assertRaisesRegex(KeyboardInterrupt, 'stop poll')):
            _ = worker.execute(self.folder, self.request, self.deployment)
        self.assertEqual(observed, [(False, 1)])

    def test_poll_interrupt_survives_ledger_failure(self) -> None:
        self.check_cancelled_poll(self.request, ledger.LedgerUnavailable('ledger failed'))

    def test_paired_poll_interrupt_survives_unconfirmed_termination(self) -> None:
        self.check_cancelled_poll({**self.request, 'task': 'paired'}, cloud_gate.GateTerminationUnconfirmed('unknown'))

    def test_paired_worker_resume_keeps_a_missing_job(self) -> None:
        request = {**self.request, 'task': 'paired', 'base': {'commit': 'base', 'tree': 'base-tree'},
                   'changed': {'commit': 'commit', 'tree': 'tree'}, 'module': 'fixture/test_ok.py', 'rounds': 1}
        cloud_gate.save(self.folder / 'request.json', request)
        cloud_gate.save(self.folder / 'deployment.json', self.deployment)
        cloud_gate.save(self.folder / 'launch.json', {'instance': 'i-attempt', 'region': 'fixture-region',
                                                       'arguments': {'InstanceType': 'm7a.8xlarge'}})
        self.record_running_gate('attempt', 'm7a.8xlarge', 'fixture-region')
        self.fake.result = {**request, 'runs': [], 'verdict': 'error', 'gate_s': 1.0}
        worker = cloud_gate.GateWorker(AwsCli('fixture-scaler', 'fixture-region', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation.cgroup', clock=lambda: self.now, pause=self.advance)
        connection = mock.Mock(recv=mock.Mock(return_value='launch'))
        group = CloudGroup('fixture', 1, self.now, Owner(1, 'fixture'))
        with (mock.patch.object(cloud_gate, 'GateWorker', return_value=worker),
              mock.patch.object(cloud_gate_run, 'cloud_reservation',
                                return_value=nullcontext(cloud_gate_run.CloudReservation(worker.sidecar)))):
            aws_trial.paired_module(self.folder, self.state, self.settings, connection, group=group)

        self.assertEqual(cloud_gate.read(self.folder / 'outcome.json')['status'], 'complete')
        self.assertEqual(cloud_gate.read(self.folder / 'request.json'), request)
        self.assertEqual(self.fake.launches, [])
        row, = self.book.launches()
        self.assertEqual((row['result'], row['gate_job']), ('finished', {'kind': 'GateJobNotRecorded'}))

    def test_paired_cancellation_after_recorded_launch_cleans_before_slot_release(self) -> None:
        import multiprocessing
        for confirmed in (True, False):
            with self.subTest(confirmed=confirmed):
                attempt = 'launch-cancel-' + str(confirmed)
                folder = self.root / attempt
                folder.mkdir()
                request = {**self.request, 'attempt': attempt, 'task': 'paired', 'source_key': '',
                           'expires': int(self.now) + 1200}
                cloud_gate.save(folder / 'request.json', request)
                cloud_gate.save(folder / 'deployment.json', self.deployment)
                self.fake = FakeGateAws()
                self.fake.confirm_termination = confirmed
                def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
                    if 'terminate-instances' in arguments:
                        blocked = signal.pthread_sigmask(signal.SIG_BLOCK, set())
                        self.assertTrue(set(aws_trial.TRIAL_SIGNALS) <= blocked)
                    return self.fake(arguments, **options)
                api = AwsCli('fixture', 'us-east-1', 1, execute=transport)
                worker = cloud_gate.GateWorker(api, self.book, self.settings, folder / 'reservation',
                                              clock=lambda: self.now, pause=self.advance)
                resolve = self.book.resolve_gate
                def cancel(attempt: str, state: ledger.GateRunning | ledger.GateAbsent | ledger.GateTerminated,
                           *, instance_type: str = '', unsent_client_token: str | None = None) -> None:
                    if isinstance(state, ledger.GateRunning):
                        self.assertEqual(cloud_gate.read(folder / 'launch.json')['instance'], 'i-fixture')
                        raise KeyboardInterrupt
                    resolve(attempt, state, instance_type=instance_type, unsent_client_token=unsent_client_token)
                trial_group = CloudGroup(folder.parent.name, 1, self.now, Owner(1, 'fixture'))
                @contextmanager
                def slot(_repo: Path, sidecar: Path, job: StepJob, *,
                         group: CloudGroup) -> Generator[cloud_gate_run.CloudReservation]:
                    self.assertEqual(job, aws_trial.PAIRED_TRIAL_JOB)
                    self.assertEqual(group, trial_group)
                    try:
                        yield cloud_gate_run.CloudReservation(sidecar)
                    finally:
                        self.assertTrue(self.fake.terminated)
                        _, cleanup = aws_trial.trial_cost(self.book, {attempt}, self.settings, int(self.now))
                        self.assertEqual(cleanup, confirmed)
                parent, child = multiprocessing.get_context('fork').Pipe()
                parent.send('launch')
                previous = {number: signal.getsignal(number) for number in aws_trial.TRIAL_SIGNALS}
                try:
                    with (mock.patch.object(aws_trial, 'AwsCli', return_value=api),
                          mock.patch.object(cloud_gate, 'GateWorker', return_value=worker),
                          mock.patch.object(cloud_gate_run, 'cloud_reservation', side_effect=slot),
                          mock.patch.object(self.book, 'resolve_gate', side_effect=cancel),
                          mock.patch.object(signal, 'signal', side_effect=AssertionError('handler'))):
                        aws_trial.paired_module(folder, self.state, self.settings, child, group=trial_group)
                finally:
                    parent.close()
                    child.close()
                    for number, handler in previous.items():
                        self.assertEqual(signal.getsignal(number), handler)
                self.assertEqual(cloud_gate.read(folder / 'outcome.json')['status'], 'fallback')

    def test_paired_cleanup_resolves_boxes_and_absent_launches_once(self) -> None:
        cohort = self.root / 'cleanup-cohort'
        for attempt, launched in (('first', True), ('second', True), ('absent', False)):
            folder = cohort / attempt
            folder.mkdir(parents=True)
            cloud_gate.save(folder / 'request.json', {**self.request, 'attempt': attempt})
            _ = self.book.reserve_gate(self.settings, ledger.GateReservation(
                attempt, int(self.now), int(self.now) + 1200, Decimal('.8'), Decimal('.02')))
            if launched:
                cloud_gate.save(folder / 'launch.json', {'instance': 'i-' + attempt, 'region': 'us-east-1', 'arguments': {}})
                self.book.resolve_gate(attempt, ledger.GateRunning('i-' + attempt))
        handlers = {number: signal.getsignal(number) for number in aws_trial.TRIAL_SIGNALS}
        api = AwsCli('fixture', 'us-east-1', 1, execute=self.fake)
        with (mock.patch.object(aws_trial, 'AwsCli', return_value=api),
              mock.patch.object(signal, 'signal', side_effect=AssertionError('handler'))):
            self.assertEqual(aws_trial.main(['--paired-cleanup', str(cohort)], self.settings, self.state), 0)
            calls = len(self.fake.commands)
            self.assertEqual(aws_trial.main(['--paired-cleanup', str(cohort)], self.settings, self.state), 0)
            self.assertEqual(len(self.fake.commands), calls)
            empty = self.root / 'empty-trial'
            empty.mkdir()
            with mock.patch.object(cloud_gate.GateWorker, 'charges'):
                self.assertEqual(aws_trial.coordinate_trial(empty, self.state, self.settings), 0)
        self.assertEqual({number: signal.getsignal(number) for number in handlers}, handlers)
        terminated = [command[command.index('--instance-ids') + 1] for command in self.fake.commands
                      if 'terminate-instances' in command]
        self.assertEqual(terminated, ['i-first'])
        self.assertTrue({'i-first', 'i-second'} <= self.fake.terminated_instances)
        states = {row.attempt: row.state for row in self.book.read_snapshot().gate_reservations}
        self.assertIsInstance(states['absent'], ledger.GateAbsent)
        self.assertIsInstance(states['first'], ledger.GateTerminated)
        self.assertIsInstance(states['second'], ledger.GateTerminated)

    def test_cleanup_terminates_five_recorded_boxes_before_four_slow_launch_lookups(self) -> None:
        for lookups_timeout in (True, False):
            with self.subTest(lookups_timeout=lookups_timeout):
                cohort = self.root / ('mixed-' + str(lookups_timeout))
                recorded = {'i-recorded-' + str(number) for number in range(5)}
                for number in range(9):
                    attempt = cohort.name + '-' + str(number)
                    folder = cohort / str(number)
                    folder.mkdir(parents=True)
                    cloud_gate.save(folder / 'request.json', {**self.request, 'attempt': attempt})
                    _ = self.book.reserve_gate(self.settings, ledger.GateReservation(
                        attempt, int(self.now), int(self.now) + 1200, Decimal('.8'), Decimal('.02')))
                    if number < 4:
                        launch: dict[str, object] = {'arguments': {'ClientToken': str(number)}}
                    else:
                        instance = 'i-recorded-' + str(number - 4)
                        launch = {'instance': instance, 'arguments': {}}
                        self.book.resolve_gate(attempt, ledger.GateRunning(instance))
                    cloud_gate.save(folder / 'launch.json', launch)
                self.fake = FakeGateAws()
                started = self.now
                found: set[str] = set()
                lookups: list[str] = []
                def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
                    if 'describe-instances' in arguments and '--filters' in arguments:
                        self.assertTrue(recorded | found <= self.fake.terminated_instances)
                        token = arguments[arguments.index('--filters') + 1]
                        lookups.append(token)
                        timeout = cast(float, options['timeout'])
                        self.assertLessEqual(timeout, cloud_gate.settings().number('termination_timeout_s') - (self.now - started))
                        if lookups_timeout:
                            self.advance(timeout)
                            raise subprocess.TimeoutExpired('fixture lookup', timeout)
                        self.advance(min(5, timeout))
                        instance = 'i-found-' + str(len(lookups))
                        found.add(instance)
                        reply = {'Reservations': [{'Instances': [{'InstanceId': instance}]}]}
                        return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')
                    return self.fake(arguments, **options)
                worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-1', 1, execute=transport),
                    self.book, self.settings, cohort / 'reservation', clock=lambda: self.now, pause=self.advance)
                self.assertEqual(aws_trial.cleanup_trial(cohort, worker), not lookups_timeout)
                self.assertEqual(len(lookups), 4)
                self.assertTrue(recorded | found <= self.fake.terminated_instances)
                self.assertLessEqual(self.now - started, cloud_gate.settings().number('termination_timeout_s'))
                if lookups_timeout:
                    self.assertEqual(self.now - started, cloud_gate.settings().number('termination_timeout_s'))
                else:
                    self.assertEqual(len(found), 4)

    def test_nine_box_cleanup_requests_all_terminations_before_one_deadline(self) -> None:
        cohort = self.root / 'nine-boxes'
        instances = {'i-' + str(number) for number in range(9)}
        for number in range(9):
            attempt = str(number)
            folder = cohort / attempt
            folder.mkdir(parents=True)
            cloud_gate.save(folder / 'request.json', {**self.request, 'attempt': attempt})
            cloud_gate.save(folder / 'launch.json', {'instance': 'i-' + attempt, 'arguments': {}})
            _ = self.book.reserve_gate(self.settings, ledger.GateReservation(
                attempt, int(self.now), int(self.now) + 1200, Decimal('.8'), Decimal('.02')))
            self.book.resolve_gate(attempt, ledger.GateRunning('i-' + attempt))
        started = self.now
        timeout = cloud_gate.settings().number('termination_timeout_s')
        self.fake.confirm_termination = False
        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'describe-instances' in arguments:
                self.assertTrue(instances <= self.fake.terminated_instances)
                remaining = timeout - (self.now - started)
                self.assertLessEqual(cast(float, options['timeout']), remaining)
                self.advance(min(7, cast(float, options['timeout'])))
            return self.fake(arguments, **options)
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-1', 1, execute=transport),
            self.book, self.settings, cohort / 'reservation', clock=lambda: self.now, pause=self.advance)
        self.assertFalse(aws_trial.cleanup_trial(cohort, worker))
        self.assertEqual(self.now - started, timeout)
        self.assertTrue(all(isinstance(row.state, ledger.GateRunning) for row in self.book.read_snapshot().gate_reservations))
        command = cloud_gate.controller_service_command('scripts.aws_target.aws_trial',
            ['--paired-worker', str(cohort)], 'fixture', paired=True,
            stop_timeout=cloud_gate.controller_stop_timeout(cloud_gate.settings()))
        stop = next(value for value in command if value.startswith('--property=TimeoutStopSec='))
        self.assertEqual(float(stop.rsplit('=', 1)[1]), timeout + 2 * cloud_gate.settings().number('api_timeout_s'))
        self.assertGreater(float(stop.rsplit('=', 1)[1]), timeout)

    def test_paired_cleanup_failure_keeps_the_reservation(self) -> None:
        cloud_gate.save(self.folder / 'request.json', self.request)
        cloud_gate.save(self.folder / 'launch.json', {'instance': 'i-fixture', 'arguments': {}})
        _ = self.book.reserve_gate(self.settings, ledger.GateReservation(
            'attempt', int(self.now), int(self.now) + 1200, Decimal('.8'), Decimal('.02')))
        self.book.resolve_gate('attempt', ledger.GateRunning('i-fixture'))
        self.fake.confirm_termination = False
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-1', 1, execute=self.fake),
            self.book, self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        with redirect_stderr(StringIO()) as errors:
            self.assertFalse(aws_trial.cleanup_trial(self.folder, worker))
        self.assertIn('termination not confirmed', errors.getvalue())
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateRunning)

    def test_trial_start_sweeps_only_expired_unresolved_trials(self) -> None:
        trials = self.root / 'trials'
        current = trials / 'current'
        current.mkdir(parents=True)
        for attempt, expiry in (('expired', int(self.now) + 1), ('live', int(self.now) + 1200)):
            folder = trials / attempt / attempt
            folder.mkdir(parents=True)
            cloud_gate.save(folder / 'request.json', {**self.request, 'attempt': attempt, 'expires': expiry})
            cloud_gate.save(folder / 'launch.json', {'instance': 'i-' + attempt, 'arguments': {}})
            _ = self.book.reserve_gate(self.settings, ledger.GateReservation(
                attempt, int(self.now), expiry, Decimal('.8'), Decimal('.02')))
            self.book.resolve_gate(attempt, ledger.GateRunning('i-' + attempt))
        self.advance(2)
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-1', 1, execute=self.fake),
            self.book, self.settings, current / 'reservation', clock=lambda: self.now)
        with (mock.patch.object(aws_trial, 'AwsCli', return_value=worker.api),
              mock.patch.object(time, 'time', return_value=self.now),
              mock.patch.object(cloud_gate.GateWorker, 'charges')):
            self.assertEqual(aws_trial.coordinate_trial(current, self.state, self.settings), 0)
        states = {row.attempt: row.state for row in self.book.read_snapshot().gate_reservations}
        self.assertIsInstance(states['expired'], ledger.GateTerminated)
        self.assertIsInstance(states['live'], ledger.GateRunning)
        self.assertTrue((trials / 'expired' / 'expired' / 'launch.json').exists())

    def test_paired_trial_makes_no_cost_read(self) -> None:
        """List 950: a trial uses the saved bills, so it adds no Cost Explorer fee."""
        numeric_settings(self.settings, {'cost_explorer_read_usd': '.01', 'cost_explorer_interval_seconds': '3600'})
        api = AwsCli('fixture', 'us-east-1', 1, execute=self.fake)
        cohort = self.root / 'query-cohort'
        cohort.mkdir()
        for advance in (3601, 0, 3601):
            with self.subTest(advance=advance):
                self.advance(advance)
                output = StringIO()
                with (mock.patch.object(aws_trial, 'AwsCli', return_value=api),
                      mock.patch.object(time, 'time', return_value=self.now), redirect_stdout(output)):
                    self.assertEqual(aws_trial.coordinate_trial(cohort, self.state, self.settings), 0)
                total = ledger.mapping(cast(object, json.loads(output.getvalue())))
                self.assertEqual(Decimal(str(total['total_cost_usd'])), Decimal(0))
                self.assertFalse((cohort / 'query-cost.json').exists())
                self.assertFalse(any('get-cost-and-usage' in command for command in self.fake.commands))

    def test_paired_cohort_daily_and_monthly_limits_rollback_before_launch(self) -> None:
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-1', 1, execute=self.fake), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now, pause=self.advance)
        for limit in ('daily_limit_usd', 'monthly_limit_usd'):
            with self.subTest(limit=limit):
                numeric_settings(self.settings, {'daily_limit_usd': '20', 'monthly_limit_usd': '400', limit: '.5'})
                requests = [{**self.request, 'attempt': limit + str(number)} for number in range(2)]
                with mock.patch.object(cloud_gate.GateWorker, 'charges'), self.assertRaises(GateRefused):
                    aws_trial.reserve_trial(worker, requests)
                self.assertEqual(self.fake.launches, [])
                self.assertTrue(all(isinstance(row.state, ledger.GateAbsent) for row in self.book.read_snapshot().gate_reservations))

    def test_paired_cohort_reserves_the_highest_regional_rate(self) -> None:
        reading = ledger.ChargeRead('2026-01-14', int(self.now), int(self.now) - 90000, int(self.now) - 3600,
            Decimal('.6'), Decimal(0), Decimal(0), (
                ledger.UsageTypeCost('USE2-SpotUsage:g6.2xlarge', Decimal('.1'), Decimal(1), 'Hrs'),
                ledger.UsageTypeCost('USW2-SpotUsage:g6.2xlarge', Decimal('.5'), Decimal(1), 'Hrs')))
        path = self.root / 'cloud_gate.conf'
        _ = path.write_text(re.sub(r'(?m)^test_machines=.*$', 'test_machines=g6.2xlarge gpu 8', path.read_text()))
        _ = path.write_text(re.sub(r'(?m)^(regions|spot_candidate_regions)=.*$',
                                  r'\1=us-east-2 us-west-2', path.read_text()))
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-2', 1, execute=self.fake), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now)
        with (mock.patch.object(worker, 'reconcile'), mock.patch.object(worker, 'charges'),
              mock.patch.object(self.book, 'read_bills', return_value=(reading,)), redirect_stderr(StringIO()) as output):
            aws_trial.reserve_trial(worker, [self.request])
        reserved = self.book.read_snapshot().gate_reservations[0]
        self.assertEqual(reserved.rate.usd_per_hour, Decimal('.5'))
        self.assertEqual(reserved.region, '')
        estimate = ledger.box_cost(reserved.rate, 1200, read_settings(self.settings).box_minimum_seconds) + Decimal('.02')
        self.assertIn(f'Paired trial estimate: ${estimate};', output.getvalue())

    def test_paired_cohort_reserves_highest_type_rate_and_prices_actual_minimum(self) -> None:
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'us-east-1', 1, execute=self.fake), self.book,
            self.settings, self.folder / 'reservation', clock=lambda: self.now)
        reading = ledger.ChargeRead('2026-01-14', int(self.now), int(self.now) - 90000, int(self.now) - 3600,
            Decimal('2.8'), Decimal(0), Decimal(0), (
                ledger.UsageTypeCost('USE2-SpotUsage:g6.2xlarge', Decimal('.8'), Decimal(1), 'Hrs'),
                ledger.UsageTypeCost('USE2-SpotUsage:g6.4xlarge', Decimal('2'), Decimal(1), 'Hrs')))
        text_setting(self.root / 'cloud_gate.conf', 'test_machines', 'g6.2xlarge gpu 8, g6.4xlarge gpu 16')
        with (mock.patch.object(cloud_gate.GateWorker, 'charges'),
              mock.patch.object(self.book, 'read_bills', return_value=(reading,))):
            aws_trial.reserve_trial(worker, [self.request])
            reserved = self.book.read_snapshot().gate_reservations[0]
            self.assertEqual(reserved.usd_per_hour, Decimal('1.00'))
            self.assertEqual(reserved.rate.usd_per_hour, Decimal(2))
            self.assertEqual(reserved.instance_type, 'g6.4xlarge')
            self.book.gate_region('attempt', 'us-east-2')
            ledger.write_spot_prices(self.state, (
                ledger.RegionalSpotPrice('us-east-2', 'us-east-2a', 'g6.2xlarge', Decimal('.8'), int(self.now)),))
            self.book.resolve_gate('attempt', ledger.GateTerminated(int(self.now) + 1, 'i-fixture'), instance_type='g6.2xlarge')
            cost, cleanup = aws_trial.trial_cost(self.book, {'attempt'}, self.settings, int(self.now) + 1)
        self.assertTrue(cleanup)
        self.assertEqual(cost, ledger.box_cost(ledger.BoxRate(Decimal('0.8'), 'actual'), 1,
            read_settings(self.settings).box_minimum_seconds) + Decimal('0.02'))

    def test_paired_coordinator_launches_modules_concurrently_and_keeps_json_order(self) -> None:
        import multiprocessing
        from contextlib import contextmanager, redirect_stdout
        barrier = multiprocessing.get_context('fork').Barrier(2)
        cohort = self.root / 'cohort'
        cohort.mkdir()
        cost_lock = self.state / 'paired-trial-slots' / 'controller.lock'
        cost_lock.parent.mkdir()
        for name in ('first', 'second'):
            folder = cohort / name
            folder.mkdir()
            request = {**self.request, 'attempt': name, 'task': 'paired', 'rounds': 1, 'module': name + '/test_ok.py',
                       'base': {'commit': 'base', 'tree': 'base-tree'}, 'changed': {'commit': 'commit', 'tree': 'tree'}}
            cloud_gate.save(folder / 'request.json', request)
            cloud_gate.save(folder / 'deployment.json', self.deployment)
        @contextmanager
        def slot(_repo: Path, sidecar: Path, job: StepJob, *,
                 group: CloudGroup) -> Generator[cloud_gate_run.CloudReservation]:
            self.assertEqual(job, aws_trial.PAIRED_TRIAL_JOB)
            self.assertEqual(group.key, cohort.name)
            with cost_lock.open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            yield cloud_gate_run.CloudReservation(sidecar)
        def execute(worker: cloud_gate.GateWorker, folder: Path, request: dict[str, object],
                    _deployment: dict[str, object]) -> dict[str, object]:
            attempt = ledger.text(request, 'attempt')
            cloud_gate.save(folder / 'launch.json', {'instance': 'i-' + attempt, 'arguments': {'InstanceType': 'm7a.8xlarge'}})
            worker.book.resolve_gate(attempt, ledger.GateRunning('i-' + attempt), instance_type='m7a.8xlarge')
            _ = barrier.wait(timeout=TEST_HANG_GUARD_SECS)
            samples = [dict(module=request['module'], variant=variant, round=1, cpu_s=1.0, peak_mib=2.0,
                wall_s=1.0, status=0, tests=1, failures=0, errors=0, instance_type='m7a.8xlarge', box='i-' + attempt)
                for variant in ('base', 'changed')]
            row = {**request, 'runs': samples, 'verdict': 'pass', 'gate_s': 2.0}
            cloud_gate.save(folder / 'remote-result.json', row)
            worker.book.resolve_gate(attempt, ledger.GateTerminated(int(self.now) + 60, 'i-' + attempt))
            return {'status': 'complete', 'result': row}
        output = StringIO()
        with (mock.patch.object(cloud_gate_run, 'cloud_reservation', side_effect=slot),
              mock.patch.object(cloud_gate.GateWorker, 'execute', new=execute),
              mock.patch.object(cloud_gate.GateWorker, 'charges'), mock.patch.object(cloud_gate.GateWorker, 'reconcile'),
              mock.patch.object(time, 'time', return_value=self.now), redirect_stdout(output)):
            self.assertEqual(aws_trial.coordinate_trial(cohort, self.state, self.settings), 0)
            first = output.getvalue()
            _ = output.seek(0)
            _ = output.truncate(0)
            self.assertEqual(aws_trial.coordinate_trial(cohort, self.state, self.settings), 0)
            self.assertEqual(output.getvalue().splitlines(), first.splitlines()[-3:])
        rows = [ledger.mapping(cast(object, json.loads(line))) for line in first.splitlines()]
        self.assertEqual(len(rows), 7)
        self.assertTrue(all('variant' in row for row in rows[:4]))
        self.assertTrue(all(row['all_passed'] for row in rows[4:6]))
        self.assertEqual(set(rows[-1]), {'total_cost_usd', 'cost_basis', 'cleanup_complete'})
        self.assertTrue(rows[-1]['cleanup_complete'])


    def test_paired_queue_wait_does_not_shorten_the_box_lifetime(self) -> None:
        cohort = self.root / 'waited'
        folder = cohort / 'waited'
        folder.mkdir(parents=True)
        # The request was written before a long wait for a cloud slot, so its first expiry is almost spent.
        request = {**self.request, 'attempt': 'waited', 'task': 'paired', 'rounds': 1, 'module': 'waited/test_ok.py',
                   'expires': int(self.now) + 60, 'base': {'commit': 'base', 'tree': 'base-tree'},
                   'changed': {'commit': 'commit', 'tree': 'tree'}}
        cloud_gate.save(folder / 'request.json', request)
        cloud_gate.save(folder / 'deployment.json', self.deployment)
        @contextmanager
        def slot(_repo: Path, sidecar: Path, job: StepJob, *,
                 group: CloudGroup) -> Generator[cloud_gate_run.CloudReservation]:
            self.assertEqual(job, aws_trial.PAIRED_TRIAL_JOB)
            self.assertEqual(group.key, cohort.name)
            yield cloud_gate_run.CloudReservation(sidecar)
        def execute(worker: cloud_gate.GateWorker, folder: Path, request: dict[str, object],
                    _deployment: dict[str, object]) -> dict[str, object]:
            cloud_gate.save(folder / 'launched-request.json', request)
            worker.book.resolve_gate('waited', ledger.GateAbsent(int(self.now)))
            return {'status': 'fallback', 'reason': 'fixture'}
        with (mock.patch.object(cloud_gate_run, 'cloud_reservation', side_effect=slot),
              mock.patch.object(cloud_gate.GateWorker, 'execute', new=execute),
              mock.patch.object(cloud_gate.GateWorker, 'charges'), mock.patch.object(cloud_gate.GateWorker, 'reconcile'),
              mock.patch.object(time, 'time', return_value=self.now), redirect_stdout(StringIO())):
            _ = aws_trial.coordinate_trial(cohort, self.state, self.settings)
        expires = int(self.now) + cloud_gate.settings().whole('lifetime_minutes') * 60
        self.assertEqual(cloud_gate.read(folder / 'launched-request.json')['expires'], expires)
        self.assertEqual(cloud_gate.read(folder / 'request.json')['expires'], expires)
        self.assertEqual([row.expires for row in self.book.read_snapshot().gate_reservations], [expires])

    def test_paired_uncertain_cost_keeps_full_reservation_and_absent_cost_is_zero(self) -> None:
        reservation = ledger.GateReservation('uncertain', int(self.now), int(self.now) + 1200,
            Decimal('0.8'), Decimal('0.02'))
        _ = self.book.reserve_gate(self.settings, reservation)
        cost, complete = aws_trial.trial_cost(self.book, {'uncertain'}, self.settings, int(self.now) + 1)
        self.assertFalse(complete)
        self.assertEqual(cost, Decimal('0.8') / 3 + Decimal('0.02'))
        self.book.resolve_gate('uncertain', ledger.GateAbsent(int(self.now) + 2))
        self.assertEqual(aws_trial.trial_cost(self.book, {'uncertain'}, self.settings, int(self.now) + 2), (Decimal(0), True))

    def test_paired_coordinator_interrupt_and_kill_cleanup(self) -> None:
        script = r'''import faulthandler, os, signal, socket, sys, threading, time
from contextlib import contextmanager
from pathlib import Path
from unittest import mock
from scripts.aws_target import aws_trial, cloud_gate, cloud_gate_run, gate_availability, ledger
from scripts.aws_target.aws_target import AwsCli
from scripts.aws_target.cloud_gate_test_support import FakeGateAws, FixtureArtifacts
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
folder, directory, settings = map(Path, sys.argv[1:4])
at, number, before_launch = float(sys.argv[4]), int(sys.argv[5]), bool(int(sys.argv[6]))
coordinator = os.getpid()
first_attempt = min(path.parent.name for path in folder.glob('*/request.json'))
first_ready, second_ready = socket.socketpair()
reserve_trial = aws_trial.reserve_trial
paired_module = aws_trial.paired_module
trace_at = float(sys.argv[7])

def reserve(*args, **kwargs):
    # Only the workers keep the sockets after both forks.
    first_ready.close()
    second_ready.close()
    if before_launch:
        os.kill(coordinator, number)
    return reserve_trial(*args, **kwargs)

def trace_worker(folder, *args, **kwargs):
    global ready, sends_signal
    sends_signal = folder.name == first_attempt
    ready, peer = (first_ready, second_ready) if sends_signal else (second_ready, first_ready)
    peer.close()
    ready.settimeout(TEST_HANG_GUARD_SECS)
    with ready, (folder / 'worker-stacks.log').open('w') as stacks:
        faulthandler.dump_traceback_later(max(0.001, trace_at - time.monotonic()), file=stacks)
        try:
            paired_module(folder, *args, **kwargs)
        finally:
            faulthandler.cancel_dump_traceback_later()

@contextmanager
def slot(repo, sidecar, job, *, group):
    assert job == aws_trial.PAIRED_TRIAL_JOB
    assert group.key == folder.name
    try:
        yield cloud_gate_run.CloudReservation(sidecar)
    finally:
        (repo / 'released').touch()
def create_api(*args, **kwargs):
    fake = FakeGateAws()
    fake.has_result = False
    def execute(arguments, **options):
        assert not before_launch or 'run-instances' not in arguments
        reply = fake(arguments, **options)
        if 'list-objects-v2' in arguments:
            # A worker exit closes its socket and releases the peer.
            ready.sendall(b'1')
            if ready.recv(1) != b'1':
                raise AssertionError('The other worker exited before it read the result')
            if sends_signal:
                os.kill(coordinator, number)
            if number != signal.SIGINT:
                os._exit(0)
            if not threading.Event().wait(TEST_HANG_GUARD_SECS):
                raise AssertionError('The coordinator did not stop the worker')
        return reply
    return AwsCli('fixture', 'us-east-1', 1, execute=execute)
with (mock.patch.object(cloud_gate.s3_presign, 'Reader', FixtureArtifacts),
      mock.patch.object(aws_trial, 'AwsCli', side_effect=create_api),
      mock.patch.object(aws_trial.launch_watch, 'start'),
      mock.patch.object(aws_trial, 'reserve_trial', side_effect=reserve),
      mock.patch.object(aws_trial, 'paired_module', side_effect=trace_worker),
      mock.patch.object(cloud_gate_run, 'cloud_reservation', side_effect=slot),
      mock.patch.object(cloud_gate.GateWorker, 'charges'), mock.patch.object(cloud_gate.GateWorker, 'reconcile'),
      mock.patch.object(aws_trial.time, 'time', return_value=at)):
    raise SystemExit(aws_trial.coordinate_trial(folder, directory, settings))
'''
        for number, before_launch in ((signal.SIGKILL, True), (signal.SIGINT, False),
                                      (signal.SIGTERM, False), (signal.SIGKILL, False)):
            with self.subTest(number=number, before_launch=before_launch):
                cohort = self.root / f'cancel-cohort-{number}-{before_launch}'
                cohort.mkdir()
                attempts = (cohort.name + '-first', cohort.name + '-second')
                for name in attempts:
                    folder = cohort / name
                    folder.mkdir()
                    request = {**self.request, 'attempt': name, 'task': 'paired', 'rounds': 1, 'module': name + '/test_ok.py',
                               'base': {'commit': 'base', 'tree': 'base-tree'}, 'changed': {'commit': 'commit', 'tree': 'tree'}}
                    cloud_gate.save(folder / 'request.json', request)
                    cloud_gate.save(folder / 'deployment.json', self.deployment)
                result = self.watchdog.run_trial([sys.executable, '-c', script, str(cohort), str(self.state),
                    str(self.settings), str(self.now), str(number), str(int(before_launch))],
                    tuple(cohort / name / 'worker-stacks.log' for name in attempts))
                stdout, stderr = result.stdout, result.stderr
                self.assertEqual(result.returncode, 1 if number == signal.SIGINT else 128 + number, stderr)
                if before_launch:
                    for name in attempts:
                        self.assertTrue((cohort / name / 'released').is_file(), stderr)
                        self.assertFalse((cohort / name / 'launch.json').exists())
                    continue
                api = AwsCli('fixture', 'us-east-1', 1, execute=FakeGateAws())
                with mock.patch.object(aws_trial, 'AwsCli', return_value=api):
                    self.assertEqual(aws_trial.main(['--paired-cleanup', str(cohort)], self.settings, self.state), 0)
                reservations = [row for row in self.book.read_snapshot().gate_reservations
                                if row.attempt in attempts]
                self.assertEqual(len(reservations), 2)
                self.assertTrue(all(isinstance(row.state, ledger.GateTerminated) for row in reservations),
                    repr(reservations) + stderr + repr([cloud_gate.read(path) for path in cohort.glob('*/outcome.json')]))
                rows = [ledger.mapping(cast(object, json.loads(line))) for line in stdout.splitlines()]
                if number == signal.SIGINT:
                    self.assertEqual(len(rows), 3)
                    self.assertTrue(rows[-1]['cleanup_complete'])
                    self.assertTrue(all(row['all_passed'] is False for row in rows[:-1]))
                for path in cohort.glob('*/*.json'):
                    if path.name not in ('request.json', 'deployment.json'):
                        path.unlink()


class CloudGateWatchdogTests(CostFixture):
    def test_fixture_watchdog_reports_and_stops_a_blocked_trial(self) -> None:
        worker = r'''import faulthandler, sys, threading

def wait_for_watchdog():
    with open(sys.argv[1], 'w') as stacks:
        faulthandler.dump_traceback(file=stacks)
    threading.Event().wait()

wait_for_watchdog()
'''
        watchdog = CloudGateFixtureWatchdog('blocked trial', limit_seconds=2.0)
        stacks = self.root / 'worker-stacks.log'
        stacks.touch()
        with (TemporaryFile() as report,
              mock.patch.object(sys.modules[__name__], 'send_process_group', wraps=send_process_group) as stop,
              watchdog.trial([sys.executable, '-c', worker, str(stacks)], reap_timeout=WATCHDOG_RESULT_TIMEOUT_SECS,
                             worker_stacks=(stacks,)) as (process, _),
              selectors.DefaultSelector() as stdout_ready):
            assert process.stdout is not None
            _ = stdout_ready.register(process.stdout, selectors.EVENT_READ)
            try:
                wait_until(lambda: 'in wait_for_watchdog' in stacks.read_text(), self.root,
                           WATCHDOG_RESULT_TIMEOUT_SECS, watch_writes=True)
            except TimeoutError:
                self.fail('The blocked worker did not write its stack')
            with mock.patch.object(os, '_exit') as exit_process, watchdog.watch(report_fd=report.fileno()):
                self.assertTrue(stdout_ready.select(WATCHDOG_RESULT_TIMEOUT_SECS), 'The worker kept its pipe open')
                self.assertEqual(os.read(process.stdout.fileno(), 1), b'')
            exit_process.assert_called_once_with(1)
            self.assertEqual(process.returncode, -signal.SIGKILL)
            _ = report.seek(0)
            output = report.read().decode(errors='replace')
            self.assertIn('cloud gate fixture watchdog expired', output)
            self.assertIn('in wait_for_watchdog', output)
        stop.assert_called_once_with(process.pid, signal.SIGKILL)


class GateDispatchJournalTests(unittest.TestCase):
    def fixture_dispatch(self, folder: Path, attempt: str) -> cloud_gate_run.AssignedCloudGate:
        claim = placement.ProviderClaimReference('scaler', 'claude-aws', WHOLE_MAC, attempt, 'episode', attempt)
        binding = gate_dispatch.GateDispatchBinding(claim, folder / f'aws-gate-{attempt}.json', folder / 'aws',
                                                    folder / 'build_targets.conf', folder / 'aws_target.conf')
        return cloud_gate_run.AssignedCloudGate(binding, placement.ClaimHolderIdentity('host', 1, '1'))

    def test_a_settled_dispatch_removes_only_its_own_request_file(self) -> None:
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            own, newer = self.fixture_dispatch(folder, 'own'), self.fixture_dispatch(folder, 'newer')
            for dispatch, name in ((own, 'own'), (newer, 'taken')):
                path = folder / f'aws-gate-request-{name}.json'
                dispatch.binding.publish(path)
                path.with_suffix('.lock').touch()
                own.request = path
                cloud_gate_run.release_aws_gate_request(own)
            self.assertEqual(sorted(path.name for path in folder.iterdir()),
                             ['aws-gate-request-taken.json', 'aws-gate-request-taken.lock'])

    def test_unheld_files_go_and_held_or_locked_files_stay(self) -> None:
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            for attempt in ('held', 'ended', 'locked'):
                dispatch = self.fixture_dispatch(folder, attempt)
                dispatch.journal.begin(dispatch.binding, dispatch.holder)
                dispatch.binding.publish(folder / f'aws-gate-request-{attempt}.json')
            # A request lock with no request file is left when its writer ended before the write.
            (folder / 'aws-gate-request-lone.lock').touch()
            with gate_dispatch.GateDispatchJournal(folder / 'aws-gate-locked.json').lock():
                self.assertEqual(gate_dispatch.remove_unheld_files(folder, {'held'}), 4)
            self.assertEqual(sorted(path.name for path in folder.iterdir()), [
                'aws-gate-held.json', 'aws-gate-held.lock', 'aws-gate-locked.json', 'aws-gate-locked.lock',
                'aws-gate-request-held.json', 'aws-gate-request-held.lock'])

    def test_a_removed_journal_reads_as_a_closed_dispatch(self) -> None:
        with TemporaryDirectory() as directory:
            dispatch = self.fixture_dispatch(Path(directory), 'closed')
            dispatch.journal.begin(dispatch.binding, dispatch.holder)
            with dispatch.journal.lock():
                self.assertFalse(dispatch.journal.remove())
            self.assertTrue(dispatch.journal.path.exists())
            self.assertTrue(dispatch.journal.remove())
            self.assertEqual(list(Path(directory).iterdir()), [])
            self.assertTrue(dispatch.journal.previous_dispatch_closed(dispatch.binding))

    def test_worker_logs_the_run_word_refusal_before_a_controller_stop_error(self) -> None:
        with TemporaryDirectory() as directory, redirect_stderr(StringIO()) as errors:
            folder = Path(directory)
            request: dict[str, object] = {'mode': 'targeted-test'}
            cloud_gate.save(folder / 'request.json', request)
            worker = mock.Mock(side_effect=AssertionError('The worker must make no AWS call'))
            stop_error = 'The fixture controller did not stop'

            def service(_command: Sequence[str]) -> int:
                self.assertEqual(cloud_gate.execute_gate_worker(folder, worker), 0)
                raise process_stop.GateControllerStopFailed(stop_error)

            with self.assertRaisesRegex(GateRefused, cloud_gate.NO_SCALER_RESULT):
                _ = cloud_gate_run.run_service(folder, folder, request, ('fixture-service',), service, ledger.CostLedger(folder))
            reason = "The tested commit sends the run word 'targeted-test', which main does not read. Merge main first."
            self.assertEqual(errors.getvalue().splitlines(), [reason, stop_error])
            self.assertEqual(cloud_gate.read(folder / 'outcome.json'),
                             {'status': gate_dispatch.RUN_WORD_REFUSED, 'reason': reason})
            worker.assert_not_called()

    def test_assigned_route_preserves_a_verdict_with_open_settlement(self) -> None:
        assignment = aws_gate_assignment().assignment
        claim = placement.assigned_claim_reference(assignment)
        root = Path('/fixture')
        binding = gate_dispatch.GateDispatchBinding(claim, root / 'journal.json', root / 'aws',
                                             root / 'build_targets.conf', root / 'aws_target.conf')
        dispatch = cloud_gate_run.AssignedCloudGate(binding, placement.ClaimHolderIdentity('fixture', 1, '1'))
        pending = placement.DispatchPathPending('The worker\n\tstill holds the lock')
        declined = cloud_gate.CloudDeclined('No worker verdict')
        run_gate = cloud_gate_run.run
        report_gate = cloud_gate_run.report_assigned_gate

        def import_verdict(repo: Path, verdict: gate.GateRun, error: OSError | KeyboardInterrupt
                           ) -> cloud_gate.CloudDeclined | cloud_gate_run.CloudCompleted:
            request: dict[str, object] = {
                'head': 'commit', 'commit': 'commit', 'tree': 'tree', 'attempt': 'worker',
                'mode': 'gate', 'modules': ['scripts/fixture/test_ok.py'], 'placement_claim': claim.claim_id,
            }
            row = {**request, 'host': 'fixture-box', 'verdict': 'fail',
                   'gate': gate_box.encode_run(verdict),
                   'record': gate_box.completion_record(
                       verdict, 'worker', 'commit', 'tree', 'fixture-box', 1, 2, 'gate')}
            with (TemporaryDirectory() as directory,
                  mock.patch.object(gate, 'checked_git', return_value='commit'),
                  mock.patch.object(cloud_gate_run, 'import_record', side_effect=error)):
                folder = Path(directory)

                def service(command: Sequence[str]) -> int:
                    self.assertEqual(command, ('fixture-service',))
                    cloud_gate.save(folder / 'outcome.json', {'status': 'complete', 'result': row})
                    return 0

                return cloud_gate_run.run_service(repo, folder, request, ('fixture-service',), service,
                                              ledger.CostLedger(folder), dispatch=dispatch)

        with (mock.patch.object(cloud_gate_run, 'begin_assigned_gate', return_value=dispatch),
              mock.patch.object(gate_dispatch.GateDispatchJournal, 'settle', return_value=pending) as settle,
              mock.patch.object(admission_client, 'consume_permission',
                                return_value=wire.FirstAuthorization(assignment, claim)) as consume,
              mock.patch.object(admission_client, 'report_execution') as report,
              mock.patch.object(cloud_gate, 'append_launch') as append_launch,
              mock.patch.object(cloud_gate, 'alert_gate_fault') as alert,
              mock.patch.object(cloud_gate_run, 'run') as run):
            for status, import_fails, settlement in (
                (0, False, pending),
                (1, False, pending),
                (1, True, pending),
                (1, True, 'launch ended'),
            ):
                with (self.subTest(status=status, import_fails=import_fails, settlement=settlement),
                      redirect_stderr(StringIO()) as errors):
                    report.reset_mock()
                    append_launch.reset_mock()
                    settle.return_value = settlement
                    verdict = gate.GateRun((gate.GateJobResult('fixture', 'test_ok.py', status, 1, ''),), 1, 2)
                    dispatch.outcome = cloud_gate_run.CloudRunIncomplete()
                    run.return_value = cloud_gate_run.CloudCompleted(verdict)

                    def fail_import(repo: Path, **_options: object) -> cloud_gate.CloudDeclined | cloud_gate_run.CloudCompleted:
                        return import_verdict(repo, verdict, OSError('Cannot import the record'))

                    with ExitStack() as patches:
                        if import_fails:
                            _ = patches.enter_context(mock.patch.object(cloud_gate_run, 'run_cloud', side_effect=fail_import))
                            run.side_effect = run_gate
                        result = cloud_gate_run.route(root, mode=gate.SuiteMode.GATE, full=True,
                                                  module_time_limit_s=10, assignment=assignment)
                    if import_fails:
                        self.assertFalse(result.passed)
                        append_launch.assert_not_called()
                    else:
                        self.assertIs(result, verdict)
                    warnings = ['Warning: AWS gate result handling failed. Cannot import the record'] if import_fails else []
                    if isinstance(settlement, placement.DispatchPathPending):
                        warnings.append('AWS gate settlement remains open. The worker still holds the lock')
                    path = pending if isinstance(settlement, placement.DispatchPathPending) else placement.DispatchPathSettled()
                    self.assertEqual(errors.getvalue().splitlines(), warnings)
                    report.assert_called_once()
                    sent = cast(wire.ExecutionReport, report.call_args.args[0])
                    self.assertEqual((sent.claim, sent.outcome, sent.path),
                                     (claim, placement.AttemptCompleted(status), path))

            dispatch.outcome = cloud_gate_run.CloudRunIncomplete()
            report.reset_mock()
            settle.return_value = pending
            run.side_effect = None
            run.return_value = declined
            with redirect_stderr(StringIO()) as errors, self.assertRaises(gate.AwsGateLaunchPending) as raised:
                _ = cloud_gate_run.route(root, mode=gate.SuiteMode.GATE, full=True,
                                     module_time_limit_s=10, assignment=assignment)
            self.assertEqual(str(raised.exception), f'{pending.reason}. {declined.reason}')
            self.assertEqual(errors.getvalue(), '')
            alert.assert_called_once_with(f'aws-gate-unknown-{claim.claim_id}', mock.ANY)
            report.assert_called_once()
            sent = cast(wire.ExecutionReport, report.call_args.args[0])
            self.assertEqual((sent.claim, sent.outcome, sent.path),
                             (claim, placement.AttemptDeclined(declined.reason), pending))
            self.assertEqual(settle.call_args_list, [mock.call(claim, dispatch.holder)] * 5)

            def interrupt_run(repo: Path, **options: object) -> None:
                self.assertEqual(repo, root)
                self.assertIs(options['dispatch'], dispatch)
                signal.raise_signal(signal.SIGINT)

            finished: list[wire.ExecutionReport] = []

            def interrupt_report(request: wire.ExecutionReport) -> wire.DispatchStatus:
                signal.raise_signal(signal.SIGINT)
                finished.append(request)
                return wire.DispatchStatus(request.assignment, placement.CurrentAssignment(), placement.PermissionConsumed(0))

            reason = 'The AWS gate ended without a verdict'
            refused = placement.PrelaunchRefused(f'AWS gate took no run. {reason}')
            for stage, settlement, outcome, path in (
                ('run', pending, placement.AttemptDeclined(reason), pending),
                ('run', 'no launch', refused, placement.DispatchPathSettled()),
                ('run', 'launch ended', placement.AttemptCancelled(reason), placement.DispatchPathSettled()),
                ('permission reply', 'no launch', refused, placement.DispatchPathSettled()),
                ('result import', pending, placement.AttemptCompleted(1), pending),
                ('before report', pending, placement.AttemptDeclined(declined.reason), pending),
            ):
                with self.subTest(stage=stage, settlement=settlement):
                    dispatch.outcome = cloud_gate_run.CloudRunIncomplete()
                    settle.reset_mock()
                    report.reset_mock()
                    run.reset_mock()
                    finished.clear()
                    settle.return_value = settlement
                    run.side_effect = interrupt_run
                    report.side_effect = interrupt_report
                    if stage == 'permission reply':
                        def interrupt_permission(request: wire.ConsumePermission) -> None:
                            self.assertEqual((request.assignment, request.claim, request.holder),
                                             (assignment, claim, dispatch.holder))
                            signal.raise_signal(signal.SIGINT)
                        consume.side_effect = interrupt_permission
                    if stage == 'result import':
                        def interrupt_import(repo: Path, **options: object) -> cloud_gate.CloudDeclined | cloud_gate_run.CloudCompleted:
                            self.assertIs(options['dispatch'], dispatch)
                            verdict = gate.GateRun((gate.GateJobResult('fixture', 'test_ok.py', 1, 1, ''),), 1, 2)
                            return import_verdict(repo, verdict, KeyboardInterrupt())
                        run.side_effect = interrupt_import
                    if stage == 'before report':
                        run.side_effect = None

                    def before_report(assigned: placement.PlacementAssignment, current: cloud_gate_run.AssignedCloudGate
                                      ) -> gate_dispatch.GateDispatchSettlement | placement.DispatchPathPending:
                        if stage == 'before report':
                            signal.raise_signal(signal.SIGINT)
                        return report_gate(assigned, current)

                    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
                    try:
                        with (mock.patch.object(cloud_gate_run, 'report_assigned_gate', side_effect=before_report),
                              self.assertRaises(KeyboardInterrupt)):
                            _ = cloud_gate_run.route(root, mode=gate.SuiteMode.GATE, full=True,
                                                 module_time_limit_s=10, assignment=assignment)
                    finally:
                        _ = signal.signal(signal.SIGINT, previous)
                        consume.side_effect = None
                    if stage == 'permission reply':
                        run.assert_not_called()
                    settle.assert_called_once_with(claim, dispatch.holder)
                    report.assert_called_once()
                    sent = cast(wire.ExecutionReport, report.call_args.args[0])
                    self.assertEqual(finished, [sent])
                    self.assertEqual((sent.assignment, sent.claim, sent.outcome, sent.path),
                                     (assignment, claim, outcome, path))

            with self.subTest(signal='SIGTERM'), TemporaryDirectory() as directory:
                scratch = Path(directory)
                sent_path = scratch / 'sent'
                dispatch.outcome = cloud_gate_run.CloudRunIncomplete()
                settle.return_value = 'no launch'

                def stop_run(repo: Path, **options: object) -> None:
                    self.assertEqual(repo, scratch)
                    self.assertIs(options['dispatch'], dispatch)
                    signal.raise_signal(signal.SIGTERM)

                def stop_during_report(request: wire.ExecutionReport) -> wire.DispatchStatus:
                    signal.raise_signal(signal.SIGTERM)
                    _ = sent_path.write_text(wire.encode_request(request))
                    return wire.DispatchStatus(request.assignment, placement.CurrentAssignment(), placement.PermissionConsumed(0))

                def route_with_default_sigterm() -> int:
                    _ = signal.signal(signal.SIGTERM, signal.SIG_DFL)
                    _ = cloud_gate_run.route(scratch, mode=gate.SuiteMode.GATE, full=True,
                                         module_time_limit_s=10, assignment=assignment)
                    return 0

                run.side_effect = stop_run
                report.side_effect = stop_during_report
                result = forked_main(route_with_default_sigterm, ['gate.py'], os.environ, scratch,
                                     timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, -signal.SIGTERM, result.stderr)
                sent = wire.parse_request(sent_path.read_bytes())
                assert isinstance(sent, wire.ExecutionReport), sent
                self.assertEqual((sent.assignment, sent.claim, sent.outcome, sent.path),
                                 (assignment, claim, refused, placement.DispatchPathSettled()))

    def test_assigned_route_reports_no_launch_or_an_unknown_result(self) -> None:
        for launch, known_fault, status in (
            # The worker raises after it claims the request; the route raises the same error.
            ('raised', False, GATE_PRELAUNCH_REFUSED_STATUS),
            ('none', False, GATE_PRELAUNCH_REFUSED_STATUS),
            ('pending', False, GATE_UNSETTLED_LAUNCH_STATUS),
            ('ended', False, GATE_UNSETTLED_LAUNCH_STATUS),
            ('pending', True, GATE_MACHINE_FAILURE_STATUS),
            ('ended', True, GATE_MACHINE_FAILURE_STATUS),
        ):
            with self.subTest(launch=launch, known_fault=known_fault), TemporaryDirectory() as directory:
                root = Path(directory)
                sidecar = root / 'progress'
                assignment = placement.PlacementAssignment('episode', 'attempt',
                    placement.PlacementDestination('scaler', 'aws', 'aws', WHOLE_MAC),
                    execution_identity.SourceKeyKnown('tree'), placement.SubmittingOwner('host', 1, '1'),
                    NoOwningSession(), 1)
                claim = placement.assigned_claim_reference(assignment)
                binding = gate_dispatch.GateDispatchBinding(claim, root / 'journal.json', root / 'aws', root / 'build_targets.conf', root / 'aws_target.conf')
                binding.publish(gate_dispatch.gate_dispatch_binding_path(sidecar))
                reports: list[wire.ExecutionReport] = []

                def no_result(_repo: Path, *, dispatch: cloud_gate_run.AssignedCloudGate, **_options: object
                              ) -> cloud_gate.CloudDeclined:
                    if launch not in ('none', 'raised'):
                        folder = root / 'worker'
                        dispatch.journal.register(claim, dispatch.holder, folder)
                        row: dict[str, object] = (
                            {'instance': 'i-ended'} if launch == 'ended' else {'arguments': {'ClientToken': 'fixture'}})
                        cloud_gate.save(folder / 'launch.json', row)
                        if launch == 'ended':
                            with ledger.CostLedger(binding.directory).transaction() as state:
                                state.gate_reservations.append(ledger.GateReservation(
                                    folder.name, 1, 3, Decimal(0), Decimal(0), ledger.GateTerminated(2, 'i-ended')))
                    request = root / 'aws-gate-request-fixture.json'
                    dispatch.binding.publish(request)
                    request.with_suffix('.lock').touch()
                    dispatch.request = request
                    if launch == 'raised':
                        raise OSError('The worker raised')
                    decline = cloud_gate_run.CloudMachineFailure if known_fault else cloud_gate.CloudDeclined
                    return decline('No result from the worker')

                def report(request: wire.ExecutionReport) -> wire.DispatchStatus:
                    reports.append(request)
                    return wire.DispatchStatus(assignment, placement.CurrentAssignment(), placement.PermissionConsumed(0))

                with (mock.patch.dict(os.environ, {'BUILDLOG_PLACEMENT_SIDECAR': str(sidecar)}),
                      mock.patch.object(admission_client, 'consume_permission',
                                        return_value=wire.FirstAuthorization(assignment, claim)) as consume,
                      mock.patch.object(cloud_gate_run, 'run', side_effect=no_result) as run,
                      mock.patch.object(admission_client, 'report_execution', side_effect=report),
                      mock.patch.object(cloud_gate, 'alert_gate_fault') as alert,
                      self.assertRaises(OSError if launch == 'raised' else GatePlacementIncomplete) as failed):
                    _ = cloud_gate_run.route(root, mode=gate.SuiteMode.GATE, full=True,
                        module_time_limit_s=10, assignment=assignment, selected=gate.ALL_MODULES,
                        gate_job=GateJobNotRecorded())
                raised: BaseException = failed.exception
                if isinstance(raised, GatePlacementIncomplete):
                    self.assertEqual(raised.status, status)
                if status == GATE_UNSETTLED_LAUNCH_STATUS:
                    alert.assert_called_once_with(f'aws-gate-unknown-{claim.claim_id}', mock.ANY)
                else:
                    alert.assert_not_called()
                consume.assert_called_once()
                run.assert_called_once()
                sent, = reports
                self.assertEqual(sent.claim, claim)
                self.assertIsInstance(sent.path, placement.DispatchPathPending if launch == 'pending'
                                      else placement.DispatchPathSettled)
                # A settled route that raises still releases its request file; an open settlement keeps it.
                self.assertEqual(sorted(path.name for path in root.glob('aws-gate-request-*')),
                                 ['aws-gate-request-fixture.json', 'aws-gate-request-fixture.lock']
                                 if launch == 'pending' else [])


    def dispatch_fixture(self, root: Path) -> cloud_gate_run.AssignedCloudGate:
        claim = placement.ProviderClaimReference('scaler', 'claude-aws', WHOLE_MAC, 'claim', 'episode', 'attempt')
        binding = gate_dispatch.GateDispatchBinding(claim, root / 'queue' / 'claim.json', root / 'aws', root / 'build_targets.conf', root / 'aws_target.conf')
        dispatch = cloud_gate_run.AssignedCloudGate(binding, placement.ClaimHolderIdentity('host', 1, '1'))
        dispatch.journal.begin(binding, dispatch.holder)
        return dispatch

    def test_reboot_recovers_controller_from_the_attempt_folder(self) -> None:
        run_slice = 'builds-detached-fixture.slice'
        cgroup = Path('/builds.slice/builds-detached.slice') / run_slice / 'fixture.scope'
        invocation = 'b' * 32
        for started, live in ((True, False), (False, False), (True, True)):
            with self.subTest(started=started, live=live), TemporaryDirectory() as directory:
                root = Path(directory)
                dispatch = self.dispatch_fixture(root)
                folder = root / ('a' * 32)
                unit = cloud_gate_run.gate_unit(folder)
                dispatch.journal.register(dispatch.binding.claim, dispatch.holder, folder)
                runtime = root / 'old-runtime'
                with (mock.patch.dict(os.environ, {'XDG_RUNTIME_DIR': str(runtime),
                           process_stop.DETACHED_SLICE_ENV: run_slice}),
                      mock.patch('scripts.lib.process_stop._cgroup_path', return_value=cgroup)):
                    controller = process_stop.GateController.register(unit, 10, folder)
                self.assertEqual(controller.record.parent, folder)
                self.assertFalse(controller.record.is_symlink())
                index = runtime / 'claude-gate-controllers' / run_slice / controller.record.name
                self.assertEqual(index.resolve(strict=True), controller.record)
                index.unlink()
                if started:
                    _ = controller.record.with_suffix('.started').write_text(invocation + '\n')

                settle = partial(dispatch.journal.settle, dispatch.binding.claim, dispatch.holder)
                self.assertIsInstance(settle(), placement.DispatchPathPending)
                if live:
                    reply = (f'LoadState=loaded\nActiveState=active\nInvocationID={invocation}\n'
                             f'Description={controller.description}\n')
                else:
                    reply = 'LoadState=not-found\nActiveState=inactive\nControlGroup=\nJob=0\n'
                with (mock.patch.dict(os.environ, {'XDG_RUNTIME_DIR': str(root / 'new-runtime')}),
                      mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess[str](
                          [], int(not live), reply, '')) as systemctl):
                    recovered = process_stop.GateController.read(controller.record)
                    if live:
                        with self.assertRaisesRegex(process_stop.GateControllerStopFailed, 'the unit did not end'):
                            recovered.stop()
                        stop = ['systemctl', '--user', 'stop', unit]
                        self.assertEqual(systemctl.call_args_list[1].args[0], stop)
                        self.assertIsInstance(settle(), placement.DispatchPathPending)
                        self.assertFalse(controller.record.with_suffix('.ended').exists())
                        self.assertEqual(systemctl.call_count, 3)
                    else:
                        if started:
                            with self.assertRaises(process_stop.GateControllerCleanupUnconfirmed):
                                recovered.stop()
                        else:
                            recovered.stop()
                        end = recovered.record.with_suffix('.ended')
                        self.assertFalse(end.is_symlink())
                        self.assertEqual(end.read_text(), (invocation if started else '') + '\n')
                        self.assertEqual(settle(), 'no launch')
                        systemctl.assert_called_once()
                    self.assertEqual(systemctl.call_args_list[0].args[0][-1], unit)

    def test_reconcile_recovers_a_dead_callers_controller_without_a_booking(self) -> None:
        invocation = 'b' * 32
        for owner_ended, live in ((True, False), (True, True), (False, True)):
            with self.subTest(owner_ended=owner_ended, live=live), TemporaryDirectory() as directory:
                root = Path(directory)
                dispatch = self.dispatch_fixture(root)
                folder = root / ('a' * 32)
                unit = cloud_gate_run.gate_unit(folder)
                dispatch.journal.register(dispatch.binding.claim, dispatch.holder, folder)
                with mock.patch.dict(os.environ, {process_stop.DETACHED_SLICE_ENV: ''}):
                    controller = process_stop.GateController.register(unit, 10, folder)
                _ = controller.record.with_suffix('.started').write_text(invocation + '\n')
                reading = (f'LoadState=loaded\nActiveState=active\nInvocationID={invocation}\n' if live else
                           'LoadState=not-found\nActiveState=inactive\nControlGroup=\nJob=0\n')
                operations: list[str] = []

                def systemctl(arguments: Sequence[str], *, env: dict[str, str],
                              **_options: object) -> subprocess.CompletedProcess[str]:
                    self.assertEqual(env['XDG_RUNTIME_DIR'], f'/run/user/{os.getuid()}')
                    self.assertEqual(arguments[:2], ['systemctl', '--user'])
                    self.assertEqual(arguments[-1], unit)
                    operations.append(arguments[2])
                    return subprocess.CompletedProcess(list(arguments), 0, reading, '')

                holder = dispatch.holder
                with (mock.patch.dict(os.environ),
                      mock.patch.object(store, 'host_name', return_value=holder.host),
                      mock.patch.object(cloud_gate_run, 'process_start',
                                        return_value=Gone() if owner_ended else Started(holder.start_time)),
                      mock.patch.object(subprocess, 'run', side_effect=systemctl),
                      mock.patch.object(cloud_gate, 'start_reconcile_service') as start,
                      redirect_stderr(StringIO())):
                    _ = os.environ.pop('XDG_RUNTIME_DIR', None)
                    _ = os.environ.pop('DBUS_SESSION_BUS_ADDRESS', None)
                    cloud_gate_run.reconcile_dispatch(dispatch.binding)
                    result = dispatch.journal.settle(dispatch.binding.claim, holder)
                self.assertFalse(ledger.CostLedger(dispatch.binding.directory).path.exists())
                start.assert_not_called()
                if live:
                    self.assertIsInstance(result, placement.DispatchPathPending)
                    self.assertFalse(controller.record.with_suffix('.ended').exists())
                else:
                    self.assertEqual(result, 'no launch')
                    self.assertEqual(controller.record.with_suffix('.ended').read_text().strip(), invocation)
                self.assertEqual(operations, (['show', 'stop', 'show'] if live else ['show']) if owner_ended else [])

    def test_unreadable_controller_keeps_the_plain_pending_reason(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            dispatch = self.dispatch_fixture(root)
            folder = root / 'attempt'
            dispatch.journal.register(dispatch.binding.claim, dispatch.holder, folder)
            folder.mkdir()
            record = folder / 'fixture.controller'
            _ = record.write_text('{}')
            with redirect_stderr(StringIO()) as errors:
                result = dispatch.journal.settle(dispatch.binding.claim, dispatch.holder)
            self.assertEqual(result, placement.DispatchPathPending('launch settlement is pending'))
            self.assertIn(f'{record}: invalid gate controller record', errors.getvalue())
            self.assertEqual(dispatch.journal.read().state, 'prelaunch')

    def test_recovery_releases_a_booking_saved_before_worker_identity(self) -> None:
        for lock_held in (False, True):
            with self.subTest(lock_held=lock_held), TemporaryDirectory() as directory:
                root = Path(directory)
                dispatch = self.dispatch_fixture(root)
                book = ledger.CostLedger(dispatch.binding.directory)
                folder = root / 'worker'
                dispatch.journal.register(dispatch.binding.claim, dispatch.holder, folder)
                with book.transaction() as state:
                    state.gate_reservations.append(ledger.GateReservation(folder.name, 1, 600, Decimal(1), Decimal(1)))
                _ = write_config_fixture(root / 'build_admission.conf',
                                         'program_stop_seconds=0.05\nprogram_sample_seconds=0.01\n')

                # Settlement runs in the queue loop, so it reads only its own booking, never the whole ledger.
                whole_read = mock.patch.object(ledger.CostLedger, 'read_snapshot',
                                               side_effect=AssertionError('settle read the whole ledger'))
                with mock.patch.dict(os.environ, {'CONF_DIR': str(root)}):
                    claim = dispatch.binding.claim
                    with whole_read:
                        self.assertIsInstance(dispatch.journal.settle(claim, dispatch.holder),
                                              placement.DispatchPathPending)
                    self.assertIsInstance(book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)
                    cloud_gate.save(folder / 'request.json', {'attempt': folder.name})
                    if lock_held:
                        flock = fcntl.flock

                        def require_nonblocking(descriptor: int | TextIO, operation: int) -> None:
                            self.assertTrue(operation == fcntl.LOCK_UN or operation & fcntl.LOCK_NB,
                                            'Settlement must use nonblocking lock calls')
                            flock(descriptor, operation)

                        with (book.directory / 'cost-ledger.lock').open('a') as lock:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            with mock.patch.object(fcntl, 'flock', side_effect=require_nonblocking):
                                pending = dispatch.journal.settle(claim, dispatch.holder)
                            self.assertIsInstance(pending, placement.DispatchPathPending)
                            assert isinstance(pending, placement.DispatchPathPending)
                            self.assertIn('cost ledger lock remains busy', pending.reason)
                            self.assertEqual(dispatch.journal.read().state, 'prelaunch')
                            self.assertIsInstance(book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)
                    with whole_read:
                        self.assertEqual(dispatch.journal.settle(claim, dispatch.holder), 'no launch')
                    self.assertIsInstance(book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent)

    def test_worker_uses_the_ledger_named_by_the_queue(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            install_aws_fixture_settings(root)
            dispatch = self.dispatch_fixture(root)
            folder = root / 'worker'
            dispatch.journal.register(dispatch.binding.claim, dispatch.holder, folder)
            progress = folder / 'progress'
            command = ['cloud_gate.py', '--worker', str(folder), '--sidecar', str(progress),
                       '--placement-journal', str(dispatch.journal.path)]

            def execute(registered: Path, worker: Callable[[], cloud_gate.GateWorker], handoff: object) -> int:
                self.assertEqual((registered, handoff), (folder, gate_wait.LOOP_IN_PROCESS))
                instance = worker()
                self.assertEqual(instance.book.directory, dispatch.binding.directory)
                self.assertEqual(instance.settings_path, dispatch.binding.account_settings)
                return 0

            worker_home = root / 'worker-home'
            different_account = account_fixture_path(worker_home)
            install_cost_settings(different_account)
            account = str(dispatch.binding.account_settings)
            directory = str(dispatch.binding.directory)
            with (mock.patch.dict(os.environ, {'CONF_DIR': str(root), 'HOME': str(worker_home)}),
                  mock.patch.object(cloud_gate, 'execute_gate_worker', side_effect=execute) as execute_worker):
                worker_command = cloud_gate_run.gate_attempt_command('--worker', folder, dispatch.binding.directory,
                    progress, dispatch=dispatch, stop_timeout=cloud_gate.controller_stop_timeout(cloud_gate.settings()))
                self.assertEqual(worker_command[worker_command.index('--settings') + 1], account)
                for rejected in (['--directory', str(root / 'different-ledger'), '--settings', account],
                                 ['--directory', directory, '--settings', str(different_account)]):
                    with mock.patch.object(sys, 'argv', [*command, *rejected]):
                        self.assertEqual(cloud_gate.main(), 0)
                        execute_worker.assert_not_called()
                with mock.patch.object(sys, 'argv', [*command, '--directory', directory, '--settings', account]):
                    self.assertEqual(cloud_gate.main(), 0)
                    execute_worker.assert_called_once()

    def test_ledger_directory_sync_precedes_journal_close(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            dispatch = self.dispatch_fixture(root)
            book = ledger.CostLedger(dispatch.binding.directory)
            folder = root / 'worker'
            dispatch.journal.register(dispatch.binding.claim, dispatch.holder, folder)
            cloud_gate.save(folder / 'request.json', {'attempt': folder.name})
            with book.transaction() as state:
                state.gate_reservations.append(ledger.GateReservation(folder.name, 1, 600, Decimal(1), Decimal(1)))

            with mock.patch.object(atomic_file, 'sync_folder', side_effect=OSError('fixture ledger sync failed')):
                self.assertIsInstance(dispatch.journal.settle(dispatch.binding.claim, dispatch.holder),
                                      placement.DispatchPathPending)
            self.assertIsInstance(book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent)
            self.assertEqual(dispatch.journal.read().state, 'prelaunch')

            with mock.patch.object(gate_dispatch, 'sync_folder', side_effect=OSError('fixture ledger sync failed')) as sync:
                self.assertIsInstance(dispatch.journal.settle(dispatch.binding.claim, dispatch.holder),
                                      placement.DispatchPathPending)
                sync.assert_called_once_with(book.directory)
                self.assertEqual(dispatch.journal.read().state, 'prelaunch')
            self.assertEqual(dispatch.journal.settle(dispatch.binding.claim, dispatch.holder), 'no launch')

    def test_a_saved_closure_requires_a_new_directory_sync(self) -> None:
        with TemporaryDirectory() as directory:
            dispatch = self.dispatch_fixture(Path(directory))
            journal = dispatch.journal
            with mock.patch.object(atomic_file, 'sync_folder', side_effect=OSError('fixture directory sync failed')):
                self.assertIsInstance(journal.settle(dispatch.binding.claim, dispatch.holder), placement.DispatchPathPending)
            self.assertEqual(journal.read().state, 'no launch')

            with mock.patch.object(gate_dispatch, 'sync_folder', wraps=atomic_file.sync_folder) as sync:
                self.assertEqual(journal.settle(dispatch.binding.claim, dispatch.holder), 'no launch')
                sync.assert_called_once_with(journal.path.parent)

    def test_a_late_worker_cannot_start_after_local_closure(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            book = ledger.CostLedger(root / 'aws')
            journal = gate_dispatch.GateDispatchJournal(root / 'queue' / 'claim.json')
            claim = placement.ProviderClaimReference('scaler', 'aws', WHOLE_MAC, 'claim', 'episode', 'attempt')
            holder = placement.ClaimHolderIdentity('host', 1, '1')
            journal.begin(gate_dispatch.GateDispatchBinding(claim, journal.path, book.directory, root / 'build_targets.conf', root / 'aws_target.conf'), holder)
            folder = root / 'worker'
            journal.register(claim, holder, folder)
            self.assertEqual(journal.read().state, 'prelaunch')
            self.assertEqual(journal.settle(claim, holder), 'no launch')
            self.assertEqual(journal.read().state, 'no launch')

            command = ['cloud_gate.py', '--worker', str(folder), '--directory', str(book.directory),
                       '--sidecar', str(folder / 'progress'), '--placement-journal', str(journal.path)]
            with (mock.patch.object(sys, 'argv', command),
                  mock.patch.object(cloud_gate, 'AwsCli', side_effect=AssertionError('AWS client started')) as api,
                  mock.patch.object(ledger.CostLedger, '_reserve_gate',
                                    side_effect=AssertionError('Spend was reserved')) as reserve):
                self.assertEqual(cloud_gate.main(), 0)
            api.assert_not_called()
            reserve.assert_not_called()
            self.assertFalse(book.path.exists())
            self.assertFalse((folder / 'launch.json').exists())

    def test_a_controller_cannot_submit_after_local_closure(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            dispatch = self.dispatch_fixture(root)
            folder = root / ('a' * 32)
            claim = dispatch.binding.claim
            dispatch.journal.register(claim, dispatch.holder, folder)
            self.assertEqual(dispatch.journal.settle(claim, dispatch.holder), 'no launch')
            with self.assertRaisesRegex(process_stop.GateControllerBusy, 'The AWS dispatch is closed'):
                _ = cloud_gate_run.run_gate_controller(['systemd-run', '--user'], cloud_gate_run.gate_unit(folder),
                    folder, 10, mock.Mock(side_effect=AssertionError('The controller reached systemd')),
                    dispatch=dispatch)
            self.assertEqual(list(folder.glob('*.controller')), [])


class CloudRouteTests(CloudGateHangGuard, CostFixture):
    def test_aws_bootstrap_uses_the_candidate_rerun_limit_for_selected_modules(self) -> None:
        gate_jobs = self.root / 'guest-gate-jobs'
        gate_jobs.mkdir()
        _ = write_config_fixture(conf.path('gate'), 'rerun.max_failed_modules=1\n')
        _ = write_config_fixture(conf.path('build_folders'), f'roots.gate={gate_jobs}\n')
        (self.repo / 'scripts/production/gate.py').unlink()
        copy_runtime(self.repo)
        _ = write_config_fixture(self.repo / 'config/gate.conf', 'rerun.max_failed_modules=0\n')
        _ = write_config_fixture(self.repo / 'config/build_folders.conf', f'roots.gate={gate_jobs}\n')
        _ = write_config_fixture(self.repo / 'config/cloud_gate.conf', 'result_margin_s=60\n')
        install_cost_settings(self.repo / 'config/aws_target.conf')
        runner = self.repo / 'scripts/test_times/module_run.py'
        attempt = self.root / 'fixture-rerun'
        _ = runner.write_text(
            'from pathlib import Path\n'
            + f'attempt = Path({str(attempt)!r})\n'
            + 'if not attempt.exists():\n'
            + '    attempt.touch()\n'
            + '    raise SystemExit(1)\n')
        origin_main = gate.checked_git(self.repo, 'rev-parse', 'refs/remotes/origin/main')
        commit = commit_repository(self.repo, 'Set the candidate rerun limit')
        tree = gate.checked_git(self.repo, 'rev-parse', 'HEAD^{tree}')
        box = self.root / 'guest-box'
        box.mkdir()
        cloud_gate.save(box / 'request.json', {
            'clone_url': str(self.repo), 'origin_main': origin_main,
            'modules': ['scripts/fixture/test_one.py'], 'head': commit, 'dirty_paths': [], 'full': False,
        })
        result_file = box / 'result.json'
        cloud_gate.save(box / 'links.json', {
            'production': True, 'step': 'size', 'attempt': 'candidate-rerun-limit',
            'expires': str(int(time.time()) + 1200),
            'commit': commit, 'tree': tree, 'origin': str(self.repo),
            'expires': int(time.time()) + 600,
            'mode': gate.SuiteMode.TARGETED.value, 'module_time_limit_s': 10,
            'log': str(box / 'uploaded.log'), 'result': str(result_file),
        })
        guest = box / 'guest.py'
        _ = guest.write_text(gate_box.GUEST)
        home = self.root / 'guest-home'
        home.mkdir()
        tools = self.root / 'guest-tools'
        tools.mkdir()
        write_stdlib_tool(tools / 'curl', """import json, sys
from pathlib import Path

assert sys.argv[sys.argv.index('-X') + 1] == 'PUT'
config = Path(sys.argv[sys.argv.index('--config') + 1])
destination = Path(json.loads(config.read_text().partition('= ')[2]))
destination.write_bytes(sys.stdin.buffer.read())
print('200', end='')
""")
        version = tools / 'fixture-version'
        write_stdlib_tool(version, "print('fixture version')\n")
        for name in ('cargo', 'rustc', 'rustdoc', 'rustup', 'cargo-nextest', 'uv', 'sqlite3'):
            (tools / name).symlink_to(version)
        environment = {**os.environ, 'HOME': str(home), 'GATE_BOX_DIR': str(box), 'GATE_PYTHON': sys.executable,
                       'PATH': str(tools) + os.pathsep + os.environ['PATH']}
        _ = environment.pop('CONF_DIR', None)
        bootstrap = subprocess.run([sys.executable, '-I', str(guest)], cwd=box, env=environment,
                                   capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(bootstrap.returncode, 0, bootstrap.stdout + bootstrap.stderr)
        result = ledger.mapping(cast(object, json.loads(result_file.read_text())))
        self.assertIn('gate', result, result)
        run = gate_box.decode_run(result['gate'])
        self.assertEqual([job.returncode for job in run.executions], [1])
        self.assertEqual(result['verdict'], 'fail', result)
        self.assertTrue(attempt.is_file())

    repo: Path = Path()
    modules: list[tuple[str, Path]] = []
    admission: AdmissionFixture = cast(AdmissionFixture, cast(object, None))

    def test_merge_and_nightly_preserve_aws_dispatch_status(self) -> None:
        repo = self.repo
        base = gate.checked_git(repo, 'rev-parse', 'HEAD')
        _ = gate.checked_git(repo, 'update-ref', 'refs/remotes/origin/fixture', base)
        _ = gate.checked_git(repo, 'checkout', '-qb', 'unit')
        _ = gate.checked_git(repo, 'commit', '--allow-empty', '-qm', 'Fixture checkpoint')
        tip = gate.checked_git(repo, 'rev-parse', 'HEAD')
        _ = gate.checked_git(repo, 'update-ref', 'refs/remotes/origin/unit', tip)
        _ = gate.checked_git(repo, 'checkout', '-q', 'fixture')
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image',
            'template': 'fixture-template', 'bucket': 'fixture-bucket', 'security_group': 'fixture-group',
            'deployment_id': 'fixture', 'revision': 'fixture', 'version': '1',
            'subnets': [{'id': 'fixture-subnet', 'zone': 'fixture-zone'}]})
        book = ledger.CostLedger(self.state)
        common = ['--repo', str(repo), '--merge-branch', 'fixture', '--unit', 'fixture']
        merge = [*common, '--unit-branch', 'unit', '--phase', 'l1', '--checkpoint', tip, '--previous-checkpoint', base]
        nightly = [*common, '--types-only', '--nightly-report']
        for command in (merge, nightly):
            for status in (GATE_PRELAUNCH_REFUSED_STATUS, GATE_UNSETTLED_LAUNCH_STATUS):
                with (self.subTest(nightly=command is nightly, status=status),
                      PlacementFixture() as fixture,
                      mock.patch.dict(os.environ, {'HOME': str(self.root), 'UNIT_HISTORY_DIR': str(self.root / 'history')})):
                    source = repo if command is nightly else None
                    assignment, binding, sidecar = assigned_cloud_fixture(fixture, book, ('gate.py', *command),
                                                                         source=source)
                    assignment_file = fixture.root / 'assignment.json'
                    admission_wire.write_assignment(assignment_file, wire.Assignment(assignment))
                    fake = FakeGateAws()
                    if status == GATE_PRELAUNCH_REFUSED_STATUS:
                        fake.refusals = ['An error occurred (InsufficientInstanceCapacity) when calling the RunInstances operation'] * 20
                    else:
                        fake.launch_timeouts = 1

                    def service(arguments: Sequence[str]) -> int:
                        self.assertEqual(Path(arguments[arguments.index('--placement-journal') + 1]), binding.journal)
                        with mock.patch.object(sys, 'argv', ['cloud_gate', *arguments[arguments.index('--worker'):]]):
                            return cloud_gate.main()

                    api = AwsCli('fixture', 'us-east-2', 1, execute=fake)
                    with (fixture.serving(),
                          mock.patch.dict(os.environ, {'BUILDLOG_PREPARED_COPY': str(repo),
                              'BUILDLOG_PLACEMENT_SIDECAR': str(sidecar),
                              'BUILDLOG_PLACEMENT_FILE': str(assignment_file), 'BUILDLOG_PLACEMENT_EPISODE': assignment.episode}),
                          mock.patch.object(store, 'host_name', return_value=fixture.server.host),
                          mock.patch.object(gate, 'host_name', return_value=fixture.server.host),
                          mock.patch.object(cloud_gate_run, 'run', wraps=partial(cloud_gate_run.run, service=service)),
                          mock.patch.object(cloud_gate, 'AwsCli', return_value=api),
                          ExitStack() as isolated,
                          redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors):
                        for patch in (mock.patch.object(gate, 'BuildHoldWait'),
                                      mock.patch.object(gate, 'fetch_branches'),
                                      mock.patch.object(gate, 'gate_production', return_value=repo),
                                      mock.patch.object(gate, 'change_review_list', return_value=(repo, None)),
                                      mock.patch.object(change_review, 'missing', return_value=[]),
                                      mock.patch.object(change_review, 'unit_producer', return_value=None),
                                      # List 2607: the merge of phase l1 names L1, so L1 is on the fixture List.
                                      mock.patch.object(the_list, 'change_item_records', return_value={'L1': cast(list_records.ScannedListRow, object())}),
                                      mock.patch.object(gate, 'nightly_owner', return_value='fixture'),
                                      mock.patch.object(gate, 'type_checker_requirement', return_value='basedpyright==1.39.10')):
                            _ = isolated.enter_context(patch)
                        nightly_red = isolated.enter_context(mock.patch.object(gate, 'nightly_red_lock',
                            side_effect=AssertionError('AWS dispatch status must not create a nightly red result')))
                        local = isolated.enter_context(mock.patch.object(gate, 'run_suites'))
                        notice = isolated.enter_context(mock.patch.object(nightly_run, 'tell_not_run'))
                        if command is nightly:
                            from scripts.production.nightly_test_support import nightly_gate
                            _ = isolated.enter_context(nightly_gate())
                        reader, writer = os.pipe()
                        os.environ[copies.PREPARED_GATE_FD] = str(reader)
                        try:
                            with os.fdopen(writer, 'wb') as token:
                                _ = token.write(f'{os.getpid()}\n'.encode('ascii'))
                            actual = gate.main(command)
                        finally:
                            if os.environ.pop(copies.PREPARED_GATE_FD, None) is not None:
                                os.close(reader)
                    self.assertEqual(actual, status, output.getvalue() + errors.getvalue())
                    self.assertTrue(fake.launches)
                    local.assert_not_called()
                    nightly_red.assert_not_called()
                    notice.assert_not_called()
                    self.assertEqual(gate.checked_git(repo, 'rev-parse', 'HEAD'), base)
                    journal = gate_dispatch.GateDispatchJournal(binding.journal).read()
                    booked, = book.gate_claim_reservations(binding.claim.claim_id)
                    assert isinstance(booked.owner, ledger.GateWorkerOwner)
                    self.assertEqual(journal.folders, (Path(booked.owner.folder),))
                    if status == GATE_PRELAUNCH_REFUSED_STATUS:
                        self.assertEqual(journal.state, 'no launch')
                        self.assertIsInstance(booked.state, ledger.GateAbsent)
                    else:
                        self.assertEqual(journal.state, 'prelaunch')
                        self.assertIsInstance(booked.state, ledger.GateLaunchPending)
                    failure_file = assignment_file.with_name(assignment_file.name + CLAIM_FAILURE_SUFFIX)
                    if status == GATE_PRELAUNCH_REFUSED_STATUS:
                        failure = admission_wire.parse_request(failure_file.read_bytes())
                        assert isinstance(failure, wire.ClaimFailure)
                        self.assertEqual(failure.assignment, assignment)
                        self.assertEqual(failure.claim, placement.assigned_claim_reference(assignment))
                    else:
                        self.assertFalse(failure_file.exists())

    def test_named_aws_gate_sends_a_subset_with_the_box_lifetime(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        selected = gate.TreeSelection(('scripts/fixture/test_one.py',), cloud_gate_run.working_tree(self.repo)[0])
        lifetime_s = cloud_gate.settings().whole('lifetime_minutes') * 60

        def service(command: Sequence[str]) -> int:
            folder = Path(command[command.index('--worker') + 1])
            request = cloud_gate.read(folder / 'request.json')
            self.assertEqual(request['modules'], list(selected.paths))
            self.assertIs(request['named_modules'], True)
            self.assertIs(request['split'], True)
            self.assertEqual(request['module_time_limit_s'], lifetime_s)
            cloud_gate.save(folder / 'outcome.json', {'status': 'fallback', 'reason': 'fixture'})
            return 0

        outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=False, module_time_limit_s=1,
                                 gate_job=StepJob('test-modules', modules=1), selected=selected, service=service)
        self.assertEqual(outcome, cloud_gate.CloudDeclined('fixture'))

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(mock.patch.object(process_stop, 'read_user_unit',
            return_value=process_stop.UserUnitReading(process_stop.UserUnitState.GONE, '', '')))
        _ = self.settings.write_text(self.settings.read_text().replace('region=us-east-1', 'region=us-east-2'))
        _ = write_config_fixture(self.root / 'gate.conf')
        override_fixture_settings(self.root / 'cloud_gate.conf',
            'credential_file=~/.config/aws-build/credentials\n')
        self.repo = self.root / 'repo'
        _ = fixture_pack(self.state, repo=self.repo)
        folder = self.repo / 'scripts/fixture'
        folder.mkdir(parents=True)
        for name in ('test_one.py', 'test_two.py'):
            _ = (folder / name).write_text('import unittest\n')
        runner = self.repo / 'scripts/production/gate.py'
        runner.parent.mkdir()
        _ = runner.write_text('from enum import Enum\n' + inspect.getsource(gate.SuiteMode))
        for args in (('init', '-q', '-b', 'fixture'), ('config', 'user.name', 'Fixture'),
                     ('config', 'user.email', 'fixture@example.invalid'), ('add', '.'), ('commit', '-qm', 'Fixture'),
                     ('remote', 'add', 'origin', '/private/origin'), ('update-ref', 'refs/remotes/origin/main', 'HEAD')):
            _ = gate.checked_git(self.repo, *args)
        self.modules = [('fixture', path) for path in sorted(folder.glob('test_*.py'))]
        _ = self.enterContext(mock.patch.object(target_config, 'ssh_target_state_directory', return_value=self.state))
        self.admission = caller_admission(self, self.root, {'BUILDLOG_DIR': str(self.root / 'buildlog')})

    def launch_inputs(self, folder: Path) -> tuple[Path, ...]:
        return tuple(folder / name for name in ('source.bundle', 'guest.py', 'module_seconds.json'))

    def add_launch_inputs(self, folder: Path) -> None:
        for path in self.launch_inputs(folder):
            if not path.exists():
                _ = path.write_text('fixture input')

    def check_launch_inputs(self, folder: Path, *, present: bool) -> None:
        for path in self.launch_inputs(folder):
            self.assertEqual(path.exists(), present, path)

    def test_same_request_shares_the_earlier_dispatch_result(self) -> None:
        other = self.root / 'other'
        _ = gate.checked_git(self.repo, 'worktree', 'add', '--detach', str(other), 'HEAD')
        self.run_matching_requests(other, holder_has_result=True)

    def test_same_request_reports_the_shared_pass(self) -> None:
        self.run_matching_requests(self.repo, holder_has_result=True, passed=True)

    def test_empty_shared_result_without_reuse_fails(self) -> None:
        result = self.root / 'holder.json'
        cloud_gate.save(result, {'attempt': 'fixture', 'result': gate_box.encode_run(gate.GateRun((), 1, 0))})
        state = cloud_gate_run.AwsGateRequestWait('holder', self.root / 'removed.json', result)
        with redirect_stdout(StringIO()) as output:
            outcome = cloud_gate_run.wait_for_aws_gate_result(state, mock.Mock(), 0, 0)
        assert isinstance(outcome, cloud_gate_run.CloudCompleted)
        self.assertFalse(outcome.run.passed)
        self.assertEqual(output.getvalue().splitlines(), [
            'AWS gate: shared result from claim holder (gate-fixture). The gate failed with 0 modules.'])

    def test_missing_kept_result_ends_the_wait_without_a_verdict(self) -> None:
        result = self.root / 'holder.json'
        kept = self.root / 'kept.json.gz'
        cloud_gate.save(result, {'attempt': 'fixture', 'result_file': str(kept)})
        state = cloud_gate_run.AwsGateRequestWait('holder', self.root / 'removed.json', result)
        self.assertIsNone(cloud_gate_run.wait_for_aws_gate_result(state, mock.Mock(), 0, 0))
        # A cut file ends as damaged JSON does.
        _ = kept.write_bytes(gzip.compress(b'{"gate": {}}')[:-9])
        with self.assertRaisesRegex(ValueError, 'The kept AWS gate result is damaged'):
            _ = cloud_gate_run.wait_for_aws_gate_result(state, mock.Mock(), 0, 0)

    def test_kept_result_gives_the_verdict_with_or_without_its_record(self) -> None:
        result = self.root / 'holder.json'
        kept = self.root / 'kept.json.gz'
        cloud_gate.save(result, {'attempt': 'fixture', 'result_file': str(kept)})
        state = cloud_gate_run.AwsGateRequestWait('holder', self.root / 'removed.json', result)
        run = gate.GateRun((gate.GateJobResult('fixture', 'test_ok.py', 0, 1, 'OK'),), 1, 0)
        without_record: dict[str, object] = {'gate': gate_box.encode_run(run)}
        for saved in (without_record, {**without_record, 'record': {'id': 'gate-fixture'}}):
            with self.subTest(fields=sorted(saved)):
                _ = kept.write_bytes(gzip.compress(json.dumps(saved).encode()))
                with redirect_stdout(StringIO()):
                    outcome = cloud_gate_run.wait_for_aws_gate_result(state, mock.Mock(), 0, 0)
                assert isinstance(outcome, cloud_gate_run.CloudCompleted)
                self.assertEqual(outcome.run, gate_box.decode_run(without_record['gate']))

    def test_same_request_shares_the_verdict_after_an_import_error(self) -> None:
        with mock.patch.object(cloud_gate_run, 'import_record', side_effect=OSError('fixture import error')):
            self.run_matching_requests(self.repo, holder_has_result=True, inline=True)

    def test_same_request_shares_the_verdict_when_the_store_is_full(self) -> None:
        with mock.patch('scripts.buildlog.record.keep_result', side_effect=OSError('fixture store is full')):
            self.run_matching_requests(self.repo, holder_has_result=True, inline=True)

    def test_same_request_launches_after_the_holder_ends_without_a_result(self) -> None:
        self.run_matching_requests(self.repo, holder_has_result=False)

    def test_a_waiter_takes_the_saved_result_after_the_queue_removes_the_journal(self) -> None:
        # List 2718: the queue removes the closed journal between two polls of the waiter.
        self.run_matching_requests(self.repo, holder_has_result=True, journal_removed=True)

    def test_a_waiter_claims_after_the_queue_removes_a_journal_with_no_result(self) -> None:
        self.run_matching_requests(self.repo, holder_has_result=False, journal_removed=True)

    def run_matching_requests(self, other: Path, *, holder_has_result: bool, journal_removed: bool = False,
                              passed: bool = False, inline: bool = False) -> None:
        self.configure_targets('\n'.join(('targets=natedev,claude-aws', 'kind.claude-aws=scaler',
                                         'settings.claude-aws=cloud_gate.conf', 'enabled.claude-aws=on')))
        deployment: dict[str, object] = {'image': 'fixture-image', 'template': 'fixture-template',
            'bucket': 'fixture-bucket', 'security_group': 'fixture-group', 'deployment_id': 'fixture',
            'revision': 'fixture', 'version': '1', 'subnets': [{'id': 'fixture-subnet', 'zone': 'fixture-zone'}]}
        cloud_gate.save(self.state / 'gate-deployment.json', deployment)
        book = ledger.CostLedger(self.state)
        now = time.time()
        book.record_inventory(ledger.ResourceInventory(int(now), (), 'fixture', builder_removed=True))
        start = process_start(os.getpid())
        assert isinstance(start, Started)
        holder = placement.ClaimHolderIdentity(store.host_name(), os.getpid(), start.start)
        dispatches: dict[str, cloud_gate_run.AssignedCloudGate] = {}
        for name in ('first', 'second'):
            claim = placement.ProviderClaimReference('scaler', 'claude-aws', WHOLE_MAC, name, 'episode', name)
            binding = gate_dispatch.GateDispatchBinding(claim, self.root / f'{name}.json', self.state,
                                                        self.root / 'build_targets.conf', self.settings)
            dispatches[name] = cloud_gate_run.AssignedCloudGate(binding, holder)
            dispatches[name].journal.begin(binding, holder)

        started = threading.Event()
        release = threading.Event()
        fake = FakeGateAws()
        workers: list[str] = []
        attempts: list[str] = []

        def service(command: Sequence[str]) -> int:
            folder = Path(command[command.index('--worker') + 1])
            request = cloud_gate.read(folder / 'request.json')
            claim = ledger.text(request, 'placement_claim')
            workers.append(claim)
            attempts.append(folder.name)
            if claim == 'first':
                started.set()
                self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
                if not holder_has_result:
                    return 0
            run = gate.GateRun(tuple(gate.GateJobResult(suite, path.name, int(not passed), 1, '' if passed else 'fixture failure')
                                     for suite, path in self.modules), 1, 1)
            fake.result = {key: request[key] for key in ('attempt', 'commit', 'tree')}
            fake.result.update(host='fixture-guest', verdict='pass' if passed else 'fail', gate=gate_box.encode_run(run),
                record=gate_box.completion_record(run, folder.name, ledger.text(request, 'commit'),
                    ledger.text(request, 'tree'), 'fixture-guest', now, now + 1, 'gate'))
            sidecar = Path(command[command.index('--sidecar') + 1])
            worker = cloud_gate.GateWorker(AwsCli('fixture-scaler', 'us-east-2', 1, execute=fake),
                book, self.settings, sidecar, dispatch=dispatches[claim].journal.read(), clock=lambda: now)
            _ = worker.execute(folder, request, cloud_gate.read(folder / 'deployment.json'),
                               outcome_path=folder / 'outcome.json')
            self.add_launch_inputs(folder)
            return 0

        def run(repo: Path, dispatch: cloud_gate_run.AssignedCloudGate) -> cloud_gate.CloudDeclined | cloud_gate_run.CloudCompleted:
            outcome = cloud_gate_run.run(repo, mode=gate.SuiteMode.GATE, full=True,
                                     module_time_limit_s=1800, dispatch=dispatch, service=service)
            self.assertEqual(dispatch.journal.settle(dispatch.binding.claim, holder),
                             'launch ended' if dispatch.journal.read().folders and isinstance(outcome, cloud_gate_run.CloudCompleted)
                             else 'no launch')
            return outcome

        def check_holder(expected: str, *result_file: str) -> None:
            arguments = ['--check-request', str(dispatches['first'].journal.path), 'first', *result_file]
            with redirect_stdout(StringIO()) as output:
                self.assertEqual(cloud_gate_run.main(arguments), 0)
            self.assertEqual(output.getvalue().strip(), expected)

        with (mock.patch.object(cloud_gate_run, 'cloud_reservation',
                                side_effect=AssertionError('The assignment already owns the cloud slot')),
              mock.patch.object(cloud_gate, 'AwsCli', side_effect=AssertionError('Use the fake AWS transport')),
              mock.patch.object(cloud_gate_run, 'import_record', wraps=cloud_gate_run.import_record) as imported,
              ThreadPoolExecutor(max_workers=1) as pool):
            first = pool.submit(run, self.repo, dispatches['first'])

            def pause(seconds: float) -> None:
                self.assertEqual(seconds, cloud_gate.settings().number('result_poll_s'))
                self.assertEqual(workers, ['first'])
                request, = self.root.glob('aws-gate-request-*.json')
                with exclusive(request.with_suffix('.lock'), wait=False) as lock:
                    self.assertIs(lock, LockResult.ACQUIRED)
                if other != self.repo:
                    checkout = gate.checked_git(other, 'rev-parse', '--path-format=absolute', '--git-path', 'cloud-gates')
                    self.assertFalse((Path(checkout) / 'controller.lock').exists())
                check_holder('still live')
                release.set()
                _ = first.result(TEST_HANG_GUARD_SECS)
                check_holder('result ready' if holder_has_result else 'ended with no result')
                if journal_removed:
                    folders = dispatches['first'].journal.read().folders
                    result_file = str(folders[0].parent / 'first.json')
                    self.assertTrue(dispatches['first'].journal.remove())
                    check_holder('ended with no result')
                    check_holder('result ready' if holder_has_result else 'ended with no result',
                                 '--result-file', result_file)

            try:
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                sleep = mock.Mock(side_effect=pause)
                with mock.patch.object(cloud_gate_run, 'time', wraps=time, sleep=sleep), redirect_stdout(StringIO()) as output:
                    second = run(other, dispatches['second'])
                sleep.assert_called_once()
            finally:
                release.set()
            original = first.result(TEST_HANG_GUARD_SECS)
        self.assertIsInstance(second, cloud_gate_run.CloudCompleted)
        assert isinstance(second, cloud_gate_run.CloudCompleted)
        self.assertEqual(second.run.passed, passed)
        notices = [line for line in output.getvalue().splitlines() if line.startswith('AWS gate: shared result')]
        if holder_has_result:
            verdict = 'passed' if passed else 'failed'
            self.assertEqual(notices, [f'AWS gate: shared result from claim first (gate-{attempts[0]}). '
                                       + f'The gate {verdict} with 2 modules.'])
            self.assertEqual(second, original)
            self.assertEqual(workers, ['first'])
            folder = Path(gate.checked_git(
                self.repo, 'rev-parse', '--path-format=absolute', '--git-path', 'cloud-gates')) / attempts[0]
            self.check_launch_inputs(folder, present=inline)
            claim_row = cloud_gate.read(folder.parent / 'first.json')
            if inline:
                self.assertNotIn('result_file', claim_row)
                self.assertEqual(gate_box.decode_run(claim_row['result']), second.run)
            else:
                self.assertNotIn('result', claim_row)
                kept = ledger.text(cloud_gate.read(folder / 'imported.json'), 'result')
                self.assertEqual(claim_row['result_file'], str((store.root() / kept).absolute()))
        else:
            self.assertEqual(notices, [])
            self.assertIsInstance(original, cloud_gate.CloudDeclined)
            self.assertEqual(workers, ['first', 'second'])
        imported.assert_called_once()
        self.assertEqual(len(fake.launches), 1)
        booked, = book.read_snapshot().gate_reservations
        self.assertEqual(booked.placement_claim, workers[-1])
        self.assertIsInstance(booked.state, ledger.GateTerminated)

    def test_rerun_reconciles_the_earlier_pending_booking(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        holder = placement.ClaimHolderIdentity(store.host_name(), os.getpid(), 'ended fixture')
        book = ledger.CostLedger(self.state)

        def begin(attempt: str) -> cloud_gate_run.AssignedCloudGate:
            claim = placement.ProviderClaimReference('scaler', 'claude-aws', WHOLE_MAC, attempt, 'episode', attempt)
            binding = gate_dispatch.GateDispatchBinding(claim, self.root / f'{attempt}.json', self.state,
                                                self.root / 'build_targets.conf', self.settings)
            dispatch = cloud_gate_run.AssignedCloudGate(binding, holder)
            dispatch.journal.begin(binding, holder)
            return dispatch

        earlier = begin('earlier')
        first_worker: list[Path] = []

        def original_worker(command: Sequence[str]) -> int:
            folder = Path(command[command.index('--worker') + 1])
            first_worker.append(folder)
            cloud_gate.save(folder / 'launch.json', {'arguments': {'ClientToken': 'first-token'}})
            with book.transaction() as evidence:
                evidence.gate_reservations.append(ledger.GateReservation(folder.name, 1, 600, Decimal(0), Decimal(1)))
            return 1

        def run(dispatch: cloud_gate_run.AssignedCloudGate,
                service: Callable[[Sequence[str]], int]) -> cloud_gate.CloudDeclined | cloud_gate_run.CloudCompleted:
            return cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=True,
                                  module_time_limit_s=1800, dispatch=dispatch, service=service)

        self.assertIsInstance(run(earlier, original_worker), cloud_gate.CloudDeclined)
        folder, = first_worker
        second = folder.with_name(uuid4().hex)
        earlier.journal.register(earlier.binding.claim, holder, second)
        with book.transaction() as evidence:
            evidence.gate_reservations.append(ledger.GateReservation(
                second.name, 1, 600, Decimal(0), Decimal(1), state=ledger.GateRunning('i-second')))
        calls: list[str] = []
        invocation = 'a' * 32

        def reconcile(command: Sequence[str]) -> int:
            if '--cleanup' in command:
                cleanup = Path(command[command.index('--cleanup') + 1])
                if cleanup == second:
                    calls.append('second cleanup')
                    book.resolve_gate(second.name, ledger.GateTerminated(2, 'i-second'))
                    return 0
                calls.append('cleanup')
                self.assertEqual(cleanup, folder)
                self.assertEqual(command[command.index('--settings') + 1], str(self.settings))
                self.assertEqual(command[command.index('--placement-journal') + 1], str(earlier.journal.path))
                self.assertEqual(cloud_gate.read(folder / 'launch.json'), {'arguments': {'ClientToken': 'first-token'}})
                if calls.count('cleanup') == 1:
                    environment = service_environment(command)
                    with mock.patch.dict(os.environ, {**environment, 'INVOCATION_ID': invocation}):
                        self.assertTrue(process_stop.start_gate_controller())
                    return 1
                book.resolve_gate(folder.name, ledger.GateAbsent(2))
                return 0
            calls.append('worker')
            self.assertIn('--worker', command)
            self.assertEqual(earlier.journal.read().state, 'launch ended')
            return 1

        errors = StringIO()

        def pause(_seconds: float) -> None:
            self.assertEqual(earlier.journal.read().state, 'prelaunch')
            self.assertEqual(calls, ['cleanup', 'second cleanup'])

        sleep = mock.Mock(side_effect=pause)
        with redirect_stderr(errors), mock.patch.object(cloud_gate_run, 'time', wraps=time, sleep=sleep):
            self.assertIsInstance(run(begin('after-cleanup'), reconcile), cloud_gate.CloudDeclined)
        sleep.assert_called_once()
        self.assertIn(f'Its cause is in the cleanup log: {cloud_gate_run.gate_unit(folder)}.', errors.getvalue())
        self.assertNotIn('ExecStopPost', errors.getvalue())
        self.assertEqual(earlier.journal.read().state, 'launch ended')
        self.assertEqual(calls, ['cleanup', 'second cleanup', 'cleanup', 'worker'])

    def test_unknown_checkout_modes_do_not_start_the_cloud_service(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        runner = self.repo / 'scripts/production/gate.py'
        source = runner.read_text()
        _ = runner.write_text(source.replace('"gate"', '"other-gate"').replace('"test-affected"', '"other-affected"'))
        _ = gate.checked_git(self.repo, 'add', '.')
        _ = gate.checked_git(self.repo, 'commit', '-qm', 'Use suite mode values this code does not read')
        for mode in gate.SuiteMode:
            with (self.subTest(mode=mode), mock.patch.object(cloud_gate, 'AwsCli',
                    side_effect=AssertionError('No AWS call may start'))):
                service = mock.Mock(side_effect=AssertionError('No cloud service may start'))
                before = len(self.fallback_rows())
                outcome = cloud_gate_run.run(self.repo, full=True, mode=mode, module_time_limit_s=1800, service=service)
                reason = cloud_gate_run.old_candidate_reason(mode)
                self.assertEqual(outcome, cloud_gate.CloudDeclined(reason, 'run_ends'))
                service.assert_not_called()
                rows = self.fallback_rows()
                self.assertEqual(len(rows), before + 1)
                self.assertEqual((rows[-1]['mode'], rows[-1]['reason']), (mode.value, reason))
                self.assertTrue(self.admission.callers_released())

    def test_private_archive_requires_a_supported_mode_and_is_removed_if_the_service_does_not_start(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template',
            'source_tool_paths': ['/nix/store/' + 'a' * 32 + '-fixture']})
        service = mock.Mock(side_effect=AssertionError('The service must not start for an unsupported mode'))
        with (mock.patch.object(cloud_gate_run, 'accepts_suite_mode', return_value=False),
              mock.patch.object(gate_source, 'archive', wraps=gate_source.archive) as archive):
            result = cloud_gate_run.run(self.repo, full=True, mode=gate.SuiteMode.GATE, module_time_limit_s=1800, service=service)
        self.assertEqual(result, cloud_gate.CloudDeclined(cloud_gate_run.old_candidate_reason(gate.SuiteMode.GATE), 'run_ends'))
        archive.assert_not_called()
        service.assert_not_called()

        archive_paths: list[Path] = []

        def refuse(command: Sequence[str]) -> int:
            folder = Path(command[command.index('--worker') + 1])
            path = folder / gate_source.SOURCE_ARCHIVE
            self.assertTrue(path.is_file())
            archive_paths.append(path)
            return 1

        result = cloud_gate_run.run(self.repo, full=True, mode=gate.SuiteMode.GATE, module_time_limit_s=1800, service=refuse)
        self.assertEqual(result, cloud_gate.CloudDeclined('The scaler service has no final result'))
        path, = archive_paths
        self.assertFalse(path.exists())

    def test_private_archive_is_removed_on_interrupt_before_worker_submission(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template',
            'source_tool_paths': ['/nix/store/' + 'a' * 32 + '-fixture']})
        create = gate_source.archive
        folders: list[Path] = []

        def interrupt(repo: Path, folder: Path, commits: Sequence[str]) -> None:
            create(repo, folder, commits)
            folders.append(folder)
            raise KeyboardInterrupt

        service = mock.Mock(side_effect=AssertionError('The service must not start'))
        with (mock.patch.object(gate_source, 'archive', side_effect=interrupt), self.assertRaises(KeyboardInterrupt)):
            _ = cloud_gate_run.run(self.repo, full=True, mode=gate.SuiteMode.GATE, module_time_limit_s=1800, service=service)
        service.assert_not_called()
        folder, = folders
        self.assertFalse((folder / gate_source.SOURCE_ARCHIVE).exists())

        def interrupt_submission(command: Sequence[str]) -> int:
            archive_folder = Path(command[command.index('--worker') + 1])
            self.assertTrue((archive_folder / gate_source.SOURCE_ARCHIVE).is_file())
            folders.append(archive_folder)
            raise KeyboardInterrupt

        gone = process_stop.UserUnitReading(process_stop.UserUnitState.GONE, '', '')
        with (mock.patch.object(process_stop, 'read_user_unit', return_value=gone) as systemctl,
              self.assertRaises(KeyboardInterrupt)):
            _ = cloud_gate_run.run(self.repo, full=True, mode=gate.SuiteMode.GATE, module_time_limit_s=1800,
                               service=interrupt_submission)
        folder = folders[-1]
        systemctl.assert_called_once_with(cloud_gate_run.gate_unit(folder), mock.ANY)
        self.assertFalse((folder / gate_source.SOURCE_ARCHIVE).exists())
        worker = mock.Mock(side_effect=AssertionError('A worker without source must not make AWS calls'))
        self.assertEqual(cloud_gate.execute_gate_worker(folder, worker), 0)
        worker.assert_not_called()
        self.assertEqual(cloud_gate.read(folder / 'outcome.json')['status'], 'fallback')

    def retry_fixture(self) -> CloudRouteTests:
        fixture = CloudRouteTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        return fixture

    def run_gate_with_slow_history(self, seconds: float, *, red_part: int = 0, missing_history: bool = False,
                                  current_files: bool = False,
                                  module_count: int = 24, stopped_boxes: Sequence[int] = (),
                                  initial_test_budget_s: float | None = None,
                                  longest_module_s: float | None = None, history_run_s: float = 700,
                                  interrupted_boxes: Sequence[int] = (), guest_error: str = '',
                                  repeat_after_error: bool = False,
                                  timed_out_replacement: Literal['terminated', 'absent'] | None = None,
                                  ) -> tuple[cloud_gate.CloudDeclined | cloud_gate_run.CloudCompleted, list[list[str]], str]:
        size = 'c7a.4xlarge'
        override_fixture_settings(self.root / 'cloud_gate.conf',
                                  f'machines={machine_entries((size,))}\nspot_interruption_retries=1')
        region = cloud_gate.settings().words('regions')[0]
        regional = {'region': region, 'template': 'fixture-template', 'version': '1', 'image': 'fixture-image',
                    'security_group': 'fixture-group', 'subnets': [{'id': region + zone, 'zone': region + zone}
                                                                  for zone in ('a', 'b', 'c')]}
        deployment: dict[str, object] = {'deployment_id': 'fixture', 'bucket': 'fixture-bucket',
                                         'revision': 'fixture-revision', 'regions': [regional]}
        if current_files:
            deployment['source_tool_paths'] = ['/nix/store/' + 'a' * 32 + '-fixture']
        cloud_gate.save(self.state / 'gate-deployment.json', deployment)
        for number in range(1, module_count - 1):
            _ = (self.repo / f'scripts/fixture/test_{number:02}.py').write_text('import unittest\n')
        _ = commit_repository(self.repo, 'Add more fixture modules')
        now = time.time()
        book = ledger.CostLedger(self.state)
        book.record_inventory(ledger.ResourceInventory(int(now), (), 'fixture', builder_removed=True))
        boxes: list[list[str]] = []
        missing = 'scripts/fixture/test_two.py' if missing_history else ''
        paths = sorted((self.repo / 'scripts/fixture').glob('test_*.py'))
        medians = {f'fixture/{path.name}': 10 for path in paths}
        medians['fixture/test_01.py'] = 900
        pending_replacements: list[tuple[Path, FakeGateAws]] = []

        def service(command: Sequence[str]) -> int:
            folder = Path(command[command.index('--worker') + 1])
            request = cloud_gate.read(folder / 'request.json')
            if current_files:
                self.assertEqual(request['source_form'], gate_source.SOURCE_FORM)
            modules = cast(list[str], request['modules'])
            number = len(boxes) + 1
            status = int(red_part == number)
            run = gate.GateRun(tuple(gate.GateJobResult('fixture', Path(module).name, status, 1, '')
                                     for module in modules), float(number), 1)
            if number in stopped_boxes:
                finished = 455 if len(modules) == 893 else len(modules) // 2
                header = 'time limit: limit 1371.74 s; elapsed 1371.772 s; running modules: fixture/test_01.py'
                report = header + '\n--- fixture/test_01.py stopped ---'
                run = replace(run, time_limit_report=report, jobs=tuple(
                    job if position < finished else
                    replace(job, returncode=-15, killed_for=header) if position < finished + 16 else
                    replace(job, returncode=124, seconds=0, killed_for=report)
                    for position, job in enumerate(run.jobs)))
            fake = FakeGateAws()
            fake.launch_reply = {'Instances': [{'InstanceId': f'i-fixture-{number}'}]}
            lose_launch_reply = (timed_out_replacement is not None and bool(request.get('retry_launch'))
                                 and not pending_replacements)
            if lose_launch_reply:
                fake.launch_timeouts = 1
            if number in interrupted_boxes:
                fake.has_result = False
                fake.state = 'shutting-down'
                fake.state_reason = {'Code': 'Server.SpotInstanceTermination'}
            fake.result = {key: request[key] for key in ('attempt', 'commit', 'tree')}
            fake.result.update(host='fixture-guest', verdict='pass' if run.passed else 'fail',
                               gate=gate_box.encode_run(run), gate_s=run.seconds,
                               record=gate_box.completion_record(run, folder.name, ledger.text(request, 'commit'),
                                   ledger.text(request, 'tree'), 'fixture-guest', now + number, now + 2 * number, 'gate'))
            if guest_error and number == 1:
                fake.result.update(verdict='error', error=guest_error, log_error='The log PUT timed out')
                for key in ('gate', 'gate_s', 'record'):
                    del fake.result[key]
            sidecar = Path(command[command.index('--sidecar') + 1])

            def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
                if lose_launch_reply and 'run-instances' in arguments:
                    launch = cloud_gate.read(folder / 'launch.json')
                    self.assertIn('ClientToken', ledger.mapping(launch['arguments']))
                    self.assertNotIn('instance', launch)
                return fake(arguments, **options)

            api = AwsCli('fixture-scaler', region, 1, execute=transport)
            worker_now = now
            if initial_test_budget_s is not None:
                reserve_s = api.timeout_s + cloud_gate.settings().number('result_margin_s')
                worker_now = ledger.instant(request, 'expires') - reserve_s - initial_test_budget_s
            worker = cloud_gate.GateWorker(api, book, self.settings, sidecar, clock=lambda: worker_now, pause=lambda _: None)
            with mock.patch.object(book, '_recover_saved_bills'):
                outcome = worker.execute(folder, request, deployment, outcome_path=folder / 'outcome.json')
            if fake.launches and not lose_launch_reply:
                rows = [ledger.mapping(cast(object, json.loads(line)))
                        for line in book.launch_history_path.read_text().splitlines()]
                row, = (row for row in rows if row['attempt'] == folder.name and row['result'] in ('launched', 'refused'))
                locks = ledger.rows(row, ledger.GATE_COST_LEDGER_LOCKS_FIELD)
                expected = ['prepare_gate_booking', 'prepare_gate_launch']
                if request.get('placement_claim') is not None:
                    expected.append('check_booking_after_upload')
                self.assertEqual([lock['step'] for lock in locks], expected)
            if lose_launch_reply:
                self.assertEqual(outcome['status'], 'fallback')
                self.assertEqual(len(fake.launches), 1)
                pending_replacements.append((folder, fake))
            elif fake.launches:
                self.assertTrue(fake.terminated)
                boxes.append([Path(module).name for module in modules])
            else:
                if current_files:
                    self.assertFalse(any('put-object' in command for command in fake.commands))
                self.assertEqual(outcome['status'], gate_dispatch.RUN_WORD_REFUSED)
                self.assertEqual(book.read_open_gate_evidence().gate_reservations, [])
            return 0

        def slow_times(modules: Sequence[str], _vcpus: int) -> dict[str, float]:
            times = {module: seconds for module in modules if module != missing}
            longest_module = 'scripts/fixture/test_01.py'
            if longest_module_s is not None and longest_module in times:
                times[longest_module] = longest_module_s
            return times

        def history_limit(_vcpus: int, modules: Sequence[str], _jobs: int, _targeted: bool
                          ) -> gate_record.NoGateTimeLimit | gate_record.GateTimeLimit:
            if missing_history:
                self.assertIn(missing, modules)
            if missing in modules and not history_run_s:
                return gate_record.NoGateTimeLimit('a fixture module has no history')
            return gate_record.GateTimeLimit(2 * history_run_s, 2.0)

        with (mock.patch.object(gate_record, 'read_time_limit', side_effect=history_limit),
              mock.patch.object(cloud_gate, 'recorded_module_seconds', return_value=medians),
              mock.patch.object(cloud_gate, 'slow_module_seconds', side_effect=slow_times),
              mock.patch.object(cloud_gate, 'gate_startup_seconds', return_value=cloud_gate.GateStartupUnmeasured()),
              mock.patch.object(cloud_gate, 'record_lifetime_stop'),
              redirect_stdout(StringIO()) as output):
            outcome = self._run_gate_for_resume(service)
            if repeat_after_error:
                root = Path(gate.checked_git(self.repo, 'rev-parse', '--path-format=absolute', '--git-path', 'cloud-gates'))
                current = root / 'current.json'
                first_attempt = root / ledger.text(cloud_gate.read(current), 'attempt')
                marker = first_attempt / 'imported.json'
                repeated = self._run_gate_for_resume(service)
                assert isinstance(repeated, cloud_gate_run.CloudCompleted)
                self.assertTrue(repeated.run.passed)
                self.assertNotEqual(ledger.text(cloud_gate.read(current), 'attempt'), first_attempt.name)
                self.assertEqual(cloud_gate.read(marker)['id'], 'gate-' + first_attempt.name)
            if timed_out_replacement is not None:
                self.assertIsInstance(outcome, cloud_gate_run.CloudMachineFailure)
                (pending_replacement, fake), = pending_replacements
                self.assertEqual(len(boxes), 1)
                blocked = mock.Mock(side_effect=AssertionError('The previous launch has no confirmed end'))
                self.assertEqual(self._run_gate_for_resume(blocked), cloud_gate_run.CloudMachineFailure(
                    'The earlier AWS gate box has not ended'))
                blocked.assert_not_called()
                fake.has_instance = timed_out_replacement == 'terminated'
                pending = next(row for row in book.read_snapshot().gate_reservations
                               if row.attempt == pending_replacement.name)
                self.assertIsInstance(pending.state, ledger.GateLaunchPending)
                worker = cloud_gate.GateWorker(AwsCli('fixture-scaler', region, 1, execute=fake), book,
                    self.settings, pending_replacement / 'reservation.cgroup',
                    clock=lambda: float(pending.expires), pause=lambda _: None)
                self.assertTrue(cloud_gate.cleanup_folder(pending_replacement, worker))
                self.assertEqual(fake.terminated, fake.has_instance)
                spent = mock.Mock(side_effect=AssertionError('The replacement send used the last retry'))
                outcome = self._run_gate_for_resume(spent)
                self.assertEqual(self._run_gate_for_resume(spent), outcome)
                spent.assert_not_called()
        if isinstance(outcome, cloud_gate_run.CloudCompleted) and not guest_error:
            stored, = store.host_file(store.CLOUD_GATE_PLACE, now).read_text().splitlines()
            record = ledger.mapping(cast(object, json.loads(stored)))
            self.assertEqual(record['selection'], 'full')
            self.assertEqual(record['status'], int(not outcome.run.passed))
            rows = ledger.rows(record, 'modules')
            self.assertEqual(len(rows), len(outcome.run.executions or outcome.run.jobs))
            self.assertEqual(len({(row['suite'], row['module'], row['attempt']) for row in rows}), len(rows))
            self.assertEqual(len(outcome.run.jobs), module_count)
        return outcome, boxes, output.getvalue()

    def test_time_limit_fails_without_an_extra_box(self) -> None:
        for count, finished in ((893, 455), (24, 12)):
            with self.subTest(count=count):
                fixture = self if count == 893 else self.retry_fixture()
                outcome, boxes, _ = fixture.run_gate_with_slow_history(10, module_count=count, stopped_boxes=(1,))
                assert isinstance(outcome, cloud_gate_run.CloudCompleted)
                first, = boxes
                self.assertEqual(len(first), count)
                self.assertCountEqual([job.module for job in outcome.run.jobs], first)
                self.assertCountEqual([job.module for job in outcome.run.jobs if job.returncode], first[finished:])
                self.assertTrue(outcome.run.time_limit_report)
                self.assertFalse(outcome.run.passed)

    def test_module_failure_does_not_start_an_extra_box(self) -> None:
        outcome, boxes, _ = self.run_gate_with_slow_history(10, red_part=1)
        assert isinstance(outcome, cloud_gate_run.CloudCompleted)
        self.assertEqual([len(box) for box in boxes], [24])
        self.assertCountEqual([job.module for job in outcome.run.jobs], boxes[0])
        self.assertFalse(outcome.run.passed)

    def test_time_limit_keeps_earlier_failures(self) -> None:
        outcome, boxes, _ = self.run_gate_with_slow_history(10, stopped_boxes=(1,), red_part=1)
        assert isinstance(outcome, cloud_gate_run.CloudCompleted)
        first, = boxes
        self.assertCountEqual([job.module for job in outcome.run.jobs if job.returncode == 1], first[:12])
        self.assertFalse(outcome.run.passed)

    def test_slow_box_estimate_that_fits_uses_one_box(self) -> None:
        outcome, boxes, _ = self.run_gate_with_slow_history(600)
        assert isinstance(outcome, cloud_gate_run.CloudCompleted)
        self.assertTrue(outcome.run.passed)
        self.assertEqual([len(box) for box in boxes], [24])

    def test_l890_uses_one_box_with_or_without_estimate_headroom(self) -> None:
        for percent in (25, 0):
            with self.subTest(percent=percent):
                fixture = self if percent else self.retry_fixture()
                fixture.configure_gate(f'# range: 0..100\n{cloud_gate.ESTIMATE_HEADROOM_PERCENT_KEY}={percent}')
                outcome, boxes, _ = fixture.run_gate_with_slow_history(898.10 * 16 / 24, initial_test_budget_s=980.21)
                assert isinstance(outcome, cloud_gate_run.CloudCompleted)
                self.assertTrue(outcome.run.passed)
                self.assertEqual([len(box) for box in boxes], [24])

    def test_slow_module_launches_without_headroom_when_no_plan_fits_with_it(self) -> None:
        for history_run_s in (1000, 950):
            with self.subTest(history_run_s=history_run_s):
                fixture = self if history_run_s == 1000 else self.retry_fixture()
                fixture.configure_gate('result_margin_s=161.38')
                outcome, boxes, output = fixture.run_gate_with_slow_history(
                    10, longest_module_s=900, history_run_s=history_run_s, initial_test_budget_s=980.21)
                assert isinstance(outcome, cloud_gate_run.CloudCompleted)
                self.assertTrue(outcome.run.passed)
                self.assertEqual([len(box) for box in boxes], [24])
                self.assertNotIn('Use the previous admission check.', output)

    def test_current_files_gate_refuses_when_the_slow_estimate_exceeds_the_launch_budget(self) -> None:
        outcome, boxes, _ = self.run_gate_with_slow_history(900, current_files=True)
        assert isinstance(outcome, cloud_gate.CloudDeclined)
        self.assertEqual(outcome.decline_kind, 'run_ends')
        self.assertIn('one-box estimate is 1350 s', outcome.reason)
        self.assertEqual(boxes, [])

    def test_current_files_gate_refuses_when_the_full_pack_deadline_has_passed(self) -> None:
        outcome, boxes, _ = self.run_gate_with_slow_history(
            900, current_files=True, history_run_s=1140, initial_test_budget_s=1139)
        assert isinstance(outcome, cloud_gate.CloudDeclined)
        self.assertEqual(outcome.decline_kind, 'run_ends')
        self.assertIn('1200 s left', outcome.reason)
        self.assertEqual(boxes, [])

    def test_one_box_refuses_an_oversized_estimate(self) -> None:
        for seconds, missing, history, estimate in (
            (900, False, 950, 1350),
            (900, True, 0, 1294),
            # The missing module adds its share of 950 s to the 23 known modules.
            (900, True, 950, 1334),
            (930, False, 950, 1395),
            (1140, False, 950, 1710),
        ):
            with self.subTest(seconds=seconds, missing=missing, history=history):
                fixture = self.retry_fixture()
                outcome, boxes, output = fixture.run_gate_with_slow_history(
                    seconds, missing_history=missing, history_run_s=history, initial_test_budget_s=980.21)
                self.assertEqual(outcome, cloud_gate.CloudDeclined(
                    f'The one-box estimate is {estimate} s plus 61 s of reserve. '
                    + 'The box lifetime is 1200 s with 1041 s left.', 'run_ends'))
                self.assertEqual(boxes, [])
                self.assertNotIn('Use the previous admission check.', output)
                root = Path(gate.checked_git(fixture.repo, 'rev-parse', '--path-format=absolute', '--git-path', 'cloud-gates'))
                folder = root / ledger.text(cloud_gate.read(root / 'current.json'), 'attempt')
                fixture.add_launch_inputs(folder)
                record = folder / 'fixture.controller'
                service = mock.Mock(side_effect=AssertionError('A refused gate must not submit another request'))
                with (mock.patch.dict(os.environ, {waits.WAIT_RESUME_ENV: str(record), waits.WAIT_END_ENV: 'ended'}),
                      mock.patch.object(process_stop.GateController, 'resume') as resume):
                    self.assertEqual(fixture._run_gate_for_resume(service), outcome)
                resume.assert_called_once_with(record)
                fixture.check_launch_inputs(folder, present=True)
                service.assert_not_called()

    def test_one_box_guest_error_ends_the_gate_red_without_a_retry(self) -> None:
        error = 'The fixture guest failed before the tests ran'
        for repeat in (False, True):
            with self.subTest(repeat=repeat):
                fixture = self.retry_fixture() if repeat else self
                outcome, boxes, _ = fixture.run_gate_with_slow_history(600, guest_error=error, repeat_after_error=repeat)
                assert isinstance(outcome, cloud_gate_run.CloudCompleted)
                self.assertFalse(outcome.run.passed)
                self.assertEqual([len(box) for box in boxes], [24, 24] if repeat else [24])
                if repeat:
                    self.assertEqual(boxes[0], boxes[1])
                job, = outcome.run.jobs
                self.assertEqual((job.kind, job.returncode, job.output), (gate.GateJobKind.RUNNER_FAILURE, 1, error))

    def test_one_box_retry_budget_limits_replacements(self) -> None:
        outcome, boxes, _ = self.run_gate_with_slow_history(600, interrupted_boxes=(1, 2))
        self.assertEqual(outcome, cloud_gate_run.CloudMachineFailure(
            'The Spot interruption retry limit is reached', 'aws_closed'))
        first, retry = boxes
        self.assertEqual(first, retry)
        self.assertEqual(len(first), 24)

    def test_one_box_resume_keeps_the_spent_retry(self) -> None:
        for state in ('terminated', 'absent'):
            with self.subTest(state=state):
                fixture = self if state == 'terminated' else self.retry_fixture()
                outcome, boxes, _ = fixture.run_gate_with_slow_history(
                    600, interrupted_boxes=(1,), timed_out_replacement=state)
                self.assertEqual(outcome, cloud_gate_run.CloudMachineFailure(
                    'The Spot interruption retry limit is reached', 'aws_closed'))
                self.assertEqual([len(box) for box in boxes], [24])

    def run_spot_route(self, interruptions: int, *, box_failures: int = 0, log_error: str = '',
                       status: int = 0, one_choice: bool = False, limit_after_first: bool = False,
                       switch_off_after_first: bool = False, crash_after: int | None = None,
                       crash_on_retry_save: bool = False,
                       lower_limit_on_resume: bool = False, lost_log: str = '',
                       mismatches: tuple[str, ...] = (), first_fault: str = '',
                       corrupt_pass: str = '', guest_error: str = '') -> tuple[cloud_gate.CloudDeclined | cloud_gate_run.CloudCompleted,
                                                               list[Path], list[FakeGateAws]]:
        values = cloud_gate.settings()
        size = machines.listed('cpu', values)[0]
        text_setting(self.root / 'cloud_gate.conf', 'machines', machine_entries((size,)))
        regions = values.words('regions')
        deployment: dict[str, object] = {'deployment_id': 'fixture', 'bucket': 'fixture-bucket', 'revision': 'fixture-revision',
            'regions': [{'region': region, 'template': 'fixture-template', 'version': '1', 'image': 'fixture-image',
                'security_group': 'fixture-group', 'subnets': [{'id': region + suffix, 'zone': region + suffix}
                    for suffix in (('a',) if one_choice else ('a', 'b'))]}
                for region in (regions[:1] if one_choice else regions)]}
        cloud_gate.save(self.state / 'gate-deployment.json', deployment)
        book = ledger.CostLedger(self.state)
        now = time.time()
        book.record_inventory(ledger.ResourceInventory(int(now), (), 'fixture', builder_removed=True))
        folders: list[Path] = []
        fakes: list[FakeGateAws] = []
        sidecars: dict[int, list[Path]] = {}
        admissions: dict[int, list[object]] = {}
        controller = 0
        crashed = False
        save = cloud_gate.save
        def save_state(path: Path, row: dict[str, object]) -> None:
            nonlocal crashed
            save(path, row)
            if ((crash_on_retry_save or lower_limit_on_resume and row.get('counted_interruption') != row.get('attempt'))
                    and not crashed and path.name == 'current.json'
                    and int(str(row.get('spot_interruptions', 0))) > 0):
                crashed = True
                raise SystemExit('fixture controller crash')
        def service(command: Sequence[str]) -> int:
            nonlocal crashed
            folder = Path(command[command.index('--worker') + 1])
            sidecar = Path(command[command.index('--sidecar') + 1])
            active = self.admission.caller_reservations()
            self.assertEqual(len(active), 1)
            admissions.setdefault(controller, []).append(next(iter(active)))
            sidecars.setdefault(controller, []).append(sidecar)
            self.assertEqual(sidecar, sidecars[controller][0])
            self.assertTrue(all(fake.terminated for fake in fakes))
            request = cloud_gate.read(folder / 'request.json')
            fake = FakeGateAws()
            failed_box = len(folders) < box_failures
            first_result = box_failures + interruptions
            fake.has_result = len(folders) >= first_result or (failed_box and bool(log_error))
            if failed_box and not log_error:
                fake.boot_error = 'The box failed at stage result upload (exit 1)'
            fake.state = 'running' if fake.has_result or fake.boot_error else 'shutting-down'
            fake.state_reason = {'Code': 'Server.SpotInstanceTermination'}
            if lost_log and fake.state == 'shutting-down':
                fake.log = lost_log
            requested = cast(list[str], request['modules'])
            if status and request.get('fail_fast') is True:
                requested = requested[:1]
            run = gate.GateRun(tuple(gate.GateJobResult('fixture', path.name, status, 1, '') for _, path in self.modules
                                     if str(path.relative_to(self.repo)) in requested), 1, 1)
            row: dict[str, object] = {key: request[key] for key in ('attempt', 'commit', 'tree')}
            row.update(host='fixture-guest', verdict='pass' if run.passed else 'fail', gate=gate_box.encode_run(run), gate_s=1,
                record=gate_box.completion_record(run, ledger.text(request, 'attempt'), ledger.text(request, 'commit'),
                    ledger.text(request, 'tree'), 'fixture-guest', now, now + 1, ledger.text(request, 'mode')))
            if failed_box and log_error:
                fake.has_log = False
                row['log_error'] = log_error
            if first_result <= len(folders) < first_result + len(mismatches):
                row[mismatches[len(folders) - first_result]] = 'unrelated'
                fake.log = 'fixture/test_two.py exit=0 seconds=3.50\n'
            if guest_error and len(folders) == first_result:
                row = {key: row[key] for key in ('attempt', 'commit', 'tree')}
                row.update(verdict='error', error=guest_error, log_error='The log PUT timed out')
                fake.has_log = False
            fake.result = row
            fault = first_fault if not folders else ''
            worker_now = now

            def advance(seconds: float) -> None:
                nonlocal worker_now
                worker_now += seconds

            def publish(_sidecar: Path, _progress: cloud_progress.CloudProgress) -> None:
                if fake.launches:
                    raise OSError('fixture progress write failed')

            worker = cloud_gate.GateWorker(AwsCli('fixture-scaler', regions[0], 1, execute=fake), book,
                self.settings, sidecar, clock=lambda: worker_now, pause=advance)
            with ExitStack() as scope:
                charges = scope.enter_context(mock.patch.object(book, '_recover_saved_bills'))
                if fault == 'token':
                    _ = scope.enter_context(mock.patch.object(cloud_gate, 'save_launched_instance',
                        side_effect=OSError('fixture launch write failed')))
                elif fault == 'publish':
                    _ = scope.enter_context(mock.patch.object(cloud_progress, 'publish', side_effect=publish))
                elif fault == 'late settlement':
                    fake.confirm_termination = False
                    _ = scope.enter_context(mock.patch.object(cloud_gate, 'alert_gate_fault'))
                result = worker.execute(folder, request, deployment)
                charges.assert_called_once()
            if fault == 'token':
                self.assertEqual(result['status'], 'fallback')
                launch = cloud_gate.read(folder / 'launch.json')
                self.assertNotIn('instance', launch)
                self.assertTrue(cloud_gate.cleanup_folder(folder, worker))
                token = ledger.text(ledger.mapping(launch['arguments']), 'ClientToken')
                self.assertTrue(any(f'Name=client-token,Values={token}' in command for command in fake.commands))
                self.assertNotIn('instance', cloud_gate.read(folder / 'launch.json'))
            elif fault == 'wrong commit':
                self.assertFalse((folder / cloud_gate.RESULT_FILE).exists())
                cloud_gate.save(folder / 'request.json', {**request, 'commit': request['origin_main']})
            cloud_gate.save(folder / 'outcome.json', result)
            if guest_error:
                self.check_launch_inputs(folder, present=True)
            folders.append(folder)
            fakes.append(fake)
            if limit_after_first:
                self.costs({'daily_limit_usd': '0'})
            if switch_off_after_first:
                self.configure_targets('enabled.claude-aws=off')
            if len(folders) == crash_after:
                crashed = True
                raise SystemExit('fixture controller crash')
            return 0
        with (mock.patch.object(cloud_gate, 'AwsCli', side_effect=AssertionError('The session must not call AWS')),
              mock.patch.object(store, 'host_file', return_value=self.root / 'remote-record.jsonl'),
              mock.patch.object(cloud_gate, 'save', side_effect=save_state),
              redirect_stdout(StringIO())):
            if crash_after is not None or crash_on_retry_save or lower_limit_on_resume:
                with self.assertRaisesRegex(SystemExit, 'fixture controller crash'):
                    _ = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=True,
                        module_time_limit_s=values.number('module_time_limit_s'), service=service)
                self.assertTrue(self.admission.callers_released())
                if lower_limit_on_resume:
                    path = self.root / 'cloud_gate.conf'
                    limit = max(0, cloud_gate.settings().whole('spot_interruption_retries') - 1)
                    _ = path.write_text(re.sub(r'(?m)^spot_interruption_retries=.*$',
                        'spot_interruption_retries=' + str(limit), path.read_text()))
                if corrupt_pass:
                    path = folders[0].parent / 'current.json'
                    saved = cloud_gate.read(path)
                    box, = ledger.rows(saved, cloud_gate.LOST_BOXES)
                    _ = box.pop(corrupt_pass)
                    save(path, saved)
                controller += 1
            if first_fault == 'late settlement':
                blocked = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=True,
                    module_time_limit_s=values.number('module_time_limit_s'), service=service)
                self.assertIsInstance(blocked, cloud_gate_run.CloudMachineFailure)
                folder, = folders
                booking, = book.read_snapshot().gate_reservations
                self.assertTrue(ledger.gate_is_open(booking))
                assert isinstance(booking.cleanup, ledger.GateCleanupPending)
                self.assertEqual(cloud_gate.read(folder.parent / 'current.json')['spot_interruptions'], 0)
                book.resolve_gate(folder.name, ledger.GateTerminated(int(now), 'i-fixture'), cleanup=booking.cleanup.targets)
                controller += 1
            outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=True,
                module_time_limit_s=values.number('module_time_limit_s'), service=service)
            if guest_error:
                self.assertEqual(len(folders), 1)
                controller += 1
                fresh = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=True,
                    module_time_limit_s=values.number('module_time_limit_s'), service=service)
                assert isinstance(fresh, cloud_gate_run.CloudCompleted), fresh
                self.assertTrue(fresh.run.passed)
        self.assertTrue(all(len(set(rows)) == 1 for rows in admissions.values()))
        self.assertTrue(self.admission.callers_released())
        reservations = book.read_snapshot().gate_reservations
        self.assertTrue(all(isinstance(row.state, ledger.GateTerminated) for row in reservations))
        self.assertEqual(len(reservations), sum(bool(fake.launches) for fake in fakes))
        return outcome, folders, fakes

    def test_mismatched_result_uses_the_spot_budget_and_keeps_only_prior_spot_passes(self) -> None:
        outcome, folders, fakes = self.run_spot_route(1, mismatches=('attempt',),
            lost_log='fixture/test_one.py exit=0 seconds=3.50\n')
        self.assertIsInstance(outcome, cloud_gate_run.CloudCompleted)
        self.assertEqual(len(folders), 3)
        self.assertEqual(len({fake.launches[0]['ClientToken'] for fake in fakes}), 3)
        for folder in folders[1:]:
            self.assertEqual(cloud_gate.read(folder / 'request.json')['modules'], ['scripts/fixture/test_two.py'])
        retry = cloud_gate.read(folders[-1] / 'request.json')
        self.assertEqual(cloud_gate.kept_passes(retry), {'scripts/fixture/test_one.py': (folders[0].name, 3.5)})

    def test_mismatched_result_stops_after_two_retries(self) -> None:
        outcome, folders, fakes = self.run_spot_route(0, mismatches=('attempt', 'commit', 'tree'))
        assert isinstance(outcome, cloud_gate_run.CloudMachineFailure), outcome
        self.assertIn('retry limit is reached', outcome.reason)
        self.assertEqual(len(folders), 3)
        self.assertEqual(len({fake.launches[0]['ClientToken'] for fake in fakes}), 3)
        for folder in folders:
            self.assertEqual(cloud_gate.read(folder / 'request.json')['modules'],
                             ['scripts/fixture/test_one.py', 'scripts/fixture/test_two.py'])

    def test_guest_error_ends_the_gate_red_without_a_retry(self) -> None:
        error = 'Fixture startup failed before the tests ran'
        _ = gate.checked_git(self.repo, 'commit', '--allow-empty', '-qm', 'Fixture ahead of main')
        with mock.patch.object(cloud_gate, 'recorded_module_seconds', return_value={'scripts/fixture/test_one.py': 1.0}):
            outcome, folders, fakes = self.run_spot_route(0, guest_error=error)
        assert isinstance(outcome, cloud_gate_run.CloudCompleted), outcome
        self.assertFalse(outcome.run.passed)
        job, = outcome.run.jobs
        self.assertEqual((job.kind, job.returncode, job.output), (gate.GateJobKind.RUNNER_FAILURE, 1, error))
        folder, fresh = folders
        self.check_launch_inputs(folder, present=True)
        self.check_launch_inputs(fresh, present=False)
        self.assertNotEqual(folder, fresh)
        self.assertEqual([len(fake.launches) for fake in fakes], [1, 1])
        self.assertTrue(all(fake.terminated for fake in fakes))
        self.assertEqual(cloud_gate.read(folder / 'outcome.json')['status'], 'complete')

    def test_launch_token_confirmation_allows_the_existing_machine_retry(self) -> None:
        outcome, folders, _ = self.run_spot_route(0, first_fault='token')
        self.assertIsInstance(outcome, cloud_gate_run.CloudCompleted)
        first, second = folders
        self.assertEqual(cloud_gate.read(first / 'outcome.json')['status'], 'machine-lost')
        self.assertEqual(cloud_gate.read(second / 'launch.json')['variant'], 1)

    def test_progress_write_failure_after_launch_uses_the_existing_machine_retry(self) -> None:
        outcome, folders, _ = self.run_spot_route(0, first_fault='publish')
        self.assertIsInstance(outcome, cloud_gate_run.CloudCompleted)
        first, second = folders
        self.assertEqual(cloud_gate.read(first / 'outcome.json'),
                         {'status': 'machine-lost', 'reason': 'fixture progress write failed'})
        self.assertEqual(cloud_gate.read(second / 'launch.json')['variant'], 1)

    def test_mismatch_retry_resumes_after_the_existing_booking_settles(self) -> None:
        outcome, folders, _ = self.run_spot_route(0, mismatches=('tree',), first_fault='late settlement')
        self.assertIsInstance(outcome, cloud_gate_run.CloudCompleted)
        first, second = folders
        self.assertEqual(cloud_gate.read(first / 'outcome.json')['status'], 'machine-lost')
        self.assertEqual(cloud_gate.read(second / 'launch.json')['variant'], 1)

    def test_spot_passes_require_the_exact_source_on_collection_and_resume(self) -> None:
        lost_log = 'fixture/test_one.py exit=0 seconds=3.50\n'
        for corrupt in ('request commit', 'attempt', 'commit', 'tree'):
            with self.subTest(corrupt=corrupt):
                fixture = self.retry_fixture()
                if corrupt == 'request commit':
                    module = fixture.repo / 'scripts/fixture/test_two.py'
                    _ = module.write_text(module.read_text() + '# Dirty fixture\n')
                    outcome, folders, _ = fixture.run_spot_route(1, lost_log=lost_log, first_fault='wrong commit')
                else:
                    outcome, folders, _ = fixture.run_spot_route(1, lost_log=lost_log,
                        crash_on_retry_save=True, corrupt_pass=corrupt)
                self.assertIsInstance(outcome, cloud_gate_run.CloudCompleted)
                _, fresh = folders
                request = cloud_gate.read(fresh / 'request.json')
                self.assertEqual(cloud_gate.kept_passes(request), {})
                self.assertEqual(len(cast(list[str], request['modules'])), 2)

    def test_spot_interruption_retries_the_next_zone_then_succeeds(self) -> None:
        self.assertGreater(cloud_gate.settings().whole('spot_interruption_retries'), 0)
        for interruptions, box_failures, log_error in ((1, 0, ''), (0, 1, ''), (0, 1, 'The log PUT timed out')):
            with self.subTest(interruptions=interruptions, box_failures=box_failures, log_error=log_error):
                fixture = self.retry_fixture() if box_failures else self
                outcome, folders, fakes = fixture.run_spot_route(
                    interruptions, box_failures=box_failures, log_error=log_error)
                self.assertIsInstance(outcome, cloud_gate_run.CloudCompleted)
                self.assertEqual(len(folders), 2)
                first = cloud_gate.read(folders[0] / 'launch.json')
                second = cloud_gate.read(folders[1] / 'launch.json')
                self.assertEqual(second['variants'], first['variants'])
                self.assertEqual(second['variant'], ledger.instant(first, 'variant') + 1)
                self.assertNotEqual(second['zone'], first['zone'])
                self.assertEqual(second['region'], first['region'])
                self.assertEqual(len({folder.name for folder in folders}), len(folders))
                self.assertNotEqual(fakes[0].launches[0]['ClientToken'], fakes[1].launches[0]['ClientToken'])
                self.assertEqual(fixture.fallback_rows(), [])
                if box_failures:
                    reason = 'The final log upload failed' if log_error else fakes[0].boot_error
                    self.assertEqual(cloud_gate.read(folders[0] / 'outcome.json'),
                                     {'status': 'box-failed', 'reason': reason})
                if fakes[0].boot_error:
                    calls = fakes[0].commands
                    self.assertEqual(sum('list-objects-v2' in call for call in calls), 1)
                    self.assertEqual([call[call.index('--key') + 1] for call in calls if 'get-object' in call],
                                     [f'artifacts/{folders[0].name}/{name}' for name in ('boot-error.json', 'gate.log')])
                    self.assertEqual((folders[0] / 'gate.log').read_text(), fakes[0].log)

    def test_a_box_after_a_spot_interruption_runs_only_the_modules_that_did_not_pass(self) -> None:
        one, two = (str(path.relative_to(self.repo)) for _, path in self.modules)
        cases = {'fixture/test_one.py exit=0 seconds=3.50\n': [two],
                 'fixture/test_one.py exit=1 seconds=3.50\nfixture/test_one.py exit=0 seconds=2.00\n': [one, two]}
        for lost_log, expected in cases.items():
            with self.subTest(lost_log=lost_log):
                fixture = self.retry_fixture()
                with mock.patch('builtins.print', wraps=print) as printed:
                    outcome, folders, _ = fixture.run_spot_route(1, lost_log=lost_log)
                assert isinstance(outcome, cloud_gate_run.CloudCompleted), outcome
                # bob, Dec 1 (List 1062): the log names the retry and the count of kept passes.
                self.assertIn(mock.call(f'AWS ended a box; its passes were kept: {2 - len(expected)} modules.',
                                        flush=True), printed.call_args_list)
                request = cloud_gate.read(folders[1] / 'request.json')
                self.assertEqual(request['modules'], expected)
                lost = list(ledger.rows(request, cloud_gate.LOST_BOXES))
                self.assertEqual([(box['attempt'], box['aws_ended']) for box in lost], [(folders[0].name, True)])
                self.assertGreater(ledger.instant(lost[0], 'launched_at'), 0)
                self.assertLessEqual(ledger.instant(lost[0], 'launched_at'), ledger.instant(lost[0], 'ended_at'))
                self.assertEqual(lost[0]['kept'], [{'module': one, 'seconds': 3.5}] if expected == [two] else [])
                self.assertEqual(cloud_gate.read(folders[1].parent / 'current.json')[cloud_gate.LOST_BOXES], lost)
                # The user, 11-30 (List 875): the Builds page shows the run time on each machine.
                self.assertEqual(cloud_gate.request_spot_retry(cloud_gate.read(folders[0] / 'request.json')),
                                 remote_use.NoSpotRetry())
                spot = cloud_gate.request_spot_retry(request)
                assert isinstance(spot, remote_use.SpotRetry), spot
                self.assertEqual(spot.lost, (remote_use.LostMachine(float(ledger.instant(lost[0], 'launched_at')),
                                                                    float(ledger.instant(lost[0], 'ended_at')), True),))
                self.assertGreaterEqual(spot.started_at, spot.lost[0].ended_at)
                self.assertEqual(sorted((job.module, job.returncode) for job in outcome.run.jobs),
                                 [('test_one.py', 0), ('test_two.py', 0)])
                self.assertTrue(outcome.run.passed)
                record = cast(dict[str, list[dict[str, str]]],
                              json.loads((fixture.root / 'remote-record.jsonl').read_text().splitlines()[-1]))
                self.assertEqual(sorted(module['module'] for module in record['modules']), ['test_one.py', 'test_two.py'])

    def test_a_saved_request_accepts_only_the_modules_with_verified_lost_passes(self) -> None:
        module = self.repo / 'scripts/fixture/test_two.py'
        _ = module.write_text(module.read_text() + '# Dirty fixture\n')
        _, folders, _ = self.run_spot_route(1, lost_log='fixture/test_one.py exit=0 seconds=3.50\n')
        first, second = folders
        tree, _ = cloud_gate_run.working_tree(self.repo)
        head = gate.checked_git(self.repo, 'rev-parse', 'HEAD')
        path = second / 'request.json'
        self.assertEqual(cloud_gate_run.read_saved_request(self.repo, path, head, tree, gate.ALL_MODULES)['modules'],
                         ['scripts/fixture/test_two.py'])
        source = cloud_gate.read(first / 'request.json')
        cloud_gate.save(first / 'request.json', {**source, 'tree': 'unrelated'})
        with self.assertRaises(cloud_gate_run.IncompatibleSavedGateRequest):
            _ = cloud_gate_run.read_saved_request(self.repo, path, head, tree, gate.ALL_MODULES)

    def test_spot_interruption_limit_records_one_final_fallback(self) -> None:
        retries = cloud_gate.settings().whole('spot_interruption_retries')
        expected = retries + 1
        outcome, folders, _ = self.run_spot_route(expected)
        self.assertIsInstance(outcome, cloud_gate.CloudDeclined)
        assert isinstance(outcome, cloud_gate.CloudDeclined)
        self.assertEqual(len(folders), expected)
        self.assertIn(f'Spot interruption on {expected} attempts', outcome.reason)
        rows = self.fallback_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['reason'], outcome.reason)
        launches = [cloud_gate.read(folder / 'launch.json') for folder in folders]
        self.assertEqual([row['variant'] for row in launches], list(range(expected)))
        if expected > 2:
            self.assertNotEqual(launches[1]['region'], launches[2]['region'])

        signed_url = 'https://fixture.invalid/gate.log?X-Amz-Signature=fixture'
        for log_error in ('', f'curl PUT timed out for {signed_url}'):
            with self.subTest(box_failures=2, log_error=log_error):
                fixture = self.retry_fixture()
                outcome, folders, fakes = fixture.run_spot_route(0, box_failures=2, log_error=log_error, crash_after=2)
                self.assertEqual(len(folders), 2)
                reason = 'The final log upload failed' if log_error else fakes[-1].boot_error
                fallback_reason = f'The box failure retry limit is reached: {reason}'
                self.assertEqual(outcome, cloud_gate_run.CloudMachineFailure(fallback_reason, 'aws_closed'))
                for folder in folders:
                    self.assertEqual(cloud_gate.read(folder / 'outcome.json'), {'status': 'box-failed', 'reason': reason})
                current = cloud_gate.read(folders[-1].parent / 'current.json')
                self.assertEqual(current['box_failures'], 2)
                self.assertEqual(current['spot_interruptions'], 0)
                rows = fixture.fallback_rows()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]['reason'], fallback_reason)
                self.assertNotIn(signed_url, (fixture.state / 'cloud-gate-launches.jsonl').read_text())
                service = mock.Mock(side_effect=AssertionError('The box failure retry limit is reached'))
                resumed = cloud_gate_run.run(fixture.repo, mode=gate.SuiteMode.GATE, full=True,
                    module_time_limit_s=cloud_gate.settings().number('module_time_limit_s'), service=service)
                self.assertEqual(resumed, outcome)
                service.assert_not_called()

    def test_spot_interruption_without_another_choice_falls_back(self) -> None:
        outcome, folders, _ = self.run_spot_route(1, one_choice=True)
        self.assertEqual(len(folders), 1)
        self.assertEqual(outcome, cloud_gate_run.CloudMachineFailure('Spot interruption on 1 attempts; No cloud capacity choice remains'))

    def test_zero_spot_retries_keeps_the_first_interruption_as_the_limit(self) -> None:
        path = self.root / 'cloud_gate.conf'
        _ = path.write_text(re.sub(r'(?m)^spot_interruption_retries=.*$', 'spot_interruption_retries=0', path.read_text()))
        expected = cloud_gate.settings().whole('spot_interruption_retries') + 1
        outcome, folders, _ = self.run_spot_route(expected)
        self.assertEqual(len(folders), expected)
        self.assertIsInstance(outcome, cloud_gate.CloudDeclined)
        assert isinstance(outcome, cloud_gate.CloudDeclined)
        self.assertIn(f'Spot interruption on {expected} attempts', outcome.reason)

        with self.subTest(box_failures=1, interruptions=1):
            fixture = self.retry_fixture()
            path = fixture.root / 'cloud_gate.conf'
            _ = path.write_text(re.sub(r'(?m)^spot_interruption_retries=.*$', 'spot_interruption_retries=0',
                                       path.read_text()))
            outcome, folders, _ = fixture.run_spot_route(1, box_failures=1)
            self.assertEqual(len(folders), 2)
            self.assertEqual(outcome, cloud_gate_run.CloudMachineFailure(
                'Spot interruption on 1 attempts; The Spot interruption retry limit is reached', 'aws_closed'))
            current = cloud_gate.read(folders[-1].parent / 'current.json')
            self.assertEqual(current['box_failures'], 1)
            self.assertEqual(current['spot_interruptions'], 1)
            # Each ended box gives the tooltip its start, its end and whether AWS ended it.
            lost = list(ledger.rows(current, cloud_gate.LOST_BOXES))
            self.assertEqual(sorted((box['attempt'], box['aws_ended']) for box in lost),
                             sorted([(folders[0].name, folders[0].name == current['counted_interruption']),
                                     (folders[1].name, folders[1].name == current['counted_interruption'])]))
            for box in lost:
                self.assertGreater(ledger.instant(box, 'launched_at'), 0)
                self.assertLessEqual(ledger.instant(box, 'launched_at'), ledger.instant(box, 'ended_at'))
                if box['aws_ended'] is False:
                    self.assertEqual(box['kept'], [])

    def test_spot_retry_checks_the_spend_limit_again(self) -> None:
        outcome, folders, fakes = self.run_spot_route(1, limit_after_first=True)
        self.assertEqual(len(folders), 2)
        self.assertEqual(outcome, cloud_gate_run.CloudMachineFailure('Spot interruption on 1 attempts; daily_limit'))
        self.assertEqual(fakes[1].launches, [])
        self.assertFalse((folders[1] / 'launch.json').exists())

    def test_switch_off_after_an_interruption_launches_no_new_box(self) -> None:
        for interruptions, box_failures in ((1, 0), (0, 1)):
            with self.subTest(interruptions=interruptions, box_failures=box_failures):
                fixture = self.retry_fixture() if box_failures else self
                outcome, folders, fakes = fixture.run_spot_route(interruptions, box_failures=box_failures,
                                                                 switch_off_after_first=True)
                self.assertEqual(len(folders), 1)
                self.assertEqual(len(fakes[0].launches), 1)
                self.assertIsInstance(outcome, cloud_gate.CloudDeclined)
                assert isinstance(outcome, cloud_gate.CloudDeclined)
                self.assertTrue(outcome.reason.endswith('cloud gates are off (check the switch and lane in build_targets.conf)'))

    def off_route_with_gate(self, start: str, service: mock.Mock) -> cloud_gate.CloudDeclined | cloud_gate_run.CloudCompleted:
        self.configure_disabled_gate_with_worker(start)
        return self.off_route(service)

    def configure_disabled_gate_with_worker(self, start: str) -> None:
        self.configure_targets('enabled.claude-aws=off')
        book = ledger.CostLedger(self.state)
        book.record_inventory(ledger.ResourceInventory(int(time.time()), (), 'fixture', builder_removed=True))
        self.assertIsInstance(book.reserve_gate(self.settings, ledger.GateReservation(
            'gate-worker', int(time.time()), int(time.time()) + 1200, Decimal('.8'), Decimal('.02'))), ledger.GateReserved)
        book.gate_owner('gate-worker', ledger.GateWorkerOwner(os.getpid(), start, str(self.root / 'gate-worker')))

    def off_route(self, service: mock.Mock) -> cloud_gate.CloudDeclined | cloud_gate_run.CloudCompleted:
        mode = gate.SuiteMode.GATE
        return cloud_gate_run.run_cloud(self.repo, mode=mode, full=False, module_time_limit_s=1800,
                                    service=service, attempt=cloud_gate_run.CloudAttempt(self.state, mode))

    def test_an_assigned_gate_reads_the_switch_in_the_queue_registry(self) -> None:
        # List 2576: a private config with AWS off cannot turn AWS off for a gate that the queue placed on AWS.
        live = self.root / 'live-config'
        live.mkdir()
        _ = (live / 'build_targets.conf').write_text(conf.path('build_targets').read_text())
        self.configure_targets('enabled.claude-aws=off')
        claim = placement.assigned_claim_reference(aws_gate_assignment().assignment)
        binding = gate_dispatch.GateDispatchBinding(claim, self.state / 'journal.json', self.state,
                                                    live / 'build_targets.conf', self.root / 'aws_target.conf')
        assigned = cloud_gate_run.AssignedCloudGate(binding, placement.ClaimHolderIdentity('fixture', 1, '1'))
        self.assertEqual(cloud_gate_run.attempt_launch_switch(assigned), AwsOn())
        self.assertEqual(cloud_gate_run.attempt_launch_switch(cloud_gate.UNASSIGNED_CLOUD_GATE),
                         CloudGateDisabled('enabled.claude-aws=off'))

    def test_switch_off_starts_no_reconcile_for_a_live_worker(self) -> None:
        identity = process_start(os.getpid())
        assert isinstance(identity, Started)
        service = mock.Mock(return_value=0)
        outcome = self.off_route_with_gate(identity.start, service)
        self.assertEqual(outcome, cloud_gate.CloudDeclined('cloud gates are off (check the switch and lane in build_targets.conf)', 'aws_closed'))
        service.assert_not_called()

    def test_switch_off_keeps_its_reason_when_the_reconcile_start_fails(self) -> None:
        refused = mock.Mock(side_effect=OSError('fixture service refusal'))
        with redirect_stderr(StringIO()) as error:
            outcomes = [self.off_route_with_gate('dead-worker-start', refused)]
            with mock.patch.object(ledger.CostLedger, 'read_open_gate_evidence',
                                   side_effect=ledger.LedgerUnavailable('fixture ledger fault')):
                outcomes.append(self.off_route(mock.Mock(return_value=0)))
        refused.assert_called_once()
        self.assertEqual(outcomes, [cloud_gate.CloudDeclined('cloud gates are off (check the switch and lane in build_targets.conf)', 'aws_closed')] * 2)
        self.assertEqual(error.getvalue().splitlines(), ['The cloud gate reconcile did not start: fixture service refusal',
                                                         'The cloud gate reconcile did not start: fixture ledger fault'])

    def test_switch_off_runs_only_the_reconcile_step_for_an_open_gate(self) -> None:
        service = mock.Mock(return_value=0)
        outcome = self.off_route_with_gate('dead-worker-start', service)
        self.assertEqual(outcome, cloud_gate.CloudDeclined('cloud gates are off (check the switch and lane in build_targets.conf)', 'aws_closed'))
        service.assert_called_once()
        command = cast(list[str], service.call_args.args[0])
        self.assertEqual(command[command.index('-m') + 1:command.index('-m') + 3], ['scripts.aws_target.cloud_gate', '--reconcile'])
        self.assertNotIn('--worker', command)
        self.assertNotIn('--sidecar', command)
        self.assertFalse(any(part.startswith('--property=ExecStopPost=') for part in command))

    def test_default_service_supplies_the_runtime_directory_for_sync_reconcile(self) -> None:
        self.configure_disabled_gate_with_worker('dead-worker-start')
        with (mock.patch.dict(os.environ),
              mock.patch.object(subprocess, 'call', return_value=0) as start,
              mock.patch.object(cloud_gate, 'AwsCli', side_effect=AssertionError('The session must not call AWS'))):
            _ = os.environ.pop('XDG_RUNTIME_DIR', None)
            outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=False, module_time_limit_s=1800)
            self.assertNotIn('XDG_RUNTIME_DIR', os.environ)

        self.assertEqual(outcome, cloud_gate.CloudDeclined('cloud gates are off (check the switch and lane in build_targets.conf)', 'aws_closed'))
        start.assert_called_once()
        command = cast(list[str], start.call_args.args[0])
        self.assertEqual(command[:2], ['systemd-run', '--user'])
        self.assertIn('--reconcile', command)
        self.assertIn('--wait', command)
        environment = cast(dict[str, str], start.call_args.kwargs.get('env', {}))
        self.assertEqual(environment.get('XDG_RUNTIME_DIR'), f'/run/user/{os.getuid()}')

    def test_short_fail_fast_result_records_one_failure_without_retry(self) -> None:
        token = gate.GATE_FAIL_FAST.set(True)
        self.addCleanup(gate.GATE_FAIL_FAST.reset, token)
        outcome, folders, fakes = self.run_spot_route(0, status=1)
        self.assertEqual(sum(len(fake.launches) for fake in fakes), 1)
        folder, = folders
        self.assertEqual(cloud_gate.read(folder / 'request.json')['modules'],
                         ['scripts/fixture/test_one.py', 'scripts/fixture/test_two.py'])
        assert isinstance(outcome, cloud_gate_run.CloudCompleted), outcome
        self.assertFalse(outcome.run.passed)
        self.assertEqual([(job.module, job.returncode) for job in outcome.run.jobs], [('test_one.py', 1)])
        record = cloud_gate.read(self.root / 'remote-record.jsonl')
        self.assertEqual(record['status'], 1)
        self.assertEqual([row['module'] for row in ledger.rows(record, 'modules')], ['test_one.py'])

    def test_normal_gate_failure_does_not_retry(self) -> None:
        outcome, folders, _ = self.run_spot_route(0, status=1)
        self.assertEqual(len(folders), 1)
        self.assertIsInstance(outcome, cloud_gate_run.CloudCompleted)
        assert isinstance(outcome, cloud_gate_run.CloudCompleted)
        self.assertFalse(outcome.run.passed)
        self.assertEqual(self.fallback_rows(), [])

    def test_spot_retry_budget_survives_a_crash_after_the_last_interruption(self) -> None:
        path = self.root / 'cloud_gate.conf'
        _ = path.write_text(re.sub(r'(?m)^spot_interruption_retries=.*$', 'spot_interruption_retries=1', path.read_text()))
        retries = cloud_gate.settings().whole('spot_interruption_retries')
        expected = retries + 1
        outcome, folders, _ = self.run_spot_route(expected, crash_after=expected)
        self.assertEqual([cloud_gate.read(folder / 'launch.json')['variant'] for folder in folders], list(range(expected)))
        self.assertIsInstance(outcome, cloud_gate.CloudDeclined)
        assert isinstance(outcome, cloud_gate.CloudDeclined)
        self.assertIn(f'Spot interruption on {expected} attempts', outcome.reason)
        self.assertEqual(self.fallback_rows()[-1]['reason'], outcome.reason)
        service = mock.Mock(side_effect=AssertionError('The retry budget is spent'))
        resumed = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=True,
            module_time_limit_s=cloud_gate.settings().number('module_time_limit_s'), service=service)
        self.assertEqual(resumed, outcome)
        service.assert_not_called()
        current = cloud_gate.read(folders[-1].parent / 'current.json')
        self.assertEqual(current['spot_interruptions'], expected)
        self.assertEqual(ledger.mapping(current['retry_launch'])['variant'], expected)

    def test_spot_retry_resumes_the_next_choice_after_the_first_interruption(self) -> None:
        path = self.root / 'cloud_gate.conf'
        _ = path.write_text(re.sub(r'(?m)^spot_interruption_retries=.*$', 'spot_interruption_retries=1', path.read_text()))
        expected = cloud_gate.settings().whole('spot_interruption_retries') + 1
        outcome, folders, _ = self.run_spot_route(expected, crash_after=1)
        self.assertEqual([cloud_gate.read(folder / 'launch.json')['variant'] for folder in folders], list(range(expected)))
        self.assertIsInstance(outcome, cloud_gate.CloudDeclined)
        assert isinstance(outcome, cloud_gate.CloudDeclined)
        self.assertIn(f'Spot interruption on {expected} attempts', outcome.reason)
        self.assertEqual(len(self.fallback_rows()), 1)

    def test_spot_retry_count_does_not_repeat_after_the_state_save(self) -> None:
        expected = cloud_gate.settings().whole('spot_interruption_retries') + 1
        outcome, folders, _ = self.run_spot_route(expected, crash_on_retry_save=True)
        self.assertEqual([cloud_gate.read(folder / 'launch.json')['variant'] for folder in folders], list(range(expected)))
        self.assertIsInstance(outcome, cloud_gate.CloudDeclined)
        assert isinstance(outcome, cloud_gate.CloudDeclined)
        self.assertIn(f'Spot interruption on {expected} attempts', outcome.reason)

    def test_spot_retry_checks_a_lower_limit_before_preparation_on_resume(self) -> None:
        path = self.root / 'cloud_gate.conf'
        _ = path.write_text(re.sub(r'(?m)^spot_interruption_retries=.*$', 'spot_interruption_retries=1', path.read_text()))
        interruptions = cloud_gate.settings().whole('spot_interruption_retries')
        outcome, folders, fakes = self.run_spot_route(interruptions, lower_limit_on_resume=True)
        self.assertEqual(cloud_gate.settings().whole('spot_interruption_retries'), interruptions - 1)
        self.assertEqual(len(folders), interruptions)
        self.assertEqual(sum(len(fake.launches) for fake in fakes), interruptions)
        self.assertEqual(outcome, cloud_gate_run.CloudMachineFailure(
            f'Spot interruption on {interruptions} attempts; The Spot interruption retry limit is reached', 'aws_closed'))
        current = cloud_gate.read(folders[0].parent / 'current.json')
        pending = folders[0].parent / ledger.text(current, 'attempt')
        self.assertNotEqual(pending, folders[0])
        self.assertFalse((pending / 'request.json').exists())
        self.assertFalse((pending / 'launch.json').exists())

    def test_missing_style_pin_refuses_the_request(self) -> None:
        (self.repo / 'config/style_reader.conf').unlink()
        _ = commit_repository(self.repo, 'Remove the pin')
        with self.assertRaisesRegex(cloud_gate_run.GateRequestRefused, style_tools.KEY):
            _ = cloud_gate_run.prepare_request(self.repo, self.root / 'attempt', gate.SuiteMode.GATE, 1800)

    def test_main_commit_needs_no_bundle(self) -> None:
        override_fixture_settings(self.root / 'cloud_gate.conf',
            'clone_url=https://example.invalid/fixture-source.git\n')
        folder = self.root / 'attempt'
        request = cloud_gate_run.prepare(self.repo, folder, gate.SuiteMode.GATE, 1800)
        self.assertEqual(request['tree'], gate.checked_git(self.repo, 'rev-parse', 'HEAD^{tree}'))
        self.assertEqual(request['commit'], gate.checked_git(self.repo, 'rev-parse', 'HEAD'))
        self.assertEqual(request['head'], request['commit'])
        self.assertEqual(request['origin_main'], request['commit'])
        self.assertEqual(request['clone_url'], 'https://example.invalid/fixture-source.git')
        self.assertEqual(request['source_key'], '')
        self.assertFalse((folder / 'source.bundle').exists())
        self.assertEqual(request['modules'], ['scripts/fixture/test_one.py', 'scripts/fixture/test_two.py'])

    def test_all_module_request_uses_its_tree_after_a_checkout_change(self) -> None:
        before = cloud_gate_run.working_tree(self.repo)
        first = self.modules[0][1]
        working_tree = cloud_gate_run.working_tree

        def change_after_tree_read(repo: Path) -> tuple[str, set[str]]:
            snapshot = working_tree(repo)
            first.unlink()
            return snapshot

        with (self.subTest('new request'),
              mock.patch.object(cloud_gate_run, 'working_tree', side_effect=change_after_tree_read)):
            request = cloud_gate_run.prepare_request(self.repo, self.root / 'attempt', gate.SuiteMode.GATE, 1800)
            self.assertFalse(first.exists())
            self.assertEqual(request['tree'], before[0])
            self.assertEqual(request['modules'], [str(path.relative_to(self.repo)) for _, path in self.modules])

        with self.subTest('saved result'):
            _ = gate.checked_git(self.repo, 'restore', str(first.relative_to(self.repo)))
            folder = self._unimported_gate()
            (self.state / 'gate-deployment.json').unlink()
            request = cloud_gate.read(folder / 'request.json')
            request['modules'] = [str(self.modules[1][1].relative_to(self.repo))]
            result = cloud_gate.read(folder / cloud_gate.RESULT_FILE)
            run = gate_box.decode_run(result['gate'])
            partial = replace(run, jobs=run.jobs[1:], executions=run.jobs[1:])
            result['gate'] = gate_box.encode_run(partial)
            result['record'] = gate_box.completion_record(
                partial, folder.name, ledger.text(request, 'commit'), before[0], 'fixture-guest', 0, 1, 'gate')
            cloud_gate.save(folder / 'request.json', request)
            cloud_gate.save(folder / cloud_gate.RESULT_FILE, result)
            service = mock.Mock(side_effect=AssertionError('A saved result needs no service'))
            with redirect_stdout(StringIO()):
                outcome = self._run_gate_for_resume(service)
            self.assertIsInstance(outcome, cloud_gate.CloudDeclined)
            self.assertFalse((folder / 'imported.json').exists())
            service.assert_not_called()

    def test_bundle_contains_only_the_commit_ahead_of_main(self) -> None:
        base = gate.checked_git(self.repo, 'rev-parse', 'refs/remotes/origin/main')
        _ = (self.repo / 'new-file').write_text('one new commit\n')
        _ = gate.checked_git(self.repo, 'add', 'new-file')
        _ = gate.checked_git(self.repo, 'commit', '-qm', 'New commit')
        folder = self.root / 'attempt'
        request = cloud_gate_run.prepare(self.repo, folder, gate.SuiteMode.GATE, 1800)
        bundle = folder / 'source.bundle'
        header = bundle.read_bytes().split(b'\n\n', 1)[0].decode()
        self.assertIn('-' + base + ' ', header)
        self.assertEqual(request['origin_main'], base)
        refs = gate.checked_git(self.repo, 'bundle', 'list-heads', str(bundle))
        self.assertEqual(refs.splitlines(), [str(request['commit']) + ' refs/cloud-gates/attempt'])
        pack = bundle.read_bytes().split(b'\n\n', 1)[1]
        indexed = subprocess.run(['git', '-C', str(self.repo), 'index-pack', '--stdin', '--fix-thin'],
            input=pack, check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        pack_hash = indexed.stdout.decode().split()[-1]
        objects = gate.checked_git(self.repo, 'verify-pack', '-v', str(self.repo / '.git/objects/pack' / ('pack-' + pack_hash + '.idx')))
        commits = [line.split()[0] for line in objects.splitlines() if len(line.split()) > 1 and line.split()[1] == 'commit']
        self.assertEqual(commits, [request['commit']])

    def test_snapshot_preserves_checkout_and_fetches_into_clone(self) -> None:
        _ = (self.repo / '.gitignore').write_text('ignored\n')
        _ = gate.checked_git(self.repo, 'add', '.gitignore')
        _ = gate.checked_git(self.repo, 'commit', '-qm', 'Ignore fixture output')
        _ = gate.checked_git(self.repo, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
        clone = self.root / 'clone'
        _ = gate.checked_git(self.repo, 'clone', '-q', str(self.repo), str(clone))
        _ = self.modules[0][1].write_text('tracked edit\n')
        _ = self.modules[1][1].write_text('staged edit\n')
        _ = gate.checked_git(self.repo, 'add', str(self.modules[1][1]))
        _ = (self.repo / 'untracked').write_text('untracked file\n')
        _ = (self.repo / 'ignored').write_text('ignored file\n')
        status = gate.checked_git(self.repo, 'status', '--porcelain')
        index = (self.repo / '.git/index').read_bytes()
        head = gate.checked_git(self.repo, 'rev-parse', 'HEAD')
        refs = gate.checked_git(self.repo, 'for-each-ref')
        folder = self.root / 'attempt'
        request = cloud_gate_run.prepare(self.repo, folder, gate.SuiteMode.GATE, 1800)
        commit = ledger.text(request, 'commit')
        self.assertNotEqual(commit, head)
        self.assertEqual(request['head'], head)
        self.assertEqual(request['tree'], gate.checked_git(self.repo, 'rev-parse', commit + '^{tree}'))
        self.assertEqual(gate.checked_git(self.repo, 'rev-parse', commit + '^'), head)
        for name, content in (('scripts/fixture/test_one.py', 'tracked edit'),
                              ('scripts/fixture/test_two.py', 'staged edit'), ('untracked', 'untracked file')):
            self.assertEqual(gate.checked_git(self.repo, 'show', commit + ':' + name), content)
        self.assertNotIn('ignored', gate.checked_git(self.repo, 'ls-tree', '--name-only', commit).splitlines())
        self.assertEqual(gate.checked_git(self.repo, 'status', '--porcelain'), status)
        self.assertEqual((self.repo / '.git/index').read_bytes(), index)
        self.assertEqual(gate.checked_git(self.repo, 'rev-parse', 'HEAD'), head)
        self.assertEqual(gate.checked_git(self.repo, 'for-each-ref'), refs)
        _ = gate.checked_git(clone, 'fetch', str(folder / 'source.bundle'), commit)
        _ = gate.checked_git(clone, 'checkout', '--detach', commit)
        self.assertEqual(gate.checked_git(clone, 'rev-parse', 'HEAD^{tree}'), request['tree'])
        self.assertEqual((clone / 'untracked').read_text(), 'untracked file\n')

    def test_request_includes_a_force_added_ignored_module(self) -> None:
        name = 'scripts/fixture/test_ignored.py'
        _ = (self.repo / '.git/info/exclude').write_text('/' + name + '\n')
        _ = (self.repo / name).write_text('import unittest\n')
        _ = gate.checked_git(self.repo, 'add', '-f', name)
        head = gate.checked_git(self.repo, 'rev-parse', 'HEAD')
        index = (self.repo / '.git/index').read_bytes()

        request = cloud_gate_run.prepare_request(self.repo, self.root / 'attempt', gate.SuiteMode.GATE, 1800)

        self.assertEqual(request['modules'], [name, 'scripts/fixture/test_one.py', 'scripts/fixture/test_two.py'])
        self.assertEqual(request['dirty_paths'], [name])
        self.assertEqual(gate.checked_git(self.repo, 'show', ledger.text(request, 'tree') + ':' + name),
                         'import unittest')
        self.assertEqual(gate.checked_git(self.repo, 'rev-parse', 'HEAD'), head)
        self.assertEqual((self.repo / '.git/index').read_bytes(), index)

    def test_request_names_type_dirs_only_when_the_gate_asks_for_a_type_check(self) -> None:
        with mock.patch.object(gate, 'type_checker_requirement', return_value='basedpyright==1.39.10'):
            plain = cloud_gate_run.prepare_request(self.repo, self.root / 'plain', gate.SuiteMode.GATE, 1800)
            typed = cloud_gate_run.prepare_request(self.repo, self.root / 'typed', gate.SuiteMode.GATE, 1800,
                                               type_dirs=('scripts',))
        with mock.patch.object(gate, 'type_checker_requirement', return_value=None):
            unread = cloud_gate_run.prepare_request(self.repo, self.root / 'unread', gate.SuiteMode.GATE, 1800,
                                                type_dirs=('scripts',))

        self.assertNotIn('type_dirs', plain)
        self.assertEqual(typed['type_dirs'], ['scripts'])
        self.assertEqual(typed['type_checker'], 'basedpyright==1.39.10')
        self.assertEqual(typed.keys() - {'type_dirs', 'type_checker'}, plain.keys())
        # Without natedev's type checker version, the box gets no type check and natedev runs it.
        self.assertEqual(unread.keys(), plain.keys())

    def test_only_a_gate_records_used_reads_and_only_before_the_first_green_one_of_the_day(self) -> None:
        with mock.patch.object(gate, 'used_reads_due', return_value=True), redirect_stdout(StringIO()) as output:
            due = cloud_gate_run.prepare_request(self.repo, self.root / 'due', gate.SuiteMode.GATE, 1800)
            targeted = cloud_gate_run.prepare_request(self.repo, self.root / 'targeted', gate.SuiteMode.TARGETED, 1800)
        with mock.patch.object(gate, 'used_reads_due', return_value=False):
            done = cloud_gate_run.prepare_request(self.repo, self.root / 'done', gate.SuiteMode.GATE, 1800)

        self.assertIs(due['record_used_reads'], True)
        self.assertEqual(output.getvalue(), 'used reads: this run records them (no green merge gate run yet today)\n')
        self.assertNotIn('record_used_reads', targeted)
        self.assertNotIn('record_used_reads', done)

    def test_working_tree_reads_a_same_size_edit_at_the_index_mtime(self) -> None:
        _ = gate.checked_git(self.repo, 'config', 'core.trustctime', 'false')
        source = self.repo / 'racy'
        _ = source.write_text('before\n')
        timestamp = 1_600_000_000_000_000_000
        os.utime(source, ns=(timestamp, timestamp))
        _ = gate.checked_git(self.repo, 'add', 'racy')
        _ = gate.checked_git(self.repo, 'commit', '-qm', 'Add the racy file')
        index = Path(gate.checked_git(self.repo, 'rev-parse', '--path-format=absolute', '--git-path', 'index'))
        os.utime(index, ns=(timestamp, timestamp))
        _ = source.write_text('edited\n')
        index_mtime = index.stat().st_mtime_ns
        os.utime(source, ns=(index_mtime, index_mtime))
        environment = {**os.environ, 'GIT_INDEX_FILE': str(self.root / 'expected-index')}
        for arguments in (('read-tree', 'HEAD'), ('add', '-A')):
            _ = subprocess.run(['git', *arguments], cwd=self.repo, env=environment,
                               check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        expected = subprocess.run(['git', 'write-tree'], cwd=self.repo, env=environment,
                                  check=True, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS).stdout.strip()
        self.assertNotEqual(expected, gate.checked_git(self.repo, 'rev-parse', 'HEAD^{tree}'))
        tree, dirty = cloud_gate_run.working_tree(self.repo)
        self.assertIn('racy', dirty)
        self.assertEqual(tree, expected)

    def test_working_tree_reads_edits_to_files_marked_to_skip(self) -> None:
        source = self.modules[0][1]
        name = str(source.relative_to(self.repo))
        head = gate.checked_git(self.repo, 'rev-parse', 'HEAD^{tree}')
        original = source.read_bytes()
        for flag in ('assume-unchanged', 'skip-worktree'):
            with self.subTest(flag=flag):
                _ = gate.checked_git(self.repo, 'update-index', '--' + flag, '--', name)
                _ = source.write_text('changed working contents\n')
                index = (self.repo / '.git/index').read_bytes()
                try:
                    tree, dirty = cloud_gate_run.working_tree(self.repo)
                    self.assertEqual(dirty, {name})
                    self.assertNotEqual(tree, head)
                    self.assertEqual(gate.checked_git(self.repo, 'show', tree + ':' + name),
                                     'changed working contents')
                    self.assertEqual((self.repo / '.git/index').read_bytes(), index)
                finally:
                    _ = source.write_bytes(original)
                    _ = gate.checked_git(self.repo, 'update-index', '--no-' + flag, '--', name)

    def test_targeted_selection_runs_locally_and_sends_only_selected_paths(self) -> None:
        for dirty, paths, later in ((False, ('test_one.py',), ''), (True, ('test_one.py',), ''),
                                    (False, ('test_two.py',), ''), (True, (), ''),
                                    (False, ('test_one.py',), 'edit'), (False, ('test_one.py',), 'commit')):
            selection = affected_modules.AffectedSelection(
                affected_modules.CertifiedBase('base', '2026-01-15T00:00:00+00:00'),
                ('scripts/fixture/test_one.py',), tuple(self.repo / 'scripts/fixture' / name for name in paths))
            with self.subTest(dirty=dirty, paths=paths, later=later):
                _ = gate.checked_git(self.repo, 'reset', '--hard', 'HEAD')
                if dirty:
                    _ = self.modules[0][1].write_text('import os\n')
                expected_tree = gate.clean_test_tree(self.repo)
                with (mock.patch.object(gate.PassedTreeLedger, 'certified_base', autospec=True,
                                        return_value=selection.base) as certified,
                      mock.patch.object(gate, 'select_affected', return_value=selection) as select,
                      redirect_stdout(StringIO())):
                    chosen, book = gate.select_targeted_modules(self.repo, expected_tree, self.modules)
                    self.assertEqual(book.tree, expected_tree)
                    self.assertIsInstance(chosen, affected_modules.AffectedSelection)
                    assert isinstance(chosen, affected_modules.AffectedSelection)
                    selected = gate.TreeSelection(tuple(str(path.relative_to(self.repo)) for path in chosen.modules),
                                                  cloud_gate_run.working_tree(self.repo)[0])
                    self.assertEqual(select.call_count, 1)
                    if later:
                        _ = self.modules[1][1].write_text('import sys\n')
                        if later == 'commit':
                            _ = gate.checked_git(self.repo, 'add', '.')
                            _ = gate.checked_git(self.repo, 'commit', '-qm', 'Change the selected tree')
                        folder = self.root / ('refused-' + later)
                        with (mock.patch.object(cloud_gate, 'save') as save,
                              mock.patch.object(gate, 'checked_git', wraps=gate.checked_git) as git):
                            with self.assertRaisesRegex(GateRefused, 'The checkout changed after the test selection'):
                                _ = cloud_gate_run.prepare(self.repo, folder, gate.SuiteMode.TARGETED, 1800,
                                                       selected=selected)
                        save.assert_not_called()
                        self.assertFalse((folder / 'request.json').exists())
                        self.assertFalse(any('bundle' in call.args for call in git.call_args_list))
                        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
                        with mock.patch.object(cloud_gate_run, 'run_service', side_effect=AssertionError('No service may start')) as service:
                            outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.TARGETED, full=False,
                                                     module_time_limit_s=1800, selected=selected)
                        self.assertEqual(outcome, cloud_gate.CloudDeclined('The checkout changed after the test selection'))
                        service.assert_not_called()
                        continue
                    request = cloud_gate_run.prepare(self.repo, self.root / 'attempt', gate.SuiteMode.TARGETED, 1800,
                                                selected=selected)
                    self.assertEqual(select.call_count, 1)
                self.assertEqual(select.call_args.args[0], self.repo)
                self.assertEqual(select.call_args.args[3], affected_modules.dirty_paths(self.repo))
                self.assertEqual(cast(gate.PassedTreeLedger, certified.call_args.args[0]).tree, expected_tree)
                self.assertEqual(request['modules'], ['scripts/fixture/' + name for name in paths])

    def test_retry_uses_a_new_attempt_when_the_booking_closed_without_an_outcome(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        folders: list[Path] = []
        book = ledger.CostLedger(self.state)
        now = int(time.time())
        book.record_inventory(ledger.ResourceInventory(now, (ledger.PricedResource('fixture', Decimal(0)),), 'fixture'))
        book.observe(ledger.InstanceObservation(now, 'stopped', 'fixture'))
        def service(command: Sequence[str]) -> int:
            folder = Path(command[command.index('--worker') + 1])
            folders.append(folder)
            request = cloud_gate.read(folder / 'request.json')
            _ = book.reserve_gate(self.settings, ledger.GateReservation(
                folder.name, now, ledger.instant(request, 'expires'), Decimal('.8'), Decimal('.02')))
            book.resolve_gate(folder.name, ledger.GateAbsent(now))
            return 0
        for _ in range(2):
            _ = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=False,
                               module_time_limit_s=1800, service=service)
        self.assertNotEqual(folders[0], folders[1])
        self.assertFalse(any((folder / 'outcome.json').exists() for folder in folders))

    def _run_gate_for_resume(self, service: Callable[[Sequence[str]], int]) -> cloud_gate.CloudDeclined | cloud_gate_run.CloudCompleted:
        with mock.patch.object(cloud_gate, 'AwsCli', side_effect=AssertionError('The controller must not call AWS')):
            return cloud_gate_run.run_cloud(self.repo, mode=gate.SuiteMode.GATE, full=False,
                module_time_limit_s=1800, service=service, attempt=cloud_gate_run.CloudAttempt(self.state, gate.SuiteMode.GATE))

    def _finish_gate_for_resume(self, command: Sequence[str], *, status: int = 0) -> int:
        folder = Path(command[command.index('--worker') + 1])
        request = cloud_gate.read(folder / 'request.json')
        jobs = tuple(gate.GateJobResult(suite, path.name, status, 1, '') for suite, path in self.modules)
        run = gate.GateRun(jobs, 1, 1, executions=jobs)
        result = {key: request[key] for key in ('attempt', 'commit', 'tree')}
        result.update(host='fixture-guest', verdict='pass' if run.passed else 'fail', gate=gate_box.encode_run(run),
            record=gate_box.completion_record(run, folder.name, ledger.text(request, 'commit'),
                ledger.text(request, 'tree'), 'fixture-guest', 0, 1, 'gate'))
        book = ledger.CostLedger(self.state)
        now = int(time.time())
        booked = book.reserve_gate(self.settings, ledger.GateReservation(
            folder.name, now, ledger.instant(request, 'expires'), Decimal('.8'), Decimal('.02')))
        self.assertIsInstance(booked, ledger.GateReserved)
        book.resolve_gate(folder.name, ledger.GateTerminated(now, 'fixture-guest'))
        cloud_gate.save(folder / cloud_gate.RESULT_FILE, result)
        _ = (folder / 'gate.log').write_text('fixture gate log\n')
        cloud_gate.save(folder / 'outcome.json', {'status': 'complete', 'result_file': cloud_gate.RESULT_FILE})
        return 0

    def _prepare_resume_gate(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        book = ledger.CostLedger(self.state)
        now = int(time.time())
        book.record_inventory(ledger.ResourceInventory(now, (), 'fixture', builder_removed=True))

    def _unimported_gate(self, *, status: int = 0) -> Path:
        self._prepare_resume_gate()

        def interrupt_after_completion(command: Sequence[str]) -> int:
            _ = self._finish_gate_for_resume(command, status=status)
            raise SystemExit('fixture controller crash')

        with self.assertRaisesRegex(SystemExit, 'fixture controller crash'):
            _ = self._run_gate_for_resume(interrupt_after_completion)
        root = Path(gate.checked_git(self.repo, 'rev-parse', '--path-format=absolute', '--git-path', 'cloud-gates'))
        return root / ledger.text(cloud_gate.read(root / 'current.json'), 'attempt')

    def test_incompatible_pending_gate_settles_before_a_new_attempt_runs(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        root = Path(gate.checked_git(self.repo, 'rev-parse', '--path-format=absolute', '--git-path', 'cloud-gates'))
        current = root / 'current.json'
        book = ledger.CostLedger(self.state)
        now = int(time.time())
        book.record_inventory(ledger.ResourceInventory(now, (), 'fixture', builder_removed=True))
        fake = FakeGateAws()
        api = AwsCli('fixture-scaler', 'us-east-2', 1, execute=fake)
        events: list[tuple[str, Path]] = []
        cleanup_result = 'open'
        invocation = 'a' * 32

        def leave_incompatible_request(command: Sequence[str]) -> int:
            folder = Path(command[command.index('--worker') + 1])
            request = cloud_gate.read(folder / 'request.json')
            request['modules'] = ['scripts/fixture/test_one.py']
            cloud_gate.save(folder / 'request.json', request)
            self.assertIsInstance(book.reserve_gate(self.settings, ledger.GateReservation(
                folder.name, now, ledger.instant(request, 'expires'), Decimal('.8'), Decimal('.02'))), ledger.GateReserved)
            book.resolve_gate(folder.name, ledger.GateRunning('i-fixture'), instance_type='m7a.8xlarge')
            return 0

        with redirect_stdout(StringIO()):
            self.assertIsInstance(self._run_gate_for_resume(leave_incompatible_request), cloud_gate.CloudDeclined)
        old = root / ledger.text(cloud_gate.read(current), 'attempt')

        def settle_or_run(command: Sequence[str]) -> int:
            if '--cleanup' in command:
                folder = Path(command[command.index('--cleanup') + 1])
                events.append(('settle', folder))
                self.assertEqual(folder, old)
                self.assertIn('--unit=cloud-gate-' + old.name, command)
                self.assertFalse(any(argument.startswith('--property=ExecStopPost=') for argument in command))
                self.assertEqual(cloud_gate.read(current)['attempt'], old.name)
                if cleanup_result == 'open':
                    return 0
                if cleanup_result == 'no receipt':
                    environment = service_environment(command)
                    with mock.patch.dict(os.environ, {**environment, 'INVOCATION_ID': invocation}):
                        self.assertTrue(process_stop.start_gate_controller())
                    return 1
                worker = cloud_gate.GateWorker(api, book, self.settings, folder / 'reservation.cgroup',
                                               clock=lambda: now)
                return int(not cloud_gate.cleanup_folder(folder, worker))
            folder = Path(command[command.index('--worker') + 1])
            events.append(('run', folder))
            rows = book.read_snapshot().gate_reservations
            self.assertIsInstance(next(row.state for row in rows if row.attempt == old.name), ledger.GateTerminated)
            return self._finish_gate_for_resume(command)

        with (mock.patch.object(cloud_gate, 'AwsCli', side_effect=AssertionError('The controller must not call AWS')),
              redirect_stdout(StringIO())):
            for cleanup_result in ('open', 'no receipt'):
                errors = StringIO()
                with self.subTest(cleanup=cleanup_result), redirect_stderr(errors):
                    outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=False,
                                             module_time_limit_s=1800, service=settle_or_run)
                    self.assertEqual(outcome, cloud_gate.CloudDeclined('The incompatible cloud attempt has not ended'))
                    self.assertEqual(cloud_gate.read(current)['attempt'], old.name)
                    self.assertEqual(events, [('settle', old)])
                    self.assertEqual(self.fallback_rows()[-1]['attempt'], old.name)
                    if cleanup_result == 'no receipt':
                        self.assertIn(f'Its cause is in the cleanup log: {cloud_gate_run.gate_unit(old)}.', errors.getvalue())
                        self.assertNotIn('ExecStopPost', errors.getvalue())
                events.clear()
            cleanup_result = 'confirmed'
            outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=False,
                                     module_time_limit_s=1800, service=settle_or_run)
        self.assertIsInstance(outcome, cloud_gate_run.CloudCompleted)
        new = root / ledger.text(cloud_gate.read(current), 'attempt')
        self.assertNotEqual(new, old)
        self.assertEqual(events, [('settle', old), ('run', new)])
        self.assertEqual(fake.terminated_instances, {'i-fixture'})
        self.assertTrue((old / 'request.json').is_file())

    def test_import_saved_dry_run_writes_nothing(self) -> None:
        folder = self._unimported_gate(status=1)
        commit = ledger.text(cloud_gate.read(folder / 'request.json'), 'commit')
        before = {file.name: file.read_bytes() for file in folder.iterdir() if file.is_file()}
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(cloud_gate_run.main(['--import-saved', '--dry-run', str(folder)]), 0)
        self.assertEqual(output.getvalue(), f'would import {folder.name} gate fail {commit[:12]}\n')
        self.assertEqual({file.name: file.read_bytes() for file in folder.iterdir() if file.is_file()}, before)
        self.assertFalse((folder / 'imported.json').exists())
        self.assertEqual(list(store.locked_rows(store.host_file('aws', 0))), [])

    def test_import_saved_calls_the_writer_once_without_checking_head(self) -> None:
        folder = self._unimported_gate()
        self.add_launch_inputs(folder)
        arguments = ['--import-saved', str(folder)]
        with (mock.patch.object(gate, 'checked_git', side_effect=AssertionError('No checkout check')),
              mock.patch.object(cloud_gate_run, 'import_record', wraps=cloud_gate_run.import_record) as writer,
              redirect_stdout(StringIO()) as output):
            self.assertEqual(cloud_gate_run.main(arguments), 0)
            marker = folder / 'imported.json'
            stamp = marker.stat()
            self.assertEqual(cloud_gate_run.main(arguments), 0)
            self.assertEqual(marker.stat().st_mtime_ns, stamp.st_mtime_ns)
        writer.assert_called_once()
        self.assertEqual(output.getvalue(), f'imported {folder.name}\nskipped {folder.name} already imported\n')
        self.assertEqual(cloud_gate.read(marker)['id'], 'gate-' + folder.name)
        self.assertEqual([row['id'] for row in store.locked_rows(store.host_file('aws', 0))], ['gate-' + folder.name])
        self.check_launch_inputs(folder, present=True)

    def test_import_saved_skips_incomplete_and_missing_folders_then_continues(self) -> None:
        folder = self._unimported_gate()
        incomplete = self.root / 'incomplete'
        incomplete.mkdir()
        cloud_gate.save(incomplete / 'outcome.json', {'status': 'interrupted'})
        with redirect_stderr(StringIO()) as errors, redirect_stdout(StringIO()) as output:
            status = cloud_gate_run.main(['--import-saved', str(incomplete), str(self.root / 'missing'), str(folder)])
        self.assertEqual(status, 1)
        self.assertIn('skipped incomplete outcome is not complete', errors.getvalue())
        self.assertIn('skipped missing', errors.getvalue())
        self.assertFalse((incomplete / 'imported.json').exists())
        self.assertEqual(output.getvalue(), f'imported {folder.name}\n')
        self.assertEqual([row['id'] for row in store.locked_rows(store.host_file('aws', 0))], ['gate-' + folder.name])

    def test_import_saved_refuses_parts_plans_and_mismatched_results(self) -> None:
        folder = self._unimported_gate()
        request = cloud_gate.read(folder / 'request.json')
        for change in ({'deadline_part': True}, {'split': True}, {'tree': 'wrong'}):
            with self.subTest(change=change), redirect_stderr(StringIO()) as errors:
                cloud_gate.save(folder / 'request.json', {**request, **change})
                self.assertEqual(cloud_gate_run.main(['--import-saved', str(folder)]), 1)
                self.assertIn(f'skipped {folder.name}', errors.getvalue())
                self.assertFalse((folder / 'imported.json').exists())
        self.assertEqual(list(store.locked_rows(store.host_file('aws', 0))), [])

    def test_import_saved_guest_error_writes_only_the_marker(self) -> None:
        folder = self._unimported_gate()
        result = cloud_gate.read(folder / cloud_gate.RESULT_FILE)
        result.update(verdict='error', error='guest failure')
        cloud_gate.save(folder / cloud_gate.RESULT_FILE, result)
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(cloud_gate_run.main(['--import-saved', str(folder)]), 0)
        self.assertEqual(output.getvalue(), f'imported {folder.name}\n')
        self.assertEqual(cloud_gate.read(folder / 'imported.json'), {'id': 'gate-' + folder.name})
        self.assertEqual(list(store.locked_rows(store.host_file('aws', 0))), [])

    def test_shell_resume_uses_the_saved_selection_after_current_changes(self) -> None:
        folder = self._unimported_gate(status=1)
        self.add_launch_inputs(folder)
        kept = set(folder.iterdir()).difference(self.launch_inputs(folder), {folder / cloud_gate.RESULT_FILE})
        current = folder.parent / 'current.json'
        tree = ledger.text(cloud_gate.read(current), 'tree')
        selected = gate.TreeSelection(('scripts/fixture/test_one.py',), tree)
        cloud_gate.save(current, {**cloud_gate.read(current), 'attempt': uuid4().hex,
                                  'modules': list(selected.paths), 'selection_tree': tree})
        record = folder / 'fixture.controller'
        service = mock.Mock(side_effect=AssertionError('The saved gate needs no second box'))
        with (mock.patch.dict(os.environ, {waits.WAIT_RESUME_ENV: str(record), waits.WAIT_END_ENV: 'ended'}),
              mock.patch.object(process_stop.GateController, 'resume') as resume,
              redirect_stdout(StringIO())):
            outcome = cloud_gate_run.run_cloud(self.repo, mode=gate.SuiteMode.GATE, full=False,
                module_time_limit_s=1800, service=service, selected=selected,
                attempt=cloud_gate_run.CloudAttempt(self.state, gate.SuiteMode.GATE))
            self.assertNotIn(waits.WAIT_RESUME_ENV, os.environ)
        resume.assert_called_once_with(record)
        service.assert_not_called()
        assert isinstance(outcome, cloud_gate_run.CloudCompleted)
        self.assertFalse(outcome.run.passed)
        self.assertEqual([(job.module, job.returncode) for job in outcome.run.executions],
                         [('test_one.py', 1), ('test_two.py', 1)])
        self.assertEqual(cloud_gate.read(folder / 'imported.json')['id'], 'gate-' + folder.name)
        self.assertEqual([row['id'] for row in store.locked_rows(store.host_file('aws', 0))], ['gate-' + folder.name])
        self.check_launch_inputs(folder, present=False)
        self.assertEqual(set(folder.iterdir()), kept | {folder / 'imported.json', folder / 'import-boundary.json'})

    def test_complete_gate_without_a_current_pointer_imports_once(self) -> None:
        folder = self._unimported_gate()
        self.add_launch_inputs(folder)
        record = self.root / 'other' / 'fixture.controller'
        (folder.parent / 'current.json').unlink()
        service = mock.Mock(side_effect=AssertionError('The completed gate needs no second box'))
        with (mock.patch.dict(os.environ, {waits.WAIT_RESUME_ENV: str(record), waits.WAIT_END_ENV: 'ended'}),
              mock.patch.object(cloud_gate_run, 'import_record', wraps=cloud_gate_run.import_record) as writer,
              redirect_stdout(StringIO())):
            outcome = self._run_gate_for_resume(service)
            self.assertEqual(os.environ[waits.WAIT_RESUME_ENV], str(record))
        self.check_launch_inputs(folder, present=True)
        assert isinstance(outcome, cloud_gate_run.CloudCompleted)
        self.assertTrue(outcome.run.passed)
        service.assert_not_called()
        writer.assert_called_once()
        self.assertEqual(cloud_gate.read(folder / 'imported.json')['id'], 'gate-' + folder.name)
        self.assertEqual([row['id'] for row in store.locked_rows(store.host_file('aws', 0))], ['gate-' + folder.name])

    def test_shell_resume_starts_a_new_attempt_after_a_tree_change(self) -> None:
        folder = self._unimported_gate()
        _ = (self.repo / 'scripts/fixture/test_one.py').write_text('# New tree\n')
        service = mock.Mock(wraps=self._finish_gate_for_resume)
        with (mock.patch.dict(os.environ, {waits.WAIT_RESUME_ENV: str(folder / 'fixture.controller')}),
              redirect_stdout(StringIO())):
            outcome = self._run_gate_for_resume(service)
        service.assert_called_once()
        self.assertIsInstance(outcome, cloud_gate_run.CloudCompleted)
        current = cloud_gate.read(folder.parent / 'current.json')
        self.assertNotEqual(current['attempt'], folder.name)
        self.assertFalse((folder / 'imported.json').exists())
        self.assertEqual([row['id'] for row in store.locked_rows(store.host_file('aws', 0))],
                         ['gate-' + ledger.text(current, 'attempt')])

    def test_assigned_gate_resumes_from_an_older_attempt(self) -> None:
        self.configure_targets('targets=natedev,claude-aws\nkind.claude-aws=scaler\nsettings.claude-aws=cloud_gate.conf\nenabled.claude-aws=on')
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        ledger.CostLedger(self.state).record_inventory(
            ledger.ResourceInventory(int(time.time()), (), 'fixture', builder_removed=True))
        claim = placement.ProviderClaimReference('scaler', 'claude-aws', WHOLE_MAC, 'first', 'episode', 'first')
        binding = gate_dispatch.GateDispatchBinding(claim, self.root / 'first.json', self.state,
                                                   self.root / 'build_targets.conf', self.settings)
        holder = placement.ClaimHolderIdentity(store.host_name(), os.getpid(), 'fixture')
        dispatch = cloud_gate_run.AssignedCloudGate(binding, holder)
        dispatch.journal.begin(binding, holder)

        def stop(command: Sequence[str]) -> int:
            _ = self._finish_gate_for_resume(command)
            raise SystemExit('fixture controller crash')

        def run(service: Callable[[Sequence[str]], int]) -> cloud_gate.CloudDeclined | cloud_gate_run.CloudCompleted:
            return cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=False,
                                      module_time_limit_s=1800, dispatch=dispatch, service=service)

        with self.assertRaisesRegex(SystemExit, 'fixture controller crash'):
            _ = run(stop)
        folder, = dispatch.journal.read().folders
        self.add_launch_inputs(folder)
        self.assertFalse((folder / 'imported.json').exists())
        current = folder.parent / 'first.json'
        later = uuid4().hex
        cloud_gate.save(current, {**cloud_gate.read(current), 'attempt': later})
        service = mock.Mock(side_effect=AssertionError('A completed gate needs no service'))
        with redirect_stdout(StringIO()):
            outcome = run(service)
        service.assert_not_called()
        assert isinstance(outcome, cloud_gate_run.CloudCompleted)
        saved = cloud_gate.read(current)
        self.assertEqual(saved['attempt'], later)
        self.assertNotIn('result', saved)
        kept = ledger.text(cloud_gate.read(folder / 'imported.json'), 'result')
        self.assertEqual(saved['result_file'], str((store.root() / kept).absolute()))
        state = cloud_gate_run.AwsGateRequestWait('first', dispatch.journal.path, current)
        with redirect_stdout(StringIO()):
            self.assertEqual(cloud_gate_run.wait_for_aws_gate_result(state, service, 0, 0), outcome)
        self.check_launch_inputs(folder, present=True)

    def test_complete_unimported_gate_resumes_without_a_service(self) -> None:
        folder = self._unimported_gate(status=1)
        self.add_launch_inputs(folder)
        (self.state / 'gate-deployment.json').unlink()
        service = mock.Mock(side_effect=AssertionError('A completed gate needs no service'))
        with (mock.patch.object(cloud_gate, 'controller_service_command',
                                side_effect=AssertionError('A completed gate needs no command')),
              mock.patch.object(queue_place, 'release_place', wraps=queue_place.release_place) as release,
              redirect_stdout(StringIO()) as output):
            outcome = self._run_gate_for_resume(service)

        assert isinstance(outcome, cloud_gate_run.CloudCompleted)
        self.assertFalse(outcome.run.passed)
        self.assertIn('fixture gate log', output.getvalue())
        service.assert_not_called()
        self.assertEqual(release.call_args.args[1], 1)
        self.assertTrue(self.admission.callers_released())
        self.assertEqual([path for path in folder.parent.iterdir() if path.is_dir()], [folder])
        self.assertEqual([row['id'] for row in store.locked_rows(store.host_file('aws', 0))], ['gate-' + folder.name])
        self.assertEqual(cloud_gate.read(folder / 'imported.json')['id'], 'gate-' + folder.name)
        self.check_launch_inputs(folder, present=True)

    def test_all_module_gate_refuses_a_saved_result_for_a_transient_tree(self) -> None:
        changed = self.repo / 'transient.txt'
        _ = changed.write_text('temporary checkout change\n')
        folder = self._unimported_gate()
        changed.unlink()
        (self.state / 'gate-deployment.json').unlink()
        service = mock.Mock(side_effect=AssertionError('A saved result needs no service'))
        def saved_route(*_arguments: object, **_options: object) -> gate.GateRun:
            outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=False,
                                     module_time_limit_s=1800, service=service)
            if isinstance(outcome, cloud_gate.CloudDeclined):
                raise GateTookNoRun(outcome.reason)
            return outcome.run

        def route_changed_tree(*arguments: object, **options: object) -> gate.GateRun:
            _ = changed.write_text('temporary checkout change\n')
            try:
                return saved_route(*arguments, **options)
            finally:
                changed.unlink()

        with (mock.patch.object(cloud_gate_run, 'route', side_effect=route_changed_tree),
              mock.patch.object(gate, 'run_suites') as local,
              self.assertRaisesRegex(GateTookNoRun, 'The checkout changed after the test selection')):
            _ = gate.run_gate_suites(self.repo, target=aws_gate_assignment())
        local.assert_not_called()
        self.assertFalse((folder / 'imported.json').exists())

        _ = changed.write_text('temporary checkout change\n')
        with mock.patch.object(cloud_gate_run, 'route', side_effect=saved_route), redirect_stdout(StringIO()):
            run = gate.run_gate_suites(self.repo, target=aws_gate_assignment())
        self.assertTrue(run.passed)
        service.assert_not_called()
        self.assertTrue((folder / 'imported.json').is_file())

    def test_cloud_routes_finalize_the_gate_once(self) -> None:
        folder = self._unimported_gate()
        finish = mock.Mock(side_effect=self._finish_gate_for_resume)

        def route(*_arguments: object, **_options: object) -> gate.GateRun:
            outcome = self._run_gate_for_resume(finish)
            assert isinstance(outcome, cloud_gate_run.CloudCompleted)
            return outcome.run

        for expected_service_calls in (0, 1):
            finish.reset_mock()
            with (self.subTest(expected_service_calls=expected_service_calls), redirect_stdout(StringIO()),
                  mock.patch.object(cloud_gate_run, 'route', side_effect=route),
                  mock.patch.object(gate, 'run_suites') as local,
                  mock.patch.object(gate, 'finalize_gate', wraps=gate.finalize_gate) as finalize):
                run = gate.run_gate_suites(self.repo, target=aws_gate_assignment())
                self.assertTrue(run.passed)
                self.assertTrue((folder / 'imported.json').is_file())
                self.assertEqual(finish.call_count, expected_service_calls)
                local.assert_not_called()
                finalize.assert_called_once()
                self.assertIs(run, cast(object, finalize.call_args.args[-1]))

    def test_input_removal_error_keeps_the_verdict_and_removes_the_other_inputs(self) -> None:
        self._prepare_resume_gate()

        def finish(command: Sequence[str]) -> int:
            folder = Path(command[command.index('--worker') + 1])
            (folder / 'guest.py').mkdir()
            self.add_launch_inputs(folder)
            return self._finish_gate_for_resume(command)

        with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
            outcome = self._run_gate_for_resume(finish)
        root = Path(gate.checked_git(self.repo, 'rev-parse', '--path-format=absolute', '--git-path', 'cloud-gates'))
        folder = root / ledger.text(cloud_gate.read(root / 'current.json'), 'attempt')
        blocked = folder / 'guest.py'
        assert isinstance(outcome, cloud_gate_run.CloudCompleted)
        self.assertTrue(outcome.run.passed)
        self.assertIn(str(blocked), errors.getvalue())
        self.assertTrue(blocked.is_dir())
        self.assertFalse((folder / 'source.bundle').exists())
        self.assertFalse((folder / 'module_seconds.json').exists())

    def test_complete_imported_gate_starts_a_new_attempt(self) -> None:
        _ = gate.checked_git(self.repo, 'commit', '--allow-empty', '-qm', 'Fixture ahead of main')
        self._prepare_resume_gate()
        root = Path(gate.checked_git(self.repo, 'rev-parse', '--path-format=absolute', '--git-path', 'cloud-gates'))
        other = root / uuid4().hex
        other.mkdir(parents=True)
        self.add_launch_inputs(other)
        before: set[Path] = set()

        def finish_first_attempt(command: Sequence[str]) -> int:
            folder = Path(command[command.index('--worker') + 1])
            self.add_launch_inputs(folder)
            (folder / 'cargo').mkdir()
            for name in ('launch.json', gate_source.SOURCE_ARCHIVE, 'cargo/guest.py', 'guest.py.old'):
                _ = (folder / name).write_text('{}')
            return self._finish_gate_for_resume(command)

        import_record = cloud_gate_run.import_record

        def record_inputs(folder: Path, row: dict[str, object]) -> cloud_gate_run.ClaimResultLocation:
            before.update(folder.iterdir())
            return import_record(folder, row)

        with mock.patch.object(cloud_gate_run, 'import_record', record_inputs), redirect_stdout(StringIO()):
            original = self._run_gate_for_resume(finish_first_attempt)
        folder = root / ledger.text(cloud_gate.read(root / 'current.json'), 'attempt')
        self.assertIsInstance(original, cloud_gate_run.CloudCompleted)
        self.assertFalse((folder / cloud_gate.RESULT_FILE).exists())
        self.check_launch_inputs(folder, present=False)
        self.check_launch_inputs(other, present=True)
        kept = before.difference(self.launch_inputs(folder), {folder / cloud_gate.RESULT_FILE})
        # The queue removes its own reservation files when the run ends.
        self.assertEqual({path for path in folder.iterdir() if not path.name.startswith('reservation.')},
                         {path for path in kept if not path.name.startswith('reservation.')}
                         | {folder / 'imported.json', folder / 'import-boundary.json'})
        self.assertTrue((folder / 'cargo/guest.py').is_file())

        def finish_new_attempt(command: Sequence[str]) -> int:
            fresh = Path(command[command.index('--worker') + 1])
            self.assertNotEqual(fresh, folder)
            self.assertTrue((fresh / 'source.bundle').is_file())
            return self._finish_gate_for_resume(command)

        with redirect_stdout(StringIO()):
            outcome = self._run_gate_for_resume(finish_new_attempt)

        self.assertIsInstance(outcome, cloud_gate_run.CloudCompleted)
        current = cloud_gate.read(folder.parent / 'current.json')
        self.assertNotEqual(current['attempt'], folder.name)
        self.assertEqual([row['id'] for row in store.locked_rows(store.host_file('aws', 0))],
                         ['gate-' + folder.name, 'gate-' + ledger.text(current, 'attempt')])

    def test_complete_gate_for_a_different_tree_starts_a_new_attempt(self) -> None:
        folder = self._unimported_gate()
        request = cloud_gate.read(folder / 'request.json')
        result = cloud_gate.read(folder / cloud_gate.RESULT_FILE)
        request['tree'] = result['tree'] = 'different-tree'
        ledger.mapping(result['record'])['tree'] = 'different-tree'
        cloud_gate.save(folder / 'request.json', request)
        cloud_gate.save(folder / cloud_gate.RESULT_FILE, result)

        service = mock.Mock(wraps=self._finish_gate_for_resume)
        with redirect_stdout(StringIO()):
            outcome = self._run_gate_for_resume(service)

        self.assertIsInstance(outcome, cloud_gate_run.CloudCompleted)
        current = cloud_gate.read(folder.parent / 'current.json')
        self.assertNotEqual(current['attempt'], folder.name)
        service.assert_called_once()
        self.assertFalse((folder / 'imported.json').exists())
        self.assertEqual([row['id'] for row in store.locked_rows(store.host_file('aws', 0))],
                         ['gate-' + ledger.text(current, 'attempt')])

    def test_complete_gate_with_a_missing_result_starts_a_new_attempt(self) -> None:
        folder = self._unimported_gate()
        (folder / cloud_gate.RESULT_FILE).unlink()

        service = mock.Mock(wraps=self._finish_gate_for_resume)
        with redirect_stdout(StringIO()):
            outcome = self._run_gate_for_resume(service)

        self.assertIsInstance(outcome, cloud_gate_run.CloudCompleted)
        current = cloud_gate.read(folder.parent / 'current.json')
        self.assertNotEqual(current['attempt'], folder.name)
        service.assert_called_once()
        self.assertFalse((folder / 'imported.json').exists())
        self.assertEqual([row['id'] for row in store.locked_rows(store.host_file('aws', 0))],
                         ['gate-' + ledger.text(current, 'attempt')])

    def test_resume_after_gate_record_append_keeps_one_record(self) -> None:
        folder = self._unimported_gate()
        imported = folder / 'imported.json'
        save = cloud_gate.save

        def interrupt_before_receipt(path: Path, row: dict[str, object]) -> None:
            if path == imported:
                raise SystemExit('fixture controller crash after append')
            save(path, row)

        with mock.patch.object(cloud_gate, 'save', side_effect=interrupt_before_receipt):
            with self.assertRaisesRegex(SystemExit, 'fixture controller crash after append'):
                _ = cloud_gate_run.import_record(folder, cloud_gate.read(folder / cloud_gate.RESULT_FILE))
        self.assertFalse(imported.exists())
        service = mock.Mock(side_effect=AssertionError('A completed gate needs no service'))
        destination = store.host_file('aws', 0)
        previous = destination.read_bytes()
        with redirect_stdout(StringIO()):
            outcome = self._run_gate_for_resume(service)

        self.assertIsInstance(outcome, cloud_gate_run.CloudCompleted)
        self.assertEqual(destination.read_bytes(), previous)
        self.assertEqual(cloud_gate.read(imported)['id'], 'gate-' + folder.name)
        service.assert_not_called()

    def test_head_change_during_gate_resume_falls_back(self) -> None:
        folder = self._unimported_gate()
        self.add_launch_inputs(folder)
        reserve = cloud_gate_run.cloud_reservation

        @contextmanager
        def change_head(repo: Path, sidecar: Path, mode: gate.SuiteMode, *,
                        gate_job: StepJob | GateJobNotRecorded) -> Generator[cloud_gate_run.CloudReservation]:
            with reserve(repo, sidecar, mode, gate_job=gate_job) as reservation:
                _ = gate.checked_git(repo, 'commit', '--allow-empty', '-qm', 'Fixture changed HEAD')
                yield reservation

        service = mock.Mock(side_effect=AssertionError('A completed gate needs no service'))
        with mock.patch.object(cloud_gate_run, 'cloud_reservation', side_effect=change_head):
            outcome = self._run_gate_for_resume(service)

        self.assertEqual(outcome, cloud_gate.CloudDeclined('The checkout changed during the cloud attempt'))
        self.assertFalse((folder / 'imported.json').exists())
        self.assertFalse(store.host_file('aws', 0).exists())
        service.assert_not_called()
        self.check_launch_inputs(folder, present=True)

    def test_invalid_unimported_gate_result_falls_back(self) -> None:
        folder = self._unimported_gate()
        self.add_launch_inputs(folder)
        result = cloud_gate.read(folder / cloud_gate.RESULT_FILE)
        result['tree'] = 'different-tree'
        cloud_gate.save(folder / cloud_gate.RESULT_FILE, result)
        cloud_gate.save(folder / 'imported.json', {'id': 'gate-previous-attempt'})

        service = mock.Mock(side_effect=AssertionError('A completed gate needs no service'))
        outcome = self._run_gate_for_resume(service)

        self.assertEqual(outcome, cloud_gate.CloudDeclined('The result differs from the current tree'))
        self.assertFalse(store.host_file('aws', 0).exists())
        service.assert_not_called()
        self.check_launch_inputs(folder, present=True)

    def test_legacy_pending_attempt_keeps_its_unknown_job_on_fallback_and_finish(self) -> None:
        mode = gate.SuiteMode.GATE
        incoming_job = StepJob('integrate', unit='new-unit', branch='new-branch')
        unknown_job = {'kind': 'GateJobNotRecorded'}
        cloud_gate.save(self.state / 'gate-deployment.json',
                        {'bucket': 'fixture-bucket', 'image': 'fixture-image', 'template': 'fixture-template'})
        root = Path(gate.checked_git(self.repo, 'rev-parse', '--path-format=absolute', '--git-path', 'cloud-gates'))
        folder = root / 'legacy-attempt'
        request = cloud_gate_run.prepare(self.repo, folder, mode, 1800)
        self.assertEqual(request['mode'], mode.value)
        cloud_gate.save(folder / 'request.json', {**request, 'mode': mode.value})
        cloud_gate.save(root / 'current.json', {'attempt': folder.name, 'tree': request['tree'], 'commit': request['head'],
            'mode': mode.value, 'full': False, 'module_time_limit_s': 1800, 'modules': 'all', 'selection_tree': 'all'})
        cloud_gate.save(folder / 'launch.json', {'instance': 'i-fixture', 'region': 'us-east-2',
                                                'arguments': {'InstanceType': 'm7a.8xlarge'}})
        book = ledger.CostLedger(self.state)
        now = int(time.time())
        book.record_inventory(ledger.ResourceInventory(now, (), 'fixture', builder_removed=True))
        self.assertIsInstance(book.reserve_gate(self.settings, ledger.GateReservation(
            folder.name, now, ledger.instant(request, 'expires'), Decimal('.8'), Decimal('.02'))), ledger.GateReserved)
        book.resolve_gate(folder.name, ledger.GateRunning('i-fixture'), instance_type='m7a.8xlarge')
        fake = FakeGateAws()
        run = gate.GateRun(tuple(gate.GateJobResult(suite, path.name, 0, 1, '') for suite, path in self.modules), 1, 1)
        fake.result = {key: request[key] for key in ('attempt', 'commit', 'tree')}
        fake.result.update(host='fixture-guest', verdict='pass', gate=gate_box.encode_run(run), gate_s=1,
            record=gate_box.completion_record(run, folder.name, ledger.text(request, 'commit'),
                ledger.text(request, 'tree'), 'fixture-guest', now, now + 1, mode.value))

        def service(command: Sequence[str]) -> int:
            self.assertEqual(Path(command[command.index('--worker') + 1]), folder)
            worker_request = cloud_gate.read(folder / 'request.json')
            self.assertEqual(worker_request['mode'], mode.value)
            self.assertNotIn('gate_job', worker_request)
            if fake.has_result:
                sidecar = Path(command[command.index('--sidecar') + 1])
                worker = cloud_gate.GateWorker(AwsCli('fixture-scaler', 'us-east-2', 1, execute=fake),
                    book, self.settings, sidecar, clock=lambda: now)
                deployment = cloud_gate.read(folder / 'deployment.json')
                cloud_gate.save(folder / 'outcome.json', worker.execute(folder, worker_request, deployment))
            return 0

        fake.has_result = False
        with redirect_stdout(StringIO()):
            first = cloud_gate_run.run(self.repo, mode=mode, full=False, module_time_limit_s=1800,
                                   service=service, gate_job=incoming_job)
            self.assertEqual(first, cloud_gate.CloudDeclined('The scaler service has no final result'))
            fake.has_result = True
            second = cloud_gate_run.run(self.repo, mode=mode, full=False, module_time_limit_s=1800,
                                    service=service, gate_job=replace(incoming_job, unit='other-unit'))
        self.assertIsInstance(second, cloud_gate_run.CloudCompleted)
        self.assertNotIn('gate_job', cloud_gate.read(folder / 'request.json'))
        self.assertEqual(fake.launches, [])
        self.assertEqual([(row['attempt'], row['result'], row['gate_job']) for row in book.launches()],
                         [(folder.name, 'fallback', unknown_job), (folder.name, 'finished', unknown_job)])

    def test_second_nightly_type_check_records_the_team_on_aws(self) -> None:
        from scripts.build_queue import first_step

        assigned = gate.AwsGateAssignment(mock.Mock(spec=placement.PlacementAssignment, destination=mock.Mock(target='aws')))
        check = gate.GateJobResult('types', 'basedpyright', 0, 1, '', kind=gate.GateJobKind.TYPE_CHECK)
        for original in ('', 'tools'):
            with (self.subTest(original=original),
                  mock.patch.object(first_step, 'gate_targets', return_value=placement.GateTargets(('aws',), ())),
                  mock.patch.object(first_step, 'admitted_run'),
                  mock.patch.object(gate, 'gate_target_from_admission', return_value=nullcontext(assigned)),
                  mock.patch.object(admission_records, 'request_owner', return_value=admission_records.QueueCaller('', 'impl', 'builds')),
                  mock.patch.object(gate, 'run_gate_suites', return_value=gate.GateRun((check,), 1, 1)) as suites):
                _ = gate.run_queued_nightly_types(self.repo, ('scripts',), 60, StepJob('test-nightly', original, 'main'),
                                                  COUNTED_IN_DAILY_LIMIT)
                assert suites.call_args is not None
                self.assertEqual(suites.call_args.kwargs['gate_job'], StepJob('test-nightly', original or 'builds', 'main'))

    def test_aws_test_cost_uses_the_caller_from_the_queue(self) -> None:
        from scripts.production import staff

        builds = staff.StaffRow(staff.StaffId('builds-id'), 'showrunner', 'builds', staff.StaffRoot(),
                                current_session=staff.StaffId('builds-session'))
        unit = staff.StaffRow(staff.StaffId('unit-id'), 'unit', 'feedface', staff.ReportsTo(builds.id),
                              current_session=staff.StaffId('unit-session'))
        worker_row = staff.StaffRow(staff.StaffId('worker-id'), 'worker', 'impl', staff.ReportsTo(unit.id),
                                    current_session=staff.StaffId('new-session'))
        land = staff.StaffRow(staff.StaffId('land-id'), 'showrunner', 'land', staff.StaffRoot(),
                              current_session=staff.StaffId('land-session'))
        verify = staff.StaffRow(staff.StaffId('verify-id'), 'unit', 'verify', staff.ReportsTo(builds.id),
                                current_session=staff.StaffId('verify-session'))
        members = staff.StaffSnapshot((builds, unit, worker_row, land, verify))
        cases: tuple[tuple[str, dict[str, str], str, str], ...] = (
            ('worker', {'CLAUDE_SESSION_NAME': 'impl', 'BUILDLOG_UNIT': 'tools'}, '', 'tools'),
            ('merge', {'CLAUDE_SESSION_NAME': 'land'}, 'main', 'land'),
            ('showrunner', {'CLAUDE_SESSION_NAME': 'builds'}, '', 'builds'),
            ('folder', {'CODEX_THREAD_ID': 'unknown', 'CLAUDE_SESSION_FOLDER': '/home/private'}, '', ''),
            ('old-session', {'CODEX_THREAD_ID': 'old-session', 'BUILDLOG_OWNER_STAFF_ID': worker_row.id}, '', unit.name),
            ('unknown', {}, '', ''),
        )
        for case, identity, branch, expected in cases:
            with (self.subTest(case=case), mock.patch.dict(os.environ),
                  mock.patch.object(admission_records, 'queue_staff', return_value=members),
                  mock.patch.object(admission_records, 'family_owner', return_value=admission_records.OwnerNotGiven('service')),
                  mock.patch.object(admission_records, 'folder_owner', return_value=''),
                  mock.patch.object(copies, 'source_owner', return_value=verify.name)):
                for key in (*admission_records.OWNER_VARIABLES, 'BUILDLOG_UNIT', 'CLAUDE_SESSION_FOLDER'):
                    _ = os.environ.pop(key, None)
                os.environ.update(identity)
                command = ('gate.py', '--tests-only', '--module', 'fixture/test_one.py')
                if branch:
                    command += ('--merge-branch', branch)
                args = gate.GateArguments(repo=str(self.repo), command=command, gate_job=gate_job_for_command(command),
                                          tests_only=True, modules=['fixture/test_one.py'], merge_branch=branch)
                folder = self.root / case
                directory = self.root / ('cost-' + case)
                directory.mkdir()
                _ = fixture_pack(directory)
                book = ledger.CostLedger(directory)
                now = int(time.time())
                book.record_inventory(ledger.ResourceInventory(now, (), 'fixture', builder_removed=True))
                fake = FakeGateAws()

                def launch(repo: Path, *, gate_job: StepJob | GateJobNotRecorded, **_options: object) -> gate.GateRun:
                    request = cloud_gate_run.prepare(repo, folder, gate.SuiteMode.GATE, 1800, gate_job=gate_job)
                    worker = cloud_gate.GateWorker(AwsCli('fixture-scaler', 'us-east-2', 1, execute=fake),
                        book, self.settings, folder / 'sidecar', clock=lambda: now)
                    self.assertIsInstance(book.reserve_gate(self.settings, ledger.GateReservation(
                        case, now, ledger.instant(request, 'expires'), Decimal('.8'), Decimal('.02'))), ledger.GateReserved)
                    deployment: dict[str, object] = {'deployment_id': 'fixture', 'bucket': 'fixture-bucket',
                        'revision': 'fixture-revision', 'regions': [{'region': 'us-east-2', 'image': 'fixture-image',
                            'template': 'fixture-template', 'version': '1',
                            'security_group': 'fixture-group', 'subnets': [{'id': 'fixture-a', 'zone': 'a'}]}]}
                    self.assertEqual(worker.launch(folder, request, deployment), 'i-fixture')
                    return gate.GateRun((), 1, 1)

                target = gate.AwsGateAssignment(mock.Mock(spec=placement.PlacementAssignment))
                with (mock.patch.object(gate, 'run_gate_suites', side_effect=launch),
                      mock.patch.object(gate, 'gate_recovery', return_value=nullcontext()),
                      mock.patch.object(gate, 'record_main_red')):
                    _ = gate.run_tests_only(args, gate.SuiteMode.GATE, target)
                rows = book.launches()
                row, = (row for row in rows if row['result'] == 'launched')
                self.assertEqual(cloud_gate.saved_gate_job(row), StepJob('test-modules', expected, branch, modules=1))
                day = aws_costs.bill_day(now)
                charge = ledger.ChargedInterval(now, now + 1, Decimal('.25'), 'gate:' + case, 'instance')
                spend = ledger.DailySpend(day, 'fixture', (), 1, intervals=(charge,))
                costs = aws_costs.day_rows(book.read_snapshot(), [spend], (), rows, None, {}, 'us-east-2', now + 1)
                self.assertEqual(costs[-1]['units'], [{'unit': expected or None, 'runs': 1, 'cost_usd': '0.25'}])

    def test_commands_with_different_jobs_resume_one_box_and_keep_its_job(self) -> None:
        mode = gate.SuiteMode.GATE
        job_a = StepJob('integrate', unit='unit-a', branch='branch-a')
        job_b = StepJob('integrate', unit='unit-b', branch='branch-b')
        job_record = cast(object, json.loads(wire.encode_record(job_a)))
        cloud_gate.save(self.state / 'gate-deployment.json', {'deployment_id': 'fixture',
            'bucket': 'fixture-bucket', 'revision': 'fixture-revision', 'image': 'fixture-image',
            'template': 'fixture-template', 'version': '1', 'security_group': 'fixture-group',
            'subnets': [{'id': 'fixture-a', 'zone': 'a'}]})
        book = ledger.CostLedger(self.state)
        now = int(time.time())
        book.record_inventory(ledger.ResourceInventory(now, (), 'fixture', builder_removed=True))
        fake = FakeGateAws()
        folders: list[Path] = []

        def service(command: Sequence[str]) -> int:
            folder = Path(command[command.index('--worker') + 1])
            folders.append(folder)
            request = cloud_gate.read(folder / 'request.json')
            self.assertEqual(request['gate_job'], job_record)
            sidecar = Path(command[command.index('--sidecar') + 1])
            worker = cloud_gate.GateWorker(AwsCli('fixture-scaler', 'us-east-2', 1, execute=fake),
                book, self.settings, sidecar, clock=lambda: now)
            deployment = cloud_gate.read(folder / 'deployment.json')
            if len(folders) == 1:
                self.assertIsInstance(book.reserve_gate(self.settings, ledger.GateReservation(
                    folder.name, now, ledger.instant(request, 'expires'), Decimal('.8'), Decimal('.02'))),
                    ledger.GateReserved)
                self.assertEqual(worker.launch(folder, request, deployment), 'i-fixture')
            if len(folders) == 3:
                run = gate.GateRun(tuple(gate.GateJobResult(suite, path.name, 0, 1, '') for suite, path in self.modules), 1, 1)
                fake.result = {key: request[key] for key in ('attempt', 'commit', 'tree')}
                fake.result.update(host='fixture-guest', verdict='pass', gate=gate_box.encode_run(run), gate_s=1,
                    record=gate_box.completion_record(run, folder.name, ledger.text(request, 'commit'),
                        ledger.text(request, 'tree'), 'fixture-guest', now, now + 1, mode.value))
                result = worker.execute(folder, request, deployment)
                self.assertEqual(result['status'], 'complete')
                cloud_gate.save(folder / 'outcome.json', result)
                raise OSError('The fixture lost its service connection')
            cloud_gate.save(folder / 'outcome.json', {'status': 'pending', 'reason': 'fixture pending'})
            return 0

        no_service = mock.Mock(side_effect=AssertionError('A completed gate needs no service'))
        with redirect_stdout(StringIO()):
            for job, reason in ((job_a, 'fixture pending'), (job_a, 'fixture pending'),
                                (job_b, 'The fixture lost its service connection')):
                outcome = cloud_gate_run.run(self.repo, mode=mode, full=False, module_time_limit_s=1800,
                                         service=service, gate_job=job)
                self.assertEqual(outcome, cloud_gate.CloudDeclined(reason))
            imported = cloud_gate_run.run(self.repo, mode=mode, full=False, module_time_limit_s=1800,
                                      service=no_service, gate_job=job_a)

        self.assertIsInstance(imported, cloud_gate_run.CloudCompleted)
        no_service.assert_not_called()
        folder = folders[0]
        self.assertEqual(folders, [folder] * 3)
        self.assertEqual([path for path in folder.parent.iterdir() if path.is_dir()], [folder])
        self.assertTrue((folder / 'imported.json').exists())
        self.assertEqual(len(fake.launches), 1)
        self.assertEqual(cloud_gate.read(folder / 'request.json')['gate_job'], job_record)
        current = cloud_gate.read(folder.parent / 'current.json')
        self.assertEqual(current['attempt'], folder.name)
        self.assertEqual(current['gate_job'], job_record)
        rows = book.launches()
        self.assertEqual([row['result'] for row in rows], ['launched', 'fallback', 'fallback', 'finished', 'fallback'])
        self.assertIs(rows[0]['launch_confirmed'], True)
        self.assertTrue(all((row['attempt'], row['gate_job']) == (folder.name, job_record) for row in rows))

    def test_prepare_failure_preserves_the_saved_job_for_the_next_command(self) -> None:
        mode = gate.SuiteMode.GATE
        job_a = StepJob('integrate', unit='unit-a')
        job_b = StepJob('integrate', unit='unit-b')
        recorded_job = cast(object, json.loads(wire.encode_record(job_a)))
        unknown_job = {'kind': 'GateJobNotRecorded'}
        root = Path(gate.checked_git(self.repo, 'rev-parse', '--path-format=absolute', '--git-path', 'cloud-gates'))
        current = root / 'current.json'
        cloud_gate.save(self.state / 'gate-deployment.json', {'deployment_id': 'fixture',
            'bucket': 'fixture-bucket', 'revision': 'fixture-revision', 'image': 'fixture-image',
            'template': 'fixture-template', 'version': '1', 'security_group': 'fixture-group',
            'subnets': [{'id': 'fixture-a', 'zone': 'a'}]})
        book = ledger.CostLedger(self.state)
        now = int(time.time())
        book.record_inventory(ledger.ResourceInventory(now, (), 'fixture', builder_removed=True))
        run = gate.GateRun(tuple(gate.GateJobResult(suite, path.name, 0, 1, '') for suite, path in self.modules), 1, 1)

        for legacy, expected in ((False, recorded_job), (True, unknown_job)):
            with self.subTest(legacy=legacy), redirect_stdout(StringIO()):
                if legacy:
                    tree, _dirty = cloud_gate_run.working_tree(self.repo)
                    cloud_gate.save(current, {'attempt': 'legacy-attempt', 'tree': tree,
                        'commit': gate.checked_git(self.repo, 'rev-parse', 'HEAD'), 'mode': mode.value,
                        'full': False, 'module_time_limit_s': 1800, 'modules': 'all', 'selection_tree': 'all'})
                before = len(book.launches())
                no_service = mock.Mock(side_effect=AssertionError('Preparation failed before the service could start'))
                with mock.patch.object(cloud_gate_run, 'prepare', side_effect=OSError('fixture preparation failed')):
                    failed = cloud_gate_run.run(self.repo, mode=mode, full=False, module_time_limit_s=1800,
                                            service=no_service, gate_job=job_a)
                self.assertEqual(failed, cloud_gate.CloudDeclined('fixture preparation failed'))
                no_service.assert_not_called()
                pointer = cloud_gate.read(current)
                folder = root / ledger.text(pointer, 'attempt')
                if legacy:
                    self.assertEqual(folder.name, 'legacy-attempt')
                self.assertEqual(pointer['gate_job'], expected)
                self.assertFalse((folder / 'request.json').exists())
                self.assertEqual(self.fallback_rows()[-1]['gate_job'], expected)
                fake = FakeGateAws()

                def service(command: Sequence[str]) -> int:
                    self.assertEqual(Path(command[command.index('--worker') + 1]), folder)
                    request = cloud_gate.read(folder / 'request.json')
                    self.assertEqual(request.get('gate_job', unknown_job), expected)
                    fake.result = {key: request[key] for key in ('attempt', 'commit', 'tree')}
                    fake.result.update(host='fixture-guest', verdict='pass', gate=gate_box.encode_run(run), gate_s=1,
                        record=gate_box.completion_record(run, folder.name, ledger.text(request, 'commit'),
                            ledger.text(request, 'tree'), 'fixture-guest', now, now + 1, mode.value))
                    sidecar = Path(command[command.index('--sidecar') + 1])
                    worker = cloud_gate.GateWorker(AwsCli('fixture-scaler', 'us-east-2', 1, execute=fake),
                        book, self.settings, sidecar, clock=lambda: now)
                    deployment = cloud_gate.read(folder / 'deployment.json')
                    with mock.patch.object(book, '_recover_saved_bills'):
                        cloud_gate.save(folder / 'outcome.json', worker.execute(folder, request, deployment))
                    return 0

                resumed = cloud_gate_run.run(self.repo, mode=mode, full=False, module_time_limit_s=1800,
                                         service=service, gate_job=job_b)
                self.assertIsInstance(resumed, cloud_gate_run.CloudCompleted)
                self.assertEqual(len(fake.launches), 1)
                rows = book.launches()[before:]
                self.assertEqual([row['result'] for row in rows], ['fallback', 'launched', 'finished'])
                self.assertIs(rows[1]['launch_confirmed'], True)
                self.assertTrue(all((row['attempt'], row['gate_job']) == (folder.name, expected) for row in rows))

    def test_pending_attempt_reuses_only_the_same_working_tree(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        folders: list[Path] = []
        def service(command: Sequence[str]) -> int:
            folder = Path(command[command.index('--worker') + 1])
            folders.append(folder)
            cloud_gate.save(folder / 'outcome.json', {'status': 'pending', 'reason': 'fixture pending'})
            return 0
        for content in ('first edit\n', 'first edit\n', 'second edit\n'):
            _ = self.modules[0][1].write_text(content)
            _ = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=False,
                               module_time_limit_s=1800, service=service)
        self.assertEqual(folders[0], folders[1])
        self.assertNotEqual(folders[1], folders[2])
        paths = ('scripts/fixture/test_one.py',)
        tree, dirty = cloud_gate_run.working_tree(self.repo)
        self.assertTrue(dirty)
        selected = gate.TreeSelection(paths, tree)
        _ = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.TARGETED, full=False,
                           module_time_limit_s=1800, service=service, selected=selected)
        stale = gate.TreeSelection(paths, gate.checked_git(self.repo, 'rev-parse', 'HEAD^{tree}'))
        with self.subTest(selection='different tree with a saved request'):
            count = len(folders)
            outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.TARGETED, full=False,
                                     module_time_limit_s=1800, service=service, selected=stale)
            self.assertEqual(outcome, cloud_gate.CloudDeclined('The checkout changed after the test selection'))
            self.assertEqual(len(folders), count)
        reserve = cloud_gate_run.cloud_reservation

        @contextmanager
        def changed_reservation(repo: Path, sidecar: Path, mode: gate.SuiteMode, *,
                                gate_job: StepJob | GateJobNotRecorded) -> Generator[cloud_gate_run.CloudReservation]:
            with reserve(repo, sidecar, mode, gate_job=gate_job) as reservation:
                _ = self.modules[1][1].write_text('import sys\n')
                yield reservation

        with (self.subTest(selection='tree changed during reservation'),
              mock.patch.object(cloud_gate_run, 'cloud_reservation', side_effect=changed_reservation),
              mock.patch.object(cloud_gate_run, 'run_service', side_effect=AssertionError('No service may start')) as start):
            outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.TARGETED, full=False,
                                     module_time_limit_s=1800, service=service,
                                     selected=gate.TreeSelection(('scripts/fixture/test_two.py',), tree))
        self.assertEqual(outcome, cloud_gate.CloudDeclined('The checkout changed after the test selection'))
        start.assert_not_called()

    def test_both_service_types_have_stop_cleanup(self) -> None:
        stop_timeout = cloud_gate.controller_stop_timeout(cloud_gate.settings())
        for paired in (False, True):
            results = ('cleaned', 'gone', 'still running', 'no receipt', 'live boxes',
                       'collected after failure', 'replacement invocation', 'replacement during stop',
                       'positive exit with live unit', 'zero exit with live unit', 'wrong receipt')
            if not paired:
                results = (*results, 'client interrupted with journal held', 'before send', 'after send', 'record missing')
            for index, result in enumerate(results, 1):
                with self.subTest(paired=paired, result=result):
                    folder = self.root / 'trial with spaces' / f'{2 * index + int(paired):032x}'
                    folder.mkdir(parents=True)
                    module = 'scripts.aws_target.aws_trial' if paired else 'scripts.aws_target.cloud_gate'
                    options = ['--paired-worker', str(folder)] if paired else ['--worker', str(folder),
                        '--directory', str(self.state), '--sidecar', str(folder / 'reservation'),
                        '--settings', str(self.settings)]
                    if result == 'client interrupted with journal held':
                        options.extend(('--placement-journal', str(folder / 'dispatch.json')))
                    unit = ('cloud-paired-trial-' if paired else 'cloud-gate-') + folder.name
                    command = cloud_gate.controller_service_command(module, options, unit, paired=paired,
                                                                   stop_timeout=stop_timeout)
                    cleanup = [argument for argument in command if argument.startswith('--property=ExecStopPost=')]
                    self.assertEqual(len(cleanup), 1)
                    arguments = shlex.split(cleanup[0].split('=', 2)[2])
                    expected = (['--paired-cleanup', str(folder)] if paired else
                                ['--cleanup' if value == '--worker' else value for value in options])
                    waiter = [sys.executable, '-I', '-S', str(Path(cloud_gate.__file__).with_name('gate_fork_waiter.py')),
                              '--memory-max-mib', '256']
                    self.assertEqual(arguments, [sys.executable, '-m', module, *expected] if paired
                                     else [*waiter, module, *expected])
                    self.check_controller_stop(command, arguments, unit, folder, stop_timeout, result, paired=paired)

    def check_controller_stop(self, command: Sequence[str], cleanup: Sequence[str], unit: str, folder: Path,
                              stop_timeout: float, result: str, *, paired: bool) -> None:
        operations: list[str] = []
        timeouts: list[float] = []
        environment: dict[str, str] = {}
        invocation = 'a' * 32
        replacement = 'b' * 32
        attempt = uuid4().hex if paired else folder.name
        book = ledger.CostLedger(self.state)
        client_interrupted = result == 'client interrupted with journal held'
        client_status = {'collected after failure': 7, 'positive exit with live unit': 7,
                         'zero exit with live unit': 0, 'client interrupted with journal held': -signal.SIGINT}
        token_booked = result in ('before send', 'after send', 'record missing')
        lookup_token = {'after send': 'sent-token', 'record missing': 'booked-token'}.get(result, '')
        cleanup_runs = result in ('cleaned', 'live boxes', 'wrong receipt', 'replacement during stop',
                                  'positive exit with live unit', 'zero exit with live unit') or client_interrupted or token_booked
        saved_attempts: dict[str, str] = {attempt: ''}
        if result == 'live boxes':
            saved_attempts[attempt] = 'i-first'
            if paired:
                saved_attempts[uuid4().hex] = 'i-second'
        for name in saved_attempts:
            request_folder = folder / name if paired else folder
            request_folder.mkdir(exist_ok=True)
            cloud_gate.save(request_folder / 'request.json', {'attempt': name})
        if result in ('before send', 'after send'):
            launch: dict[str, object] = {'arguments': {'ClientToken': lookup_token}} if lookup_token else {}
            cloud_gate.save(folder / 'launch.json', launch)
        journal = gate_dispatch.GateDispatchJournal(folder / 'dispatch.json')
        claim = placement.ProviderClaimReference('scaler', 'aws', WHOLE_MAC, 'claim', 'episode', attempt)
        holder = placement.ClaimHolderIdentity('host', 1, '1')
        if client_interrupted:
            binding = gate_dispatch.GateDispatchBinding(
                claim, journal.path, book.directory, self.root / 'build_targets.conf', self.settings)
            journal.begin(binding, holder)
            journal.register(claim, holder, folder)
        fake = FakeGateAws()
        if lookup_token:
            fake.describe_errors = [cloud_gate.AwsServiceFailure(
                'describe-instances', 'UnauthorizedOperation', first_attempt=False)]
        expected = ['show'] if result in ('gone', 'collected after failure', 'replacement invocation') else ['show', 'stop', 'show']
        api = AwsCli('fixture', 'us-east-2', 1, execute=fake)
        configuration = cloud_gate.settings()
        worker = ExitStack()
        description = ''
        cleanup_log = Path()

        def interrupt(arguments: Sequence[str]) -> int:
            nonlocal description, cleanup_log
            environment.update(service_environment(arguments))
            environment['INVOCATION_ID'] = invocation
            description, = (value.removeprefix('--description=') for value in arguments if value.startswith('--description='))
            if lookup_token:
                prefix = '--property=StandardError=append:'
                log, = (word.removeprefix(prefix) for word in arguments if word.startswith(prefix))
                cleanup_log = Path(log)
                self.assertNotIn('--pipe', arguments)
            with mock.patch.dict(os.environ, environment):
                if result not in ('gone', 'no receipt'):
                    self.assertTrue(process_stop.start_gate_controller())
                if result == 'replacement invocation':
                    process_stop.record_gate_controller_cleanup()
            if cleanup_runs:
                now = int(time.time())
                with book.transaction() as saved:
                    for name, instance in saved_attempts.items():
                        state = ledger.GateRunning(instance) if instance else ledger.GateLaunchPending()
                        saved.gate_reservations.append(ledger.GateReservation(
                            name, now, now + 1200, Decimal('.8'), Decimal('.02'), state, region=api.region,
                            client_token='booked-token' if token_booked else ''))
            if client_interrupted:
                self.assertEqual(Path(arguments[arguments.index('--placement-journal') + 1]), journal.path)
                self.assertIs(worker.enter_context(journal.lock()), LockResult.ACQUIRED)
            if result in client_status:
                return client_status[result]
            raise KeyboardInterrupt

        def systemctl(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(arguments[:2], ['systemctl', '--user'])
            self.assertEqual(arguments[-1], unit)
            timeouts.append(cast(float, options['timeout']))
            self.assertGreater(timeouts[-1], 0)
            operation = arguments[2]
            operations.append(operation)
            if operation == 'stop':
                self.assertEqual(list(arguments), ['systemctl', '--user', 'stop', unit])
                if result == 'replacement during stop':
                    start = mock.Mock(side_effect=AssertionError('The replacement must not reach systemd'))
                    with self.assertRaisesRegex(process_stop.GateControllerStopFailed, 'submission is busy'):
                        _ = cloud_gate_run.run_gate_controller(command, unit, folder, stop_timeout, start)
                    if not paired:
                        self.assertFalse(cloud_gate_run.settle_incompatible_attempt(folder, book, start))
                    start.assert_not_called()
                if client_interrupted:
                    self.assertEqual(journal.settle(claim, holder),
                                     placement.DispatchPathPending('The AWS worker holds the dispatch lock'))
                    worker.close()
                if cleanup_runs:
                    receipt_id = replacement if result == 'wrong receipt' else invocation
                    with mock.patch.dict(os.environ, {**environment, 'INVOCATION_ID': receipt_id}):
                        if paired:
                            status = aws_trial.paired_cleanup_main(cleanup[3:], self.settings, self.state)
                        else:
                            with mock.patch.object(sys, 'argv', list(cleanup[cleanup.index('scripts.aws_target.cloud_gate'):])):
                                if lookup_token:
                                    with cleanup_log.open('a') as log, redirect_stderr(log):
                                        status = cloud_gate.main()
                                else:
                                    status = cloud_gate.main()
                        self.assertEqual(status, int(bool(lookup_token)))
                        if result == 'before send':
                            receipt = Path(environment[process_stop.GATE_CONTROLLER_ENV]).with_suffix('.clean')
                            self.assertEqual(receipt.read_text(), invocation + '\n')
                return subprocess.CompletedProcess(list(arguments), 0, '', '')
            self.assertIn('--property=LoadState,ActiveState,ControlGroup,Job,InvocationID,Description', arguments)
            gone = result in ('gone', 'collected after failure') or (result != 'still running' and 'stop' in operations)
            active_id = replacement if result == 'replacement invocation' else invocation
            state = ('LoadState=not-found\nActiveState=inactive\nControlGroup=\nJob=0\n' if gone else
                     ('LoadState=loaded\nActiveState=active\nControlGroup=/fixture.service\nJob=0\n'
                      f'InvocationID={active_id}\nDescription={description}\n'))
            return subprocess.CompletedProcess(list(arguments), int(gone), state, '')

        errors = StringIO()
        with (worker, mock.patch.dict(os.environ, {process_stop.DETACHED_SLICE_ENV: ''}),
              mock.patch.object(cloud_gate, 'settings', return_value=configuration),
              mock.patch.object(cloud_gate, 'AwsCli', return_value=api),
              mock.patch.object(aws_trial, 'AwsCli', return_value=api),
              mock.patch.object(process_stop, 'read_user_unit', new=read_controller_unit),
              mock.patch.object(subprocess, 'run', side_effect=systemctl),
              redirect_stderr(errors)):
            if result == 'collected after failure':
                with self.assertRaisesRegex(process_stop.GateControllerCleanupUnconfirmed,
                                            f'Its cause is in the cleanup log: {unit}'):
                    _ = cloud_gate_run.run_gate_controller(command, unit, folder, stop_timeout, interrupt)
            elif result in client_status:
                self.assertEqual(cloud_gate_run.run_gate_controller(command, unit, folder, stop_timeout, interrupt),
                                 client_status[result])
            else:
                with self.assertRaises(KeyboardInterrupt):
                    _ = cloud_gate_run.run_gate_controller(command, unit, folder, stop_timeout, interrupt)
        self.assertEqual(operations, expected)
        self.assertEqual(timeouts, sorted(timeouts, reverse=True))
        instances = {instance for instance in saved_attempts.values() if instance}
        if lookup_token:
            lookup, = fake.commands
            self.assertIn('describe-instances', lookup)
            self.assertIn('Name=client-token,Values=' + lookup_token, lookup)
            self.assertIn('paired cleanup: describe-instances: UnauthorizedOperation', cleanup_log.read_text())
            self.assertIn(f'Read {cleanup_log}.', errors.getvalue())
        elif not instances:
            self.assertEqual(fake.commands, [])
        self.assertEqual(fake.terminated_instances, instances)
        record = Path(environment[process_stop.GATE_CONTROLLER_ENV])
        if result in ('cleaned', 'gone', 'live boxes', 'replacement invocation', 'collected after failure',
                      'replacement during stop', 'positive exit with live unit', 'zero exit with live unit',
                      'before send') or client_interrupted:
            self.assertEqual(errors.getvalue(), '')
        else:
            detail = (f'{unit}: the unit did not end' if result == 'still running'
                      else f'Its cause is in the cleanup log: {unit}.')
            self.assertIn(detail, errors.getvalue())
        if cleanup_runs:
            bookings = {row.attempt: row.state for row in book.read_snapshot().gate_reservations}
            for name, instance in saved_attempts.items():
                self.assertIsInstance(bookings[name], ledger.GateLaunchPending if lookup_token else (
                    ledger.GateTerminated if instance else ledger.GateAbsent))
        if client_interrupted:
            self.assertEqual(journal.settle(claim, holder), 'no launch')
        with mock.patch.dict(os.environ, environment):
            self.assertFalse(process_stop.start_gate_controller(), record)

    def test_service_command_omits_conf_dir_without_caller_override(self) -> None:
        stop_timeout = cloud_gate.controller_stop_timeout(cloud_gate.settings())
        for paired in (False, True):
            with self.subTest(paired=paired), mock.patch.dict(os.environ):
                _ = os.environ.pop('CONF_DIR', None)
                command = cloud_gate.controller_service_command('scripts.aws_target.aws_trial',
                    ['--paired-worker', str(self.root / 'trial')], 'fixture', paired=paired, stop_timeout=stop_timeout)
                self.assertFalse(any(argument.startswith('--setenv=CONF_DIR=') for argument in command))

    def test_service_commands_forward_only_set_owner_variables(self) -> None:
        stop_timeout = cloud_gate.controller_stop_timeout(cloud_gate.settings())
        owner = {'CODEX_THREAD_ID': 'fixture-codex', 'CLAUDE_CODE_SESSION_ID': 'fixture-claude',
                 'BUILDLOG_OWNER_STAFF_ID': 'fixture-staff', 'CLAUDE_SESSION_NAME': 'fixture caller',
                 'BUILDLOG_UNIT': 'fixture-unit'}
        unowned = admission_records.OwnerNotGiven('systemd · fixture.service')
        for paired in (False, True):
            for values, family, expected in (
                ({}, unowned, {}), (owner, unowned, owner),
                ({'CLAUDE_CODE_SESSION_ID': 'fixture-claude'}, unowned, {'CLAUDE_CODE_SESSION_ID': 'fixture-claude'}),
                ({'BUILDLOG_UNIT': ''}, unowned, {}),
                # A terminal caller names its owner, so the service request says who started it.
                ({'BUILDLOG_UNIT': 'fixture-unit'}, admission_records.TERMINAL_OWNER,
                 {'BUILDLOG_UNIT': 'fixture-unit', 'CLAUDE_SESSION_NAME': 'terminal'}),
                # A state-root script of a staff member passes the staff id, so the staff link stays.
                ({}, admission_records.StaffOwner('fixture-staff', 'impl'), {'BUILDLOG_OWNER_STAFF_ID': 'fixture-staff'}),
            ):
                with (self.subTest(paired=paired, values=values), mock.patch.dict(os.environ),
                      mock.patch.object(admission_records, 'family_owner', return_value=family)):
                    for key in owner:
                        _ = os.environ.pop(key, None)
                    os.environ.update(values)
                    command = cloud_gate.controller_service_command('scripts.aws_target.aws_trial',
                        ['--paired-worker', str(self.root / 'trial')], 'fixture', paired=paired, stop_timeout=stop_timeout)
                    forwarded = service_environment(command)
                    self.assertEqual({key: value for key, value in forwarded.items() if key in owner}, expected)
                    self.assertEqual(set(forwarded) - set(owner), {'AWS_SHARED_CREDENTIALS_FILE', 'CONF_DIR'})
                    self.assertIn('--property=UnsetEnvironment=AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_CONFIG_FILE AWS_PROFILE', command)

    def test_forwarded_worker_records_keep_the_callers_labels_and_unit(self) -> None:
        stop_timeout = cloud_gate.controller_stop_timeout(cloud_gate.settings())
        owner = UnitLabels('fixture caller', 'fixture-production', 'fixture-unit', OwnerRole.UNIT)
        for paired in (False, True):
            for session_key in ('CODEX_THREAD_ID', 'CLAUDE_CODE_SESSION_ID'):
                with self.subTest(paired=paired, session_key=session_key), mock.patch.dict(os.environ):
                    _ = os.environ.pop('CODEX_THREAD_ID', None)
                    _ = os.environ.pop('CLAUDE_CODE_SESSION_ID', None)
                    os.environ.update({session_key: 'fixture-owner', 'CLAUDE_SESSION_NAME': owner.session,
                                       'BUILDLOG_UNIT': owner.unit})
                    command = cloud_gate.controller_service_command('scripts.aws_target.aws_trial',
                        ['--paired-worker', str(self.root / 'trial')], 'fixture', paired=paired, stop_timeout=stop_timeout)
                    forwarded = service_environment(command)
                    for key in (session_key, 'CLAUDE_SESSION_NAME', 'BUILDLOG_UNIT'):
                        del os.environ[key]
                    os.environ.update(forwarded)
                    with cloud_gate_run.cloud_reservation(self.repo, self.root / 'worker.sidecar', gate.SuiteMode.GATE):
                        record, = self.admission.caller_reservations().values()
                        identity = record.queue_waiter
                        self.assertEqual((identity.get('session_id'), identity.get('session_name'), identity.get('unit')),
                                         ('fixture-owner', owner.session, owner.unit))
                        step = admission_records.WaitingStep(record.owner.pid, identity.get('session_id', ''),
                            identity.get('session_name', ''), record.step, record.worktree, identity['since'],
                            record.need, admission_records.ReadyForAdmission(), unit=identity.get('unit', ''))
                        self.assertEqual(queue_evidence.step_labels(step, {'fixture-owner': owner}), owner)

    def test_paired_trial_admission_records_its_named_test_job(self) -> None:
        pid = os.getpid()
        started = admission_records.process_start_time(pid)
        self.assertIsNotNone(started)
        assert started is not None
        group = CloudGroup('trial', 1, time.time(), Owner(pid, started))
        with cloud_gate_run.cloud_reservation(self.repo, self.root / 'trial.sidecar', aws_trial.PAIRED_TRIAL_JOB,
                                           group=group):
            record, = self.admission.caller_reservations().values()
            self.assertEqual(record.step, 'test-modules')
            self.assertEqual(record.queue_waiter.get('step'), 'test-modules')
            self.assertEqual(record.gate_job, aws_trial.PAIRED_TRIAL_JOB)
            reading = admission_client.view()
            assert isinstance(reading, wire.CloudQueueRead)
            row, = reading.cloud
            self.assertEqual(row.identity.job, aws_trial.PAIRED_TRIAL_JOB)
            self.assertEqual(row.place, wire.CloudPlace('aws', group))
            self.assertEqual(row.wait, wire.CloudSlotWait(1, reading.cloud_slots, ReservedCloudSlot()))

    def test_cloud_reservation_keeps_the_planned_callers_run(self) -> None:
        with self.admission.loop_turn():
            run = self.admission.run_owner()
        plan = admission_records.StepPlan(2, 3)
        with (mock.patch.dict(os.environ, {'BUILDLOG_RUN': f'{run.pid}:{run.start_time}', 'BUILDLOG_STEP_PLAN': '2/3'}),
              cloud_gate_run.cloud_reservation(self.repo, self.root / 'planned.sidecar', gate.SuiteMode.GATE)):
            record, = self.admission.caller_reservations().values()
            self.assertEqual((record.run, record.plan), (run, plan))

    def test_service_command_preserves_credential_override(self) -> None:
        stop_timeout = cloud_gate.controller_stop_timeout(cloud_gate.settings())
        credential = self.root / 'override-credentials'
        for paired in (False, True):
            with (self.subTest(paired=paired),
                  mock.patch.dict(os.environ, {'AWS_SHARED_CREDENTIALS_FILE': str(credential)})):
                command = cloud_gate.controller_service_command('scripts.aws_target.aws_trial',
                    ['--paired-worker', str(self.root / 'trial')], 'fixture', paired=paired, stop_timeout=stop_timeout)
                overrides = [argument for argument in command
                             if argument.startswith('--setenv=AWS_SHARED_CREDENTIALS_FILE=')]
                self.assertEqual(overrides, ['--setenv=AWS_SHARED_CREDENTIALS_FILE=' + str(credential)])

    def test_service_command_preserves_caller_conf_dir(self) -> None:
        stop_timeout = cloud_gate.controller_stop_timeout(cloud_gate.settings())
        for paired in (False, True):
            for directory in ('', str(self.root / 'caller-config')):
                with self.subTest(paired=paired, directory=directory), mock.patch.dict(os.environ, {'CONF_DIR': directory}):
                    command = cloud_gate.controller_service_command('scripts.aws_target.aws_trial',
                        ['--paired-worker', str(self.root / 'trial')], 'fixture', paired=paired, stop_timeout=stop_timeout)
                    overrides = [argument for argument in command if argument.startswith('--setenv=CONF_DIR=')]
                    self.assertEqual(overrides, ['--setenv=CONF_DIR=' + directory])

    def test_session_runs_only_scaler_service_and_imports_explicit_record(self) -> None:
        for dirty, later_edit, changed_head in ((False, False, False), (True, False, False),
                                               (True, True, False), (True, False, True)):
            with self.subTest(dirty=dirty, later_edit=later_edit, changed_head=changed_head):
                if dirty:
                    _ = self.modules[0][1].write_text('snapshot edit\n')
                cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
                commands: list[list[str]] = []

                def service(command: Sequence[str]) -> int:
                    commands.append(list(command))
                    folder = Path(command[command.index('--worker') + 1])
                    request = cloud_gate.read(folder / 'request.json')
                    run = gate.GateRun(tuple(gate.GateJobResult('fixture', path.name, 0, 1, '') for _, path in self.modules), 1, 1)
                    row: dict[str, object] = {key: request[key] for key in ('attempt', 'commit', 'tree')}
                    row.update(host='remote-host', verdict='pass', gate=gate_box.encode_run(run), record=gate_box.completion_record(
                        run, ledger.text(request, 'attempt'), ledger.text(request, 'commit'), ledger.text(request, 'tree'),
                        'remote-host', 0, 1, 'gate'))
                    record = ledger.mapping(row['record'])
                    record.update(head=request['head'], dirty=bool(request['dirty_paths']), dirty_paths=request['dirty_paths'])
                    if later_edit:
                        _ = self.modules[0][1].write_text('later edit\n')
                    if changed_head:
                        _ = gate.checked_git(self.repo, 'add', '.')
                        _ = gate.checked_git(self.repo, 'commit', '-qm', 'Later HEAD')
                    cloud_gate.save(folder / 'outcome.json', {'status': 'complete', 'result': row})
                    _ = (folder / 'gate.log').write_text('cloud log\n')
                    return 0

                destination = self.root / f'record-{dirty}-{later_edit}-{changed_head}.jsonl'
                before = len(self.fallback_rows())
                with (mock.patch.object(cloud_gate, 'AwsCli', side_effect=AssertionError('The session must not call AWS')),
                      mock.patch.object(store, 'host_file', return_value=destination),
                      mock.patch.dict(os.environ, {'GATE_PASSED_DIR': str(self.root / 'passed')}),
                      redirect_stdout(StringIO()) as output):
                    outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=False,
                                             module_time_limit_s=1800, service=service)
                if changed_head:
                    self.assertEqual(outcome, cloud_gate.CloudDeclined('The checkout changed during the cloud attempt'))
                    self.assertFalse(destination.exists())
                    rows = self.fallback_rows()
                    self.assertEqual(len(rows), before + 1)
                    self.assertEqual(rows[-1]['reason'], 'The checkout changed during the cloud attempt')
                    continue
                self.assertEqual(len(self.fallback_rows()), before)
                self.assertIsInstance(outcome, cloud_gate_run.CloudCompleted)
                self.assertIn('cloud log', output.getvalue())
                self.assertEqual(commands[0][0], 'systemd-run')
                sidecar = Path(commands[0][commands[0].index('--sidecar') + 1])
                folder = Path(commands[0][commands[0].index('--worker') + 1])
                self.assertEqual(sidecar, folder / 'reservation.cgroup')
                self.assertIn('--setenv=AWS_SHARED_CREDENTIALS_FILE=' + str(self.root / '.config/aws-build/credentials'), commands[0])
                self.assertIn('--property=KillMode=control-group', commands[0])
                self.assertIn('--working-directory=' + str(Path(cloud_gate.__file__).resolve().parents[2]), commands[0])
                self.assertEqual(ledger.mapping(cast(object, json.loads(destination.read_text())))['host'], 'remote-host')

                record = cloud_gate.read(destination)
                request = cloud_gate.read(folder / 'request.json')
                self.assertEqual(record['sha'], request['commit'])
                self.assertEqual(record['head'], request['head'])
                self.assertEqual(record['dirty'], dirty)
                self.assertFalse((self.root / 'passed/passed-trees.jsonl').exists())

    def test_absent_stack_needs_no_service_or_aws_call(self) -> None:
        service = mock.Mock(side_effect=AssertionError('An absent stack needs no service'))
        outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=False,
                                 module_time_limit_s=1800, service=service)
        self.assertIsInstance(outcome, cloud_gate.CloudDeclined)
        service.assert_not_called()

    def test_disabled_cloud_gate_skips_deployment_and_aws(self) -> None:
        _ = write_config_fixture(self.root / 'build_targets.conf', 'enabled.claude-aws=off\n')
        fake = FakeGateAws()
        api = AwsCli('fixture', 'us-east-2', 1, fake)
        service = mock.Mock(side_effect=AssertionError('A disabled cloud gate must not start a service'))
        with (mock.patch.object(cloud_gate, 'AwsCli', return_value=api),
              mock.patch.object(cloud_gate_run, 'control_lock') as lock,
              mock.patch.object(cloud_gate_run, 'gate_deployment') as deployment):
            outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.TARGETED, full=False,
                                     module_time_limit_s=1800, service=service)
        reason = 'cloud gates are off (check the switch and lane in build_targets.conf)'
        self.assertEqual(outcome, cloud_gate.CloudDeclined(reason, 'aws_closed'))
        lock.assert_not_called()
        deployment.assert_not_called()
        service.assert_not_called()
        self.assertEqual(fake.commands, [])
        self.assertEqual([row['reason'] for row in self.fallback_rows()], [reason])

    def test_invalid_cloud_gate_switch_falls_back_with_config_error(self) -> None:
        self.configure_targets('enabled.claude-aws=invalid\n')
        service = mock.Mock(side_effect=AssertionError('An invalid switch must not start a service'))
        mode = gate.SuiteMode.GATE
        outcome = cloud_gate_run.run_cloud(self.repo, mode=mode, full=False, module_time_limit_s=1800,
                                       service=service, attempt=cloud_gate_run.CloudAttempt(self.state, mode))
        self.assertIsInstance(outcome, cloud_gate.CloudDeclined)
        assert isinstance(outcome, cloud_gate.CloudDeclined)
        self.assertIn("build_targets.conf: enabled.claude-aws='invalid':", outcome.reason)
        service.assert_not_called()

    def test_fallback_row_write_error_keeps_the_original_fallback(self) -> None:
        service = mock.Mock(side_effect=AssertionError('An absent stack needs no service'))
        with (mock.patch.object(cloud_gate, 'append_launch',
                                side_effect=PermissionError('fixture row write denied')) as append,
              redirect_stderr(StringIO()) as errors):
            outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=False,
                module_time_limit_s=cloud_gate.settings().number('module_time_limit_s'), service=service)
        self.assertEqual(outcome, cloud_gate.CloudDeclined('image or stack is absent', 'aws_closed'))
        self.assertEqual(errors.getvalue(), 'Cloud gate fallback row was not written: fixture row write denied\n')
        append.assert_called_once()
        service.assert_not_called()
        self.assertFalse((self.state / 'cloud-gate-launches.jsonl').exists())

    def fallback_rows(self) -> list[dict[str, object]]:
        return [row for row in ledger.CostLedger(self.state).launches() if row['result'] == 'fallback']

    def assert_aws_fallback_report(self, *reasons: str) -> None:
        expected: list[str] = []
        for row, reason in zip(self.fallback_rows(), reasons, strict=True):
            at = datetime.fromtimestamp(cast(float, row['time']), UTC)
            expected.append(f'- Cloud gate uses natedev: {reason} ({at:%Y-%m-%d %H:%M:%S UTC}, {row["mode"]}).')
        report = aws_report.gate_type_report(self.state, datetime.now(UTC).date().isoformat(), 2)
        self.assertCountEqual([line for line in report.tables if line.startswith('- Cloud gate uses natedev:')], expected)

    def test_early_fallback_records_without_an_attempt(self) -> None:
        for missing in ('deployment', 'image', 'template'):
            with self.subTest(missing=missing):
                deployment: dict[str, object] = {'image': 'fixture-image', 'template': 'fixture-template'}
                if missing != 'deployment':
                    _ = deployment.pop(missing)
                    cloud_gate.save(self.state / 'gate-deployment.json', dict(deployment))
                before = len(self.fallback_rows())
                service = mock.Mock(side_effect=AssertionError('No service may start'))
                outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.TARGETED, full=False,
                    module_time_limit_s=cloud_gate.settings().number('module_time_limit_s'), service=service)
                self.assertEqual(outcome, cloud_gate.CloudDeclined('image or stack is absent', 'aws_closed'))
                rows = self.fallback_rows()
                self.assertEqual(len(rows), before + 1)
                self.assertEqual((rows[-1]['attempt'], rows[-1]['reason'], rows[-1]['mode']),
                                 ('', 'image or stack is absent', gate.SuiteMode.TARGETED.value))
                self.assertEqual(rows[-1]['gate_job'], {'kind': 'GateJobNotRecorded'})
                self.assertIsInstance(rows[-1]['time'], (int, float))
                service.assert_not_called()

    def test_admission_and_preparation_errors_record_the_created_attempt(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        root = Path(gate.checked_git(self.repo, 'rev-parse', '--path-format=absolute', '--git-path', 'cloud-gates'))
        for phase, error in (('cloud_reservation', GateRefused('fixture admission refusal')),
                             ('prepare', GateRefused('The checkout changed after the test selection')),
                             ('prepare', cloud_gate_run.GateRequestRefused('selected modules are absent from the tested tree')),
                             ('prepare', OSError('fixture source read error'))):
            with (self.subTest(phase=phase, reason=str(error)),
                  mock.patch.object(cloud_gate_run, phase, side_effect=error)):
                before = len(self.fallback_rows())
                service = mock.Mock(side_effect=AssertionError('No service may start'))
                outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.TARGETED, full=False,
                    module_time_limit_s=cloud_gate.settings().number('module_time_limit_s'), service=service)
                # A request fault ends the run; any other error lets the run try AWS again after the wait.
                kind = 'run_ends' if isinstance(error, cloud_gate_run.GateRequestRefused) else 'temporary'
                self.assertEqual(outcome, cloud_gate.CloudDeclined(str(error), kind))
                rows = self.fallback_rows()
                self.assertEqual(len(rows), before + 1)
                self.assertEqual(rows[-1]['reason'], str(error))
                attempt = ledger.text(rows[-1], 'attempt')
                self.assertTrue(attempt)
                self.assertTrue((root / attempt).is_dir())
                self.assertFalse((root / attempt / 'request.json').exists())
                self.assertTrue(self.admission.callers_released())
                service.assert_not_called()

    def test_service_fallback_paths_record_one_final_reason(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        cases: tuple[tuple[dict[str, object], str], ...] = (
            ({}, 'The scaler service has no final result'),
            ({'status': 'fallback', 'reason': 'Spot capacity is unavailable in every configured region'},
             'Spot capacity is unavailable in every configured region'),
            ({'status': 'fallback', 'reason': 'fixture permission refusal'}, 'fixture permission refusal'),
            ({'status': 'fallback', 'reason': cloud_gate.GATE_REQUEST_EXPIRED_BEFORE_LAUNCH,
              'launch_unknown': {'region': 'us-east-2', 'instance_type': 'm7a.4xlarge', 'zone': 'us-east-2a'}},
             cloud_gate.GATE_REQUEST_EXPIRED_BEFORE_LAUNCH),
            ({'status': 'pending', 'reason': 'fixture pending cleanup'}, 'fixture pending cleanup'),
            ({'status': 'complete', 'result': {}}, 'The result differs from the current attempt'),
        )
        for reply, reason in cases:
            with self.subTest(reply=reply):
                attempts: list[str] = []
                def service(command: Sequence[str]) -> int:
                    folder = Path(command[command.index('--worker') + 1])
                    attempts.append(folder.name)
                    (folder / 'outcome.json').unlink(missing_ok=True)
                    if reply:
                        cloud_gate.save(folder / 'outcome.json', reply)
                    return 1
                before = len(self.fallback_rows())
                outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=True,
                    module_time_limit_s=cloud_gate.settings().number('module_time_limit_s'), service=service)
                self.assertEqual(outcome, cloud_gate.CloudDeclined(reason))
                rows = self.fallback_rows()
                self.assertEqual(len(rows), before + 1)
                self.assertEqual((rows[-1]['attempt'], rows[-1]['reason']), (attempts[-1], reason))
                self.assertEqual((rows[-1]['spot_price_reads'], rows[-1]['dropped_offers']), ([], []))
                self.assertEqual(rows[-1].get('launch_unknown'), reply.get('launch_unknown'))
                self.assertTrue(self.admission.callers_released())

    def test_offer_fallbacks_keep_the_worker_evidence(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        reads = [{'region': 'us-east-2', 'seconds': .25, 'used': True}]
        for reason, code in (
            ('No gate variant has a live Spot offer within the cap and available capacity', 'price_cap'),
            ('Spot capacity is unavailable in every configured region', 'InsufficientInstanceCapacity'),
        ):
            drops = [{'region': 'us-east-2', 'instance_type': 'm7a.4xlarge', 'zone': 'us-east-2a', 'reason': code}]

            def service(command: Sequence[str]) -> int:
                folder = Path(command[command.index('--worker') + 1])
                cloud_gate.save(folder / 'outcome.json', {'status': 'fallback', 'reason': reason,
                    'spot_price_reads': reads, 'dropped_offers': drops})
                return 0

            with self.subTest(reason=reason):
                before = len(self.fallback_rows())
                outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=False,
                                         module_time_limit_s=1800, service=service)
                self.assertEqual(outcome, cloud_gate.CloudDeclined(reason))
                rows = self.fallback_rows()
                self.assertEqual(len(rows), before + 1)
                self.assertEqual((rows[-1]['spot_price_reads'], rows[-1]['dropped_offers']), (reads, drops))

    def test_worker_exit_without_receipt_preserves_aws_report_text(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        invocation = 'a' * 32
        mode = gate.SuiteMode.GATE

        for saved_reason in ('', 'fixture worker refusal'):
            def service(command: Sequence[str]) -> int:
                folder = Path(command[command.index('--worker') + 1])
                with mock.patch.dict(os.environ, {**service_environment(command), 'INVOCATION_ID': invocation}):
                    self.assertTrue(process_stop.start_gate_controller())
                if saved_reason:
                    cloud_gate.save(folder / 'outcome.json', {'status': 'fallback', 'reason': saved_reason})
                return int(bool(saved_reason))

            reason = saved_reason or 'The scaler service has no final result'
            with self.subTest(saved_reason=saved_reason), redirect_stderr(StringIO()) as errors:
                outcome = cloud_gate_run.run(self.repo, mode=mode, full=True, module_time_limit_s=1800, service=service)
                self.assertEqual(outcome, cloud_gate.CloudDeclined(reason))
                row = self.fallback_rows()[-1]
                unit = 'cloud-gate-' + ledger.text(row, 'attempt')
                self.assertIn(f'Its cause is in the cleanup log: {unit}.', errors.getvalue())

        self.assert_aws_fallback_report('The scaler service has no final result', 'fixture worker refusal')

    def test_controller_start_failure_ends_the_run_with_its_cause(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        home = self.root / 'test-home'
        home.mkdir()
        diagnostics = ('Running as unit: cloud-gate-fixture.service\n'
                       'Failed at step CHDIR: No such file or directory\n')
        reason = ('The AWS gate controller could not start. systemd-run exited with status 200. '
                  + ' '.join(diagnostics.split()))
        process = mock.MagicMock(stderr=StringIO(diagnostics), wait=mock.Mock(return_value=200))
        popen = mock.Mock(return_value=process)
        with (PlacementFixture() as fixture, redirect_stderr(StringIO()),
              mock.patch.dict(os.environ, {'AWS_TARGET_CONFIG': str(self.settings)}),
              mock.patch.object(store, 'host_name', return_value=fixture.server.host),
              mock.patch.object(fixture.server, '_dispatch_settlement_probe', return_value=None),
              mock.patch.object(cloud_gate_run, 'subprocess', mock.Mock(wraps=subprocess,
                  Popen=popen, PIPE=subprocess.PIPE, SubprocessError=subprocess.SubprocessError)),
              mock.patch.object(cloud_gate, 'AwsCli', side_effect=AssertionError('No AWS call may start'))):
            _ = os.environ.pop(process_stop.DETACHED_SLICE_ENV, None)
            book = ledger.CostLedger(self.state)
            assignment, binding, sidecar = assigned_cloud_fixture(fixture, book, ('gate.py', '--tests-only'))
            request = fixture.server.placement_requests[assignment.episode]
            text_setting(fixture.root / 'cloud_gate.conf', 'regions', conf.read(binding.account_settings).text('region'))
            cloud_gate.save(book.path, {'version': -1})
            queue_home = os.environ['HOME']

            def queue_call(message: wire.ConsumePermission | wire.ExecutionReport) -> wire.Reply:
                with mock.patch.dict(os.environ, {'HOME': queue_home}):
                    reply, = fixture.server.handle_request(message)
                return reply

            with (mock.patch.dict(os.environ, {'HOME': str(home), 'BUILDLOG_PLACEMENT_SIDECAR': str(sidecar)}),
                  mock.patch.object(admission_client, 'consume_permission', side_effect=queue_call),
                  mock.patch.object(admission_client, 'report_execution', side_effect=queue_call) as report,
                  self.assertRaises(cloud_gate_run.GateRequestRefused) as raised):
                _ = cloud_gate_run.route(self.repo, mode=gate.SuiteMode.GATE, full=False,
                                     module_time_limit_s=1800, assignment=assignment)

            self.assertEqual(str(raised.exception), reason)
            popen.assert_called_once()
            command = cast(Sequence[str], popen.call_args.args[0])
            self.assertFalse((home / '.claude').exists())
            working_directory, = (Path(word.removeprefix('--working-directory=')) for word in command
                                  if word.startswith('--working-directory='))
            self.assertEqual(working_directory, Path(cloud_gate.__file__).resolve().parents[2])
            self.assertTrue(working_directory.is_dir())
            report.assert_called_once()
            sent = cast(wire.ExecutionReport, report.call_args.args[0])
            self.assertEqual(sent.outcome, placement.AttemptCancelled(reason))
            self.assertIsInstance(sent.path, placement.DispatchPathPending)
            reply, = fixture.server.handle_request(request)
            assert isinstance(reply, wire.DispatchStatus), reply
            self.assertEqual((reply.assignment, reply.reason, reply.retry),
                             (assignment, reason, placement.DoNotRetry(reason)))

    def test_controller_outside_run_slice_ends_the_gate_once(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        target = aws_gate_assignment()
        binding, sidecar = self.route_binding(target.assignment)
        service = mock.Mock(side_effect=AssertionError('The service must not start'))

        def run_command(_args: gate.GateArguments, _target: gate.GateTarget) -> int:
            result = cloud_gate_run.route(self.repo, mode=gate.SuiteMode.GATE, full=True,
                                          module_time_limit_s=1800, assignment=target.assignment)
            return int(not result.passed)

        with (mock.patch.dict(os.environ, {process_stop.DETACHED_SLICE_ENV: 'builds-detached-other.slice',
                  'BUILDLOG_PLACEMENT_SIDECAR': str(sidecar), 'BUILDLOG_PLACEMENT_FILE': str(self.root / 'assignment')}),
              mock.patch.object(process_stop, 'cgroup_path', return_value=Path('/builds.slice/fixture.scope')),
              mock.patch.object(gate, 'checked_gate_target', return_value=target),
              mock.patch.object(gate, 'run_gate_command', side_effect=run_command),
              mock.patch.object(admission_client, 'consume_permission',
                                return_value=wire.FirstAuthorization(target.assignment, binding.claim)),
              mock.patch.object(admission_client, 'report_execution') as report,
              mock.patch.object(cloud_gate_run, 'run', side_effect=partial(cloud_gate_run.run, service=service)),
              redirect_stderr(StringIO()) as errors):
            status = gate.main(['--tests-only', '--repo', str(self.repo)])

        self.assertEqual(status, 1, errors.getvalue())
        service.assert_not_called()
        report.assert_called_once()
        sent = cast(wire.ExecutionReport, report.call_args.args[0])
        self.assertTrue(sent.aws_run_word_refused)
        self.assertIsInstance(sent.outcome, placement.AttemptCancelled)
        self.assertRegex(errors.getvalue(), r'\AREFUSED: cloud-gate-[^\n]+: the caller is outside its run slice\n\Z')

    def test_controller_exit_after_submission_can_retry(self) -> None:
        record = self.root / 'fixture.controller'
        command = ['systemd-run', f'--setenv={process_stop.GATE_CONTROLLER_ENV}={record}', '--worker']
        detail = 'The AWS ledger migration is in progress'
        process = mock.MagicMock(stderr=StringIO(f'Running as unit: cloud-gate-fixture.service\n{detail}\n'),
                                 wait=mock.Mock(return_value=1))
        with (mock.patch.object(subprocess, 'Popen', return_value=process), redirect_stderr(StringIO()) as errors):
            self.assertEqual(cloud_gate_run.run_user_service(command), 1)
        self.assertIn(detail, errors.getvalue())

    def test_controller_stop_exceptions_do_not_enter_aws_report_text(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        cases = (process_stop.GateControllerStopFailed, process_stop.GateControllerBusy,
                 process_stop.GateControllerCleanupUnconfirmed, process_stop.GateControllerRegistrationFailed)
        reason = 'The scaler service has no final result'
        for kind in cases:
            detail = f'cloud-gate-fixture: {kind.__name__}'
            with (self.subTest(kind=kind), redirect_stderr(StringIO()) as errors,
                  mock.patch.object(cloud_gate_run, 'run_gate_controller', side_effect=kind(detail))):
                outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=True, module_time_limit_s=1800)
                self.assertEqual(outcome, cloud_gate.CloudDeclined(reason))
                self.assertEqual(errors.getvalue(), detail + '\n')

        self.assert_aws_fallback_report(*(reason for _kind in cases))

    def test_busy_controller_allows_another_placement(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        assignment = aws_gate_assignment().assignment
        binding, sidecar = self.route_binding(assignment)
        busy = process_stop.GateControllerBusy('fixture: the controller submission is busy')
        with (mock.patch.dict(os.environ, {'BUILDLOG_PLACEMENT_SIDECAR': str(sidecar)}),
              mock.patch.object(admission_client, 'consume_permission',
                                return_value=wire.FirstAuthorization(assignment, binding.claim)),
              mock.patch.object(admission_client, 'report_execution') as report,
              mock.patch.object(process_stop.GateController, 'register', side_effect=busy),
              redirect_stderr(StringIO()), self.assertRaises(gate.AwsGateTookNoRun)):
            _ = cloud_gate_run.route(self.repo, mode=gate.SuiteMode.GATE, full=True,
                                     module_time_limit_s=1800, assignment=assignment)
        report.assert_called_once()
        sent = cast(wire.ExecutionReport, report.call_args.args[0])
        self.assertFalse(sent.aws_run_word_refused)
        refusal = sent.outcome
        assert isinstance(refusal, placement.PrelaunchRefused), refusal
        self.assertIsInstance(placement.retry_decision(assignment.destination, refusal.reason, 0, 0,
                                                       refusal.decline_kind), placement.RetryAt)

    def test_controller_registration_write_error_uses_neutral_fallback_reason(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        detail = 'fixture registration write failed'
        reason = 'The scaler service has no final result'
        write = mock.Mock(side_effect=OSError(detail))
        service = mock.Mock(side_effect=AssertionError('The service must not start'))
        with (mock.patch.object(process_stop, 'atomic_file', SimpleNamespace(write_text_atomic=write)),
              redirect_stderr(StringIO()) as errors):
            outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=True,
                                     module_time_limit_s=1800, service=service)
        write.assert_called_once()
        service.assert_not_called()
        self.assertIn(detail, errors.getvalue())
        self.assertEqual(outcome, cloud_gate.CloudDeclined(reason))
        self.assertEqual(self.fallback_rows()[-1]['reason'], reason)
        self.assert_aws_fallback_report(reason)

    def test_worker_stop_that_leaves_unit_active_retains_the_dispatch(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        assignment = aws_gate_assignment().assignment
        binding, sidecar = self.route_binding(assignment)
        journal = gate_dispatch.GateDispatchJournal(binding.journal)
        invocation = 'a' * 32
        active = process_stop.UserUnitReading(process_stop.UserUnitState.LIVE, invocation, '')
        reason = 'The scaler service has no final result'
        pending = placement.DispatchPathPending('The AWS worker holds the dispatch lock')

        def service(command: Sequence[str]) -> int:
            folder = Path(command[command.index('--worker') + 1])
            self.assertEqual(journal.read().folders, (folder,))
            with mock.patch.dict(os.environ, {**service_environment(command), 'INVOCATION_ID': invocation}):
                self.assertTrue(process_stop.start_gate_controller())
            self.assertIs(worker.enter_context(journal.lock()), LockResult.ACQUIRED)
            cloud_gate.save(folder / 'outcome.json', {'status': 'box-failed', 'reason': 'fixture retry'})
            return 1

        stop = mock.Mock(return_value=subprocess.CompletedProcess[str]([], 0, '', 'fixture unit is active'))
        with (ExitStack() as worker, redirect_stderr(StringIO()) as errors,
              mock.patch.dict(os.environ, {'BUILDLOG_PLACEMENT_SIDECAR': str(sidecar)}),
              mock.patch.object(admission_client, 'consume_permission',
                                return_value=wire.FirstAuthorization(assignment, binding.claim)),
              mock.patch.object(admission_client, 'report_execution') as report,
              mock.patch.object(cloud_gate_run, 'run', side_effect=partial(cloud_gate_run.run, service=service)),
              mock.patch.object(process_stop, 'read_user_unit', return_value=active) as read_unit,
              mock.patch.object(process_stop, 'subprocess',
                                SimpleNamespace(run=stop, SubprocessError=subprocess.SubprocessError)),
              self.assertRaises(gate.AwsGateLaunchPending) as raised):
            _ = cloud_gate_run.route(self.repo, mode=gate.SuiteMode.GATE, full=True, module_time_limit_s=1800,
                                 assignment=assignment)

        record = journal.read()
        folder, = record.folders
        unit = cloud_gate_run.gate_unit(folder)
        stop.assert_called_once_with(['systemctl', '--user', 'stop', unit], env=mock.ANY, check=False,
                                     capture_output=True, text=True, timeout=mock.ANY)
        self.assertEqual(read_unit.call_args_list, [mock.call(unit, mock.ANY)] * 2)
        self.assertIn(f'{unit}: the unit did not end. fixture unit is active', errors.getvalue())
        self.assertEqual(str(raised.exception), f'{pending.reason}. {reason}')
        report.assert_called_once()
        sent = cast(wire.ExecutionReport, report.call_args.args[0])
        self.assertEqual((sent.claim, sent.outcome, sent.path), (binding.claim, placement.AttemptDeclined(reason), pending))
        self.assertEqual(record.state, 'prelaunch')
        self.assert_aws_fallback_report(reason)

    def test_active_controller_without_dispatch_lock_keeps_the_queue_claim(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        invocation = 'a' * 32
        description = ''
        controller_record = Path()

        def service(command: Sequence[str]) -> int:
            nonlocal description, controller_record
            folder = Path(command[command.index('--worker') + 1])
            description, = (value.removeprefix('--description=') for value in command
                            if value.startswith('--description='))
            controller_record = Path(service_environment(command)[process_stop.GATE_CONTROLLER_ENV])
            # The worker waits for the attempt lock before it writes its invocation.
            _ = attempt_lock.enter_context(control_lock(folder))
            return 1

        def active_unit(_unit: str, _timeout: float) -> process_stop.UserUnitReading:
            return process_stop.UserUnitReading(process_stop.UserUnitState.LIVE, invocation, description)

        with (PlacementFixture() as fixture, ExitStack() as attempt_lock, redirect_stderr(StringIO()),
              mock.patch.dict(os.environ, {'AWS_TARGET_CONFIG': str(self.settings)}),
              mock.patch.object(store, 'host_name', return_value=fixture.server.host),
              mock.patch.object(fixture.server, '_dispatch_settlement_probe', return_value=None),
              mock.patch.object(cloud_gate_run, 'run', side_effect=partial(cloud_gate_run.run, service=service)),
              mock.patch.object(process_stop, 'read_user_unit', side_effect=active_unit) as read_unit,
              mock.patch.object(process_stop, 'subprocess', SimpleNamespace(
                  run=mock.Mock(return_value=subprocess.CompletedProcess[str]([], 0, '', '')),
                  SubprocessError=subprocess.SubprocessError))):
            _ = os.environ.pop(process_stop.DETACHED_SLICE_ENV, None)
            assignment, binding, sidecar = assigned_cloud_fixture(fixture, ledger.CostLedger(self.state),
                                                                   ('gate.py', '--tests-only'))
            text_setting(fixture.root / 'cloud_gate.conf', 'regions', conf.read(binding.account_settings).text('region'))
            journal = gate_dispatch.GateDispatchJournal(binding.journal)
            key = execution_identity.attempt_key(assignment.episode, assignment.attempt)

            def consume(request: wire.ConsumePermission) -> wire.FirstAuthorization:
                reply, = fixture.server.handle_request(request)
                assert isinstance(reply, wire.FirstAuthorization), reply
                return reply

            def report(request: wire.ExecutionReport) -> None:
                self.assertIsInstance(request.outcome, placement.AttemptDeclined)
                self.assertIsInstance(request.path, placement.DispatchPathPending)
                before = read_unit.call_count
                _ = fixture.server.handle_request(request)
                self.assertEqual(read_unit.call_count, before)

            with (mock.patch.dict(os.environ, {'BUILDLOG_PLACEMENT_SIDECAR': str(sidecar)}),
                  mock.patch.object(admission_client, 'consume_permission', side_effect=consume),
                  mock.patch.object(admission_client, 'report_execution', side_effect=report) as publish,
                  self.assertRaisesRegex(gate.AwsGateLaunchPending, 'launch settlement is pending')):
                _ = cloud_gate_run.route(self.repo, mode=gate.SuiteMode.GATE, full=True, module_time_limit_s=1800,
                                     assignment=assignment)
            publish.assert_called_once()
            self.assertEqual(fixture.server.current_assignments.get(assignment.episode), key)
            self.assertEqual(journal.read().state, 'prelaunch')
            with journal.lock(wait=False) as access:
                self.assertIs(access, LockResult.ACQUIRED)

            controller = process_stop.GateController.read(controller_record)
            self.assertFalse(controller_record.with_suffix('.started').exists())
            end_record = controller_record.with_suffix('.ended')
            _ = end_record.write_text('b' * 32 + '\n')
            self.assertIsInstance(journal.settle(binding.claim, journal.read().holder), placement.DispatchPathPending)
            read_unit.side_effect = None
            read_unit.return_value = process_stop.UserUnitReading(process_stop.UserUnitState.ENDED, invocation, description)
            with self.assertRaises(process_stop.GateControllerCleanupUnconfirmed):
                controller.stop()
            self.assertEqual(end_record.read_text().strip(), invocation)
            self.assertFalse(controller_record.with_suffix('.clean').exists())
            read_unit.reset_mock()
            request = wire.SettlementRequest(assignment)
            self.assertEqual(fixture.server.handle_request(request), [wire.Ok()])
            read_unit.assert_not_called()
            self.assertNotIn(assignment.episode, fixture.server.current_assignments)
            self.assertEqual(journal.read().state, 'no launch')

    def test_cloud_admission_uses_route_identity_and_no_local_memory(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        self.admission.free(0)
        requests: list[wire.AdmitRequest] = []
        admit = admission_client.admit
        def record(request: wire.AdmitRequest, on_wait: Callable[[wire.Wait], None],
                   refresh: Callable[[], wire.AdmitRequest], *,
                   _attempt: Callable[[], None]) -> wire.Admitted | wire.Refused | admission_client.LeftQueue:
            requests.append(request)
            return admit(request, on_wait, refresh, _attempt=_attempt)
        def service(command: Sequence[str]) -> int:
            record, = self.admission.caller_reservations().values()
            self.assertEqual(record.need, 0)
            sidecar = Path(command[command.index('--sidecar') + 1])
            self.assertEqual(str(sidecar), requests[-1].sidecar)
            self.assertIsInstance(cloud_progress.read(sidecar), cloud_progress.NoCloudProgress)
            reading = admission_client.view()
            assert isinstance(reading, wire.CloudQueueRead)
            row, = reading.cloud
            self.assertEqual(row.wait, wire.CloudSlotWait(1, reading.cloud_slots, ReservedCloudSlot()))
            folder = Path(command[command.index('--worker') + 1])
            self.assertEqual(cloud_gate.read(folder / 'request.json')['gate_job'],
                             json.loads(wire.encode_record(record.gate_job)))
            cloud_gate.save(folder / 'outcome.json', {'status': 'fallback', 'reason': 'capacity'})
            return 0
        with mock.patch.object(admission_client, 'admit', side_effect=record):
            for mode, job in ((gate.SuiteMode.GATE, StepJob('integrate', unit='fixture', branch='integration')),
                              (gate.SuiteMode.TARGETED, StepJob('test-all'))):
                outcome = cloud_gate_run.run(self.repo, mode=mode, full=True, module_time_limit_s=1800,
                                         service=service, gate_job=job)
                self.assertIsInstance(outcome, cloud_gate.CloudDeclined)
                self.assertTrue(self.admission.callers_released())
                request = requests[-1]
                self.assertEqual(request.place, wire.CloudPlace('aws'))
                self.assertEqual(request.identity.step, mode.value)
                self.assertEqual(request.identity.job, job)
                self.assertEqual(self.fallback_rows()[-1]['gate_job'], json.loads(wire.encode_record(job)))
                self.assertEqual(request.owner.pid, os.getpid())
                self.assertEqual(request.run, wire.RunIdentity(request.owner.pid, request.owner.start_time))

    def route_binding(self, assignment: placement.PlacementAssignment) -> tuple[gate_dispatch.GateDispatchBinding, Path]:
        claim = placement.assigned_claim_reference(assignment)
        sidecar = self.root / f'progress-{claim.claim_id}'
        binding = gate_dispatch.GateDispatchBinding(claim, self.root / 'queue' / f'{claim.claim_id}.json',
            self.state, conf.path('build_targets'), self.settings)
        binding.publish(gate_dispatch.gate_dispatch_binding_path(sidecar))
        return binding, sidecar

    def test_cloud_refusal_uses_the_assigned_slot_and_closes_the_booking(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image',
            'template': 'fixture-template', 'bucket': 'fixture-bucket', 'security_group': 'fixture-group',
            'deployment_id': 'fixture', 'revision': 'fixture', 'version': '1',
            'subnets': [{'id': 'fixture-subnet', 'zone': 'fixture-zone'}]})
        target = aws_gate_assignment()
        assignment = target.assignment
        _ = write_config_fixture(conf.path('build_targets'),
            'targets=aws\nkind.aws=scaler\nenabled.aws=on\nlanes.aws.claude_commands=8\nsettings.aws=cloud_gate.conf\n'
            + 'needs.aws.claude_commands=cpu\ncap.aws.claude_commands=0.80\n')
        binding, sidecar = self.route_binding(assignment)
        claim = binding.claim
        item = ItemRecord('L2467', 'SUBMITTED')
        journal = gate_dispatch.GateDispatchJournal(binding.journal)
        book = ledger.CostLedger(binding.directory)
        book.record_inventory(ledger.ResourceInventory(int(time.time()), (), 'fixture', builder_removed=True))
        fake = FakeGateAws()
        fake.refusals = ['An error occurred (InsufficientInstanceCapacity) when calling the RunInstances operation'] * 20

        def transport(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if 'run-instances' in arguments and not fake.launches:
                folder, = journal.read().folders
                bookings = book.gate_claim_reservations(claim.claim_id)
                self.assertEqual(len(bookings), 1, 'The assigned claim needs one booking before launch')
                booked, = bookings
                self.assertEqual(booked.attempt, folder.name)
                self.assertEqual(booked.placement_claim, claim.claim_id)
                self.assertIsInstance(booked.state, ledger.GateLaunchPending)
            return fake(arguments, **options)

        def service(command: Sequence[str]) -> int:
            self.assertTrue(self.admission.callers_released())
            folder = Path(command[command.index('--worker') + 1])
            self.assertNotEqual(folder.name, claim.claim_id)
            self.assertEqual(journal.read().folders, (folder,))
            request = cloud_gate.read(folder / 'request.json')
            self.assertEqual(request['placement_claim'], claim.claim_id)
            self.assertEqual(request['item'], {'item': 'L2467', 'source': 'SUBMITTED'})
            with mock.patch.object(sys, 'argv', ['cloud_gate', *command[command.index('--worker'):]]):
                return cloud_gate.main()

        api = AwsCli('fixture', 'us-east-2', 1, execute=transport)
        with (mock.patch.dict(os.environ, {'BUILDLOG_PLACEMENT_SIDECAR': str(sidecar),
                                          'BUILDLOG_PLACEMENT_FILE': str(self.root / 'assignment.json')}),
              mock.patch.object(admission_client, 'consume_permission',
                                return_value=wire.FirstAuthorization(assignment, claim, item=item)),
              mock.patch.object(admission_client, 'report_execution') as report,
              mock.patch.object(cloud_gate_run, 'run', side_effect=partial(cloud_gate_run.run, service=service)),
              mock.patch.object(cloud_gate_run, 'cloud_reservation') as legacy,
              mock.patch.object(cloud_gate, 'AwsCli', return_value=api),
              mock.patch.object(gate, 'run_suites') as local,
              self.assertRaisesRegex(gate.AwsGateTookNoRun, 'capacity')):
            _ = gate.run_gate_suites(self.repo, full=True, mode=gate.SuiteMode.TARGETED, target=target)
        self.assertTrue(fake.launches)
        self.assertIn(self.state, self.launch_watch_starts)
        legacy.assert_not_called()
        local.assert_not_called()
        report.assert_called_once()
        sent = cast(wire.ExecutionReport, report.call_args.args[0])
        self.assertEqual((sent.assignment, sent.claim), (assignment, claim))
        self.assertIsInstance(sent.path, placement.DispatchPathSettled)
        self.assertIsInstance(sent.evidence, execution_identity.ExecutionNotStarted)
        self.assertEqual(sent.outcome, placement.PrelaunchRefused(
            'AWS gate took no run. Spot capacity is unavailable in every configured region'))
        self.assertEqual(journal.read().state, 'no launch')
        booked, = book.gate_claim_reservations(claim.claim_id)
        self.assertIsInstance(booked.state, ledger.GateAbsent)
        self.assertTrue(self.admission.callers_released())

    def test_unknown_checkout_modes_refuse_without_starting_the_cloud_service(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        runner = self.repo / 'scripts/production/gate.py'
        source = runner.read_text()
        _ = runner.write_text(source.replace('"gate"', '"other-gate"').replace('"test-affected"', '"other-affected"'))
        _ = gate.checked_git(self.repo, 'add', '.')
        _ = gate.checked_git(self.repo, 'commit', '-qm', 'Use suite mode values this code does not read')
        for mode in gate.SuiteMode:
            target = aws_gate_assignment(mode.value)
            binding, sidecar = self.route_binding(target.assignment)
            claim = binding.claim
            with (self.subTest(mode=mode),
                  mock.patch.dict(os.environ, {'BUILDLOG_PLACEMENT_SIDECAR': str(sidecar),
                                              'BUILDLOG_PLACEMENT_FILE': str(self.root / 'assignment.json')}),
                  mock.patch.object(cloud_gate_run, 'run_service', side_effect=AssertionError('No cloud service may start')) as service,
                  mock.patch.object(cloud_gate, 'AwsCli', side_effect=AssertionError('No AWS call may start')),
                  mock.patch.object(admission_client, 'consume_permission', return_value=wire.FirstAuthorization(target.assignment, claim)),
                  mock.patch.object(admission_client, 'report_execution') as report,
                  mock.patch.object(gate, 'run_suites') as local, redirect_stdout(StringIO())):
                before = len(self.fallback_rows())
                reason = cloud_gate_run.old_candidate_reason(mode)
                with self.assertRaisesRegex(GateRefused, reason) as refused:
                    _ = gate.run_gate_suites(self.repo, full=True, mode=mode, target=target)
                self.assertNotIsInstance(refused.exception, gate.AwsGateTookNoRun)
                local.assert_not_called()
                service.assert_not_called()
                report.assert_called_once()
                sent = cast(wire.ExecutionReport, report.call_args.args[0])
                self.assertEqual(sent.claim, claim)
                self.assertIsInstance(sent.path, placement.DispatchPathSettled)
                self.assertIsInstance(sent.evidence, execution_identity.ExecutionNotStarted)
                self.assertEqual(sent.outcome, placement.AttemptCancelled(reason))
                self.assertTrue(sent.aws_run_word_refused)
                journal = gate_dispatch.GateDispatchJournal(binding.journal).read()
                self.assertEqual(journal.state, 'no launch')
                self.assertEqual(journal.folders, ())
                book = ledger.CostLedger(binding.directory)
                self.assertFalse(book.path.exists())
                rows = self.fallback_rows()
                self.assertEqual(len(rows), before + 1)
                self.assertEqual((rows[-1]['mode'], rows[-1]['reason']), (mode.value, reason))
                self.assertTrue(self.admission.callers_released())

    def test_cloud_refusal_releases_the_cloud_slot(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        def service(command: Sequence[str]) -> int:
            record, = self.admission.caller_reservations().values()
            self.assertEqual(record.need, 0)
            folder = Path(command[command.index('--worker') + 1])
            cloud_gate.save(folder / 'outcome.json', {'status': 'fallback', 'reason': 'capacity'})
            return 0
        outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.TARGETED, full=True,
                                 module_time_limit_s=1800, service=service)
        self.assertEqual(outcome, cloud_gate.CloudDeclined('capacity'))
        self.assertTrue(self.admission.callers_released())

    def test_cloud_service_error_releases_its_slot(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        gone = process_stop.UserUnitReading(process_stop.UserUnitState.GONE, '', '')
        for tree_error in (False, True):
            with (self.subTest(tree_error=tree_error),
                  mock.patch.object(process_stop, 'read_user_unit', return_value=gone),
                  mock.patch.object(cloud_gate_run, 'working_tree', wraps=cloud_gate_run.working_tree,
                                    side_effect=affected_modules.GraphError('fixture tree error') if tree_error else None)):
                service = mock.Mock(side_effect=OSError('fixture service error'))
                outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=True,
                                         module_time_limit_s=1800, service=service)
                self.assertIsInstance(outcome, cloud_gate.CloudDeclined)
                self.assertTrue(self.admission.callers_released())
                if tree_error:
                    self.assertEqual(outcome, cloud_gate.CloudDeclined('fixture tree error'))
                    service.assert_not_called()

    def test_route_uses_installed_limit_and_handles_missing_results(self) -> None:
        cloud_gate.save(self.state / 'gate-deployment.json', {'image': 'fixture-image', 'template': 'fixture-template'})
        outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=True, module_time_limit_s=1800,
                                 service=lambda _command: 0)
        self.assertIsInstance(outcome, cloud_gate.CloudDeclined)
        self.assertTrue(self.admission.callers_released())

        checkout_account = self.settings.read_text()
        numeric_settings(self.settings, {'daily_limit_usd': '.01'})
        checkout = self.repo / 'config'
        checkout.mkdir(exist_ok=True)
        for source in self.root.glob('*.conf'):
            _ = (checkout / source.name).write_bytes(source.read_bytes())
        # The checkout now selects the copied pin instead of the original fixture pin.
        _ = fixture_pack(self.state, conf.read(checkout / 'style_reader.conf').text(style_tools.KEY))
        for missing_minimum in (True, False):
            with self.subTest(missing_minimum=missing_minimum):
                contents = checkout_account
                if missing_minimum:
                    contents = '\n'.join(line for line in contents.splitlines()
                                         if not line.startswith('box_minimum_seconds=')) + '\n'
                _ = (checkout / 'aws_target.conf').write_text(contents)
                fake = FakeGateAws()
                now = int(time.time())
                book = ledger.CostLedger(self.state)
                book.record_inventory(ledger.ResourceInventory(now, (ledger.PricedResource('fixture-fixed', Decimal(0)),), 'fixture'))
                book.observe(ledger.InstanceObservation(now, 'stopped', 'fixture'))
                def service(command: Sequence[str]) -> int:
                    folder = Path(command[command.index('--worker') + 1])
                    request = cloud_gate.read(folder / 'request.json')
                    run = gate.GateRun(tuple(gate.GateJobResult('fixture', path.name, 0, 1, '')
                                             for _, path in self.modules), 1, 1)
                    fake.result = {key: request[key] for key in ('attempt', 'commit', 'tree')}
                    fake.result.update(host='fixture-guest', verdict='pass', gate=gate_box.encode_run(run),
                        record=gate_box.completion_record(run, ledger.text(request, 'attempt'),
                            ledger.text(request, 'commit'), ledger.text(request, 'tree'), 'fixture-guest', now, now + 1, 'gate'))
                    api = AwsCli('build-scaler', 'fixture-region', 1, execute=fake)
                    arguments = list(command[command.index('--worker'):])
                    with (mock.patch.object(cloud_gate, 'AwsCli', return_value=api),
                          mock.patch.object(sys, 'argv', ['cloud-gate', *arguments])):
                        return cloud_gate.main()
                deployment: dict[str, object] = {'image': 'fixture-image', 'template': 'fixture-template',
                    'deployment_id': 'fixture', 'bucket': 'fixture-bucket', 'version': '1',
                    'security_group': 'fixture-group', 'revision': 'fixture-revision',
                    'subnets': [{'id': 'fixture-a', 'zone': 'a'}]}
                cloud_gate.save(self.state / 'gate-deployment.json', deployment)
                before = len(self.fallback_rows())
                with mock.patch.dict(os.environ, {'CONF_DIR': str(checkout)}):
                    outcome = cloud_gate_run.run(self.repo, mode=gate.SuiteMode.GATE, full=True,
                                             module_time_limit_s=1800, service=service)
                self.assertEqual(outcome, cloud_gate.CloudDeclined('daily_limit'))
                self.assertEqual(fake.launches, [])
                self.assertEqual(len(self.fallback_rows()), before + 1)
                row = ledger.mapping(cast(object, json.loads(book.launch_history_path.read_text().splitlines()[-1])))
                self.assertEqual((row['result'], row['reason']), ('fallback', 'daily_limit'))
                locks = ledger.rows(row, ledger.GATE_COST_LEDGER_LOCKS_FIELD)
                self.assertEqual(sum(lock['step'] == 'prepare_gate_booking' for lock in locks), 1)
                self.assertTrue(self.admission.callers_released())
