"""Tests of the shared browser helpers."""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from typing import cast
from unittest.mock import Mock, patch

from scripts.lib.process_supervisor import ManagedProcess
from scripts.review_links import browser_test_support

DEV_SHM = "/dev/shm/"


class StartRefused(Exception):
    """Stop a browser start after its process call."""


class SharedBrowserEnvironmentTests(unittest.TestCase):
    def test_shared_browsers_start_without_the_environment_patch_of_a_test(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            cache = str(Path(temporary) / "cache")
            chrome_root = Path(temporary) / "chrome"
            chrome_root.mkdir()
            with (patch.dict(os.environ, {"XDG_CACHE_HOME": cache, "TEST_BROWSER_VALUE": "kept"}),
                  patch("subprocess.Popen", side_effect=StartRefused) as start,
                  patch("tempfile.mkdtemp", return_value=str(chrome_root))):
                with self.assertRaises(StartRefused):
                    _ = browser_test_support.MarionetteFirefox(Path(temporary))
                with self.assertRaises(StartRefused):
                    _ = browser_test_support.PageChrome("chrome", ())
        environments = [cast(dict[str, str], call.kwargs["env"]) for call in start.call_args_list]
        process_cache = browser_test_support.PROCESS_BROWSER_FOLDERS["XDG_CACHE_HOME"]
        self.assertNotEqual(process_cache, cache)
        self.assertEqual([(environment.get("XDG_CACHE_HOME"), environment["TEST_BROWSER_VALUE"]) for environment in environments],
                         [(process_cache, "kept")] * 2)


class MarionettePortTests(unittest.TestCase):
    def test_the_port_wait_reads_the_port_that_firefox_writes_after_it_creates_the_empty_file(self) -> None:
        # Firefox creates the port file empty and then writes the port. An empty read is not the port.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            port_file = root / "firefox" / "MarionetteActivePort"
            port_file.parent.mkdir()
            _ = port_file.write_text("")

            def write_port(_seconds: float) -> None:
                _ = port_file.write_text("2828")

            # Firefox runs: its process has no exit status yet.
            firefox = Mock(spec=ManagedProcess, poll=Mock(return_value=None))
            with patch.object(time, "sleep", side_effect=write_port) as sleep:
                port = browser_test_support.marionette_port(root, firefox, time.monotonic() + 30)
        self.assertEqual((port, sleep.call_count), (2828, 1))


def dev_shm_files(group: int) -> set[str]:
    """Name the files directly in DEV_SHM that the processes of one group map or hold open.

    A gate TMPDIR can be under DEV_SHM. Files in that TMPDIR are not shared memory files.
    """
    paths: set[str] = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            if int((entry / "stat").read_text().rsplit(") ", 1)[1].split()[2]) != group:
                continue
            paths.update(line.split(maxsplit=5)[5] for line in (entry / "maps").read_text().splitlines()
                         if f" {DEV_SHM}" in line)
            paths.update(os.readlink(descriptor) for descriptor in (entry / "fd").iterdir())
        except (OSError, IndexError, ValueError):
            continue
    files = {path.removesuffix(" (deleted)") for path in paths}
    return {file for file in files if file.startswith(DEV_SHM) and "/" not in file.removeprefix(DEV_SHM)}


@unittest.skipUnless(shutil.which("google-chrome") and Path("/proc/self/maps").exists(), "The test needs Chrome on Linux")
class ChromeSharedMemoryTests(unittest.TestCase):
    def test_test_chrome_writes_no_shared_memory_file_to_dev_shm(self) -> None:
        # A shared memory file stays when Chrome stops before it unlinks the file. A file Chrome never makes cannot stay.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            chrome = browser_test_support.Chrome(root)
            try:
                fixture = dev_shm_files(chrome.process.pid)
            finally:
                chrome.close()
            page = browser_test_support.PageChrome("google-chrome", ())
            try:
                shared = dev_shm_files(page.process.pid)
            finally:
                page.close()
        self.assertEqual((fixture, shared), (set(), set()))


if __name__ == "__main__":
    _ = unittest.main()
