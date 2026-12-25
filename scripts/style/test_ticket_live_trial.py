"""Exercise the trial guards without a ticket reader."""
from contextlib import closing, nullcontext, redirect_stdout
import gzip
import hashlib
import io
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from typing import override
from unittest.mock import patch

from scripts.style import ticket_live_trial as trial

SINGLE = trial.Pair("a" * 40, "b" * 40, Path("/first"), "c" * 64, "d" * 64)
DOUBLE = trial.Pair("a" * 40, "b" * 40, Path("/first"), "c" * 64, "d" * 64,
                    trial.Pair("1" * 40, "2" * 40, Path("/second"), "3" * 64, "4" * 64))


def arguments(pair: trial.Pair) -> list[str]:
    """Give the arguments that the worker of this pair receives."""
    return ["trial", *trial.worker_command(pair)[3:]]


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
        lock, path = self.root / "live.lock", self.root / "pair.txt"
        with trial.single_run(lock, path):
            _ = path.write_text("Equal")
        with self.assertRaises(FileExistsError), trial.single_run(lock, path):
            self.fail("Finished trial")

    def test_one_live_run_for_all_pairs(self) -> None:
        def start(pair: trial.Pair, admitted: bool) -> int:
            words = [word for word in arguments(pair) if admitted or word != "--admitted"]
            with patch.object(sys, "argv", words):
                return trial.main()

        for admitted, work in ((True, "execute"), (False, "admit")):
            with self.subTest(work=work):
                def second(*_values: object, admitted: bool = admitted) -> int:
                    with self.assertRaisesRegex(BlockingIOError, "Another live trial"):
                        _ = start(DOUBLE, admitted)
                    return 0

                with (patch.dict(os.environ, HOME=str(self.root)), redirect_stdout(io.StringIO()),
                      patch.object(trial, work, side_effect=second) as run):
                    self.assertEqual(start(SINGLE, admitted), 0)
                run.assert_called_once()

    def test_pair_arguments_and_key(self) -> None:
        for pair in (SINGLE, DOUBLE):
            with (patch.dict(os.environ, HOME=str(self.root)), redirect_stdout(io.StringIO()),
                  patch.object(sys, "argv", arguments(pair)), patch.object(trial, "execute", return_value=0) as run):
                self.assertEqual(trial.main(), 0)
            run.assert_called_once_with(pair, True, self.root / ".local/state" / trial.TOOL / f"{pair.key()}.txt")
        # A finished run of one pair must keep its key.
        self.assertEqual(SINGLE.key(), hashlib.sha256(("a" * 40 + "c" * 64 + "d" * 64).encode()).hexdigest())
        self.assertNotEqual(SINGLE.key(), DOUBLE.key())

    def test_stop_signal_ends_child_and_removes_copy(self) -> None:
        _ = (self.root / "io.stat").write_text("")
        _ = (self.root / "memory.peak").write_text("1")
        child = self.root / "child"
        copy = self.root / trial.TOOL

        def stop_running_child() -> None:
            if child.exists() and child.read_text():
                self.assertTrue(copy.is_dir())
                signal.raise_signal(signal.SIGTERM)

        words = [word for word in arguments(SINGLE) if word not in ("--live", "--admitted")]
        with (redirect_stdout(io.StringIO()),
              patch.object(sys, "argv", words),
              patch.object(trial, "check_scope", return_value=self.root),
              patch.object(trial, "encrypted_devices", return_value={"254:0", "254:1"}),
              patch.object(trial, "capture_parent", return_value=self.root),
              patch.object(trial, "box", return_value=["sh", "-c", f"echo $$ > '{child}'; exec sleep 60"]),
              patch.object(trial.Meter, "stage"),
              patch.object(trial.Meter, "check", side_effect=stop_running_child),
              self.assertRaises(SystemExit) as stopped):
            _ = trial.main()
        self.assertEqual(stopped.exception.code, 128 + signal.SIGTERM)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(child.read_text()), 0)
        self.assertFalse(copy.exists())

    def test_refused_capture_keeps_pair(self) -> None:
        _ = (self.root / "io.stat").write_text("")
        _ = (self.root / "memory.peak").write_text("1")
        captures = self.root / "captures"
        captures.mkdir()
        result = self.root / "result.txt"
        removal = captures / ".removing-1-0123456789abcdef"

        def refused() -> str:
            output = io.StringIO()
            with redirect_stdout(output), patch.object(trial.Meter, "stage") as stage:
                self.assertEqual(trial.execute(SINGLE, True, result), 3)
            stage.assert_not_called()
            self.assertFalse(result.exists())
            return output.getvalue()

        with (patch.object(trial, "check_scope", return_value=self.root),
              patch.object(trial, "encrypted_devices", return_value={"254:0", "254:1"}),
              patch.object(trial, "capture_parent", return_value=captures)):
            # A fixture run holds the same folder name.
            with trial.capture() as folder:
                self.assertIn(f"{folder} is in use", refused())
                self.assertTrue(folder.is_dir())
            removal.mkdir()
            self.assertIn(f"{removal} is an unfinished removal", refused())
            self.assertTrue(removal.is_dir())

    def test_dead_copy_needs_proof(self) -> None:
        with subprocess.Popen([sys.executable, "-I", "-S", "-c", ""]) as ended:
            pass
        other = self.root / "filing-measure"
        other.mkdir()
        copy = self.root / trial.TOOL
        lease = self.root / f"{trial.TOOL}.lease.json"
        with patch.object(trial, "capture_parent", return_value=self.root):
            with trial.capture():
                record = lease.read_text()
            self.assertIn(f'"purpose": "{trial.TOOL}"', record)
            alive = f'"pid": {os.getpid()}'
            self.assertIn(alive, record)
            dead = record.replace(alive, f'"pid": {ended.pid}')
            copy.mkdir()
            for text in ("", record, dead.replace(trial.TOOL, "other-program")):
                _ = lease.write_text(text)
                with self.assertRaisesRegex(RuntimeError, "does not prove"), trial.capture():
                    self.fail("Started beside a copy without proof")
                self.assertTrue(copy.is_dir())
            _ = lease.write_text(dead)
            _ = (copy / "old").write_text("copy")
            with trial.capture() as folder:
                self.assertEqual(folder, copy)
                self.assertFalse((folder / "old").exists())
        self.assertTrue(other.is_dir())
        self.assertFalse(copy.exists())

    def test_free_space_limit(self) -> None:
        _ = (self.root / "io.pressure").write_text("some avg10=0 avg60=0 avg300=0\nfull avg10=0 avg60=0 avg300=0")
        _ = (self.root / "io.stat").write_text("")
        _ = (self.root / "memory.peak").write_text("1")
        usage = shutil.disk_usage(self.root)
        output = io.StringIO()
        with (patch("scripts.buildlog.cgroup_capture.builds_path", return_value=self.root),
              patch.object(trial, "check_scope", return_value=self.root),
              patch.object(trial, "encrypted_devices", return_value={"254:0", "254:1"}),
              patch.object(trial, "capture", return_value=nullcontext(self.root)),
              patch.object(trial.Meter, "stage") as stage,
              patch.object(trial.Meter, "run") as run,
              patch.object(shutil, "disk_usage") as disk,
              redirect_stdout(output)):
            disk.return_value = usage._replace(free=trial.FREE)
            self.assertTrue(trial.copy_allowed(self.root))
            disk.return_value = usage._replace(free=trial.FREE - 1)
            self.assertEqual(trial.execute(SINGLE, True, self.root / "result.txt"), 3)
        stage.assert_called_once()
        run.assert_not_called()
        self.assertIn("free space rule", output.getvalue())
        self.assertFalse((self.root / "result.txt").exists())

    def test_result_names_skipped_passes(self) -> None:
        _ = (self.root / "io.stat").write_text("")
        _ = (self.root / "memory.peak").write_text("1")
        _ = (self.root / trial.DIFFERENCES).write_text("< a")
        result = self.root / "result.txt"
        for skipped, same, code, expected in (("", True, 0, "Equal. Read"),
                                              ("Passes 3 and 4 were skipped.", True, 0,
                                               "Equal only in the completed passes. Passes 3 and 4 were skipped. Read"),
                                              ("Passes 3 and 4 were skipped.", False, trial.DIFFERENT,
                                               "Different. Passes 3 and 4 were skipped. Read")):
            with (self.subTest(expected=expected), patch.object(trial, "check_scope", return_value=self.root),
                  patch.object(trial, "encrypted_devices", return_value={"254:0", "254:1"}),
                  patch.object(trial, "copy_allowed", return_value=True),
                  patch.object(trial, "capture", return_value=nullcontext(self.root)),
                  patch.object(trial.Meter, "stage"), patch.object(trial.Meter, "run", side_effect=(True, True, same)),
                  redirect_stdout(io.StringIO())):
                if skipped:
                    _ = (self.root / trial.SKIPPED).write_text(skipped)
                self.assertEqual(trial.execute(DOUBLE, True, result), code)
                self.assertIn(f"\n{expected}", result.read_text())
        self.assertEqual(result.with_suffix(".differences.txt").read_text(), "< a")

    def test_only_new_pair_can_differ(self) -> None:
        path = self.root / "io.stat"
        _ = path.write_text("")
        meter = trial.Meter(path, {"254:0"}, float("inf"))
        for new, code in ((False, 0), (True, 0), (True, trial.DIFFERENT), (False, trial.DIFFERENT), (True, 1)):
            with (self.subTest(new=new, code=code),
                  patch.object(trial, "box", return_value=["sh", "-c", f"exit {code}"])):
                if code == 0 or (new and code == trial.DIFFERENT):
                    self.assertEqual(meter.run(self.root, "_compare", new), code == 0)
                else:
                    with self.assertRaisesRegex(RuntimeError, "Trial failed"):
                        _ = meter.run(self.root, "_compare", new)

    def test_capture_uses_tool_folder(self) -> None:
        from scripts.lib import build_folders

        leased = self.root / "ticket-live-trial"
        with (patch.object(trial, "capture_parent", return_value=self.root),
              patch.object(build_folders, "tool_folder", return_value=nullcontext(leased)) as allocate):
            with trial.capture() as folder:
                self.assertEqual(folder, leased)
            allocate.assert_called_once_with("ticket-live-trial", self.root)
            for name in ("other", "filing-measure"):
                (self.root / name).mkdir()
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

    def test_new_pair_mounts(self) -> None:
        tree = self.root / trial.NEW
        for name in ("bin", "checkout"):
            (tree / name).mkdir(parents=True)

        def mounts(args: list[str], kind: str) -> list[tuple[str, str]]:
            return [(args[i+1], args[i+2]) for i, flag in enumerate(args) if flag == kind]

        first, new = trial.box(self.root), trial.box(self.root, new=True)
        self.assertEqual(mounts(new, "--bind"), mounts(first, "--bind"))
        readonly = mounts(new, "--ro-bind")
        self.assertIn((str(tree / "home"), str(Path.home())), readonly)
        self.assertNotIn(str(self.root / "home"), [source for source, _ in readonly])
        for name in ("bin", "checkout"):
            self.assertIn((str(tree / name), str(trial.INSIDE / name)), readonly)
            # The later mount hides the folder of the first pair.
            self.assertGreater(new.index(str(tree / name)), new.index(str(trial.INSIDE)))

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

    def test_all_differences(self) -> None:
        first = self.root / "first"
        same = "".join(f"line {number}\n" for number in range(5))
        _ = first.write_bytes(gzip.compress(same.encode()))
        packed = {"equal": gzip.compress(same.encode()), "changed": gzip.compress(same.replace("line 2", "row 2").encode()),
                  "longer": gzip.compress((same + "last\n").encode()), "damaged": first.read_bytes()[:-9]}
        second = self.root / "second"
        for name, count in (("equal", 0), ("changed", 2), ("longer", 1)):
            _ = second.write_bytes(packed[name])
            with (self.subTest(name), patch.object(trial, "DIFFERENCES", self.root / name),
                  redirect_stdout(io.StringIO())):
                self.assertEqual(trial.differences(first, second), count)
        _ = second.write_bytes(packed["damaged"])
        with (patch.object(trial, "DIFFERENCES", self.root / "damaged"),
              self.assertRaisesRegex(RuntimeError, "Cannot compare")):
            _ = trial.differences(first, second)
