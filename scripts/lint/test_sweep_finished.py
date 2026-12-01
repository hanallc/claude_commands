"""Check that the unused-folder sweep handles finished worktree output, and prove it in the platform sandbox."""
from __future__ import annotations

import fcntl
import io
import os
import sys
import tempfile
import time
import unittest
from collections.abc import Mapping
from contextlib import redirect_stdout
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.lib import build_folders, conf, removal_guard
from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, RemovalSandbox
from scripts.lint import sweep
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.lint.test_removal_bwrap import CANARY

HOLD = """
import os
import sys

os.chdir(sys.argv[1])
print("ready", flush=True)
_ = sys.stdin.read()
"""


def output(build: Path, name: str, repo: str = "proof", unit: str = "unit") -> Path:
    path = build / repo / unit / name
    (path / "debug").mkdir(parents=True)
    _ = (path / "debug" / "output").write_text(CANARY)
    return path


class FinishedFolderTests(unittest.TestCase):
    build: Path = Path()
    worktrees: Path = Path()
    assessed: list[tuple[Path, str]] = []

    @override
    def setUp(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-finished-"))).resolve()
        self.worktrees = base / "worktrees"
        environment = config_environment(base / "config")
        _ = write_config_fixture(Path(environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.worktrees}\nremoval.mode=report\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {**environment, "HOME": str(base)})))
        self.build = build_folders.build_root()
        self.assessed = []

    def assess(self, _guard: object, path: Path, _plan: object, reason: str,
               _uses: Mapping[str, sweep.TargetUse] | None = None) -> None:
        self.assessed.append((path, reason))

    def sweep(self, guard: object = None) -> str:
        text = io.StringIO()
        read = (mock.patch.object(removal_guard, "read", side_effect=guard) if isinstance(guard, Exception)
                else mock.patch.object(removal_guard, "read", return_value=guard))
        with read, mock.patch.object(sweep, "assess_whole_folder", self.assess), redirect_stdout(text):
            self.assertEqual(sweep.sweep_unused_folders(False, now=time.time(), lint_settings=conf.read("lint")), 0)
        return text.getvalue()

    def test_only_output_of_a_removed_worktree_is_assessed(self) -> None:
        (self.worktrees / "proof" / "unit" / "present").mkdir(parents=True)
        gone = output(self.build, "gone")
        for name, unit, repo in (("present", "unit", "proof"), ("hidden", ".hidden", "proof"),
                                 ("other", "unit", "test-runs"), ("7", "unit", "proof")):
            _ = output(self.build, name, repo=repo, unit=unit)
        (self.build / "proof" / "unit" / "link").symlink_to(gone)
        _ = self.sweep()
        self.assertEqual(self.assessed, [(gone, sweep.FINISHED_REASON)])

    def test_a_repository_without_a_worktree_folder_assesses_nothing(self) -> None:
        _ = output(self.build, "gone")
        _ = self.sweep()
        self.assertEqual(self.assessed, [])

    def test_a_refused_guard_keeps_every_finished_folder(self) -> None:
        (self.worktrees / "proof").mkdir(parents=True)
        for name in ("one", "two"):
            _ = output(self.build, name)
        printed = self.sweep(removal_guard.Refused(removal_guard.RefusalReason.UNAVAILABLE_STAFF))
        self.assertIn("kept 2 finished build folders: ", printed)
        self.assertEqual(self.assessed, [])


PROOF = """
from pathlib import Path
import subprocess
import sys

checkout, hold = sys.argv[1:]
build = Path("/build/proof/unit")
holders = []
for folder in (build / "busy-cwd/debug", build / "merged"):
    child = subprocess.Popen([sys.executable, "-c", hold, str(folder)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             text=True)
    assert child.stdout.readline() == "ready\\n"
    holders.append(child)
result = subprocess.run([str(Path(checkout) / "scripts/lib/py"), str(Path(checkout) / "scripts/lint/sweep.py"),
                         "--unused-folders"], capture_output=True, text=True)
for child in holders:
    child.stdin.close()
    child.wait(timeout=10)
print(result.stdout, end="")
print(result.stderr, end="", file=sys.stderr)
raise SystemExit(result.returncode)
"""
PRIVATE = Path("/build/proof/unit")
BUSY = {
    "busy-cwd": "pid ",
    "busy-cargo": "the Cargo lock is busy: ",
    "busy-lease": "the folder or a child holds a lease",
}


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class FinishedFolderProofTests(unittest.TestCase):
    def run_sweep(self, mode: str) -> tuple[RemovalSandbox, dict[str, Path], str]:
        """Run the sweep in the sandbox with free, busy and linked folders."""
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-finished-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        settings = sandbox.host_path(sandbox.home / "config/build_folders.conf")
        text = settings.read_text()
        self.assertIn("\nremoval.mode=report\n", text)
        _ = settings.write_text(text.replace("\nremoval.mode=report\n", f"\nremoval.mode={mode}\n"))
        outside = sandbox.outside.read_bytes()
        build = sandbox.host_path(Path("/build"))
        sandbox.host_path(sandbox.home / "worktrees/proof/unit/merged").mkdir(parents=True)
        folders = {name: output(build, name) for name in ("gone", *BUSY, "merged")}
        folders["test-runs"] = output(build, "one", repo="test-runs", unit="run")
        folders["copy"] = output(build, "7")
        keep = sandbox.host_path(sandbox.home / "keep.txt")
        _ = keep.write_text(CANARY)
        (folders["gone"] / "escape").symlink_to(sandbox.home / "keep.txt")
        (build / "proof" / "unit" / "link").symlink_to(sandbox.home)
        # Cargo makes the .fingerprint folder of a build tree right after it takes the tree lock.
        (folders["busy-cargo"] / "debug" / ".fingerprint").mkdir()
        cargo = folders["busy-cargo"] / "debug" / ".cargo-lock"
        lease = build / "proof" / "unit" / "busy-lease.lock"
        for lock in (cargo, lease):
            _ = lock.write_text("")
        # A build in another process namespace holds these locks, so the process scan in the sandbox cannot see it.
        with open(cargo) as cargo_handle, open(lease) as lease_handle:
            fcntl.flock(cargo_handle, fcntl.LOCK_EX)
            fcntl.flock(lease_handle, fcntl.LOCK_SH)
            result = sandbox.python("-c", PROOF, str(LINUX_CHECKOUT), HOLD)
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        self.assertIn(f"would remove {PRIVATE / 'gone'}: ", printed)
        for name, reason in BUSY.items():
            self.assertIn(f"kept {str(PRIVATE / name)!r}: {reason}", printed)
        for name in (*BUSY, "merged"):
            self.assertNotIn(f"would remove {PRIVATE / name}:", printed)
        self.assertNotIn("/build/test-runs", printed)
        self.assertNotIn(f"{PRIVATE / 'link'}:", printed)
        lists = list(sandbox.host_path(sandbox.home / removal_guard.LIST_DIRECTORY).glob("*.jsonl"))
        self.assertEqual(len(lists), 1, printed)
        rows = [removal_guard.ListedEntry.parse(line) for line in lists[0].read_text().splitlines()]
        self.assertEqual([(row.path, row.reason) for row in rows], [(PRIVATE / "gone", sweep.FINISHED_REASON)])
        self.assertTrue(rows[0].fingerprint)
        self.assertEqual(keep.read_text(), CANARY)
        self.assertEqual(sandbox.outside.read_bytes(), outside)
        for name, path in folders.items():
            if name != "gone":
                self.assertEqual((path / "debug" / "output").read_text(), CANARY, path)
        return sandbox, folders, printed

    def test_report_mode_lists_only_free_finished_output_and_removes_nothing(self) -> None:
        _, folders, printed = self.run_sweep("report")
        self.assertNotIn("removed ", printed)
        self.assertEqual((folders["gone"] / "debug" / "output").read_text(), CANARY)

    def test_remove_mode_removes_only_free_finished_output_and_records_it(self) -> None:
        sandbox, folders, printed = self.run_sweep("remove")
        self.assertIn(f"removed {str(PRIVATE / 'gone')!r}", printed)
        self.assertFalse(folders["gone"].exists())
        self.assertTrue((folders["gone"].parent / "link").is_symlink())
        records = "".join(path.read_text() for path in sandbox.host_path(sandbox.home / "buildlog").rglob("*.jsonl"))
        self.assertIn('"finished worktree"', records)
        self.assertIn(str(PRIVATE / "gone"), records)


if __name__ == "__main__":
    _ = unittest.main()
