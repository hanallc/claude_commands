"""Check numbered copy removal in bubblewrap."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, LINUX_PRIVATE_PATHS, RemovalSandbox, inventory


SETUP = r"""
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, sys.argv[1])
from scripts.lib import build_copies, build_folders
from scripts.lint.memory_test_support import write_config_fixture

home = Path.home()
(home / "worktrees").mkdir()
(home / ".local/state").mkdir(parents=True, exist_ok=True)
write_config_fixture(home / "config/build_folders.conf", "removal.mode=remove\n")
source = home / "rust/proof"
os.environ.update({"GIT_AUTHOR_NAME": "Proof", "GIT_COMMITTER_NAME": "Proof",
                   "GIT_AUTHOR_EMAIL": "proof@example.invalid", "GIT_COMMITTER_EMAIL": "proof@example.invalid"})


def git(*args):
    return subprocess.run(["git", "-C", str(source), *args], check=True, capture_output=True, text=True).stdout.strip()


(source / "source.txt").write_text("tracked work")
git("add", "source.txt")
git("commit", "-qm", "Create the fixture")
head = git("rev-parse", "HEAD")
git("update-ref", "refs/remotes/origin/main", head)
copies = Path("/build/proof/unit")
for number in (1, 2, 3):
    with build_copies.take_copy(source, head, showrunner="proof", unit="unit", work="sweep", purpose="test",
                                selection=build_copies.ExactCopyRequest(number)) as copy:
        assert copy.path == copies / str(number), copy.path
    os.utime(copy.path / build_folders.COPY_USE_STAMP, (0, 0))
(copies / "2/untracked").write_text("keep this work")

proc = Path("/tmp/fake-proc")
uid = os.geteuid()
for pid, cwd in ((17, copies / "1"), (18, copies / "3")):
    process = proc / str(pid)
    (process / "fd").mkdir(parents=True)
    (process / "cwd").symlink_to(cwd)
    (process / "root").symlink_to(cwd)
    (process / "exe").symlink_to(cwd / "source.txt")
    (process / "maps").touch()
    (process / "status").write_text(f"State:\tS\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n"
                                   "CapPrm:\t0000000000000000\nThreads:\t1\n")
(proc / "17/fd/3").symlink_to(copies / "1/source.txt")
"""


SWEEP = """
import errno
import os
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
from scripts.lib import build_folders, checkout_safety, finished_output
from scripts.lint import sweep, tmp_sweep

proc = Path("/tmp/fake-proc")
hidden = proc / "17"
scandir = os.scandir
readlink = os.readlink


def read_directory(path):
    if path == str(hidden / "fd"):
        raise PermissionError(errno.EACCES, "the fixture denies access to the fd directory")
    return scandir(path)


def read_link(path, **kwargs):
    if os.fsdecode(path) in (str(hidden / "cwd"), str(hidden / "exe"), str(hidden / "root")):
        raise PermissionError(errno.EACCES, "the fixture denies access to the process link")
    return readlink(path, **kwargs)


with (patch.object(tmp_sweep, "PROC_DIR", str(proc)), patch.object(os, "scandir", side_effect=read_directory),
      patch.object(os, "readlink", side_effect=read_link),
      patch.object(checkout_safety, "process_directories", side_effect=AssertionError("second copy process scan")),
      patch.object(sweep, "send_sweep_keep")):
    scan = tmp_sweep.removal_process_paths("/build/proof/unit/")
    assert isinstance(scan, tmp_sweep.ProcessUsesKnown), scan
    assert scan.unreadable_cwd_pids == (17,), scan
    assert scan.unreadable_process_pids == (17,), scan
    assert {pid for _, pid, _ in scan.paths} == {18}, scan
    assert build_folders.expired_folder(Path("/build/proof/unit/1"), cutoff=1)
    assert not build_folders.expired_folder(Path("/build/proof/unit/3"), cutoff=1)
    assert finished_output.output_folder_use(Path("/build/proof/unit/1/target")) == ""
    assert "pid 18" in finished_output.output_folder_use(Path("/build/proof/unit/3/target"))
    raise SystemExit(sweep.main(["--unused-folders"]))
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class NumberedCopyRemovalProofTests(unittest.TestCase):
    def test_sweep_removes_only_the_free_clean_copy(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="copy-removal-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        result = sandbox.python("-c", SETUP, str(LINUX_CHECKOUT))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        for root in LINUX_PRIVATE_PATHS:
            _ = (sandbox.host_path(root) / "copy-proof-keep").write_text(str(root))
        before = {root: inventory(sandbox.host_path(root)) for root in LINUX_PRIVATE_PATHS}
        outside = sandbox.outside.read_bytes()

        result = sandbox.python("-c", SWEEP, str(LINUX_CHECKOUT))
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        copies = sandbox.build / "proof/unit"
        self.assertIn(f"removed numbered copy {str(copies / '1')!r}", printed)
        self.assertIn("the worktree has tracked or untracked changes", printed)
        self.assertIn("pid 18 works in it", printed)
        self.assertFalse(sandbox.host_path(copies / "1").exists())
        self.assertEqual((sandbox.host_path(copies / "2") / "untracked").read_text(), "keep this work")
        self.assertEqual((sandbox.host_path(copies / "3") / "source.txt").read_text(), "tracked work")

        permitted = (
            copies / "1", copies / "1.lock", copies / "1.lease.json", sandbox.home / "rust/proof/.git/worktrees",
            sandbox.home / "buildlog", sandbox.home / "sweep", sandbox.home / ".local/state/removal-lists",
        )
        for root, entries in before.items():
            with self.subTest(root=root):
                after = inventory(sandbox.host_path(root))
                changes = {root / path for path in entries.keys() | after.keys() if entries.get(path) != after.get(path)}
                self.assertEqual({path for path in changes if not any(path.is_relative_to(p) for p in permitted)}, set())
        self.assertEqual(sandbox.outside.read_bytes(), outside)


if __name__ == "__main__":
    _ = unittest.main()
