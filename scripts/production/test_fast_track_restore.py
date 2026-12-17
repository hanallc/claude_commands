"""Run fast-track commands against private Git origins and checked tool replies."""
from __future__ import annotations

from typing import final
import errno
import os
import subprocess
import unittest

from scripts.direct.wait_for_test_state import wait_until
from scripts.lib.test_hang_guard import LauncherHangGuard, TEST_HANG_GUARD_SECS
from scripts.production.checkpoint_run_test_support import FastTrackFixture, INTERRUPTED_GIT, MODULE, fixture_cli


@final
class FastTrackTests(FastTrackFixture):
    def test_identical_patches_from_two_units_keep_separate_recovery_records(self) -> None:
        self.change_module()
        self.interrupt_git("after-push")
        ready = self.control / "beta-committed"
        release = self.control / "beta-release"
        os.mkfifo(release)
        # B is a separate CLI process, so its commit pause needs the shim on its PATH.
        pause_bin = self.control / "pause-bin"
        pause_bin.mkdir()
        self.executable(pause_bin / "git", INTERRUPTED_GIT)
        environment = {**self.env, "FAST_TRACK_PAUSE_COMMIT": str(ready),
                       "FAST_TRACK_COMMIT_RELEASE": str(release),
                       "PATH": str(pause_bin) + os.pathsep + self.env["PATH"]}
        with subprocess.Popen(fixture_cli("--unit", "beta",
                               "--production", self.production_name, "--why", "List 1: repair the sample",
                               "scripts/sample/item.py"), cwd=self.unit, env=environment,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as beta:
            try:
                wait_until(lambda: ready.exists() or beta.poll() is not None, self.control)
                if not ready.exists():
                    stdout, stderr = beta.communicate(timeout=TEST_HANG_GUARD_SECS)
                    self.fail(f"B exited before it prepared its candidate.\n{stdout}{stderr}")
                stopped = self.fast_track()
                self.assertEqual(stopped.returncode, -9, stopped.stdout + stopped.stderr)
                tip = self.git("rev-parse", "refs/heads/main", cwd=self.origin)
                self.assertEqual(self.records(), [])
                with LauncherHangGuard("release prepared candidate").protect():
                    with release.open("w") as output:
                        _ = output.write("continue\n")
                stdout, stderr = beta.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(beta.returncode, 2, stdout + stderr)
            finally:
                try:
                    with os.fdopen(os.open(release, os.O_WRONLY | os.O_NONBLOCK), "w") as output:
                        _ = output.write("continue\n")
                except OSError as error:
                    if error.errno != errno.ENXIO:
                        raise
                if beta.poll() is None:
                    beta.kill()
                    _ = beta.communicate(timeout=TEST_HANG_GUARD_SECS)
        retry = self.fast_track()
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertIn("already on main", retry.stdout)
        row, = self.records()
        self.assertEqual((row["unit"], row["commit"]), ("alpha", tip))
        self.assertEqual((self.unit / "scripts/sample/item.py").read_text(), MODULE)

    def test_pending_finds_a_pushed_fix_without_a_fast_track_rerun(self) -> None:
        self.enable_promotion()
        self.change_module()
        self.interrupt_git("after-push")
        stopped = self.fast_track()
        self.assertEqual(stopped.returncode, -9, stopped.stdout + stopped.stderr)
        tip = self.git("rev-parse", "refs/heads/main", cwd=self.origin)
        self.assertEqual(self.records(), [])
        # Review discovery must not need a safe restore or a successful promotion.
        self.write(self.unit, "scripts/sample/item.py", "later local edit\n")
        pending = self.command("--pending", "--unit", "alpha")
        self.assertEqual(pending.returncode, 0, pending.stdout + pending.stderr)
        self.assertIn(tip, pending.stdout)
        self.assertIn('VALUE = "after"', pending.stdout)
        row, = self.records()
        self.assertEqual((row["commit"], row["review"]), (tip, "pending"))
        self.assertEqual((self.unit / "scripts/sample/item.py").read_text(), "later local edit\n")
        again = self.command("--pending", "--unit", "alpha")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.records(), [row])

    def test_merged_interrupted_push_closes_restore_before_an_unrelated_fix(self) -> None:
        tip, attempt = self.integrate_interrupted_push()
        self.write(self.unit, "scripts/sample/note.txt", "new note\n")
        result = self.fast_track("scripts/sample/note.txt")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.attempt_state(attempt)["restore_closed"], "ancestry")
        self.assertTrue(self.attempt_state(attempt)["restored"])
        self.assertEqual(self.git("merge-base", "--is-ancestor", tip, "refs/heads/main", cwd=self.origin), "")
        self.assertEqual(self.git("show", "main:scripts/sample/note.txt", cwd=self.origin), "new note")

    def test_new_edit_after_integrating_a_push_is_published_instead_of_reported_recovered(self) -> None:
        tip, attempt = self.integrate_interrupted_push()
        later = (self.unit / "scripts/sample/item.py").read_text() + "# another fix\n"
        self.write(self.unit, "scripts/sample/item.py", later)
        result = self.fast_track()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("already on main", result.stdout)
        self.assertNotEqual(self.git("rev-parse", "main", cwd=self.origin), tip)
        self.assertEqual(self.git("show", "main:scripts/sample/item.py", cwd=self.origin), later.strip())
        self.assertEqual(self.attempt_state(attempt)["restore_closed"], "ancestry")

    def test_unrelated_stuck_restore_does_not_block_a_new_fix(self) -> None:
        self.enable_promotion()
        self.assert_unrelated_attempt_does_not_block(missing_production=False)

    def test_unrelated_missing_production_does_not_block_a_new_fix(self) -> None:
        self.assert_unrelated_attempt_does_not_block(missing_production=True)

    def test_overlapping_unsafe_restore_names_an_idempotent_close_that_preserves_edits(self) -> None:
        tip, attempt = self.interrupted_module_push()
        later = (self.unit / "scripts/sample/item.py").read_text() + "# later edit\n"
        self.write(self.unit, "scripts/sample/item.py", later)
        _ = self.git("add", "scripts/sample/item.py", cwd=self.unit)
        index = self.git("write-tree", cwd=self.unit)
        # The directory selection overlaps the recorded file selection.
        refused = self.fast_track("scripts/sample")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn(f"--close-restore {attempt.stem}", refused.stderr)
        self.assertIn("kept worktree edits", refused.stderr)
        closed = self.close_restore(attempt)
        self.assertEqual(closed.returncode, 0, closed.stdout + closed.stderr)
        self.assertEqual((self.unit / "scripts/sample/item.py").read_text(), later)
        self.assertEqual(self.git("write-tree", cwd=self.unit), index)
        self.assertEqual(self.attempt_state(attempt)["restore_closed"], "explicit")
        self.assertEqual(self.attempt_state(attempt)["publication"], "published")
        self.assertEqual(self.records()[0]["review"], "pending")
        saved = attempt.read_bytes()
        again = self.close_restore(attempt)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(attempt.read_bytes(), saved)
        result = self.fast_track()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotEqual(self.git("rev-parse", "main", cwd=self.origin), tip)
        self.assertEqual(self.git("show", "main:scripts/sample/item.py", cwd=self.origin), later.strip())

    def test_explicit_restore_close_survives_a_repeat_with_the_original_patch(self) -> None:
        tip, attempt = self.interrupted_module_push()
        later = MODULE.replace('VALUE = "before"', 'VALUE = "later"')
        self.write(self.unit, "scripts/sample/item.py", later)
        _ = self.git("add", "scripts/sample/item.py", cwd=self.unit)
        self.change_module()
        index = self.git("write-tree", cwd=self.unit)
        closed = self.close_restore(attempt)
        self.assertEqual(closed.returncode, 0, closed.stderr)
        # This has exactly the recorded patch digest, but closure forbids cleanup.
        result = self.fast_track()
        self.assertNotIn("kept worktree edits", result.stderr)
        self.assertEqual(self.attempt_state(attempt)["restore_closed"], "explicit")
        self.assertEqual(self.git("write-tree", cwd=self.unit), index)
        self.assertIn('VALUE = "after"', (self.unit / "scripts/sample/item.py").read_text())
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), tip)

    def test_partial_overlap_validates_the_other_files_in_the_original_attempt(self) -> None:
        self.change_module()
        self.write(self.unit, "scripts/sample/note.txt", "after\n")
        tip, attempt = self.interrupted_push("scripts/sample/item.py", "scripts/sample/note.txt")
        self.write(self.unit, "scripts/sample/note.txt", "later note\n")
        result = self.fast_track("scripts/sample/item.py")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("scripts/sample/note.txt changed", result.stderr)
        self.assertIn(f"--close-restore {attempt.stem}", result.stderr)
        self.assertEqual((self.unit / "scripts/sample/note.txt").read_text(), "later note\n")
        self.assertIn('VALUE = "after"', (self.unit / "scripts/sample/item.py").read_text())
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), tip)


if __name__ == "__main__":
    _ = unittest.main()
