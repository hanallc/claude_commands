"""Prove the worktree finish removal boundary in bubblewrap."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

from scripts.lib.removal_bwrap_test_support import (
    LINUX_CHECKOUT, LINUX_PRIVATE_PATHS, RemovalSandbox, inventory, set_removal_mode,
)
from scripts.lint import sweep


REPOSITORY = """
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, sys.argv[1])
from scripts.lib import build_folders
from scripts.worktree import worktrees

home = Path.home()
(home / "worktrees").mkdir()
(home / ".local/state").mkdir(parents=True, exist_ok=True)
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
"""


SETUP = REPOSITORY + """
for name in ("unreadable", "readable", "dirty"):
    branch = "unit-" + name
    tree = home / "worktrees/proof/unit" / name
    layout = worktrees.output_record("proof", "unit", name)
    worktrees.create_checkout(tree, source, build_folders.NewWorktreeBranch(branch, "HEAD"), layout,
                              owner="unit", merge_branch="main")
    (layout.output / ".rustc_info.json").write_text(name)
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
(proc / "17/fd/3").symlink_to("/build/proof/unit/unreadable/.rustc_info.json")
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
        self.assertEqual((sandbox.host_path(outputs / "readable") / ".rustc_info.json").read_text(), "readable")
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


# "yard" is the name of a showrunner, so no staff unit has it.
YARD = REPOSITORY + """
import json
from scripts.worktree import worktree_records

trees, outputs = home / "worktrees/proof/yard", Path("/build/proof/yard")


def command(*arguments):
    sys.argv = ["worktrees.py", *map(str, arguments)]
    return worktrees.main()


def make(name):
    assert command("make", "proof", "yard", name) == 0, name
    (outputs / name / ".rustc_info.json").write_text(name)
    return trees / name


def folder(path):
    path.mkdir(parents=True)
    (path / ".rustc_info.json").write_text(path.name)


def drop_checkout(name):
    git(source, "worktree", "remove", "--force", str(trees / name))


for path in (outputs / "other", Path("/build/proof/unit/other")):
    folder(path)
(outputs / "link").symlink_to(outputs / "other", target_is_directory=True)
"""


# Each name here is a name that finish can never end.
YARD_REFUSED = """
from contextlib import redirect_stderr
import io


def files():
    state = worktree_records.state_folder()
    return sorted(str(path) for root in (home / "worktrees", Path("/build"), state) for path in root.rglob("*"))


def refs():
    return subprocess.run(["git", "-C", str(source), "for-each-ref"], check=True, capture_output=True, text=True).stdout


before = files(), refs()
form = "path does not match a configured form"
for unit, name, reason in (
        ("_yard", "new", form), ("yard+2", "new", form), ("Main", "new", form), ("yard", "new+2", form),
        ("scratch", "new", "unit name is not approved: scratch"),
        ("Scratch", "new", "unit name is not approved: Scratch"),
        ("mac", "new", "unit name is not approved: mac")):
    with redirect_stderr(io.StringIO()) as refusal:
        assert command("make", "proof", unit, name) == 1, unit
    assert refusal.getvalue() == reason + "\\n", (unit, name, refusal.getvalue())
    assert (files(), refs()) == before, (unit, name)
"""


YARD_FINISH = """
(make("trial") / "untracked").write_text("drop this work")
assert command("finish", "--discard", trees / "trial") == 0
"""


YARD_LINT = """
names = "trial", "linked", "wrong", "third"
for name in names:
    # make refuses a new worktree while the unit has one that finish can remove.
    (make(name) / "open").touch()
for name in names:
    (trees / name / "open").unlink()

neighbor = outputs / "other/package/verify-lint-copy/tree"
neighbor.mkdir(parents=True)
(neighbor / "code.txt").write_text("neighbor fix")
link = outputs / "linked/package/.verify-lint-copy/tree/outside"
link.parent.mkdir(parents=True)
link.symlink_to(neighbor, target_is_directory=True)
assert command("finish", trees / "linked") == 1
copy = outputs / "trial/package/verify-lint-copy"
(copy / "tree").mkdir(parents=True)
(copy / "tree/code.txt").write_text("partial copy")
(copy / "owner").write_text("2147483647")
assert command("finish", trees / "trial") == 0

# This record names the build folder of another worktree.
record = worktree_records.record_file(trees / "wrong")
fields = json.loads(record.read_text())
third = outputs / "third/package/verify-lint-copy/tree"
third.mkdir(parents=True)
fields.update(short_name="third", output=str(outputs / "third"))
record.write_text(json.dumps(fields))
assert command("finish", trees / "wrong") == 1
assert third.is_dir()
"""


# Each finish here ends with a build folder that stays.
YARD_KEEPS = """
# This record names the folder of another worktree.
record = worktree_records.record_file(make("wrong"))
fields = json.loads(record.read_text())
fields.update(short_name="other", output=str(outputs / "other"))
record.write_text(json.dumps(fields))
assert command("finish", "--discard", trees / "wrong") == 1

# No record names this folder.
folder(outputs / "gone")
assert command("finish", outputs / "gone") == 1

make("linked")
(outputs / "linked/.rustc_info.json").unlink()
(outputs / "linked").rmdir()
(outputs / "linked").symlink_to(outputs / "other", target_is_directory=True)
assert command("finish", "--discard", trees / "linked") == 1

# make refuses a reserved name and a machine name. An older record can still have one.
for unit in ("scratch", "mac"):
    tree = home / "worktrees/proof" / unit / "old"
    layout = worktrees.output_record("proof", unit, "old")
    worktrees.create_checkout(tree, source, build_folders.NewWorktreeBranch(unit + "-old", "HEAD"), layout,
                              owner=unit, merge_branch="main")
    (layout.output / ".rustc_info.json").write_text("old")
    assert command("finish", "--discard", tree) == 1, unit
"""


# The checkout is gone and the build folder stays. In "no-branch" the branch is gone too.
YARD_AGAIN = """
for name, options in (("branch", ()), ("branch-discard", ("--discard",)),
                      ("no-branch", ()), ("no-branch-discard", ("--discard",))):
    make(name)
    drop_checkout(name)
    if name.startswith("no-branch"):
        git(source, "branch", "-D", "yard-" + name)
    assert command("finish", *options, trees / name) == 0, name
"""


# An earlier sweep removed the checkout and left its marker, so this sweep calls finish for the parts that are left.
YARD_SWEEP = """
from scripts.lint import sweep

marker = sweep.worktree_end_marker(make("recorded"))
drop_checkout("recorded")
marker.parent.mkdir(parents=True)
marker.write_text(str(trees / "recorded"))
folder(Path("/build/proof/unit/gone"))
# An end that is not complete gives exit code 1.
assert sweep.main(["--unused-folders"]) == 1
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class RecordedUnitNameProofTests(unittest.TestCase):
    """make accepts a unit name that no staff unit has. Only the end of that worktree removes its build folder."""

    def sandbox(self) -> RemovalSandbox:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="finish-unit-name-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        staff = sandbox.host_path(sandbox.home / "staff.json")
        text = staff.read_text()
        showrunner = {"id": "44444444-4444-4444-8444-444444444444", "parent": None, "kind": "showrunner", "name": "yard"}
        _ = staff.write_text(text.replace('"rows": [', f'"rows": [{json.dumps(showrunner)}, ', 1))
        return sandbox

    def run_yard(self, sandbox: RemovalSandbox, script: str) -> str:
        outside = sandbox.outside.read_bytes()
        result = sandbox.python("-c", YARD + script, str(LINUX_CHECKOUT))
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        self.assertEqual(sandbox.outside.read_bytes(), outside)
        self.assertEqual(self.artifact(sandbox, "yard/other"), "other", printed)
        self.assertTrue(sandbox.host_path(sandbox.build / "proof/yard").joinpath("link").is_symlink(), printed)
        return printed

    def artifact(self, sandbox: RemovalSandbox, output: str) -> str:
        return (sandbox.host_path(sandbox.build / "proof" / output) / ".rustc_info.json").read_text()

    def test_make_refuses_each_name_that_finish_can_never_end(self) -> None:
        _ = self.run_yard(self.sandbox(), YARD_REFUSED)

    def test_finish_removes_the_build_folder_of_each_worktree_that_make_accepts(self) -> None:
        sandbox = self.sandbox()
        printed = self.run_yard(sandbox, YARD_FINISH)
        self.assertIn(f"finished {sandbox.home / 'worktrees/proof/yard/trial'}:", printed)
        build = sandbox.host_path(sandbox.build / "proof")
        self.assertEqual({path.relative_to(build) for path in build.rglob(".rustc_info.json")},
                         {Path("yard/other/.rustc_info.json"), Path("unit/other/.rustc_info.json")})
        self.assertFalse((build / "yard/trial").exists())

    def test_finish_removes_only_the_output_with_a_saved_lint_copy(self) -> None:
        sandbox = self.sandbox()
        printed = self.run_yard(sandbox, YARD_LINT)
        yard = sandbox.build / "proof/yard"
        self.assertIn(f"removed {yard}/trial/package/verify-lint-copy: lint copy", printed.splitlines())
        self.assertFalse(sandbox.host_path(yard / "trial").exists())
        self.assertFalse(sandbox.host_path(sandbox.home / "worktrees/proof/yard/trial").exists())
        self.assertIn(f"the lint copy {yard}/linked/package/.verify-lint-copy holds changes "
                      + "that are in no other place: outside", printed)
        self.assertTrue(sandbox.host_path(sandbox.home / "worktrees/proof/yard/linked").is_dir())
        link = sandbox.host_path(yard / "linked/package/.verify-lint-copy/tree") / "outside"
        neighbor = yard / "other/package/verify-lint-copy/tree"
        self.assertEqual(link.readlink(), neighbor)
        self.assertEqual(sandbox.host_path(neighbor / "code.txt").read_text(), "neighbor fix")
        self.assertEqual(self.artifact(sandbox, "yard/linked"), "linked")

    def test_finish_keeps_each_folder_that_is_not_the_output_of_its_worktree(self) -> None:
        sandbox = self.sandbox()
        printed = self.run_yard(sandbox, YARD_KEEPS)
        self.assertEqual(printed.count("unit name is not approved: yard"), 2, printed)
        linked = sandbox.build / "proof/yard/linked"
        self.assertIn(f"{linked}: invalid worktree output in the record", printed)
        for unit in ("scratch", "mac"):
            self.assertIn(f"unit name is not approved: {unit}", printed)
        for output in ("yard/gone", "yard/wrong", "unit/other", "scratch/old", "mac/old"):
            self.assertEqual(self.artifact(sandbox, output), Path(output).name, printed)

    def test_a_second_finish_ends_the_parts_that_are_left(self) -> None:
        sandbox = self.sandbox()
        printed = self.run_yard(sandbox, YARD_AGAIN)
        for name in ("branch", "branch-discard", "no-branch", "no-branch-discard"):
            self.assertIn(f"finished {sandbox.home / 'worktrees/proof/yard' / name}:", printed)
            self.assertFalse(sandbox.host_path(sandbox.build / "proof/yard" / name).exists(), printed)

    def test_the_sweep_keeps_the_build_folder_of_a_recorded_unit_name(self) -> None:
        sandbox = self.sandbox()
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), "remove")
        sandbox.write_proof(sweep.FINISHED_WORKTREE_RULE.record)
        printed = self.run_yard(sandbox, YARD_SWEEP)
        self.assertIn("kept '/build/proof/yard/recorded': the checkout is removed; its build output stays: "
                      + "unit name is not approved: yard", printed)
        self.assertIn("kept /build/proof/yard/recorded: unit name is not approved: yard", printed)
        self.assertEqual(self.artifact(sandbox, "yard/recorded"), "recorded", printed)
        self.assertFalse(sandbox.host_path(sandbox.build / "proof/unit/gone").exists(), printed)


if __name__ == "__main__":
    _ = unittest.main()
