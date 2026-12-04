"""Test producer stops and stray removal with private session files."""

from __future__ import annotations

import errno
import fcntl
import io
import json
import math
import os
import resource
import selectors
import shlex
import signal
import subprocess
import sys
import time
import unittest
from collections.abc import Callable
from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast, override
from unittest.mock import ANY, MagicMock, Mock, call, patch

from scripts.agents import (
    pane_record, remote, restart, restart_support, shutdown, shutdown_record, stop_resume, test_stop_resume,
)
from scripts.herdr import herdr, pane_launch
from scripts.herdr.test_herdr import codex_foreground_cases
from scripts.herdr.test_worker_panes import PaneWorld
from scripts.lib import atomic_file, conf, finished_output, git_exclude, operation_deadline, process_group, process_stop, waiting_rows
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import review_hold, roster, send as message_send, sessions
from scripts.production import (
    broadcast, change_review, production_admission, production_doc, record_store, showrunners, staff, the_list, unit_move, worker,
)
from scripts.production.add_showrunner_test_support import write_guard_proof
from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id, fixture_worker
from scripts.production.test_production_doc import enrolled_document
from scripts.whoami import quota_state


NATIVE_PROCESS = herdr.native_process


def local_unit(name: str, parent: staff.StaffId) -> staff.StaffRow:
    worktree = staff.PresentWorktree(remote.local_machine(), Path("/fixture") / name)
    return fixture_member("unit", name=name, parent=parent, worktree=worktree)


class StudioRoleOrderTests(StaffTestCase):
    def _write_order_config(self, overrides: str) -> None:
        config = Path(os.environ["CONF_DIR"])
        _ = write_config_fixture(config / "review_links.conf", overrides)

    def test_studio_order_report_names_the_worker_holder(self) -> None:
        self._write_order_config("studio_order_seconds=60\n")
        leader = fixture_member("showrunner", name="fixture")
        director = fixture_member("unit", name="fixture-director", parent=leader.id,
                                  worktree=staff.PresentWorktree("natedev", self.root))
        member = fixture_worker("impl", director.id)
        caller = roster.ClaudeSession(leader.current_session)
        worker_address = f"staff:{member.id}"

        def run_send(address: str, _sender: str, _text: str, *route: str,
                     deadline: float) -> subprocess.CompletedProcess[str]:
            self.assertGreater(deadline, time.monotonic())
            self.assertIn("--report-recipient", route)
            receipt = f"SEND_WORKER_HOLDER: {director.id}\n" if address == worker_address else ""
            return subprocess.CompletedProcess([], 0, "SENT: socket receipt\n", receipt)

        with (patch.object(roster, "machine_name", return_value="natedev"),
              patch.object(roster.remote, "other_machine", return_value="mac"),
              patch.object(shutdown, "_apply_role_workers", return_value=shutdown.RoleWorkerResult(set(), [])),
              patch.object(broadcast, "_read_roster", return_value=roster.Roster([], [])),
              patch.object(broadcast, "_peer_recipients", return_value=roster.Roster([], [])),
              patch.object(broadcast, "_run_send", side_effect=run_send)):
            result = shutdown.run_role_order("pause", "workers", expected="", caller=caller)
        session = f"{member.name} [{worker_address}]"
        self.assertIn(broadcast.SessionDelivery(session, "forwarded", director.name), result.deliveries)
        self.assertEqual(result.detail, f"{session} - sent to {director.name}")

    def test_mac_sends_the_order_only_within_the_ssh_startup_allowance(self) -> None:
        self._write_order_config("studio_order_seconds=60\nstudio_order_ssh_start_seconds=10\n"
                                 + "studio_order_reply_seconds=1\n")
        ready = self.root / "ready"
        _ = ready.write_text("studio-order-ready\n", encoding="utf-8")
        caller = roster.CodexThread("mac-caller")

        for startup in (10, 13):
            input_read, input_write = os.pipe()
            with (self.subTest(startup=startup), ready.open("rb") as stream,
                  os.fdopen(input_read, "rb") as request, os.fdopen(input_write, "wb") as stdin):
                os.set_blocking(input_read, False)
                started = 100.0
                now = started
                clock = SimpleNamespace(monotonic=lambda: now)
                child = MagicMock(stdin=stdin, stdout=stream)
                poll = Mock(return_value=None)
                kill = Mock()
                apply = Mock(return_value=shutdown.RoleOrderResult(0, ""))

                def select_ready(timeout: float) -> bool:
                    nonlocal now
                    self.assertEqual(timeout, 10)
                    now = started + startup
                    return True

                def owner(payload: bytes) -> tuple[int, bytes]:
                    output = io.StringIO()
                    with (patch.object(staff, "is_owner", return_value=True),
                          patch.object(shutdown, "run_role_order", apply),
                          patch.object(sys, "stdin", io.StringIO(payload.decode())),
                          redirect_stdout(output)):
                        code = shutdown.main(["_role-order-confirm"])
                    ready_line, _, report = output.getvalue().partition("\n")
                    self.assertEqual(ready_line, shutdown.ROLE_ORDER_READY)
                    return code, report.encode()

                def exchange(*, timeout: float) -> tuple[bytes, bytes]:
                    self.assertEqual(timeout, 61)
                    code, output = owner(os.read(request.fileno(), 4096))
                    child.returncode = code
                    poll.return_value = code
                    return output, b""

                def send_before_ready(arguments: list[str], *, limit: remote.TimeLimit,
                                      propagate_timeout: bool) -> tuple[int, str]:
                    self.assertEqual(limit["seconds"], 71)
                    self.assertTrue(propagate_timeout)
                    apply(arguments[1], arguments[2], expected=arguments[3], key=None, caller=caller)
                    return 0, '{"code": 0, "detail": "", "deliveries": []}'

                communicate = Mock(side_effect=exchange)
                child.configure_mock(**{"__enter__.return_value": child, "poll": poll,
                                        "kill": kill, "communicate": communicate})
                ready_selector = MagicMock()
                ready_selector.configure_mock(**{"__enter__.return_value": Mock(select=Mock(side_effect=select_ready))})
                with (patch.object(shutdown, "time", clock),
                      patch.object(operation_deadline, "time", clock),
                      patch.object(staff, "is_owner", return_value=False),
                      patch.object(shutdown, "other_machine", return_value="natedev"),
                      patch.object(selectors, "DefaultSelector", side_effect=[ready_selector, MagicMock()]),
                      patch.object(shutdown, "StudioOrderSSH", return_value=child),
                      patch.object(shutdown, "run_remote", side_effect=send_before_ready)):
                    result = shutdown.run_role_order("pause", "units", expected="", caller=caller)
                if startup == 10:
                    self.assertEqual(result.code, 0, result.detail)
                    apply.assert_called_once_with("pause", "units", expected="", key=None, caller=caller)
                    kill.assert_not_called()
                else:
                    apply.assert_not_called()
                    self.assertEqual(result.code, 1)
                    self.assertIn("The studio role order was not sent.", result.detail)
                    communicate.assert_not_called()
                    kill.assert_called_once_with()
                    self.assertEqual(owner(b""), (1, b""))
                    apply.assert_not_called()

    def test_mac_rejects_an_order_write_that_finishes_after_the_startup_deadline(self) -> None:
        self._write_order_config("studio_order_seconds=60\nstudio_order_ssh_start_seconds=10\n"
                                 + "studio_order_reply_seconds=1\n")
        started = 100.0
        now = started
        clock = SimpleNamespace(monotonic=lambda: now)
        input_read, input_write = os.pipe()
        with os.fdopen(input_read, "rb") as request, os.fdopen(input_write, "wb") as stdin:
            os.set_blocking(input_read, False)
            ready_descriptor = 17
            child = MagicMock(stdin=stdin, stdout=Mock(fileno=Mock(return_value=ready_descriptor)),
                              poll=Mock(return_value=None))

            def owner_ready(descriptor: int, deadline: float) -> bool:
                nonlocal now
                self.assertEqual(descriptor, ready_descriptor)
                self.assertEqual(deadline, started + 10)
                now = started + 9
                return True

            def slow_write(descriptor: int, payload: bytes | memoryview[int]) -> int:
                nonlocal now
                now = started + 11
                return os.write(descriptor, payload)

            def exchange(payload: bytes, *, timeout: float) -> tuple[bytes, bytes]:
                self.assertGreater(timeout, 2)
                _ = slow_write(input_write, payload)
                return b'{"code": 0, "detail": "", "deliveries": []}', b""

            communicate = Mock(side_effect=exchange)
            kill = Mock()
            child.configure_mock(**{"__enter__.return_value": child, "communicate": communicate,
                                    "returncode": 0, "kill": kill})
            with (patch.object(shutdown, "time", clock),
                  patch.object(staff, "is_owner", return_value=False),
                  patch.object(shutdown, "other_machine", return_value="natedev"),
                  patch.object(shutdown, "_wait_for_role_order_ready", side_effect=owner_ready),
                  patch.object(shutdown, "os", Mock(wraps=os, write=Mock(side_effect=slow_write))),
                  patch.object(shutdown, "StudioOrderSSH", return_value=child)):
                result = shutdown.run_role_order("pause", "units", expected="", caller=roster.CodexThread("mac-caller"))
            self.assertEqual(result.code, 1)
            self.assertIn("The write exceeded the SSH startup allowance", result.detail)
            received = os.read(request.fileno(), 4096)
            self.assertTrue(received.startswith(b'["pause", "units",'))
            self.assertNotIn(b"\n", received)
            communicate.assert_not_called()
            kill.assert_called_once_with()

    def _mac_order_report(self, report: Callable[[float, bytes], tuple[int, bytes]], *,
                          newline_seconds: float) -> shutdown.RoleOrderResult:
        self._write_order_config("studio_order_seconds=60\nstudio_order_ssh_start_seconds=10\n"
                                 + "studio_order_reply_seconds=1\n")
        started = 100.0
        now = started
        clock = SimpleNamespace(monotonic=lambda: now)
        input_read, input_write = os.pipe()
        with os.fdopen(input_read, "rb") as request, os.fdopen(input_write, "wb") as stdin:
            os.set_blocking(input_read, False)
            poll = Mock(return_value=None)
            kill = Mock()
            child = MagicMock(stdin=stdin, poll=poll, kill=kill)
            captured = b""

            def write(descriptor: int, payload: memoryview[int]) -> int:
                nonlocal now
                if payload.tobytes() == b"\n":
                    now = started + newline_seconds
                return os.write(descriptor, payload)

            def exchange(*, timeout: float) -> tuple[bytes, bytes]:
                nonlocal captured
                if kill.called:
                    self.assertEqual(timeout, 1)
                    kill.assert_called_once_with()
                    poll.return_value = -signal.SIGKILL
                    return captured, b""
                payload = os.read(request.fileno(), 4096)
                self.assertTrue(payload.endswith(b"\n"))
                try:
                    code, output = report(timeout, payload)
                except subprocess.TimeoutExpired as error:
                    if isinstance(error.stdout, bytes):
                        captured = error.stdout
                    raise
                child.returncode = code
                poll.return_value = code
                return output, b""

            child.configure_mock(**{"__enter__.return_value": child, "communicate": Mock(side_effect=exchange)})
            with (patch.object(shutdown, "time", clock),
                  patch.object(staff, "is_owner", return_value=False),
                  patch.object(shutdown, "other_machine", return_value="natedev"),
                  patch.object(shutdown, "_wait_for_role_order_ready", return_value=True),
                  patch.object(shutdown, "os", Mock(wraps=os, write=Mock(side_effect=write))),
                  patch.object(shutdown, "StudioOrderSSH", return_value=child)):
                return shutdown.run_role_order("pause", "units", expected="", caller=roster.CodexThread("mac-caller"))

    def _expired_owner_report(self, payload: bytes) -> tuple[int, bytes]:
        output = io.StringIO()
        with (patch.object(staff, "is_owner", return_value=True),
              patch.object(operation_deadline, "check", side_effect=TimeoutError("deadline passed")),
              patch.object(shutdown, "run_role_order") as apply,
              patch.object(sys, "stdin", io.StringIO(payload.decode())), redirect_stdout(output)):
            code = shutdown.main(["_role-order-confirm"])
        apply.assert_not_called()
        ready, _, report = output.getvalue().partition("\n")
        self.assertEqual(ready, shutdown.ROLE_ORDER_READY)
        return code, report.encode()

    def test_mac_returns_the_owner_report_when_only_the_final_newline_is_late(self) -> None:
        def expired_report(timeout: float, payload: bytes) -> tuple[int, bytes]:
            self.assertEqual(timeout, 60)
            return self._expired_owner_report(payload)

        result = self._mac_order_report(expired_report, newline_seconds=11)
        self.assertEqual(result, shutdown.RoleOrderResult(1, "The studio role order expired."))

    def test_mac_accepts_an_expired_order_report_before_ssh_returns_its_exit_status(self) -> None:
        def expired_report(timeout: float, payload: bytes) -> tuple[int, bytes]:
            _, report = self._expired_owner_report(payload)
            raise subprocess.TimeoutExpired("ssh", timeout, output=report)

        result = self._mac_order_report(expired_report, newline_seconds=9)
        self.assertEqual(result, shutdown.RoleOrderResult(1, "The studio role order expired."))

    def test_mac_recovers_an_expired_order_report_after_ssh_closes_both_output_pipes(self) -> None:
        self._write_order_config("studio_order_seconds=1\nstudio_order_ssh_start_seconds=3\n"
                                 + "studio_order_reply_seconds=0.1\n")
        report = b'{"code": 1, "detail": "The studio role order expired.", "order": null, "deliveries": []}\n'
        program = ("import os, signal, sys\n"
                   + f"print({shutdown.ROLE_ORDER_READY!r}, flush=True)\n"
                   + "assert sys.stdin.buffer.readline().endswith(b'\\n')\n"
                   + f"os.write(1, {report!r})\n"
                   + "os.close(1)\nos.close(2)\nsignal.pause()\n")
        launch = shutdown.StudioOrderSSH

        def start_ssh(command: list[str]) -> shutdown.StudioOrderSSH:
            self.assertEqual(command[0], "ssh")
            return launch([sys.executable, "-c", program])

        with (patch.object(staff, "is_owner", return_value=False),
              patch.object(shutdown, "other_machine", return_value="natedev"),
              patch.object(shutdown, "StudioOrderSSH", side_effect=start_ssh)):
            result = shutdown.run_role_order("pause", "units", expected="", caller=roster.CodexThread("mac-caller"))
        self.assertEqual(result, shutdown.RoleOrderResult(1, "The studio role order expired."))

    def test_mac_recovers_the_owner_report_while_an_ssh_helper_holds_stderr(self) -> None:
        self._write_order_config("studio_order_seconds=1\nstudio_order_ssh_start_seconds=2\n"
                                 + "studio_order_reply_seconds=0.2\n")
        report = b'{"code": 0, "detail": "Applied.", "order": null, "deliveries": []}\n'
        program = ("import os, signal, sys\n"
                   + f"print({shutdown.ROLE_ORDER_READY!r}, flush=True)\n"
                   + "assert sys.stdin.buffer.readline().endswith(b'\\n')\n"
                   + "if os.fork() == 0:\n"
                   + "    os.close(1)\n"
                   + "    os.write(2, b'Helper diagnostic.\\n')\n"
                   + "    signal.alarm(7)\n"
                   + "    signal.pause()\n"
                   + "    os._exit(0)\n"
                   + f"os.write(1, {report!r})\n"
                   + "signal.pause()\n")
        processes: list[subprocess.Popen[bytes]] = []
        launch = shutdown.StudioOrderSSH

        def start_ssh(command: list[str]) -> shutdown.StudioOrderSSH:
            self.assertEqual(command[0], "ssh")
            child = launch([sys.executable, "-c", program])
            processes.append(child.process)
            return child

        with (patch.object(staff, "is_owner", return_value=False),
              patch.object(shutdown, "other_machine", return_value="natedev"),
              patch.object(process_group, "send_process_group", wraps=process_group.send_process_group) as stop_group,
              patch.object(shutdown, "StudioOrderSSH", side_effect=start_ssh)):
            started = time.monotonic()
            result = shutdown.run_role_order("pause", "units", expected="", caller=roster.CodexThread("mac-caller"))
            self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(result, shutdown.RoleOrderResult(0, "Applied."))
        child, = processes
        stop_group.assert_called_once_with(child.pid, signal.SIGKILL)
        self.assertEqual(child.returncode, -signal.SIGKILL)
        for stream in (child.stdin, child.stdout, child.stderr):
            assert stream is not None
            self.assertTrue(stream.closed)

    def test_mac_stops_an_ssh_helper_that_closes_its_output_pipes(self) -> None:
        self._write_order_config("studio_order_seconds=1\nstudio_order_ssh_start_seconds=2\n"
                                 + "studio_order_reply_seconds=0.2\n")
        report = b'{"code": 0, "detail": "Applied.", "order": null, "deliveries": []}\n'
        program = ("import os, signal, sys\n"
                   + f"print({shutdown.ROLE_ORDER_READY!r}, flush=True)\n"
                   + "assert sys.stdin.buffer.readline().endswith(b'\\n')\n"
                   + "if os.fork() == 0:\n"
                   + "    os.close(0)\n    os.close(1)\n    os.close(2)\n"
                   + "    signal.alarm(8)\n    signal.pause()\n    os._exit(0)\n"
                   + "os.close(int(sys.argv[1]))\n"
                   + f"os.write(1, {report!r})\n"
                   + "signal.pause()\n")
        launch = shutdown.StudioOrderSSH
        send_group = process_group.send_process_group
        wait = subprocess.Popen[bytes].wait
        kill = launch.kill
        close_selector = selectors.PollSelector.close
        for fault in ("none", "report selector", "exit watch", "group signal", "pipe close", "reap",
                      "closed diagnostics", "leader kill"):
            read_fd, write_fd = os.pipe()
            with (self.subTest(fault=fault), os.fdopen(read_fd, "rb") as lifeline,
                  os.fdopen(write_fd, "wb") as helper_end, ExitStack() as faults):
                children: list[subprocess.Popen[bytes]] = []

                def start_ssh(command: list[str]) -> shutdown.StudioOrderSSH:
                    self.assertEqual(command[0], "ssh")
                    child = launch([sys.executable, "-c", program, str(write_fd)], pass_fds=(write_fd,))
                    children.append(child.process)
                    helper_end.close()
                    if fault == "pipe close":
                        assert child.stdout is not None
                        close = child.stdout.close

                        def fail_close() -> None:
                            close()
                            raise OSError(errno.EIO, "Cannot close the SSH output pipe")

                        _ = faults.enter_context(patch.object(child.stdout, "close", side_effect=fail_close))
                    return child

                group_error = fault in ("group signal", "closed diagnostics")
                reap_error = fault == "reap"
                group_signaled = False
                reap_allowances: list[float] = []

                def signal_group(pid: object, signum: int) -> None:
                    nonlocal group_error, group_signaled
                    if group_error:
                        group_error = False
                        raise OSError(errno.EIO, "Cannot signal SSH")
                    send_group(pid, signum)
                    group_signaled = True

                def fail_leader_kill(child: shutdown.StudioOrderSSH) -> None:
                    if group_signaled:
                        raise OSError(errno.EIO, "Cannot kill SSH")
                    kill(child)

                def reap(child: subprocess.Popen[bytes], timeout: float | None = None) -> int:
                    nonlocal reap_error
                    if reap_error:
                        reap_error = False
                        raise OSError(errno.EIO, "Cannot reap SSH")
                    if timeout is not None:
                        reap_allowances.append(timeout)
                    if fault == "leader kill" and timeout == 0:
                        # The leader can still be exiting after the group signal.
                        raise subprocess.TimeoutExpired(child.args, timeout)
                    return wait(child, timeout=timeout)

                def fail_selector_close(selector: selectors.PollSelector) -> None:
                    close_selector(selector)
                    raise OSError(errno.EMFILE, "Too many open files")

                open_exit_watch = Mock(side_effect=OSError(errno.EMFILE, "Too many open files"))
                if fault == "exit watch":
                    _ = faults.enter_context(patch.object(process_group, "watch_group_leader_exit", open_exit_watch))
                if fault == "report selector":
                    _ = faults.enter_context(patch.object(selectors.PollSelector, "close", fail_selector_close))
                if group_error or fault == "leader kill":
                    _ = faults.enter_context(patch.object(process_group, "send_process_group", side_effect=signal_group))
                if fault in ("reap", "leader kill"):
                    _ = faults.enter_context(patch.object(subprocess.Popen, "wait", reap))
                if fault == "leader kill":
                    _ = faults.enter_context(patch.object(launch, "kill", fail_leader_kill))
                with io.StringIO() as diagnostics:
                    if fault == "closed diagnostics":
                        diagnostics.close()
                    with (redirect_stderr(diagnostics),
                          patch.object(staff, "is_owner", return_value=False),
                          patch.object(shutdown, "other_machine", return_value="natedev"),
                          patch.object(shutdown, "StudioOrderSSH", side_effect=start_ssh)):
                        started = time.monotonic()
                        result = shutdown.run_role_order("pause", "units", expected="", caller=roster.CodexThread("mac-caller"))
                    elapsed = time.monotonic() - started
                    self.assertEqual(result, shutdown.RoleOrderResult(0, "Applied."))
                    child, = children
                    self.assertEqual(child.returncode, -signal.SIGKILL)
                    for stream in (child.stdin, child.stdout, child.stderr):
                        assert stream is not None
                        self.assertTrue(stream.closed)
                    # Allow for scheduling after the 3.4-second deadline.
                    self.assertLess(elapsed, 3.8)
                    with selectors.DefaultSelector() as selector:
                        _ = selector.register(lifeline, selectors.EVENT_READ)
                        self.assertTrue(selector.select(1), "The SSH helper still holds its lifeline.")
                        self.assertEqual(lifeline.read(1), b"")
                    if fault == "exit watch":
                        open_exit_watch.assert_not_called()
                    elif fault not in ("none", "closed diagnostics"):
                        expected = {"report selector": "collect report", "group signal": "signal group",
                                    "pipe close": "close stdout", "reap": "reap leader", "leader kill": "kill leader"}
                        self.assertIn(f"Studio order SSH {expected[fault]}:", diagnostics.getvalue())
                    if fault == "leader kill":
                        self.assertTrue(group_signaled)
                        allowance, = reap_allowances
                        self.assertGreater(allowance, 0)
                        self.assertLessEqual(allowance, 0.2)

    def test_mac_reports_unconfirmed_when_a_complete_report_has_invalid_fields(self) -> None:
        for reply in (b'{"code": false, "detail": "", "order": null, "deliveries": []}\n',
                      b'{"code": 0, "detail": "", "order": [], "deliveries": []}\n',
                      b'{"code": 0, "detail": "", "deliveries": []}\n'):
            def invalid_report(timeout: float, payload: bytes) -> tuple[int, bytes]:
                self.assertEqual(timeout, 62)
                self.assertTrue(payload.startswith(b'["pause", "units",'))
                return 0, reply

            with self.subTest(reply=reply), self.assertRaises(shutdown.StudioOrderUnconfirmed):
                _ = self._mac_order_report(invalid_report, newline_seconds=9)

    def test_mac_reports_unconfirmed_for_an_incomplete_json_line(self) -> None:
        def incomplete_report(timeout: float, payload: bytes) -> tuple[int, bytes]:
            self.assertEqual(timeout, 62)
            self.assertTrue(payload.startswith(b'["pause", "units",'))
            raise subprocess.TimeoutExpired("ssh", timeout, output=b'{"code": 0, "detail": "", "deliveries": []}')

        with self.assertRaises(shutdown.StudioOrderUnconfirmed):
            _ = self._mac_order_report(incomplete_report, newline_seconds=9)

    def test_mac_reports_unconfirmed_when_no_owner_report_arrives(self) -> None:
        def no_report(timeout: float, payload: bytes) -> tuple[int, bytes]:
            self.assertEqual(timeout, 62)
            self.assertTrue(payload.startswith(b'["pause", "units",'))
            raise subprocess.TimeoutExpired("ssh", timeout)

        with self.assertRaisesRegex(TimeoutError, r"The studio role order is unconfirmed\. It may have been applied\."):
            _ = self._mac_order_report(no_report, newline_seconds=9)

    def test_mac_reads_the_ready_line_above_file_descriptor_1023(self) -> None:
        limits = resource.getrlimit(resource.RLIMIT_NOFILE)
        soft, hard = limits
        if hard != resource.RLIM_INFINITY and hard < 1025:
            self.skipTest("The file descriptor limit is below 1025.")
        output_read, output_write = os.pipe()
        input_read, input_write = os.pipe()
        with (os.fdopen(output_read, "rb") as stream, os.fdopen(output_write, "wb") as ready,
              os.fdopen(input_read, "rb") as request, os.fdopen(input_write, "wb") as stdin):
            if soft != resource.RLIM_INFINITY and soft < 1025:
                resource.setrlimit(resource.RLIMIT_NOFILE, (1025, hard))
            try:
                descriptor = fcntl.fcntl(stream, fcntl.F_DUPFD_CLOEXEC, 1024)
            finally:
                resource.setrlimit(resource.RLIMIT_NOFILE, limits)
            with os.fdopen(descriptor, "rb") as high_stream:
                _ = os.write(ready.fileno(), (shutdown.ROLE_ORDER_READY + "\n").encode())
                child = MagicMock(stdin=stdin, stdout=high_stream, returncode=0,
                                  communicate=Mock(return_value=(b'{"code": 0, "detail": "", "order": null, "deliveries": []}\n', b"")))
                child.configure_mock(**{"__enter__.return_value": child})
                with (patch.object(staff, "is_owner", return_value=False),
                      patch.object(shutdown, "other_machine", return_value="natedev"),
                      patch.object(shutdown, "StudioOrderSSH", return_value=child)):
                    result = shutdown.run_role_order("pause", "units", expected="", caller=roster.CodexThread("mac-caller"))
                self.assertEqual(result.code, 0, result.detail)
                os.set_blocking(request.fileno(), False)
                self.assertTrue(os.read(request.fileno(), 4096).endswith(b"\n"))

    def test_pause_covers_staff_and_a_blind_reviewer_with_no_staff_row(self) -> None:
        leader = fixture_member("showrunner", name="fixture")
        unit = local_unit("tile", leader.id)
        member = fixture_worker("impl", unit.id)
        reviewer = roster.BlindReviewer(process_stop.ProcessLifetime(84129, "fixture-start"),
                                       process_stop.ProcessLifetime(84128, "fixture-launch"), "codex")
        entry = roster.RosterEntry(
            "natedev", "codex", "worker", "review", "running", roster.CannotReceiveMessages("blind reviewer"),
            str(self.root), roster.NoShowrunner(), roster.NoDirector(),
            roster.WorkerAssignment("review", str(self.root), "review", "review"), blind_reviewer=reviewer)
        with (patch.object(roster, "roster", return_value=roster.Roster([entry], [])),
              patch.object(roster.BlindReviewer, "is_current", return_value=True),
              patch.object(stop_resume, "_same_process", return_value=True),
              patch.object(process_group, "watch_process_exit", return_value=nullcontext(Mock(return_value=None))),
              patch.object(stop_resume, "_signal_process") as stop_review,
              patch.object(stop_resume, "stop_unit_workers", return_value=[]) as stop_workers,
              patch.object(shutdown, "run_remote", return_value=(0, '{"pending": [], "failures": []}')) as peer,
              patch.object(broadcast, "broadcast_all", return_value=())):
            result = shutdown.run_role_order("pause", "showrunners", expected="")
        self.assertEqual(result.code, 0, result.detail)
        assert result.order is not None
        self.assertEqual(peer.call_args.args, (["_role-order-workers", result.order.key],))
        stop_review.assert_called_once_with(reviewer.process.pid, signal.SIGTERM)
        self.assertEqual(stop_workers.call_args.args[0], unit.id)
        for row in (leader, unit, member):
            current = staff.initial_snapshot().by_id(row.id)
            assert current is not None
            self.assertIsInstance(current.paused, staff.Paused)

    def test_resume_retries_an_unfinished_mac_worker_after_the_role_changes(self) -> None:
        leader = fixture_member("showrunner", name="fixture")
        unit = local_unit("tile", leader.id)
        member = fixture_worker("impl", unit.id)
        _ = staff.set_hold(member.id, staff.Paused("2026-12-03T16:00:00+00:00", "nate", shutdown.STUDIO_PAUSE_REASON))
        with (patch.object(stop_resume, "member_machine", return_value="mac"),
              patch.object(shutdown, "run_remote", side_effect=[(255, "Mac did not answer."),
                           (0, '{"pending": [], "failures": []}')]) as peer,
              patch.object(broadcast, "broadcast_all", return_value=()) as announce):
            first = shutdown.run_role_order("resume", "workers", expected="")
            assert first.order is not None
            self.assertEqual(first.order.resume_workers, (member.id,))
            self.assertEqual(first.order.incomplete_roles, ("workers",))
            current = staff.by_id(member.id)
            assert current is not None
            self.assertIsInstance(current.paused, staff.Active)
            announce.assert_not_called()
            second = shutdown.run_role_order("resume", "units", expected=first.order.key)
        assert second.order is not None
        self.assertEqual(second.code, 0, second.detail)
        self.assertEqual(second.order.resume_workers, ())
        self.assertEqual(peer.call_args_list, [call(["_role-order-workers", order.key, member.id])
                                               for order in (first.order, second.order)])
        announce.assert_called_once_with("nate", second.order.message(), staff.initial_snapshot(),
                                         review_hold.SessionMessageKind.USER_ANNOUNCEMENT, deadline=ANY,
                                         caller=ANY, queue_key=shutdown.STUDIO_ORDER_QUEUE_KEY)

    def test_rejected_continuation_leaves_the_director_paused_and_suppresses_the_announcement(self) -> None:
        leader = fixture_member("showrunner", name="fixture")
        unit = local_unit("tile", leader.id)
        pause = staff.Paused("2026-12-03T16:00:00+00:00", "nate", shutdown.STUDIO_PAUSE_REASON)
        _ = staff.set_hold(unit.id, pause)
        with (patch.object(shutdown, "_paused_resume_needs_message", return_value=True),
              patch.object(shutdown, "_message", side_effect=[{"kind": "rejected", "reason": "Fixture"},
                                                              {"kind": "accepted"}]),
              patch.object(broadcast, "broadcast_all", return_value=()) as announce):
            first = shutdown.run_role_order("resume", "units", expected="")
            assert first.order is not None
            self.assertEqual(first.order.incomplete_roles, ("units",))
            current = staff.by_id(unit.id)
            assert current is not None
            self.assertEqual(current.paused, pause)
            announce.assert_not_called()
            second = shutdown.run_role_order("resume", "units", expected=first.order.key)
        assert second.order is not None
        self.assertEqual(second.code, 0, second.detail)
        announce.assert_called_once_with("nate", second.order.message(), staff.initial_snapshot(),
                                         review_hold.SessionMessageKind.USER_ANNOUNCEMENT, deadline=ANY,
                                         caller=ANY, queue_key=shutdown.STUDIO_ORDER_QUEUE_KEY)


class EnrolledProductionShutdownTests(StaffTestCase):
    repository: Path = Path()
    integration: Path = Path()
    document: Path = Path()
    owner_id: staff.StaffId = staff.StaffId("")
    environment: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        super().setUp()
        self.repository = self.root / "main"
        self.integration = self.root / "integration"
        self.environment = {**os.environ, **fixture_git_environment(self.root), "GIT_CONFIG_SYSTEM": os.devnull,
                            "XDG_STATE_HOME": str(self.root / "state"),
                            "CHANGE_REVIEW_DIR": str(self.root / "change-review"),
                            "SHOWRUNNER_STATE_DIR": str(self.root / "showrunner")}
        self.enterContext(patch.dict(os.environ, self.environment, clear=True))
        _ = subprocess.run(["git", "init", "-qb", "main", str(self.repository)], env=self.environment, check=True)
        _ = commit_repository(self.repository, "Fixture", allow_empty=True, env=self.environment)
        _ = self.git("worktree", "add", "-qb", "integration", str(self.integration))
        self.document = self.repository / "docs/plans/fixture-production-live.md"
        enrolled_document(self.document, self.integration)
        owner = fixture_member(
            "showrunner", name="fixture", doc=staff.LiveDoc(remote.local_machine(), self.document),
            showrunner_log=staff.ShowrunnerLog(Path("docs/plans/fixture-log.md")))
        self.owner_id = owner.id

    @property
    def owner(self) -> staff.StaffRow:
        owner = staff.by_id(self.owner_id)
        assert owner is not None
        return owner

    def git(self, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(self.repository), *arguments], env=self.environment, check=True,
                              text=True, capture_output=True).stdout

    def test_retirement_removes_unit_worktrees_and_preserves_protected_branches(self) -> None:
        origin = self.root / "origin.git"
        _ = subprocess.run(["git", "init", "-q", "--bare", str(origin)], env=self.environment, check=True)
        _ = self.git("remote", "add", "origin", str(origin))
        staging = self.root / "staging"
        _ = self.git("worktree", "add", "-qb", "staging", str(staging))
        _ = self.git("push", "-q", "origin", "main", "integration", "staging")
        unit = fixture_member("unit", name="fixture-merges", parent=self.owner.id,
                              worktree=staff.PresentWorktree(remote.local_machine(), staging))
        production = production_doc.read_production(self.owner)
        settings_path = self.root / "production.conf"
        _ = write_config_fixture(settings_path, "retire_command_timeout_seconds=5\n")
        settings = conf.read(settings_path)
        collision = self.root / "collision"
        _ = self.git("worktree", "add", "-qb", "collision", str(collision))
        _ = self.git("push", "-q", "origin", "collision")
        peer = self.root / "peer"
        _ = self.git("clone", "-qb", "collision", str(origin), str(peer))
        other_doc = peer / "other-production.md"
        _ = other_doc.write_text("- **Merge branch:** collision\n")
        _ = fixture_member("showrunner", name="other", doc=staff.LiveDoc(remote.local_machine(), other_doc))
        for target, branch, kept, keep_origin in (
            (self.integration, "integration", True, True),
            (staging, "staging", False, False),
            (collision, "collision", False, True),
        ):
            with self.subTest(branch=branch):
                retiring = shutdown.RetiringUnit(production, unit.name, target, branch, unit)
                with (redirect_stderr(io.StringIO()) as notices,
                      patch.object(finished_output, "submit_unused_folder_sweep") as submit):
                    checked = shutdown.retirement_check(retiring, settings=settings)
                    if kept:
                        with self.assertRaisesRegex(shutdown.RetirementKeptWork, "protected production"):
                            _ = shutdown.retirement_remove(retiring, checked, settings=settings)
                    else:
                        self.assertEqual(shutdown.retirement_remove(retiring, checked, settings=settings), [])
                if kept:
                    self.assertEqual(notices.getvalue(), "")
                    submit.assert_not_called()
                else:
                    submit.assert_called_once_with(production.checkout)
                self.assertEqual(target.exists(), kept)
                self.assertEqual(bool(self.git("branch", "--list", branch)), kept)
                self.assertEqual(bool(self.git("ls-remote", "--heads", "origin", branch)), keep_origin)
        self.assertTrue(self.integration.is_dir())
        self.assertTrue(self.git("branch", "--list", "integration"))
        self.assertTrue(self.git("ls-remote", "--heads", "origin", "integration"))

    def test_retirement_moves_list_items_before_removal_and_keeps_them_on_retry(self) -> None:
        parent = self.owner
        worktree = self.root / "retiring"
        unit = fixture_member("unit", name="fixture-retires", parent=parent.id,
                              worktree=staff.PresentWorktree(remote.local_machine(), worktree))
        first = fixture_member("producer", name="first")
        second = fixture_member("producer", name="second")
        config = self.root / "config"
        _ = write_config_fixture(config / "console.conf", f"page.list.owner={first.id}\n")
        with patch.dict(os.environ, {"CONF_DIR": str(config), "USER_ZONE": "UTC"}):
            opened = the_list.add(first.id, "Open item", owner=unit.id, source="fixture", changes={})
            untouched = the_list.add(first.id, "Other item", owner=parent.id, source="fixture", changes={})
            _ = write_config_fixture(config / "console.conf", f"page.list.owner={second.id}\n")
            delivered = the_list.add(second.id, "Delivered item", owner=unit.id, source="fixture",
                                     changes={"state": the_list.ItemState.DELIVERED})
            closed = the_list.add(second.id, "Closed item", owner=unit.id, source="fixture", changes={})
            closed = the_list.close(second.id, closed.id, "Checked.", source="fixture")
        settings_path = config / "production.conf"
        _ = write_config_fixture(settings_path, "retire_command_timeout_seconds=5\n")
        settings = conf.read(settings_path)
        production = production_doc.read_production(parent)
        retiring = shutdown.RetiringUnit(production, unit.name, worktree, "fixture", unit)
        members = staff.authority_snapshot()
        saved: dict[str, object] = {"pane_only": True, "session": unit.current_session, "worktree": str(worktree),
                                    "checkout": str(self.integration), "branch": "fixture",
                                    "pane_id": "", "pane_session": ""}
        review = Path(self.environment["CHANGE_REVIEW_DIR"]) / "change-review - fixture.md"
        review.parent.mkdir()
        original = ("## To review\n| # | Change | Producer |\n| --- | --- | --- |\n"
                    f"| C1 | Pending | {unit.id} |\n"
                    "## Reviewed\n| # | Change | Producer | Verdict |\n| --- | --- | --- | --- |\n"
                    f"| C2 | Reviewed | {unit.id} | works |\n"
                    f"| C3 | Other owner | {second.id} | works |\n")
        _ = review.write_text(original, encoding="utf-8")
        expected = original.replace(str(unit.id), str(parent.id))

        with (patch.object(change_review, "write_bytes_atomic", side_effect=OSError("fixture review write failed")),
              patch.object(staff, "remove_unit_for_retirement") as remove,
              self.assertRaisesRegex(shutdown.RetirementBeforeRemoval, "fixture review write failed")):
            _ = shutdown.retire_local_unit(retiring, settings=settings, record=members, saved=saved)
        remove.assert_not_called()
        self.assertEqual(review.read_text(encoding="utf-8"), original)

        def interrupt_removal(*_arguments: object) -> None:
            self.assertEqual(review.read_text(encoding="utf-8"), expected)
            raise OSError("fixture interrupted removal")

        with (patch.object(staff, "remove_unit_for_retirement", side_effect=interrupt_removal),
              self.assertRaisesRegex(shutdown.RetirementBeforeRemoval, "fixture interrupted removal")):
            _ = shutdown.retire_local_unit(retiring, settings=settings, record=members, saved=saved)
        self.assertEqual(staff.by_id(unit.id), unit)
        review_time = review.stat().st_mtime_ns
        moved: list[tuple[staff.StaffId, the_list.ListItem]] = []
        for keeper, before in ((first.id, opened), (second.id, delivered), (second.id, closed)):
            item = the_list.load(keeper, before.id)
            entry = item.log[-1]
            self.assertEqual(entry.what, the_list.FieldChange("Updated", {"owner": parent.id}))
            self.assertEqual(entry.source, "agents retire")
            self.assertEqual(item, replace(before, owner=parent.id, log=(*before.log, entry)))
            moved.append((keeper, item))
        with patch.object(shutdown, "run_retirement_cleanup", return_value=shutdown.RetirementResult.COMPLETE):
            result = shutdown.retire_local_unit(retiring, settings=settings, record=members,
                                                saved=shutdown.saved_retirement(unit))
        self.assertIs(result, shutdown.RetirementResult.COMPLETE)
        self.assertIsNone(staff.by_id(unit.id))
        for keeper, item in moved:
            self.assertEqual(the_list.load(keeper, item.id), item)
        self.assertEqual(the_list.load(first.id, untouched.id), untouched)
        self.assertEqual(review.read_text(encoding="utf-8"), expected)
        self.assertEqual(review.stat().st_mtime_ns, review_time)

    def test_retirement_forwards_the_list_move_before_removing_a_unit_on_mac(self) -> None:
        parent = self.owner
        unit = local_unit("fixture-retires", parent.id)
        with (patch.object(sys, "platform", "darwin"),
              patch.object(shutdown, "run_remote", return_value=(1, "The List read failed.")) as forward,
              self.assertRaisesRegex(shutdown.RetirementBeforeRemoval, "The List read failed")):
            shutdown.retirement_move_list_items(unit.id, parent.id)
        forward.assert_called_once_with(["_retire-list-owner", unit.id, parent.id])

    def test_retirement_remote_handler_moves_review_rows_for_the_current_showrunner(self) -> None:
        parent = self.owner
        unit = local_unit("fixture-retires", parent.id)
        other = fixture_member("showrunner", name="other")
        with (patch.object(the_list, "scan_list_records", return_value=()),
              patch.object(change_review, "move_producer", return_value=[]) as move):
            self.assertEqual(shutdown.main(["_retire-list-owner", unit.id, other.id]), 1)
            move.assert_not_called()
            self.assertEqual(shutdown.main(["_retire-list-owner", unit.id, parent.id]), 0)
        move.assert_called_once_with(unit.id, parent.id, write=True)

    def test_live_rename_resumes_an_interrupted_branch_rename_without_changing_main(self) -> None:
        state = self.root / "showrunner"
        excludes = self.repository / ".git/info/exclude"
        with excludes.open("a", encoding="utf-8") as output:
            _ = output.write(f"\n/{self.document.relative_to(self.repository).as_posix()}\n/docs/plans/fixture-log.md\n")
        write_guard_proof(self.root, state, self.repository)
        with (patch.object(showrunners, "SHOWRUNNER_STATE_DIR", state),
              patch.object(production_doc, "GUARD_REPOSITORY", self.repository)):
            production_admission.require_admission(production_doc.read_production(self.owner))
        tracked = production_doc.legacy_document_path(self.document)
        historical = self.repository / "former-proposals"
        _ = tracked.write_text("- **Proposals:** former-proposals\n")
        _ = commit_repository(self.repository, "Record former proposals", str(tracked), env=self.environment)
        index = self.repository / ".git/index"
        head, before = self.git("rev-parse", "HEAD"), index.read_bytes()
        destination = self.document.with_name("renamed-production-live.md")
        request = shutdown.rename_plan(self.owner.id, "renamed", to_doc=str(destination), to_branch="renamed-integration")
        move = request.move
        assert isinstance(move, shutdown.LiveDocBranchMove)
        with self.subTest(stage="interrupted exclusion removal"):
            def interrupt(checkout: Path, source: str) -> None:
                self.assertEqual(checkout / source, self.document)
                locks = (production_doc.live_paths_lock_file(self.integration),
                         waiting_rows.journal_path().with_suffix(".lock"))
                for path in locks:
                    with path.open("r") as lock, self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                raise OSError("interrupted exclusion removal")

            with (patch.object(git_exclude, "remove_exact_exclusion", side_effect=interrupt),
                  self.assertRaisesRegex(OSError, "interrupted exclusion removal")):
                _ = shutdown.rename_move_doc(request, move)
            self.assertEqual(self.owner.doc, staff.LiveDoc(remote.local_machine(), self.document))
            self.assertTrue(destination.is_file())
            with self.assertRaises(production_doc.ProductionPathsError):
                _ = production_doc.live_file_conflicts(self.repository, "HEAD")
            retry_doc = shutdown.rename_plan(self.owner.id, "renamed", to_doc=str(destination), to_branch=move.branch)
            assert isinstance(retry_doc.move, shutdown.LiveDocBranchMove)
            self.assertTrue(shutdown.rename_move_doc(retry_doc, retry_doc.move))
        document_bytes = destination.read_bytes()
        self.assertTrue(shutdown.rename_move_branch(move))
        retry = shutdown.rename_plan(self.owner.id, "renamed", to_doc=str(destination), to_branch=move.branch)
        self.assertIsInstance(retry.move, shutdown.KeepDocBranch)
        self.assertEqual(destination.read_bytes(), document_bytes)
        row = staff.by_id(self.owner.id)
        assert row is not None and isinstance(row.doc, staff.LiveDoc)
        self.assertEqual(row.doc.path, destination)
        self.assertFalse(self.document.exists())
        git_exclude.require_untracked_ignored(self.repository, destination.relative_to(self.repository).as_posix())
        self.assertEqual(production_doc.read_production(row).merge_branch, move.branch)
        old_pattern = "/" + self.document.relative_to(self.repository).as_posix()
        self.assertNotIn(old_pattern, (self.repository / ".git/info/exclude").read_text().splitlines())
        self.assertIn(historical, record_store.known_folders(record_store.RecordKind.PROPOSAL, row.id,
                                                            document=destination, strict=True))
        self.assertEqual((self.git("branch", "--show-current"), self.git("rev-parse", "HEAD"), index.read_bytes()),
                         ("main\n", head, before))

    def test_unit_rename_records_the_main_and_extra_branch_targets(self) -> None:
        sources = self.root / "sources"
        output = self.root / "output"
        config = self.root / "config"
        _ = write_config_fixture(config / "build_folders.conf",
            f"roots.workspace={sources}\nroots.build={output}\nroots.build.natedev={output}\n")
        cases = (
            ("pulse_shape", "pulse_wave", "worktree", "pulse_shape", "pulse_wave"),
            ("synth", "voice", "review", "synth-review", "voice-review"),
            ("oscillator", "tone", "worktree", "oscillator-worktree", "tone-worktree"),
        )

        def rename_owner(row: staff.StaffRow, name: str) -> staff.StaffRow:
            return staff.rename(row.id, name)

        with (patch.dict(os.environ, {"CONF_DIR": str(config)}),
              patch.object(shutdown, "rename_owner", side_effect=rename_owner),
              patch.object(shutdown, "rename_repair_displays", return_value=False),
              patch.object(shutdown, "rename_send_notice"),
              patch.object(unit_move, "continue_rename", return_value=False),
              redirect_stdout(io.StringIO())):
            for old, new, short_name, branch, expected in cases:
                with self.subTest(branch=branch):
                    source = sources / "main" / old / short_name
                    source.parent.mkdir(parents=True)
                    _ = self.git("worktree", "add", "-qb", branch, str(source))
                    row = fixture_member("unit", name=old, parent=self.owner_id,
                                         worktree=staff.PresentWorktree(remote.local_machine(), source))

                    _ = shutdown.rename_apply_unit(shutdown.rename_plan(row.id, new))

                    self.assertEqual(unit_move.pending_rename(row.id), unit_move.PendingRename(
                        source, sources / "main" / new / short_name, branch, expected, new, branch_change=True))


def pending_resume_row(row: staff.StaffRow) -> staff.StaffRow:
    assert isinstance(row.paused, staff.Paused)
    pending = staff.ResumePending(f"agents-resume:{row.id}:{row.paused.since}", row.paused)
    return replace(row, paused=staff.Active(), resume_pending=pending)


class PauseWorkersTests(StaffTestCase):
    def test_named_pause_keeps_the_worker_and_resume_sends_one_continuation(self) -> None:
        owner = fixture_member("showrunner", name="production")
        director = local_unit("selected", owner.id)
        child = fixture_member("worker", name="impl", parent=director.id)
        world = PaneWorld()
        world.setup(self)
        world.add(director, "w1:p0")
        world.add(child, "w1:p1")
        world.locations["w1:p1"]["agent_status"] = "working"
        processes = world.foreground.copy()

        with (patch.object(shutdown, "other_machine", return_value="mac"),
              patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("claude", (123,))),
              patch.object(restart, "stop_row", side_effect=world.stop),
              patch.object(shutdown, "_message", return_value={"kind": "sent"}) as send,
              patch.object(stop_resume, "running_on_account",
                           return_value=stop_resume.ClaudeUp(director.current_session, "w1:p0", "claude2")),
              patch.object(stop_resume, "resume") as start,
              patch.object(worker, "restore") as restore,
              patch.object(worker, "resume_workers") as worker_message,
              redirect_stdout(io.StringIO())):
            self.assertEqual(shutdown.main(["pause", director.name, "--keep-workers", "--why", "maintenance"]), 0)
            paused = staff.snapshot().by_id(director.id)
            assert paused is not None and isinstance(paused.paused, staff.Paused)
            self.assertTrue(paused.paused.keep_workers)
            send.assert_called_once_with(director,
                "Finish your current turn. Hold at the prompt. Do not start new work. Wait for agents resume.")
            send.reset_mock()
            self.assertEqual(shutdown.main(["resume", director.name]), 0)
            send.assert_called_once_with(pending_resume_row(paused), "Continue where you stopped.", require_live=True,
                                         key=f"agents-resume:{director.id}:{paused.paused.since}")
        self.assertEqual(staff.by_id(director.id), director)
        self.assertEqual(staff.by_id(child.id), child)
        self.assertEqual(world.foreground, processes)
        self.assertEqual(world.locations["w1:p1"]["agent_status"], "working")
        self.assertEqual(world.stops, [])
        start.assert_not_called()
        restore.assert_not_called()
        worker_message.assert_not_called()

    def test_production_pause_keeps_workers_and_skips_the_excluded_director(self) -> None:
        owner = fixture_member("showrunner", name="production")
        selected = fixture_member("unit", name="selected", parent=owner.id)
        excluded = fixture_member("unit", name="excluded", parent=owner.id)
        world = PaneWorld()
        world.setup(self)
        for index, director in enumerate((selected, excluded), start=1):
            child = fixture_member("worker", name="impl", parent=director.id)
            world.add(director, f"w{index}:p0", workspace=f"w{index}", tab=f"w{index}:t1")
            world.add(child, f"w{index}:p1", workspace=f"w{index}", tab=f"w{index}:t1")
        processes = world.foreground.copy()
        with (patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("claude", (123,))),
              patch.object(restart, "stop_row", side_effect=world.stop),
              patch.object(shutdown, "_message", return_value={"kind": "sent"}) as send,
              redirect_stdout(io.StringIO())):
            self.assertEqual(shutdown.main(["pause", "--production", owner.name, "--except", excluded.name,
                                            "--keep-workers", "--why", "maintenance"]), 0)
        paused = staff.by_id(selected.id)
        assert paused is not None and isinstance(paused.paused, staff.Paused)
        self.assertTrue(paused.paused.keep_workers)
        self.assertEqual(staff.by_id(excluded.id), excluded)
        self.assertEqual(world.foreground, processes)
        self.assertEqual(world.stops, [])
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], selected)

    def test_production_pause_refuses_running_and_stopped_codex_directors(self) -> None:
        owner = fixture_member("showrunner", name="production")
        running = fixture_member("unit", name="running", parent=owner.id)
        stopped = fixture_member("unit", name="stopped", parent=owner.id)
        claude = fixture_member("unit", name="claude", parent=owner.id)
        observations = {
            running.current_session: herdr.LiveConversation("codex", (123,)),
            stopped.current_session: herdr.StoppedConversation(),
            claude.current_session: herdr.LiveConversation("claude", (124,)),
        }
        with (patch.object(herdr, "read_conversation", side_effect=observations.__getitem__),
              patch.object(pane_launch, "current_kind", return_value="codex") as saved_kind,
              patch.object(shutdown, "_message", return_value={"kind": "sent"}) as send,
              patch.object(stop_resume, "stop_unit_workers") as stop,
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(shutdown.main(["pause", "--production", owner.name,
                                            "--keep-workers", "--why", "maintenance"]), 2)

        paused = staff.by_id(claude.id)
        assert paused is not None and isinstance(paused.paused, staff.Paused)
        self.assertTrue(paused.paused.keep_workers)
        self.assertEqual(staff.by_id(running.id), running)
        self.assertEqual(staff.by_id(stopped.id), stopped)
        self.assertEqual(output.getvalue(), "claude: paused\n")
        self.assertCountEqual(errors.getvalue().splitlines(), [
            f"{row.name}: --keep-workers refused. The running Codex hook is unverified. Use the default pause."
            for row in (running, stopped)])
        saved_kind.assert_called_once_with(stopped)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], claude)
        stop.assert_not_called()

    def test_named_codex_pause_refuses_the_director_on_the_peer(self) -> None:
        owner = fixture_member("showrunner", name="production")
        director = fixture_member("unit", name="selected", parent=owner.id,
                                  worktree=staff.PresentWorktree("mac", self.root))

        def peer(arguments: list[str]) -> tuple[int, str]:
            self.assertEqual(arguments, ["_keep-workers-check", str(director.id), str(director.current_session)])
            with (patch.object(shutdown, "local_machine", return_value="mac"),
                  patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("codex", (123,))),
                  redirect_stdout(io.StringIO()) as reply):
                return shutdown.main(arguments), reply.getvalue().strip()

        with (patch.object(shutdown, "local_machine", return_value="natedev"),
              patch.object(shutdown, "run_remote", side_effect=peer) as check_peer,
              patch.object(shutdown, "_message") as send,
              patch.object(stop_resume, "stop_unit_workers") as stop,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
            arguments = ["pause", director.name, "--keep-workers", "--why", "maintenance"]
            self.assertEqual(shutdown.main(arguments), 2)

        self.assertEqual(staff.by_id(director.id), director)
        check_peer.assert_called_once()
        self.assertEqual(errors.getvalue(),
                         "selected: --keep-workers refused. The running Codex hook is unverified. Use the default pause.\n")
        send.assert_not_called()
        stop.assert_not_called()

    def test_plain_pause_stops_the_worker_and_leaves_the_director_running(self) -> None:
        owner = fixture_member("showrunner", name="production")
        director = fixture_member("unit", name="selected", parent=owner.id,
                                  worktree=staff.PresentWorktree("natedev", self.root))
        child = fixture_member("worker", name="impl", parent=director.id)
        world = PaneWorld()
        world.setup(self)
        world.add(director, "w1:p0")
        world.add(child, "w1:p1")
        with (patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(restart, "stop_row", side_effect=world.stop),
              patch.object(shutdown, "_message", return_value={"kind": "sent"}),
              redirect_stdout(io.StringIO())):
            self.assertEqual(shutdown.main(["pause", director.name, "--why", "maintenance"]), 0)
        paused = staff.by_id(director.id)
        assert paused is not None and isinstance(paused.paused, staff.Paused)
        self.assertFalse(paused.paused.keep_workers)
        self.assertEqual(world.stops, [child.current_session])
        self.assertEqual(set(world.foreground), {"w1:p0"})

    def test_stopped_kept_worker_resume_restores_the_pause_after_rejection(self) -> None:
        owner = fixture_member("showrunner", name="production")
        director = local_unit("selected", owner.id)
        paused = staff.pause(str(director.id), "maintenance", keep_workers=True)
        for delivered in (False, True):
            def send_continuation(*_args: object, **_kwargs: object) -> restart_support.MessageSendOutcome:
                self.assertEqual(staff.by_id(director.id), pending_resume_row(paused))
                if delivered:
                    return {"kind": "sent"}
                return {"kind": "rejected", "reason": "fixture socket miss"}

            with (self.subTest(delivered=delivered),
                  patch.object(herdr, "reboot_lock", side_effect=ExitStack),
                  patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
                  patch.object(stop_resume, "resume",
                               return_value=stop_resume.ClaudeUp(director.current_session, "w1:p0", "claude2")) as start,
                  patch.object(shutdown, "_message", side_effect=send_continuation) as send,
                  patch.object(shutdown_record, "remove_started") as remove,
                  redirect_stdout(io.StringIO())):
                self.assertEqual(shutdown.main(["resume", director.name]), 0 if delivered else 1)
            start.assert_called_once_with(str(director.id), why="resumed by name", to=None, keep_workers=True)
            assert isinstance(paused.paused, staff.Paused)
            send.assert_called_once_with(pending_resume_row(paused), "Continue where you stopped.", require_live=True,
                                         key=f"agents-resume:{director.id}:{paused.paused.since}")
            if delivered:
                remove.assert_called_once_with([str(director.id)])
            else:
                remove.assert_not_called()
            self.assertEqual(staff.by_id(director.id), director if delivered else paused)

    def test_kept_worker_resume_uses_the_live_staff_route_on_retry(self) -> None:
        owner = fixture_member("showrunner", name="production")
        director = local_unit("selected", owner.id)
        paused = staff.pause(str(director.id), "maintenance", keep_workers=True)
        live = stop_resume.ClaudeUp(director.current_session, "w1:p0", "claude2")

        with (patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()) as probe,
              patch.object(stop_resume, "resume", return_value=live) as start,
              patch.object(restart_support, "_send_command", return_value=["send.py"]),
              patch.object(restart_support, "_deliver_message",
                           side_effect=[RuntimeError("socket unavailable"), {"kind": "sent"}]) as send,
              patch.object(shutdown_record, "remove_started") as remove,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            self.assertEqual(shutdown.main(["resume", director.name]), 1)
            self.assertEqual(staff.by_id(director.id), pending_resume_row(paused))
            remove.assert_not_called()
            self.assertEqual(shutdown.main(["resume", director.name]), 0)
        start.assert_called_once()
        probe.assert_called_once()
        remove.assert_called_once_with([str(director.id)])
        assert isinstance(paused.paused, staff.Paused)
        argv = ["send.py", "--to", str(director.id), "--from", "shutdown", "--summary", "agents lifecycle",
                "--recipient-kind", "unit", "--key", f"agents-resume:{director.id}:{paused.paused.since}", "--once-per-key"]
        self.assertEqual(send.call_args_list, [call(argv, str(director.id), "Continue where you stopped.")] * 2)
        self.assertEqual(staff.by_id(director.id), director)


    def test_resume_keeps_pending_after_a_lost_peer_reply_and_recovers_the_receipt(self) -> None:
        owner = fixture_member("showrunner", name="production")
        director = local_unit("selected", owner.id)
        paused = staff.pause(str(director.id), "maintenance", keep_workers=True)
        pending = pending_resume_row(paused)
        assert isinstance(pending.resume_pending, staff.ResumePending)
        key = pending.resume_pending.key
        origin_state = self.root / "origin-messages"
        peer_state = self.root / "peer-messages"
        attempts = 0
        peer_live = True
        receipt_visible = False

        def invoke_sender(args: list[str], text: str) -> subprocess.CompletedProcess[str]:
            output, errors = io.StringIO(), io.StringIO()
            with (patch.object(sys, "stdin", io.StringIO(text)),
                  redirect_stdout(output), redirect_stderr(errors)):
                code = message_send.main(args)
            return subprocess.CompletedProcess(args, code, output.getvalue(), errors.getvalue())

        def run_sender(command: list[str], *, input: str, **_options: object) -> subprocess.CompletedProcess[str]:
            return invoke_sender(command[1:], input)

        def route(*_args: object, **_kwargs: object) -> message_send.RemoteDelivery:
            if not peer_live:
                message_send.usage_error(f"no live session answers to staff ID {director.id}")
            return message_send.RemoteDelivery("mac", director.id)

        def ssh(command: list[str], text: str, _timeout: float) -> tuple[int, str, str]:
            nonlocal attempts
            self.assertEqual(command[3], "mac")
            args = shlex.split(command[-1])[2:]
            if args == ["once-receipt", key]:
                if not receipt_visible:
                    return 255, "", "fixture receipt unavailable"
                with patch.object(message_send, "STATE", peer_state):
                    result = invoke_sender(args, "")
                return result.returncode, result.stdout, result.stderr
            attempts += 1
            self.assertEqual(message_send.read_key_states()[key].get("once_remote"),
                             {"host": "mac", "recipient": director.id})
            if attempts == 1:
                self.assertEqual(text, "Continue where you stopped.")
                with patch.object(message_send, "STATE", peer_state):
                    message_send.record_once(key)
                return 255, "", "fixture lost reply"
            return 3, f"FAILED: {message_send.BEFORE_ACCEPTANCE}no live staff recipient\n", ""

        live = stop_resume.ClaudeUp(director.current_session, "w1:p0", "claude2")
        arguments = ["resume", director.name]
        with (patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(stop_resume, "running_on_account", return_value=live),
              patch.object(restart_support, "_send_command", return_value=["send.py"]),
              patch.object(restart_support, "subprocess", SimpleNamespace(run=run_sender)),
              patch.object(shutdown_record, "remove_started"),
              patch.object(message_send, "STATE", origin_state),
              patch.object(message_send, "resolve_recipient", side_effect=route) as resolve,
              patch.object(roster, "roster", return_value=roster.Roster([], [])),
              patch.object(message_send, "run", side_effect=ssh),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(shutdown.main(arguments), 1)
            self.assertEqual(staff.by_id(director.id), pending)
            self.assertEqual(shutdown.main(arguments), 1)
            self.assertEqual(staff.by_id(director.id), pending)
            peer_live = False
            self.assertEqual(shutdown.main(arguments), 1)
            self.assertEqual(staff.by_id(director.id), pending)
            self.assertNotIn(": active", output.getvalue())

            receipt_visible = True
            resolve.reset_mock()
            self.assertEqual(shutdown.main(arguments), 0)
            resolve.assert_not_called()
        self.assertEqual(staff.by_id(director.id), director)
        self.assertEqual(attempts, 2)
        self.assertEqual(output.getvalue(), "selected: active\n")


class ProductionResumeTests(StaffTestCase):
    def test_resume_recovers_a_saved_continuation_before_the_active_path(self) -> None:
        director = local_unit("selected", fixture_member("showrunner", name="production").id)
        pause = staff.Paused("2026-11-24T08:31:00-08:00", "director", "review")
        _ = staff.set_hold(str(director.id), pause)
        pending = staff.begin_resume(director.id, pause)
        assert isinstance(pending.resume_pending, staff.ResumePending)

        with (patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(stop_resume, "resume") as start,
              patch.object(quota_state, "no_worker_mode", return_value=False),
              patch.object(shutdown, "_message", return_value={"kind": "accepted"}) as send,
              patch.object(shutdown_record, "remove_started") as remove,
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(shutdown.main(["resume", director.name]), 0)

        start.assert_not_called()
        send.assert_called_once_with(pending, "Continue where you stopped. Resume your existing workers. Do not open new workers.",
                                     key=pending.resume_pending.key)
        remove.assert_called_once_with([str(director.id)])
        self.assertEqual(output.getvalue(), "selected: active\n")
        self.assertEqual(staff.by_id(director.id), director)

    def test_production_resume_reads_the_pause_mode_after_the_previous_resume(self) -> None:
        owner = fixture_member("showrunner", name="production")
        units = [local_unit(name, owner.id) for name in ("alpha", "beta")]
        pause = staff.Paused("2026-11-24T08:31:00-08:00", "director", "review", keep_workers=True)
        first, second = [staff.set_hold(str(row.id), pause) for row in sorted(units, key=lambda row: row.id)]
        plain_pause = replace(pause, keep_workers=False)

        def send(row: staff.StaffRow, _text: str, *, require_live: bool = False, key: str) -> restart_support.MessageSent:
            self.assertEqual(key, f"agents-resume:{row.id}:{pause.since}")
            if row.id == first.id:
                self.assertTrue(require_live)
                _ = staff.set_hold(str(second.id), plain_pause)
            return {"kind": "sent"}

        with (patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(shutdown, "_paused_resume_needs_message", return_value=True),
              patch.object(quota_state, "no_worker_mode", return_value=False),
              patch.object(shutdown, "_message", side_effect=send) as messages,
              patch.object(shutdown_record, "remove_started"), redirect_stdout(io.StringIO())):
            self.assertEqual(shutdown.main(["resume", "--production", owner.name]), 0)

        self.assertEqual(messages.call_args_list, [call(pending_resume_row(first), "Continue where you stopped.", require_live=True,
                                                     key=f"agents-resume:{first.id}:{pause.since}"),
            call(pending_resume_row(replace(second, paused=plain_pause)),
                 "Continue where you stopped. Resume your existing workers. Do not open new workers.",
                 key=f"agents-resume:{second.id}:{pause.since}")])

    def test_production_resume_continues_after_a_held_row(self) -> None:
        owner = fixture_member("showrunner", name="production")
        units = [local_unit(name, owner.id) for name in ("alpha", "beta", "gamma")]
        pause = staff.Paused("2026-11-24T08:31:00-08:00", "director", "review")
        first, held, last = [staff.set_hold(str(row.id), pause) for row in sorted(units, key=lambda row: row.id)]
        lock = self.staff_file.parent / "rows" / f"{held.id}.lock"
        lock.parent.mkdir(exist_ok=True)
        holder = f"agents move {held.name} claude2"

        with (lock.open("w") as stream, redirect_stdout(io.StringIO()) as output,
              redirect_stderr(io.StringIO()) as errors, patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(shutdown, "_paused_resume_needs_message", return_value=True),
              patch.object(quota_state, "no_worker_mode", return_value=False),
              patch.object(shutdown, "_message", return_value={"kind": "sent"}) as send,
              patch.object(shutdown_record, "remove_started")):
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            json.dump({"pid": os.getpid(), "command": holder}, stream)
            stream.flush()
            self.assertEqual(shutdown.main(["resume", "--production", owner.name]), 2)

        self.assertEqual(output.getvalue().splitlines(), [f"{first.name}: active", f"{last.name}: active"])
        self.assertEqual(errors.getvalue().splitlines(),
                         [f"shutdown: StaffRefused: {held.name}: another operation holds this row (pid {os.getpid()}: {holder})"])
        message = "Continue where you stopped. Resume your existing workers. Do not open new workers."
        self.assertEqual(send.call_args_list, [call(pending_resume_row(row), message, key=f"agents-resume:{row.id}:{pause.since}")
                                               for row in (first, last)])
        self.assertEqual(staff.by_id(first.id), replace(first, paused=staff.Active()))
        self.assertEqual(staff.by_id(held.id), held)
        self.assertEqual(staff.by_id(last.id), replace(last, paused=staff.Active()))


class ProducerCommandsTests(unittest.TestCase):
    def world(self) -> test_stop_resume.StopResumeTests:
        case = test_stop_resume.StopResumeTests("runTest")
        case.setUp()
        self.addCleanup(case.doCleanups)
        return case

    def register(self, case: test_stop_resume.StopResumeTests) -> str:
        identity = case.entry["session_id"]
        directory = case.root / "sessions"
        directory.mkdir(exist_ok=True)
        _ = (directory / "123.json").write_text(json.dumps({
            "pid": 123, "sessionId": identity, "name": "alpha",
            "messagingSocketPath": "", "updatedAt": 1, "procStart": "generation-1"}))
        case.live.return_value = sessions.LiveSessionProcess(123)

        def delivered(pid: int, number: int) -> None:
            if (pid, number) == (123, signal.SIGTERM):
                (directory / "123.json").unlink()
                case.live.return_value = sessions.SessionNotLive()
                case.process.return_value = sessions.SessionNotLive()

        case.kill.side_effect = delivered

        def probe(pid: int, number: int) -> None:
            if number:
                case.kill(pid, number)

        _ = case.enterContext(patch.object(os, "kill", side_effect=probe))
        original = case.client.result

        def process_info(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
            if arguments == ("pane", "process-info", "--pane", "w1:p9"):
                return {"process_info": {"shell_pid": 998042, "foreground_process_group_id": 999,
                    "foreground_processes": [{"pid": 999, "name": "codex", "argv": ["codex"]}]}}
            if arguments == ("pane", "process-info", "--pane", "w1:p2") and (directory / "123.json").is_file():
                return {"process_info": {"shell_pid": 998042, "foreground_process_group_id": 123,
                    "foreground_processes": [{"pid": 123, "name": "claude", "argv": ["claude"]}]}}
            return original(*arguments, deadline=deadline)

        _ = case.enterContext(patch.object(case.client, "result", side_effect=process_info))
        return identity

    def test_stop_selects_the_producer_process_with_duplicate_or_unreported_panes(self) -> None:
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"USER_ZONE": "UTC"})))
        with self.subTest(selection="registry-references"):
            case = self.world()
            identity = case.entry["session_id"]
            other = fixture_runtime_id("registry-display-name")
            registered = [{"sessionId": other, "name": "registry-worker"}]
            with patch.object(sessions, "running_sessions", return_value=registered):
                self.assertEqual(stop_resume.stop_target("registry-worker"),
                                 stop_resume.SessionNotFound("registry-worker"))
                self.assertEqual(stop_resume.stop_target(other), other)
                registered[0]["name"] = identity
                self.assertEqual(stop_resume.stop_target(identity), identity)
                registered[0]["name"] = case.entry["name"]
                self.assertEqual(stop_resume.stop_target(case.entry["name"]), identity)
            case.kill.assert_not_called()
            case.doCleanups()

        for selection in ("duplicate-label", "registry-only"):
            with self.subTest(selection=selection):
                case = self.world()
                identity = self.register(case)
                if selection == "duplicate-label":
                    _ = fixture_member("producer", name="alpha", runtime_id=identity)
                    case.client.rows.append({"pane_id": "w1:p8", "terminal_id": "other-terminal",
                        "tab_id": "other-tab", "workspace_id": "w1", "label": "alpha",
                        "agent_session": {"kind": "id", "value": fixture_runtime_id("stray")}})
                else:
                    _ = case.client.rows[0].pop("agent_session")
                    pane_record.save("agents", {})
                    rejected = io.StringIO()
                    with redirect_stdout(rejected):
                        status = shutdown.main(["stop", "alpha"])
                    self.assertEqual((status, rejected.getvalue().strip(), case.kill.call_args_list),
                                     (2, "alpha: no session on this machine", []))
                output = io.StringIO()
                with patch.object(herdr, "native_process", NATIVE_PROCESS), redirect_stdout(output):
                    status = shutdown.main(["stop", identity if selection == "registry-only" else "alpha"])
                self.assertEqual(status, 0, output.getvalue())
                self.assertEqual(case.kill.call_args_list, [call(123, signal.SIGTERM)])
                self.assertIn(f"{identity}: stopped pid 123", output.getvalue())
                self.assertEqual(case.client.closed, [])
                case.doCleanups()

        from scripts.agents.test_shutdown_cli import DIRECTOR, RetireUnitTests
        from scripts.copies import copies
        from scripts.lib import conf

        case = RetireUnitTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        unit = shutdown.retirement_find_unit("alpha", "alpha")
        parent = staff.snapshot().parent_of(unit.staff_member)
        assert parent is not None
        member = replace(unit.staff_member, id=staff.StaffId(fixture_runtime_id("fixed-retiring-holder")))
        self.assertNotEqual(member.id, member.current_session)
        unit = replace(unit, staff_member=member)
        record = staff.StaffSnapshot((parent, member))
        holds = Path(os.environ["BUILD_HOLD_DIR"])
        fixed_hold = (holds / DIRECTOR).rename(holds / member.id)
        settings = conf.read("production")
        token = "a" * 32
        assert isinstance(member.worktree, staff.PresentWorktree)
        claim = staff.RetirementCheckoutClaim(token, member.worktree.machine, unit.worktree.resolve(), unit.worktree)
        authority = staff.StaffSnapshot((parent,), retirement_cleanup={member.id: claim})
        with (patch.object(staff, "authority_snapshot", return_value=authority),
              patch.object(staff, "require_stopped"),
              patch.object(shutdown, "retirement_remove", return_value=[]) as remove,
              patch.object(copies, "remove_trees") as trees, redirect_stdout(io.StringIO()) as output):
            code = shutdown.retirement_clear_worktree(unit, settings=settings, record=record,
                pane_workers=[], pane=herdr.NoPane("alpha"), cleanup_token=token)
        self.assertIs(code, shutdown.RetirementResult.COMPLETE, output.getvalue())
        self.assertIn(["build_hold.py", "release", "--holder", member.id], case.calls)
        self.assertFalse(fixed_hold.exists())
        remove.assert_called_once()
        trees.assert_called_once_with(str(member.id))

        case.doCleanups()
        from scripts.herdr.test_worker_panes import WorkerPaneTests

        case = WorkerPaneTests("runTest")
        case.setUp()
        self.addCleanup(case.doCleanups)
        _ = case.enterContext(patch.object(pane_record, "RECORD_DIR", pane_launch.record_directory()))
        owner = case.worker("selected-native")
        foreign = replace(owner, id=staff.StaffId("foreign-native"),
                          current_session=staff.StaffId("019b3a40-4250-7000-8000-000000000199"))
        case.world.add(owner, "w1:p7", label="misleading-current")
        case.world.add(foreign, "w1:p8", label=owner.name)
        case.world.locations["w1:p7"]["agent_session"] = {"value": "stale-report"}
        case.world.locations["w1:p8"]["agent_session"] = {"value": owner.current_session}
        case.world.record(owner, "w1:p8")
        entries = pane_record.read("agents")
        _ = entries.pop("w1:p7", None)
        pane_record.save("agents", entries)

        with self.subTest(record="reused pane"):
            self.assertEqual(shutdown.retirement_pane(owner, staff.snapshot()),
                             shutdown.RetiringPane("agents", "w1:p7", "terminal-w1:p7"))


    def test_stray_cleanup_uses_the_proved_owner_and_keeps_a_codex_parents_pane(self) -> None:
        world = self.world()
        client = world.client
        codex = fixture_runtime_id("stray-codex-parent")
        claude = world.entry["session_id"]
        pane = "w1:p2"
        terminal = "w1:p2-terminal"
        receipt = world.root / "panes/.producer-admission-alpha"
        _ = receipt.write_text(json.dumps({"pane": pane, "terminal": terminal}))
        native = {456: herdr.NativeAgentProcess(herdr.PaneSessionReport(codex), "start-codex", {}),
                  457: herdr.NativeAgentProcess(herdr.EnvironmentThread(claude), "start-claude", {})}
        observed = {codex: herdr.LiveConversation("codex", (456,)),
                    claude: herdr.LiveConversation("claude", (457,))}
        def read_native(pid: int, *_args: object) -> herdr.NativeAgentProcess:
            return native[pid]

        read = client.result
        with (codex_foreground_cases(world.root) as cases,
              patch.object(client, "pane_activity", return_value=herdr.PaneRunning(("codex", "claude"))),
              patch.object(herdr, "read_conversation", side_effect=observed.__getitem__),
              patch.object(herdr, "native_process", side_effect=read_native),
              patch.object(stop_resume, "producer_conflicts", return_value=[(claude, "")]),
              patch.object(shutdown, "save_producer_cleanup")):
            for case in cases:
                def result(*args: str, deadline: float = math.inf) -> dict[str, object]:
                    if args == ("pane", "process-info", "--pane", pane):
                        return {"process_info": case.info}
                    return read(*args, deadline=deadline)

                with (self.subTest(case=case.name), patch.object(client, "result", side_effect=result),
                      patch.object(shutdown, "finish_producer_cleanup", return_value=0) as finish):
                    self.assertEqual(shutdown.stray_producer_panes(client, codex),
                                     [shutdown.StrayProducerPane(pane, terminal)] if case.owner_proved else [])
                    self.assertEqual(shutdown.remove_stray_producer("alpha", claude), 0)
                    cleanup = cast(shutdown.PendingProducerCleanup, finish.call_args.args[1])
                    self.assertEqual(cleanup.panes, ())
                    self.assertFalse(cleanup.admission_matches)
        self.assertEqual(client.closed, [])

    def test_remove_stray_preserves_the_real_producer_and_completes_a_rerun(self) -> None:
        for target, failure_step in (("stray", ""), ("current", ""), ("split", ""), ("pane-admission", ""),
                ("other-admission", ""), ("foreign-session-on-pane", ""), ("no-row", ""), ("unrelated-unproved", ""),
                ("unretained-admission", ""),
                ("transcript-failure", "transcript"), ("pane-failure", "pane"),
                ("stop-progress-failure", "stop-progress"), ("transcripts-only", "")):
            with self.subTest(target=target):
                case = self.world()
                identity = self.register(case)
                current = identity if target == "current" else fixture_runtime_id("real-alpha")
                expected = (() if target == "no-row" else
                            (fixture_member("producer", name="alpha", runtime_id=current),))
                if target == "split":
                    case.client.rows.append({"pane_id": "w1:p8", "terminal_id": "other-terminal",
                        "tab_id": "w1:t9", "workspace_id": "w1", "label": "other"})
                elif target == "unrelated-unproved":
                    case.client.rows.append({"pane_id": "w1:p9", "terminal_id": "unknown-terminal",
                        "tab_id": "unknown-tab", "workspace_id": "w1", "label": "unknown"})
                receipt = case.root / "panes/.producer-admission-alpha"
                if target == "unretained-admission" or failure_step:
                    pane_record.save("agents", {})
                if failure_step in ("pane", "stop-progress"):
                    _ = case.client.rows[0].pop("agent_session")
                saved = ({"pane": "w1:p2", "terminal": "w1:p2-terminal"}
                         if target == "unretained-admission" or failure_step else
                         {"pane": "w1:p2"} if target == "pane-admission" else
                         {"session_id": fixture_runtime_id("other-admission"), "pane": "w1:p8"}
                         if target == "other-admission" else
                         {"session_id": fixture_runtime_id("other-admission"), "pane": "w1:p2",
                          "terminal": "w1:p2-terminal"} if target == "foreign-session-on-pane" else
                         {"session_id": identity, "pane": "w1:p2"})
                _ = receipt.write_text(json.dumps(saved))
                transcripts: list[Path] = []
                for account in (".claude3", ".claude4"):
                    folder = case.root / account / "projects/private"
                    folder.mkdir(parents=True)
                    path = folder / f"{identity}.jsonl"
                    _ = path.write_text("retained transcript\n")
                    transcripts.append(path)
                if target == "transcripts-only":
                    (case.root / "sessions/123.json").unlink()
                    case.live.return_value = sessions.SessionNotLive()
                    case.process.return_value = sessions.SessionNotLive()
                    case.client.rows.clear()
                    pane_record.save("agents", {})
                    receipt.unlink()
                output = io.StringIO()
                with patch.object(herdr, "native_process", NATIVE_PROCESS), redirect_stdout(output):
                    if failure_step:
                        unlink = Path.unlink

                        def fail_transcript(path: Path, missing_ok: bool = False) -> None:
                            if path == transcripts[-1]:
                                raise OSError("fixture transcript deletion failure")
                            unlink(path, missing_ok=missing_ok)

                        def fail_stop_progress(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
                            if path.name == f".producer-cleanup-alpha-{identity}" and json.loads(text)["step"] == "admission":
                                raise OSError("fixture stop progress failure")
                            atomic_file.write_text_atomic(path, text, new_file_mode=new_file_mode)

                        with ExitStack() as failure:
                            if failure_step == "transcript":
                                _ = failure.enter_context(patch.object(Path, "unlink", new=fail_transcript))
                            elif failure_step == "stop-progress":
                                _ = failure.enter_context(patch.object(shutdown, "write_text_atomic", new=fail_stop_progress))
                            else:
                                _ = failure.enter_context(patch.object(case.client, "close_retained_pane", return_value=False))
                            failed = shutdown.main(["remove-stray", "alpha", identity])
                        self.assertNotEqual(failed, 0)
                        pending = herdr.json_object(cast(object, json.loads(
                            (receipt.parent / f".producer-cleanup-alpha-{identity}").read_text())), "pending cleanup")
                        self.assertEqual(pending["session"], identity)
                        self.assertEqual(pending["processes"], [{"pid": 123, "started": "generation-1", "kind": "claude"}])
                        self.assertEqual(pending["panes"], [{"pane": "w1:p2", "tab": "w1:t9", "terminal": "w1:p2-terminal"}])
                        self.assertEqual(pending["admission"], saved)
                        self.assertTrue(pending["admission_matches"])
                    status = shutdown.main(["remove-stray", "alpha", identity])
                    if failure_step:
                        self.assertIn(f"{identity}: removed stray", output.getvalue())
                    if target != "current":
                        repeated = shutdown.main(["remove-stray", "alpha", identity])
                        self.assertEqual(repeated, 0, output.getvalue())
                if target == "current":
                    self.assertNotEqual(status, 0)
                    self.assertEqual(case.kill.call_args_list, [])
                    self.assertEqual(case.client.closed, [])
                    self.assertEqual([path.read_text() for path in transcripts], ["retained transcript\n"] * 2)
                    self.assertEqual(json.loads(receipt.read_text())["session_id"], identity)
                elif target == "transcripts-only":
                    self.assertEqual(status, 0, output.getvalue())
                    self.assertEqual(case.kill.call_args_list, [])
                    self.assertEqual(case.client.closed, [])
                    self.assertEqual(sessions.transcript_locations(identity), [])
                    self.assertIn(f"{identity}: removed stray", output.getvalue())
                    self.assertIn(f"{identity}: unchanged", output.getvalue())
                else:
                    self.assertEqual(status, 0, output.getvalue())
                    self.assertEqual(case.kill.call_args_list, [call(123, signal.SIGTERM)])
                    self.assertEqual(case.client.closed, ["w1:p2"])
                    self.assertEqual(sessions.transcript_locations(identity), [])
                    if target in ("other-admission", "foreign-session-on-pane"):
                        self.assertEqual(json.loads(receipt.read_text()), saved)
                    else:
                        self.assertEqual(list(receipt.parent.glob(receipt.name)), [])
                    self.assertIn(f"{identity}: unchanged", output.getvalue())
                    if target == "split":
                        self.assertEqual([pane["pane_id"] for pane in case.client.panes()], ["w1:p8"])
                    elif target == "unrelated-unproved":
                        self.assertEqual([pane["pane_id"] for pane in case.client.panes()], ["w1:p9"])
                self.assertEqual(staff.initial_snapshot().rows, expected)
                case.doCleanups()
