"""Run fast-track commands against private Git origins and checked tool replies."""
from __future__ import annotations

from pathlib import Path
from typing import cast, final
import json
import unittest

from scripts.production import fast_track
from scripts.production.checkpoint_run_test_support import FastTrackFixture, MODULE


@final
class FastTrackTests(FastTrackFixture):
    def test_retry_closes_an_unpublished_attempt_after_main_moves(self) -> None:
        self.change_module()
        self.interrupt_git("before-push")
        stopped = self.fast_track()
        self.assertEqual(stopped.returncode, -9, stopped.stdout + stopped.stderr)
        self.assertEqual(self.git("rev-parse", "refs/heads/main", cwd=self.origin), self.initial)
        stale = [path for path in self.records_dir.rglob("*.json")]
        self.assertEqual(len(stale), 1)
        original = cast(dict[str, object], json.loads(stale[0].read_text()))
        concurrent = self.move_main_during_check()
        _ = self.git("push", "origin", "HEAD:main", cwd=self.control / "writer")
        (self.control / "move-origin").unlink()
        retry = self.fast_track()
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        row, = self.records()
        tip = str(row["commit"])
        self.assertEqual(self.git("merge-base", "--is-ancestor", concurrent, tip, cwd=self.origin), "")
        # The stale attempt remains auditable, but can no longer block a retry.
        self.assertTrue(stale[0].exists())
        closed = cast(dict[str, object], json.loads(stale[0].read_text()))
        self.assertEqual(closed["publication"], "not_published")
        self.assertEqual(closed["restore"], original["restore"])
        self.assertEqual((self.unit / "scripts/sample/item.py").read_text(), MODULE)
        again = self.fast_track()
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(self.records(), [row])

    def test_unpublished_candidate_survives_checkout_reset_and_source_pruning(self) -> None:
        self.change_module()
        self.interrupt_git("before-push")
        stopped = self.fast_track()
        self.assertEqual(stopped.returncode, -9, stopped.stdout + stopped.stderr)
        attempt, = (self.records_dir / "attempts").glob("*.json")
        state = fast_track.read_attempt(attempt)
        candidate = state["restore"]["record"]["commit"]
        reference = f"refs/fast-track/attempts/{attempt.stem}/commit"
        self.assertEqual(self.git("rev-parse", reference, cwd=self.unit), candidate)
        tree = Path((self.control / "stopped-copy").read_text())
        _ = self.git("checkout", "--force", "--detach", self.initial, cwd=tree)
        _ = self.git("reflog", "expire", "--expire=now", "--all", cwd=tree)
        _ = self.git("gc", "--prune=now", cwd=tree)
        _ = self.git("reflog", "expire", "--expire=now", "--all", cwd=self.unit)
        _ = self.git("gc", "--prune=now", cwd=self.unit)
        self.assertEqual(self.git("cat-file", "-t", candidate, cwd=self.unit), "commit")
        self.assertIn('VALUE = "after"', self.git("show", f"{candidate}:scripts/sample/item.py", cwd=self.unit))

    def test_repeated_checks_replace_checkout_and_keep_ignored_target(self) -> None:
        self.change_module()
        first = self.fast_track()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        tree = Path(str(self.observations("check")[0]["cwd"]))
        cache = Path(str(self.observations("check")[0]["cache"])) / "warm-cache"
        cache.parent.mkdir(exist_ok=True)
        _ = cache.write_text("keep")
        self.write(self.unit, "scripts/sample/note.py", "from scripts.sample import check_probe\n")
        second = self.fast_track("scripts/sample/note.py")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual(len(self.observations("check")), 2)
        current = self.observations("check")[-1]
        self.assertEqual(Path(str(current["cwd"])), tree)
        self.assertTrue(tree.exists())
        self.assertEqual(self.build_folder_state(tree), "free")
        self.assertTrue(Path(str(current["cwd"])).exists())
        self.assertEqual(self.build_folder_state(Path(str(current["cwd"]))), "free")
        self.assertEqual(Path(str(current["cache"])), cache.parent)
        self.assertEqual(cache.read_text(), "keep")

    def test_rerun_recovers_a_push_that_stopped_before_the_review_record(self) -> None:
        self.enable_promotion()
        self.change_module()
        self.interrupt_git("after-push")
        stopped = self.fast_track()
        self.assertEqual(stopped.returncode, -9, stopped.stdout + stopped.stderr)
        tip = self.git("rev-parse", "refs/heads/main", cwd=self.origin)
        self.assertNotEqual(tip, self.initial)
        self.assertEqual(self.records(), [])
        self.assertIn('VALUE = "after"', (self.unit / "scripts/sample/item.py").read_text())
        retry = self.fast_track()
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertIn(f"already on main at {tip[:7]}", retry.stdout)
        row, = self.records()
        self.assertEqual((row["commit"], row["review"]), (tip, "pending"))
        self.assertEqual((self.unit / "scripts/sample/item.py").read_text(), MODULE)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tip)
        self.assertEqual(self.git("rev-parse", "refs/heads/main", cwd=self.origin), tip)
        self.assertEqual(len(self.observations("check")), 1)
        pending = self.command("--pending", "--unit", "alpha")
        self.assertIn(tip, pending.stdout)
        self.assertIn('VALUE = "after"', pending.stdout)

    def test_rerun_finishes_restore_after_the_review_record_was_saved(self) -> None:
        self.retry_interrupted_restore("before-restore")

    def test_rerun_finishes_only_the_unrestored_paths_after_a_partial_restore(self) -> None:
        self.retry_interrupted_restore("after-restore")

    def test_recovery_keeps_later_worktree_and_index_edits(self) -> None:
        self.change_module()
        self.interrupt_git("before-restore")
        stopped = self.fast_track()
        self.assertEqual(stopped.returncode, -9, stopped.stdout + stopped.stderr)
        tip = self.git("rev-parse", "refs/heads/main", cwd=self.origin)
        later = MODULE.replace('VALUE = "before"', 'VALUE = "later"')
        self.write(self.unit, "scripts/sample/item.py", later)
        _ = self.git("add", "scripts/sample/item.py", cwd=self.unit)
        # The worktree again matches the pushed fix, but the later index edit stays.
        self.change_module()
        retry = self.fast_track()
        self.assertEqual(retry.returncode, 1, retry.stdout + retry.stderr)
        self.assertIn("kept worktree edits", retry.stderr)
        self.assertEqual(self.git("show", ":scripts/sample/item.py", cwd=self.unit), later.strip())
        self.assertIn('VALUE = "after"', (self.unit / "scripts/sample/item.py").read_text())
        self.assertEqual(self.git("rev-parse", "refs/heads/main", cwd=self.origin), tip)
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(len(self.observations("check")), 1)
        _ = self.git("reset", "HEAD", "--", "scripts/sample/item.py", cwd=self.unit)
        self.write(self.unit, "scripts/sample/item.py", later)
        retry = self.fast_track()
        self.assertEqual(retry.returncode, 1, retry.stdout + retry.stderr)
        self.assertIn("kept worktree edits", retry.stderr)
        self.assertEqual((self.unit / "scripts/sample/item.py").read_text(), later)
        self.assertEqual(self.git("rev-parse", "refs/heads/main", cwd=self.origin), tip)

    def test_recovery_keeps_and_names_an_index_edit_made_during_checks(self) -> None:
        path = "scripts/sample/note.txt"
        self.write(self.unit, path, "captured index\n")
        _ = self.git("add", path, cwd=self.unit)
        self.write(self.unit, path, "published note\n")
        self.change_module()
        _ = (self.control / "index-edit.json").write_text(json.dumps({
            "repo": str(self.unit), "path": path, "content": "later staged edit\n",
        }))
        tip, attempt = self.interrupted_push("scripts/sample/item.py", path)
        # A partial restore can put another path back at its baseline.
        _ = self.git("restore", "--staged", "--worktree", "scripts/sample/item.py", cwd=self.unit)
        index = self.git("write-tree", cwd=self.unit)
        retry = self.fast_track("scripts/sample/item.py", path)
        self.assertEqual(retry.returncode, 1, retry.stdout + retry.stderr)
        self.assertIn(path + " changed", retry.stderr)
        self.assertEqual(self.git("write-tree", cwd=self.unit), index)
        self.assertEqual(self.git("show", ":" + path, cwd=self.unit), "later staged edit")
        self.assertEqual((self.unit / path).read_text(), "published note\n")
        self.assertEqual((self.unit / "scripts/sample/item.py").read_text(), MODULE)
        self.assertFalse(self.attempt_state(attempt)["restored"])
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), tip)

    def test_partial_restore_accepts_baseline_captured_index_and_published_states(self) -> None:
        paths = ("scripts/sample/note.txt", "folder/file0.txt", "folder/file1.txt")
        for path in paths:
            self.write(self.unit, path, "captured index\n")
        _ = self.git("add", "--", *paths, cwd=self.unit)
        for path in paths:
            self.write(self.unit, path, "published content\n")
        self.interrupt_git("after-restore")
        stopped = self.fast_track(*paths)
        self.assertEqual(stopped.returncode, -9, stopped.stdout + stopped.stderr)
        # The first path is restored. The second keeps its captured index.
        _ = self.git("add", "--", paths[2], cwd=self.unit)
        retry = self.fast_track(*paths)
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertIn("already on main", retry.stdout)
        for path in paths:
            self.assertEqual((self.unit / path).read_text(), "before\n")
            self.assertEqual(self.git("show", ":" + path, cwd=self.unit), "before")
        self.assertEqual(len(self.records()), 1)

    def test_removed_new_file_recovery_also_removes_its_staged_addition(self) -> None:
        path = "scripts/sample/new.txt"
        self.write(self.unit, path, "published addition\n")
        _ = self.git("add", "--", path, cwd=self.unit)
        tip, attempt = self.interrupted_push(path)
        (self.unit / path).unlink()
        for retry_number in range(2):
            with self.subTest(retry=retry_number):
                retry = self.fast_track(path)
                self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
                self.assertIn("already on main", retry.stdout)
                self.assertFalse((self.unit / path).exists())
                self.assertEqual(self.git("ls-files", "--", path, cwd=self.unit), "")
                self.assertTrue(self.attempt_state(attempt)["restored"])
                self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), tip)

    def test_recovery_objects_survive_gc_until_automatic_restore_closes(self) -> None:
        path = "scripts/sample/note.txt"
        self.write(self.unit, path, "captured index\n")
        _ = self.git("add", "--", path, cwd=self.unit)
        self.write(self.unit, path, "published note\n")
        tip, attempt = self.interrupted_push(path)
        _ = self.git("reset", "HEAD", "--", path, cwd=self.unit)
        _ = self.git("gc", "--prune=now", cwd=self.unit)
        retry = self.fast_track(path)
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertEqual((self.unit / path).read_text(), "before\n")
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), tip)
        # A restored attempt still supports the original patch returning.
        self.write(self.unit, path, "published note\n")
        _ = self.git("gc", "--prune=now", cwd=self.unit)
        again = self.fast_track(path)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual((self.unit / path).read_text(), "before\n")
        prefix = "refs/fast-track/attempts/" + attempt.stem
        self.assertTrue(self.git("for-each-ref", "--format=%(refname)", prefix, cwd=self.unit))
        closed = self.close_restore(attempt)
        self.assertEqual(closed.returncode, 0, closed.stdout + closed.stderr)
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)", "refs/fast-track", cwd=self.unit), "")

    def test_safe_unrelated_attempt_keeps_its_index_worktree_and_restore_record(self) -> None:
        tip, attempt = self.interrupted_module_push()
        pending = self.command("--pending", "--unit", "alpha")
        self.assertEqual(pending.returncode, 0, pending.stdout + pending.stderr)
        index = self.git("write-tree", cwd=self.unit)
        content = (self.unit / "scripts/sample/item.py").read_bytes()
        self.write(self.unit, "scripts/sample/note.txt", "new note\n")
        result = self.fast_track("scripts/sample/note.txt")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(attempt.stem, result.stderr)
        self.assertEqual(self.git("write-tree", cwd=self.unit), index)
        self.assertEqual((self.unit / "scripts/sample/item.py").read_bytes(), content)
        self.assertFalse(self.attempt_state(attempt)["restored"])
        self.assertEqual(self.records()[0]["commit"], tip)
        saved = attempt.read_bytes()
        self.write(self.unit, "folder/file0.txt", "another fix\n")
        next_fix = self.fast_track("folder/file0.txt")
        self.assertEqual(next_fix.returncode, 0, next_fix.stdout + next_fix.stderr)
        self.assertEqual(attempt.read_bytes(), saved)
        self.assertEqual(self.git("write-tree", cwd=self.unit), index)
        self.assertEqual((self.unit / "scripts/sample/item.py").read_bytes(), content)


if __name__ == "__main__":
    _ = unittest.main()
