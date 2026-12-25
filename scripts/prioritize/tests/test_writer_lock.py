from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import IO, cast, final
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

    def default_locks(self) -> tuple[Path, Path]:
        """Use temporary paths for the old lock and the default lock."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        old = root / "old/writer.lock"
        _ = self.enterContext(mock.patch.object(writer_lock, "OLD_LOCK_PATH", old))
        self.enterContext(mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(root / "state")}))
        return old, root / "state/hanadocs-prioritize/writer.lock"

    def test_the_default_lock_makes_no_old_file_or_folder(self) -> None:
        old, new = self.default_locks()
        self.assertFalse(writer_lock.lock_is_held())
        with writer_lock.acquire_writer_lock():
            self.assertTrue(writer_lock.lock_is_held())
            self.assertTrue(writer_lock.lock_is_held(new))
        self.assertFalse(writer_lock.lock_is_held())
        self.assertFalse(old.parent.exists())

    def test_the_default_path_uses_the_home_without_a_state_setting(self) -> None:
        with mock.patch.dict(os.environ, {"HOME": "/home/example", "XDG_STATE_HOME": ""}):
            self.assertEqual(writer_lock.default_lock_path(),
                             Path("/home/example/.local/state/hanadocs-prioritize/writer.lock"))

    def test_a_process_with_the_old_lock_blocks_the_default_lock_first(self) -> None:
        old, new = self.default_locks()
        old.parent.mkdir()
        _ = old.write_text("old owner\n", encoding="ascii")
        code = """
import fcntl, sys
with open(sys.argv[1], "rb") as stream:
    fcntl.flock(stream, fcntl.LOCK_EX)
    print("held", flush=True)
    sys.stdin.read()
"""
        with subprocess.Popen([sys.executable, "-c", code, str(old)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as owner:
            self.assertEqual(cast(IO[str], owner.stdout).readline(), "held\n")
            self.assertTrue(writer_lock.lock_is_held())
            with self.assertRaisesRegex(writer_lock.WriterLockError, str(old)):
                with writer_lock.acquire_writer_lock(timeout_seconds=0.05):
                    self.fail("the old lock did not block the default lock")
            self.assertFalse(new.exists())
            with writer_lock.acquire_writer_lock(new, timeout_seconds=0.05):
                self.assertTrue(writer_lock.lock_is_held(new))
            _ = owner.communicate(timeout=20)
        with writer_lock.acquire_writer_lock(timeout_seconds=0.05):
            self.assertTrue(writer_lock.lock_is_held(old))
            self.assertTrue(writer_lock.lock_is_held(new))
        self.assertEqual(old.read_text(encoding="ascii"), "old owner\n")


if __name__ == "__main__":
    _ = unittest.main()
