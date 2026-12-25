"""Exercise the trial guards without a ticket reader."""
from contextlib import closing, nullcontext
import gzip
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from typing import override
from unittest.mock import patch

from scripts.style import ticket_live_trial as trial


class TrialTests(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_pressure(self) -> None:
        template = "some avg10=0 avg60={} avg300=0\nfull avg10=0 avg60={} avg300=0"
        self.assertTrue(trial.pressure_ok(template.format(24.99, 9.99)))
        for some, full in ((25, 0), (0, 10), (0, -1)):
            self.assertFalse(trial.pressure_ok(template.format(some, full)))
        self.assertFalse(trial.pressure_ok(""))

    def test_disk_limit(self) -> None:
        path = self.root / "io.stat"
        _ = path.write_text("254:0 rbytes=29999999998 wbytes=1\n254:1 rbytes=0 wbytes=1\n259:0 rbytes=5 wbytes=0")
        counts = trial.traffic(path, {"254:0", "254:1"})
        self.assertEqual(counts, (29_999_999_998, 2))
        with self.assertRaisesRegex(RuntimeError, "disk limit"):
            trial.budget(float("inf"), counts)

    def test_time_limit(self) -> None:
        with self.assertRaises(TimeoutError):
            trial.budget(time.monotonic(), (0, 0))

    def test_second_start(self) -> None:
        path = self.root / "pair.txt"
        with trial.single_run(path):
            with self.assertRaises(BlockingIOError), trial.single_run(path):
                self.fail("Concurrent trial")
            _ = path.write_text("Equal")
        with self.assertRaises(FileExistsError), trial.single_run(path):
            self.fail("Finished trial")

    def test_capture_uses_tool_folder(self) -> None:
        from scripts.lib import build_folders

        leased = self.root / "ticket-live-trial"
        with (patch.object(trial, "capture_parent", return_value=self.root),
              patch.object(build_folders, "tool_folder", return_value=nullcontext(leased)) as allocate):
            with trial.capture() as folder:
                self.assertEqual(folder, leased)
            allocate.assert_called_once_with("ticket-live-trial", self.root)
            leased.mkdir()
            (self.root / "other").mkdir()
            with self.assertRaisesRegex(RuntimeError, "Two captures"), trial.capture():
                self.fail("Third capture")
            self.assertEqual(allocate.call_count, 1)

    def test_admit_with_closed_repository_lane(self) -> None:
        from scripts.build_queue.test_queue_place import QueuePlaceFixture
        from scripts.lint.memory_test_support import write_config_fixture

        pair = trial.Pair("a" * 40, "b" * 40, self.root, "c" * 64, "d" * 64)
        with QueuePlaceFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_targets.conf", "lanes.natedev.claude_commands=0\n")

            def probe(request: trial.Pair) -> list[str]:
                self.assertEqual(request, pair)
                _ = fixture.reservation()
                return [sys.executable, "-c", "import os; assert os.environ['BUILDLOG_RESERVED_STEP']"]

            with patch.object(trial, "worker_command", side_effect=probe):
                self.assertEqual(trial.admit(pair), 0)
            fixture.assert_cleaned(self)

    def test_write_protection(self) -> None:
        args = trial.box(self.root, objects=True)
        self.assertIn("--unshare-net", args)
        writable = [args[i+1:i+3] for i, flag in enumerate(args) if flag == "--bind"]
        self.assertEqual(writable, [[str(self.root), str(trial.INSIDE)],
                                    [str(self.root / "publication"), str(Path.home() / trial.PUBLICATION)]])
        readonly = [args[i+2] for i, flag in enumerate(args) if flag == "--ro-bind"]
        self.assertIn(str(Path.home()), readonly)
        for name in trial.REPOS:
            self.assertIn(str(trial.INSIDE / f"{name}.git/objects"), readonly)
        self.assertNotIn("/tmp/source", args)

    def test_lock_limit(self) -> None:
        source = self.root / "test.sqlite"
        with closing(sqlite3.connect(source, timeout=1)) as db:
            _ = db.executescript("CREATE TABLE ledger_revision(revision); INSERT INTO ledger_revision VALUES(7);")
            with self.assertRaises((TimeoutError, BrokenPipeError)), trial.locked(source, 0.1) as (revision, _deadline):
                self.assertEqual(revision, 7)
                _ = db.execute("BEGIN EXCLUSIVE")
            db.rollback()
            _ = db.execute("BEGIN EXCLUSIVE")

    def test_first_difference(self) -> None:
        first, second = self.root / "first", self.root / "second"
        for file in (first, second):
            with gzip.open(file, "wt") as stream:
                print("same", file.name, sep="\n", file=stream)
        with self.assertRaisesRegex(ValueError, "record 2, column 1"):
            trial.compare(first, second)
