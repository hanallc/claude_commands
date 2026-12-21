"""Check the main push lock hold record."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.lib import main_push_lock


class MainPushLockRecordTests(unittest.TestCase):
    checkout: Path = Path()
    record: Path = Path()

    @override
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.checkout = Path(folder.name)
        _ = subprocess.run(["git", "init", "-q", str(self.checkout)], check=True, timeout=30)
        self.record = self.checkout / ".git" / main_push_lock.RECORD_NAME

    def lines(self) -> list[dict[str, object]]:
        return [cast(dict[str, object], json.loads(line)) for line in self.record.read_text().splitlines()]

    def test_merge_running_is_true_only_while_a_merge_lock_is_held(self) -> None:
        with main_push_lock.merge_lock(self.checkout, "earlier.test"):
            self.assertEqual(main_push_lock.running_merge(self.checkout), "earlier.test")
        self.assertIsNone(main_push_lock.running_merge(self.checkout))
        self.assertFalse(main_push_lock.merge_running(self.checkout))
        with main_push_lock.merge_lock(self.checkout, "linus"):
            with mock.patch.dict(os.environ, {"GIT_DIR": str(self.checkout / ".git")}):
                self.assertEqual(main_push_lock.running_merge(self.checkout.parent), "linus")
            self.assertEqual(main_push_lock.running_merge(self.checkout / ".git"), "linus")
            self.assertTrue(main_push_lock.merge_running(self.checkout / ".git"))
            self.assertTrue(main_push_lock.merge_running(self.checkout))
        self.assertFalse(main_push_lock.merge_running(self.checkout))
        with (self.checkout / ".git/main-push.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertFalse(main_push_lock.merge_running(self.checkout))

    def test_each_hold_appends_holder_wait_and_hold_seconds(self) -> None:
        with main_push_lock.main_push_lock(self.checkout, "first"):
            time.sleep(0.05)
        with main_push_lock.main_push_lock(self.checkout, "second"):
            pass
        first, second = self.lines()
        self.assertEqual((first["holder"], second["holder"]), ("first", "second"))
        self.assertGreaterEqual(cast(float, first["held_seconds"]), 0.05)
        self.assertGreaterEqual(cast(float, second["waited_seconds"]), 0.0)
        self.assertEqual(sorted(first), ["acquired_at", "held_seconds", "holder", "pid", "waited_seconds"])

    def test_a_nested_hold_writes_one_line(self) -> None:
        with main_push_lock.main_push_lock(self.checkout, "outer"):
            subfolder = self.checkout / "subfolder"
            subfolder.mkdir()
            self.assertEqual(main_push_lock.held_environment(subfolder)["MAIN_PUSH_LOCK_HELD"],
                             str((self.checkout / ".git/main-push.lock").resolve()))
            with main_push_lock.main_push_lock(self.checkout, "inner"):
                pass
        self.assertEqual([line["holder"] for line in self.lines()], ["outer"])

    def test_lines_past_the_retention_go(self) -> None:
        old = json.dumps({"holder": "old", "acquired_at": time.time() - 15 * 86400})
        recent = json.dumps({"holder": "recent", "acquired_at": time.time() - 86400})
        _ = self.record.write_text(f"{old}\n{recent}\n")
        with main_push_lock.main_push_lock(self.checkout, "now"):
            pass
        self.assertEqual([line["holder"] for line in self.lines()], ["recent", "now"])

    def test_each_hold_reads_the_inherited_hold_from_its_own_environment(self) -> None:
        # verify_helper.py runs many commands in one process, each with its own environment.
        with main_push_lock.main_push_lock(self.checkout, "parent"):
            path = main_push_lock.held_environment(self.checkout)["MAIN_PUSH_LOCK_HELD"]
        unheld = {key: value for key, value in os.environ.items() if key != "MAIN_PUSH_LOCK_HELD"}
        with open(path, "a") as parent:
            fcntl.flock(parent, fcntl.LOCK_EX)
            with mock.patch.dict(os.environ, unheld, clear=True), self.assertRaises(BlockingIOError):
                with main_push_lock.main_push_lock(self.checkout, "plain", wait=False):
                    pass
            with mock.patch.dict(os.environ, {"MAIN_PUSH_LOCK_HELD": path}):
                with main_push_lock.main_push_lock(self.checkout, "child", wait=False):
                    pass
        self.assertEqual([line["holder"] for line in self.lines()], ["parent"])


if __name__ == "__main__":
    _ = unittest.main()
