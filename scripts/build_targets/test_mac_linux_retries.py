"""Test Mac Linux retries."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
import os
import subprocess
import tarfile
import time
from typing import cast
import unittest
from unittest.mock import Mock, call, patch
from scripts.build_targets import execution_transport
from scripts.build_targets import mac_linux, target_config
from scripts.lib import conf
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import gate
from scripts.production.gate_routes import GateJobKind, GateResultUnknown, GateRun
from scripts.build_targets.test_mac_linux import MacLinuxRouteFixture


class MacLinuxRouteTests(MacLinuxRouteFixture):
    def test_guest_deadline_stops_a_hung_runner(self) -> None:
        configuration = self.registry.with_name('mac_linux.conf')
        _ = configuration.write_text(configuration.read_text().replace('seconds=7', 'seconds=3'))
        with (patch.dict(os.environ, {'FIXTURE_RUN_SECONDS': '3', 'FIXTURE_TRANSFER_SECONDS': '4'}),
              patch.object(execution_transport, 'MAC_LINUX_TRANSFER_ALLOWANCE_SECONDS', 4)):
            with self.assertRaisesRegex(GateResultUnknown, r'SSH or source stream exited (9|137):') as result:
                _ = self.route('hang')
        self.assertIn('Guest cleanup: ended', str(result.exception))
        self.assertTrue((self.root / 'run.group').is_file())
        self.assertEqual(subprocess.call(['flock', '-x', '-n', self.run_lock(), 'true']), 0)
        self.assertEqual(self.trace.read_text().splitlines(), ['probe', 'arm', 'run', 'cleanup'])

    def test_guest_returns_its_time_limit_result(self) -> None:
        configuration = self.registry.with_name('mac_linux.conf')
        _ = configuration.write_text(configuration.read_text().replace('seconds=7', 'seconds=2'))
        with (patch.dict(os.environ, {'FIXTURE_RUN_SECONDS': '2', 'FIXTURE_GUEST_RESULT': 'time-limit',
                                     'FIXTURE_EXPECTED_MAIN': self.git('rev-parse', 'origin/main')}),
              redirect_stdout(io.StringIO()) as output,
              redirect_stderr(io.StringIO()) as errors):
            result = gate.run_gate_suites(self.repo, full=True, module_time_limit_s=3,
                                          target=gate.MacLinuxAssignment(self.placed))
        assert isinstance(result, mac_linux.MacLinuxGateRun), result
        self.assertFalse(result.passed)
        self.assertEqual(result.time_limit_report, 'time limit: limit 2 s')
        self.assertEqual([job.returncode for job in result.jobs], [124, 124])
        self.assertIn(result.time_limit_report, output.getvalue().splitlines())
        self.assertIn(result.time_limit_report, errors.getvalue().splitlines())
        for job in result.jobs:
            self.assertIn(f'--- {job.suite}/{job.module} exit=124 ---\n  {result.time_limit_report}', errors.getvalue())
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_guest_import_failure_fails_the_gate(self) -> None:
        self.use_real_gate_report()
        path = 'scripts/fixture/broken.py'
        _ = (self.repo / path).write_text('raise RuntimeError("fixture import failure")\n')
        _ = self.git('add', '.')
        _ = self.git('commit', '-qm', 'Add a broken import')
        with (patch.dict(os.environ, {'FIXTURE_GUEST_RESULT': 'import-red',
                                     'FIXTURE_EXPECTED_MAIN': self.git('rev-parse', 'origin/main')}),
              redirect_stderr(io.StringIO()) as errors):
            result = gate.run_gate_suites(self.repo, target=gate.MacLinuxAssignment(self.placed),
                                          imports=(path,))
        with tarfile.open(self.root / 'source.payload') as archive:
            request = archive.extractfile('request.json')
            assert request is not None
            row = cast(mac_linux.GuestRequest, json.load(request))
        self.assertEqual(row.get('imports'), [path])
        self.assertIsInstance(result, mac_linux.MacLinuxGateRun)
        self.assertFalse(result.passed)
        job, = result.jobs
        self.assertIs(job.kind, GateJobKind.IMPORT_CHECK)
        self.assertEqual(job.returncode, 1)
        self.assertIn(f'Python import failed: {path}', job.output)
        self.assertIn('RuntimeError: fixture import failure', errors.getvalue())
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_guest_retries_one_inner_connect_failure_for_each_ssh_call(self) -> None:
        with (self.retry_clock() as delays,
              patch.dict(os.environ, {'FIXTURE_SSH_PROBE': 'reset', 'FIXTURE_SSH_ARM': 'refused',
                                      'FIXTURE_SSH_RUN': 'reset', 'FIXTURE_SSH_CLEANUP': 'reset'})):
            result = self.route()
        assert isinstance(result, mac_linux.MacLinuxGateRun), result
        self.assertTrue(result.passed)
        self.assert_bundle(result, mac_linux.BundleForm.FIRST, mac_linux.BundleReason.FIRST_RUN, 'first')
        self.assertEqual(len(self.consumed), 1)
        self.assert_guest_clean('probe', 'probe', 'arm', 'arm', 'run', 'run', 'cleanup', 'cleanup')
        self.assertEqual(delays, [1, 1, 1, 1])

    def test_three_inner_connect_resets_refuse_the_run_with_the_attempt_count(self) -> None:
        with (self.retry_clock() as delays,
              patch.dict(os.environ, {'FIXTURE_SSH_RUN': 'reset,reset,reset'})):
            reason = self.unconfirmed(self.route())
        self.assertIn('Connection reset by peer after 3 connect attempts', reason)
        self.assertIn('Guest cleanup: ended', reason)
        self.assert_guest_clean('probe', 'arm', 'run', 'run', 'run', 'cleanup')
        self.assertFalse((self.guest_home / 'build').exists())
        self.assertEqual(delays, [1, 1])

    def test_probe_arm_and_stream_use_the_configured_connect_attempt_limit(self) -> None:
        _ = write_config_fixture(self.registry.with_name('mac_linux.conf'), 'ssh.connect_attempts=1\n')
        for stage, events in (('run', ('probe', 'arm', 'run', 'cleanup')),
                              ('arm', ('probe', 'arm')), ('probe', ('probe',))):
            with self.subTest(stage=stage), patch.dict(os.environ, {f'FIXTURE_SSH_{stage.upper()}': 'reset'}):
                _ = self.trace.write_text('')
                reason = self.unconfirmed(self.route())
                self.assertIn('Connection reset by peer after 1 connect attempt', reason)
                self.assert_guest_clean(*events)

    def test_zero_exit_with_empty_reply_retries_only_the_exact_inner_connect_diagnostic(self) -> None:
        detail = b'ssh: connect to host 127.0.0.1 port 31022: Connection reset by peer\n'
        diagnostics = mac_linux.INNER_CONNECT_MARKER.encode() + b'\n' + detail
        for data, stderr, bundle, retries in (
                (b'', diagnostics, True, True),
                (b'\n\n', diagnostics, True, True),
                (b'\n\n', diagnostics, False, False),
                (b'\n1\n', diagnostics, True, False),
                (b'', detail, True, False),
                (b'', b'mac-linux command accepted fixture\n' + diagnostics, True, False)):
            with self.subTest(data=data, stderr=stderr, bundle=bundle):
                failed = subprocess.CompletedProcess[bytes]([], 0, data, stderr)
                success = subprocess.CompletedProcess[bytes]([], 0, b'reply\n17\n', b'')
                stream = Mock(side_effect=[failed, success])
                with patch.object(mac_linux, 'sleep') as delay:
                    result = mac_linux.retry_guest_connect(stream, time.monotonic() + 10, attempt_limit=3,
                                                            bundle_stream=bundle)
                self.assertIs(result, success if retries else failed)
                self.assertEqual(stream.call_count, 2 if retries else 1)
                self.assertEqual(delay.call_count, int(retries))

    def test_inner_reset_after_the_guest_started_does_not_retry(self) -> None:
        with (self.retry_clock() as delays,
              patch.dict(os.environ, {'FIXTURE_SSH_RUN': 'reset,reset-after-start'}),
              self.assertRaises(GateResultUnknown) as result):
            _ = self.route()
        self.assertIn(mac_linux.RUN_START, str(result.exception))
        self.assertIn('Connection reset by peer', str(result.exception))
        self.assert_guest_clean('probe', 'arm', 'run', 'run', 'cleanup')
        self.assertEqual(delays, [1])

    def test_a_different_ssh_error_does_not_retry(self) -> None:
        with (self.retry_clock() as delays,
              patch.dict(os.environ, {'FIXTURE_SSH_RUN': 'reset,denied'})):
            reason = self.unconfirmed(self.route())
        self.assertIn('Permission denied (publickey)', reason)
        self.assert_guest_clean('probe', 'arm', 'run', 'run', 'cleanup')
        self.assertFalse((self.guest_home / 'build').exists())
        self.assertEqual(delays, [1])

    def test_the_guest_connect_deadline_can_stop_retries_before_three_attempts(self) -> None:
        settings = replace(mac_linux.read_settings(conf.read(self.registry)), unreachable_wait_seconds=1)
        with (patch.dict(os.environ, {'FIXTURE_SSH_PROBE': 'reset'}),
              patch.object(mac_linux, 'sleep') as delay,
              self.assertRaisesRegex(mac_linux.GuestUnavailable, 'after 1 connect attempt')):
            _ = mac_linux.read_guest_main(settings)
        delay.assert_not_called()
        self.assert_guest_clean('probe')

    def test_guest_stderr_after_input_before_lock_cannot_retry(self) -> None:
        for fault in ('reset-before-lock', 'forged-marker'):
            with self.subTest(fault=fault), patch.dict(os.environ, {'FIXTURE_SSH_RUN': fault}):
                _ = self.trace.write_text('')
                reason = self.unconfirmed(self.route())
                self.assertIn('SSH or source stream exited 255', reason)
                self.assertIn('Connection reset by peer', reason)
                if fault == 'forged-marker':
                    self.assertIn('The guest SSH command exited 254.', reason)
                self.assertEqual(len((self.root / 'received-before-lock').read_bytes()), 16)
                self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')
                self.assertEqual(list(self.root.glob('mac-linux-ssh.*')), [])

    def test_stream_connect_deadline_bounds_both_ssh_hops_and_the_local_wait(self) -> None:
        key = target_config.UNREACHABLE_WAIT_KEY
        _ = self.registry.write_text(self.registry.read_text().replace(f'{key}=20', f'{key}=5'))
        with patch.dict(os.environ, {'FIXTURE_SSH_RUN': 'slow-connect', 'FIXTURE_MAC_STREAM_DELAY': '2.1'}):
            result = self.route()
        elapsed = time.monotonic()
        mac_timeout, guest_timeout, started = (self.root / 'connect-timing').read_text().split()
        mac_seconds = int(mac_timeout.removeprefix('ConnectTimeout='))
        guest_seconds = int(guest_timeout.removeprefix('ConnectTimeout='))
        self.assertLessEqual(guest_seconds, mac_seconds - 1)
        self.assertLess(elapsed - float(started), 4)
        reason = self.unconfirmed(result)
        self.assertIn('guest SSH connect deadline expired before command acceptance', reason)
        self.assertIn('did not confirm the run ended within 5 seconds', reason)
        self.assertEqual(self.trace.read_text().splitlines(), ['probe', 'arm', 'run'])

    def test_inner_ssh_does_not_start_with_less_than_one_second_left(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        now = 0.0
        read = os.read
        mac_ready = (mac_linux.INNER_CONNECT_READY + '\n').encode()

        def read_after_outer_hop(fd: int, size: int) -> bytes:
            nonlocal now
            data = read(fd, size)
            if data == mac_ready:
                now = settings.unreachable_wait_seconds - 0.5
            return data

        with (patch.object(mac_linux, 'monotonic', lambda: now),
              patch.object(os, 'read', read_after_outer_hop)):
            reason = self.unconfirmed(self.route())
        self.assertIn('Less than one second remains for the guest SSH connection.', reason)
        self.assertIn('Guest cleanup: ended', reason)
        self.assert_guest_clean('probe', 'arm', 'cleanup')

    def test_mac_wrapper_runs_under_bash_and_zsh(self) -> None:
        for shell in ('bash', 'zsh'):
            with self.subTest(shell=shell), patch.dict(os.environ, {'FIXTURE_MAC_SHELL': shell}):
                _ = self.trace.write_text('')
                result = self.route()
                assert isinstance(result, GateRun), result
                self.assertTrue(result.passed)
                self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')
                self.assertEqual(list(self.root.glob('mac-linux-ssh.*')), [])

    def test_guest_probe_retries_a_crlf_ssh_client_log(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        with (patch.dict(os.environ, {'FIXTURE_SSH_PROBE': 'reset'}),
              patch.object(mac_linux, 'sleep') as delay):
            self.assertIsInstance(mac_linux.read_guest_main(settings), mac_linux.EmptyGuestMain)
        delay.assert_called_once_with(mac_linux.CONNECT_RETRY_SECONDS)
        self.assert_guest_clean('probe', 'probe')

    def test_arm_stays_valid_through_a_connect_retry(self) -> None:
        with (patch.object(mac_linux, 'SSH_CONNECT_TIMEOUT_SECONDS', 1),
              patch.dict(os.environ, {'FIXTURE_SSH_RUN': 'reset'})):
            result = self.route()
        assert isinstance(result, GateRun), result
        self.assertTrue(result.passed)
        self.assert_guest_clean('probe', 'arm', 'run', 'run', 'cleanup')

    def test_cleanup_recovers_after_three_inner_connect_failures(self) -> None:
        with (patch.object(mac_linux, 'sleep') as delay,
              patch.dict(os.environ, {'FIXTURE_SSH_CLEANUP': 'reset,reset,reset'})):
            result = self.route()
        assert isinstance(result, GateRun), result
        self.assertTrue(result.passed)
        self.assertEqual(delay.call_args_list, [call(1), call(1), call(8)])
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup', 'cleanup', 'cleanup', 'cleanup')

    def test_interrupted_cleanup_pause_keeps_the_connect_attempt_count(self) -> None:
        for attempt_limit, pauses in ((3, [call(1), call(1), call(1), call(8)]),
                                      (2, [call(1), call(8), call(8)])):
            with self.subTest(attempt_limit=attempt_limit):
                _ = self.trace.write_text('', encoding='utf-8')
                _ = write_config_fixture(self.registry.with_name('mac_linux.conf'),
                                         f'ssh.connect_attempts={attempt_limit}\n')
                settings = mac_linux.read_settings(conf.read(self.registry))
                armed = mac_linux.arm_guest(settings, 'cleanup-connect-interrupt')
                end = mac_linux.GuestEndWait(settings, armed)
                failures = ','.join(['reset'] * attempt_limit)
                with (patch.object(mac_linux, 'sleep', side_effect=[None, KeyboardInterrupt(), None, None]) as delay,
                      patch.dict(os.environ, {'FIXTURE_SSH_CLEANUP': failures})):
                    with self.assertRaises(KeyboardInterrupt):
                        end.run()
                    end.run()
                self.assertTrue(end.proven)
                self.assertEqual(delay.call_args_list, pauses)
                self.assert_guest_clean('arm', *(('cleanup',) * (attempt_limit + 1)))


if __name__ == '__main__':
    _ = unittest.main()
