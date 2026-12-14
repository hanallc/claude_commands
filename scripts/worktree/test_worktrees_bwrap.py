"""Prove the worktree finish removal boundary in bubblewrap."""
from __future__ import annotations

from pathlib import Path
import stat
import sys
import tempfile
import unittest

from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, LINUX_PRIVATE_PATHS, RemovalSandbox


SETUP = """
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, sys.argv[1])
from scripts.lib import build_folders
from scripts.worktree import worktrees

home = Path.home()
(home / "worktrees").mkdir()
(home / ".local/state").mkdir(parents=True)
os.environ.update({"WORKTREES_STATE_DIR": str(home / "assignment-state"),
                   "GIT_AUTHOR_NAME": "Proof", "GIT_COMMITTER_NAME": "Proof",
                   "GIT_AUTHOR_EMAIL": "proof@example.invalid", "GIT_COMMITTER_EMAIL": "proof@example.invalid"})
source = home / "rust/proof"
origin = home / "proof.git"


def git(folder, *args):
    subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True, text=True)


git(home, "init", "-q", "--bare", "--initial-branch=main", str(origin))
git(source, "remote", "set-url", "origin", str(origin))
git(source, "commit", "-q", "--allow-empty", "-m", "Start the fixture")
git(source, "push", "-q", "-u", "origin", "main")
for name in ("unreadable", "readable", "dirty"):
    branch = "unit-" + name
    tree = home / "worktrees/proof/unit" / name
    layout = worktrees.output_record("proof", "unit", name)
    worktrees.create_checkout(tree, source, build_folders.NewWorktreeBranch(branch, "HEAD"), layout,
                              owner="unit", merge_branch="main")
    (layout.output / "artifact").write_text(name)
(home / "worktrees/proof/unit/dirty/untracked").write_text("keep this work")
proc = Path("/tmp/fake-proc")
current = os.geteuid()
for pid, cwd in ((17, "/"), (18, "/build/proof/unit/readable")):
    process = proc / str(pid)
    (process / "fd").mkdir(parents=True)
    (process / "cwd").symlink_to(cwd)
    (process / "status").write_text(f"State:\\tS\\nUid:\\t{current}\\t{current}\\t{current}\\t{current}\\n"
                                   "CapPrm:\\t0000000000000000\\nThreads:\\t1\\n")
    (process / "maps").touch()
(proc / "17/fd/3").symlink_to("/build/proof/unit/unreadable/artifact")
"""


FINISH = """
import errno
import os
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
from scripts.lint import tmp_sweep
from scripts.worktree import worktrees

home = Path.home()
os.environ["WORKTREES_STATE_DIR"] = str(home / "assignment-state")
proc = Path("/tmp/fake-proc")
scandir = os.scandir


def read(path):
    if path == str(proc / "17/fd"):
        raise PermissionError(errno.EACCES, "the fixture denies access to the fd folder")
    return scandir(path)


with patch.object(tmp_sweep, "PROC_DIR", str(proc)), patch.object(os, "scandir", side_effect=read):
    scan = tmp_sweep.removal_process_paths("/build/proof/unit/")
    assert isinstance(scan, tmp_sweep.ProcessUsesKnown), scan
    assert scan.unreadable_process_pids == (17,), scan
    assert scan.paths == [("/build/proof/unit/readable", 18, tmp_sweep.WORKS_IN)], scan
    for name, expected in (("unreadable", 0), ("readable", 1), ("dirty", 4)):
        tree = home / "worktrees/proof/unit" / name
        sys.argv = ["worktrees.py", "finish", str(tree)]
        status = worktrees.main()
        assert status == expected, (tree, status)
"""


def inventory(root: Path) -> dict[Path, tuple[int, bytes | str]]:
    """List each entry, its mode, and its file contents or link text."""
    entries: dict[Path, tuple[int, bytes | str]] = {}
    for path in root.rglob("*"):
        mode = path.lstat().st_mode
        payload: bytes | str = ""
        if stat.S_ISLNK(mode):
            payload = str(path.readlink())
        elif stat.S_ISREG(mode):
            payload = path.read_bytes()
        entries[path.relative_to(root)] = (mode, payload)
    return entries


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class WorktreeFinishProofTests(unittest.TestCase):
    def test_finish_ignores_unreadable_processes_only_for_build_output(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="finish-output-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        result = sandbox.python("-c", SETUP, str(LINUX_CHECKOUT))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        for root in LINUX_PRIVATE_PATHS:
            _ = (sandbox.host_path(root) / "finish-proof-keep").write_text(str(root))
        before = {root: inventory(sandbox.host_path(root)) for root in LINUX_PRIVATE_PATHS}
        outside = sandbox.outside.read_bytes()

        result = sandbox.python("-c", FINISH, str(LINUX_CHECKOUT))
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        worktrees = sandbox.home / "worktrees/proof/unit"
        outputs = sandbox.build / "proof/unit"
        self.assertIn(f"finished {worktrees / 'unreadable'}:", printed)
        self.assertIn("pid 18 works in it", printed)
        self.assertFalse(sandbox.host_path(outputs / "unreadable").exists())
        self.assertEqual((sandbox.host_path(outputs / "readable") / "artifact").read_text(), "readable")
        self.assertEqual((sandbox.host_path(worktrees / "dirty") / "untracked").read_text(), "keep this work")

        permitted = (
            outputs / "unreadable", sandbox.home / "rust/proof/.git", sandbox.home / "proof.git",
            sandbox.home / "worktrees", sandbox.home / "assignment-state", sandbox.home / "buildlog",
            sandbox.home / "sweep", sandbox.home / ".local/state/removal-lists",
        )
        for root, entries in before.items():
            with self.subTest(root=root):
                after = inventory(sandbox.host_path(root))
                changes = {root / path for path in entries.keys() | after.keys() if entries.get(path) != after.get(path)}
                self.assertEqual({path for path in changes if not any(path.is_relative_to(p) for p in permitted)}, set())
        self.assertEqual(sandbox.outside.read_bytes(), outside)


if __name__ == "__main__":
    _ = unittest.main()
