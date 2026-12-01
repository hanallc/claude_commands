"""Check that the unused-folder sweep lists finished worktree output at once, and prove it in the platform sandbox."""
from __future__ import annotations

import fcntl
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Generator
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.lib import build_folders, conf
from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, RemovalSandbox
from scripts.lint import sweep
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.lint.test_removal_bwrap import CANARY

LISTED = "kept for a manual removal list: {} (sweep, finished build folder)"
IN_USE = "lint sweep: {}: finished build folder in use: "
HOLD = """
import os
import sys

os.chdir(sys.argv[1])
print("ready", flush=True)
_ = sys.stdin.read()
"""


@contextmanager
def working_in(path: Path) -> Generator[None]:
    """Keep a child process with its working folder in the path."""
    child = subprocess.Popen([sys.executable, "-c", HOLD, str(path)], stdin=subprocess.PIPE,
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


def output(build: Path, name: str, repo: str = "proof", unit: str = "unit") -> Path:
    path = build / repo / unit / name
    (path / "debug").mkdir(parents=True)
    _ = (path / "debug" / "output").write_text(CANARY)
    return path


class FinishedFolderTests(unittest.TestCase):
    build: Path = Path()
    worktrees: Path = Path()

    @override
    def setUp(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-finished-"))).resolve()
        self.worktrees = base / "worktrees"
        environment = config_environment(base / "config")
        _ = write_config_fixture(Path(environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.worktrees}\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {**environment, "HOME": str(base)})))
        self.build = build_folders.build_root()

    def sweep(self) -> str:
        text = io.StringIO()
        with redirect_stdout(text):
            self.assertEqual(sweep.sweep_unused_folders(True, now=time.time(), lint_settings=conf.read("lint")), 0)
        return text.getvalue()

    def test_output_of_a_removed_worktree_is_listed_at_once(self) -> None:
        (self.worktrees / "proof" / "unit" / "present").mkdir(parents=True)
        gone = output(self.build, "gone")
        present = output(self.build, "present")
        hidden = output(self.build, "hidden", unit=".hidden")
        other = output(self.build, "other", repo="test-runs")
        copy = output(self.build, "7")
        (self.build / "proof" / "unit" / "link").symlink_to(gone)
        printed = self.sweep()
        self.assertIn(LISTED.format(gone), printed)
        for path in (present, hidden, other, copy, self.build / "proof" / "unit" / "link"):
            self.assertNotIn(f"{path} ", printed)
        self.assertEqual((gone / "debug" / "output").read_text(), CANARY)

    def test_a_repository_without_a_worktree_folder_lists_nothing(self) -> None:
        gone = output(self.build, "gone")
        self.assertNotIn(str(gone), self.sweep())

    def test_a_process_in_the_folder_keeps_it(self) -> None:
        (self.worktrees / "proof").mkdir(parents=True)
        busy = output(self.build, "busy")
        with working_in(busy / "debug"):
            printed = self.sweep()
        self.assertIn(IN_USE.format(busy) + "process ", printed)
        self.assertNotIn(LISTED.format(busy), printed)

    def test_a_held_lock_keeps_the_folder(self) -> None:
        busy = output(self.build, "busy")
        for lock in (busy / "debug" / ".cargo-lock", busy.with_name("busy.lock")):
            with self.subTest(lock=lock):
                _ = lock.write_text("")
                reason = f"a process holds {lock}" if lock.name == ".cargo-lock" else "the build folder lock is held"
                with open(lock) as handle:
                    self.assertIsNone(sweep.finished_folder_use(busy, {}, mounts_clear=True))
                    fcntl.flock(handle, fcntl.LOCK_SH)
                    self.assertEqual(sweep.finished_folder_use(busy, {}, mounts_clear=True), reason)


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


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class FinishedFolderProofTests(unittest.TestCase):
    def test_the_sweep_lists_only_free_finished_output_and_removes_nothing(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-finished-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        outside = sandbox.outside.read_bytes()
        build = sandbox.host_path(Path("/build"))
        sandbox.host_path(sandbox.home / "worktrees/proof/unit/merged").mkdir(parents=True)
        names = ("gone", "busy-cwd", "busy-cargo", "busy-lease", "merged")
        folders = {name: output(build, name) for name in names}
        others = (output(build, "one", repo="test-runs", unit="run"), output(build, "7"))
        keep = sandbox.host_path(sandbox.home / "keep.txt")
        _ = keep.write_text(CANARY)
        (folders["gone"] / "escape").symlink_to(sandbox.home / "keep.txt")
        (build / "proof" / "unit" / "link").symlink_to(sandbox.home)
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
        private = Path("/build/proof/unit")
        self.assertIn(LISTED.format(private / "gone"), printed)
        self.assertIn(IN_USE.format(private / "busy-cwd") + "process ", printed)
        self.assertIn(IN_USE.format(private / "busy-cargo") + "a process holds ", printed)
        self.assertIn(IN_USE.format(private / "busy-lease") + "the build folder lock is held", printed)
        for name in ("busy-cwd", "busy-cargo", "busy-lease", "merged"):
            self.assertNotIn(LISTED.format(private / name), printed)
        self.assertNotIn("/build/test-runs", printed)
        self.assertNotIn(f"{private / 'link'} ", printed)
        lists = list(sandbox.host_path(sandbox.home / ".local/state/removal-lists").glob("*.jsonl"))
        self.assertEqual(len(lists), 1, printed)
        self.assertIn('"path": "/build/proof/unit/gone"', lists[0].read_text())
        for path in (*folders.values(), *others):
            self.assertEqual((path / "debug" / "output").read_text(), CANARY, path)
        self.assertEqual(keep.read_text(), CANARY)
        self.assertEqual(sandbox.outside.read_bytes(), outside)


if __name__ == "__main__":
    _ = unittest.main()
