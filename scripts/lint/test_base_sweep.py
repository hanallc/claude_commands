"""Check changes between the base search and removal."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import cast

from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, RemovalSandbox
from scripts.lint import base_sweep
from scripts.lint.memory_test_support import write_config_fixture

PROGRAM = """
import fcntl
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from scripts.lib import removal_guard
from scripts.lint import base_sweep

folder = Path.home() / ".cache/list-copy"
plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
rows = base_sweep.base_rows(plan, lambda: False)
first, second, third, fourth = [row.path for row in rows]
with (folder / "bases.lock").open() as busy:
    fcntl.flock(busy, fcntl.LOCK_EX)
    if base_sweep.remove_base_rows(rows[:1], lambda: False):
        raise AssertionError("A lock timeout must keep the base.")
with first.with_suffix(".lock").open() as held:
    fcntl.flock(held, fcntl.LOCK_SH)
    (second / "note").write_text("new content")
    import os
    original = os.rmdir
    def add_file(path, *args, **kwargs):
        if Path(path) == third:
            (third / "new").write_text("keep")
        original(path, *args, **kwargs)
    os.rmdir = add_file
    raise SystemExit(base_sweep.remove_base_rows(rows, lambda: False))
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class BaseChangeTests(unittest.TestCase):
    def test_late_changes_keep_bases_and_partial_removal_allows_the_next_base(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        sandbox.write_proof(base_sweep.RULE.record)
        _ = write_config_fixture(sandbox.host_path(sandbox.home / "config/lint.conf"), "disk_cleanup.lock_wait_seconds=0")
        folder = sandbox.home / ".cache/list-copy"
        root = sandbox.host_path(folder)
        root.mkdir(parents=True)
        (root / "bases.lock").touch()
        names = ["base-" + letter * 32 for letter in "abcd"]
        for name in names:
            (root / name).mkdir()
            (root / f"{name}.lock").touch()
            _ = (root / name / "note").write_text("saved")
        result = sandbox.python("-c", PROGRAM, str(LINUX_CHECKOUT))
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, printed)
        self.assertIn("past the time limit", printed)
        self.assertIn("a run holds", printed)
        self.assertIn("changed", printed)
        self.assertEqual((root / names[0] / "note").read_text(), "saved")
        self.assertEqual((root / names[1] / "note").read_text(), "new content")
        self.assertEqual((root / names[2] / "new").read_text(), "keep")
        logs = sandbox.host_path(sandbox.home / "buildlog")
        records = [cast(dict[str, object], json.loads(line)) for log in logs.glob("*/*.jsonl")
                   for line in log.read_text().splitlines()]
        self.assertEqual([(row["folder"], row["extent"], row["cause"]) for row in records if row["kind"] == "sweep_trim"],
                         [(str(folder / names[2]), "partial", base_sweep.CAUSE),
                          (str(folder / names[3]), "whole", base_sweep.CAUSE)], printed)
