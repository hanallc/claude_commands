"""Check forked test child startup, output, exit, and cleanup."""

from __future__ import annotations

import errno
import os
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from contextlib import ExitStack
from multiprocessing.context import ForkProcess
from pathlib import Path
from types import FrameType
from typing import cast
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
        cases = (
            ("process", ForkProcess, "start", OSError("start interrupted"), "start interrupted"),
            ("session", os, "setsid", OSError(errno.EPERM, "setsid failed"), "setsid"),
        )
        for phase, owner, method, failure, message in cases:
            with self.subTest(phase=phase):
                with fork_test_support.ForkChildren() as children:
                    reader, writer = children.pipe()
                    with (self.assertRaisesRegex(OSError, message),
                          patch.object(owner, method, side_effect=failure)):
                        if phase == "process":
                            _ = children.start(lambda: 0, pass_fds=(writer,))
                        else:
                            _ = children.start_main(lambda: 0, ["tool"], {}, Path.cwd(), new_session=True)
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
    """Start a helper in the child group and report the argv and environment on SIGTERM."""
    def stop(number: int, frame: FrameType | None) -> None:
        del number, frame
        print("stopped", os.environ["FORK_TEST_VALUE"], sys.argv[1], flush=True)
        raise SystemExit(7)

    _ = signal.signal(signal.SIGTERM, stop)
    # The helper uses its own output streams.
    helper = subprocess.Popen(["sleep", "60"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("error line", file=sys.stderr, flush=True)
    marker = Path("helper.tmp")
    _ = marker.write_text(str(helper.pid))
    _ = marker.rename("helper")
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
                wait_for((folder / "helper").exists, "the helper pid and output")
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
                with self.assertRaises(subprocess.TimeoutExpired) as timed_out:
                    _ = child.communicate(timeout=0.05)
                self.assertEqual(cast(bytes, timed_out.exception.output), b"output line\n")
                self.assertEqual(timed_out.exception.stderr, b"error line\n")
                child.kill()
                wait_for(lambda: process_gone(child.pid), "the group leader to end")
                self.assertIsNone(child.returncode)
                self.assertEqual(child.communicate(), ("output line\n", "error line\n"))
                self.assertEqual(child.returncode, -signal.SIGKILL)
                child.terminate()
                self.assertEqual(child.returncode, -signal.SIGKILL)

    def test_wait_uses_the_leaders_exit_after_output_closes(self) -> None:
        def replace() -> int:
            os.execv(sys.executable, [sys.executable, "-c", "import os,time; os.closerange(1,3); time.sleep(1)"])

        def leave_helper() -> int:
            if os.fork() == 0:
                os.closerange(1, 3)
                signal.pause()
                os._exit(0)
            os.closerange(1, 3)
            time.sleep(0.1)
            return 0

        cases = (("exec", replace), ("descendant", leave_helper))
        for command, main in cases:
            with (self.subTest(command=command), tempfile.TemporaryDirectory() as directory,
                  fork_test_support.ForkChildren() as children):
                child = children.start_main(main, ["tool"], {}, Path(directory))
                if command == "exec":
                    with self.assertRaises(subprocess.TimeoutExpired):
                        _ = child.communicate(timeout=0.05)
                    with self.assertRaises(subprocess.TimeoutExpired):
                        _ = child.wait(timeout=0.05)
                    child.kill()
                    self.assertEqual(child.wait(), -signal.SIGKILL)
                else:
                    self.assertEqual(child.communicate(timeout=0.5), ("", ""))
                    self.assertEqual(child.wait(timeout=0), 0)

    def test_a_live_command_uses_interpreter_signal_handlers(self) -> None:
        def parent_handler(number: int, frame: FrameType | None) -> None:
            del number, frame
            os._exit(37)

        def send_winch() -> int:
            signal.raise_signal(signal.SIGWINCH)
            return 0

        setpgid = os.setpgid

        def send_term_at_setup(pid: int, group: int) -> None:
            if pid == 0:
                signal.raise_signal(signal.SIGTERM)
            setpgid(pid, group)

        cases: tuple[tuple[signal.Signals, Callable[[], int], Callable[[int, int], None], int], ...] = (
            (signal.SIGTERM, lambda: 0, send_term_at_setup, -signal.SIGTERM),
            (signal.SIGWINCH, send_winch, setpgid, 0),
        )
        for number, main, set_group, status in cases:
            with (self.subTest(signal=number), tempfile.TemporaryDirectory() as directory,
                  fork_test_support.ForkChildren() as children, patch.object(os, "setpgid", set_group)):
                previous = signal.signal(number, parent_handler)
                try:
                    child = children.start_main(main, ["tool"], {}, Path(directory))
                    self.assertEqual(child.wait(), status)
                finally:
                    _ = signal.signal(number, previous)

    def test_a_live_command_refuses_to_fork_with_another_thread(self) -> None:
        stop = threading.Event()
        worker = threading.Thread(target=stop.wait)
        worker.start()
        try:
            with (fork_test_support.ForkChildren() as children,
                  self.assertRaisesRegex(RuntimeError, "multithreaded test")):
                _ = children.start_main(lambda: 0, ["tool"], {}, Path.cwd())
        finally:
            stop.set()
            worker.join()


if __name__ == "__main__":
    _ = unittest.main()
