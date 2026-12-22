"""A checkout move keeps Git's index lock until the ref moves, and only then puts the new index in place."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
from typing import cast, override
import unittest
from unittest import mock

from scripts.lib import index_move
from scripts.lib.git_test_support import NO_DETACHED_MAINTENANCE
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


class IndexMoveTests(unittest.TestCase):
    checkout: Path = Path()
    old: str = ""
    new: str = ""

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="index-move-")))
        environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                           GIT_AUTHOR_NAME="Move Test", GIT_AUTHOR_EMAIL="move@example.invalid",
                           GIT_COMMITTER_NAME="Move Test", GIT_COMMITTER_EMAIL="move@example.invalid")
        environment.update(NO_DETACHED_MAINTENANCE)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment, clear=True)))
        self.checkout = root / "checkout"
        self.checkout.mkdir()
        _ = self.git("init", "-q", "-b", "main")
        _ = (self.checkout / "file.txt").write_text("old\n")
        _ = self.git("add", ".")
        _ = self.git("commit", "-qm", "old")
        self.old = self.git("rev-parse", "HEAD")
        _ = (self.checkout / "file.txt").write_text("new\n")
        _ = self.git("commit", "-qam", "new")
        self.new = self.git("rev-parse", "HEAD")
        _ = self.git("reset", "-q", "--hard", self.old)

    def git(self, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(self.checkout), *arguments], check=True, capture_output=True,
                              text=True, timeout=TEST_HANG_GUARD_SECS).stdout.strip()

    def lock(self) -> Path:
        return index_move.index_path(self.checkout).with_suffix(".lock")

    def test_a_reader_sees_the_old_index_until_the_ref_moves(self) -> None:
        with index_move.one_lock_move(self.checkout, self.new) as private:
            _ = subprocess.run(["git", "-C", str(self.checkout), "read-tree", "-m", "-u", self.old, self.new],
                               env=private, check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual((self.checkout / "file.txt").read_text(), "new\n")
            self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
            self.assertTrue(self.lock().exists())
            _ = self.git("update-ref", "HEAD", self.new, self.old)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertFalse(self.lock().exists())
        self.assertFalse(index_move.private_index(self.checkout).exists())

    def test_an_error_before_the_ref_moves_keeps_the_live_index(self) -> None:
        with self.assertRaisesRegex(OSError, "fixture"), index_move.one_lock_move(self.checkout, self.new):
            raise OSError("fixture")
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
        self.assertFalse(self.lock().exists())
        self.assertFalse(index_move.private_index(self.checkout).exists())

    def test_an_error_after_the_ref_moves_puts_the_new_index_in_place(self) -> None:
        with self.assertRaisesRegex(KeyboardInterrupt, "fixture"), \
                index_move.one_lock_move(self.checkout, self.new) as private:
            _ = subprocess.run(["git", "-C", str(self.checkout), "read-tree", "-m", "-u", self.old, self.new],
                               env=private, check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
            _ = self.git("update-ref", "HEAD", self.new, self.old)
            raise KeyboardInterrupt("fixture")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertFalse(self.lock().exists())
        self.assertFalse(index_move.private_index(self.checkout).exists())

    def test_a_held_lock_refuses_the_move_and_stays(self) -> None:
        _ = self.lock().write_text("")
        with self.assertRaisesRegex(OSError, "another Git command changes the index"):
            with index_move.one_lock_move(self.checkout, self.new):
                self.fail("the move started")
        self.assertTrue(self.lock().exists())


if __name__ == "__main__":
    _ = unittest.main()
