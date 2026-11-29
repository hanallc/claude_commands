"""Test the shared wall-clock escape hatch without sleeping."""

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
import unittest
from unittest.mock import patch

from scripts.lib import process_group, test_hang_guard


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
        self.assertIn("provider refusal RPC: process tree", written.getvalue())
        self.assertEqual(signal.getsignal(signal.SIGALRM), handler)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))


    def test_a_task_timeout_is_preserved(self) -> None:
        result: Future[None] = Future()
        error = TimeoutError("RPC timed out")
        result.set_exception(error)
        with self.assertRaises(TimeoutError) as failure:
            _ = test_hang_guard.LauncherHangGuard("future").result(result)
        self.assertIs(failure.exception, error)

    @unittest.skipUnless(sys.platform == "linux", "the process tree reads /proc")
    def test_process_tree_names_each_child_of_the_test_process(self) -> None:
        child = subprocess.Popen(["sleep", "60"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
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
            with patch.object(test_hang_guard, "Path", return_value=proc), redirect_stderr(written):
                test_hang_guard.write_process_tree("hung fixture")
        lines = written.getvalue().splitlines()
        self.assertIn("hung fixture: process tree", lines[0])
        self.assertEqual(lines[1].split()[:2], [str(os.getpid()), parent])
        self.assertIn(f"  {child.pid} {os.getpid()} ", written.getvalue())
        self.assertTrue(any(line.endswith("sleep 60") for line in lines))

    @unittest.skipUnless(sys.platform == "linux", "the process tree reads /proc")
    def test_process_tree_names_an_orphan_that_keeps_a_group_of_the_tree(self) -> None:
        leader = subprocess.Popen(["sh", "-c", "(sleep 60 &); echo ready; exec sleep 61"],
                                  stdout=subprocess.PIPE, text=True, process_group=0)
        self.addCleanup(leader.wait)
        self.addCleanup(process_group.send_process_group, leader.pid, signal.SIGKILL)
        assert leader.stdout is not None
        self.assertEqual(leader.stdout.readline(), "ready\n")
        written = io.StringIO()
        with redirect_stderr(written):
            test_hang_guard.write_process_tree("hung step")
        tree, _, outside = written.getvalue().partition("hung step: processes outside the tree in a group of the tree\n")
        self.assertIn(f"  {leader.pid} {os.getpid()} {leader.pid} ", tree)
        orphans = [line.split() for line in outside.splitlines()]
        self.assertEqual([row[2] for row in orphans], [str(leader.pid)])
        self.assertNotEqual(orphans[0][1], str(leader.pid))
