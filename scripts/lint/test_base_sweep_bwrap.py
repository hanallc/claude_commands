"""Check the full sweep with private List bases."""
import fcntl
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.lib import removal_guard
from scripts.lib.removal_bwrap_test_support import RemovalSandbox, inventory, set_removal_mode
from scripts.lint import base_sweep, sweep


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class BaseSweepTests(unittest.TestCase):
    def test_only_free_bases_go_with_proof_and_approval(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), "remove")
        folder = sandbox.home / ".cache/list-copy"
        root = sandbox.host_path(folder)
        root.mkdir(parents=True)
        (root / "bases.lock").touch()
        free, held, missing = ("base-" + letter * 32 for letter in "abc")
        for name in (free, held, missing):
            (root / name / ".git").mkdir(parents=True)
            _ = (root / name / ".git/HEAD").write_text("ref: refs/heads/main")
        (root / f"{free}.lock").touch()
        handle = self.enterContext((root / f"{held}.lock").open("w"))
        fcntl.flock(handle, fcntl.LOCK_SH)
        link = "base-" + "d" * 32
        (root / link).symlink_to(free)
        (root / f"{link}.lock").touch()
        before = inventory(root)

        def run() -> str:
            result = sandbox.script("scripts/lint/sweep.py", "--unused-folders")
            printed = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, printed)
            lists = sandbox.host_path(sandbox.home / removal_guard.LIST_DIRECTORY)
            listing = lists / (lists / sweep.FULL_SWEEP_REPORT).read_text().strip()
            rows = [removal_guard.ListedEntry.parse(line) for line in listing.read_text().splitlines()]
            self.assertEqual([row.path for row in rows], [folder / free], printed)
            return printed

        self.assertIn(f"{missing}.lock", run())
        self.assertEqual(inventory(root), before)
        sandbox.withdraw(base_sweep.KIND)
        sandbox.write_proof(base_sweep.RULE.record)
        self.assertIn("waits for nate's approval", run())
        self.assertEqual(inventory(root), before)
        sandbox.approve(base_sweep.KIND)
        self.assertIn(str(base_sweep.CAUSE), run())
        self.assertEqual(inventory(root), {path: entry for path, entry in before.items()
                                           if path.parts[0] not in (free, f"{free}.lock")})
