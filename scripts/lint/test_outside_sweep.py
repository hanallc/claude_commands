"""List 2858: entries outside the folder model are reported, and the outside kind removes nothing."""
from __future__ import annotations

from contextlib import redirect_stdout
import fcntl
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from typing import override
from unittest import mock

from scripts.lib import conf, finished_output, removal_approval, removal_guard
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, RemovalSandbox
from scripts.lint import outside_sweep, session_sweep, sweep, tmp_sweep
from scripts.lint.outside_sweep import Area
from scripts.lint.test_sweep_finished import LEFTOVER_PROOF, set_removal_mode

OLD = 1_000_000_000
NO_USES = tmp_sweep.ProcessUsesKnown([])


def make_old(path: Path) -> None:
    """Set the mtime of the path and of each entry in it to OLD."""
    for folder, names, files in os.walk(path, topdown=False):
        for name in (*names, *files):
            os.utime(Path(folder) / name, (OLD, OLD), follow_symlinks=False)
    os.utime(path, (OLD, OLD), follow_symlinks=False)


class AreaTests(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="outside-area-")))

    def test_known_names_patterns_and_sidecars_are_in_the_model(self) -> None:
        for name in ("known", "copies-source-3", "copies-source-3.lock", "stray", "stray.lease.json", "stray.lock"):
            (self.root / name).touch()
        area = Area("build", self.root, ("known", "copies-source-[0-9]*"))
        self.assertEqual(outside_sweep.outside_entries(area), [self.root / "stray"])

    def test_a_sidecar_without_its_folder_is_its_own_row(self) -> None:
        (self.root / "gone.lock").touch()
        self.assertEqual(outside_sweep.outside_entries(Area("build", self.root, ("known",))), [self.root / "gone.lock"])

    def test_a_dead_list_pattern_with_two_stars_is_not_walked(self) -> None:
        (self.root / "dead-1").mkdir()
        value = f"{self.root}/dead-*, {self.root}/**/x"
        out = io.StringIO()
        with (mock.patch.object(conf.ConfigRead, "value", return_value=value.split(",")), redirect_stdout(out)):
            paths = list(outside_sweep.dead_paths())
        self.assertEqual(paths, [self.root / "dead-1"])
        self.assertIn("a pattern with ** is not walked", out.getvalue())


class VerdictTests(unittest.TestCase):
    root: Path = Path()
    cutoff: float = OLD + 1

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="outside-verdict-")))

    def list_tree(self) -> tuple[removal_guard.RemovalList, str]:
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        out = io.StringIO()
        with (
            mock.patch.object(conf, "path", return_value=self.root),
            mock.patch.object(outside_sweep, "areas", return_value=(Area("build", self.root, ("known",)),)),
            mock.patch.object(outside_sweep, "dead_paths", return_value=()),
            mock.patch.object(outside_sweep, "seen_record", return_value=self.root / "known"),
            mock.patch.object(finished_output, "user_process_uses", return_value=NO_USES),
            redirect_stdout(out),
        ):
            _ = outside_sweep.outside_rows(plan, self.cutoff)
        return plan, out.getvalue()

    def test_empty_tree_has_a_manual_outside_row(self) -> None:
        folder = self.root / "stray"
        (folder / "nested").mkdir(parents=True)
        make_old(folder)
        plan, printed = self.list_tree()
        self.assertIn(f"kept for a manual removal list: {folder} (sweep, outside the folder model; empty tree, NEW)", printed)
        self.assertEqual(plan.rows[folder].size, 0)
        self.assertEqual(plan.rows[folder].reason, outside_sweep.EMPTY_TREE_REASON)
        self.assertIs(sweep.row_kind(plan.rows[folder]), removal_approval.RemovalKind.OUTSIDE)

    def test_one_empty_file_keeps_the_plain_reason(self) -> None:
        folder = self.root / "stray"
        (folder / "nested").mkdir(parents=True)
        (folder / "nested" / "file").touch()
        make_old(folder)
        plan, printed = self.list_tree()
        self.assertIn(f"kept for a manual removal list: {folder} (sweep, outside the folder model, NEW)", printed)
        self.assertEqual(plan.rows[folder].reason, outside_sweep.OUTSIDE_REASON)

    def test_recent_empty_tree_stays_recent(self) -> None:
        folder = self.root / "stray"
        (folder / "nested").mkdir(parents=True)
        os.utime(folder, (OLD, OLD))
        plan, printed = self.list_tree()
        self.assertIn(f"kept {folder}: outside the folder model, NEW; {session_sweep.RECENT}", printed)
        self.assertNotIn(folder, plan.rows)

    def test_an_old_unused_entry_gives_its_size(self) -> None:
        folder = self.root / "stray"
        folder.mkdir()
        _ = (folder / "data").write_bytes(b"x" * 8192)
        make_old(folder)
        self.assertEqual(outside_sweep.entry_verdict(folder, NO_USES, self.cutoff), (folder / "data").stat().st_blocks * 512)

    def test_a_nested_bare_repository_stays(self) -> None:
        repo = self.root / "nested" / "bare"
        _ = subprocess.run(["git", "init", "-q", "--bare", str(repo)], env=fixture_git_environment(self.root),
                           check=True, capture_output=True, timeout=10)
        make_old(self.root)
        self.assertIn("a bare repository", str(outside_sweep.entry_verdict(self.root, NO_USES, self.cutoff)))

    def test_a_recent_entry_stays(self) -> None:
        folder = self.root / "stray"
        folder.mkdir()
        make_old(folder)
        (folder / "new").touch()
        self.assertEqual(outside_sweep.entry_verdict(folder, NO_USES, self.cutoff), session_sweep.RECENT)

    def test_a_used_entry_stays(self) -> None:
        folder = self.root / "stray"
        folder.mkdir()
        make_old(folder)
        uses = tmp_sweep.ProcessUsesKnown([(str(folder / "file"), 42, "opens")])
        self.assertIn("pid 42 opens", str(outside_sweep.entry_verdict(folder, uses, self.cutoff)))

    def test_an_entry_with_a_held_lock_stays(self) -> None:
        folder = self.root / ".removing-1-abc"
        folder.mkdir()
        make_old(folder)
        with (self.root / ".removing-1-abc.lock").open("w") as lock:
            # flock locks belong to one open file, so the check's own open conflicts with this one.
            fcntl.flock(lock, fcntl.LOCK_EX)
            verdict = outside_sweep.entry_verdict(folder, NO_USES, self.cutoff)
        self.assertEqual(verdict, "a process holds its lock")

    def test_a_clone_with_unsaved_work_stays(self) -> None:
        clone = self.root / "port-gate-tree"
        environment = fixture_git_environment(self.root)
        _ = subprocess.run(["git", "init", "-q", str(clone)], env=environment, check=True, capture_output=True, timeout=10)
        _ = (clone / "tracked.txt").write_text("tracked\n")
        _ = commit_repository(clone, "fixture", env=environment)
        _ = (clone / "work.txt").write_text("not committed\n")
        make_old(clone)
        verdict = outside_sweep.entry_verdict(clone, NO_USES, self.cutoff)
        self.assertIsInstance(verdict, str)
        self.assertIn(session_sweep.SessionKeepReason.GIT_WORK.value, str(verdict))


class OutsideProofTests(unittest.TestCase):
    """The sweep reports entries outside the model in bubblewrap and removes none of them, in both modes."""

    def run_sweep(self, mode: str) -> tuple[RemovalSandbox, str]:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-outside-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        sandbox.set_areas(build="sccache")
        set_removal_mode(sandbox.host_path(sandbox.home / "config/build_folders.conf"), mode)
        build = sandbox.host_path(Path("/build"))
        for name in ("archive", "ARCHIVE.lock", "slot"):
            (build / name).touch()
        for name in ("stray-old", "stray-new", ".removing-1-abc"):
            (build / name).mkdir()
            _ = (build / name / "data").write_text("canary\n")
        (build / ".removing-1-abc.lease.json").touch()
        for name in ("stray-old", ".removing-1-abc", ".removing-1-abc.lease.json"):
            make_old(build / name)
        result = sandbox.python("-c", LEFTOVER_PROOF, str(LINUX_CHECKOUT))
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        for name in ("stray-old", ".removing-1-abc"):
            self.assertIn(f"kept for a manual removal list: /build/{name} (sweep, {outside_sweep.OUTSIDE_REASON}, NEW)",
                          printed)
        self.assertIn(f"kept /build/stray-new: {outside_sweep.OUTSIDE_REASON}, NEW; {session_sweep.RECENT}", printed)
        self.assertNotIn(".lease.json", printed)
        for name in ("archive", "ARCHIVE.lock", "slot"):
            self.assertNotIn(f"/build/{name}", printed)
        for name in ("stray-old", "stray-new", ".removing-1-abc"):
            self.assertEqual((build / name / "data").read_text(), "canary\n", name)
        return sandbox, printed

    def test_report_mode_lists_each_entry_outside_the_model(self) -> None:
        _ = self.run_sweep("report")

    def test_remove_mode_with_every_approval_removes_nothing_outside_the_model(self) -> None:
        _, printed = self.run_sweep("remove")
        self.assertNotIn("removed '/build/stray", printed)
        self.assertNotIn("removed '/build/.removing", printed)


class OutsideKindTests(unittest.TestCase):
    def test_an_outside_row_is_of_the_outside_kind_and_cannot_be_approved(self) -> None:
        row = removal_guard.ListedEntry(removal_guard.Tool.BUILD, Path("/build/stray"), Path("/build/stray"), 1,
                                        removal_guard.UnknownMaker.NO_EVIDENCE, outside_sweep.OUTSIDE_REASON, "", 1)
        self.assertIs(sweep.row_kind(row), removal_approval.RemovalKind.OUTSIDE)
        self.assertFalse(sweep.proof_state(removal_approval.RemovalKind.OUTSIDE)[1])
