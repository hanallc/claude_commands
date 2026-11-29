"""Test account selection and the Linux pidfd stop."""
from __future__ import annotations

import os
import select
import signal
import tempfile
import time
import unittest
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from scripts.lib import process_stop
from scripts.lib.process_stop import ProcessLifetime
from scripts.production import codex_hard_stop
from scripts.production.codex_hard_stop_test_support import isolated_hard_stop, write_process


class CodexHardStopTests(unittest.TestCase):
    def test_stops_only_readable_processes_with_the_matching_home_except_claude(self) -> None:
        root = self.enterContext(isolated_hard_stop())
        home = root / ".codex2"
        remote = root / "remote" / "sub"
        remote.mkdir(parents=True)
        (root / "link").symlink_to(remote, target_is_directory=True)
        home.mkdir()
        (root / ".codex20").mkdir()
        (root / "legacy").mkdir()
        (root / "legacy" / ".codex").symlink_to(home, target_is_directory=True)
        (remote / ".codex").mkdir()
        (remote.parent / home.name).mkdir()
        isolated_root = root / "isolated-root"
        (isolated_root / home.relative_to("/")).mkdir(parents=True)
        account = b"CODEX_HOME=" + os.fsencode(home)
        other = account + b"0"
        # Each row gives the PID, parent, command, and account environment.
        for pid, parent, command, environment in (
            (10, 1, b"/opt/codex\0resume", account),
            (11, 10, b"/usr/bin/python3\0tool.py", account),
            (12, 11, b"/usr/bin/git", b""),
            (13, 1, b"/opt/codex\0app-server", account + b"/"),
            (14, 10, b"/opt/codex\0--no-daemon", other),
            (15, 14, b"/usr/bin/git", b""),
            (16, 10, b"/opt/claude", account),
            (17, 16, b"/usr/bin/git", b""),
            (18, 1, b"/opt/codex\0resume", b"OTHER_" + account),
            (19, 10, b"/opt/codex\0--no-daemon", account),
            (20, 13, b"/usr/bin/git", account),
            (21, 1, b"/usr/bin/python3\0tool.py", account),
            (22, 10, b"/opt/codex\0resume", b""),
            (23, 10, b"/opt/codex\0resume", b"CODEX_HOME=" + os.fsencode(root / "link" / ".." / home.name)),
            (24, 10, b"/opt/codex\0resume", b"CODEX_HOME=.codex2"),
            (25, 1, b"/bin/bash", account),
            (26, 25, b"/usr/bin/git", account),
            (27, 1, b"codex\0resume", account),
            (28, 1, b"/opt/codex", account),
            (29, 12, b"/usr/bin/git", account),
            (30, 1, b"/opt/codex", account),
            (31, 1, b"/opt/codex", b"HOME=" + os.fsencode(root / "legacy")),
            (32, 1, b"/opt/codex", b"HOME=" + os.fsencode(remote)),
            (33, 1, b"/opt/codex", other + b"\0HOME=" + os.fsencode(root / "legacy")),
        ):
            environ = write_process(root, pid, parent, command, environment,
                                     executable="/bin/bash" if pid == 27 else "")
            if pid == 19:
                environ.unlink()
                environ.mkdir()
            if pid in (28, 30):
                process_root = environ.with_name("root")
                process_root.unlink()
                if pid == 28:
                    process_root.symlink_to(isolated_root, target_is_directory=True)

        attempted: list[int] = []

        def kill(process: ProcessLifetime) -> None:
            attempted.append(process.pid)
            if process.pid == 20:
                raise PermissionError("fixture refused the signal")

        report = codex_hard_stop.stop(home, root=root, kill=kill)

        self.assertCountEqual(attempted, [10, 11, 13, 20, 29, 31])
        self.assertCountEqual(report.killed, [10, 11, 13, 29, 31])
        failures = {failure.pid: failure.reason for failure in report.failures}
        self.assertEqual(set(failures), {19, 20, 24, 30})
        self.assertIn("cannot read process", failures[19])
        self.assertIn("fixture refused the signal", failures[20])
        self.assertIn("CODEX_HOME is relative", failures[24])
        self.assertIn("cannot read process", failures[30])

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_live_stop_refuses_a_pinned_process_after_its_home_changes(self) -> None:
        pid = 12001
        for change_after, changed in (("pin", "home"), ("SIGSTOP", "home"),
                                      ("pin", "command"), ("SIGSTOP", "command")):
            with self.subTest(change_after=change_after, changed=changed):
                root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                home, other = root / "target", root / "other"
                home.mkdir()
                other.mkdir()
                environ = write_process(root, pid, 1, b"/opt/codex", b"CODEX_HOME=" + os.fsencode(home))
                thread = root / str(pid) / "task" / str(pid)
                thread.mkdir(parents=True)
                signals: list[signal.Signals] = []

                def change_process() -> None:
                    if changed == "home":
                        _ = environ.write_bytes(b"CODEX_HOME=" + os.fsencode(other) + b"\0")
                    else:
                        executable = environ.with_name("exe")
                        executable.unlink()
                        executable.symlink_to("/bin/bash")

                @contextmanager
                def pin(process: ProcessLifetime) -> Generator[int]:
                    self.assertEqual(process.pid, pid)
                    if change_after == "pin":
                        change_process()
                    yield 1

                def signal_process(descriptor: int, sent: signal.Signals) -> None:
                    self.assertEqual(descriptor, 1)
                    signals.append(sent)
                    if sent is signal.SIGSTOP:
                        _ = (thread / "status").write_text("State:\tT (stopped)\n")
                        if change_after == "SIGSTOP":
                            change_process()

                with (mock.patch.object(codex_hard_stop, "proc_root", return_value=root),
                      mock.patch.object(codex_hard_stop, "pin_process", side_effect=pin),
                      mock.patch.object(signal, "pidfd_send_signal", side_effect=signal_process)):
                    report = codex_hard_stop.stop_live(home)

                self.assertEqual(report.killed, ())
                self.assertEqual([failure.pid for failure in report.failures], [pid])
                self.assertIn("no longer matches", report.failures[0].reason)
                self.assertEqual(signals, [] if change_after == "pin" else [signal.SIGSTOP, signal.SIGCONT])

    def test_pinned_stop_signals_only_the_matching_process_and_checks_its_exit(self) -> None:
        for expires in (False, True):
            with self.subTest(expires=expires), isolated_hard_stop() as root:
                target, other, blocked, skipped = 12001, 12002, 12003, 12004
                home, other_home = root / "target", root / "other"
                home.mkdir()
                other_home.mkdir()
                session = "65729842-68a2-440e-bf69-4a665691de89"
                command = b"/opt/codex\0resume\0" + session.encode()
                environment = b"CODEX_HOME=" + os.fsencode(home)
                if expires:
                    _ = write_process(root, skipped, 1, command, environment)
                    _ = write_process(root, blocked, skipped, b"/usr/bin/python3", environment)
                    blocked_thread = root / str(blocked) / "task" / str(blocked)
                    blocked_thread.mkdir(parents=True)
                    _ = (blocked_thread / "status").write_text("State:\tD (disk sleep)\n")
                _ = write_process(root, target, blocked if expires else 1,
                                  b"/usr/bin/git" if expires else command, environment)
                _ = write_process(root, other, 1, b"/opt/codex", b"CODEX_HOME=" + os.fsencode(other_home))
                thread = root / str(target) / "task" / str(target)
                thread.mkdir(parents=True)
                signals: list[tuple[int, signal.Signals]] = []
                received: list[tuple[ProcessLifetime, ...]] = []
                pinned = ProcessLifetime(target, str(target))
                blocked_lifetime = ProcessLifetime(blocked, str(blocked))
                descriptor = 7
                blocked_descriptor = 8
                now = 0.0
                pauses: list[float] = []

                def save(processes: tuple[codex_hard_stop.CodexTreeProcess, ...]) -> None:
                    received.append(tuple(process.member.lifetime for process in processes))

                @contextmanager
                def pin(process: ProcessLifetime) -> Generator[int]:
                    self.assertIn(process, (pinned, blocked_lifetime) if expires else (pinned,))
                    yield descriptor if process == pinned else blocked_descriptor

                def signal_process(fd: int, sent: signal.Signals) -> None:
                    self.assertEqual(len(received), 1)
                    self.assertCountEqual(received[0], [pinned, blocked_lifetime, ProcessLifetime(skipped, str(skipped))]
                                          if expires else [pinned])
                    signals.append((fd, sent))
                    if fd == descriptor and sent is signal.SIGSTOP:
                        _ = (thread / "status").write_text("State:\tT (stopped)\n")

                def sleep(seconds: float) -> None:
                    nonlocal now
                    pauses.append(seconds)
                    now += 100

                register = mock.Mock()
                unregister = mock.Mock()
                poll = mock.Mock(return_value=[(descriptor, select.POLLIN)])
                observer = mock.Mock(spec=select.poll, register=register, unregister=unregister, poll=poll)
                with (mock.patch.object(codex_hard_stop, "pin_process", side_effect=pin) as pins,
                      mock.patch.object(signal, "pidfd_send_signal", side_effect=signal_process, create=True),
                      mock.patch.object(select, "poll", return_value=observer),
                      mock.patch.object(time, "monotonic", side_effect=lambda: now),
                      mock.patch.object(time, "sleep", side_effect=sleep)):
                    report = codex_hard_stop.stop_live(home, before_signal=save)

                self.assertEqual(report.killed, (target,))
                self.assertEqual(report.awaiting_exit, ())
                register.assert_called_once_with(descriptor, select.POLLIN)
                unregister.assert_called_once_with(descriptor)
                expected_signals = [(descriptor, signal.SIGSTOP), (descriptor, signal.SIGKILL)]
                if expires:
                    self.assertEqual(len(pauses), 1)
                    self.assertEqual(pins.call_args_list, [mock.call(pinned), mock.call(blocked_lifetime)])
                    self.assertEqual([failure.pid for failure in report.failures], [blocked, skipped])
                    self.assertIn("the account stop deadline expired", report.failures[1].reason)
                    self.assertEqual(signals, [*expected_signals, (blocked_descriptor, signal.SIGSTOP),
                                               (blocked_descriptor, signal.SIGCONT)])
                    poll.assert_called_once_with(0)
                else:
                    pins.assert_called_once_with(pinned)
                    self.assertEqual(signals, expected_signals)
                    self.assertEqual(report.failures, ())
                    self.assertEqual(received, [(pinned,)])
