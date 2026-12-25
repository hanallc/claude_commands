"""Prove in bubblewrap that the sweep removes the unused build output of open worktrees, and nothing else."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import cast, override

from scripts.build_queue import admission_records, queue_snapshot
from scripts.build_queue.queue_view_test_support import publish_queue_view
from scripts.lib import build_folders, copy_record, finished_output, removal_approval
from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, RemovalSandbox, inventory, set_removal_mode
from scripts.lint import sweep
from scripts.lint.test_removal_bwrap import CANARY
from scripts.lint.test_sweep_finished import VERIFY_ALLOCATE

UNIT = Path("/build/proof/unit")
# These names have the form of a target triple.
PERSON_FOLDERS = ("l113-h-before", "shots-before-after", "notes-for-nate")
# A person wrote one file below a folder that a build tool makes.
PERSON_FILES = {"in-tmp": "tmp/times.wN8te6wh", "in-runs": "test-runs/times.txt", "in-debug": "debug/notes.md",
                "in-triple": "x86_64-unknown-linux-gnu/debug/notes.md"}
IDLE = removal_approval.RemovalKind.IDLE_WORKTREE_OUTPUT
BERTH = removal_approval.RemovalKind.CARGO_BERTH_OUTPUT
BERTH_WAITS = "cargo-berth-output (build output with test repositories of cargo-berth) waits"
TEMPLATES = "tmp/cargo-berth-templates"

SETUP = """
import os
from pathlib import Path
import subprocess
import sys

checkout, *names = sys.argv[1:]
os.environ.update({"GIT_AUTHOR_NAME": "Proof", "GIT_AUTHOR_EMAIL": "proof@example.invalid",
                   "GIT_COMMITTER_NAME": "Proof", "GIT_COMMITTER_EMAIL": "proof@example.invalid"})
home = Path.home()


def git(path, *arguments):
    return subprocess.run(["git", "-C", str(path), *arguments], check=True, capture_output=True,
                          text=True).stdout.strip()


source = home / "rust/proof"
git(home, "init", "-q", "--bare", "--initial-branch=main", str(home / "proof.git"))
git(source, "remote", "set-url", "origin", str(home / "proof.git"))
(source / "Cargo.toml").write_text("[workspace]\\n")
(source / "tracked").write_text("on main")
git(source, "add", "-A")
git(source, "commit", "-q", "-m", "Start")
git(source, "push", "-q", "origin", "main")
git(source, "fetch", "-q", "origin")
# Each worktree ignores its target link, as a real repository does.
(Path(git(source, "rev-parse", "--absolute-git-dir")) / "info/exclude").write_text("target\\nignored\\n")
units = home / "worktrees/proof/unit"
for name in names:
    git(source, "worktree", "add", "-q", "--detach", str(units / name), "origin/main")
    (units / name / "target").symlink_to(Path("/build/proof/unit") / name, target_is_directory=True)
if "free" in names:
    git(units / "free", "commit", "-q", "--allow-empty", "-m", "Work not on main")
    (units / "free/tracked").write_text("changed work")
    (units / "free/untracked").write_text("new work")
    (units / "free/ignored").write_text("kept work")
"""

# The arguments give the programs to start, and the command to run while they live.
RUN = """
import json
import os
from pathlib import Path
import subprocess
import sys

checkout, programs, renewed, *arguments = sys.argv[1:]
wait = "import sys; print('ready', flush=True); sys.stdin.read()"
running = []
script = Path.home() / "verify.sh"
script.write_text(wait)
for name, folder in json.loads(programs):
    command = ["bash", str(script)] if name == script.name else [name, "-c", wait]
    child = subprocess.Popen(command, executable=sys.executable, cwd=folder, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    assert child.stdout.readline() == "ready\\n"
    running.append(child)
sys.path.insert(0, checkout)
from scripts.lib import build_folders, finished_output, removal_guard
from scripts.lint import sweep

scan = finished_output.unprotected_output_folders


def renew_after_the_age_read(*arguments, **options):
    folders = scan(*arguments, **options)
    if renewed:
        os.utime(Path(renewed) / build_folders.COPY_USE_STAMP)
    return folders


held = finished_output.build_hold_targets
finished_output.unprotected_output_folders = renew_after_the_age_read
finished_output.build_hold_targets = lambda targets, *arguments, **options: (
    {target: True for target in targets if target.endswith("/hold")} or held(targets, *arguments, **options))
try:
    sys.argv[1:] = arguments
    status = removal_guard.main() if arguments[0] == "remove" else sweep.main(arguments)
finally:
    for child in running:
        child.stdin.close()
        child.wait(timeout=10)
raise SystemExit(status)
"""


RECORD = """
import sys

checkout, *names = sys.argv[1:]
sys.path.insert(0, checkout)
from pathlib import Path
from scripts.lib import build_folders
from scripts.worktree import worktree_records, worktrees

source = Path.home() / "rust/proof"
for name in names:
    path = build_folders.worktree_path("proof", "unit", name)
    output = build_folders.output_path("proof", "unit", name)
    record = worktree_records.record_file(path)
    record.parent.mkdir(parents=True, exist_ok=True)
    worktrees.write_record(worktree_records.WorktreeRecord(
        1, str(path), "", str(source), "main", "main", "unit", "2026-01-01T00:00:00Z",
        worktree_records.RecordedWorktreeOutput("unit", name, output)))
"""

# The sweep loses its process, or a build starts, at the moment when the output gets its removal name.
AT_REMOVAL = """
import os
from pathlib import Path
import signal
import subprocess
import sys

checkout, name, action, *command = sys.argv[1:]
sys.path.insert(0, checkout)
from scripts.lib import build_folders
from scripts.lint import sweep

builds = []
rename = build_folders._rename_without_replacing


def act(directory, entry, stage):
    rename(directory, entry, stage)
    if entry != name:
        return
    if action == "stop":
        os.kill(os.getpid(), signal.SIGKILL)
    builds.append(subprocess.Popen(command, cwd=Path.home() / "worktrees/proof/unit" / name,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True))
    try:
        builds[0].wait(timeout=2)
    except subprocess.TimeoutExpired:
        print("the build waits")


build_folders._rename_without_replacing = act
status = sweep.main(["--unused-folders"])
[build] = builds
printed, _ = build.communicate(timeout=30)
print(f"build ended {build.returncode}: {printed}")
raise SystemExit(status)
"""

# A Cargo call in a build scope starts when the sweep has read the age of the output and still holds its lock. For the
# output "used", this is before the walk of the assessment. For "late", it is after the last walk before the rename.
AT_ASSESSMENT = """
import os
from pathlib import Path
import subprocess
import sys

checkout, front, scope = sys.argv[1:]
sys.path.insert(0, checkout)
from scripts.lib import build_folders, removal_guard
from scripts.lint import sweep

survey = removal_guard.survey
hold_child_leases_at = build_folders.hold_child_leases_at
surveys = []


def build(name):
    environment = {**os.environ, "PATH": front + os.pathsep + os.environ["PATH"], "CARGO_WRAPPER_CGROUP_FILE": scope}
    build = subprocess.run([Path(checkout) / "scripts/build_hold/cargo", "check"], env=environment, timeout=30,
                           cwd=Path.home() / "worktrees/proof/unit" / name, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True)
    print(f"build in {name} ended {build.returncode}: {build.stdout}")


def build_then_survey(path, *arguments, **options):
    surveys.append(path.name)
    if surveys.count("used") == 1 and path.name == "used":
        build("used")
    return survey(path, *arguments, **options)


def hold_then_build(path, *arguments, **options):
    refusal = hold_child_leases_at(path, *arguments, **options)
    # The removal reads the whole output again, and then it holds the child leases for the rename.
    if path.name == "late" and surveys.count("late") == 2:
        build("late")
    return refusal


removal_guard.survey = build_then_survey
build_folders.hold_child_leases_at = hold_then_build
raise SystemExit(sweep.main(["--unused-folders"]))
"""

# The build queue starts a step after the folder check. Here no queue service runs, so the step starts at once.
QUEUE_STEP = """
import os
import sys

checkout, cargo = sys.argv[1:]
sys.path.insert(0, checkout)
from scripts.build_hold import cargo_folder

start = os.execv


def start_step(program, command):
    step = command[command.index("--") + 1:]
    start(step[0], step)


os.execv = start_step
raise SystemExit(cargo_folder.main(["--exec-checked", "queue", cargo, "build"]))
"""


def old_output(build: Path, name: str, *, parent: str = "proof/unit", marked: bool = True) -> Path:
    """Write a target folder with an old use mark."""
    path = build / parent / name
    (path / "debug").mkdir(parents=True)
    built = path / "debug/output.d"
    _ = built.write_text(CANARY)
    os.utime(built, (0, 0))
    if marked:
        mark = path / build_folders.COPY_USE_STAMP
        mark.touch()
        os.utime(mark, (0, 0))
    return path


def berth_output(build: Path, name: str, templates: str = TEMPLATES) -> Path:
    """Write an old output with a test repository of cargo-berth in a templates folder."""
    path = old_output(build, name)
    git = path / templates / "suite-0123/template/4567/.git"
    for folder in ("objects", "refs"):
        (git / folder).mkdir(parents=True)
    _ = (git / "HEAD").write_text(CANARY)
    os.utime(git / "HEAD", (0, 0))
    return path


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class IdleOutputProofTests(unittest.TestCase):
    parent: Path = Path()
    sandbox: RemovalSandbox = RemovalSandbox(Path())
    build: Path = Path()
    worktrees: Path = Path()

    @override
    def setUp(self) -> None:
        self.parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="idle-output-proof-"))).resolve()
        self.configure(RemovalSandbox(self.parent / "fixture"))

    def configure(self, sandbox: RemovalSandbox) -> None:
        self.sandbox = sandbox
        sandbox.configure()
        sandbox.write_proof(sweep.IDLE_WORKTREE_OUTPUT_RULE.record)
        self.set_mode("remove")
        self.build = sandbox.host_path(Path("/build"))
        self.worktrees = sandbox.host_path(sandbox.home / "worktrees/proof/unit")

    def set_mode(self, mode: str) -> None:
        set_removal_mode(self.sandbox.host_path(self.sandbox.home / "config/build_folders.conf"), mode)

    def add_worktrees(self, *names: str) -> dict[str, Path]:
        """Make an open worktree and an old output for each name."""
        result = self.sandbox.python("-c", SETUP, str(LINUX_CHECKOUT), *names)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return {name: old_output(self.build, name) for name in names}

    def run_in(self, *arguments: str, programs: Sequence[tuple[str, Path]] = (), renewed: str = "") -> str:
        started = json.dumps([(name, str(folder)) for name, folder in programs])
        result = self.sandbox.python("-c", RUN, str(LINUX_CHECKOUT), started, renewed, *arguments)
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        return printed

    def sweep(self, *, programs: Sequence[tuple[str, Path]] = (), renewed: str = "") -> str:
        return self.run_in("--unused-folders", programs=programs, renewed=renewed)

    def remove_listed(self, printed: str, *, programs: Sequence[tuple[str, Path]] = ()) -> str:
        """Remove the rows of the list that an earlier sweep printed."""
        [listing] = [line.removeprefix("removal list: ") for line in printed.splitlines()
                     if line.startswith("removal list: ")]
        digest = hashlib.sha256(self.sandbox.host_path(Path(listing)).read_bytes()).hexdigest()
        return self.run_in("remove", "--list", listing, "--sha256", digest, programs=programs)

    def assert_kept(self, printed: str, reasons: Mapping[str, str]) -> None:
        for name, reason in reasons.items():
            with self.subTest(name=name):
                lines = [line for line in printed.splitlines()
                         if line.startswith((f"kept {str(UNIT / name)!r}: ", f"kept {UNIT / name}: "))]
                self.assertTrue(any(reason in line for line in lines), printed)

    def test_nothing_goes_before_the_mode_the_proof_and_the_approval(self) -> None:
        free = self.add_worktrees("free")["free"]
        before = inventory(free)
        proof = self.sandbox.host_path(self.sandbox.home / "sweep" / sweep.IDLE_WORKTREE_OUTPUT_RULE.record)
        self.set_mode("report")
        printed = self.sweep()
        self.assertIn(f"would remove {UNIT / 'free'}: ", printed)
        self.set_mode("remove")
        # The approval of build-output stays in force.
        self.sandbox.withdraw(IDLE)
        self.assert_kept(self.sweep(), {"free": "idle-worktree-output (unused build output of open worktrees) waits"})
        self.sandbox.approve(IDLE)
        proof.unlink()
        self.assert_kept(self.sweep(), {"free": "waits for the idle-worktree-output proof record"})
        self.assertEqual(inventory(free), before)

    def test_only_free_old_output_of_an_open_worktree_goes(self) -> None:
        """One sweep gets each case. A reason in the table keeps its folder."""
        gone = ("free", "home", "shell", "known")
        reasons = {
            "link-mark": "", "new-mark": "", "no-mark": "", "race": "a build used the output after the cutoff",
            "hold": "a build hold protects this folder", "cargo-lock": "the Cargo lock is busy",
            "doc-lock": "the rustdoc lock is held", "lease": "", "keep": "a keep file protects the output",
            "busy": "works in", "cargo": "runs cargo in", "mend": "runs cargo-mend in", "rustc": "runs rustc in",
            "clippy": "runs clippy-driver in",
            "nextest": "runs cargo-nextest in", "verify": "runs verify.sh in",
            "git-top": "Git", "git-tmp": "no build tool makes these names: tmp/test", "git-deep": "Git", "git-bare": "Git",
            **{name: f"no build tool makes these names: {name}" for name in PERSON_FOLDERS},
            **{name: f"no build tool makes these names: {inner}" for name, inner in PERSON_FILES.items()},
            "new-file": "a file in the output changed after the cutoff",
            "measure-1": "no build tool makes these names: measure-1",
            "shots": "no build tool makes these names: shots", "homed": "a staff home folder is in this output",
            **{name: "no build tool makes these names: target" for name in ("target-more", "target-empty", "target-link")},
            "target-copy": finished_output.LINT_COPY_REASON, "package-copy": finished_output.LINT_COPY_REASON,
            "mounted": "mount between the build root and the path", "mount-below": "mount between the build root and the path",
        }
        fixture = self.parent / "fixture"
        mounted = self.parent / "mounted"
        for name in ("at", "below"):
            _ = old_output(mounted, name, parent="")
        self.sandbox = RemovalSandbox(fixture, binds=(
            (mounted / "at", UNIT / "mounted"), (mounted / "below", UNIT / "mount-below/debug/deps/inner")))
        for path in (UNIT / "mounted", UNIT / "mount-below/debug/deps/inner"):
            self.sandbox.host_path(path).mkdir(parents=True)
        units = self.sandbox.home / "worktrees/proof/unit"
        result = self.sandbox.python("-c", SETUP, str(LINUX_CHECKOUT), *gone, *reasons)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        shutil.rmtree(self.build / "proof/unit/mount-below")
        shutil.rmtree(self.build / "proof/unit/mounted")
        # The worktree of this output is gone, so an older rule removes it.
        folders = {name: old_output(self.build, name) for name in (*gone, *reasons, "ended", "ended-copy")}
        reasons["ended-copy"] = finished_output.LINT_COPY_REASON
        (folders["mount-below"] / "debug/deps/inner").mkdir(parents=True)
        for name in ("doc", "package", "tmp", "mend-analyzing", "test-runs", "wasm32-unknown-unknown/debug", "custom"):
            (folders["known"] / name).mkdir(parents=True)
        for lock in ("custom/.cargo-lock", "doc/.lock"):
            _ = (folders["known"] / lock).write_text("")
        for name in ("known", "target-more", "package-copy"):
            (folders[name] / "target/package").mkdir(parents=True)
        _ = (folders["target-more"] / "target/notes.md").write_text(CANARY)
        for name in ("target-empty", "target-link"):
            (folders[name] / "target").mkdir()
        (folders["target-link"] / "target/package").symlink_to(self.sandbox.home / "empty")
        self.sandbox.host_path(self.sandbox.home / "empty").mkdir()
        for name, copy in (("target-copy", "target/package/verify-lint-copy"), ("package-copy", "package/verify-lint-copy-17"),
                           ("ended-copy", "target/package/.verify-lint-copy-17.new")):
            tree = folders[name] / copy / "tree"
            tree.mkdir(parents=True)
            _ = (tree / "notes.md").write_text(CANARY)
        os.utime(folders["new-mark"] / build_folders.COPY_USE_STAMP)
        (folders["no-mark"] / build_folders.COPY_USE_STAMP).unlink()
        mark = folders["link-mark"] / build_folders.COPY_USE_STAMP
        _ = mark.rename(folders["link-mark"] / "debug/old-mark")
        mark.symlink_to("debug/old-mark")
        for name, git in (("git-top", ".git"), ("git-tmp", "tmp/test/.git"), ("git-deep", "debug/build/x/.git")):
            (folders[name] / git).mkdir(parents=True)
        for name in ("HEAD", "objects", "refs"):
            (folders["git-bare"] / "debug/deps/store" / name).mkdir(parents=True)
        for name in PERSON_FOLDERS:
            (folders[name] / name).mkdir()
            _ = (folders[name] / name / "notes.md").write_text(CANARY)
        for name, inner in PERSON_FILES.items():
            path = folders[name] / inner
            if name == "in-tmp":
                path /= "merge.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text(CANARY)
        # A build that does not renew the use mark writes a new file.
        os.utime(folders["new-file"] / "debug/output.d")
        (folders["measure-1"] / "measure-1/.fingerprint").mkdir(parents=True)
        _ = (folders["measure-1"] / "measure-1/notes.md").write_text(CANARY)
        (folders["shots"] / "shots").mkdir()
        _ = build_folders.copy_keep_file(folders["keep"]).write_text("")
        (folders["doc-lock"] / "doc").mkdir()
        (folders["cargo-lock"] / "debug/.fingerprint").mkdir()

        # These old folders are outside the rule. The numbered copy has no source, so its own rule keeps it.
        others = [old_output(self.build, name, parent=parent) for name, parent in (
            ("7", "proof/unit"), ("1", "proof/ci"), ("main", "proof"), ("w-proof", "proof/.verify"))]
        others.append(self.sandbox.host_path(self.sandbox.home / "linked"))
        _ = old_output(others[-1].parent, others[-1].name, parent="")
        (self.build / "proof/unit/link").symlink_to(self.sandbox.home / "linked")

        staff_file = self.sandbox.host_path(self.sandbox.home / "staff.json")
        staff = cast(dict[str, list[dict[str, object]]], json.loads(staff_file.read_text()))
        unit = staff["rows"][-1]
        unit["worktree"] = {"machine": "natedev", "path": str(units / "home"), "state": "present"}
        staff["rows"].append({**unit, "id": "44444444-4444-4444-8444-444444444444", "name": "homed", "worktree": {
            "machine": "natedev", "path": str(UNIT / "homed/debug"), "state": "present"}})
        _ = staff_file.write_text(json.dumps(staff))
        source = inventory(self.worktrees)
        repository = self.sandbox.host_path(self.sandbox.home / "rust/proof/.git")
        commits = inventory(repository)
        kept = {name: inventory(folders[name]) for name in reasons} | {str(path): inventory(path) for path in others}
        outside = self.sandbox.outside.read_bytes()

        with ExitStack() as builds:
            for path in (folders["cargo-lock"] / "debug/.cargo-lock", folders["doc-lock"] / "doc/.lock",
                         folders["lease"].with_name("lease.lock")):
                # A build in another process namespace holds these locks.
                fcntl.flock(builds.enter_context(path.open("w")), fcntl.LOCK_EX)
            kept["cargo-lock"] = inventory(folders["cargo-lock"])
            kept["doc-lock"] = inventory(folders["doc-lock"])
            printed = self.sweep(renewed=str(UNIT / "race"), programs=(
                ("bash", units / "shell"), ("claude", units / "shell"), ("cargo", units / "cargo"),
                ("cargo-mend", units / "mend"), ("bash", UNIT / "busy/debug"), ("rustc", units / "rustc"),
                ("clippy-driver", units / "clippy"),
                ("cargo-nextest", units / "nextest"), ("verify.sh", units / "verify")))

        for name in gone:
            self.assertFalse(folders[name].exists(), f"{name}: {printed}")
            self.assertLess(printed.index(f"removed {str(UNIT / 'ended')!r}"),
                            printed.index(f"would remove {UNIT / name}: "), printed)
        self.assert_kept(printed, {name: reason for name, reason in reasons.items() if reason})
        for name in ("shots", "target-copy", "package-copy"):
            self.assertIn(f"kept for a manual removal list: {UNIT / name} (sweep, expired build folder)", printed)
        after = {name: inventory(folders[name]) for name in reasons} | {str(path): inventory(path) for path in others}
        self.assertEqual(after, kept, printed)
        self.assertEqual(inventory(self.worktrees), source, printed)
        self.assertEqual(inventory(repository), commits, printed)
        self.assertEqual((mounted / "at/debug/output.d").read_text(), CANARY)
        self.assertEqual((mounted / "below/debug/output.d").read_text(), CANARY)
        self.assertEqual(self.sandbox.outside.read_bytes(), outside)
        records = "".join(path.read_text() for path in self.sandbox.host_path(self.sandbox.home / "buildlog").rglob("*.jsonl"))
        self.assertEqual(records.count('"idle worktree output"'), len(gone), records)

    def test_a_task_clone_is_not_on_the_list(self) -> None:
        # An open worktree has the name of the first clone. No worktree has the name of the second clone.
        names = ("open-a1b2c3", "task-d4e5f6")
        folders = self.add_worktrees("free", names[0])
        shutil.rmtree(folders[names[0]])
        clones: list[Path] = []
        for name in names:
            made = self.sandbox.python("-c", "import subprocess, sys; subprocess.run(sys.argv[1:], check=True)", "git",
                                       "clone", "-q", str(self.sandbox.home / "rust/proof"), str(UNIT / name))
            self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
            clones.append(old_output(self.build, name))
            _ = (clones[-1] / copy_record.RECORD).write_text(json.dumps(
                {"task": "gate:probe", "test_hana_clone": True, "clone_path": str(UNIT / name)}))
        before = [inventory(clone) for clone in clones]
        printed = self.sweep()
        self.assertFalse(folders["free"].exists(), printed)
        [listing] = [line.removeprefix("removal list: ") for line in printed.splitlines()
                     if line.startswith("removal list: ")]
        rows = [cast(dict[str, object], json.loads(line))
                for line in self.sandbox.host_path(Path(listing)).read_text().splitlines()]
        listed = [row.get("path") for row in rows]
        self.assertIn(str(UNIT / "free"), listed)
        for name in names:
            self.assertNotIn(str(UNIT / name), listed, printed)
        self.assertEqual([inventory(clone) for clone in clones], before, printed)

    def test_output_with_test_repositories_of_cargo_berth_goes_only_with_its_own_kind(self) -> None:
        for path in self.add_worktrees("open", "open-copy").values():
            shutil.rmtree(path)
        # The worktree of the second output is gone.
        folders = {name: berth_output(self.build, name) for name in ("open", "gone")}
        copies = {name: berth_output(self.build, name) for name in ("open-copy", "gone-copy")}
        for path in copies.values():
            (path / "target/package/verify-lint-copy").mkdir(parents=True)
        before = {name: inventory(path) for name, path in folders.items()}
        copied = {name: inventory(path) for name, path in copies.items()}
        self.assert_kept(self.sweep(), dict.fromkeys(folders, "waits for the cargo-berth-output proof record"))
        self.sandbox.write_proof(sweep.CARGO_BERTH_OUTPUT_RULE.record)
        self.sandbox.withdraw(BERTH)
        # The approvals of all other kinds stay in force.
        printed = self.sweep()
        self.assert_kept(printed, dict.fromkeys(folders, BERTH_WAITS))
        self.assertIn("(unused output of an open worktree, with test repositories of cargo-berth)", printed)
        self.assertIn("(finished build folder with test repositories of cargo-berth)", printed)
        self.assertEqual({name: inventory(path) for name, path in folders.items()}, before)
        self.sandbox.approve(BERTH)
        for kind in (IDLE, removal_approval.RemovalKind.BUILD_OUTPUT):
            self.sandbox.withdraw(kind)
        printed = self.sweep()
        for name, path in folders.items():
            self.assertFalse(path.exists(), f"{name}: {printed}")
        self.assert_kept(printed, dict.fromkeys(copies, finished_output.LINT_COPY_REASON))
        self.assertEqual({name: inventory(path) for name, path in copies.items()}, copied, printed)

    def test_other_git_data_keeps_an_output_with_test_repositories_of_cargo_berth(self) -> None:
        self.sandbox.write_proof(sweep.CARGO_BERTH_OUTPUT_RULE.record)
        # Each value names one more Git folder, or the only templates folder at a place that is not exact.
        beside = {"top": ".git", "in-tmp": "tmp/.git", "beside": "tmp/other/.git", "deep": "debug/deps/work/.git"}
        places = {"near": "tmp/cargo-berth-templates2", "upper": "tmp/Cargo-berth-templates",
                  "level": "debug/deps/tmp/cargo-berth-templates", "lower": "tmp/x/cargo-berth-templates",
                  "above": "debug/deps/cargo-berth-templates"}
        links = {"link-tmp": "tmp", "link-templates": TEMPLATES}
        cases = (*beside, *places, *links, "bare")
        opened = [f"open-{case}" for case in cases]
        _ = self.add_worktrees(*opened)
        folders: dict[str, Path] = {}
        for name in (*opened, *(f"gone-{case}" for case in cases)):
            if name in opened:
                shutil.rmtree(self.build / "proof/unit" / name)
            case = name.partition("-")[2]
            path = folders[name] = berth_output(self.build, name, places.get(case, TEMPLATES))
            if case in beside:
                (path / beside[case]).mkdir(parents=True)
            elif case in links:
                target = path / "debug/deps/moved"
                target.parent.mkdir(exist_ok=True)
                _ = (path / links[case]).rename(target)
                (path / links[case]).symlink_to(target.relative_to(path) if case == "link-tmp" else Path("../debug/deps/moved"))
                self.assertTrue((path / TEMPLATES / "suite-0123/template/4567/.git/HEAD").is_file())
            elif case == "bare":
                for part in ("HEAD", "objects", "refs"):
                    (path / "debug/deps/store" / part).mkdir(parents=True)
        before = {name: inventory(path) for name, path in folders.items()}
        printed = self.sweep()
        # The check of the names finds these entries before the Git check.
        names = {"open-beside": "tmp/other", "open-near": "tmp/cargo-berth-templates2",
                 "open-upper": "tmp/Cargo-berth-templates", "open-lower": "tmp/x",
                 **{f"{state}-link-tmp": "tmp" for state in ("open", "gone")},
                 **{f"{state}-link-templates": TEMPLATES for state in ("open", "gone")}}
        self.assert_kept(printed, dict.fromkeys(folders, "Git") | {
            name: f"no build tool makes these names: {entry}" for name, entry in names.items()})
        self.assertEqual({name: inventory(path) for name, path in folders.items()}, before, printed)

    def test_a_stopped_removal_of_test_repositories_needs_the_same_kind(self) -> None:
        record = sweep.CARGO_BERTH_OUTPUT_RULE.record
        # An empty folder of worktrees shows that the repository is here.
        self.worktrees.mkdir(parents=True, exist_ok=True)
        unit = self.build / "proof/unit"
        stages: list[Path] = []
        for name in ("only", "no-git-left", "other"):
            self.sandbox.write_proof(record)
            path = berth_output(self.build, name)
            stopped = self.sandbox.python("-c", AT_REMOVAL, str(LINUX_CHECKOUT), name, "stop")
            self.assertNotEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
            self.assertFalse(path.exists(), stopped.stdout + stopped.stderr)
            [stage] = [path for path in unit.glob(".removing-*") if path.is_dir() and path not in stages]
            stages.append(stage)
            if name == "no-git-left":
                # A removal can stop after the last Git data.
                shutil.rmtree(stage / TEMPLATES / "suite-0123")
            before = inventory(stage)
            self.sandbox.host_path(self.sandbox.home / "sweep" / record).unlink()
            self.assertIn(f"kept {str(UNIT / stage.name)!r}: output with test repositories of cargo-berth waits for the "
                          + "cargo-berth-output proof record", self.sweep())
            self.sandbox.write_proof(record)
            self.sandbox.withdraw(BERTH)
            printed = self.sweep()
            self.assertIn(f"kept {str(UNIT / stage.name)!r}: {BERTH_WAITS}", printed)
            self.assertEqual(inventory(stage), before)
            if name != "other":
                self.sandbox.approve(BERTH)
                printed = self.sweep()
                self.assertIn(f"removed {str(UNIT / stage.name)!r}: {sweep.BERTH_STAGE_REASON}", printed)
                self.assertFalse(stage.exists(), printed)
        stage = stages[-1]
        self.sandbox.approve(BERTH)
        (stage / "debug/work/.git").mkdir(parents=True)
        before = inventory(stage)
        printed = self.sweep()
        self.assertIn("the stage contains Git data", printed)
        self.assertEqual(inventory(stage), before, printed)

    def test_a_change_after_the_list_keeps_the_output(self) -> None:
        reasons = {
            "renewed": "a build used the output after the cutoff", "keep": "a keep file protects the output",
            "moved": "no open worktree has this output", "gone": "no open worktree has this output",
            "started": "runs cargo in", "reads": "works in", "shots": "no build tool makes these names: shots",
        }
        folders = self.add_worktrees("free", *reasons)
        self.set_mode("report")
        printed = self.sweep()
        for name in folders:
            self.assertIn(f"would remove {UNIT / name}: ", printed)
        self.set_mode("remove")
        os.utime(folders["renewed"] / build_folders.COPY_USE_STAMP)
        _ = build_folders.copy_keep_file(folders["keep"]).write_text("")
        (folders["shots"] / "shots").mkdir()
        _ = (self.worktrees / "moved").rename(self.worktrees / "new-place")
        shutil.rmtree(self.worktrees / "gone")
        kept = {name: inventory(folders[name]) for name in reasons}

        units = self.sandbox.home / "worktrees/proof/unit"
        removed = self.remove_listed(printed, programs=(("cargo", units / "started"), ("bash", UNIT / "reads/debug")))
        self.assertFalse(folders["free"].exists(), removed)
        self.assert_kept(removed, reasons)
        self.assertEqual({name: inventory(folders[name]) for name in reasons}, kept, removed)

    def test_the_next_build_makes_the_output_again(self) -> None:
        names = ("cargo", "queue", "verify", "during", "stopped")
        folders = self.add_worktrees(*names)
        recorded = self.sandbox.python("-c", RECORD, str(LINUX_CHECKOUT), *names)
        self.assertEqual(recorded.returncode, 0, recorded.stdout + recorded.stderr)
        cargo = self.sandbox.home / "cargo-build"
        local = self.sandbox.host_path(cargo)
        _ = local.write_text("#!/bin/sh\nset -e\nmkdir -p target/debug\necho built >target/debug/built\n")
        local.chmod(0o700)
        source = inventory(self.worktrees)
        python = str(Path(sys.executable).resolve())
        scripts = LINUX_CHECKOUT / "scripts"
        build = [python, "-B", str(scripts / "build_hold/cargo_folder.py"), "--exec-checked", "direct", str(cargo), "build"]

        stopped = self.sandbox.python("-c", AT_REMOVAL, str(LINUX_CHECKOUT), "stopped", "stop")
        self.assertNotEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        self.assertFalse(folders["stopped"].exists())
        unit = self.build / "proof/unit"
        [stage] = [path for path in unit.glob(".removing-*") if path.is_dir()]
        if not folders["during"].exists():
            _ = old_output(self.build, "during")
        result = self.sandbox.python("-c", AT_REMOVAL, str(LINUX_CHECKOUT), "during", "build", *build)
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        self.assertIn(f"removed {str(UNIT / stage.name)!r}: a removal of this folder started and did not end", printed)
        self.assertEqual(list(unit.glob(".removing-*")), [], printed)
        self.assertFalse((folders["during"] / "debug/output.d").exists(), printed)
        if "build ended 0: " in printed:
            self.assertEqual((folders["during"] / "debug/built").read_text(), "built\n", printed)
        else:
            self.assertRegex(printed, r"build ended 1: cargo: \S")
            message = next(line for line in printed.splitlines() if line.startswith("build ended 1: "))
            self.assertIn(str(UNIT / "during"), message)
            self.assertRegex(message, r"held by pid \d+")
        for name in ("cargo", "queue", "verify", "stopped"):
            self.assertFalse(folders[name].exists(), printed)
        self.assertEqual(inventory(self.worktrees), source, printed)

        def run_step(name: str, *command: str) -> None:
            step = self.sandbox.run("env", "-C", str(self.sandbox.home / "worktrees/proof/unit" / name), *command)
            self.assertEqual(step.returncode, 0, step.stdout + step.stderr)

        for name in ("cargo", "during"):
            run_step(name, *build)
        run_step("queue", python, "-B", "-c", QUEUE_STEP, str(LINUX_CHECKOUT), str(cargo))
        # verify.sh gives this command to its folder tool before each step.
        run_step("verify", python, "-B", str(scripts / "direct/verify_temp.py"), "restore-output",
                 str(self.sandbox.home / "worktrees/proof/unit/verify"))
        run_step("verify", str(cargo))
        for name in ("cargo", "during", "queue", "verify"):
            with self.subTest(name=name):
                self.assertEqual((folders[name] / "debug/built").read_text(), "built\n")

    def test_the_next_sweep_completes_a_stopped_removal_of_a_verify_output(self) -> None:
        made = self.sandbox.python("-c", VERIFY_ALLOCATE, str(LINUX_CHECKOUT), "rust/proof/free")
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        path = Path(made.stdout.strip())
        folder = old_output(self.build, path.name, parent="proof/.verify")
        os.utime(folder, (0, 0))
        stopped = self.sandbox.python("-c", AT_REMOVAL, str(LINUX_CHECKOUT), path.name, "stop")
        self.assertNotEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        self.assertFalse(folder.exists(), stopped.stdout + stopped.stderr)
        [stage] = [item for item in folder.parent.glob(".removing-*") if item.is_dir()]
        # A Verify output never allows test repositories of cargo-berth.
        git = stage / TEMPLATES / "suite-0123/.git"
        git.mkdir(parents=True)
        before = inventory(stage)
        printed = self.sweep()
        self.assertIn("the stage contains Git data", printed)
        self.assertEqual(inventory(stage), before, printed)
        git.rmdir()

        printed = self.sweep()

        self.assertIn(f"removed {str(path.with_name(stage.name))!r}: a removal of this folder started and did not end", printed)
        self.assertEqual(list(folder.parent.glob(".removing-*")), [], printed)
        # The next Verify call for this checkout uses the lock and the lease again.
        self.assertEqual({item.name for item in folder.parent.iterdir()},
                         {f"{path.name}.lock", build_folders.lease_path(path).name}, printed)

    def test_a_scoped_build_during_the_assessment_keeps_the_output(self) -> None:
        used = ("used", "late")
        folders = self.add_worktrees("free", *used)
        # The first build of each output made its lock file. The sweep holds that lock.
        for name in used:
            folders[name].with_name(f"{name}.lock").touch(mode=0o600)
        front = self.sandbox.home / "front"
        cargo = self.sandbox.host_path(front) / "cargo"
        cargo.parent.mkdir()
        _ = cargo.write_text("#!/bin/sh\necho cargo runs\n")
        cargo.chmod(0o700)
        scope = self.sandbox.home / "cgroup"
        _ = self.sandbox.host_path(scope).write_text("0::/user.slice/builds.slice/run-42.scope\n")

        result = self.sandbox.python("-c", AT_ASSESSMENT, str(LINUX_CHECKOUT), str(front), str(scope))

        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        self.assertFalse(folders["free"].exists(), printed)
        self.assertEqual(list((self.build / "proof/unit").glob(".removing-*")), [], printed)
        for name in used:
            with self.subTest(name=name):
                self.assertEqual(printed.count(f"build in {name} ended 0: cargo runs\n"), 1, printed)
                self.assertIn(f"would remove {UNIT / name}: ", printed)
                self.assert_kept(printed, {name: "a build used the output after the cutoff"})
                self.assertEqual((folders[name] / "debug/output.d").read_text(), CANARY)

    def assert_queue_keeps(self, reason: str) -> None:
        self.assert_kept(self.sweep(), {"queued": reason})
        self.assertEqual((self.build / "proof/unit/queued/debug/output.d").read_text(), CANARY)

    def test_a_waiting_step_and_an_unreadable_queue_keep_the_output(self) -> None:
        _ = self.add_worktrees("queued")
        build_log = self.sandbox.host_path(self.sandbox.home / "buildlog")
        checkout = str(self.sandbox.home / "worktrees/proof/unit/queued")
        waiting = admission_records.WaitingStep(
            4242, "", "", "build", checkout, 0, 0, admission_records.ReadyForAdmission())
        publish_queue_view(build_log, waiting=(waiting,))
        self.assert_queue_keeps("waiting step pid 4242 builds")
        _ = (build_log / "admission" / queue_snapshot.VIEW_NAME).write_text("not a view")
        self.assert_queue_keeps("the build queue view is unreadable")

    def test_a_running_step_and_an_absent_or_old_queue_view_keep_the_output(self) -> None:
        folders = self.add_worktrees("queued")
        build_log = self.sandbox.host_path(self.sandbox.home / "buildlog")
        checkout = str(self.sandbox.home / "worktrees/proof/unit/queued")
        view = build_log / "admission" / queue_snapshot.VIEW_NAME

        def publish_running() -> None:
            publish_queue_view(build_log, running=(admission_records.RunningStep(
                "", "", "build", checkout, 0, admission_records.MeasuredMemory(0), pid=4243),))

        def publish_old() -> None:
            publish_queue_view(build_log)
            fields = cast(dict[str, object], json.loads(view.read_text()))
            _ = view.write_text(json.dumps({**fields, "written_at": 0.0, "fresh_until": 1.0}))

        for reason, publish in (
                ("running step pid 4243 builds", publish_running), ("the build queue view is too old", publish_old),
                ("the build queue publishes no view", lambda: view.unlink(missing_ok=True))):
            with self.subTest(reason=reason):
                if not folders["queued"].exists():
                    _ = old_output(self.build, "queued")
                publish()
                self.assert_queue_keeps(reason)


if __name__ == "__main__":
    _ = unittest.main()
