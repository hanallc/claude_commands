"""Keep exclusive locks across concurrent operations and exceptions."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from scripts.lib import file_lock
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS, LauncherHangGuard


class FileLockTests(unittest.TestCase):
    def test_probe_checks_an_existing_lock_without_creating_one(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "operation.lock"
            self.assertIs(file_lock.probe_existing_exclusive(path), file_lock.LockAvailability.AVAILABLE)
            self.assertFalse(path.exists())
            with file_lock.exclusive(path, wait=False) as acquired:
                self.assertIs(acquired, file_lock.LockResult.ACQUIRED)
                self.assertIs(file_lock.probe_existing_exclusive(path), file_lock.LockAvailability.HELD)
            self.assertIs(file_lock.probe_existing_exclusive(path), file_lock.LockAvailability.AVAILABLE)

    def test_closing_a_parent_handle_keeps_the_inherited_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "operation.lock"
            parent = file_lock.take_exclusive(path)
            assert isinstance(parent, file_lock.ExclusiveLock)
            inherited = file_lock.ExclusiveLock(os.dup(parent.descriptor))
            parent.close()
            try:
                self.assertIs(file_lock.take_exclusive(path), file_lock.LockResult.BUSY)
                with file_lock.exclusive(path, wait=False) as held:
                    self.assertIs(held, file_lock.LockResult.BUSY)
            finally:
                inherited.release()
            with file_lock.exclusive(path, wait=False) as released:
                self.assertIs(released, file_lock.LockResult.ACQUIRED)

    def test_blocking_acquire_continues_after_the_holder_releases(self) -> None:
        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as executor:
            path = Path(directory) / "operation.lock"
            entered, acquired = threading.Event(), threading.Event()

            def acquire() -> file_lock.LockResult:
                entered.set()
                with file_lock.exclusive(path) as result:
                    acquired.set()
                    return result

            with file_lock.exclusive(path) as held:
                self.assertIs(held, file_lock.LockResult.ACQUIRED)
                contender = executor.submit(acquire)
                self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS), "The lock contender did not start.")
                self.assertFalse(acquired.is_set())
            guard = LauncherHangGuard("The lock contender did not return after the holder released the lock")
            self.assertIs(guard.result(contender), file_lock.LockResult.ACQUIRED)
            self.assertTrue(acquired.is_set())

    def test_a_waiter_opens_the_path_again_after_the_holder_removes_the_lock_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as executor:
            path = Path(directory) / "operation.lock"
            entered = threading.Event()

            def acquire() -> bool:
                entered.set()
                with file_lock.exclusive(path):
                    # The waiter holds the file the path names, so a third caller waits for it.
                    return file_lock.probe_existing_exclusive(path) is file_lock.LockAvailability.HELD

            with file_lock.exclusive(path):
                contender = executor.submit(acquire)
                self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS), "The lock contender did not start.")
                path.unlink()
            guard = LauncherHangGuard("The lock contender did not return after the holder removed the lock")
            self.assertTrue(guard.result(contender))
            self.assertTrue(path.exists())

    def test_nonblocking_acquire_reports_a_busy_lock_without_entering_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "operation.lock"
            with file_lock.exclusive(path):
                with file_lock.exclusive(path, wait=False) as result:
                    self.assertIs(result, file_lock.LockResult.BUSY)
                with file_lock.shared(path) as reader:
                    self.assertIs(reader, file_lock.LockResult.BUSY)
            with file_lock.exclusive(path, wait=False) as result:
                self.assertIs(result, file_lock.LockResult.ACQUIRED)

    def test_shared_locks_allow_two_readers_and_exclude_a_writer(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "operation.lock"
            with file_lock.shared(path) as first:
                self.assertIs(first, file_lock.LockResult.ACQUIRED)
                with file_lock.shared(path) as second:
                    self.assertIs(second, file_lock.LockResult.ACQUIRED)
                with file_lock.exclusive(path, wait=False) as writer:
                    self.assertIs(writer, file_lock.LockResult.BUSY)
            with file_lock.exclusive(path, wait=False) as writer:
                self.assertIs(writer, file_lock.LockResult.ACQUIRED)

    def test_exclusive_acquires_a_write_only_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "controller.lock"
            path.touch()
            path.chmod(0o200)
            with file_lock.exclusive(path) as result:
                self.assertIs(result, file_lock.LockResult.ACQUIRED)

    def test_the_wait_limit_starts_again_at_each_wait(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "operation.lock"
            holder = file_lock.take_exclusive(path)
            assert isinstance(holder, file_lock.ExclusiveLock)
            now = 0.0

            def release_after_a_pause(seconds: float) -> None:
                nonlocal now
                now += seconds
                holder.release()

            def pause(seconds: float) -> None:
                nonlocal now
                now += seconds

            with patch("time.monotonic", lambda: now), file_lock.wait_limit(1):
                now = 5.0
                with patch("time.sleep", release_after_a_pause), file_lock.exclusive(path) as result:
                    self.assertIs(result, file_lock.LockResult.ACQUIRED)
                    started = now
                    with patch("time.sleep", pause), self.assertRaises(file_lock.LockWaitExpired):
                        with file_lock.exclusive(path):
                            self.fail("The second wait took a held lock.")
                    self.assertAlmostEqual(now - started, 1)

    def test_an_exception_releases_the_lock_for_the_next_operation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "operation.lock"
            with self.assertRaisesRegex(RuntimeError, "operation failed"):
                with file_lock.exclusive(path):
                    raise RuntimeError("operation failed")
            with file_lock.exclusive(path, wait=False) as result:
                self.assertIs(result, file_lock.LockResult.ACQUIRED)


CHILD = """
import os, sys
from pathlib import Path
from scripts.lib import file_lock
path = Path(sys.argv[1])
if os.environ.get(file_lock.HELD_FDS_ENV):
    with file_lock.exclusive(path, wait=False) as access:
        print(access.name, flush=True)
else:
    with file_lock.exclusive(path) as access:
        os.environ[file_lock.HELD_FDS_ENV] = file_lock.held_fds_value()
        print("held", flush=True)
        _ = sys.stdin.readline()
        os.execv(sys.executable, [sys.executable, "-c", sys.argv[2], *sys.argv[1:]])
"""


class HeldLockExecTests(unittest.TestCase):
    def test_an_exec_keeps_the_lock_and_the_new_image_adopts_it(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "held.lock"
            child = subprocess.Popen([sys.executable, "-c", CHILD, str(path), CHILD], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True, cwd=Path(__file__).parents[2])
            self.addCleanup(child.kill)
            assert child.stdout is not None and child.stdin is not None
            self.assertEqual(child.stdout.readline(), "held\n")
            with file_lock.exclusive(path, wait=False) as access:
                self.assertIs(access, file_lock.LockResult.BUSY)
            child.stdin.close()
            out, _ = child.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual((child.returncode, out), (0, "ACQUIRED\n"))
            with file_lock.exclusive(path, wait=False) as access:
                self.assertIs(access, file_lock.LockResult.ACQUIRED)
