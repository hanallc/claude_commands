"""Test the Firefox profile folder of a page picture."""
from __future__ import annotations

import errno
import fcntl
import io
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from typing import cast, override
from unittest.mock import patch

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.review_links import capture_profile, serve
from scripts.review_links.review_links_test_support import (
    ReviewLinksServerFixture, live_capture, setUpModule as setUpModule,
)

PNG = b"\x89PNG\r\n\x1a\nimage"


class CaptureProfileTests(unittest.TestCase):
    memory: Path = Path()
    temporary: Path = Path()

    @override
    def setUp(self) -> None:
        self.memory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.temporary = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.use_memory(self.memory)
        _ = self.enterContext(patch.object(tempfile, "tempdir", str(self.temporary)))

    def use_memory(self, root: Path) -> None:
        _ = self.enterContext(patch.object(capture_profile, "MEMORY_ROOT", root))

    def left_profile(self) -> Path:
        folder = Path(tempfile.mkdtemp(prefix=capture_profile.PREFIX, dir=self.memory))
        _ = (folder / "user.js").write_text("settings", encoding="utf-8")
        (folder / "cache").mkdir()
        return folder

    def test_the_profile_is_in_memory_and_ends_with_the_picture(self) -> None:
        with capture_profile.capture_profile("settings") as profile:
            self.assertEqual(profile.folder.parent, self.memory)
            self.assertEqual((profile.folder / "user.js").read_text(encoding="utf-8"), "settings")
        self.assertEqual(list(self.memory.iterdir()), [])

    def test_the_temporary_folder_holds_the_profile_when_memory_cannot(self) -> None:
        def refuse(_descriptor: int, _operation: int) -> None:
            if any(self.memory.iterdir()):
                raise OSError(errno.ENOSPC, "No space left on device")

        full = SimpleNamespace(free=capture_profile.MEMORY_FREE_BYTES - 1)
        cases = {
            "missing": patch.object(capture_profile, "MEMORY_ROOT", self.memory / "missing"),
            "no folder": patch.object(capture_profile, "MEMORY_ROOT", Path("/proc")),
            "almost full": patch.object(shutil, "disk_usage", return_value=full),
            "refuses a later step": patch.object(fcntl, "flock", side_effect=refuse),
        }
        for name, case in cases.items():
            with self.subTest(name), case:
                with capture_profile.capture_profile("settings") as profile:
                    self.assertEqual(profile.folder.parent, self.temporary)
                    self.assertEqual((profile.folder / "user.js").read_text(encoding="utf-8"), "settings")
                self.assertEqual([*self.memory.iterdir(), *self.temporary.iterdir()], [])

    def test_a_left_profile_goes_only_when_no_program_holds_it(self) -> None:
        left = self.left_profile()
        new = Path(tempfile.mkdtemp(prefix=capture_profile.PREFIX, dir=self.memory))
        other = Path(tempfile.mkdtemp(prefix="other-", dir=self.memory))
        with capture_profile.capture_profile("settings") as profile:
            capture_profile.remove_left_profiles()
            self.assertEqual(set(self.memory.iterdir()), {new, other, profile.folder})
        self.assertFalse(left.exists())

    def test_a_browser_that_outlives_its_server_keeps_the_profile(self) -> None:
        server = """if True:
            import os, subprocess, sys
            from pathlib import Path
            from scripts.review_links import capture_profile
            capture_profile.MEMORY_ROOT = Path(sys.argv[1])
            with capture_profile.capture_profile("settings") as profile:
                browser = subprocess.Popen(["cat"], pass_fds=(profile.lock,), stdout=subprocess.DEVNULL)
                print(profile.folder, flush=True)
                os._exit(0)
        """
        stopped = subprocess.Popen([sys.executable, "-c", server, str(self.memory)], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, text=True, cwd=Path(__file__).parents[2])
        with stopped:
            assert stopped.stdin is not None and stopped.stdout is not None
            folder = Path(cast(str, stopped.stdout.readline()).strip())
            self.assertEqual(stopped.wait(TEST_HANG_GUARD_SECS), 0)
            capture_profile.remove_left_profiles()
            self.assertTrue(folder.is_dir())
            # The browser ends when its input ends.
            stopped.stdin.close()
            descriptor = os.open(folder, os.O_RDONLY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
            finally:
                os.close(descriptor)
            capture_profile.remove_left_profiles()
            self.assertFalse(folder.exists())

    def browser(self, script: str) -> str:
        """Make a program that takes the place of Firefox. The script reads the profile as $p and the picture as $o."""
        program = self.temporary / "firefox"
        _ = program.write_text(f'#!/bin/sh\np=$4 o=$8\n{script}\n', encoding="utf-8")
        program.chmod(0o700)
        return str(program)

    def test_a_picture_uses_the_memory_profile_and_removes_a_left_one(self) -> None:
        left = self.left_profile()
        record = self.temporary / "profile"
        image = self.temporary / "image"
        _ = image.write_bytes(PNG)
        firefox = self.browser(f'echo "$p" > {shlex.quote(str(record))}; cp {shlex.quote(str(image))} "$o"')
        self.assertEqual(serve.page_screenshot(firefox, "http://127.0.0.1/?token=secret", live_capture()), PNG)
        self.assertEqual(Path(record.read_text(encoding="utf-8").strip()).parent, self.memory)
        self.assertFalse(left.exists())
        self.assertEqual(list(self.memory.iterdir()), [])


class PageCaptureLogTests(ReviewLinksServerFixture):
    def test_a_failed_picture_logs_its_reason_and_time_with_no_private_text(self) -> None:
        command = ["firefox", "http://127.0.0.1/?token=secret"]
        cases: list[tuple[OSError | subprocess.SubprocessError, str]] = [
            (subprocess.TimeoutExpired(command, 15), "Firefox did not finish in 15 s"),
            (subprocess.CalledProcessError(3, command), "Firefox ended with status 3"),
            (OSError(errno.ENOSPC, "No space left on device", "/dev/shm/secret"), "No space left on device"),
            (OSError("Firefox did not return a PNG within the attachment limit."),
             "Firefox did not return a PNG within the attachment limit."),
        ]
        capture = live_capture(document="<p>secret</p>")
        for error, reason in cases:
            with (self.subTest(reason), patch.object(serve, "page_screenshot", side_effect=error),
                  redirect_stderr(io.StringIO()) as log):
                self.assertTrue(self.server.capture_slot.acquire(timeout=TEST_HANG_GUARD_SECS))
                self.server.capture_page("key", "firefox", "http://127.0.0.1/console/review.html", capture)
                line = log.getvalue()
                self.assertRegex(line, r"\Areview-links page capture: no picture after \d+\.\d s: ")
                self.assertTrue(line.endswith(f" s: {reason}\n"), line)
                self.assertNotIn("secret", line)
