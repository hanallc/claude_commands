"""Land ordered checkpoint batches against private Git repositories."""
from __future__ import annotations

from pathlib import Path
from typing import final
from unittest.mock import patch
import subprocess
import unittest

from scripts.lib import atomic_file, code_pin
from scripts.production import checkpoint_gate, land_runs, merge_checkpoint
from scripts.production.checkpoint_run_test_support import (
    MergeCheckpointBatchFixture, is_checkpoint_merge, setUpModule as setUpModule,
)
from scripts.production.merge_checkpoint_test_support import STUB


@final
class MergeCheckpointBatchTests(MergeCheckpointBatchFixture):
    def test_a_publication_deadline_after_this_runs_merges_does_not_fail_the_batch(self) -> None:
        """List 2607 harden (sdlc 12-11): a slow scan record save past the deadline keeps the merge run green."""
        for _ in self.batch_cases((None,)):
            self.push = "git"
            self.promotions = str(self.promote)
            review = Path(self.env["HOME"]) / "rust/hanadocs/change-review/change-review - example.md"
            self.production_doc(change_review=review)
            start = self.git("rev-parse", "HEAD")
            first = self.checkpoint(subject="checkpoint(alpha): batch change\n\n"
                                    + "Change-Review: Alpha changes | Open alpha | Result | image 012345abcdef")
            second = self.beta_checkpoint("src/beta.txt", "beta change\n", visible=True)
            batch = [self.batch_line("alpha", "2", first), self.batch_line("beta", "2", second)]
            code = self.root / "publisher"
            config = Path(self.env["CONF_DIR"]) / "merge_checkpoint.conf"
            _ = config.write_text("# whole: 1..\nreview_publication_timeout_seconds=2\n")
            # The publisher has the merges of this run on the lists, then its save of older merges is slow.
            self.write(code, "scripts/production/merge_checkpoint.py", f"""\
import signal
import sys

assert sys.stdin.read()
print("change review: ok — {merge_checkpoint.OWN_MERGES_PUBLISHED}", flush=True)
signal.pause()
""")
            with patch.object(code_pin, "CODE_ROOT", code):
                landed = self.land_batch(batch)
            config.unlink()
            self.assertEqual(landed.returncode, 0, landed.stdout + landed.stderr)
            self.assertIn("change review: warning — publication passed its 2-second deadline after the merges of this "
                          + "run were published; the next merge run reads the older merges", landed.stdout)
            self.assertNotIn("change review: failed", landed.stdout)
            _ = self.assert_landed(start, [first, second])

    def test_rerun_resumes_promotion_of_merged_items_before_new_items_land(self) -> None:
        for dirty in self.batch_cases((False, True)):
            with self.subTest(dirty=dirty):
                self.stub_checkout_messages()
                timeout = "27"
                _ = (self.root / "send.conf").write_text(
                    f"# range: 0.001..\ndelivery_timeout={timeout}\n# range: 0.001..\ncaller_margin_seconds=6\n")
                self.promotions = str(self.promote) + " — live checkout"
                self.production_doc()
                start = self.git("rev-parse", "HEAD")
                marker = self.root / "reject-main"
                _ = marker.touch()
                self.executable(self.origin / "hooks/pre-receive", "#!/bin/sh\nwhile read old new ref; do\n"
                                + f'  if [ "$ref" = "refs/heads/main" ] && [ -e "{marker}" ]; then exit 1; fi\n'
                                + "done\nexit 0\n")
                first = self.checkpoint(content="alpha batch change\n")
                second = self.beta_checkpoint("src/beta.txt", "beta batch change\n")
                lines = [self.batch_line("alpha", "2", first), self.batch_line("beta", "2", second)]
                failed = self.land_batch(lines)
                self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
                self.assertIn("promote: failed", failed.stdout)
                self.assertFalse(self.batch_record().exists())
                pushed = self.git("rev-parse", "production", cwd=self.origin)
                self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), start)
                marker.unlink()
                if dirty:
                    self.write(self.checkout, "operator.txt", "Keep this draft\n")
                before_rerun = self.showrunner_state()
                third = self.checkpoint("src/third.txt", "later alpha change\n")
                rerun = self.land_batch([*lines, self.batch_line("alpha", "3", third)])
                self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
                self.assertNotIn("resume it alone with the single command", rerun.stdout)
                self.assertEqual(rerun.stdout.count(f"already pushed at {pushed}"), 2)
                tip = self.git("rev-parse", "production", cwd=self.origin)
                self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), tip)
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tip)
                self.assertEqual(self.git("rev-parse", f"{tip}^1"), pushed)
                self.assertEqual(self.git("rev-parse", f"{tip}^2"), third)
                if dirty:
                    self.assertEqual(self.showrunner_state(), before_rerun)
                    kept = "showrunner checkout: kept — the checkout has local changes"
                    self.assertEqual(rerun.stdout.splitlines().count(kept), 2)
                    message = (f"showrunner checkout {self.checkout} kept at {pushed[:7]} "
                               f"(the merged tip is {pushed[:7]}): "
                               "the checkout has local changes. Clear the cause; the next merge moves it.")
                    self.assertEqual(self.events("send.py"), [
                        ["--to", "session:fake-showrunner", "--from", "example", "--text", message, "--timeout", timeout],
                    ])
                else:
                    self.assertEqual(self.git("rev-parse", "HEAD^1"), pushed)
                    self.assertEqual(self.git("rev-parse", "HEAD^2"), third)

    def test_resume_runs_the_shared_publication_steps_once_for_all_rows(self) -> None:
        lines = self.merged_rows_with_failed_promotion()
        self.assert_shared_publication_once(self.land_batch(lines))

    def test_rerun_after_a_resume_stop_runs_the_shared_steps_for_the_rows_before_it(self) -> None:
        lines = self.merged_rows_with_failed_promotion()
        work_branch = merge_checkpoint.checkpoint_work_branch
        calls: list[str] = []

        def stop_second_row(request: merge_checkpoint.MergeRequest, *, already_merged: bool) -> str:
            calls.append(request.unit.name)
            if len(calls) == 2:
                raise checkpoint_gate.Stop("merge", "failed", "fixture stop", "send this checkpoint again")
            return work_branch(request, already_merged=already_merged)

        with patch.object(merge_checkpoint, "checkpoint_work_branch", stop_second_row):
            stopped = self.land_batch(lines)
        self.assertEqual(calls, ["alpha", "beta"])
        self.assertEqual(stopped.returncode, 1, stopped.stdout + stopped.stderr)
        self.assertNotIn(f"into: {self.promote} (main)", stopped.stdout)
        self.assertNotIn("phase 2 on main", stopped.stdout)
        self.assertIn("fixture stop; send this checkpoint again", stopped.stdout)
        self.assertNotIn("send alpha", stopped.stdout)
        self.assert_shared_publication_once(self.land_batch(lines))

    def test_main_conflict_returns_every_row_before_and_after_tests(self) -> None:
        for main_moves_after_tests in self.batch_cases((False, True)):
            with self.subTest(main_moves_after_tests=main_moves_after_tests):
                self.promotions = str(self.promote)
                self.production_doc()
                start = self.git("rev-parse", "HEAD")
                first = self.checkpoint(content="clean alpha change\n")
                second = self.beta_checkpoint("src/beta.txt", "beta conflict\n")
                third = self.checkpoint("src/third.txt", "another clean alpha change\n")
                main_commit = self.push_main_change("src/beta.txt", "main conflict\n")
                if main_moves_after_tests:
                    _ = self.git("update-ref", "refs/heads/main", start, cwd=self.origin)
                    self.executable(self.bin / "checkpoint-test", STUB + f'''
import subprocess
subprocess.run(["git", "-C", {str(self.root / "main-fix-writer")!r}, "push", "origin", "main"],
               check=True, timeout=TEST_HANG_GUARD_SECS)
''')
                result = self.land_batch([self.batch_line("alpha", "2", first), self.batch_line("beta", "2", second),
                                          self.batch_line("alpha", "3", third)])
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
                self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta", "send alpha"])
                for notice in notices:
                    self.assertIn("origin/main conflicts: src/beta.txt", notice)
                self.assertEqual(self.events("checkpoint-test"), [[]] if main_moves_after_tests else [])
                self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), main_commit)
                self.assert_rolled_back(start)

    def test_main_conflict_preserves_preexisting_unpublished_work(self) -> None:
        self.promotions = str(self.promote)
        self.production_doc()
        first = self.checkpoint(content="clean alpha change\n")
        second = self.beta_checkpoint("src/beta.txt", "clean beta change\n")
        self.write(self.checkout, "existing.txt", "existing unpublished work\n")
        _ = self.git("add", "existing.txt")
        _ = self.git("commit", "-m", "existing unpublished work")
        start = self.git("rev-parse", "HEAD")
        published = self.git("rev-parse", "production", cwd=self.origin)
        main_commit = self.push_main_change("existing.txt", "main change\n")
        result = self.land_batch([self.batch_line("alpha", "2", first), self.batch_line("beta", "2", second)])
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
        self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"])
        for notice in notices:
            self.assertIn("origin/main conflicts: existing.txt", notice)
        self.assertNotIn("batch: retry", result.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), start)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), published)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), main_commit)
        self.assertEqual(self.receipts(), [])
        self.assertEqual(self.events("checkpoint-test"), [])
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_later_rows_name_the_held_row_and_say_they_did_not_run(self) -> None:
        first = self.checkpoint("src/alpha.txt", "Code in a shrink\n", subject="shrink")
        second = self.beta_checkpoint("src/beta.txt", "Beta checkpoint\n")
        third = self.checkpoint("src/third.txt", "Third checkpoint\n")
        start = self.git("rev-parse", "HEAD")

        result = self.land_batch([self.batch_line("alpha", "2", first, "--shrink"),
                                  self.batch_line("beta", "5", second), self.batch_line("alpha", "3", third)])

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
        self.assertEqual(len(notices), 3, result.stdout)
        self.assertIn(f"send alpha: phase 2 ({first[:12]}): shrink paths must be", notices[0])
        detail = f"Not run because alpha phase 2 ({first[:12]}) was held."
        self.assertEqual(notices[1:], [f"send beta: phase 5 ({second[:12]}): {detail}",
                                       f"send alpha: phase 3 ({third[:12]}): {detail}"])
        self.assertEqual(self.events("checkpoint-test"), [])
        self.assert_rolled_back(start)

    def test_batch_preserves_an_open_merge_and_its_staged_resolution(self) -> None:
        start = self.git("rev-parse", "HEAD")
        first = self.checkpoint(content="alpha batch side\n")
        second = self.beta_checkpoint("src/alpha.txt", "beta conflicting side\n")
        third = self.checkpoint("src/third.txt", "alpha third change\n")
        operator = self.git("commit-tree", f"{first}^{{tree}}", "-p", start, "-m", "Operator change")
        _ = self.git("merge", "--no-ff", "--no-commit", operator)
        self.write(self.checkout, "src/alpha.txt", "saved merge resolution\n")
        _ = self.git("add", "src/alpha.txt")
        saved = (self.git("rev-parse", "MERGE_HEAD"), self.git("write-tree"),
                 self.git("diff", "--cached", "--binary"))
        result = self.land_batch([self.batch_line("alpha", "2", first), self.batch_line("beta", "2", second),
                                  self.batch_line("alpha", "3", third)])
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("conflicts: held", result.stdout)
        self.assertIn("Merge conflict in src/alpha.txt", result.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), start)
        self.assertEqual((self.git("rev-parse", "MERGE_HEAD"), self.git("write-tree"),
                          self.git("diff", "--cached", "--binary")), saved)
        self.assertEqual((self.checkout / "src/alpha.txt").read_text(), "saved merge resolution\n")
        for branch in ("production", "main"):
            self.assertEqual(self.git("rev-parse", branch, cwd=self.origin), start)
        self.assertEqual(self.events("checkpoint-test"), [])
        self.assertEqual(self.receipts(), [])

    def test_a_main_conflict_reports_each_row_without_showrunner_cleanup(self) -> None:
        cases = (
            ("origin outage", "fresh"),
            ("origin outage", "resumed after gate"),
            ("origin moves", "fresh"),
            ("abort fails", "fresh"),
            ("no reset remains", "resumed after push"),
            ("origin and result writes fail", "resumed after gate"),
        )
        for fault, route in self.batch_cases(cases):
            with self.subTest(fault=fault, route=route):
                start = self.git("rev-parse", "HEAD")
                alpha = self.checkpoint()
                beta = self.beta_checkpoint("src/beta.txt", "beta conflict\n")
                rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
                unpublished = start
                if route != "fresh":
                    unpublished = self.interrupt_batch(*rows)
                    (self.state / "events.jsonl").unlink()
                    if route == "resumed after push":
                        _ = self.git("push", "origin", f"{unpublished}:refs/heads/production", cwd=self.gate_checkout)
                        _ = self.git("merge", "--ff-only", unpublished)
                        start = self.git("rev-parse", "HEAD")
                showrunner = self.showrunner_state()
                main = self.push_main_change("src/beta.txt", "main conflict\n")
                late_main = route == "resumed after gate"
                if late_main:
                    _ = self.git("update-ref", "refs/heads/main", start, cwd=self.origin)
                self.env["GATE_STATE_DIR"] = str(self.root / "merge-gate")
                with patch.dict("os.environ", self.env):
                    results = land_runs.results_path()
                if fault == "origin and result writes fail":
                    results.parent.mkdir(parents=True)
                    _ = results.write_bytes(b"\xff\n")

                git = merge_checkpoint.git
                conflict_tips: list[str] = []

                def git_with_fault(checkout: Path, *args: str) -> subprocess.CompletedProcess[str]:
                    if checkout == self.checkout and (args[:1] in (("checkout",), ("reset",))
                                                       or args == ("merge", "--abort")):
                        self.fail(f"The batch tried to change the showrunner checkout: {args}")
                    if (late_main and args == ("fetch", "origin", "+refs/heads/main:refs/remotes/origin/main")
                            and self.events("checkpoint-test")):
                        _ = self.git("update-ref", "refs/heads/main", main, cwd=self.origin)
                    if fault == "abort fails" and args == ("merge", "--abort"):
                        return subprocess.CompletedProcess(args, 1, "", "fixture abort failed")
                    result = git(checkout, *args)
                    if is_checkpoint_merge(args) and args[-1] == main:
                        self.assertEqual(checkout, self.gate_checkout)
                        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                        conflict_tips.append(self.git("rev-parse", "HEAD", cwd=checkout))
                        if fault == "origin moves":
                            _ = self.git("update-ref", "refs/heads/production", main, cwd=self.origin)
                        elif fault in ("origin outage", "origin and result writes fail"):
                            _ = self.git("remote", "set-url", "origin", str(self.root / "unavailable-origin"))
                    return result

                with patch.object(merge_checkpoint, "git", git_with_fault):
                    result = self.land_batch(rows)

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(self.events("checkpoint-test"), [[]] if late_main else [])
                self.assertEqual("batch: resume" in result.stdout, route == "resumed after push")
                if route == "fresh":
                    self.assertNotIn("batch: restart", result.stdout)
                else:
                    self.assertIn(f"batch: restart — no test run ended green on {unpublished}; "
                                  + f"merge and test again from {start}", result.stdout.splitlines())
                self.assertEqual(len(conflict_tips), 1)
                self.assertEqual(conflict_tips == [start], route == "resumed after push")
                conflict = "origin/main conflicts: src/beta.txt"
                self.assertIn(f"push: held — {conflict}", result.stdout)
                notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
                self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"])
                for notice in notices:
                    self.assertIn(conflict, notice)
                self.assertEqual(self.showrunner_state(), showrunner)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin),
                                 main if fault == "origin moves" else start)
                if fault == "origin and result writes fail":
                    errors = [line for line in result.stdout.splitlines() if line.startswith("land result: not recorded")]
                    self.assertEqual(len(errors), 2)
                    self.assertIn("alpha phase 2", errors[0])
                    self.assertIn("beta phase 2", errors[1])
                    self.assertLess(result.stdout.index(notices[-1]), result.stdout.index(errors[0]))
                    self.assertEqual(results.read_bytes(), b"\xff\n")

    def test_batch_keeps_the_showrunner_checkout_when_the_record_cannot_be_saved(self) -> None:
        showrunner = self.showrunner_state()
        alpha = self.checkpoint()
        beta = self.beta_checkpoint("src/beta.txt", "beta change\n")
        rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
        record = self.batch_record()
        error = "fixture cannot save the pending batch"
        rejected: list[str] = []

        def reject_pending(path: Path, contents: str) -> None:
            if path == record and path.exists() and not rejected:
                rejected.append(self.git("rev-parse", "HEAD", cwd=self.gate_checkout))
                raise PermissionError(error)
            atomic_file.write_text_atomic(path, contents)

        with patch.object(merge_checkpoint, "write_text_atomic", reject_pending):
            result = self.land_batch(rows)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(rejected, [showrunner.head])
        self.assertEqual(self.showrunner_state(), showrunner)
        self.assert_rolled_back(showrunner.head)
        notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
        self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"])
        for notice in notices:
            self.assertIn(error, notice)

    def test_batch_stop_preserves_the_showrunner_during_private_merge_failures(self) -> None:
        for fault in self.batch_cases(("main hook", "row hook", "committed merge", "no-commit option",
                                       "empty merge head", "unreadable merge head")):
            with self.subTest(fault=fault):
                showrunner = self.showrunner_state()
                alpha = self.checkpoint()
                beta = self.beta_checkpoint("src/beta.txt", "beta change\n")
                main = self.push_main_change("main.txt", "main change\n")
                rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
                target = beta if fault == "row hook" else main
                hook = self.checkout / ".git/hooks/pre-merge-commit"
                git = merge_checkpoint.git
                attempts: list[tuple[str, ...]] = []
                detail = ("fixture failed after Git moved HEAD" if fault == "committed merge"
                          else "git merge left MERGE_HEAD open" if fault == "no-commit option"
                          else "hook rejected the merge �")

                def git_with_fault(checkout: Path, *args: str) -> subprocess.CompletedProcess[str]:
                    if not is_checkpoint_merge(args) or args[-1] != target:
                        return git(checkout, *args)
                    self.assertEqual(checkout, self.gate_checkout)
                    self.assertEqual(self.showrunner_state(), showrunner)
                    attempts.append(args)
                    merge_head = Path(self.git("rev-parse", "--path-format=absolute", "--git-path",
                                               "MERGE_HEAD", cwd=checkout))
                    if fault == "no-commit option":
                        return git(checkout, *args[:-1], "--no-commit", args[-1])
                    if fault != "committed merge":
                        self.executable(hook, "#!/usr/bin/env python3\n"
                                        + "import sys\nsys.stderr.buffer.write(b'hook rejected the merge \\xff\\n')\n"
                                        + "raise SystemExit(1)\n")
                    result = git(checkout, *args)
                    if fault == "committed merge":
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        self.assertEqual(self.git("rev-parse", "HEAD^2", cwd=checkout), target)
                        return subprocess.CompletedProcess(args, 1, "", detail)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertEqual(self.git("rev-parse", "MERGE_HEAD", cwd=checkout), target)
                    self.assertEqual(self.git("ls-files", "--unmerged", cwd=checkout), "")
                    if fault == "empty merge head":
                        _ = merge_head.write_bytes(b"")
                    if fault == "unreadable merge head":
                        _ = merge_head.write_bytes(b"\xff")
                    return result

                with patch.object(merge_checkpoint, "git", git_with_fault):
                    result = self.land_batch(rows)

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(len(attempts), 1)
                notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
                self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"])
                for notice in notices:
                    self.assertIn(detail, notice)
                self.assertEqual(self.showrunner_state(), showrunner)
                self.assert_rolled_back(showrunner.head)

    def test_batch_stop_leaves_the_showrunner_autostash_unchanged(self) -> None:
        alpha = self.checkpoint()
        beta = self.beta_checkpoint("src/beta.txt", "beta change\n")
        rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
        published = self.interrupt_batch(*rows)
        _ = self.git("push", "origin", f"{published}:refs/heads/production", cwd=self.gate_checkout)
        _ = self.git("merge", "--ff-only", published)
        main = self.push_main_change("main.txt", "main change\n")
        self.write(self.checkout, "src/beta.txt", "local edit\n")
        stash = self.git("stash", "create", "fixture autostash")
        _ = self.git("stash", "store", "-m", "fixture autostash", stash)
        _ = self.git("restore", "src/beta.txt")
        autostash = self.checkout / ".git/MERGE_AUTOSTASH"
        _ = autostash.write_text(stash + "\n")
        showrunner = self.showrunner_state()
        git = merge_checkpoint.git
        attempts: list[str] = []

        def fail_merge(checkout: Path, *args: str) -> subprocess.CompletedProcess[str]:
            if is_checkpoint_merge(args) and args[-1] == main:
                self.assertEqual(checkout, self.gate_checkout)
                attempts.append(self.git("rev-parse", "HEAD", cwd=checkout))
                return subprocess.CompletedProcess(args, 1, "", "fixture private merge failed")
            return git(checkout, *args)

        with patch.object(merge_checkpoint, "git", fail_merge):
            result = self.land_batch(rows)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(attempts, [published])
        self.assertEqual(self.showrunner_state(), showrunner)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), published)
        self.assertEqual(autostash.read_text(), stash + "\n")
        self.assertEqual(self.git("rev-parse", "refs/stash"), stash)
        self.assertEqual(self.git("show", "refs/stash:src/beta.txt"), "local edit")
        notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
        self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"])
        for notice in notices:
            self.assertIn("fixture private merge failed", notice)

    def test_failed_gate_preserves_a_concurrent_origin_update(self) -> None:
        for publish_start in self.batch_cases((True, False)):
            with self.subTest(publish_start=publish_start):
                _ = self.git("commit", "--allow-empty", "-m", "Local maintenance")
                start = self.git("rev-parse", "HEAD")
                _ = self.git("fetch", str(self.checkout), "refs/heads/production", cwd=self.other)
                published = start if publish_start else self.git(
                    "commit-tree", f"{start}^{{tree}}", "-p", start, "-m", "Another maintenance commit", cwd=self.other)
                showrunner = self.showrunner_state()
                alpha = self.checkpoint()
                beta = self.beta_checkpoint("src/beta.txt", "beta change\n")
                beta_row = self.batch_line("beta", "2", beta)
                self.executable(self.bin / "checkpoint-test", STUB + f'''
import subprocess
tested_tip = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, timeout=TEST_HANG_GUARD_SECS)
(state / "tested-tip").write_text(tested_tip.strip())
subprocess.run(["git", "-C", {str(self.other)!r}, "push", "origin", {f"{published}:refs/heads/production"!r}],
               check=True, timeout=TEST_HANG_GUARD_SECS)
raise SystemExit(1)
''')

                result = self.land_batch([self.batch_line("alpha", "2", alpha), beta_row])

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(self.events("checkpoint-test"), [[]])
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), published)
                self.assertIn("red: failed — merge test 1 failed", result.stdout)
                notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
                self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"])
                for notice in notices:
                    self.assertIn("this row's tests include a red step; repair merge test 1", notice)
                self.assertEqual(self.showrunner_state(), showrunner)
                self.assertFalse(self.batch_record().exists())
                if publish_start:
                    self.assert_rolled_back(start)
                    self.executable(self.bin / "checkpoint-test", STUB)
                    next_batch = self.land_batch([beta_row])
                    self.assertEqual(next_batch.returncode, 0, next_batch.stdout + next_batch.stderr)
                    self.assertEqual(self.git("rev-parse", "production^2", cwd=self.origin), beta)
                else:
                    tested = (self.state / "tested-tip").read_text()
                    self.assertEqual([self.git("rev-parse", tested + ref) for ref in ("^1^2", "^2")], [alpha, beta])
                    self.assertNotEqual(published, tested)

    def test_a_stale_batch_allows_a_change_to_shrink(self) -> None:
        commit = self.checkpoint("docs/plans/alpha.md", "Phase 2 is complete\n")
        with (patch.object(merge_checkpoint, "publish_checkpoint", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            _ = self.land_batch([self.batch_line("alpha", "2", commit)])
        result = self.land_batch([self.batch_line("alpha", "2", commit, "--shrink")])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("batch: retired — the stale batch record", result.stdout)
        self.assertEqual(self.git("rev-parse", "production^2", cwd=self.origin), commit)

    def test_docs_only_batch_pushes_without_tests(self) -> None:
        self.production_doc(merge_tests_line="- **Merge tests:** `missing-checkpoint-gate`")
        alpha = self.checkpoint("docs/plans/alpha.md", "# Plan\n")
        beta = self.beta_checkpoint("doc/README.md", "# As built\n")
        main = self.push_main_change("scripts/main.py", "VALUE = 1\n")
        rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]

        result = self.land_batch(rows)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("test: skipped — docs-only (2 Markdown files)"), 1)
        self.assertEqual(self.events("checkpoint-test"), [])
        tip = self.git("rev-parse", "production", cwd=self.origin)
        for commit in (alpha, beta, main):
            self.assertEqual(self.git("merge-base", commit, tip), commit)
        self.assertFalse(self.batch_record().exists())


if __name__ == "__main__":
    _ = unittest.main()
