"""Prove in bubblewrap which checkouts the end of a group search removes."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, RemovalSandbox, inventory


COMMON = """
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

sys.path.insert(0, sys.argv[1])
from scripts.production import merge_checkpoint, search_checkouts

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


def build(path):
    (path / "target/debug").mkdir(parents=True)
    (path / "target/debug/artifact").write_text(path.name)
    return path


def make(name, mark="own-mark"):
    search_checkouts.make_checkout(unit / name, source, mark, "main")
    return build(unit / name)


def commit(path):
    git(path, "commit", "-q", "--allow-empty", "-m", f"Work in {path.name}")


def merge(path, *refs):
    for ref in refs:
        git(path, "merge", "-q", "--no-ff", "-m", "Merge group row", ref)
    return path


def rows():
    return frozenset(git(source, "rev-parse", *ROWS).split())


def end(*names):
    search_checkouts.end_checkouts([unit / name for name in names], source, "own-mark", rows(), wait=True)


def group_search():
    # Each call gives a new run of the search of one group.
    checkout = home / "worktrees/proof/unit/gate"
    batch = SimpleNamespace(production=SimpleNamespace(checkout=checkout, showrunner=SimpleNamespace(checkout=source)))
    members = [SimpleNamespace(row=SimpleNamespace(commit=commit)) for commit in rows()]
    return merge_checkpoint._search_folders(batch, SimpleNamespace(members=members))


def use(folders):
    # Use the shared checkout and two test folders, as the runs of a search do.
    tip, log = git(source, "rev-parse", "main"), home / "search.log"
    folders.checkout(folders.shared, tip)
    merge(build(folders.shared), *ROWS[:2])
    with folders.folder(tip, log) as first, folders.folder(tip, log) as second:
        build(first)
        build(second)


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


KILLED_RUN = COMMON + """
search = group_search()
use(search.__enter__())
(unit / "gate-search4").mkdir()
os._exit(0)
"""


THIS_RUN = COMMON + """
with group_search() as folders:
    use(folders)
    made = [unit / f"gate-search{slot}" for slot in (3, 5, 6)]
    assert folders.made == made, folders.made
    assert all((path / "target/debug/artifact").exists() for path in made)
assert not any(map(os.path.lexists, made))
"""


FAULT_RUN = COMMON + """
try:
    with group_search() as folders:
        use(folders)
        raise RuntimeError("a fault")
except RuntimeError as error:
    assert str(error) == "a fault"
assert len(folders.made) == 3 and not any(map(os.path.lexists, folders.made)), folders.made
"""


NAME_CASES = COMMON + """
# All checkouts have the mark of this run. The end gets only the path of the first one.
for name in ("elsewhere", "gate-search0", "gate-search1", "elsewhere-2"):
    make(name)
"""


NAME_END = COMMON + """
from unittest import mock
from scripts.worktree import finished_worktrees, worktrees

# A worktree move that does not end keeps the checkout.
with worktrees.move_lock(), mock.patch.object(finished_worktrees, "wait_for_move", return_value=False):
    end("elsewhere")
assert (unit / "elsewhere/target/debug/artifact").exists()
end("elsewhere")
"""


NOT_OWN_CASES = COMMON + """
make("own")
(unit / "link").symlink_to(make("link-target"))
(unit / "broken-link").symlink_to("no-such-folder")
make("other-run", mark="other-mark")
git(source, "worktree", "remove", "--force", "--force", str(make("replaced")))
make("replaced", mark="other-mark")
git(source, "worktree", "add", "-q", "--detach", str(unit / "no-mark"), "main")
git(source, "worktree", "unlock", str(make("mark-removed")))
other = home / "other"
git(home, "init", "-q", "--initial-branch=main", str(other))
commit(other)
git(other, "worktree", "add", "-q", "--detach", "--lock", "--reason", "own-mark", str(unit / "other-repository"), "main")
(record(make("moved")) / "gitdir").write_text(f"{unit}/new-place/.git\\n")
(make("no-git-link") / ".git").unlink()
make("mark-changed")
"""


NOT_OWN_END = COMMON + """
from unittest import mock

own_record = search_checkouts.own_record


def change_mark_after_read(path, *arguments):
    found = own_record(path, *arguments)
    if path.name == "mark-changed":
        (found / "locked").write_text("other-mark")
    return found


with mock.patch.object(search_checkouts, "own_record", change_mark_after_read):
    end("mark-changed")
end("absent", "link", "broken-link", "other-run", "replaced", "no-mark", "mark-removed", "other-repository", "moved",
    "no-git-link", "own")
"""


KEEP_CASES = COMMON + """
make("clean")
(merge(make("merged"), *ROWS[:2]) / "tracked").write_text("a test changed this")
make("process")
make("locked")
(make("untracked") / "untracked").write_text("keep this work")
commit(merge(make("commit"), ROWS[0]))
(make("cargo") / "target/debug/.cargo-lock").touch()
merge(make("other-merge"), "refs/heads/not-a-row")
merge(make("lost-row"), ROWS[2])
(make("ignored") / "saved-notes").write_text("no tool makes this again")
"""


KEEP_END = COMMON + """
import fcntl

names = ("process", "locked", "untracked", "commit", "cargo", "other-merge", "lost-row", "ignored")
with subprocess.Popen([sys.executable, "-c", "print('ready', flush=True); input()"], cwd=unit / "process",
                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
    assert process.stdout.readline() == "ready\\n"
    with open(unit / "locked.lock", "a") as busy, open(unit / "cargo/target/debug/.cargo-lock", "a") as cargo:
        fcntl.flock(busy, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(cargo, fcntl.LOCK_EX | fcntl.LOCK_NB)
        end(*names, "clean", "merged")
    process.communicate("\\n")
for name in names:
    assert (record(unit / name) / "locked").read_text().strip() == "own-mark", name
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

    def assert_kept(self, printed: str, reasons: dict[str, str]) -> None:
        """Each checkout that stays has one line with its reason, and no other path has a line."""
        lines = [line for line in printed.splitlines() if line.startswith("kept ")]
        self.assertEqual(len(lines), len(reasons), printed)
        for name, reason in reasons.items():
            line, = (line for line in lines if line.startswith(f"kept /build/proof/unit/{name}: "))
            self.assertIn(reason, line)

    def test_a_search_removes_only_the_folders_that_this_run_made(self) -> None:
        sandbox = self.make_sandbox()
        # Another run of the same group made slots 0 to 2 and was killed. Slot 4 is a folder of no search.
        _ = self.run_script(sandbox, KILLED_RUN)
        unit = sandbox.host_path(sandbox.build / "proof/unit")
        self.assertTrue(all((unit / f"gate-search{slot}/target/debug/artifact").exists() for slot in range(3)))
        for script in (THIS_RUN, FAULT_RUN):
            with self.subTest(script=script):
                before = inventory(unit)
                printed = self.run_script(sandbox, script)
                self.assertEqual(inventory(unit), before, printed)
                self.assert_kept(printed, {})

    def test_a_search_removes_the_exact_paths_that_it_made_and_not_a_name_pattern(self) -> None:
        sandbox = self.make_sandbox()
        _ = self.run_script(sandbox, NAME_CASES)
        printed = self.assert_removes_only(sandbox, NAME_END, "elsewhere")
        self.assert_kept(printed, {"elsewhere": "another worktree move is in progress"})

    def test_a_search_removes_nothing_at_an_absent_path_at_a_link_or_at_a_path_that_is_not_its_own(self) -> None:
        sandbox = self.make_sandbox()
        _ = self.run_script(sandbox, NOT_OWN_CASES)
        printed = self.assert_removes_only(sandbox, NOT_OWN_END, "own")
        # An absent path has no line.
        self.assert_kept(printed, {"link": "the path is a link", "broken-link": "the path is a link",
                                   **dict.fromkeys(("other-run", "replaced", "no-mark", "mark-removed", "mark-changed",
                                                    "other-repository", "moved"),
                                                   "its Git record does not show that this search made it"),
                                   "no-git-link": "no .git entry"})

    def test_a_checkout_in_use_or_with_work_stays_with_one_line(self) -> None:
        sandbox = self.make_sandbox()
        _ = self.run_script(sandbox, KEEP_CASES)
        printed = self.assert_removes_only(sandbox, KEEP_END, "clean", "merged")
        unheld = "no ref that stays holds its commit"
        self.assert_kept(printed, {
            "process": "a process works in the checkout", "locked": "a process holds the checkout lock",
            "untracked": "git worktree remove: ", "commit": unheld, "cargo": ".cargo-lock held", "other-merge": unheld,
            "lost-row": unheld, "ignored": "ignored files that only the worktree holds: saved-notes"})


if __name__ == "__main__":
    _ = unittest.main()
