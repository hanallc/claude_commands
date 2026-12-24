"""Numbered copies retain work, reuse files, and enforce their locks."""
from __future__ import annotations

from collections.abc import Callable, Generator, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, contextmanager, redirect_stderr, redirect_stdout
import fcntl
from inspect import signature
import io
import json
import os
from pathlib import Path
import shlex
import signal
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from typing import cast, override
import unittest
from unittest import mock

from scripts.agents.remote import local_machine
from scripts.build_queue.admission_test_support import caller_admission
from scripts.buildlog import store
from scripts.copies import copies
from scripts.lib import folder_publication
from scripts.lib import (
    build_copies, build_folder_lock, build_folders, conf, copy_record, file_lock, finished_output,
    git_files, git_rescue, scratch, session_folder,
)
from scripts.lib.build_copies_test_support import (
    fixed_registration_snapshot, interrupt_copy_after_staging, private_copy_config,
)
from scripts.lib.descendants import adopt_descendants
from scripts.lib.fork_test_support import ForkChildren
from scripts.lib.git_test_support import commit_repository
from scripts.lib.helper_tree_test_support import FIXTURE_OWNER
from scripts.lint import sweep
from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib.process_group import send_process_group
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.waiter_memory_test_support import assert_waiter_memory, sampled
from scripts.lint import tmp_sweep
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, isolated_staff_file


class PrivateCopyEnvironmentTests(unittest.TestCase):
    def test_child_uses_the_fixture_owner_when_the_caller_has_a_staff_id(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with mock.patch.dict(os.environ, {
            "BUILDLOG_OWNER_STAFF_ID": "outside-fixture", "CLAUDE_SESSION_NAME": "",
        }):
            private = private_copy_config(root)
            environment = {**os.environ, **private.environment, "BUILDLOG_DIR": str(root / "buildlog")}
        _ = caller_admission(self, root, environment)
        program = """\
import os

print(os.getenv("BUILDLOG_OWNER_STAFF_ID", ""))
print(os.getenv("CLAUDE_SESSION_NAME", ""))
"""
        child = subprocess.run(
            [sys.executable, "-I", "-c", program],
            env=environment, capture_output=True, text=True, check=True, timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(child.stdout.splitlines(), ["", FIXTURE_OWNER])


class BuildCopiesTests(unittest.TestCase):
    root: Path = Path()
    source: Path = Path()
    base: str = ""

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        configuration = private_copy_config(self.root)
        self.enterContext(mock.patch.dict(os.environ, {
            **configuration.environment, "BUILDLOG_DIR": str(self.root / "buildlog"),
        }))
        uses = tmp_sweep.ProcessUsesKnown([])
        _ = self.enterContext(mock.patch.object(tmp_sweep, "process_paths", return_value=uses))
        _ = self.enterContext(mock.patch.object(tmp_sweep, "lsof_paths", return_value=uses))
        self.source = self.root / "source-folder"
        self.source.mkdir()
        _ = self.git(self.source, "init", "-q", "-b", "trunk")
        _ = self.git(self.source, "remote", "add", "origin", "git@example.invalid:group/widget.git")
        _ = (self.source / "same.txt").write_text("unchanged\n")
        _ = (self.source / "change.txt").write_text("first commit\n")
        _ = (self.source / ".gitignore").write_text("target/\n")
        self.base = commit_repository(self.source, "first")

    def git(self, folder: Path, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(folder), *arguments], check=True, capture_output=True,
                              text=True, timeout=TEST_HANG_GUARD_SECS).stdout.strip()

    def command(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        checkout = Path(__file__).resolve().parents[2]
        return subprocess.run([sys.executable, "-m", "scripts.lib.build_copies", *arguments],
                              cwd=checkout, capture_output=True, text=True,
                              env={**os.environ, "PYTHONPATH": str(checkout), "PYTHONSAFEPATH": "1"},
                              timeout=TEST_HANG_GUARD_SECS)

    def run_arguments(self, unit: str | None = "queue", showrunner: str | None = "builds") -> tuple[str, ...]:
        owner = () if showrunner is None else ("--showrunner", showrunner)
        unit_option = () if unit is None else ("--unit", unit)
        return ("run", "--source", str(self.source), "--commit", self.base,
                *owner, *unit_option, "--work", "proof", "--purpose", "test", "--")

    def record_run_caller(self, unit_name: str = "queue", *, former_name: str = "") -> None:
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        parent = fixture_member("showrunner", name="builds")
        unit = fixture_member("unit", name=former_name or unit_name, parent=parent.id)
        if former_name:
            unit = staff.rename(unit.id, unit_name)
        worker = fixture_member("worker", name="impl1", parent=unit.id)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "CLAUDE_CODE_SESSION_ID": worker.current_session,
        })))

    def test_assigned_copy_uses_only_its_number(self) -> None:
        def assigned():
            return build_copies.take_copy(self.source, self.base, showrunner='builds', unit='queue',
                work='assigned', purpose='test', selection=build_copies.ExactCopyRequest(2))

        first = build_folders.copy_path('widget', 'queue', 1)
        second = first.with_name('2')
        with assigned() as copy:
            self.assertEqual((copy.number, copy.path, copy.cargo_dir), (2, second, second / 'target'))
            self.assertFalse(first.exists())
            with self.assertRaisesRegex(BlockingIOError, 'assigned copy 2'), assigned():
                self.fail('The assigned copy admitted another holder')
        with assigned() as copy:
            self.assertEqual(copy.path, second)
        self.assertFalse(first.exists())

    def take_queue_copy(self, source: Path | None = None,
                        commit: str | None = None) -> AbstractContextManager[build_copies.LeasedCopy]:
        return build_copies.take_copy(self.source if source is None else source, self.base if commit is None else commit,
                                     showrunner="builds", unit="queue", work="reuse", purpose="test")

    def rescue_refs(self) -> str:
        return self.git(self.source, "for-each-ref", "--format=%(refname)", "refs/rescue/")

    def lease(self, path: Path) -> dict[str, object]:
        return cast(dict[str, object], json.loads(path.with_name(path.name + ".lease.json").read_text()))

    def test_reusing_a_copy_ignores_the_old_lease_number(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
            self.assertNotIn("number", self.lease(path))

        lease = self.lease(path)
        lease["slot"] = 99
        sidecar = build_folders.lease_path(path)
        _ = sidecar.write_text(json.dumps(lease))
        record = build_folders.numbered_copy_record(path)
        self.assertIsInstance(record, build_folders.NumberedCopySource)

        with self.take_queue_copy() as reused:
            self.assertEqual(reused.path, path)
            self.assertEqual(reused.number, 1)
            self.assertNotIn("slot", self.lease(path))
            self.assertNotIn("number", self.lease(path))

        lease = self.lease(path)
        self.assertNotIn("slot", lease)
        self.assertNotIn("number", lease)
        self.assertIs(lease["released"], True)

    def test_mac_numbered_copy_holds_the_floor_lease_from_allocation_to_release(self) -> None:
        configuration = self.root / "config/mac_test.conf"
        _ = write_config_fixture(configuration, "mirror_root=~/mirrors\nfloor_sweep_timeout_s=0.02\n")
        lease = self.root / "mirrors/.widget.copy-lease.floor-group"
        lease.parent.mkdir()
        candidate = build_folders.copy_path("widget", "queue", 1)
        with (mock.patch.dict(os.environ, {"HOME": str(self.root)}),
              mock.patch.object(build_folders, "mac_build_host", return_value=True, create=True),
              lease.open("a+") as floor):
            fcntl.flock(floor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(TimeoutError, "Mac floor sweep"), self.take_queue_copy():
                self.fail("the copy allocated while the sweep held the repository")
            self.assertFalse(candidate.exists())
            fcntl.flock(floor, fcntl.LOCK_SH)
            with self.take_queue_copy() as copy:
                fcntl.flock(floor, fcntl.LOCK_UN)
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(floor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(copy.path, candidate)
            fcntl.flock(floor, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_sweep_respects_the_numbered_copy_lease(self) -> None:
        from scripts.lint import sweep

        with self.take_queue_copy() as copy:
            output = copy.cargo_dir
            lease, = sweep.output_copy_leases(str(output), outputs=sweep.CargoOutputIndex(()))
            self.assertEqual(lease.checkout, copy.path)
            with build_folders.collector_lease(lease.checkout, wait=False) as acquired:
                self.assertFalse(acquired)

        with build_folders.collector_lease(lease.checkout, wait=False) as acquired:
            self.assertTrue(acquired)

    def clone_source(self) -> tuple[Path, str]:
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": ""}):
            source = copies.clone(self.source, task="gate:clone-copy")
        _ = (source / "unpublished.txt").write_text("only in the clone\n")
        commit = commit_repository(source, "unpublished clone commit")
        return source, commit

    def commit_allow_list_ignore(self) -> None:
        _ = (self.source / ".gitignore").write_text(
            "*\n!.gitignore\n!*.txt\n!scripts/\n!scripts/**\n!src/\n!src/**\n**/__pycache__/\n")
        for module in ("scripts/tool.py", "src/lib.rs"):
            (self.source / module).parent.mkdir()
            _ = (self.source / module).write_text("source\n")
        self.base = commit_repository(self.source, "ignore all but the tracked paths")

    def test_free_copy_with_only_tool_output_folders_is_taken_again(self) -> None:
        self.commit_allow_list_ignore()
        notices = io.StringIO()
        _ = self.enterContext(redirect_stderr(notices))
        output = ("__pycache__/top.pyc", "scripts/__pycache__/tool.pyc", "target/keep")
        with self.take_queue_copy() as copy:
            path = copy.path
            for name in output:
                (path / name).parent.mkdir(exist_ok=True)
                _ = (path / name).write_text(f"{name} output\n")
        refs = self.rescue_refs()
        with self.take_queue_copy() as reused:
            self.assertEqual(reused.path, path)
            for name in output:
                self.assertEqual((path / name).read_text(), f"{name} output\n")
        self.assertEqual(self.rescue_refs(), refs)
        self.assertNotIn("untracked folders", notices.getvalue())

    def test_free_copy_with_only_ignored_folders_is_taken_again(self) -> None:
        _ = (self.source / ".gitignore").write_text("target/\noutput/\n")
        self.base = commit_repository(self.source, "ignore output")
        with self.take_queue_copy() as copy:
            path = copy.path
            draft = path / "output/draft.txt"
            draft.parent.mkdir()
            _ = draft.write_text("ignored file\n")
            self.assertEqual(self.git(path, "check-ignore", str(draft)), str(draft))

        with self.take_queue_copy() as copy:
            self.assertEqual(copy.path, path)

    def test_rescue_saves_an_ignored_file_that_the_next_commit_tracks(self) -> None:
        _ = (self.source / ".gitignore").write_text("target/\noutput/\n")
        self.base = commit_repository(self.source, "ignore output")
        with self.take_queue_copy() as copy:
            draft = copy.path / "output/draft.txt"
            draft.parent.mkdir()
            _ = draft.write_text("local draft\n")

        upstream = self.source / "output/draft.txt"
        upstream.parent.mkdir()
        _ = upstream.write_text("tracked draft\n")
        _ = self.git(self.source, "add", "--force", "--", str(upstream))
        next_commit = commit_repository(self.source, "track the draft")
        before = set(self.rescue_refs().splitlines())
        with self.take_queue_copy(commit=next_commit) as reused:
            self.assertEqual(reused.path, copy.path)
            self.assertEqual(draft.read_text(), "tracked draft\n")
        saved, = set(self.rescue_refs().splitlines()) - before
        self.assertEqual(self.git(self.source, "show", f"{saved}:output/draft.txt"), "local draft")

    def test_free_copy_with_an_untracked_folder_is_kept(self) -> None:
        with self.take_queue_copy() as copy:
            draft = copy.path / "notes/draft.txt"
            draft.parent.mkdir()
            _ = draft.write_text("unsaved work\n")

        notices = io.StringIO()
        with redirect_stderr(notices), self.take_queue_copy() as other:
            self.assertEqual(other.number, 2)
        self.assertIn(f"kept for a manual removal list: {copy.path} (build_copies, untracked folders)",
                      notices.getvalue())
        self.assertEqual(draft.read_text(), "unsaved work\n")

    def make_temporary(self, parent: Path | None = None) -> Path:
        path = (build_folders.build_root() if parent is None else parent) / "p-fixture1"
        path.mkdir(parents=True)
        _ = build_folders.lease_path(path).write_text(json.dumps({"pid": os.getpid()}))
        with build_folders.folder_removal_lease(path, create=True):
            pass
        return path

    def unused_build_folders(self) -> list[build_copies.UnusedBuildFolder]:
        return build_copies.unused_build_folders(build_folders.build_root())

    def test_inventory_lists_only_free_copies_and_measures_them_once(self) -> None:
        with self.take_queue_copy() as held:
            with self.take_queue_copy() as free:
                artifact = free.cargo_dir / "artifact"
                _ = artifact.write_text("build output\n")
            lease = build_folders.lease_path(free.path)
            before = lease.read_bytes()
            with (mock.patch.object(scratch, "borrower_index", wraps=scratch.borrower_index) as index,
                  mock.patch.object(build_copies, "_disk_bytes", return_value=4096) as size):
                candidates = self.unused_build_folders()
            index.assert_called_once()
            size.assert_called_once_with(free.path)
            self.assertEqual(candidates, [build_copies.UnusedBuildFolder(free.path, 4096, "free numbered copy")])
            self.assertTrue(held.path.is_dir())
            self.assertEqual(lease.read_bytes(), before)
            self.assertFalse((git_files.at(free.path).git_dir / build_folders.BUSY).exists())
            self.assertEqual(artifact.read_text(), "build output\n")

    def test_release_removes_idle_copies_and_keeps_a_held_copy(self) -> None:
        with self.take_queue_copy() as held:
            with self.take_queue_copy() as idle:
                _ = (idle.cargo_dir / "artifact").write_text("build output\n")
            entry = git_files.at(idle.path).git_dir
            self.assertTrue(entry.is_dir())
            results = build_copies.release_unit_copies(idle.path.parent)
            kept, released = results
            self.assertIsInstance(released, build_copies.ReleasedCopy)
            self.assertIsInstance(kept, build_copies.KeptCopy)
            self.assertEqual((released.path, kept.path), (idle.path, held.path))
            for gone in (idle.path, build_folders.lease_path(idle.path), idle.path.with_name(idle.path.name + ".lock"),
                         entry):
                self.assertFalse(os.path.lexists(gone), str(gone))
            self.assertTrue(held.path.is_dir())
            self.assertTrue(build_folders.lease_path(held.path).exists())
            self.assertNotIn(str(idle.path), self.git(self.source, "worktree", "list"))
            with self.take_queue_copy() as reused:
                self.assertEqual(reused.path, idle.path)

    def test_release_keeps_a_copy_with_a_keep_file(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        _ = build_folders.copy_keep_file(path).write_text("checkout cleanup remains unconfirmed\n")
        result, = build_copies.release_unit_copies(path.parent)
        self.assertIsInstance(result, build_copies.KeptCopy)
        self.assertIn("keep file", cast(build_copies.KeptCopy, result).reason)
        self.assertTrue(path.is_dir())

    def test_release_finishes_a_saved_removal_after_the_folder_is_gone(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        record = build_folders.numbered_copy_record(path)
        assert isinstance(record, build_folders.NumberedCopySource)
        with build_folders.folder_removal_lease(path):
            build_folders.mark_numbered_copy_removal(record)
            shutil.rmtree(path)
        self.assertTrue(record.git_directory.is_dir())
        result, = build_copies.release_unit_copies(path.parent)
        self.assertEqual(result, build_copies.ReleasedCopy(path, 0))
        for gone in (build_folders.lease_path(path), path.with_name(path.name + ".lock"), record.git_directory):
            self.assertFalse(os.path.lexists(gone), str(gone))

    def record_paths(self) -> list[Path]:
        return [record.path if not isinstance(record, build_folders.NumberedCopyRemovalPending) else record.copy.path
                for record in build_folders.numbered_copy_records()]

    def test_a_pair_left_by_a_removed_copy_folder_is_not_a_borrower(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        shutil.rmtree(path)
        self.assertNotIn(path, self.record_paths())
        self.assertTrue(build_folders.lease_path(path).exists())

    def test_a_pair_whose_lock_is_held_stays_unreadable(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        shutil.rmtree(path)
        descriptor = os.open(path.with_name(path.name + ".lock"), os.O_RDWR)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        self.assertIn(path, self.record_paths())
        with build_folders.authorized_removal_parent(path) as parent:
            self.assertFalse(build_folders.remove_copy_pair(path, parent=parent))
        self.assertTrue(build_folders.lease_path(path).exists())

    def test_remove_numbered_copy_removes_a_free_copy_and_its_worktree_entry(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        parent = build_folders.test_runs_parent(path, placement=build_folders.TestRunPlacement.GATE)
        parent.mkdir(parents=True)
        self.assertEqual(build_copies.remove_numbered_copy(path),
                         build_copies.CopyRemoval("numbered copy", (parent, parent.parent)))
        self.assertFalse(parent.exists())
        self.assertFalse(parent.parent.exists())
        self.assertTrue(parent.parent.parent.is_dir())
        for entry in (path, build_folders.lease_path(path), path.with_name(path.name + ".lock")):
            self.assertFalse(os.path.lexists(entry), entry)
        self.assertNotIn(str(path), self.git(self.source, "worktree", "list", "--porcelain"))

    def test_remove_numbered_copy_rechecks_a_missing_repository_after_deletion(self) -> None:
        temporary = build_folders.build_root() / "copies-source"
        lstat = Path.lstat
        for replaced in (False, True):
            with self.subTest(replaced=replaced):
                with self.take_queue_copy() as copy:
                    path = copy.path
                temporary.mkdir()
                removed = False

                def check(folder: Path) -> os.stat_result:
                    nonlocal removed
                    if folder == temporary and not removed and not path.exists():
                        temporary.rmdir()
                        removed = True
                        try:
                            return lstat(folder)
                        finally:
                            if replaced:
                                temporary.mkdir()
                    return lstat(folder)

                with mock.patch.object(Path, "lstat", check):
                    if replaced:
                        with self.assertRaisesRegex(build_copies.BuildFolderInUse, "cannot check numbered copy source"):
                            _ = build_copies.remove_numbered_copy(path)
                    else:
                        _ = build_copies.remove_numbered_copy(path)
                self.assertTrue(removed)
                self.assertFalse(path.exists())
                entries = self.git(self.source, "worktree", "list", "--porcelain")
                self.assertEqual(str(path) in entries, replaced)
                for entry in (build_folders.lease_path(path), path.with_suffix(".lock")):
                    self.assertEqual(os.path.lexists(entry), replaced, entry)
                if replaced:
                    _ = build_copies.remove_numbered_copy(path)
                    self.assertNotIn(str(path), self.git(self.source, "worktree", "list", "--porcelain"))
                    self.assertFalse(os.path.lexists(build_folders.lease_path(path)))

    def test_remove_numbered_copy_leaves_unrelated_git_registration(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        parent = build_folders.test_runs_parent(path, placement=build_folders.TestRunPlacement.GATE)
        parent.mkdir(parents=True)
        other = self.root / "unrelated"
        _ = self.git(self.source, "worktree", "add", "--detach", str(other), self.base)
        os.utime(git_files.at(other).git_dir / "gitdir", (0, 0))
        shutil.rmtree(other)

        self.assertEqual(build_copies.remove_numbered_copy(path),
                         build_copies.CopyRemoval("numbered copy", (parent, parent.parent)))
        self.assertIn(f"worktree {other}", self.git(self.source, "worktree", "list", "--porcelain"))
        self.assertFalse(path.exists())
        self.assertFalse(parent.exists())
        self.assertFalse(parent.parent.exists())
        self.assertTrue(parent.parent.parent.is_dir())

    def test_remove_numbered_copy_prunes_parents_after_git_registration_cleanup_recovers(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        parent = build_folders.test_runs_parent(path, placement=build_folders.TestRunPlacement.GATE)
        parent.mkdir(parents=True)
        failure = build_copies.CopyGitFailure("Git cleanup failed")

        with (mock.patch.object(build_copies, "_remove_worktree_entry", side_effect=failure) as cleanup,
              self.assertRaises(build_copies.CopyGitFailure) as raised):
            _ = build_copies.remove_numbered_copy(path)
        cleanup.assert_called_once()
        self.assertIs(raised.exception, failure)
        self.assertFalse(path.exists())
        self.assertTrue(parent.is_dir())
        self.assertIsInstance(build_folders.numbered_copy_record(path), build_folders.NumberedCopyRemovalPending)
        self.assertEqual(build_copies.remove_numbered_copy(path),
                         build_copies.CopyRemoval("saved removal of a removed copy", (parent, parent.parent)))
        self.assertFalse(parent.exists())
        self.assertFalse(parent.parent.exists())
        self.assertTrue(parent.parent.parent.is_dir())

    def test_saved_copy_recovery_checks_the_owner_and_original_name_before_deleting_the_stage(self) -> None:
        removal_lease = build_folders.folder_removal_lease
        for registration_removed in (False, True):
            for change in ("owner", "occupied"):
                with self.subTest(registration_removed=registration_removed, change=change), ExitStack() as cleanup:
                    with build_copies.take_copy(self.source, self.base, showrunner="builds",
                                                unit=f"recovery-{registration_removed}-{change}",
                                                work="recovery", purpose="test") as copy:
                        path = copy.path
                    record = build_folders.numbered_copy_record(path)
                    assert isinstance(record, build_folders.NumberedCopySource)
                    _ = cleanup.callback(shutil.rmtree, path.parent)
                    _ = cleanup.callback(shutil.rmtree, record.git_directory, ignore_errors=True)
                    info = path.stat()
                    stage = build_folders.StagedRemoval(".removing-1-0123456789abcdef", info.st_dev, info.st_ino)
                    staged = path.with_name(stage.name)
                    with build_folders.authorized_removal_parent(path) as parent, removal_lease(path, parent=parent):
                        build_folders.mark_numbered_copy_removal(record, parent=parent, stage=stage)
                        _ = path.rename(staged)
                        fields = build_folders.folder_lease_fields(path, parent=parent)
                        fields["owner"] = "original"
                        build_folders.write_checked_removal_text(parent, build_folders.lease_path(path).name,
                                                                json.dumps(fields))
                        if registration_removed:
                            shutil.rmtree(record.git_directory)
                            build_folders.save_numbered_registration_removal(
                                record, parent, build_folders.NumberedRegistrationRemoval.REMOVED)
                        with removal_lease(staged, parent=parent, create=True):
                            build_folders.write_checked_removal_text(parent, build_folders.lease_path(staged).name,
                                                                    json.dumps({"device": info.st_dev, "inode": info.st_ino}))

                    @contextmanager
                    def change_after_lock(target: Path, *, wait: bool, create: bool, transient_lock: bool,
                                          parent: build_folders.AuthorizedRemovalParent
                                          ) -> Generator[build_folders.FolderRemovalLease]:
                        with removal_lease(target, wait=wait, create=create, transient_lock=transient_lock,
                                           parent=parent) as lease:
                            if change == "owner":
                                fields = build_folders.folder_lease_fields(target, parent=parent)
                                fields["owner"] = "replacement"
                                build_folders.write_checked_removal_text(parent, build_folders.lease_path(target).name,
                                                                        json.dumps(fields))
                            else:
                                target.mkdir()
                            yield lease

                    def require_owner(fields: dict[str, object]) -> None:
                        if fields["owner"] != "original":
                            raise build_copies.BuildFolderInUse("owner changed")

                    with (mock.patch.object(build_folders, "folder_removal_lease", change_after_lock),
                          self.assertRaises(build_copies.BuildFolderInUse) as refusal):
                        _ = build_copies.remove_numbered_copy(path, require_owner=require_owner)
                    self.assertTrue(staged.is_dir(), "recovery deleted the stage before refusing")
                    self.assertIn("owner changed" if change == "owner" else "original copy path",
                                  str(refusal.exception))
                    self.assertEqual(record.git_directory.is_dir(), not registration_removed)
                    self.assertIsInstance(build_folders.numbered_copy_record(path),
                                          build_folders.NumberedCopyRemovalPending)

    def test_registration_cleanup_holds_the_claim_and_keeps_a_replacement_git_directory(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        record = build_folders.numbered_copy_record(path)
        assert isinstance(record, build_folders.NumberedCopySource)
        moved = self.root / "original-source"
        replacement = self.root / "replacement-source"
        replacement.mkdir()
        _ = self.git(replacement, "init", "-q")
        remove_entry = build_copies._remove_worktree_entry  # pyright: ignore[reportPrivateUsage]

        def swap_source(copy: build_folders.NumberedCopySource, parent: build_folders.AuthorizedRemovalParent,
                        registration: build_folders.AuthorizedRemovalParent, known_missing: frozenset[Path]) -> None:
            with (self.assertRaises(build_folders.BuildFolderClaimHeld),
                  build_folders.build_folder_claim_lock(path, build_folders.build_root(), exclusive=True)):
                self.fail("Git registration cleanup did not hold the copy claim")
            self.assertEqual(registration.path, record.git_directory)
            _ = self.source.rename(moved)
            _ = replacement.rename(self.source)
            remove_entry(copy, parent, registration, known_missing)

        with (mock.patch.object(build_copies, "_remove_worktree_entry", side_effect=swap_source) as cleanup,
              self.assertRaises(build_copies.CopyGitFailure)):
            _ = build_copies.remove_numbered_copy(path)
        cleanup.assert_called_once()
        self.assertTrue((moved / record.git_directory.relative_to(self.source)).exists())
        self.assertTrue((self.source / ".git/HEAD").is_file())

    def test_remove_numbered_copy_clears_the_pair_of_a_removed_folder(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        parent = build_folders.test_runs_parent(path, placement=build_folders.TestRunPlacement.GATE)
        sibling = parent.with_name("2")
        sibling.mkdir(parents=True)
        parent.mkdir()
        shutil.rmtree(path)
        self.assertEqual(build_copies.remove_numbered_copy(path),
                         build_copies.CopyRemoval("lock and lease pair of a removed copy", (parent,)))
        self.assertFalse(parent.exists())
        self.assertTrue(sibling.is_dir())
        self.assertFalse(os.path.lexists(build_folders.lease_path(path)))
        self.assertFalse(os.path.lexists(path.with_name(path.name + ".lock")))
        self.assertNotIn(path, self.record_paths())

    def test_remove_numbered_copy_finishes_a_saved_removal(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        record = build_folders.numbered_copy_record(path)
        assert isinstance(record, build_folders.NumberedCopySource)
        parent = build_folders.test_runs_parent(path, placement=build_folders.TestRunPlacement.GATE)
        parent.mkdir(parents=True)
        with build_folders.folder_removal_lease(path):
            build_folders.mark_numbered_copy_removal(record)
            shutil.rmtree(path)
            with self.assertRaises(build_copies.BuildFolderInUse):
                _ = build_copies.remove_numbered_copy(path)
            self.assertTrue(record.git_directory.is_dir())
            self.assertIsInstance(build_folders.numbered_copy_record(path), build_folders.NumberedCopyRemovalPending)

        self.assertEqual(build_copies.remove_numbered_copy(path, unused_before=0),
                         build_copies.CopyRemoval("saved removal of a removed copy", (parent, parent.parent)))
        for entry in (path, build_folders.lease_path(path), path.with_suffix(".lock"), record.git_directory, parent,
                      parent.parent):
            self.assertFalse(os.path.lexists(entry), entry)
        self.assertNotIn(str(path), self.git(self.source, "worktree", "list", "--porcelain"))

    @contextmanager
    def process_in_copy(self, path: Path) -> Generator[None]:
        with subprocess.Popen([sys.executable, "-I", "-S", "-c", "import sys; sys.stdin.read()"],
                              cwd=path, stdin=subprocess.PIPE) as child:
            uses = tmp_sweep.ProcessUsesKnown([(str(path), child.pid, tmp_sweep.WORKS_IN)])
            try:
                with (mock.patch.object(tmp_sweep, "process_paths", return_value=uses),
                      mock.patch.object(tmp_sweep, "lsof_paths", return_value=uses)):
                    yield
            finally:
                _ = child.communicate(timeout=TEST_HANG_GUARD_SECS)

    def saved_numbered_copy(self) -> Path:
        with self.take_queue_copy() as copy:
            path = copy.path
        record = build_folders.numbered_copy_record(path)
        assert isinstance(record, build_folders.NumberedCopySource)
        with build_folders.folder_removal_lease(path):
            build_folders.mark_numbered_copy_removal(record)
        return path

    def test_explicit_remove_keeps_fresh_copy_with_live_process(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        before = build_folders.numbered_copy_record(path)
        with self.process_in_copy(path):
            self.assertRaisesRegex(build_copies.BuildFolderInUse, "pid .* works in", build_copies.remove_numbered_copy, path)
        self.assertTrue(path.is_dir())
        self.assertEqual(build_folders.numbered_copy_record(path), before)

    def test_explicit_remove_keeps_fresh_staff_home(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        home = self.root / "staff-home"
        home.mkdir()
        (home / "target").symlink_to(path / "target")
        showrunner = fixture_member("showrunner", name="builds")
        member = fixture_member("unit", name="other", parent=showrunner.id,
                                worktree=staff.PresentWorktree(local_machine(), home))
        before = build_folders.numbered_copy_record(path)
        self.assertEqual(member.worktree, staff.PresentWorktree(local_machine(), home))
        self.assertRaisesRegex(build_copies.BuildFolderInUse, "an active staff home uses this output",
                               build_copies.remove_numbered_copy, path)
        self.assertTrue(path.is_dir())
        self.assertEqual(build_folders.numbered_copy_record(path), before)

    def test_unit_release_keeps_copy_with_live_process(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        with self.process_in_copy(path):
            result, = build_copies.release_unit_copies(path.parent)
        assert isinstance(result, build_copies.KeptCopy)
        self.assertRegex(result.reason, "pid .* works in")
        self.assertTrue(path.is_dir())

    def test_nextest_in_one_copy_allows_release_of_its_idle_sibling(self) -> None:
        with self.take_queue_copy() as first, self.take_queue_copy() as second:
            idle, active = first.path, second.path
        _ = (active / "Cargo.toml").write_text("[workspace]\n")
        process = self.root / "proc/42"
        process.mkdir(parents=True)
        (process / "cwd").symlink_to(active)
        _ = (process / "cmdline").write_bytes(b"cargo-nextest\0nextest\0run\0")
        _ = (process / "environ").write_bytes(b"")

        def scan(prefix: str, *, read_runner_uses: Callable[[str, int], None] | None = None,
                 **options: object) -> tmp_sweep.ProcessUsesKnown:
            self.assertIn(Path(prefix), (idle, active))
            self.assertIn("ignored_self_fds", options)
            if read_runner_uses is not None:
                read_runner_uses(str(process), 42)
            return tmp_sweep.ProcessUsesKnown([])

        with mock.patch.object(tmp_sweep, "removal_process_paths", side_effect=scan):
            released, kept = build_copies.release_unit_copies(idle.parent)
        self.assertIsInstance(released, build_copies.ReleasedCopy)
        self.assertIsInstance(kept, build_copies.KeptCopy)
        assert isinstance(kept, build_copies.KeptCopy)
        self.assertIn("pid 42 runs cargo-nextest", kept.reason)
        self.assertFalse(idle.exists())
        self.assertTrue(active.is_dir())

    def test_unit_release_uses_one_process_scan_through_git_cleanup(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        record = build_folders.numbered_copy_record(path)
        assert isinstance(record, build_folders.NumberedCopySource)

        def scan(prefix: str, **options: object) -> tmp_sweep.ProcessUsesKnown | tmp_sweep.ProcessUsesIncomplete:
            self.assertEqual(Path(prefix), path)
            self.assertIn("ignored_self_fds", options)
            return tmp_sweep.ProcessUsesKnown([]) if path.is_dir() else tmp_sweep.ProcessUsesIncomplete()

        with mock.patch.object(tmp_sweep, "removal_process_paths", side_effect=scan) as read:
            result, = build_copies.release_unit_copies(path.parent)
        self.assertIsInstance(result, build_copies.ReleasedCopy)
        read.assert_called_once()
        self.assertFalse(path.exists())
        self.assertFalse(record.git_directory.exists())
        self.assertFalse(build_folders.lease_path(path).exists())

    def test_saved_removal_keeps_stage_with_live_process(self) -> None:
        path = self.saved_numbered_copy()
        stage = interrupt_copy_after_staging(path)
        before = build_folders.numbered_copy_record(path)
        with self.process_in_copy(stage):
            kept, = build_copies.release_unit_copies(path.parent)
        assert isinstance(kept, build_copies.KeptCopy)
        self.assertIn(str(stage), kept.reason)

        # The same late assessment must read both names after it checks the stage leases.
        scans: list[str] = []
        uses = tmp_sweep.ProcessUsesKnown([(str(path), 42, tmp_sweep.WORKS_IN)])

        def scan(prefix: str, **options: object) -> tmp_sweep.ProcessUsesKnown:
            self.assertIn("ignored_self_fds", options)
            scans.append(prefix)
            return uses

        with mock.patch.object(tmp_sweep, "removal_process_paths", side_effect=scan):
            self.assertRaisesRegex(build_copies.BuildFolderInUse, "pid 42 works in", build_copies.remove_numbered_copy, path)
        self.assertEqual(scans, [str(path.parent) + os.sep])
        self.assertTrue(stage.is_dir())
        self.assertFalse(path.exists())
        self.assertEqual(build_folders.numbered_copy_record(path), before)

    def test_saved_removal_keeps_stage_with_git_busy_mark(self) -> None:
        path = self.saved_numbered_copy()
        stage = interrupt_copy_after_staging(path)
        record = build_folders.numbered_copy_record(path)
        assert isinstance(record, build_folders.NumberedCopyRemovalPending)
        with build_folders.git_directory_lock(record.copy.git_directory, exclusive=False):
            result, = build_copies.release_unit_copies(path.parent)
        assert isinstance(result, build_copies.KeptCopy)
        self.assertTrue(stage.is_dir())
        self.assertIn("busy mark is held", result.reason)
        self.assertEqual(build_folders.numbered_copy_record(path), record)

    def test_explicit_remove_releases_idle_copy(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        seen: list[Path] = []

        def scan(prefix: str, **options: object) -> tmp_sweep.ProcessUsesKnown:
            self.assertIn("ignored_self_fds", options)
            location = Path(prefix)
            if location.is_dir():
                seen.append(location)
            return tmp_sweep.ProcessUsesKnown([])

        with mock.patch.object(tmp_sweep, "removal_process_paths", side_effect=scan):
            result = build_copies.remove_numbered_copy(path)
        self.assertEqual(result.description, "numbered copy")
        self.assertEqual(seen, [path])
        self.assertFalse(path.exists())

    def test_unit_release_removes_idle_copy_and_recovers_saved_stage(self) -> None:
        with self.take_queue_copy() as first, self.take_queue_copy() as second:
            present, pending = first.path, second.path
        stage = interrupt_copy_after_staging(pending)
        seen: list[Path] = []

        def scan(prefix: str, **options: object) -> tmp_sweep.ProcessUsesKnown:
            self.assertIn("ignored_self_fds", options)
            seen.append(Path(prefix))
            return tmp_sweep.ProcessUsesKnown([])

        with mock.patch.object(tmp_sweep, "removal_process_paths", side_effect=scan):
            results = build_copies.release_unit_copies(present.parent)
        self.assertEqual([result.path for result in results], [present, pending])
        self.assertTrue(all(isinstance(result, build_copies.ReleasedCopy) for result in results))
        self.assertIn(present, seen)
        self.assertIn(stage.parent, seen)
        for path in (present, pending, stage):
            self.assertFalse(path.exists())

    def test_saved_removal_keeps_a_copy_with_a_live_process(self) -> None:
        path = self.saved_numbered_copy()
        before = build_folders.numbered_copy_record(path)
        with self.process_in_copy(path), self.assertRaisesRegex(build_copies.BuildFolderInUse, "pid .* works in"):
            _ = build_copies.remove_numbered_copy(path, unused_before=0)
        self.assertTrue(path.is_dir())
        self.assertEqual(build_folders.numbered_copy_record(path), before)

    def test_saved_removal_keeps_output_adopted_by_a_staff_home(self) -> None:
        for staged in (False, True):
            staff_file = self.root / f"staff-{staged}.json"
            _ = staff_file.write_text(staff.StaffSnapshot(()).encode())
            with self.subTest(staged=staged), isolated_staff_file(staff_file, {}):
                path = self.saved_numbered_copy()
                location = path
                if staged:
                    location = interrupt_copy_after_staging(path)
                before = build_folders.numbered_copy_record(path)
                home = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.root)))
                (home / "target").symlink_to(location / "target")
                showrunner = fixture_member("showrunner", name="builds")
                _ = fixture_member("unit", name="other", parent=showrunner.id,
                                   worktree=staff.PresentWorktree(local_machine(), home))
                with self.assertRaisesRegex(build_copies.BuildFolderInUse, "an active staff home uses this output"):
                    _ = build_copies.remove_numbered_copy(path, unused_before=0)
                self.assertTrue(location.is_dir())
                self.assertEqual(build_folders.numbered_copy_record(path), before)

    def test_expired_copy_checks_processes_after_child_leases(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        os.utime(path / build_folders.COPY_USE_STAMP, (0, 0))
        before = build_folders.numbered_copy_record(path)
        staging_identity = cast(Callable[[os.stat_result], dict[str, object]],
                                getattr(build_folders, "_staging_identity"))
        with ExitStack() as holder:
            def start_process(info: os.stat_result) -> dict[str, object]:
                holder.enter_context(self.process_in_copy(path))
                return staging_identity(info)

            with (mock.patch.object(tmp_sweep, "process_paths", return_value=tmp_sweep.ProcessUsesKnown([])),
                  mock.patch.object(tmp_sweep, "lsof_paths", return_value=tmp_sweep.ProcessUsesKnown([])),
                  mock.patch.object(build_folders, "_staging_identity", start_process),
                  self.assertRaisesRegex(build_copies.BuildFolderInUse, "pid .* works in")):
                _ = build_copies.remove_numbered_copy(path, unused_before=0)
        self.assertTrue(path.is_dir())
        self.assertEqual(build_folders.numbered_copy_record(path), before)
        self.assertEqual(list(path.parent.glob(".removing-*")), [])

    def test_numbered_copy_retry_removes_the_checkout_left_by_sigkill_after_staging(self) -> None:
        for release_unit in (False, True):
            with self.subTest(release_unit=release_unit):
                with self.take_queue_copy() as copy:
                    path = copy.path
                    _ = (copy.cargo_dir / "artifact").write_text("build output\n")
                git_directory = git_files.at(path).git_dir
                stage = interrupt_copy_after_staging(path)
                self.assertFalse(path.exists())
                self.assertEqual((stage / "target/artifact").read_text(), "build output\n")
                self.assertTrue(git_directory.is_dir())

                before = build_folders.numbered_copy_record(path)
                with self.process_in_copy(stage):
                    if release_unit:
                        kept, = build_copies.release_unit_copies(path.parent)
                        self.assertIsInstance(kept, build_copies.KeptCopy)
                    else:
                        with self.assertRaisesRegex(build_copies.BuildFolderInUse, "pid .* works in"):
                            _ = build_copies.remove_numbered_copy(path)
                self.assertTrue(stage.is_dir())
                self.assertEqual(build_folders.numbered_copy_record(path), before)

                if release_unit:
                    self.assertEqual(build_copies.release_unit_copies(path.parent),
                                     [build_copies.ReleasedCopy(path, 0)])
                else:
                    self.assertEqual(build_copies.remove_numbered_copy(path),
                                     build_copies.CopyRemoval("saved removal of a removed copy"))
                for entry in (stage, build_folders.lease_path(stage), stage.with_suffix(".lock"), git_directory,
                              build_folders.lease_path(path), path.with_suffix(".lock")):
                    self.assertFalse(os.path.lexists(entry), str(entry))

    def test_saved_removal_finishes_when_the_git_entry_has_no_pointer(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        record = build_folders.numbered_copy_record(path)
        assert isinstance(record, build_folders.NumberedCopySource)
        with build_folders.folder_removal_lease(path):
            build_folders.mark_numbered_copy_removal(record)
            shutil.rmtree(path)
            (record.git_directory / "gitdir").unlink()
        self.assertTrue(record.git_directory.is_dir())

        self.assertEqual(build_copies.remove_numbered_copy(path),
                         build_copies.CopyRemoval("saved removal of a removed copy"))
        for entry in (record.git_directory, build_folders.lease_path(path), path.with_suffix(".lock")):
            self.assertFalse(os.path.lexists(entry), entry)

    def test_saved_removal_keeps_the_git_entry_of_a_moved_checkout(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        record = build_folders.numbered_copy_record(path)
        assert isinstance(record, build_folders.NumberedCopySource)
        moved = self.root / "moved"
        with build_folders.folder_removal_lease(path):
            build_folders.mark_numbered_copy_removal(record)
            _ = self.git(self.source, "worktree", "move", str(path), str(moved))

        with self.assertRaisesRegex(build_copies.BuildFolderInUse, "names a different checkout"):
            _ = build_copies.remove_numbered_copy(path)
        self.assertTrue(record.git_directory.is_dir())
        self.assertEqual(self.git(moved, "rev-parse", "HEAD"), self.base)
        self.assertIsInstance(build_folders.numbered_copy_record(path), build_folders.NumberedCopyRemovalPending)

    def test_saved_copy_removal_keeps_the_intent_when_the_common_directory_moves(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        record = build_folders.numbered_copy_record(path)
        assert isinstance(record, build_folders.NumberedCopySource)
        with build_folders.folder_removal_lease(path):
            build_folders.mark_numbered_copy_removal(record)
            shutil.rmtree(path)
        moved = record.common_directory.with_name("moved-git")
        _ = record.common_directory.rename(moved)

        result, = build_copies.release_unit_copies(path.parent)

        self.assertIsInstance(result, build_copies.KeptCopy)
        self.assertTrue((moved / record.git_directory.relative_to(record.common_directory)).is_dir())
        self.assertEqual(build_folders.numbered_copy_record(path), build_folders.NumberedCopyRemovalPending(record))
        self.assertTrue(path.with_suffix(".lock").exists())

    def test_saved_copy_removal_finishes_after_the_registration_is_unlinked(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        record = build_folders.numbered_copy_record(path)
        assert isinstance(record, build_folders.NumberedCopySource)
        delete = build_folders.CheckedRemovalTree.remove

        def stop_after_unlink(tree: build_folders.CheckedRemovalTree, *, repair_access: bool = False) -> None:
            delete(tree, repair_access=repair_access)
            if tree.source == record.git_directory:
                os.kill(os.getpid(), signal.SIGKILL)

        def interrupted_removal() -> int:
            with mock.patch.object(build_folders.CheckedRemovalTree, "remove", stop_after_unlink):
                _ = build_copies.release_unit_copies(path.parent)
            return 0

        with ForkChildren() as children:
            result = children.start(interrupted_removal).result()
        self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
        self.assertFalse(path.exists())
        self.assertFalse(record.git_directory.exists())
        self.assertIsInstance(build_folders.numbered_copy_record(path), build_folders.NumberedCopyRemovalPending)

        worktrees = record.git_directory.parent
        moved = worktrees.with_name("worktrees-moved")
        _ = worktrees.rename(moved)
        worktrees.mkdir()
        kept, = build_copies.release_unit_copies(path.parent)
        self.assertIsInstance(kept, build_copies.KeptCopy)
        self.assertTrue(build_folders.lease_path(path).is_file())
        worktrees.rmdir()
        _ = moved.rename(worktrees)

        self.assertEqual(build_copies.release_unit_copies(path.parent), [build_copies.ReleasedCopy(path, 0)])
        for entry in (build_folders.lease_path(path), path.with_suffix(".lock"),
                      record.git_directory.with_suffix(".lock"), *worktrees.glob(".removing-*")):
            self.assertFalse(os.path.lexists(entry), entry)

    def test_remove_numbered_copy_refuses_a_held_copy(self) -> None:
        with self.take_queue_copy() as copy:
            with self.assertRaises(build_copies.BuildFolderInUse):
                _ = build_copies.remove_numbered_copy(copy.path)
            self.assertTrue(copy.path.is_dir())

    def test_manual_copy_removal_retains_the_refusal_when_a_lock_arrives_after_the_claim(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        claim = build_copies.claim_unused_build_folder

        @contextmanager
        def claim_then_lock(candidate: Path, **_keywords: object) -> Generator[build_copies.ClaimedBuildFolder]:
            with claim(candidate) as held, build_folders.folder_removal_lease(candidate) as lease:
                self.assertIsInstance(lease, build_folders.HeldFolderRemovalLease)
                yield held

        with (mock.patch.object(build_copies, "claim_unused_build_folder", claim_then_lock),
              self.assertRaises(build_copies.BuildFolderInUse) as refusal):
            _ = build_copies.remove_numbered_copy(path)
        self.assertEqual(str(refusal.exception), f"{path}: the guarded removal kept the copy")
        self.assertTrue(path.is_dir())

    def test_sweep_notices_distinguish_copy_guard_refusals_from_a_held_lease(self) -> None:
        _ = self.git(self.source, "update-ref", "refs/remotes/origin/main", self.base)
        cases = (
            ("protected mount", "may_remove_folder_tree", "the folder or a mount is protected"),
            ("guarded removal", "_remove_build_folder", "the guarded removal kept the copy"),
            ("held lease", None, "a lease lock is active"),
        )
        for number, (case, check, reason) in enumerate(cases, 1):
            with (self.subTest(case=case), mock.patch.dict(os.environ, {"HOME": str(self.root)}),
                  ExitStack() as stack):
                with build_copies.take_copy(self.source, self.base, showrunner="builds", unit="queue",
                                            work="sweep", purpose="test",
                                            selection=build_copies.ExactCopyRequest(number)) as copy:
                    path = copy.path
                cutoff = (path / build_folders.COPY_USE_STAMP).stat().st_mtime + 1
                if check is not None:
                    result = build_folders.FolderRemovalResult.PROTECTED if check == "_remove_build_folder" else False
                    _ = stack.enter_context(mock.patch.object(build_folders, check, return_value=result))
                else:
                    _ = stack.enter_context(build_folders.folder_removal_lease(path))
                send = stack.enter_context(mock.patch.object(sweep, "send_sweep_keep"))
                for expected in (0, int(check is not None)):
                    notices = sweep.SweepNotices(observed={path})
                    with redirect_stdout(io.StringIO()) as printed:
                        self.assertEqual(finished_output.remove_finished_numbered_copy(
                            finished_output.FinishedNumberedCopy(path), cutoff=cutoff,
                            on_failure=notices.record_failure), 1)
                    self.assertIn(reason, printed.getvalue())
                    notices.publish()
                    self.assertEqual(send.call_count, expected)
                if check is not None:
                    assert send.call_args is not None
                    self.assertEqual(send.call_args.args[0], ((path, f"{path}: {reason}"),))
                self.assertTrue(path.is_dir())

    def test_copies_remove_copy_refuses_another_units_copy(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        for sibling in ("other", "resources"):
            with self.subTest(caller=sibling), mock.patch.object(copies, "caller_copy_owner",
                                                                   return_value=copies.CopyRemover(sibling, frozenset())):
                with self.assertRaisesRegex(copies.CopyError, "belongs to unit 'queue'"):
                    copies.remove_numbered_copy(path)
        self.assertTrue(path.is_dir())
        delete = build_folders.CheckedRemovalTree.remove

        def check_row(tree: build_folders.CheckedRemovalTree, *, repair_access: bool = False) -> None:
            [log] = store.root().glob("*/*.jsonl")
            row = cast(dict[str, object], json.loads(log.read_text().splitlines()[-1]))
            self.assertEqual((row["folder"], row["outcome"]), (str(path), "intent"))
            delete(tree, repair_access=repair_access)

        with (mock.patch.object(build_folders.CheckedRemovalTree, "remove", check_row),
              mock.patch.object(copies, "caller_copy_owner", return_value=copies.CopyRemover("builds", frozenset())),
              redirect_stdout(io.StringIO()) as printed):
            copies.remove_numbered_copy(path)
        self.assertEqual(printed.getvalue(), f"removed {path}: numbered copy\n")
        self.assertFalse(path.exists())

    def test_numbered_removal_keeps_a_replacement_unit_parent_after_review(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        parent = path.parent
        original = parent.with_name("original")
        remove = build_folders.remove_build_folder_result

        def replace_parent(target: Path, **_kwargs: object) -> object:
            if target == path:
                _ = parent.rename(original)
                path.mkdir(parents=True)
                _ = (path / "canary").write_text("keep")
            return cast(object, mock.DEFAULT)

        with mock.patch.object(build_folders, "remove_build_folder_result", wraps=remove, side_effect=replace_parent):
            with self.assertRaises(copies.CopyError):
                _ = self.remove_as_queue(path)
        self.assertTrue((original / path.name).is_dir())
        self.assertEqual((path / "canary").read_text(), "keep")

    def leftover(self, path: Path, *, lease: dict[str, object] | None, folder: bool = False) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.with_name(path.name + ".lock").write_bytes(b"")
        if lease is not None:
            _ = build_folders.lease_path(path).write_text(json.dumps(lease))
        if folder:
            path.mkdir()
            _ = (path / "output.txt").write_text("test output\n")
        return path

    def remove_as_queue(self, path: Path) -> str:
        with (mock.patch.object(copies, "caller_copy_owner", return_value=copies.CopyRemover("queue", frozenset())),
              redirect_stdout(io.StringIO()) as printed):
            copies.remove_numbered_copy(path)
        return printed.getvalue()

    def test_copies_remove_copy_clears_named_pairs_and_ended_test_runs(self) -> None:
        ended = subprocess.Popen(["true"])
        _ = ended.wait(timeout=TEST_HANG_GUARD_SECS)
        build = build_folders.build_root()
        named = self.leftover(self.root / "workspaces/claude/queue/runfix", lease={"unit": "", "pid": ended.pid})
        lone = self.leftover(build / "hana/queue/mainmerge", lease=None)
        test_run = self.leftover(build / "test-runs/claude/queue/1/t-ended", folder=True,
                                 lease={"unit": "", "pid": ended.pid})
        for path, removed in ((named, "lock and lease pair of a removed folder"),
                              (lone, "lock and lease pair of a removed folder"),
                              (test_run, "test run folder of an ended process")):
            with self.subTest(path=path):
                pruned = f". Pruned {path.parent}, {path.parent.parent}" if path == test_run else ""
                self.assertEqual(self.remove_as_queue(path), f"removed {path}: {removed}{pruned}\n")
                for entry in (path, build_folders.lease_path(path), path.with_name(path.name + ".lock")):
                    self.assertFalse(os.path.lexists(entry), entry)
        self.assertFalse(test_run.parent.exists())
        self.assertFalse(test_run.parent.parent.exists())
        self.assertTrue(test_run.parent.parent.parent.is_dir())

    def test_removal_checks_the_test_run_owner_under_its_lease(self) -> None:
        build = build_folders.build_root()
        folder = self.leftover(build / "test-runs/claude/queue/1/t-ended", folder=True, lease={"pid": 1})
        lock = folder.with_name(folder.name + ".lock")

        def read_owner(path: Path, directory: int, *, allow_released: bool = False,
                       authorized: build_folders.AuthorizedRemovalParent | None = None) -> build_folders.LeaseOwnerState:
            self.assertIsNotNone(authorized)
            self.assertFalse(allow_released)
            self.assertEqual(path, folder)
            self.assertTrue(os.path.samestat(os.fstat(directory), folder.parent.stat()))
            with lock.open("rb") as probe, self.assertRaises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return build_folders.LeaseOwnerState.ENDED

        with mock.patch.object(build_folders, "_lease_owner_state", read_owner):
            self.assertIn("test run folder of an ended process", self.remove_as_queue(folder))
        self.assertFalse(folder.exists())

    def test_ended_run_writes_its_intent_when_only_sidecars_remain_at_removal(self) -> None:
        path = self.leftover(build_folders.build_root() / "test-runs/claude/queue/1/t-ended",
                             folder=True, lease={"unit": "", "pid": 1})
        lease_name = build_folders.lease_path(path).name
        unlink = os.unlink
        calls: list[str] = []

        def disappear(*_args: object, **_kwargs: object) -> build_folders.LeaseOwnerState:
            shutil.rmtree(path)
            return build_folders.LeaseOwnerState.ENDED

        def check_intent(name: str, *, dir_fd: int | None = None) -> None:
            if name in (lease_name, path.name + ".lock"):
                [log] = store.root().glob("*/*.jsonl")
                row = cast(dict[str, object], json.loads(log.read_text().splitlines()[-1]))
                self.assertEqual((row["folder"], row["outcome"]), (str(path), "intent"))
                calls.append(name)
            unlink(name, dir_fd=dir_fd)

        with (mock.patch.object(build_folders, "_lease_owner_state", disappear),
              mock.patch.object(os, "unlink", check_intent)):
            _ = self.remove_as_queue(path)
        self.assertCountEqual(calls, [lease_name, path.name + ".lock"])

    def test_copies_remove_copy_prunes_parents_on_a_test_run_removal_retry(self) -> None:
        with subprocess.Popen(["true"]) as owner:
            self.assertEqual(owner.wait(timeout=TEST_HANG_GUARD_SECS), 0)
            pid = owner.pid
        path = build_folders.build_root() / "test-runs/claude/queue/1/t-ended"
        run = self.leftover(path, folder=True, lease={"unit": "", "pid": pid})
        shutil.rmtree(run)
        lock = run.with_name(run.name + ".lock")
        lease = build_folders.lease_path(run)
        self.assertTrue(lock.is_file())
        self.assertTrue(lease.is_file())

        self.assertEqual(self.remove_as_queue(run), (
            f"removed {run}: lock and lease pair of a removed folder. "
            + f"Pruned {run.parent}, {run.parent.parent}\n"
        ))
        for removed in (lock, lease, run.parent, run.parent.parent):
            self.assertFalse(os.path.lexists(removed), removed)
        self.assertTrue(run.parent.parent.parent.is_dir())

    def test_removing_a_test_run_keeps_a_parent_that_its_copy_or_another_run_uses(self) -> None:
        with subprocess.Popen(["true"]) as owner:
            self.assertEqual(owner.wait(timeout=TEST_HANG_GUARD_SECS), 0)
            pid = owner.pid
        build = build_folders.build_root()
        unit = build / "test-runs/claude/queue"
        copy, lock, other_run = (build / "claude/queue/1", build / "claude/queue/2.lock", unit / "3/other")
        copy.mkdir(parents=True)
        lock.touch()
        other_run.mkdir(parents=True)
        for number in (1, 2, 3):
            parent = unit / str(number)
            run = self.leftover(parent / "t-ended", folder=True, lease={"unit": "", "pid": pid})
            with self.subTest(parent=parent):
                self.assertEqual(self.remove_as_queue(run), f"removed {run}: test run folder of an ended process\n")
                self.assertFalse(run.exists())
                self.assertTrue(parent.is_dir())

    def test_copies_remove_copy_keeps_a_leftover_without_proof(self) -> None:
        build = build_folders.build_root()
        held = self.leftover(self.root / "workspaces/claude/queue/held", lease={"unit": "", "pid": os.getpid()})
        descriptor = os.open(held.with_name(held.name + ".lock"), os.O_RDWR)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        live = self.leftover(build / "test-runs/claude/queue/1/t-live", folder=True, lease={"unit": "", "pid": os.getpid()})
        present = self.leftover(build / "hana/queue/present", lease={"unit": "", "pid": os.getpid()}, folder=True)
        other = self.leftover(build / "hana/other/runfix", lease=None)
        named = self.leftover(build / "hana/queue/named", lease={"unit": "spare", "pid": os.getpid()})
        for path, reason in ((held, "kept: .*lock is held"),
                             (live, "kept: .*does not prove that the test run process has ended"),
                             (present, "kept: .*the folder exists"),
                             (other, "belongs to unit 'other'"),
                             (named, "the lease names unit 'spare', but the path names 'queue'"),
                             (self.root / "elsewhere/queue/runfix", "expected a numbered copy, a named folder pair")):
            with self.subTest(path=path), self.assertRaisesRegex(copies.CopyError, reason):
                _ = self.remove_as_queue(path)
        for path in (held, live, present, other, named):
            self.assertTrue(os.path.lexists(path.with_name(path.name + ".lock")), path)
        for path in (live, present):
            self.assertTrue((path / "output.txt").exists(), path)

    def test_claim_refuses_a_numbered_copy_held_by_take(self) -> None:
        with self.take_queue_copy() as copy:
            with self.assertRaisesRegex(build_copies.BuildFolderInUse, "claim lock"), (
                    build_copies.claim_unused_build_folder(copy.path)):
                self.fail("The claim admitted a held copy")

    def test_keep_file_excludes_a_numbered_copy_from_inventory_and_claims(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        marker = build_folders.copy_keep_file(path)
        self.assertIn(path, [row.path for row in self.unused_build_folders()])

        for reason, state in (("", "free"), ("checkout cleanup remains unconfirmed\n", "kept")):
            with self.subTest(state=state):
                _ = marker.write_text(reason)
                self.assertEqual(build_folders.build_folder_state(path), state)
                self.assertNotIn(path, [row.path for row in self.unused_build_folders()])
                with self.assertRaisesRegex(build_copies.BuildFolderInUse, "has a keep file"), (
                        build_copies.claim_unused_build_folder(path)):
                    self.fail("The claim admitted a numbered copy with a keep file")

    def test_claim_keeps_a_copy_and_blocks_another_take(self) -> None:
        with self.take_queue_copy() as copy:
            artifact = copy.cargo_dir / "artifact"
            _ = artifact.write_text("build output\n")

        with build_copies.claim_unused_build_folder(copy.path):
            self.assertEqual(artifact.read_text(), "build output\n")
            with self.take_queue_copy() as other:
                self.assertEqual(other.number, 2)
        self.assertEqual(artifact.read_text(), "build output\n")
        with self.take_queue_copy() as reused:
            self.assertEqual(reused.path, copy.path)

    def test_take_refuses_an_ancestor_claim_before_trying_another_number(self) -> None:
        parent = self.make_temporary()
        _ = self.git(self.source, "remote", "set-url", "origin", f"git@example.invalid:group/{parent.name}.git")

        def first_number() -> Iterator[int]:
            yield 1
            self.fail("The take tried a second number")

        with (mock.patch.object(os, "kill", side_effect=ProcessLookupError),
              mock.patch.object(build_copies, "_copy_order", return_value=first_number()),
              build_copies.claim_unused_build_folder(parent)):
            with self.assertRaises(build_folders.BuildFolderClaimHeld) as held, self.take_queue_copy():
                self.fail("The take entered a claimed ancestor")
            self.assertEqual(str(held.exception), f"{parent}: the build folder claim lock is held")

    def test_take_ignores_a_missing_alternate_object_store(self) -> None:
        temporary = self.make_temporary()
        alternates = self.source / ".git/objects/info/alternates"
        store = temporary / "objects"
        _ = alternates.write_text(f"{store}\n")
        root = build_folders.build_root()
        with build_folders.build_folder_claim_lock(temporary, root, exclusive=True):
            with self.take_queue_copy() as copy:
                self.assertEqual(self.git(copy.path, "rev-parse", "HEAD"), self.base)
        _ = shutil.copytree(self.source / ".git/objects", store, ignore=shutil.ignore_patterns("alternates"))
        with build_folders.build_folder_claim_lock(temporary, root, exclusive=True):
            with self.assertRaisesRegex(build_folders.CopySourceBusy, "claim lock is held"), self.take_queue_copy():
                self.fail("The take used an object store in a claimed folder")

    def test_take_ignores_a_regular_file_named_as_an_alternate_object_store(self) -> None:
        temporary = self.make_temporary()
        file = temporary / "objects"
        _ = file.write_text("regular file\n")
        alternates = self.source / ".git/objects/info/alternates"
        _ = alternates.write_text(f"{file}\n")

        with build_folders.build_folder_claim_lock(temporary, build_folders.build_root(), exclusive=True):
            with self.take_queue_copy() as copy:
                self.assertEqual(self.git(copy.path, "rev-parse", "HEAD"), self.base)

            store = self.root / "alternate-objects"
            (store / "info").mkdir(parents=True)
            (store / "info/alternates").symlink_to(file)
            _ = file.write_text(f"{self.source / '.git/objects'}\n")
            _ = alternates.write_text(f"{store}\n")
            with self.assertRaisesRegex(build_folders.CopySourceBusy, "claim lock is held"), self.take_queue_copy():
                self.fail("The take read an alternates file in a claimed folder")

    def test_claim_blocks_a_new_shared_scratch_clone(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path

        session = self.root / "session-clones"
        session.mkdir()
        for caller in (None, session):
            with self.subTest(caller=caller), mock.patch.object(session_folder, "caller_folder", return_value=caller):
                with build_copies.claim_unused_build_folder(path):
                    with self.assertRaisesRegex(copies.CopyError, "claim lock"):
                        _ = copies.clone(path, task="gate:blocked")
                clone = copies.clone(path, task="gate:free")
                self.assertTrue((clone / ".git/objects/info/alternates").is_file())

    def test_ssh_source_holds_the_numbered_copy_through_fetch(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        tree = self.git(path, "rev-parse", "HEAD^{tree}")
        real_git = copies.git
        fetches: list[Path] = []

        def check_fetch(folder: Path, *arguments: str, data: bytes | None = None) -> bytes:
            if arguments[:4] == ("fetch", "-q", "--", str(path)):
                with self.assertRaisesRegex(build_copies.BuildFolderInUse, "claim lock"), (
                        build_copies.claim_unused_build_folder(path)):
                    self.fail("The claim admitted the SSH source during fetch")
                fetches.append(folder)
            return real_git(folder, *arguments, data=data)

        trust = copies.SshSourceTrust(lambda _: False, lambda _: False, lambda _: False)
        with mock.patch.object(copies, "git", side_effect=check_fetch):
            with copies.remote_step_source(path, tree, self.source, trust) as checkout:
                self.assertEqual((checkout / "same.txt").read_text(), "unchanged\n")
        self.assertEqual(fetches, [checkout])

    def test_standing_holds_numbered_sources_before_reading_them(self) -> None:
        with self.take_queue_copy() as source, self.take_queue_copy() as edited:
            _ = (edited.path / "same.txt").write_text("working changes\n")
        policy = copies.WorktreeSource(self.base, edited.path)
        read_commit = copies.source_commit
        apply_changes = copies.apply_changes

        def check_read(folder: Path, requested: copies.SourcePolicy) -> str:
            with self.assertRaisesRegex(build_copies.BuildFolderInUse, "claim lock"), (
                    build_copies.claim_unused_build_folder(folder)):
                self.fail("The claim admitted the source during the commit read")
            return read_commit(folder, requested)

        def check_worktree(tree: Path, worktree: Path, base: str) -> copies.EnvrcReference:
            with self.assertRaisesRegex(build_copies.BuildFolderInUse, "claim lock"), (
                    build_copies.claim_unused_build_folder(worktree)):
                self.fail("The claim admitted the worktree while its changes were read")
            return apply_changes(tree, worktree, base)

        with (mock.patch.object(copies, "source_commit", side_effect=check_read) as read,
              mock.patch.object(copies, "apply_changes", side_effect=check_worktree) as apply,
              copies.standing("another-unit", source.path, policy) as prepared):
            self.assertEqual((prepared / "same.txt").read_text(), "working changes\n")
        read.assert_called_once_with(source.path, policy)
        apply.assert_called_once_with(prepared, edited.path, self.base)

    def test_inventory_and_claim_accept_ownerless_temporary_folders(self) -> None:
        root = build_folders.build_root()
        top = self.make_temporary()
        nested = self.make_temporary(root / "widget")
        artifact = top / "artifact"
        _ = artifact.write_text("build output\n")
        nested_artifact = nested / "output"
        _ = nested_artifact.write_text("build output\n")
        (nested / "artifact").symlink_to(nested_artifact.name)
        (nested / "objects").mkdir()
        stray = root / "widget/stray/1"
        stray.mkdir(parents=True)
        unrecorded = nested.with_name("p-freetmp1")
        unrecorded.mkdir()
        with mock.patch.object(os, "kill", side_effect=ProcessLookupError):
            rows = self.unused_build_folders()
            self.assertEqual([entry.path for entry in rows], [top, nested])
            self.assertTrue(all(entry.reason == "ownerless temporary build folder" for entry in rows))
            self.assertFalse(any(entry.review_only for entry in rows))
            self.assertFalse((root / ".build-claim-locks").exists())
            for path in (top, nested):
                with build_copies.claim_unused_build_folder(path):
                    self.assertTrue(path.is_dir())

    def test_inventory_marks_ownerless_temporary_git_storage_for_review(self) -> None:
        root = build_folders.build_root()
        checkout = self.make_temporary()
        objects = self.make_temporary(root / "objects-fixture")
        repository = checkout / "nested" / "source"
        repository.mkdir(parents=True)
        _ = self.git(repository, "init", "-q")
        _ = shutil.copytree(self.source / ".git/objects", objects / "object-store")
        with mock.patch.object(os, "kill", side_effect=ProcessLookupError):
            rows = self.unused_build_folders()
            self.assertEqual({row.path for row in rows}, {checkout, objects})
            for row in rows:
                with self.subTest(path=row.path):
                    self.assertTrue(row.review_only)
                    self.assertEqual(row.reason, git_files.GIT_STORAGE_REASON)
                    self.assertGreater(row.bytes, 0)
                    with self.assertRaisesRegex(build_copies.BuildFolderReviewOnly, row.reason), (
                            build_copies.claim_unused_build_folder(row.path)):
                        self.fail("The claim admitted a temporary folder with Git storage")
                    cleanup = mock.Mock()
                    self.assertFalse(build_folders.remove_build_folder(row.path, delete=cleanup))
                    cleanup.assert_not_called()

    def test_inventory_and_claim_refuse_an_external_symbolic_link(self) -> None:
        temporary = self.make_temporary()
        nested = temporary / "nested"
        nested.mkdir()
        (nested / "outside").symlink_to(os.path.relpath(self.source.parent, nested), target_is_directory=True)
        self.assertTrue((nested / "outside" / self.source.name / ".git").is_dir())
        with mock.patch.object(os, "kill", side_effect=ProcessLookupError):
            row, = self.unused_build_folders()
            self.assertEqual(row.path, temporary)
            self.assertTrue(row.review_only)
            self.assertEqual(row.reason, build_folders.EXTERNAL_LINK_REASON)
            with self.assertRaisesRegex(build_copies.BuildFolderReviewOnly, row.reason), (
                    build_copies.claim_unused_build_folder(temporary)):
                self.fail("The claim admitted a link outside the temporary folder")
            cleanup = mock.Mock()
            self.assertFalse(build_folders.remove_build_folder(temporary, delete=cleanup))
            cleanup.assert_not_called()

    def test_temporary_review_scans_each_directory_once_without_path_status_calls(self) -> None:
        temporary = self.make_temporary()
        nested = temporary / "nested"
        nested.mkdir()
        artifact = nested / "artifact"
        _ = artifact.write_text("build output\n")
        (temporary / "link").symlink_to("nested/artifact")
        (nested / "link").symlink_to("../nested/artifact")
        _ = (temporary / "42.keep").write_text("Not a numbered copy\n")
        with build_folder_lock.folder_parent(nested, temporary, create=False) as parent:
            descriptor = build_folder_lock.open_lock(nested, parent, create=True)
            try:
                build_folder_lock.mark_lock(descriptor)
            finally:
                os.close(descriptor)
        rules = build_folders.FixedFolderRemovalRules.read()
        with (
            ExitStack() as leases,
            mock.patch.object(folder_publication, "folder_settings", side_effect=AssertionError("The scan read configuration")),
            mock.patch.object(os, "scandir", wraps=os.scandir) as scan,
            mock.patch.object(os, "stat", wraps=os.stat) as status,
            mock.patch.object(os, "lstat", wraps=os.lstat) as link_status,
        ):
            self.assertIsNone(build_folders.hold_child_leases(temporary, leases, rules=rules, review_temporary=True))
            self.assertEqual(scan.call_count, 2)
            self.assertTrue(all(call.kwargs.get("dir_fd") is not None for call in status.call_args_list))
            link_status.assert_not_called()

    def test_temporary_review_refuses_an_unverified_directory_without_path_status_calls(self) -> None:
        temporary = self.make_temporary()
        rules = build_folders.FixedFolderRemovalRules.read()
        settings = conf.read_or_repository("build_folders")
        effective_root = build_folders.build_root()
        with (
            mock.patch.object(folder_publication, "folder_settings", return_value=settings),
            mock.patch.object(os, "open", side_effect=PermissionError("build root unreadable")),
            mock.patch.object(os, "lstat", wraps=os.lstat) as link_status,
            mock.patch.object(os, "stat", wraps=os.stat) as status,
        ):
            with self.assertRaisesRegex(build_folders.RemovalTreeChanged, "cannot open the build root"):
                _ = build_folders.FixedFolderRemovalRules.read(effective_root=effective_root)
            status.assert_not_called()
            link_status.assert_not_called()

        module, name = (fcntl, "fcntl") if sys.platform == "darwin" else (os, "readlink")
        with (
            ExitStack() as leases,
            mock.patch.object(module, name, side_effect=PermissionError("directory path unavailable")),
            mock.patch.object(os, "lstat", wraps=os.lstat) as link_status,
            mock.patch.object(os, "stat", wraps=os.stat) as status,
            mock.patch.object(os, "scandir", wraps=os.scandir) as scan,
        ):
            with self.assertRaisesRegex(build_folders.RemovalTreeChanged, "cannot identify the open directory"):
                _ = build_folders.hold_child_leases(temporary, leases, rules=rules, review_temporary=True)
            status.assert_not_called()
            link_status.assert_not_called()
            scan.assert_not_called()
        self.assertTrue(temporary.is_dir())

    def test_inventory_refuses_a_fixed_descendant_before_reviewing_the_temporary_folder(self) -> None:
        temporary = self.make_temporary()
        fixed = temporary / "hana" / "mac"
        fixed.mkdir(parents=True)
        _ = build_folders.lease_path(fixed).write_text(json.dumps({"repository": "hana", "machine": "mac"}))
        with build_folder_lock.folder_parent(fixed, temporary, create=False) as parent:
            descriptor = build_folder_lock.open_lock(fixed, parent, create=True)
            try:
                build_folder_lock.mark_lock(descriptor)
            finally:
                os.close(descriptor)
        (temporary / "outside").symlink_to(self.source, target_is_directory=True)

        with mock.patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual(self.unused_build_folders(), [])
            with self.assertRaisesRegex(build_copies.BuildFolderInUse, "cannot remove a fixed build folder"), (
                    build_copies.claim_unused_build_folder(temporary)):
                self.fail("The claim admitted a temporary folder with a fixed descendant")

    def test_inventory_and_claim_keep_a_temporary_folder_with_a_live_owner(self) -> None:
        path = self.make_temporary()
        _ = build_folders.lease_path(path).write_text(json.dumps({"pid": os.getpid(), "released": True}))
        self.assertEqual(self.unused_build_folders(), [])
        with self.assertRaisesRegex(build_copies.BuildFolderInUse, "the lease owner is active$"), (
                build_copies.claim_unused_build_folder(path)):
            self.fail("The claim admitted a temporary folder with a live owner")

    def test_inventory_and_claim_keep_a_temporary_folder_with_a_held_lease(self) -> None:
        path = self.make_temporary()
        with (mock.patch.object(os, "kill", side_effect=ProcessLookupError),
              build_folders.folder_removal_lease(path)):
            self.assertEqual(self.unused_build_folders(), [])
            with self.assertRaisesRegex(build_copies.BuildFolderInUse, "a lease lock is active"), (
                    build_copies.claim_unused_build_folder(path)):
                self.fail("The claim admitted a held temporary folder")

    def test_temporary_owner_cleanup_keeps_a_source_during_clone(self) -> None:
        root = build_folders.build_root()
        root.mkdir()
        owner_code = """import sys
from scripts.lib import build_folders as folders
request = folders.UniqueBuildFolder('p-', folders.ExplicitBuildParent(folders.build_root()))
with folders.temporary_build_folder(request) as path:
    print(path, flush=True)
    sys.stdin.read()
"""
        with subprocess.Popen([sys.executable, "-c", owner_code], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as owner:
            assert owner.stdout is not None
            name = cast(str, owner.stdout.readline()).strip()
            self.assertTrue(name, "The owner did not report its folder")
            temporary = Path(name)
            source = temporary / "repository"
            _ = self.git(self.source, "clone", "--", str(self.source), str(source))
            initialize_git = copies.initialize_git

            def finish_owner(tree: Path, checkout: Path) -> None:
                _, errors = owner.communicate(input="", timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(owner.returncode, 0, errors)
                self.assertTrue(source.is_dir())
                self.assertTrue(build_folders.lease_path(temporary).is_file())
                self.assertTrue(temporary.with_name(temporary.name + ".lock").is_file())
                with self.assertRaisesRegex(build_copies.BuildFolderInUse, "claim lock"), (
                        build_copies.claim_unused_build_folder(temporary)):
                    self.fail("The claim admitted the temporary source during clone")
                initialize_git(tree, checkout)

            with mock.patch.object(copies, "initialize_git", side_effect=finish_owner):
                clone = copies.clone(source, task="gate:temporary-owner")

        self.assertEqual(self.git(clone, "rev-parse", "HEAD"), self.base)
        shutil.rmtree(clone)
        self.assertEqual([entry.path for entry in self.unused_build_folders() if entry.review_only], [temporary])
        with self.assertRaisesRegex(build_copies.BuildFolderReviewOnly, git_files.GIT_STORAGE_REASON), (
                build_copies.claim_unused_build_folder(temporary)):
            self.fail("The claim admitted a source after the clone ended")

    def test_temporary_owner_cleanup_keeps_the_source_of_a_finished_clone(self) -> None:
        root = build_folders.build_root()
        root.mkdir()
        request = build_folders.UniqueBuildFolder("p-", build_folders.ExplicitBuildParent(root))
        with build_folders.temporary_build_folder(request) as temporary:
            source = temporary / "repository"
            _ = self.git(self.source, "clone", "--", str(self.source), str(source))
            clone = copies.clone(source, task="gate:finished-clone")
        self.assertEqual(self.git(clone, "rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git(clone, "show", "HEAD:same.txt"), "unchanged")
        self.assertTrue(source.is_dir())
        self.assertTrue(build_folders.lease_path(temporary).is_file())

    def test_temporary_claim_blocks_a_clone_and_refuses_an_existing_borrower(self) -> None:
        temporary = self.make_temporary()
        source = temporary / "repository"
        _ = self.git(self.source, "clone", "--", str(self.source), str(source))
        with mock.patch.object(os, "kill", side_effect=ProcessLookupError):
            with build_folders.build_folder_claim_lock(temporary, build_folders.build_root(), exclusive=True):
                with self.assertRaisesRegex(copies.CopyError, "claim lock"):
                    _ = copies.clone(source, task="gate:blocked")
                with self.assertRaisesRegex(scratch.ScratchError, "claim lock"), scratch.copy_lock(source):
                    self.fail("Scratch admitted a claimed temporary source")
            clone = copies.clone(source, task="gate:borrowed")
            self.assertEqual(self.git(clone, "rev-parse", "HEAD"), self.base)
            with self.assertRaisesRegex(build_copies.BuildFolderReviewOnly, git_files.GIT_STORAGE_REASON), (
                    build_copies.claim_unused_build_folder(temporary)):
                self.fail("The claim admitted the source of a scratch clone")
            self.assertEqual([entry.path for entry in self.unused_build_folders() if entry.review_only], [temporary])

    def test_temporary_claim_refuses_the_source_of_a_numbered_copy(self) -> None:
        temporary = self.make_temporary()
        source = temporary / "repository"
        _ = self.git(self.source, "clone", "--", str(self.source), str(source))
        _ = self.git(source, "remote", "set-url", "origin", "git@example.invalid:group/widget.git")
        with self.take_queue_copy(source, self.base) as copy:
            pass
        with mock.patch.object(os, "kill", side_effect=ProcessLookupError):
            with self.assertRaisesRegex(build_copies.BuildFolderReviewOnly, git_files.GIT_STORAGE_REASON), (
                    build_copies.claim_unused_build_folder(temporary)):
                self.fail("The claim admitted the source of a numbered copy")
            rows = self.unused_build_folders()
        self.assertIn(copy.path, [entry.path for entry in rows if not entry.review_only])
        self.assertEqual([entry.path for entry in rows if entry.review_only], [temporary])

    def test_numbered_claim_refuses_direct_and_transitive_numbered_borrowers(self) -> None:
        with self.take_queue_copy() as candidate:
            source = candidate.path / "repository"
            _ = self.git(self.source, "clone", "--", str(self.source), str(source))
        middle = self.root / "middle"
        outside = self.root / "outside"
        _ = self.git(source, "clone", "--shared", "--", str(source), str(middle))
        _ = self.git(middle, "clone", "--shared", "--", str(middle), str(outside))
        middle_alternates = middle / ".git/objects/info/alternates"
        for unit, repository in (("alternate-borrower", outside), ("direct-borrower", source)):
            with self.subTest(unit=unit):
                if repository == source:
                    _ = middle_alternates.write_text(f"{self.source / '.git/objects'}\n")
                _ = self.git(repository, "remote", "set-url", "origin", "git@example.invalid:group/widget.git")
                with build_copies.take_copy(repository, self.base, showrunner="builds", unit=unit,
                                            work="proof", purpose="test") as borrower:
                    pass
                with self.assertRaisesRegex(build_copies.BuildFolderInUse, "still uses its Git source") as refusal:
                    with build_copies.claim_unused_build_folder(candidate.path):
                        self.fail("The claim admitted a source that a numbered copy uses")
                self.assertIn(str(borrower.path), str(refusal.exception))
                self.assertNotIn(candidate.path, [entry.path for entry in self.unused_build_folders()])
                self.assertEqual(self.git(borrower.path, "show", "HEAD:same.txt"), "unchanged")

    def test_claim_protects_a_git_directory_link_used_by_an_outside_checkout(self) -> None:
        with self.take_queue_copy() as copy:
            pass
        link = copy.path / "git-directory"
        link.symlink_to(self.source / ".git", target_is_directory=True)
        hop = self.root / "git-hop"
        hop.symlink_to(link, target_is_directory=True)
        outside = copy_record.copies_root() / "widget-legacy" / "borrower"
        with build_copies.claim_unused_build_folder(copy.path):
            outside.mkdir(parents=True)
            _ = (outside / ".git").write_text(f"gitdir: {hop}\n")
            with self.assertRaisesRegex(copies.CopyError, "claim lock"):
                _ = copies.clone(outside, task="gate:git-directory-link")
        self.assertEqual(self.git(outside, "rev-parse", "HEAD"), self.base)
        with self.assertRaisesRegex(build_copies.BuildFolderInUse, "still uses a Git directory link"), (
                build_copies.claim_unused_build_folder(copy.path)):
            self.fail("The claim admitted a Git directory link that an outside checkout uses")
        self.assertEqual(self.unused_build_folders(), [])

    def test_numbered_removal_keeps_a_copy_when_a_missing_alternate_returns(self) -> None:
        with self.take_queue_copy() as copy:
            pass
        objects = copy.path / "objects"
        objects.mkdir()
        borrower = copy_record.copies_root() / "widget-legacy" / "borrower"
        borrower.mkdir(parents=True)
        _ = self.git(borrower, "init", "-q")
        missing = self.root / "outside" / "objects"
        _ = (borrower / ".git/objects/info/alternates").write_text(f"{missing}\n")
        rename = cast(Callable[[int, str, str], None], getattr(build_folders, "_rename_without_replacing"))

        def restore_after_staging(directory: int, source: str, destination: str) -> None:
            rename(directory, source, destination)
            if source == copy.path.name:
                (missing / "info").mkdir(parents=True)
                _ = (missing / "info/alternates").write_text(f"{objects}\n")

        with (mock.patch.object(build_folders, "_rename_without_replacing", restore_after_staging),
              self.assertRaisesRegex(build_copies.BuildFolderInUse, str(missing))):
            _ = build_copies.remove_numbered_copy(copy.path)

        self.assertTrue(objects.is_dir())
        self.assertTrue((missing / "info/alternates").is_file())

    def registration_with_missing_alternate(self, path: Path) -> tuple[build_folders.NumberedCopySource, Path]:
        record = build_folders.numbered_copy_record(path)
        assert isinstance(record, build_folders.NumberedCopySource)
        (record.git_directory / "objects").mkdir()
        borrower = copy_record.copies_root() / "widget-legacy" / "borrower"
        borrower.mkdir(parents=True)
        _ = self.git(borrower, "init", "-q")
        missing = self.root / "outside" / "objects"
        _ = (borrower / ".git/objects/info/alternates").write_text(f"{missing}\n")
        return record, missing

    def restore_registration_alternate(self, record: build_folders.NumberedCopySource, missing: Path) -> None:
        (missing / "info").mkdir(parents=True)
        _ = (missing / "info/alternates").write_text(f"{record.git_directory / 'objects'}\n")

    def check_registration_after_checkout_deletion(self, *, unit_release: bool) -> None:
        with self.take_queue_copy() as copy:
            pass
        record, missing = self.registration_with_missing_alternate(copy.path)
        delete = build_folders.CheckedRemovalTree.remove

        def restore_after_delete(tree: build_folders.CheckedRemovalTree, *, repair_access: bool = False) -> None:
            delete(tree, repair_access=repair_access)
            self.restore_registration_alternate(record, missing)

        with mock.patch.object(build_folders.CheckedRemovalTree, "remove", restore_after_delete):
            if unit_release:
                result, = build_copies.release_unit_copies(copy.path.parent)
                self.assertIsInstance(result, build_copies.KeptCopy)
            else:
                with self.assertRaisesRegex(build_copies.BuildFolderInUse, "alternate|borrowed"):
                    _ = build_copies.remove_numbered_copy(copy.path)
        self.assertTrue(record.git_directory.is_dir())
        self.assertIsInstance(build_folders.numbered_copy_record(copy.path), build_folders.NumberedCopyRemovalPending)
        (missing / "info/alternates").unlink()
        _ = build_copies.remove_numbered_copy(copy.path)
        self.assertFalse(record.git_directory.exists())

    def test_unit_release_checks_borrowers_after_checkout_deletion(self) -> None:
        self.check_registration_after_checkout_deletion(unit_release=True)

    def test_normal_removal_checks_borrowers_after_checkout_deletion(self) -> None:
        self.check_registration_after_checkout_deletion(unit_release=False)

    def test_saved_removal_checks_a_returned_alternate(self) -> None:
        with self.take_queue_copy() as copy:
            pass
        record, missing = self.registration_with_missing_alternate(copy.path)
        with build_folders.folder_removal_lease(copy.path):
            build_folders.mark_numbered_copy_removal(record)
            shutil.rmtree(copy.path)
        self.restore_registration_alternate(record, missing)

        with self.assertRaisesRegex(build_copies.BuildFolderInUse, "borrowed"):
            _ = build_copies.remove_numbered_copy(copy.path)
        self.assertTrue((record.git_directory / "objects").is_dir())
        self.assertIsInstance(build_folders.numbered_copy_record(copy.path), build_folders.NumberedCopyRemovalPending)

    def test_saved_removal_checks_borrowers_after_opening_the_git_entry(self) -> None:
        with self.take_queue_copy() as copy:
            pass
        record, missing = self.registration_with_missing_alternate(copy.path)
        with build_folders.folder_removal_lease(copy.path):
            build_folders.mark_numbered_copy_removal(record)
            shutil.rmtree(copy.path)
        open_file = os.open

        def restore_before_pointer_read(path: str | bytes | Path, flags: int, mode: int = 0o777, *,
                                        dir_fd: int | None = None) -> int:
            if (path == "gitdir" and dir_fd is not None and not missing.exists()
                    and os.path.samestat(os.fstat(dir_fd), record.git_directory.stat())):
                self.restore_registration_alternate(record, missing)
            return open_file(path, flags, mode, dir_fd=dir_fd)

        with (mock.patch.object(os, "open", restore_before_pointer_read),
              self.assertRaisesRegex(build_copies.BuildFolderInUse, "alternate|borrowed")):
            _ = build_copies.remove_numbered_copy(copy.path)
        self.assertTrue((record.git_directory / "objects").is_dir())

    def test_linked_source_locks_exclude_registration_removal_through_an_alternate(self) -> None:
        with self.take_queue_copy() as copy:
            pass
        record, missing = self.registration_with_missing_alternate(copy.path)
        self.restore_registration_alternate(record, missing)
        borrower = copy_record.copies_root() / "widget-legacy" / "borrower"
        descriptor = build_folders.open_busy_mark(record.git_directory / build_folders.BUSY, create=True)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with self.assertRaises(BlockingIOError), build_folders.linked_source_locks(borrower):
            self.fail("The borrower did not lock the Git registration")
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        with build_folders.linked_source_locks(borrower):
            with self.assertRaises(BlockingIOError):
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_claim_protects_a_git_directory_with_an_external_common_directory(self) -> None:
        with self.take_queue_copy() as copy:
            pass
        outside = copy_record.copies_root() / "widget-legacy" / "borrower"
        outside.parent.mkdir(parents=True)
        _ = self.git(self.source, "worktree", "add", "--detach", str(outside))
        checkout = git_files.at(outside)
        admin = copy.path / "admin"
        _ = checkout.git_dir.rename(admin)
        _ = (admin / "commondir").write_text(f"{checkout.common_dir}\n")
        _ = (outside / ".git").write_text(f"gitdir: {admin}\n")
        self.assertEqual(self.git(outside, "show", "HEAD:same.txt"), "unchanged")
        with self.assertRaisesRegex(build_copies.BuildFolderInUse, "still uses a Git directory in"), (
                build_copies.claim_unused_build_folder(copy.path)):
            self.fail("The claim admitted the Git directory of an outside checkout")
        self.assertEqual(self.unused_build_folders(), [])

    def test_temporary_claim_checks_transitive_alternates_and_intermediate_links(self) -> None:
        temporary = self.make_temporary()
        repository = temporary / "repository"
        _ = self.git(self.source, "clone", "--", str(self.source), str(repository))
        outside = self.root / "unregistered"
        _ = self.git(self.source, "clone", "--shared", "--", str(self.source), str(outside))
        _ = (outside / ".git/objects/info/alternates").write_text(str(repository / ".git/objects") + "\n")
        with mock.patch.object(os, "kill", side_effect=ProcessLookupError):
            with build_folders.build_folder_claim_lock(temporary, build_folders.build_root(), exclusive=True):
                with self.assertRaisesRegex(copies.CopyError, "claim lock"):
                    _ = copies.clone(outside, task="gate:alternate")
            shutil.rmtree(repository)

            alternate = temporary / "objects-list"
            _ = alternate.write_text(str(self.source / ".git/objects") + "\n")
            intermediate = temporary / "objects-link"
            intermediate.symlink_to(alternate)
            borrower = copy_record.copies_root() / "widget-legacy" / "borrower"
            borrower.mkdir(parents=True)
            _ = self.git(borrower, "init", "-q")
            (borrower / ".git/objects/info/alternates").symlink_to(intermediate)
            with self.assertRaisesRegex(build_copies.BuildFolderInUse, "uses an alternates file"), (
                    build_copies.claim_unused_build_folder(temporary)):
                self.fail("The claim admitted an intermediate alternates link")
            self.assertEqual(self.unused_build_folders(), [])

    def test_worktree_paths_outside_a_claimable_folder_do_not_take_claim_locks(self) -> None:
        worktree = build_folders.build_root() / "widget/queue/worktree"
        with build_folders.build_folder_use(worktree) as descriptors:
            self.assertEqual(descriptors, ())
        self.assertFalse((build_folders.build_root() / ".build-claim-locks").exists())

    def test_inventory_lists_a_gone_unit_after_all_its_copies(self) -> None:
        with mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())):
            with self.take_queue_copy() as held:
                with self.take_queue_copy() as other:
                    path = other.path
                unit = held.path.parent
                self.assertEqual([entry.path for entry in self.unused_build_folders()], [path])
            self.assertEqual([entry.path for entry in self.unused_build_folders()], [held.path, path, unit])
            self.assertTrue(unit.is_dir())
            _ = (unit / "unrelated").write_text("keep this file")
            self.assertEqual([entry.path for entry in self.unused_build_folders()], [held.path, path])
            empty = unit.with_name("former-unit")
            with build_folders.unit_allocation_lock(empty, exclusive=False):
                empty.mkdir()
                self.assertNotIn(empty, [entry.path for entry in self.unused_build_folders()])
            self.assertIn(empty, [entry.path for entry in self.unused_build_folders()])

    def test_claim_refuses_a_source_used_by_a_sessionless_clone(self) -> None:
        with self.take_queue_copy() as copy:
            source = copy.path / "repository"
            _ = self.git(self.source, "clone", "--", str(self.source), str(source))
        with mock.patch.object(session_folder, "caller_folder", return_value=None):
            clone = copies.clone(source, task="gate:borrowed")
        self.assertEqual(clone.parent, copy_record.build_root())
        self.assertIn(str(clone), scratch.holds())
        with self.assertRaisesRegex(build_copies.BuildFolderInUse, "still uses its git objects"), (
                build_copies.claim_unused_build_folder(copy.path)):
            self.fail("The claim admitted a source with a scratch clone")
        self.assertNotIn(copy.path, [entry.path for entry in self.unused_build_folders()])

    def test_claim_blocks_a_new_child_maker(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        with build_copies.claim_unused_build_folder(path):
            with self.assertRaisesRegex(build_folders.BuildFolderClaimHeld, "claim lock"), (
                    build_folders.tool_folder("tool", parent=path)):
                self.fail("A tool started inside the claimed copy")
        self.assertFalse((path / "tool").exists())
        with build_folders.tool_folder("tool", parent=path) as child:
            self.assertTrue(child.is_dir())

    def test_claim_blocks_tool_folder_after_removal_of_its_temporary_parent(self) -> None:
        path = self.make_temporary()
        with mock.patch.object(os, "kill", side_effect=ProcessLookupError):
            with build_copies.claim_unused_build_folder(path):
                self.assertTrue(build_folders.remove_build_folder(path))
                self.assertFalse(build_folders.lease_path(path).exists())
                with self.assertRaisesRegex(build_folders.BuildFolderClaimHeld, "claim lock"), (
                        build_folders.tool_folder("tool", parent=path)):
                    self.fail("A tool created its parent during the claim")
                self.assertFalse(path.exists())
        with build_folders.tool_folder("tool", parent=path) as child:
            self.assertTrue(child.is_dir())

    def test_claim_blocks_stable_folder_after_removal_of_its_temporary_parent(self) -> None:
        path = self.make_temporary()
        child = path / "stable"
        command = [sys.executable, "-m", "scripts.lib.build_folders", "stable", "--path", str(child)]
        with mock.patch.object(os, "kill", side_effect=ProcessLookupError):
            with build_copies.claim_unused_build_folder(path):
                self.assertTrue(build_folders.remove_build_folder(path))
                self.assertFalse(build_folders.lease_path(path).exists())
                result = subprocess.run(command, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("claim lock is held", result.stderr)
                with self.assertRaisesRegex(build_folders.BuildFolderClaimHeld, "claim lock"), (
                        build_folder_lock.folder_parent(child, build_folders.build_root(), create=True)):
                    self.fail("The parent opener created a folder during the claim")
                self.assertFalse(path.exists())
        result = subprocess.run(command, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(child.is_dir())

    def test_nested_temporary_claim_blocks_a_parent_lease_and_a_tool(self) -> None:
        parent = build_folders.build_root() / "p-testroot"
        path = self.make_temporary(parent)
        command = [sys.executable, "-m", "scripts.lib.build_folders", "stable", "--path", str(parent)]
        self.assertFalse(build_folders.lease_path(parent).exists())
        with mock.patch.object(os, "kill", side_effect=ProcessLookupError):
            with build_copies.claim_unused_build_folder(path):
                result = subprocess.run(command, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("nested build folder claim lock is held", result.stderr)
                self.assertFalse(build_folders.lease_path(parent).exists())
                with self.assertRaisesRegex(build_folders.BuildFolderClaimHeld, "claim lock"), (
                        build_folders.tool_folder("tool", parent=path)):
                    self.fail("A tool started inside the claimed folder")
        result = subprocess.run(command, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(build_folders.lease_path(parent).is_file())
        with build_folders.tool_folder("tool", parent=path) as tool:
            self.assertTrue(tool.is_dir())

    def test_claim_blocks_a_workspace_in_a_plain_descendant(self) -> None:
        with self.take_queue_copy() as copy:
            tree = copy.path / "plain"
            tree.mkdir()
        with build_copies.claim_unused_build_folder(copy.path):
            with self.assertRaisesRegex(copies.CopyError, "claim lock"), copies.workspace(
                    "queue", self.source, self.base, name="plain", branch="work", path=tree):
                self.fail("A workspace started inside the claimed copy")
        self.assertEqual(list(tree.iterdir()), [])

    def test_claim_blocks_an_alternate_from_a_worktree_source(self) -> None:
        with self.take_queue_copy() as copy:
            source = copy.path
        tree = self.root / "private-copy"
        tree.mkdir()
        _ = self.git(tree, "init", "-q")
        alternate = tree / ".git/objects/info/alternates"
        policy = copies.WorktreeSource(self.base, source)
        with build_copies.claim_unused_build_folder(source):
            with self.assertRaisesRegex(build_folders.BuildFolderClaimHeld, "claim lock"), (
                    copies.requested_source(self.source, policy, copies.NO_MERGE)):
                self.fail("The snapshot read a worktree during the claim")
            with self.assertRaisesRegex(build_folders.BuildFolderClaimHeld, "claim lock"), (
                    copies.worktree_objects(tree, source)):
                self.fail("The copy added a borrower during the claim")
            self.assertFalse(alternate.exists())
        with copies.worktree_objects(tree, source):
            self.assertEqual(alternate.read_text().strip(), str(self.source / ".git/objects"))
        with mock.patch.object(build_folders, "inherited_temporary_parent", return_value=self.root):
            with copies.requested_source(self.source, policy, copies.NO_MERGE) as snapshot:
                self.assertTrue((snapshot / "same.txt").is_file())
                with self.assertRaisesRegex(build_copies.BuildFolderInUse, "claim lock"), (
                        build_copies.claim_unused_build_folder(source)):
                    self.fail("The claim admitted a worktree source still in use")

    def test_claim_refuses_an_intermediate_alternates_link(self) -> None:
        with self.take_queue_copy() as copy:
            intermediate = copy.path / "objects-link"
            alternate = self.root / "objects-list"
            _ = alternate.write_text(str(self.source / ".git/objects") + "\n")
            intermediate.symlink_to(alternate)
        borrower = copy_record.copies_root() / "widget-legacy" / "borrower"
        borrower.mkdir(parents=True)
        _ = self.git(borrower, "init", "-q")
        (borrower / ".git/objects/info/alternates").symlink_to(intermediate)
        with self.assertRaisesRegex(build_copies.BuildFolderInUse, "uses an alternates file"), (
                build_copies.claim_unused_build_folder(copy.path)):
            self.fail("The claim admitted an intermediate alternates link")
        self.assertNotIn(copy.path, [entry.path for entry in self.unused_build_folders()])

    def test_claim_blocks_a_clone_that_needs_an_alternate_in_a_copy(self) -> None:
        alternate_source = self.root / "unregistered"
        _ = self.git(self.source, "clone", "--shared", "--", str(self.source), str(alternate_source))
        with self.take_queue_copy() as copy:
            nested = copy.path / "repository"
            _ = self.git(self.source, "clone", "--", str(self.source), str(nested))
        alternate = alternate_source / ".git/objects/info/alternates"
        _ = alternate.write_text(str(nested / ".git/objects") + "\n")
        with build_copies.claim_unused_build_folder(copy.path):
            with self.assertRaisesRegex(copies.CopyError, "claim lock"):
                _ = copies.clone(alternate_source, task="gate:alternate")
        clone = copies.clone(alternate_source, task="gate:alternate")
        self.assertEqual(self.git(clone, "rev-parse", "HEAD"), self.base)
        with self.assertRaisesRegex(build_copies.BuildFolderInUse, "still uses its git objects"), (
                build_copies.claim_unused_build_folder(copy.path)):
            self.fail("The claim admitted a numbered copy with a transitive borrower")

    def test_claim_refuses_a_child_lease_and_live_owner(self) -> None:
        with self.take_queue_copy() as copy:
            pass
        specification = build_folders.BuildFolderSpec(
            kind="tool", parent=copy.path, purpose="tool", suffix_length=0)
        with build_folders.leased_build_folder(specification) as child:
            with self.assertRaisesRegex(build_copies.BuildFolderInUse, r"tool\.lock"), (
                    build_copies.claim_unused_build_folder(copy.path)):
                self.fail("The claim admitted a held child lease")
        with self.assertRaisesRegex(build_copies.BuildFolderInUse, r"tool\.lease\.json"), (
                build_copies.claim_unused_build_folder(copy.path)):
            self.fail(f"The claim admitted the live owner of {child}")

    def test_claim_refuses_nested_and_external_busy_marks(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
            checkout = path / "worktree"
            _ = self.git(self.source, "worktree", "add", "--detach", str(checkout))
            nested = path / "plain/nested"
            nested.mkdir(parents=True)
        git_directory = git_files.at(checkout).git_dir
        self.assertFalse(git_directory.is_relative_to(path))
        for folder in (nested, git_directory):
            with self.subTest(folder=folder), (folder / build_folders.BUSY).open("w") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                with self.assertRaisesRegex(build_copies.BuildFolderInUse, "busy mark is held"), (
                        build_copies.claim_unused_build_folder(path)):
                    self.fail(f"The claim ignored the busy mark in {folder}")
                self.assertNotIn(path, [entry.path for entry in self.unused_build_folders()])
        with build_copies.claim_unused_build_folder(path):
            self.assertTrue(checkout.is_dir())

    def test_busy_mark_check_refuses_conflicting_git_evidence(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        source = build_folders.numbered_copy_record(path)
        assert isinstance(source, build_folders.NumberedCopySource)
        check = signature(build_copies._busy_mark_check)  # pyright: ignore[reportPrivateUsage]
        with build_folders.hold_numbered_copy_git(source) as held, ExitStack() as locks:
            with self.assertRaises(TypeError):
                _ = check.bind(path, None, locks, copy_git=held)

    def test_repository_with_p_prefix_still_lists_numbered_copies(self) -> None:
        _ = self.git(self.source, "remote", "set-url", "origin", "git@example.invalid:group/p-abcd1234.git")
        with self.take_queue_copy() as copy:
            path = copy.path
        self.assertEqual(path.parent.parent.name, "p-abcd1234")
        self.assertIn(path, [entry.path for entry in self.unused_build_folders()])

    def test_claim_refuses_a_copy_with_a_borrower(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
        record = build_folders.numbered_copy_record(path)
        assert isinstance(record, build_folders.NumberedCopySource)
        borrower = copy_record.copies_root() / "widget-legacy" / "borrower"
        borrower.mkdir(parents=True)
        with (mock.patch.object(scratch, "borrower_index", wraps=scratch.borrower_index) as index,
              mock.patch.object(build_copies, "_current_unit_names", return_value={"queue"})):
            first = self.unused_build_folders()
            self.assertEqual([entry.path for entry in first], [path])
            _ = (borrower / copy_record.RECORD).write_text(json.dumps({
                "task": "gate:borrower", "borrows_from": str(record.git_directory / "objects"),
            }))
            with self.assertRaisesRegex(build_copies.BuildFolderInUse, "still uses its git objects"), (
                    build_copies.claim_unused_build_folder(path)):
                self.fail("The claim admitted the source of a borrower")
            self.assertEqual(index.call_count, 2)
        self.assertEqual(self.unused_build_folders(), [])
        self.assertTrue(path.is_dir())

    def test_copy_from_a_clone_removes_its_private_ref_on_release_and_failure(self) -> None:
        source, commit = self.clone_source()
        with self.take_queue_copy() as first:
            path = first.path
        reference = "refs/build-copies/"

        def imported_commit() -> str:
            refs = self.git(self.source, "for-each-ref", "--format=%(refname)", reference).splitlines()
            self.assertEqual(len(refs), 1)
            self.assertTrue(refs[0].startswith(reference + "take-"))
            return self.git(self.source, "rev-parse", refs[0])

        for ending in ("release", "caller failure", "checkout failure", "fetch failure"):
            with self.subTest(ending=ending):
                # Restore the copy's HEAD so every row starts from the source history.
                with self.take_queue_copy():
                    pass
                original = cast(Callable[..., str], getattr(build_copies, "_git"))

                def fail_git(folder: Path, *arguments: str, pass_fds: Sequence[int] = (),
                             accepted: tuple[int, ...] = (0,)) -> str:
                    result = original(folder, *arguments, pass_fds=pass_fds, accepted=accepted)
                    if ((ending == "checkout failure" and "checkout" in arguments)
                            or (ending == "fetch failure" and "fetch" in arguments)):
                        raise build_copies.CopyGitFailure("injected Git failure")
                    return result

                with mock.patch.object(build_copies, "_git", side_effect=fail_git):
                    if ending in ("checkout failure", "fetch failure"):
                        with self.assertRaisesRegex(build_copies.CopyGitFailure, "injected Git failure"):
                            with self.take_queue_copy(source, commit):
                                self.fail("Git failure reached the caller")
                    elif ending == "caller failure":
                        with self.assertRaisesRegex(RuntimeError, "caller failed"):
                            with self.take_queue_copy(source, commit):
                                self.assertEqual(imported_commit(), commit)
                                raise RuntimeError("caller failed")
                    else:
                        with self.take_queue_copy(source, commit):
                            self.assertEqual(imported_commit(), commit)
                self.assertEqual(self.git(self.source, "for-each-ref", reference), "")
                self.assertEqual(build_folders.build_folder_state(path), "free")

    def test_copy_from_a_clone_without_shared_history_is_refused_after_fetch(self) -> None:
        source, _ = self.clone_source()
        _ = self.git(source, "checkout", "--orphan", "unrelated")
        _ = self.git(source, "rm", "-rf", ".")
        _ = (source / "foreign.txt").write_text("foreign history\n")
        commit = commit_repository(source, "unrelated root")
        with self.take_queue_copy() as first:
            path = first.path
        before = self.git(path, "status", "--porcelain=v2")
        original = cast(Callable[..., str], getattr(build_copies, "_git"))
        fetched: list[str] = []
        references: list[str] = []
        comparisons: list[tuple[str, ...]] = []

        def observe_git(folder: Path, *arguments: str, pass_fds: Sequence[int] = (),
                        accepted: tuple[int, ...] = (0,)) -> str:
            result = original(folder, *arguments, pass_fds=pass_fds, accepted=accepted)
            if "fetch" in arguments:
                reference = arguments[-1].partition(":")[2]
                references.append(reference)
                fetched.append(self.git(folder, "rev-parse", reference))
            if arguments[:1] == ("merge-base",):
                comparisons.append(arguments)
            return result

        with mock.patch.object(build_copies, "_git", side_effect=observe_git):
            with self.assertRaises(build_copies.CopyRepositoryMismatch):
                with self.take_queue_copy(source, commit):
                    self.fail("the unrelated repository received a copy")
        self.assertEqual(fetched, [commit])
        self.assertEqual(comparisons, [("merge-base", references[0], self.base)])
        self.assertEqual(self.git(path, "rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git(path, "status", "--porcelain=v2"), before)
        self.assertEqual(self.git(self.source, "for-each-ref", "refs/build-copies/"), "")
        self.assertFalse((path / "foreign.txt").exists())

    def test_clone_creates_a_copy_in_its_persistent_source_repository(self) -> None:
        source, commit = self.clone_source()
        session_copy = self.root / "private-session-copy"
        _ = source.rename(session_copy)
        source = session_copy
        with self.take_queue_copy(source, commit) as copy:
            path = copy.path
            self.assertEqual(self.git(path, "rev-parse", "--git-common-dir"), str(self.source / ".git"))
            self.assertEqual(self.git(path, "rev-parse", "HEAD"), commit)
            self.assertEqual(self.lease(path)["commit"], commit)
        self.assertEqual(self.lease(path)["commit"], commit)
        shutil.rmtree(source)
        with self.take_queue_copy() as reused:
            self.assertEqual(reused.path, path)
            self.assertEqual(self.git(path, "rev-parse", "HEAD"), self.base)

    def test_copy_refuses_stale_or_cyclic_copy_records(self) -> None:
        for outcome in ("stale", "cyclic"):
            with self.subTest(outcome=outcome):
                source, commit = self.clone_source()
                record = source / copy_record.RECORD
                fields = cast(dict[str, object], json.loads(record.read_text()))
                fields["source_path"] = str(self.root / "missing" if outcome == "stale" else source)
                _ = record.write_text(json.dumps(fields))
                reason = "no available persistent source" if outcome == "stale" else "copy sources form a cycle"
                with self.assertRaisesRegex(build_copies.CopyGitFailure, reason):
                    with self.take_queue_copy(source, commit):
                        self.fail("The invalid copy record created a copy.")

    def test_two_copies_share_one_git_config_migration(self) -> None:
        common = self.source / ".git"
        lock_path = common / "build-copy-config.lock"
        first_read, resume_first = threading.Event(), threading.Event()
        release_first = threading.Event()
        rescue_git = cast(Callable[..., subprocess.CompletedProcess[bytes]], getattr(git_rescue, "_git"))
        git = cast(Callable[..., str], getattr(build_copies, "_git"))
        flock = fcntl.flock
        first_copy = build_folders.copy_path("widget", "queue", 1)
        second_copy = first_copy.with_name("2")

        def pause_after_read(folder: Path, *arguments: str, pass_fds: Sequence[int] = (),
                             accepted: tuple[int, ...] = (0,)) -> str:
            result = git(folder, *arguments, pass_fds=pass_fds, accepted=accepted)
            if folder == first_copy and arguments == ("config", "--local", "--get", "core.bare"):
                first_read.set()
                self.assertTrue(resume_first.wait(TEST_HANG_GUARD_SECS), "The second caller did not reach the migration.")
            return result

        def observe_contention(descriptor: int, mode: int) -> None:
            # Resume the first caller when the real lock makes the second caller wait.
            if mode == fcntl.LOCK_EX | fcntl.LOCK_NB and lock_path.exists() and os.path.samestat(os.fstat(descriptor), lock_path.stat()):
                try:
                    flock(descriptor, mode)
                except BlockingIOError:
                    resume_first.set()
                    raise
            else:
                flock(descriptor, mode)

        def release_after_status(folder: Path, *arguments: str, data: bytes = b"", index: Path | None = None,
                                 accepted: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[bytes]:
            result = rescue_git(folder, *arguments, data=data, index=index, accepted=accepted)
            if folder == second_copy and arguments[:1] == ("status",):
                release_first.set()
                self.assertEqual(first.result(timeout=TEST_HANG_GUARD_SECS), first_copy)
            return result

        def take(number: int) -> Path:
            with build_copies.take_copy(self.source, self.base, showrunner="builds", unit="queue",
                    work="proof", purpose="test", selection=build_copies.ExactCopyRequest(number)) as copy:
                if number == 1:
                    self.assertTrue(release_first.wait(TEST_HANG_GUARD_SECS), "The second rescue did not run status.")
                return copy.path

        with (mock.patch.object(build_copies, "_git", side_effect=pause_after_read),
              mock.patch.object(git_rescue, "_git", new=release_after_status),
              mock.patch.object(fcntl, "flock", new=observe_contention),
              ThreadPoolExecutor(max_workers=1) as worker):
            first = worker.submit(take, 1)
            try:
                self.assertTrue(first_read.wait(TEST_HANG_GUARD_SECS), "The first caller did not read core.bare.")
                second_path = take(2)
            finally:
                resume_first.set()
                release_first.set()
            first_path = first.result(timeout=TEST_HANG_GUARD_SECS)

        self.assertEqual((first_path, second_path), (first_copy, second_copy))
        self.assertEqual(self.git(self.source, "config", "--local", "--get-all", "extensions.worktreeConfig"), "true")
        self.assertNotIn("core.bare=", self.git(self.source, "config", "--local", "--list"))
        self.assertEqual(self.git(self.source, "config", "--file", str(common / "config.worktree"),
                                  "--get-all", "core.bare"), "false")

    def test_config_migration_times_out_when_the_repository_lock_is_held(self) -> None:
        common = self.source / ".git"
        lock_path = common / "build-copy-config.lock"
        enable_worktree_config = cast(Callable[[Path, Path, int], None], getattr(build_copies, "_enable_worktree_config"))
        with lock_path.open("w") as held, mock.patch.object(build_folders, "repository_git_timeout", return_value=0.3):
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            with self.assertRaisesRegex(build_copies.CopyGitFailure,
                    r"build-copy-config\.lock: timed out after 0\.3 seconds waiting for the repository config lock"):
                enable_worktree_config(self.source, common, held.fileno())
        self.assertNotIn("extensions.worktreeconfig=", self.git(self.source, "config", "--local", "--list"))

    def test_numbered_take_opens_the_claim_once(self) -> None:
        root = build_folders.build_root()
        with mock.patch.object(build_folder_lock, "hold_named_lock", wraps=build_folder_lock.hold_named_lock) as lock:
            with self.take_queue_copy() as copy:
                relative = copy.path.relative_to(root)
                claim = root / ".build-claim-locks" / relative
                unit = root / ".unit-locks" / relative.parent
                self.assertEqual([call.args for call in lock.call_args_list],
                                 [(unit, root), (claim.parent.parent, root), (claim.parent, root), (claim, root)])
                inode = claim.with_suffix(".lock").stat()
                matches = [fd for fd in copy.pass_fds if os.path.samestat(os.fstat(fd), inode)]
                self.assertEqual(len(matches), 1)

    def test_claim_and_unit_locks_refuse_a_changed_inode(self) -> None:
        with self.take_queue_copy() as copy:
            pass
        with mock.patch.object(build_folder_lock, "lock_current", return_value=False):
            with self.assertRaisesRegex(ValueError, "unit lock changed"), (
                    build_folders.unit_allocation_lock(copy.path.parent, exclusive=True)):
                self.fail("The unit allocation accepted a changed lock")
            with self.assertRaisesRegex(build_copies.BuildFolderInUse, "claim lock changed"), (
                    build_copies.claim_unused_build_folder(copy.path)):
                self.fail("The claim accepted a changed lock")
        with build_copies.claim_unused_build_folder(copy.path):
            self.assertTrue(copy.path.is_dir())

    def test_git_inherits_the_shared_lock_during_copy_config_migration(self) -> None:
        lock_path = self.source / ".git/build-copy-config.lock"
        git = cast(Callable[..., str], getattr(build_copies, "_git"))
        locked_commands: list[tuple[str, ...]] = []

        def observe_git(folder: Path, *arguments: str, pass_fds: Sequence[int] = (),
                        accepted: tuple[int, ...] = (0,)) -> str:
            if lock_path.exists():
                contender = file_lock.take_exclusive(lock_path)
                if isinstance(contender, file_lock.ExclusiveLock):
                    contender.close()
                else:
                    lock_stat = lock_path.stat()
                    self.assertTrue(any(os.path.samestat(os.fstat(fd), lock_stat) for fd in pass_fds),
                                    f"Git did not inherit the shared lock: {arguments}")
                    locked_commands.append(arguments)
            return git(folder, *arguments, pass_fds=pass_fds, accepted=accepted)

        with mock.patch.object(build_copies, "_git", side_effect=observe_git), self.take_queue_copy():
            pass

        self.assertIn(("config", "--local", "--unset", "core.bare"), locked_commands)
        self.assertIn(("config", "--local", "extensions.worktreeConfig", "true"), locked_commands)

    def test_build_output_keeps_new_and_reused_copies_clean_without_a_tracked_ignore_file(self) -> None:
        (self.source / ".gitignore").unlink()
        self.base = commit_repository(self.source, "no tracked ignore file")
        for use in ("new", "reused"):
            with self.subTest(use=use), self.take_queue_copy() as copy:
                _ = (copy.cargo_dir / "build-output").write_text("compiled output\n")
                self.assertEqual(self.git(copy.path, "status", "--porcelain"), "")
        (self.source / "target").mkdir()
        _ = (self.source / "target/build-output").write_text("source build output\n")
        self.assertEqual(self.git(self.source, "status", "--porcelain"), "?? target/")

    def test_copy_rescue_failure_preserves_source_and_output_and_frees_the_lock(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
            _ = (path / "change.txt").write_text("do not lose this edit\n")
            _ = (copy.cargo_dir / "keep").write_text("cached output\n")
        error = git_rescue.RescueError(("git", "update-ref"), "fixture write failure")
        with mock.patch.object(git_rescue, "rescue", side_effect=error) as rescue:
            with self.assertRaises(git_rescue.RescueError), self.take_queue_copy():
                self.fail("reset continued after a failed rescue")
            rescue.assert_called_once()
        self.assertEqual((path / "change.txt").read_text(), "do not lose this edit\n")
        self.assertEqual((path / "target/keep").read_text(), "cached output\n")
        self.assertEqual(self.git(path, "rev-parse", "HEAD"), self.base)
        self.assertEqual(build_folders.build_folder_state(path), "free")

    def test_rows_28_29_fixed_reuse_refuses_untracked_directories_and_keeps_ignored_files(self) -> None:
        _ = (self.source / ".gitignore").write_text("target/\n*.cache\n")
        revision = commit_repository(self.source, "ignore build cache")
        reserved = ("target", build_folders.COPY_USE_STAMP)
        with build_folders.fixed_repository_build_folder("widget", machine="mac-linux", unit="queue") as path:
            build_copies.prepare_fixed_checkout(self.source, path, revision, reserved=reserved)
            untracked = path / "untracked"
            untracked.mkdir()
            proof = untracked / "proof"
            _ = proof.write_text("untracked changes")
            tracked = path / "change.txt"
            _ = tracked.write_text("keep edits before refusal")
            with self.assertRaisesRegex(build_copies.UntrackedCopyDirectories, "untracked folders"):
                build_copies.prepare_fixed_checkout(self.source, path, revision, reserved=reserved)
            self.assertEqual(tracked.read_text(), "keep edits before refusal")
            self.assertEqual(proof.read_text(), "untracked changes")
            proof.unlink()
            untracked.rmdir()
            ignored = path / "scratch.cache"
            _ = ignored.write_text("keep cache")
            build_copies.prepare_fixed_checkout(self.source, path, revision, reserved=reserved)
            self.assertEqual(ignored.read_text(), "keep cache")
            self.assertEqual(tracked.read_text(), "first commit\n")

    def test_row_54_fixed_registration_rescues_existing_files_before_checkout(self) -> None:
        reserved = ("target", build_folders.COPY_USE_STAMP)
        with build_folders.fixed_repository_build_folder("widget", machine="mac-linux", unit="queue") as path:
            tracked = path / "change.txt"
            _ = tracked.write_text("prior checkout content\n")
            build_copies.prepare_fixed_checkout(self.source, path, self.base, reserved=reserved)
            self.assertEqual(tracked.read_text(), "first commit\n")
            self.assertIsInstance(build_folders.fixed_lease_registration(path, self.lease(path)),
                                  build_folders.FixedCheckoutRegistered)
            self.assertNotIn("source", self.lease(path))
        saved, = self.rescue_refs().splitlines()
        self.assertEqual(self.git(self.source, "show", f"{saved}:change.txt"), "prior checkout content")

    def fixed_registration_path(self) -> Path:
        return self.root / "build/widget/mac-linux"

    def assert_registration_refuses_without_changes(
        self, *leftovers: tuple[str, Path], unreadable: Sequence[Path] = (),
    ) -> None:
        path = self.fixed_registration_path()
        build = path.parents[1]
        guest = self.source / ".git/mac-linux-folder.attempt"
        smoke = self.root / ".local/state/mac-queue/smoke-folders"
        before = fixed_registration_snapshot(build, self.source, guest, smoke)
        source = build_folders.FixedCheckoutSource(self.source, build_folders.FixedCheckoutRegistration.MAC_LINUX)
        with (self.assertRaises(build_folders.IncompleteFixedRegistration) as refused,
              build_folders.fixed_repository_build_folder("widget", machine="mac-linux", unit="retry",
                                                          checkout_source=source)):
            self.fail("The allocator admitted a folder with registration leftovers")
        command = shlex.join(("git", "-C", str(self.source), "worktree", "list", "--porcelain"))
        lines = str(refused.exception).splitlines()
        read_failures = [line for line in lines if line.startswith("  Cannot read ")]
        self.assertEqual(len(read_failures), len(unreadable))
        for failure, entry in zip(read_failures, unreadable, strict=True):
            self.assertTrue(failure.startswith(f"  Cannot read {entry}:"), failure)
        self.assertEqual([line for line in lines if line not in read_failures], [
            f"{path}: incomplete fixed checkout registration",
            *(f"  {kind}: {entry}" for kind, entry in leftovers),
            "A person must decide what to keep. Inspect the registrations with this command.",
            command,
        ])
        self.assertEqual(fixed_registration_snapshot(build, self.source, guest, smoke), before)

    def test_fixed_registration_refuses_a_git_pointer_without_a_source_record(self) -> None:
        with build_folders.fixed_repository_build_folder("widget", machine="mac-linux", unit="queue") as path:
            _ = self.git(self.source, "worktree", "add", "--detach", str(path), self.base)
            _ = (path / "change.txt").write_text("staged file")
            _ = self.git(path, "add", "change.txt")
            _ = (path / "change.txt").write_text("local edit")
            registration = git_files.at(path).git_dir
        self.assert_registration_refuses_without_changes((".git entry", path / ".git"),
                                                         ("worktree registration", registration))

    def test_fixed_registration_refuses_a_staging_folder(self) -> None:
        stage = self.source / ".git/mac-linux-worktree"
        stage.mkdir()
        checkout = stage / "checkout"
        _ = self.git(self.source, "worktree", "add", "--detach", str(checkout), self.base)
        _ = (checkout / "change.txt").write_bytes(b"staged work")
        admin = git_files.at(checkout).git_dir
        path = self.fixed_registration_path()
        (path / "target").mkdir(parents=True)
        _ = (path / "target/cache").write_text("Cargo output")
        _ = (path / "change.txt").write_text("fixed folder work")
        self.assert_registration_refuses_without_changes(("staging folder", stage), ("worktree registration", admin))

    def test_fixed_registration_refuses_an_incomplete_worktree_registration(self) -> None:
        registration = self.source / ".git/worktrees/registration"
        registration.mkdir(parents=True)
        _ = (registration / "locked").write_text("initializing")
        path = self.fixed_registration_path()
        stage = self.source / ".git/mac-linux-worktree"
        pointer = registration / "gitdir"
        for target in (path / ".git", stage / "checkout/.git"):
            with self.subTest(target=target):
                _ = pointer.write_text(str(target) + "\n")
                self.assert_registration_refuses_without_changes(("worktree registration", registration))
        pointer.unlink()
        self.assert_registration_refuses_without_changes(("worktree registration", registration), unreadable=(pointer,))

    def test_fixed_registration_refuses_an_empty_gitdir(self) -> None:
        registration = self.source / ".git/worktrees/registration"
        registration.mkdir(parents=True)
        pointer = registration / "gitdir"
        pointer.touch()
        self.assert_registration_refuses_without_changes(("worktree registration", registration), unreadable=(pointer,))

    def test_fixed_registration_refuses_an_unreadable_gitdir(self) -> None:
        registration = self.source / ".git/worktrees/registration"
        pointer = registration / "gitdir"
        pointer.mkdir(parents=True)
        self.assert_registration_refuses_without_changes(("worktree registration", registration), unreadable=(pointer,))

    def test_fixed_registration_refuses_a_git_directory_without_removing_anything(self) -> None:
        path = self.fixed_registration_path()
        path.mkdir(parents=True)
        _ = self.git(path, "init", "-q")
        _ = (path / "user-work").write_bytes(b"local work")
        _ = commit_repository(path, "keep this commit")
        self.assert_registration_refuses_without_changes((".git entry", path / ".git"))

    def test_fixed_registration_refuses_a_foreign_git_file_without_removing_anything(self) -> None:
        foreign = self.root / "foreign"
        foreign.mkdir()
        _ = self.git(foreign, "init", "-q")
        _ = (foreign / "work").write_bytes(b"foreign work")
        revision = commit_repository(foreign, "keep this commit")
        path = self.fixed_registration_path()
        path.parent.mkdir(parents=True)
        _ = self.git(foreign, "worktree", "add", "--detach", str(path), revision)
        _ = (path / "work").write_bytes(b"staged foreign work")
        _ = self.git(path, "add", "work")
        before = fixed_registration_snapshot(path.parents[1], foreign)
        self.assert_registration_refuses_without_changes((".git entry", path / ".git"))
        self.assertEqual(fixed_registration_snapshot(path.parents[1], foreign), before)

    def test_fixed_registration_lists_leftovers_when_the_registry_is_unreadable(self) -> None:
        path = self.fixed_registration_path()
        path.mkdir(parents=True)
        pointer = path / ".git"
        pointer.touch()
        stage = self.source / ".git/mac-linux-worktree"
        stage.mkdir()
        registry = self.source / ".git/worktrees"
        registry.touch()
        self.assert_registration_refuses_without_changes(
            (".git entry", pointer), ("staging folder", stage), unreadable=(registry,),
        )

    def test_fixed_registration_lists_temporary_pointer_and_lease_files(self) -> None:
        path = self.fixed_registration_path()
        path.mkdir(parents=True)
        temporary_pointer = path / "..git.1234.abcd.tmp"
        temporary_lease = build_folders.lease_path(path).with_suffix(".json.1234567890abcdef.tmp")
        temporary_pointer.touch()
        temporary_lease.touch()
        self.assert_registration_refuses_without_changes(("temporary file", temporary_lease),
                                                         ("temporary file", temporary_pointer))

    def test_fixed_lease_refuses_a_start_mark_and_a_legacy_source(self) -> None:
        path = self.fixed_registration_path()
        path.parent.mkdir(parents=True)
        lease = build_folders.lease_path(path)
        _ = lease.write_text(json.dumps({
            "machine": path.name, "repository": path.parent.name, "source": {},
            "registration": {"state": "registering", "repository": str(self.source),
                             "common_dir": str(self.source / ".git"), "staging": "mac-linux-worktree"},
        }))
        before = lease.read_bytes()
        with (self.assertRaisesRegex(build_folders.InvalidFixedBuildRoot, "invalid fixed checkout registration state"),
              build_folders.fixed_repository_build_folder("widget", machine="mac-linux", unit="retry")):
            self.fail("The allocator accepted both marks")
        self.assertEqual(lease.read_bytes(), before)
        self.assertFalse(path.exists())

    def test_fixed_lease_reads_and_migrates_a_legacy_source(self) -> None:
        with build_folders.fixed_repository_build_folder("widget", machine="mac-linux", unit="first") as path:
            build_copies.prepare_fixed_checkout(self.source, path, self.base, reserved=("target",))
        lease = self.lease(path)
        registered = build_folders.fixed_lease_registration(path, lease)
        assert isinstance(registered, build_folders.FixedCheckoutRegistered)
        del lease["registration"]
        lease["source"] = registered.identity.lease_fields()
        _ = build_folders.lease_path(path).write_text(json.dumps(lease))
        self.assertEqual(build_folders.fixed_lease_registration(path, lease), registered)
        with build_folders.fixed_repository_build_folder("widget", machine="mac-linux", unit="retry") as checkout:
            self.assertEqual(checkout, path)
            build_copies.prepare_fixed_checkout(self.source, checkout, self.base, reserved=("target",))
            self.assertEqual(build_folders.fixed_lease_registration(checkout, self.lease(checkout)), registered)
            self.assertNotIn("source", self.lease(checkout))

    def test_row_28_fixed_reuse_refuses_a_changed_source_record(self) -> None:
        reserved = ("target", build_folders.COPY_USE_STAMP)
        with build_folders.fixed_repository_build_folder("widget", machine="mac-linux", unit="queue") as path:
            build_copies.prepare_fixed_checkout(self.source, path, self.base, reserved=reserved)
            _ = (path / "change.txt").write_text("keep after refusal")
        lease = self.lease(path)
        registered = build_folders.fixed_lease_registration(path, lease)
        assert isinstance(registered, build_folders.FixedCheckoutRegistered)
        identity = registered.identity.lease_fields()
        identity["source_path"] = str(self.root / "different-source")
        lease["registration"] = {"state": "registered", "source": identity}
        _ = build_folders.lease_path(path).write_text(json.dumps(lease))
        with build_folders.fixed_repository_build_folder("widget", machine="mac-linux", unit="queue") as reused:
            with self.assertRaisesRegex(ValueError, "fixed checkout source changed"):
                build_copies.prepare_fixed_checkout(self.source, reused, self.base, reserved=reserved)
        self.assertEqual((path / "change.txt").read_text(), "keep after refusal")

    def test_fixed_lease_refuses_an_empty_or_partial_source_identity(self) -> None:
        reserved = ("target", build_folders.COPY_USE_STAMP)
        with build_folders.fixed_repository_build_folder("widget", machine="mac-linux", unit="queue") as path:
            build_copies.prepare_fixed_checkout(self.source, path, self.base, reserved=reserved)
            _ = (path / "change.txt").write_text("keep after refusal")
        lease = self.lease(path)
        registered = build_folders.fixed_lease_registration(path, lease)
        assert isinstance(registered, build_folders.FixedCheckoutRegistered)
        partial = registered.identity.lease_fields()
        del partial["git_inode"]
        checkout_source = build_folders.FixedCheckoutSource(self.source, build_folders.FixedCheckoutRegistration.MAC_LINUX)
        for identity in ({}, partial):
            for state in ({"registration": {"state": "registered", "source": identity}}, {"source": identity}):
                with self.subTest(state=state):
                    fields = {key: value for key, value in lease.items() if key != "registration"}
                    fields.update(state)
                    _ = build_folders.lease_path(path).write_text(json.dumps(fields))
                    before = fixed_registration_snapshot(path.parents[1], self.source)
                    with self.assertRaisesRegex(build_folders.InvalidFixedBuildRoot, "invalid fixed checkout source identity"):
                        _ = build_folders.fixed_lease_registration(path, fields)
                    with (self.assertRaises(build_folders.InvalidFixedBuildRoot),
                          build_folders.fixed_repository_build_folder("widget", machine="mac-linux", unit="queue")):
                        self.fail("The folder-only allocator admitted an incomplete source identity")
                    with (self.assertRaisesRegex(build_folders.InvalidFixedBuildRoot, "invalid fixed checkout source identity"),
                          build_folders.fixed_repository_build_folder("widget", machine="mac-linux", unit="queue",
                                                                      checkout_source=checkout_source)):
                        self.fail("The source-aware allocator admitted an incomplete source identity")
                    self.assertEqual(fixed_registration_snapshot(path.parents[1], self.source), before)

    def test_row_28_fixed_reuse_refuses_a_missing_source_record(self) -> None:
        reserved = ("target", build_folders.COPY_USE_STAMP)
        with build_folders.fixed_repository_build_folder("widget", machine="mac-linux", unit="queue") as path:
            build_copies.prepare_fixed_checkout(self.source, path, self.base, reserved=reserved)
            tracked = path / "change.txt"
            _ = tracked.write_text("keep after refusal")
            registration = git_files.at(path).git_dir
        lease = self.lease(path)
        del lease["registration"]
        _ = build_folders.lease_path(path).write_text(json.dumps(lease))

        self.assert_registration_refuses_without_changes((".git entry", path / ".git"),
                                                         ("worktree registration", registration))

        self.assertEqual(tracked.read_text(), "keep after refusal")
        self.assertNotIn("registration", self.lease(path))

    def test_a_damaged_copy_index_and_source_edits_restore_from_the_rescue_before_reset(self) -> None:
        for number, damaged in enumerate((b"damaged index\x00\xff", b"DIRC\x00\x00\x00\xff")):
            with self.subTest(index=damaged):
                before = set(self.rescue_refs().splitlines())
                with self.take_queue_copy() as copy:
                    index = Path(self.git(copy.path, "rev-parse", "--path-format=absolute", "--git-path", "index"))
                    _ = (copy.path / "change.txt").write_text("source edit before reset\n")
                    _ = (copy.path / "untracked.txt").write_text("untracked source\n")
                    _ = (copy.cargo_dir / "keep").write_text("cached build output\n")
                    _ = index.write_bytes(damaged)
                with self.take_queue_copy() as recovered:
                    self.assertEqual(self.git(recovered.path, "status", "--porcelain"), "")
                    self.assertEqual((recovered.path / "change.txt").read_text(), "first commit\n")
                    self.assertEqual((recovered.cargo_dir / "keep").read_text(), "cached build output\n")
                after = set(self.rescue_refs().splitlines())
                self.assertEqual(len(after - before), 1)
                saved, = after - before
                restored = self.root / f"restored-{number}"
                _ = self.git(self.source, "worktree", "add", "--detach", str(restored), saved)
                self.assertEqual((restored / "change.txt").read_text(), "source edit before reset\n")
                self.assertEqual((restored / "untracked.txt").read_text(), "untracked source\n")
                backups = tuple(restored.glob(".rescue-index-*"))
                self.assertEqual(len(backups), 1)
                self.assertEqual(backups[0].read_bytes(), damaged)

    def test_rescue_read_tree_survives_release_of_another_copy(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
            index = Path(self.git(path, "rev-parse", "--path-format=absolute", "--git-path", "index"))
            _ = index.write_bytes(b"damaged index")

        held, release = threading.Event(), threading.Event()
        run = cast(Callable[..., subprocess.CompletedProcess[str | bytes]], subprocess.run)
        read_tree = ["git", "-C", str(path), "read-tree", "HEAD"]

        def hold_other_copy() -> None:
            with build_copies.take_copy(self.source, self.base, showrunner="builds", unit="queue",
                    work="proof", purpose="test", selection=build_copies.ExactCopyRequest(2)):
                held.set()
                self.assertTrue(release.wait(TEST_HANG_GUARD_SECS), "The first copy did not rebuild its index.")

        def release_before_read_tree(command: list[str], **options: object) -> subprocess.CompletedProcess[str | bytes]:
            if command == read_tree:
                release.set()
                other.result(timeout=TEST_HANG_GUARD_SECS)
            return run(command, **options)

        with ThreadPoolExecutor(max_workers=1) as worker:
            other = worker.submit(hold_other_copy)
            try:
                self.assertTrue(held.wait(TEST_HANG_GUARD_SECS), "The second copy did not take its lease.")
                with mock.patch.object(subprocess, "run", new=release_before_read_tree), self.take_queue_copy() as recovered:
                    self.assertEqual(recovered.path, path)
                    self.assertTrue(release.is_set(), "The test did not rebuild the damaged index.")
                    self.assertEqual(self.git(path, "status", "--porcelain"), "")
            finally:
                release.set()

    def test_copy_size_limit_deletes_output_after_rescue_and_retains_source_times(self) -> None:
        with self.take_queue_copy() as copy:
            path = copy.path
            _ = (copy.cargo_dir / "final").write_bytes(b"x" * 256)
            _ = (path / "change.txt").write_text("save this source\n")
            source_stat = (path / "same.txt").stat()
        output = io.StringIO()
        with redirect_stdout(output), self.take_queue_copy() as reused:
            build_copies.limit_copy_size(reused, 64)
            self.assertEqual(reused.path, path)
            self.assertFalse((reused.cargo_dir / "final").exists())
            self.assertTrue(reused.cargo_dir.is_dir())
            current = (path / "same.txt").stat()
            self.assertEqual((current.st_ino, current.st_mtime_ns), (source_stat.st_ino, source_stat.st_mtime_ns))
            self.assertEqual((path / "change.txt").read_text(), "first commit\n")
        refs = self.rescue_refs().splitlines()
        self.assertEqual(len(refs), 1)
        self.assertEqual(self.git(self.source, "show", refs[0] + ":change.txt"), "save this source")
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.assertIn(str(path), output.getvalue())

    def test_assigned_copy_recovers_cargo_reset_after_sigkill(self) -> None:
        self.assert_cargo_reset_recovers(self.interrupt_cargo_reset())

    def test_row_138_cargo_reset_refuses_a_held_child_lease(self) -> None:
        with self.take_queue_copy() as copy:
            child = copy.cargo_dir / "child"
            child.mkdir()
            artifact = child / "artifact"
            _ = artifact.write_text("Cargo output")
            with child.with_suffix(".lock").open("wb") as lock:
                build_folder_lock.mark_lock(lock.fileno())
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertFalse(build_folders.reset_numbered_copy_cargo(copy.path))
                self.assertEqual(artifact.read_text(), "Cargo output")
                self.assertNotIn("cargo_removal", self.lease(copy.path))
            self.assertTrue(build_folders.reset_numbered_copy_cargo(copy.path))
            self.assertFalse(copy.cargo_dir.exists())

    def test_row_197_cargo_recovery_refuses_a_held_child_lease(self) -> None:
        path = self.interrupt_cargo_reset()
        stage, = (entry for entry in path.glob(".removing-*") if entry.is_dir())
        child = stage / "child"
        child.mkdir()
        recorded = self.lease(path)["cargo_removal"]
        with child.with_suffix(".lock").open("wb") as lock:
            build_folder_lock.mark_lock(lock.fileno())
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with (self.assertRaisesRegex(BlockingIOError, "assigned copy 2"),
                  build_copies.take_copy(self.source, self.base, showrunner="builds", unit="queue",
                                        work="next", purpose="test", selection=build_copies.ExactCopyRequest(2))):
                self.fail("Cargo recovery removed a child with a held lease")
            self.assertEqual(self.lease(path)["cargo_removal"], recorded)
            self.assertEqual((stage / "old").read_text(), "old Cargo output")
            self.assertTrue(child.is_dir())
        self.assert_cargo_reset_recovers(path)

    def test_assigned_copy_recovers_cargo_reset_under_a_linked_build_root(self) -> None:
        real_root = self.root / "real-build"
        real_root.mkdir()
        build_root = build_folders.build_root()
        build_root.symlink_to(real_root, target_is_directory=True)
        path = self.interrupt_cargo_reset()
        self.assertTrue(path.is_relative_to(build_root))
        self.assertTrue(path.resolve().is_relative_to(real_root))

        info = self.root.stat()
        self.enterContext(build_folders.verified_guest_removal_root(self.root, (info.st_dev, info.st_ino)))
        lock_path = path / "target.lock"
        with lock_path.open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with (self.assertRaisesRegex(BlockingIOError, "assigned copy 2"),
                  build_copies.take_copy(self.source, self.base, showrunner="builds", unit="queue",
                                        work="next", purpose="test", selection=build_copies.ExactCopyRequest(2))):
                self.fail("The assigned copy admitted a job while the target lock was held")
            self.assertTrue(os.path.samestat(lock_path.stat(), os.fstat(lock.fileno())))
            self.assertIn("cargo_removal", self.lease(path))

        self.assert_cargo_reset_recovers(path)

    def interrupt_cargo_reset(self) -> Path:
        reset = """
import os
from pathlib import Path
import signal
import sys
from unittest.mock import patch

from scripts.lib import build_folders, build_copies

rename = build_folders._rename_without_replacing

def stop_after_staging(directory, source, destination):
    rename(directory, source, destination)
    if source == "target" and destination.startswith(".removing-"):
        os.kill(os.getpid(), signal.SIGKILL)

with build_copies.take_copy(Path(sys.argv[1]), sys.argv[2], showrunner="builds", unit="queue",
                           work="reset", purpose="test", selection=build_copies.ExactCopyRequest(2)) as copy:
    (copy.cargo_dir / "old").write_text("old Cargo output")
    with patch.object(build_folders, "_rename_without_replacing", stop_after_staging):
        build_copies.limit_copy_size(copy, 0)
"""
        checkout = Path(__file__).resolve().parents[2]
        stopped = subprocess.run([sys.executable, "-c", reset, str(self.source), self.base],
                                 cwd=checkout, env={**os.environ, "PYTHONPATH": str(checkout)},
                                 capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stderr)
        path = build_folders.copy_path("widget", "queue", 2)
        stage, = (entry for entry in path.glob(".removing-*") if entry.is_dir())
        identity = stage.stat()
        self.assertEqual(self.lease(path).get("cargo_removal"),
                         {"removal_stage": stage.name, "copy_device": identity.st_dev, "copy_inode": identity.st_ino})
        self.assertEqual((stage / "old").read_text(), "old Cargo output")
        self.assertFalse((path / "target").exists())
        return path

    def assert_cargo_reset_recovers(self, path: Path) -> None:
        with build_copies.take_copy(self.source, self.base, showrunner="builds", unit="queue",
                                  work="next", purpose="test", selection=build_copies.ExactCopyRequest(2)) as copy:
            self.assertEqual(copy.path, path)
            self.assertEqual(list(copy.cargo_dir.iterdir()), [])
            self.assertEqual(list(path.glob(".removing-*")), [])
            self.assertFalse((path / "target.lock").exists())
            self.assertNotIn("cargo_removal", self.lease(path))
        self.assertEqual(self.rescue_refs(), "")

    def test_run_uses_the_staff_unit_and_showrunner_without_flags(self) -> None:
        self.record_run_caller()
        result = self.command(*self.run_arguments(unit=None, showrunner=None),
                              sys.executable, "-c", "from pathlib import Path; print(Path.cwd())")
        self.assertEqual(result.returncode, 0, result.stderr)
        path = build_folders.copy_path("widget", "queue", 1)
        self.assertEqual(Path(result.stdout.strip()), path)
        lease = self.lease(path)
        self.assertEqual((lease["unit"], lease["showrunner"]), ("queue", "builds"))

    def test_run_refuses_wrong_or_former_staff_names(self) -> None:
        self.record_run_caller(former_name="old-queue")
        for unit, showrunner, refusal in (
                ("other-unit", "builds", "--unit 'other-unit' differs from the staff name 'queue'"),
                ("old-queue", "builds", "--unit 'old-queue' differs from the staff name 'queue'"),
                ("queue", "other-showrunner", "--showrunner 'other-showrunner' differs from the staff name 'builds'")):
            with self.subTest(unit=unit, showrunner=showrunner):
                result = self.command(*self.run_arguments(unit, showrunner), sys.executable, "-c", "pass")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(result.stderr.splitlines(), [f"copies: {refusal}"])
                self.assertFalse(build_folders.copy_path("widget", unit, 1).exists())

    def test_run_refuses_a_caller_without_a_staff_row(self) -> None:
        staff_file = self.root / "staff.json"
        _ = self.enterContext(isolated_staff_file(staff_file, {}))
        _ = staff_file.write_text(staff.StaffSnapshot(()).encode())
        result = self.command(*self.run_arguments(), sys.executable, "-c", "pass")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stderr.splitlines(), ["copies: the caller has no staff row or unit owner"])
        self.assertFalse(build_folders.copy_path("widget", "queue", 1).exists())

    def test_run_gives_the_child_the_cargo_environment_and_lock_and_keeps_its_exit_code(self) -> None:
        self.record_run_caller()
        checkout = Path(__file__).resolve().parents[2]
        probe = f"import sys\nsys.path.insert(0, {str(checkout)!r})\n" + """import fcntl, json, os, pathlib
from scripts.lib import build_folders
path = pathlib.Path.cwd()
descriptor = int(os.environ['BUILD_FOLDER_LOCK_FD'])
assert descriptor == int(os.environ[build_folders.NUMBERED_COPY_LOCK_ENV])
lock = path.with_name(path.name + '.lock')
assert os.path.samestat(os.fstat(descriptor), lock.stat())
with build_folders.numbered_copy_use_lease(path) as child:
    assert isinstance(child, build_folders.NumberedCopyUseLease)
    assert child.source.path == path
    assert os.path.samestat(os.fstat(child.pass_fds[0]), lock.stat())
with lock.open('r+') as competing:
    try:
        fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        held = True
    else:
        held = False
print(json.dumps({'path': str(path), 'cargo': os.environ['CARGO_BUILD_BUILD_DIR'], 'held': held}))
sys.exit(7)
"""
        result = self.command(*self.run_arguments(), sys.executable, "-c", probe)

        self.assertEqual(result.returncode, 7, result.stderr)
        report = cast(dict[str, object], json.loads(result.stdout))
        self.assertEqual(report, {"path": str(build_folders.copy_path("widget", "queue", 1)),
                                  "cargo": str(build_folders.copy_path("widget", "queue", 1) / "target"), "held": True})
        path = build_folders.copy_path("widget", "queue", 1)
        self.assertTrue(path.is_dir())
        self.assertEqual(build_folders.build_folder_state(path), "free")

    @unittest.skipUnless(sys.platform == "linux", "descendant adoption requires Linux")
    def test_run_stops_a_detached_descendant_before_it_releases_the_copy(self) -> None:
        self.record_run_caller()
        probe = """import subprocess, sys
child = subprocess.Popen([sys.executable, '-c', 'import signal; signal.pause()'],
                         close_fds=True, start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print(child.pid, flush=True)
"""
        result = self.command(*self.run_arguments(), sys.executable, "-c", probe)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        descendant = int(result.stdout.strip())
        try:
            with self.assertRaises(ProcessLookupError):
                os.kill(descendant, 0)
            with build_copies.take_copy(self.source, "HEAD", showrunner="builds", unit="queue", work="proof", purpose="test") as reused:
                self.assertEqual(reused.path, build_folders.copy_path("widget", "queue", 1))
        finally:
            try:
                os.kill(descendant, signal.SIGKILL)
            except ProcessLookupError:
                pass

    @unittest.skipUnless(sys.platform == "linux", "the Mac path runs with Linux orphan reaping")
    def test_mac_run_stops_its_background_group_before_it_releases_the_copy(self) -> None:
        wrapper = """import os, pathlib, sys
from unittest import mock
from scripts.lib import build_folders, build_copies
from scripts.lib.descendants import adopt_descendants
adopt_descendants()
with build_copies.take_copy(pathlib.Path(sys.argv[1]), sys.argv[2], showrunner='builds',
                           unit='queue', work='proof', purpose='test') as copy:
    middle = os.fork()
    if middle == 0:
        with mock.patch.object(sys, 'platform', 'darwin'):
            status = build_folders.run_build_command(sys.argv[3:], path=copy.path,
                environment={**os.environ, **copy.env}, pass_fds=copy.pass_fds)
        os._exit(status)
    while True:
        reaped, status = os.wait()
        if reaped == middle:
            status = os.waitstatus_to_exitcode(status)
            break
raise SystemExit(status)
"""
        probe = """import fcntl, json, os, pathlib, subprocess, sys
child = subprocess.Popen([sys.executable, '-c', 'import signal; signal.pause()'],
                         close_fds=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
path = pathlib.Path.cwd()
with path.with_name(path.name + '.lock').open('r+') as contender:
    try:
        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        held = True
    else:
        held = False
print(json.dumps({'descendant': child.pid, 'group': os.getpgrp(), 'held': held}), flush=True)
"""
        checkout = Path(__file__).resolve().parents[2]
        result = subprocess.run([sys.executable, "-c", wrapper, str(self.source), self.base, sys.executable, "-c", probe],
                                cwd=checkout, env={**os.environ, "PYTHONPATH": str(checkout)},
                                capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = cast(dict[str, int | bool], json.loads(result.stdout))
        self.assertTrue(report["held"])
        with self.assertRaises(ProcessLookupError):
            os.kill(int(report["descendant"]), 0)
        with self.assertRaises(ProcessLookupError):
            send_process_group(int(report["group"]), 0)
        with self.take_queue_copy() as reused:
            self.assertEqual(reused.path, build_folders.copy_path("widget", "queue", 1))

    @contextmanager
    def waiting_run(self, program: str, *arguments: str, source: Path | None = None, commit: str | None = None,
                    tree: Path | None = None) -> Generator[subprocess.Popen[str]]:
        """Run `program` in a copy until it prints one line, then give the process that waits for it."""
        checkout = Path(__file__).resolve().parents[2] if tree is None else tree
        options = list(self.run_arguments())
        if source is not None:
            options[options.index("--source") + 1] = str(source)
        if commit is not None:
            options[options.index("--commit") + 1] = commit
        process = subprocess.Popen([sys.executable, "-m", "scripts.lib.build_copies", *options,
                                    sys.executable, "-c", program, *arguments], cwd=checkout, text=True,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   start_new_session=True, env={**os.environ, "PYTHONPATH": str(checkout)})
        assert process.stdout is not None
        try:
            if process.stdout.readline() == "":
                self.fail(process.communicate(timeout=TEST_HANG_GUARD_SECS)[1])
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)

    def test_the_wait_of_a_run_refuses_a_take_of_its_copy_its_source_and_its_publication_name(self) -> None:
        self.record_run_caller()
        temporary = self.make_temporary()
        source = temporary / "repository"
        _ = self.git(self.source, "clone", "--", str(self.source), str(source))
        _ = self.git(source, "remote", "set-url", "origin", "git@example.invalid:group/widget.git")
        path = build_folders.copy_path("widget", "queue", 1)

        def take_copy() -> AbstractContextManager[object]:
            return build_copies.take_copy(source, self.base, showrunner="builds", unit="queue", work="second",
                                          purpose="test", selection=build_copies.ExactCopyRequest(1))

        def take_source() -> AbstractContextManager[object]:
            return build_folders.build_folder_claim_lock(temporary, build_folders.build_root(), exclusive=True)

        def take_publication_name() -> AbstractContextManager[object]:
            return build_folders.hold_publication_names(build_folders.publication_names((path,)))

        takes = (("copy", take_copy, BlockingIOError, "assigned copy 1 is unavailable"),
                 ("source", take_source, build_folders.BuildFolderClaimHeld, "claim lock is held"),
                 ("publication name", take_publication_name, build_folders.PublicationNameHeld, "name is held"))
        locks = folder_publication.publication_state((build_folders.build_root(),)) / "prefixes"
        # The command closes its locks, so only the waiter can refuse a take.
        with self.waiting_run("import os, sys; os.closerange(3, 1024); print('ready', flush=True); sys.stdin.read()",
                              source=source) as process:
            for name, take, refusal, reason in takes:
                with self.subTest(take=name), self.assertRaisesRegex(refusal, reason), take():
                    self.fail(f"a second program took the {name} during the wait")
            self.assertEqual((self.lease(path)["pid"], self.lease(path)["released"]), (process.pid, False))
            self.assertNotEqual(list(locks.glob("*.lock")), [])
            _, errors = process.communicate("", timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual((process.returncode, errors), (0, ""))
        self.assertTrue(self.lease(path)["released"])
        self.assertEqual(list(locks.glob("*.lock")), [])
        for name, take, _, _ in takes:
            with self.subTest(take_after=name), take():
                pass

    @unittest.skipUnless(sys.platform == "linux", "the memory sample reads /proc")
    def test_the_wait_of_a_run_keeps_to_the_wait_memory_limit(self) -> None:
        self.record_run_caller()
        with self.waiting_run("import sys; print('ready', flush=True); sys.stdin.read()") as process:
            with sampled(process.pid) as peak:
                _ = threading.Event().wait(0.1)
            assert_waiter_memory(self, peak, "build_copies.py run")
            self.assertEqual(peak.programs, {"bash"})

    def test_ctrl_c_ends_the_command_and_its_programs_and_releases_the_copy(self) -> None:
        self.record_run_caller()
        # Each program ignores INT and TERM. The second one also leaves the group on Linux.
        program = """import signal, subprocess, sys
for number in (signal.SIGINT, signal.SIGTERM):
    signal.signal(number, signal.SIG_IGN)
child = subprocess.Popen([sys.executable, '-c', 'import signal; signal.pause()'],
                         start_new_session=sys.platform == 'linux',
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print('ready', flush=True)
with open(sys.argv[1], 'w') as output:
    output.write(f'{child.pid}\\n')
    output.flush()
    signal.pause()
"""
        record = self.root / "child"
        os.mkfifo(record)
        with self.waiting_run(program, str(record)) as process:
            with record.open() as reader:
                child = int(reader.readline())
                send_process_group(process.pid, signal.SIGINT)
                _, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual((process.returncode, errors), (130, ""))
                self.assertEqual(reader.read(), "", "the command still runs")
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)
        path = build_folders.copy_path("widget", "queue", 1)
        self.assertTrue(self.lease(path)["released"])
        self.assertEqual(build_folders.build_folder_state(path), "free")

    def test_a_terminated_wait_leaves_the_copy_locked_until_the_command_ends(self) -> None:
        self.record_run_caller()
        path = build_folders.copy_path("widget", "queue", 1)
        with self.waiting_run("import sys; print('ready', flush=True); sys.stdin.read()") as process:
            process.terminate()
            self.assertEqual(process.wait(timeout=TEST_HANG_GUARD_SECS), -signal.SIGTERM)
            self.assertEqual(build_folders.build_folder_state(path), "held")
            _ = process.communicate("", timeout=TEST_HANG_GUARD_SECS)
        self.assertFalse(self.lease(path)["released"])
        self.assertEqual(build_folders.build_folder_state(path), "free")

    def test_run_gives_the_exit_code_of_a_signal_and_reports_an_absent_command(self) -> None:
        self.record_run_caller()
        path = build_folders.copy_path("widget", "queue", 1)
        for command, code, errors in (
                (("sh", "-c", "kill -KILL $$"), 128 + signal.SIGKILL, ""),
                (("no-such-program",), 1, "copies: [Errno 2] No such file or directory: 'no-such-program'\n")):
            with self.subTest(command=command):
                result = self.command(*self.run_arguments(), *command)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (code, "", errors))
                self.assertTrue(self.lease(path)["released"])

    def test_run_gives_the_command_the_input_environment_and_signals_of_its_caller(self) -> None:
        self.record_run_caller()
        probe = """import json, os, signal, sys
signals = {number.name: signal.getsignal(number) == signal.SIG_IGN
           for number in (signal.SIGINT, signal.SIGQUIT, signal.SIGHUP, signal.SIGTERM)}
print(json.dumps({'input': sys.stdin.read(), 'environment': dict(os.environ), 'signals': signals, 'folder': os.getcwd()}))
"""
        shell_start = self.root / "shell-start"
        _ = shell_start.write_text("echo changed\nexit 9\n")
        checkout = Path(__file__).resolve().parents[2]
        given = {**os.environ, "PYTHONPATH": str(checkout), "SHLVL": "7", "_": "/fixture/caller", "IFS": ":",
                 "BASH_ENV": str(shell_start), "BASH_FUNC_wait%%": "() { echo changed; }"}
        _ = given.pop("OLDPWD", None)
        result = subprocess.run([sys.executable, "-m", "scripts.lib.build_copies", *self.run_arguments(),
                                 sys.executable, "-I", "-c", probe], cwd=checkout, env=given, input="two\nlines\n",
                                capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        report = cast(dict[str, object], json.loads(result.stdout))
        path = build_folders.copy_path("widget", "queue", 1)
        self.assertEqual((report["input"], report["folder"]), ("two\nlines\n", str(path)))
        self.assertEqual(report["signals"], dict.fromkeys(("SIGINT", "SIGQUIT", "SIGHUP", "SIGTERM"), False))
        environment = cast(dict[str, str], report["environment"])
        lock = environment["BUILD_FOLDER_LOCK_FD"]
        added = {"CARGO_TARGET_DIR": str(path / "target"), "CARGO_BUILD_BUILD_DIR": str(path / "target"),
                 build_folders.NUMBERED_COPY_LOCK_ENV: lock, "BUILD_FOLDER": str(path), "BUILD_FOLDER_LOCK_FD": lock,
                 build_folders.COPY_KEEP_ENV: str(build_folders.copy_keep_file(path))}
        expected = {**given, **added}
        # The start of Python itself selects PYTHONPATH, and a Mac adds names with two underscores.
        self.assertEqual({name: (expected.get(name), environment.get(name)) for name in {*expected, *environment}
                          if expected.get(name) != environment.get(name)
                          and name != "PYTHONPATH" and not name.startswith("__")}, {})

    def test_run_keeps_the_private_ref_of_an_imported_commit_until_the_end(self) -> None:
        self.record_run_caller()
        source, commit = self.clone_source()
        with self.take_queue_copy():
            pass
        reference = ("for-each-ref", "--format=%(objectname)", "refs/build-copies/")
        with self.waiting_run("import sys; print('ready', flush=True); sys.stdin.read()",
                              source=source, commit=commit) as process:
            self.assertEqual(self.git(self.source, *reference), commit)
            _, errors = process.communicate("", timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual((process.returncode, errors), (0, ""))
        self.assertEqual(self.git(self.source, *reference), "")

    def test_a_run_uses_the_code_of_its_own_checkout_from_another_checkout(self) -> None:
        self.record_run_caller()
        scripts = Path(__file__).resolve().parents[1]
        other = self.root / "other"
        (other / "scripts/lib").mkdir(parents=True)
        for name in ("lib/py", "lib/package_root.py", "lib/python_startup"):
            (other / "scripts" / name).symlink_to(scripts / name)
        _ = (other / "scripts/lib/build_folders.py").write_text("raise ImportError('another checkout')\n")
        # The test guard starts a file with -c, so name the entry as scripts/lib/py does.
        environment = {**os.environ, "VERIFY_PY_ENTRY": str(scripts / "lib/build_copies.py")}
        _ = environment.pop("PYTHONPATH", None)
        result = subprocess.run([sys.executable, str(scripts / "lib/build_copies.py"), *self.run_arguments(),
                                 sys.executable, "-I", "-c",
                                 "import os, sys; sys.exit(7 if 'VERIFY_PY_ENTRY' not in os.environ else 8)"],
                                cwd=other, env=environment, capture_output=True, text=True,
                                timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual((result.returncode, result.stderr), (7, ""))
        self.assertTrue(self.lease(build_folders.copy_path("widget", "queue", 1))["released"])

    def test_the_removal_of_the_waiter_files_does_not_break_a_run_that_waits(self) -> None:
        # A revert removes these files. The end of the run uses only older functions of the other files.
        self.record_run_caller()
        source, commit = self.clone_source()
        with self.take_queue_copy():
            pass
        scripts = Path(__file__).resolve().parents[1]
        tree = self.root / "tree"
        (tree / "scripts/lib").mkdir(parents=True)
        for entry in scripts.iterdir():
            if entry.name != "lib":
                (tree / "scripts" / entry.name).symlink_to(entry)
        waiter = ("build_copy_wait.py", "build_copy_wait.sh", "shell_environment.py")
        for entry in (scripts / "lib").iterdir():
            copied = tree / "scripts/lib" / entry.name
            if entry.name in waiter:
                _ = shutil.copy(entry, copied)
            else:
                copied.symlink_to(entry)
        path = build_folders.copy_path("widget", "queue", 1)
        with self.waiting_run("import sys; print('ready', flush=True); sys.stdin.read(); sys.exit(7)",
                              source=source, commit=commit, tree=tree) as process:
            for name in waiter:
                (tree / "scripts/lib" / name).unlink()
            _, errors = process.communicate("", timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual((process.returncode, errors), (7, ""))
        self.assertTrue(self.lease(path)["released"])
        self.assertEqual(self.git(self.source, "for-each-ref", "refs/build-copies/"), "")

    @unittest.skipUnless(sys.platform == "linux", "the test adopts the orphaned Git process")
    def test_git_keeps_the_copy_locked_after_its_caller_dies(self) -> None:
        _ = adopt_descendants()
        real_git = shutil.which("git")
        assert real_git is not None
        binaries = self.root / "bin"
        binaries.mkdir()
        fake = binaries / "git"
        _ = fake.write_text(f"#!{sys.executable}\n" + """import json, os, socket, sys
arguments = sys.argv[1:]
command = ' '.join(arguments[2:4]) if arguments[2] == 'worktree' else arguments[2]
if command == os.environ['COPY_GIT_OPERATION']:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.connect('\\0' + os.environ['COPY_GIT_SOCKET'])
        peer.sendall((json.dumps({'pid': os.getpid(), 'command': command}) + '\\n').encode())
        peer.recv(1)
    raise SystemExit(0)
os.execv(os.environ['COPY_REAL_GIT'], [os.environ['COPY_REAL_GIT'], *arguments])
""")
        fake.chmod(0o755)
        checkout = Path(__file__).resolve().parents[2]
        for operation in ("worktree add", "checkout", "clean"):
            with self.subTest(operation=operation):
                unit = operation.replace(" ", "-")
                self.record_run_caller(unit)
                path = build_folders.copy_path("widget", unit, 1)
                if operation != "worktree add":
                    with build_copies.take_copy(
                            self.source, self.base, showrunner="builds", unit=unit, work="proof", purpose="test") as copy:
                        self.assertEqual(copy.path, path)
                address = f"copy-git-{os.getpid()}"
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                    listener.settimeout(TEST_HANG_GUARD_SECS)
                    listener.bind("\0" + address)
                    listener.listen(1)
                    arguments = (*self.run_arguments(unit), sys.executable, "-c", "pass")
                    process = subprocess.Popen([sys.executable, "-m", "scripts.lib.build_copies", *arguments],
                                               cwd=checkout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                               env={**os.environ, "PYTHONPATH": str(checkout),
                                                    "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
                                                    "COPY_REAL_GIT": real_git, "COPY_GIT_OPERATION": operation,
                                                    "COPY_GIT_SOCKET": address})
                    try:
                        peer = listener.accept()[0]
                        with peer, peer.makefile("r") as report:
                            record = cast(dict[str, str | int], json.loads(report.readline()))
                            git_pid = int(record["pid"])
                            self.assertEqual(record["command"], operation)
                            process.kill()
                            _ = process.wait(timeout=TEST_HANG_GUARD_SECS)
                            try:
                                self.assertEqual(build_folders.build_folder_state(path), "held")
                                with build_copies.take_copy(
                                        self.source, self.base, showrunner="builds", unit=unit,
                                        work="competing", purpose="test") as competing:
                                    self.assertEqual(competing.number, 2)
                            finally:
                                peer.sendall(b"x")
                                _ = os.waitpid(git_pid, 0)
                    finally:
                        if process.poll() is None:
                            process.kill()
                        _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(build_folders.build_folder_state(path), "free")


if __name__ == "__main__":
    _ = unittest.main()
