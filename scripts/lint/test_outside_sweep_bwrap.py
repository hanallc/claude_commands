"""Prove in bubblewrap that the list of the outside sweep holds only checked paths, and that nothing goes (List 969)."""
from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from typing import override
import unittest

from scripts.lib import removal_guard
from scripts.lib.removal_approval import RemovalKind
from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, RemovalSandbox, inventory, set_removal_mode
from scripts.lint import outside_sweep

LISTS = Path("/home/removal-proof") / removal_guard.LIST_DIRECTORY
# The private roots that hold a path of the review.
ROOTS = tuple(Path(name) for name in ("/home", "/tmp", "/build", "/session", "/dev/shm", "/var/tmp"))
# A program works in one folder and listens on a socket in another folder. Then the review ends, and a file changes.
LIST_IN_USE = """
from datetime import UTC, datetime
import json
from pathlib import Path
import subprocess
import sys
import time

checkout, review, used, listens, changed = sys.argv[1:]
wait = "import socket, sys; s = socket.socket(socket.AF_UNIX); s.bind(sys.argv[1]); s.listen(); print('ready', flush=True); sys.stdin.read()"
child = subprocess.Popen([sys.executable, "-c", wait, listens], cwd=used, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
assert child.stdout.readline() == "ready\\n"
try:
    fields = json.loads(Path(review).read_text())
    _ = Path(review).write_text(json.dumps(fields | {"reviewed_at": datetime.now(UTC).isoformat()}))
    # The kernel clock for file times can be some milliseconds behind.
    time.sleep(0.05)
    _ = Path(changed).write_text("a later change")
    status = subprocess.run([f"{checkout}/scripts/lib/py", f"{checkout}/scripts/lint/outside_sweep.py",
                             "list", "--review", review]).returncode
finally:
    child.stdin.close()
    child.wait(timeout=10)
raise SystemExit(status)
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class OutsideSweepProofTests(unittest.TestCase):
    sandbox: RemovalSandbox = RemovalSandbox(Path())

    @override
    def setUp(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="outside-proof-"))).resolve()
        self.sandbox = RemovalSandbox(parent / "fixture")
        self.sandbox.configure()
        self.sandbox.withdraw(*RemovalKind)
        set_removal_mode(self.sandbox.host_path(self.sandbox.home / "config/build_folders.conf"), "remove")
        for root in ROOTS:
            self.sandbox.host_path(root).mkdir(parents=True, exist_ok=True)

    def folder(self, path: str) -> Path:
        """Make a folder with one file."""
        local = self.sandbox.host_path(Path(path))
        local.mkdir(parents=True)
        _ = (local / "file").write_text(path)
        return local

    def review(self, *paths: str) -> Path:
        review = self.sandbox.home / "review.json"
        _ = self.sandbox.host_path(review).write_text(json.dumps({"reviewed_at": datetime.now(UTC).isoformat(), "groups": [
            {"name": "test folders", "what": "folders that tests made", "not_in_it": "work of a person", "paths": paths}]}))
        return review

    def printed(self, result: subprocess.CompletedProcess[str], status: int = 0) -> str:
        text = result.stdout + result.stderr
        self.assertEqual(result.returncode, status, text)
        return text

    def contents(self) -> dict[Path, dict[Path, tuple[int, bytes | str]]]:
        """Each entry of the private roots, without the state of the home folder that a command writes."""
        state = self.sandbox.home.relative_to("/home")
        kept = (state / ".local", state / ".claude", state / ".cache", state / "sweep", state / "buildlog", state / "review.json")
        return {root: {path: entry for path, entry in inventory(self.sandbox.host_path(root)).items()
                       if root != Path("/home") or not any(path.is_relative_to(part) for part in kept)} for root in ROOTS}

    def check_unchanged(self, before: dict[Path, dict[Path, tuple[int, bytes | str]]], printed: str) -> None:
        after = self.contents()
        for root, entries in before.items():
            self.assertEqual({path: after[root].get(path) for path in entries}, entries, printed)

    def newest_list(self) -> Path:
        [name] = [path.name for path in self.sandbox.host_path(LISTS).glob("outside-*.jsonl")]
        return LISTS / name

    def test_only_a_path_that_passes_each_check_gets_a_row(self) -> None:
        for path in ("/tmp/gone", "/session/gone", "/build/gone", "/tmp/used", "/tmp/listens", "/tmp/changed", "/tmp/below-a-link", "/tmp/around/listed",
                     "/tmp/not-in-the-review"):
            _ = self.folder(path)
        lock = self.sandbox.host_path(Path("/var/tmp/gone.lock"))
        _ = lock.write_text("")
        work = self.folder("/tmp/git-work")
        _ = subprocess.run(["git", "init", "-q", str(work)], check=True, capture_output=True, timeout=10)
        bare = self.sandbox.host_path(Path("/tmp/bare/store"))
        _ = subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, capture_output=True, timeout=10)
        self.sandbox.host_path(Path("/tmp/link")).symlink_to("/tmp/gone")
        source = self.sandbox.home / "rust/proof"
        stays = {
            "/tmp/used": "works in it", "/tmp/listens": outside_sweep.OPEN_SOCKET,
            "/tmp/around/listed": "it is in /tmp/around, which is in the review",
            "/tmp/changed": "it changed after the review", "/tmp/git-work": "it holds a Git repository",
            "/tmp/bare": "it holds a bare Git repository", "/tmp/link": "the path has a link",
            "/tmp/link/file": "the path has a link", "/tmp/missing": "it does not exist",
            str(source): "it is, or it holds, a folder that must stay",
            str(source.parent): "it is, or it holds, a folder that must stay",
            "/dev/shm": "it is, or it holds, a folder that must stay",
        }
        goes = ["/tmp/gone", "/session/gone", "/build/gone", "/var/tmp/gone.lock", "/tmp/around"]
        review = self.review(*goes, *stays)
        before = self.contents()
        printed = self.printed(self.sandbox.python("-c", LIST_IN_USE, str(LINUX_CHECKOUT), str(review), "/tmp/used",
                                                   "/tmp/listens/socket", "/tmp/changed/new"))
        self.check_unchanged(before, printed)
        rows = [removal_guard.ListedEntry.parse(line)
                for line in self.sandbox.host_path(self.newest_list()).read_text().splitlines()]
        self.assertEqual([str(row.path) for row in rows], goes, printed)
        self.assertEqual({row.reason for row in rows}, {outside_sweep.REASON})
        self.assertTrue(all(row.fingerprint for row in rows))
        for path, reason in stays.items():
            [line] = [line for line in printed.splitlines() if line.startswith(f"stays {path!r}: ")]
            self.assertIn(reason, line)
        self.assertIn(f"test folders: {len(goes)} paths, 0.00 GiB, {len(stays)} stay", printed)
        self.assertNotIn("not-in-the-review", printed)

    def test_nothing_goes_after_a_yes(self) -> None:
        """This program has no removal. A yes and each command that removes other rows leave the listed paths."""
        _ = self.folder("/tmp/gone")
        _ = self.folder("/build/gone")
        review = self.review("/tmp/gone", "/build/gone")
        _ = self.printed(self.sandbox.script("scripts/lint/outside_sweep.py", "list", "--review", str(review)))
        before = self.contents()
        self.sandbox.write_proof(outside_sweep.RULE.record)
        lines = self.printed(self.sandbox.script("scripts/lint/sweep.py", "first-run", "outside")).splitlines()
        self.assertEqual(lines[-2], "A yes covers only the paths of this list.")
        self.assertRegex(lines[-1], r"^folders outside the model: 2 rows, 0\.00 GiB \(outside [0-9a-f]{12}\)$")
        [command] = [line for line in lines if line.startswith("after nate's yes: ")]
        tab = self.sandbox.tab()
        _ = tab.show(lines[-1])
        _ = tab.typed("yes")
        printed = self.printed(self.sandbox.script(
            "scripts/lint/sweep.py", "approve", "--words", "yes", "--session", tab.session, shlex.split(command.partition("yes: ")[2])[-1]))
        self.assertIn("outside approved: ", printed)
        listing = self.newest_list()
        digest = subprocess.run(["sha256sum", str(self.sandbox.host_path(listing))], check=True, capture_output=True,
                                text=True, timeout=10).stdout.split()[0]
        printed += self.printed(self.sandbox.script(
            "scripts/lib/removal_guard.py", "remove", "--list", str(listing), "--sha256", digest))
        printed += self.printed(self.sandbox.script("scripts/lint/sweep.py", "--unused-folders"))
        self.check_unchanged(before, printed)


if __name__ == "__main__":
    _ = unittest.main()
