"""Test the gate fork waiter and the fork server protocol without systemd units."""

import contextlib
import io
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from scripts.aws_target import cloud_gate, gate_fork_server, gate_fork_waiter
from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.waiter_memory_test_support import assert_waiter_memory, sampled
from scripts.production import duty_alert


class ExecCalled(Exception):
    pass


class WaiterTests(unittest.TestCase):
    def status_after(self, data: bytes) -> int | None:
        reader, writer = os.pipe()
        _ = os.write(writer, data)
        os.close(writer)
        try:
            return gate_fork_waiter.wait_for_controller(reader)
        finally:
            os.close(reader)

    def test_status_reads_the_exit_code_after_the_start_byte(self) -> None:
        self.assertEqual(self.status_after(gate_fork_waiter.STARTED + bytes([3])), 3)
        self.assertEqual(self.status_after(gate_fork_waiter.STARTED + bytes([0])), 0)

    def test_a_controller_that_ends_after_start_with_no_code_fails(self) -> None:
        self.assertEqual(self.status_after(gate_fork_waiter.STARTED), 1)

    def test_a_controller_that_ends_before_start_reports_no_status(self) -> None:
        self.assertIsNone(self.status_after(b''))

    def test_with_no_server_the_unit_runs_the_controller_itself_and_says_so(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'absent.sock'
            calls: list[list[str]] = []

            def execv(_program: str, argv: list[str]) -> None:
                calls.append(argv)
                raise ExecCalled

            error = io.StringIO()
            with (mock.patch.object(gate_fork_waiter, 'socket_path', return_value=path),
                  mock.patch.object(gate_fork_waiter, 'start_server') as start,
                  mock.patch.object(os, 'execv', execv),
                  mock.patch('sys.argv', ['waiter', '--memory-max-mib', '256', gate_fork_server.CONTROLLER_MODULE,
                                          '--worker', 'run']),
                  contextlib.redirect_stderr(error), self.assertRaises(ExecCalled)):
                _ = gate_fork_waiter.main()
        start.assert_called_once()
        self.assertEqual(calls[0][1:], ['-m', gate_fork_server.CONTROLLER_MODULE, '--worker', 'run'])
        self.assertEqual(error.getvalue(), 'Cloud gate fork server did not start the controller; the unit runs '
                         + gate_fork_server.CONTROLLER_MODULE + ' itself.\n')


class ShellWaitTests(unittest.TestCase):
    """gate_fork_wait.sh keeps the status rules of wait_for_controller, in bash (List 2710)."""

    def start_wait(self, folder: Path, reader: int) -> subprocess.Popen[str]:
        python = folder / 'python'
        _ = python.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$(dirname "$0")/ran"\nexit 7\n')
        python.chmod(0o700)
        return subprocess.Popen(['bash', str(gate_fork_waiter.WAIT_SCRIPT), str(reader), str(python),
                                 gate_fork_server.CONTROLLER_MODULE, '--worker', 'run'],
                                pass_fds=(reader,), stderr=subprocess.PIPE, text=True)

    def shell_status(self, data: bytes) -> tuple[int, str, Path]:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        reader, writer = os.pipe()
        try:
            with self.start_wait(folder, reader) as wait:
                _ = os.write(writer, data)
                os.close(writer)
                writer = -1
                _, errors = wait.communicate(timeout=TEST_HANG_GUARD_SECS)
        finally:
            os.close(reader)
            if writer >= 0:
                os.close(writer)
        return wait.returncode, errors, folder / 'ran'

    def test_the_shell_reads_the_exit_code_after_the_start_byte(self) -> None:
        for code in (0, 3, 10, 92, 255):
            with self.subTest(code=code):
                status, errors, ran = self.shell_status(gate_fork_waiter.STARTED + bytes([code]))
                self.assertEqual((status, errors, ran.exists()), (code, '', False))

    def test_the_shell_gives_1_after_a_start_with_no_code(self) -> None:
        status, errors, ran = self.shell_status(gate_fork_waiter.STARTED)
        self.assertEqual((status, errors, ran.exists()), (1, '', False))

    def test_the_shell_runs_the_controller_itself_when_it_ended_before_start(self) -> None:
        status, errors, ran = self.shell_status(b'')
        self.assertEqual(status, 7)
        self.assertEqual(ran.read_text().splitlines(), ['-m', gate_fork_server.CONTROLLER_MODULE, '--worker', 'run'])
        self.assertEqual(errors, 'Cloud gate fork server did not start the controller; the unit runs '
                         + gate_fork_server.CONTROLLER_MODULE + ' itself.\n')

    @unittest.skipUnless(sys.platform == 'linux', 'requires Linux memory accounting')
    def test_the_shell_wait_keeps_to_the_wait_memory_limit(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            reader, writer = os.pipe()
            try:
                with self.start_wait(Path(folder), reader) as wait:
                    with sampled(wait.pid) as peak:
                        _ = os.write(writer, gate_fork_waiter.STARTED)
                        time.sleep(0.5)
                        _ = os.write(writer, bytes([5]))
                        _, errors = wait.communicate(timeout=TEST_HANG_GUARD_SECS)
            finally:
                os.close(reader)
                os.close(writer)
            self.assertEqual((wait.returncode, errors), (5, ''))
            assert_waiter_memory(self, peak, 'gate_fork_wait.sh')

    def test_an_accepted_request_replaces_the_waiter_with_the_shell_wait(self) -> None:
        calls: list[list[str]] = []

        def execvp(_program: str, argv: list[str]) -> None:
            calls.append(argv)
            raise ExecCalled

        with (mock.patch.object(gate_fork_waiter, 'connect', return_value=mock.Mock()),
              mock.patch.object(gate_fork_waiter, 'hand_over', return_value=True),
              mock.patch('signal.signal'),
              mock.patch.object(os, 'execvp', execvp),
              mock.patch('sys.argv', ['waiter', '--memory-max-mib', '256', gate_fork_server.CONTROLLER_MODULE,
                                      '--worker', 'run']),
              self.assertRaises(ExecCalled)):
            _ = gate_fork_waiter.main()
        argv, = calls
        self.assertEqual(argv[:2], ['bash', str(gate_fork_waiter.WAIT_SCRIPT)])
        self.assertEqual(argv[3:], [sys.executable, gate_fork_server.CONTROLLER_MODULE, '--worker', 'run'])
        os.close(int(argv[2]))


class ProtocolTests(unittest.TestCase):
    def test_the_server_reads_the_request_and_the_four_descriptors(self) -> None:
        client, server = socket.socketpair()
        reader, writer = os.pipe()
        accepted: list[bool] = []
        sender = threading.Thread(target=lambda: accepted.append(gate_fork_waiter.hand_over(
            client, gate_fork_server.CONTROLLER_MODULE, ['--worker', 'run'], writer)))
        sender.start()
        try:
            request, descriptors = gate_fork_server.read_request(server)
            self.assertEqual(request['module'], gate_fork_server.CONTROLLER_MODULE)
            self.assertEqual(request['arguments'], ['--worker', 'run'])
            self.assertEqual(request['folder'], os.getcwd())
            self.assertEqual(request['environment'], dict(os.environ))
            mask = os.umask(0o077)
            _ = os.umask(mask)
            self.assertEqual(request['umask'], mask)
            self.assertEqual(len(descriptors), 4)
            _ = os.write(descriptors[3], gate_fork_waiter.STARTED)
            for descriptor in descriptors:
                os.close(descriptor)
            server.sendall(b'1')
            sender.join(5)
            self.assertEqual(accepted, [True])
            self.assertEqual(os.read(reader, 1), gate_fork_waiter.STARTED)
        finally:
            server.close()
            os.close(reader)
            os.close(writer)

    def test_a_server_that_closes_without_an_answer_refuses_the_request(self) -> None:
        client, server = socket.socketpair()
        reader, writer = os.pipe()
        server.close()
        try:
            self.assertFalse(gate_fork_waiter.hand_over(client, gate_fork_server.CONTROLLER_MODULE, [], writer))
        finally:
            os.close(reader)
            os.close(writer)


class ServerTests(unittest.TestCase):
    def test_the_server_imports_no_gate_runner_and_no_staff_code(self) -> None:
        """List 2697: each waiting AWS run keeps the memory of the code that its server imports."""
        program = ('import sys; import scripts.aws_target.gate_fork_server; '
                   + "print([name for name in ('scripts.production.gate', 'scripts.production.staff') if name in sys.modules])")
        loaded = subprocess.run([sys.executable, '-c', program], cwd=Path(__file__).resolve().parents[2],
                                capture_output=True, text=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(loaded.stdout.strip(), '[]')

    def test_the_child_joins_the_cgroup_v2_path_of_the_run_unit(self) -> None:
        text = '0::/user.slice/user-1000.slice/user@1000.service/app.slice/cloud-gate-run.service\n'
        self.assertEqual(gate_fork_server.cgroup_path(text), Path(
            '/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/cloud-gate-run.service'))
        with self.assertRaises(ValueError):
            _ = gate_fork_server.cgroup_path('1:name=systemd:/\n')

    def serve_requests(self, count: int, child_seconds: float) -> tuple[float, int]:
        """Queue count requests, serve them and return the serve time and the number of children."""
        with tempfile.TemporaryDirectory() as folder:
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(Path(folder) / 'server.sock'))
            listener.listen(8)
            clients: list[socket.socket] = []
            for _ in range(count):
                client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                client.connect(str(Path(folder) / 'server.sock'))
                clients.append(client)
            started_reader, started_writer = os.pipe()
            request: gate_fork_server.ForkRequest = {
                'module': gate_fork_server.CONTROLLER_MODULE, 'arguments': [], 'environment': {}, 'folder': folder,
                'cgroup': '', 'python': sys.executable, 'umask': 0o077}

            def read_request(_connection: socket.socket) -> tuple[gate_fork_server.ForkRequest, list[int]]:
                return request, [os.dup(started_writer) for _ in range(4)]

            def run_child(_request: gate_fork_server.ForkRequest, _descriptors: list[int]) -> int:
                _ = os.write(started_writer, b'c')
                time.sleep(child_seconds)
                return 0

            identity = gate_fork_server.code_identity()
            begin = time.monotonic()
            try:
                with (mock.patch.object(gate_fork_server, 'read_request', read_request),
                      mock.patch.object(gate_fork_server, 'run_child', run_child)):
                    gate_fork_server.serve(listener, identity)
                elapsed = time.monotonic() - begin
                os.close(started_writer)
                children = len(os.read(started_reader, 64))
            finally:
                os.close(started_reader)
                listener.close()
                for client in clients:
                    client.close()
            return elapsed, children

    def test_a_server_with_no_run_and_no_request_ends_at_once(self) -> None:
        elapsed, children = self.serve_requests(0, 0)
        self.assertEqual(children, 0)
        self.assertLess(elapsed, 1)

    def test_the_server_ends_only_after_its_last_run_ends(self) -> None:
        elapsed, children = self.serve_requests(2, 0.5)
        self.assertEqual(children, 2)
        self.assertGreaterEqual(elapsed, 0.5)
        # The server collected both ended children.
        with self.assertRaises(ChildProcessError):
            _ = os.waitpid(-1, os.WNOHANG)

    def test_the_server_starts_only_from_its_socket_unit(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gate_fork_server.main({}), 2)
            self.assertEqual(gate_fork_server.main({'LISTEN_FDS': '1', 'LISTEN_PID': str(os.getpid() + 1)}), 2)


class ControllerCommandTests(unittest.TestCase):
    def test_a_worker_and_a_cleanup_start_through_the_waiter(self) -> None:
        keys: list[str] = []

        class Values:
            def whole(self, key: str) -> int:
                keys.append(key)
                return 256

        with mock.patch.object(cloud_gate, 'settings', return_value=Values()):
            for argument in ('--worker', '--cleanup'):
                command = cloud_gate.controller_argv(gate_fork_server.CONTROLLER_MODULE, [argument, 'run'])
                self.assertEqual(command[1:4], ['-I', '-S', str(Path(gate_fork_waiter.__file__))])
                self.assertEqual(command[4:], ['--memory-max-mib', '256', gate_fork_server.CONTROLLER_MODULE,
                                               argument, 'run'])
            self.assertEqual(set(keys), {'fork_server_memory_max_mib'})
            self.assertEqual(cloud_gate.controller_argv(gate_fork_server.CONTROLLER_MODULE, ['--reconcile'])[1:],
                             ['-m', gate_fork_server.CONTROLLER_MODULE, '--reconcile'])


class RestartAlertTests(unittest.TestCase):
    def test_a_server_that_ended_with_no_clean_exit_sends_one_alert(self) -> None:
        commands: list[list[str]] = []

        class Recipient:
            address: str = 'unit-anomalies'

            def message(self, text: str) -> str:
                return text

        def run(command: list[str], **_options: object) -> None:
            commands.append(command)

        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / 'server.running'
            _ = marker.write_text('4194305\n')
            with (mock.patch.object(conf, 'read'),
                  mock.patch.object(duty_alert, 'configured', return_value=Recipient()),
                  mock.patch.object(subprocess, 'run', run)):
                gate_fork_server.alert_unclean_end(marker)
                _ = marker.write_text(f'{os.getpid()}\n')
                gate_fork_server.alert_unclean_end(marker)
        self.assertEqual(len(commands), 1)
        self.assertIn('unit-anomalies', commands[0])
        self.assertTrue(any('(pid 4194305) ended with no clean exit' in part for part in commands[0]))
