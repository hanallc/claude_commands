"""Real verification hold waits: events."""

from __future__ import annotations

import ctypes
from contextlib import nullcontext
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import cast
from unittest import mock

from scripts.lib.helper_tree_test_support import verify_test_environment
from scripts.direct.verify_hold_wait_test_support import (
    VerifyHoldWaitFixture,
    grant_call,
    local_hold_environment,
    read_cycle_file,
    release_registered_call,
)
from scripts.direct.wait_for_test_state import wait_until
from scripts.direct.verify_mac_offload_test_support import observe_native_release_wait
from scripts.lib.shell_test_support import shell_function
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


class VerifyHoldWaitTests(VerifyHoldWaitFixture):
    def test_hold_release_records_before_the_fixture_restores_its_environment(self) -> None:
        startup = self.fixture.root / "caller-startup.sh"
        _ = startup.write_text(': > "${BASH_SOURCE[0]}.ran"\nexit 97\n')
        caller_environment = {"BASH_ENV": str(startup)}
        environments: tuple[tuple[str, dict[str, str], dict[str, str]], ...] = (
            ("ambient", {}, {}),
            ("marked", self.fixture.environment, {}),
            ("caller-startup", {}, caller_environment),
        )
        for count, (name, environment, caller) in enumerate(environments, 1):
            with self.subTest(environment=name):
                self.hold()
                with mock.patch.dict(os.environ, caller), local_hold_environment(environment):
                    grant_call(self.cycle_file)
                recorded: list[tuple[object, object]] = []
                for path in (self.fixture.root / "buildlog").rglob("*.jsonl"):
                    for line in path.read_text().splitlines():
                        row = cast(dict[str, object], json.loads(line))
                        if row.get("kind") == "hold_event":
                            recorded.append((row.get("event"), row.get("holder")))
                self.assertEqual(recorded, [("ended", "hana")] * count)
                self.assertFalse(startup.with_suffix(".sh.ran").exists())

    def test_local_admission_waits_for_release_notifications_instead_of_sleeping(self) -> None:
        from scripts.build_targets import build_targets

        self.hold()
        waits: list[float] = []

        def grant_during_wait(seconds: float) -> None:
            waits.append(seconds)
            grant_call(self.cycle_file)

        require_notifications = (nullcontext() if sys.platform == "darwin" else mock.patch.object(
            time, "sleep", side_effect=AssertionError("local admission must wake on release")))
        with (local_hold_environment(self.fixture.environment), require_notifications,
              observe_native_release_wait(grant_during_wait)):
            self.assertEqual(build_targets.command_wait_local("notification-call"), 0)
        self.assertEqual(waits, [0.01])

    def test_local_admission_without_inotify_polls_until_release(self) -> None:
        from scripts.build_targets import build_targets

        self.hold()
        library = ctypes.CDLL
        caller = threading.get_ident()

        def unavailable_for_caller(name: str | None, *, use_errno: bool = False) -> object:
            if threading.get_ident() == caller:
                return object()
            return library(name, use_errno=use_errno)

        def release_on_poll(_seconds: float) -> None:
            grant_call(self.cycle_file)

        with local_hold_environment(self.fixture.environment):
            with mock.patch.object(ctypes, "CDLL", side_effect=unavailable_for_caller), \
                 mock.patch.object(time, "sleep", side_effect=release_on_poll) as polling:
                self.assertEqual(build_targets.command_wait_local("polling-call"), 0)
            polling.assert_called_once_with(0.01)
        self.assertEqual(read_cycle_file(self.cycle_file)["entries"], [])

    def test_local_release_waiter_keeps_linux_notifications(self) -> None:
        from scripts.direct import local_release_wait

        holders = self.fixture.root / "event-holders"
        release = self.fixture.root / "event-release"
        holders.mkdir()
        release.mkdir()
        with local_release_wait.local_release_waiter(holders, release) as waiter:
            waiter.arm()
            _ = (holders / "owner").write_text("released")
            if isinstance(waiter, local_release_wait.IntervalReleasePolling):
                self.assertEqual(sys.platform, "darwin")
                deadline = time.monotonic() + 0.01
                waiter.wait(0.01)
                self.assertGreaterEqual(time.monotonic(), deadline)
            else:
                self.assertIsInstance(waiter, local_release_wait.LocalReleaseEvents)
                with mock.patch.object(time, "sleep", side_effect=AssertionError("Linux must use notifications")):
                    waiter.wait(TEST_HANG_GUARD_SECS)

    def test_local_release_waiter_polls_when_kernel_lacks_inotify(self) -> None:
        from scripts.direct import local_release_wait

        for unavailable in (errno.ENOSYS, errno.ENOTSUP):
            with self.subTest(errno=unavailable), \
                 mock.patch.object(local_release_wait, "LocalReleaseEvents", side_effect=OSError(unavailable, "unavailable")), \
                 mock.patch.object(time, "sleep") as polling:
                with local_release_wait.local_release_waiter(self.fixture.root, self.fixture.root) as waiter:
                    self.assertIsInstance(waiter, local_release_wait.IntervalReleasePolling)
                    waiter.arm()
                    waiter.wait(15)
                polling.assert_called_once_with(15)

    def test_local_release_waiter_does_not_hide_resource_errors(self) -> None:
        from scripts.direct import local_release_wait

        with mock.patch.object(local_release_wait, "LocalReleaseEvents", side_effect=OSError(errno.EMFILE, "exhausted")), \
             self.assertRaises(OSError) as failed:
            _ = local_release_wait.local_release_waiter(self.fixture.root, self.fixture.root)
        self.assertEqual(failed.exception.errno, errno.EMFILE)

    def test_fixture_releases_a_call_when_a_scanned_directory_disappears(self) -> None:
        from scripts.lib import inotify

        self.hold()
        vanished = self.fixture.root / "watch-race" / "nested" / "verify-99"
        vanished.mkdir(parents=True)
        removed = threading.Event()
        add_watch = inotify.add_watch

        def remove_before_watch(descriptor: int, path: Path, mask: int = inotify.DIRECTORY_CHANGES) -> int:
            if path == vanished:
                vanished.rmdir()
                removed.set()
            return add_watch(descriptor, path, mask)

        is_dir = Path.is_dir

        def remove_during_scan(directory: Path) -> bool:
            if directory == vanished and not removed.is_set():
                vanished.rmdir()
                removed.set()
            return is_dir(directory)

        removal = (mock.patch.object(Path, "is_dir", autospec=True, side_effect=remove_during_scan)
                   if os.uname().sysname == "Darwin"
                   else mock.patch.object(inotify, "add_watch", side_effect=remove_before_watch))
        with removal, release_registered_call(self.cycle_file):
            result = self.fixture.verify("test", "sample", "--local", "directory removal", "--filter", "smoke")
        self.assertTrue(removed.is_set(), "The directory must disappear before the wait checks state.")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self.fixture.local_runs()), 1)


class PlacementWaitModeTests(unittest.TestCase):
    def test_only_the_first_empty_reply_of_an_episode_wakes_at_the_next_pass(self) -> None:
        source = (Path(__file__).resolve().parent / "verify.sh").read_text()
        with tempfile.TemporaryDirectory() as directory:
            calls = Path(directory) / "calls"
            script = "\n".join((
                "set -euo pipefail",
                'record() { printf \'%s\\n\' "$4 $5" >> "$CALLS"; }',
                "PY=record LOCAL_RELEASE_WAIT_SCRIPT=wait BUILDLOG_CALL_ID=call PHASE_RESOURCE_WAIT=''",
                "PLACEMENT_WAIT_MEMORY=0 PLACEMENT_EVIDENCE_EPISODE='' HOLD_WAITER_PID=''",
                "start_routing_wait() { :; }",
                "build_hold_nothing_held() { return 0; }",
                shell_function(source, "wait_for_placement"),
                "PLACEMENT_EPISODE=one; wait_for_placement; wait_for_placement; wait_for_placement",
                "PLACEMENT_EPISODE=two; wait_for_placement",
                "PLACEMENT_WAIT_MEMORY=1; PLACEMENT_EPISODE=three; wait_for_placement",
            ))
            result = subprocess.run(["bash", "-c", script], env={**verify_test_environment(), "CALLS": str(calls)},
                                    capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls.read_text().splitlines(), [
                "one evidence", "one resource", "one resource", "two evidence", "three resource"])


class ReleaseDeadlineTests(unittest.TestCase):
    def test_wait_returns_by_its_deadline_when_irrelevant_events_never_stop(self) -> None:
        from scripts.direct.local_release_wait import IntervalReleasePolling, local_release_waiter

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "watched"
            directory.mkdir()
            with local_release_waiter(directory, directory) as waiter:
                waiter.arm()
                noise = directory / ".noise"
                noise.touch()
                if isinstance(waiter, IntervalReleasePolling):
                    self.assertEqual(sys.platform, "darwin")
                    stop = threading.Event()
                    writing = threading.Event()

                    def write_noise() -> None:
                        while True:
                            _ = noise.write_text("noise")
                            writing.set()
                            if stop.wait(0.001):
                                return

                    worker = threading.Thread(target=write_noise)
                    worker.start()
                    try:
                        self.assertTrue(writing.wait(TEST_HANG_GUARD_SECS))
                        deadline = time.monotonic() + 0.05
                        waiter.wait(0.05)
                        finished = time.monotonic()
                        self.assertGreaterEqual(finished, deadline)
                        self.assertLess(finished, deadline + 5)
                    finally:
                        stop.set()
                        worker.join(TEST_HANG_GUARD_SECS)
                    self.assertEqual(noise.read_text(), "noise")
                    return
                batch = os.read(waiter.descriptor, 65536)
                _ = noise.write_text("noise")
                duration = 0.05
                deadline = time.monotonic() + duration
                limit = deadline + 5

                def continuous_events(descriptor: int, size: int) -> bytes:
                    del descriptor, size
                    if time.monotonic() >= limit:
                        raise AssertionError("The wait must return while events continue.")
                    return batch

                with mock.patch.object(os, "read", side_effect=continuous_events):
                    waiter.wait(duration)
                finished = time.monotonic()
                self.assertGreaterEqual(finished, deadline)
                self.assertLess(finished, limit)


class OpenLogWaitTests(unittest.TestCase):
    def test_shared_wait_reads_a_line_before_the_writer_closes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            log = directory / "output.log"
            log.touch()
            write = threading.Event()
            close = threading.Event()

            def writer() -> None:
                with log.open("a") as stream:
                    if write.wait(TEST_HANG_GUARD_SECS):
                        _ = stream.write("ready\n")
                        stream.flush()
                        _ = close.wait(TEST_HANG_GUARD_SECS)

            def ready() -> bool:
                found = "ready\n" in log.read_text()
                write.set()
                return found

            worker = threading.Thread(target=writer)
            worker.start()
            try:
                wait_until(ready, directory, watch_writes=True)
                self.assertIn("ready\n", log.read_text())
                self.assertTrue(worker.is_alive(), "The writer must keep the log open.")
            finally:
                close.set()
                worker.join(TEST_HANG_GUARD_SECS)


if __name__ == "__main__":
    _ = unittest.main()
