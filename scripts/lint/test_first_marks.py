"""Check the first use mark that a full unused-folder sweep gives to an old build folder."""
from __future__ import annotations

from contextlib import redirect_stdout
from datetime import UTC, datetime
import fcntl
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import TypedDict, cast, override
import unittest
from unittest import mock

from scripts.buildlog import index, store
from scripts.lib import build_folders, conf
from scripts.lib.process_supervisor import run as managed_run
from scripts.lib.removal_approval import RemovalKind
from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, RemovalSandbox, inventory
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint import first_marks, sweep
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.lint.test_idle_output_bwrap import SETUP
from scripts.lint.test_sweep_finished import set_removal_mode
from scripts.production import staff
from scripts.production.staff_test_support import isolated_staff_file

DAY = 24 * 60 * 60


# Each stop has a fork that ends at one line, as a kill does. The first fork that comes to the end ends the loop.
STOP_AT_EACH_LINE = """
from itertools import count
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from scripts.lib import build_folders
from scripts.lint import first_marks

recorded, old = map(float, sys.argv[2:])
root = build_folders.build_root()


def mark_until(folder, stop):
    lines = count(1)

    def trace(frame, event, value):
        if Path(frame.f_code.co_filename).name not in ("first_marks.py", "atomic_file.py"):
            return None
        if event == "line" and next(lines) == stop:
            os._exit(1)
        return trace

    sys.settrace(trace)
    first_marks.mark_first_use(folder, root, recorded)
    os._exit(0)


def make_folder(name):
    folder = root / "proof" / name / "stopped"
    (folder / "debug").mkdir(parents=True)
    for item in (folder / "debug", folder):
        os.utime(item, (old, old))
    return folder


# One whole mark fills the caches, so no fork reads the config again.
assert first_marks.mark_first_use(make_folder("whole"), root, recorded)
statuses = []
while not statuses or statuses[-1] == 1:
    stop = len(statuses) + 1
    # A parent of its own keeps the number of lines the same for each stop.
    folder = make_folder(f"unit-{stop}")
    child = os.fork()
    if child == 0:
        try:
            mark_until(folder, stop)
        except BaseException:
            sys.settrace(None)
            sys.excepthook(*sys.exc_info())
        finally:
            os._exit(2)
    statuses.append(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]))
print(json.dumps({"root": str(root), "statuses": statuses}))
"""


class StopFacts(TypedDict):
    root: str
    statuses: list[int]


def record_step(home: Path, target: Path, ended: float, host: str) -> None:
    """Record one build step in the build log below a home folder."""
    log = home / "buildlog" / host / "2026-12.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(ended, UTC).isoformat().replace("+00:00", "Z")
    row = {"kind": "step", "v": 1, "id": f"{target}-{ended}-{host}", "host": host, "step": "nextest",
           "started_at": stamp, "ended_at": stamp, "argv": ["cargo", "nextest", "run"], "target_dir": str(target)}
    with log.open("a") as stream:
        _ = stream.write(json.dumps(row) + "\n")


@unittest.skipUnless(sys.platform == "linux", "only the Linux sweep gives first marks")
class FirstMarkTests(unittest.TestCase):
    base: Path = Path()
    build: Path = Path()
    settings: Path = Path()
    recorded: float = 0
    old: float = 0

    @override
    def setUp(self) -> None:
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="first-marks-"))).resolve()
        environment = config_environment(self.base / "config")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            **environment, "HOME": str(self.base), "BUILDLOG_DIR": str(self.base / "buildlog"),
            "WORKTREES_STATE_DIR": str(self.base / "assignment-state"),
            "LINT_SWEEP_STATE_DIR": str(self.base / "sweep"),
            "BUILD_HOLD_DIR": str(self.base / "holders"), "BUILD_HOLD_RELEASE_DIR": str(self.base / "release"),
        })))
        self.settings = Path(environment["CONF_DIR"]) / "build_folders.conf"
        staff_file = self.base / "staff.json"
        _ = staff_file.write_text(staff.StaffSnapshot(()).encode())
        _ = self.enterContext(isolated_staff_file(staff_file, {}))
        # Whole seconds: the record keeps milliseconds. The use is inside the cutoff, so no folder expires.
        self.recorded = float(int(time.time()) - 60 * 60)
        self.old = self.recorded - 30 * DAY

    def folder(self, name: str) -> Path:
        """Make an old build folder without a mark. Its worktree is present, so the sweep keeps it."""
        path = self.build / name
        (path / "debug").mkdir(parents=True)
        (self.base / "worktrees" / name).mkdir(parents=True)
        for item in (path / "debug", path):
            os.utime(item, (self.old, self.old))
        return path

    def record_step(self, target: Path, ended: float, *, host: str = "") -> None:
        record_step(self.base, target, ended, host or store.host_name())

    def sweep(self, mode: str = "remove", *, dry_run: bool = False) -> str:
        _ = write_config_fixture(self.settings, f"roots.workspace={self.base / 'worktrees'}\nremoval.mode={mode}\n")
        with redirect_stdout(io.StringIO()) as printed:
            _ = sweep.sweep_unused_folders(dry_run, now=time.time(), lint_settings=conf.read("lint"))
        return printed.getvalue()

    def test_a_full_sweep_dates_the_first_mark_from_the_build_record(self) -> None:
        _ = write_config_fixture(self.settings, f"roots.workspace={self.base / 'worktrees'}\n")
        self.build = build_folders.build_root()
        folders = {name: self.folder(f"proof/{name}") for name in (
            "unit/recorded", "main", "unit/below", "unit/newer", "unit/unrecorded", "unit/elsewhere",
            "unit/marked", "unit/held", "unit/building", "unit/linked", "unit/linked-below", "unit/checkout",
            "source/target", f".verify/w-{'0' * 64}")}
        for name, path in folders.items():
            if name not in ("unit/unrecorded", "unit/elsewhere", "unit/below", "unit/linked", "unit/linked-below"):
                self.record_step(path, self.recorded - DAY)
                self.record_step(path, self.recorded)
        self.record_step(folders["unit/below"] / "nested", self.recorded)
        self.record_step(folders["unit/elsewhere"], self.recorded, host="other-host")
        # An old step names the target link of its checkout. The link must name the whole folder.
        self.record_step(folders["unit/linked"], self.recorded - DAY)
        for name, part in (("unit/linked", ""), ("unit/linked-below", "debug")):
            link = self.base / "worktrees/proof" / name / "target"
            link.symlink_to(folders[name] / part)
            self.record_step(link, self.recorded)
        # A source checkout below the build root has the form of an output.
        for source in (folders["unit/checkout"], folders["source/target"].parent):
            (source / ".git").mkdir()
        newer = self.recorded + 60
        info = folders["unit/newer"] / ".rustc_info.json"
        info.touch()
        os.utime(info, (newer, newer))
        marked = folders["unit/marked"] / build_folders.COPY_USE_STAMP
        _ = marked.write_text("assignment\n")
        os.utime(marked, (self.recorded - 60, self.recorded - 60))
        # The folder times of the last two items change with the new entries, so set them back.
        cargo_lock = folders["unit/building"] / "debug/.cargo-lock"
        (folders["unit/building"] / "debug/.fingerprint").mkdir()
        cargo_lock.touch()
        for path in (folders["unit/newer"], folders["unit/building"] / "debug", folders["unit/building"]):
            os.utime(path, (self.old, self.old))
        held_lock = folders["unit/held"].with_name("held.lock")
        held_lock.touch()

        def marks() -> dict[str, float]:
            return {name: stamp.stat().st_mtime for name, path in folders.items()
                    if (stamp := path / build_folders.COPY_USE_STAMP).exists()}

        unchanged = {"unit/marked": self.recorded - 60}
        for mode, dry_run in (("remove", True), ("report", False)):
            with self.subTest(mode=mode, dry_run=dry_run):
                printed = self.sweep(mode, dry_run=dry_run)
                self.assertEqual(marks(), unchanged, printed)
                self.assertFalse(folders["unit/recorded"].with_name("recorded.lock").exists())

        with self.subTest("an index that this code may not update"):
            self.assertTrue(index.reader_update(store.root()))
            with mock.patch.object(index, "may_write", return_value=False):
                printed = self.sweep()
            self.assertEqual(marks(), unchanged, printed)

        expected = {**unchanged, "unit/recorded": self.recorded, "main": self.recorded, "unit/below": self.recorded,
                    "unit/newer": newer, "unit/linked": self.recorded}
        with held_lock.open("r+") as held, cargo_lock.open("r+") as building:
            fcntl.flock(held, fcntl.LOCK_SH)
            fcntl.flock(building, fcntl.LOCK_EX)
            printed = self.sweep()
        self.assertEqual(marks(), expected, printed)
        self.assertEqual((folders["unit/recorded"] / build_folders.COPY_USE_STAMP).read_bytes(), b"")
        self.assertEqual(marked.read_text(), "assignment\n")
        self.assertIn("first marks: 5 made, 5 folders stay unmarked", printed)
        self.assertTrue(all(path.is_dir() for path in folders.values()), printed)

        for name in ("unit/checkout", "source/target"):
            self.assertFalse(folders[name].with_name(folders[name].name + ".lock").exists())

        # The next full sweep marks the folders that were busy.
        printed = self.sweep()
        self.assertEqual(marks(), {**expected, "unit/held": self.recorded, "unit/building": self.recorded}, printed)

    def test_a_stop_at_each_line_leaves_no_mark_or_a_complete_one(self) -> None:
        _ = write_config_fixture(self.settings, f"roots.workspace={self.base / 'worktrees'}\n")
        self.build = build_folders.build_root()
        result = managed_run([sys.executable, "-IB", "-c", STOP_AT_EACH_LINE, str(Path(__file__).resolve().parents[2]),
                              str(self.recorded), str(self.old)], env=os.environ, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        facts = cast(StopFacts, json.loads(result.stdout))
        # The child read the private config of this test.
        self.assertEqual(facts["root"], str(self.build))
        statuses = facts["statuses"]
        self.assertEqual(statuses, [1] * (len(statuses) - 1) + [0])
        published = 0
        for stop in range(1, len(statuses) + 1):
            folder = self.build / f"proof/unit-{stop}/stopped"
            mark = folder / build_folders.COPY_USE_STAMP
            with self.subTest(stop=stop):
                if mark.exists():
                    published += 1
                    self.assertEqual((mark.stat().st_nlink, mark.stat().st_mtime), (1, self.recorded))
                else:
                    self.assertTrue(first_marks.mark_first_use(folder, self.build, self.recorded))
                    self.assertEqual(mark.stat().st_mtime, self.recorded)
                    self.assertEqual(list(folder.parent.glob(f".{folder.name}.*")), [])
                self.assertEqual(list(folder.glob(".*.tmp")), [])
                build_folders.mark_folder_use(folder)
        # The stops cover the lines before and after the publication.
        self.assertGreater(published, 1)
        self.assertGreater(len(statuses), published)

    def test_a_folder_that_is_gone_gets_no_parent_and_no_lock(self) -> None:
        _ = write_config_fixture(self.settings, f"roots.workspace={self.base / 'worktrees'}\n")
        root = build_folders.build_root()
        root.mkdir(parents=True, exist_ok=True)
        with self.assertRaises(FileNotFoundError):
            _ = first_marks.mark_first_use(root / "proof/unit/gone", root, self.recorded)
        self.assertEqual(list(root.iterdir()), [])


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class OpenWorktreeProofTests(unittest.TestCase):
    """The first mark of an old folder does not alone let the sweep remove the output of an open worktree.

    The sweep lists the old output of an open Git worktree for the kind idle-worktree-output. The output stays until
    that kind has its approval and its proof record.
    """

    def test_an_open_git_worktree_waits_for_the_approval_of_its_kind(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="first-marks-idle-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        sandbox.withdraw(RemovalKind.IDLE_WORKTREE_OUTPUT)
        home = sandbox.host_path(sandbox.home)
        set_removal_mode(home / "config/build_folders.conf", "remove")
        made = sandbox.python("-c", SETUP, str(LINUX_CHECKOUT), "open")
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        self.assertTrue((home / "worktrees/proof/unit/open/.git").is_file())
        target = Path("/build/proof/unit/open")
        folder = sandbox.host_path(target)
        (folder / "debug").mkdir(parents=True)
        _ = (folder / "debug/proof").write_text("a real build file\n")
        used = float(int(time.time())) - 8 * DAY
        for path in (*folder.rglob("*"), folder):
            os.utime(path, (used - DAY, used - DAY))
        record_step(home, target, used, "natedev")
        before = inventory(folder)

        # The first sweep makes the mark, and the second one reads it.
        for number in (1, 2):
            result = sandbox.script("scripts/lint/sweep.py", "--unused-folders")
            printed = result.stdout + result.stderr
            with self.subTest(sweep=number):
                self.assertEqual(result.returncode, 0, printed)
                self.assertIn("idle-worktree-output (unused build output of open worktrees) waits", printed)
                self.assertEqual((folder / build_folders.COPY_USE_STAMP).stat().st_mtime, used)
                after = inventory(folder)
                del after[Path(build_folders.COPY_USE_STAMP)]
                self.assertEqual(after, before, printed)

    def test_an_open_worktree_keeps_its_build_folder_at_each_age(self) -> None:
        """These worktree folders have no .git, so the rule for idle output does not apply to them."""
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="first-marks-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        home = sandbox.host_path(sandbox.home)
        set_removal_mode(home / "config/build_folders.conf", "remove")
        now = float(int(time.time()))
        ages = {"hour": 60 * 60, "days-3": 3 * DAY, "days-8": 8 * DAY, "days-30": 30 * DAY}
        folders: dict[str, Path] = {}
        # The output with no worktree shows that this sweep removes a whole output.
        for name, age in {**ages, "gone": 3 * DAY}.items():
            target = Path("/build/proof/unit") / name
            folder = folders[name] = sandbox.host_path(target)
            unit = folder / "debug/build/proof/0123456789abcdef/out"
            unit.mkdir(parents=True)
            for file in (unit / "output", folder / "debug/proof", folder / "debug/.cargo-lock"):
                _ = file.write_text("a real build file\n")
            for path in (*folder.rglob("*"), folder):
                os.utime(path, (now - 60 * DAY, now - 60 * DAY))
            if name in ages:
                (home / "worktrees/proof/unit" / name).mkdir(parents=True)
            record_step(home, target, now - age, "natedev")
        before = {name: inventory(folders[name]) for name in ages}

        for number in (1, 2):
            result = sandbox.script("scripts/lint/sweep.py", "--unused-folders")
            printed = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, printed)
            # The first sweep makes each mark, and the second one reads them.
            self.assertEqual("first marks: 5 made, 0 folders stay unmarked" in printed, number == 1, printed)
            self.assertFalse(folders["gone"].exists(), printed)
            for name, age in ages.items():
                with self.subTest(sweep=number, name=name):
                    mark = folders[name] / build_folders.COPY_USE_STAMP
                    self.assertTrue(mark.is_file(), printed)
                    self.assertEqual(mark.stat().st_mtime, now - age)
                    after = inventory(folders[name])
                    del after[Path(build_folders.COPY_USE_STAMP)]
                    self.assertEqual(after, before[name], printed)
                    self.assertNotIn(f"removed '/build/proof/unit/{name}", printed)
                    # The sweep read the mark: an expired output gets only a line for a manual list.
                    self.assertEqual(f"/build/proof/unit/{name} (sweep, expired build folder)" in printed, age > 2 * DAY,
                                     printed)


if __name__ == "__main__":
    _ = unittest.main()
