"""Exercise checkpoint merges against disposable repositories and command stubs."""

from __future__ import annotations

from scripts.agents import remote

import json
import os
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from typing import cast, final
from unittest import mock


from scripts.production.checkpoint_run_test_support import use_forked_publisher
from scripts.production.merge_checkpoint_test_support import STARTED, MergeCheckpointFixture, configure_test_environment

from scripts.production import merge_checkpoint
from scripts.production import staff
from scripts.production.production_doc import read_production


def setUpModule() -> None:
    configure_test_environment()
    use_forked_publisher()


@final
class MergeCheckpointTests(MergeCheckpointFixture):
    def test_recorded_checkpoints_keep_retired_units(self) -> None:
        checkpoint = self.checkpoint()
        _ = self.git("merge", "--no-ff", "-m", "Integrate completed work", "alpha-branch")
        _ = self.git("update-ref", "-d", "refs/remotes/origin/production")
        runs = self.root / "history/runs"
        runs.mkdir(parents=True, exist_ok=True)
        _ = (runs / "checkpoints.jsonl").write_text(json.dumps({
            "schema_version": 1, "event_type": "checkpoint", "working_dir": str(self.unit),
            "phase_id": "2", "checkpoint_commit": checkpoint,
        }) + "\n")
        record_path = self.root / "staff.json"
        _ = record_path.write_bytes(Path(self.env["STAFF_FILE"]).read_bytes())
        self.env["STAFF_FILE"] = str(record_path)
        with mock.patch.dict(os.environ, self.env):
            row = next(row for row in staff.snapshot().find(kind="unit") if row.name == "alpha")
            _ = staff.set_worktree(row.id, staff.RemovedWorktree(remote.local_machine(), self.unit), expected=row.worktree)
            found = merge_checkpoint.merged_checkpoints(read_production("example"))
        self.assertEqual(found, (merge_checkpoint.MergedCheckpoint("alpha", "2", checkpoint),))

    def test_recorded_checkpoints_use_one_git_history_walk(self) -> None:
        first = self.checkpoint()
        _ = self.git("merge", "--no-ff", "-m", "Integrate completed work", "alpha-branch")
        _ = self.git("push", "origin", "production")
        second = self.checkpoint(content="second change\n")
        _ = self.git("merge", "--no-ff", "-m", "Integrate more work", "alpha-branch")
        _ = self.git("merge", "--ff-only", "origin/production", cwd=self.other)
        self.write(self.other, "src/beta.txt", "Published beta change\n")
        _ = self.git("commit", "-am", "Beta checkpoint", cwd=self.other)
        published = self.git("rev-parse", "HEAD", cwd=self.other)
        _ = self.git("push", "origin", "HEAD:production", cwd=self.other)
        absent = self.checkpoint(content="not yet merged\n")
        checkpoints = ((self.unit, "1", first), (self.unit, "2", second),
                       (self.other, "2", published), (self.unit, "3", absent))
        runs = self.root / "history/runs"
        runs.mkdir(parents=True, exist_ok=True)
        _ = (runs / "checkpoints.jsonl").write_text("".join(json.dumps({
            "schema_version": 1, "event_type": "checkpoint", "working_dir": str(worktree),
            "phase_id": phase, "checkpoint_commit": commit,
        }) + "\n" for worktree, phase, commit in checkpoints))
        with mock.patch.dict(os.environ, self.env):
            production = read_production("example")
            with mock.patch.object(merge_checkpoint, "git", wraps=merge_checkpoint.git) as calls:
                found = merge_checkpoint.merged_checkpoints(production)
        self.assertEqual(found[:1], (merge_checkpoint.MergedCheckpoint("alpha", "1", first),))
        self.assertCountEqual(found[1:], (merge_checkpoint.MergedCheckpoint("alpha", "2", second),
                                          merge_checkpoint.MergedCheckpoint("beta", "2", published)))
        self.assertEqual([call.args[1] for call in calls.call_args_list], ["show-ref", "rev-list"])

    def test_recorded_checkpoints_include_publication_with_a_kept_showrunner_checkout(self) -> None:
        checkpoint = self.checkpoint()
        self.write(self.checkout, "operator.txt", "Keep local work\n")
        showrunner = self.showrunner_state()

        result = self.run_checkpoint(checkpoint).process

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("showrunner checkout: kept", result.stdout)
        self.assertEqual(self.showrunner_state(), showrunner)
        tip = self.git("rev-parse", "production", cwd=self.origin)
        self.assertEqual(self.git("rev-parse", f"{tip}^2"), checkpoint)
        with mock.patch.dict(os.environ, self.env):
            found = merge_checkpoint.merged_checkpoints(read_production("example"))
        self.assertEqual(found, (merge_checkpoint.MergedCheckpoint("alpha", "2", checkpoint),))

    def test_merge_evidence_finds_first_later_and_unmerged_checkpoints_with_few_git_calls(self) -> None:
        first = self.git("rev-list", "--max-parents=0", "HEAD").splitlines()[0]
        for number in range(16):
            _ = self.git("commit", "--allow-empty", "-m", f"Unlabeled integration {number}")
        later = self.git("rev-parse", "HEAD~4")
        missing = self.checkpoint(content="not on production\n")
        tip = self.git("rev-parse", "HEAD")
        with mock.patch.dict(os.environ, self.env):
            production = read_production("example")
            for checkpoint, expected in ((first, first), (later, later), (missing, tip)):
                with self.subTest(checkpoint=checkpoint), \
                     mock.patch.object(merge_checkpoint, "git", wraps=merge_checkpoint.git) as calls:
                    self.assertEqual(merge_checkpoint.merge_evidence(production, checkpoint), expected)
                    ancestry_calls = [call for call in calls.call_args_list if call.args[1] == "merge-base"]
                    self.assertLessEqual(len(ancestry_calls), 6)

    def test_a_repair_merge_adds_its_own_review_row_and_logs_both_merges(self) -> None:
        self.env["MERGE_CHECKPOINT_REVIEW_REGIME"] = str(Path(__file__).with_name("review_regime.py"))
        ledger = Path(self.env["HOME"]) / ".claude/data/review_regime.jsonl"
        code = self.checkpoint()
        first = self.run_checkpoint(code)
        self.assertEqual(first.process.returncode, 0, first.process.stderr + first.process.stdout)
        self.assertIn("record: ok — review ledger and production log updated\n", first.process.stdout)
        first_row = ledger.read_bytes()
        self.assertEqual(len(first_row.splitlines()), 1)
        first_merge = self.git("rev-parse", "HEAD")

        repair = self.checkpoint(content="alpha repaired\n", subject="repair alpha phase two")
        second = self.run_checkpoint(repair)
        self.assertEqual(second.process.returncode, 0, second.process.stderr + second.process.stdout)
        self.assertIn("record: ok — review ledger and production log updated\n", second.process.stdout)
        both_rows = ledger.read_bytes()
        self.assertTrue(both_rows.startswith(first_row))
        self.assertEqual([cast(dict[str, object], json.loads(line))["checkpoint"] for line in both_rows.splitlines()],
                         [code, repair])
        repair_merge = self.git("rev-parse", "HEAD")
        self.assertNotEqual(repair_merge, first_merge)
        lines = self.log.read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn(f"alpha phase 2 ({code}) merged as {first_merge}; ", lines[0])
        self.assertIn(f"alpha phase 2 ({repair}) merged as {repair_merge}; ", lines[1])

        repeated = self.run_checkpoint(repair)
        self.assertEqual(repeated.process.returncode, 0, repeated.process.stderr + repeated.process.stdout)
        self.assertIn("record: ok — checkpoint already recorded\n", repeated.process.stdout)
        self.assertEqual(self.log.read_text().splitlines(), lines)
        self.assertEqual(ledger.read_bytes(), both_rows)

    def assert_closing_scope(self, sha: str, kind: str, configured: str, plan: str, companion: str) -> None:
        args = merge_checkpoint.checkpoint_parser().parse_args([
            "--production", "example", "alpha", "2", sha, "--started", STARTED, "--" + kind,
        ])
        with mock.patch.dict(os.environ, self.env, clear=True):
            request = merge_checkpoint.request_from(args)
            self.assertEqual(request.unit.plan, Path(configured))
            self.assertEqual(merge_checkpoint.checkpoint_plan(request), Path(plan))
            paths = merge_checkpoint.changed_paths(request)
            output = StringIO()
            with redirect_stdout(output):
                owned = merge_checkpoint.scope(request, paths)
            self.assertCountEqual(owned, (plan, companion))
            self.assertIn("scope: ok — 2 changed paths", output.getvalue().splitlines())

    def test_shrink_merges_only_plan_and_next_items_after_code_checkpoint(self) -> None:
        published: dict[str, Path] = {}
        for configured_plan, closing_kind in (("docs/plans/alpha.md", "shrink"),
                                               ("docs/plans/new-alpha.md", "shrink"),
                                               ("standby", "shrink"),
                                               ("docs/plans/new-alpha.md", "as-built"),
                                               ("docs/as-built/beta.md", "as-built")):
            with self.subTest(configured_plan=configured_plan, closing_kind=closing_kind):
                if closing_kind in published:
                    self.restore_fixture(published[closing_kind])
                else:
                    self.restore_fixture(self.fixture_snapshot)
                    if closing_kind == "as-built":
                        _ = self.checkpoint("docs/plans/alpha.md", "plan before closing\n")
                    code = self.checkpoint()
                    first = self.run_checkpoint(code)
                    self.assertEqual(first.process.returncode, 0, first.process.stderr + first.process.stdout)
                    published[closing_kind] = self.save_fixture(closing_kind)
                self.write(self.unit, "docs/plans/alpha.md", "short as built\n")
                self.write(self.unit, "docs/plans/alpha-next.md", "next items\n")
                _ = self.git("add", "docs/plans/alpha.md", "docs/plans/alpha-next.md", cwd=self.unit)
                subject = "shrink(alpha): phase 2 — Alpha phase" if configured_plan != "docs/plans/alpha.md" else "shrink"
                if closing_kind == "as-built":
                    _ = self.git("rm", "-f", "docs/plans/alpha.md", cwd=self.unit)
                    as_built_plan = configured_plan if configured_plan.startswith("docs/as-built/") else "docs/as-built/alpha.md"
                    self.write(self.unit, as_built_plan, "as built\n")
                    _ = self.git("add", as_built_plan, cwd=self.unit)
                    subject = "docs(alpha): as-built"
                _ = self.git("commit", "-m", subject, cwd=self.unit)
                sha = self.git("rev-parse", "HEAD", cwd=self.unit)
                config = self.unit / ".unit.toml"
                _ = config.write_text(config.read_text().replace("docs/plans/alpha.md", configured_plan))
                if configured_plan == "docs/plans/new-alpha.md" and closing_kind == "shrink":
                    self.assert_closing_scope(sha, closing_kind, configured_plan, "docs/plans/alpha.md", "docs/plans/alpha-next.md")
                    self.assertEqual(len(self.events("review_regime.py")), 1)
                    self.assertIn("docs/plans/alpha-next.md", self.git("ls-tree", "-r", "--name-only", "HEAD", cwd=self.unit))
                    continue
                _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
                result = self.run_checkpoint(sha, "--" + closing_kind, review=False)
                self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
                self.assertIn("scope: ok —", result.process.stdout)
                self.assertEqual(len(self.events("review_regime.py")), 1)
                self.assertIn("docs/plans/alpha-next.md", self.git("ls-tree", "-r", "--name-only", "HEAD"))

    def test_as_built_of_a_crate_plan_scopes_the_plan_in_its_crate_folder(self) -> None:
        _ = self.checkpoint("docs/cargo-tile/alpha.md", "plan before closing\n")
        first = self.run_checkpoint(self.checkpoint())
        self.assertEqual(first.process.returncode, 0, first.process.stderr + first.process.stdout)
        published = self.save_fixture("crate")
        for configured_plan in ("docs/cargo-tile/other.md", "docs/cargo-tile/as-built/other.md"):
            with self.subTest(configured_plan=configured_plan):
                self.restore_fixture(published)
                _ = self.git("rm", "-q", "docs/cargo-tile/alpha.md", cwd=self.unit)
                self.write(self.unit, "docs/cargo-tile/as-built/alpha.md", "as built\n")
                _ = self.git("add", "docs/cargo-tile/as-built/alpha.md", cwd=self.unit)
                _ = self.git("commit", "-m", "docs(alpha): as-built", cwd=self.unit)
                sha = self.git("rev-parse", "HEAD", cwd=self.unit)
                config = self.unit / ".unit.toml"
                _ = config.write_text(config.read_text().replace("docs/plans/alpha.md", configured_plan))
                if configured_plan == "docs/cargo-tile/other.md":
                    self.assert_closing_scope(sha, "as-built", configured_plan, "docs/cargo-tile/alpha.md",
                                              "docs/cargo-tile/as-built/alpha.md")
                    continue
                _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
                result = self.run_checkpoint(sha, "--as-built", review=False)
                self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
                self.assertIn("scope: ok — 2 changed paths", result.process.stdout)

    def test_shrink_after_criss_cross_merge_scopes_only_its_doc(self) -> None:
        code = self.checkpoint()
        self.write(self.checkout, "src/beta.txt", "beta on the merge branch\n")
        _ = self.git("commit", "-am", "beta lands first")
        _ = self.git("push", "origin", "production")
        _ = self.git("merge", "--no-ff", "-m", "merge production", "production", cwd=self.unit)
        _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
        first = self.run_checkpoint(code)
        self.assertEqual(first.process.returncode, 0, first.process.stderr + first.process.stdout)
        shrink = self.checkpoint("docs/plans/alpha.md", "short as built\n", subject="shrink")
        bases = self.git("merge-base", "--all", "production", shrink).splitlines()
        self.assertEqual(len(bases), 2, bases)
        result = self.run_checkpoint(shrink, "--shrink", review=False)
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        self.assertIn("scope: ok — 1 changed paths", result.process.stdout)
    def test_as_built_holds_a_commit_that_changes_code(self) -> None:
        first = self.run_checkpoint(self.checkpoint())
        self.assertEqual(first.process.returncode, 0, first.process.stderr + first.process.stdout)
        result = self.run_checkpoint(self.as_built_commit("src/alpha.rs"), "--as-built", review=False)
        self.assertNotEqual(result.process.returncode, 0)
        self.assertIn("an as-built commit carries only docs", result.process.stdout)

        _ = self.git("reset", "--hard", "production", cwd=self.unit)
        _ = self.git("push", "--force", "origin", "alpha-branch", cwd=self.unit)
        self.assertEqual(self.git("ls-tree", "--name-only", "production", "--", "docs/plans/staff-copies.md"), "")
        for path, accepted in (("docs/as-built/staff-copies.md", True), ("docs/outside.md", False)):
            with self.subTest(plan="absent", path=path):
                sha = self.checkpoint(path, "closing documentation\n", subject="docs(staff-copies): as-built")
                result = self.run_checkpoint(sha, "--as-built", review=False)
                if accepted:
                    self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
                    self.assertIn("scope: ok — 1 changed paths", result.process.stdout)
                else:
                    self.assertNotEqual(result.process.returncode, 0)
                    self.assertIn("scope: held", result.process.stdout)
                    self.assertIn("allows only docs/as-built/*.md", result.process.stdout)
                    self.assertEqual(self.git("rev-parse", "HEAD"), result.before)

        with self.subTest(plan="added on unit branch", path="docs/notes.md"):
            _ = self.git("reset", "--hard", "production", cwd=self.unit)
            _ = self.git("push", "--force", "origin", "alpha-branch", cwd=self.unit)
            self.write(self.unit, "docs/plans/staff-copies.md", "completed plan\n")
            _ = self.git("add", "docs/plans/staff-copies.md", cwd=self.unit)
            sha = self.checkpoint("docs/notes.md", "closing notes\n", subject="docs(staff-copies): as-built")
            result = self.run_checkpoint(sha, "--as-built", review=False)
            self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
            self.assertIn("scope: ok — 2 changed paths", result.process.stdout)

    def test_reruns_report_their_own_code_and_shrink_merge_hashes(self) -> None:
        code = self.checkpoint()
        first = self.run_checkpoint(code)
        self.assertEqual(first.process.returncode, 0, first.process.stderr + first.process.stdout)
        code_merge = self.git("rev-parse", "HEAD")
        shrink = self.checkpoint("docs/plans/alpha.md", "short as built\n", subject="shrink")
        shrink_result = self.run_checkpoint(shrink, "--shrink", review=False, delivers=None)
        self.assertEqual(shrink_result.process.returncode, 0,
                         shrink_result.process.stderr + shrink_result.process.stdout)
        self.assertIn("\n\nPhase plan shrink.\n\n", self.git("log", "-1", "--format=%B"))
        shrink_merge = self.git("rev-parse", "HEAD")
        self.assertNotEqual(code_merge, shrink_merge)
        code_rerun = self.run_checkpoint(code)
        self.assertEqual(code_rerun.process.returncode, 0,
                         code_rerun.process.stderr + code_rerun.process.stdout)
        self.assertIn(f"send alpha: phase 2 published to production as {code_merge}, not on main;",
                      code_rerun.process.stdout)
        shrink_rerun = self.run_checkpoint(shrink, "--shrink", review=False, delivers=None)
        self.assertEqual(shrink_rerun.process.returncode, 0,
                         shrink_rerun.process.stderr + shrink_rerun.process.stdout)
        self.assertIn(f"send alpha: phase 2 published to production as {shrink_merge}, not on main;",
                      shrink_rerun.process.stdout)
    def test_shrink_holds_before_code_checkpoint(self) -> None:
        code = self.checkpoint()
        sha = self.checkpoint("docs/plans/alpha.md", "short as built\n")
        early = self.run_checkpoint(sha, "--shrink", review=False)
        self.assert_stopped_before_merge(early, "held", f"unmerged commit {code[:12]}: alpha work")

    def test_shrink_passes_after_code_merges_through_another_branch(self) -> None:
        code = self.checkpoint()
        _ = self.git("merge", "--ff-only", "alpha-branch", cwd=self.other)
        _ = self.git("merge", "--no-ff", "-m", "Integrate work through beta", "beta-branch")
        _ = self.git("push", "origin", "production")
        runs = self.root / "history/runs"
        runs.mkdir(parents=True, exist_ok=True)
        _ = (runs / "checkpoints.jsonl").write_text(json.dumps({
            "schema_version": 1, "event_type": "checkpoint", "working_dir": str(self.other),
            "phase_id": "2", "checkpoint_commit": code,
        }) + "\n")
        shrink = self.checkpoint("docs/plans/alpha.md", "short as built\n", subject="shrink")
        result = self.run_checkpoint(shrink, "--shrink", review=False)
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        self.assertIn("scope: ok — 1 changed paths", result.process.stdout)

    def test_shrink_passes_when_parent_is_merge_branch_tip_without_a_checkpoint_event(self) -> None:
        code = self.checkpoint()
        _ = self.git("merge", "--ff-only", "alpha-branch")
        _ = self.git("push", "origin", "production")
        self.assertEqual(self.git("rev-parse", "HEAD"), code)
        shrink = self.checkpoint("docs/plans/alpha.md", "short as built\n", subject="shrink")
        result = self.run_checkpoint(shrink, "--shrink", review=False)
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        self.assertIn("scope: ok — 1 changed paths", result.process.stdout)

    def test_shrink_publishes_without_the_staged_showrunner_file(self) -> None:
        code = self.checkpoint(content="actual code\n")
        self.assertEqual(self.run_checkpoint(code).process.returncode, 0)
        shrink = self.checkpoint("docs/plans/alpha.md", "short as built\n")
        staged_path = "unrelated.txt"
        self.write(self.checkout, staged_path, "staged\n")
        _ = self.git("add", staged_path)
        before = self.showrunner_state()

        result = self.run_checkpoint(shrink, "--shrink", review=False).process

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("scope: ok — 1 changed paths", result.stdout)
        self.assertIn("showrunner checkout: kept — the checkout has local changes", result.stdout)
        tip = self.git("rev-parse", "production", cwd=self.origin)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.gate_checkout), tip)
        self.assertEqual(self.git("rev-parse", f"{tip}^2", cwd=self.origin), shrink)
        self.assertEqual(self.git("ls-tree", "--name-only", tip, "--", staged_path, cwd=self.origin), "")
        self.assertEqual(self.showrunner_state(), before)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), staged_path)
        self.assertEqual((self.checkout / staged_path).read_text(), "staged\n")


if __name__ == "__main__":
    _ = unittest.main()
