"""Prove in bubblewrap which search checkouts a checkpoint group removes."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, RemovalSandbox, inventory


COMMON = """
import os
from pathlib import Path
import signal
import subprocess
import sys

sys.path.insert(0, sys.argv[1])
from scripts.production import search_checkouts

home = Path.home()
os.environ.update({"WORKTREES_STATE_DIR": str(home / "assignment-state"),
                   "GIT_AUTHOR_NAME": "Proof", "GIT_COMMITTER_NAME": "Proof",
                   "GIT_AUTHOR_EMAIL": "proof@example.invalid", "GIT_COMMITTER_EMAIL": "proof@example.invalid"})
source = home / "rust/proof"
unit = Path("/build/proof/unit")
# A validation ref does not stay, so no ref holds the lost row.
ROWS = ("refs/heads/row-a", "refs/heads/row-b", "refs/checkpoint-groups/g-own/validation/lost-row")


def git(folder, *args):
    return subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True, text=True).stdout.strip()


def make(name, group="g-own"):
    path = unit / name
    search_checkouts.make_checkout(path, source, group, "main")
    (path / "target/debug").mkdir(parents=True)
    (path / "target/debug/artifact").write_text(name)
    return path


def commit(path):
    git(path, "commit", "-q", "--allow-empty", "-m", f"Work in {path.name}")


def merge(path, *refs):
    for ref in refs:
        git(path, "merge", "-q", "--no-ff", "-m", "Merge group row", ref)
    return path


def end(wait=True):
    rows = frozenset(git(source, "rev-parse", *ROWS).split())
    search_checkouts.end_group_checkouts(unit, "gate", source, "g-own", rows, wait=wait)


def begin_removal(path):
    # As after a kill of git worktree remove: no Git lock, and only a part of the files.
    git(source, "worktree", "unlock", str(path))
    (path / "tracked").unlink()
    (path / "target/debug/artifact").unlink()
    return path


def record(path):
    return Path(git(path, "rev-parse", "--absolute-git-dir"))
"""


SETUP = COMMON + """
(home / "worktrees").mkdir()
(home / ".local/state").mkdir(parents=True, exist_ok=True)
origin = home / "proof.git"
git(home, "init", "-q", "--bare", "--initial-branch=main", str(origin))
git(source, "remote", "set-url", "origin", str(origin))
(source / ".gitignore").write_text("target/\\nsaved-notes\\n")
(source / "tracked").write_text("main")
git(source, "add", ".")
git(source, "commit", "-q", "-m", "Start the fixture")
git(source, "push", "-q", "-u", "origin", "main")
for ref in (*ROWS, "refs/heads/not-a-row"):
    git(source, "update-ref", ref, git(source, "commit-tree", "main^{tree}", "-p", "main", "-m", ref))
"""


KILLED_SEARCH = COMMON + """
merged = merge(make("gate-search0"), *ROWS[:2])
(merged / "target/debug/artifact").unlink()
make("gate-search1")
make("gate-search2", group="g-other")
git(source, "worktree", "add", "-q", "--detach", str(unit / "gate-search3"), "main")
begin_removal(make("gate-search4"))
(make("gate-search5") / ".git").unlink()
print("made", flush=True)
os.kill(os.getpid(), signal.SIGKILL)
"""


NEXT_SEARCH = COMMON + """
from contextlib import redirect_stderr
from io import StringIO
from scripts.worktree import worktrees

# With no wait, a worktree move keeps each checkout of the group.
with worktrees.move_lock(), redirect_stderr(StringIO()) as printed:
    end(wait=False)
assert printed.getvalue().count("kept ") == 4, printed.getvalue()
assert all((unit / f"gate-search{slot}").exists() for slot in range(6))
end()
"""


KEEP_CASES = COMMON + """
for name in ("gate-search", "gate-searchx", "gate-search1x", "gate-search01"):
    make(name)
make("gate-search0")
(merge(make("gate-search1"), *ROWS[:2]) / "tracked").write_text("a test changed this")
make("gate-search2")
make("gate-search3")
(make("gate-search4") / "untracked").write_text("keep this work")
commit(merge(make("gate-search5"), ROWS[0]))
(unit / "gate-search6").symlink_to(make("elsewhere"))
make("gate-search7", group="g-other")
git(source, "worktree", "add", "-q", "--detach", str(unit / "gate-search8"), "main")
(make("gate-search9") / "target/debug/.cargo-lock").touch()
merge(make("gate-search10"), "refs/heads/not-a-row")
merge(make("gate-search11"), ROWS[2])
other = home / "other"
git(home, "init", "-q", "--initial-branch=main", str(other))
commit(other)
git(other, "worktree", "add", "-q", "--detach", str(unit / "gate-search12"), "main")
(record(make("gate-search13")) / "gitdir").write_text(f"{unit}/moved/.git\\n")
other_lock = make("gate-search14")
git(source, "worktree", "unlock", str(other_lock))
git(source, "worktree", "lock", "--reason", "another purpose", str(other_lock))
begin_removal(merge(make("gate-search15"), ROWS[0]))
(make("gate-search16") / "saved-notes").write_text("no tool makes this again")
"""


END = COMMON + """
import fcntl

with subprocess.Popen([sys.executable, "-c", "print('ready', flush=True); input()"], cwd=unit / "gate-search2",
                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
    assert process.stdout.readline() == "ready\\n"
    with (open(unit / "gate-search3.lock", "a") as busy,
          open(unit / "gate-search9/target/debug/.cargo-lock", "a") as cargo):
        fcntl.flock(busy, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(cargo, fcntl.LOCK_EX | fcntl.LOCK_NB)
        end()
    process.communicate("\\n")
for slot in (2, 3, 4, 5, 9, 10, 11, 16):
    assert (record(unit / f"gate-search{slot}") / "locked").read_text().strip() == "checkpoint-gate-level:g-own", slot
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class SearchCheckoutProofTests(unittest.TestCase):
    def make_sandbox(self) -> RemovalSandbox:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="search-checkout-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        _ = self.run_script(sandbox, SETUP)
        return sandbox

    def run_script(self, sandbox: RemovalSandbox, script: str) -> str:
        result = sandbox.python("-c", script, str(LINUX_CHECKOUT))
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        return printed

    def assert_removes_only(self, sandbox: RemovalSandbox, script: str, *removed: str) -> str:
        """Run the script. Each named checkout goes with its lock and lease, and no other entry changes."""
        unit = sandbox.host_path(sandbox.build / "proof/unit")
        outside = sandbox.outside.read_bytes()
        before = inventory(unit)
        printed = self.run_script(sandbox, script)
        gone = {name + suffix for name in removed for suffix in ("", ".lock", ".lease.json")}
        self.assertLessEqual(gone, {path.parts[0] for path in before})
        self.assertEqual(inventory(unit), {path: entry for path, entry in before.items() if path.parts[0] not in gone},
                         printed)
        self.assertEqual(sandbox.outside.read_bytes(), outside)
        return printed

    def test_the_next_search_of_a_killed_group_removes_only_the_checkouts_of_that_group(self) -> None:
        sandbox = self.make_sandbox()
        killed = sandbox.python("-c", KILLED_SEARCH, str(LINUX_CHECKOUT))
        self.assertNotEqual(killed.returncode, 0)
        self.assertIn("made", killed.stdout, killed.stderr)
        # Slot 2 has another maker, and slot 3 has no maker. The removal of slots 4 and 5 began, and 5 has no .git link.
        printed = self.assert_removes_only(sandbox, NEXT_SEARCH, "gate-search0", "gate-search1", "gate-search4")
        line, = (line for line in printed.splitlines() if line.startswith("kept "))
        self.assertTrue(line.startswith("kept /build/proof/unit/gate-search5: "), line)
        self.assertIn("no .git entry", line)

    def test_a_checkout_in_use_or_with_work_stays_with_one_line(self) -> None:
        sandbox = self.make_sandbox()
        _ = self.run_script(sandbox, KEEP_CASES)
        printed = self.assert_removes_only(sandbox, END, "gate-search0", "gate-search1")
        unheld = "no ref that stays holds its commit"
        reasons = {2: "a process works in the checkout", 3: "a process holds the checkout lock",
                   4: "git worktree remove: ", 5: unheld, 6: "no Git record of ", 9: ".cargo-lock held", 10: unheld,
                   11: unheld, 12: "no Git record of ", 13: "no Git record of ",
                   14: "its Git lock has another purpose: another purpose", 15: unheld,
                   16: "ignored files that only the worktree holds: saved-notes"}
        lines = [line for line in printed.splitlines() if line.startswith("kept ")]
        self.assertEqual(len(lines), len(reasons), printed)
        for slot, reason in reasons.items():
            line, = (line for line in lines if line.startswith(f"kept /build/proof/unit/gate-search{slot}: "))
            self.assertIn(reason, line)


if __name__ == "__main__":
    _ = unittest.main()
