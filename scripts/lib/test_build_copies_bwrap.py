"""Check the removal of numbered copies and task clones in bubblewrap."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
from typing import cast
import unittest

from scripts.lib import git_files
from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, LINUX_PRIVATE_PATHS, RemovalSandbox, inventory
from scripts.lint import sweep


SETUP = r"""
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, sys.argv[1])
from scripts.lib import build_copies, build_folders
from scripts.lib.git_test_support import commit_repository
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
refs = {4: "refs/cloud-gates/run", 5: "refs/build-copies/take-1", 6: "refs/main-sync/run",
        7: "refs/future-tool/run", 8: "refs/remotes/origin/team/topic", 9: "refs/rescue/unit/topic"}
for number in range(1, 13):
    with build_copies.take_copy(source, head, showrunner="proof", unit="unit", work="sweep", purpose="test",
                                selection=build_copies.ExactCopyRequest(number)) as copy:
        assert copy.path == copies / str(number), copy.path
    target = copy.path / "target"
    if number in refs:
        (copy.path / "source.txt").write_text(refs[number])
        git("update-ref", refs[number], commit_repository(copy.path, f"Work in copy {number}"))
    elif number == 10:
        (target / "notes.txt").write_text("keep these notes")
    elif number == 11:
        git("init", "-q", str(target))
    elif number == 12:
        (target / "CACHEDIR.TAG").touch()
        (target / "debug/deps").mkdir(parents=True)
        (target / "debug/deps/proof.rlib").write_bytes(b"output")
    for used in (copy.path / build_folders.COPY_USE_STAMP, target, *target.iterdir()):
        os.utime(used, (0, 0))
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
        sandbox.write_proof(sweep.IDLE_COPY_RULE.record)
        result = sandbox.python("-c", SETUP, str(LINUX_CHECKOUT))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        for root in LINUX_PRIVATE_PATHS:
            _ = (sandbox.host_path(root) / "copy-proof-keep").write_text(str(root))
        before = {root: inventory(sandbox.host_path(root)) for root in LINUX_PRIVATE_PATHS}
        outside = sandbox.outside.read_bytes()

        copies = sandbox.build / "proof/unit"
        removed = ("1", "8", "9", "12")
        worktrees = sandbox.home / "rust/proof/.git/worktrees"
        registrations = tuple(
            git_files.linked_registration_path(copies / name, sandbox.host_path(copies / name / ".git").read_text())
            for name in removed
        )
        result = sandbox.python("-c", SWEEP, str(LINUX_CHECKOUT))
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        self.assertIn(f"removed numbered copy {str(copies / '1')!r}", printed)
        self.assertIn("the worktree has tracked or untracked changes", printed)
        self.assertIn("pid 18 works in it", printed)
        self.assertFalse(sandbox.host_path(copies / "1").exists())
        self.assertEqual((sandbox.host_path(copies / "2") / "untracked").read_text(), "keep this work")
        self.assertEqual((sandbox.host_path(copies / "3") / "source.txt").read_text(), "tracked work")

        for number in (4, 5, 6, 7):
            self.assertIn(f"kept {str(copies / str(number))!r}: the copy has commits that are not on main", printed)
        self.assertIn(f"kept {str(copies / '10')!r}: no build tool makes these names: notes.txt", printed)
        self.assertIn(f"kept {str(copies / '11')!r}: the folder contains Git metadata", printed)
        for name in removed[1:]:
            self.assertIn(f"removed numbered copy {str(copies / name)!r}", printed)
            self.assertFalse(sandbox.host_path(copies / name).exists())

        permitted = (
            *(copies / (name + suffix) for name in removed for suffix in ("", ".lock", ".lease.json")),
            *registrations,
            sandbox.home / "buildlog", sandbox.home / "sweep", sandbox.home / ".local/state/removal-lists",
        )
        for root, entries in before.items():
            with self.subTest(root=root):
                after = inventory(sandbox.host_path(root))
                changes = {root / path for path in entries.keys() | after.keys() if entries.get(path) != after.get(path)}
                changes.discard(worktrees)
                self.assertEqual({path for path in changes if not any(path.is_relative_to(p) for p in permitted)}, set())
        self.assertEqual(sandbox.outside.read_bytes(), outside)


CLONES = """
import json
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, sys.argv[1])
from scripts.copies import copies
from scripts.direct import verify_target
from scripts.lib import copy_record

home = Path.home()
(home / "worktrees").mkdir()
source, origin = home / "rust/proof", home / "origin/proof.git"
os.environ.update({"GIT_AUTHOR_NAME": "Proof", "GIT_COMMITTER_NAME": "Proof",
                   "GIT_AUTHOR_EMAIL": "proof@example.invalid", "GIT_COMMITTER_EMAIL": "proof@example.invalid"})
for command in (("init", "-q", "--bare", "--initial-branch=main", str(origin)),
                ("-C", str(source), "remote", "set-url", "origin", str(origin)),
                ("-C", str(source), "commit", "--allow-empty", "-qm", "Create the fixture"),
                ("-C", str(source), "push", "-q", "origin", "main")):
    subprocess.run(["git", *command], check=True)
clones = []
for word in ("first", "second"):
    clone = copies.clone(source, "gate:proof", word, owner="unit" if word == "first" else "",
                         repository="proof", session="fixture")
    assert copy_record.is_build_clone(clone), clone
    os.chdir(clone)
    assert verify_target.main([str(clone), str(os.getpid())]) == 0
    (clone / "target/debug").mkdir()
    (clone / "target/debug/output").write_text(word)
    clones.append(str(clone))
(home / "clones.json").write_text(json.dumps(clones))
"""


REMOVE_CLONE = """
import sys
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
from scripts.copies import copies
from scripts.mac_test import floor_claims

with patch.object(floor_claims, "read_claims", return_value=floor_claims.ClaimSnapshot(frozenset())):
    copies.remove_trees("unit")
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class TaskCloneRemovalProofTests(unittest.TestCase):
    def test_owner_removal_takes_the_clone_with_its_output(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="clone-removal-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        result = sandbox.python("-c", CLONES, str(LINUX_CHECKOUT))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        paths = cast(list[str], json.loads((sandbox.host_path(sandbox.home) / "clones.json").read_text()))
        first, second = map(Path, paths)
        self.assertEqual([first.parent, second.parent], [sandbox.build / "proof/unit", sandbox.build / "proof/.clone"])
        self.assertTrue((sandbox.host_path(first) / "target/debug/output").is_file())
        before = inventory(sandbox.host_path(second))

        result = sandbox.python("-c", REMOVE_CLONE, str(LINUX_CHECKOUT))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(sandbox.host_path(first).exists())
        self.assertEqual(inventory(sandbox.host_path(second)), before)
        self.assertEqual((sandbox.host_path(second) / "target/debug/output").read_text(), "second")
        self.assertEqual(list(sandbox.host_path(sandbox.build).rglob(".verify")), [])


if __name__ == "__main__":
    _ = unittest.main()
