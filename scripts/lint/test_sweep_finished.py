"""Check that the unused-folder sweep handles finished worktree output, and prove it in the platform sandbox."""
from __future__ import annotations

import fcntl
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, ExitStack, redirect_stdout
from functools import partial
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.agents.remote import local_machine
from scripts.lib import build_copies, build_folders, conf, copy_record, finished_output, git_files, removal_guard
from scripts.lib.build_copies_test_support import private_copy_config
from scripts.lib.git_test_support import commit_repository
from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, RemovalSandbox
from scripts.lint import sweep
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.lint.test_removal_bwrap import CANARY
from scripts.production import staff
from scripts.worktree import finished_worktrees, worktree_records

HOLD = """
import os
import sys

os.chdir(sys.argv[1])
print("ready", flush=True)
_ = sys.stdin.read()
"""


def output(build: Path, name: str, repo: str = "proof", unit: str = "unit") -> Path:
    path = build / repo / unit / name
    (path / "debug").mkdir(parents=True)
    _ = (path / "debug" / "output").write_text(CANARY)
    return path


class FinishedFolderTests(unittest.TestCase):
    build: Path = Path()
    worktrees: Path = Path()
    assessed: list[tuple[Path, str]] = []

    @override
    def setUp(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-finished-"))).resolve()
        self.worktrees = base / "worktrees"
        environment = config_environment(base / "config")
        _ = write_config_fixture(Path(environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.workspace={self.worktrees}\nremoval.mode=report\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {**environment, "HOME": str(base)})))
        self.build = build_folders.build_root()
        self.assessed = []

    def assess(self, guard: removal_guard.RemovalGuard, path: Path,
               plan: removal_guard.RemovalList | removal_guard.ListMode, reason: str,
               uses: Mapping[str, sweep.TargetUse] | None = None, *,
               check_use: Callable[
                   [Path, removal_guard.RemovalGuard, Mapping[str, sweep.TargetUse] | None], str,
               ] = finished_output.form_folder_use,
               on_failure: Callable[[Path, finished_output.SweepFailure], None]
               = finished_output.ignore_sweep_failure) -> None:
        del guard, plan, uses, check_use, on_failure
        self.assessed.append((path, reason))

    def sweep(self, guard: object = None) -> str:
        text = io.StringIO()
        read = (mock.patch.object(removal_guard, "read", side_effect=guard) if isinstance(guard, Exception)
                else mock.patch.object(removal_guard, "read", return_value=guard))
        with read, mock.patch.object(finished_output, "assess_whole_folder", self.assess), redirect_stdout(text):
            self.assertEqual(sweep.sweep_unused_folders(False, now=time.time(), lint_settings=conf.read("lint")), 0)
        return text.getvalue()

    def test_only_output_of_a_removed_worktree_is_assessed(self) -> None:
        (self.worktrees / "proof" / "unit" / "present").mkdir(parents=True)
        gone = output(self.build, "gone")
        for name, unit, repo in (("present", "unit", "proof"), ("hidden", ".hidden", "proof"),
                                 ("other", "unit", "test-runs"), ("7", "unit", "proof")):
            _ = output(self.build, name, repo=repo, unit=unit)
        (self.build / "proof" / "unit" / "link").symlink_to(gone)
        _ = self.sweep()
        self.assertEqual(self.assessed, [(gone, finished_output.FINISHED_REASON)])

    def test_finished_claude_output_is_listed_while_live_output_stays(self) -> None:
        (self.worktrees / "claude" / "unit" / "present").mkdir(parents=True)
        gone = output(self.build, "gone", repo="claude")
        present = output(self.build, "present", repo="claude")
        host = conf.local_host_key_name()
        _ = write_config_fixture(conf.path("build_folders"),
                                 f"removal.path_templates.{host}={self.build}/<repo>/<unit>/<short>\n")
        names = removal_guard.KnownNames(frozenset({"claude"}), frozenset({"unit"}))
        guard = removal_guard.read(build_top=self.build, names=names, mount_reader=lambda: (Path("/"), self.build))
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        assess = partial(finished_output.assess_whole_folder, check_use=lambda _path, _guard, _uses: "")
        with (mock.patch.object(removal_guard, "read", return_value=guard),
              mock.patch.object(finished_output, "process_uses", return_value={}),
              mock.patch.object(finished_output, "assess_whole_folder", assess),
              redirect_stdout(io.StringIO())):
            result = finished_output.finished_build_folders(self.build, plan, time.time() - 86400)
        self.assertEqual(result.worktree_outputs, (gone,))
        self.assertEqual(list(plan.rows), [gone])
        self.assertEqual(plan.rows[gone].reason, finished_output.FINISHED_REASON)
        for folder in (gone, present):
            self.assertEqual((folder / "debug" / "output").read_text(), CANARY)

    def test_a_repository_without_a_worktree_folder_assesses_nothing(self) -> None:
        _ = output(self.build, "gone")
        _ = self.sweep()
        self.assertEqual(self.assessed, [])

    def test_a_refused_guard_keeps_every_finished_folder(self) -> None:
        (self.worktrees / "proof").mkdir(parents=True)
        for name in ("one", "two"):
            _ = output(self.build, name)
        printed = self.sweep(removal_guard.Refused(removal_guard.RefusalReason.UNAVAILABLE_STAFF))
        self.assertIn("kept 2 finished build folders: ", printed)
        self.assertEqual(self.assessed, [])


GIT_ENVIRONMENT = {
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid", "GIT_COMMITTER_NAME": "Fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
}
FINISHED = ("landed",)
# synced is a worktree with no commit that a fast-forward put on main.
KEPT = ("home", "fresh", "synced", "changed", "ahead")


class FinishedWorktreeTests(unittest.TestCase):
    source: Path = Path()
    workspace: Path = Path()
    config: Path = Path()
    base: Path = Path()

    @override
    def setUp(self) -> None:
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-worktrees-"))).resolve()
        self.workspace = self.base / "worktrees"
        self.source = self.base / "source"
        environment = config_environment(self.base / "config")
        self.config = Path(environment["CONF_DIR"]) / "build_folders.conf"
        staff = self.base / "staff.json"
        showrunner, unit = "33333333-3333-4333-8333-333333333333", "22222222-2222-4222-8222-222222222222"
        units = self.workspace / "proof/unit"
        _ = staff.write_text(json.dumps({"schema": 2, "rows": [
            {"id": showrunner, "parent": None, "kind": "showrunner", "name": "proof"},
            {"id": unit, "parent": showrunner, "kind": "unit", "name": "unit", "unit_type": "direct",
             "worktree": {"machine": local_machine(), "path": str(units / "home"), "state": "present"}},
        ]}))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            **environment, **GIT_ENVIRONMENT, "HOME": str(self.base), "STAFF_FILE": str(staff),
            "BUILDLOG_DIR": str(self.base / "buildlog"),
        })))
        origin = self.base / "proof.git"
        self.git(self.base, "init", "-q", "--bare", "--initial-branch=main", str(origin))
        self.git(self.base, "clone", "-q", str(origin), str(self.source))
        self.git(self.source, "commit", "-q", "--allow-empty", "-m", "Create the fixture")
        self.git(self.source, "push", "-q", "origin", "main")
        for name in (*FINISHED, *KEPT):
            self.git(self.source, "worktree", "add", "-q", "--detach", str(units / name), "origin/main")
        self.git(units / "landed", "commit", "-q", "--allow-empty", "-m", "Land the work")
        self.git(units / "landed", "push", "-q", "origin", "HEAD:main")
        self.git(units / "synced", "fetch", "-q", "origin")
        self.git(units / "synced", "merge", "-q", "--ff-only", "origin/main")
        _ = (units / "changed/new.txt").write_text(CANARY)
        self.git(units / "ahead", "commit", "-q", "--allow-empty", "-m", "Keep a local commit")

    def git(self, path: Path, *arguments: str) -> None:
        result = subprocess.run(["git", "-C", str(path), *arguments], capture_output=True, text=True, timeout=30,
                                check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def sweep(self, mode: str) -> str:
        settings = (f"roots.workspace={self.workspace}\nmain_checkout.proof={self.source}\n",
                    f"removal.mode={mode}\n")
        _ = write_config_fixture(self.config, "".join(settings))
        text = io.StringIO()
        # A fixed process scan: on a busy machine a thread in exit can make the live scan unreadable.
        scan = finished_worktrees.ProcessDirectoriesRead((self.base,))
        with (mock.patch.object(finished_worktrees, "linux_process_directories", return_value=scan),
              mock.patch.object(finished_worktrees, "mac_process_directories", return_value=scan),
              redirect_stdout(text)):
            status = sweep.sweep_unused_folders(False, now=time.time(), lint_settings=conf.read("lint"))
        self.assertEqual(status, 0, text.getvalue())
        return text.getvalue()

    def test_report_mode_lists_only_a_landed_worktree(self) -> None:
        printed = self.sweep("report")
        units = self.workspace / "proof/unit"
        for name in FINISHED:
            self.assertIn(f"kept for a manual removal list: {units / name} (sweep, finished worktree)", printed)
        for name in KEPT:
            self.assertNotIn(f"{units / name} ", printed)
        for name in (*FINISHED, *KEPT):
            self.assertTrue((units / name / ".git").exists(), name)

    def test_remove_mode_removes_only_the_finished_worktree_and_records_it(self) -> None:
        printed = self.sweep("remove")
        units = self.workspace / "proof/unit"
        for name in FINISHED:
            self.assertIn(f"removed worktree {str(units / name)!r}", printed)
            self.assertFalse((units / name).exists(), name)
        for name in KEPT:
            self.assertTrue((units / name / ".git").exists(), name)
        self.assertEqual((units / "changed/new.txt").read_text(), CANARY)
        records = "".join(path.read_text() for path in (self.base / "buildlog").rglob("*.jsonl"))
        self.assertIn('"finished worktree"', records)

    def test_remove_mode_keeps_a_worktree_that_became_a_unit_home_after_the_list(self) -> None:
        units = self.workspace / "proof/unit"
        listed = sweep.finished_worktree_rows

        def list_then_move_home(
                plan: removal_guard.RemovalList | removal_guard.ListMode, *,
                scope: finished_output.SweepScope = finished_output.ALL_SWEEP_FOLDERS) -> list[sweep.FinishedWorktree]:
            rows = listed(plan, scope=scope)
            staff = Path(os.environ["STAFF_FILE"])
            _ = staff.write_text(staff.read_text().replace(str(units / "home"), str(units / "landed")))
            return rows

        with mock.patch.object(sweep, "finished_worktree_rows", list_then_move_home):
            printed = self.sweep("remove")
        self.assertIn(f"kept {str(units / 'landed')!r}: it is no longer a finished worktree", printed)
        self.assertTrue((units / "landed/.git").exists())


    def test_retirement_reads_only_worktrees_in_the_selected_unit(self) -> None:
        unit = self.workspace / "proof/unit"
        other = unit.with_name("other") / "landed"
        self.git(self.source, "worktree", "add", "-q", "--detach", str(other), "origin/main")
        _ = write_config_fixture(self.config, f"roots.workspace={self.workspace}\nmain_checkout.proof={self.source}\n")
        args = ["--unused-folders", "--repo", str(self.source), "--unit", "unit"]
        for mode in ("report", "remove"):
            with self.subTest(mode=mode):
                _ = write_config_fixture(self.config, f"removal.mode={mode}\n")
                scan = finished_worktrees.ProcessDirectoriesRead((self.base,))
                with (mock.patch.object(finished_worktrees, "linux_process_directories", return_value=scan),
                      mock.patch.object(finished_worktrees, "mac_process_directories", return_value=scan),
                      mock.patch.object(git_files, "at", wraps=git_files.at) as checkout,
                      mock.patch.object(worktree_records, "checkout_record", wraps=worktree_records.checkout_record) as record,
                      mock.patch.object(sweep, "send_sweep_keep"), redirect_stdout(io.StringIO()) as printed):
                    self.assertEqual(sweep.main(args), 0, printed.getvalue())
                self.assertTrue(record.call_count)
                self.assertTrue(all(cast(Path, call.args[0]).parent == unit for call in record.call_args_list))
                self.assertTrue(all(path == self.source or path.parent == unit
                                    for path in (cast(Path, call.args[0]) for call in checkout.call_args_list)))
                self.assertEqual((unit / "landed").is_dir(), mode == "report")
                self.assertTrue(other.is_dir())

    def test_retirement_keeps_a_home_recorded_through_a_symlink_in_remove_mode(self) -> None:
        unit = self.workspace / "proof/unit"
        self.git(unit / "synced", "commit", "-q", "--allow-empty", "-m", "Land the second worktree")
        self.git(unit / "synced", "push", "-q", "origin", "HEAD:main")
        alias = self.base / "unit-alias"
        alias.symlink_to(unit, target_is_directory=True)
        staff_file = Path(os.environ["STAFF_FILE"])
        _ = staff_file.write_text(staff_file.read_text().replace(str(unit / "home"), str(alias / "landed")))
        _ = write_config_fixture(self.config, "".join((
            f"roots.workspace={self.workspace}\nmain_checkout.proof={self.source}\n", "removal.mode=remove\n")))
        scan = finished_worktrees.ProcessDirectoriesRead((self.base,))
        with (mock.patch.object(finished_worktrees, "linux_process_directories", return_value=scan),
              mock.patch.object(finished_worktrees, "mac_process_directories", return_value=scan),
              mock.patch.object(sweep, "send_sweep_keep"), redirect_stdout(io.StringIO()) as printed):
            self.assertEqual(sweep.main(["--unused-folders", "--repo", str(self.source), "--unit", "unit"]),
                             0, printed.getvalue())
        self.assertTrue((unit / "landed/.git").exists(), printed.getvalue())
        self.assertFalse((unit / "synced").exists(), printed.getvalue())

    def test_retirement_accepts_a_symlinked_gitdir_back_pointer(self) -> None:
        unit = self.workspace / "proof/unit"
        checkout = unit / "landed"
        registration = git_files.at(checkout).git_dir
        pointer = registration / "gitdir"
        saved = pointer.rename(registration / "gitdir-target")
        pointer.symlink_to(saved.name)
        self.assertTrue(finished_worktrees.matches_repository(
            checkout, git_files.at(self.source).common_dir, require_registration=True))
        _ = saved.write_text(str(unit / "home/.git") + "\n")
        self.assertFalse(finished_worktrees.matches_repository(
            checkout, git_files.at(self.source).common_dir, require_registration=True))


class FinishedNumberedCopyTests(unittest.TestCase):
    root: Path = Path()
    source: Path = Path()
    settings: Path = Path()
    commit: str = ""
    now: float = 0

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-copies-"))).resolve()
        configuration = private_copy_config(self.root)
        self.settings = configuration.settings
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            **configuration.environment,
            "HOME": str(self.root),
            "STAFF_FILE": str(self.root / "staff.json"),
            "BUILDLOG_DIR": str(self.root / "buildlog"),
        })))
        self.source = self.root / "proof"
        self.source.mkdir()
        _ = subprocess.run(["git", "init", "-q", str(self.source)], check=True, timeout=30)
        _ = subprocess.run(["git", "-C", str(self.source), "remote", "add", "origin",
                            "git@example.invalid:group/proof.git"], check=True, timeout=30)
        _ = (self.source / "source.txt").write_text(CANARY)
        self.commit = commit_repository(self.source, "Create the fixture")
        self.now = time.time()

    def idle_copy(self, number: int) -> Path:
        with build_copies.take_copy(self.source, self.commit, showrunner="proof", unit="unit",
                                    work="sweep", purpose="test",
                                    selection=build_copies.ExactCopyRequest(number)) as copy:
            path = copy.path
        old = self.now - 10 * sweep.DAY_SECONDS
        os.utime(path / build_folders.COPY_USE_STAMP, (old, old))
        return path

    def run_sweep(self, mode: str, *, dry_run: bool = False) -> tuple[int, str]:
        _ = write_config_fixture(self.settings, f"removal.mode={mode}\n")
        with redirect_stdout(io.StringIO()) as output:
            status = sweep.sweep_unused_folders(dry_run, now=self.now, lint_settings=conf.read("lint"))
        return status, output.getvalue()

    def records(self) -> str:
        return "".join(path.read_text() for path in (self.root / "buildlog").rglob("*.jsonl"))

    def test_report_lists_an_idle_numbered_copy_without_removing_it(self) -> None:
        path = self.idle_copy(1)
        with mock.patch.object(build_copies, "remove_numbered_copy") as remove:
            status, printed = self.run_sweep("report")
            self.assertEqual(status, 0, printed)
            self.assertIn(f"kept for a manual removal list: {path} (sweep, expired build folder)", printed)
            lists = list((self.root / removal_guard.LIST_DIRECTORY).glob("*.jsonl"))
            self.assertEqual(len(lists), 1)
            row = removal_guard.ListedEntry.parse(lists[0].read_text().strip())
            self.assertEqual((row.path, row.reason, row.fingerprint), (path, "expired build folder", ""))

            status, printed = self.run_sweep("remove", dry_run=True)
            self.assertEqual(status, 0, printed)
            self.assertIn(f"kept for a manual removal list: {path} (sweep, expired build folder)", printed)
            self.assertFalse(any(line.startswith("removal list: ") for line in printed.splitlines()))
        remove.assert_not_called()
        self.assertTrue(path.is_dir())
        self.assertNotIn('"copy release"', self.records())

    def test_report_notices_a_repeated_fixed_folder_refusal_without_removal(self) -> None:
        path = self.idle_copy(1)
        protected = path / "fixed"
        protected.mkdir()
        with (mock.patch.object(build_folders, "hold_child_leases",
                                side_effect=build_folders.FixedBuildFolderRemovalRefused(protected)),
              mock.patch.object(build_copies, "remove_numbered_copy") as remove,
              mock.patch.object(sweep, "send_sweep_keep") as send):
            for count in (0, 1):
                status, printed = self.run_sweep("report")
                self.assertEqual(status, 0, printed)
                self.assertEqual(send.call_count, count)
            remove.assert_not_called()
        self.assertTrue(protected.is_dir())

    def test_retirement_keeps_a_possible_borrower_without_opening_its_checkout(self) -> None:
        path = self.idle_copy(1)
        nested = path / "source"
        _ = subprocess.run(["git", "clone", str(self.source), str(nested)], check=True, timeout=30)
        _ = subprocess.run(["git", "-C", str(nested), "remote", "set-url", "origin",
                            "git@example.invalid:group/proof.git"], check=True, timeout=30)
        with build_copies.take_copy(nested, self.commit, showrunner="proof", unit="other",
                                    work="borrower", purpose="test") as copy:
            borrower = copy.path
        _ = write_config_fixture(self.settings, f"main_checkout.proof={self.source}\n")
        home = copy_record.worktree_root() / "proof/unit/home"
        parent_id = staff.StaffId("33333333-3333-4333-8333-333333333333")
        unit_id = staff.StaffId("22222222-2222-4222-8222-222222222222")
        parent = staff.StaffRow(parent_id, "showrunner", "proof", staff.STAFF_ROOT, current_session=parent_id)
        unit = staff.StaffRow(unit_id, "unit", "unit", staff.ReportsTo(parent_id), current_session=unit_id,
                             worktree=staff.RemovedWorktree(local_machine(), home))
        scope = finished_output.RetiringUnitSweep(
            self.source, unit_home=home, staff_record=staff.StaffSnapshot((parent, unit)))
        with (mock.patch.object(git_files, "at", wraps=git_files.at) as read,
              redirect_stdout(io.StringIO()) as printed):
            result = finished_output.remove_finished_numbered_copy(
                finished_output.FinishedNumberedCopy(path, scope), cutoff=self.now)
        self.assertEqual(result, 1, printed.getvalue())
        self.assertTrue(path.is_dir())
        self.assertTrue(borrower.is_dir())
        self.assertTrue(all(cast(Path, call.args[0]) != borrower for call in read.call_args_list))

    def test_report_notices_a_repeated_protected_mount_without_removal(self) -> None:
        path = self.idle_copy(1)
        before = (path / "source.txt").read_bytes(), build_folders.lease_path(path).read_bytes()
        with (mock.patch.object(build_folders, "may_remove_folder_tree", return_value=False) as guard,
              mock.patch.object(build_copies, "remove_numbered_copy") as remove,
              mock.patch.object(sweep, "send_sweep_keep") as send):
            for expected in (0, 1):
                status, printed = self.run_sweep("report")
                self.assertEqual(status, 0, printed)
                self.assertEqual(send.call_count, expected)
            self.assertEqual(guard.call_count, 2)
        remove.assert_not_called()
        assert send.call_args is not None
        self.assertEqual(send.call_args.args[0], path)
        self.assertEqual(send.call_args.args[2], f"{path}: the folder or a mount is protected")
        self.assertEqual((path / "source.txt").read_bytes(), before[0])
        self.assertEqual(build_folders.lease_path(path).read_bytes(), before[1])
        self.assertNotIn('"copy release"', self.records())

    def test_remove_mode_removes_an_idle_numbered_copy_and_records_it(self) -> None:
        path = self.idle_copy(1)
        with mock.patch.object(build_copies, "remove_numbered_copy", wraps=build_copies.remove_numbered_copy) as remove:
            status, printed = self.run_sweep("remove")
        self.assertEqual(status, 0, printed)
        unused_days = conf.read_or_repository("build_folders").whole("folders.unused_days")
        remove.assert_called_once_with(path, unused_before=self.now - unused_days * sweep.DAY_SECONDS, borrower_unit=None)
        self.assertIn(f"removed numbered copy {str(path)!r}\n", printed)
        for removed in (path, path.with_suffix(".lock"), build_folders.lease_path(path)):
            self.assertFalse(os.path.lexists(removed), removed)
        records = self.records()
        self.assertIn('"copy release"', records)
        self.assertIn(str(path), records)

    def test_remove_mode_keeps_a_copy_refused_by_the_claim_and_continues(self) -> None:
        busy = self.idle_copy(1)
        free = self.idle_copy(2)
        claim = build_copies.claim_unused_build_folder

        def claim_copy(path: Path, *, borrower_unit: Path | None = None)
                       ) -> AbstractContextManager[build_copies.ClaimedBuildFolder]:
            if path == busy:
                raise build_copies.BuildFolderInUse("copy started after listing")
            return claim(path, borrower_unit=borrower_unit)

        with mock.patch.object(build_copies, "claim_unused_build_folder", side_effect=claim_copy) as claim_again:
            status, printed = self.run_sweep("remove")
        self.assertEqual(status, 1, printed)
        self.assertEqual(claim_again.call_args_list, [mock.call(busy, borrower_unit=None), mock.call(free, borrower_unit=None)])
        self.assertIn(f"kept {str(busy)!r}: copy started after listing\n", printed)
        self.assertIn(f"removed numbered copy {str(free)!r}\n", printed)
        self.assertTrue(busy.is_dir())
        self.assertFalse(free.exists())
        records = self.records()
        self.assertIn(str(free), records)
        self.assertNotIn(str(busy), records)

    def test_remove_mode_keeps_a_copy_used_after_listing(self) -> None:
        path = self.idle_copy(1)
        claim = build_copies.claim_unused_build_folder

        def claim_after_use(candidate: Path, *, borrower_unit: Path | None = None)
                            ) -> AbstractContextManager[build_copies.ClaimedBuildFolder]:
            os.utime(candidate / build_folders.COPY_USE_STAMP, (self.now, self.now))
            return claim(candidate, borrower_unit=borrower_unit)

        with mock.patch.object(build_copies, "claim_unused_build_folder", side_effect=claim_after_use) as claim_again:
            status, printed = self.run_sweep("remove")
        claim_again.assert_called_once_with(path, borrower_unit=None)
        self.assertEqual(status, 0, printed)
        self.assertIn(f"kept {str(path)!r}:", printed)
        self.assertIn("expiry cutoff", printed)
        self.assertTrue(path.is_dir())
        self.assertNotIn('"copy release"', self.records())

    def assert_registration_cleanup_failure_records_copy(self, failure: Exception) -> None:
        path = self.idle_copy(1)
        record = build_folders.numbered_copy_record(path)
        assert isinstance(record, build_folders.NumberedCopySource)

        with mock.patch.object(build_copies, "_remove_worktree_entry", side_effect=failure) as cleanup:
            status, printed = self.run_sweep("remove")
        cleanup.assert_called_once_with(record, frozenset(), borrower_unit=None)
        self.assertEqual(status, 1, printed)
        self.assertFalse(path.exists())
        self.assertTrue(record.git_directory.is_dir())
        self.assertIsInstance(build_folders.numbered_copy_record(path), build_folders.NumberedCopyRemovalPending)
        records = self.records()
        self.assertIn('"copy release"', records)
        self.assertIn(str(path), records)
        self.assertNotIn(f"removed numbered copy {str(path)!r}\n", printed)
        self.assertIn(f"kept Git entry for {str(path)!r}: {failure}\n", printed)

    def test_remove_mode_records_a_copy_when_git_registration_cleanup_fails(self) -> None:
        self.assert_registration_cleanup_failure_records_copy(build_copies.CopyGitFailure("Git cleanup failed"))

    def test_remove_mode_records_a_copy_when_git_registration_file_is_missing(self) -> None:
        self.assert_registration_cleanup_failure_records_copy(FileNotFoundError("Git entry file is missing"))

    def test_remove_mode_keeps_a_copy_when_folder_removal_fails(self) -> None:
        path = self.idle_copy(1)
        failure = OSError("cannot remove the checkout")
        with mock.patch.object(build_folders, "_remove_build_folder", side_effect=failure):
            status, printed = self.run_sweep("remove")
        self.assertEqual(status, 1, printed)
        self.assertIn(f"kept {str(path)!r}: {failure}\n", printed)
        self.assertTrue(path.is_dir())
        self.assertNotIn('"copy release"', self.records())

    def test_remove_mode_notices_a_repeated_guard_refusal_after_the_claim(self) -> None:
        path = self.idle_copy(1)
        with (mock.patch.object(build_folders, "_remove_build_folder",
                                return_value=build_folders.FolderRemovalResult.PROTECTED),
              mock.patch.object(sweep, "send_sweep_keep") as send):
            for expected in (0, 1):
                status, printed = self.run_sweep("remove")
                self.assertEqual(status, 1, printed)
                self.assertEqual(send.call_count, expected)
        assert send.call_args is not None
        self.assertEqual(send.call_args.args[0], path)
        self.assertEqual(send.call_args.args[2], f"{path}: the guarded removal kept the copy")
        self.assertTrue(path.is_dir())
        self.assertNotIn('"copy release"', self.records())

    def test_remove_mode_sends_no_notice_when_a_lease_arrives_after_the_claim(self) -> None:
        path = self.idle_copy(1)
        expired_folder = build_folders.expired_folder
        with mock.patch.object(sweep, "send_sweep_keep") as send:
            for _ in range(2):
                with ExitStack() as leases:
                    reads = 0

                    def take_late_lease(candidate: Path, *, cutoff: float) -> bool:
                        nonlocal reads
                        expired = expired_folder(candidate, cutoff=cutoff)
                        reads += 1
                        if reads == 2:
                            lease = leases.enter_context(build_folders.folder_removal_lease(candidate))
                            self.assertIsInstance(lease, build_folders.HeldFolderRemovalLease)
                        return expired

                    with mock.patch.object(build_folders, "expired_folder", side_effect=take_late_lease):
                        status, printed = self.run_sweep("remove")
                    self.assertEqual(status, 1, printed)
                    self.assertEqual(reads, 2)
                self.assertTrue(path.is_dir())
        send.assert_not_called()
        self.assertNotIn('"copy release"', self.records())

    def test_remove_mode_finishes_a_saved_removal_with_a_recent_use_stamp(self) -> None:
        path = self.idle_copy(1)
        os.utime(path / build_folders.COPY_USE_STAMP, (self.now, self.now))
        record = build_folders.numbered_copy_record(path)
        assert isinstance(record, build_folders.NumberedCopySource)
        with build_folders.folder_removal_lease(path):
            build_folders.mark_numbered_copy_removal(record)

        status, printed = self.run_sweep("remove")
        self.assertEqual(status, 0, printed)
        self.assertIn(f"{path} (sweep, saved numbered copy removal)", printed)
        self.assertIn(f"removed numbered copy {str(path)!r}\n", printed)
        for entry in (path, record.git_directory, build_folders.lease_path(path), path.with_suffix(".lock")):
            self.assertFalse(os.path.lexists(entry), entry)
        records = self.records()
        self.assertIn('"copy release"', records)
        self.assertIn(str(path), records)

    @unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
    def test_remove_mode_removes_an_idle_numbered_copy_in_bubblewrap(self) -> None:
        sandbox = RemovalSandbox(self.root / "sandbox")
        sandbox.configure()
        outside = sandbox.outside.read_bytes()
        git = shutil.which("git")
        assert git is not None
        result = sandbox.python(
            "-c", """
import os
import sys
import unittest

sys.path.insert(0, sys.argv.pop(1))
os.environ["PATH"] = sys.argv.pop(1) + os.pathsep + os.environ["PATH"]
unittest.main(module=None)
""",
            str(LINUX_CHECKOUT), str(Path(git).resolve().parent),
            "scripts.lint.test_sweep_finished.FinishedNumberedCopyTests."
            + "test_remove_mode_removes_an_idle_numbered_copy_and_records_it",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Ran 1 test", result.stderr)
        self.assertEqual(sandbox.outside.read_bytes(), outside)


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
PRIVATE = Path("/build/proof/unit")
BUSY = {
    "busy-cwd": "pid ",
    "busy-cargo": "the Cargo lock is busy: ",
    "busy-lease": "the folder or a child holds a lease",
}


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class FinishedFolderProofTests(unittest.TestCase):
    def run_sweep(self, mode: str) -> tuple[RemovalSandbox, dict[str, Path], str]:
        """Run the sweep in the sandbox with free, busy and linked folders."""
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-finished-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        settings = sandbox.host_path(sandbox.home / "config/build_folders.conf")
        text = settings.read_text()
        self.assertIn("\nremoval.mode=report\n", text)
        _ = settings.write_text(text.replace("\nremoval.mode=report\n", f"\nremoval.mode={mode}\n"))
        outside = sandbox.outside.read_bytes()
        build = sandbox.host_path(Path("/build"))
        sandbox.host_path(sandbox.home / "worktrees/proof/unit/merged").mkdir(parents=True)
        folders = {name: output(build, name) for name in ("gone", *BUSY, "merged")}
        folders["test-runs"] = output(build, "one", repo="test-runs", unit="run")
        folders["copy"] = output(build, "7")
        keep = sandbox.host_path(sandbox.home / "keep.txt")
        _ = keep.write_text(CANARY)
        (folders["gone"] / "escape").symlink_to(sandbox.home / "keep.txt")
        (build / "proof" / "unit" / "link").symlink_to(sandbox.home)
        # Cargo makes the .fingerprint folder of a build tree right after it takes the tree lock.
        (folders["busy-cargo"] / "debug" / ".fingerprint").mkdir()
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
        self.assertIn(f"would remove {PRIVATE / 'gone'}: ", printed)
        for name, reason in BUSY.items():
            self.assertIn(f"kept {str(PRIVATE / name)!r}: {reason}", printed)
        for name in (*BUSY, "merged"):
            self.assertNotIn(f"would remove {PRIVATE / name}:", printed)
        self.assertNotIn("/build/test-runs", printed)
        self.assertNotIn(f"{PRIVATE / 'link'}:", printed)
        lists = list(sandbox.host_path(sandbox.home / removal_guard.LIST_DIRECTORY).glob("*.jsonl"))
        self.assertEqual(len(lists), 1, printed)
        rows = [removal_guard.ListedEntry.parse(line) for line in lists[0].read_text().splitlines()]
        self.assertEqual([(row.path, row.reason) for row in rows], [(PRIVATE / "gone", finished_output.FINISHED_REASON)])
        self.assertTrue(rows[0].fingerprint)
        self.assertEqual(keep.read_text(), CANARY)
        self.assertEqual(sandbox.outside.read_bytes(), outside)
        for name, path in folders.items():
            if name != "gone":
                self.assertEqual((path / "debug" / "output").read_text(), CANARY, path)
        return sandbox, folders, printed

    def test_report_mode_lists_only_free_finished_output_and_removes_nothing(self) -> None:
        _, folders, printed = self.run_sweep("report")
        self.assertNotIn("removed ", printed)
        self.assertEqual((folders["gone"] / "debug" / "output").read_text(), CANARY)

    def test_remove_mode_removes_only_free_finished_output_and_records_it(self) -> None:
        sandbox, folders, printed = self.run_sweep("remove")
        self.assertIn(f"removed {str(PRIVATE / 'gone')!r}", printed)
        self.assertFalse(folders["gone"].exists())
        self.assertTrue((folders["gone"].parent / "link").is_symlink())
        records = "".join(path.read_text() for path in sandbox.host_path(sandbox.home / "buildlog").rglob("*.jsonl"))
        self.assertIn('"finished worktree"', records)
        self.assertIn(str(PRIVATE / "gone"), records)



WORKTREE_PROOF = """
import os
from pathlib import Path
import subprocess
import sys

checkout, tools = sys.argv[1:]
os.environ["PATH"] = tools + ":" + os.environ["PATH"]
os.environ.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Proof",
                   "GIT_AUTHOR_EMAIL": "proof@example.invalid", "GIT_COMMITTER_NAME": "Proof",
                   "GIT_COMMITTER_EMAIL": "proof@example.invalid"})
home = Path.home()


def git(path, *arguments):
    return subprocess.run(["git", "-C", str(path), *arguments], check=True, capture_output=True,
                          text=True).stdout.strip()


source = home / "rust/proof"
git(home, "init", "-q", "--bare", "--initial-branch=main", str(home / "proof.git"))
git(source, "remote", "set-url", "origin", str(home / "proof.git"))
(source / "escape").symlink_to(home / "keep.txt")
git(source, "add", "escape")
git(source, "commit", "-q", "-m", "Link outside the worktree")
git(source, "push", "-q", "origin", "main")
units = home / "worktrees/proof/unit"
for name in ("landed", "changed", "fresh"):
    git(source, "worktree", "add", "-q", "--detach", str(units / name), "origin/main")
git(units / "landed", "commit", "-q", "--allow-empty", "-m", "Land the work")
git(units / "landed", "push", "-q", "origin", "HEAD:main")
(units / "changed/new.txt").write_text("keep")
result = subprocess.run([str(Path(checkout) / "scripts/lib/py"), str(Path(checkout) / "scripts/lint/sweep.py"),
                         "--unused-folders"], capture_output=True, text=True)
print(result.stdout, end="")
print(result.stderr, end="", file=sys.stderr)
raise SystemExit(result.returncode)
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class FinishedWorktreeProofTests(unittest.TestCase):
    def test_remove_mode_removes_only_the_finished_worktree(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sweep-worktree-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        settings = sandbox.host_path(sandbox.home / "config/build_folders.conf")
        text = settings.read_text()
        self.assertIn("\nremoval.mode=report\n", text)
        _ = settings.write_text(text.replace("\nremoval.mode=report\n", "\nremoval.mode=remove\n"))
        keep = sandbox.host_path(sandbox.home / "keep.txt")
        _ = keep.write_text(CANARY)
        outside = sandbox.outside.read_bytes()
        git = shutil.which("git")
        assert git is not None
        result = sandbox.python("-c", WORKTREE_PROOF, str(LINUX_CHECKOUT), str(Path(git).parent))
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, printed)
        units = sandbox.home / "worktrees/proof/unit"
        self.assertIn(f"removed worktree {str(units / 'landed')!r}", printed)
        local = sandbox.host_path(units)
        self.assertFalse((local / "landed").exists())
        self.assertTrue((local / "fresh" / ".git").exists())
        self.assertEqual((local / "changed" / "new.txt").read_text(), "keep")
        self.assertEqual(keep.read_text(), CANARY)
        self.assertEqual(sandbox.outside.read_bytes(), outside)

if __name__ == "__main__":
    _ = unittest.main()
