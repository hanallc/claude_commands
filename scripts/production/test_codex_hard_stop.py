"""Test account selection and the Linux pidfd stop."""
from __future__ import annotations

import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from scripts.lib import process_stop
from scripts.lib.process_stop import ProcessLifetime
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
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

        self.assertCountEqual(attempted, [10, 11, 13, 20, 29])
        self.assertCountEqual(report.killed, [10, 11, 13, 29])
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

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_real_stop_kills_the_child_with_the_matching_home_and_leaves_the_other_child(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = root / "target"
        proc = root / "proc"
        proc.mkdir()
        executable = shutil.copy2(sys.executable, root / "codex")
        processes: list[subprocess.Popen[str]] = []
        try:
            for account in (home, root / "other"):
                account.mkdir()
                child = subprocess.Popen(
                    ["codex", "-I", "-S", "-c", "import sys; print('ready', flush=True); sys.stdin.read()"],
                    executable=executable, env={**os.environ, "CODEX_HOME": str(account)},
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                )
                processes.append(child)
                assert child.stdout is not None
                ready, _, _ = select.select([child.stdout], [], [], TEST_HANG_GUARD_SECS)
                self.assertTrue(ready, "the test child did not start")
                self.assertEqual(child.stdout.readline(), "ready\n")
                (proc / str(child.pid)).symlink_to(Path("/proc") / str(child.pid), target_is_directory=True)
            target, other = processes

            with mock.patch.object(codex_hard_stop, "proc_root", return_value=proc):
                report = codex_hard_stop.stop_live(home)

            self.assertEqual(report.killed, (target.pid,))
            self.assertFalse([failure for failure in report.failures if failure.pid in (target.pid, other.pid)])
            _ = target.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(target.returncode, -signal.SIGKILL)
            self.assertIsNone(other.poll())
        finally:
            for child in processes:
                if child.poll() is None:
                    child.kill()
                _ = child.communicate(timeout=TEST_HANG_GUARD_SECS)
