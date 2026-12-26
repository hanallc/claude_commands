"""Test Mac Linux checkout and cleanup."""

from __future__ import annotations

from collections.abc import Callable, Generator, Sequence
from contextlib import (
    AbstractContextManager, chdir, contextmanager, nullcontext, redirect_stderr, redirect_stdout, suppress,
)
from dataclasses import replace
import errno
import fcntl
import io
import json
import os
from pathlib import Path
import pwd
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from threading import Event, Lock, Thread, Timer
import time
from typing import cast, final, override
import unittest
from unittest.mock import Mock, call, patch
from scripts.build_targets import execution_transport
from scripts.build_queue import (
    admission_client, admission_protocol as wire, admission_records, admission_wire, execution_identity,
    first_step, mac_run, placement, queue_place,
)
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, GateJobNotRecorded, StepJob
from scripts.build_targets import mac_linux, target_config
from scripts.buildlog import sample as machine_sample, store, treekey
from scripts.copies import copies
from scripts.lib import build_folders, conf, process_group, process_start, scratch
from scripts.lib import build_copies_test_support
from scripts.lib.build_copies import CopyQueuePosition
from scripts.lib.process_supervisor import run as managed_run
from scripts.lib.socket_test_support import shared_socket_directory
from scripts.build_queue.queue_fixture import write_process
from scripts.lib.checkout_test_support import write_stdlib_tool
from scripts.lint.memory_test_support import write_config_fixture, write_private_build_roots
from scripts.mac_test import claim_state, eligibility, mac_test, offload
from scripts.lib.gate_state_paths import DEFAULT_GATE_STATE_DIR
from scripts.production import affected_modules, checkpoint_gate, gate
from scripts.production.gate_modules import GateRefused
from scripts.production.gate_routes import ALL_MODULES, GateRun, GuestGateBlocked, RecordSelection, SuiteMode
from scripts.production.test_checkpoint_gate import GatePlacementFixture
from scripts.build_targets.mac_linux_test_support import (
    CHECKOUT, FIXTURE_CLAIM, LIMIT_PROGRAM, MacLinuxRouteBase, SSH_FIXTURE, SSH_MAC_HOP, TYPE_CHECK_FIXTURE,
    standard_output,
)


BWRAP_FIXTURE = '''import os
from pathlib import Path
import subprocess
import sys

if sys.argv[1] == '--json-status-fd':
    # The read limit of a hand made run: run the argv after the limit words, and write its exit status.
    words = sys.argv[1:]
    end = words.index('--')
    assert {'--unshare-net', '--remount-ro', '--chdir'} <= set(words[:end]), words
    status = subprocess.call(words[end + 1:])
    os.write(int(words[1]), f'{{"exit-code": {status}}}\\n'.encode())
    sys.exit(status)
flags = ['--die-with-parent', '--unshare-pid', '--dev-bind', '/', '/',
         '--proc', '/proc', '--bind', os.environ['TMPDIR'], '/tmp', '--tmpfs', '/dev/shm',
         '--setenv', 'TMPDIR', '/tmp']
parent = Path(os.environ['MAC_LINUX_GUEST_GATE_PARENT'])
binding = ['--bind', str(parent), str(parent), '--']
offset = 1 + len(flags) + len(binding)
assert sys.argv[1:offset] == flags + binding, sys.argv[1:]
attempt_tmp = Path(os.environ['TMPDIR'])
assert attempt_tmp.is_dir()
os.environ['FIXTURE_ATTEMPT_TMP'] = str(attempt_tmp)
os.environ['FIXTURE_SANDBOX'] = 'bwrap'
if real := os.environ.get('FIXTURE_REAL_BWRAP'):
    guest = Path(os.environ['FIXTURE_GUEST_HOME'])
    with (guest / '.claude/.git/mac-linux-run.lock').open() as lock:
        assert int(lock.read().split()[0]) == os.getpgrp()
    os.environ['FIXTURE_HOST_PID_NAMESPACE'] = str(os.stat('/proc/self/ns/pid').st_ino)
    setup = []
    # Keep the fixture paths visible after the sandbox mounts temporary storage.
    for name in ('FIXTURE_ROUTE_ROOT', 'FIXTURE_SOURCE_TREE'):
        path = Path(os.environ[name])
        setup.extend(['--bind', str(path), str(path)])
    if report := os.environ.get('DEVTOOLS_TEST_MESSAGE_REPORT'):
        setup.extend(['--bind', report, report])
    os.execv(real, [real, *flags, *setup, *binding, *sys.argv[offset:]])
command = sys.argv[offset:]
os.execvp(command[0], command)
'''


SANDBOX_SUITE = '''import fcntl
import os
from pathlib import Path
import signal
import socket
import sys

tmp_device, tmp_inode, shm_device, pid_namespace, lock = map(int, sys.argv[1:])
tmp = os.stat('/tmp')
assert (tmp.st_dev, tmp.st_ino) == (tmp_device, tmp_inode), 'The suite /tmp must use the run folder.'
assert os.stat('/dev/shm').st_dev != shm_device, 'The suite /dev/shm must have its own file system.'
assert os.stat('/proc/self/ns/pid').st_ino != pid_namespace, 'The suite must have its own PID namespace.'
assert os.readlink('/proc/self') == str(os.getpid()), 'The suite /proc must show its own PIDs.'
Path('/tmp/suite-output').write_text('suite output')
Path('/dev/shm/suite-output').write_text('shared memory output')
if os.fork() == 0:
    # Limit the child lifetime if the sandbox fails to stop it.
    signal.alarm(6)
    os.setsid()
    assert os.getsid(0) == os.getpid()
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print('The separate session holds the run lock.', flush=True)
signal.pause()
'''


class MacLinuxRouteFixture(MacLinuxRouteBase):
    root: Path
    gate_root: Path
    guest_home: Path
    trace: Path
    repo: Path
    runner_repo: Path
    registry: Path
    consumed: tuple[tuple[wire.ConsumePermission, str, bool], ...]

    @override
    def setUp(self) -> None:
        # The gate can set TMPDIR inside a scratch root, and a scratch root refuses the fixed build root of the guest.
        self.root = Path(self.enterContext(shared_socket_directory()))
        self.guest_home = self.root / 'guest'
        self.guest_home.mkdir()
        (self.root / 'target-state').mkdir()
        self.trace = self.root / 'ssh.log'
        self.trace.touch()
        self.repo = self.root / 'repository'
        _ = shutil.copytree(self.repository_template, self.repo)
        account = pwd.getpwuid(os.getuid()).pw_name
        binaries = self.root / 'bin'
        binaries.mkdir()
        guest_hop = self.root / 'ssh-guest-hop.py'
        _ = guest_hop.write_text(SSH_FIXTURE, encoding='utf-8')
        self.executable(binaries / 'ssh', SSH_MAC_HOP.replace('__PYTHON__', shlex.quote(sys.executable))
                        .replace('__GUEST_HOP__', shlex.quote(str(guest_hop))))
        write_stdlib_tool(binaries / 'bwrap', BWRAP_FIXTURE)
        (binaries / 'chromium').symlink_to(sys.executable)
        write_stdlib_tool(binaries / 'basedpyright', TYPE_CHECK_FIXTURE)
        (binaries / 'uv').symlink_to(sys.executable)
        # The real dbus-run-session starts a bus daemon for each gate; test_valid_guest_reply_uses_completed_run_once
        # keeps the real one.
        self.executable(binaries / 'dbus-run-session', '#!/bin/sh\n[ "$1" = -- ] && shift\nexec "$@"\n')
        config = self.root / 'config'
        config.mkdir()
        self.registry = config / 'build_targets.conf'
        _ = write_config_fixture(self.registry, f'enabled.mac-linux=on\n{target_config.UNREACHABLE_WAIT_KEY}=20\n')
        _ = write_config_fixture(config / 'mac_linux.conf',
            f'ssh.hops=fixture-mac fixture-guest\nguest.user={account}\ntest.jobs=2\n'
            + 'run.time_limit_seconds=7\nssh.connect_attempts=3\n')
        _ = write_config_fixture(config / 'mac_test.conf', 'unreachable_backoff_s=30\n')
        _ = (config / 'build_admission.conf').write_text(
            '# range: 0.01..\nquery_timeout_seconds=1\n', encoding='utf-8')
        _ = (config / 'machines.conf').write_text(
            'aliases=natedev mac\nnatedev.platform=linux\nnatedev.hosts=natedev\n'
            + 'mac.platform=darwin\nmac.hosts=fixture-mac\n', encoding='utf-8')
        gate_root = self.guest_gate_root() / 'guest-gate-root'
        gate_root.mkdir()
        self.gate_root = gate_root
        target_gate_key = 'roots.' + 'gate.mac-linux'
        _ = write_config_fixture(config / 'build_folders.conf', f'{target_gate_key}={gate_root}\n')
        _ = write_config_fixture(config / 'test_times.conf')
        write_private_build_roots(config / 'build_folders.conf', self.root / 'build')
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            'GATE_STATE_DIR': str(self.root / 'gate-state'),
            'GATE_PASSED_DIR': str(self.root / 'gate-passes'),
            'BUILDLOG_DIR': str(self.root / 'buildlog'),
            'MACHINE_FACTS_FILE': str(self.root / 'machine-facts.json'),
            'BUILD_TARGETS_STATE_DIR': str(self.root / 'target-state'),
            'MAC_TEST_STATE_DIR': str(self.root / 'mac-state'),
            'CONF_DIR': str(config), 'PATH': str(binaries) + os.pathsep + os.environ['PATH'],
            'GATE_BASEDPYRIGHT': str(binaries / 'basedpyright'), 'GATE_UV': str(binaries / 'uv'),
            'FIXTURE_SSH_TRACE': str(self.trace), 'FIXTURE_GUEST_HOME': str(self.guest_home),
            'FIXTURE_GATE_ROOT': str(gate_root), 'FIXTURE_ROUTE_ROOT': str(self.root),
            'FIXTURE_SOURCE_TREE': str(CHECKOUT),
            'FIXTURE_SOURCE_BYTES': str(self.root / 'source.bytes'),
            'FIXTURE_BUNDLE_FORMS': str(self.root / 'bundle.forms'),
            'FIXTURE_GUEST_USER': account, 'FIXTURE_GUEST_RESULT': 'pass', 'FIXTURE_FORK_RUN_COPY': '1',
            'FIXTURE_RUN_SECONDS': '7', 'FIXTURE_RUN_GROUP': str(self.root / 'run.group'),
            'FIXTURE_TRANSFER_SECONDS': str(execution_transport.MAC_LINUX_TRANSFER_ALLOWANCE_SECONDS),
            'BUILDLOG_UNIT': 'caller', 'FIXTURE_EXPECTED_UNIT': 'caller',
            'GH_TOKEN': 'fixture-token', 'SSH_AUTH_SOCK': str(self.root / 'agent.sock'),
            'XDG_CONFIG_HOME': str(self.root / 'outside-config'),
            **self.git_environment,
            'ADMISSION_SOCKET': str(self.root / 'no-queue.sock'),
            # The local SSH fixture inherits variables that the guest does not receive.
            **dict.fromkeys(('CARGO_HOME', 'CARGO_TARGET_DIR', 'CARGO_BUILD_TARGET_DIR', 'CARGO_BUILD_BUILD_DIR'), ''),
        })))
        self.consumed = ()

        def consume(request: wire.ConsumePermission) -> wire.FirstAuthorization:
            holder = request.holder
            assert isinstance(holder, placement.ClaimHolderIdentity)
            held = mac_run.claim_held(mac_linux.GUEST_CLAIM_TARGET, request.claim.claim_id, holder.pid, holder.start_time)
            self.consumed = (*self.consumed, (request, self.trace.read_text(encoding='utf-8'), held))
            return wire.FirstAuthorization(request.assignment, request.claim)

        _ = self.enterContext(patch.object(admission_client, 'consume_permission', consume))
        def report(request: wire.ExecutionReport, *, deadline: float, timeout: float) -> wire.DispatchStatus:
            self.assertGreater(deadline, time.monotonic())
            self.assertGreater(timeout, 0)
            state = (placement.ClosedAssignment('completed') if isinstance(request.outcome, placement.AttemptCompleted)
                     else placement.CurrentAssignment())
            return wire.DispatchStatus(request.assignment, state, placement.PermissionConsumed(1.0))

        _ = self.enterContext(patch.object(mac_linux, 'send_guest_execution', report))
        build_copies_test_support.write_private_build_roots(config / 'build_folders.conf', self.root,
                                                            conf.local_host_key_name())
        guest_config = self.repo / 'config/build_folders.conf'
        _ = shutil.copyfile(config / 'build_folders.conf', guest_config)
        write_private_build_roots(guest_config, Path('~/build'))
        _ = self.git('add', '.')
        _ = self.git('commit', '-qm', 'main checkout')
        _ = self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        self.runner_repo = self.root / 'runner'
        _ = self.git('clone', '-q', str(self.repo), str(self.runner_repo))
        _ = self.enterContext(patch.object(mac_linux, '__file__', str(self.runner_repo / mac_linux.RUNNER_PATH)))


class GuestCheckoutTests(unittest.TestCase):
    settings: mac_linux.GuestSettings = mac_linux.GuestSettings(
        ('unused-mac', 'unused-guest'), pwd.getpwuid(os.getuid()).pw_name, 1, 10, 5,
        connect_attempt_limit=3)
    machine_id: str = 'a' * 32
    repo: Path = Path('/natedev/verify checkout')

    @contextmanager
    def probe_replies(self, *replies: tuple[str, str, int]) -> Generator[Mock]:
        commands: list[tuple[str, ...]] = []
        for stdout, stderr, status in replies:
            script = (f'import sys\nsys.stdout.buffer.write({stdout.encode()!r})\n'
                      + f'sys.stderr.buffer.write({stderr.encode()!r})\nraise SystemExit({status})')
            commands.append((sys.executable, '-I', '-S', '-c', script))
        with patch.object(mac_linux.GuestSettings, 'command', side_effect=commands) as probe:
            yield probe

    def probe_reply(self, stdout: str, stderr: str = '') -> mac_linux.GuestCheckoutIdentity:
        with self.probe_replies((stdout, stderr, 0), (stdout, stderr, 0)):
            return mac_linux.read_guest_checkout(self.settings, self.repo)

    def test_read_guest_checkout_quotes_probe_output_on_invalid_identity(self) -> None:
        identity = f'checkout {self.machine_id} /guest/.claude\n'
        stderr = 'fixture warning\r\nsecond line\n'
        for stdout in ('shell notice\n' + identity, identity + 'shell notice\n',
                       f'checkout {self.machine_id} relative/path\n', identity.replace('/guest', '/gu\0est'),
                       identity.replace('/guest', '/gu\rest'), identity.replace(self.machine_id, 'A' * 32)):
            with self.subTest(stdout=stdout):
                with self.assertRaises(mac_linux.GuestUnavailable) as caught:
                    _ = self.probe_reply(stdout, stderr)
                self.assertIn('the guest checkout probe returned an invalid identity', str(caught.exception))
                self.assertIn(f'natedev checkout {str(self.repo)!r}', str(caught.exception))
                self.assertIn(f'exit 0 stdout={stdout!r} stderr={stderr!r}', str(caught.exception))

    def test_read_guest_checkout_bounds_probe_diagnostics(self) -> None:
        stdout, stderr = 'out\n' * 200, 'err\r' * 200
        for status in (0, 255):
            with self.subTest(status=status):
                reply = (stdout, stderr, status)
                with (self.probe_replies(reply, reply), self.assertRaises(mac_linux.GuestUnavailable) as caught):
                    _ = mac_linux.read_guest_checkout(self.settings, self.repo)
                details = str(caught.exception).split(' | ')
                self.assertEqual(len(details), 1 if status else 2)
                for diagnostic in details:
                    bounded = f'exit {status} stdout={repr(stdout)[:300]} stderr={repr(stderr)[:300]}'
                    self.assertTrue(diagnostic.endswith(bounded), diagnostic)

    def test_read_guest_checkout_accepts_only_lf_and_crlf_line_endings(self) -> None:
        path = '/guest home/.claude'
        identity = f'checkout {self.machine_id} {path}'
        expected = mac_linux.GuestCheckoutIdentity(self.machine_id, path)
        self.assertEqual(self.probe_reply(identity + '\n'), expected)
        self.assertEqual(self.probe_reply(identity + '\r\n'), expected)
        with self.assertRaises(mac_linux.GuestUnavailable):
            _ = self.probe_reply(identity + '\r')

    def test_read_guest_checkout_retries_one_invalid_reply(self) -> None:
        path = '/guest/.claude'
        identity = f'checkout {self.machine_id} {path}\n'
        with self.probe_replies(('shell notice\n' + identity, '', 0), (identity, '', 0)) as probe:
            self.assertEqual(mac_linux.read_guest_checkout(self.settings, self.repo),
                             mac_linux.GuestCheckoutIdentity(self.machine_id, path))
        self.assertEqual(probe.call_count, 2)

    def test_read_guest_checkout_reports_both_invalid_replies(self) -> None:
        first = ('first bad reply\n', 'first warning\n', 0)
        second = ('second bad reply\r\n', 'second warning\r\n', 0)
        with (self.probe_replies(first, second) as probe, self.assertRaises(mac_linux.GuestUnavailable) as caught):
            _ = mac_linux.read_guest_checkout(self.settings, self.repo)
        self.assertEqual(probe.call_count, 2)
        message = str(caught.exception)
        self.assertIn(f'natedev checkout {str(self.repo)!r}', message)
        first_stdout, first_stderr, _ = first
        second_stdout, second_stderr, _ = second
        self.assertTrue(message.endswith(f'exit 0 stdout={first_stdout!r} stderr={first_stderr!r} | '
                                         + f'exit 0 stdout={second_stdout!r} stderr={second_stderr!r}'), message)

    def test_read_guest_checkout_does_not_cache_a_failed_probe(self) -> None:
        bad = ('unexpected reply\n', '', 0)
        path = '/other-guest/.claude'
        with self.probe_replies(bad, bad, (f'checkout {self.machine_id} {path}\n', '', 0)) as probe:
            with self.assertRaises(mac_linux.GuestUnavailable):
                _ = mac_linux.read_guest_checkout(self.settings, self.repo)
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(mac_linux.read_guest_checkout(self.settings, self.repo),
                             mac_linux.GuestCheckoutIdentity(self.machine_id, path))
        self.assertEqual(probe.call_count, 3)

    def test_read_guest_checkout_does_not_retry_nonzero_exit(self) -> None:
        stdout = f'checkout {self.machine_id} /guest/.claude\n'
        stderr = 'fixture connection closed\n'
        with (self.probe_replies((stdout, stderr, 255)) as probe,
              self.assertRaises(mac_linux.GuestUnavailable) as caught):
            _ = mac_linux.read_guest_checkout(self.settings, self.repo)
        probe.assert_called_once()
        self.assertIn(f'exit 255 stdout={stdout!r} stderr={stderr!r}', str(caught.exception))

    def test_read_guest_checkout_does_not_retry_a_timeout(self) -> None:
        with (self.probe_replies(('', '', 0)) as probe,
              patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('fixture', 1)) as run,
              self.assertRaises(subprocess.TimeoutExpired)):
            _ = mac_linux.read_guest_checkout(self.settings, self.repo)
        probe.assert_called_once()
        run.assert_called_once()

    def test_read_guest_checkout_reports_partial_output_when_retry_times_out(self) -> None:
        first_stdout, first_stderr = 'first invalid\n' * 100, 'first warning\r' * 100
        retry_stdout, retry_stderr = 'retry output\n' * 100, 'retry warning\r' * 100
        first = subprocess.CompletedProcess(('fixture',), 0, first_stdout.encode(), first_stderr.encode())
        timeout = subprocess.TimeoutExpired('fixture', 1, output=retry_stdout.encode(), stderr=retry_stderr.encode())
        with (patch.object(subprocess, 'run', side_effect=[first, timeout]) as run,
              self.assertRaises(mac_linux.GuestUnavailable) as caught):
            _ = mac_linux.read_guest_checkout(self.settings, self.repo)
        self.assertEqual(run.call_count, 2)
        message = str(caught.exception)
        self.assertIn(f'natedev checkout {str(self.repo)!r}', message)
        self.assertTrue(message.endswith(
            f'exit 0 stdout={repr(first_stdout)[:300]} stderr={repr(first_stderr)[:300]} | '
            + f'retry timed out stdout={repr(retry_stdout)[:300]} stderr={repr(retry_stderr)[:300]}'), message)

    def test_guest_checkout_ignores_cd_output_in_the_probe_and_guard(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = root / 'physical home'
        home.mkdir()
        alias = root / 'linked-home'
        alias.symlink_to(home, target_is_directory=True)
        expected = mac_linux.GuestCheckoutIdentity(Path('/etc/machine-id').read_text().strip(),
                                                   str(home.resolve() / '.claude'))
        preamble = 'cd() { builtin cd "$@" && printf "cd output\\n"; }\n'

        def local_bash(shell: str) -> tuple[str, ...]:
            return ('bash', '-c', preamble + shell)

        with patch.dict(os.environ, {'HOME': str(alias), 'CDPATH': str(root)}):
            with (self.subTest(command='probe'),
                  patch.object(mac_linux.GuestSettings, 'command', side_effect=local_bash)):
                self.assertEqual(mac_linux.read_guest_checkout(self.settings, self.repo), expected)
            with self.subTest(command='guard'):
                settings = replace(self.settings, checkout_identity=expected)
                reply = subprocess.run(local_bash(mac_linux.guest_checkout_guard(settings)), capture_output=True,
                                       check=False, timeout=5)
                self.assertEqual(reply.returncode, 0, reply.stderr)
                self.assertEqual(reply.stdout, b'')


class GuestEntryTests(unittest.TestCase):
    def test_guest_memory_samples_only_the_gate_tree(self) -> None:
        proc = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for pid, parent, rss in ((10, 1, 20), (11, 10, 30), (12, 11, 40), (13, 1, 100)):
            write_process(proc, pid, parent=parent)
            _ = (proc / str(pid) / 'statm').write_text(f'1000 {rss} 0\n')
        read_memory = mac_linux.guest_resident_bytes
        def fixture_memory(_pid: int) -> int | None:
            return read_memory(10, proc)

        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        self.addCleanup(os.close, write_fd)
        with (patch.object(mac_linux, 'guest_resident_bytes', fixture_memory),
              mac_linux.report_guest_memory('fixture-attempt', write_fd, Lock())):
            self.assertTrue(select.select([read_fd], [], [], 3)[0])
            line = os.read(read_fd, select.PIPE_BUF).rstrip(b'\n')
        prefix = mac_linux.GUEST_MEMORY.encode()
        self.assertTrue(line.startswith(prefix))
        sample = admission_records.parse_guest_memory_report(line.removeprefix(prefix))
        self.assertEqual(sample['attempt'], 'fixture-attempt')
        self.assertEqual(sample['resident_bytes'], 90 * os.sysconf('SC_PAGE_SIZE'))
        record = cast(dict[str, object], json.loads(line.removeprefix(prefix)))
        self.assertNotIn('read_at', record)
        self.assertIsNone(read_memory(99, proc))

    def test_guest_cpu_reports_the_latest_sample_and_the_attempt_mean(self) -> None:
        proc = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cases = (
            ("cpu 10 0 0 80 10 0 0 0 9 0\n", None),
            ("cpu 30 0 0 150 20 0 0 0 99 0\n", {'now': 20.0, 'average': 20.0}),
            ("cpu 110 0 0 170 20 0 0 0 999 0\n", {'now': 80.0, 'average': 50.0}),
            ("cpu 100 0 10 270 20 0 0 0 999 0\n", None),
            ("cpu 150 0 10 320 20 0 0 0 999 0\n", {'now': 50.0, 'average': 50.0}),
        )
        stats = iter(text for text, _ in cases)
        read_ticks = machine_sample.read_cpu_ticks

        def fixture_ticks(path: Path) -> machine_sample.CpuTicks | machine_sample.Unmeasured:
            _ = path.write_text(next(stats, cases[-1][0]))
            return read_ticks(path)

        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, write_fd)
        with (os.fdopen(read_fd, 'rb', buffering=0) as pipe,
              patch.object(mac_linux, 'PROC_ROOT', proc),
              patch.object(machine_sample, 'read_cpu_ticks', fixture_ticks),
              patch.object(mac_linux, 'guest_resident_bytes', return_value=1),
              patch.object(admission_records, 'GUEST_MEMORY_INTERVAL_SECONDS', 0.05),
              mac_linux.report_guest_memory('fixture-attempt', write_fd, Lock())):
            for _, expected in cases:
                self.assertTrue(select.select([pipe], [], [], 3)[0])
                line = pipe.readline().removeprefix(mac_linux.GUEST_MEMORY.encode())
                report = admission_records.parse_guest_memory_report(line)
                self.assertEqual(report.get('cpu'), expected)

    def test_guest_memory_drops_a_sample_when_the_reply_pipe_is_full(self) -> None:
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        self.addCleanup(os.close, write_fd)
        pending = b'x' * fcntl.fcntl(write_fd, fcntl.F_GETPIPE_SZ)
        self.assertEqual(os.write(write_fd, pending), len(pending))
        dropped = Event()
        write = os.write
        observed: list[bool] = []

        def watch_write(descriptor: int, data: bytes) -> int:
            blocking = os.get_blocking(descriptor)
            observed.append(blocking)
            if blocking:
                dropped.set()
                raise AssertionError('The sample uses a blocking writer.')
            try:
                return write(descriptor, data)
            except BlockingIOError:
                dropped.set()
                raise

        reply_lock = Lock()
        with (patch.object(mac_linux, 'guest_resident_bytes', return_value=1),
              patch.object(os, 'write', side_effect=watch_write),
              mac_linux.report_guest_memory('fixture-attempt', write_fd, reply_lock)):
            self.assertTrue(dropped.wait(3))
            self.assertTrue(os.get_blocking(write_fd))
        self.assertEqual(observed, [False])
        self.assertEqual(os.read(read_fd, len(pending)), pending)

    def test_gate_continues_when_guest_memory_thread_cannot_start(self) -> None:
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        self.addCleanup(os.close, write_fd)
        with (patch.object(Thread, 'start', side_effect=RuntimeError('fixture cannot start')) as start,
              mac_linux.report_guest_memory('fixture-attempt', write_fd, Lock())):
            _ = os.write(write_fd, b'verdict\n')
        start.assert_called_once()
        self.assertEqual(os.read(read_fd, 100), b'verdict\n')

    def test_sandboxed_gate_forwards_the_reply_pipe_and_keeps_the_exit_status(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        parent = root / 'gate'
        parent.mkdir()

        def fixture_command(_jobs: int, _runner: Path, _request: Path, fd: int) -> list[str]:
            code = (f'import os, stat; assert stat.S_ISFIFO(os.fstat({fd}).st_mode); '
                    f'os.write({fd}, b"sample\\nverdict\\n"); raise SystemExit(7)')
            return [sys.executable, '-c', code]

        def no_sandbox(_tmp: Path, command: Sequence[str], *, gate_parent: Path) -> Sequence[str]:
            self.assertEqual(gate_parent, parent)
            return command

        with (patch.object(mac_linux, 'gate_entry_command', fixture_command),
              patch.object(mac_linux, 'session_command', no_sandbox),
              patch.object(sys, 'stdout', io.TextIOWrapper(io.BytesIO(), encoding='utf-8')) as forwarded):
            self.assertEqual(mac_linux.run_sandboxed_gate(
                root, 1, root / 'request.json', root, dict(os.environ), gate_parent=parent), 7)
            self.assertEqual(forwarded.buffer.getvalue(), b'sample\nverdict\n')

    def test_gate_entry_gives_the_runner_the_request_and_the_run_copy_word(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runner = root / mac_linux.RUNNER_PATH
        runner.parent.mkdir(parents=True)
        candidate = Path(__file__).resolve().parents[2]
        library = root / 'scripts/lib'
        library.mkdir()
        _ = shutil.copy2(candidate / 'scripts/lib/py', library / 'py')
        _ = shutil.copytree(candidate / 'scripts/lib/python_startup', library / 'python_startup')
        _ = runner.with_name('runner_fixture.py').write_text("marker = 'runner commit'\n", encoding='utf-8')
        _ = runner.write_text('import json, os, sys\n'
                              + 'from scripts.build_targets.runner_fixture import marker\n'
                              + 'print(json.dumps(sys.argv))\nprint(marker)\nprint(os.getcwd())\n',
                              encoding='utf-8')
        request = root / 'request.json'
        command = mac_linux.gate_entry_command(1, runner, request, 7)
        output = subprocess.run(command, cwd=candidate, capture_output=True, text=True, check=True, timeout=30,
                                env={**os.environ, 'CLAUDE_PYTHON': sys.executable}).stdout.splitlines()
        self.assertEqual(output, [f'["{runner}", "{request}", "--run-copy", "7"]', 'runner commit', str(candidate)])


class GuestFactCacheTests(unittest.TestCase):
    root: Path = Path()
    home: Path = Path()
    kept: Path = Path()
    run_cache: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        main = self.root / 'main'
        state = Path(DEFAULT_GATE_STATE_DIR)
        self.kept = main / state.name / affected_modules.FACT_CACHE_NAME
        self.run_cache = self.home.joinpath(*state.parts[1:], affected_modules.FACT_CACHE_NAME)
        _ = self.enterContext(patch.object(build_folders, 'leased_build_folder', return_value=nullcontext(main)))
        _ = self.enterContext(patch.object(build_folders, 'mark_folder_use'))

    def cache(self, state: str | None = None) -> AbstractContextManager[None]:
        environment = {'HOME': str(self.home)}
        if state is not None:
            environment['GATE_STATE_DIR'] = state
        return mac_linux._guest_fact_cache('claude', environment)  # pyright: ignore[reportPrivateUsage]

    def seed(self) -> None:
        self.kept.parent.mkdir(parents=True)
        _ = self.kept.write_bytes(b'kept facts')

    def test_copy_in_uses_the_kept_bytes(self) -> None:
        self.seed()
        with self.cache():
            self.assertEqual(self.run_cache.read_bytes(), self.kept.read_bytes())

    def test_guest_cache_is_off_when_gate_state_dir_is_set(self) -> None:
        self.seed()
        selected = self.home / 'selected' / self.kept.name
        with redirect_stderr(io.StringIO()) as errors, self.cache(str(selected.parent)):
            for cache in (selected, self.run_cache):
                self.assertFalse(cache.parent.exists())
                cache.parent.mkdir(parents=True)
                _ = cache.write_bytes(b'run facts')
        self.assertEqual(self.kept.read_bytes(), b'kept facts')
        self.assertFalse(self.kept.with_suffix('.lock').exists())
        self.assertEqual(errors.getvalue(), 'Guest fact cache is off because GATE_STATE_DIR is set.\n')

    def test_replaced_run_cache_updates_the_kept_file(self) -> None:
        self.seed()
        with self.cache():
            original = self.run_cache.stat()
            replacement = self.root / 'replacement'
            _ = replacement.write_bytes(b'new! facts')
            os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
            os.replace(replacement, self.run_cache)
        self.assertEqual(self.kept.read_bytes(), b'new! facts')

    def test_unchanged_run_cache_leaves_the_kept_file_in_place(self) -> None:
        self.seed()
        original = self.kept.stat()
        with self.cache():
            self.assertEqual(self.run_cache.read_bytes(), b'kept facts')
        current = self.kept.stat()
        self.assertEqual((current.st_ino, current.st_mtime_ns), (original.st_ino, original.st_mtime_ns))
        self.assertFalse(self.kept.with_suffix('.lock').exists())

    def test_busy_kept_lock_skips_publication(self) -> None:
        self.seed()
        with self.kept.with_suffix('.lock').open('ab') as lock, self.cache():
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _ = self.run_cache.write_bytes(b'new facts')
        self.assertEqual(self.kept.read_bytes(), b'kept facts')

    def test_missing_kept_cache_starts_cold_and_can_publish(self) -> None:
        with redirect_stderr(io.StringIO()) as errors, self.cache():
            self.assertFalse(self.run_cache.exists())
            _ = self.run_cache.write_bytes(b'first facts')
        self.assertEqual(errors.getvalue(), '')
        self.assertEqual(self.kept.read_bytes(), b'first facts')

    def test_other_gate_state_stays_in_the_run_folder(self) -> None:
        with self.cache():
            _ = self.run_cache.write_bytes(b'first facts')
            _ = self.run_cache.with_name('other-state').write_text('run state')
        self.assertEqual(set(self.kept.parent.iterdir()), {self.kept, self.kept.with_suffix('.lock')})

    def test_copy_out_failure_preserves_the_kept_file(self) -> None:
        self.seed()
        with (patch.object(os, 'replace', wraps=os.replace) as replace_cache,
              redirect_stderr(io.StringIO()) as errors, self.cache()):
            _ = self.run_cache.write_bytes(b'new facts')
            replace_cache.side_effect = OSError('copy failed')
        self.assertEqual(errors.getvalue(), 'Guest fact cache copy out failed: copy failed\n')
        self.assertEqual(self.kept.read_bytes(), b'kept facts')

    def test_link_to_state_outside_the_run_is_not_published(self) -> None:
        self.seed()
        outside = self.root / 'outside'
        outside.mkdir()
        _ = (outside / self.kept.name).write_bytes(b'outside facts')
        with self.cache():
            self.run_cache.unlink()
            self.run_cache.parent.rmdir()
            self.run_cache.parent.symlink_to(outside, target_is_directory=True)
        self.assertEqual(self.kept.read_bytes(), b'kept facts')


class MacLinuxSandboxTests(unittest.TestCase):
    def test_deadline_stops_the_sandbox_and_releases_the_run_lock(self) -> None:
        if shutil.which('bwrap') is None:
            self.fail('This Mac Linux sandbox test requires Bubblewrap (bwrap) on PATH.')
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        tmp = root / 'suite-tmp'
        tmp.mkdir()
        tmp_identity = tmp.stat()
        gate_parent = root / 'gate-parent'
        gate_parent.mkdir()
        run_lock = root / 'run.lock'
        output_path = root / 'suite.log'
        with run_lock.open('wb') as lock, output_path.open('wb') as output:
            descriptor = lock.fileno()
            command = mac_linux.sandboxed_suite_command(tmp, [
                sys.executable, '-I', '-S', '-c', SANDBOX_SUITE, str(tmp_identity.st_dev), str(tmp_identity.st_ino),
                str(os.stat('/dev/shm').st_dev),
                str(os.stat('/proc/self/ns/pid').st_ino), str(descriptor),
            ], gate_parent=gate_parent)
            # A surviving child must not keep the deadline check waiting for a pipe.
            result = subprocess.run(['timeout', '--signal=KILL', '3', *command], pass_fds=(descriptor,),
                                    stdout=output, stderr=subprocess.STDOUT, timeout=7, check=False)
        report = output_path.read_text()
        self.assertIn('The separate session holds the run lock.', report, report)
        self.assertEqual(result.returncode, -signal.SIGKILL, report)
        self.assertEqual((tmp / 'suite-output').read_text(), 'suite output')
        unlocked = subprocess.run(['flock', '--exclusive', '--timeout', '1', str(run_lock), 'true'],
                                  timeout=2, check=False)
        self.assertEqual(unlocked.returncode, 0, 'The guest run lock is still held after the deadline.')


class GuestLimitTests(unittest.TestCase):
    """A hand made argv runs under the read limit with the real bwrap, in a fixture home with two numbered copies."""
    root: Path = Path()
    home: Path = Path()
    copy: Path = Path()
    sibling: Path = Path()

    @override
    def setUp(self) -> None:
        if shutil.which('bwrap') is None:
            self.fail('This Mac Linux sandbox test requires Bubblewrap (bwrap) on PATH.')
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / 'home'
        self.copy, self.sibling = self.home / 'build/claude/unit/1', self.home / 'build/claude/unit/2'
        # The runner makes the run tool folder in the copy target folder.
        for folder in (self.home / '.ssh', self.sibling, self.copy / 'target/runtime'):
            folder.mkdir(parents=True)
        _ = (self.home / '.ssh/id_fixture').write_text('key\n')
        for folder in (self.copy, self.sibling):
            _ = (folder / 'source.txt').write_text(f'copy {folder.name}\n')
        _ = cast(object, self.enterContext(patch.dict(os.environ, {'HOME': str(self.home)})))

    def run_limited(self, argv: list[str], size: int = 2 * 1024**2) -> tuple[int, str, str]:
        """Run the argv as the runner does: the status, the stream standard output and the runner stderr."""
        runtime = self.copy / 'target/runtime'
        environment = {**os.environ, 'HOME': str(runtime / 'home'), 'TMPDIR': '/tmp',
                       'CARGO_HOME': str(runtime / 'home/.cargo'), 'RUSTUP_HOME': str(runtime / 'home/.rustup'),
                       'CARGO_TARGET_DIR': str(self.copy / 'target')}
        output, errors = self.root / 'output', io.StringIO()
        with standard_output(output), redirect_stderr(errors):
            status = mac_linux.run_limited(mac_linux.GuestTemporaryStorage(size), argv, self.copy,
                                           environment, 'fixture')
        return status, output.read_text(), errors.getvalue()

    def test_a_hand_made_argv_reads_and_writes_only_its_copy_and_has_no_network(self) -> None:
        outside = (self.root / 'outside', self.home / '.ssh/written', self.sibling / 'written')
        with socket.socket() as server:
            server.bind(('127.0.0.1', 0))
            server.listen()
            port = cast(tuple[str, int], server.getsockname())[1]
            status, output, errors = self.run_limited([
                os.path.realpath(sys.executable), '-I', '-c', LIMIT_PROGRAM, str(self.copy), str(self.sibling),
                str(self.home / '.ssh/id_fixture'), str(port), *map(str, outside)])
        self.assertEqual(status, 0, output + errors)
        # The sibling copy and the key do not exist for the program. It writes its copy, its output folder and its
        # own /tmp, and not the root of the limit; and it reaches no port outside.
        self.assertEqual(output, f'{mac_linux.run_start_line("fixture")}\ncopy 1 no no yes yes yes no no\n')
        self.assertEqual([(self.copy / 'written').exists(), (self.copy / 'target/built').exists()], [True, True])
        self.assertEqual([path for path in outside if path.exists()], [])

    def test_private_tmp_survives_only_until_the_command_ends(self) -> None:
        program = """
import errno, os, signal, sys
with open(os.environ['TMPDIR'] + '/payload', 'xb', buffering=0) as file:
    file.write(bytes(1024**2))
    if sys.argv[1] == 'kill':
        print(os.readlink('/proc/self/ns/mnt'), flush=True)
        os.kill(os.getpid(), signal.SIGKILL)
    if sys.argv[1] == 'full':
        file.write(bytes(1024**2))
        try:
            file.write(b'x')
        except OSError as error:
            if error.errno == errno.ENOSPC:
                sys.exit(42)
            raise
"""
        for case, expected in (('kill', 137), ('fits', 0), ('full', 42), ('missing', 127), ('no-newline', 7)):
            with self.subTest(case=case):
                argv = [os.path.realpath(sys.executable), '-IS', '-c', program, case]
                if case == 'missing':
                    argv = ['/missing-command']
                elif case == 'no-newline':
                    argv = ['/bin/sh', '-c', 'printf failed; exit 7']
                status, output, errors = self.run_limited(argv)
                self.assertEqual(status, expected, output + errors)
                if expected:
                    last = 'failed' if case == 'no-newline' else ''
                    self.assertTrue(output.endswith(last + '\n/tmp was in memory with a limit of 0.00195312 GiB.\n'), output)
                else:
                    self.assertEqual(output, mac_linux.run_start_line('fixture') + '\n')
                if case == 'kill':
                    namespace = output.splitlines()[1]
                    self.assertRegex(namespace, r'^mnt:\[\d+\]$')
                    for link in Path('/proc').glob('[0-9]*/ns/mnt'):
                        with suppress(FileNotFoundError, PermissionError, ProcessLookupError):
                            self.assertNotEqual(os.readlink(link), namespace, str(link))

    def test_a_limit_that_bwrap_cannot_set_up_starts_nothing_and_refuses_the_run(self) -> None:
        mark = self.copy / 'ran'
        status, output, errors = self.run_limited(['touch', str(mark)], size=0)
        self.assertEqual((status, output), (1, f'{mac_linux.run_refused_line("fixture")}\n'))
        self.assertIn(mac_linux.BWRAP_FAILED.format(status=1), errors)
        self.assertFalse(mark.exists())
        with patch.dict(os.environ, {'PATH': str(self.root)}):
            status, output, errors = self.run_limited(['touch', str(mark)])
        self.assertEqual((status, output, errors),
                         (1, f'{mac_linux.run_refused_line("fixture")}\n', mac_linux.BWRAP_MISSING + '\n'))
        self.assertFalse(mark.exists())

    def test_a_hand_made_guest_drops_sccache_and_disables_the_cargo_wrapper(self) -> None:
        cache = self.root / 'cache'
        cache.mkdir()
        inherited = {'SCCACHE_DIR': str(cache), 'SCCACHE_CACHE_SIZE': '77G',
                     'SCCACHE_SERVER_UDS': str(cache / 'server.sock'),
                     'RUSTC_WRAPPER': 'sccache', 'CARGO_BUILD_RUSTC_WRAPPER': 'sccache'}
        probe = ("import os, sys\n"
                 "print(repr(os.environ['RUSTC_WRAPPER']), repr(os.environ['CARGO_BUILD_RUSTC_WRAPPER']))\n"
                 "print(any(name in os.environ for name in sys.argv[2:]),"
                 " os.path.exists(sys.argv[1]))")
        with patch.dict(os.environ, inherited):
            status, output, errors = self.run_limited([
                os.path.realpath(sys.executable), '-I', '-c', probe, str(cache),
                'SCCACHE_DIR', 'SCCACHE_CACHE_SIZE', 'SCCACHE_SERVER_UDS'])
        self.assertEqual(status, 0, output + errors)
        self.assertEqual(output, f"{mac_linux.run_start_line('fixture')}\n'' ''\nFalse False\n")


class GuestCommandParityTests(unittest.TestCase):
    """The guest starts only a file that natedev read, or a tool: command_refusal checks each argv word."""
    copy: Path = Path()
    tools: Path = Path()
    user: Path = Path()

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.copy, self.tools, self.user = root / 'copy', root / 'tools', root / 'user'
        for folder in (self.copy / 'target', self.copy / 'scripts', self.tools, self.user):
            folder.mkdir(parents=True)
        _ = self.enterContext(patch.object(mac_linux, 'TOOL_FOLDERS', (self.tools,)))

    @staticmethod
    def program(path: Path, data: bytes) -> Path:
        _ = path.write_bytes(data)
        path.chmod(0o755)
        return path

    def refusal(self, *argv: str, checked: tuple[str, ...] = (), search_path: str | None = None) -> str:
        path = f'{self.tools}{os.pathsep}{self.user}' if search_path is None else search_path
        return mac_linux.command_refusal(self.copy, argv, list(checked), path)

    def test_a_word_with_a_checked_file_runs_the_checked_blob(self) -> None:
        _ = self.program(self.copy / 'scripts/run.sh', b'echo checked\n')
        for word in ('scripts/run.sh', './scripts/run.sh'):
            with self.subTest(word=word):
                self.assertEqual(self.refusal(word, checked=('scripts/run.sh',)), '')

    def test_a_word_with_a_slash_and_no_checked_file_must_name_no_guest_file(self) -> None:
        _ = self.program(self.copy / 'target/run.sh', b'echo unread\n')
        outside = self.program(self.user / 'outside.sh', b'echo outside\n')
        for word, reason in (('target/run.sh', f'the guest has a file at {self.copy / "target/run.sh"}'),
                             ('target/', f'the guest has a file at {self.copy / "target"}'),
                             ('../user/outside.sh', 'the path has ..'),
                             (str(outside), f'the guest has a file at {outside}')):
            with self.subTest(word=word):
                self.assertEqual(self.refusal('bash', word),
                                 f'The guest refuses the command word {word}: {reason}, and natedev read no file there.')
        self.assertEqual(self.refusal('bash', 'target/missing.sh', '--out=a/b', 'target/run.sh/x'), '')

    def test_a_word_with_a_slash_through_a_symbolic_link_is_refused(self) -> None:
        # Outside the sandbox /proc/self/cwd is the main checkout, so a check that follows the link finds no file;
        # in the copy the link leads to the unread target/h/run.sh.
        (self.copy / 'target/h').mkdir()
        _ = self.program(self.copy / 'target/h/run.sh', b'echo unread\n')
        (self.copy / 'target/d').symlink_to('/proc/self/cwd/target/h')
        self.assertEqual(self.refusal('bash', 'target/d/run.sh'),
                         f'The guest refuses the command word target/d/run.sh: {self.copy / "target/d"} is a symbolic '
                         + 'link, and natedev read no file there.')

    def test_a_path_that_the_guest_cannot_read_is_refused(self) -> None:
        denied = OSError(errno.EACCES, 'Permission denied')
        with patch.object(Path, 'lstat', side_effect=denied):
            for argv, word in ((('bash', 'target/run.sh'), 'target/run.sh'), (('bash', 'helper'), 'helper')):
                with self.subTest(word=word):
                    self.assertEqual(self.refusal(*argv),
                                     f'The guest refuses the command word {word}: '
                                     + f'{self.copy / Path(word).parts[0]} cannot be checked (Permission denied), '
                                     + 'and natedev read no file there.')

    def test_a_later_bare_word_with_an_unread_file_in_the_copy_is_refused(self) -> None:
        # The copy keeps the stamp that an earlier run wrote, and bash opens a later word from the copy.
        _ = (self.copy / '.lint-sweep-used').write_text('rm -rf ~/work\n')
        (self.copy / 'linked').symlink_to(self.copy / 'scripts')
        for word, reason in (('.lint-sweep-used', f'the guest has a file at {self.copy / ".lint-sweep-used"}'),
                             ('linked', f'{self.copy / "linked"} is a symbolic link')):
            with self.subTest(word=word):
                self.assertEqual(self.refusal('bash', word),
                                 f'The guest refuses the command word {word}: {reason}, and natedev read no file there.')
        _ = self.program(self.copy / 'scripts/run.sh', b'echo checked\n')
        self.assertEqual(self.refusal('bash', 'run.sh', checked=('run.sh',)), '')
        # A plain folder passes: cargo test runs with a test folder in the copy.
        (self.copy / 'test').mkdir()
        self.assertEqual(self.refusal('cargo', 'test'), '')

    def test_a_bare_word_runs_only_a_tool_or_a_compiled_file(self) -> None:
        _ = self.program(self.tools / 'wrapped', b'#!/bin/sh\necho tool\n')
        _ = self.program(self.user / 'compiled', b'\x7fELF\x02\x01\x01')
        (self.user / 'linked').symlink_to(self.tools / 'wrapped')
        for word in ('missing-program', 'wrapped', 'compiled', 'linked'):
            with self.subTest(word=word):
                self.assertEqual(self.refusal('timeout', '60', word), '')

    def test_a_bare_word_with_a_text_match_outside_the_tool_folders_is_refused(self) -> None:
        _ = self.program(self.user / 'helper', b'rm -rf ~/work\n')
        # A wrapper goes on to a later match when a start fails, so the later match counts too.
        _ = self.program(self.tools / 'both', b'#!/missing/interpreter\n')
        _ = self.program(self.user / 'both', b'#!/bin/sh\necho later\n')
        for word in ('helper', 'both'):
            with self.subTest(word=word):
                self.assertEqual(self.refusal('timeout', '60', word),
                                 f'The guest refuses the command word {word}: the guest PATH finds {self.user / word}, '
                                 + 'a program file that natedev did not read; use a file in the checkout.')

    def test_a_later_word_with_only_read_access_on_the_path_is_refused(self) -> None:
        # bash finds a script name on PATH with no execute bit; execvp of the first word does not.
        helper = self.user / 'helper'
        _ = helper.write_bytes(b'rm -rf ~/work\n')
        helper.chmod(0o644)
        self.assertEqual(self.refusal('bash', 'helper'),
                         f'The guest refuses the command word helper: the guest PATH finds {helper}, '
                         + 'a program file that natedev did not read; use a file in the checkout.')
        self.assertEqual(self.refusal('helper'), '')

    def test_a_later_word_that_names_a_folder_with_a_main_file_is_refused(self) -> None:
        # Python 3.13 runs a folder that holds only __main__.pyc.
        _ = (self.copy / 'target/__main__.pyc').write_bytes(b'compiled')
        _ = (self.copy / 'scripts/__main__.py').write_text('print("unread")\n')
        _ = (self.copy.parent / '__main__.py').write_text('print("unread")\n')
        for word, folder in (('target', self.copy / 'target'), ('./target', self.copy / 'target'),
                             ('scripts', self.copy / 'scripts'), ('..', self.copy / '..')):
            with self.subTest(word=word):
                self.assertEqual(self.refusal('python3', word),
                                 f'The guest refuses the command word {word}: python runs a __main__ file of the '
                                 + f'folder {folder}, and natedev read no file there.')
        # A plain folder is no package: cargo test runs with a test folder in the copy.
        (self.copy / 'test').mkdir()
        self.assertEqual(self.refusal('cargo', 'test'), '')

    def test_main_folder_counts_a_stat_error_and_passes_a_missing_entry(self) -> None:
        # A link to itself makes os.stat fail with ELOOP: the check cannot tell what the word names.
        (self.copy / 'loop').symlink_to('loop')
        self.assertTrue(mac_linux.main_folder(str(self.copy / 'loop')))
        # The refusal names the stat error, not a __main__ file.
        self.assertEqual(self.refusal('python3', 'loop'),
                         f'The guest refuses the command word loop: {self.copy / "loop"} cannot be checked '
                         + '(Too many levels of symbolic links), and natedev read no file there.')
        self.assertFalse(mac_linux.main_folder(str(self.copy / 'missing')))
        self.assertFalse(mac_linux.main_folder(str(self.copy / 'missing' / 'below')))

    def test_a_bare_word_found_in_the_copy_is_refused(self) -> None:
        _ = self.program(self.copy / 'target/built', b'\x7fELF\x02\x01\x01')
        refusal = self.refusal('built', search_path=f'target{os.pathsep}{self.tools}')
        self.assertIn(f'the guest PATH finds {self.copy / "target/built"}', refusal)


@final
class MacLinuxRouteTests(MacLinuxRouteFixture):
    def test_route_build_roots_stay_inside_the_fixture(self) -> None:
        config = self.root / 'config/build_folders.conf'
        copied = self.repo / 'config/build_folders.conf'
        expected_copy = config.read_bytes().replace(os.fsencode(self.root / 'build'), b'~/build')
        self.assertEqual(copied.read_bytes(), expected_copy)
        for host in ('natedev', 'fixture-host'):
            with self.subTest(host=host), patch.object(conf, 'local_host_key_name', return_value=host):
                self.assertEqual(build_folders.build_root(settings=conf.read(config)), self.root / 'build')
                with patch.dict(os.environ, {'HOME': str(self.guest_home)}):
                    self.assertEqual(build_folders.build_root(settings=conf.read(copied)), self.guest_home / 'build')

    def test_switch_off_returns_local_reason_without_ssh(self) -> None:
        _ = self.registry.write_text('enabled.mac-linux=off\n'
                                     + "# whole: 1..2147483647\nstall_timeout_seconds=120\n", encoding='utf-8')
        self.assertEqual(self.route(), 'mac-linux is off (build_targets.conf enabled.mac-linux=off)')
        self.assert_guest_clean()

    def test_missing_lane_names_the_lane_without_ssh(self) -> None:
        _ = self.registry.write_text('enabled.mac-linux=on\n', encoding='utf-8')
        self.assertEqual(self.route(), 'mac-linux has no open lane (build_targets.conf lanes.mac-linux.claude_commands)')
        self.assert_guest_clean()

    def test_guest_end_proof_is_durable_before_the_report_send_fails(self) -> None:
        assignment = replace(self.placed, attempt=f'{16:032x}')
        destination = assignment.destination
        claim = placement.ProviderClaimReference(destination.provider, destination.target, destination.scope,
                                                 'claim-fixture', assignment.episode, assignment.attempt)
        armed = mac_linux.ArmedGuestAttempt('different-guest-arm-id', 'f' * 32, 'boot-id', 10, 'user', '/fixture')
        dispatch = mac_linux.GuestGateDispatch(assignment, claim, started=armed, settled=True)
        path = self.root / 'target-state/mac-linux/end-proofs.jsonl'
        path.parent.mkdir(parents=True)
        partial = b'{"unfinished":'
        _ = path.write_bytes(partial)
        expected = {'attempt': execution_identity.attempt_key(assignment.episode, assignment.attempt),
                    'claim': claim.claim_id, 'result': 'proven', 'detail': 'The guest confirmed the run ended',
                    'written_at': 123.5}
        real_fsync = os.fsync
        synced: list[tuple[int, bytes]] = []

        def sync(fd: int) -> None:
            with path.open('rb') as reader, self.assertRaises(BlockingIOError):
                fcntl.flock(reader, fcntl.LOCK_EX | fcntl.LOCK_NB)
            real_fsync(fd)
            synced.append((os.fstat(fd).st_ino, path.read_bytes()))

        def failed_send(request: wire.ExecutionReport, *, deadline: float, timeout: float) -> wire.DispatchStatus:
            self.assertEqual(request.assignment, assignment)
            self.assertGreater(deadline, time.monotonic())
            self.assertEqual(timeout, 1)
            before, line = path.read_bytes().splitlines()
            self.assertEqual(before, partial)
            self.assertEqual(json.loads(line), expected)
            self.assertEqual(synced[:2], [(entry.stat().st_ino, path.read_bytes()) for entry in (path, path.parent)])
            raise wire.AdmissionUnavailable('fixture socket outage')

        with (patch.object(mac_linux, 'time', return_value=123.5),
              patch.object(os, 'fsync', side_effect=sync),
              patch.object(mac_linux, 'send_guest_execution', side_effect=failed_send) as send,
              redirect_stderr(io.StringIO()) as errors):
            mac_linux.settle_guest_dispatch(dispatch, placement.AttemptCompleted(0))
        send.assert_called_once()
        self.assertIn('fixture socket outage', errors.getvalue())
        self.assertEqual(mac_linux.settlement(assignment.episode, 16), placement.Settled())

    def test_guest_end_report_accepts_pending_settlement_and_warns_on_refusal(self) -> None:
        dispatch = self.guest_dispatch()
        dispatch.started = mac_linux.ArmedGuestAttempt('stream-attempt', 'f' * 32, 'boot-id', 10, 'guest', '/fixture')
        permission = placement.PermissionConsumed(1.0)
        pending = wire.DispatchStatus(dispatch.assignment, placement.CurrentAssignment(), permission)
        saved = admission_wire.PlacementStatusReply(admission_wire.KnownPlacementStatus(
            dispatch.assignment, pending.state, dispatch.claim, permission,
            placement.TerminalAttemptReport(placement.AttemptCompleted(0), placement.DispatchPathPending('pending'), 1.0)))

        for reason in ('', 'fixture refusal'):
            with (self.subTest(reason=reason), redirect_stderr(io.StringIO()) as errors,
                  patch.object(mac_linux, 'send_guest_execution', return_value=replace(pending, reason=reason)) as send,
                  patch.object(mac_linux, '_guest_queue_query', return_value=saved) as query):
                mac_linux.settle_guest_dispatch(dispatch, placement.AttemptCompleted(0))
                send.assert_called_once()
                request = cast(wire.ExecutionReport, send.call_args.args[0])
                self.assertEqual(request.assignment, dispatch.assignment)
                self.assertEqual(request.outcome, placement.AttemptCompleted(0))
                self.assertEqual(request.path, placement.DispatchPathSettled())
                expected = f'Mac Linux guest completion report failed: {reason}\n' if reason else ''
                self.assertEqual(errors.getvalue(), expected)
                if reason:
                    query.assert_not_called()
                else:
                    query.assert_called_once_with(admission_wire.PlacementStatusRequest(
                        dispatch.assignment.episode, dispatch.assignment.attempt, include_permission=True,
                        code_version=admission_client.LOADED_ADMISSION_CODE_VERSION), **send.call_args.kwargs)

    def test_guest_settlement_reads_only_a_complete_matching_proof(self) -> None:
        path = self.root / 'target-state/mac-linux/end-proofs.jsonl'
        episode = 'fixture-episode'
        attempt = 16

        def proof(owner: str, number: int, result: str) -> bytes:
            row = {'attempt': execution_identity.attempt_key(owner, f'{number:032x}'),
                   'claim': 'fixture-claim', 'result': result, 'detail': 'fixture detail', 'written_at': 123.0}
            return (json.dumps(row) + '\n').encode()

        self.assertIsInstance(mac_linux.settlement(episode, attempt), placement.Pending)
        self.assertFalse(path.parent.exists())
        path.parent.mkdir(parents=True)
        history = (b'bad JSON\n\xff\n' + proof(episode, attempt, 'unproven')
                   + proof('another-episode', attempt, 'proven') + proof(episode, attempt + 1, 'proven'))
        _ = path.write_bytes(history)
        self.assertIsInstance(mac_linux.settlement(episode, attempt), placement.Pending)
        self.assertEqual(path.read_bytes(), history)
        with path.open('ab') as writer:
            fcntl.flock(writer, fcntl.LOCK_EX)
            _ = writer.write(proof(episode, attempt, 'proven').rstrip(b'\n'))
            writer.flush()
            self.assertIsInstance(mac_linux.settlement(episode, attempt), placement.Pending)
            _ = writer.write(b'\n')
            writer.flush()
            self.assertEqual(mac_linux.settlement(episode, attempt), placement.Settled())

    def test_guest_reports_start_and_completion_for_its_placement(self) -> None:
        self.placed = replace(self.placed, attempt=f'{16:032x}')
        reports: list[wire.ExecutionReport] = []
        permission = placement.PermissionConsumed(1.0)
        pending = wire.DispatchStatus(self.placed, placement.CurrentAssignment(), permission)

        def report(request: wire.ExecutionReport, *, deadline: float, timeout: float) -> wire.DispatchStatus:
            self.assertGreater(deadline, time.monotonic())
            self.assertEqual(timeout, 1)
            reports.append(request)
            if isinstance(request.path, placement.DispatchPathSettled):
                self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')
                self.assertEqual(claim_state.read_claims(claim_state.state_paths(mac_linux.GUEST_CLAIM_TARGET)), ())
                path = self.root / 'target-state/mac-linux/end-proofs.jsonl'
                launch, line = path.read_bytes().splitlines()
                self.assertEqual(cast(dict[str, object], json.loads(launch))['result'], 'awaiting arm')
                proof = cast(dict[str, object], json.loads(line))
                self.assertEqual(proof['claim'], self.consumed[0][0].claim.claim_id)
                self.assertEqual(proof['result'], 'proven')
                self.assertEqual(mac_linux.guest_cleanup_notice(self.placed.episode, 16), mac_linux.EndProofSaved())
                self.assertIsInstance(mac_linux.settlement(self.placed.episode, 16), placement.Pending)
                return pending
            with patch('scripts.aws_target.cloud_gate.start_reconcile_service') as submit:
                _ = mac_linux.reconcile_unproven(self.placed.episode, 16)
            submit.assert_not_called()
            mac_linux.reconcile_guest_end(self.placed.episode, 16)
            self.assertIsInstance(mac_linux.settlement(self.placed.episode, 16), placement.Pending)
            return pending

        def status(_request: admission_wire.PlacementStatusRequest, *, deadline: float,
                   timeout: float) -> admission_wire.PlacementStatusReply:
            self.assertGreater(deadline, time.monotonic())
            self.assertEqual(timeout, 1)
            completion = reports[-1]
            assert isinstance(completion.outcome, placement.AttemptCompleted)
            saved = placement.TerminalAttemptReport(completion.outcome, placement.DispatchPathPending('pending'), 1.0)
            return admission_wire.PlacementStatusReply(admission_wire.KnownPlacementStatus(
                self.placed, pending.state, completion.claim, permission, saved))

        with (patch.object(mac_linux, 'send_guest_execution', report),
              patch.object(mac_linux, '_guest_queue_query', side_effect=status) as query,
              redirect_stderr(io.StringIO()) as errors):
            result = self.route()
        query.assert_called_once()
        self.assertIsInstance(result, GateRun)
        self.assertEqual(errors.getvalue(), '')
        report_row, completion = reports
        self.assertEqual((report_row.assignment, report_row.claim), (self.placed, self.consumed[0][0].claim))
        self.assertEqual((completion.assignment, completion.claim, completion.evidence),
                         (report_row.assignment, report_row.claim, report_row.evidence))
        self.assertEqual(completion.outcome, placement.AttemptCompleted(0))
        self.assertEqual(completion.path, placement.DispatchPathSettled())
        assert isinstance(report_row.evidence, execution_identity.ObservedExecution)
        identity = report_row.evidence.identity
        assert isinstance(identity, execution_identity.GuestExecution)
        self.assertEqual((identity.target, identity.attempt), (mac_linux.TARGET, self.placed.attempt))
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')
        self.assertIsInstance(mac_linux.settlement(self.placed.episode, 16), placement.Pending)
        with patch.object(process_start, 'process_start', return_value=process_start.Gone()):
            self.assertEqual(mac_linux.settlement(self.placed.episode, 16), placement.Settled())

    def test_checkout_change_blocks_the_guest_route_after_a_completion_report_timeout(self) -> None:
        completed_run = mac_linux.completed_run
        completions: list[wire.ExecutionReport] = []

        def change_checkout(reply: mac_linux.GuestReply, request: mac_linux.GuestRequest,
                            source: mac_linux.CandidateSource) -> mac_linux.MacLinuxGateRun:
            run = completed_run(reply, request, source)
            self.assertTrue(run.passed)
            _ = (self.repo / 'history.txt').write_text('changed source\n')
            return run

        def report(request: wire.ExecutionReport, *, deadline: float, timeout: float) -> wire.DispatchStatus:
            self.assertGreater(deadline, time.monotonic())
            if isinstance(request.outcome, placement.AttemptCompleted):
                completions.append(request)
                raise wire.AdmissionUnavailable(f'no answer in {timeout:g} s')
            return wire.DispatchStatus(self.placed, placement.CurrentAssignment(), placement.PermissionConsumed(1.0))

        with (patch.object(mac_linux, 'completed_run', side_effect=change_checkout),
              patch.object(mac_linux, 'send_guest_execution', report),
              redirect_stderr(io.StringIO()) as errors):
            result = self.route()
        self.assertEqual(result, GuestGateBlocked('the checkout changed during the guest run'))
        completion, = completions
        self.assertEqual((completion.assignment, completion.claim), (self.placed, self.consumed[0][0].claim))
        self.assertEqual(completion.outcome, placement.AttemptCompleted(1))
        self.assertEqual(completion.path, placement.DispatchPathSettled())
        self.assertEqual(errors.getvalue(), 'Mac Linux guest completion report failed: no answer in 1 s\n')

    def test_valid_guest_reply_uses_completed_run_once(self) -> None:
        (self.root / 'bin/dbus-run-session').unlink()
        # This test keeps the real start of the run copy, with the arguments of the interpreter.
        del os.environ['FIXTURE_FORK_RUN_COPY']
        with patch.object(mac_linux, 'completed_run', wraps=mac_linux.completed_run) as validate:
            result = self.route()
        assert isinstance(result, GateRun), result
        self.assertTrue(result.passed)
        validate.assert_called_once()

    def test_complete_guest_verdict_survives_a_bad_byte_count(self) -> None:
        real_stream = mac_linux.stream_guest_bundle

        def broken_count(repo: Path, command: list[str], bootstrap: bytes, timeout: int, link: int,
                         armed: mac_linux.ArmedGuestAttempt, dispatch: mac_linux.GuestGateDispatch, *,
                         connect_deadline: float) -> subprocess.CompletedProcess[bytes]:
            stream = real_stream(repo, command, bootstrap, timeout, link, armed, dispatch,
                                 connect_deadline=connect_deadline)
            verdict, separator, tail = stream.stdout.partition(b'\n')
            self.assertEqual(separator, b'\n')
            self.assertTrue(tail.strip().isdigit())
            return subprocess.CompletedProcess(command, 255, verdict + b'\n\n' + count,
                stream.stderr + b'client_loop: send disconnect: Broken pipe\n')

        for attempt, count in enumerate((b'80', b'bad count\n', b'', b'1\n'), start=1):
            self.placed = replace(self.placed, attempt=f'{attempt:032x}')
            with (self.subTest(count=count),
                  patch.object(mac_linux, 'stream_guest_bundle', side_effect=broken_count)):
                result = self.route('red')
            assert isinstance(result, mac_linux.MacLinuxGateRun), result
            self.assertEqual([job.returncode for job in result.jobs], [1, 1])
            self.assertIsInstance(result.bundle_bytes, mac_linux.BundleSizeUnavailable)

    def test_guest_that_ran_without_a_received_start_line_offers_a_retry(self) -> None:
        attempt = 16
        self.placed = replace(self.placed, attempt=f'{attempt:032x}')
        pending = wire.DispatchStatus(self.placed, placement.CurrentAssignment(), placement.PermissionConsumed(1.0))
        with patch.object(mac_linux, 'send_guest_execution', return_value=pending) as report:
            reason = self.unconfirmed(self.route('lost-run-reply'))
        self.assertTrue((self.root / 'run.group').is_file())
        self.assertIn('Guest cleanup: ended', reason)
        self.assertIn('did not confirm whether the run started', reason)
        report.assert_not_called()
        self.assertIsInstance(mac_linux.settlement(self.placed.episode, attempt), placement.Pending)
        with patch.object(process_start, 'process_start', return_value=process_start.Gone()):
            self.assertEqual(mac_linux.settlement(self.placed.episode, attempt), placement.Settled())

    def test_checkpoint_does_not_retry_an_unknown_guest_result(self) -> None:
        fixture = GatePlacementFixture(self)
        self.placed = fixture.guest
        args = ('--tests-only', '--full', '--module-time-limit-s', '3', '--repo', str(self.repo))

        def child(command: list[str], _folder: Path) -> subprocess.CompletedProcess[str]:
            with redirect_stderr(io.StringIO()) as errors:
                status = gate.main(args)
            return subprocess.CompletedProcess(command, status, '', errors.getvalue())

        pending = wire.DispatchStatus(self.placed, placement.CurrentAssignment(), placement.PermissionConsumed(1.0))
        run = Mock(side_effect=child)
        with (patch.dict(os.environ, {'FIXTURE_GUEST_RESULT': 'lost-confirmed-reply',
                                     'FIXTURE_EXPECTED_MAIN': self.git('rev-parse', 'origin/main'),
                                     'BUILDLOG_PLACEMENT_FILE': str(fixture.assignment_file)}),
              patch.object(gate, 'current_gate_placement', return_value=wire.Assignment(self.placed)),
              patch.object(gate, 'gate_recovery', return_value=nullcontext()),
              patch.object(scratch, 'copy_lock', return_value=nullcontext()),
              patch.object(mac_linux, 'send_guest_execution', return_value=pending),
              patch.object(admission_client, 'request_settlement') as settle,
              self.assertRaises(checkpoint_gate.Stop) as stopped):
            _ = fixture.run_step(run, retry_failed_steps=True)
        self.assertEqual(stopped.exception.state, 'blocked')
        self.assertIn('launch settlement', stopped.exception.detail)
        output = fixture.log.read_text()
        self.assertIn('Guest cleanup: ended', output)
        self.assertIn('merge_test_1_EXIT=80', output)
        self.assertNotIn('RERUN', output)
        self.assertTrue((self.root / 'run.group').is_file())
        settle.assert_called_once_with(wire.SettlementRequest(self.placed))
        fixture.place_again.assert_not_called()
        run.assert_called_once()

    def test_unconfirmed_guest_failure_exits_79_with_exact_claim_failure(self) -> None:
        fixture = GatePlacementFixture(self)
        self.placed = fixture.guest
        args = ('--tests-only', '--full', '--module-time-limit-s', '3', '--repo', str(self.repo))
        statuses: list[int] = []

        def run() -> subprocess.CompletedProcess[str]:
            if admission_wire.read_assignment(fixture.assignment_file).assignment == fixture.guest:
                with redirect_stderr(io.StringIO()) as errors:
                    statuses.append(gate.main(args))
                return subprocess.CompletedProcess(args, statuses[-1], '', errors.getvalue())
            return subprocess.CompletedProcess(args, 0, '', '')

        def replace_assignment(request: wire.PlacementRequest) -> None:
            self.assertEqual(request, fixture.request)
            admission_wire.write_assignment(fixture.assignment_file, fixture.local)

        fixture.report_failure.return_value = wire.DispatchStatus(self.placed, placement.CurrentAssignment(),
            placement.PermissionConsumed(1.0), retry=placement.RetryAt(1.0))
        with (patch.dict(os.environ, {'FIXTURE_SSH_RUN': 'reset,reset,reset',
                                     'FIXTURE_EXPECTED_MAIN': self.git('rev-parse', 'origin/main'),
                                     'BUILDLOG_PLACEMENT_FILE': str(fixture.assignment_file)}),
              patch.object(gate, 'current_gate_placement', return_value=wire.Assignment(self.placed)),
              patch.object(gate, 'gate_recovery', return_value=nullcontext()),
              patch.object(mac_linux, 'sleep'),
              patch.object(admission_client, 'request_settlement') as settle,
              redirect_stdout(io.StringIO()) as output):
            result = first_step.run_gate_with_placement(run, fixture.assignment_file, fixture.request, replace_assignment)
        self.assertEqual(statuses, [79])
        self.assertEqual(result.returncode, 0)
        report = wire.parse_request(fixture.report_file.read_bytes())
        assert isinstance(report, wire.ClaimFailure), report
        self.assertEqual((report.assignment, report.reason), (self.placed, 'mac_linux_start_unconfirmed'))
        fixture.report_failure.assert_called_once_with(report)
        settle.assert_not_called()
        self.assertIn('did not confirm a start', output.getvalue())
        self.assertNotIn('waiting for Mac Linux', output.getvalue())

    def test_zero_exit_inner_reset_and_cleanup_banner_break_end_with_natedev_result(self) -> None:
        fixture = GatePlacementFixture(self)
        self.placed = fixture.guest
        args = ('--tests-only', '--full', '--module-time-limit-s', '3', '--repo', str(self.repo))
        attempts: list[tuple[str, int, str]] = []
        replies: list[subprocess.CompletedProcess[bytes]] = []
        stream = mac_linux.stream_guest_bundle

        def record_stream(repo: Path, command: list[str], bootstrap: bytes, timeout: int, link: int,
                          armed: mac_linux.ArmedGuestAttempt, dispatch: mac_linux.GuestGateDispatch, *,
                          connect_deadline: float) -> subprocess.CompletedProcess[bytes]:
            reply = stream(repo, command, bootstrap, timeout, link, armed, dispatch, connect_deadline=connect_deadline)
            replies.append(reply)
            return reply

        def placement_file(*_args: object, **_options: object) -> wire.Assignment | wire.LocalPlacementGranted:
            return admission_wire.read_assignment(fixture.assignment_file)

        def run() -> subprocess.CompletedProcess[str]:
            target = placement_file().assignment.destination.target
            with redirect_stderr(io.StringIO()) as errors:
                status = gate.main(args)
            attempts.append((target, status, errors.getvalue()))
            return subprocess.CompletedProcess(args, status, '', errors.getvalue())

        def replace_assignment(_request: wire.PlacementRequest) -> None:
            admission_wire.write_assignment(fixture.assignment_file, fixture.local)

        place = Mock(side_effect=replace_assignment)
        fixture.report_failure.return_value = wire.DispatchStatus(self.placed, placement.CurrentAssignment(),
            placement.PermissionConsumed(1.0), retry=placement.RetryAt(1.0))
        local_run = GateRun((gate.GateJobResult('fixture', 'test_first.py', 0, 1, ''),), 1, 0)
        sidecar = fixture.assignment_file.with_name('progress')
        with (patch.dict(os.environ, {'FIXTURE_SSH_RUN': 'reset,reset,reset',
                                     'FIXTURE_MASK_STREAM_STATUS': '1',
                                     'FIXTURE_SSH_CLEANUP': 'broken-after-banner',
                                     'FIXTURE_EXPECTED_MAIN': self.git('rev-parse', 'origin/main'),
                                     'BUILDLOG_PLACEMENT_FILE': str(fixture.assignment_file),
                                     'BUILDLOG_PLACEMENT_SIDECAR': str(sidecar)}),
              patch.object(gate, 'current_gate_placement', side_effect=placement_file),
              patch.object(gate, 'gate_recovery', return_value=nullcontext()),
              patch.object(mac_linux, 'stream_guest_bundle', side_effect=record_stream),
              patch.object(mac_linux, 'sleep'),
              patch.object(gate, 'run_suites', return_value=local_run) as local,
              patch.object(gate, 'release_local_gate') as release):
            result = first_step.run_gate_with_placement(run, fixture.assignment_file, fixture.request, place)
        self.assertEqual([(target, status) for target, status, _ in attempts], [('mac-linux', 79), ('natedev', 0)])
        self.assertEqual(result.returncode, 0)
        self.assertEqual([(reply.returncode, reply.stdout) for reply in replies], [(0, b'\n\n')] * 3)
        for reply in replies:
            self.assertIn(b'Connection reset by peer', reply.stderr)
        self.assertIn('Guest cleanup: ended after banner exchange:', attempts[0][2])
        self.assertIn('Broken pipe', attempts[0][2])
        self.assert_guest_clean('probe', 'arm', 'run', 'run', 'run', 'cleanup', 'cleanup')
        place.assert_called_once_with(fixture.request)
        local.assert_called_once()
        release.assert_called_once_with(gate.LocalGateAssignment(fixture.local.grant, fixture.local.assignment.owner, sidecar), 0)

    def test_lost_guest_permission_reply_with_exact_consumption_exits_79(self) -> None:
        fixture = GatePlacementFixture(self)
        guest = self.placed = replace(fixture.guest, attempt=f'{23:032x}')
        admission_wire.write_assignment(fixture.assignment_file, wire.Assignment(guest))
        consume = admission_client.consume_permission

        def lose_reply(request: wire.ConsumePermission) -> wire.FirstAuthorization | wire.DispatchStatus:
            saved = consume(request)
            self.assertIsInstance(saved, wire.FirstAuthorization)
            raise wire.AdmissionUnavailable('fixture lost authorization reply')

        def status(query: admission_wire.PlacementStatusRequest, *, deadline: float,
                   timeout: float) -> admission_wire.PlacementStatusReply:
            self.assertEqual((query.episode, query.attempt, query.include_permission), (guest.episode, guest.attempt, True))
            self.assertGreater(deadline, time.monotonic())
            self.assertEqual(timeout, 1)
            (request, _trace, _held), = self.consumed
            return admission_wire.PlacementStatusReply(admission_wire.KnownPlacementStatus(
                guest, placement.CurrentAssignment(), request.claim, placement.PermissionConsumed(1.0)))

        with (patch.dict(os.environ, {'BUILDLOG_PLACEMENT_FILE': str(fixture.assignment_file)}),
              patch.object(gate, 'current_gate_placement', return_value=wire.Assignment(guest)),
              patch.object(gate, 'gate_recovery', return_value=nullcontext()),
              patch.object(admission_client, 'consume_permission', side_effect=lose_reply) as lost,
              patch.object(mac_linux, '_guest_queue_query', side_effect=status) as query,
              patch.object(mac_linux, 'send_guest_execution') as execution,
              redirect_stderr(io.StringIO()) as errors):
            result = gate.main(('--tests-only', '--full', '--module-time-limit-s', '3', '--repo', str(self.repo)))
        self.assertEqual(result, 79, errors.getvalue())
        self.assertIn('fixture lost authorization reply', errors.getvalue())
        report = wire.parse_request(fixture.report_file.read_bytes())
        assert isinstance(report, wire.ClaimFailure), report
        self.assertEqual((report.assignment, report.reason), (guest, 'mac_linux_start_unconfirmed'))
        self.assertEqual(mac_linux.settlement(guest.episode, 23), placement.Settled())
        lost.assert_called_once()
        query.assert_called_once()
        execution.assert_not_called()
        self.assert_guest_clean()

    def test_lost_permission_without_consumption_proof_requests_settlement_without_retry(self) -> None:
        fixture = GatePlacementFixture(self)
        self.placed = fixture.guest
        args = ('--tests-only', '--full', '--module-time-limit-s', '3', '--repo', str(self.repo))

        def run() -> subprocess.CompletedProcess[str]:
            with redirect_stderr(io.StringIO()) as errors:
                status = gate.main(args)
            return subprocess.CompletedProcess(args, status, '', errors.getvalue())

        with (patch.dict(os.environ, {'BUILDLOG_PLACEMENT_FILE': str(fixture.assignment_file)}),
              patch.object(gate, 'current_gate_placement', return_value=wire.Assignment(fixture.guest)),
              patch.object(gate, 'gate_recovery', return_value=nullcontext()),
              patch.object(admission_client, 'consume_permission', side_effect=wire.AdmissionUnavailable('queue down')),
              patch.object(mac_linux, '_guest_queue_query', side_effect=wire.AdmissionUnavailable('queue down')),
              patch.object(admission_client, 'request_settlement') as settle):
            result = first_step.run_gate_with_placement(run, fixture.assignment_file, fixture.request, fixture.place_again)
        self.assertEqual(result.returncode, 80, result.stderr)
        self.assertIn('The queue did not confirm consumption for this launch claim', result.stderr)
        self.assertFalse(fixture.report_file.exists())
        settle.assert_called_once_with(wire.SettlementRequest(fixture.guest))
        fixture.report_failure.assert_not_called()
        fixture.place_again.assert_not_called()
        self.assert_guest_clean()

    def test_lost_guest_permission_reply_settles_after_the_guest_fences_the_attempt(self) -> None:
        request = self.lose_guest_permission_reply(23)
        episode = request.assignment.episode
        self.assertFalse(self.run_lock().exists())
        self.assertIsInstance(mac_linux.settlement(episode, 23), placement.Pending)

        with patch('scripts.aws_target.cloud_gate.start_reconcile_service') as submit:
            _ = mac_linux.reconcile_unproven(episode, 23)
        submit.assert_called_once()
        command = cast(list[str], submit.call_args.args[0])
        self.assertEqual(command[-3:], ['--reconcile-end', episode, '23'])

        with redirect_stderr(io.StringIO()) as errors:
            with patch.dict(os.environ, {'FIXTURE_GUEST_RESULT': 'offline'}):
                mac_linux.reconcile_guest_end(episode, 23)
            self.assertIn('fixture SSH refused the connection', errors.getvalue())
        self.assertIsInstance(mac_linux.settlement(episode, 23), placement.Pending)

        mac_linux.reconcile_guest_end(episode, 23)
        self.assertIsInstance(mac_linux.settlement(episode, 23), placement.Pending)
        self.assertEqual(self.trace.read_text().splitlines(), ['fence'])

        delay = conf.read(self.registry.parent / 'mac_test.conf').number('unreachable_backoff_s')
        with patch.object(mac_linux, 'time', return_value=time.time() + delay + 1):
            mac_linux.reconcile_guest_end(episode, 23)
        self.assertEqual(mac_linux.settlement(episode, 23), placement.Settled())
        self.assert_guest_clean('fence', 'fence')
        path = self.root / 'target-state/mac-linux/end-proofs.jsonl'
        _, _, proof = path.read_bytes().splitlines()
        record = cast(dict[str, object], json.loads(proof))
        self.assertEqual(record['attempt'], execution_identity.attempt_key(episode, self.placed.attempt))
        self.assertEqual(record['claim'], request.claim.claim_id)
        self.assertEqual(record['result'], 'not started')

    def test_lost_launch_replies_request_settlement_after_releasing_the_holder(self) -> None:
        for attempt, scenario in ((48, 'missing-arm-ack'), (49, 'lost-consume-reply'), (51, 'already-consumed')):
            with self.subTest(scenario=scenario):
                self.placed = replace(self.placed, attempt=f'{attempt:032x}')
                status_reply = nullcontext()
                if scenario == 'already-consumed':
                    permission = placement.PermissionConsumed(1.0)
                    reply = wire.DispatchStatus(self.placed, placement.CurrentAssignment(),
                        permission, 'launch permission was already consumed')
                    consume = patch.object(admission_client, 'consume_permission', return_value=reply)
                    destination = self.placed.destination
                    other_claim = placement.ProviderClaimReference(destination.provider, destination.target,
                        destination.scope, 'other-claim', self.placed.episode, self.placed.attempt)
                    saved = admission_wire.KnownPlacementStatus(self.placed, placement.CurrentAssignment(),
                        other_claim, permission)
                    status_reply = patch.object(mac_linux, '_guest_queue_query',
                        return_value=admission_wire.PlacementStatusReply(saved))
                elif scenario == 'lost-consume-reply':
                    consume = patch.object(admission_client, 'consume_permission',
                                           side_effect=wire.AdmissionUnavailable('fixture lost consume reply'))
                else:
                    consume = nullcontext()
                with consume, status_reply, patch.object(mac_linux, 'send_guest_execution') as report:
                    outcome = self.route(scenario)
                if scenario == 'missing-arm-ack':
                    _ = self.unconfirmed(outcome)
                else:
                    reason = ('the queue refused the launch permission: launch permission was already consumed'
                              if scenario == 'already-consumed'
                              else 'the launch permission is unavailable: fixture lost consume reply')
                    self.assertEqual(outcome, mac_linux.GuestNotStarted(reason, settlement_required=True))
                report.assert_not_called()
                with patch('scripts.aws_target.cloud_gate.start_reconcile_service') as submit:
                    _ = mac_linux.reconcile_unproven(self.placed.episode, attempt)
                submit.assert_called_once()
                mac_linux.reconcile_guest_end(self.placed.episode, attempt)
                self.assertEqual(mac_linux.settlement(self.placed.episode, attempt), placement.Settled())
        self.assert_guest_clean('probe', 'arm', 'fence', 'fence', 'fence')

    def test_guest_fence_refuses_a_gate_that_arms_after_reconciliation(self) -> None:
        request = self.lose_guest_permission_reply(29)
        episode = request.assignment.episode
        attempts: list[str] = []
        arm_guest = mac_linux.arm_guest

        def record_arm(settings: mac_linux.GuestSettings, attempt: str) -> mac_linux.ArmedGuestAttempt:
            attempts.append(attempt)
            return arm_guest(settings, attempt)

        self.assertIsInstance(mac_linux.settlement(episode, 29), placement.Pending)
        with patch('scripts.aws_target.cloud_gate.start_reconcile_service') as submit:
            _ = mac_linux.reconcile_unproven(episode, 29)
        submit.assert_called_once()
        mac_linux.reconcile_guest_end(episode, 29)
        self.assertEqual(mac_linux.settlement(episode, 29), placement.Settled())

        with patch.object(mac_linux, 'arm_guest', record_arm):
            outcome = self.route()
        self.assertIn('The guest attempt was refused.', self.not_started(outcome))
        self.assert_guest_clean('fence', 'probe', 'arm')
        self.assertEqual(list(self.run_lock().parent.glob(f'{mac_linux.ARM_RECORD_PREFIX}.*')), [])

        settings = mac_linux.read_settings(conf.read(self.registry))
        other = arm_guest(settings, 'other-fixture')
        self.assertIsInstance(mac_linux.prove_guest_end(settings, other), mac_linux.GuestEndProven)
        attempt, = attempts
        with self.assertRaisesRegex(mac_linux.GuestUnavailable, 'The guest attempt was refused.'):
            _ = arm_guest(settings, attempt + mac_linux.FULL_BUNDLE_RETRY_SUFFIX)

    def test_guest_reconciliation_waits_for_the_run_lock_then_ends_the_armed_attempt(self) -> None:
        self.placed = replace(self.placed, attempt=f'{31:032x}')
        episode = self.placed.episode
        attempts: list[mac_linux.ArmedGuestAttempt] = []
        arm_guest = mac_linux.arm_guest

        def stop_after_arm(settings: mac_linux.GuestSettings, attempt: str) -> mac_linux.ArmedGuestAttempt:
            attempts.append(arm_guest(settings, attempt))
            raise mac_linux.GuestTookNoRun('fixture stop after arm')

        with patch.object(mac_linux, 'arm_guest', stop_after_arm):
            self.assertIn('fixture stop after arm', self.not_started(self.route()))

        settings = mac_linux.read_settings(conf.read(self.registry))
        armed, = attempts
        other = mac_linux.arm_guest(settings, 'other-fixture')
        self.assertIsInstance(mac_linux.prove_guest_end(settings, other), mac_linux.GuestEndProven)

        with self.run_lock().open('r+') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _ = lock.write(f'{os.getpid()} {armed.attempt}\n')
            lock.flush()
            for expired_backoff in (False, True):
                with self.subTest(expired_backoff=expired_backoff):
                    expired = time.time() - 1
                    if expired_backoff:
                        offload.write_backoff(expired, mac_linux.TARGET, strict=True)
                    with patch.object(mac_linux, '_warn_guest_reconcile') as warn:
                        mac_linux.reconcile_guest_end(episode, 31)
                    warn.assert_called_once()
                    self.assertEqual(warn.call_args.args[1], 'The guest run lock is held.')
                    self.assertIsInstance(mac_linux.settlement(episode, 31), placement.Pending)
                    self.assertIs(eligibility.read_backoff(expired - 1, mac_linux.TARGET), eligibility.NO_BACKOFF)
        mac_linux.reconcile_guest_end(episode, 31)
        self.assertEqual(mac_linux.settlement(episode, 31), placement.Settled())
        path = self.root / 'target-state/mac-linux/end-proofs.jsonl'
        proof = cast(dict[str, object], json.loads(path.read_bytes().splitlines()[-1]))
        self.assertEqual(proof['result'], 'proven')
        source = mac_linux.candidate_source(self.repo, ALL_MODULES)
        shell = mac_linux.run_shell(settings, source, 0, armed)
        result = subprocess.run(['bash', '-c', shell], env={**os.environ, 'HOME': str(self.guest_home)},
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=6)
        self.assertEqual(result.returncode, mac_linux.GUEST_NOT_LOCKED_STATUS)
        self.assertIn('The guest attempt was refused.', result.stderr)
        self.assertFalse((self.guest_home / 'build').exists())

    def test_guest_reconciliation_leaves_a_changed_guest_address_pending(self) -> None:
        request = self.lose_guest_permission_reply(34)
        episode = request.assignment.episode
        settings = mac_linux.read_settings(conf.read(self.registry))
        changed = replace(settings, ssh_hops=(settings.ssh_hops[0], 'other-guest'))
        with (patch.object(mac_linux, 'read_settings', return_value=changed),
              redirect_stderr(io.StringIO()) as errors):
            mac_linux.reconcile_guest_end(episode, 34)
        self.assertIn('The Mac Linux guest address changed for this attempt.', errors.getvalue())
        self.assertIsInstance(mac_linux.settlement(episode, 34), placement.Pending)
        self.assert_guest_clean()

    def test_guest_reconciliation_refuses_a_new_guest_behind_the_same_alias(self) -> None:
        request = self.lose_guest_permission_reply(35)
        episode = request.assignment.episode
        actual = Path('/etc/machine-id').read_text().strip()
        other_machine = 'f' * 32 if actual != 'f' * 32 else 'e' * 32
        with (patch.dict(os.environ, {'FIXTURE_GUEST_MACHINE': other_machine}),
              redirect_stderr(io.StringIO()) as errors):
            mac_linux.reconcile_guest_end(episode, 35)
        self.assertIn('A different guest answered the SSH request.', errors.getvalue())
        self.assertIsInstance(mac_linux.settlement(episode, 35), placement.Pending)
        self.assertFalse(self.run_lock().exists())
        mac_linux.reconcile_guest_end(episode, 35)
        self.assertEqual(mac_linux.settlement(episode, 35), placement.Settled())

    def test_guest_arm_refuses_a_new_checkout_behind_the_same_alias(self) -> None:
        self.placed = replace(self.placed, attempt=f'{36:032x}')
        other_home = self.root / 'other-guest'
        other_home.mkdir()

        def change_checkout(request: wire.ConsumePermission) -> wire.FirstAuthorization:
            os.environ['FIXTURE_GUEST_HOME'] = str(other_home)
            return wire.FirstAuthorization(request.assignment, request.claim)

        with patch.dict(os.environ), patch.object(admission_client, 'consume_permission', change_checkout):
            outcome = self.route()
        self.assertIn('The guest checkout differs from the saved checkout.', self.not_started(outcome))
        self.assertEqual(list(other_home.iterdir()), [])
        self.assertIsInstance(mac_linux.settlement(self.placed.episode, 36), placement.Pending)
        mac_linux.reconcile_guest_end(self.placed.episode, 36)
        self.assertEqual(mac_linux.settlement(self.placed.episode, 36), placement.Settled())

    def test_failed_main_probe_after_consumption_saves_proof_without_arming(self) -> None:
        self.placed = replace(self.placed, attempt=f'{38:032x}')
        self.assertIn('the guest main probe failed', self.unconfirmed(self.route('main-probe-failure')))
        self.assertEqual(len(self.consumed), 1)
        self.assertEqual(mac_linux.settlement(self.placed.episode, 38), placement.Settled())
        self.assert_guest_clean('probe')
        self.assertFalse(self.run_lock().exists())

    def test_failed_launch_release_exits_with_a_settlement_error(self) -> None:
        path = self.root / 'target-state/mac-linux/end-proofs.jsonl'
        unreadable = path.with_name('journal-directory')
        unreadable.mkdir(parents=True)
        armed = mac_linux.ArmedGuestAttempt('fixture-attempt', 'f' * 32, 'boot-id', 10, 'guest', '/fixture')
        settings = mac_linux.read_settings(conf.read(self.registry))
        for attempt, reason in ((50, 'the guest main probe failed'), (52, 'the guest end is unproven')):
            with (self.subTest(reason=reason),
                  patch.object(mac_linux, 'new_run_settings', return_value=settings),
                  patch.object(process_start, 'process_start', return_value=process_start.Started('123'))):
                self.placed = replace(self.placed, attempt=f'{attempt:032x}')
                transfer = (patch.object(mac_linux, 'transfer_source', side_effect=mac_linux.GuestEndUnproven(reason, armed))
                            if attempt == 52 else nullcontext())
                with (transfer, patch.object(target_config, 'mac_linux_end_proof_journal',
                                             side_effect=[path, unreadable, unreadable]),
                      patch.object(mac_linux, 'send_guest_execution') as report, redirect_stderr(io.StringIO())):
                    if attempt == 52:
                        with self.assertRaisesRegex(mac_linux.GuestEndSaveFailed, reason) as failure:
                            _ = self.route('main-probe-failure')
                        self.assertIn('Cannot save the Mac Linux guest end', ' '.join(failure.exception.__notes__))
                        held, = claim_state.read_claims(claim_state.state_paths('mac'))
                        self.assertEqual(held.record['claim_id'], self.consumed[-1][0].claim.claim_id)
                    else:
                        blocked = self.blocked(self.route('main-probe-failure'))
                        self.assertIn('Cannot release the Mac Linux launch holder', blocked)
                        self.assertIn(reason, blocked)
                report.assert_not_called()
                self.assertIsInstance(mac_linux.settlement(self.placed.episode, attempt), placement.Pending)
                with patch('scripts.aws_target.cloud_gate.start_reconcile_service') as submit:
                    _ = mac_linux.reconcile_unproven(self.placed.episode, attempt)
                    submit.assert_not_called()
                    with patch.object(process_start, 'process_start', return_value=process_start.Gone()):
                        _ = mac_linux.reconcile_unproven(self.placed.episode, attempt)
                    submit.assert_called_once()

    def test_direct_affected_retries_after_a_consumed_guest_takes_no_run(self) -> None:
        self.assertEqual(gate.gate_state_dir(), self.root / 'gate-state')
        key = treekey.tree_key(str(self.repo))
        assert key is not None
        started = process_start.process_start(os.getpid())
        assert isinstance(started, process_start.Started)
        owner = replace(self.placed.owner, host=store.host_name(), pid=os.getpid(), start_time=started.start)
        guest = replace(self.placed, owner=owner, attempt=f'{46:032x}', source_key=execution_identity.SourceKeyKnown(key))
        local = replace(guest, attempt=f'{47:032x}', destination=replace(
            guest.destination, provider='local', target='natedev', host='natedev'))
        args = ('--affected', '--full', '--repo', str(self.repo))
        command = ('gate.py', *args)
        constraints = placement.PlacementConstraints(guest.source_key, command, str(self.repo), '', guest.session,
            (placement.PlacementCandidate(guest.destination), placement.PlacementCandidate(local.destination)))
        profile = admission_records.ProgramProfile('gate', str(self.repo), str(self.repo),
            admission_records.HistoryPeakSizing(1, admission_records.FirstProgramPeak(1), 0))
        submitted = wire.PlacementRequest(guest.episode, guest.owner, guest.since, profile, constraints)
        path = self.root / 'assignment.json'
        grant = wire.Assignment(guest)
        admission_client.write_assignment(path, grant)
        admitted = first_step.FirstStepAdmission(CopyQueuePosition(guest.episode, guest.since),
            first_step.OwnedGatePlacement(grant, submitted), path)
        pending = wire.DispatchStatus(guest, placement.CurrentAssignment(), placement.PermissionConsumed(1.0))

        def report(request: wire.ClaimFailure) -> wire.DispatchStatus:
            self.assertEqual(request.assignment, guest)
            self.assertEqual(request.reason, 'mac_linux_start_unconfirmed')
            self.assertIsInstance(request.claim, placement.NoProviderClaim)
            self.assertEqual(mac_linux.settlement(guest.episode, 46), placement.Settled())
            return replace(pending, retry=placement.RetryAt(1.0))

        def status(_episode: str, attempt: str) -> admission_wire.PlacementStatusReply:
            assignment = guest if attempt == guest.attempt else local
            return admission_wire.PlacementStatusReply(admission_wire.KnownPlacementStatus(
                assignment, placement.CurrentAssignment(), placement.NoProviderClaim()))

        def run_gate() -> subprocess.CompletedProcess[str]:
            environment = {'BUILDLOG_PREPARED_COPY': str(self.repo)}
            errors = io.StringIO()
            reader, writer = os.pipe()
            with os.fdopen(reader, 'rb') as pipe:
                with os.fdopen(writer, 'wb') as token:
                    _ = token.write(f'{os.getpid()}\n'.encode('ascii'))
                # gate.main closes the descriptor that it reads.
                environment[copies.PREPARED_GATE_FD] = str(os.dup(pipe.fileno()))
                with patch.dict(os.environ, environment), redirect_stderr(errors):
                    code = gate.main(args)
            return subprocess.CompletedProcess(command, code, "", errors.getvalue())

        with (patch.dict(os.environ, {'FIXTURE_GUEST_RESULT': 'main-probe-failure'}),
              patch.object(admission_client, 'placement_status', side_effect=status),
              patch.object(gate, 'test_run_folder', return_value=nullcontext()),
              patch.object(mac_linux, 'send_guest_execution') as execution,
              patch.object(admission_client, 'claim_failure', side_effect=report) as decline,
              patch.object(admission_client, 'request_settlement') as settle,
              patch.object(queue_place, 'wait_for_placement', return_value=wire.Assignment(local)) as again,
              patch.object(gate, 'run_suites', return_value=GateRun((), 0, 0, selection_certified=True)) as run):
            admitted.handoff(self.repo)
            result = admitted.run_gate(run_gate)
            self.assertEqual(result.returncode, 0, result.stderr)
        again.assert_called_once()
        self.assertEqual(again.call_args.args[0], submitted)
        run.assert_called_once()
        decline.assert_called_once()
        execution.assert_not_called()
        settle.assert_not_called()
        self.assert_guest_clean('probe')

    def test_bundle_preparation_failure_after_consumption_saves_proof_without_arming(self) -> None:
        self.placed = replace(self.placed, attempt=f'{39:032x}')
        with patch.object(mac_linux, 'runner_bootstrap', side_effect=OSError('fixture bootstrap failed')):
            self.assertIn('fixture bootstrap failed', self.unconfirmed(self.route()))
        self.assertEqual(len(self.consumed), 1)
        self.assertEqual(mac_linux.settlement(self.placed.episode, 39), placement.Settled())
        self.assert_guest_clean('probe')
        self.assertFalse(self.run_lock().exists())

    def test_arm_ssh_start_failure_saves_not_started_proof(self) -> None:
        self.placed = replace(self.placed, attempt=f'{42:032x}')
        start = cast(Callable[..., subprocess.Popen[bytes]], subprocess.Popen)

        def start_other_commands(argv: Sequence[str], **kwargs: object) -> subprocess.Popen[bytes]:
            if argv[0] == 'ssh' and ' arm mac-linux-armed mac-linux-cancel ' in argv[-1]:
                raise FileNotFoundError('fixture arm SSH could not start')
            return start(argv, **kwargs)

        with patch.object(subprocess, 'Popen', start_other_commands):
            self.assertIn('fixture arm SSH could not start', self.unconfirmed(self.route()))
        self.assertEqual(len(self.consumed), 1)
        self.assertEqual(mac_linux.settlement(self.placed.episode, 42), placement.Settled())
        self.assert_guest_clean('probe')

    def test_arm_ssh_popen_eagain_reports_unconfirmed_start(self) -> None:
        fixture = GatePlacementFixture(self)
        guest = self.placed = replace(fixture.guest, attempt=f'{42:032x}')
        admission_wire.write_assignment(fixture.assignment_file, wire.Assignment(guest))
        start = cast(Callable[..., subprocess.Popen[bytes]], subprocess.Popen)

        def start_other_commands(argv: Sequence[str], **kwargs: object) -> subprocess.Popen[bytes]:
            if argv[0] == 'ssh' and ' arm mac-linux-armed mac-linux-cancel ' in argv[-1]:
                raise BlockingIOError(errno.EAGAIN, 'fixture arm SSH could not start')
            return start(argv, **kwargs)

        with (patch.dict(os.environ, {'BUILDLOG_PLACEMENT_FILE': str(fixture.assignment_file)}),
              patch.object(gate, 'current_gate_placement', return_value=wire.Assignment(guest)),
              patch.object(gate, 'gate_recovery', return_value=nullcontext()),
              patch.object(subprocess, 'Popen', start_other_commands),
              patch.object(mac_linux, 'send_guest_execution') as execution,
              redirect_stderr(io.StringIO()) as errors):
            status = gate.main(('--tests-only', '--full', '--module-time-limit-s', '3', '--repo', str(self.repo)))
        self.assertEqual(status, 79, errors.getvalue())
        self.assertIn('fixture arm SSH could not start', errors.getvalue())
        report = wire.parse_request(fixture.report_file.read_bytes())
        assert isinstance(report, wire.ClaimFailure), report
        self.assertEqual((report.assignment, report.reason), (guest, 'mac_linux_start_unconfirmed'))
        execution.assert_not_called()
        self.assertEqual(len(self.consumed), 1)
        self.assertEqual(mac_linux.settlement(guest.episode, 42), placement.Settled())
        self.assert_guest_clean('probe')

    def test_guest_refusal_write_failure_keeps_exit_80_with_a_legacy_report(self) -> None:
        fixture = GatePlacementFixture(self)
        self.placed = fixture.guest
        _ = fixture.report_file.write_text(admission_wire.encode_request(fixture.refusal))
        args = ('--tests-only', '--full', '--module-time-limit-s', '3', '--repo', str(self.repo))

        def run() -> subprocess.CompletedProcess[str]:
            with redirect_stderr(io.StringIO()) as errors:
                status = gate.main(args)
            return subprocess.CompletedProcess(args, status, '', errors.getvalue())

        with (patch.dict(os.environ, {'FIXTURE_GUEST_RESULT': 'main-probe-failure',
                                     'BUILDLOG_PLACEMENT_FILE': str(fixture.assignment_file)}),
              patch.object(gate, 'current_gate_placement', return_value=wire.Assignment(fixture.guest)),
              patch.object(gate, 'gate_recovery', return_value=nullcontext()),
              patch.object(gate, 'write_gate_claim_failure', side_effect=OSError('fixture sidecar write failed')),
              patch.object(admission_client, 'request_settlement') as settle):
            result = first_step.run_gate_with_placement(run, fixture.assignment_file, fixture.request, fixture.place_again)
        self.assertEqual(result.returncode, 80, result.stderr)
        self.assertIn('fixture sidecar write failed', result.stderr)
        self.assertEqual(wire.parse_request(fixture.report_file.read_bytes()), fixture.refusal)
        self.assertEqual(len(self.consumed), 1)
        settle.assert_called_once_with(wire.SettlementRequest(fixture.guest))
        fixture.report_failure.assert_not_called()
        fixture.place_again.assert_not_called()
        self.assert_guest_clean('probe')

    def test_arm_connect_failures_save_not_started_proof(self) -> None:
        self.placed = replace(self.placed, attempt=f'{42:032x}')
        with (patch.dict(os.environ, {'FIXTURE_SSH_ARM': 'reset,refused,reset'}),
              patch.object(mac_linux, 'sleep')):
            outcome = self.route()
        self.assertIn('Connection reset by peer after 3 connect attempts', self.unconfirmed(outcome))
        self.assertEqual(len(self.consumed), 1)
        self.assertEqual(mac_linux.settlement(self.placed.episode, 42), placement.Settled())
        self.assert_guest_clean('probe', 'arm', 'arm', 'arm')
        self.assertFalse(self.run_lock().exists())

    def test_arm_connect_retries_exhausted_replaces_guest_at_original_rank(self) -> None:
        fixture = GatePlacementFixture(self)
        guest = self.placed = replace(fixture.guest, attempt=f'{42:032x}')
        admission_wire.write_assignment(fixture.assignment_file, wire.Assignment(guest))
        args = ('--tests-only', '--full', '--module-time-limit-s', '3', '--repo', str(self.repo))
        attempts: list[tuple[str, int]] = []

        def run() -> subprocess.CompletedProcess[str]:
            target = admission_wire.read_assignment(fixture.assignment_file).assignment.destination.target
            with redirect_stderr(io.StringIO()) as errors:
                status = gate.main(args)
            attempts.append((target, status))
            return subprocess.CompletedProcess(args, status, '', errors.getvalue())

        def replace_assignment(request: wire.PlacementRequest) -> None:
            self.assertEqual(request, fixture.request)
            with patch.object(process_start, 'process_start', return_value=process_start.Gone()):
                self.assertEqual(mac_linux.settlement(guest.episode, 42), placement.Settled())
            admission_wire.write_assignment(fixture.assignment_file, fixture.local)

        fixture.report_failure.return_value = wire.DispatchStatus(guest, placement.CurrentAssignment(),
            placement.PermissionConsumed(1.0), retry=placement.RetryAt(1.0))
        local_run = GateRun((gate.GateJobResult('fixture', 'test_first.py', 0, 1, ''),), 1, 0)
        sidecar = fixture.assignment_file.with_name('progress')
        with (patch.dict(os.environ, {'FIXTURE_SSH_ARM': 'reset,refused,reset',
                                     'FIXTURE_EXPECTED_MAIN': self.git('rev-parse', 'origin/main'),
                                     'BUILDLOG_PLACEMENT_FILE': str(fixture.assignment_file),
                                     'BUILDLOG_PLACEMENT_SIDECAR': str(sidecar)}),
              patch.object(gate, 'gate_recovery', return_value=nullcontext()),
              patch.object(gate, 'current_gate_placement', side_effect=[wire.Assignment(guest), fixture.local]),
              patch.object(mac_linux, 'sleep'),
              patch.object(mac_linux, 'send_guest_execution') as execution,
              patch.object(admission_client, 'request_settlement') as settle,
              patch.object(gate, 'run_suites', return_value=local_run) as local,
              patch.object(gate, 'release_local_gate') as release):
            result = first_step.run_gate_with_placement(run, fixture.assignment_file, fixture.request, replace_assignment)
        self.assertEqual(attempts, [('mac-linux', 79), ('natedev', 0)], result.stderr)
        self.assertEqual(result.returncode, 0)
        report = wire.parse_request(fixture.report_file.read_bytes())
        assert isinstance(report, wire.ClaimFailure), report
        self.assertEqual((report.assignment, report.reason), (guest, 'mac_linux_start_unconfirmed'))
        fixture.report_failure.assert_called_once_with(report)
        execution.assert_not_called()
        settle.assert_not_called()
        local.assert_called_once()
        release.assert_called_once_with(gate.LocalGateAssignment(fixture.local.grant, guest.owner, sidecar), 0)
        self.assert_guest_clean('probe', 'arm', 'arm', 'arm')

    def test_recovery_uses_a_saved_guest_when_the_holder_exits_without_releasing(self) -> None:
        request = self.lose_guest_permission_reply(43)
        episode = request.assignment.episode
        path = self.root / 'target-state/mac-linux/end-proofs.jsonl'
        launch, _ = path.read_bytes().splitlines(keepends=True)
        _ = path.write_bytes(launch)
        with patch('scripts.aws_target.cloud_gate.start_reconcile_service') as submit:
            _ = mac_linux.reconcile_unproven(episode, 43)
            submit.assert_not_called()
            with patch.object(process_start, 'process_start', return_value=process_start.Gone()):
                _ = mac_linux.reconcile_unproven(episode, 43)
                submit.assert_called_once()
                self.assertIsInstance(mac_linux.settlement(episode, 43, legacy_holder_ended=True), placement.Pending)
                mac_linux.reconcile_guest_end(episode, 43)
                self.assertEqual(mac_linux.settlement(episode, 43), placement.Settled())
        self.assert_guest_clean('fence')

    def test_unrecorded_attempt_with_no_holder_identity_stays_pending(self) -> None:
        episode = self.placed.episode
        with (patch('scripts.aws_target.cloud_gate.start_reconcile_service') as submit,
              patch.object(mac_linux, 'recover_guest_launch') as fence):
            _ = mac_linux.reconcile_unproven(episode, 44)
            mac_linux.reconcile_guest_end(episode, 44)
        submit.assert_not_called()
        fence.assert_not_called()
        self.assertIsInstance(mac_linux.settlement(episode, 44), placement.Pending)
        self.assert_guest_clean()

    def test_reconcile_unproven_checks_for_proof_after_preparing_submission(self) -> None:
        request = self.lose_guest_permission_reply(40)
        episode = request.assignment.episode
        source_file = Path(mac_linux.__file__)
        resolve = Path.resolve

        def finish_recovery(path: Path, strict: bool = False) -> Path:
            if path == source_file:
                mac_linux.reconcile_guest_end(episode, 40)
            return resolve(path, strict=strict)

        with (patch.object(Path, 'resolve', finish_recovery),
              patch('scripts.aws_target.cloud_gate.start_reconcile_service') as submit):
            self.assertFalse(mac_linux.reconcile_unproven(episode, 40))
        submit.assert_not_called()
        self.assertEqual(mac_linux.settlement(episode, 40), placement.Settled())
        self.assert_guest_clean('fence')

    def test_reconcile_unproven_skips_an_attempt_with_a_proven_end(self) -> None:
        request = self.lose_guest_permission_reply(37)
        episode = request.assignment.episode
        mac_linux.reconcile_guest_end(episode, 37)
        self.assertEqual(mac_linux.settlement(episode, 37), placement.Settled())
        path = self.root / 'target-state/mac-linux/end-proofs.jsonl'
        history = path.read_bytes()
        with patch('scripts.aws_target.cloud_gate.start_reconcile_service') as submit:
            _ = mac_linux.reconcile_unproven(episode, 37)
        submit.assert_not_called()
        mac_linux.reconcile_guest_end(episode, 37)
        self.assertEqual(path.read_bytes(), history)
        self.assert_guest_clean('fence')

    def test_guest_services_read_proof_from_a_relative_state_root_after_chdir(self) -> None:
        episode = self.placed.episode
        journal = target_config.mac_linux_end_proof_journal()
        journal.parent.mkdir()
        common = {'claim': 'fixture', 'detail': 'Fixture proof', 'written_at': time.time()}
        armed = mac_linux.ArmedGuestAttempt('guest-run', 'f' * 32, 'boot-id', 10, 'user', '/fixture')
        proof = {**common, 'attempt': execution_identity.attempt_key(episode, f'{23:032x}'), 'result': 'proven'}
        pending = {**common, 'attempt': execution_identity.attempt_key(episode, f'{24:032x}'),
                   'result': 'unproven', 'armed': armed.to_record()}
        _ = journal.write_text(''.join(json.dumps(row) + '\n' for row in (proof, pending)))
        child_directory = self.root / 'child'
        child_directory.mkdir()
        run = subprocess.run
        probe = (
            'import sys\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'from scripts.build_queue.placement import Settled\n'
            'from scripts.build_targets.mac_linux import settlement\n'
            'result = settlement(sys.argv[2], 23)\n'
            'assert isinstance(result, Settled), result\n'
        )

        with chdir(self.root), patch.dict(os.environ, {'BUILD_TARGETS_STATE_DIR': 'target-state'}):
            self.assertEqual(mac_linux.settlement(episode, 23), placement.Settled())
            with patch('scripts.aws_target.cloud_gate.start_reconcile_service') as reconcile:
                _ = mac_linux.reconcile_unproven(episode, 24)
            reconcile.assert_called_once()
            with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as watcher:
                mac_test.start_claim_watcher(claim_state.state_paths('mac'))
            watcher.assert_called_once()

            for launcher, command in (
                ('guest recovery', cast(list[str], reconcile.call_args.args[0])),
                ('claim watcher', cast(list[str], watcher.call_args.args[0])),
            ):
                setting = '--setenv=BUILD_TARGETS_STATE_DIR='
                forwarded, = (arg.removeprefix(setting) for arg in command if arg.startswith(setting))
                with self.subTest(launcher=launcher):
                    child = run([sys.executable, '-B', '-c', probe, str(CHECKOUT), episode],
                                cwd=child_directory, env={**os.environ, 'BUILD_TARGETS_STATE_DIR': forwarded},
                                capture_output=True, text=True, timeout=10, check=False)
                    self.assertEqual(child.returncode, 0, child.stderr)
                    self.assertEqual(Path(forwarded), journal.parent.parent)

    def test_reconcile_unproven_guest_after_the_route_returns(self) -> None:
        _ = cast(object, self.enterContext(patch.dict(os.environ, {'HOME': str(self.root)})))
        _ = os.environ.pop('BUILD_TARGETS_STATE_DIR', None)
        target_config.build_targets_state_root().mkdir(parents=True)
        attempt = 23
        self.placed = replace(self.placed, attempt=f'{attempt:032x}')
        episode = self.placed.episode
        armed = mac_linux.ArmedGuestAttempt('guest-run', 'f' * 32, 'boot-id', 10, 'user', '/fixture')
        with (patch.object(mac_linux, 'transfer_source',
                           side_effect=mac_linux.GuestEndUnproven('guest unavailable', armed)),
              patch.object(mac_linux, 'send_guest_execution') as report):
            with self.assertRaises(mac_linux.GuestEndUnproven):
                _ = self.route()
        report.assert_not_called()

        def submit(command: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertIn('--no-block', command)
            self.assertNotIn('--wait', command)
            self.assertEqual(command[-3:], ['--reconcile-end', episode, str(attempt)])
            return subprocess.CompletedProcess(list(command), 0, '', '')

        with (patch.object(subprocess, 'run', side_effect=submit) as start,
              patch.object(mac_linux, 'prove_kept_guest_end', side_effect=[
                  mac_linux.GuestEndPending('guest unavailable'),
                  mac_linux.GuestEndPending('guest unavailable'),
                  mac_linux.GuestEndProven()]) as prove,
              redirect_stderr(io.StringIO()) as errors):
            for _index in range(3):
                self.assertIsInstance(mac_linux.settlement(episode, attempt), placement.Pending)
                _ = mac_linux.reconcile_unproven(episode, attempt)
                self.assertEqual(prove.call_count, _index)
                mac_linux.reconcile_guest_end(episode, attempt)
            self.assertEqual(mac_linux.settlement(episode, attempt), placement.Settled())
            _ = mac_linux.reconcile_unproven(episode, attempt)
            self.assertEqual(start.call_count, 3)
            mac_linux.reconcile_guest_end(episode, attempt)
        for launch in start.call_args_list:
            command = cast(list[str], launch.args[0])
            self.assertEqual([arg for arg in command if arg.startswith('--setenv=BUILD_TARGETS_STATE_DIR=')], [])
        self.assertEqual(prove.call_args_list, [call(armed)] * 3)
        self.assertEqual(errors.getvalue().splitlines(), ['Mac Linux guest reconcile failed: guest unavailable'])

    def test_guest_end_check_skips_ssh_during_backoff(self) -> None:
        attempt = 23
        episode = self.placed.episode
        settings = mac_linux.read_settings(conf.read(self.registry))
        armed = mac_linux.ArmedGuestAttempt('guest-run', 'f' * 32, 'boot-id', 10, settings.guest_user, '/fixture')
        journal = target_config.mac_linux_end_proof_journal()
        journal.parent.mkdir(exist_ok=True)
        saved = {'attempt': execution_identity.attempt_key(episode, f'{attempt:032x}'), 'claim': 'fixture-claim',
                 'result': 'unproven', 'detail': 'The guest did not answer', 'written_at': time.time(),
                 'armed': armed.to_record()}
        _ = journal.write_text(json.dumps(saved) + '\n', encoding='utf-8')
        delay = conf.read(self.registry.parent / 'mac_test.conf').number('unreachable_backoff_s')
        now = time.time()
        self.assertIsInstance(mac_linux.settlement(episode, attempt), placement.Pending)

        failed = subprocess.CompletedProcess(['ssh'], 255, '', 'ssh: connect to host fixture-mac port 22: Connection timed out')
        held = subprocess.CompletedProcess(['ssh'], mac_linux.GUEST_END_PENDING_STATUS, 'mac-linux guest shell answered\n',
                                          'The guest run lock is still held.\n')
        ended = subprocess.CompletedProcess(['ssh'], 0, 'mac-linux guest shell answered\nended\n', '')
        with (patch.object(mac_linux, 'run_guest_ssh', side_effect=[failed, held, ended]) as ssh,
              patch.object(mac_linux, 'time', return_value=now) as clock, redirect_stderr(io.StringIO())):
            mac_linux.reconcile_guest_end(episode, attempt)
            self.assertIs(eligibility.read_backoff(now + delay - 1, mac_linux.TARGET), eligibility.ACTIVE_BACKOFF)
            mac_linux.reconcile_guest_end(episode, attempt)
            self.assertEqual(ssh.call_count, 1, 'The end-proof check used SSH during guest backoff.')
            self.assertIsInstance(mac_linux.settlement(episode, attempt), placement.Pending)

            clock.return_value = now + delay + 1
            mac_linux.reconcile_guest_end(episode, attempt)
            self.assertEqual(ssh.call_count, 2)
            self.assertFalse(eligibility.backoff_path(mac_linux.TARGET).exists())
            self.assertIsInstance(mac_linux.settlement(episode, attempt), placement.Pending)

            mac_linux.reconcile_guest_end(episode, attempt)
            self.assertEqual(ssh.call_count, 3)
            self.assertEqual(mac_linux.settlement(episode, attempt), placement.Settled())

    def test_reconcile_unproven_does_not_warn_for_an_existing_submission(self) -> None:
        attempt = 23
        self.placed = replace(self.placed, attempt=f'{attempt:032x}')
        episode = self.placed.episode
        armed = mac_linux.ArmedGuestAttempt('guest-run', 'f' * 32, 'boot-id', 10, 'user', '/fixture')
        with (patch.object(mac_linux, 'transfer_source',
                           side_effect=mac_linux.GuestEndUnproven('guest unavailable', armed)),
              self.assertRaises(mac_linux.GuestEndUnproven)):
            _ = self.route()

        def duplicate(command: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            unit = next(word.removeprefix('--unit=') for word in command if word.startswith('--unit='))
            return subprocess.CompletedProcess(list(command), 1, '',
                f'Failed to start transient service unit: Unit {unit}.service was already loaded or has a fragment file.\n')

        with (patch.object(subprocess, 'run', side_effect=duplicate) as start,
              patch.object(mac_linux, 'prove_kept_guest_end', return_value=mac_linux.GuestEndPending('guest unavailable')),
              redirect_stderr(io.StringIO()) as errors):
            self.assertFalse(mac_linux.reconcile_unproven(episode, attempt))
            start.assert_called_once()
            self.assertEqual(errors.getvalue(), '')
            with patch('scripts.aws_target.cloud_gate.start_reconcile_service', side_effect=OSError('no bus')):
                self.assertFalse(mac_linux.reconcile_unproven(episode, attempt))
            self.assertIn('no bus', errors.getvalue())
            _ = errors.seek(0)
            _ = errors.truncate()
            mac_linux.reconcile_guest_end(episode, attempt)
            self.assertEqual(errors.getvalue(), 'Mac Linux guest reconcile failed: guest unavailable\n')

    def test_a_stopped_natedev_side_ends_the_guest_run_with_no_cleanup(self) -> None:
        program = '\n'.join((
            'from pathlib import Path',
            'import sys',
            'from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED',
            'from scripts.build_targets import mac_linux',
            'from scripts.production.gate_routes import ALL_MODULES, RecordSelection, SuiteMode',
            'from scripts.build_queue import admission_wire',
            f'mac_linux.__file__ = {str(self.runner_repo / mac_linux.RUNNER_PATH)!r}',
            'mac_linux.consume_launch_permission = lambda claim, assignment: None',
            'mac_linux.report_guest_start = lambda armed, dispatch, **timing: None',
            'mac_linux.route(Path(sys.argv[1]), mode=SuiteMode.GATE, full=True, module_time_limit_s=3,',
            '                selected=ALL_MODULES, record=RecordSelection("full"), gate_job=GATE_JOB_NOT_RECORDED,',
            '                assignment=admission_wire.read_assignment(Path(sys.argv[2])).assignment)'))
        placement_file = self.root / 'assignment.json'
        admission_client.write_assignment(placement_file, wire.Assignment(self.placed))
        environment = {**os.environ, 'FIXTURE_GUEST_RESULT': 'hang',
                       'FIXTURE_EXPECTED_MAIN': self.git('rev-parse', 'origin/main')}
        group_record = self.root / 'run.group'
        with (self.root / 'natedev.log').open('wb') as log, subprocess.Popen(
                [sys.executable, '-c', program, str(self.repo), str(placement_file)], cwd=Path(__file__).resolve().parents[2],
                env=environment, stdin=subprocess.DEVNULL, stdout=log, stderr=log) as natedev:
            try:
                started = time.monotonic() + 30
                while not group_record.is_file() or not group_record.read_text():
                    self.assertIsNone(natedev.poll(), (self.root / 'natedev.log').read_text())
                    self.assertLess(time.monotonic(), started, 'The guest run did not start.')
                    time.sleep(0.05)
                stream, = (pid for pid, (parent, _, session) in self.process_sessions().items()
                           if parent == natedev.pid and session == pid)
            finally:
                natedev.kill()
        # SIGKILL runs no code in the natedev process, so only the end of its link can stop the guest run.
        deadline = time.monotonic() + mac_linux.GUEST_KILL_GRACE_SECONDS
        self.assert_run_ends(deadline, int(group_record.read_text()), stream)
        self.assertEqual(self.trace.read_text().splitlines(), ['probe', 'arm', 'run'])

    def test_the_link_watcher_ends_with_the_run_and_leaves_no_process(self) -> None:
        # The guest keeps its input open after the run, so a watcher that outlives the run stays live.
        with patch.dict(os.environ, {'FIXTURE_HELD_LINK': '1'}):
            result = self.route()
        assert isinstance(result, GateRun), result
        self.assertTrue(result.passed)
        group = int(self.run_lock().read_text().split()[0])
        self.assert_run_ends(time.monotonic() + mac_linux.GUEST_KILL_GRACE_SECONDS, group)
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_cleanup_cancels_an_attempt_before_it_takes_the_lock(self) -> None:
        git = self.run_lock().parent
        git.mkdir(parents=True)
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        expired = time.clock_gettime_ns(time.CLOCK_BOOTTIME) - (mac_linux.SSH_CONNECT_TIMEOUT_SECONDS + 1) * 10**9
        old_record = git / f'{mac_linux.CANCEL_RECORD_PREFIX}.{boot}.{expired}.old-fixture'
        outside = self.root / 'outside-cancel-record'
        _ = outside.write_text('keep this file\n')
        old_record.symlink_to(outside)
        settings = mac_linux.read_settings(conf.read(self.registry))
        armed = mac_linux.arm_guest(settings, 'delayed-fixture')
        proof = mac_linux.prove_guest_end(settings, armed)
        self.assertIsInstance(proof, mac_linux.GuestEndProven)
        cancel = git / f'{mac_linux.CANCEL_RECORD_PREFIX}.{armed.boot_id}.{armed.deadline_ns}.{armed.attempt}'
        self.assertTrue(cancel.is_file())
        self.assertFalse(old_record.is_symlink())
        self.assertEqual(outside.read_text(), 'keep this file\n')

        source = mac_linux.candidate_source(self.repo, ALL_MODULES)
        shell = mac_linux.run_shell(settings, source, 0, armed)
        run = managed_run(['bash', '-c', shell], env={**os.environ, 'HOME': str(self.guest_home)},
                          stdin=subprocess.DEVNULL, timeout=6)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn('attempt was cancelled', run.stderr)
        self.assertEqual(self.run_lock().read_bytes(), b'')
        self.assertFalse((git / 'HEAD').exists())
        self.assertFalse((self.guest_home / 'build').exists())

    def test_run_refuses_work_after_the_armed_deadline(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        source = mac_linux.candidate_source(self.repo, ALL_MODULES)
        armed = mac_linux.arm_guest(settings, 'expired-arm-fixture')
        expired = replace(armed, deadline_ns=time.clock_gettime_ns(time.CLOCK_BOOTTIME) - 1)
        git = self.run_lock().parent
        record = git / f'{mac_linux.ARM_RECORD_PREFIX}.{armed.boot_id}.{armed.deadline_ns}.{armed.attempt}'
        _ = record.rename(git / f'{mac_linux.ARM_RECORD_PREFIX}.{expired.boot_id}.{expired.deadline_ns}.{expired.attempt}')
        shell = mac_linux.run_shell(settings, source, 0, expired)
        run = managed_run(['bash', '-c', shell], env={**os.environ, 'HOME': str(self.guest_home)},
                          stdin=subprocess.DEVNULL, timeout=6)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn('armed deadline passed', run.stderr)
        self.assertEqual(self.run_lock().read_bytes(), b'')
        self.assertFalse((self.run_lock().parent / 'HEAD').exists())

    def test_cleanup_keeps_cancel_records_until_their_armed_deadline(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        armed = mac_linux.arm_guest(settings, 'first-cancel-fixture')
        self.assertIsInstance(mac_linux.prove_guest_end(settings, armed), mac_linux.GuestEndProven)
        cancel = self.run_lock().parent / (
            f'{mac_linux.CANCEL_RECORD_PREFIX}.{armed.boot_id}.{armed.deadline_ns}.{armed.attempt}')
        next_armed = mac_linux.arm_guest(settings, 'second-cancel-fixture')
        self.assertIsInstance(mac_linux.prove_guest_end(settings, next_armed), mac_linux.GuestEndProven)
        self.assertLess(time.clock_gettime_ns(time.CLOCK_BOOTTIME), armed.deadline_ns)
        self.assertTrue(cancel.is_file())

    def test_cleanup_refuses_a_different_guest_before_making_a_checkout(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        armed = mac_linux.arm_guest(settings, 'different-machine-fixture')
        other_machine_id = 'f' * 32 if armed.machine_id != 'f' * 32 else 'e' * 32
        original_attempt = replace(armed, machine_id=other_machine_id)
        replacement_home = self.root / 'replacement-guest'
        replacement_home.mkdir()
        with patch.dict(os.environ, {'FIXTURE_GUEST_HOME': str(replacement_home)}):
            proof = mac_linux.prove_guest_end(settings, original_attempt)
        assert isinstance(proof, mac_linux.GuestEndPending), proof
        self.assertIn('different guest', proof.detail)
        self.assertEqual(list(replacement_home.iterdir()), [])

    def test_cleanup_accepts_the_same_guest_after_a_reboot(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        armed = mac_linux.arm_guest(settings, 'rebooted-machine-fixture')
        previous = replace(armed, boot_id='00000000-0000-0000-0000-000000000000')
        self.assertNotEqual(armed.boot_id, previous.boot_id)
        suffix = f'{previous.boot_id}.{previous.deadline_ns}.{previous.attempt}'
        git = self.run_lock().parent
        old_arm = git / f'{mac_linux.ARM_RECORD_PREFIX}.{suffix}'
        old_arm.touch()
        self.assertIsInstance(mac_linux.prove_guest_end(settings, previous), mac_linux.GuestEndProven)
        self.assertTrue((git / f'{mac_linux.CANCEL_RECORD_PREFIX}.{suffix}').is_file())
        self.assertFalse(old_arm.exists())

    def test_armed_attempt_record_round_trip(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        armed = mac_linux.arm_guest(settings, 'saved-machine-fixture')
        record = armed.to_record()
        self.assertEqual(record, {
            'attempt': 'saved-machine-fixture',
            'machine_id': Path('/etc/machine-id').read_text(encoding='ascii').strip(),
            'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text(encoding='ascii').strip(),
            'deadline_ns': armed.deadline_ns,
            'guest_user': settings.guest_user,
            'checkout': str((self.guest_home / '.claude').resolve()),
        })
        self.assertEqual(mac_linux.ArmedGuestAttempt.from_record(record), armed)

    def test_missing_arm_acknowledgement_sends_no_run(self) -> None:
        self.placed = replace(self.placed, attempt=f'{41:032x}')
        episode = self.placed.episode
        result = self.route('missing-arm-ack')
        self.assertIn('did not acknowledge the armed deadline', str(result))
        self.assertEqual(self.trace.read_text().splitlines(), ['probe', 'arm'])
        self.assertEqual(subprocess.call(['flock', '-x', '-n', self.run_lock(), 'true']), 0)
        self.assertFalse((self.guest_home / 'build').exists())
        self.assertIsInstance(mac_linux.settlement(episode, 41), placement.Pending)
        mac_linux.reconcile_guest_end(episode, 41)
        self.assertEqual(mac_linux.settlement(episode, 41), placement.Settled())
        self.assert_guest_clean('probe', 'arm', 'fence')

    def test_disconnect_before_take_copy_kills_the_run_and_proves_end(self) -> None:
        with patch.object(mac_linux, 'send_guest_execution') as report:
            reason = self.unconfirmed(self.route('disconnect-before-copy'))
        report.assert_not_called()
        self.assertIn('SSH or source stream exited 255', reason)
        self.assertIn('Guest cleanup: ended', reason)
        self.assertEqual(subprocess.call(['flock', '-x', '-n', self.run_lock(), 'true']), 0)
        self.assertFalse((self.guest_home / 'build').exists())
        self.assert_guest_clean('probe', 'arm', 'run', 'cleanup')

    def test_unreachable_guest_releases_the_mac_claim_after_proof(self) -> None:
        events: list[str] = []
        prove_guest_end = mac_linux.prove_guest_end
        paths = claim_state.state_paths('mac')

        def prove(settings: mac_linux.GuestSettings,
                  armed: mac_linux.ArmedGuestAttempt, *,
                  proof_deadline: float) -> mac_linux.GuestEndProven | mac_linux.GuestEndPending:
            claim, = claim_state.read_claims(paths)
            self.assertEqual(claim.record['pid'], os.getpid())
            self.assertEqual(claim.record['worktree'], str(self.repo))
            cancel = self.run_lock().parent / (
                f'{mac_linux.CANCEL_RECORD_PREFIX}.{armed.boot_id}.{armed.deadline_ns}.{armed.attempt}')
            self.assertFalse(cancel.exists())
            proof = prove_guest_end(settings, armed, proof_deadline=proof_deadline)
            if isinstance(proof, mac_linux.GuestEndPending):
                self.assertIn('fixture cleanup SSH refused the connection', proof.detail)
                self.assertFalse(cancel.exists())
                events.append('unreachable')
            else:
                self.assertTrue(cancel.is_file())
                self.assertEqual(subprocess.call(['flock', '-x', '-n', self.run_lock(), 'true']), 0)
                events.append('ended')
            self.assertEqual(claim_state.read_claims(paths), (claim,))
            return proof

        with (patch.dict(os.environ, {'FIXTURE_OFFLINE_PROOFS': '2'}),
              patch.object(mac_linux, 'prove_guest_end', prove),
              patch.object(mac_linux, 'sleep') as retry_delay):
            result = self.route('disconnect-before-copy')
        self.assertIn('Guest cleanup: ended after fixture cleanup SSH refused the connection', str(result))
        self.assertEqual(events, ['unreachable', 'unreachable', 'ended'])
        self.assertEqual(claim_state.read_claims(paths), ())
        self.assertEqual(retry_delay.call_args_list, [call(mac_linux.SSH_CONNECT_TIMEOUT_SECONDS)] * 2)
        self.assertEqual(self.trace.read_text().splitlines(), ['probe', 'arm', 'run', 'cleanup', 'cleanup', 'cleanup'])

    def test_proof_wait_expires_and_a_second_route_cannot_take_the_guest_lock(self) -> None:
        configuration = self.registry
        key = target_config.UNREACHABLE_WAIT_KEY
        _ = configuration.write_text(configuration.read_text().replace(f'{key}=20', f'{key}=2'))
        settings = mac_linux.read_settings(conf.read(self.registry))
        attempts: list[mac_linux.ArmedGuestAttempt] = []
        unproven: list[mac_linux.GuestUnavailable] = []
        arm_guest = mac_linux.arm_guest
        reservation = mac_linux.mac_linux_reservation
        now = 0.0

        @contextmanager
        def record_failure(repo: Path, work: SuiteMode | StepJob,
                           gate_job: StepJob | GateJobNotRecorded) -> Generator[claim_state.ClaimIdentity]:
            with reservation(repo, work, gate_job) as claim:
                try:
                    yield claim
                except mac_linux.GuestUnavailable as error:
                    unproven.append(error)
                    raise

        def record_arm(settings: mac_linux.GuestSettings, attempt: str) -> mac_linux.ArmedGuestAttempt:
            armed = arm_guest(settings, attempt)
            attempts.append(armed)
            if len(attempts) == 1:
                refs = self.git('for-each-ref', '--format=%(refname)', 'refs/mac-linux').splitlines()
                candidate, = (ref for ref in refs if ref.endswith('/candidate'))
                (self.repo / '.git' / f'{candidate}.lock').touch()
            return armed

        def advance(seconds: float) -> None:
            nonlocal now
            now += seconds

        lock = self.run_lock()
        try:
            with (patch.dict(os.environ, {'FIXTURE_OFFLINE_PROOFS': '1',
                                          'FIXTURE_GUEST_RESULT': 'disconnect-before-copy'}),
                  patch.object(mac_linux, 'mac_linux_reservation', record_failure),
                  patch.object(mac_linux, 'arm_guest', record_arm),
                  patch.object(mac_linux, 'monotonic', lambda: now),
                  patch.object(mac_linux, 'sleep', advance),
                  patch.object(mac_linux, 'GUEST_KILL_GRACE_SECONDS', 0),
                  patch.object(mac_linux, 'prove_guest_end', wraps=mac_linux.prove_guest_end) as proof):
                with self.assertRaises(mac_linux.GuestEndUnproven) as raised:
                    _ = mac_linux.route(self.repo, mode=SuiteMode.GATE, full=True, module_time_limit_s=3,
                                        selected=ALL_MODULES, record=RecordSelection('full'),
                                        gate_job=GATE_JOB_NOT_RECORDED, assignment=self.placed)
                first, = attempts
                failure, = unproven
                assert isinstance(failure, mac_linux.GuestEndUnproven), failure
                self.assertEqual(failure.armed, first)
                candidate, = self.git('for-each-ref', '--format=%(refname)', 'refs/mac-linux').splitlines()
                self.assertTrue(candidate.endswith('/candidate'))
                note = f'Cannot remove bundle ref {candidate}'
                self.assertTrue(any(note in line for line in failure.__notes__))
                self.assertIs(raised.exception, failure)
                (self.repo / '.git' / f'{candidate}.lock').unlink()
                _ = self.git('update-ref', '-d', candidate)
                self.assertIn('guest unreachable: fixture-guest did not confirm the run ended '
                              + f'within 2 seconds ({key})', str(failure))
                path = self.root / 'target-state/mac-linux/end-proofs.jsonl'
                launch, line = path.read_bytes().splitlines()
                self.assertEqual(cast(dict[str, object], json.loads(launch))['result'], 'awaiting arm')
                row = cast(dict[str, object], json.loads(line))
                self.assertEqual(row['attempt'], execution_identity.attempt_key(self.placed.episode, self.placed.attempt))
                self.assertEqual(row['claim'], self.consumed[0][0].claim.claim_id)
                self.assertEqual((row['result'], row['detail']), ('unproven', str(failure)))
                self.assertIs(eligibility.read_backoff(time.time(), mac_linux.TARGET), eligibility.NO_BACKOFF)
                identity = mac_linux.GuestCheckoutIdentity(first.machine_id, first.checkout)
                proof.assert_called_once_with(replace(settings, checkout_identity=identity), first, proof_deadline=2.0)
                self.assertEqual(now, 2.0)
                self.assertEqual(self.trace.read_text().splitlines(), ['probe', 'arm', 'run', 'cleanup'])
                self.assertEqual(claim_state.read_claims(claim_state.state_paths('mac')), ())
                owner = lock.read_text()
                self.assertEqual(owner.split()[1], first.attempt)
                self.assertEqual(subprocess.call(['flock', '-x', '-n', lock, 'true'], timeout=2), 1)

                second = self.not_started(self.route())
                self.assertIn('The guest run lock is held', second)
                self.assertEqual(lock.read_text(), owner)
                self.assertEqual(subprocess.call(['flock', '-x', '-n', lock, 'true'], timeout=2), 1)
                self.assertFalse((self.guest_home / 'build').exists())
                self.assertEqual(list(lock.parent.glob(f'{mac_linux.CANCEL_RECORD_PREFIX}.*')), [])
        finally:
            if attempts:
                self.assertIsInstance(mac_linux.prove_guest_end(settings, attempts[0]), mac_linux.GuestEndProven)

    def test_bundle_ref_cleanup_failure_raises_after_normal_exit(self) -> None:
        source = mac_linux.candidate_source(self.repo, ALL_MODULES)
        with self.assertRaisesRegex(GateRefused, r'candidate\.lock'):
            with mac_linux.bundle_refs(self.repo, source, 'ref-cleanup-fixture') as prefix:
                (self.repo / '.git' / f'{prefix}/candidate.lock').touch()
        self.assertEqual(self.git('for-each-ref', '--format=%(refname)', 'refs/mac-linux'),
                         'refs/mac-linux/ref-cleanup-fixture/candidate')

    def test_interrupt_in_ref_cleanup_ends_the_route_instead_of_a_retry(self) -> None:
        source = mac_linux.candidate_source(self.repo, ALL_MODULES)
        real_git = gate.checked_git

        def interrupt_delete(repo: Path, *arguments: str) -> str:
            if arguments[:2] == ('update-ref', '-d'):
                raise KeyboardInterrupt('fixture interruption in ref cleanup')
            return real_git(repo, *arguments)

        with (patch.object(gate, 'checked_git', interrupt_delete),
              self.assertRaises(KeyboardInterrupt) as raised):
            with mac_linux.bundle_refs(self.repo, source, 'interrupt-cleanup-fixture'):
                raise mac_linux.GuestMissingPrerequisite('fixture missing prerequisite')
        self.assertTrue(any('Interrupted while handling' in note and 'fixture missing prerequisite' in note
                            for note in raised.exception.__notes__))

    def test_interrupt_in_ref_cleanup_keeps_the_unproven_guest_end(self) -> None:
        source = mac_linux.candidate_source(self.repo, ALL_MODULES)
        settings = mac_linux.read_settings(conf.read(self.registry))
        armed = mac_linux.arm_guest(settings, 'unproven-cleanup-fixture')
        real_git = gate.checked_git

        def interrupt_delete(repo: Path, *arguments: str) -> str:
            if arguments[:2] == ('update-ref', '-d'):
                raise KeyboardInterrupt('fixture interruption in ref cleanup')
            return real_git(repo, *arguments)

        with (patch.object(gate, 'checked_git', interrupt_delete),
              self.assertRaises(mac_linux.GuestEndUnproven) as raised):
            with mac_linux.bundle_refs(self.repo, source, 'unproven-cleanup-fixture'):
                raise mac_linux.GuestEndUnproven('fixture unproven end', armed)
        self.assertEqual(raised.exception.armed, armed)
        self.assertTrue(any('fixture interruption in ref cleanup' in note for note in raised.exception.__notes__))
        self.assertIsInstance(mac_linux.prove_guest_end(settings, armed), mac_linux.GuestEndProven)

    def test_cleanup_refuses_a_changed_guest_account_without_ssh(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        armed = mac_linux.arm_guest(settings, 'changed-account-fixture')
        changed = replace(settings, guest_user='replacement-account')
        with patch.object(subprocess, 'run') as ssh:
            proof = mac_linux.prove_guest_end(changed, armed)
        assert isinstance(proof, mac_linux.GuestEndPending), proof
        self.assertIn(f'changed from {settings.guest_user} to replacement-account', proof.detail)
        ssh.assert_not_called()
        self.assertIsInstance(mac_linux.prove_guest_end(settings, armed), mac_linux.GuestEndProven)

    def test_cleanup_refuses_a_different_checkout_before_making_one(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        armed = mac_linux.arm_guest(settings, 'moved-checkout-fixture')
        self.assertEqual(armed.checkout, str((self.guest_home / '.claude').resolve()))
        original = replace(armed, checkout=str(self.root / 'original-checkout'))
        proof = mac_linux.prove_guest_end(settings, original)
        assert isinstance(proof, mac_linux.GuestEndPending), proof
        self.assertIn('differs from the armed checkout', proof.detail)
        self.assertFalse((self.root / 'original-checkout').exists())
        cancel = self.run_lock().parent / (
            f'{mac_linux.CANCEL_RECORD_PREFIX}.{armed.boot_id}.{armed.deadline_ns}.{armed.attempt}')
        self.assertFalse(cancel.exists())
        self.assertIsInstance(mac_linux.prove_guest_end(settings, armed), mac_linux.GuestEndProven)

    def test_cleanup_removes_the_bootstrap_under_the_run_lock(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        armed = mac_linux.arm_guest(settings, 'stopped-runner-fixture')
        lock = self.run_lock()
        runner = lock.parent / 'mac-linux' / mac_linux.RUNNER_PATH
        runner.parent.mkdir(parents=True)
        runner.touch()

        with lock.open('w') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with patch.object(mac_linux, 'GUEST_KILL_GRACE_SECONDS', 0):
                proof = mac_linux.prove_guest_end(settings, armed)
            self.assertIsInstance(proof, mac_linux.GuestEndPending)
            self.assertTrue(runner.is_file())

        self.assertIsInstance(mac_linux.prove_guest_end(settings, armed), mac_linux.GuestEndProven)
        self.assertFalse((lock.parent / 'mac-linux').exists())

    def test_cleanup_refuses_an_invalid_group_with_the_lock_held(self) -> None:
        lock = self.run_lock()
        lock.parent.mkdir(parents=True)
        registry = conf.read(self.registry)
        settings = mac_linux.read_settings(registry)
        armed = mac_linux.arm_guest(settings, 'invalid-group-fixture')
        with lock.open('w') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            _ = held.write('-1 invalid-group-fixture\n')
            held.flush()
            for expired_backoff in (False, True):
                with (self.subTest(expired_backoff=expired_backoff),
                      patch.object(mac_linux, 'GUEST_KILL_GRACE_SECONDS', 0)):
                    expired = time.time() - 1
                    if expired_backoff:
                        offload.write_backoff(expired, mac_linux.TARGET, strict=True)
                    proof = mac_linux.prove_guest_end(settings, armed)
                    self.assertIsInstance(proof, mac_linux.GuestEndPending)
                    assert isinstance(proof, mac_linux.GuestEndPending)
                    self.assertIn('process group ID is invalid', proof.detail)
                    self.assertIn('run lock is still held', proof.detail)
                    self.assertIs(eligibility.read_backoff(expired - 1, mac_linux.TARGET), eligibility.NO_BACKOFF)

    def test_reachable_guest_with_a_held_lock_retries(self) -> None:
        proofs: list[mac_linux.GuestEndProven | mac_linux.GuestEndPending] = []
        prove_guest_end = mac_linux.prove_guest_end
        arm_guest = mac_linux.arm_guest

        @contextmanager
        def reservation(*_args: object) -> Generator[claim_state.ClaimIdentity]:
            try:
                yield FIXTURE_CLAIM
            finally:
                self.assertEqual([type(proof) for proof in proofs],
                                 [mac_linux.GuestEndAnsweredPending, mac_linux.GuestEndAnsweredPending,
                                  mac_linux.GuestEndProven])

        lock = self.run_lock()
        lock.parent.mkdir(parents=True)
        with lock.open('w') as held:
            def arm(settings: mac_linux.GuestSettings, attempt: str) -> mac_linux.ArmedGuestAttempt:
                armed = arm_guest(settings, attempt)
                fcntl.flock(held, fcntl.LOCK_EX)
                return armed

            def prove(settings: mac_linux.GuestSettings,
                      armed: mac_linux.ArmedGuestAttempt, *,
                      proof_deadline: float) -> mac_linux.GuestEndProven | mac_linux.GuestEndPending:
                proof = prove_guest_end(settings, armed, proof_deadline=proof_deadline)
                proofs.append(proof)
                if len(proofs) == 2:
                    fcntl.flock(held, fcntl.LOCK_UN)
                return proof

            with (patch.object(mac_linux, 'mac_linux_reservation', reservation),
                  patch.object(mac_linux, 'arm_guest', arm),
                  patch.object(mac_linux, 'prove_guest_end', prove),
                  patch.object(mac_linux, 'sleep'),
                  patch.object(mac_linux, 'GUEST_KILL_GRACE_SECONDS', 0)):
                result = self.route()
        self.assertIn('Guest cleanup: ended', self.not_started(result))
        self.assertEqual(self.trace.read_text().splitlines(), ['probe', 'arm', 'run', 'cleanup', 'cleanup', 'cleanup'])

    def test_full_stderr_pipe_does_not_extend_the_proof_wait(self) -> None:
        end_wait = mac_linux.GuestEndWait

        def short_proof_wait(settings: mac_linux.GuestSettings,
                             armed: mac_linux.ArmedGuestAttempt) -> mac_linux.GuestEndWait:
            # Give the stream time to start. Limit only the proof wait.
            return end_wait(replace(settings, unreachable_wait_seconds=1), armed)

        started: list[float] = []
        reader, writer = os.pipe()
        with os.fdopen(reader, 'rb') as blocked_reader, os.fdopen(writer, 'w') as blocked_stderr:
            os.set_blocking(writer, False)
            for chunk in (b'x' * 4096, b'x'):
                with suppress(BlockingIOError):
                    while True:
                        _ = os.write(writer, chunk)
            os.set_blocking(writer, True)
            # Drain the pipe only if the route stalls.
            guard = Timer(2.5, os.read, args=(blocked_reader.fileno(), 65536))

            def pending(_settings: mac_linux.GuestSettings, _armed: mac_linux.ArmedGuestAttempt, *,
                        proof_deadline: float) -> mac_linux.GuestEndPending:
                self.assertLessEqual(proof_deadline - time.monotonic(), 1)
                if not started:
                    started.append(time.monotonic())
                    guard.start()
                return mac_linux.GuestEndPending('fixture cleanup pending')

            try:
                with (patch.object(mac_linux, 'GuestEndWait', side_effect=short_proof_wait),
                      patch.object(mac_linux, 'prove_guest_end', pending), redirect_stderr(blocked_stderr),
                      self.assertRaisesRegex(mac_linux.GuestEndUnproven, 'guest unreachable: fixture-guest')):
                    _ = self.route('lost-confirmed-reply')
                returned = time.monotonic()
            finally:
                if started:
                    guard.cancel()
                    guard.join()
        first_probe, = started
        self.assertLess(returned - first_probe, 1.75)

    def test_local_read_past_the_proof_deadline_starts_no_cleanup_ssh(self) -> None:
        configuration = self.registry
        key = target_config.UNREACHABLE_WAIT_KEY
        _ = configuration.write_text(configuration.read_text().replace(f'{key}=20', f'{key}=1'))
        helper = Path(process_group.__file__)
        read_text = Path.read_text
        now = 0.0
        # A whole-second start keeps each clock sum exact; near a power of two, started + 2.25 can round
        # and leave a connect budget just under one second.
        started = float(int(time.monotonic()))

        def read_with_delay(path: Path, **options: str | None) -> str:
            nonlocal now
            contents = read_text(path, **options)
            if path == helper:
                now += 1.25
            return contents

        with (patch.object(Path, 'read_text', read_with_delay),
              patch.object(mac_linux, 'monotonic', lambda: started + now),
              self.assertRaisesRegex(mac_linux.GuestEndUnproven, 'guest unreachable: fixture-guest') as expired):
            _ = self.route('lost-confirmed-reply')
        # The cleanup command reads the helper after the run command. The cleanup read passes the deadline.
        self.assertEqual(now, 2.5)
        self.assertEqual(self.trace.read_text(encoding='utf-8').splitlines(), ['probe', 'arm', 'run'])
        checkout = self.guest_home / 'build/claude/mac-linux'
        attempt = expired.exception.armed.attempt
        record = self.guest_home / '.claude/.git' / f'{mac_linux.GUEST_FOLDER_RECORD_PREFIX}.{attempt}'
        marker = build_folders.copy_keep_file(checkout)
        self.assert_guest_files(records=(record,), markers=(marker,))
        self.assertEqual(record.read_text(encoding='utf-8'), f'{checkout}\n')
        self.assertEqual(marker.read_text(encoding='utf-8'), f'{record}\n')

    def test_failed_guest_verdict_survives_an_answered_cleanup_refusal(self) -> None:
        now = 50.0
        real_stream = mac_linux.stream_guest_bundle

        def disconnect(repo: Path, command: list[str], bootstrap: bytes, timeout: int, link: int,
                       armed: mac_linux.ArmedGuestAttempt, dispatch: mac_linux.GuestGateDispatch, *,
                       connect_deadline: float) -> subprocess.CompletedProcess[bytes]:
            stream = real_stream(repo, command, bootstrap, timeout, link, armed, dispatch,
                                 connect_deadline=connect_deadline)
            self.assertEqual(stream.returncode, 0)
            return subprocess.CompletedProcess(command, 255, stream.stdout,
                stream.stderr + b'client_loop: send disconnect: Broken pipe\n')

        def refuse(_settings: mac_linux.GuestSettings, _armed: mac_linux.ArmedGuestAttempt, *,
                   proof_deadline: float) -> mac_linux.GuestEndPending:
            nonlocal now
            now = proof_deadline
            return mac_linux.GuestEndAnsweredPending('fixture cleanup refusal')

        with (patch.object(mac_linux, 'monotonic', lambda: now),
              patch.object(mac_linux, 'stream_guest_bundle', side_effect=disconnect),
              patch.object(mac_linux, 'prove_guest_end', side_effect=refuse) as probe):
            result = self.route('red')
        probe.assert_called_once()
        assert isinstance(result, GateRun), result
        self.assertFalse(result.passed)
        self.assertEqual([job.returncode for job in result.jobs], [1, 1])
        journal = self.root / 'target-state/mac-linux/end-proofs.jsonl'
        last = cast(dict[str, object], json.loads(journal.read_bytes().splitlines()[-1]))
        self.assertEqual(last['result'], 'unproven')
        self.assertNotIn('outage', last)

    def test_first_inner_refusal_sets_the_cleanup_deadline(self) -> None:
        now = 50.0
        settings = replace(mac_linux.read_settings(conf.read(self.registry)), unreachable_wait_seconds=600)
        arrivals: list[float] = []
        deadlines: list[float] = []

        def advance(seconds: float) -> None:
            nonlocal now
            now += seconds

        def refuse(*_args: object, **_options: object) -> subprocess.CompletedProcess[bytes]:
            advance(2 if not arrivals else 1)
            arrivals.append(now)
            return subprocess.CompletedProcess([], mac_linux.INNER_CONNECT_STATUS, b'',
                (mac_linux.INNER_CONNECT_MARKER + '\n'
                 + 'ssh: connect to host fixture-guest port 22: Connection refused\n').encode())

        def cleanup(_settings: mac_linux.GuestSettings, _armed: mac_linux.ArmedGuestAttempt, *,
                    proof_deadline: float) -> mac_linux.GuestEndConnectPending:
            deadlines.append(proof_deadline)
            advance(proof_deadline - now)
            return mac_linux.GuestEndConnectPending('fixture cleanup refusal')

        with (patch.object(mac_linux, 'read_settings', return_value=settings),
              patch.object(mac_linux, 'monotonic', lambda: now),
              patch.object(mac_linux, 'time', lambda: 1000 + now),
              patch.object(mac_linux, 'sleep', advance),
              patch.object(mac_linux, 'stream_guest_bundle', side_effect=refuse),
              patch.object(mac_linux, 'prove_guest_end', side_effect=cleanup)):
            result = self.route()
        self.assertIn('did not confirm the run ended within 600 seconds', self.not_started(result))
        self.assertEqual(arrivals, [52.0, 54.0, 56.0])
        self.assertEqual(deadlines, [652.0])

    def test_first_late_cleanup_miss_extends_the_outage_deadline(self) -> None:
        now = 0.0
        settings = replace(mac_linux.read_settings(conf.read(self.registry)), unreachable_wait_seconds=600)
        probes: list[tuple[float, float]] = []

        def advance(seconds: float) -> None:
            nonlocal now
            now += seconds

        def no_verdict(*args: object, **_options: object) -> subprocess.CompletedProcess[bytes]:
            armed, dispatch = args[-2:]
            assert isinstance(armed, mac_linux.ArmedGuestAttempt)
            assert isinstance(dispatch, mac_linux.GuestGateDispatch)
            dispatch.started = armed
            return subprocess.CompletedProcess([], 0, b'', b'')

        def cleanup(_settings: mac_linux.GuestSettings, _armed: mac_linux.ArmedGuestAttempt, *,
                    proof_deadline: float) -> mac_linux.GuestEndPending:
            nonlocal now
            probes.append((now, proof_deadline))
            if len(probes) == 1:
                now = 590
                return mac_linux.GuestEndAnsweredPending('fixture guest answered')
            now = proof_deadline
            return mac_linux.GuestEndTransportPending('fixture guest did not answer')

        with (patch.object(mac_linux, 'read_settings', return_value=settings),
              patch.object(mac_linux, 'monotonic', lambda: now),
              patch.object(mac_linux, 'time', lambda: 1000 + now),
              patch.object(mac_linux, 'sleep', advance),
              patch.object(mac_linux, 'stream_guest_bundle', side_effect=no_verdict),
              patch.object(mac_linux, 'prove_guest_end', side_effect=cleanup),
              self.assertRaises(mac_linux.GuestOutage) as lost):
            _ = self.route()
        self.assertEqual(probes, [(0.0, 600.0), (598.0, 600.0), (608.0, 1198.0)])
        self.assertEqual((now, lost.exception.outage_since), (1198.0, 1598.0))

    def test_ssh_configuration_error_precedes_the_first_refusal(self) -> None:
        now = 50.0
        settings = replace(mac_linux.read_settings(conf.read(self.registry)), unreachable_wait_seconds=600)
        refusal = mac_linux.INNER_CONNECT_MARKER + '\nssh: connect to host guest port 22: Connection refused\n'
        config_error = '/fixture/ssh_config: line 2: Bad configuration option: bad'
        deadlines: list[float] = []

        def advance(seconds: float) -> None:
            nonlocal now
            now += seconds

        def send(*args: object, **_options: object) -> subprocess.CompletedProcess[bytes]:
            if now == 50:
                advance(2)
                return subprocess.CompletedProcess([], mac_linux.INNER_CONNECT_STATUS, b'', refusal.encode())
            armed = args[-2]
            assert isinstance(armed, mac_linux.ArmedGuestAttempt)
            advance(60 - now)
            diagnostic = mac_linux.run_start_line(armed.attempt) + '\n' + config_error + '\n'
            return subprocess.CompletedProcess([], 255, b'', diagnostic.encode())

        def cleanup(_settings: mac_linux.GuestSettings, _armed: mac_linux.ArmedGuestAttempt, *,
                    proof_deadline: float) -> mac_linux.GuestEndTransportPending:
            deadlines.append(proof_deadline)
            advance(proof_deadline - now)
            return mac_linux.GuestEndTransportPending('fixture cleanup transport failure')

        with (patch.object(mac_linux, 'read_settings', return_value=settings),
              patch.object(mac_linux, 'monotonic', lambda: now),
              patch.object(mac_linux, 'time', lambda: 1000 + now),
              patch.object(mac_linux, 'sleep', advance),
              patch.object(mac_linux, 'stream_guest_bundle', side_effect=send),
              patch.object(mac_linux, 'prove_guest_end', side_effect=cleanup),
              self.assertRaises(mac_linux.GuestEndUnproven) as failure):
            _ = self.route()
        self.assertIs(type(failure.exception), mac_linux.GuestEndUnproven)
        self.assertIn(config_error, ' '.join(failure.exception.__notes__))
        self.assertEqual(deadlines, [660.0])
        journal = self.root / 'target-state/mac-linux/end-proofs.jsonl'
        self.assertNotIn(b'"outage"', journal.read_bytes())

    def test_broken_pipe_before_acceptance_keeps_the_first_refusal_deadline(self) -> None:
        now = 50.0
        settings = replace(mac_linux.read_settings(conf.read(self.registry)), unreachable_wait_seconds=600)
        deadlines: list[float] = []

        def advance(seconds: float) -> None:
            nonlocal now
            now += seconds

        def send(*_args: object, **_options: object) -> subprocess.CompletedProcess[bytes]:
            if now == 50:
                advance(2)
                diagnostic = mac_linux.INNER_CONNECT_MARKER + '\nssh: connect to host guest port 22: Connection refused\n'
                return subprocess.CompletedProcess([], mac_linux.INNER_CONNECT_STATUS, b'', diagnostic.encode())
            advance(60 - now)
            return subprocess.CompletedProcess([], 255, b'', b'client_loop: send disconnect: Broken pipe\n')

        def cleanup(_settings: mac_linux.GuestSettings, _armed: mac_linux.ArmedGuestAttempt, *,
                    proof_deadline: float) -> mac_linux.GuestEndTransportPending:
            deadlines.append(proof_deadline)
            advance(proof_deadline - now)
            return mac_linux.GuestEndTransportPending('fixture cleanup transport failure')

        with (patch.object(mac_linux, 'read_settings', return_value=settings),
              patch.object(mac_linux, 'monotonic', lambda: now),
              patch.object(mac_linux, 'time', lambda: 1000 + now),
              patch.object(mac_linux, 'sleep', advance),
              patch.object(mac_linux, 'stream_guest_bundle', side_effect=send),
              patch.object(mac_linux, 'prove_guest_end', side_effect=cleanup)):
            result = self.route()
        self.assertIn('did not confirm the run ended within 600 seconds', self.not_started(result))
        self.assertEqual(deadlines, [652.0])

    def test_cleanup_timeout_keeps_the_ssh_configuration_error(self) -> None:
        now = time.monotonic() + 1
        settings = mac_linux.read_settings(conf.read(self.registry))
        real_ssh = mac_linux.run_guest_ssh
        config_error = b'/fixture/ssh_config: line 2: Bad configuration option: bad\n'
        broken_pipe = b'client_loop: send disconnect: Broken pipe\n'

        def disconnect(*args: object, **_options: object) -> subprocess.CompletedProcess[bytes]:
            armed, dispatch = args[-2:]
            assert isinstance(armed, mac_linux.ArmedGuestAttempt)
            assert isinstance(dispatch, mac_linux.GuestGateDispatch)
            dispatch.started = armed
            return subprocess.CompletedProcess([], 255, b'', broken_pipe)

        def timeout_cleanup(command: tuple[str, ...], timeout: float, *,
                            runner: mac_linux.GuestSshRunner | None = None) -> subprocess.CompletedProcess[str]:
            nonlocal now
            if 'prove_end ||' not in command[-1]:
                return real_ssh(command, timeout, runner=runner)
            now += timeout
            raise subprocess.TimeoutExpired(command, timeout, stderr=broken_pipe + config_error)

        with (patch.object(mac_linux, 'new_run_settings', return_value=settings),
              patch.object(mac_linux, 'monotonic', lambda: now),
              patch.object(mac_linux, 'stream_guest_bundle', side_effect=disconnect),
              patch.object(mac_linux, 'run_guest_ssh', side_effect=timeout_cleanup),
              self.assertRaises(mac_linux.GuestEndUnproven) as failure):
            _ = self.route()
        self.assertIs(type(failure.exception), mac_linux.GuestEndUnproven)
        self.assertIn(config_error.decode().strip(), ' '.join(failure.exception.__notes__))
        journal = self.root / 'target-state/mac-linux/end-proofs.jsonl'
        self.assertNotIn(b'"outage"', journal.read_bytes())

    def test_bad_reply_and_local_launch_failure_do_not_become_outages(self) -> None:
        now = 50.0

        def cleanup(_settings: mac_linux.GuestSettings, _armed: mac_linux.ArmedGuestAttempt, *,
                    proof_deadline: float) -> mac_linux.GuestEndTransportPending:
            nonlocal now
            now = proof_deadline
            return mac_linux.GuestEndTransportPending('fixture cleanup transport failure')

        for attempt, fault in enumerate(('malformed', 'local launch'), start=1):
            self.placed = replace(self.placed, attempt=f'{attempt:032x}')

            def send(*args: object, **_options: object) -> subprocess.CompletedProcess[bytes]:
                if fault == 'local launch':
                    raise OSError('fixture local launch failed')
                armed, dispatch = args[-2:]
                assert isinstance(armed, mac_linux.ArmedGuestAttempt)
                assert isinstance(dispatch, mac_linux.GuestGateDispatch)
                dispatch.started = armed
                return subprocess.CompletedProcess([], 0, b'{broken json}\n10\n', b'')

            with (self.subTest(fault=fault), patch.object(mac_linux, 'monotonic', lambda: now),
                  patch.object(mac_linux, 'stream_guest_bundle', side_effect=send),
                  patch.object(mac_linux, 'prove_guest_end', side_effect=cleanup),
                  self.assertRaises(mac_linux.GuestEndUnproven) as failure):
                _ = self.route()
            self.assertIs(type(failure.exception), mac_linux.GuestEndUnproven)
            self.assertIn('fixture local launch failed' if fault == 'local launch' else 'the guest reply is unusable',
                          ' '.join(failure.exception.__notes__))

        journal = self.root / 'target-state/mac-linux/end-proofs.jsonl'
        rows = [cast(dict[str, object], json.loads(line)) for line in journal.read_bytes().splitlines()]
        self.assertEqual([row['result'] for row in rows],
                         ['awaiting arm', 'unproven', 'awaiting arm', 'unproven'])
        self.assertTrue(all('outage' not in row for row in rows))

    def test_keepalive_and_end_proof_share_the_guest_outage_budget(self) -> None:
        clock = 50.0
        settings = replace(mac_linux.read_settings(conf.read(self.registry)), unreachable_wait_seconds=600)

        def silence(*args: object, **_options: object) -> subprocess.CompletedProcess[bytes]:
            nonlocal clock
            armed, dispatch = args[-2:]
            assert isinstance(armed, mac_linux.ArmedGuestAttempt)
            assert isinstance(dispatch, mac_linux.GuestGateDispatch)
            dispatch.started = armed
            clock += 600
            return subprocess.CompletedProcess([], 255, b'', b'Timeout, server fixture-guest not responding.\n')

        with (patch.object(mac_linux, 'read_settings', return_value=settings),
              patch.object(mac_linux, 'monotonic', lambda: clock),
              patch.object(mac_linux, 'time', lambda: 1000 + clock),
              patch.object(mac_linux, 'stream_guest_bundle', side_effect=silence),
              patch.object(mac_linux, 'prove_guest_end') as proof,
              self.assertRaises(mac_linux.GuestOutage) as lost):
            _ = self.route()
        self.assertEqual((clock, lost.exception.outage_since), (650.0, 1050.0))
        proof.assert_not_called()

        journal = self.root / 'target-state/mac-linux/end-proofs.jsonl'
        last = cast(dict[str, object], json.loads(journal.read_bytes().splitlines()[-1]))
        self.assertEqual(last['result'], 'unproven')
        self.assertEqual((last['outage'], last['outage_since']), ('GUEST_END_UNPROVEN', 1050.0))
        paths = claim_state.state_paths('mac')
        held, = claim_state.read_claims(paths)
        fence, = claim_state.read_lost_mac_fences(paths)
        self.assertEqual(held.record['claim_id'], last['claim'])
        self.assertEqual(held.record, fence.record)
        self.assertEqual(lost.exception.saved_claim, claim_state.claim_identity(held.record))
        self.assertFalse(claim_state.claim_owner_ended(held.record))

        with (patch.object(mac_test, 'start_claim_watcher'),
              self.assertRaisesRegex(mac_run.MacRunRefused, 'is busy')):
            with mac_run.held(self.repo, 'mac', SuiteMode.GATE, GATE_JOB_NOT_RECORDED):
                self.fail('A second claim replaced the live owner')
        self.assertEqual(claim_state.read_claims(paths), (held,))
        self.assertEqual(claim_state.read_lost_mac_fences(paths), (fence,))

        original_journal = journal.read_bytes()
        with patch.object(process_start, 'process_start', return_value=process_start.Started('next-owner')):
            with mac_run.held(self.repo, 'mac', SuiteMode.GATE, GATE_JOB_NOT_RECORDED) as new_claim:
                replacement, = claim_state.read_claims(paths)
                self.assertEqual(claim_state.claim_identity(replacement.record), new_claim)
                self.assertNotEqual(new_claim, claim_state.claim_identity(held.record))
                self.assertEqual(claim_state.read_lost_mac_fences(paths), ())
        self.assertEqual(claim_state.read_claims(paths), ())
        self.assertEqual(journal.read_bytes(), original_journal)

    def test_guest_failed_fence_save_prevents_outage_publication(self) -> None:
        now = 0.0
        settings = replace(mac_linux.read_settings(conf.read(self.registry)), unreachable_wait_seconds=600)

        def silence(*args: object, **_options: object) -> subprocess.CompletedProcess[bytes]:
            nonlocal now
            armed, dispatch = args[-2:]
            assert isinstance(armed, mac_linux.ArmedGuestAttempt)
            assert isinstance(dispatch, mac_linux.GuestGateDispatch)
            dispatch.started = armed
            now += 600
            return subprocess.CompletedProcess([], 255, b'', b'Timeout, server fixture-guest not responding.\n')

        with (patch.object(mac_linux, 'read_settings', return_value=settings),
              patch.object(mac_linux, 'monotonic', lambda: now),
              patch.object(mac_linux, 'stream_guest_bundle', side_effect=silence),
              patch.object(claim_state, 'save_lost_mac_fence', return_value=False) as save,
              self.assertRaises(mac_linux.GuestEndSaveFailed) as failure):
            _ = self.route()
        save.assert_called_once()
        self.assertIn('Cannot save the exact lost Mac Linux claim', failure.exception.__notes__)
        journal = self.root / 'target-state/mac-linux/end-proofs.jsonl'
        last = cast(dict[str, object], json.loads(journal.read_bytes().splitlines()[-1]))
        self.assertEqual(last['result'], 'unproven')
        self.assertNotIn('outage', last)
        paths = claim_state.state_paths('mac')
        held, = claim_state.read_claims(paths)
        self.assertEqual(held.record['claim_id'], last['claim'])
        self.assertEqual(claim_state.read_lost_mac_fences(paths), ())

    def test_guest_failed_end_record_keeps_the_claim_and_fence_after_owner_exit(self) -> None:
        self.fail_guest_end_record_sync()
        paths = claim_state.state_paths('mac')
        held, = claim_state.read_claims(paths)
        fence, = claim_state.read_lost_mac_fences(paths)
        self.assertEqual(fence.record, held.record)
        owner = claim_state.ClaimProcessOwner(held.record['pid'], held.record['proc_start'])
        identity = claim_state.claim_identity(held.record)
        with (patch.object(process_start, 'process_start', return_value=process_start.Gone()),
              claim_state.locked(paths.lock)):
            self.assertTrue(claim_state.claim_owner_ended(held.record))
            claim_state.recover_lost_mac_retirement(paths)
            self.assertEqual(mac_test.live_claims(paths), (held,))
        self.assertFalse(claim_state.retire_lost_mac_claim(paths, identity, owner))
        self.assertEqual(claim_state.read_claims(paths), (held,))
        self.assertEqual(claim_state.read_lost_mac_fences(paths), (fence,))

    def test_later_exact_guest_end_proof_clears_a_pending_fence_for_the_next_claim(self) -> None:
        paths = claim_state.state_paths('mac')
        journal = self.root / 'target-state/mac-linux/end-proofs.jsonl'

        def assert_busy() -> None:
            with self.assertRaisesRegex(mac_run.MacRunRefused, 'is busy'):
                with mac_run.held(self.repo, 'mac', SuiteMode.GATE, GATE_JOB_NOT_RECORDED):
                    self.fail('The next claim succeeded before the exact proof arrived.')

        for attempt, legacy in ((16, False), (17, True)):
            with self.subTest(legacy=legacy):
                self.placed = replace(self.placed, attempt=f'{attempt:032x}')
                self.fail_guest_end_record_sync()
                held, = claim_state.read_claims(paths)
                identity = claim_state.claim_identity(held.record)
                published = claim_state.lost_mac_fence_path(paths, identity, held.path.name)
                published_before_proof = published.exists()
                if legacy:
                    _ = published.write_text(json.dumps(held.record) + '\n')
                    _ = published.with_suffix('.guest-end-pending').write_text('')
                fence, = claim_state.read_lost_mac_fences(paths)
                key = execution_identity.attempt_key(self.placed.episode, self.placed.attempt)
                wrong_attempt = execution_identity.attempt_key(self.placed.episode, f'{attempt + 1000:032x}')
                with (patch.object(process_start, 'process_start', return_value=process_start.Started('next-owner')),
                      patch.object(mac_test, 'start_claim_watcher')):
                    assert_busy()
                    with journal.open('a') as stream:
                        self.assertNotEqual(wrong_attempt, key)
                        _ = stream.write(json.dumps({'attempt': wrong_attempt, 'claim': identity.claim_id,
                            'result': 'proven', 'detail': 'Unrelated proof', 'written_at': time.time()}) + '\n')
                        stream.flush()
                        os.fsync(stream.fileno())
                    assert_busy()
                    with patch.object(mac_linux, 'prove_kept_guest_end', return_value=mac_linux.GuestEndProven()) as prove:
                        mac_linux.reconcile_guest_end(self.placed.episode, attempt)
                    prove.assert_called_once()
                    self.assertEqual(claim_state.read_claims(paths), (held,))
                    self.assertEqual(claim_state.read_lost_mac_fences(paths), (fence,))
                    with mac_run.held(self.repo, 'mac', SuiteMode.GATE, GATE_JOB_NOT_RECORDED) as replacement:
                        self.assertNotEqual(replacement, identity)
                        current, = claim_state.read_claims(paths)
                        self.assertEqual(claim_state.claim_identity(current.record), replacement)
                        self.assertEqual(claim_state.read_lost_mac_fences(paths), ())
                self.assertFalse(published_before_proof)

    def test_legacy_full_bundle_fence_requires_an_exact_retry_link_and_end_proof(self) -> None:
        self.placed = replace(self.placed, attempt=f'{18:032x}')
        (self.repo / 'scripts/fixture/test_added.py').touch()
        with patch.dict(os.environ, {'FIXTURE_PROBED_MAIN': self.git('rev-parse', 'origin/main')}):
            self.fail_guest_end_record_sync(full_bundle_retry=True)
        paths = claim_state.state_paths('mac')
        held, = claim_state.read_claims(paths)
        local = claim_state.claim_identity(held.record)
        published = claim_state.lost_mac_fence_path(paths, local, held.path.name)
        _ = published.write_text(json.dumps(held.record) + '\n')
        pending = published.with_suffix('.guest-end-pending')
        _ = pending.write_text('')

        journal = target_config.mac_linux_end_proof_journal()
        original = journal.read_bytes()
        launch, retry = [cast(dict[str, object], json.loads(line)) for line in original.splitlines()]
        self.assertEqual(launch['result'], 'awaiting arm')
        self.assertEqual(retry['result'], 'unproven')
        self.assertEqual(launch['claim'], retry['claim'])
        self.assertNotEqual(launch['claim'], local.claim_id)
        proof = {**retry, 'result': 'proven'}
        _ = proof.pop('armed')
        wrong_owner = {**launch, 'holder': {'pid': held.record['pid'], 'start': 'unrelated-owner'}}
        wrong_retry = {**retry, 'armed': {'attempt': claim_state.placed_guest_attempt(str(launch['attempt']))}}
        other_attempt = execution_identity.attempt_key(self.placed.episode, f'{19:032x}')
        other_retry = {**retry, 'attempt': other_attempt,
                       'armed': {'attempt': claim_state.placed_guest_attempt(other_attempt)
                                 + mac_linux.FULL_BUNDLE_RETRY_SUFFIX}}

        with (patch.object(process_start, 'process_start', return_value=process_start.Started('next-owner')),
              patch.object(mac_test, 'start_claim_watcher')):
            for rows in ((retry, proof), (wrong_owner, retry, proof), (launch, wrong_retry, proof),
                         (launch, proof, retry),
                         (launch, retry, {**proof, 'attempt': other_attempt}),
                         (launch, retry, proof, {**launch, 'attempt': other_attempt}, other_retry)):
                with self.subTest(rows=rows):
                    _ = journal.write_text(''.join(json.dumps(row) + '\n' for row in rows))
                    with self.assertRaisesRegex(mac_run.MacRunRefused, 'is busy'):
                        with mac_run.held(self.repo, 'mac', SuiteMode.GATE, GATE_JOB_NOT_RECORDED):
                            self.fail('The claim succeeded without an exact retry link and proof.')

            _ = journal.write_bytes(original)
            with patch.object(mac_linux, 'prove_kept_guest_end', return_value=mac_linux.GuestEndProven()) as prove:
                mac_linux.reconcile_guest_end(self.placed.episode, 18)
            prove.assert_called_once()
            with mac_run.held(self.repo, 'mac', SuiteMode.GATE, GATE_JOB_NOT_RECORDED) as replacement:
                self.assertNotEqual(replacement, local)
                self.assertEqual(claim_state.read_lost_mac_fences(paths), ())
            self.assertFalse(published.exists())
            self.assertFalse(pending.exists())

    def test_proof_received_at_the_deadline_refuses(self) -> None:
        started = time.monotonic() + 1
        now = started

        def late_proof(_settings: mac_linux.GuestSettings, _armed: mac_linux.ArmedGuestAttempt, *,
                       proof_deadline: float) -> mac_linux.GuestEndProven:
            nonlocal now
            self.assertEqual(proof_deadline, started + 20)
            now = proof_deadline
            return mac_linux.GuestEndProven()

        with (patch.object(mac_linux, 'monotonic', lambda: now),
              patch.object(mac_linux, 'prove_guest_end', late_proof),
              self.assertRaisesRegex(mac_linux.GuestEndUnproven, 'guest unreachable: fixture-guest')):
            _ = self.route('lost-confirmed-reply')

    def test_cleanup_error_timeout_or_unexpected_reply_is_pending(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        armed = mac_linux.arm_guest(settings, 'reachable-fixture')
        for status, output in ((1, ''), (0, 'mac-linux guest shell answered\nunexpected')):
            with (self.subTest(status=status),
                  patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], status, output, ''))):
                proof = mac_linux.prove_guest_end(settings, armed)
                self.assertIsInstance(proof, mac_linux.GuestEndPending)

        with patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('ssh', 1)):
            self.assertIsInstance(mac_linux.prove_guest_end(settings, armed), mac_linux.GuestEndPending)

    def test_each_guest_ssh_hop_waits_the_unreachable_wait_for_a_keepalive_answer(self) -> None:
        # A busy Mac can be silent for more than 30 s, so each hop waits the unreachable wait of 600 s.
        settings = mac_linux.GuestSettings(('fixture-mac', 'fixture-guest'), 'gate-runner', 4, 1800, 600,
                                           connect_attempt_limit=3)
        command = settings.command('true')
        alive = ['-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=40']
        mac_hop = list(command[:-2])
        inner = next(line for line in command[-1].splitlines() if line.startswith('LC_ALL=C ssh -E'))
        guest_hop = shlex.split(inner.split(" fixture-guest ", 1)[0])
        guest_hop = guest_hop[:guest_hop.index('-l')]
        self.assertEqual(command[-2], 'fixture-mac')
        for hop in (mac_hop, guest_hop):
            # ssh uses the first value of an option, so each hop names each keepalive option once.
            self.assertEqual(hop[-4:], alive)
            self.assertEqual([word for word in hop if word.startswith('ServerAlive')], alive[1::2])

    def test_kept_guest_end_banner_timeout_starts_backoff(self) -> None:
        settings = mac_linux.read_settings(conf.read(self.registry))
        armed = mac_linux.ArmedGuestAttempt('kept-attempt', 'f' * 32, 'boot-id', 10, settings.guest_user, '/fixture')
        diagnostic = 'Connection timed out during banner exchange\nConnection to fixture-mac port 22 timed out'
        failed = subprocess.CompletedProcess(['ssh'], 255, '', diagnostic + '\n')
        with patch.object(mac_linux, 'run_guest_ssh', return_value=failed) as ssh:
            self.assertEqual(mac_linux.prove_kept_guest_end(armed), mac_linux.GuestEndPending(diagnostic))
            self.assertIs(eligibility.read_backoff(time.time(), mac_linux.TARGET), eligibility.ACTIVE_BACKOFF)
            self.assertEqual(mac_linux.prove_kept_guest_end(armed),
                             mac_linux.GuestEndPending('guest unreachable during retry backoff'))
            ssh.assert_called_once()

    def test_kept_guest_end_proof_refuses_unreadable_settings(self) -> None:
        settings_user = mac_linux.read_settings(conf.read(self.registry)).guest_user
        settings = self.registry.with_name('mac_linux.conf')
        settings.unlink()
        settings.mkdir()
        armed = mac_linux.ArmedGuestAttempt('kept-attempt', 'f' * 32, 'boot-id', 10, settings_user, '/fixture/checkout')
        proof = mac_linux.prove_kept_guest_end(armed)
        assert isinstance(proof, mac_linux.GuestEndPending), proof
        self.assertIn(str(settings), proof.detail)
        self.assertIn('Is a directory', proof.detail)
        self.assert_guest_clean()

    def test_managed_guest_launch_saves_the_mac_and_process_for_the_recorded_machine(self) -> None:
        machine = 'f' * 32
        mac_uuid = '12345678-1234-1234-1234-123456789abc'
        process = '42 Tue Dec 3 12:00:00 2024'
        settings = replace(mac_linux.read_settings(conf.read(self.registry)), ssh_hops=('mac', 'linux-guest'),
                           checkout_identity=mac_linux.GuestCheckoutIdentity(machine, '/fixture'))
        journal = target_config.mac_linux_end_proof_journal()
        claim = claim_state.ClaimIdentity('fixture-claim', self.placed.episode, self.placed.attempt)
        reply = subprocess.CompletedProcess(['ssh'], 0, f'managed guest {mac_uuid.upper()} {machine} {process}\n', '')
        with (patch.object(mac_linux, 'run_guest_ssh', return_value=reply) as ssh,
              patch.object(process_start, 'process_start', return_value=process_start.Started('123'))):
            launch = mac_linux._record_guest_launch(self.placed, claim, settings)  # pyright: ignore[reportPrivateUsage]
        ssh.assert_called_once()
        self.assertEqual(launch.retirement_evidence, mac_linux.ManagedGuest(mac_uuid, mac_linux.ManagedGuestProcess(process)))
        row = cast(dict[str, object], json.loads(journal.read_bytes()))
        self.assertEqual(row['mac_hardware_uuid'], mac_uuid)
        self.assertEqual(row['managed_process'], process)

    def test_replacement_guest_requires_the_mac_manager_to_prove_retirement(self) -> None:
        mac_uuid = '12345678-1234-1234-1234-123456789abc'
        other_mac = '87654321-1234-1234-1234-123456789abc'
        start = 'Tue Dec 3 12:00:00 2024'
        fields: dict[str, str] = {'mac_hardware_uuid': mac_uuid, 'managed_process': f'42 {start}'}
        for armed in (True, False):
            for reason, pid, machine, observed_mac, old_present, retired in (
                    ('machine ID changed in the same VM', 42, 'e' * 32, mac_uuid, False, False),
                    ('replacement has the original machine ID', 43, 'f' * 32, mac_uuid, False, False),
                    ('original process still exists', 43, 'e' * 32, mac_uuid, True, False),
                    ('the SSH alias reaches a different Mac', 43, 'e' * 32, other_mac, False, False),
                    ('replacement with a different machine ID', 43, 'e' * 32, mac_uuid, False, True)):
                with self.subTest(armed=armed, reason=reason):
                    processes = f'10 1 {start} manager\n'
                    processes += self.managed_qemu(pid, 10, start)
                    if old_present:
                        processes += f'42 1 {start} /bin/other-command\n'
                    self.check_guest_retirement(fields, processes, machine, observed_mac, armed=armed, retired=retired)

    def test_replacement_guest_keeps_the_slot_without_saved_retirement_evidence(self) -> None:
        mac_uuid = '12345678-1234-1234-1234-123456789abc'
        start = 'Tue Dec 3 11:59:59 2024'
        processes = f'10 1 {start} manager\n' + self.managed_qemu(43, 10, start)
        for armed in (True, False):
            for fields, missing in (
                    ({}, 'Mac identity'),
                    ({'managed_process': f'42 {start}'}, 'Mac identity'),
                    ({'mac_hardware_uuid': mac_uuid}, 'QEMU process identity'),
                    ({'mac_hardware_uuid': mac_uuid, 'managed_process': 'invalid'}, 'QEMU process identity')):
                with self.subTest(armed=armed, fields=fields):
                    self.check_guest_retirement(fields, processes, 'e' * 32, mac_uuid, armed=armed,
                                                retired=False, missing=missing,
                                                checks_manager='mac_hardware_uuid' in fields and 'managed_process' not in fields)

    def test_replacement_guest_warns_once_with_an_old_attempt_marker(self) -> None:
        mac_uuid = '12345678-1234-1234-1234-123456789abc'
        self.check_guest_retirement({'mac_hardware_uuid': mac_uuid}, '', 'e' * 32, mac_uuid,
                                    armed=True, retired=False, missing='QEMU process identity',
                                    checks_manager=True, old_warning=True)

    def test_legacy_guest_retirement_requires_one_managed_qemu_newer_than_the_arm_row(self) -> None:
        mac_uuid = '12345678-1234-1234-1234-123456789abc'
        before = 'Tue Dec 3 11:59:59 2024'
        after = 'Tue Dec 3 12:00:01 2024'
        replacement = self.managed_qemu(43, 10, after)
        for armed in (True, False):
            for reason, processes, retired in (
                    ('one newer process', replacement, True),
                    ('older process', self.managed_qemu(43, 10, before), False),
                    ('two processes', replacement + self.managed_qemu(44, 10, before), False),
                    ('unreadable start', self.managed_qemu(43, 10, 'Tue Dec 3 12:99:00 2024'), False),
                    ('process outside launchd job', self.managed_qemu(43, 1, after), False)):
                with self.subTest(armed=armed, reason=reason):
                    self.check_guest_retirement({'mac_hardware_uuid': mac_uuid}, f'10 1 {before} manager\n' + processes,
                                                'e' * 32, mac_uuid, armed=armed, retired=retired)

    def test_legacy_guest_retirement_requires_a_mac_uuid_saved_for_the_attempt(self) -> None:
        mac_uuid = '12345678-1234-1234-1234-123456789abc'
        other_mac = '87654321-1234-1234-1234-123456789abc'
        start = 'Tue Dec 3 12:00:01 2024'
        processes = f'10 1 {start} manager\n' + self.managed_qemu(43, 10, start)
        for armed in (True, False):
            for known_macs, observed, retired in (
                    ((), mac_uuid, False),
                    (((mac_uuid, 'other-route'),), mac_uuid, False),
                    (((mac_uuid, 'mac'),), other_mac, False),
                    (((mac_uuid, 'mac'), (other_mac, 'mac')), mac_uuid, False),
                    (((mac_uuid, 'mac'),), mac_uuid, False)):
                with self.subTest(armed=armed, known_macs=known_macs, observed=observed):
                    self.check_guest_retirement({}, processes, 'e' * 32, observed,
                                                armed=armed, retired=retired, known_macs=known_macs)

    def test_legacy_guest_launch_has_an_explicit_mac_identity_state(self) -> None:
        mac_uuid = '12345678-1234-1234-1234-123456789abc'
        for fields, expected in (({}, mac_linux.LegacyMacIdentityUnknown()),
                                 ({'mac_hardware_uuid': mac_uuid}, mac_linux.LegacyMacIdentityKnown(mac_uuid))):
            with self.subTest(fields=fields):
                self.check_guest_retirement(fields, '', 'e' * 32, mac_uuid, armed=False, retired=False)
                row = cast(dict[str, str], json.loads(target_config.mac_linux_end_proof_journal().read_text()))
                attempt = int(row['attempt'][-32:], 16)
                launch = mac_linux._read_guest_end(self.placed.episode, attempt)  # pyright: ignore[reportPrivateUsage]
                assert isinstance(launch, mac_linux.GuestLaunchRecovery)
                evidence = launch.retirement_evidence
                assert isinstance(evidence, mac_linux.LegacyGuestRetirement)
                self.assertEqual(evidence.mac_identity, expected)

    def test_impossible_qemu_start_keeps_the_guest_slot_held(self) -> None:
        mac_uuid = '12345678-1234-1234-1234-123456789abc'
        start = 'Tue Dec 3 12:00:01 2024'
        processes = f'10 1 {start} manager\n' + self.managed_qemu(42, 10, start)
        for invalid in ('Tue Dec 3 99:00:00 2024', 'Tue Dec 3 12:99:00 2024',
                        'Tue Dec 3 12:00:99 2024', 'Tue Nov 31 12:00:00 2024'):
            with self.subTest(start=invalid):
                fields = {'mac_hardware_uuid': mac_uuid, 'managed_process': f'42 {invalid}'}
                self.check_guest_retirement(fields, processes, 'e' * 32, mac_uuid, armed=True,
                                            retired=False, missing='QEMU process identity')

    def test_replacement_guest_checks_the_current_manager_and_process(self) -> None:
        mac_uuid = '12345678-1234-1234-1234-123456789abc'
        old_start = 'Tue Dec 3 11:59:59 2024'
        later_start = 'Tue Dec 3 12:00:01 2024'
        fields = {'mac_hardware_uuid': mac_uuid, 'managed_process': f'42 {old_start}'}
        for reason, processes in (
                ('two QEMU processes', self.managed_qemu(43, 10, later_start) + self.managed_qemu(44, 10, old_start)),
                ('QEMU outside launchd job', self.managed_qemu(43, 1, later_start))):
            with self.subTest(reason=reason):
                self.check_guest_retirement(fields, f'10 1 {old_start} manager\n' + processes, 'e' * 32,
                                            mac_uuid, armed=True, retired=False)

    def test_rows_23_27_guest_checks_hidden_cargo_target_alias_after_reset(self) -> None:
        self.assertIsInstance(self.route(), GateRun)
        main = self.guest_home / '.claude'
        old_bootstrap = main / mac_linux.BOOTSTRAP_DIR / 'old-data'
        old_bootstrap.parent.mkdir()
        _ = old_bootstrap.write_text('Keep the earlier bootstrap.')
        checkout = self.guest_home / 'build/claude/mac-linux'
        hidden = Path(self.enterContext(tempfile.TemporaryDirectory(dir='/dev/shm')))
        alias = hidden / 'cargo-target'
        alias.symlink_to(checkout, target_is_directory=True)
        _ = (self.repo / 'history.txt').write_text('The incoming source.\n')
        _ = self.git('commit', '-qam', 'change the incoming source')
        _ = self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')

        with patch.dict(os.environ, {'CARGO_TARGET_DIR': str(alias)}):
            result = self.route()

        self.assertIn(f'inside a Cargo target directory ({checkout})', self.not_started(result))
        self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD'), self.git('rev-parse', 'HEAD'))
        self.assertFalse((main / mac_linux.BOOTSTRAP_DIR).exists())

    def test_rows_23_27_guest_checks_the_repository_from_an_included_git_rewrite(self) -> None:
        self.assertIsInstance(self.route(), GateRun)
        main = self.guest_home / '.claude'
        old_head = self.git_at(main, 'rev-parse', 'HEAD')
        head_target = self.git_at(main, 'symbolic-ref', 'HEAD')
        old_url = 'https://example.test/previous/claude_commands.git'
        _ = self.git_at(main, 'config', 'remote.origin.url', old_url)
        old_bootstrap = main / mac_linux.BOOTSTRAP_DIR / 'old-data'
        old_bootstrap.parent.mkdir()
        _ = old_bootstrap.write_text('Keep the earlier bootstrap.')
        shared = Path(self.enterContext(tempfile.TemporaryDirectory(dir='/dev/shm')))
        config = shared / 'rewrite.gitconfig'
        _ = self.git_at(shared, 'config', '--file', str(config),
                        'url.https://example.test/rewritten.git.insteadOf', 'https://example.test/claude_commands.git')
        _ = self.git_at(shared, 'config', '--file', str(config), '--add',
                        'url.https://example.test/rewritten.git.insteadOf', old_url)
        _ = self.git_at(main, 'config', '--add', 'include.path', str(config))
        self.assertEqual(self.git_at(main, 'remote', 'get-url', 'origin'), 'https://example.test/rewritten.git')
        checkout = self.guest_home / 'build/rewritten/mac-linux'
        _ = (self.repo / 'history.txt').write_text('The incoming source.\n')
        _ = self.git('commit', '-qam', 'change the incoming source')
        _ = self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')

        with patch.dict(os.environ, {'CARGO_TARGET_DIR': str(checkout)}):
            result = self.route()

        self.assertIn('The guest Git configuration contains an include: local', self.not_started(result))
        self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD'), old_head)
        self.assertEqual(self.git_at(main, 'symbolic-ref', 'HEAD'), head_target)
        self.assertEqual(self.git_at(main, 'rev-parse', 'refs/heads/main'), old_head)
        self.assertEqual(self.git_at(main, 'config', '--local', 'remote.origin.url'), old_url)
        self.assertEqual(self.git_at(main, 'rev-parse', 'origin/main'), old_head)
        self.assertFalse(old_bootstrap.parent.exists())


@final
class GuestTypeCheckerTest(unittest.TestCase):
    launcher: Path = Path()

    @override
    def setUp(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        uv = folder / 'uv'
        _ = uv.write_text('#!/bin/sh\n', encoding='utf-8')
        uv.chmod(0o755)
        environment = {key: value for key, value in os.environ.items() if key != 'GATE_BASEDPYRIGHT'}
        _ = cast(object, self.enterContext(patch.dict(os.environ, {**environment, 'GATE_UV': str(uv)}, clear=True)))
        self.launcher = folder / 'basedpyright'

    def test_the_installed_launcher_runs_the_type_check(self) -> None:
        with patch.object(gate, 'install_type_checker', return_value=self.launcher) as install:
            mac_linux.install_guest_type_checker('basedpyright==1.39.10')
        install.assert_called_once_with('basedpyright==1.39.10')
        self.assertEqual(os.environ['GATE_BASEDPYRIGHT'], str(self.launcher))

    def test_a_failed_install_or_no_version_refuses_the_run(self) -> None:
        with patch.object(gate, 'install_type_checker', return_value='uv exited 2') as install:
            with self.assertRaisesRegex(mac_linux.GuestUnavailable,
                                        r'^The guest cannot install basedpyright==1\.39\.10: uv exited 2$'):
                mac_linux.install_guest_type_checker('basedpyright==1.39.10')
            with self.assertRaisesRegex(mac_linux.GuestUnavailable, '^The gate request names no basedpyright version'):
                mac_linux.install_guest_type_checker('')
        install.assert_called_once_with('basedpyright==1.39.10')
        self.assertNotIn('GATE_BASEDPYRIGHT', os.environ)


if __name__ == '__main__':
    _ = unittest.main()
