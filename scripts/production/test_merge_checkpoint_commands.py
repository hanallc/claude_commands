"""Merge checkpoint tests for commands."""
from __future__ import annotations

from scripts.production import checkpoint_gate
import json
import os
import shutil
import subprocess
import sys
import unittest
from unittest import mock
from pathlib import Path
from typing import cast, final
from scripts.aws_target.daily_limit import (
    COUNTED_IN_DAILY_LIMIT, OUTSIDE_DAILY_LIMIT_FLAG, OutsideDailyLimit, command_daily_limit,
)
from scripts.production import merge_checkpoint
from scripts.lib import scratch
from scripts.production.merge_checkpoint_test_support import REAL_MERGE_TESTS, STARTED, TRIAL, STUB
from scripts.production.checkpoint_merge_test_support import CheckpointMergeFixture
from scripts.production.checkpoint_run_test_support import set_up_checkpoint_merge


def setUpModule() -> None:
    set_up_checkpoint_merge()


@final
class MergeCheckpointTests(CheckpointMergeFixture):
    def test_promotion_keeps_branches_without_a_proved_source(self) -> None:
        _ = self.doc.write_text(self.doc.read_text() + f"\n- **Promote:** {self.promote}\n")
        sha = self.checkpoint(push=False)
        _ = self.git("branch", "archive", sha)
        _ = self.git("push", "origin", "archive")
        for retry in (False, True):
            with self.subTest(retry=retry):
                if retry:
                    self.record_cleanup_branch("archive")
                result = self.run_checkpoint(sha).process
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual([line for line in result.stdout.splitlines() if line.startswith("branch:")],
                                 ["branch: kept — the submitted work branch is unknown"])
                for folder in (self.checkout, self.origin):
                    self.assertEqual(self.git("rev-parse", "refs/heads/archive", cwd=folder), sha)

    def test_checkpoint_on_no_origin_branch_checks_all_heads_and_still_holds(self) -> None:
        sha = self.checkpoint(push=False)
        # Keep stale tracking refs without accepting them as origin evidence.
        _ = self.git("push", "origin", f"{sha}:refs/heads/alpha-phase", cwd=self.unit)
        _ = self.git("update-ref", "refs/remotes/origin/alpha-phase", sha)
        _ = self.git("update-ref", "-d", "refs/heads/alpha-phase", cwd=self.origin)
        retained = self.git("rev-parse", "HEAD")
        _ = self.git("push", "origin", "HEAD:refs/heads/sdlc")
        sibling = self.root / "sibling"
        _ = self.git("worktree", "add", "--detach", str(sibling), "HEAD")
        _ = self.git("config", "uploadpack.hideRefs", "refs/heads/sdlc", cwd=self.origin)
        _ = self.git("config", "fetch.prune", "true")
        with mock.patch.object(merge_checkpoint, "git", wraps=merge_checkpoint.git) as commands:
            result = self.run_checkpoint(sha)
        self.assert_stopped_before_merge(result, "held", "ancestry: held — commit is not on origin")
        self.assertIn("send alpha: push your branch to origin and resend the checkpoint", result.process.stdout)
        for checkout in (self.checkout, sibling):
            self.assertEqual(self.git("rev-parse", "refs/remotes/origin/sdlc", cwd=checkout), retained)
        self.assertEqual(self.git("rev-parse", "refs/heads/sdlc", cwd=self.origin), retained)
        self.assertEqual(self.git("rev-parse", "refs/remotes/origin/alpha-phase"), sha)
        commands.assert_any_call(self.gate_checkout, "fetch", "--no-prune", "--porcelain", "--verbose", "origin",
                                 "+refs/heads/*:refs/remotes/origin/*")

    def test_second_origin_branch_is_accepted_when_the_unit_branch_was_deleted(self) -> None:
        for tracking_ref in ("missing", "behind"):
            with self.subTest(tracking_ref=tracking_ref):
                shutil.rmtree(self.root)
                _ = shutil.copytree(self.fixture_snapshot, self.root)
                self.bind_fixture(self.root)
                before = self.git("rev-parse", "HEAD")
                sha = self.checkpoint(push=False)
                _ = self.git("push", "origin", "HEAD:refs/heads/alpha-phase", cwd=self.unit)
                _ = self.git("push", "origin", "--delete", "alpha-branch", cwd=self.unit)
                if tracking_ref == "behind":
                    _ = self.git("update-ref", "refs/remotes/origin/alpha-phase", before)
                    self.assertEqual(self.git("merge-base", "--is-ancestor", before, sha, cwd=self.unit), "")
                    self.assertNotEqual(before, sha)
                result = self.run_checkpoint(sha)
                self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
                self.assertIn("is on origin/alpha-phase", result.process.stdout)
                self.assertEqual(self.git("rev-parse", "HEAD^2"), sha)

    def test_unit_branch_on_origin_uses_the_fast_path(self) -> None:
        sha = self.checkpoint()
        with mock.patch.object(merge_checkpoint, "git", wraps=merge_checkpoint.git) as commands:
            result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertIn("is on origin/alpha-branch", result.process.stdout)
        self.assertFalse(any(call.args[1:3] == ("fetch", "--prune") for call in commands.call_args_list))

    def test_unreachable_origin_fails_before_the_gate_merges(self) -> None:
        sha = self.checkpoint()
        _ = self.git("remote", "set-url", "origin", str(self.root / "absent.git"))
        showrunner = self.showrunner_state()
        result = self.run_checkpoint(sha)
        self.assert_stopped_before_merge(result, "failed", "gate checkout: failed")
        self.assertIn("absent.git", result.process.stdout)
        self.assertEqual(self.showrunner_state(), showrunner)
        self.assertIn("send alpha: the showrunner will inspect the failed command", result.process.stdout)

    def test_a_code_checkpoint_keeps_its_phases_scratch_folders(self) -> None:
        plan = self.root / "scratch-plan.md"
        _ = plan.write_text("### Phase 2 — Checkpoint\n\n### Phase 3 — Later work\n")
        with mock.patch.dict(os.environ, self.env), mock.patch.object(scratch, "registered_plan", return_value=plan):
            done = [scratch.new("phase:alpha/2", word) for word in ("gate", "copy")]
            later = scratch.new("phase:alpha/3")
        result = self.run_checkpoint(self.checkpoint())
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        for path in done:
            self.assertIn(f"kept for a manual removal list: {path} (scratch, task phase:alpha/2 ended)", result.process.stderr)
            self.assertTrue(path.is_dir())
        self.assertTrue(later.is_dir())

    def test_a_code_checkpoint_reports_retained_scratch_folders(self) -> None:
        plan = self.root / "scratch-plan.md"
        _ = plan.write_text("### Phase 2 — Checkpoint\n")
        with mock.patch.dict(os.environ, self.env), mock.patch.object(scratch, "registered_plan", return_value=plan):
            folder = scratch.new("phase:alpha/2", "unsaved")
        _ = self.git("init", "-q", str(folder))
        _ = (folder / "work").write_text("keep this work")
        result = self.run_checkpoint(self.checkpoint())
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        self.assertIn(f"kept for a manual removal list: {folder} (scratch, task phase:alpha/2 ended)", result.process.stderr)
        self.assertEqual((folder / "work").read_text(), "keep this work")

    def test_real_merge_tests_run_only_the_two_commands_before_commentary(self) -> None:
        self.production_doc(merge_tests_line=REAL_MERGE_TESTS)
        self.env["CLAUDE_PYTHON"] = sys.executable
        for name in ("python3", "basedpyright"):
            self.executable(self.bin / name, STUB)
        sha = self.checkpoint()
        result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        self.assertEqual(self.events("python3"), [
            ["-m", "unittest", "discover", "-s", "scripts/buildlog", "-p", "test_*.py"],
        ])
        self.assertEqual(self.events("style_sync.py"), [
            ["notify", "--repo-dir", str(self.checkout),
             "--branch", "production", "--tip", self.git("rev-parse", "HEAD")],
        ])
        self.assertEqual(self.events("basedpyright"), [["scripts/buildlog"]])
        self.assertEqual(self.events("0"), [])
        all_args = [arg for event in (self.events("python3") + self.events("basedpyright")) for arg in event]
        self.assertFalse(any(".venv" in arg for arg in all_args))
        self.assertIn("test: ok", result.process.stdout)

    def test_a_markdown_path_that_a_test_names_keeps_the_tests(self) -> None:
        self.production_doc()
        first = self.run_checkpoint(self.checkpoint("scripts/test_words.py", 'WORDS = "docs/words.md"\n'))
        self.assertEqual(first.process.returncode, 0, first.process.stdout + first.process.stderr)
        checkpoint = self.checkpoint("docs/words.md", "# Words\n")

        result = self.run_checkpoint(checkpoint)

        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertNotIn("test: skipped — docs-only", result.process.stdout)

    def test_markdown_outside_docs_keeps_the_tests(self) -> None:
        self.production_doc()
        checkpoint = self.checkpoint("commands/alpha.md", "# Command\n")

        result = self.run_checkpoint(checkpoint)

        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertNotIn("test: skipped — docs-only", result.process.stdout)

    def test_docs_only_checkpoint_pushes_and_promotes_without_tests(self) -> None:
        self.promotions = str(self.promote)
        self.production_doc(merge_tests_line="- **Merge tests:** `missing-checkpoint-gate`")
        _ = self.checkpoint("docs/plans/alpha.md", "# Plan\n")
        _ = self.checkpoint("docs/as-built/alpha.md", "# As built\n")
        checkpoint = self.checkpoint("docs/accounts.md", "# Accounts\n")
        main = self.push_main_change("scripts/main.py", "VALUE = 1\n")

        result = self.run_checkpoint(checkpoint)

        output = result.process.stdout
        self.assertEqual(result.process.returncode, 0, output + result.process.stderr)
        self.assertEqual(output.count("test: skipped — docs-only (3 Markdown files)"), 1)
        self.assertEqual(self.events("checkpoint-test"), [])
        self.assertEqual(self.events("verify.sh"), [])
        self.assertIn("tests skipped for docs-only checkpoint", self.log.read_text())
        tip = self.git("rev-parse", "production", cwd=self.origin)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tip)
        self.assertEqual(self.git("merge-base", checkpoint, tip), checkpoint)
        self.assertEqual(self.git("merge-base", main, tip), main)

        readme = "crates/alpha/README.md"
        commit = self.checkpoint(readme, "# Alpha\n")
        for commands in ((), (checkpoint_gate.CHANGED_CRATES_AND_DEPENDENTS,)):
            row = cast(merge_checkpoint.MergeRequest, mock.Mock(
                production=mock.Mock(checkout=self.checkout), kind=merge_checkpoint.CodeCheckpoint(),
                commit=commit, merge_tests=commands))
            selection = merge_checkpoint.checkpoint_test_selection(((row, f"{commit}^"),))
            self.assertEqual(selection, (frozenset(), (row,)) if commands else (frozenset({readme}), ()))

    def test_markdown_outside_plan_and_as_built_folders_runs_merge_tests(self) -> None:
        _ = self.checkpoint("docs/plans/alpha.md", "# Plan\n")
        checkpoint = self.checkpoint("CLAUDE.md", "# Instructions\n")

        result = self.run_checkpoint(checkpoint)

        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertEqual(self.events("checkpoint-test"), [[]])
        self.assertNotIn("test: skipped", result.process.stdout)

    def test_docs_only_handoff_pushes_with_a_missing_merge_test_program(self) -> None:
        self.production_doc(merge_tests_line="- **Merge tests:** `missing-checkpoint-gate`")
        _ = self.child_production()
        checkpoint = self.checkpoint("docs/accounts.md", "# Accounts\n")

        result = self.run_handoff(checkpoint)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("test: skipped — docs-only (1 Markdown file)", result.stdout)
        self.assertEqual(self.git("rev-parse", "production^2", cwd=self.origin), checkpoint)

    def add_plan_reader(self) -> None:
        fixture = self.checkpoint("scripts/test_plan.py", 'PLAN = "docs/plans/sdlc-phases-design.md"\n', push=False)
        _ = self.git("merge", "--ff-only", fixture)
        _ = self.git("push", "origin", "production", "production:main")

    def test_a_shrink_of_a_plan_that_a_test_reads_runs_no_tests(self) -> None:
        self.add_plan_reader()
        checkpoint = self.checkpoint("docs/plans/sdlc-phases-design.md", "# Updated design\n",
                                     subject="shrink(sdlc-phases-design): phase 2 — Complete the phase")

        result = self.run_checkpoint(checkpoint, "--shrink", review=False)

        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertEqual(self.events("checkpoint-test"), [])
        self.assertIn("test: ok — shrink and as-built have no package tests", result.process.stdout)

    def test_python_path_in_plan_folder_runs_merge_tests(self) -> None:
        _ = self.checkpoint("docs/as-built/alpha.md", "# As built\n")
        checkpoint = self.checkpoint("docs/plans/alpha.py", "VALUE = 1\n")

        result = self.run_checkpoint(checkpoint)

        self.assertEqual(result.process.returncode, 0, result.process.stdout + result.process.stderr)
        self.assertEqual(self.events("checkpoint-test"), [[]])
        self.assertNotIn("test: skipped", result.process.stdout)

    def gate_words(self, checkpoint: str, *arguments: str,
                   red: bool = False) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
        """Run the checkpoint with a gate.py merge test, and return the gate words of each submitted gate."""
        self.production_doc(merge_tests_line="- **Merge tests:** `python3 scripts/production/gate.py "
                            + "--checkout . --tests-only`")
        gates: list[list[str]] = []

        def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            gates.append(command[command.index("--") + 1:])
            if red and "--module" not in command:
                return subprocess.CompletedProcess(command, 1, "--- lib/test_fixture.py exit=1 ---\n", "")
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch.object(checkpoint_gate, "subprocess", mock.Mock(run=run)):
            return self.run_checkpoint(checkpoint, *arguments).process, gates

    def test_outside_daily_limit_words_reach_each_gate_command(self) -> None:
        """The first gate, its rerun and the base check take nate's words (List 1095)."""
        words = "nate: linus merge runs may break the cap"
        result, gates = self.gate_words(self.checkpoint(), OUTSIDE_DAILY_LIMIT_FLAG, words, red=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        gate = ["python3", "scripts/production/gate.py", "--checkout", "{tree}", "--tests-only",
                OUTSIDE_DAILY_LIMIT_FLAG, words]
        self.assertEqual(gates, [gate, gate, [*gate, "--module", "lib/test_fixture.py"]])
        for command in gates:
            self.assertEqual(command_daily_limit(command), OutsideDailyLimit(words))

    def test_a_run_without_outside_daily_limit_keeps_its_gate_words(self) -> None:
        result, gates = self.gate_words(self.checkpoint())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(gates, [["python3", "scripts/production/gate.py", "--checkout", "{tree}", "--tests-only"]])
        self.assertEqual(command_daily_limit(gates[0]), COUNTED_IN_DAILY_LIMIT)

    def test_outside_daily_limit_refuses_merge_tests_without_gate_before_the_merge(self) -> None:
        sha = self.checkpoint()
        for line, detail in (("- **Merge tests:** `checkpoint-test`", "Merge tests entry `checkpoint-test` is not gate.py"),
                             ("- **Merge tests:** changed crates and their dependents", "uses verify.sh"),
                             ("- **Merge tests:** —", "this production has none")):
            with self.subTest(line=line):
                self.production_doc(merge_tests_line=line)
                result = self.run_checkpoint(sha, OUTSIDE_DAILY_LIMIT_FLAG, "nate: linus merge runs may break the cap")
                self.assertEqual(result.process.returncode, 1)
                self.assert_stopped_before_merge(result, "failed", detail)

    def test_merge_tests_that_are_not_commands_are_refused_by_name_before_the_merge(self) -> None:
        """cargo-liner wrote packages and a crate directory where the line wants commands."""
        (self.checkout / "crates/tui_pane").mkdir(parents=True)
        sha = self.checkpoint()
        for entry, detail in (("crates/tui_pane", "crates/tui_pane is neither on PATH"),
                              ("tui-pane-package", "tui-pane-package is neither on PATH"),
                              ("checkpoint-executable-that-does-not-exist", "does-not-exist is neither on PATH"),
                              ("$MERGE_TEST_UNSET/bin/tool --all", "names $MERGE_TEST_UNSET, which is not set")):
            with self.subTest(entry=entry):
                self.production_doc(merge_tests_line=f"- **Merge tests:** `checkpoint-test`, `{entry}`")
                result = self.run_checkpoint(sha)
                self.assertEqual(result.process.returncode, 1)
                self.assert_stopped_before_merge(result, "failed", f"Merge tests entry `{entry}`")
                self.assertIn(detail, result.process.stdout)

    def test_merge_test_rule_precedes_commands_and_needs_no_program(self) -> None:
        rule = checkpoint_gate.CHANGED_CRATES_AND_DEPENDENTS
        for value, expected in (
            ("changed crates and their dependents", (rule,)),
            ("`python3 -V`, changed crates and their dependents (ignore `missing`)", (rule, ("python3", "-V"))),
            ("`echo changed crates and their dependents` (changed crates and their dependents)",
             (("echo", "changed", "crates", "and", "their", "dependents"),)),
        ):
            with self.subTest(value=value):
                self.assertEqual(merge_checkpoint.parse_merge_tests([f"- **Merge tests:** {value}"], self.checkout),
                                 expected)

    def test_merge_tests_expand_home_and_variables(self) -> None:
        """The commands run with no shell, so ~ and $VAR are expanded before they run."""
        tools = Path(self.env["HOME"]) / "tools"
        tools.mkdir()
        self.executable(tools / "merge-tool", STUB)
        self.env["MERGE_TEST_DIR"] = "scripts/buildlog"
        self.production_doc(merge_tests_line="- **Merge tests:** `~/tools/merge-tool $MERGE_TEST_DIR`, "
                                             + "`$HOME/tools/merge-tool ${MERGE_TEST_DIR}/one ~/two`")
        sha = self.checkpoint()
        result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        self.assertEqual(self.events("merge-tool"),
                         [["scripts/buildlog"], ["scripts/buildlog/one", str(tools.parent / "two")]])

    def test_merge_tests_field_is_required_but_dash_runs_no_merge_test(self) -> None:
        sha = self.checkpoint()
        self.production_doc(merge_tests_line=None)
        absent = self.run_checkpoint(sha)
        self.assertEqual(absent.process.returncode, 1)
        self.assertIn("input: failed", absent.process.stdout)
        self.assertIn("production doc lacks Merge tests", absent.process.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), absent.before)
        self.production_doc(merge_tests_line="- **Merge tests:** —")
        empty = self.run_checkpoint(sha)
        self.assertEqual(empty.process.returncode, 0, empty.process.stderr + empty.process.stdout)
        self.assertEqual(self.events("checkpoint-test"), [])
        self.assertIn("test: ok — 0 commands", empty.process.stdout)

    def test_later_phase_uses_last_unit_checkpoint_for_ancestry(self) -> None:
        first_sha = self.checkpoint()
        first = self.run_checkpoint(first_sha)
        self.assertEqual(first.process.returncode, 0, first.process.stderr + first.process.stdout)
        self.assertIn(f"({first_sha[:7]})", self.git("log", "-1", "--format=%s"))
        next_sha = self.checkpoint(content="phase three\n")
        later = self.run_checkpoint(next_sha, phase="3")
        self.assertEqual(later.process.returncode, 0, later.process.stderr + later.process.stdout)
        self.assertIn("ancestry: ok", later.process.stdout)

    def test_code_checkpoint_requires_review_trial_before_merge(self) -> None:
        sha = self.checkpoint()
        result = self.run_checkpoint(sha, review=False)
        self.assertIn("failed", result.process.stdout)
        self.assertIn("--review-trial", result.process.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), result.before)
        self.assertEqual(self.events("checkpoint-test"), [])

    def test_alternate_review_trial_is_refused_and_canonical_numbers_reach_record(self) -> None:
        sha = self.checkpoint()
        alternate = self.run_checkpoint(sha, trial="review trial: UX 2, code 3, review 14 min, UX check 4 min, UX repair 1 min")
        self.assertEqual(alternate.process.returncode, 1)
        self.assert_stopped_before_merge(alternate, "failed", "review trial: ux <N or unknown> findings")
        self.assertIn("input: failed", alternate.process.stdout)
        result = self.run_checkpoint(sha)
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        review = self.events("review_regime.py")
        self.assertEqual(len(review), 1)
        self.assertIn("--checkpoint", review[0])
        self.assertEqual(review[0][review[0].index("--checkpoint") + 1], sha)
        for flag, value in (("--ux-findings", "2"), ("--code-findings", "3"),
                            ("--review-minutes", "14"), ("--ux-check-minutes", "4"),
                            ("--ux-repair-minutes", "1")):
            self.assertEqual(review[0][review[0].index(flag) + 1], value)
        self.assertNotIn("--note", review[0])

    def test_an_unknown_code_count_reaches_the_record_without_a_number(self) -> None:
        sha = self.checkpoint()
        refused = self.run_checkpoint(sha, trial=TRIAL.replace("minutes 14", "minutes unknown"))
        self.assert_stopped_before_merge(refused, "failed", "code <N or unknown> findings")
        result = self.run_checkpoint(sha, trial=TRIAL.replace("code 3", "code unknown"))
        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        review, = self.events("review_regime.py")
        self.assertNotIn("--code-findings", review)
        self.assertEqual(review[review.index("--ux-findings") + 1], "2")

    def test_a_checkpoint_merge_adds_a_review_row_beside_an_older_row(self) -> None:
        self.env["MERGE_CHECKPOINT_REVIEW_REGIME"] = str(Path(__file__).with_name("review_regime.py"))
        ledger = Path(self.env["HOME"]) / ".claude/data/review_regime.jsonl"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        old = {"unit": "alpha", "plan": "docs/plans/alpha.md", "phase": "2", "regime": "after",
               "started": STARTED, "merged": STARTED, "holds": 0, "merge_defects": 0}
        before = json.dumps(old) + "\n"
        _ = ledger.write_text(before)

        sha = self.checkpoint()
        result = self.run_checkpoint(sha)

        self.assertEqual(result.process.returncode, 0, result.process.stderr + result.process.stdout)
        self.assertIn("record: ok — review ledger and production log updated\n", result.process.stdout)
        saved = ledger.read_text()
        self.assertTrue(saved.startswith(before))
        added = cast(dict[str, object], json.loads(saved[len(before):]))
        self.assertEqual(added["checkpoint"], sha)

    def test_a_failed_repair_review_add_keeps_the_first_log_until_a_retry_succeeds(self) -> None:
        first = self.run_checkpoint(self.checkpoint())
        self.assertEqual(first.process.returncode, 0, first.process.stderr + first.process.stdout)
        first_log = self.log.read_bytes()
        sha = self.checkpoint(content="alpha repair\n",
                              subject="repair alpha\n\nChange-Review: none — repair fixture")
        failure = self.state / "fail-review_regime.py"
        failure.touch()

        failed = self.run_checkpoint(sha)
        self.assertEqual(failed.process.returncode, 1, failed.process.stdout + failed.process.stderr)
        self.assertIn("record: failed", failed.process.stdout)
        self.assertNotIn("record: ok", failed.process.stdout)
        self.assertEqual(self.log.read_bytes(), first_log)
        pushed = self.git("rev-parse", "refs/heads/production", cwd=self.origin)
        self.assertNotEqual(pushed, failed.before)
        self.assertEqual(len(self.events("review_regime.py")), 2)

        failure.unlink()
        resumed = self.run_checkpoint(sha)
        self.assertEqual(resumed.process.returncode, 0, resumed.process.stderr + resumed.process.stdout)
        self.assertIn("record: ok — review ledger and production log updated\n", resumed.process.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), pushed)
        self.assertEqual(len(self.events("review_regime.py")), 3)
        lines = self.log.read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], first_log.decode().strip())
        self.assertIn(f"alpha phase 2 ({sha}) merged as {pushed}; ", lines[1])


if __name__ == "__main__":
    _ = unittest.main()
