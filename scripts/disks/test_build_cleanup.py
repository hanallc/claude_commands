"""Check the build output cleanup with private folders, and prove its removal in the platform sandbox."""
from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.disks import build_cleanup
from scripts.lib import build_folders
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, RemovalSandbox
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.lint.test_removal_bwrap import CANARY

OLD_SECONDS = 10 * 86_400
HOLD = """
import fcntl
import os
import sys

mode, path = sys.argv[1:]
if mode == "cwd":
    os.chdir(path)
else:
    handle = open(path, "a")
    if mode == "lock":
        fcntl.flock(handle, fcntl.LOCK_EX)
print("ready", flush=True)
_ = sys.stdin.read()
"""


@contextmanager
def held(mode: str, path: Path) -> Generator[None]:
    """Keep a child process in the folder, with a file open in it, or with a lock on a file in it."""
    child = subprocess.Popen([sys.executable, "-c", HOLD, mode, str(path)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout is not None
        assert child.stdout.readline() == "ready\n"
        yield
    finally:
        if child.stdin is not None:
            child.stdin.close()
        _ = child.wait(timeout=10)
        if child.stdout is not None:
            child.stdout.close()


def age(folder: Path, seconds: int) -> None:
    """Set the time of each entry in the folder to the given age."""
    used = time.time() - seconds
    for path in (folder, *folder.rglob("*")):
        os.utime(path, (used, used), follow_symlinks=False)


class CleanupTests(unittest.TestCase):
    build: Path = Path()
    worktrees: Path = Path()
    git: dict[str, str] = {}
    origin: Path = Path()

    @override
    def setUp(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="build-cleanup-"))).resolve()
        self.worktrees = base / "worktrees"
        environment = config_environment(base / "config")
        _ = write_config_fixture(Path(environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.worktrees}\ncleanup.enabled=report\n"
                                 + f"cleanup.state_dir={base / 'state'}\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment)))
        self.build = build_folders.build_root()
        self.git = fixture_git_environment(base)
        origin = base / "origin.git"
        seed = base / "seed"
        for arguments in (["init", "-q", "--bare", "-b", "main", str(origin)], ["init", "-q", "-b", "main", str(seed)]):
            _ = subprocess.run(["git", *arguments], check=True, capture_output=True, env=self.git)
        _ = (seed / "README").write_text("seed\n")
        _ = commit_repository(seed, "seed", env=self.git)
        _ = subprocess.run(["git", "-C", str(seed), "push", "-q", str(origin), "main"], check=True,
                           capture_output=True, env=self.git)
        self.origin = origin

    def worktree(self, name: str) -> Path:
        path = self.worktrees / "proof" / "unit" / name
        _ = subprocess.run(["git", "clone", "-q", str(self.origin), str(path)], check=True, capture_output=True,
                           env=self.git)
        return path

    def output(self, name: str, repo: str = "proof", unit: str = "unit") -> Path:
        path = self.build / repo / unit / name
        (path / "debug").mkdir(parents=True)
        _ = (path / "debug" / "output").write_text(CANARY)
        return path

    def listed(self) -> dict[str, build_cleanup.Finished]:
        return {candidate.path.name: candidate.finished for candidate in build_cleanup.candidates(self.build)}

    def test_finished_folders_are_the_removed_and_the_merged_clean_worktrees(self) -> None:
        (self.worktrees / "proof").mkdir(parents=True)
        for name in ("gone", "merged", "dirty", "ahead", "spare"):
            _ = self.output(name)
        _ = self.output("hidden", unit=".hidden")
        _ = self.output("other", repo="test-runs")
        (self.build / "proof" / "main" / "debug").mkdir(parents=True)
        (self.build / "proof" / "unit" / "link").symlink_to(self.build / "proof" / "unit" / "gone")
        _ = self.worktree("merged")
        _ = (self.worktree("dirty") / "new.txt").write_text("not committed\n")
        ahead = self.worktree("ahead")
        _ = (ahead / "README").write_text("changed\n")
        _ = commit_repository(ahead, "ahead", env=self.git)
        _ = self.output("7")
        self.assertEqual(self.listed(), {
            "gone": build_cleanup.Finished.NO_WORKTREE, "spare": build_cleanup.Finished.NO_WORKTREE,
            "merged": build_cleanup.Finished.MERGED,
        })

    def test_a_repository_without_a_worktree_folder_lists_nothing(self) -> None:
        _ = self.output("gone")
        self.assertEqual(self.listed(), {})

    def test_a_recent_merged_folder_stays_and_an_old_one_is_listed(self) -> None:
        recent = self.output("recent")
        old = self.output("old")
        age(old, OLD_SECONDS)
        _ = self.worktree("recent")
        _ = self.worktree("old")
        values = build_cleanup.settings()
        checks = {candidate.path: build_cleanup.check(candidate, values, time.time())
                  for candidate in build_cleanup.candidates(self.build)}
        self.assertEqual(checks, {recent: build_cleanup.Kept.RECENT, old: None})

    def test_a_process_in_the_folder_or_its_worktree_keeps_the_folder(self) -> None:
        folder = self.output("busy")
        worktree = self.worktrees / "proof" / "unit" / "busy"
        candidate = build_cleanup.Candidate(folder, worktree, build_cleanup.Finished.NO_WORKTREE)
        self.assertIsNone(build_cleanup.in_use(candidate))
        with held("cwd", folder / "debug"):
            self.assertEqual(build_cleanup.in_use(candidate), build_cleanup.Kept.PROCESS)
        with held("file", folder / "debug" / "output"):
            self.assertEqual(build_cleanup.in_use(candidate), build_cleanup.Kept.PROCESS)
        worktree.mkdir(parents=True)
        with held("cwd", worktree):
            self.assertEqual(build_cleanup.in_use(candidate), build_cleanup.Kept.PROCESS)

    def test_a_held_cargo_lock_keeps_the_folder(self) -> None:
        folder = self.output("cargo")
        lock = folder / "debug" / build_cleanup.CARGO_LOCK
        _ = lock.write_text("")
        self.assertFalse(build_cleanup.cargo_lock_held(folder))
        with open(lock) as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self.assertTrue(build_cleanup.cargo_lock_held(folder))

    def test_report_mode_lists_and_removes_nothing(self) -> None:
        (self.worktrees / "proof").mkdir(parents=True)
        gone = self.output("gone")
        values = build_cleanup.settings()
        self.assertIs(values.mode, build_cleanup.Mode.REPORT)
        with mock.patch("sys.stdout"):
            self.assertEqual(build_cleanup.run(values, time.time()), 0)
        self.assertEqual((gone / "debug" / "output").read_text(), CANARY)
        listing, = values.state_dir.glob("*-report.txt")
        self.assertEqual(listing.read_text().split("\t")[0], str(gone))
        self.assertEqual(listing.read_text().split("\t")[-1], "would remove\n")
        self.assertIn("report\t1 folders\t0.0 GiB removed", (values.state_dir / "runs.log").read_text())

    def test_remove_mode_removes_only_free_finished_folders(self) -> None:
        (self.worktrees / "proof").mkdir(parents=True)
        gone = self.output("gone")
        busy = self.output("busy")
        values = replace(build_cleanup.settings(), mode=build_cleanup.Mode.REMOVE)
        with held("cwd", busy), mock.patch("sys.stdout"):
            self.assertEqual(build_cleanup.run(values, time.time()), 0)
        self.assertFalse(os.path.lexists(gone))
        self.assertEqual((busy / "debug" / "output").read_text(), CANARY)
        listing, = values.state_dir.glob("*-remove.txt")
        results = {line.split("\t")[0]: line.split("\t")[-1] for line in listing.read_text().splitlines()}
        self.assertEqual(results, {str(gone): "removed", str(busy): f"kept: {build_cleanup.Kept.PROCESS.value}"})

    def test_arguments_are_refused(self) -> None:
        with mock.patch("sys.stderr"):
            self.assertEqual(build_cleanup.main(["--go"]), 2)


PROOF = """
import os
from pathlib import Path
import subprocess
import sys

checkout = Path(sys.argv[1])
# The sandbox PATH has no user profile, so the tool and this proof get the Git folder of the test.
os.environ["PATH"] = f"{sys.argv[3]}:{os.environ['PATH']}"
home = Path.home()
config = home / "config" / "build_folders.conf"
tool = [str(checkout / "scripts/lib/py"), str(checkout / "scripts/disks/build_cleanup.py")]
git = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false"]
origin = home / "origin.git"
seed = home / "seed"
unit = home / "worktrees/proof/unit"
build = Path("/build/proof/unit")

def run(*arguments, cwd=None):
    subprocess.run([*git, *arguments], check=True, capture_output=True, cwd=cwd)

run("init", "-q", "--bare", "-b", "main", str(origin))
run("init", "-q", "-b", "main", str(seed))
(seed / "README").write_text("seed\\n")
run("-C", str(seed), "add", ".")
run("-C", str(seed), "commit", "-qm", "seed")
run("-C", str(seed), "push", "-q", str(origin), "main")
for name in ("merged-old", "merged-new", "busy-worktree", "dirty", "ahead"):
    run("clone", "-q", str(origin), str(unit / name))
(unit / "dirty/new.txt").write_text("not committed\\n")
(unit / "ahead/README").write_text("changed\\n")
run("-C", str(unit / "ahead"), "commit", "-qam", "ahead")

holders = []
def hold(mode, path):
    child = subprocess.Popen([sys.executable, "-c", sys.argv[2], mode, str(path)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    assert child.stdout.readline() == "ready\\n"
    holders.append(child)

hold("cwd", build / "busy-cwd/debug")
hold("file", build / "busy-file/debug/output")
hold("cwd", unit / "busy-worktree")

def cleanup(mode):
    text = config.read_text()
    for name in ("report", "remove"):
        text = text.replace(f"cleanup.enabled={name}\\n", f"cleanup.enabled={mode}\\n")
    config.write_text(text)
    result = subprocess.run(tool, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    print(result.stdout, end="")
    listing, = (home / ".local/state/build-cleanup").glob(f"*-{mode}.txt")
    return {Path(line.split("\\t")[0]).name: line.split("\\t")[-1] for line in listing.read_text().splitlines()}

process = "kept: a process uses the folder or its worktree"
listed = {"gone": "would remove", "merged-old": "would remove", "merged-new":
          "kept: a build used it within cleanup.live_hours", "busy-cwd": process, "busy-file": process,
          "busy-worktree": process, "busy-cargo": "kept: Cargo holds a lock in the folder", "busy-lease": "would remove"}
report = cleanup("report")
assert report == listed, report
for name in listed:
    assert (build / name / "debug/output").is_file(), name
removed = cleanup("remove")
listed.update({"gone": "removed", "merged-old": "removed", "busy-lease": "kept: the build folder lock is held"})
assert removed == listed, removed
for child in holders:
    child.stdin.close()
    child.wait(timeout=10)
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class CleanupProofTests(unittest.TestCase):
    def test_cleanup_removes_only_free_finished_output_inside_the_build_root(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="cleanup-proof-"))).resolve()
        git = shutil.which("git")
        assert git is not None
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        outside = sandbox.outside.read_bytes()
        keep = sandbox.host_path(sandbox.home / "keep.txt")
        _ = keep.write_text(CANARY)
        build = sandbox.host_path(Path("/build/proof/unit"))
        names = ("gone", "merged-old", "merged-new", "busy-cwd", "busy-file", "busy-worktree", "busy-cargo",
                 "busy-lease", "dirty", "ahead")
        for name in names:
            (build / name / "debug").mkdir(parents=True)
            _ = (build / name / "debug" / "output").write_text(CANARY)
        for name in names:
            if name != "merged-new":
                age(build / name, OLD_SECONDS)
        (build / "gone" / "escape").symlink_to(sandbox.home / "keep.txt")
        (build / "link").symlink_to(sandbox.home / "linked")
        linked = sandbox.host_path(sandbox.home / "linked")
        linked.mkdir()
        _ = (linked / "output").write_text(CANARY)
        for other in (Path("/build/test-runs/run/one"), Path("/build/proof/unit/7"), Path("/build/proof/main")):
            sandbox.host_path(other).mkdir(parents=True)
            _ = (sandbox.host_path(other) / "output").write_text(CANARY)
        cargo = build / "busy-cargo" / "debug" / build_cleanup.CARGO_LOCK
        _ = cargo.write_text("")
        lease = build / "busy-lease.lock"
        _ = lease.write_text("")
        # A build in another process namespace holds these locks, so the process scan in the sandbox cannot see it.
        with open(cargo) as cargo_handle, open(lease) as lease_handle:
            fcntl.flock(cargo_handle, fcntl.LOCK_EX)
            fcntl.flock(lease_handle, fcntl.LOCK_SH)
            result = sandbox.python("-c", PROOF, str(LINUX_CHECKOUT), HOLD, str(Path(git).parent))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for name in ("gone", "merged-old"):
            self.assertFalse(os.path.lexists(build / name), name)
        for name in set(names) - {"gone", "merged-old"}:
            self.assertEqual((build / name / "debug" / "output").read_text(), CANARY, name)
        self.assertEqual(keep.read_text(), CANARY)
        self.assertTrue((build / "link").is_symlink())
        self.assertEqual((linked / "output").read_text(), CANARY)
        for other in (Path("/build/test-runs/run/one"), Path("/build/proof/unit/7"), Path("/build/proof/main")):
            self.assertEqual((sandbox.host_path(other) / "output").read_text(), CANARY, other)
        self.assertEqual(sandbox.outside.read_bytes(), outside)


if __name__ == "__main__":
    _ = unittest.main()
