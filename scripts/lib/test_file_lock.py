"""Keep exclusive locks across concurrent operations and exceptions."""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import cast, override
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
            with file_lock.exclusive(path, wait=False) as result:
                self.assertIs(result, file_lock.LockResult.ACQUIRED)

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


# The lock is the subject: no sync to the disk, short pauses for many changes of the holder, and no time limits,
# because a busy test disk can stop each file operation for longer than the limits of a real start.
OWN_WRITER = """
import json, os, sys, time
from pathlib import Path
from scripts.lib import atomic_file, file_lock
os.fsync = lambda _descriptor: None
file_lock.LOCK_RETRY_SECONDS = 0.001
file_lock.CLAUDE_LOCK_WAIT_SECONDS = file_lock.CLAUDE_LOCK_DEAD_SECONDS = float("inf")
path, name, count = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
print("ready", flush=True)
_ = sys.stdin.readline()
for number in range(count):
    with file_lock.claude_config_lock(path):
        settings = json.loads(path.read_text())
        settings[f"{name}{number}"] = True
        atomic_file.write_text_atomic(path, json.dumps(settings))
    time.sleep(0.001)
"""
# The steps that a system call trace of Claude 2.1.358 shows for one settings write.
CLAUDE_WRITER = """
import json, os, sys, time
from pathlib import Path
path, name, count = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
lock = path.with_name(path.name + ".lock")
print("ready", flush=True)
_ = sys.stdin.readline()
for number in range(count):
    while True:
        try:
            lock.mkdir()
            break
        except FileExistsError:
            time.sleep(0.001)
    settings = json.loads(path.read_text())
    settings[f"{name}{number}"] = True
    temporary = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    _ = temporary.write_text(json.dumps(settings))
    os.replace(temporary, path)
    lock.rmdir()
"""
# The lock of our code before the lock folder.
EARLIER_WRITER = """
import fcntl, json, os, sys
from pathlib import Path
path = Path(sys.argv[1])
with path.with_name(path.name + ".lock").open("a") as lock:
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
    settings = json.loads(path.read_text())
    print("held", flush=True)
    _ = sys.stdin.readline()
    settings["earlier"] = True
    temporary = path.with_name(path.name + ".earlier")
    _ = temporary.write_text(json.dumps(settings))
    os.replace(temporary, path)
"""


class ClaudeConfigLockTests(unittest.TestCase):
    folder: Path = Path()
    settings: Path = Path()
    lock: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = self.folder / ".claude.json"
        _ = self.settings.write_text("{}", encoding="utf-8")
        self.lock = self.folder / ".claude.json.lock"

    def start(self, script: str, *arguments: str) -> subprocess.Popen[str]:
        writer = subprocess.Popen([sys.executable, "-c", script, str(self.settings), *arguments], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True, cwd=Path(__file__).parents[2])
        self.addCleanup(writer.communicate)
        self.addCleanup(writer.kill)
        assert writer.stdout is not None
        self.assertIn(writer.stdout.readline(), ("ready\n", "held\n"))
        return writer

    def saved(self) -> dict[str, bool]:
        return cast(dict[str, bool], json.loads(self.settings.read_text(encoding="utf-8")))

    def add(self, name: str) -> None:
        with file_lock.claude_config_lock(self.settings):
            _ = self.settings.write_text(json.dumps({**self.saved(), name: True}), encoding="utf-8")

    def make_dead(self) -> None:
        dead = time.time() - file_lock.CLAUDE_LOCK_DEAD_SECONDS - 1
        os.utime(self.lock, (dead, dead))

    def test_two_writers_at_the_same_time_keep_all_entries(self) -> None:
        count = 40
        for other in (OWN_WRITER, CLAUDE_WRITER):
            with self.subTest(other="own" if other == OWN_WRITER else "claude"):
                _ = self.settings.write_text("{}", encoding="utf-8")
                writers = [self.start(OWN_WRITER, "first", str(count)), self.start(other, "second", str(count))]
                for writer in writers:
                    assert writer.stdin is not None
                    _ = writer.stdin.write("go\n")
                    writer.stdin.flush()
                self.assertEqual([writer.wait(TEST_HANG_GUARD_SECS) for writer in writers], [0, 0])
                self.assertEqual(set(self.saved()), {f"{name}{number}" for name in ("first", "second") for number in range(count)})
                self.assertFalse(self.lock.exists())

    def test_an_old_empty_lock_file_goes_away_and_the_folder_replaces_it(self) -> None:
        self.lock.touch()
        with file_lock.claude_config_lock(self.settings):
            self.assertTrue(self.lock.is_dir())
        self.assertFalse(self.lock.exists())

    def test_a_writer_with_the_earlier_code_keeps_its_entry(self) -> None:
        writer = self.start(EARLIER_WRITER)

        def finish(_seconds: float) -> None:
            _ = writer.communicate("save\n", timeout=TEST_HANG_GUARD_SECS)

        # Change the clock of file_lock only: subprocess also uses time.sleep.
        with patch.object(file_lock, "time", SimpleNamespace(monotonic=time.monotonic, time=time.time, sleep=finish)):
            self.add("new")
        self.assertEqual(self.saved(), {"earlier": True, "new": True})

    def test_a_waiting_writer_with_the_earlier_code_starts_after_our_write(self) -> None:
        with self.lock.open("a") as earlier:
            with file_lock.claude_config_lock(self.settings):
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(earlier.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(earlier.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_a_lock_path_that_becomes_a_folder_is_tried_again(self) -> None:
        self.lock.touch()
        opened = os.open

        def change(path: Path, flags: int) -> int:
            if self.lock.is_file():
                self.lock.unlink()
                self.lock.mkdir()
            return opened(path, flags)

        def release(_seconds: float) -> None:
            self.lock.rmdir()

        with patch.object(os, "open", side_effect=change), patch.object(time, "sleep", side_effect=release) as waited:
            with file_lock.claude_config_lock(self.settings):
                self.assertTrue(self.lock.is_dir())
        waited.assert_called_once()

    def test_a_new_folder_that_goes_away_before_its_open_is_made_again(self) -> None:
        opened = os.open
        removed: list[Path] = []

        def remove_first(path: Path, flags: int) -> int:
            if not removed:
                removed.append(path)
                path.rmdir()
            return opened(path, flags)

        with patch.object(os, "open", side_effect=remove_first), file_lock.claude_config_lock(self.settings):
            self.assertTrue(self.lock.is_dir())
        self.assertEqual(removed, [self.lock])

    def test_a_failed_renewal_start_leaves_no_folder(self) -> None:
        with (patch.object(threading.Thread, "start", side_effect=RuntimeError("no thread")),
              self.assertRaisesRegex(RuntimeError, "no thread")):
            self.add("new")
        self.assertFalse(self.lock.exists())

    def test_a_dead_empty_folder_goes_away(self) -> None:
        self.lock.mkdir()
        self.make_dead()
        self.add("new")
        self.assertEqual(self.saved(), {"new": True})
        self.assertFalse(self.lock.exists())

    def test_a_lock_with_content_stays_and_the_error_names_it(self) -> None:
        self.lock.mkdir()
        _ = (self.lock / "content").write_text("keep")
        self.make_dead()
        with self.assertRaisesRegex(file_lock.ClaudeLockRefused, "claude.json.lock: the lock folder .* remove the folder, then start again"):
            self.add("new")
        self.assertEqual((self.lock / "content").read_text(), "keep")
        (self.lock / "content").unlink()
        self.lock.rmdir()
        _ = self.lock.write_text("keep")
        with self.assertRaisesRegex(file_lock.ClaudeLockRefused, "claude.json.lock: the lock path .* remove the file, then start again"):
            self.add("new")
        self.assertEqual(self.lock.read_text(), "keep")
        self.assertEqual(self.saved(), {})

    def test_a_lock_in_use_stops_the_wait_after_the_limit(self) -> None:
        now = 0.0

        def pause(seconds: float) -> None:
            nonlocal now
            now += seconds

        for prepare in (self.lock.mkdir, self.lock.touch):
            prepare()
            with (self.subTest(folder=self.lock.is_dir()), patch.object(time, "monotonic", side_effect=lambda: now),
                  patch.object(time, "sleep", side_effect=pause)):
                holder = os.open(self.lock, os.O_RDONLY)
                self.addCleanup(os.close, holder)
                fcntl.flock(holder, fcntl.LOCK_EX)
                started = now
                with self.assertRaisesRegex(file_lock.ClaudeLockRefused, "claude.json.lock: another program kept the lock .* Start again"):
                    self.add("new")
                self.assertAlmostEqual(now - started, file_lock.CLAUDE_LOCK_WAIT_SECONDS, delta=1)
            self.assertTrue(self.lock.exists())
            if self.lock.is_dir():
                self.lock.rmdir()
        self.assertEqual(self.saved(), {})

    def test_a_slow_write_keeps_the_lock_alive(self) -> None:
        renewed = threading.Event()
        renew = os.utime

        def record(folder: int) -> None:
            renew(folder)
            renewed.set()

        with (patch.object(file_lock, "CLAUDE_LOCK_RENEW_SECONDS", 0.001), patch.object(os, "utime", side_effect=record),
              file_lock.claude_config_lock(self.settings)):
            dead = time.time() - file_lock.CLAUDE_LOCK_DEAD_SECONDS - 1
            renew(self.lock, (dead, dead))
            # The first signal can be from a renewal before the dead time.
            for _ in range(2):
                renewed.clear()
                self.assertTrue(renewed.wait(TEST_HANG_GUARD_SECS))
            self.assertLess(time.time() - self.lock.stat().st_mtime, file_lock.CLAUDE_LOCK_DEAD_SECONDS)
        self.assertFalse(self.lock.exists())

    def test_a_failed_write_releases_the_lock(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "write failed"), file_lock.claude_config_lock(self.settings):
            raise RuntimeError("write failed")
        self.assertFalse(self.lock.exists())

    def test_the_lock_folder_of_another_program_stays(self) -> None:
        with file_lock.claude_config_lock(self.settings):
            self.lock.rmdir()
            self.lock.mkdir()
        self.assertTrue(self.lock.is_dir())

    def test_a_linked_settings_file_has_its_lock_next_to_the_link(self) -> None:
        link = self.folder / "account" / ".claude.json"
        link.parent.mkdir()
        link.symlink_to(self.settings)
        with file_lock.claude_config_lock(link):
            self.assertTrue(link.with_name(".claude.json.lock").is_dir())
            self.assertFalse(self.lock.exists())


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
