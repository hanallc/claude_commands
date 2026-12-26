"""Prove that the unused-folder sweep removes only ended session folders and old clone targets (List 2828)."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Generator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import final, override
from unittest import mock

from scripts.lib import build_folder_lock, build_folders, cargo_output, copy_record, finished_output, removal_guard, scratch, session_folder
from scripts.lib.python_startup import sitecustomize as startup
from scripts.lib.removal_bwrap_test_support import HOLD, LINUX_CHECKOUT, RemovalSandbox, set_removal_mode
from scripts.lint import scratch_references, session_sweep, sweep, tmp_sweep
from scripts.lint.test_removal_bwrap import CANARY
from scripts.lint.test_sweep_finished import output
from scripts.lint.test_scratch_references import PRIVATE_DOCS, configure_folder_references
from scripts.mac_test import floor_claims

LOCK = """
import fcntl
import sys

held = open(sys.argv[1], "a")
fcntl.flock(held, fcntl.LOCK_EX)
print("ready", flush=True)
_ = sys.stdin.read()
"""

SESSION_PROOF = """
import json
import os
from pathlib import Path
import subprocess
import sys
import time

checkout, tools, hold, lock, records = sys.argv[1:]
sys.path.insert(0, checkout)
from scripts.lib.removal_approval import RemovalKind
from scripts.lib.removal_bwrap_test_support import check_kept_without_approval

# The sweep cannot read the fd folder of one process of this user, as it cannot read pid 1 on natedev.
DENY = '''
import errno
import os
import runpy
import sys

denied = f"/proc/{sys.argv.pop(1)}/fd"
scandir = os.scandir


def read(path=".", *arguments):
    if not isinstance(path, int) and os.fspath(path) == denied:
        raise PermissionError(errno.EACCES, "the fixture denies access to the fd folder")
    return scandir(path, *arguments)


os.scandir = read
sys.argv = sys.argv[1:]
""" + PRIVATE_DOCS + """
runpy.run_path(sys.argv[0], run_name="__main__")
'''
os.environ["PATH"] = tools + ":" + os.environ["PATH"]
os.environ.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Proof",
                   "GIT_AUTHOR_EMAIL": "proof@example.invalid", "GIT_COMMITTER_NAME": "Proof",
                   "GIT_COMMITTER_EMAIL": "proof@example.invalid"})
home = Path.home()
root = Path("/session")
holds = root / ".holds"
holds.mkdir(parents=True)
(home / "keep.txt").write_text("keep this content\\n")
old = time.time() - 30 * 86400
member = "22222222-2222-4222-8222-222222222222"


def git(path, *arguments):
    subprocess.run(["git", "-C", str(path), *arguments], check=True, capture_output=True, text=True)


def record(folder, owner=None, *, recent=False):
    session = f"0000{folder}"
    path = holds / f"{folder}.json"
    path.write_text(json.dumps({"owner": owner or session, "session_id": session}))
    if not recent:
        os.utime(path, (old, old))


def clone(folder, parts=("clone",)):
    origin = home / "origins" / f"{folder}.git"
    origin.parent.mkdir(exist_ok=True)
    git(home, "init", "-q", "--bare", "--initial-branch=main", str(origin))
    path = root.joinpath(folder, *parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    git(home, "clone", "-q", str(origin), str(path))
    (path / "Cargo.toml").write_text("[package]\\nname = 'proof'\\n")
    (path / ".gitignore").write_text("target\\n")
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "Start")
    git(path, "push", "-q", "origin", "HEAD:main")
    target = path / "target"
    (target / "debug").mkdir(parents=True)
    (target / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\\n")
    (target / "debug/output").write_text("keep this content\\n")
    for entry in [target, *target.rglob("*")]:
        os.utime(entry, (old, old), follow_symlinks=False)
    return path


# Rule A control: an ended folder with a clone two levels down and a link out of the folder.
ended = clone("ended", ("work", "clone"))
(root / "ended/escape").symlink_to(home / "keep.txt")
record("ended")
for folder, owner, recent in (("live", None, False), ("busy", None, False), ("unpushed", None, False),
                              ("recent", None, True), ("member", member, False), ("new", member, False),
                              ("building", member, False)):
    clone(folder)
    record(folder, owner, recent=recent)
git(root / "unpushed/clone", "commit", "-q", "--allow-empty", "-m", "Work not on a remote")
os.utime(root / "new/clone/target/debug/output", (time.time() + 86400, time.time() + 86400))
clone("norecord")
git(home, "init", "-q", "--bare", str(root / "bare/store.git"))
record("bare")
(root / "building/clone/target/debug/.cargo-lock").touch()
# A worker folder whose staff publication failed keeps its launch id as owner; the staff row has it as current session.
launched = "55555555-5555-4555-8555-555555555555"
clone("launched")
(holds / "launched.json").write_text(json.dumps({"owner": launched, "session_id": launched}))
os.utime(holds / "launched.json", (old, old))
staff_path = home / "staff.json"
rows = json.loads(staff_path.read_text())
next(row for row in rows["rows"] if row["id"] == member)["current_session"] = launched
staff_path.write_text(json.dumps(rows))
if records == "order":
    from scripts.lib import build_copies, build_folders

    source = home / "rust/proof"
    commit = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    with build_copies.take_copy(source, commit, showrunner="proof", unit="unit", work="sweep", purpose="test",
                                selection=build_copies.ExactCopyRequest(7)) as copy:
        # A folder with this name makes the removal look for Git borrowers of the copy.
        (copy.path / "objects").mkdir()
        used = (copy.path / build_folders.COPY_USE_STAMP, copy.path / "target")
    for path in used:
        os.utime(path, (old, old))
holders = []
for script, path in ((lock, holds / "live.lock"), (hold, root / "busy/clone"),
                     (lock, root / "building/clone/target/debug/.cargo-lock")):
    child = subprocess.Popen([sys.executable, "-c", script, str(path)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert child.stdout.readline() == "ready\\n"
    holders.append(child)
unreadable = subprocess.Popen([sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.read()"],
                              cwd="/", stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
assert unreadable.stdout.readline() == "ready\\n"
holders.append(unreadable)
python = str(Path(checkout) / "scripts/lib/py")


def run(*arguments):
    return subprocess.run([python, *arguments], capture_output=True, text=True)


# Print each step of the session and copy removal, and tell whether the published list names the folder before it goes.
ORDER = '''
import sys
from pathlib import Path

sys.path.insert(0, sys.argv.pop(1))
from scripts.lib import finished_output, removal_guard, scratch
from scripts.lint import session_sweep


def announce(module, name):
    call = getattr(module, name)

    def announced(*arguments, **options):
        listed = ""
        if name == "remove_ended_folder":
            lists = (Path.home() / removal_guard.LIST_DIRECTORY).glob("*.jsonl")
            newest = max(lists, key=lambda path: path.stat().st_mtime_ns)
            listed = " listed" if str(arguments[0]) in newest.read_text() else " not listed"
        print(f"order: {name}{listed}", flush=True)
        return call(*arguments, **options)

    setattr(module, name, announced)


announce(removal_guard, "remove_list")
announce(session_sweep, "session_rows")
announce(session_sweep, "remove_ended_folder")
announce(finished_output, "remove_finished_numbered_copy")
announce(scratch, "_walk_repositories")
'''


def sweep():
    if records == "order":
        return run("-c", ORDER + DENY, checkout, str(unreadable.pid), str(Path(checkout) / "scripts/lint/sweep.py"),
                   "--unused-folders")
    return run("-c", DENY, str(unreadable.pid), str(Path(checkout) / "scripts/lint/sweep.py"), "--unused-folders")


if records in ("proved", "approved"):
    # Three report runs, then the proof record that names their removal lists.
    runs = [sweep() for _ in range(3)]
    lists = [line.removeprefix("removal list: ") for found in runs for line in found.stdout.splitlines()
             if line.startswith("removal list: ")]
    prove = run(str(Path(checkout) / "scripts/lint/sweep.py"), "prove", "session", *lists)
    assert prove.returncode == 0, [found.stdout + found.stderr for found in (*runs, prove)]
if records == "approved":
    check_kept_without_approval(RemovalKind.SESSION, sweep, root)
result = sweep()
for child in holders:
    child.stdin.close()
    child.wait(timeout=10)
print(result.stdout, end="")
print(result.stderr, end="", file=sys.stderr)
raise SystemExit(result.returncode)
"""

REASON = session_sweep.SessionKeepReason
KEPT_FOLDERS = (("live", REASON.FOLDER_HELD.value), ("busy", REASON.IN_USE.value), ("unpushed", REASON.GIT_WORK.value),
                ("recent", REASON.RECENT_RECORD.value), ("member", REASON.STAFF_OWNER.value),
                ("launched", REASON.STAFF_OWNER.value), ("norecord", REASON.NO_RECORD.value),
                ("bare", REASON.GIT_WORK.value))
KEPT_TARGETS = (("busy", REASON.IN_USE.value), ("new", session_sweep.RECENT), ("building", REASON.IN_USE.value))
LISTED_TARGETS = ("live", "unpushed", "recent", "member", "norecord", "launched")
ENDED = Path("/session/ended")


def target(folder: str) -> Path:
    return Path("/session") / folder / "clone/target"


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class SessionSweepProofTests(unittest.TestCase):
    """Rule A removes an ended folder whole; rule B removes only old clone targets elsewhere."""

    def sweep(self, mode: str, records: str) -> tuple[RemovalSandbox, str]:
        """Run the sweep in the sandbox. With "approved", one run without the approval comes first and removes nothing.

        With "order", the sweep prints its steps, and the build root has a finished output and an idle copy.
        """
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-session-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        configure_folder_references(sandbox)
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), mode)
        if records == "order":
            for rule in (session_sweep.SESSION_RULE, sweep.IDLE_COPY_RULE):
                sandbox.write_proof(rule.record)
            sandbox.host_path(sandbox.home / "worktrees/proof/unit").mkdir(parents=True)
            _ = output(sandbox.host_path(Path("/build")), "gone")
        outside = sandbox.outside.read_bytes()
        git = shutil.which("git")
        assert git is not None
        result = sandbox.python("-c", SESSION_PROOF, str(LINUX_CHECKOUT), str(Path(git).parent), HOLD, LOCK, records)
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        self.assertNotIn("kept every session folder", printed)
        for folder, reason in KEPT_FOLDERS:
            self.assertIn(f"kept /session/{folder}: {reason}", printed)
        for folder, reason in KEPT_TARGETS:
            self.assertRegex(printed, f"kept {target(folder)}: .*{reason}")
            self.assertEqual((sandbox.host_path(target(folder)) / "debug/output").read_text(), CANARY, printed)
        self.assertIn(f"kept for a manual removal list: {ENDED} (sweep, {session_sweep.ENDED_REASON})", printed)
        for folder in LISTED_TARGETS:
            self.assertIn(f"kept for a manual removal list: {target(folder)} (sweep, {session_sweep.TARGET_REASON})",
                          printed)
        self.assertNotIn(f"{target('ended')} (sweep,", printed)
        self.assertEqual(sandbox.host_path(sandbox.home / "keep.txt").read_text(), CANARY)
        self.assertTrue((sandbox.host_path(Path("/session/bare/store.git")) / "HEAD").is_file())
        self.assertEqual(sandbox.outside.read_bytes(), outside)
        for folder in ("live", "unpushed", "recent", "member", "norecord"):
            self.assertTrue((sandbox.host_path(target(folder)).parent / "Cargo.toml").is_file(), printed)
        return sandbox, printed

    def assert_nothing_removed(self, sandbox: RemovalSandbox, printed: str) -> None:
        self.assertNotIn("removed ended session folder", printed)
        self.assertNotIn("removed session clone target", printed)
        self.assertTrue((sandbox.host_path(ENDED) / "work/clone/target/debug/output").is_file())
        for folder in LISTED_TARGETS:
            self.assertEqual((sandbox.host_path(target(folder)) / "debug/output").read_text(), CANARY)

    def test_report_mode_lists_and_removes_nothing(self) -> None:
        self.assert_nothing_removed(*self.sweep("report", "proved"))

    def test_remove_mode_lists_only_without_the_proof_record(self) -> None:
        sandbox, printed = self.sweep("remove", "unproved")
        self.assertIn("session sweep: report only. The session proof record is missing or invalid.", printed)
        self.assert_nothing_removed(sandbox, printed)

    def test_remove_mode_removes_the_ended_folder_and_old_targets_with_the_proof_record(self) -> None:
        sandbox, printed = self.sweep("remove", "approved")
        self.assertNotIn("session proof record is missing", printed)
        self.assertIn(f"removed ended session folder {str(ENDED)!r}", printed)
        self.assertFalse(sandbox.host_path(ENDED).exists())
        for folder in LISTED_TARGETS:
            self.assertIn(f"removed session clone target {str(target(folder))!r}", printed)
            self.assertFalse(sandbox.host_path(target(folder)).exists())
        self.assertEqual(printed.count("removed "), 1 + len(LISTED_TARGETS), printed)

    def test_one_search_serves_the_session_judgment_and_the_removals_after_it(self) -> None:
        sandbox, printed = self.sweep("remove", "order")
        steps = [line.removeprefix("order: ") for line in printed.splitlines() if line.startswith("order: ")]
        self.assertEqual(steps, ["remove_list", "session_rows", "_walk_repositories", "remove_ended_folder listed",
                                 "remove_finished_numbered_copy"], printed)
        for path in (Path("/build/proof/unit/gone"), ENDED, Path("/build/proof/unit/7")):
            self.assertFalse(sandbox.host_path(path).exists(), printed)
        folder = sandbox.host_path(sandbox.home / removal_guard.LIST_DIRECTORY)
        self.assertIn(json.dumps(str(ENDED)), (folder / (folder / sweep.FULL_SWEEP_REPORT).read_text().strip()).read_text())


@final
class EndedFolderTests(unittest.TestCase):
    root: Path = Path()
    folder: Path = Path()
    cutoff: float = 0.0
    owners: session_sweep.SessionOwners = session_sweep.SessionOwners(frozenset(), None)
    uses: tmp_sweep.ProcessUsesKnown = tmp_sweep.ProcessUsesKnown([])

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="session-rules-"))).resolve()
        self.folder = self.root / "ended"
        self.folder.mkdir()
        self.cutoff = time.time()
        home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="session-home-"))).resolve()
        (home / "rust/hanadocs/issues").mkdir(parents=True)
        (home / "state/owner/list").mkdir(parents=True)
        (home / "docs").mkdir()
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(home), "SHOWRUNNER_STATE_DIR": str(home / "state"),
            "UNIT_QUEUE_STATE_DIR": str(home / "queues"), "CLAUDE_CONFIG_DIR": str(home / ".claude")}))
        _ = self.enterContext(mock.patch.object(scratch_references, "DOCS", home / "docs"))
        _ = self.enterContext(mock.patch.object(scratch_references, "repositories", return_value=()))
        self.enterContext(mock.patch.dict(scratch_references.read_files, clear=True))
        self.enterContext(mock.patch.dict(scratch_references.live_files, clear=True))
        self.enterContext(mock.patch.dict(scratch_references.main_trees, clear=True))
        _ = self.enterContext(mock.patch.object(session_sweep.SessionOwners, "keep", return_value=None))
        self.enterContext(mock.patch.dict(os.environ, {
            session_folder.ROOT_ENV: str(self.root), session_folder.FORMER_ROOT_ENV: str(self.root / "former")}))

    def write(self, name: str, text: str = CANARY) -> Path:
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(text)
        return path

    def git(self, *arguments: str) -> None:
        _ = subprocess.run(["git", "-C", str(self.folder), "-c", "user.name=test", "-c", "user.email=test@test",
                            *arguments], check=True, capture_output=True,
                           env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})

    def saved_repo(self) -> None:
        self.git("init", "-q", "--initial-branch=main")
        _ = self.write("tracked")
        _ = self.write(".gitignore", "ignored\ncache/\n")
        self.git("add", ".")
        self.git("commit", "-qm", "saved")
        self.git("remote", "add", "origin", "https://example.invalid/repo.git")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def ended(self) -> str | int:
        return session_sweep.ended_folder(self.folder, self.owners, self.uses, self.cutoff)

    def assert_kept(self, reason: session_sweep.SessionKeepReason, path: Path) -> None:
        self.assertEqual(self.ended(), f"{reason.value} ({path})")

    def remove(self) -> session_sweep.Removed | str:
        guard = removal_guard.read_session_root(self.root, mount_reader=lambda: (Path("/"),))
        with (mock.patch.object(session_sweep, "removal_guard_for", return_value=guard),
              mock.patch.object(session_sweep.SessionOwners, "read", return_value=self.owners),
              mock.patch.object(finished_output, "live_use", return_value="")):
            return session_sweep.remove_ended_folder(self.folder, self.cutoff)

    def test_loose_file_at_depth_three_keeps_the_folder(self) -> None:
        path = self.write("one/two/three/file")
        self.assert_kept(REASON.LOOSE_FILE, path)

    def test_ignored_file_keeps_a_saved_repository(self) -> None:
        self.saved_repo()
        path = self.write("ignored")
        self.assert_kept(REASON.LOOSE_FILE, path)

    def test_folder_stays_while_another_session_folder_borrows_its_objects(self) -> None:
        self.saved_repo()
        borrower = self.root / "other/deep/clone"
        borrower.parent.mkdir(parents=True)
        self.git("clone", "--shared", "-q", str(self.folder), str(borrower))
        reason = f"borrowed: {borrower} still uses its git objects"
        self.assertEqual(self.ended(), reason)
        self.assertEqual(self.remove(), reason)
        self.assertTrue((self.folder / "tracked").is_file())

    def test_removal_keeps_the_target_of_a_link_outside_the_folder(self) -> None:
        outside = self.root / "keep.txt"
        _ = outside.write_text(CANARY)
        (self.folder / "link").symlink_to(outside)
        self.assertIsInstance(self.ended(), int)
        self.assertIsInstance(self.remove(), session_sweep.Removed)
        self.assertFalse(self.folder.exists())
        self.assertEqual(outside.read_text(), CANARY)

    def test_link_to_an_inaccessible_directory_does_not_keep_the_folder(self) -> None:
        outside = self.root / "outside"
        destination = outside / "directory"
        destination.mkdir(parents=True)
        (self.folder / "link").symlink_to(destination, target_is_directory=True)
        self.addCleanup(outside.chmod, 0o700)
        outside.chmod(0)
        self.assertIsInstance(self.ended(), int)
        self.assertIsInstance(self.remove(), session_sweep.Removed)
        outside.chmod(0o700)
        self.assertTrue(destination.is_dir())

    def test_unsigned_cache_tag_keeps_the_folder(self) -> None:
        path = self.write("cache/CACHEDIR.TAG", "A tag without a signature\n")
        self.assert_kept(REASON.LOOSE_FILE, path)

    def test_dirty_tracked_file_keeps_the_folder(self) -> None:
        self.saved_repo()
        _ = self.write("tracked", "local edit\n")
        self.assert_kept(REASON.GIT_WORK, self.folder)

    def test_git_link_keeps_the_folder(self) -> None:
        (self.folder / ".git").symlink_to(self.root / "missing")
        self.assert_kept(REASON.GIT_WORK, self.folder)

    def test_bare_repository_in_a_signed_cache_keeps_the_folder(self) -> None:
        _ = self.write("cache/CACHEDIR.TAG", scratch.CACHE_TAG_SIGNATURE)
        repo = self.folder / "cache/store.git"
        self.git("init", "--bare", "-q", str(repo))
        self.assertEqual(self.ended(), f"{REASON.GIT_WORK.value} (a bare repository at {repo})")
        (repo / ".git").symlink_to(self.root / "missing")
        self.assert_kept(REASON.GIT_WORK, repo)

    def test_signed_git_directory_keeps_notes(self) -> None:
        self.saved_repo()
        tag = self.write(".git/CACHEDIR.TAG", scratch.CACHE_TAG_SIGNATURE)
        notes = self.write(".git/notes.txt")
        self.assertIn(self.ended(), [f"{REASON.LOOSE_FILE.value} ({path})" for path in (tag, notes)])

    def test_signed_cache_does_not_exempt_repository_files(self) -> None:
        self.saved_repo()
        cache = self.root / "cache"
        cache.mkdir()
        repo = self.folder.rename(cache / "repo")
        self.folder = cache
        _ = self.write("CACHEDIR.TAG", scratch.CACHE_TAG_SIGNATURE)
        notes = self.write("repo/.git/notes.txt")
        self.assert_kept(REASON.LOOSE_FILE, notes)
        notes.unlink()
        self.assert_kept(REASON.LOOSE_FILE, self.write("repo/ignored"))
        self.git("-C", str(repo), "checkout", "-qb", "work")
        self.git("-C", str(repo), "commit", "-qm", "local work", "--allow-empty")
        self.git("-C", str(repo), "checkout", "-q", "main")
        self.assert_kept(REASON.GIT_WORK, repo)

    def test_git_notes_keep_a_saved_repository(self) -> None:
        self.saved_repo()
        self.assert_kept(REASON.LOOSE_FILE, self.write(".git/notes.txt"))

    def test_custom_hook_keeps_a_saved_repository(self) -> None:
        self.saved_repo()
        self.assert_kept(REASON.LOOSE_FILE, self.write(".git/hooks/pre-commit"))

    def test_git_file_uses_the_same_metadata_list_in_its_git_directory(self) -> None:
        work = self.folder / "work"
        work.mkdir()
        git_dir = self.folder / "git-store"
        self.git("-C", str(work), "init", "-q", "--separate-git-dir", str(git_dir))
        self.assertIsInstance(self.ended(), int)
        self.assert_kept(REASON.LOOSE_FILE, self.write("git-store/notes.txt"))

    def unreferenced_commit(self) -> str:
        return tmp_sweep.checked_git(self.folder, "-c", "user.name=test", "-c", "user.email=test@test",
                                     "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "work").strip()

    def test_stash_keeps_the_folder(self) -> None:
        self.saved_repo()
        self.git("update-ref", "refs/stash", self.unreferenced_commit())
        self.assert_kept(REASON.GIT_WORK, self.folder)

    def test_detached_head_keeps_the_folder(self) -> None:
        self.saved_repo()
        self.git("-c", "core.logAllRefUpdates=false", "checkout", "-q", "--detach", self.unreferenced_commit())
        self.assert_kept(REASON.GIT_WORK, self.folder)

    def test_commit_only_on_another_remote_branch_keeps_the_folder(self) -> None:
        self.saved_repo()
        self.git("checkout", "-q", "--detach")
        self.git("commit", "-qm", "other branch", "--allow-empty")
        self.git("update-ref", "refs/remotes/origin/work", "HEAD")
        self.git("update-ref", "refs/remotes/origin/master", "HEAD")
        self.assert_kept(REASON.GIT_WORK, self.folder)

    def test_commit_only_on_a_tag_keeps_the_folder(self) -> None:
        self.saved_repo()
        self.git("checkout", "-q", "--detach")
        self.git("commit", "-qm", "tagged work", "--allow-empty")
        self.git("tag", "-am", "own tag", "release")
        self.git("checkout", "-q", "main")
        self.assert_kept(REASON.GIT_WORK, self.folder)

    def test_commit_only_on_a_local_branch_keeps_the_folder(self) -> None:
        self.saved_repo()
        self.git("checkout", "-qb", "work")
        self.git("commit", "-qm", "local work", "--allow-empty")
        self.git("checkout", "-q", "main")
        self.assert_kept(REASON.GIT_WORK, self.folder)

    def test_unreadable_folder_stays(self) -> None:
        (self.folder / "unreadable").mkdir()
        real_open = os.open

        def open_directory(path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            if path == "unreadable":
                raise PermissionError("unreadable")
            return real_open(path, flags, mode, dir_fd=dir_fd)

        with mock.patch.object(os, "open", side_effect=open_directory):
            self.assertEqual(self.ended(), tmp_sweep.UNREADABLE)

    def test_a_unit_note_keeps_the_recorded_session_at_removal(self) -> None:
        session = "12345678-abcd-4444-8888-123456789abc"
        record = session_folder.record_path(self.folder)
        record.parent.mkdir(exist_ok=True)
        _ = record.write_text(json.dumps({"owner": session, "session_id": session}))
        note = self.root / "example/unit/handoff.md"
        note.parent.mkdir(parents=True)
        _ = note.write_text(f"/{session}/trace")
        self.assertIn(str(note), str(self.remove()))

    def test_named_folder_and_clone_targets(self) -> None:
        note = Path.home() / "rust/hanadocs/note.md"
        _ = note.write_text(f"{self.folder}/work/log")
        with self.subTest(rule="whole folder"):
            self.assertIn(str(note), str(self.remove()))
        for clone in ("named", "sibling"):
            _ = self.write(f"{clone}/.git/HEAD")
            _ = self.write(f"{clone}/Cargo.toml")
            _ = self.write(f"{clone}/target/CACHEDIR.TAG", scratch.CACHE_TAG_SIGNATURE)
        named = self.folder / "named/target"
        sibling = self.folder / "sibling/target"
        _ = note.write_text(f"{named}/debug/output {sibling.parent}/work/log")
        with (mock.patch.object(session_sweep.SessionOwners, "read", return_value=self.owners),
              mock.patch.object(finished_output, "user_process_uses", return_value=self.uses),
              redirect_stdout(io.StringIO())):
            rows = session_sweep.session_rows(removal_guard.ListMode.PRINT_ONLY, time.time() + 60)
        self.assertEqual([row.path for row in rows.targets], [sibling])

    def test_a_folder_of_empty_folders_can_go(self) -> None:
        (self.folder / "one/two/three").mkdir(parents=True)
        self.assertEqual(self.ended(), 0)

    def test_a_signed_cache_and_its_ignored_files_can_go(self) -> None:
        self.saved_repo()
        _ = self.write("cache/CACHEDIR.TAG", scratch.CACHE_TAG_SIGNATURE + "\nThe cache tag\n")
        _ = self.write("cache/objects/output")
        self.assertIsInstance(self.ended(), int)

    def test_the_lock_of_the_direct_tests_goes_with_the_folder_after_the_test(self) -> None:
        lock_folder = self.folder / "direct-test"
        with mock.patch.object(startup, "_agent_command", return_value=None):
            held = startup._claim_direct_test(str(lock_folder))  # pyright: ignore[reportPrivateUsage]
        try:
            uses = finished_output.user_process_uses(str(self.root) + os.sep)
            assert isinstance(uses, tmp_sweep.ProcessUsesKnown), uses
            self.uses = uses
            # The cleanup is another process than the test.
            with mock.patch.object(os, "getpid", return_value=1):
                self.assertIn(REASON.IN_USE.value, str(self.ended()))
        finally:
            os.close(held)
        self.uses = tmp_sweep.ProcessUsesKnown([])
        self.assertIsInstance(self.ended(), int)
        self.assertIsInstance(self.remove(), session_sweep.Removed)
        self.assertFalse(self.folder.exists())

    def test_two_clones_that_only_name_each_other_keep_the_session(self) -> None:
        first, second = self.folder / "first", self.folder / "second"
        self.git("init", "-q", "--initial-branch=main", str(first))
        self.git("-C", str(first), "commit", "-qm", "only in session", "--allow-empty")
        self.git("clone", "-q", str(first), str(second))
        self.git("-C", str(first), "remote", "add", "origin", str(second))
        self.assertIn(self.ended(), [f"{REASON.GIT_WORK.value} ({repo})" for repo in (first, second)])

    def test_a_clean_repo_with_all_commits_on_origin_main_can_go(self) -> None:
        self.saved_repo()
        self.assertIsInstance(self.ended(), int)

    @contextmanager
    def held_copy(self) -> Generator[Path]:
        """Make a saved clone in a folder of the copy tool, and hold its lock."""
        with build_folders.leased_build_folder(build_folders.UniqueBuildFolder(
                "clone-owner.", build_folders.ExplicitBuildParent(self.folder))) as copy:
            for arguments in (("init", "-q", "--initial-branch=main"), ("commit", "-qm", "saved", "--allow-empty"),
                              ("remote", "add", "origin", "https://example.invalid/repo.git"),
                              ("update-ref", "refs/remotes/origin/main", "HEAD")):
                self.git("-C", str(copy), *arguments)
            yield copy

    def assert_copy_files_keep(self, copy: Path) -> None:
        files = copy.with_name(copy.name + ".lock"), build_folders.lease_path(copy)
        kept = [f"{REASON.LOOSE_FILE.value} ({path})" for path in files]
        self.assertIn(self.ended(), kept)
        self.assertIn(self.remove(), kept)
        self.assertTrue(all(path.is_file() for path in files))

    def test_the_lock_and_lease_files_of_a_free_saved_copy_go_with_the_folder(self) -> None:
        with self.held_copy() as copy:
            pass
        self.assertTrue(build_folders.lease_path(copy).is_file())
        self.assertIsInstance(self.ended(), int)
        self.assertIsInstance(self.remove(), session_sweep.Removed)
        self.assertFalse(self.folder.exists())

    def test_a_held_copy_keeps_the_folder(self) -> None:
        with self.held_copy() as copy:
            self.assert_copy_files_keep(copy)

    def test_the_lock_and_lease_files_of_an_unsaved_copy_keep_the_folder(self) -> None:
        with self.held_copy() as copy:
            shutil.rmtree(copy / ".git")
        self.assert_copy_files_keep(copy)

    def test_a_file_that_the_copy_tool_did_not_write_keeps_the_folder(self) -> None:
        with self.held_copy() as copy:
            pass
        lock, lease = copy.with_name(copy.name + ".lock"), build_folders.lease_path(copy)
        other = self.write(copy.name + ".notes")
        self.assert_kept(REASON.LOOSE_FILE, other)
        other.unlink()
        for path in (lock, lease):
            with self.subTest(path=path.suffix):
                saved = path.read_text()
                _ = path.write_text(CANARY)
                self.assert_copy_files_keep(copy)
                _ = path.write_text(saved)
        self.assertIsInstance(self.ended(), int)

    def recorded_copy(self) -> Path:
        """Make a free saved copy with the four record files of the copy tool."""
        with self.held_copy() as copy:
            files = {copy_record.RECORD: json.dumps({"task": "gate:proof", "test_hana_clone": True}),
                     floor_claims.MIRROR_SESSION: "s1\n", floor_claims.MIRROR_MARK: "registered remote mirror\n",
                     floor_claims.MIRROR_RECORD: json.dumps(
                         {"kind": "remote-mirror", "owner": "o", "repo": "hana", "session": "s1"})}
            for name, text in files.items():
                _ = (copy / name).write_text(text)
            _ = (copy / ".git" / scratch.BUSY).write_text("")
            # The copy tool names its record files in the exclude file of the copy.
            _ = (copy / ".git/info/exclude").write_text("".join(f"/{name}\n" for name in files))
        return copy

    def test_the_record_files_of_a_saved_copy_go_with_the_folder(self) -> None:
        _ = self.recorded_copy()
        self.assertIsInstance(self.ended(), int)
        self.assertIsInstance(self.remove(), session_sweep.Removed)
        self.assertFalse(self.folder.exists())

    def test_record_files_that_do_not_agree_keep_the_folder(self) -> None:
        copy = self.recorded_copy()
        for name, text in ((copy_record.RECORD, "{}"), (floor_claims.MIRROR_SESSION, "s2\n"),
                           (floor_claims.MIRROR_MARK, "other\n"), (floor_claims.MIRROR_RECORD, "{}")):
            with self.subTest(name):
                saved = (copy / name).read_text()
                _ = (copy / name).write_text(text)
                for result in (self.ended(), self.remove()):
                    self.assertIsInstance(result, str)
                self.assertTrue((copy / name).is_file())
                _ = (copy / name).write_text(saved)
        self.assertIsInstance(self.ended(), int)

    def test_a_held_or_changed_busy_file_keeps_the_folder(self) -> None:
        busy = self.recorded_copy() / ".git" / scratch.BUSY
        kept = f"{REASON.LOOSE_FILE.value} ({busy})"
        with scratch.busy_locks(busy.parent.parent, create=False) as free:
            self.assertTrue(free)
            self.assertEqual(self.ended(), kept)
            self.assertEqual(self.remove(), kept)
        _ = busy.write_text("1")
        self.assertEqual(self.ended(), kept)
        self.assertEqual(self.remove(), kept)
        self.assertTrue(busy.is_file())

    def test_the_removal_holds_both_locks_from_the_check_of_the_work_to_the_end(self) -> None:
        """A process that gets a lock after the check of the work could add work that the removal then loses."""
        copy = self.recorded_copy()
        states: list[tuple[str, bool]] = []
        check, remove = session_sweep.saved_repo_files, removal_guard.remove_session_folder

        def read_locks() -> None:
            with scratch.busy_locks(copy, create=False) as free:
                states.append((build_folder_lock.probe(copy, copy.parent, lambda: build_folder_lock.NO_WAIT), free))

        def checked_work(repo: Path, folder: Path) -> session_sweep.SavedRepoFiles | tmp_sweep.GitWork:
            read_locks()
            return check(repo, folder)

        def removed(checked: removal_guard.CheckedEntry) -> None:
            read_locks()
            remove(checked)

        with (mock.patch.object(session_sweep, "saved_repo_files", side_effect=checked_work),
              mock.patch.object(removal_guard, "remove_session_folder", side_effect=removed)):
            self.assertIsInstance(self.remove(), session_sweep.Removed)
        self.assertEqual(states, [("held", False)] * 2)

    def test_another_file_in_a_recorded_copy_keeps_the_folder(self) -> None:
        copy = self.recorded_copy()
        with (copy / ".git/info/exclude").open("a") as exclude:
            _ = exclude.write(".direnv/\n")
        path = self.write(f"{copy.name}/.direnv/flake-profile")
        self.assert_kept(REASON.LOOSE_FILE, path)
        self.assertEqual(self.remove(), f"{REASON.LOOSE_FILE.value} ({path})")

    def test_removal_checks_for_a_loose_file_under_the_folder_lock(self) -> None:
        self.assertEqual(self.ended(), 0)
        path = self.write("new-file")
        self.assertEqual(self.remove(), f"{REASON.LOOSE_FILE.value} ({path})")
        self.assertEqual(path.read_text(), CANARY)


class SessionGuardTests(unittest.TestCase):
    def fixture(self) -> tuple[Path, removal_guard.RemovalGuard]:
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="session-guard-"))).resolve()
        return root, removal_guard.read_session_root(root, mount_reader=lambda: (Path("/"),))

    def output(self, root: Path, *parts: str) -> Path:
        path = root.joinpath(*parts)
        (path / "debug").mkdir(parents=True)
        _ = (path / "debug/output").write_text(CANARY)
        return path

    def test_the_guard_removes_a_session_clone_target(self) -> None:
        root, guard = self.fixture()
        path = self.output(root, "ended", "clone", "target")
        with guard.check_session(path, removal_guard.SessionForm.TARGET) as checked:
            removal_guard.remove(checked)
        self.assertFalse(path.exists())
        self.assertTrue((root / "ended/clone").is_dir())

    def test_the_guard_removes_a_whole_session_folder_with_git_clones(self) -> None:
        root, guard = self.fixture()
        folder = self.output(root, "ended", "clone", "target").parent.parent
        (folder / "clone/.git/objects").mkdir(parents=True)
        outside = root.parent / f"{root.name}-keep.txt"
        _ = outside.write_text(CANARY)
        self.addCleanup(outside.unlink)
        (folder / "escape").symlink_to(outside)
        with guard.check_session(folder, removal_guard.SessionForm.FOLDER) as checked:
            removal_guard.remove_session_folder(checked)
        self.assertFalse(folder.exists())
        self.assertEqual(outside.read_text(), CANARY)

    def test_the_guard_refuses_other_shapes_and_owners(self) -> None:
        root, guard = self.fixture()
        for form, parts in ((removal_guard.SessionForm.TARGET, ("ended", "target")),
                            (removal_guard.SessionForm.TARGET, ("ended", "clone", "build")),
                            (removal_guard.SessionForm.TARGET, ("claude-1000", "clone", "target")),
                            (removal_guard.SessionForm.TARGET, ("run", "clone", "target")),
                            (removal_guard.SessionForm.TARGET, ("ended", "a", "b", "c", "d", "target")),
                            (removal_guard.SessionForm.FOLDER, ("claude-1000",)),
                            (removal_guard.SessionForm.FOLDER, ("run",)),
                            (removal_guard.SessionForm.FOLDER, (".holds",)),
                            (removal_guard.SessionForm.FOLDER, ("ended", "clone"))):
            path = self.output(root, *parts)
            with self.subTest(parts=parts), self.assertRaises(removal_guard.Refused):
                with guard.check_session(path, form):
                    pass
            self.assertTrue((path / "debug/output").is_file())

    def test_the_guard_refuses_a_link_in_the_path(self) -> None:
        root, guard = self.fixture()
        real = self.output(root, "real", "clone", "target").parent
        (root / "linked").mkdir()
        (root / "linked/clone").symlink_to(real, target_is_directory=True)
        with self.assertRaises(OSError):
            with guard.check_session(root / "linked/clone/target", removal_guard.SessionForm.TARGET):
                pass
        self.assertTrue((real / "target/debug/output").is_file())

    def test_a_target_removal_refuses_git_metadata(self) -> None:
        root, guard = self.fixture()
        path = self.output(root, "ended", "clone", "target")
        (path / ".git").mkdir()
        with self.assertRaises(OSError):
            with guard.check_session(path, removal_guard.SessionForm.TARGET) as checked:
                removal_guard.remove(checked)
        self.assertTrue((path / "debug/output").is_file())

    def test_a_folder_removal_refuses_a_target_form(self) -> None:
        root, guard = self.fixture()
        path = self.output(root, "ended", "clone", "target")
        with self.assertRaises(removal_guard.Refused):
            with guard.check_session(path, removal_guard.SessionForm.TARGET) as checked:
                removal_guard.remove_session_folder(checked)
        self.assertTrue((path / "debug/output").is_file())

    def test_a_linked_session_root_is_refused(self) -> None:
        root, _ = self.fixture()
        link = root / "link"
        link.symlink_to(root, target_is_directory=True)
        with self.assertRaises(removal_guard.Refused):
            _ = removal_guard.read_session_root(link, mount_reader=lambda: (Path("/"),))


class SessionProofRecordTests(unittest.TestCase):
    def test_a_record_from_the_earlier_session_sweep_prove_counts(self) -> None:
        """The record that session_sweep.py prove wrote before removal_proof.py existed stays valid, with no new prove step."""
        home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="session-proof-"))).resolve()
        with mock.patch.dict(os.environ, {"HOME": str(home), cargo_output.SWEEP_STATE_ENV: str(home / "state")}):
            self.assertFalse(session_sweep.SESSION_RULE.proved())
            # The bytes and the path that session_sweep.record_session_proof wrote at main 7c089b0472.
            record = home / "state" / "session-removal-proof.json"
            record.parent.mkdir(mode=0o700)
            names = sorted(f"sweep-{index:032x}.jsonl" for index in range(3))
            _ = record.write_bytes((json.dumps({"removal_lists": names}) + "\n").encode())
            self.assertEqual(session_sweep.SESSION_RULE.path(), record)
            self.assertTrue(session_sweep.SESSION_RULE.proved())

    def test_the_record_needs_three_different_lists_with_session_rows(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="session-proof-"))).resolve()
        environment = {"HOME": str(home), cargo_output.SWEEP_STATE_ENV: str(home / "state")}
        with mock.patch.dict(os.environ, environment):
            self.prove(home)

    def prove(self, home: Path) -> None:
        folder = home / removal_guard.LIST_DIRECTORY
        folder.mkdir(parents=True)
        lists = [folder / f"sweep-{index:032x}.jsonl" for index in range(3)]
        for path in lists:
            row = removal_guard.ListedEntry(removal_guard.Tool.BUILD, Path("/session/a"), Path("/session/a"), 1,
                                            Path("/session/a"), session_sweep.ENDED_REASON, "", 0)
            _ = path.write_text(row.line() + "\n")
        _ = lists[2].write_text("")
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertEqual(sweep.main(["prove", "session", *map(str, lists)]), 1)
            self.assertFalse(session_sweep.SESSION_RULE.proved())
            self.assertEqual(sweep.main(["prove", "session", str(lists[0]), str(lists[0]), str(lists[1])]), 2)
            _ = lists[2].write_text(lists[0].read_text())
            self.assertEqual(sweep.main(["prove", "session", *map(str, lists)]), 0)
        self.assertTrue(session_sweep.SESSION_RULE.proved())


class CloneTargetTests(unittest.TestCase):
    def test_only_clone_targets_with_a_cargo_tag_are_found(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="session-clones-"))).resolve()
        for parts, tagged in ((("a", "clone"), True), (("a", "untagged"), False), (("b", "x", "y", "deep"), True),
                              (("c", "w", "x", "y", "toodeep"), True)):
            clone = root.joinpath(*parts)
            (clone / ".git").mkdir(parents=True)
            _ = (clone / "Cargo.toml").write_text("")
            (clone / "target").mkdir()
            if tagged:
                _ = (clone / "target" / session_sweep.CARGO_TAG).write_text("")
        (root / "claude-1000/clone/.git").mkdir(parents=True)
        found = sorted(str(row.path.relative_to(root)) for folder in session_sweep.session_folders(root)
                       for row in session_sweep.clone_targets(folder))
        self.assertEqual(found, ["a/clone/target", "b/x/y/deep/target"])
        self.assertEqual(os.listdir(root / "a/clone/target"), [session_sweep.CARGO_TAG])


if __name__ == "__main__":
    _ = unittest.main()
