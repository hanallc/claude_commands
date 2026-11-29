"""Test the shared wall-clock escape hatch without sleeping."""

from concurrent.futures import Future
from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import threading
from typing import cast, override
import unittest
from unittest.mock import patch

from scripts.lib import process_group, test_hang_guard


HAS_PROC = Path("/proc/uptime").is_file()


def write_process_stat(entry: Path, parent: int, group: int, started_ticks: int) -> None:
    fields = ["S", str(parent), str(group), *(["0"] * 16), str(started_ticks)]
    _ = (entry / "stat").write_text(f"{entry.name} (fixture) {' '.join(fields)}\n", encoding="ascii")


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
        written = io.StringIO()
        with redirect_stderr(written), \
             self.assertRaisesRegex(test_hang_guard.FixtureHang, "provider refusal RPC.*synchronous fixture"):
            with test_hang_guard.LauncherHangGuard("provider refusal RPC").protect():
                signal.raise_signal(signal.SIGALRM)
        if HAS_PROC:
            self.assertIn("provider refusal RPC: process tree", written.getvalue())
        else:
            self.assertIn("provider refusal RPC: no /proc on this machine, so no process tree", written.getvalue())
        self.assertEqual(signal.getsignal(signal.SIGALRM), handler)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))

    def test_synchronous_alarm_reports_missing_proc(self) -> None:
        written = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(test_hang_guard, "PROC_ROOT", Path(directory) / "missing"), \
             redirect_stderr(written), \
             self.assertRaisesRegex(test_hang_guard.FixtureHang, "missing proc.*synchronous fixture"):
            with test_hang_guard.LauncherHangGuard("missing proc").protect():
                signal.raise_signal(signal.SIGALRM)
        self.assertEqual(written.getvalue(), "missing proc: no /proc on this machine, so no process tree\n")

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

    def test_a_task_timeout_is_preserved(self) -> None:
        result: Future[None] = Future()
        error = TimeoutError("RPC timed out")
        result.set_exception(error)
        with self.assertRaises(TimeoutError) as failure:
            _ = test_hang_guard.LauncherHangGuard("future").result(result)
        self.assertIs(failure.exception, error)

    @unittest.skipUnless(HAS_PROC, "the process tree reads /proc")
    def test_process_tree_names_each_child_of_the_test_process(self) -> None:
        child = subprocess.Popen(["sleep", "60"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        written = io.StringIO()
        with redirect_stderr(written):
            test_hang_guard.write_process_tree("hung fixture")
        lines = written.getvalue().splitlines()
        self.assertIn("hung fixture: process tree", lines[0])
        self.assertEqual(lines[1].split()[:2], [str(os.getpid()), str(os.getppid())])
        self.assertIn(f"  {child.pid} {os.getpid()} ", written.getvalue())
        self.assertTrue(any(line.endswith("sleep 60") for line in lines))

    @unittest.skipUnless(HAS_PROC, "the process tree reads /proc")
    def test_process_tree_names_an_orphan_that_keeps_a_group_of_the_tree(self) -> None:
        command = ["sh", "-c", '(sleep 60 & echo "$!"); echo ready; read -r stop']
        leader: subprocess.Popen[str] = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, process_group=0)
        self.addCleanup(process_group.stop_process_group, leader)
        assert leader.stdin is not None and leader.stdout is not None
        orphan = int(cast(str, leader.stdout.readline()))
        self.assertEqual(leader.stdout.readline(), "ready\n")
        unrelated: subprocess.Popen[str] = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, process_group=0)
        self.addCleanup(process_group.stop_process_group, unrelated)
        assert unrelated.stdin is not None and unrelated.stdout is not None
        unrelated_orphan = int(cast(str, unrelated.stdout.readline()))
        self.assertEqual(unrelated.stdout.readline(), "ready\n")
        unrelated.stdout.close()
        unrelated.stdin.close()
        _ = unrelated.wait(timeout=10)

        for attached in (True, False):
            with self.subTest(leader_attached=attached):
                if not attached:
                    leader.stdin.close()
                    _ = leader.wait(timeout=10)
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
                    self.assertNotIn(leader_row, tree)
                orphans = [line.split() for line in outside.splitlines()]
                self.assertEqual([row[2] for row in orphans], [str(leader.pid)])
                self.assertNotEqual(orphans[0][1], str(leader.pid))
                self.assertEqual(orphans[0][:3], [str(orphan), parent, str(leader.pid)])
                self.assertNotRegex(written.getvalue(), rf"(?m)^ *{unrelated_orphan} ")

    @unittest.skipUnless(HAS_PROC, "the process tree pins /proc directories")
    def test_process_tree_reads_details_only_for_owned_processes(self) -> None:
        read_bytes = Path.read_bytes
        read_text = Path.read_text
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            root = proc / str(os.getpid())
            foreign = proc / str(os.getpid() + 1)
            _ = (proc / "uptime").write_text("120.0 0.0\n", encoding="ascii")
            root.mkdir()
            foreign.mkdir()
            write_process_stat(root, os.getppid(), os.getpgrp(), 100)
            write_process_stat(foreign, 1, int(foreign.name), 100)
            _ = (root / "cmdline").write_bytes(b"owned\0command")
            _ = (root / "io").write_text("syscw: 17\n", encoding="ascii")

            def check_bytes(path: Path) -> bytes:
                self.assertNotEqual(path.resolve(), foreign / "cmdline")
                return read_bytes(path)

            def check_text(path: Path, *, encoding: str, errors: str | None = None) -> str:
                self.assertNotEqual(path.resolve(), foreign / "io")
                return read_text(path, encoding=encoding, errors=errors)

            written = io.StringIO()
            with patch.object(test_hang_guard, "PROC_ROOT", proc), patch.object(Path, "read_bytes", check_bytes), \
                 patch.object(Path, "read_text", check_text), redirect_stderr(written):
                test_hang_guard.write_process_tree("fixture")

            self.assertIn(" 17 owned command\n", written.getvalue())
            self.assertEqual(len(written.getvalue().splitlines()), 2)

    @unittest.skipUnless(HAS_PROC, "the process tree pins /proc directories")
    def test_process_tree_discards_a_pid_reused_during_detail_reads(self) -> None:
        read_bytes = Path.read_bytes
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            root = proc / str(os.getpid())
            _ = (proc / "uptime").write_text("120.0 0.0\n", encoding="ascii")
            root.mkdir()
            write_process_stat(root, os.getppid(), os.getpgrp(), 100)
            _ = (root / "cmdline").write_bytes(b"original process")
            _ = (root / "io").write_text("syscw: 17\n", encoding="ascii")

            def replace_owner(path: Path) -> bytes:
                command = read_bytes(path)
                write_process_stat(root, os.getppid(), os.getpgrp(), 200)
                _ = (root / "io").write_text("syscw: 81\n", encoding="ascii")
                return command

            written = io.StringIO()
            with patch.object(test_hang_guard, "PROC_ROOT", proc), patch.object(Path, "read_bytes", replace_owner), \
                 redirect_stderr(written):
                test_hang_guard.write_process_tree("fixture")

            self.assertIn("fixture: process tree", written.getvalue())
            self.assertEqual(len(written.getvalue().splitlines()), 1)
