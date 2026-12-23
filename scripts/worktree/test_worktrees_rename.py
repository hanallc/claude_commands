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
from scripts.lib import atomic_file, build_folders, git_merge_tree, origin_deletion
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

    def check_branch_config(self) -> None:
        values = {"cargoBerthTarget": "source-berth", "description": "source description"}
        for key, value in values.items():
            _ = self.git(self.tree, "config", "--local", f"branch.demo-round.{key}", value)
        _ = self.rename(str(self.tree))
        for key, value in values.items():
            actual = self.git(self.tree, "config", "--local", "--get-all", f"branch.demo-fix.{key}")
            self.assertEqual(actual.splitlines(), [value])

    def test_plain_rename_moves_the_branch_config(self) -> None:
        self.check_branch_config()

    def test_replace_rename_keeps_only_the_source_branch_config(self) -> None:
        _ = self.git(self.tree, "branch", "demo-fix")
        _ = self.git(self.tree, "config", "--local", "branch.demo-fix.cargoBerthTarget", "stale-berth")
        _ = self.git(self.tree, "config", "--local", "branch.demo-fix.description", "stale description")
        self.check_branch_config()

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

    def test_replace_local_ancestor_and_fast_forward_the_origin_target(self) -> None:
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
            self.assertIn(f"fast-forward origin/demo-fix ({previous})", plan)
            self.assertEqual(self.repository_state(), before)
            self.assertFalse((self.state / "renamed.log").exists())
        result = self.rename(str(self.tree))
        self.assertIn(f"; replaced demo-fix ({previous})", result.stdout)
        self.assertIn(f"fast-forwarded origin/demo-fix ({previous})", result.stdout)
        self.assertEqual(self.git(self.repository, "rev-parse", "refs/heads/demo-fix"), tip)
        self.assertEqual(self.git(self.repository, "branch", "--list", "demo-round"), "")
        self.assertEqual(self.git(self.origin, "rev-parse", "demo-fix"), tip)
        self.assertEqual(self.git(self.origin, "branch", "--list", "demo-round"), "")
        self.assertEqual(self.git(self.tree, "rev-parse", "--abbrev-ref", "@{upstream}"), "origin/demo-fix")
        self.assertIn(f"old=demo-round new=demo-fix local={tip} origin={tip} replaced=demo-fix tip={previous}",
                      (self.state / "renamed.log").read_text())

    def test_origin_target_that_moves_before_the_fast_forward_keeps_both_names(self) -> None:
        _ = self.git(self.tree, "push", "origin", "HEAD:refs/heads/demo-fix")
        tip = self.commit(self.tree, "fix.txt", "work\n")
        self.publish(self.tree, "demo-round")
        moved = self.commit(self.merge_tree, "other.txt", "other\n")
        original = worktrees.git

        def advance(repo: Path, *args: str, check: bool = True,
                    input_text: str | None = None) -> subprocess.CompletedProcess[str]:
            if "push" in args and f"{tip}:refs/heads/demo-fix" in args:
                self.assertFalse(any(arg.startswith("--force") for arg in args))
                _ = self.git(self.merge_tree, "push", "origin", "HEAD:refs/heads/demo-fix")
            return original(repo, *args, check=check, input_text=input_text)

        with patch.object(worktrees, "git", advance):
            result = self.rename(str(self.tree), code=1)
        self.assertIn("origin step is pending", result.stderr)
        self.assertIn("rejected", result.stderr)
        self.assertEqual(self.git(self.origin, "rev-parse", "demo-round"), tip)
        self.assertEqual(self.git(self.origin, "rev-parse", "demo-fix"), moved)

    def test_delete_an_old_origin_tip_that_is_a_strict_ancestor(self) -> None:
        self.publish(self.tree, "demo-round")
        old = self.git(self.tree, "rev-parse", "HEAD")
        new = self.commit(self.tree, "fix.txt", "local\n")
        self.assertIn(f"; delete origin/demo-round ({old})", self.rename(str(self.tree), "--check").stdout)
        self.assertEqual(self.git(self.origin, "rev-parse", "demo-round"), old)
        result = self.rename(str(self.tree))
        self.assertIn(f"; deleted origin/demo-round ({old})", result.stdout)
        self.assertEqual(self.git(self.origin, "branch", "--list", "demo-round"), "")
        self.assertEqual(self.git(self.origin, "rev-parse", "demo-fix"), new)
        self.assertIn(" origin_old=delete", (self.state / "renamed.log").read_text())

    def test_keep_an_old_origin_tip_on_another_branch_of_history(self) -> None:
        old = self.commit(self.merge_tree, "other.txt", "other\n")
        _ = self.git(self.merge_tree, "push", "origin", "HEAD:refs/heads/demo-round")
        new = self.commit(self.tree, "fix.txt", "local\n")
        self.assertIn(f"; keep origin/demo-round ({old})", self.rename(str(self.tree), "--check").stdout)
        result = self.rename(str(self.tree))
        self.assertIn(f"; kept origin/demo-round ({old})", result.stdout)
        self.assertEqual(self.git(self.origin, "rev-parse", "demo-round"), old)
        self.assertEqual(self.git(self.origin, "rev-parse", "demo-fix"), new)
        self.assertIn(" origin_old=keep", (self.state / "renamed.log").read_text())

    def test_a_graft_cannot_make_the_old_origin_tip_an_ancestor(self) -> None:
        old = self.commit(self.merge_tree, "other.txt", "other\n")
        _ = self.git(self.merge_tree, "push", "origin", "HEAD:refs/heads/demo-round")
        new = self.commit(self.tree, "fix.txt", "local\n")
        grafts = Path(self.git(self.tree, "rev-parse", "--path-format=absolute", "--git-path", "info/grafts"))
        grafts.parent.mkdir(exist_ok=True)
        _ = grafts.write_text(f"{new} {old}\n")
        _ = self.git(self.tree, "--no-replace-objects", "merge-base", "--is-ancestor", old, new)
        self.assertIn(f"; keep origin/demo-round ({old})", self.rename(str(self.tree), "--check").stdout)
        self.assertIn(f"; kept origin/demo-round ({old})", self.rename(str(self.tree)).stdout)
        self.assertEqual(self.git(self.origin, "rev-parse", "demo-round"), old)

    def test_legacy_pending_rename_keeps_a_strict_ancestor(self) -> None:
        self.publish(self.tree, "demo-round")
        old = self.git(self.tree, "rev-parse", "HEAD")
        _ = self.commit(self.tree, "fix.txt", "local\n")
        _ = self.git(self.origin, "config", "receive.denyDeletes", "true")
        self.assertIn("origin step is pending", self.rename(str(self.tree), code=1).stderr)
        pending = self.record_path(self.tree).with_suffix(".rename")
        data = cast(dict[str, str], json.loads(pending.read_text()))
        del data["origin_old"]
        data["log_line"] = data["log_line"].replace(" origin_old=delete", "")
        _ = (self.state / "renamed.log").write_text(data["log_line"])
        _ = pending.write_text(json.dumps(data))
        _ = self.git(self.origin, "config", "receive.denyDeletes", "false")
        self.assertIn(f"; keep origin/demo-round ({old})", self.rename(str(self.tree), "--check").stdout)
        self.assertIn(f"; kept origin/demo-round ({old})", self.rename(str(self.tree)).stdout)
        self.assertEqual(self.git(self.origin, "rev-parse", "demo-round"), old)
        self.assertFalse(pending.exists())

    def test_keep_an_old_origin_tip_when_the_local_object_is_missing(self) -> None:
        self.publish(self.tree, "demo-round")
        old = self.git(self.origin, "commit-tree", "demo-round^{tree}", "-m", "origin only")
        _ = self.git(self.origin, "update-ref", "refs/heads/demo-round", old)
        self.assertIn(f"; keep origin/demo-round ({old})", self.rename(str(self.tree), "--check").stdout)
        self.assertIn(f"; kept origin/demo-round ({old})", self.rename(str(self.tree)).stdout)
        self.assertEqual(self.git(self.origin, "rev-parse", "demo-round"), old)

    def test_lease_keeps_an_old_origin_tip_that_moves_after_the_plan(self) -> None:
        self.publish(self.tree, "demo-round")
        old = self.git(self.tree, "rev-parse", "HEAD")
        moved = self.commit(self.tree, "first.txt", "first\n")
        new = self.commit(self.tree, "second.txt", "second\n")
        exact = origin_deletion.exact_tip

        def advance(run: git_merge_tree.GitRunner, ref: str, origin: str = "origin") -> str:
            _ = self.git(self.tree, "push", "origin", f"{moved}:refs/heads/demo-round")
            return exact(run, ref, origin)

        with patch.object(origin_deletion, "exact_tip", advance):
            result = self.rename(str(self.tree), code=1)
        self.assertIn(f"; kept origin/demo-round ({old})", result.stderr)
        self.assertIn("origin_old=delete", (self.state / "renamed.log").read_text())
        pending = self.record_path(self.tree).with_suffix(".rename")
        self.assertIn('"origin_old": "delete"', pending.read_text())
        self.assertIn(f"; keep origin/demo-round ({moved})", self.rename(str(self.tree), "--check").stdout)
        self.assertIn(f"; kept origin/demo-round ({moved})", self.rename(str(self.tree)).stdout)
        self.assertEqual(self.git(self.origin, "rev-parse", "demo-round"), moved)
        self.assertEqual(self.git(self.origin, "rev-parse", "demo-fix"), new)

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

    def test_origin_deletion_rejection_keeps_both_names(self) -> None:
        self.publish(self.tree, "demo-round")
        hook = self.origin / "hooks/update"
        hook.parent.mkdir(exist_ok=True)
        _ = hook.write_text('#!/bin/sh\n[ "$1" != refs/heads/demo-round ]\n')
        hook.chmod(0o755)
        tip = self.git(self.tree, "rev-parse", "HEAD")
        result = self.rename(str(self.tree), code=1)
        self.assertIn("origin step is pending", result.stderr)
        for branch in ("demo-round", "demo-fix"):
            self.assertEqual(self.git(self.origin, "rev-parse", branch), tip)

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

        # A kept place names no commit, so it holds no branch.
        _ = self.queue.write_text(json.dumps([{"label": "alpha p1", "commits": [], "batch": "", "kept_for": "alpha"}]))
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

    def test_pending_rename_refuses_a_moved_ancestor_before_the_local_rename(self) -> None:
        _ = self.git(self.tree, "push", "origin", "HEAD:refs/heads/demo-fix")
        moved = self.commit(self.tree, "first.txt", "first\n")
        tip = self.commit(self.tree, "second.txt", "second\n")
        self.publish(self.tree, "demo-round")
        pending = self.record_path(self.tree).with_suffix(".rename")

        def interrupt(path: Path, text: str) -> None:
            atomic_file.write_text_atomic(path, text)
            if path == pending:
                raise OSError("fixture stopped after saving the plan")

        with patch.object(worktrees, "write_text_atomic", interrupt):
            self.assertIn("fixture stopped after saving the plan", self.rename(str(self.tree), code=1).stderr)
        _ = self.git(self.tree, "push", "origin", f"{moved}:refs/heads/demo-fix")
        before = self.repository_state()
        for args in (("--check",), ()):
            result = self.rename(str(self.tree), *args, code=1)
            self.assertIn("origin/demo-fix changed since the rename plan", result.stderr)
            self.assertNotIn("local rename is done", result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(self.git(self.tree, "branch", "--show-current"), "demo-round")
            self.assertEqual(self.git(self.origin, "rev-parse", "demo-round"), tip)
            self.assertEqual(self.git(self.origin, "rev-parse", "demo-fix"), moved)
            self.assertEqual(self.repository_state(), before)
            self.assertTrue(pending.exists())

    def test_pending_preview_and_retry_refuse_a_divergent_origin_target(self) -> None:
        _ = self.git(self.tree, "push", "origin", "HEAD:refs/heads/demo-fix")
        old = self.commit(self.tree, "fix.txt", "local\n")
        self.publish(self.tree, "demo-round")
        hook = self.origin / "hooks/update"
        hook.parent.mkdir(exist_ok=True)
        _ = hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        self.assertIn("origin step is pending", self.rename(str(self.tree), code=1).stderr)
        hook.unlink()
        moved = self.commit(self.merge_tree, "other.txt", "other\n")
        _ = self.git(self.merge_tree, "push", "origin", "HEAD:refs/heads/demo-fix")
        preview = self.rename(str(self.tree), "--check", code=1)
        self.assertIn("origin/demo-fix changed since the rename plan", preview.stderr)
        self.assertNotIn("delete origin/demo-round", preview.stdout)
        self.assertEqual(self.rename(str(self.tree), code=1).stderr, preview.stderr)
        self.assertEqual(self.git(self.origin, "rev-parse", "demo-round"), old)
        self.assertEqual(self.git(self.origin, "rev-parse", "demo-fix"), moved)
        self.assertTrue(self.record_path(self.tree).with_suffix(".rename").exists())

    def test_checkout_lock_and_gate_owner_refuse_the_rename(self) -> None:
        with self.tree.with_name(self.tree.name + ".lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.refused("checkout lock is held")
        directory = Path(self.git(self.tree, "rev-parse", "--absolute-git-dir"))
        (directory / worktrees.CHECKPOINT_GATE_OWNER).touch()
        self.refused("checkpoint gate owns")

    def test_existing_origin_target_must_still_hold_the_tip_before_deletion(self) -> None:
        self.publish(self.tree, "demo-round")
        _ = self.git(self.tree, "push", "origin", "HEAD:refs/heads/demo-fix")
        tip = self.git(self.tree, "rev-parse", "HEAD")

        def remove_target(run: git_merge_tree.GitRunner, ref: str, origin: str = "origin") -> str:
            _ = self.git(self.origin, "update-ref", "-d", ref, tip)
            return exact(run, ref, origin)

        exact = origin_deletion.exact_tip
        with patch.object(origin_deletion, "exact_tip", remove_target):
            result = self.rename(str(self.tree))
        self.assertIn("kept origin/demo-round", result.stdout)
        self.assertEqual(self.git(self.origin, "rev-parse", "demo-round"), tip)
        self.assertEqual(self.git(self.origin, "branch", "--list", "demo-fix"), "")

    def test_changed_push_url_cannot_redirect_the_origin_rename(self) -> None:
        self.publish(self.tree, "demo-round")
        other = self.root / "other.git"
        _ = self.git(self.root, "clone", "--bare", str(self.origin), str(other))
        before = self.git(other, "show-ref")
        create = origin_deletion.create_branch

        def redirect(run: git_merge_tree.GitRunner, push_url: str, ref: str,
                     commit: str) -> subprocess.CompletedProcess[str]:
            _ = self.git(self.tree, "remote", "set-url", "--push", "origin", str(other))
            return create(run, push_url, ref, commit)

        with patch.object(origin_deletion, "create_branch", redirect):
            result = self.rename(str(self.tree), code=1)
        self.assertIn("push destination changed", result.stderr)
        self.assertEqual(self.git(other, "show-ref"), before)
        self.assertEqual(self.git(self.origin, "rev-parse", "demo-round"), self.git(self.origin, "rev-parse", "demo-fix"))

    def test_replacement_commit_cannot_make_the_target_an_ancestor(self) -> None:
        target = self.commit(self.merge_tree, "other.txt", "other\n")
        _ = self.git(self.tree, "branch", "demo-fix", target)
        _ = self.commit(self.tree, "fix.txt", "work\n")
        _ = self.git(self.tree, "replace", "--graft", "HEAD", target)
        _ = self.git(self.tree, "merge-base", "--is-ancestor", target, "HEAD")
        self.refused(f"demo-fix ({target})")

    def test_record_failure_keeps_the_pending_rename_for_a_retry(self) -> None:
        self.publish(self.tree, "demo-round")
        pending = self.record_path(self.tree).with_suffix(".rename")
        with patch.object(worktrees, "write_record", side_effect=OSError("fixture record failure")):
            result = self.rename(str(self.tree), code=1)
        self.assertIn("fixture record failure", result.stderr)
        self.assertTrue(pending.exists())
        self.assertEqual(self.git(self.tree, "branch", "--show-current"), "demo-fix")
        self.assertIn("completed origin rename", self.rename(str(self.tree)).stdout)
        self.assertEqual(worktree_records.read_record(self.record_path(self.tree)).branch, "demo-fix")
        self.assertFalse(pending.exists())
        self.assertEqual(self.git(self.origin, "branch", "--list", "demo-round"), "")
        self.assertEqual(self.git(self.tree, "rev-parse", "--abbrev-ref", "@{upstream}"), "origin/demo-fix")

    def test_queue_lock_covers_origin_and_a_retry_checks_new_rows(self) -> None:
        tip = self.commit(self.tree, "fix.txt", "work\n")
        self.publish(self.tree, "demo-round")

        def locked(_run: git_merge_tree.GitRunner, _ref: str, _origin: str = "origin") -> str:
            with self.queue.with_suffix(".json.lock").open("a") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            raise OSError("fixture stopped under lock")

        with patch.object(origin_deletion, "exact_tip", locked):
            self.assertIn("fixture stopped under lock", self.rename(str(self.tree), code=1).stderr)
        before = self.repository_state()
        _ = self.queue.write_text(json.dumps([{"label": "new", "commits": [tip], "batch": ""}]))
        preview = self.rename(str(self.tree), "--check", code=1)
        self.assertIn("land queue row new", preview.stderr)
        self.assertNotIn("pending origin rename", preview.stdout)
        self.assertIn("land queue row new", self.rename(str(self.tree), code=1).stderr)
        self.assertEqual(self.repository_state(), before)
        self.assertTrue(self.record_path(self.tree).with_suffix(".rename").exists())

    def test_bisect_in_a_detached_peer_reserves_the_target(self) -> None:
        _ = self.git(self.tree, "branch", "demo-fix")
        peer = self.root / "bisect"
        _ = self.git(self.tree, "worktree", "add", "--detach", str(peer), "HEAD")
        directory = Path(self.git(peer, "rev-parse", "--absolute-git-dir"))
        _ = (directory / "BISECT_START").write_text("demo-fix\n")
        self.refused("holds this branch for a Git operation")

    def test_repository_check_reports_a_pending_origin_rename(self) -> None:
        self.publish(self.tree, "demo-round")
        with patch.object(origin_deletion, "create_branch", side_effect=OSError("fixture stopped")):
            _ = self.rename(str(self.tree), code=1)
        before = self.repository_state()
        self.assertIn(f"pending origin rename {self.tree}: demo-round -> demo-fix", self.rename("--check").stdout)
        self.assertEqual(self.repository_state(), before)

    def test_local_record_failure_leaves_a_repairable_rename(self) -> None:
        pending = self.record_path(self.tree).with_suffix(".rename")
        before = self.repository_state().origin_branches
        with patch.object(worktrees, "write_record", side_effect=OSError("fixture record failure")):
            self.assertIn("fixture record failure", self.rename(str(self.tree), code=1).stderr)
        self.assertTrue(pending.exists())
        self.assertEqual(self.git(self.tree, "branch", "--show-current"), "demo-fix")
        self.assertIn("completed local rename", self.rename(str(self.tree)).stdout)
        self.assertEqual(worktree_records.read_record(self.record_path(self.tree)).branch, "demo-fix")
        self.assertEqual(self.repository_state().origin_branches, before)
        self.assertFalse(pending.exists())

    def test_another_checkout_on_the_source_branch_refuses_the_rename(self) -> None:
        peer = self.root / "shared"
        _ = self.git(self.tree, "worktree", "add", "--force", str(peer), "demo-round")
        self.refused("demo-round is in use by another worktree")
        self.assertEqual(self.git(peer, "branch", "--show-current"), "demo-round")
        self.assertFalse(self.record_path(self.tree).with_suffix(".rename").exists())

    def test_retry_writes_a_missing_log_line_once(self) -> None:
        self.publish(self.tree, "demo-round")
        pending = self.record_path(self.tree).with_suffix(".rename")
        log = self.state / "renamed.log"
        with patch.object(worktrees, "_append_branch_log", side_effect=OSError("fixture log failure")):
            self.assertIn("fixture log failure", self.rename(str(self.tree), code=1).stderr)
        self.assertTrue(pending.exists())
        self.assertFalse(log.exists())
        with patch.object(origin_deletion, "create_branch", side_effect=OSError("fixture push failure")):
            self.assertIn("fixture push failure", self.rename(str(self.tree), code=1).stderr)
        line = log.read_text()
        self.assertEqual(len(line.splitlines()), 1)
        self.assertIn("old=demo-round new=demo-fix", line)
        _ = self.rename(str(self.tree))
        self.assertEqual(log.read_text(), line)
        self.assertFalse(pending.exists())
