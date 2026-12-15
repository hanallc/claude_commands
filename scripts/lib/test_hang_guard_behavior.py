"""Test the shared wall-clock hang guard."""

from collections.abc import Iterator
from concurrent.futures import Future
from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import FrameType
from typing import cast, override
import unittest
from unittest.mock import patch

from scripts.lib import process_group, test_hang_guard


HAS_PROC = sys.platform == "linux"


def write_process_stat(entry: Path, parent: int, group: int, started_ticks: int) -> None:
    fields = ["S", str(parent), str(group), *(["0"] * 16), str(started_ticks)]
    _ = (entry / "stat").write_text(f"{entry.name} (fixture) {' '.join(fields)}\n", encoding="ascii")


def write_pipe_descriptor(entry: Path, channel: str, pipe: str, access: int) -> None:
    (entry / "fd").mkdir()
    (entry / "fdinfo").mkdir()
    (entry / "fd" / channel).symlink_to(pipe)
    _ = (entry / "fdinfo" / channel).write_text(f"flags:\t{access:o}\n", encoding="ascii")


class HangGuardTests(unittest.TestCase):
    def test_expiration_names_the_wait(self) -> None:
        guard = test_hang_guard.LauncherHangGuard("owed continuation RPC")
        with patch.object(test_hang_guard, "TEST_HANG_GUARD_SECS", 0):
            with self.assertRaisesRegex(TimeoutError, "owed continuation RPC.*expired"):
                _ = guard.remaining()

    def test_already_published_events_and_results_do_not_lose_the_wake(self) -> None:
        guard = test_hang_guard.LauncherHangGuard("published before wait")
        ready = threading.Event()
        ready.set()
        guard.event(ready)
        result: Future[str] = Future()
        result.set_result("ready")
        self.assertEqual(guard.result(result), "ready")

    def test_synchronous_io_has_a_named_escape_and_restores_the_handler(self) -> None:
        handler = signal.getsignal(signal.SIGALRM)
        with self.assertRaisesRegex(test_hang_guard.FixtureHang, "provider refusal RPC.*synchronous fixture") as failure:
            with test_hang_guard.LauncherHangGuard("provider refusal RPC").protect():
                signal.raise_signal(signal.SIGALRM)
        diagnostic = "\n".join(failure.exception.__notes__)
        if HAS_PROC:
            self.assertIn("provider refusal RPC: process tree", diagnostic)
        else:
            self.assertIn("provider refusal RPC: no /proc on this machine, so no process tree", diagnostic)
        self.assertEqual(signal.getsignal(signal.SIGALRM), handler)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))

    def test_nested_guards_keep_the_earliest_deadline(self) -> None:
        elapsed = 0.0

        def guard_time() -> float:
            return time.monotonic() + elapsed

        def alarm_deadline() -> float:
            return time.monotonic() + signal.getitimer(signal.ITIMER_REAL)[0]

        advance = 10.0
        with patch.object(test_hang_guard, "monotonic", guard_time):
            for inner_age in (0, 60):
                with self.subTest(inner_age=inner_age):
                    outer = test_hang_guard.LauncherHangGuard("outer", guard_time() - 30)
                    with outer.protect():
                        outer_deadline = alarm_deadline()
                        inner = test_hang_guard.LauncherHangGuard("inner", guard_time() - inner_age)
                        with inner.protect():
                            inner_deadline = alarm_deadline()
                            elapsed += advance
                        restored_deadline = alarm_deadline()
                    if inner_age == 0:
                        self.assertAlmostEqual(inner_deadline, outer_deadline, delta=2)
                        self.assertAlmostEqual(restored_deadline, outer_deadline, delta=2)
                    else:
                        self.assertLess(inner_deadline, outer_deadline)
                        self.assertAlmostEqual(restored_deadline, outer_deadline - advance, delta=2)

    def test_returning_alarm_does_not_disable_hang_guard(self) -> None:
        def return_from_alarm(_number: int, _frame: FrameType | None) -> None:
            pass

        handler = signal.getsignal(signal.SIGALRM)
        timer = signal.setitimer(signal.ITIMER_REAL, 0)
        try:
            _ = signal.signal(signal.SIGALRM, return_from_alarm)
            with patch.object(test_hang_guard, "TEST_HANG_GUARD_SECS", 1.0):
                started = time.monotonic()
                guard = test_hang_guard.LauncherHangGuard("guard after returning alarm", started)
                _ = signal.setitimer(signal.ITIMER_REAL, 0.1)
                with self.assertRaisesRegex(test_hang_guard.FixtureHang, guard.name):
                    with guard.protect():
                        _ = threading.Event().wait(5)
            elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, 0.9)
            self.assertLess(elapsed, 4)
            self.assertIs(signal.getsignal(signal.SIGALRM), return_from_alarm)
        finally:
            _ = signal.setitimer(signal.ITIMER_REAL, 0)
            _ = signal.signal(signal.SIGALRM, handler)
            _ = signal.setitimer(signal.ITIMER_REAL, *timer)

    def test_synchronous_alarm_reports_missing_proc(self) -> None:
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(test_hang_guard, "PROC_ROOT", Path(directory) / "missing"), \
             self.assertRaisesRegex(test_hang_guard.FixtureHang, "missing proc.*synchronous fixture") as failure:
            with test_hang_guard.LauncherHangGuard("missing proc").protect():
                signal.raise_signal(signal.SIGALRM)
        self.assertEqual(failure.exception.__notes__, ["missing proc: no /proc on this machine, so no process tree"])

    def test_a_broken_diagnostic_pipe_preserves_the_alarm(self) -> None:
        class BrokenStderr(io.StringIO):
            @override
            def write(self, text: str, /) -> int:
                raise BrokenPipeError(text)

        with tempfile.TemporaryDirectory() as directory, \
             patch.object(test_hang_guard, "PROC_ROOT", Path(directory)), \
             redirect_stderr(BrokenStderr()), \
             self.assertRaisesRegex(test_hang_guard.FixtureHang, "broken pipe.*synchronous fixture"):
            with test_hang_guard.LauncherHangGuard("broken pipe").protect():
                signal.raise_signal(signal.SIGALRM)

    def test_a_failed_process_scan_preserves_the_alarm(self) -> None:
        with patch.object(Path, "is_file", side_effect=PermissionError), \
             self.assertRaisesRegex(test_hang_guard.FixtureHang, "scan failed.*synchronous fixture"):
            with test_hang_guard.LauncherHangGuard("scan failed").protect():
                signal.raise_signal(signal.SIGALRM)

    def test_a_full_stderr_pipe_does_not_hold_the_alarm(self) -> None:
        child = """
import signal
from scripts.lib.test_hang_guard import FixtureHang, LauncherHangGuard

try:
    with LauncherHangGuard("full pipe").protect():
        signal.raise_signal(signal.SIGALRM)
except FixtureHang as error:
    print(error)
    print(*error.__notes__)
"""
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb"), os.fdopen(write_fd, "wb") as stderr:
            os.set_blocking(write_fd, False)
            with self.assertRaises(BlockingIOError):
                while True:
                    _ = os.write(write_fd, b"x" * 4096)
            with self.assertRaises(BlockingIOError):
                while True:
                    _ = os.write(write_fd, b"x")
            os.set_blocking(write_fd, True)
            result = subprocess.run([sys.executable, "-c", child], stderr=stderr, stdout=subprocess.PIPE,
                                    text=True, timeout=10, check=True)
        self.assertIn("full pipe: synchronous fixture hang guard expired", result.stdout)
        self.assertIn("process tree", result.stdout)

    def test_a_task_timeout_is_preserved(self) -> None:
        result: Future[None] = Future()
        error = TimeoutError("RPC timed out")
        result.set_exception(error)
        with self.assertRaises(TimeoutError) as failure:
            _ = test_hang_guard.LauncherHangGuard("future").result(result)
        self.assertIs(failure.exception, error)

    @unittest.skipUnless(HAS_PROC, "the process tree reads /proc")
    def test_process_tree_names_each_child_of_the_test_process(self) -> None:
        # Popen can return before the kernel sets the child's new arguments, so wait for its ready line.
        code = "import time; print('ready', flush=True); time.sleep(60)"
        child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        assert child.stdout is not None
        self.addCleanup(child.stdout.close)
        self.assertEqual(child.stdout.readline(), "ready\n")
        written = io.StringIO()
        parent = next(line.split()[1] for line in Path("/proc/self/status").read_text().splitlines()
                      if line.startswith("PPid:"))
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            _ = (proc / "uptime").write_text(f"{time.clock_gettime(time.CLOCK_BOOTTIME)} 0\n")
            for pid in (os.getpid(), child.pid):
                entry = proc / str(pid)
                entry.mkdir()
                for name in ("stat", "cmdline", "io"):
                    _ = shutil.copyfile(Path("/proc") / str(pid) / name, entry / name)
            with patch.object(test_hang_guard, "PROC_ROOT", proc), redirect_stderr(written):
                test_hang_guard.write_process_tree("hung fixture")
        lines = written.getvalue().splitlines()
        self.assertIn("hung fixture: process tree", lines[0])
        self.assertEqual(lines[1].split()[:2], [str(os.getpid()), parent])
        self.assertIn(f"  {child.pid} {os.getpid()} ", written.getvalue())
        self.assertTrue(any(line.endswith(f"{sys.executable} -c {code}") for line in lines), lines)

    @unittest.skipUnless(HAS_PROC, "the process tree reads /proc")
    def test_process_tree_shows_an_ignored_signal_and_the_wait_channel(self) -> None:
        child = subprocess.Popen(
            [sys.executable, "-c", "\n".join(("import signal, time",
                                              "signal.signal(signal.SIGTERM, signal.SIG_IGN)",
                                              "print('ready', flush=True)", "time.sleep(60)"))],
            stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        assert child.stdout is not None
        self.assertEqual(child.stdout.readline(), "ready\n")
        written = io.StringIO()
        with redirect_stderr(written):
            test_hang_guard.write_process_tree("hung fixture")
        row = next(line.split() for line in written.getvalue().splitlines()
                   if line.split()[:1] == [str(child.pid)])
        masks = dict(field.split("=") for field in row[7].split(","))
        self.assertEqual(sorted(masks), ["blk", "cgt", "ign", "pnd", "shd"])
        self.assertTrue(int(masks["ign"], 16) & (1 << (signal.SIGTERM - 1)), row)
        self.assertNotEqual(row[6], "-", row)

    @unittest.skipUnless(HAS_PROC, "the process tree reads /proc")
    def test_process_tree_names_an_orphan_that_keeps_a_group_of_the_tree(self) -> None:
        command = ["sh", "-c", '(sleep 60 & echo "$!"); echo ready; read -r stop']
        leader: subprocess.Popen[str] = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, process_group=0)
        self.addCleanup(process_group.stop_process_group, leader)
        assert leader.stdin is not None and leader.stdout is not None
        orphan = int(cast(str, leader.stdout.readline()))
        self.assertEqual(leader.stdout.readline(), "ready\n")
        read_fd, write_fd = os.pipe()
        _ = self.enterContext(os.fdopen(write_fd, "wb"))
        with os.fdopen(read_fd, "rb") as lifetime:
            unrelated = subprocess.run(
                ["sh", "-c", 'exec 3<&0; (cat <&3 >/dev/null & echo "$!"); echo ready'],
                stdin=lifetime, stdout=subprocess.PIPE, text=True, process_group=0, timeout=10, check=True)
        unrelated_pid, ready = unrelated.stdout.splitlines(keepends=True)
        unrelated_orphan = int(unrelated_pid)
        self.assertEqual(ready, "ready\n")

        for attached in (True, False):
            with self.subTest(leader_attached=attached):
                if not attached:
                    leader.stdin.close()
                    process_group.wait_for_group_leader_exit(leader, timeout=10)
                status = Path(f"/proc/{orphan}/status").read_text(encoding="ascii")
                parent = next(line.split()[1] for line in status.splitlines() if line.startswith("PPid:"))
                written = io.StringIO()
                with redirect_stderr(written):
                    test_hang_guard.write_process_tree("hung step")
                tree, _, outside = written.getvalue().partition(
                    "hung step: processes outside the tree in a group of the tree\n")
                leader_row = f"  {leader.pid} {os.getpid()} {leader.pid} "
                if attached:
                    self.assertIn(leader_row, tree)
                else:
                    self.assertNotIn(leader_row, "\n".join(line for line in tree.splitlines()
                                                           if not line.startswith(leader_row + "Z ")))
                    self.assertIn(leader_row + "Z ", tree)
                orphans = [line.split() for line in outside.splitlines()]
                self.assertEqual([row[2] for row in orphans], [str(leader.pid)])
                self.assertNotEqual(orphans[0][1], str(leader.pid))
                self.assertEqual(orphans[0][:3], [str(orphan), parent, str(leader.pid)])
                self.assertNotRegex(written.getvalue(), rf"(?m)^ *{unrelated_orphan} ")

    @unittest.skipUnless(HAS_PROC, "the process tree pins /proc directories")
    def test_process_tree_reads_details_only_for_owned_processes(self) -> None:
        read_bytes = Path.read_bytes
        read_text = Path.read_text
        iterdir = Path.iterdir
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            root = proc / str(os.getpid())
            foreign = proc / str(os.getpid() + 1)
            _ = (proc / "uptime").write_text("120.0 0.0\n", encoding="ascii")
            root.mkdir()
            foreign.mkdir()
            write_process_stat(root, 1, os.getpgrp(), 100)
            write_process_stat(foreign, 1, int(foreign.name), 100)
            _ = (root / "cmdline").write_bytes(b"owned\0command")
            _ = (root / "io").write_text("syscw: 17\n", encoding="ascii")
            write_pipe_descriptor(root, "3", "pipe:[42]", os.O_RDONLY)

            def check_directory(path: Path) -> Iterator[Path]:
                self.assertNotEqual(path.resolve(), foreign / "fd")
                return iterdir(path)

            def check_bytes(path: Path) -> bytes:
                self.assertNotEqual(path.resolve(), foreign / "cmdline")
                return read_bytes(path)

            def check_text(path: Path, *, encoding: str, errors: str | None = None) -> str:
                self.assertNotEqual(path.resolve(), foreign / "io")
                return read_text(path, encoding=encoding, errors=errors)

            written = io.StringIO()
            with patch.object(test_hang_guard, "PROC_ROOT", proc), patch.object(Path, "read_bytes", check_bytes), \
                 patch.object(Path, "read_text", check_text), patch.object(Path, "iterdir", check_directory), \
                 redirect_stderr(written):
                test_hang_guard.write_process_tree("fixture")

            self.assertIn(" 17 owned command\n", written.getvalue())
            self.assertEqual(len(written.getvalue().splitlines()), 2)

    @unittest.skipUnless(HAS_PROC, "the process tree pins /proc directories")
    def test_an_inherited_pipe_does_not_admit_its_writer_group(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            root = proc / str(os.getpid())
            writer = proc / str(os.getpid() + 1)
            _ = (proc / "uptime").write_text("120.0 0.0\n", encoding="ascii")
            root.mkdir()
            writer.mkdir()
            write_process_stat(root, 1, os.getpgrp(), 100)
            write_process_stat(writer, 1, int(writer.name), 100)
            write_pipe_descriptor(root, "0", "pipe:[42]", os.O_RDONLY)
            write_pipe_descriptor(writer, "1", "pipe:[42]", os.O_WRONLY)
            _ = (writer / "cmdline").write_bytes(b"outside writer")

            written = io.StringIO()
            with patch.object(test_hang_guard, "PROC_ROOT", proc), redirect_stderr(written):
                test_hang_guard.write_process_tree("fixture")
            self.assertNotIn("outside writer", written.getvalue())

    @unittest.skipUnless(HAS_PROC, "the process tree pins /proc directories")
    def test_process_tree_discards_a_pid_reused_during_detail_reads(self) -> None:
        read_bytes = Path.read_bytes
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            root = proc / str(os.getpid())
            _ = (proc / "uptime").write_text("120.0 0.0\n", encoding="ascii")
            root.mkdir()
            write_process_stat(root, 1, os.getpgrp(), 100)
            _ = (root / "cmdline").write_bytes(b"original process")
            _ = (root / "io").write_text("syscw: 17\n", encoding="ascii")

            def replace_owner(path: Path) -> bytes:
                command = read_bytes(path)
                write_process_stat(root, 1, os.getpgrp(), 200)
                _ = (root / "io").write_text("syscw: 81\n", encoding="ascii")
                return command

            written = io.StringIO()
            with patch.object(test_hang_guard, "PROC_ROOT", proc), patch.object(Path, "read_bytes", replace_owner), \
                 redirect_stderr(written):
                test_hang_guard.write_process_tree("fixture")

            self.assertIn("fixture: process tree", written.getvalue())
            self.assertEqual(len(written.getvalue().splitlines()), 1)

    @unittest.skipUnless(HAS_PROC, "the process tree pins /proc directories")
    def test_process_tree_skips_children_of_a_reused_parent(self) -> None:
        read_bytes = Path.read_bytes
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            root_pid = os.getpid()
            leader, parent, child = (root_pid + offset for offset in (1, 2, 3))
            _ = (proc / "uptime").write_text("120.0 0.0\n", encoding="ascii")
            for pid, ppid, group, command in (
                (root_pid, 1, os.getpgrp(), b"root"),
                (leader, root_pid, leader, b"group leader"),
                (parent, leader, leader, b"original parent"),
                (child, parent, leader, b"apparent child"),
            ):
                entry = proc / str(pid)
                entry.mkdir()
                write_process_stat(entry, ppid, group, 100)
                _ = (entry / "cmdline").write_bytes(command)

            def replace_parent(path: Path) -> bytes:
                self.assertNotEqual(path.resolve(), proc / str(child) / "cmdline")
                command = read_bytes(path)
                if command == b"original parent":
                    write_process_stat(proc / str(parent), leader, leader, 200)
                return command

            written = io.StringIO()
            with patch.object(test_hang_guard, "PROC_ROOT", proc), patch.object(Path, "read_bytes", replace_parent), \
                 redirect_stderr(written):
                test_hang_guard.write_process_tree("fixture")

            self.assertIn("group leader", written.getvalue())
            self.assertNotIn("original parent", written.getvalue())
            self.assertNotIn("apparent child", written.getvalue())
