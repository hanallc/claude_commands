"""Test Mac Linux stream."""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import timedelta
import io
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
from threading import Event, Thread
import time
from types import CodeType
from typing import cast
from typing import final
import unittest
from unittest.mock import call, patch
from scripts.aws_target import cloud_gate_run
from scripts.build_hold.owning_session import OwningSession
from scripts.build_queue import (
    admission_client, admission_protocol as wire, admission_service, execution_identity, mac_run, placement,
)
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, StepJob
from scripts.build_targets import build_targets, mac_linux, target_config
from scripts.buildlog import machine_watch, store
from scripts.lib import atomic_file, conf, process_start
from scripts.lib.test_hang_guard import LauncherHangGuard, TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.mac_test import claim_state, eligibility, mac_test, offload
from scripts.production.gate_routes import ALL_MODULES, GateResultUnknown, GateRun, RecordSelection, SuiteMode
from scripts.build_targets.mac_linux_test_support import (
    CHECKOUT, FIXTURE_CLAIM,
)
from scripts.build_targets.test_mac_linux import MacLinuxRouteFixture


@final
class MacLinuxRouteTests(MacLinuxRouteFixture):
    def test_stream_preserves_stdout_and_all_stderr_bytes(self) -> None:
        output = b'reply\n' * 16000
        errors = b'first\r\ninvalid byte: \xff\n' * 5000 + b'last'
        bootstrap = b'x' * 100000
        program = ('import sys; sys.stdout.buffer.write(b"reply\\n" * 16000); '
                   + 'sys.stderr.buffer.write(b"first\\r\\ninvalid byte: \\xff\\n" * 5000 + b"last"); '
                   + 'assert sys.stdin.buffer.read() == b"x" * 100000')
        armed = mac_linux.ArmedGuestAttempt('stream-attempt', 'f' * 32, 'boot-id', 10, 'guest', '/fixture/checkout')
        dispatch = self.guest_dispatch()
        with mac_linux.guest_link() as link:
            result = mac_linux.stream_guest_bundle(self.repo, [sys.executable, '-c', program], bootstrap, 5,
                                                   link, armed, dispatch)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, output, errors))

    def test_a_targeted_run_without_the_natedev_module_list_fails_before_ssh(self) -> None:
        result = mac_linux.route(self.repo, mode=SuiteMode.TARGETED, full=False, selected=ALL_MODULES,
                                 record=RecordSelection('full'), module_time_limit_s=3,
                                 gate_job=GATE_JOB_NOT_RECORDED, assignment=self.placed)
        self.assertEqual(result, 'mac-linux: the targeted run has no module list from the natedev selection')
        self.assert_guest_clean()

    def test_a_candidate_without_the_current_suite_mode_values_fails_before_ssh(self) -> None:
        routes = self.repo / 'scripts/production/gate_routes.py'
        _ = routes.write_text(routes.read_text().replace('"gate"', '"other-gate"')
                              .replace('"test-affected"', '"other-affected"'))
        _ = self.git('commit', '-qam', 'Use suite mode values this code does not read')
        result = self.route()
        self.assertEqual(result, 'mac-linux: ' + cloud_gate_run.old_candidate_reason(SuiteMode.GATE))
        self.assertIn('Merge main first.', str(result))
        self.assert_guest_clean()

    def test_mac_claim_refuses_another_sessions_block(self) -> None:
        paths = claim_state.state_paths('mac')
        paths.directory.mkdir()
        now = mac_test.utc_now()
        delivery = claim_state.RecordedSession('block-owner', 'fixture-owner')
        showrunner = claim_state.NoShowrunner()
        expires = now + timedelta(hours=1)
        pending = claim_state.PendingMacBlock('fixture-owner', 'fixture block', now, expires, delivery,
                                              showrunner, 'not_configured', claim_state.WaitingOnCiJob())
        active = claim_state.ActiveMacBlock('fixture-owner', 'fixture block', now, expires, delivery,
                                            showrunner, 'not_configured', claim_state.FreeMessageNotNeeded())
        with patch.object(claim_state, 'submitting_session', return_value=OwningSession('submitting-session')):
            for block in (pending, active):
                with self.subTest(state=type(block).__name__):
                    mac_test.write_block(paths.block, block)
                    with self.assertRaisesRegex(mac_run.MacRunRefused, 'blocked by .*fixture block'):
                        with mac_run.held(self.repo, 'mac', SuiteMode.GATE, GATE_JOB_NOT_RECORDED):
                            self.fail('The guest acquired a claim during a Mac block.')
                    self.assertRegex(self.not_started(self.route()), r'^blocked by .*fixture block$')
                    self.assertEqual(claim_state.read_claims(paths), ())
        self.assertIs(eligibility.read_backoff(time.time(), mac_linux.TARGET), eligibility.NO_BACKOFF)
        self.assert_guest_clean()

    def test_the_gate_holds_its_launch_permission_before_the_guest_starts(self) -> None:
        report_received = Event()

        def receive_report(report: wire.ExecutionReport, **_timing: float) -> wire.DispatchStatus:
            if isinstance(report.outcome, placement.AttemptCompleted):
                return wire.DispatchStatus(self.placed, placement.ClosedAssignment('completed'),
                                           placement.PermissionConsumed(1.0))
            report_received.set()
            return wire.DispatchStatus(self.placed, placement.CurrentAssignment(), placement.PermissionConsumed(1.0))

        with patch.object(mac_linux, 'send_guest_execution', side_effect=receive_report) as report_start:
            result = self.route()
            self.assertTrue(report_received.wait(2))
        assert isinstance(result, GateRun), result
        self.assertTrue(result.passed)
        (request, trace, held), = self.consumed
        start = process_start.process_start(os.getpid())
        assert isinstance(start, process_start.Started)
        self.assertEqual(request.assignment, self.placed)
        self.assertTrue(request.guest_proof_required)
        self.assertEqual(request.holder, placement.ClaimHolderIdentity(store.host_name(), os.getpid(), start.start))
        destination = self.placed.destination
        self.assertEqual(request.claim, placement.ProviderClaimReference(destination.provider, destination.target,
            destination.scope, request.claim.claim_id, self.placed.episode, self.placed.attempt))
        self.assertTrue(request.claim.claim_id.startswith(mac_test.MAC_LINUX_CLAIM_ID_PREFIX))
        self.assertTrue(held)
        self.assertEqual(trace, '')
        started, completed = report_start.call_args_list
        reported = cast(wire.ExecutionReport, started.args[0])
        self.assertEqual((reported.assignment, reported.claim), (self.placed, request.claim))
        self.assertIsInstance(reported.outcome, placement.AttemptOutcomeUnavailable)
        completion = cast(wire.ExecutionReport, completed.args[0])
        self.assertEqual((completion.assignment, completion.claim, completion.evidence, completion.outcome),
                         (reported.assignment, reported.claim, reported.evidence, placement.AttemptCompleted(0)))
        decoded = wire.parse_request(wire.encode_request(reported))
        assert isinstance(decoded, wire.ExecutionReport)
        self.assertEqual(decoded.evidence, execution_identity.ObservedExecution(execution_identity.GuestExecution(
            mac_linux.TARGET, self.placed.attempt, str(self.guest_home / 'build/claude/mac-linux'), str(self.guest_home))))
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_a_blocked_folder_report_does_not_discard_the_completed_command(self) -> None:
        report_started = Event()
        release_report = Event()
        report_finished = Event()

        def publish(request: wire.ExecutionReport, **_timing: float) -> wire.DispatchStatus:
            self.assertIsInstance(request.evidence, execution_identity.ObservedExecution)
            if isinstance(request.evidence, execution_identity.ObservedExecution):
                self.assertIsInstance(request.evidence.identity, execution_identity.GuestExecution)
            report_started.set()
            _ = release_report.wait()
            report_finished.set()
            return wire.DispatchStatus(self.placed, placement.CurrentAssignment(), placement.PermissionConsumed(1.0))

        try:
            with patch.object(mac_linux, 'send_guest_execution', publish):
                started = time.monotonic()
                self.check_folder_report_stream(arm_requested=True)
                self.assertLess(time.monotonic() - started, 0.5, 'The guest result waited for the report deadline.')
                self.assertTrue(report_started.wait(2))
                self.assertFalse(report_finished.is_set())
        finally:
            release_report.set()
            if report_started.is_set():
                self.assertTrue(report_finished.wait(2))

    def test_a_folder_publisher_start_failure_preserves_the_command_output(self) -> None:
        self.check_folder_report_thread_failure('report')

    def test_a_stalled_folder_config_read_warns_after_the_guest_result(self) -> None:
        guard = LauncherHangGuard(self.id())
        read_started = Event()
        release_read = Event()
        expire_join = Event()
        preparation_join_timeouts: list[float | None] = []
        output = io.StringIO()
        read = conf.read

        def read_config(file: str | Path) -> conf.ConfigRead:
            if file == 'build_admission':
                read_started.set()
                guard.event(release_read)
                raise TimeoutError('the fixture released the stalled read')
            return read(file)

        def join_preparation(timeout: float | None = None) -> None:
            preparation_join_timeouts.append(timeout)
            guard.event(expire_join)

        with (guard.protect(), redirect_stdout(output), redirect_stderr(output),
              patch.object(conf, 'read', read_config),
              patch.object(mac_linux, 'monotonic', return_value=0.0), ExitStack() as threads):
            def new_thread(*, target: Callable[[], None], daemon: bool) -> Thread:
                worker = Thread(target=target, daemon=daemon)
                if target.__name__ == 'prepare':
                    self.assertTrue(worker.daemon, 'The stalled read must let the process exit.')
                elif target.__name__ == 'collect':
                    self.assertFalse(worker.daemon, 'The collector must keep the process alive to report the timeout.')
                _ = threads.callback(guard.join, worker)
                if target.__name__ == 'prepare':
                    _ = threads.callback(release_read.set)
                    _ = threads.enter_context(patch.object(worker, 'join', join_preparation))
                elif target.__name__ == 'collect':
                    # Let the collector warn before releasing the read.
                    _ = threads.callback(expire_join.set)
                return worker

            _ = threads.enter_context(patch.object(mac_linux, 'Thread', new_thread))
            self.check_folder_report_stream()
            guard.event(read_started)
            print('Guest result returned.', flush=True)
        self.assertEqual(preparation_join_timeouts, [2.0], 'The join must end by the guest deadline.')
        self.assertEqual(output.getvalue().splitlines(), [
            'Guest result returned.',
            'Mac Linux guest queue report failed: the queue report configuration read timed out',
        ])

    def test_a_stalled_folder_config_read_does_not_block_interpreter_exit(self) -> None:
        program = """
from pathlib import Path
import sys
from threading import Event
from unittest.mock import patch

from scripts.build_targets import mac_linux
from scripts.build_targets.test_mac_linux import MacLinuxRouteTests
from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

read_started = Event()
read = conf.read

def read_config(file):
    if file == 'build_admission':
        read_started.set()
        Event().wait()
    return read(file)

case = MacLinuxRouteTests('runTest')
case.repo, case.guest_home = map(Path, sys.argv[1:])
with (patch.object(conf, 'read', read_config),
      patch.object(mac_linux, 'SSH_CONNECT_TIMEOUT_SECONDS', 0)):
    case.check_folder_report_stream(timeout=TEST_HANG_GUARD_SECS)
    read_started.wait()
    print('The guest result returned and the config read is still blocked.', flush=True)
"""
        # The report thread writes its stderr line in two writes, so a shared pipe can split it with the stdout line.
        process = subprocess.run([sys.executable, '-B', '-c', program, str(self.repo), str(self.guest_home)],
                                 cwd=CHECKOUT, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, check=False)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertIn('The guest result returned and the config read is still blocked.',
                      process.stdout.splitlines(), process.stdout + process.stderr)

    def test_a_report_preparation_start_failure_preserves_the_command_output(self) -> None:
        self.check_folder_report_thread_failure('prepare')

    def test_first_guest_launch_syncs_the_journal_directory_before_consume(self) -> None:
        path = self.root / 'target-state/mac-linux/end-proofs.jsonl'
        self.assertFalse(path.parent.exists())
        consume = admission_client.consume_permission
        fsync = os.fsync
        sync_folder = atomic_file.sync_folder
        synced: list[int] = []
        folders: list[Path] = []

        def sync_journal_folder(folder: Path) -> None:
            self.assertIn(folder, (path.parent.parent, path.parent))
            sync_folder(folder)
            folders.append(folder)

        def record_sync(fd: int) -> None:
            fsync(fd)
            synced.append(os.fstat(fd).st_ino)

        def check_launch(request: wire.ConsumePermission) -> wire.FirstAuthorization | wire.DispatchStatus:
            record = cast(dict[str, object], json.loads(path.read_bytes()))
            self.assertEqual(record['result'], 'awaiting arm')
            self.assertEqual(record['claim'], request.claim.claim_id)
            self.assertIn(path.stat().st_ino, synced)
            self.assertIn(path.parent.stat().st_ino, synced)
            self.assertGreater(synced.index(path.parent.stat().st_ino), synced.index(path.stat().st_ino))
            self.assertEqual(folders, [path.parent, path.parent.parent])
            return consume(request)

        with (patch.object(process_start, 'process_start', return_value=process_start.Started('123')),
              patch.object(atomic_file, 'sync_folder', side_effect=sync_journal_folder),
              patch.object(os, 'fsync', side_effect=record_sync),
              patch.object(admission_client, 'consume_permission', side_effect=check_launch) as send):
            result = self.route()
        assert isinstance(result, GateRun), result
        self.assertTrue(result.passed)
        send.assert_called_once()

    def test_a_missing_state_root_refuses_launch_before_consume(self) -> None:
        root = self.root / 'target-state'
        root.rmdir()
        with patch.object(process_start, 'process_start', return_value=process_start.Started('123')):
            result = self.route()
        self.assertEqual(self.consumed, ())
        self.assertFalse(root.exists())
        reason = self.not_started(result)
        self.assertEqual(reason, f'The Mac Linux state root {root} must be a directory. '
                         + 'The admission service creates it at startup. '
                         + 'To repair it, run build_targets.py setup-mac-linux on natedev.')
        self.assert_guest_clean()

    def test_setup_mac_linux_syncs_existing_ancestors_of_the_state_root(self) -> None:
        root = self.root / '.local/state/build-targets'
        root.parent.mkdir(parents=True)
        sync_folder = atomic_file.sync_folder

        def sync_parent(folder: Path) -> None:
            self.assertTrue(root.is_dir())
            sync_folder(folder)

        with (patch.object(sys, 'argv', ['build_targets.py', 'setup-mac-linux']),
              patch.dict(os.environ, {'HOME': str(self.root), 'BUILD_TARGETS_STATE_DIR': str(root)}),
              patch.object(atomic_file, 'sync_folder', side_effect=sync_parent) as sync):
            self.assertEqual(build_targets.main(), 0)
        self.assertEqual(sync.call_args_list, [call(root.parent), call(root.parent.parent), call(self.root)])

    def test_setup_mac_linux_refuses_a_symbolic_link_in_the_state_root_path(self) -> None:
        target = self.root / 'fresh-state'
        target.mkdir()
        link = self.root / 'state-link'
        link.symlink_to(target, target_is_directory=True)
        root = link / 'build-targets'

        with (patch.dict(os.environ, {'HOME': str(self.root)}),
              patch.object(Path, 'mkdir') as mkdir,
              patch.object(atomic_file, 'sync_folder') as sync,
              self.assertRaises(OSError) as raised):
            target_config.provision_mac_linux_state_root(root)

        self.assertEqual(str(raised.exception),
                         f'The Mac Linux state root path {link} is a symbolic link. Use a real directory')
        mkdir.assert_not_called()
        sync.assert_not_called()
        self.assertFalse((target / root.name).exists())

    def test_a_failed_journal_directory_sync_does_not_consume_permission(self) -> None:
        path = self.root / 'target-state/mac-linux/end-proofs.jsonl'
        fsync = os.fsync

        def fail_directory_sync(fd: int) -> None:
            if path.parent.exists() and os.fstat(fd).st_ino == path.parent.stat().st_ino:
                raise OSError('fixture journal directory sync failed')
            fsync(fd)

        with (patch.object(process_start, 'process_start', return_value=process_start.Started('123')),
              patch.object(os, 'fsync', side_effect=fail_directory_sync),
              patch.object(admission_client, 'consume_permission') as consume):
            self.assertEqual(self.route(), 'mac-linux: fixture journal directory sync failed')
        consume.assert_not_called()
        self.assert_guest_clean()

    def test_journal_sync_stops_at_the_state_root_even_after_a_failed_sync(self) -> None:
        new_root = self.root / 'new' / 'target-state'
        new_root.mkdir(parents=True)
        path = new_root / 'mac-linux' / 'end-proofs.jsonl'
        sync_folder = atomic_file.sync_folder
        fsync = os.fsync
        failed = False
        synced: list[int] = []

        def sync_journal_folder(folder: Path) -> None:
            nonlocal failed
            if folder not in (path.parent, new_root):
                raise PermissionError('fixture ancestor is searchable only')
            if not failed and folder == new_root:
                failed = True
                raise OSError('fixture ancestor sync failed')
            sync_folder(folder)

        def record_sync(fd: int) -> None:
            fsync(fd)
            synced.append(os.fstat(fd).st_ino)

        consume = admission_client.consume_permission

        def check_launch(request: wire.ConsumePermission) -> wire.FirstAuthorization | wire.DispatchStatus:
            expected = [entry.stat().st_ino for entry in (path, path.parent, new_root)]
            first = synced.index(expected[0])
            self.assertEqual(synced[first:first + len(expected)], expected)
            return consume(request)

        with (patch.dict(os.environ, {'BUILD_TARGETS_STATE_DIR': str(new_root)}),
              patch.object(process_start, 'process_start', return_value=process_start.Started('123')),
              patch.object(atomic_file, 'sync_folder', side_effect=sync_journal_folder),
              patch.object(os, 'fsync', side_effect=record_sync),
              patch.object(admission_client, 'consume_permission', side_effect=check_launch) as send):
            self.assertEqual(self.route(), 'mac-linux: fixture ancestor sync failed')
            send.assert_not_called()
            self.assertTrue(path.is_file())
            synced.clear()
            result = self.route()
        assert isinstance(result, GateRun), result
        self.assertTrue(result.passed)
        send.assert_called_once()

    def test_a_refused_launch_permission_starts_nothing_on_the_guest(self) -> None:
        refusal = wire.DispatchStatus(self.placed, placement.ClosedAssignment('cancelled'), placement.PermissionAvailable(),
                                      'the attempt is closed: cancelled')
        def refuse(_request: wire.ConsumePermission) -> wire.DispatchStatus:
            return refusal

        cases: tuple[tuple[Callable[[wire.ConsumePermission], wire.DispatchStatus] | wire.AdmissionUnavailable, str], ...] = (
            (refuse, 'the queue refused the launch permission: the attempt is closed: cancelled'),
            (wire.AdmissionUnavailable('the queue is down'), 'the launch permission is unavailable: the queue is down'))
        for answer, reason in cases:
            with self.subTest(reason=reason):
                with patch.object(admission_client, 'consume_permission', side_effect=answer) as consume:
                    self.assertEqual(self.not_started(self.route()), reason)
                consume.assert_called_once()
                self.assertEqual(claim_state.read_claims(claim_state.state_paths(mac_linux.GUEST_CLAIM_TARGET)), ())
                self.assert_guest_clean()

    def test_a_changing_hold_makes_the_guest_run_ask_again(self) -> None:
        consume = admission_client.consume_permission
        requests: list[str] = []

        def change_once(request: wire.ConsumePermission) -> wire.FirstAuthorization | wire.DispatchStatus:
            requests.append(request.request_id)
            if len(requests) == 1:
                return wire.DispatchStatus(self.placed, placement.CurrentAssignment(),
                                           placement.NoLaunchPermission(placement.TARGET_HOLD_CHANGING),
                                           placement.TARGET_HOLD_CHANGING)
            return consume(request)

        with patch.object(admission_client, 'consume_permission', side_effect=change_once), patch.object(mac_linux, 'sleep'):
            result = self.route()
        assert isinstance(result, GateRun), result
        self.assertTrue(result.passed)
        self.assertEqual(len(set(requests)), 2)

    def test_the_route_consumes_the_assignment_it_got_and_reads_no_placement_file(self) -> None:
        # The gate checked its assignment at its start. The route reads no placement file again.
        placement_file = self.root / 'assignment.json'
        admission_client.write_assignment(placement_file, wire.Assignment(self.placed))
        self.placed = replace(self.placed, attempt='checked-attempt')
        with (patch.dict(os.environ, {'BUILDLOG_PLACEMENT_FILE': str(placement_file)}),
              patch.object(admission_client, 'read_assignment',
                           side_effect=AssertionError('the route read the placement file'))):
            result = self.route()
        assert isinstance(result, GateRun), result
        self.assertTrue(result.passed)
        (request, _, _), = self.consumed
        self.assertEqual(request.assignment, self.placed)

    def test_busy_mac_claim_refuses_the_route_before_ssh(self) -> None:
        paths = claim_state.state_paths('mac')
        with mac_run.held(self.repo, 'mac', StepJob('test-all'), GATE_JOB_NOT_RECORDED):
            claims = claim_state.read_claims(paths)
            self.assertEqual(len(claims), 1)
            self.assertEqual(self.not_started(self.route()), 'mac is busy with mac-linux test-all')
            self.assertEqual(claim_state.read_claims(paths), claims)
        self.assertIs(eligibility.read_backoff(time.time(), mac_linux.TARGET), eligibility.NO_BACKOFF)
        self.assert_guest_clean()

    def test_free_now_recovers_the_guest_enable_key_from_the_repository(self) -> None:
        paths = mac_test.state_paths(mac_linux.TARGET)
        configuration = self.registry.with_name('mac_linux.conf')
        _ = write_config_fixture(configuration, '')
        fallback = self.registry.parent / 'repository' / self.registry.name
        _ = write_config_fixture(fallback, 'enabled.mac-linux=on\n')
        _ = self.registry.write_text(self.registry.read_text().replace('enabled.mac-linux=on\n', ''))
        with (patch.dict(os.environ), patch.object(conf, 'directory', return_value=self.registry.parent),
              patch.object(conf, '_repository_path', return_value=fallback)):
            _ = os.environ.pop('CONF_DIR', None)
            self.assertEqual(mac_test.free_now(paths, configuration, self.repo), 'free')
            gate_settings = mac_linux.new_run_settings()
            assert isinstance(gate_settings, str), gate_settings
            self.assertIn('enabled.mac-linux', gate_settings)
            self.assertIsInstance(admission_service.mac_linux_backoff(time.time()), admission_service.MacLinuxReadyForProbe)

    def test_free_now_reads_the_probe_backoff_for_a_registered_guest(self) -> None:
        _ = write_config_fixture(self.registry, 'pinned_targets=hana-gpu,mac-linux\n')
        paths = mac_test.state_paths(mac_linux.TARGET)
        configuration = self.registry.with_name('mac_linux.conf')
        _ = write_config_fixture(configuration, '')
        self.assertEqual(mac_test.free_now(paths, configuration, self.repo), 'free')
        now = time.time()
        with patch.object(mac_linux, 'time', return_value=now):
            result = self.not_started(self.route('offline'))
        self.assertIn('fixture SSH refused the connection', result)
        self.assertIs(eligibility.read_backoff(now + 29, mac_linux.TARGET), eligibility.ACTIVE_BACKOFF)
        self.assertIs(eligibility.read_backoff(now + 31, mac_linux.TARGET), eligibility.NO_BACKOFF)
        self.assertIs(eligibility.read_backoff(now), eligibility.NO_BACKOFF)
        self.assertEqual(mac_test.free_now(paths, configuration, self.repo), 'backoff')
        self.assertEqual(self.not_started(self.route()), 'guest unreachable during retry backoff')
        self.assert_guest_clean('probe')

    def test_guest_main_skips_ssh_after_connection_failure(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        delay = conf.read('mac_test').number('unreachable_backoff_s')
        now = time.time()
        failed = subprocess.CompletedProcess(['ssh'], 255, '', 'ssh: connect to host fixture-mac port 22: Connection timed out')
        with (patch.object(mac_linux, 'run_guest_ssh', return_value=failed) as ssh,
              patch.object(mac_linux, 'time', return_value=now)):
            with self.assertRaisesRegex(mac_linux.GuestUnavailable, 'Connection timed out'):
                _ = mac_linux.read_guest_main(settings)
            with self.assertRaises(mac_linux.GuestUnavailable):
                _ = mac_linux.read_guest_main(settings)
        self.assertEqual(ssh.call_count, 1, 'The failed guest main read did not stop the next SSH call.')
        self.assertIs(eligibility.read_backoff(now + delay - 1, mac_linux.TARGET), eligibility.ACTIVE_BACKOFF)
        self.assertIs(eligibility.read_backoff(now + delay + 1, mac_linux.TARGET), eligibility.NO_BACKOFF)

    def test_guest_main_backoff_for_pre_authentication_transport_failure(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        backoff = eligibility.backoff_path(mac_linux.TARGET)
        for diagnostic, expected in (
            ('Connection timed out during banner exchange\nConnection to fixture-mac port 22 timed out',
             eligibility.ACTIVE_BACKOFF),
            ('banner exchange: Connection to 127.0.0.1 port 31022: Broken pipe', eligibility.ACTIVE_BACKOFF),
            ('kex_exchange_identification: Connection closed by remote host', eligibility.ACTIVE_BACKOFF),
            ('kex_exchange_identification: read: Connection reset by peer', eligibility.ACTIVE_BACKOFF),
            ('fixture-guest: Permission denied (publickey).', eligibility.NO_BACKOFF),
            ('Host key verification failed.', eligibility.NO_BACKOFF),
        ):
            with self.subTest(diagnostic=diagnostic):
                backoff.unlink(missing_ok=True)
                failed = subprocess.CompletedProcess(['ssh'], 255, '', diagnostic + '\n')
                with (patch.object(mac_linux, 'run_guest_ssh', return_value=failed),
                      self.assertRaises(mac_linux.GuestUnavailable) as error):
                    _ = mac_linux.read_guest_main(settings)
                self.assertIn(diagnostic, str(error.exception))
                self.assertIs(eligibility.read_backoff(time.time(), mac_linux.TARGET), expected)

    def test_guest_main_invalid_reply_does_not_start_backoff(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        invalid = subprocess.CompletedProcess(['ssh'], 0, 'mac-linux guest shell answered\ninvalid commit ID\n', '')
        valid = subprocess.CompletedProcess(['ssh'], 0, 'mac-linux guest shell answered\n' + 'a' * 40 + '\n', '')
        with patch.object(mac_linux, 'run_guest_ssh', side_effect=[invalid, valid]) as ssh:
            with self.assertRaisesRegex(mac_linux.GuestUnavailable, 'invalid commit ID'):
                _ = mac_linux.read_guest_main(settings)
            self.assertFalse(eligibility.backoff_path(mac_linux.TARGET).exists())
            self.assertEqual(mac_linux.read_guest_main(settings), mac_linux.GuestMain('a' * 40))
        self.assertEqual(ssh.call_count, 2)

    def test_guest_bundle_retry_launch_error_does_not_start_backoff(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        refused = subprocess.CompletedProcess(['ssh'], mac_linux.INNER_CONNECT_STATUS, '',
            f'{mac_linux.INNER_CONNECT_MARKER}\nssh: connect to host fixture port 22: Connection refused\n')
        launch_error = OSError('fixture retry did not launch')
        healthy = subprocess.CompletedProcess(['ssh'], 0, 'mac-linux guest shell answered\n', '')
        with (patch.object(mac_linux, 'run_guest_ssh', side_effect=[refused, launch_error, healthy]) as ssh,
              patch.object(mac_linux, 'sleep') as delay):
            with self.assertRaisesRegex(mac_linux.GuestTookNoRun, 'fixture retry did not launch') as result:
                _ = mac_linux.guest_bundle(self.repo, settings)
            self.assertIs(eligibility.read_backoff(time.time(), mac_linux.TARGET), eligibility.NO_BACKOFF)
            self.assertIs(result.exception.__cause__, launch_error)
            self.assertEqual(mac_linux.guest_bundle(self.repo, settings),
                             mac_linux.FullBundle(mac_linux.BundleReason.FIRST_RUN))
        self.assertEqual(ssh.call_count, 3)
        delay.assert_called_once_with(mac_linux.CONNECT_RETRY_SECONDS)

    def test_guest_main_first_success_clears_backoff(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        offload.write_backoff(time.time(), mac_linux.TARGET, strict=True)
        backoff = eligibility.backoff_path(mac_linux.TARGET)
        self.assertTrue(backoff.is_file())
        commit = 'a' * 40
        good = subprocess.CompletedProcess(['ssh'], 0, 'mac-linux guest shell answered\n' + commit + '\n', '')
        with patch.object(mac_linux, 'run_guest_ssh', return_value=good) as ssh:
            self.assertEqual(mac_linux.read_guest_main(settings), mac_linux.GuestMain(commit))
            cleared_after_first = not backoff.exists()
            self.assertEqual(mac_linux.read_guest_main(settings), mac_linux.GuestMain(commit))
        self.assertEqual(ssh.call_count, 2, 'Both guest main reads must use SSH.')
        self.assertTrue(cleared_after_first, 'The first good answer left the backoff record.')

        mac_shell = self.root / 'mac-without-ssh'
        self.executable(mac_shell, '#!/bin/sh\nprintf "ssh: command not found\\n" >&2\nexit 127\n')
        binaries = self.root / 'without-bwrap'
        binaries.mkdir()
        for name in ('bash', 'id'):
            executable = shutil.which(name)
            assert executable is not None
            (binaries / name).symlink_to(executable)
        for case, environment, expected in (
            ('Mac SSH did not start', {'FIXTURE_MAC_SHELL': str(mac_shell)}, eligibility.ACTIVE_BACKOFF),
            ('guest lacks bwrap', {'FIXTURE_GUEST_PATH': str(binaries)}, eligibility.NO_BACKOFF),
        ):
            with self.subTest(case=case), patch.dict(os.environ, environment):
                expired = time.time() - 1
                offload.write_backoff(expired, mac_linux.TARGET, strict=True)
                if case == 'Mac SSH did not start':
                    proof = mac_linux.recover_guest_launch(settings, 'fixture')
                    self.assertEqual(proof, mac_linux.GuestEndPending('ssh: command not found'))
                else:
                    with self.assertRaisesRegex(mac_linux.GuestUnavailable, 'bwrap is absent from the guest PATH'):
                        _ = mac_linux.read_guest_main(settings)
                self.assertIs(eligibility.read_backoff(expired - 1, mac_linux.TARGET), expected)

    def test_route_records_backoff_for_a_guest_outside_the_placement_lists(self) -> None:
        _ = write_config_fixture(self.registry, 'targets=mac,natedev\npinned_targets=hana-gpu\n')
        registry = conf.read(self.registry)
        for key in ('targets', 'pinned_targets'):
            self.assertNotIn(mac_linux.TARGET, registry.text(key).split(','))

        now = time.time()
        with patch.object(mac_linux, 'time', return_value=now):
            result = self.not_started(self.route('offline'))
            self.assertIn('fixture SSH refused the connection', result)
            backoff = self.root / 'target-state' / mac_linux.TARGET / 'unreachable_until'
            self.assertAlmostEqual(float(backoff.read_text()), now + 30, places=5)
            self.assertEqual(self.not_started(self.route()), 'guest unreachable during retry backoff')
        self.assert_guest_clean('probe')

    def test_invalid_checkout_replies_record_backoff_before_launch_permission(self) -> None:
        first = ('bash', '-c', 'printf "first bad reply\\n"')
        second = ('bash', '-c', 'printf "second bad reply\\n"')
        now = time.time()
        with (patch.object(mac_linux, 'time', return_value=now),
              patch.object(mac_linux.GuestSettings, 'command', side_effect=(first, second)) as probe):
            reason = self.not_started(self.route())
        self.assertEqual(probe.call_count, 2)
        self.assertIn(f'natedev checkout {str(self.repo.resolve())!r}', reason)
        self.assertIn('first bad reply', reason)
        self.assertIn('second bad reply', reason)
        self.assertEqual(self.consumed, ())
        self.assertIs(eligibility.read_backoff(now + 29, mac_linux.TARGET), eligibility.ACTIVE_BACKOFF)
        self.assert_guest_clean()

    def test_backoff_write_error_keeps_the_probe_failure(self) -> None:
        _ = (self.root / 'target-state/mac-linux').write_text('This file blocks the backoff directory.\n')
        reason = self.not_started(self.route('offline'))
        self.assertIn('fixture SSH refused the connection', reason)
        self.assertIn(f'Cannot record the {mac_linux.TARGET} backoff:', reason)
        self.assertIn('File exists', reason)
        self.assert_guest_clean('probe')

    def test_unreachable_wait_refuses_a_missing_key_without_a_committed_value(self) -> None:
        key = target_config.UNREACHABLE_WAIT_KEY
        settings = mac_linux.read_settings(conf.read(self.registry))
        self.assertEqual(settings.unreachable_wait_seconds, 20)
        _ = self.registry.write_text(self.registry.read_text().replace(f'{key}=20\n', ''))
        result = self.route()
        self.assertIsInstance(result, str)
        self.assertIn(key, str(result))
        self.assertIn('key is missing', str(result))
        self.assert_guest_clean()

    def test_unreachable_wait_uses_the_committed_value_when_the_key_is_missing(self) -> None:
        registry = self.repo / 'config/build_targets.conf'
        original = self.registry.read_text().replace(
            'settings.mac-linux=mac_linux.conf', f"settings.mac-linux={self.registry.with_name('mac_linux.conf')}")
        _ = registry.write_text(original)
        _ = self.git('add', 'config/build_targets.conf')
        _ = self.git('commit', '-qm', 'Add the target registry')
        key = target_config.UNREACHABLE_WAIT_KEY
        _ = registry.write_text(original.replace(f'{key}=20\n', ''))
        settings = mac_linux.read_settings(conf.read(registry))
        self.assertEqual(settings.unreachable_wait_seconds, 20)

    def test_unreachable_wait_requires_whole_seconds_in_range(self) -> None:
        key = target_config.UNREACHABLE_WAIT_KEY
        configuration = self.registry
        original = configuration.read_text()
        for value, reason in (
            ('0', 'expected a positive whole number'),
            ('-1', 'expected a positive whole number'),
            ('1.5', 'expected a whole number'),
            ('1' + '0' * 309, 'expected at most 86400 seconds'),
            ('86401', 'expected at most 86400 seconds'),
        ):
            with self.subTest(value=value):
                _ = configuration.write_text(original.replace(f'{key}=20', f'{key}={value}'))
                result = self.route()
                self.assertIn(key, str(result))
                self.assertIn(reason, str(result))
                self.assert_guest_clean()

        _ = configuration.write_text(original.replace(f'{key}=20', f'{key}=86400'))
        settings = mac_linux.read_settings(conf.read(self.registry))
        self.assertEqual(settings.unreachable_wait_seconds, 86400)

    def test_connect_attempt_limit_requires_a_positive_whole_number(self) -> None:
        configuration = self.registry.with_name('mac_linux.conf')
        for value in ('0', '1.5'):
            with self.subTest(value=value), self.assertRaisesRegex(conf.Unusable, r'ssh\.connect_attempts'):
                _ = write_config_fixture(configuration, f'ssh.connect_attempts={value}\n')
                _ = mac_linux.read_settings(conf.read(self.registry))

    def test_read_settings_recovers_the_missing_connect_attempt_limit(self) -> None:
        home = self.root / 'home'
        live_config = home / '.claude/config'
        registry = live_config / 'build_targets.conf'
        _ = write_config_fixture(registry, 'kind.mac-linux=ssh\nplatform.mac-linux=linux\n'
                                 + 'settings.mac-linux=mac_linux.conf\n'
                                 + f'{target_config.UNREACHABLE_WAIT_KEY}=20\n')
        configuration = live_config / 'mac_linux.conf'
        _ = write_config_fixture(configuration, 'ssh.hops=fixture-mac fixture-guest\nguest.user=fixture\n'
                                 + 'test.jobs=2\nrun.time_limit_seconds=7\nssh.connect_attempts=3\n')
        _ = configuration.write_text(configuration.read_text().replace(
            '# whole: 1..\nssh.connect_attempts=3\n', ''))
        repository = self.root / 'repository-config/mac_linux.conf'
        _ = write_config_fixture(repository, '# whole: 5..5\nssh.connect_attempts=5\n')
        with (patch.dict(os.environ, {'HOME': str(home)}),
              patch.object(conf, '_repository_path', return_value=repository)):
            del os.environ['CONF_DIR']
            settings = mac_linux.read_settings(conf.read('build_targets'))
        self.assertEqual(settings.connect_attempt_limit, 5)

    def test_missing_bwrap_refuses_before_upload(self) -> None:
        binaries = self.root / 'without-bwrap'
        binaries.mkdir()
        for name in ('bash', 'cat', 'id'):
            executable = shutil.which(name)
            assert executable is not None
            (binaries / name).symlink_to(executable)
        with patch.dict(os.environ, {'FIXTURE_GUEST_PATH': str(binaries)}):
            result = self.not_started(self.route())
        self.assertIn('bwrap is absent from the guest PATH', result)
        self.assertFalse(eligibility.backoff_path(mac_linux.TARGET).exists())
        self.assert_guest_clean('probe')
        self.assertFalse((self.guest_home / '.claude').exists())

    def test_other_repository_is_refused_before_ssh(self) -> None:
        _ = self.git('remote', 'set-url', 'origin', 'https://example.test/other-repo.git')
        with self.assertRaises(mac_linux.GuestRepositoryRefused) as raised:
            _ = mac_linux.candidate_source(self.repo, ALL_MODULES)
        self.assertEqual(raised.exception.repository, 'other-repo')
        self.assertIn('source repository is other-repo', str(self.route()))
        self.assert_guest_clean()

    def test_local_timeout_kills_the_recorded_group_and_proves_end(self) -> None:
        configuration = self.registry.with_name('mac_linux.conf')
        _ = configuration.write_text(configuration.read_text().replace('seconds=7', 'seconds=30'))
        key = target_config.UNREACHABLE_WAIT_KEY
        _ = self.registry.write_text(self.registry.read_text().replace(f'{key}=20', f'{key}=4'))
        with (patch.dict(os.environ, {'FIXTURE_RUN_SECONDS': '30', 'FIXTURE_HELD_LINK': '1'}),
              patch.object(mac_linux, 'GUEST_KILL_GRACE_SECONDS', 1),
              patch.object(mac_linux.GuestSettings, 'transfer_timeout_seconds', 6),
              self.assertRaisesRegex(GateResultUnknown, 'SSH or guest run exceeded 6 seconds') as result):
            returned = self.route('hang')
            self.fail(f'Expected GateResultUnknown. route() returned {returned!r}.')
        group = (self.root / 'run.group').read_text()
        self.assertIn('Guest cleanup: ended', str(result.exception))
        self.assertEqual(self.run_lock().read_text().split()[0], group)
        self.assertEqual(subprocess.call(['flock', '-x', '-n', self.run_lock(), 'true']), 0)
        self.assertEqual(self.trace.read_text().splitlines(), ['probe', 'arm', 'run', 'cleanup'])

    def test_kept_guest_end_proof_uses_the_route_settings_and_exact_attempt(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        settings_user = settings.guest_user
        armed = mac_linux.ArmedGuestAttempt('kept-attempt', 'f' * 32, 'boot-id', 10, settings_user, '/fixture/checkout')
        command = settings.command(mac_linux.cleanup_shell(settings, armed))
        for status, stdout, stderr, expected in (
            (0, 'mac-linux guest shell answered\nended\n', '', mac_linux.GuestEndProven()),
            (76, 'mac-linux guest shell answered\n', 'The guest run lock is still held.\n',
             mac_linux.GuestEndAnsweredPending('The guest run lock is still held.')),
        ):
            with (self.subTest(status=status),
                  patch.dict(os.environ, {'BUILDLOG_PLACEMENT_SIDECAR': '/fixture/reservation.cgroup'}),
                  patch.object(subprocess, 'run',
                               return_value=subprocess.CompletedProcess(command, status, stdout, stderr)) as ssh):
                environment = {key: value for key, value in os.environ.items() if key != 'BUILDLOG_PLACEMENT_SIDECAR'}
                environment['LC_ALL'] = 'C'
                self.assertEqual(mac_linux.prove_kept_guest_end(armed), expected)
                ssh.assert_called_once_with(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                            errors='replace', timeout=settings.unreachable_wait_seconds,
                                            check=False, env=environment)

        mac_shell = self.root / 'mac-with-lock-diagnostic'
        self.executable(mac_shell, '#!/bin/sh\nprintf "The guest run lock is still held.\\n" >&2\nexit 76\n')
        for index, case in enumerate(('kept cleanup', 'running cleanup', 'running cleanup with refusal',
                                      'Mac lock diagnostic without guest answer')):
            watch = self.root / f'machine-watch-{index}'
            watch.mkdir()
            with (self.subTest(case=case),
                  patch.dict(os.environ, {
                      'BUILD_TARGETS_STATE_DIR': str(self.root / f'cleanup-state-{index}'),
                      'MACHINE_WATCH_STATE_DIR': str(watch),
                  })):
                armed = mac_linux.arm_guest(settings, f'cleanup-answer-{index}')
                since = int(time.time()) - 60
                _ = (watch / 'mac-linux.json').write_text(
                    json.dumps({'since': since, 'sent': True, 'kind': 'push'}), encoding='utf-8')
                self.assertFalse(machine_watch.cleared('mac-linux', since))
                if case == 'running cleanup with refusal':
                    with patch.dict(os.environ, {'FIXTURE_GUEST_RESULT': 'offline'}):
                        proof = mac_linux.prove_guest_end(settings, armed)
                    self.assertIsInstance(proof, mac_linux.GuestEndTransportPending)
                    self.assertFalse(machine_watch.cleared('mac-linux', since))
                elif case == 'Mac lock diagnostic without guest answer':
                    with patch.dict(os.environ, {'FIXTURE_MAC_SHELL': str(mac_shell)}):
                        proof = mac_linux.prove_kept_guest_end(armed)
                    self.assertIsInstance(proof, mac_linux.GuestEndPending)
                    assert isinstance(proof, mac_linux.GuestEndPending)
                    self.assertEqual(proof.detail, 'The guest run lock is still held.')
                    self.assertFalse(machine_watch.cleared('mac-linux', since))
                else:
                    if case == 'kept cleanup':
                        proof = mac_linux.prove_kept_guest_end(armed)
                    else:
                        offload.write_backoff(time.time() + 60, mac_linux.TARGET, strict=True)
                        proof = mac_linux.prove_guest_end(settings, armed)
                    self.assertIsInstance(proof, mac_linux.GuestEndProven)
                    self.assertTrue(machine_watch.cleared('mac-linux', since))

    def test_keyboard_interrupt_proves_the_end_before_release(self) -> None:
        def interrupt_source(process: subprocess.Popen[bytes], bootstrap: bytes, _timeout: int,
                             armed: mac_linux.ArmedGuestAttempt, _dispatch: mac_linux.GuestGateDispatch,
                             _reports: ExitStack, *, connect_deadline: float,
                             ) -> tuple[bytes, bytes]:
            assert process.stdin is not None and process.stdout is not None and process.stderr is not None
            self.assertGreater(connect_deadline, time.monotonic())
            self.assertTrue(select.select([process.stdout], [], [], 6)[0])
            self.assertEqual(process.stdout.readline(), f'{mac_linux.INNER_CONNECT_READY}\n'.encode())
            _ = process.stdin.write(b'8\n')
            process.stdin.flush()
            self.assertTrue(select.select([process.stderr], [], [], 6)[0])
            self.assertEqual(process.stderr.readline(), f'{mac_linux.GUEST_ACCEPTED} {armed.attempt}\n'.encode())
            _ = process.stdin.write(b'\n' + bootstrap)
            process.stdin.close()
            self.assertTrue(select.select([process.stderr], [], [], 6)[0])
            self.assertEqual(process.stderr.readline(), b'fixture local SSH is still active\n')
            raise KeyboardInterrupt

        @contextmanager
        def reservation(*_args: object) -> Generator[claim_state.ClaimIdentity]:
            try:
                yield FIXTURE_CLAIM
            finally:
                self.assertEqual(self.trace.read_text().splitlines(), ['probe', 'arm', 'run', 'cleanup'])
                self.assertEqual(subprocess.call(['flock', '-x', '-n', self.run_lock(), 'true']), 0)

        with (patch.object(mac_linux, 'communicate_guest_bundle', interrupt_source),
              patch.object(mac_linux, 'mac_linux_reservation', reservation),
              self.assertRaises(KeyboardInterrupt)):
            _ = self.route('interrupted-before-copy')

    def test_interrupt_at_cleanup_entry_keeps_the_fixture_reservation_until_proof(self) -> None:
        prove_guest_end = mac_linux.prove_guest_end
        first_interrupt = KeyboardInterrupt('fixture interruption at cleanup entry')
        events: list[str] = []
        lock_statuses: list[int] = []

        @contextmanager
        def reservation(*_args: object) -> Generator[claim_state.ClaimIdentity]:
            events.append('reserved')
            try:
                yield FIXTURE_CLAIM
            finally:
                events.append('released')

        def prove(settings: mac_linux.GuestSettings,
                  armed: mac_linux.ArmedGuestAttempt, *,
                  proof_deadline: float) -> mac_linux.GuestEndProven | mac_linux.GuestEndPending:
            if events == ['reserved']:
                lock_statuses.append(subprocess.call(['flock', '-x', '-n', self.run_lock(), 'true']))
                events.append('interrupted')
                raise first_interrupt
            proof = prove_guest_end(settings, armed, proof_deadline=proof_deadline)
            if isinstance(proof, mac_linux.GuestEndProven):
                lock_statuses.append(subprocess.call(['flock', '-x', '-n', self.run_lock(), 'true']))
                events.append('ended')
            return proof

        def interrupt_retry(_seconds: float) -> None:
            if 'retry interrupted' not in events:
                events.append('retry interrupted')
                raise SystemExit('fixture interruption during retry')

        with (patch.object(mac_linux, 'mac_linux_reservation', reservation),
              patch.object(mac_linux, 'prove_guest_end', prove),
              patch.object(mac_linux, 'sleep', interrupt_retry),
              self.assertRaises(KeyboardInterrupt) as raised):
            _ = self.route('disconnect-before-copy')
        self.assertIs(raised.exception, first_interrupt)
        self.assertEqual(events, ['reserved', 'interrupted', 'retry interrupted', 'ended', 'released'])
        self.assertEqual(lock_statuses, [1, 0])
        self.assertEqual(self.trace.read_text().splitlines(), ['probe', 'arm', 'run', 'cleanup'])

    def test_interrupt_at_retry_jump_keeps_the_fixture_reservation_until_proof(self) -> None:
        stream_guest_bundle = mac_linux.stream_guest_bundle
        interruption = KeyboardInterrupt('fixture interruption at the retry jump')
        events: list[str] = []
        lock_statuses: list[int] = []

        @contextmanager
        def reservation(*_args: object) -> Generator[claim_state.ClaimIdentity]:
            events.append('reserved')
            try:
                yield FIXTURE_CLAIM
            finally:
                lock_statuses.append(subprocess.call(['flock', '-x', '-n', self.run_lock(), 'true']))
                events.append('released')

        def fail_stream(repo: Path, command: list[str], bootstrap: bytes, timeout: int,
                        link: int, armed: mac_linux.ArmedGuestAttempt,
                        dispatch: mac_linux.GuestGateDispatch, *,
                        connect_deadline: float) -> subprocess.CompletedProcess[bytes]:
            stream = stream_guest_bundle(repo, command, bootstrap, timeout, link, armed, dispatch,
                                         connect_deadline=connect_deadline)
            self.assertEqual(stream.returncode, 255)
            events.append('SSH failed')
            raise mac_linux.GuestUnavailable('fixture SSH failed')

        def interrupt_jump(_code: CodeType, origin: int, destination: int) -> None:
            if destination < origin and events == ['reserved', 'SSH failed']:
                lock_statuses.append(subprocess.call(['flock', '-x', '-n', self.run_lock(), 'true']))
                events.append('interrupted')
                raise interruption

        monitoring = sys.monitoring
        run_code = mac_linux.run_remote.__code__
        tool_id = next(index for index in range(6) if monitoring.get_tool(index) is None)
        monitoring.use_tool_id(tool_id, 'guest retry jump fixture')
        try:
            _ = monitoring.register_callback(tool_id, monitoring.events.JUMP, interrupt_jump)
            monitoring.set_local_events(tool_id, run_code, monitoring.events.JUMP)
            with (patch.object(mac_linux, 'mac_linux_reservation', reservation),
                  patch.object(mac_linux, 'stream_guest_bundle', fail_stream),
                  self.assertRaises(KeyboardInterrupt) as raised):
                _ = self.route('disconnect-before-copy')
        finally:
            monitoring.set_local_events(tool_id, run_code, 0)
            _ = monitoring.register_callback(tool_id, monitoring.events.JUMP, None)
            monitoring.free_tool_id(tool_id)
        self.assertIs(raised.exception, interruption)
        self.assertEqual(events, ['reserved', 'SSH failed', 'interrupted', 'released'])
        self.assertEqual(lock_statuses, [1, 0])
        self.assertEqual(self.trace.read_text().splitlines(), ['probe', 'arm', 'run', 'cleanup'])

    def test_run_and_cleanup_refuse_a_symlink_lock(self) -> None:
        lock = self.run_lock()
        lock.parent.mkdir(parents=True)
        outside = self.root / 'outside-lock'
        _ = outside.write_text('keep this file\n')
        lock.symlink_to(outside)
        settings = mac_linux.read_settings(conf.read(self.registry))
        source = mac_linux.candidate_source(self.repo, ALL_MODULES)
        armed = mac_linux.arm_guest(settings, 'symlink-fixture')
        run = subprocess.run(['bash', '-c', mac_linux.run_shell(settings, source, 0, armed)],
                             env={**os.environ, 'HOME': str(self.guest_home)}, capture_output=True, text=True, check=False)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn('run lock must not be a symlink', run.stderr)
        proof = mac_linux.prove_guest_end(settings, armed)
        self.assertIsInstance(proof, mac_linux.GuestEndPending)
        assert isinstance(proof, mac_linux.GuestEndPending)
        self.assertIn('run lock must not be a symlink', proof.detail)
        self.assertEqual(outside.read_text(), 'keep this file\n')


if __name__ == '__main__':
    _ = unittest.main()
