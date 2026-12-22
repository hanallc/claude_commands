"""Test Mac Linux reports."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import socket
import subprocess
import sys
from threading import Event
import time
from typing import cast, override
import unittest
from unittest.mock import Mock, patch
from scripts.aws_target import cloud_gate
from scripts.build_queue import (
    admission_client, admission_protocol as wire, admission_records, admission_wire, placement,
    progress_profile, remote_use,
)
from scripts.build_targets import mac_linux
from scripts.build_targets.mac_linux import send_guest_execution
from scripts.buildlog import machine_facts, store
from scripts.lib import build_folders, conf, conf_fixture
from scripts.lib.socket_test_support import short_socket_directory
from scripts.lint.memory_test_support import write_config_fixture, write_private_build_roots
from scripts.production import affected_modules, gate
from scripts.production.gate_routes import GateResultUnknown, GateRun, ModuleCoverage, SuiteMode
from scripts.test_times.gate_record import WallClockSpan
from scripts.build_targets.test_mac_linux import MacLinuxRouteFixture


class MacLinuxRouteTests(MacLinuxRouteFixture):
    def test_completion_report_does_not_wait_for_stalled_configuration(self) -> None:
        entered = Event()
        release = Event()
        finished = Event()
        read = conf.read
        dispatch = self.guest_dispatch()
        dispatch.started = mac_linux.ArmedGuestAttempt('stream-attempt', 'f' * 32, 'boot-id', 10, 'guest', '/fixture')

        def read_config(file: str | Path) -> conf.ConfigRead:
            if file == 'build_admission':
                entered.set()
                _ = release.wait(3)
                finished.set()
            return read(file)

        with (patch.object(conf, 'read', read_config),
              patch.object(mac_linux, 'SSH_CONNECT_TIMEOUT_SECONDS', 0.2),
              patch.object(mac_linux, 'send_guest_execution') as send,
              redirect_stderr(io.StringIO()) as errors):
            try:
                mac_linux.settle_guest_dispatch(dispatch, placement.AttemptCompleted(0))
                self.assertTrue(entered.is_set())
                self.assertFalse(finished.is_set(), 'The completion report waited for configuration.')
            finally:
                release.set()
                if entered.is_set():
                    self.assertTrue(finished.wait(1))
            send.assert_not_called()
        self.assertEqual(errors.getvalue(), 'Mac Linux guest completion report failed: '
                         + 'the queue report configuration read timed out\n')

    def test_guest_report_failure_warns_once_and_keeps_the_result(self) -> None:
        self.use_fixture_checkout()
        with (redirect_stderr(io.StringIO()) as errors,
              patch.object(mac_linux, 'send_guest_execution', side_effect=wire.AdmissionUnavailable('fixture refusal'))):
            result = self.route()
        assert isinstance(result, GateRun), result
        self.assertTrue(result.passed)
        self.assertEqual(errors.getvalue().count('Mac Linux guest queue report failed: fixture refusal'), 1)
        self.assertEqual(errors.getvalue().count('Mac Linux guest completion report failed: fixture refusal'), 1)

    def test_unsaved_guest_completion_warns_once_and_keeps_the_result(self) -> None:
        self.use_fixture_checkout()
        permission = placement.PermissionConsumed(1.0)
        pending = wire.DispatchStatus(self.placed, placement.CurrentAssignment(), permission)

        def status(_request: admission_wire.PlacementStatusRequest, *, deadline: float,
                   timeout: float) -> admission_wire.PlacementStatusReply:
            self.assertGreater(deadline, time.monotonic())
            self.assertEqual(timeout, 1)
            return admission_wire.PlacementStatusReply(admission_wire.KnownPlacementStatus(
                self.placed, pending.state, self.consumed[0][0].claim, permission))

        with (patch.object(mac_linux, 'send_guest_execution', return_value=pending) as send,
              patch.object(mac_linux, '_guest_queue_query', side_effect=status) as query,
              redirect_stderr(io.StringIO()) as errors):
            result = self.route()
        assert isinstance(result, GateRun), result
        self.assertTrue(result.passed)
        _start, completion = send.call_args_list
        report = cast(wire.ExecutionReport, completion.args[0])
        self.assertEqual(report.outcome, placement.AttemptCompleted(0))
        query.assert_called_once_with(admission_wire.PlacementStatusRequest(
            self.placed.episode, self.placed.attempt, include_permission=True,
            code_version=admission_client.LOADED_ADMISSION_CODE_VERSION), **completion.kwargs)
        self.assertEqual(errors.getvalue(), 'Mac Linux guest completion report failed: the queue did not save the guest completion\n')

    def test_closed_stderr_keeps_the_failed_guest_verdict_after_a_report_timeout(self) -> None:
        completions: list[wire.ExecutionReport] = []

        def report(request: wire.ExecutionReport, *, deadline: float, timeout: float) -> wire.DispatchStatus:
            self.assertGreater(deadline, time.monotonic())
            if isinstance(request.outcome, placement.AttemptCompleted):
                completions.append(request)
                raise wire.AdmissionUnavailable(f'no answer in {timeout:g} s')
            return wire.DispatchStatus(self.placed, placement.CurrentAssignment(), placement.PermissionConsumed(1.0))

        with (redirect_stderr(io.StringIO()) as errors,
              patch.object(errors, 'write', side_effect=BrokenPipeError('fixture stderr pipe closed')) as write,
              patch.object(mac_linux, 'send_guest_execution', report)):
            result = self.route('red')
        assert isinstance(result, GateRun), result
        self.assertFalse(result.passed)
        self.assertEqual([job.returncode for job in result.jobs], [1, 1])
        completion, = completions
        self.assertEqual(completion.outcome, placement.AttemptCompleted(1))
        self.assertEqual(completion.path, placement.DispatchPathSettled())
        write.assert_called_once_with('Mac Linux guest completion report failed: no answer in 1 s\n')

    def test_guest_module_progress_uses_the_placement_sidecar(self) -> None:
        self.use_fixture_checkout()
        sidecar = self.root / 'placement.cgroup'
        response = wire.DispatchStatus(self.placed, placement.CurrentAssignment(), placement.PermissionConsumed(1.0))
        with (patch.dict(os.environ, {'BUILDLOG_PLACEMENT_SIDECAR': str(sidecar)}),
              patch.object(mac_linux, 'send_guest_execution', return_value=response)):
            result = self.route()
        self.assertIsInstance(result, GateRun)
        self.assertEqual(progress_profile.read_counter(sidecar), progress_profile.ProgressCounter('modules', 2, 3))

    def test_guest_ssh_does_not_receive_the_placement_sidecar(self) -> None:
        sidecar = self.root / 'placement.cgroup'
        with patch.dict(os.environ, {'BUILDLOG_PLACEMENT_SIDECAR': str(sidecar), 'FIXTURE_CHECK_SIDECAR': '1'}):
            result = self.route()
            self.assertEqual(os.environ.get('BUILDLOG_PLACEMENT_SIDECAR'), str(sidecar))
        self.assertIsInstance(result, GateRun, result)
        self.assertEqual(progress_profile.read_counter(sidecar), progress_profile.ProgressCounter('modules', 2, 3))

    def test_stream_reports_start_and_progress_before_the_guest_exits(self) -> None:
        armed = mac_linux.ArmedGuestAttempt('stream-attempt', 'f' * 32, 'boot-id', 10, 'guest', '/fixture/checkout')
        dispatch = self.guest_dispatch()
        sidecar = self.root / 'placement.cgroup'
        publish_counter = progress_profile.publish_counter
        reports: list[wire.ExecutionReport] = []

        caller, guest = socket.socketpair()
        with caller, guest:
            def report(request: wire.ExecutionReport, *, deadline: float, timeout: float) -> wire.DispatchStatus:
                self.assertGreater(deadline, time.monotonic())
                self.assertEqual(timeout, 1)
                reports.append(request)
                caller.sendall(b's')
                return wire.DispatchStatus(self.placed, placement.CurrentAssignment(), placement.PermissionConsumed(1.0))

            def publish(path: Path, counter: progress_profile.ProgressCounter) -> None:
                publish_counter(path, counter)
                if counter.done == 2:
                    caller.sendall(b'd')

            start = mac_linux.run_start_line(armed.attempt)
            records = '\n'.join(mac_linux.GUEST_PROGRESS + json.dumps(line) for line in (
                'Runner: 3 modules, whole machine, 2 CPUs', 'first exit=0 seconds=0.1', 'second exit=0 seconds=0.1'))
            program = ('import os, sys; fd = int(sys.argv[1]); '
                       + 'print("mac-linux run start wrong-attempt", file=sys.stderr, flush=True); '
                       + f'print({start!r}, file=sys.stderr, flush=True); '
                       + 'assert os.read(fd, 1) == b"s"; '
                       + f'print({start!r}, file=sys.stderr, flush=True); '
                       + f'print({records!r}, flush=True); '
                       + 'assert os.read(fd, 1) == b"d"; print("reply")')
            command = [sys.executable, '-c', program, str(guest.fileno())]
            with (patch.dict(os.environ, {'BUILDLOG_PLACEMENT_SIDECAR': str(sidecar)}),
                  patch.object(mac_linux, 'send_guest_execution', report),
                  patch.object(progress_profile, 'publish_counter', publish)):
                result = mac_linux.stream_guest_bundle(self.repo, command, b'', 5, guest.fileno(), armed, dispatch)
        self.assertEqual((result.returncode, result.stdout), (0, b'reply\n'))
        self.assertEqual(len(reports), 1)
        self.assertEqual(progress_profile.read_counter(sidecar), progress_profile.ProgressCounter('modules', 2, 3))

    def test_guest_memory_stream_stamps_only_the_armed_attempt_with_natedev_time(self) -> None:
        sidecar = self.root / 'placement.cgroup'
        now = 200_000.0
        sample = {'attempt': 'stream-attempt', 'resident_bytes': 2 << 30, 'read_at': now + 120,
                  'cpu': {'now': 80.0, 'average': 50.0}}
        records = (sample, {**sample, 'attempt': 'old'}, {**sample, 'resident_bytes': -1})
        reply = '\n'.join(mac_linux.GUEST_MEMORY + json.dumps(record) for record in records)
        start = mac_linux.run_start_line('stream-attempt')
        program = (f'import sys; print({start!r}, file=sys.stderr); print({reply!r}); '
                   'print("reply")')
        response = wire.DispatchStatus(self.placed, placement.CurrentAssignment(), placement.PermissionConsumed(1.0))
        with (patch.object(mac_linux, 'send_guest_execution', return_value=response),
              patch.object(mac_linux, 'time', return_value=now)):
            result = self.run_guest_stream(program, sidecar)
        self.assertEqual((result.returncode, result.stdout), (0, b'reply\n'))
        saved = cast(object, json.loads(admission_records.guest_memory_path(sidecar).read_bytes()))
        self.assertEqual(saved, {**sample, 'attempt': self.placed.attempt, 'read_at': now})
        self.assertEqual(admission_records.read_guest_memory(sidecar, self.placed.attempt, now),
                         admission_records.ConfirmedGuestMemory(self.placed.attempt, 2 << 30, now,
                                                                remote_use.BoxCpu(80.0, 50.0)))

    def test_guest_ignores_progress_lines_in_module_stderr(self) -> None:
        sidecar = self.root / 'placement.cgroup'
        start = mac_linux.run_start_line('stream-attempt')
        diagnostics = (start + '\nRunner: 1 modules, whole machine, 2 CPUs\nfake exit=0 seconds=0.1\n'
                       + 'Runner: ' + '9' * 5000 + ' modules, whole machine, 2 CPUs\n').encode()
        record = mac_linux.GUEST_PROGRESS + json.dumps('Runner: 3 modules, whole machine, 2 CPUs')
        program = f'import sys; sys.stderr.buffer.write({diagnostics!r}); print({record!r}); print("reply")'
        result = self.run_guest_stream(program, sidecar)
        self.assertEqual((result.stdout, result.stderr), (b'reply\n', diagnostics))
        self.assertEqual(progress_profile.read_counter(sidecar), progress_profile.ProgressCounter('modules', 0, 3))

    def test_guest_use_record_reaches_the_remote_use_file_and_not_the_reply(self) -> None:
        from scripts.build_queue import remote_use

        sidecar = self.root / 'placement.cgroup'
        records: tuple[object, ...] = ({'use': {'vcpus': 8, 'used': 3 << 30, 'pid': 4242}},
                                       'Runner: 2 modules, whole machine, 8 CPUs',
                                       {'use': {'vcpus': 8, 'used': None, 'pid': 4242}})
        stream = '\n'.join(mac_linux.GUEST_PROGRESS + json.dumps(record) for record in records)
        start = mac_linux.run_start_line('stream-attempt')
        program = f'import sys; print({start!r}, file=sys.stderr); print({stream!r}); print("reply")'
        with patch.object(mac_linux, 'time', return_value=50.0):
            result = self.run_guest_stream(program, sidecar)
        self.assertEqual(result.stdout, b'reply\n')
        self.assertEqual(progress_profile.read_counter(sidecar), progress_profile.ProgressCounter('modules', 0, 2))
        reported = remote_use.RemoteUse(8, remote_use.UnknownUse(), 4242, 50.0)
        self.assertEqual(remote_use.read(sidecar), reported)
        self.assertEqual(admission_records.read_guest_use(sidecar, self.placed.attempt, consumed_at=49.0), (reported, 8))

    def test_legacy_guest_use_cannot_predate_the_current_launch(self) -> None:
        from scripts.build_queue import remote_use

        sidecar = self.root / 'placement.cgroup'
        reported = remote_use.RemoteUse(8, 3 << 30, 4242, 50.0)
        remote_use.publish(sidecar, reported)
        unknown = admission_records.GuestCpuCountUnavailable()
        self.assertEqual(admission_records.read_guest_use(sidecar, self.placed.attempt, consumed_at=50.0),
                         (reported, unknown))
        self.assertEqual(admission_records.read_guest_use(sidecar, self.placed.attempt, consumed_at=51.0),
                         (remote_use.NoRemoteUse('the remote use record predates the guest launch'), unknown))

    def test_guest_use_is_total_minus_available_memory(self) -> None:
        meminfo = 'MemTotal:       16000 kB\nMemFree:  1000 kB\nMemAvailable:    6000 kB\n'
        with patch.object(Path, 'read_text', return_value=meminfo):
            self.assertEqual(mac_linux.guest_used_bytes(), 10000 * 1024)
        with patch.object(Path, 'read_text', return_value='MemTotal: 16000 kB\n'):
            self.assertIsNone(mac_linux.guest_used_bytes())

    def test_guest_progress_parses_each_record_once(self) -> None:
        from scripts.aws_target import cloud_gate

        sidecar = self.root / 'placement.cgroup'
        records = ('Runner: 4 modules, whole machine, 2 CPUs', 'first exit=0 seconds=0.1',
                   'second exit=0 seconds=0.1', 'first exit=0 seconds=0.1')
        stream = '\n'.join(mac_linux.GUEST_PROGRESS + json.dumps(record) for record in records)
        start = mac_linux.run_start_line('stream-attempt')
        program = f'import sys; print({start!r}, file=sys.stderr); print({stream!r}); print("reply")'
        observe = cloud_gate.ModuleProgress.observe
        observed: list[str] = []

        def record_progress(progress: cloud_gate.ModuleProgress, line: str) -> None:
            observed.append(line)
            observe(progress, line)

        with patch.object(cloud_gate.ModuleProgress, 'observe', record_progress):
            result = self.run_guest_stream(program, sidecar)
        self.assertEqual(result.stdout, b'reply\n')
        self.assertEqual(observed, list(records))
        self.assertEqual(progress_profile.read_counter(sidecar), progress_profile.ProgressCounter('modules', 2, 4))

    def test_guest_module_records_reach_the_natedev_log_as_they_arrive(self) -> None:
        records: tuple[object, ...] = ('Runner: 2 modules, whole machine, 8 CPUs', {'use': {'vcpus': 8, 'used': None, 'pid': 7}},
                                       'first exit=0 seconds=0.1', 'second\nexit=1 seconds=0.2')
        stream = '\n'.join(mac_linux.GUEST_PROGRESS + json.dumps(record) for record in records)
        start = mac_linux.run_start_line('stream-attempt')
        program = f'import sys; print({start!r}, file=sys.stderr); print({stream!r}); print("reply")'
        log = io.StringIO()
        with redirect_stdout(log):
            result = self.run_guest_stream(program, self.root / 'placement.cgroup')
        self.assertEqual(result.stdout, b'reply\n')
        self.assertEqual(log.getvalue().splitlines(), [
            'mac-linux: Runner: 2 modules, whole machine, 8 CPUs', 'mac-linux: first exit=0 seconds=0.1',
            'mac-linux: second exit=1 seconds=0.2'])

    def test_stream_collects_the_report_timeout_before_returning(self) -> None:
        timeout = 0.2
        _ = (self.root / 'config/build_admission.conf').write_text(
            f'# range: 0.01..\nquery_timeout_seconds={timeout}\n', encoding='utf-8')
        start = mac_linux.run_start_line('stream-attempt')
        program = f'import sys; print({start!r}, file=sys.stderr); print("reply")'
        address = str(Path(self.enterContext(short_socket_directory())) / 'report.sock')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as queue:
            queue.bind(address)
            queue.listen()
            queue.settimeout(1)
            with (patch.dict(os.environ, {'ADMISSION_SOCKET': address}),
                  patch.object(mac_linux, 'send_guest_execution', side_effect=send_guest_execution),
                  redirect_stderr(io.StringIO()) as errors):
                result = self.run_guest_stream(program, self.root / 'placement.cgroup')
            warning = f'Mac Linux guest queue report failed: no answer in {timeout:g} s'
            self.assertEqual(errors.getvalue().count(warning), 1, errors.getvalue())
            connection = queue.accept()[0]
            with connection, connection.makefile('rb') as request_file:
                report = wire.parse_request(request_file.readline())
        self.assertEqual((result.returncode, result.stdout), (0, b'reply\n'))
        self.assertIsInstance(report, wire.ExecutionReport)

    def test_stalled_report_config_read_does_not_hold_the_guest_result(self) -> None:
        read = conf.read
        entered = Event()
        release = Event()
        finished = Event()

        def read_config(file: str | Path) -> conf.ConfigRead:
            if file == 'build_admission':
                entered.set()
                _ = release.wait(3)
                finished.set()
            return read(file)

        start = mac_linux.run_start_line('stream-attempt')
        program = f'import sys; print({start!r}, file=sys.stderr); print("reply")'
        try:
            with (patch.object(conf, 'read', read_config),
                  patch.object(mac_linux, 'SSH_CONNECT_TIMEOUT_SECONDS', 0.2),
                  patch.object(mac_linux, 'send_guest_execution', side_effect=send_guest_execution),
                  redirect_stderr(io.StringIO()) as errors):
                result = self.run_guest_stream(program, self.root / 'placement.cgroup')
                self.assertTrue(entered.is_set())
                self.assertFalse(finished.is_set(), 'The guest waited for the report configuration read.')
                self.assertEqual((result.returncode, result.stdout), (0, b'reply\n'))
                self.assertEqual(errors.getvalue().count('Mac Linux guest queue report failed:'), 1)
        finally:
            release.set()
            if entered.is_set():
                self.assertTrue(finished.wait(1))
        self.assertEqual(errors.getvalue().count('Mac Linux guest queue report failed:'), 1)

    def test_timed_out_stream_stops_ssh_while_the_report_is_stalled(self) -> None:
        entered = Event()
        release = Event()
        finished = Event()
        stop = mac_linux.stop_ssh_process

        def report(*_args: object, **_kwargs: object) -> None:
            entered.set()
            _ = release.wait(3)
            finished.set()
            raise wire.AdmissionUnavailable('fixture late refusal')

        def stop_ssh(process: subprocess.Popen[bytes]) -> None:
            stop(process)
            self.assertTrue(entered.is_set())
            self.assertFalse(finished.is_set(), 'SSH cleanup waited for the report.')
            self.assertEqual(process.returncode, -signal.SIGKILL)

        start = mac_linux.run_start_line('stream-attempt')
        program = f'import signal, sys; print({start!r}, file=sys.stderr, flush=True); signal.pause()'
        with (patch.object(mac_linux, 'report_guest_start', report),
              patch.object(mac_linux, 'stop_ssh_process', stop_ssh),
              redirect_stderr(io.StringIO()) as errors):
            try:
                with self.assertRaisesRegex(mac_linux.GuestResultUnavailable, 'exceeded 1 seconds'):
                    _ = self.run_guest_stream(program, self.root / 'placement.cgroup', timeout=1)
            finally:
                release.set()
                if entered.is_set():
                    self.assertTrue(finished.wait(1))
            self.assertEqual(errors.getvalue().count('Mac Linux guest queue report failed:'), 1, errors.getvalue())

    def test_stream_timeout_preserves_stderr_already_read(self) -> None:
        diagnostic = b'diagnostic: \xff\r\n'
        program = f'import signal, sys; sys.stderr.buffer.write({diagnostic!r}); sys.stderr.flush(); signal.pause()'
        with self.assertRaisesRegex(mac_linux.GuestUnavailable, 'diagnostic:') as caught:
            _ = self.run_guest_stream(program, self.root / 'placement.cgroup', timeout=2)
        self.assertNotIsInstance(caught.exception, mac_linux.GuestResultUnavailable)
        reason = caught.exception.__cause__
        assert isinstance(reason, subprocess.TimeoutExpired)
        self.assertEqual(reason.stderr, diagnostic)

    def test_sandboxed_guest_returns_module_metrics(self) -> None:
        self.use_fixture_checkout()
        result = self.route()
        assert isinstance(result, mac_linux.MacLinuxGateRun), result
        self.assertTrue(result.passed)
        self.assertEqual(result.peak_memory_mib, 30)
        self.assertEqual(result.seconds, 2)
        self.assertEqual([(job.suite, job.module) for job in result.jobs],
                         [('fixture', 'test_first.py'), ('fixture', 'test_second.py')])
        job = result.jobs[0]
        self.assertEqual((job.returncode, job.seconds, job.output, job.cpu_seconds, job.peak_mib),
                         (0, 1.3, 'fixture module output', 1.0, 22))
        assert isinstance(job.times, dict)
        self.assertEqual(job.times['tests_run'], 3)
        self.assert_bundle(result, mac_linux.BundleForm.FIRST, mac_linux.BundleReason.FIRST_RUN, 'first')
        self.assertEqual(result.module_skips, {'scripts/fixture/test_first.py': 0, 'scripts/fixture/test_second.py': 1})
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_guest_direct_runs_keep_the_fixed_checkout_test_runs_parent(self) -> None:
        self.use_fixture_checkout()
        parent = self.guest_home / 'build/claude/mac-linux/target/test-runs'
        with patch.dict(os.environ, {'FIXTURE_DIRECT_TEST_PARENT': str(parent)}):
            result = self.route()
        assert isinstance(result, mac_linux.MacLinuxGateRun), result
        self.assertTrue(result.passed)
        self.assertTrue(parent.is_dir())
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_fixed_guest_checkout_uses_its_relative_gate_parent(self) -> None:
        build = self.root / 'disk'
        checkout = build / 'claude/mac-linux'
        expected = self.gate_root / 'test-runs/claude/mac-linux'
        with (conf_fixture.host_account_home(self.guest_home),
              patch.object(build_folders, 'build_root', return_value=build),
              patch.object(build_folders, 'build_folder_form',
                           return_value=build_folders.FixedRepositoryBuildFolders(mac_linux.TARGET))):
            self.assertEqual(mac_linux.prepare_guest_gate_parent(checkout, self.guest_home), expected)
        self.assertTrue(expected.is_dir())

    def test_guest_gate_uses_a_temporary_parent_outside_home(self) -> None:
        self.use_fixture_checkout()
        fixture_path = os.environ['PATH'].partition(os.pathsep)[2]
        real_bwrap = shutil.which('bwrap', path=fixture_path)
        if real_bwrap is None:
            self.fail('The guest gate mount test requires Bubblewrap.')
        copy = self.guest_home / 'build/claude/mac-linux'
        parent = (self.gate_root / 'test-runs/claude/mac-linux').resolve()
        with patch.dict(os.environ, {'FIXTURE_REAL_BWRAP': real_bwrap}):
            result = self.route()
        assert isinstance(result, mac_linux.MacLinuxGateRun), result
        self.assertTrue(result.passed)
        self.assertEqual(gate.gate_suite_parent(copy, gate.MacLinuxGuestGateParent(parent, self.guest_home)), parent)
        self.assertFalse(parent.is_relative_to((copy / 'target/mac-linux/tmp').resolve()))
        self.assertFalse(parent.is_relative_to(self.guest_home.resolve()))
        self.assertFalse(parent.is_relative_to(copy.resolve()))
        parent_stat = parent.stat()
        self.assertEqual((parent / 'mount-proof').read_text(), f'{parent_stat.st_dev} {parent_stat.st_ino}')
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_guest_launch_passes_the_verified_gate_mount_to_module_subprocesses(self) -> None:
        self.use_fixture_checkout()
        fixture_path = os.environ['PATH'].partition(os.pathsep)[2]
        real_bwrap = shutil.which('bwrap', path=fixture_path)
        if real_bwrap is None:
            self.fail('The guest gate mount test requires Bubblewrap.')
        with patch.dict(os.environ, {'FIXTURE_REAL_BWRAP': real_bwrap, 'FIXTURE_REMOVAL_MODULE_PROOF': '1'}):
            result = self.route()
        assert isinstance(result, mac_linux.MacLinuxGateRun), result
        self.assertTrue(result.passed)
        parent = self.gate_root / 'test-runs/claude/mac-linux'
        self.assertEqual((parent / 'module-proof').read_text(), 'checked')

    def test_guest_copy_uses_the_account_build_root_with_a_different_checkout_setting(self) -> None:
        self.use_fixture_checkout()
        root = self.guest_home / 'configured-output'
        settings = self.repo / 'config/build_folders.conf'
        checkout_settings = settings.read_text(encoding='utf-8')
        write_private_build_roots(settings, root)
        _ = self.git('commit', '-qam', 'Set the guest account build root')
        _ = self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        _ = settings.write_text(checkout_settings, encoding='utf-8')
        _ = self.git('commit', '-qam', 'Keep the candidate build folder settings')

        parent = root / 'claude/mac-linux/target/test-runs'
        with patch.dict(os.environ, {'FIXTURE_GUEST_BUILD_ROOT': str(root), 'FIXTURE_DIRECT_TEST_PARENT': str(parent)}):
            result = self.route()
        assert isinstance(result, mac_linux.MacLinuxGateRun), result
        self.assertTrue(result.passed)
        self.assertTrue(parent.is_dir())
        self.assertFalse((self.guest_home / 'build').exists())
        self.assertEqual(self.trace.read_text(encoding='utf-8').splitlines(), ['probe', 'arm', 'run', 'cleanup'])

    def test_green_guest_saves_each_module_time(self) -> None:
        self.use_fixture_checkout()
        result = self.route()
        assert isinstance(result, GateRun) and result.passed, result
        row = self.recorded_guest_gate()
        self.assertEqual((row['kind'], row['host'], row['status']), ('gate_run', mac_linux.TARGET, 0))
        self.assertEqual(row['max_jobs'], 2)
        self.assertNotIn('vcpus', row)
        modules = cast(list[dict[str, object]], row['modules'])
        self.assertEqual([(module['suite'], module['module'], module['wall_s'], module['cpu_s']) for module in modules],
                         [('fixture', 'test_first.py', 1.3, 1.0), ('fixture', 'test_second.py', 1.3, 1.0)])

        with self.subTest(factor=2.0), patch.dict(os.environ, {'BUILDLOG_DIR': str(self.root / 'double-jobs')}):
            _ = write_config_fixture(self.repo / 'config/gate.conf', 'whole_machine_jobs_per_cpu=2.0')
            _ = write_config_fixture(self.repo / 'config/build_targets.conf')
            runner = self.repo / 'scripts/test_times/module_run.py'
            runner.parent.mkdir()
            runner.touch()
            _ = self.git('add', '.')
            _ = self.git('commit', '-qm', 'Run two jobs per CPU')
            result = self.route('candidate-rerun-limit')
            assert isinstance(result, GateRun) and result.passed, result
            row = self.recorded_guest_gate()
            self.assertEqual(row['max_jobs'], 4)
            self.assertNotIn('vcpus', row)

    def test_guest_affected_full_records_full_selection(self) -> None:
        self.use_fixture_checkout()
        with patch.dict(os.environ, {'FIXTURE_EXPECTED_MAIN': self.git('rev-parse', 'origin/main')}):
            result = gate.run_gate_suites(self.repo, full=True, mode=SuiteMode.TARGETED, module_time_limit_s=3,
                                          target=gate.MacLinuxAssignment(self.placed))
        self.assertTrue(result.passed)
        self.assertEqual([job.module for job in result.jobs], ['test_first.py', 'test_second.py'])
        row = self.recorded_guest_gate()
        self.assertEqual(row['step'], 'test-affected')
        self.assertEqual(row['selection'], 'full')

    def test_guest_records_each_suite_wall_time(self) -> None:
        self.use_fixture_checkout()
        other = self.repo / 'scripts/other'
        other.mkdir()
        (other / 'test_other.py').touch()
        result = self.route('sequential')
        assert isinstance(result, GateRun) and result.passed, result
        self.assertEqual([job.wall_clock for job in result.jobs],
                         [WallClockSpan(1000, 1001), WallClockSpan(1001, 1002), WallClockSpan(1005, 1009)])
        row = self.recorded_guest_gate()
        self.assertEqual(row['wall_s'], 9)
        self.assertEqual(row['suites'], [{'suite': 'fixture', 'wall_s': 2, 'status': 0},
                                         {'suite': 'other', 'wall_s': 4, 'status': 0}])

    def test_named_guest_run_writes_no_gate_record(self) -> None:
        self.use_fixture_checkout()
        with patch.dict(os.environ, {'FIXTURE_GUEST_RESULT': 'pass',
                                     'FIXTURE_MODULE_SECONDS': '7',
                                     'FIXTURE_EXPECTED_MAIN': self.git('rev-parse', 'origin/main')}):
            result = gate.run_gate_suites(self.repo, mode=SuiteMode.TARGETED, target=gate.MacLinuxAssignment(self.placed),
                                          named=('fixture/test_first.py', 'fixture/test_second.py'))
        self.assertTrue(result.passed)
        self.assertEqual([job.module for job in result.jobs], ['test_first.py', 'test_second.py'])
        self.assertEqual(list((store.root() / mac_linux.TARGET).glob('*.jsonl')), [])

    def test_affected_guest_run_records_affected_selection(self) -> None:
        self.use_fixture_checkout()
        # List 1006: an --affected guest run writes one gate_run with selection "affected".
        selection = affected_modules.AffectedSelection(
            affected_modules.CertifiedBase(self.git('rev-parse', 'HEAD'), '2026-12-01T00:00:00Z'),
            ('scripts/fixture/test_second.py',), (self.repo / 'scripts/fixture/test_second.py',))
        ledger = Mock(reuse=Mock(return_value=False))
        with (patch.dict(os.environ, {'FIXTURE_EXPECTED_MAIN': self.git('rev-parse', 'origin/main')}),
              patch.object(gate, 'select_targeted_modules', return_value=(selection, ledger))):
            result = gate.run_gate_suites(self.repo, mode=SuiteMode.TARGETED, module_time_limit_s=3,
                                          target=gate.MacLinuxAssignment(self.placed))
        self.assertTrue(result.passed)
        self.assertEqual([job.module for job in result.jobs], ['test_second.py'])
        row = self.recorded_guest_gate()
        self.assertEqual((row['host'], row['step'], row['selection']), (mac_linux.TARGET, 'test-affected', 'affected'))
        self.assertEqual([module['module'] for module in cast(list[dict[str, object]], row['modules'])],
                         ['test_second.py'])

    def test_guest_saves_distinct_start_and_end_mac_load(self) -> None:
        self.use_fixture_checkout()
        start = time.time() - 2
        end = start + 1
        self.write_mac_load(4.75, 12, start)

        def update_facts(*_args: object, **_options: object) -> None:
            self.write_mac_load(8.25, 12, end)

        with patch.object(mac_linux, 'start_guest_report', side_effect=update_facts) as report:
            result = self.route()
        assert isinstance(result, GateRun) and result.passed, result
        report.assert_called_once()
        row = self.recorded_guest_gate()
        self.assertEqual(row['mac_load_start'], {'state': 'read', 'load': 4.75, 'cpus': 12, 'written': start})
        self.assertEqual(row['mac_load_end'], {'state': 'read', 'load': 8.25, 'cpus': 12, 'written': end})

    def test_guest_saves_absent_mac_load_with_its_reason(self) -> None:
        self.use_fixture_checkout()
        def expire_facts(*_args: object, **_options: object) -> None:
            self.write_mac_load(4.75, 12, time.time() - machine_facts.STALE_SECONDS - 1)

        with patch.object(mac_linux, 'start_guest_report', side_effect=expire_facts) as report:
            result = self.route()
        assert isinstance(result, GateRun) and result.passed, result
        report.assert_called_once()
        row = self.recorded_guest_gate()
        self.assertEqual(row['mac_load_start'], {'state': 'absent', 'reason': 'The machine facts file is missing or invalid.'})
        self.assertEqual(row['mac_load_end'], {'state': 'absent', 'reason': 'The machine facts reading is stale.'})

    def test_child_text_on_standard_output_leaves_the_reply_clean(self) -> None:
        result = self.route('child-stdout')
        assert isinstance(result, mac_linux.MacLinuxGateRun), result
        self.assertTrue(result.passed)
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_dbus_run_session_text_on_standard_output_leaves_the_reply_clean(self) -> None:
        marker = self.root / 'dbus-run-session.ran'
        self.executable(self.root / 'bin/dbus-run-session',
                        f'#!/bin/sh\necho >> {shlex.quote(str(marker))}\n'
                        + 'echo "A dbus-run-session line must stay outside the JSON result."\n'
                        + '[ "$1" = -- ] && shift\nexec "$@"\n')
        del os.environ['FIXTURE_FORK_RUN_COPY']
        result = self.route()
        assert isinstance(result, mac_linux.MacLinuxGateRun), result
        self.assertTrue(result.passed)
        self.assertTrue(marker.exists(), 'The gate did not start under dbus-run-session.')
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_red_module_returns_a_failed_gate(self) -> None:
        self.use_fixture_checkout()
        result = self.route('red')
        assert isinstance(result, GateRun), result
        self.assertFalse(result.passed)
        self.assertEqual([job.returncode for job in result.jobs], [1, 1])
        row = self.recorded_guest_gate()
        self.assertEqual((row['kind'], row['host'], row['status']), ('gate_run', mac_linux.TARGET, 1))
        modules = cast(list[dict[str, object]], row['modules'])
        self.assertEqual([(module['wall_s'], module['status']) for module in modules], [(1.3, 1), (1.3, 1)])
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_guest_runner_failure_returns_reason_and_cleans(self) -> None:
        with (redirect_stdout(io.StringIO()) as output,
              self.assertRaisesRegex(GateResultUnknown, 'fixture guest runner failed') as result):
            _ = self.route('runner-failure')
        self.assertEqual(output.getvalue().splitlines(), ['A guest log line must stay outside the JSON result.'])
        self.assertIn('Guest cleanup: ended', str(result.exception))
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_host_prints_report_before_the_guest_exits(self) -> None:
        armed = mac_linux.ArmedGuestAttempt('stream-attempt', 'f' * 32, 'boot-id', 10, 'guest', '/fixture/checkout')
        dispatch = self.guest_dispatch()
        diagnostic = b'fixture SSH diagnostic\n'
        report = 'Rerun alone: fixture passed\n'
        frame = ('mac-linux report ' + json.dumps(report) + '\n').encode()
        host, guest = socket.socketpair()
        with host, guest:
            class AcknowledgeReport(io.StringIO):
                @override
                def write(self, text: str, /) -> int:
                    size = super().write(text)
                    if self.getvalue() == report:
                        host.sendall(b'1')
                    return size

            program = ('import os, sys; fd = int(sys.argv[1]); '
                       + f'os.write(2, {diagnostic!r}); os.write(1, {frame!r}); '
                       + 'assert os.read(fd, 1) == b"1"; sys.exit(1)')
            with redirect_stdout(AcknowledgeReport()) as output:
                result = mac_linux.stream_guest_bundle(
                    self.repo, [sys.executable, '-c', program, str(guest.fileno())], b'', 5, guest.fileno(),
                    armed, dispatch)
        self.assertEqual(output.getvalue(), report)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (1, b'', diagnostic))

    def test_runner_failure_before_a_test_reports_an_unconfirmed_start(self) -> None:
        # Without Chromium on the guest PATH, the runner stops before a test starts.
        (self.root / 'bin/chromium').unlink()
        # A host can have Chromium, as the guest has: a PATH folder that holds it changes to a fixture folder of links
        # to each of its other entries.
        folders = os.environ['PATH'].split(os.pathsep)
        for index, folder in enumerate(folders):
            if folder and shutil.which('chromium', path=folder):
                links = self.root / f'path-{index}'
                links.mkdir()
                for entry in Path(folder).iterdir():
                    if entry.name != 'chromium':
                        (links / entry.name).symlink_to(entry)
                folders[index] = str(links)
        os.environ['PATH'] = os.pathsep.join(folders)
        self.assertIsNone(shutil.which('chromium'))
        reason = self.unconfirmed(self.route())
        self.assertRegex(reason, r'^SSH or source stream exited 1: .*Chromium is absent from the guest PATH')
        self.assertIn('did not confirm whether the run started', reason)
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_unusable_reply_names_the_exit_status_and_the_stderr_tail(self) -> None:
        reply = mac_linux.GuestReply('', 1, mac_linux.BundleForm.FIRST, mac_linux.BundleReason.FIRST_RUN,
                                     'SSH or source stream exited 0: fixture stderr tail', False)
        source = mac_linux.CandidateSource('head', 'commit', 'tree', 'main', 'origin', 'runner',
                                           frozenset(), ModuleCoverage.COMPLETE)
        request = cast(mac_linux.GuestRequest, cast(object, {}))
        with self.assertRaises(mac_linux.GuestTookNoRun) as before:
            _ = mac_linux.completed_run(reply, request, source)
        self.assertEqual(str(before.exception), 'the guest reply is unusable '
                         + "(Expecting value: line 1 column 1 (char 0)); reply start ''; "
                         + 'SSH or source stream exited 0: fixture stderr tail')
        with self.assertRaises(mac_linux.GuestUnavailable) as after:
            _ = mac_linux.completed_run(replace(reply, tests_started=True), request, source)
        self.assertNotIsInstance(after.exception, mac_linux.GuestTookNoRun)
        self.assertEqual(str(after.exception), 'the guest reply is unusable (Expecting value: line 1 column 1 '
                         + "(char 0)); reply start ''; SSH or source stream exited 0: fixture stderr tail")

    def test_unusable_reply_shows_only_its_first_200_characters(self) -> None:
        reply = mac_linux.GuestReply('a' * 200 + 'b' * 100, 1, mac_linux.BundleForm.FIRST,
                                     mac_linux.BundleReason.FIRST_RUN, 'SSH or source stream exited 0: fixture', False)
        source = mac_linux.CandidateSource('head', 'commit', 'tree', 'main', 'origin', 'runner',
                                           frozenset(), ModuleCoverage.COMPLETE)
        request = cast(mac_linux.GuestRequest, cast(object, {}))
        with self.assertRaises(mac_linux.GuestTookNoRun) as refusal:
            _ = mac_linux.completed_run(reply, request, source)
        self.assertIn(f"; reply start '{'a' * 200}'; SSH or source stream exited 0: fixture", str(refusal.exception))
        self.assertNotIn('b', str(refusal.exception).partition('reply start')[2])

    def test_bad_byte_count_before_the_start_line_took_no_run_and_after_it_refuses(self) -> None:
        attempt = 'fixture-attempt'
        send = mac_linux.BundleSend('', '', mac_linux.BundleForm.FIRST, mac_linux.BundleReason.FIRST_RUN)
        for started, error in ((False, mac_linux.GuestTookNoRun), (True, mac_linux.GuestResultUnavailable)):
            with self.subTest(started=started):
                stream = subprocess.CompletedProcess[bytes]([], 0, b'{"reply": 1}\nno count\xff\n', b'fixture stderr\n')
                with self.assertRaises(mac_linux.GuestUnavailable) as refusal:
                    _ = mac_linux.stream_reply(stream, attempt, 10, send, 'Guest cleanup: ended.', tests_started=started)
                self.assertIs(type(refusal.exception), error)
                self.assertTrue(str(refusal.exception).startswith(
                    "the guest stream gave no byte count ('no count\ufffd'); SSH or source stream exited 0: "),
                    str(refusal.exception))

    def test_stream_result_uses_the_accepted_guest_start(self) -> None:
        stream_guest_bundle = mac_linux.stream_guest_bundle
        for folder in (False, True):
            for status, reason in ((1, 'SSH or source stream exited 1'), (0, 'the guest stream gave no byte count')):
                def stream_result(repo: Path, _command: list[str], _bootstrap: bytes, timeout: int,
                                  link: int, armed: mac_linux.ArmedGuestAttempt,
                                  dispatch: mac_linux.GuestGateDispatch,
                                  **_timing: float) -> subprocess.CompletedProcess[bytes]:
                    marker = (mac_linux.guest_start_line(armed.attempt, self.repo, self.guest_home) if folder
                              else mac_linux.run_start_line(armed.attempt))
                    program = 'import sys; print(sys.argv[1], file=sys.stderr); print("bad count"); sys.exit(int(sys.argv[2]))'
                    return stream_guest_bundle(repo, [sys.executable, '-c', program, marker, str(status)],
                                               b'', timeout, link, armed, dispatch)

                with (self.subTest(folder=folder, status=status),
                      patch.object(mac_linux, 'stream_guest_bundle', side_effect=stream_result)):
                    with self.assertRaisesRegex(GateResultUnknown, reason) as raised:
                        _ = self.route()
                    self.assertIn('Guest cleanup: ended', str(raised.exception))


if __name__ == '__main__':
    _ = unittest.main()
