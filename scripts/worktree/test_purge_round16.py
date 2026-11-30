"""Test the checkout generation at each lifecycle boundary."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
import fcntl
from functools import cached_property
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import cast, override
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from scripts.agents import shutdown
from scripts.lib import git_files
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.production import staff, unit_config
from scripts.production.production_doc import Production
from scripts.worktree import purge, worktree_records as records, worktrees


KEY = "1" * 64
UNIT = staff.StaffId("22222222-2222-4222-8222-222222222222")
SESSION = staff.StaffId("44444444-4444-4444-8444-444444444444")


class GenerationBoundaryTests(unittest.TestCase):
    root: Path = Path()
    repo: Path = Path()
    checkout: Path = Path()
    tip: str = ""

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        env = fixture_git_environment(self.root)
        config = self.root / "config"
        config.mkdir()
        _ = (config / "production.conf").write_text("")
        _ = (config / "staff.conf").write_text("# range: 0.001..\noperation_lock_seconds=1\n")
        _ = (config / "build_folders.conf").write_text("folders.purge_finished_worktrees=true\n")
        self.enterContext(mock.patch.dict(os.environ, {**env, "CONF_DIR": str(config),
            "WORKTREES_STATE_DIR": str(self.root / "worktrees"), "STAFF_FILE": str(self.root / "staff.json")}))
        self.repo = self.root / "repo"
        _ = records.git(self.root, "init", "-b", "main", str(self.repo))
        self.tip = commit_repository(self.repo, "Base", allow_empty=True)
        self.checkout = self.root / "unit"
        _ = records.git(self.repo, "worktree", "add", "-b", "unit", str(self.checkout))
        worktrees.write_record(self.record)

    @cached_property
    def record(self) -> records.WorktreeGenerationRecord:
        identity = records.FolderIdentity.read(self.checkout)
        return records.record_with_generation(records.WorktreeRecord(
            1, str(self.checkout), "unit", str(self.repo), self.tip, "main", str(UNIT), ""),
            KEY, (identity.device, identity.inode))

    def journal(self) -> Path:
        folder = records.state_folder().parent / "purges"
        folder.mkdir(exist_ok=True)
        path = folder / f"{KEY}-{KEY[:32]}.json"
        _ = path.write_text(json.dumps({
            "version": 5, "record": KEY, "ticket": KEY[:32], "original": str(self.checkout),
            "branch": self.record.branch, "repo": str(self.repo), "identity": self.record.checkout_identity,
        }) + "\n")
        return path

    def production(self, row: staff.StaffRow) -> Production:
        return Production(self.root / "production.md", "repo", "main", self.repo,
                          self.root / "log", ZoneInfo("UTC"), row)

    def test_remote_retirement_leaves_the_authority_operation_lock_free(self) -> None:
        row = staff.StaffRow(UNIT, "unit", "unit", staff.StaffRoot(),
                            staff.PresentWorktree("mac", self.checkout), current_session=SESSION)
        unit = shutdown.RetiringUnit(self.production(row), row.name, self.checkout, "unit", row)
        membership = staff.StaffSnapshot((row,))
        lock = self.root / "operation.lock"

        def remote_retire(*_args: object, **_kwargs: object) -> int:
            with lock.open("a") as callback:
                fcntl.flock(callback, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return 0

        with (mock.patch.object(staff, "snapshot", return_value=membership),
              mock.patch.object(shutdown, "unit_production_name", return_value="repo"),
              mock.patch.object(shutdown, "retirement_find_unit", return_value=unit),
              mock.patch.object(shutdown, "unit_machine_is_local", return_value=False),
              mock.patch.object(shutdown, "_retirement_retire_with_purge", side_effect=remote_retire)):
            self.assertEqual(shutdown.retire_named_unit(str(UNIT)), 0)

    def test_record_branch_keeps_the_checkout_generation(self) -> None:
        _ = self.journal()
        _ = records.git(self.checkout, "branch", "-m", "renamed")
        self.assertEqual(worktrees.record_branch(self.checkout), ("unit", "renamed"))
        saved = records.checkout_record_with_generation(self.checkout)
        self.assertIsInstance(saved, records.WorktreeGenerationRecord)
        assert isinstance(saved, records.WorktreeGenerationRecord)
        self.assertEqual(saved.generation, KEY)
        self.assertEqual(saved.checkout_identity, self.record.checkout_identity)
        self.assertEqual(saved.branch, "renamed")

    def test_publication_receipt_follows_a_move_after_discovery(self) -> None:
        _ = self.journal()
        reason = purge.PublishedCheckpoint("main", self.tip, str(UNIT), self.tip)
        pending = cast(Callable[[records.WorktreeRecord, purge.PublishedCheckpoint, float], object],
                       getattr(purge, "_PendingEnd"))(self.record, reason, 0)
        new = self.root / "moved"
        identity = records.FolderIdentity.read(self.checkout)
        registration = git_files.at(self.checkout).git_dir
        _ = records.git(self.repo, "worktree", "move", str(self.checkout), str(new))
        records.write_move(records.MoveJournal(
            records.WorktreeMove(self.checkout, new, "repo", "unit", "moved", records.MoveOutput.LIVE_UNIT),
            identity, identity, "", registration, (), records.MoveStage.FINISHED))
        worktrees.write_record(replace(self.record, path=str(new)))
        records.record_file(self.checkout).unlink()
        save = cast(Callable[[dict[Path, object]], Path | None], getattr(purge, "_save_publication"))
        receipt = save({self.checkout: pending})
        assert receipt is not None, "the moved generation has no publication receipt"
        self.assertIn(str(new), receipt.read_text())

    def test_cleanup_intent_keeps_the_only_publication_receipt(self) -> None:
        _ = self.journal()
        parent = records.state_folder().parent / "publications"
        parent.mkdir()
        data = json.dumps([[KEY, str(self.checkout), "main", self.tip, str(UNIT), self.tip]]) + "\n"
        digest = hashlib.sha256(data.encode()).hexdigest()
        receipt = parent / f"{self.tip}-{digest}.json"
        _ = receipt.write_text(data)
        info = receipt.stat()
        intent = receipt.with_suffix(".json.cleanup")
        _ = intent.write_text(json.dumps([[info.st_dev, info.st_ino, digest], [KEY]]) + "\n")
        retry = cast(Callable[[], None], getattr(purge, "_retry_evidence_cleanup"))
        retry()
        self.assertTrue(receipt.is_file(), "cleanup removed the only publication receipt")
        self.assertEqual(receipt.read_text(), data)
        self.assertTrue(intent.is_file())

    def test_recovery_rechecks_successor_after_restoring_config(self) -> None:
        row = staff.StaffRow(UNIT, "unit", "unit", staff.StaffRoot(),
                            staff.RemovedWorktree("natedev", self.checkout, staff.ParkedBranch("unit")),
                            current_session=SESSION)
        unit = shutdown.PurgeUnitRecovery(self.production(row), row.name, self.checkout, "unit",
                                         unit_config.StandbyPlan(), str(SESSION))
        membership = staff.StaffSnapshot((row,))

        def replace_checkout(_unit: staff.StaffId, checkout: Path) -> None:
            former = checkout.with_name("former")
            _ = checkout.rename(former)
            _ = shutil.copytree(former, checkout)

        prepare = cast(Callable[[shutdown.PurgeUnitRecovery, staff.StaffRow], staff.StaffRow],
                       getattr(shutdown, "_prepare_purge_recovery"))
        with (mock.patch.object(staff, "authority_snapshot", return_value=membership),
              mock.patch.object(staff, "initial_snapshot", return_value=membership),
              mock.patch.object(shutdown, "_make_recovery_worktree_with_purge"),
              mock.patch.object(unit_config, "restore_with_purge", side_effect=replace_checkout),
              mock.patch.object(staff, "restore_unit_with_generation", return_value=row) as publish):
            with self.assertRaisesRegex(ValueError, "identity changed"):
                _ = prepare(unit, row)
            publish.assert_not_called()

    def test_copied_clone_member_keeps_the_generation_with_a_new_inode(self) -> None:
        # Keep a physical backup and publish a distinct copy of both directories.
        parent = self.repo
        member = parent / "members" / "child"
        member.parent.mkdir()
        _ = records.git(parent, "worktree", "move", str(self.checkout), str(member))
        worktrees.write_record(replace(self.record, path=str(member)))
        worktrees.write_record(records.WorktreeRecord(
            1, str(parent), "main", str(parent), self.tip, "main", str(UNIT), ""))
        new = self.root / "copied"
        source_identity = records.FolderIdentity.read(parent)
        tag = "2" * 32
        backup = parent.with_name(f".worktree-move-{tag}")
        _ = parent.rename(backup)
        _ = shutil.copytree(backup, new, symlinks=True)
        moved_member = new / member.relative_to(parent)
        _ = records.git(new, "worktree", "repair", str(moved_member))
        journal = records.MoveJournal(
            records.WorktreeMove(parent, new, "repo", "unit", "copied", records.MoveOutput.RETIRED_UNIT),
            source_identity, records.FolderIdentity.read(new), tag, Path(".git"), (member,))
        relocate = cast(Callable[[records.MoveJournal], object], getattr(worktrees, "_relocate_worktree_records_with_purge"))
        with worktrees.move_lock():
            _ = relocate(journal)
        relocated = records.checkout_record_with_generation(moved_member)
        assert isinstance(relocated, records.WorktreeGenerationRecord)
        self.assertEqual(relocated.generation, KEY)
        self.assertNotEqual(relocated.checkout_identity, self.record.checkout_identity)
        self.assertFalse(records.record_file(member).exists())

    def test_disabled_move_and_rename_use_the_legacy_read_order(self) -> None:
        new = self.root / "moved"
        identity = records.FolderIdentity.read(self.checkout)
        registration = git_files.at(self.checkout).git_dir
        journal = records.MoveJournal(
            records.WorktreeMove(self.checkout, new, "repo", "unit", "moved", records.MoveOutput.RETIRED_UNIT),
            identity, identity, "", registration, ())
        finish = cast(Callable[..., records.MoveJournal], getattr(worktrees, "_finish_worktree_move"))
        policy_reads: list[bool] = []

        def policy() -> records.PurgeMode:
            policy_reads.append(new.exists())
            return records.PurgeMode.REPORT

        def protect(*_args: object) -> AbstractContextManager[Callable[[], None]]:
            return nullcontext(lambda: None)

        with (mock.patch.object(worktrees, "purge_policy", side_effect=policy),
              mock.patch.object(worktrees, "_update_worktree_staff", return_value="")):
            with worktrees.move_lock():
                _ = finish(journal, protect=protect)
        self.assertTrue(all(policy_reads), policy_reads)

        rename = worktrees.UnitFolderRename("repo", "unit", "changed", self.root, self.root)
        calls: list[str] = []
        read = records.checkout_record

        def read_record(path: Path) -> records.WorktreeRecord | None:
            calls.append("read")
            return read(path)

        def rename_policy() -> records.PurgeMode:
            calls.append("policy")
            return records.PurgeMode.REPORT

        publish = cast(Callable[[Path, Path], None], getattr(rename, "_publish_checkout"))
        with (mock.patch.object(worktrees, "checkout_record", side_effect=read_record),
              mock.patch.object(worktrees, "purge_policy", side_effect=rename_policy),
              mock.patch.object(worktrees, "_update_worktree_staff", return_value="")):
            with worktrees.move_lock():
                publish(self.checkout, new)
        self.assertEqual(calls[0], "read", calls)
