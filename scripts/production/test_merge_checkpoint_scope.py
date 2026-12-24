"""Merge checkpoint tests for scope."""
from __future__ import annotations

from scripts.production import checkpoint_gate
from scripts.agents.remote import local_machine
from scripts.production.staff_test_support import unit_membership
from scripts.production import staff
from contextlib import redirect_stdout
from io import StringIO
import os
import shutil
import signal
import subprocess
import unittest
from unittest import mock
from pathlib import Path
from typing import final
from scripts.production import merge_checkpoint
from scripts.production import showrunners
from scripts.production.merge_checkpoint_test_support import DELIVERS, STARTED, STUB, TRIAL
from scripts.production.checkpoint_merge_test_support import CheckpointMergeFixture
from scripts.production.checkpoint_run_test_support import set_up_checkpoint_merge


def setUpModule() -> None:
    set_up_checkpoint_merge()


@final
class MergeCheckpointTests(CheckpointMergeFixture):
    def import_production_paths(self, *, review_rows: bool = True) -> Path:
        self.write(self.other, "outside/imported.txt", "other production\n")
        self.write(self.other, "outside/second.txt", "second imported path\n")
        _ = self.git("add", "outside", cwd=self.other)
        _ = self.git("commit", "-m", "checkpoint(other): imported paths\n\nChange-Review: none — internal check", cwd=self.other)
        _ = self.git("push", "origin", "HEAD:refs/heads/other-production", cwd=self.other)
        _ = self.git("merge", "--no-ff", "-m", "merge other production", "origin/other-production", cwd=self.unit)
        return self.other_production_doc(review_rows=review_rows)

    def other_production_doc(self, *, review_rows: bool = True) -> Path:
        checkout = self.root / "other-production"
        _ = self.git("worktree", "add", "-b", "other-production", str(checkout), "origin/other-production")
        doc = checkout / "production.md"
        lines = ["# Other production"]
        if review_rows:
            lines.append(f"- **Change review:** `{self.root / 'other-review.md'}`")
        _ = doc.write_text("\n".join(lines) + "\n")
        return doc

    def test_scope_leaves_out_another_productions_paths(self) -> None:
        for outcome in ("clean", "validation fails in imported file"):
            with self.subTest(outcome=outcome):
                shutil.rmtree(self.root)
                _ = shutil.copytree(self.fixture_snapshot, self.root)
                self.bind_fixture(self.root)
                doc = self.import_production_paths()
                sha = self.checkpoint(subject="checkpoint(alpha): own work\n\nChange-Review: none — internal check")
                if outcome != "clean":
                    self.push = "validate_and_push"
                    self.production_doc()
                    self.executable(self.bin / "validate_and_push.sh", STUB + """
print("=== STEP: taplo ===")
print("error: invalid TOML")
print("  ┌─ outside/imported.txt:2:5")
print("!!! VALIDATION FAILED at step: taplo !!!")
raise SystemExit(1)
""")
                with mock.patch.object(showrunners, "timer_docs", return_value={"other": doc}):
                    result = self.run_checkpoint(sha).process
                self.assertIn("scope: ok — 1 changed paths; 2 came from origin merge branches", result.stdout)
                if outcome == "clean":
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(self.git("rev-parse", "HEAD^2"), sha)
                    self.assertEqual((self.checkout / "outside/imported.txt").read_text(), "other production\n")
                else:
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("error: invalid TOML", result.stdout)
                    notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
                    self.assertEqual(notices, ["send alpha: the showrunner will inspect the failed command"])

    def test_scope_keeps_imported_path_changed_by_unit(self) -> None:
        doc = self.import_production_paths()
        sha = self.checkpoint("outside/imported.txt", "unit changed this\n")
        with mock.patch.object(showrunners, "timer_docs", return_value={"other": doc}):
            accepted = self.run_checkpoint(sha)
        self.assertEqual(accepted.process.returncode, 0, accepted.process.stdout + accepted.process.stderr)
        self.assertIn("scope: ok — 1 changed paths; 1 came from origin merge branches", accepted.process.stdout)
        self.assertEqual((self.checkout / "outside/imported.txt").read_text(), "unit changed this\n")

    def test_scope_keeps_deleted_plan_absent_at_an_origin_merge_base(self) -> None:
        doc = self.import_production_paths()
        with mock.patch.object(showrunners, "timer_docs", return_value={"other": doc}):
            code = self.run_checkpoint(self.checkpoint())
            self.assertEqual(code.process.returncode, 0, code.process.stdout + code.process.stderr)
            sha = self.as_built_commit()
            accepted = self.run_checkpoint(sha, "--as-built", review=False)
        self.assertEqual(accepted.process.returncode, 0, accepted.process.stdout + accepted.process.stderr)
        self.assertIn("scope: ok — 2 changed paths", accepted.process.stdout)
        self.assertIn("docs/plans/alpha.md", self.git(
            "diff", "--name-only", "--diff-filter=D", "HEAD^1", "HEAD").splitlines())

    def test_scope_leaves_out_own_origin_paths_not_in_local_merge_branch(self) -> None:
        self.write(self.other, "outside/own-production.txt", "already on own origin branch\n")
        _ = self.git("add", "outside/own-production.txt", cwd=self.other)
        _ = self.git("commit", "-m", "checkpoint(beta): own production work", cwd=self.other)
        _ = self.git("push", "origin", "HEAD:refs/heads/production", cwd=self.other)
        upstream = self.git("rev-parse", "production", cwd=self.origin)
        _ = self.git("merge", "--no-ff", "-m", "merge production", "origin/production", cwd=self.unit)
        sha = self.checkpoint()
        with mock.patch.object(showrunners, "timer_docs", return_value={}):
            accepted = self.run_checkpoint(sha)
        self.assertEqual(accepted.process.returncode, 0, accepted.process.stdout + accepted.process.stderr)
        self.assertIn("scope: ok — 1 changed paths", accepted.process.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD^1"), upstream)
        self.assertEqual(self.git("diff", "--name-only", "HEAD^1", "HEAD"), "src/alpha.txt")
        self.assertEqual((self.checkout / "outside/own-production.txt").read_text(), "already on own origin branch\n")

    def test_scope_leaves_out_paths_after_production_review_rows_are_added(self) -> None:
        doc = self.import_production_paths(review_rows=False)
        sha = self.checkpoint()
        with mock.patch.object(showrunners, "timer_docs", return_value={"other": doc}):
            _ = doc.write_text(doc.read_text() + f"- **Change review:** `{self.root / 'other-review.md'}`\n")
            accepted = self.run_checkpoint(sha)
        self.assertEqual(accepted.process.returncode, 0, accepted.process.stdout + accepted.process.stderr)
        self.assertIn("scope: ok — 1 changed paths; 2 came from origin merge branches", accepted.process.stdout)

    def test_same_checkpoint_rerun_skips_another_productions_reviewed_commits(self) -> None:
        from scripts.production import change_review

        self.write(self.other, "crates/alpha/imported.txt", "other production\n")
        _ = self.git("add", "crates/alpha/imported.txt", cwd=self.other)
        _ = self.git("commit", "-m", "checkpoint(other): already on another production", cwd=self.other,
                     fixture_trailer=False)
        foreign = self.git("rev-parse", "HEAD", cwd=self.other)
        _ = self.git("push", "origin", "HEAD:refs/heads/other-production", cwd=self.other)
        _ = self.git("fetch", "origin", cwd=self.unit)
        _ = self.git("merge", "--no-ff", "-m", "merge other production", "origin/other-production", cwd=self.unit)
        sha = self.checkpoint(subject="checkpoint(alpha): own work\n\nChange-Review: none — internal check")
        other_doc = self.other_production_doc()
        with mock.patch.object(showrunners, "timer_docs", return_value={}):
            held = self.run_checkpoint(sha)
        self.assert_stopped_before_merge(held, "held", "change review: held")
        self.assertIn(foreign[:change_review.SHORT], held.process.stdout)
        with mock.patch.object(showrunners, "timer_docs", return_value={"other": other_doc}):
            accepted = self.run_checkpoint(sha)
        self.assertEqual(accepted.process.returncode, 0, accepted.process.stdout + accepted.process.stderr)
        self.assertIn("change review: ok — 1 unit commit(s)", accepted.process.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD^2"), sha)

        for subject, count in (("checkpoint(alpha): final change", 1), ("queue(7): final change", 2)):
            with self.subTest(subject=subject):
                direct = subject == "queue(7): final change"
                draft = self.checkpoint(content=f"draft for {subject}\n", push=not direct,
                                        subject="fix(alpha): draft\n\nChange-Review: Draft change | Read | Draft result | image 012345abcdef")
                final = self.checkpoint(content=f"final for {subject}\n", push=not direct,
                                        subject=f"{subject}\n\nChange-Review: Final change | Read | Final result | image 012345abcdef")
                with mock.patch.object(showrunners, "timer_docs", return_value={"other": other_doc}):
                    if direct:
                        args = merge_checkpoint.checkpoint_parser().parse_args([
                            "--production", "example", "alpha", "2", final, "--started", STARTED,
                            "--review-trial", TRIAL, "--delivers", DELIVERS,
                        ])
                        output = StringIO()
                        with mock.patch.dict(os.environ, self.env, clear=True), redirect_stdout(output):
                            request = merge_checkpoint.request_from(args)
                            commits = merge_checkpoint.change_review_commits(request)
                        self.assertEqual([row.sha for row in change_review.review_commits(commits)], [final, draft])
                        self.assertIn(f"change review: ok — {count} unit commit(s)", output.getvalue())
                        continue
                    accepted = self.run_checkpoint(final)
                self.assertEqual(accepted.process.returncode, 0, accepted.process.stdout + accepted.process.stderr)
                self.assertIn(f"change review: ok — {count} unit commit(s)", accepted.process.stdout)

    def test_missing_hash_and_unpushed_checkpoint_stop_at_ancestry(self) -> None:
        missing = self.run_checkpoint("0" * 40)
        self.assert_stopped_before_merge(missing, "failed", "commit")
        self.assertIn("push", missing.process.stdout)
        sha = self.checkpoint(push=False)
        unpushed = self.run_checkpoint(sha)
        self.assert_stopped_before_merge(unpushed, "held", "origin")
        self.assertIn("push", unpushed.process.stdout)

        with self.subTest(checkpoint="stale unit clone"):
            clone = self.root / "stale-alpha"
            _ = self.git("clone", "--no-local", "-b", "alpha-branch", str(self.origin), str(clone))
            _ = shutil.copyfile(self.unit / ".unit.toml", clone / ".unit.toml")
            _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
            self.assertNotEqual(merge_checkpoint.git(clone, "cat-file", "-e", f"{sha}^{{commit}}").returncode, 0)
            self.assertEqual(self.git("rev-parse", "--verify", f"{sha}^{{commit}}"), sha)
            unit = unit_membership("example", "alpha")
            _ = staff.set_worktree(unit.id, staff.PresentWorktree(local_machine(), clone), expected=unit.worktree)
            landed = self.run_checkpoint(sha).process
            self.assertEqual(landed.returncode, 0, landed.stdout + landed.stderr)
            self.assertIn("is on origin/alpha-branch", landed.stdout)
            self.assertEqual(self.git("rev-parse", "production^2", cwd=self.origin), sha)

    def test_never_pushed_unit_branch_is_held_like_an_unpushed_checkpoint(self) -> None:
        sha = self.checkpoint(push=False)
        unpushed = self.run_checkpoint(sha)
        _ = self.git("push", "origin", "--delete", "alpha-branch", cwd=self.unit)
        never_pushed = self.run_checkpoint(sha)
        self.assert_stopped_before_merge(never_pushed, "held", "ancestry: held — commit is not on origin")
        self.assertIn("send alpha: push your branch to origin and resend the checkpoint",
                      never_pushed.process.stdout)
        self.assertEqual(never_pushed.process.stdout, unpushed.process.stdout)

    def test_promotion_keeps_the_unit_branch(self) -> None:
        _ = self.doc.write_text(self.doc.read_text() + f"\n- **Promote:** {self.promote}\n")
        sha = self.checkpoint()
        self.record_cleanup_branch("alpha-branch", tree=self.unit)
        result = self.run_checkpoint(sha).process
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git("merge-base", "--is-ancestor", sha, "main", cwd=self.origin), "")
        self.assertEqual(self.git("rev-parse", "refs/heads/alpha-branch"), sha)
        self.assertEqual(self.git("rev-parse", "refs/heads/alpha-branch", cwd=self.origin), sha)
        kept = [line for line in result.stdout.splitlines() if line.startswith("branch: kept")]
        self.assertEqual(kept, ["branch: kept — alpha-branch: alpha uses this unit branch"])

    def test_red_gate_uses_the_unpushed_tip_and_checks_the_base_after_rollback(self) -> None:
        self.production_doc(merge_tests_line="- **Merge tests:** `env HERDR_BIN=/nonexistent/herdr "
                            + "python3 scripts/production/gate.py --checkout . --tests-only`")
        self.env["BUILDLOG_UNIT"] = "fixture-merge-unit"
        original_tip = self.git("rev-parse", "HEAD")
        showrunner = self.showrunner_state()
        main = self.push_main_change("src/main.txt", "new on main\n")
        checkpoint = self.checkpoint()
        tested: list[str] = []

        def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(options["cwd"], self.gate_checkout)
            self.assertEqual(self.showrunner_state(), showrunner)
            self.assertNotIn("env", options)
            self.assertEqual(os.environ["BUILDLOG_UNIT"], "fixture-merge-unit")
            self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), original_tip)
            tip = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
            self.assertEqual(command[2:17], [
                "run", "--repo", str(self.gate_checkout), "--commit", tip, "--merge-test",
                "env", "HERDR_BIN=/nonexistent/herdr", f"{checkpoint_gate.MAIN_GATE_ENV}=1", "--",
                "python3", "scripts/production/gate.py", "--checkout", "{tree}", "--tests-only",
            ])
            _ = self.git("merge-base", "--is-ancestor", main, tip)
            tested.append(tip)
            if len(tested) < 3:
                _ = self.git("merge-base", "--is-ancestor", checkpoint, tip)
                self.assertEqual(command[17:], [])
                return subprocess.CompletedProcess(command, 1, "--- lib/test_fixture.py exit=1 ---\n", "")
            self.assertEqual(command[17:], ["--module", "lib/test_fixture.py"])
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch.object(checkpoint_gate, "subprocess", mock.Mock(run=run)):
            result = self.run_checkpoint(checkpoint).process
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(len(tested), 3)
        self.assertEqual(tested[0], tested[1])
        self.assertNotEqual(tested[0], tested[2])
        self.assertEqual(self.showrunner_state(), showrunner)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), original_tip)
        self.assertIn("red: failed", result.stdout)

    def test_git_push_uses_the_tested_tip_when_the_branch_moves_during_publication(self) -> None:
        self.production_doc(merge_tests_line="- **Merge tests:** `python3 scripts/production/gate.py "
                            + "--checkout . --tests-only`")
        checkpoint = self.checkpoint()
        tested: list[str] = []
        untested: list[str] = []
        original_git = merge_checkpoint.git

        def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            tested.append(command[command.index("--commit") + 1])
            return subprocess.CompletedProcess(command, 0, "", "")

        def git(checkout: Path, *args: str,
                environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            if args[:2] == ("push", "origin") and args[-1].endswith(":refs/heads/production"):
                self.assertEqual(checkout, self.gate_checkout)
                _ = self.git("commit", "--allow-empty", "-m", "Commit after testing", cwd=checkout)
                untested.append(self.git("rev-parse", "HEAD", cwd=checkout))
            return original_git(checkout, *args, environment=environment)

        with (mock.patch.object(checkpoint_gate, "subprocess", mock.Mock(run=run)),
              mock.patch.object(merge_checkpoint, "git", side_effect=git)):
            result = self.run_checkpoint(checkpoint).process
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        tip, = tested
        later, = untested
        self.assertNotEqual(tip, later)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), tip)
        self.assertEqual(self.git("rev-parse", "HEAD"), tip)
        self.assertEqual(self.git("rev-parse", f"{later}^"), tip)

    def test_base_check_keeps_an_operator_commit_when_the_gate_finishes(self) -> None:
        self.production_doc(merge_tests_line="- **Merge tests:** `python3 scripts/production/gate.py "
                            + "--checkout . --tests-only`")
        main = self.push_main_change("src/main.txt", "new on main\n")
        checkpoint = self.checkpoint()
        tested: list[str] = []
        operator: list[str] = []

        def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            tip = command[command.index("--commit") + 1]
            tested.append(tip)
            if "--module" in command:
                _ = self.git("merge-base", "--is-ancestor", main, tip)
                _ = self.git("commit", "--allow-empty", "-m", "Operator commit during base check")
                operator.append(self.git("rev-parse", "HEAD"))
                return subprocess.CompletedProcess(command, 0, "", "")
            return subprocess.CompletedProcess(command, 1, "--- lib/test_fixture.py exit=1 ---\n", "")

        with mock.patch.object(checkpoint_gate, "subprocess", mock.Mock(run=run)):
            result = self.run_checkpoint(checkpoint)
        self.assertEqual(result.process.returncode, 1, result.process.stdout + result.process.stderr)
        self.assertEqual(len(tested), 3)
        self.assertEqual(self.git("rev-parse", "HEAD"), operator[0])
        self.assertEqual(self.git("rev-parse", "HEAD^"), result.before)
        self.assertEqual(self.git("log", "-1", "--format=%s"), "Operator commit during base check")
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), result.before)

    def assert_moved_merge_tip_cancels_publication(self, *, move_during_retest: bool, retest_status: int = 0,
                                                    push: str = "git") -> None:
        self.push = push
        self.production_doc(merge_tests_line="- **Merge tests:** `python3 scripts/production/gate.py "
                            + "--checkout . --tests-only`")
        checkpoint = self.checkpoint()
        original_main = self.git("rev-parse", "main", cwd=self.origin)
        new_main = self.push_main_change("main-retest.txt", "new main\n")
        _ = self.git("update-ref", "refs/heads/main", original_main, cwd=self.origin)
        tested: list[str] = []

        def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(options["cwd"], self.gate_checkout)
            tip = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
            self.assertIn(tip, command)
            tested.append(tip)
            if move_during_retest and len(tested) == 1:
                _ = self.git("update-ref", "refs/heads/main", new_main, cwd=self.origin)
            else:
                _ = self.git("commit", "--allow-empty", "-m", "Operator commit during tests",
                             cwd=self.gate_checkout)
                return subprocess.CompletedProcess(command, retest_status, "", "")
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch.object(checkpoint_gate, "subprocess", mock.Mock(run=run)):
            result = self.run_checkpoint(checkpoint)
        self.assertEqual(result.process.returncode, 77, result.process.stdout + result.process.stderr)
        self.assertIn("publication cancelled because the tree changed", result.process.stdout)
        self.assertEqual(len(tested), 2 if move_during_retest else 1)
        self.assertEqual(self.git("rev-parse", "HEAD^", cwd=self.gate_checkout), tested[-1])
        self.assertEqual(self.git("log", "-1", "--format=%s", cwd=self.gate_checkout),
                         "Operator commit during tests")
        self.assertEqual(self.git("rev-parse", "HEAD"), result.before)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), result.before)
        self.assertEqual(self.events("validate_and_push.sh") + self.events("push_direct.sh"), [])

    def test_copied_gate_cancels_publication_when_the_merge_tip_moves(self) -> None:
        self.assert_moved_merge_tip_cancels_publication(move_during_retest=False)

    def test_validated_push_cancels_publication_when_the_merge_tip_moves(self) -> None:
        self.assert_moved_merge_tip_cancels_publication(move_during_retest=False, push="validate_and_push")

    def test_copied_gate_cancels_publication_when_the_retested_tip_moves(self) -> None:
        self.assert_moved_merge_tip_cancels_publication(move_during_retest=True)

    def test_blocked_retest_keeps_an_operator_commit(self) -> None:
        self.assert_moved_merge_tip_cancels_publication(move_during_retest=True,
                                                       retest_status=os.EX_TEMPFAIL)

    def test_sigterm_interrupts_the_main_retest_before_publication(self) -> None:
        self.production_doc(merge_tests_line="- **Merge tests:** `python3 scripts/production/gate.py "
                            + "--checkout . --tests-only`")
        checkpoint = self.checkpoint()
        original_main = self.git("rev-parse", "main", cwd=self.origin)
        new_main = self.push_main_change("main-retest.txt", "new main\n")
        _ = self.git("update-ref", "refs/heads/main", original_main, cwd=self.origin)
        showrunner = self.showrunner_state()
        published = self.git("rev-parse", "production", cwd=self.origin)
        tested: list[str] = []

        def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            tested.append(command[command.index("--commit") + 1])
            if len(tested) == 1:
                _ = self.git("update-ref", "refs/heads/main", new_main, cwd=self.origin)
                return subprocess.CompletedProcess(command, 0, "", "")
            handler = signal.getsignal(signal.SIGTERM)
            if not callable(handler):
                self.fail("the checkpoint has no stop handler")
            handler(signal.SIGTERM, None)
            self.fail("the retest continued after SIGTERM")

        with mock.patch.object(checkpoint_gate, "subprocess", mock.Mock(run=run)):
            result = self.run_checkpoint(checkpoint).process
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("merge: stopped", result.stdout)
        self.assertEqual(len(tested), 2)
        self.assertNotEqual(tested[0], tested[1])
        self.assertEqual(self.showrunner_state(), showrunner)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), published)


if __name__ == "__main__":
    _ = unittest.main()
