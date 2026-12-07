"""Test the free space reader with a stub osascript; nothing reads a real Mac."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.lib import free_space


class FreeSpaceTest(unittest.TestCase):
    def test_macos_reads_the_important_usage_number(self) -> None:
        reply = subprocess.CompletedProcess(["osascript"], 0, "172234019588\n", "")
        with (mock.patch.object(sys, "platform", "darwin"),
              mock.patch.object(subprocess, "run", return_value=reply) as run):
            self.assertEqual(free_space.free_bytes("/Users/fixture"), 172234019588)
        self.assertEqual(run.call_args.args[0], free_space.important_usage_words("/Users/fixture"))

    def test_macos_failure_is_an_os_error(self) -> None:
        for reply in (subprocess.CompletedProcess(["osascript"], 1, "", "execution error"),
                      subprocess.CompletedProcess(["osascript"], 0, "undefined\n", "")):
            with (self.subTest(reply=reply),
                  mock.patch.object(sys, "platform", "darwin"),
                  mock.patch.object(subprocess, "run", return_value=reply),
                  self.assertRaisesRegex(OSError, "cannot read the free space of /Users/fixture")):
                _ = free_space.free_bytes("/Users/fixture")

    def test_linux_reads_statvfs(self) -> None:
        # A fixed statvfs reply: the real disk changes while other tests write to it.
        stat = os.statvfs_result((1048576, 4096, 100, 50, 7, 10, 5, 5, 0, 255))
        with (mock.patch.object(sys, "platform", "linux"),
              mock.patch.object(os, "statvfs", return_value=stat) as statvfs):
            self.assertEqual(free_space.free_bytes("/fixture"), 7 * 4096)
        statvfs.assert_called_once_with("/fixture")

    def test_the_shell_form_runs_the_same_words(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            stub = Path(directory) / "osascript"
            _ = stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            stub.chmod(0o755)
            answer = subprocess.run(["/bin/sh", "-c", free_space.important_usage_shell('"$HOME"')],
                                    env={**os.environ, "PATH": f"{directory}:{os.environ['PATH']}", "HOME": "/fixture home"},
                                    capture_output=True, text=True, timeout=10, check=True)
        self.assertEqual(answer.stdout.splitlines(), free_space.important_usage_words("/fixture home")[1:])


if __name__ == "__main__":
    _ = unittest.main()
