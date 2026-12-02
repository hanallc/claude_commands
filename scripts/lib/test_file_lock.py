"""Keep exclusive locks across concurrent operations and exceptions."""
from __future__ import annotations

import errno
import fcntl
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scripts.lib import file_lock, waits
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

    def test_nonblocking_acquire_reports_a_busy_lock_without_entering_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "operation.lock"
            with file_lock.exclusive(path):
                with file_lock.exclusive(path, wait=False) as result:
                    self.assertIs(result, file_lock.LockResult.BUSY)
            with file_lock.exclusive(path, wait=False) as result:
                self.assertIs(result, file_lock.LockResult.ACQUIRED)

    def test_exclusive_acquires_a_write_only_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "controller.lock"
            path.touch()
            path.chmod(0o200)
            with file_lock.exclusive(path) as result:
                self.assertIs(result, file_lock.LockResult.ACQUIRED)

    def test_an_exception_releases_the_lock_for_the_next_operation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "operation.lock"
            with self.assertRaisesRegex(RuntimeError, "operation failed"):
                with file_lock.exclusive(path):
                    raise RuntimeError("operation failed")
            with file_lock.exclusive(path, wait=False) as result:
                self.assertIs(result, file_lock.LockResult.ACQUIRED)

    def test_claude_config_lock_uses_a_directory_and_removes_it(self) -> None:
        for legacy_file in (False, True):
            with self.subTest(legacy_file=legacy_file), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / ".claude.json"
                lock = path.with_name(path.name + ".lock")
                if legacy_file:
                    lock.touch()
                with file_lock.claude_config_lock(path):
                    self.assertTrue(lock.is_dir())
                self.assertFalse(lock.exists())

    def test_claude_config_lock_waits_for_a_held_legacy_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as threads:
            path = Path(directory) / ".claude.json"
            lock = path.with_name(path.name + ".lock")
            held, contended = threading.Event(), threading.Event()
            caller = threading.current_thread()
            sleep = time.sleep

            def observe_retry(seconds: float) -> None:
                if threading.current_thread() is caller:
                    contended.set()
                sleep(seconds)

            def hold() -> None:
                with lock.open("w") as stream:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
                    inode = os.fstat(stream.fileno()).st_ino
                    held.set()
                    self.assertTrue(contended.wait(TEST_HANG_GUARD_SECS))
                    self.assertEqual(lock.stat().st_ino, inode)
                    self.assertTrue(lock.is_file())

            holder = threads.submit(hold)
            self.assertTrue(held.wait(TEST_HANG_GUARD_SECS))
            with patch.object(time, "sleep", observe_retry), file_lock.claude_config_lock(path):
                self.assertTrue(lock.is_dir())
                holder.result(timeout=TEST_HANG_GUARD_SECS)
            self.assertFalse(lock.exists())

    def test_claude_config_lock_replaces_a_stale_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".claude.json"
            lock = path.with_name(path.name + ".lock")
            lock.mkdir()
            limit = waits.read(waits.WaitKind.LOCK).seconds
            stale = time.time() - limit - 1
            os.utime(lock, (stale, stale))
            with (patch.object(time, "sleep", side_effect=AssertionError("Waited for a stale lock directory.")),
                  file_lock.claude_config_lock(path)):
                self.assertTrue(lock.is_dir())
                self.assertGreater(lock.stat().st_mtime, stale)
                _ = path.write_text("{}")
            self.assertEqual(path.read_text(), "{}")
            self.assertFalse(lock.exists())

    def test_claude_config_lock_keeps_a_directory_that_changes_before_removal(self) -> None:
        lstat = Path.lstat
        limit = waits.read(waits.WaitKind.LOCK).seconds
        for change in ("refresh", "replace"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / ".claude.json"
                lock = path.with_name(path.name + ".lock")
                lock.mkdir()
                stale = time.time() - limit - 1
                os.utime(lock, (stale, stale))
                changed = False

                def change_lock_after_read(candidate: Path) -> os.stat_result:
                    nonlocal changed
                    original = lstat(candidate)
                    if candidate == lock and not changed:
                        changed = True
                        if change == "replace":
                            _ = lock.rename(Path(directory) / "old.lock")
                            lock.mkdir()
                            os.utime(lock, ns=(original.st_atime_ns, original.st_mtime_ns))
                        else:
                            os.utime(lock)
                    return original

                readings = iter((0.0, 0.0, limit))
                clock = SimpleNamespace(monotonic=lambda: next(readings), time_ns=time.time_ns, sleep=Mock())
                with (patch.object(Path, "lstat", change_lock_after_read),
                      patch.object(file_lock, "time", clock),
                      self.assertRaises(file_lock.ClaudeConfigLockRefused), file_lock.claude_config_lock(path)):
                    self.fail("Acquired a changed lock directory.")
                self.assertTrue(changed)
                self.assertTrue(lock.is_dir())

    def test_claude_config_lock_leaves_a_fresh_foreign_directory_after_the_deadline(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".claude.json"
            lock = path.with_name(path.name + ".lock")
            lock.mkdir()
            inode = lock.stat().st_ino
            limit = waits.read(waits.WaitKind.LOCK).seconds
            before_deadline = limit - file_lock.LOCK_RETRY_SECONDS / 2
            readings = iter((0.0, before_deadline, limit))
            sleep = Mock()
            clock = SimpleNamespace(monotonic=lambda: next(readings), time_ns=time.time_ns, sleep=sleep)
            with (patch.object(file_lock, "time", clock),
                  self.assertRaises(file_lock.ClaudeConfigLockRefused) as refusal,
                  file_lock.claude_config_lock(path)):
                self.fail("Acquired a foreign lock directory.")
            sleep.assert_called_once_with(limit - before_deadline)
            self.assertIn(str(path), str(refusal.exception))
            self.assertEqual(len(str(refusal.exception).splitlines()), 1)
            self.assertTrue(lock.is_dir())
            self.assertEqual(lock.stat().st_ino, inode)

    def test_claude_config_lock_refuses_a_nonempty_file(self) -> None:
        for scenario, message in (
            ("nonempty file", "expected a lock directory or an empty legacy lock file"),
            ("mkdir denied", "cannot take the Claude settings lock: PermissionError: [Errno 13]"),
        ):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory, ExitStack() as fixture:
                path = Path(directory) / ".claude.json"
                lock = path.with_name(path.name + ".lock")
                existing_lock = None
                if scenario == "nonempty file":
                    original = b"other lock data"
                    _ = lock.write_bytes(original)
                    existing_lock = (original, lock.stat().st_ino)
                else:
                    denied = PermissionError(errno.EACCES, os.strerror(errno.EACCES), lock)
                    _ = fixture.enter_context(patch.object(Path, "mkdir", side_effect=denied))
                with (self.assertRaises(file_lock.ClaudeConfigLockRefused) as refusal,
                      file_lock.claude_config_lock(path)):
                    self.fail("Acquired a lock that must be refused.")
                self.assertIn(str(lock), str(refusal.exception))
                self.assertEqual(len(str(refusal.exception).splitlines()), 1)
                self.assertIn(message, str(refusal.exception))
                if existing_lock is None:
                    self.assertFalse(lock.exists())
                else:
                    self.assertEqual((lock.read_bytes(), lock.stat().st_ino), existing_lock)
