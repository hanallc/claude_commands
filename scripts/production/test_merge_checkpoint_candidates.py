"""Test candidate branch isolation with a private origin."""

from __future__ import annotations

from pathlib import Path
import subprocess
from unittest.mock import patch

from scripts.production import merge_checkpoint
from scripts.production.merge_checkpoint_test_support import MergeCheckpointFixture, STUB


class CandidateBranchTests(MergeCheckpointFixture):
    def test_new_run_keeps_the_stopped_merge_and_publishes_its_own_candidate(self) -> None:
        checkpoint = self.checkpoint()
        base = self.git("rev-parse", "production")
        with patch.object(merge_checkpoint, "publish_checkpoint", side_effect=OSError("fixture stopped before push")):
            result = self.run_checkpoint(checkpoint)
        self.assertEqual(result.process.returncode, 1, result.process.stdout)
        first = f"{merge_checkpoint.CANDIDATE_PREFIX}example-1"
        stopped = self.git("rev-parse", first)
        self.assertEqual(self.git("rev-parse", f"{first}^2"), checkpoint)
        self.assertEqual(self.git("rev-parse", "production"), base)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), base)

        self.write(self.checkout, "src/alpha.txt", "stopped run edit\n")
        result = self.run_checkpoint(checkpoint)
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        second = f"{merge_checkpoint.CANDIDATE_PREFIX}example-2"
        tip = self.git("rev-parse", second)
        self.assertEqual(self.git("branch", "--show-current"), "production")
        self.assertEqual(self.git("rev-parse", first), stopped)
        self.assertEqual(self.git("rev-parse", f"{second}^1"), base)
        self.assertEqual(self.git("rev-parse", "production"), tip)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), tip)
        self.assertEqual(self.git("for-each-ref", "refs/heads/candidate", cwd=self.origin), "")
        self.assertEqual((self.checkout / "src/alpha.txt").read_text(), "alpha change\n")

    def test_red_keeps_the_merge_commit_and_the_production_branch_tip(self) -> None:
        checkpoint = self.checkpoint()
        base = self.git("rev-parse", "production")
        self.executable(self.bin / "checkpoint-test", STUB + """
import subprocess
branch = subprocess.check_output(["git", "branch", "--show-current"], text=True).strip()
with (state / "tested-branches").open("a") as record:
    record.write(branch + "\\n")
if Path("src/alpha.txt").read_text() == "alpha change\\n":
    raise SystemExit(1)
""")
        result = self.run_checkpoint(checkpoint)
        self.assertEqual(result.process.returncode, 1, result.process.stdout + result.process.stderr)
        candidate = f"{merge_checkpoint.CANDIDATE_PREFIX}example-1"
        self.assertEqual(self.git("rev-parse", f"{candidate}^2"), checkpoint)
        self.assertEqual(self.git("branch", "--show-current"), candidate)
        branches = (self.state / "tested-branches").read_text().splitlines()
        self.assertTrue(branches)
        self.assertTrue(all(branch.startswith(merge_checkpoint.CANDIDATE_PREFIX) for branch in branches))
        self.assertEqual(self.git("rev-parse", "production"), base)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), base)

    def test_tracked_edits_on_the_merge_branch_hold_without_discard(self) -> None:
        checkpoint = self.checkpoint()
        self.write(self.checkout, "src/alpha.txt", "operator edit\n")
        result = self.run_checkpoint(checkpoint)
        self.assertEqual(result.process.returncode, 1)
        self.assertIn("merge: held", result.process.stdout)
        self.assertEqual(self.git("branch", "--show-current"), "production")
        self.assertEqual((self.checkout / "src/alpha.txt").read_text(), "operator edit\n")
        self.assertEqual(self.git("for-each-ref", "refs/heads/candidate"), "")

    def test_local_merge_branch_ahead_of_origin_holds_without_discard(self) -> None:
        checkpoint = self.checkpoint()
        _ = self.git("commit", "--allow-empty", "-m", "unpublished work")
        local = self.git("rev-parse", "production")
        published = self.git("rev-parse", "production", cwd=self.origin)
        result = self.run_checkpoint(checkpoint)
        self.assertEqual(result.process.returncode, 1)
        self.assertIn("merge: held", result.process.stdout)
        self.assertIn("ahead of or diverges", result.process.stdout)
        self.assertEqual(self.git("rev-parse", "production"), local)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), published)
        self.assertEqual(self.git("branch", "--show-current"), "production")

    def test_concurrent_origin_update_holds_and_preserves_the_candidate(self) -> None:
        checkpoint = self.checkpoint()
        base = self.git("rev-parse", "production")
        self.write(self.other, "src/beta.txt", "published beta change\n")
        _ = self.git("commit", "-am", "Update beta", cwd=self.other)
        remote = self.git("rev-parse", "HEAD", cwd=self.other)
        _ = self.git("push", "origin", "beta-branch", cwd=self.other)
        git = merge_checkpoint.git

        def move_origin_before_push(checkout: Path, *args: str) -> subprocess.CompletedProcess[str]:
            if args == ("push", "origin", "refs/heads/production"):
                _ = self.git("update-ref", "refs/heads/production", remote, base, cwd=self.origin)
            return git(checkout, *args)

        with patch.object(merge_checkpoint, "git", side_effect=move_origin_before_push):
            result = self.run_checkpoint(checkpoint)

        self.assertEqual(result.process.returncode, 1, result.process.stdout + result.process.stderr)
        self.assertIn("push: held", result.process.stdout)
        self.assertEqual(self.git("rev-parse", "production"), base)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), remote)
        candidate = f"{merge_checkpoint.CANDIDATE_PREFIX}example-1"
        self.assertEqual(self.git("rev-parse", f"{candidate}^2"), checkpoint)
        retry = self.run_checkpoint(checkpoint)
        self.assertEqual(retry.process.returncode, 0, retry.process.stdout + retry.process.stderr)
        self.assertEqual(self.git("rev-parse", "production^1"), remote)
