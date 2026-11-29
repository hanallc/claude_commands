"""Forked test children release their resources after interrupted startup."""

from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable
from contextlib import ExitStack
from multiprocessing.context import ForkProcess
from pathlib import Path
from types import FrameType
from unittest.mock import patch

from scripts.lib import fork_test_support
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


class StartupInterrupted(Exception):
    """Stop the parent before it can establish the child's process group."""


class ForkChildrenTests(unittest.TestCase):
    def test_cleanup_reaps_a_child_before_it_sets_its_process_group(self) -> None:
        pids: list[int] = []
        setpgid = os.setpgid
        start = ForkProcess.start

        with ExitStack() as pipes:
            entered_read, entered_write = os.pipe()
            _ = pipes.callback(os.close, entered_read)
            _ = pipes.callback(os.close, entered_write)
            release_read, release_write = os.pipe()
            _ = pipes.callback(os.close, release_read)
            _ = pipes.callback(os.close, release_write)

            def defer_group(pid: int, group: int) -> None:
                if pid == 0:
                    os.close(entered_read)
                    os.close(release_write)
                    _ = os.write(entered_write, b"ready")
                    _ = os.read(release_read, 1)
                setpgid(pid, group)

            def interrupt_start(process: ForkProcess) -> None:
                start(process)
                pid = process.pid
                assert pid is not None
                pids.append(pid)
                self.assertTrue(select.select([entered_read], [], [], TEST_HANG_GUARD_SECS)[0])
                raise StartupInterrupted

            try:
                with (self.assertRaises(StartupInterrupted),
                      patch.object(os, "setpgid", defer_group),
                      patch.object(ForkProcess, "start", interrupt_start)):
                    with fork_test_support.ForkChildren() as children:
                        _ = children.start(lambda: 0)
                self.assertEqual(len(pids), 1)
                with self.assertRaises(ChildProcessError):
                    _ = os.waitpid(pids[0], os.WNOHANG)
            finally:
                for pid in pids:
                    try:
                        waited, _ = os.waitpid(pid, os.WNOHANG)
                    except ChildProcessError:
                        continue
                    if waited == 0:
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        _ = os.waitpid(pid, 0)

    def test_a_failed_start_closes_the_ready_pipe_and_output_files(self) -> None:
        before = set(os.listdir("/proc/self/fd"))
        with fork_test_support.ForkChildren() as children:
            reader, writer = children.pipe()
            with (self.assertRaisesRegex(OSError, "start interrupted"),
                  patch.object(ForkProcess, "start", side_effect=OSError("start interrupted"))):
                _ = children.start(lambda: 0, pass_fds=(writer,))
        for descriptor in (reader, writer):
            with self.assertRaises(OSError):
                _ = os.fstat(descriptor)
        self.assertEqual(set(os.listdir("/proc/self/fd")), before)


def process_gone(pid: int) -> bool:
    """Tell whether a process has ended; a zombie has ended."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return True
    return state == "Z"


def wait_for(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + TEST_HANG_GUARD_SECS
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.01)


def session_tool() -> int:
    """Start a helper in the own process group, then wait for SIGTERM and report the argv and environment."""
    def stop(number: int, frame: FrameType | None) -> None:
        del number, frame
        print("stopped", os.environ["FORK_TEST_VALUE"], sys.argv[1], flush=True)
        raise SystemExit(7)

    _ = signal.signal(signal.SIGTERM, stop)
    # The helper does not hold the output pipes, so communicate reads end of file at the child exit.
    helper = subprocess.Popen(["sleep", "60"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _ = Path("helper").write_text(str(helper.pid))
    print("error line", file=sys.stderr)
    while True:
        signal.pause()


def group_tool() -> int:
    print("first line", flush=True)
    while not Path("continue").exists():
        time.sleep(0.01)
    print("output line", flush=True)
    print("error line", file=sys.stderr)
    _ = Path("ready").write_text("ready\n")
    while True:
        signal.pause()


class LiveMainTests(unittest.TestCase):
    def test_a_session_child_ends_on_terminate_and_its_group_ends_with_the_scope(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            with fork_test_support.ForkChildren() as children:
                child = children.start_main(session_tool, ["tool", "argument"],
                                            {"FORK_TEST_VALUE": "value", "PATH": os.environ["PATH"]}, folder,
                                            combined_output=True, new_session=True)
                self.assertEqual(os.getsid(child.pid), child.pid)
                self.assertEqual(os.getpgid(child.pid), child.pid)
                wait_for((folder / "helper").exists, "the helper pid")
                helper = int((folder / "helper").read_text())
                self.assertIsNone(child.poll())
                child.terminate()
                output, errors = child.communicate()
                self.assertEqual(child.returncode, 7)
                self.assertEqual(child.poll(), 7)
                self.assertEqual((output, errors), ("error line\nstopped value argument\n", ""))
                self.assertEqual(os.getpgid(helper), child.pid)
            wait_for(lambda: process_gone(helper), "the group to end")

    def test_a_group_child_streams_separate_outputs_and_reports_its_kill(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            with fork_test_support.ForkChildren() as children:
                child = children.start_main(group_tool, ["tool"], {}, folder)
                self.assertEqual(os.getpgid(child.pid), child.pid)
                self.assertNotEqual(os.getsid(child.pid), child.pid)
                self.assertTrue(select.select([child.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
                self.assertEqual(os.read(child.stdout.fileno(), 4096), b"first line\n")
                _ = (folder / "continue").write_text("continue\n")
                wait_for((folder / "ready").exists, "the child to write")
                with self.assertRaises(subprocess.TimeoutExpired):
                    _ = child.communicate(timeout=0.05)
                child.kill()
                self.assertEqual(child.communicate(), ("output line\n", "error line\n"))
                self.assertEqual(child.returncode, -signal.SIGKILL)
                child.terminate()
                self.assertEqual(child.returncode, -signal.SIGKILL)


if __name__ == "__main__":
    _ = unittest.main()
