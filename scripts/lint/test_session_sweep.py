"""Prove that the unused-folder sweep removes only ended session folders and old clone targets (List 2828)."""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from scripts.lib import cargo_output, removal_guard
from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, RemovalSandbox
from scripts.lint import session_sweep, sweep
from scripts.lint.test_removal_bwrap import CANARY
from scripts.lint.test_sweep_finished import HOLD, set_removal_mode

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

checkout, tools, hold, lock, proved = sys.argv[1:]
# The sweep cannot read the fd folder of one process of this user, as it cannot read pid 1 on natedev.
DENY = '''
import errno
import os
import runpy
import sys

denied = f"/proc/{sys.argv.pop(1)}/fd"
scandir = os.scandir


def read(path=".", *arguments):
    if os.fspath(path) == denied:
        raise PermissionError(errno.EACCES, "the fixture denies access to the fd folder")
    return scandir(path, *arguments)


os.scandir = read
sys.argv = sys.argv[1:]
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


def sweep():
    return run("-c", DENY, str(unreadable.pid), str(Path(checkout) / "scripts/lint/sweep.py"), "--unused-folders")


if proved == "proved":
    # Three report runs, then the proof record that names their removal lists.
    runs = [sweep() for _ in range(3)]
    lists = [line.removeprefix("removal list: ") for found in runs for line in found.stdout.splitlines()
             if line.startswith("removal list: ")]
    prove = run(str(Path(checkout) / "scripts/lint/sweep.py"), "prove", "session", *lists)
    assert prove.returncode == 0, [found.stdout + found.stderr for found in (*runs, prove)]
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

    def sweep(self, mode: str, proved: str) -> tuple[RemovalSandbox, str]:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-session-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), mode)
        outside = sandbox.outside.read_bytes()
        git = shutil.which("git")
        assert git is not None
        result = sandbox.python("-c", SESSION_PROOF, str(LINUX_CHECKOUT), str(Path(git).parent), HOLD, LOCK, proved)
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
        sandbox, printed = self.sweep("remove", "proved")
        self.assertNotIn("session proof record is missing", printed)
        self.assertIn(f"removed ended session folder {str(ENDED)!r}", printed)
        self.assertFalse(sandbox.host_path(ENDED).exists())
        for folder in LISTED_TARGETS:
            self.assertIn(f"removed session clone target {str(target(folder))!r}", printed)
            self.assertFalse(sandbox.host_path(target(folder)).exists())
        self.assertEqual(printed.count("removed "), 1 + len(LISTED_TARGETS), printed)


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
