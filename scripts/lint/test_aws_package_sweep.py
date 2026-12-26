"""Exercise package removal with the real trial locks in a private build root."""
from __future__ import annotations

import hashlib
from pathlib import Path
import sys
import tempfile
import time
from textwrap import indent
from typing import override
import unittest
from unittest.mock import patch

from scripts.aws_target import config as aws_config, gpu_size_trial, gpu_trial_records
from scripts.lib import build_folders, removal_guard
from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, RemovalSandbox, inventory, set_removal_mode
from scripts.lint import aws_package_sweep, sweep
from scripts.lint.memory_test_support import write_config_fixture

EXPORT = b"test system"
FREE = gpu_size_trial.closure_root_key(["system"])
START = """
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from scripts.aws_target import config, gpu_size_trial as trial
from scripts.lib import build_folders, conf, finished_output, removal_guard
from scripts.lint import aws_package_sweep, sweep
folder = config.gpu_trial_root() / "run"
inputs = build_folders.build_root() / "inputs"
"""
SETUP = START + """
folder.mkdir(parents=True)
inputs.mkdir()
with trial.control_lock(trial.closure_cache_directory(folder)):
    with build_folders.leased_build_folder(config.gpu_trial_target("closure-cache")) as cache:
        build_folders.mark_folder_use(cache)
"""
CLOCK = """
days = conf.read("build_folders").whole("folders.unused_days")
now = float(sys.argv[2]) + days * finished_output.DAY_SECONDS
def run() -> int:
    return sweep.sweep_unused_folders(False, now=now, lint_settings=conf.read("lint"))
"""
RELEASE = """
link = inputs / "closure.export"
link.hardlink_to(build_folders.build_folder_path(config.gpu_trial_target("closure-cache")) / ("b" * 64) / "closure.export")
link.unlink()
"""
USE_AFTER_LIST = """
publish = removal_guard.RemovalList.publish

def publish_then_use(plan: removal_guard.RemovalList) -> Path:
    path = publish(plan)
    removal_guard.RemovalList.publish = publish
    trial.cache_closure_export(folder, "unused", ["system"], {}, inputs=inputs)
    return path

removal_guard.RemovalList.publish = publish_then_use
"""


def during_removal(action: str) -> str:
    return """
from collections.abc import Callable, Sequence
from time import monotonic
from unittest.mock import patch
import time
from scripts.lib import file_lock
remove = aws_package_sweep.remove_package_rows

def exercise(rows: Sequence[removal_guard.ListedEntry], cutoff: float,
             stop_requested: Callable[[], bool]) -> int:
""" + indent(action, "    ") + """
aws_package_sweep.remove_package_rows = exercise
"""


HOLD = during_removal("""
with trial.control_lock(trial.closure_cache_directory(folder)):
    start = monotonic()
    status = remove(rows, cutoff, stop_requested)
    print("package wait", monotonic() - start)
    return status
""")
REPLACE_CONTROL = during_removal("""
cache = rows[0].path.parent
control = trial.closure_cache_directory(folder) / "controller.lock"
with file_lock.open_lock_file(cache.with_suffix(".lock")) as lease:
    import fcntl
    fcntl.flock(lease, fcntl.LOCK_EX)

    def replace_control(seconds: float) -> None:
        control.unlink()
        control.touch()
        fcntl.flock(lease, fcntl.LOCK_UN)

    with patch.object(time, "sleep", replace_control):
        return remove(rows, cutoff, stop_requested)
""")
BUSY_NAME = during_removal("""
from contextvars import Context
with build_folders.hold_path_changes([rows[0].path]):
    return Context().run(remove, rows, cutoff, stop_requested)
""")
LOSE_PROOF = """
remove_cleanup = removal_guard.remove_cleanup

def remove_then_withdraw(*args: object, **kwargs: object) -> None:
    remove_cleanup(*args, **kwargs)
    aws_package_sweep.RULE.path().unlink(missing_ok=True)

removal_guard.remove_cleanup = remove_then_withdraw
"""
INTERRUPT = """
import os
from unittest.mock import patch
unlink = os.unlink
entry = aws_package_sweep.cache_folder() / trial.closure_root_key(["system"])

def interrupt(name: str, **kwargs: object) -> None:
    unlink(name, **kwargs)
    if name == "closure.export" and os.path.samestat(os.fstat(kwargs["dir_fd"]), entry.stat()):
        raise KeyboardInterrupt

try:
    with patch.object(os, "unlink", interrupt):
        run()
except KeyboardInterrupt:
    trial.cache_closure_export(folder, "echo", ["system"], os.environ, inputs=inputs)
    raise SystemExit(0)
raise AssertionError("The sweep did not remove the export.")
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class PackageSweepTests(unittest.TestCase):
    sandbox: RemovalSandbox = RemovalSandbox(Path())
    cache: Path = Path()
    cutoff: float = 0

    @override
    def setUp(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="package-proof-"))).resolve()
        sandbox = self.sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        config = sandbox.host_path(sandbox.home / "config")
        _ = write_config_fixture(config / "lint.conf", "disk_cleanup.lock_wait_seconds=1\n")
        set_removal_mode(config / "build_folders.conf", "remove")
        sandbox.write_proof(aws_package_sweep.RULE.record)
        result = sandbox.python("-c", SETUP, str(LINUX_CHECKOUT))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.cache = sandbox.host_path(sandbox.build / "claude/.aws/closure-cache")
        self.package(FREE)
        self.package("b" * 64)
        self.cutoff = max(path.stat().st_ctime for path in self.cache.rglob("*")) + 0.0001

    def package(self, name: str) -> None:
        entry = self.cache / name
        entry.mkdir()
        _ = (entry / "closure.export").write_bytes(EXPORT)
        _ = (entry / "sha256").write_text(hashlib.sha256(EXPORT).hexdigest() + "\n")

    def run_sweep(self, event: str = "") -> tuple[str, list[removal_guard.ListedEntry]]:
        program = START + CLOCK + event + "raise SystemExit(run())"
        result = self.sandbox.python("-c", program, str(LINUX_CHECKOUT), str(self.cutoff))
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        lists = self.sandbox.host_path(self.sandbox.home / removal_guard.LIST_DIRECTORY)
        listing = lists / (lists / sweep.FULL_SWEEP_REPORT).read_text().strip()
        rows = map(removal_guard.ListedEntry.parse, listing.read_text().splitlines())
        return printed, [row for row in rows if sweep.row_kind(row) is aws_package_sweep.KIND]

    def test_only_approved_unused_packages_go(self) -> None:
        for name in ("c" * 64, ".partial-a", "d" * 64):
            self.package(name)
        (self.cache / "input").hardlink_to(self.cache / ("c" * 64) / "closure.export")
        (self.cache / ("d" * 64) / "extra").touch()
        (self.cache / ("e" * 64)).symlink_to(FREE)
        self.cutoff = max(path.lstat().st_ctime for path in self.cache.rglob("*")) + 0.0001
        self.sandbox.withdraw(aws_package_sweep.KIND)
        # Only the export ctime changes when the last run releases its link.
        before = inventory(self.cache.parent)
        trials = self.sandbox.host_path(self.sandbox.home / ".local/state/gpu-size-trial")
        trial_state = inventory(trials)
        stamp = self.cache / build_folders.COPY_USE_STAMP
        used = stamp.stat().st_mtime_ns
        printed, rows = self.run_sweep(RELEASE)
        self.assertEqual(inventory(self.cache.parent), before, printed)
        size = sum(path.stat().st_blocks * 512 for path in (self.cache / FREE).iterdir())
        self.assertEqual([(row.path.name, row.size) for row in rows], [(FREE, size)], printed)
        self.sandbox.approve(aws_package_sweep.KIND)
        printed, rows = self.run_sweep()
        self.assertEqual([row.path.name for row in rows], [FREE], printed)
        kept = {path: data for path, data in before.items() if not path.is_relative_to(Path("closure-cache") / FREE)}
        self.assertEqual(inventory(self.cache.parent), kept, printed)
        self.assertEqual(stamp.stat().st_mtime_ns, used, printed)
        self.assertEqual(inventory(trials), trial_state, printed)

    def test_a_run_takes_a_listed_package(self) -> None:
        printed, rows = self.run_sweep(USE_AFTER_LIST)
        self.assertIn(FREE, [row.path.name for row in rows], printed)
        self.assertCountEqual([row.path.name for row in rows], [FREE, "b" * 64], printed)
        self.assertEqual([path.name for path in self.cache.iterdir() if path.is_dir()], [FREE], printed)
        self.assertEqual((self.cache / FREE / "sha256").read_text(), hashlib.sha256(EXPORT).hexdigest() + "\n")
        link = self.sandbox.host_path(self.sandbox.build / "inputs/closure.export")
        self.assertEqual(link.read_bytes(), EXPORT)
        self.assertTrue(link.samefile(self.cache / FREE / "closure.export"), printed)

    def test_a_busy_controller_ends_the_batch(self) -> None:
        before = inventory(self.cache.parent)
        printed, rows = self.run_sweep(HOLD)
        self.assertEqual(len(rows), 2, printed)
        self.assertEqual(printed.count("kept the remaining packages"), 1, printed)
        self.assertEqual(inventory(self.cache.parent), before, printed)
        elapsed = float(printed.split("package wait ")[-1].splitlines()[0])
        self.assertGreaterEqual(elapsed, 1)
        self.assertLess(elapsed, 2)

    def test_replaced_controller_keeps_the_package(self) -> None:
        printed, rows = self.run_sweep(REPLACE_CONTROL)
        self.assertEqual((self.cache / rows[0].path.name / "closure.export").read_bytes(), EXPORT, printed)

    def test_withdrawn_proof_keeps_the_next_package(self) -> None:
        printed, rows = self.run_sweep(LOSE_PROOF)
        self.assertEqual([path.name for path in self.cache.iterdir() if path.is_dir()], [rows[1].path.name], printed)
        self.assertEqual(printed.count("package proof record"), 1, printed)

    def test_a_busy_name_keeps_only_its_package(self) -> None:
        printed, rows = self.run_sweep(BUSY_NAME)
        self.assertEqual([path.name for path in self.cache.iterdir() if path.is_dir()], [rows[0].path.name], printed)

    def test_a_run_rebuilds_after_the_sweep_stops(self) -> None:
        printed, rows = self.run_sweep(INTERRUPT)
        self.assertIn(FREE, [row.path.name for row in rows], printed)
        link = self.sandbox.host_path(self.sandbox.build / "inputs/closure.export")
        self.assertEqual(link.read_bytes(), b"--export system\n", printed)
        self.assertTrue(link.samefile(self.cache / FREE / "closure.export"), printed)
        self.assertEqual((self.cache / FREE / "sha256").read_text(), hashlib.sha256(link.read_bytes()).hexdigest() + "\n")


class LockTests(unittest.TestCase):
    def test_retry_uses_only_the_remaining_time(self) -> None:
        import fcntl

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        state = root / gpu_trial_records.CLOSURE_CACHE
        state.mkdir()
        lock = state / "controller.lock"
        first = self.enterContext(lock.open("w"))
        fcntl.flock(first, fcntl.LOCK_EX)
        elapsed = 0.0

        def advance(seconds: float) -> None:
            nonlocal elapsed
            elapsed += seconds
            if not first.closed:
                elapsed = 0.6
                _ = state.rename(root / "old")
                state.mkdir()
                second = self.enterContext(lock.open("w"))
                fcntl.flock(second, fcntl.LOCK_EX)
                first.close()

        with (patch.object(aws_config, "gpu_trial_root", return_value=root),
              patch.object(time, "monotonic", lambda: elapsed),
              patch.object(time, "sleep", advance),
              self.assertRaises(BlockingIOError),
              aws_package_sweep.package_locks(root / "closure-cache", 1)):
            self.fail("The new controller lock belongs to another run.")
        self.assertAlmostEqual(elapsed, 1)
