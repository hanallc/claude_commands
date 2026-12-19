"""Check branch names with private worktrees, records, origin and land queue."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import cast, override
from unittest.mock import patch

from scripts.agents import remote
from scripts.lib import build_folders
from scripts.production import staff
from scripts.worktree import worktree_records, worktrees
from scripts.worktree.test_worktrees import WorktreeLayoutFixture
from scripts.worktree.worktree_lifecycle_test_support import WORKTREES


class RenameBranchTests(WorktreeLayoutFixture):
    tree: Path = Path()
    queue: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.layout_fixture(source=self.repository)
        self.queue = self.root / "gate-state/land_queue.json"
        self.queue.parent.mkdir()
        self.environment["GATE_STATE_DIR"] = str(self.queue.parent)
        self.tree = self.trees / "origin/demo/fix"
        self.make(self.tree, "demo-round")

    def rename(self, *args: str, code: int = 0) -> subprocess.CompletedProcess[str]:
        result = self.command(self.repository, [sys.executable, str(WORKTREES), "rename-branch", *args])
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result

    def refused(self, cause: str) -> None:
        before = self.repository_state()
        result = self.rename(str(self.tree), code=1)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn(cause, result.stderr)
        self.assertEqual(self.repository_state(), before)
        self.assertFalse((self.state / "renamed.log").exists())

    def test_home_uses_the_staff_unit_name(self) -> None:
        self.migration_unit("demo", staff.PresentWorktree(remote.local_machine(), self.tree))
        _ = self.rename(str(self.tree))
        self.assertEqual(self.git(self.tree, "branch", "--show-current").strip(), "demo")
        self.assertEqual(worktree_records.read_record(self.record_path(self.tree)).branch, "demo")

    def test_extra_stays_local_and_the_second_call_changes_nothing(self) -> None:
        before = self.repository_state()
        result = self.rename(str(self.tree))
        self.assertEqual(result.stdout, f"renamed {self.tree}: demo-round -> demo-fix\n")
        self.assertEqual(self.repository_state().origin_branches, before.origin_branches)
        self.assertEqual(self.git(self.tree, "branch", "--show-current").strip(), "demo-fix")
        self.assertEqual(worktree_records.read_record(self.record_path(self.tree)).branch, "demo-fix")
        after = self.repository_state()
        self.assertIn("unchanged", self.rename(str(self.tree)).stdout)
        self.assertEqual(self.repository_state(), after)
        self.assertEqual(len((self.state / "renamed.log").read_text().splitlines()), 1)

    def test_replace_ancestor_and_retire_the_equal_origin_tip(self) -> None:
        _ = self.git(self.tree, "branch", "demo-fix")
        self.publish(self.tree, "demo-fix")
        previous = self.git(self.tree, "rev-parse", "HEAD").strip()
        tip = self.commit(self.tree, "fix.txt", "work\n")
        self.publish(self.tree, "demo-round")
        before = self.repository_state()
        for args in ((str(self.tree), "--check"), ("--check",)):
            plan = self.rename(*args).stdout
            self.assertIn("demo-round -> demo-fix", plan)
            self.assertIn(f"demo-fix ({previous})", plan)
            self.assertIn(f"origin/demo-fix ({previous})", plan)
            self.assertEqual(self.repository_state(), before)
            self.assertFalse((self.state / "renamed.log").exists())
        result = self.rename(str(self.tree))
        self.assertIn(f"; replaced demo-fix ({previous})", result.stdout)
        for repo in (self.repository, self.origin):
            self.assertEqual(self.git(repo, "rev-parse", "refs/heads/demo-fix").strip(), tip)
            self.assertEqual(self.git(repo, "branch", "--list", "demo-round"), "")
        self.assertEqual(self.git(self.tree, "rev-parse", "--abbrev-ref", "@{upstream}").strip(), "origin/demo-fix")
        self.assertIn(f"old=demo-round new=demo-fix local={tip} origin={tip} replaced=demo-fix tip={previous}",
                      (self.state / "renamed.log").read_text())

    def test_keep_old_origin_when_the_new_tip_differs(self) -> None:
        self.publish(self.tree, "demo-round")
        old = self.git(self.tree, "rev-parse", "HEAD").strip()
        new = self.commit(self.tree, "fix.txt", "local\n")
        result = self.rename(str(self.tree))
        self.assertIn("kept origin/demo-round", result.stdout)
        self.assertEqual(self.git(self.origin, "rev-parse", "demo-round").strip(), old)
        self.assertEqual(self.git(self.origin, "rev-parse", "demo-fix").strip(), new)

    def test_refuse_local_and_origin_targets_with_own_work(self) -> None:
        tip = self.commit(self.merge_tree, "other.txt", "other\n")
        _ = self.git(self.tree, "branch", "demo-fix", tip)
        self.refused(f"demo-fix ({tip})")
        self.publish(self.tree, "demo-fix")
        _ = self.git(self.tree, "branch", "-D", "demo-fix")
        self.refused(f"origin/demo-fix ({tip})")

    def test_refuse_untracked_files_and_detached_head(self) -> None:
        _ = (self.tree / "notes").write_text("keep")
        self.refused("dirty worktree")
        _ = self.git(self.tree, "switch", "--detach")
        self.refused("detached HEAD")

    def test_refuse_open_and_claimed_rows_but_allow_commits_on_main(self) -> None:
        tip = self.commit(self.tree, "fix.txt", "work\n")
        for claim in ("", "group"):
            text = json.dumps([{"label": "queued", "commits": [tip[:12]], "batch": "", "claimed_by": claim}])
            _ = self.queue.write_text(text)
            self.refused("land queue row queued")
            self.assertEqual(self.queue.read_text(), text)
        _ = self.queue.write_text(json.dumps([{"label": "landed", "commits": [self.base.strip()], "batch": ""}]))
        _ = self.rename(str(self.tree))

    def test_refuse_missing_record_and_other_repository(self) -> None:
        path = self.record_path(self.tree)
        data = cast(dict[str, object], json.loads(path.read_text()))
        data["repo"] = str(self.other_main())
        _ = path.write_text(json.dumps(data))
        self.refused("recorded repository")
        path.unlink()
        self.refused("no worktree record")

    def test_refuse_held_move_lock(self) -> None:
        lock = self.state / "moves/move.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        with lock.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.refused("another worktree move")

    def test_refuse_held_publication_name(self) -> None:
        with patch.dict(os.environ, self.environment, clear=True):
            names = build_folders.checkout_publication_names(self.tree)
            with build_folders.hold_publication_names(names, borrow=False):
                self.refused("publication name is held")

    def test_local_only_keeps_an_existing_origin_target(self) -> None:
        _ = self.git(self.tree, "push", "origin", "HEAD:refs/heads/demo-fix")
        before = self.repository_state().origin_branches
        _ = self.commit(self.tree, "fix.txt", "private work\n")
        _ = self.rename(str(self.tree))
        self.assertEqual(self.repository_state().origin_branches, before)
        self.assertEqual(self.git(self.tree, "branch", "--show-current").strip(), "demo-fix")

    def test_origin_rejection_leaves_the_old_name_and_no_new_name(self) -> None:
        self.publish(self.tree, "demo-round")
        hook = self.origin / "hooks/update"
        hook.parent.mkdir(exist_ok=True)
        _ = hook.write_text('#!/bin/sh\n[ "$1" != refs/heads/demo-round ]\n')
        hook.chmod(0o755)
        before = self.repository_state().origin_branches
        result = self.rename(str(self.tree), code=1)
        self.assertIn("origin step is pending", result.stderr)
        self.assertEqual(self.repository_state().origin_branches, before)

    def test_local_target_that_moves_before_deletion_stays(self) -> None:
        _ = self.git(self.tree, "branch", "demo-fix")
        moved = self.commit(self.merge_tree, "other.txt", "other\n")
        original = worktrees.git

        def advance(repo: Path, *args: str, check: bool = True,
                    input_text: str | None = None) -> subprocess.CompletedProcess[str]:
            if args[0] == "update-ref" and "-d" in args:
                _ = original(repo, "update-ref", "refs/heads/demo-fix", moved)
            return original(repo, *args, check=check, input_text=input_text)

        with patch.object(worktrees, "git", advance):
            result = self.rename(str(self.tree), code=1)
        self.assertIn("expected", result.stderr)
        self.assertEqual(self.git(self.tree, "rev-parse", "demo-fix"), moved)
        self.assertEqual(self.git(self.tree, "branch", "--show-current"), "demo-round")
        self.assertEqual(worktree_records.read_record(self.record_path(self.tree)).branch, "demo-round")

    def test_queue_lock_covers_the_record_write(self) -> None:
        original = worktrees.write_record
        proof = self.root / "locked"

        def verify(record: worktree_records.WorktreeRecord) -> None:
            original(record)
            with self.queue.with_suffix(".json.lock").open("a") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            proof.touch()

        with patch.object(worktrees, "write_record", verify):
            _ = self.rename(str(self.tree))
        self.assertTrue(proof.exists())

    def test_invalid_queue_or_batch_refuses_the_rename(self) -> None:
        _ = self.queue.write_text("{")
        self.refused("Expecting property name")
        for text in ("{}", "[null]", '[{"label": "bad", "commits": ["invalid"]}]'):
            _ = self.queue.write_text(text)
            self.refused("land queue")
        batch = self.root / "batch"
        _ = self.queue.write_text(json.dumps([{"label": "queued", "commits": [], "batch": str(batch)}]))
        self.refused("unreadable or invalid batch")
        _ = batch.write_text("invalid\n")
        self.refused("unreadable or invalid batch")

    def test_retry_completes_a_failed_origin_push_once(self) -> None:
        self.publish(self.tree, "demo-round")
        tip = self.git(self.tree, "rev-parse", "HEAD")
        _ = self.git(self.origin, "config", "receive.denyDeletes", "true")
        result = self.rename(str(self.tree), code=1)
        self.assertIn("local rename is done, origin step is pending", result.stderr)
        self.assertEqual(worktree_records.read_record(self.record_path(self.tree)).branch, "demo-fix")
        _ = self.git(self.origin, "config", "receive.denyDeletes", "false")
        self.assertIn("pending origin rename", self.rename(str(self.tree), "--check").stdout)
        self.assertIn("completed origin rename", self.rename(str(self.tree)).stdout)
        self.assertEqual(self.git(self.origin, "rev-parse", "demo-fix"), tip)
        self.assertEqual(self.git(self.origin, "branch", "--list", "demo-round"), "")
        self.assertEqual(self.git(self.tree, "rev-parse", "--abbrev-ref", "@{upstream}"), "origin/demo-fix")
        self.assertIn("unchanged", self.rename(str(self.tree)).stdout)
        self.assertEqual(len((self.state / "renamed.log").read_text().splitlines()), 1)

    def test_checkout_lock_and_gate_owner_refuse_the_rename(self) -> None:
        with self.tree.with_name(self.tree.name + ".lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.refused("checkout lock is held")
        directory = Path(self.git(self.tree, "rev-parse", "--absolute-git-dir"))
        (directory / worktrees.CHECKPOINT_GATE_OWNER).touch()
        self.refused("checkpoint gate owns")
