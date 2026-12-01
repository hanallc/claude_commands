"""Check that the unused-folder sweep handles finished worktree output, and prove it in the platform sandbox."""
from __future__ import annotations

import fcntl
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Mapping
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.agents.remote import local_machine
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


GIT_ENVIRONMENT = {
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid", "GIT_COMMITTER_NAME": "Fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
}
# Each worktree and the time its record says it was made. The newest worktree of the unit is "fresh".
MADE = {"home": "2026-01-01T00:00:00+00:00", "landed": "2026-01-02T00:00:00+00:00",
        "abandoned": "2026-01-03T00:00:00+00:00", "changed": "2026-01-04T00:00:00+00:00",
        "ahead": "2026-01-05T00:00:00+00:00", "fresh": "2026-01-06T00:00:00+00:00"}
FINISHED = ("landed", "abandoned")
KEPT = ("home", "changed", "ahead", "fresh", "legacy")


class FinishedWorktreeTests(unittest.TestCase):
    source: Path = Path()
    workspace: Path = Path()
    config: Path = Path()
    base: Path = Path()

    @override
    def setUp(self) -> None:
        from scripts.worktree import worktrees

        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-worktrees-"))).resolve()
        self.workspace = self.base / "worktrees"
        self.source = self.base / "source"
        environment = config_environment(self.base / "config")
        self.config = Path(environment["CONF_DIR"]) / "build_folders.conf"
        staff = self.base / "staff.json"
        showrunner, unit = "33333333-3333-4333-8333-333333333333", "22222222-2222-4222-8222-222222222222"
        units = self.workspace / "proof/unit"
        _ = staff.write_text(json.dumps({"schema": 2, "rows": [
            {"id": showrunner, "parent": None, "kind": "showrunner", "name": "proof"},
            {"id": unit, "parent": showrunner, "kind": "unit", "name": "unit", "unit_type": "direct",
             "worktree": {"machine": local_machine(), "path": str(units / "home"), "state": "present"}},
        ]}))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            **environment, **GIT_ENVIRONMENT, "HOME": str(self.base), "STAFF_FILE": str(staff),
            "WORKTREES_STATE_DIR": str(self.base / "records"), "BUILDLOG_DIR": str(self.base / "buildlog"),
        })))
        origin = self.base / "proof.git"
        self.git(self.base, "init", "-q", "--bare", "--initial-branch=main", str(origin))
        self.git(self.base, "clone", "-q", str(origin), str(self.source))
        self.git(self.source, "commit", "-q", "--allow-empty", "-m", "Create the fixture")
        self.git(self.source, "push", "-q", "origin", "main")
        made = self.head(self.source)
        for name in (*MADE, "legacy"):
            self.git(self.source, "worktree", "add", "-q", "--detach", str(units / name), made)
            if name in MADE:
                record = worktrees.new_record(units / name, "", self.source, made, "unit", "main")
                worktrees.write_record(replace(record, made_at=MADE[name]))
        self.git(units / "landed", "commit", "-q", "--allow-empty", "-m", "Land the work")
        self.git(units / "landed", "push", "-q", "origin", "HEAD:main")
        _ = (units / "changed/new.txt").write_text(CANARY)
        self.git(units / "ahead", "commit", "-q", "--allow-empty", "-m", "Keep a local commit")

    def git(self, path: Path, *arguments: str) -> None:
        result = subprocess.run(["git", "-C", str(path), *arguments], capture_output=True, text=True, timeout=30,
                                check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def head(self, path: Path) -> str:
        return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True).stdout.strip()

    def sweep(self, mode: str) -> str:
        settings = (f"roots.workspace={self.workspace}\nmain_checkout.proof={self.source}\n",
                    f"removal.mode={mode}\n")
        _ = write_config_fixture(self.config, "".join(settings))
        text = io.StringIO()
        with redirect_stdout(text):
            status = sweep.sweep_unused_folders(False, now=time.time(), lint_settings=conf.read("lint"))
        self.assertEqual(status, 0, text.getvalue())
        return text.getvalue()

    def test_report_mode_lists_landed_and_left_worktrees_only(self) -> None:
        printed = self.sweep("report")
        units = self.workspace / "proof/unit"
        for name in FINISHED:
            self.assertIn(f"kept for a manual removal list: {units / name} (sweep, finished worktree)", printed)
        for name in KEPT:
            self.assertNotIn(f"{units / name} ", printed)
        for name in (*FINISHED, *KEPT):
            self.assertTrue((units / name / ".git").exists(), name)

    def test_remove_mode_removes_only_the_finished_worktrees_and_records_them(self) -> None:
        printed = self.sweep("remove")
        units = self.workspace / "proof/unit"
        for name in FINISHED:
            self.assertIn(f"removed worktree {str(units / name)!r}", printed)
            self.assertFalse((units / name).exists(), name)
        for name in KEPT:
            self.assertTrue((units / name / ".git").exists(), name)
        self.assertEqual((units / "changed/new.txt").read_text(), CANARY)
        records = "".join(path.read_text() for path in (self.base / "buildlog").rglob("*.jsonl"))
        self.assertIn('"finished worktree"', records)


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



WORKTREE_PROOF = """
import os
from dataclasses import replace
from pathlib import Path
import subprocess
import sys

checkout, tools = sys.argv[1:]
sys.path.insert(0, checkout)
from scripts.worktree import worktrees

os.environ["PATH"] = tools + ":" + os.environ["PATH"]
os.environ.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Proof",
                   "GIT_AUTHOR_EMAIL": "proof@example.invalid", "GIT_COMMITTER_NAME": "Proof",
                   "GIT_COMMITTER_EMAIL": "proof@example.invalid"})
home = Path.home()


def git(path, *arguments):
    return subprocess.run(["git", "-C", str(path), *arguments], check=True, capture_output=True,
                          text=True).stdout.strip()


source = home / "rust/proof"
git(home, "init", "-q", "--bare", "--initial-branch=main", str(home / "proof.git"))
git(home, "clone", "-q", str(home / "proof.git"), str(source))
(source / "escape").symlink_to(home / "keep.txt")
git(source, "add", "escape")
git(source, "commit", "-q", "-m", "Link outside the worktree")
git(source, "push", "-q", "origin", "main")
made = git(source, "rev-parse", "HEAD")
units = home / "worktrees/proof/unit"
for number, name in enumerate(("landed", "changed", "fresh")):
    git(source, "worktree", "add", "-q", "--detach", str(units / name), made)
    record = worktrees.new_record(units / name, "", source, made, "unit", "main")
    worktrees.write_record(replace(record, made_at=f"2026-01-0{number + 1}T00:00:00+00:00"))
git(units / "landed", "commit", "-q", "--allow-empty", "-m", "Land the work")
git(units / "landed", "push", "-q", "origin", "HEAD:main")
(units / "changed/new.txt").write_text("keep")
result = subprocess.run([str(Path(checkout) / "scripts/lib/py"), str(Path(checkout) / "scripts/lint/sweep.py"),
                         "--unused-folders"], capture_output=True, text=True)
print(result.stdout, end="")
print(result.stderr, end="", file=sys.stderr)
raise SystemExit(result.returncode)
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class FinishedWorktreeProofTests(unittest.TestCase):
    def test_remove_mode_removes_only_the_finished_worktree(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-worktree-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        settings = sandbox.host_path(sandbox.home / "config/build_folders.conf")
        text = settings.read_text()
        self.assertIn("\nremoval.mode=report\n", text)
        _ = settings.write_text(text.replace("\nremoval.mode=report\n", "\nremoval.mode=remove\n"))
        keep = sandbox.host_path(sandbox.home / "keep.txt")
        _ = keep.write_text(CANARY)
        outside = sandbox.outside.read_bytes()
        git = shutil.which("git")
        assert git is not None
        result = sandbox.python("-c", WORKTREE_PROOF, str(LINUX_CHECKOUT), str(Path(git).parent))
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        units = sandbox.home / "worktrees/proof/unit"
        self.assertIn(f"removed worktree {str(units / 'landed')!r}", printed)
        local = sandbox.host_path(units)
        self.assertFalse((local / "landed").exists())
        self.assertTrue((local / "fresh" / ".git").exists())
        self.assertEqual((local / "changed" / "new.txt").read_text(), "keep")
        self.assertEqual(keep.read_text(), CANARY)
        self.assertEqual(sandbox.outside.read_bytes(), outside)

if __name__ == "__main__":
    _ = unittest.main()
