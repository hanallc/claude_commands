from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import final
from unittest import mock

from scripts.prioritize import writer_lock


@final
class WriterLockTests(unittest.TestCase):
    def test_lock_is_exclusive_across_processes_and_released_on_exit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "writer.lock"
            code = "\n".join(
                (
                    "import sys",
                    "from pathlib import Path",
                    "from scripts.prioritize import writer_lock",
                    "try:",
                    "    with writer_lock.acquire_writer_lock(",
                    "        Path(sys.argv[1]), timeout_seconds=0.05",
                    "    ):",
                    "        pass",
                    "except writer_lock.WriterLockError:",
                    "    raise SystemExit(7)",
                )
            )

            with writer_lock.acquire_writer_lock(path):
                self.assertTrue(writer_lock.lock_is_held(path))
                contender = subprocess.run(
                    [sys.executable, "-c", code, str(path)],
                    check=False,
                    capture_output=True,
                    text=True,
                )

            self.assertEqual(contender.returncode, 7, contender.stderr)
            self.assertFalse(writer_lock.lock_is_held(path))
            successor = subprocess.run(
                [sys.executable, "-c", code, str(path)],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(successor.returncode, 0, successor.stderr)

    def test_the_default_lock_is_in_the_state_folder(self) -> None:
        state = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {"XDG_STATE_HOME": state}))
        self.assertFalse(writer_lock.lock_is_held())
        with writer_lock.acquire_writer_lock():
            self.assertTrue(writer_lock.lock_is_held())
            self.assertTrue(writer_lock.lock_is_held(Path(state) / "hanadocs-prioritize/writer.lock"))
        self.assertFalse(writer_lock.lock_is_held())

    def test_the_default_path_uses_the_home_without_a_state_setting(self) -> None:
        with mock.patch.dict(os.environ, {"HOME": "/home/example", "XDG_STATE_HOME": ""}):
            self.assertEqual(writer_lock.default_lock_path(),
                             Path("/home/example/.local/state/hanadocs-prioritize/writer.lock"))


if __name__ == "__main__":
    _ = unittest.main()
