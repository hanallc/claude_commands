"""Land ordered checkpoint batches against private Git repositories."""

from __future__ import annotations

import gzip
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import unittest
from typing import NamedTuple, cast, final, override
from unittest.mock import Mock, patch

from scripts.aws_target.daily_limit import OUTSIDE_DAILY_LIMIT_FLAG, OutsideDailyLimit, command_daily_limit
from scripts.buildlog import record as build_record
from scripts.production import checkpoint_gate, land_runs, merge_checkpoint, staff
from scripts.production.staff_test_support import recorded_showrunner, unit_membership
from scripts.lib import atomic_file
from scripts.lib.checkout_test_support import write_stdlib_tool
from scripts.lib.fsync_test_support import fsync_skipped
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production.merge_checkpoint_test_support import (
    DELIVERS, MergeCheckpointFixture, STARTED, STUB, TRIAL, configure_test_environment,
)


def setUpModule() -> None:
    configure_test_environment()


def is_checkpoint_merge(arguments: tuple[str, ...]) -> bool:
    return arguments[:1] == ("merge",) and "--no-ff" in arguments


VALIDATION_STUB = STUB.split("\n", 1)[1]


RED_MODULE = "production/test_row_drop.py"


class RowDropRun(NamedTuple):
    probe: bool
    alpha: bool
    beta: bool
    main: bool


@final
class MergeCheckpointBatchTests(MergeCheckpointFixture):
    @override
    def setUp(self) -> None:
        _ = self.enterContext(fsync_skipped())
        super().setUp()

    def batch_cases[T](self, cases: Iterable[T]) -> Generator[T]:
        """Use the fresh fixture for the first case and restore it for each later case.

        A failed restore fails its own subtest and skips only that case, so the later cases still run.
        """
        for index, case in enumerate(cases):
            if index and not self.restored_fixture(index):
                continue
            yield case

    def restored_fixture(self, index: int) -> bool:
        restored = False
        # subTest records a restore error and resumes after the block, so restored stays False.
        with self.subTest(restore=index):
            _ = subprocess.run(["rm", "-rf", "--", str(self.root)], check=True, timeout=TEST_HANG_GUARD_SECS)
            _ = subprocess.run(["cp", "-a", "--", str(self.fixture_snapshot), str(self.root)],
                               check=True, timeout=TEST_HANG_GUARD_SECS)
            self.bind_fixture(self.root)
            restored = True
        return restored

    def batch_line(self, unit: str, phase: str, checkpoint: str, *flags: str) -> str:
        code_flags = [] if "--shrink" in flags or "--as-built" in flags else ["--delivers", DELIVERS]
        return shlex.join([unit, phase, checkpoint, "--started", STARTED,
                           "--review-trial", TRIAL, *code_flags, "--scratch", str(self.state), *flags])

    def beta_checkpoint(self, relative: str, content: str, *, visible: bool = False) -> str:
        self.write(self.other, relative, content)
        _ = self.git("add", relative, cwd=self.other)
        review = "Beta changes | Open beta | The beta change appears | image 012345abcdef" if visible else "none — fixture code only"
        _ = self.git("commit", "-m", "checkpoint(beta): batch change\n\nChange-Review: " + review, cwd=self.other)
        checkpoint = self.git("rev-parse", "HEAD", cwd=self.other)
        _ = self.git("push", "origin", "beta-branch", cwd=self.other)
        return checkpoint

    def land_batch(self, lines: list[str], *arguments: str) -> subprocess.CompletedProcess[str]:
        batch = self.root / "batch.txt"
        _ = batch.write_text("\n".join(lines) + "\n", encoding="utf-8")
        pushed = shlex.quote(str(self.state / "pushed-refs"))
        self.executable(self.origin / "hooks/post-receive", f"#!/bin/sh\nexec cat >> {pushed}\n")
        return self.invoke(["--production", "example", "--batch", str(batch), *arguments])

    def assert_landed(self, start: str, checkpoints: list[str]) -> list[str]:
        tip = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), tip)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), tip)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tip)
        merges = self.git("rev-list", "--reverse", "--first-parent", "--merges", start + ".." + tip).splitlines()
        self.assertEqual([self.git("rev-parse", merge + "^2") for merge in merges], checkpoints)
        self.assertEqual([line.split()[2] for line in (self.state / "pushed-refs").read_text().splitlines()],
                         ["refs/heads/production", "refs/heads/main"])
        receipts = self.receipts()
        self.assertEqual([(row["merge_commit"], row["source_checkpoint"]) for row in receipts],
                         list(zip(merges, checkpoints)))
        self.assertEqual(len(self.events("style_sync.py")), 1)
        return merges

    def test_two_code_items_share_tests_push_and_promotion(self) -> None:
        outcomes = (
            "shared list", "push failure", "one unit push failure", "unmatched push failure",
            "earlier step push failure", "separate lists", "second list fails",
            "second directory sync fails", "unrelated branch renamed", "unpublished main integration",
        )
        for outcome in self.batch_cases(outcomes):
            with self.subTest(outcome=outcome):
                self.push = "git"
                self.promotions = str(self.promote)
                review = Path(self.env["HOME"]) / "rust/hanadocs/change-review/change-review - example.md"
                self.production_doc(change_review=review)
                beta_review = review
                beta_log = self.log
                if outcome in ("separate lists", "second list fails", "second directory sync fails"):
                    other_checkout = self.root / "other-production"
                    _ = self.git("init", "-b", "main", str(other_checkout))
                    other_doc = other_checkout / "other-production.md"
                    beta_review = review.with_name("change-review - other.md")
                    beta_log = other_checkout / "production.log"
                    _ = other_doc.write_text(f"- **Repository:** `{other_checkout}`\n"
                                           + "- **Merge branch:** main\n"
                                           + f"- **Change review:** `{beta_review}`\n")
                    owner = recorded_showrunner("other", other_doc)
                    beta = unit_membership("example", "beta")
                    _ = staff.move(beta.id, staff.ReportsTo(owner.id))
                    if outcome == "second list fails":
                        beta_review.parent.mkdir(parents=True, exist_ok=True)
                        _ = beta_review.write_text("# Incomplete list\n")
                start = self.git("rev-parse", "HEAD")
                if outcome == "unrelated branch renamed":
                    _ = self.git("update-ref", "refs/remotes/origin/topic", start)
                    _ = self.git("update-ref", "refs/heads/topic/rework", start, cwd=self.origin)
                if outcome == "unpublished main integration":
                    published = start
                    main = self.push_main_change("docs/main-fix.md", "Main fix\n")
                    _ = self.git("fetch", "--no-write-fetch-head", "--refmap=", "origin", "refs/heads/main")
                    _ = self.git("merge", "--no-ff", "-m", "Merge origin/main into production", main)
                    start = self.git("rev-parse", "HEAD")
                    self.assertEqual(self.git("rev-parse", "HEAD^2"), main)
                    self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), published)
                    record = self.checkout / self.git("rev-parse", "--git-path", "checkpoint-batches/production")
                    self.assertFalse(record.exists())
                first = self.checkpoint(subject="checkpoint(alpha): batch change\n\n"
                                        + "Change-Review: Alpha changes | Open alpha | The alpha change appears | image 012345abcdef")
                file_diagnostic = outcome in ("one unit push failure", "unmatched push failure", "earlier step push failure")
                beta_path = "src/beta.toml" if file_diagnostic else "src/beta.txt"
                second = self.beta_checkpoint(beta_path, "beta batch change\n", visible=True)
                push_failed = outcome.endswith("push failure")
                if push_failed:
                    self.push = "validate_and_push"
                    self.production_doc(change_review=review)
                    if outcome == "push failure":
                        failure_command = """
import subprocess
origin = subprocess.run(["git", "remote", "get-url", "origin"], capture_output=True,
                        text=True, check=True, timeout=TEST_HANG_GUARD_SECS).stdout.strip()
subprocess.run(["git", "push", origin, "HEAD:refs/heads/production"],
               check=True, timeout=TEST_HANG_GUARD_SECS)
"""
                    else:
                        failed_file = f"outside/{beta_path}" if outcome == "unmatched push failure" else beta_path
                        failure_command = ""
                        if outcome == "earlier step push failure":
                            failure_command = """
print("=== STEP: cargo-mend autofix ===", flush=True)
print("error: recovered compiler error", file=sys.stderr, flush=True)
print(" --> src/alpha.txt:2:5", file=sys.stderr, flush=True)
"""
                        failure_command += f"""
print("=== STEP: taplo ===", flush=True)
print("error: invalid TOML", file=sys.stderr, flush=True)
print({f"  ┌─ {self.checkout / failed_file}:2:5"!r}, file=sys.stderr, flush=True)
print("!!! VALIDATION FAILED at step: taplo !!!", flush=True)
print("still waiting for memory: src/alpha.txt", file=sys.stderr, flush=True)
"""
                    write_stdlib_tool(self.bin / "validate_and_push.sh", VALIDATION_STUB + failure_command + "raise SystemExit(1)\n")
                sync_folder = atomic_file.sync_folder

                def sync(folder: Path) -> None:
                    if (folder == beta_review.parent and beta_review.is_file()
                            and "Beta changes" in beta_review.read_text()):
                        raise OSError("fixture directory sync failed")
                    sync_folder(folder)

                batch = [self.batch_line("alpha", "2", first), self.batch_line("beta", "2", second)]
                if outcome == "second directory sync fails":
                    with patch.object(atomic_file, "sync_folder", side_effect=sync):
                        result = self.land_batch(batch)
                else:
                    result = self.land_batch(batch)
                if push_failed:
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    tip = self.git("rev-parse", "production", cwd=self.origin)
                    if outcome == "push failure":
                        self.assertNotEqual(tip, start)
                        self.assertEqual(self.git("rev-parse", "HEAD"), tip)
                        self.assertEqual([self.git("rev-parse", "HEAD~1^2"), self.git("rev-parse", "HEAD^2")],
                                         [first, second])
                        self.assertEqual([line.split()[2] for line in (self.state / "pushed-refs").read_text().splitlines()],
                                         ["refs/heads/production"])
                        push_log = self.state / f"merge_{first[:7]}_push.log"
                        self.assertIn(f"no clear failure line (exit 1) — log {push_log}", result.stdout)
                    else:
                        self.assertEqual(tip, start)
                        self.assertEqual(self.git("rev-parse", "HEAD"), start)
                    self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), start)
                    self.assertEqual(self.events("checkpoint-test"), [[]])
                    self.assertEqual(len(self.events("validate_and_push.sh")), 1)
                    self.assertNotIn("batch: retry", result.stdout)
                    notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
                    if outcome in ("one unit push failure", "earlier step push failure"):
                        self.assertEqual(notices, [
                            "send alpha: nothing was pushed; the push failed in beta's change; "
                            + "send this checkpoint again after that repair",
                            f"send beta: repair the push failure in {beta_path} and send a new checkpoint",
                        ])
                        self.assertNotIn("the showrunner will inspect the failed command", result.stdout)
                    else:
                        self.assertEqual(notices, [f"send {unit}: the showrunner will inspect the failed command"
                                                   for unit in ("alpha", "beta")])
                    self.assertIn("push: failed", result.stdout)
                    if outcome == "earlier step push failure":
                        self.assertIn("error: invalid TOML", result.stdout)
                        self.assertNotIn("recovered compiler error", result.stdout)
                else:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    merges = self.assert_landed(start, [first, second])
                    self.assertEqual(self.events("checkpoint-test"), [[]])
                    for unit, merge in zip(("alpha", "beta"), merges):
                        self.assertEqual(result.stdout.count(f"send {unit}: phase 2 merged and pushed as {merge};"), 1)
                    self.assertEqual([call[call.index("--unit") + 1] for call in self.events("review_regime.py")],
                                     ["alpha", "beta"])
                    self.assertIn("Alpha changes", review.read_text())
                    if outcome == "second list fails":
                        self.assertEqual(beta_review.read_text(), "# Incomplete list\n")
                        self.assertIn(f"1 row(s) added to {review}; | C1 | Alpha changes |", result.stdout)
                        self.assertIn(f"change review: failed — {beta_review} not written:", result.stdout)
                        self.assertNotIn(f"{review} not written", result.stdout)
                    else:
                        self.assertIn("Beta changes", beta_review.read_text())
                    self.assertIn("alpha phase 2", self.log.read_text())
                    self.assertIn("beta phase 2", beta_log.read_text())
                    if outcome == "second directory sync fails":
                        self.assertIn(f"change review: warning — {beta_review}: durability unconfirmed", result.stdout)
                        self.assertIn("fixture directory sync failed", result.stdout)
                        self.assertNotIn(f"{beta_review} not written", result.stdout)
                    if outcome in ("separate lists", "second directory sync fails"):
                        lines = [line for line in result.stdout.splitlines() if "row(s) added to" in line]
                        self.assertEqual(len(lines), 2, result.stdout)
                        for path, change in ((review, "Alpha changes"), (beta_review, "Beta changes")):
                            self.assertTrue(any(f"1 row(s) added to {path}; | C1 | {change} |" in line
                                                for line in lines), lines)

    def test_rerun_resumes_promotion_of_merged_items_before_new_items_land(self) -> None:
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
        third = self.checkpoint("src/third.txt", "later alpha change\n")
        rerun = self.land_batch([*lines, self.batch_line("alpha", "3", third)])
        self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
        self.assertNotIn("resume it alone with the single command", rerun.stdout)
        self.assertEqual(rerun.stdout.count(f"already pushed at {pushed}"), 2)
        tip = self.git("rev-parse", "production", cwd=self.origin)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), tip)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tip)
        self.assertEqual(self.git("rev-parse", "HEAD^1"), pushed)
        self.assertEqual(self.git("rev-parse", "HEAD^2"), third)

    def merged_rows_with_failed_promotion(self) -> list[str]:
        """Two rows that are merged and pushed, with the main promotion refused once."""
        self.promotions = str(self.promote) + " — live checkout"
        self.production_doc()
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
        marker.unlink()
        return lines

    def assert_shared_publication_once(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count(f"into: {self.promote} (main)"), 1, result.stdout)
        for unit in ("alpha", "beta"):
            self.assertEqual(result.stdout.count(f"send {unit}: phase 2 merged and pushed as "), 1, result.stdout)
        tip = self.git("rev-parse", "production", cwd=self.origin)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), tip)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tip)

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
        self.assertNotIn("merged and pushed", stopped.stdout)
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
        self.assertIn("scope: held", result.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), start)
        self.assertEqual((self.git("rev-parse", "MERGE_HEAD"), self.git("write-tree"),
                          self.git("diff", "--cached", "--binary")), saved)
        self.assertEqual((self.checkout / "src/alpha.txt").read_text(), "saved merge resolution\n")
        for branch in ("production", "main"):
            self.assertEqual(self.git("rev-parse", branch, cwd=self.origin), start)
        self.assertEqual(self.events("checkpoint-test"), [])
        self.assertEqual(self.receipts(), [])

    def test_conflict_cleanup_precedes_origin_checks_and_stop_reporting(self) -> None:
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
                if route != "fresh":
                    with (patch.object(merge_checkpoint, "prepare_checkpoint", side_effect=KeyboardInterrupt),
                          self.assertRaises(KeyboardInterrupt)):
                        _ = self.land_batch(rows)
                    if route == "resumed after push":
                        _ = self.git("push", "origin", "production")
                        start = self.git("rev-parse", "HEAD")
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
                cleanup: list[str] = []

                def git_with_fault(checkout: Path, *args: str) -> subprocess.CompletedProcess[str]:
                    if (late_main and args == ("fetch", "origin", "+refs/heads/main:refs/remotes/origin/main")
                            and self.events("checkpoint-test")):
                        _ = self.git("update-ref", "refs/heads/main", main, cwd=self.origin)
                    if conflict_tips:
                        if args == ("merge", "--abort"):
                            cleanup.append("abort")
                            if fault == "abort fails":
                                return subprocess.CompletedProcess(args, 1, "", "fixture abort failed")
                        elif args == ("ls-remote", "origin", "refs/heads/production"):
                            cleanup.append("origin query")
                        elif args[:2] == ("reset", "--keep"):
                            cleanup.append("reset")
                    result = git(checkout, *args)
                    if is_checkpoint_merge(args) and args[-1] == main:
                        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                        conflict_tips.append(self.git("rev-parse", "HEAD"))
                        if fault == "origin moves":
                            _ = self.git("update-ref", "refs/heads/production", main, cwd=self.origin)
                        elif fault != "abort fails":
                            _ = self.git("remote", "set-url", "origin", str(self.root / "unavailable-origin"))
                    return result

                with patch.object(merge_checkpoint, "git", git_with_fault):
                    result = self.land_batch(rows)

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(self.events("checkpoint-test"), [[]] if late_main else [])
                self.assertEqual("batch: resume" in result.stdout, route == "resumed after push")
                self.assertEqual("batch: restart" in result.stdout, route == "resumed after gate")
                self.assertEqual(conflict_tips, [self.git("rev-parse", "HEAD")])
                conflict = "origin/main conflicts: src/beta.txt"
                self.assertIn(f"push: held — {conflict}", result.stdout)
                notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
                self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"])
                for notice in notices:
                    self.assertIn(conflict, notice)
                self.assertEqual((self.checkout / ".git/MERGE_HEAD").exists(), fault == "abort fails")
                if fault == "no reset remains":
                    self.assertEqual(conflict_tips, [start])
                    self.assertEqual(cleanup, ["abort"])
                    self.assertNotIn("rollback failed:", result.stdout)
                    continue
                self.assertNotEqual(conflict_tips, [start])
                before, _, warning = result.stdout.partition("rollback failed:")
                self.assertIn(notices[-1], before)
                if fault == "abort fails":
                    self.assertEqual(cleanup, ["abort"])
                    self.assertIn("fixture abort failed", warning)
                else:
                    self.assertEqual(cleanup, ["abort", "origin query"])
                    expected = "origin moved; cannot reset the batch" if fault == "origin moves" else "unavailable-origin"
                    self.assertIn(expected, warning)
                if fault == "origin and result writes fail":
                    self.assertEqual(warning.count("land result: not recorded"), 2)
                    self.assertIn("alpha phase 2", warning)
                    self.assertIn("beta phase 2", warning)
                    self.assertEqual(results.read_bytes(), b"\xff\n")

    def test_batch_restores_start_when_the_in_flight_clear_fails(self) -> None:
        start = self.git("rev-parse", "HEAD")
        alpha = self.checkpoint()
        beta = self.beta_checkpoint("src/beta.txt", "beta change\n")
        main = self.push_main_change("src/beta.txt", "main change\n")
        rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
        record = self.batch_record()
        clear_tips: list[str] = []
        error = "fixture cannot clear the in-flight batch merge"

        def reject_clear(path: Path, contents: str) -> None:
            if (path == record and contents.endswith("in-flight\t-\n") and path.exists()
                    and path.read_text().endswith(f"in-flight\t{main}\n")):
                clear_tips.append(self.git("rev-parse", "HEAD"))
                raise PermissionError(error)
            atomic_file.write_text_atomic(path, contents)

        with patch.object(merge_checkpoint, "write_text_atomic", reject_clear):
            result = self.land_batch(rows)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(clear_tips, [start])
        self.assert_rolled_back(start)
        self.assertNotIn("rollback failed:", result.stdout)
        before, warning, _ = result.stdout.partition(f"batch: warning — could not clear the in-flight batch merge: {error}")
        self.assertTrue(warning, result.stdout)
        notices = [line for line in before.splitlines() if line.startswith("send ")]
        self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"])
        for notice in notices:
            self.assertIn("origin/main conflicts: src/beta.txt", notice)

    def merge_as_operator_during_gate(self, target: str, path: str, *, advance_main: bool = False) -> Path:
        saved_index = self.state / "operator-index"
        after_merge = (f'''
subprocess.run(["git", "-C", {str(self.root / "main-fix-writer")!r}, "push", "origin", "main"],
               check=True, timeout=TEST_HANG_GUARD_SECS)
''' if advance_main else "raise SystemExit(1)\n")
        self.executable(self.bin / "checkpoint-test", STUB + rf'''
import subprocess
conflict = subprocess.run(["git", "merge", "--no-ff", "--no-commit", {target!r}],
                          capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
assert conflict.returncode == 1, conflict.stdout + conflict.stderr
Path({path!r}).write_text("operator resolution\n")
subprocess.run(["git", "add", {path!r}], check=True, timeout=TEST_HANG_GUARD_SECS)
Path({str(saved_index)!r}).write_bytes(Path(".git/index").read_bytes())
''' + after_merge)
        return saved_index

    def test_batch_stop_uses_the_recorded_merge_targets(self) -> None:
        cases = (
            ("main hook", "hook rejected the merge �"),
            ("row hook", "hook rejected the merge �"),
            ("operator merge during red gate", "repair merge test 1"),
            ("operator merge before main merge", "You have not concluded your merge"),
            ("committed merge", "fixture failed after Git moved HEAD"),
            ("operator commit", "repair merge test 1"),
            ("resumed main merge", "origin/main conflicts: src/beta.txt"),
            ("resumed legacy main merge", "origin/main conflicts: src/beta.txt"),
            ("no-commit option", "git merge left MERGE_HEAD open"),
            ("empty merge head", "hook rejected the merge �"),
            ("unreadable merge head", "hook rejected the merge �"),
        )
        for case, detail in self.batch_cases(cases):
            with self.subTest(case=case):
                start = self.git("rev-parse", "HEAD")
                alpha = self.checkpoint()
                operator_merge = case.startswith("operator merge")
                resumed_main_merge = case in ("resumed main merge", "resumed legacy main merge")
                main_conflict = operator_merge or resumed_main_merge
                beta = self.beta_checkpoint("src/beta.txt", "beta change\n")
                rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
                main = self.push_main_change("src/beta.txt" if main_conflict else "main.txt", "main change\n")
                merge_head = self.checkout / ".git/MERGE_HEAD"
                hook = self.checkout / ".git/hooks/pre-merge-commit"
                hook_target = beta if case == "row hook" else main
                hook_rejects = case in ("main hook", "row hook", "empty merge head", "unreadable merge head")
                if case == "no-commit option":
                    _ = self.git("config", "branch.production.mergeOptions", "--no-commit")

                index = self.checkout / ".git/index"
                saved_index = self.state / "operator-index"
                interrupted_tips: list[str] = []
                abort_tips: list[str] = []
                resets: list[tuple[str, ...]] = []
                git = merge_checkpoint.git

                def git_with_fault(checkout: Path, *args: str) -> subprocess.CompletedProcess[str]:
                    attempted_merge = is_checkpoint_merge(args)
                    if attempted_merge:
                        self.assertEqual(self.batch_record().read_text().splitlines()[-1], f"in-flight\t{args[-1]}")
                    if hook_rejects and attempted_merge and args[-1] == hook_target:
                        self.executable(hook, "#!/usr/bin/env python3\n"
                                        + "import sys\nsys.stderr.buffer.write(b'hook rejected the merge \\xff\\n')\n"
                                        + "raise SystemExit(1)\n")
                    if args == ("merge", "--abort"):
                        abort_tips.append(self.git("rev-parse", "HEAD"))
                    if args[:2] == ("reset", "--keep"):
                        resets.append(args)
                    before_commit = self.git("rev-parse", "HEAD") if attempted_merge and case == "committed merge" else ""
                    result = git(checkout, *args)
                    if attempted_merge and args[-1] == hook_target and hook_rejects:
                        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                        self.assertEqual(self.git("rev-parse", "MERGE_HEAD"), hook_target)
                        self.assertEqual(self.git("ls-files", "--unmerged"), "")
                        if case == "empty merge head":
                            _ = merge_head.write_bytes(b"")
                        if case == "unreadable merge head":
                            _ = merge_head.write_bytes(b"\xff")
                    if attempted_merge and args[-1] == main:
                        if case == "committed merge":
                            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                            self.assertEqual(self.git("show", "-s", "--format=%P", "HEAD"), f"{before_commit} {main}")
                            interrupted_tips.append(self.git("rev-parse", "HEAD"))
                            return subprocess.CompletedProcess(args, 1, "", detail)
                        if resumed_main_merge and not interrupted_tips:
                            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                            self.assertEqual(self.git("rev-parse", "MERGE_HEAD"), main)
                            interrupted_tips.append(self.git("rev-parse", "HEAD"))
                            raise KeyboardInterrupt
                    return result

                operator_tip = ""
                if case.startswith("operator"):
                    if operator_merge:
                        _ = self.git("fetch", "origin", "main")
                        operator_tip = self.git("commit-tree", f"{main}^{{tree}}", "-p", start, "-m", "Operator change")
                        _ = self.git("update-ref", "refs/heads/main", start, cwd=self.origin)
                        saved_index = self.merge_as_operator_during_gate(
                            operator_tip, "src/beta.txt", advance_main=case == "operator merge before main merge")
                    else:
                        self.executable(self.bin / "checkpoint-test", STUB + '''
import subprocess
subprocess.run(["git", "commit", "--allow-empty", "-m", "Operator commit"],
               check=True, timeout=TEST_HANG_GUARD_SECS)
raise SystemExit(1)
''')

                with patch.object(merge_checkpoint, "git", git_with_fault):
                    if resumed_main_merge:
                        with self.assertRaises(KeyboardInterrupt):
                            _ = self.land_batch(rows)
                        row_records = f"{alpha}\t{rows[0]}\n{beta}\t{rows[1]}\n"
                        self.assertEqual(self.batch_record().read_text(), row_records + f"in-flight\t{main}\n")
                        if case == "resumed legacy main merge":
                            _ = self.batch_record().write_text(row_records, encoding="utf-8")
                        next_main = self.git("commit-tree", f"{main}^{{tree}}", "-p", main, "-m", "Advance main")
                        _ = self.git("push", "origin", f"{next_main}:refs/heads/main")
                    result = self.land_batch(rows)

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
                self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"])
                for notice in notices:
                    self.assertIn(detail, notice)
                if operator_merge or case == "operator commit":
                    before, _, warning = result.stdout.partition("rollback failed:")
                    self.assertIn(notices[-1], before)
                    self.assertEqual(abort_tips, [])
                    self.assertEqual(resets, [])
                    if operator_merge:
                        self.assertIn(f"the batch left the operator merge open: {operator_tip}", warning)
                        self.assertEqual(self.git("rev-parse", "HEAD^2"), beta)
                        self.assertEqual(self.git("rev-parse", "MERGE_HEAD"), operator_tip)
                        self.assertEqual(index.read_bytes(), saved_index.read_bytes())
                        self.assertEqual((self.checkout / "src/beta.txt").read_text(), "operator resolution\n")
                        self.assertEqual(self.git("show", ":src/beta.txt"), "operator resolution")
                    else:
                        self.assertIn("HEAD moved from", warning)
                        self.assertEqual(self.git("show", "-s", "--format=%s", "HEAD"), "Operator commit")
                    self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
                    continue
                self.assertNotIn("rollback failed:", result.stdout)
                if case == "committed merge":
                    self.assertEqual(len(interrupted_tips), 1)
                    self.assertEqual(abort_tips, [])
                elif resumed_main_merge:
                    # The rerun aborts the open merge, merges the rows again, and stops at the same conflict.
                    self.assertIn("batch: restart", result.stdout)
                    self.assertEqual(len(abort_tips), 2)
                    self.assertEqual(abort_tips[:1], interrupted_tips)
                else:
                    self.assertEqual(len(abort_tips), 1)
                self.assert_rolled_back(start)

    def test_batch_cleans_autostash_at_the_rollback_start(self) -> None:
        alpha = self.checkpoint()
        beta = self.beta_checkpoint("src/beta.txt", "beta change\n")
        rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
        published = self.interrupt_batch(*rows)
        _ = self.git("push", "origin", "production")
        main = self.push_main_change("main.txt", "main change\n")
        merge_head = self.checkout / ".git/MERGE_HEAD"
        autostash = self.checkout / ".git/MERGE_AUTOSTASH"
        stash_tips: list[str] = []
        git = merge_checkpoint.git

        def fail_after_autostash(checkout: Path, *args: str) -> subprocess.CompletedProcess[str]:
            if is_checkpoint_merge(args) and args[-1] == main:
                self.assertEqual(self.git("rev-parse", "HEAD"), published)
                self.assertFalse(merge_head.exists())
                self.write(self.checkout, "src/beta.txt", "local edit\n")
                stash = self.git("stash", "create", "fixture autostash")
                stash_tips.append(stash)
                _ = autostash.write_text(stash + "\n")
                _ = self.git("restore", "src/beta.txt")
                return subprocess.CompletedProcess(args, 1, "", "fixture merge stopped after autostash")
            return git(checkout, *args)

        with patch.object(merge_checkpoint, "git", fail_after_autostash):
            result = self.land_batch(rows)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("rollback failed:", result.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), published)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), published)
        self.assertFalse(autostash.exists())
        self.assertEqual(stash_tips, [self.git("rev-parse", "refs/stash")])
        self.assertEqual(self.git("show", "refs/stash:src/beta.txt"), "local edit")
        notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
        self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"])
        for notice in notices:
            self.assertIn("fixture merge stopped after autostash", notice)

    def test_failed_gate_can_reset_to_a_newly_published_start_tip(self) -> None:
        for publish_start in self.batch_cases((True, False)):
            with self.subTest(publish_start=publish_start):
                _ = self.git("commit", "--allow-empty", "-m", "Local maintenance")
                start = self.git("rev-parse", "HEAD")
                _ = self.git("fetch", str(self.checkout), "refs/heads/production", cwd=self.other)
                published = start if publish_start else self.git(
                    "commit-tree", f"{start}^{{tree}}", "-p", start, "-m", "Another maintenance commit", cwd=self.other)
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
                if publish_start:
                    self.assertNotIn("rollback failed:", result.stdout)
                    self.assert_rolled_back(start)
                    self.executable(self.bin / "checkpoint-test", STUB)
                    next_batch = self.land_batch([beta_row])
                    self.assertEqual(next_batch.returncode, 0, next_batch.stdout + next_batch.stderr)
                    self.assertEqual(self.git("rev-parse", "production^2", cwd=self.origin), beta)
                else:
                    before, _, warning = result.stdout.partition("rollback failed:")
                    self.assertIn(notices[-1], before)
                    self.assertIn("origin moved; cannot reset the batch", warning)
                    self.assertEqual(self.git("rev-parse", "HEAD"), (self.state / "tested-tip").read_text())
                    self.assertEqual([self.git("rev-parse", ref) for ref in ("HEAD^1^2", "HEAD^2")], [alpha, beta])
                    self.assertTrue(self.batch_record().exists())

    def batch_record(self) -> Path:
        return Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "checkpoint-batches/production"))

    def assert_restarted(self, result: subprocess.CompletedProcess[str], untested: str, checkpoints: list[str]) -> None:
        """The rerun merged and tested every row again, because no test run ended green on the old tip."""
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"batch: restart — no test run ended green on {untested}", result.stdout)
        self.assertNotIn("is already merged", result.stdout)
        tip = self.git("rev-parse", "production", cwd=self.origin)
        merges = self.git("rev-list", "--first-parent", "--merges", f"{tip}~{len(checkpoints)}..{tip}").splitlines()
        self.assertEqual([self.git("rev-parse", f"{merge}^2") for merge in reversed(merges)], checkpoints)
        self.assertFalse(self.batch_record().exists())

    def interrupt_batch(self, *lines: str) -> str:
        self.executable(self.bin / "checkpoint-test", STUB + "raise KeyboardInterrupt\n")
        with self.assertRaises(KeyboardInterrupt):
            _ = self.land_batch(list(lines))
        self.executable(self.bin / "checkpoint-test", STUB)
        return self.git("rev-parse", "HEAD")

    def interrupt_batch_before_row(self, rows: list[str], commit: str) -> str:
        merge_row = merge_checkpoint.merge_checked_checkpoint

        def merge_until_row(
            request: merge_checkpoint.MergeRequest, *, batch_checkout: merge_checkpoint.ResetBatchCheckout,
        ) -> merge_checkpoint.CheckedCheckpointMerge:
            if request.commit == commit:
                raise KeyboardInterrupt
            return merge_row(request, batch_checkout=batch_checkout)

        with (patch.object(merge_checkpoint, "merge_checked_checkpoint", merge_until_row),
              self.assertRaises(KeyboardInterrupt)):
            _ = self.land_batch(rows)
        return self.git("rev-parse", "HEAD")

    def assert_batch_requires_reset(self, result: subprocess.CompletedProcess[str], published: str, unpublished: str) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("reset the merge branch to its pushed tip, then start a fresh batch", result.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), unpublished)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), published)

    def test_a_stopped_batch_refuses_a_change_to_shrink(self) -> None:
        published = self.git("rev-parse", "HEAD")
        commit = self.checkpoint(content="alpha batch change\n")
        unpublished = self.interrupt_batch(self.batch_line("alpha", "2", commit))
        result = self.land_batch([self.batch_line("alpha", "2", commit, "--shrink")])
        self.assert_batch_requires_reset(result, published, unpublished)

    def test_a_stopped_batch_refuses_a_moved_checkpoint_ref(self) -> None:
        published = self.git("rev-parse", "HEAD")
        first = self.checkpoint(content="alpha batch change\n")
        second = self.beta_checkpoint("src/beta.txt", "beta batch change\n")
        ref = "refs/tags/beta-checkpoint"
        _ = self.git("update-ref", ref, second, cwd=self.other)
        lines = [self.batch_line("alpha", "2", first), self.batch_line("beta", "2", ref)]
        unpublished = self.interrupt_batch(*lines)
        self.assertEqual(self.git("rev-parse", "HEAD^2"), second)
        self.assertEqual(self.git("rev-parse", "HEAD^1^2"), first)

        moved = self.beta_checkpoint("src/beta.txt", "later beta change\n")
        _ = self.git("update-ref", ref, moved, second, cwd=self.other)
        result = self.land_batch(lines)
        self.assert_batch_requires_reset(result, published, unpublished)
        self.assertIn("input: failed", result.stdout)

    def test_a_stopped_batch_refuses_a_moved_ref_for_an_item_that_has_not_merged(self) -> None:
        published = self.git("rev-parse", "HEAD")
        first = self.checkpoint(content="alpha batch change\n")
        _ = self.beta_checkpoint("src/beta.txt", "beta batch change\n")
        ref = "refs/remotes/origin/beta-branch"
        _ = self.git("update-ref", "-d", ref)
        lines = [self.batch_line("alpha", "2", first), self.batch_line("beta", "2", ref)]
        merge = merge_checkpoint.merge

        def stop_after_first_merge(request: merge_checkpoint.MergeRequest, *,
                                   batch_checkout: merge_checkpoint.ResetBatchCheckout) -> str:
            self.assertEqual(request.commit, first)
            _ = merge(request, batch_checkout=batch_checkout)
            raise KeyboardInterrupt

        with (patch.object(merge_checkpoint, "merge", side_effect=stop_after_first_merge),
              self.assertRaises(KeyboardInterrupt)):
            _ = self.land_batch(lines)
        unpublished = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("rev-parse", "HEAD^2"), first)

        _ = self.beta_checkpoint("src/beta.txt", "later beta change\n")
        result = self.land_batch(lines)
        self.assert_batch_requires_reset(result, published, unpublished)
        self.assertIn("input: failed", result.stdout)

    def test_a_stopped_batch_resumes_an_annotated_tag_object(self) -> None:
        commit = self.checkpoint(content="alpha batch change\n")
        _ = self.git("tag", "-a", "-m", "Checkpoint", "alpha-checkpoint", commit, cwd=self.unit)
        tag = self.git("rev-parse", "refs/tags/alpha-checkpoint", cwd=self.unit)
        self.assertNotEqual(tag, commit)
        line = self.batch_line("alpha", "2", tag)
        unpublished = self.interrupt_batch(line)
        self.assertEqual(self.git("rev-parse", "HEAD^2"), commit)

        result = self.land_batch([line])
        self.assert_restarted(result, unpublished, [commit])

    def test_an_unresolvable_item_refuses_the_batch_before_any_merge(self) -> None:
        published = self.git("rev-parse", "HEAD")
        first = self.checkpoint(content="alpha batch change\n")
        missing = "refs/tags/absent-beta-checkpoint"
        lines = [self.batch_line("alpha", "2", first), self.batch_line("beta", "2", missing)]

        with patch.object(merge_checkpoint, "merge", wraps=merge_checkpoint.merge) as merge:
            result = self.land_batch(lines)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertRegex(result.stdout, rf"input: failed.*beta phase 2.*{missing}")
        merge.assert_not_called()
        self.assertEqual(self.git("rev-parse", "HEAD"), published)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), published)
        self.assertFalse(self.batch_record().exists())

    def test_a_stopped_batch_resumes_after_fetching_a_later_checkpoint(self) -> None:
        phase_refs = ("refs/remotes/origin/beta-phase", "origin/beta-phase")
        unit_revisions = ("remotes/origin/beta-branch", "refs/remotes/origin/beta-branch~1")
        cases = ("unit branch hash", "unit branch ref", "phase branch only", "unit branch missing",
                 *phase_refs, *unit_revisions)
        for case in self.batch_cases(cases):
            with self.subTest(case=case):
                published = self.git("rev-parse", "HEAD")
                first = self.checkpoint(content="alpha batch change\n")
                _ = self.git("update-ref", "refs/heads/alpha-checkpoint", first, cwd=self.origin)
                _ = self.git("update-ref", "refs/heads/alpha-branch", published, cwd=self.origin)
                writer = self.root / "beta-writer"
                _ = self.git("clone", "-b", "beta-branch", str(self.origin), str(writer))
                self.write(writer, "src/beta.txt", "beta batch change\n")
                _ = self.git("add", "src/beta.txt", cwd=writer)
                _ = self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m",
                             "beta work\n\nChange-Review: none — fixture code only", cwd=writer)
                second = self.git("rev-parse", "HEAD", cwd=writer)
                if case == "refs/remotes/origin/beta-branch~1":
                    _ = self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                 "commit", "--allow-empty", "-m", "Later beta checkpoint", cwd=writer)
                phase_branch = case in ("phase branch only", "unit branch missing", *phase_refs)
                target = "HEAD:refs/heads/beta-phase" if phase_branch else "beta-branch"
                _ = self.git("push", "origin", target, cwd=writer)
                if case == "unit branch missing":
                    _ = self.git("update-ref", "-d", "refs/heads/beta-branch", cwd=self.origin)
                if case == "refs/remotes/origin/beta-phase":
                    _ = self.git("update-ref", case, published)
                if case in unit_revisions:
                    _ = self.git("update-ref", "-d", "refs/remotes/origin/beta-branch")
                    self.assertEqual(self.git("for-each-ref", "refs/remotes/origin/beta-branch"), "")
                absent = subprocess.run(["git", "cat-file", "-e", f"{second}^{{commit}}"], cwd=self.checkout,
                                        env=self.env, capture_output=True, text=True, check=False,
                                        timeout=TEST_HANG_GUARD_SECS)
                self.assertNotEqual(absent.returncode, 0)
                checkpoint = "refs/remotes/origin/beta-branch" if case == "unit branch ref" else second
                if case in (*phase_refs, *unit_revisions):
                    checkpoint = case
                lines = [self.batch_line("alpha", "2", first), self.batch_line("beta", "2", checkpoint)]

                if phase_branch:
                    result = self.land_batch(lines)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(self.git("rev-parse", "production^2", cwd=self.origin), second)
                    self.assertEqual(self.git("rev-parse", "production^1^2", cwd=self.origin), first)
                    continue

                unpublished = self.interrupt_batch(*lines)
                self.assertEqual(self.git("rev-parse", "HEAD^2"), second)
                self.assertEqual(self.git("rev-parse", "HEAD^1^2"), first)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), published)
                saved = self.batch_record().read_text(encoding="utf-8").splitlines()

                result = self.land_batch(lines)
                self.assertEqual(saved, [f"{first}\t{lines[0]}", f"{second}\t{lines[1]}", "in-flight\t-"])
                self.assert_restarted(result, unpublished, [first, second])

    def test_a_batch_record_unlink_error_warns_and_allows_promotion(self) -> None:
        self.promotions = str(self.promote)
        self.production_doc()
        published = self.git("rev-parse", "HEAD")
        commit = self.checkpoint(content="alpha batch change\n")
        record = self.batch_record()
        real_unlink = Path.unlink

        def refuse_record(path: Path, missing_ok: bool = False) -> None:
            if path == record:
                raise PermissionError("fixture cannot remove the batch record")
            real_unlink(path, missing_ok=missing_ok)

        with patch.object(Path, "unlink", refuse_record):
            result = self.land_batch([self.batch_line("alpha", "2", commit)])

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"batch: warning — {record}", result.stdout)
        self.assertEqual(result.stdout.count("fixture cannot remove the batch record"), 1)
        self.assertTrue(record.is_file())
        _ = self.assert_landed(published, [commit])

    def test_a_published_batch_retires_its_record_and_a_new_batch_runs(self) -> None:
        commit = self.checkpoint(content="alpha batch change\n")
        result = self.land_batch([self.batch_line("alpha", "2", commit)])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.batch_record().exists())
        beta = self.beta_checkpoint("src/beta.txt", "beta batch change\n")
        fresh = self.land_batch([self.batch_line("beta", "2", beta)])
        self.assertEqual(fresh.returncode, 0, fresh.stdout + fresh.stderr)
        self.assertEqual(self.git("rev-parse", "production^2", cwd=self.origin), beta)

    def test_outside_daily_limit_words_reach_the_batch_gate(self) -> None:
        """The one gate of a batch takes nate's words (List 1095)."""
        self.production_doc(merge_tests_line="- **Merge tests:** `python3 scripts/production/gate.py "
                            + "--checkout . --tests-only`")
        words = "nate: linus merge runs may break the cap"
        alpha = self.checkpoint(content="alpha batch change\n")
        beta = self.beta_checkpoint("src/beta.txt", "beta batch change\n")
        gates: list[list[str]] = []

        def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            gates.append(command[command.index("--") + 1:])
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch.object(checkpoint_gate, "subprocess", Mock(run=run)):
            result = self.land_batch([self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)],
                                     OUTSIDE_DAILY_LIMIT_FLAG, words)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git("rev-parse", "production^2", cwd=self.origin), beta)
        self.assertEqual(gates, [["python3", "scripts/production/gate.py", "--checkout", "{tree}", "--tests-only",
                                  OUTSIDE_DAILY_LIMIT_FLAG, words]])
        self.assertEqual(command_daily_limit(gates[0]), OutsideDailyLimit(words))

    def test_unpushed_merges_without_a_batch_record_require_a_reset(self) -> None:
        published = self.git("rev-parse", "HEAD")
        commit = self.checkpoint(content="alpha batch change\n")
        line = self.batch_line("alpha", "2", commit)
        unpublished = self.interrupt_batch(line)
        self.batch_record().unlink()
        result = self.land_batch([line])
        self.assert_batch_requires_reset(result, published, unpublished)
        self.assertFalse(self.batch_record().exists())
        _ = self.git("reset", "--keep", published)
        fresh = self.land_batch([line])
        self.assertEqual(fresh.returncode, 0, fresh.stdout + fresh.stderr)
        self.assertEqual(self.git("rev-parse", "production^2", cwd=self.origin), commit)

    def test_a_changed_batch_cannot_resume_unpushed_merges_but_the_same_batch_can(self) -> None:
        start = self.git("rev-parse", "HEAD")
        first = self.checkpoint(content="alpha batch change\n")
        second = self.beta_checkpoint("src/beta.txt", "beta batch change\n")
        original = self.batch_line("alpha", "2", first)
        self.executable(self.bin / "checkpoint-test", STUB + "raise KeyboardInterrupt\n")
        with self.assertRaises(KeyboardInterrupt):
            _ = self.land_batch([original])
        unpublished = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("rev-parse", "HEAD^2"), first)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
        self.executable(self.bin / "checkpoint-test", STUB)

        changed = self.land_batch([original, self.batch_line("beta", "2", second)])
        self.assertEqual(changed.returncode, 1, changed.stdout + changed.stderr)
        self.assertIn("reset the merge branch to its pushed tip, then start a fresh batch", changed.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), unpublished)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)

        equivalent = "  " + original.replace("alpha 2", "'alpha' 2", 1)
        same = self.land_batch([equivalent])
        self.assert_restarted(same, unpublished, [first])

    def assert_rolled_back(self, start: str) -> None:
        self.assertEqual(self.git("rev-parse", "HEAD"), start)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertFalse((self.checkout / ".git/MERGE_HEAD").exists())
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
        self.assertFalse(self.batch_record().exists())
        self.assertEqual(self.receipts(), [])

    def prepare_row_drop(self, *, dependent: bool = False) -> tuple[str, str, str, list[str]]:
        self.promotions = str(self.promote)
        self.production_doc(merge_tests_line="- **Merge tests:** "
                            + "`python3 scripts/production/gate.py --tests-only` and `checkpoint-test`")
        self.env.update(GATE_STATE_DIR=str(self.root / "gate-state"), BUILDLOG_DIR=str(self.root / "buildlog"))
        start = self.git("rev-parse", "HEAD")
        alpha = self.checkpoint("src/drop-alpha.txt", "alpha fault\n")
        if dependent:
            _ = self.git("merge", "--ff-only", alpha, cwd=self.other)
        beta = self.beta_checkpoint("src/keep-beta.txt", "beta change\n")
        return start, alpha, beta, [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]

    def row_drop_gate(self, runs: list[RowDropRun], *, both_red: bool = False, survivor_red: bool = False,
                      move_main: bool = False, resumed: bool = False) -> Callable[..., subprocess.CompletedProcess[str]]:
        run_test_command = checkpoint_gate.run_test_command

        def run(command: list[str], folder: Path, *, merge_head: str = "",
                raise_start_errors: bool = False) -> subprocess.CompletedProcess[str]:
            if not checkpoint_gate.runs_gate(command):
                return run_test_command(command, folder, merge_head=merge_head, raise_start_errors=raise_start_errors)
            probe = "--module" in command
            if probe:
                self.assertNotEqual(folder, self.checkout)
                self.assertEqual(command[command.index("--module") + 1:], [RED_MODULE])
                self.assertIn("--tests-only", command)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin),
                                 self.git("rev-parse", "origin/production"))
            alpha = (folder / "src/drop-alpha.txt").exists()
            beta = (folder / "src/keep-beta.txt").exists()
            main = (folder / "src/main-moved.txt").exists()
            runs.append(RowDropRun(probe, alpha, beta, main))
            red = alpha or both_red and beta or (folder / "src/base-red.txt").exists()
            if not probe and beta and not alpha:
                expected_rows = {"alpha 2", "beta 2"} if resumed else {"beta 2"}
                self.assertEqual(set(land_runs.running_lands().values()), expected_rows)
                if move_main and not main:
                    _ = self.push_main_change("src/main-moved.txt", "new main change\n")
                red = red or survivor_red
            output = f"--- {RED_MODULE} exit=1 ---\nfixture test failure\n" if red else ""
            return subprocess.CompletedProcess(command, int(red), output, "")

        return run

    @contextmanager
    def mock_row_drop_gate(self, run: Callable[..., subprocess.CompletedProcess[str]]) -> Generator[None]:
        def run_probes(launches: list[checkpoint_gate.GateStepLaunch]) -> tuple[subprocess.CompletedProcess[str], ...]:
            return tuple(run(launch.command, launch.folder) for launch in launches)

        with (patch.object(checkpoint_gate, "run_test_command", side_effect=run),
              patch.object(checkpoint_gate, "run_gate_step_commands", side_effect=run_probes)):
            yield

    def test_batch_probes_start_together_on_the_checkpoint_gate_targets(self) -> None:
        start, _, beta, rows = self.prepare_row_drop()
        runs: list[RowDropRun] = []
        gate = self.row_drop_gate(runs)
        events: list[str] = []
        named: list[bool] = []
        popen = cast(Callable[..., object], subprocess.Popen)
        gate_targets = checkpoint_gate.checkpoint_gate_targets

        def select(command: list[str], folder: Path) -> tuple[str, ...]:
            # Only the probes select AWS here; other steps keep their real selection.
            return ("aws", "natedev") if "--module" in command else gate_targets(command, folder)

        class Supervisor:
            """Stand in for one copies.py gate-step supervisor."""

            def __init__(self, command: list[str], folder: Path) -> None:
                self.command: list[str] = command
                self.folder: Path = folder
                self.returncode: int | None = None

            def __enter__(self) -> Supervisor:
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def communicate(self) -> tuple[str, str]:
                result = gate(self.command, self.folder)
                events.append("end")
                self.returncode = result.returncode
                return result.stdout, result.stderr

        def supervise(command: list[str], *arguments: object, **options: object) -> object:
            if "gate-step" not in command:
                return popen(command, *arguments, **options)
            events.append("start")
            named.append("--targets" in command)
            return Supervisor(command, Path(str(options["cwd"])))

        with (patch.object(checkpoint_gate, "run_test_command", side_effect=gate),
              patch.object(checkpoint_gate, "checkpoint_gate_targets", side_effect=select),
              patch.object(subprocess, "Popen", side_effect=supervise)):
            result = self.land_batch(rows)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        _ = self.assert_landed(start, [beta])
        # The main probe ends before the row probes start, both row probes start before either ends,
        # and main runs again before the drop.
        self.assertEqual(events, ["start", "end"] + ["start"] * 2 + ["end"] * 2 + ["start", "end"])
        # gate-step selects the configured targets itself; a caller-named list needs a showrunner (List 845).
        self.assertEqual(named, [False] * 4)
        self.assertEqual(runs[1], RowDropRun(True, False, False, False))
        self.assertCountEqual(runs[2:4], [RowDropRun(True, True, False, False), RowDropRun(True, False, True, False)])
        self.assertEqual(runs[4], RowDropRun(True, False, False, False))

    def test_persistent_red_drops_only_its_owner_and_full_gates_survivors(self) -> None:
        start, _, beta, rows = self.prepare_row_drop()
        runs: list[RowDropRun] = []
        with self.mock_row_drop_gate(self.row_drop_gate(runs)):
            result = self.land_batch(rows)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        _ = self.assert_landed(start, [beta])
        self.assertEqual(runs[0], RowDropRun(False, True, True, False))
        self.assertEqual(runs[1], RowDropRun(True, False, False, False))
        self.assertCountEqual(runs[2:4], [RowDropRun(True, True, False, False), RowDropRun(True, False, True, False)])
        self.assertEqual(runs[4:], [RowDropRun(True, False, False, False), RowDropRun(False, False, True, False)])
        self.assertEqual(self.events("checkpoint-test"), [[]])

    def test_red_base_or_two_red_rows_keeps_todays_stop(self) -> None:
        for red_base in (True, False):
            with self.subTest(red_base=red_base):
                shutil.rmtree(self.root)
                _ = shutil.copytree(self.fixture_snapshot, self.root)
                self.bind_fixture(self.root)
                start, _, _, rows = self.prepare_row_drop()
                if red_base:
                    _ = self.push_main_change("src/base-red.txt", "base fault\n")
                runs: list[RowDropRun] = []
                with self.mock_row_drop_gate(self.row_drop_gate(runs, both_red=not red_base)):
                    result = self.land_batch(rows)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assert_rolled_back(start)
                self.assertEqual(runs[1:2], [RowDropRun(True, False, False, False)])
                # A red main ends the batch before the row probes start.
                self.assertEqual(len(runs), 2 if red_base else 4)
                self.assertIn("send alpha:", result.stdout)
                self.assertIn("send beta:", result.stdout)

    def test_main_probe_runs_again_before_a_drop(self) -> None:
        start, _, _, rows = self.prepare_row_drop()
        gate = self.row_drop_gate([])
        main_probes: list[Path] = []

        def turn_main_red(command: list[str], folder: Path, *, merge_head: str = "",
                          raise_start_errors: bool = False) -> subprocess.CompletedProcess[str]:
            result = gate(command, folder, merge_head=merge_head, raise_start_errors=raise_start_errors)
            if ("--module" in command and not (folder / "src/drop-alpha.txt").exists()
                    and not (folder / "src/keep-beta.txt").exists()):
                main_probes.append(folder)
                if len(main_probes) == 2:
                    # A test that reads the clock turns red on main after the first main probe.
                    return subprocess.CompletedProcess(command, 1, f"--- {RED_MODULE} exit=1 ---\nclock fault\n", "")
            return result

        with self.mock_row_drop_gate(turn_main_red):
            result = self.land_batch(rows)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assert_rolled_back(start)
        self.assertEqual(len(main_probes), 2)
        self.assertNotIn("batch: dropped", result.stdout)
        self.assertIn(f"red: held — the red modules {RED_MODULE} also fail on main", result.stdout)

    def test_red_main_ends_the_batch_and_names_main_not_a_row(self) -> None:
        start, _, _, rows = self.prepare_row_drop()
        _ = self.push_main_change("src/base-red.txt", "base fault\n")
        runs: list[RowDropRun] = []
        with self.mock_row_drop_gate(self.row_drop_gate(runs)):
            result = self.land_batch(rows)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assert_rolled_back(start)
        # The batch gate and one main probe ran; no row probe started.
        self.assertEqual(runs, [RowDropRun(False, True, True, False), RowDropRun(True, False, False, False)])
        self.assertIn(f"red: held — the red modules {RED_MODULE} also fail on main", result.stdout)
        for unit in ("alpha", "beta"):
            notice, = (line for line in result.stdout.splitlines() if line.startswith(f"send {unit}:"))
            self.assertIn("send this checkpoint again after the main repair", notice)
            self.assertNotIn("this row's tests include", notice)

    def test_a_stop_signal_resets_the_checkout_to_the_pushed_tip(self) -> None:
        start, _, _, rows = self.prepare_row_drop()
        gate = self.row_drop_gate([])
        before = signal.getsignal(signal.SIGTERM)

        def stop(command: list[str], folder: Path, *, merge_head: str = "",
                 raise_start_errors: bool = False) -> subprocess.CompletedProcess[str]:
            if checkpoint_gate.runs_gate(command) and "--module" not in command:
                handler = signal.getsignal(signal.SIGTERM)
                if handler is before or not callable(handler):
                    self.fail("the batch run has no stop handler")
                # The stop of a detached run sends SIGTERM while the batch gate runs.
                handler(signal.SIGTERM, None)
            return gate(command, folder, merge_head=merge_head, raise_start_errors=raise_start_errors)

        with self.mock_row_drop_gate(gate), patch.object(checkpoint_gate, "run_test_command", side_effect=stop):
            result = self.land_batch(rows)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("batch: stopped — the batch run was stopped", result.stdout)
        self.assertIn("send alpha:", result.stdout)
        self.assertIn("send beta:", result.stdout)
        self.assert_rolled_back(start)
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_a_stop_signal_in_the_module_probes_resets_the_checkout_to_the_pushed_tip(self) -> None:
        start, _, _, rows = self.prepare_row_drop()
        gate = self.row_drop_gate([])

        def stop(command: list[str], folder: Path, *, merge_head: str = "",
                 raise_start_errors: bool = False) -> subprocess.CompletedProcess[str]:
            if "--module" in command:
                handler = signal.getsignal(signal.SIGTERM)
                if not callable(handler):
                    self.fail("the batch run has no stop handler")
                # The bugU stop sent SIGTERM while the module probes ran.
                handler(signal.SIGTERM, None)
            return gate(command, folder, merge_head=merge_head, raise_start_errors=raise_start_errors)

        with self.mock_row_drop_gate(stop):
            result = self.land_batch(rows)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("batch: stopped — the batch run was stopped", result.stdout)
        self.assert_rolled_back(start)

    def test_a_stop_signal_in_a_resumed_batch_resets_the_checkout_to_the_pushed_tip(self) -> None:
        self.promotions = str(self.promote)
        self.production_doc()
        start = self.git("rev-parse", "HEAD")
        alpha = self.checkpoint("src/alpha.txt", "alpha change\n")
        beta = self.beta_checkpoint("src/beta.txt", "beta change\n")
        rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
        with (patch.object(merge_checkpoint, "prepare_checkpoint", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            _ = self.land_batch(rows)
        self.assertEqual([self.git("rev-parse", "HEAD^1^2"), self.git("rev-parse", "HEAD^2")], [alpha, beta])

        def stop(*_: object, **_kwargs: object) -> tuple[str, ...]:
            # The stop of a detached run sends SIGTERM while the resumed rows wait for their gate.
            handler = signal.getsignal(signal.SIGTERM)
            if not callable(handler):
                self.fail("the batch run has no stop handler")
            handler(signal.SIGTERM, None)
            return ()

        with patch.object(merge_checkpoint, "prepare_checkpoint", side_effect=stop):
            result = self.land_batch(rows)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("batch: restart — no test run ended green on", result.stdout)
        self.assertIn("batch: stopped — the batch run was stopped", result.stdout)
        self.assertIn("send alpha:", result.stdout)
        self.assertIn("send beta:", result.stdout)
        self.assert_rolled_back(start)

    def interrupted_batch(self) -> tuple[str, str, str, list[str]]:
        """Two rows whose batch stops after the merges, before any test run."""
        self.promotions = str(self.promote)
        self.production_doc()
        start = self.git("rev-parse", "HEAD")
        alpha = self.checkpoint("src/alpha.txt", "alpha change\n")
        beta = self.beta_checkpoint("src/beta.txt", "beta change\n")
        rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
        return start, alpha, beta, rows

    def test_a_rerun_without_a_green_test_run_merges_and_tests_every_row_again(self) -> None:
        start, alpha, beta, rows = self.interrupted_batch()
        with (patch.object(merge_checkpoint, "prepare_checkpoint", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            _ = self.land_batch(rows)
        untested = self.git("rev-parse", "HEAD")
        self.assertEqual([self.git("rev-parse", "HEAD^1^2"), self.git("rev-parse", "HEAD^2")], [alpha, beta])
        self.assertNotIn("green", self.batch_record().read_text())

        with patch.object(merge_checkpoint, "run_batch_tests", wraps=merge_checkpoint.run_batch_tests) as tests:
            result = self.land_batch(rows)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"batch: restart — no test run ended green on {untested}", result.stdout)
        self.assertNotIn("is already merged", result.stdout)
        self.assertEqual(tests.call_count, 1)
        _ = self.assert_landed(start, [alpha, beta])

    def test_a_rerun_after_a_green_test_run_publishes_the_tested_commit_without_tests(self) -> None:
        start, _, _, rows = self.interrupted_batch()
        with (patch.object(merge_checkpoint, "publish_checkpoint", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            _ = self.land_batch(rows)
        green = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
        self.assertTrue(self.batch_record().read_text().endswith(f"in-flight\t-\ngreen\t{green}\n"))

        with patch.object(merge_checkpoint, "run_batch_tests", wraps=merge_checkpoint.run_batch_tests) as tests:
            result = self.land_batch(rows)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"batch: resume — a test run ended green on {green}; publishing that commit", result.stdout)
        self.assertIn(f"test: ok — a batch test run ended green on {green}", result.stdout)
        self.assertEqual(tests.call_count, 0)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), green)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), green)

    def test_a_green_record_for_another_commit_never_publishes_and_keeps_an_operator_commit(self) -> None:
        start, _, _, rows = self.interrupted_batch()
        with (patch.object(merge_checkpoint, "publish_checkpoint", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            _ = self.land_batch(rows)
        _ = self.git("commit", "--allow-empty", "-m", "operator commit after the green run")
        moved = self.git("rev-parse", "HEAD")

        with patch.object(merge_checkpoint, "run_batch_tests", wraps=merge_checkpoint.run_batch_tests) as tests:
            result = self.land_batch(rows)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"batch: held — could not start the batch again: {moved}", result.stdout)
        self.assertIn("send alpha:", result.stdout)
        self.assertIn("send beta:", result.stdout)
        self.assertEqual(tests.call_count, 0)
        self.assertEqual(self.git("rev-parse", "HEAD"), moved)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)

    def test_survivor_with_dropped_ancestor_keeps_todays_stop(self) -> None:
        start, alpha, beta, rows = self.prepare_row_drop(dependent=True)
        self.assertEqual(self.git("merge-base", alpha, beta), alpha)
        runs: list[RowDropRun] = []
        with self.mock_row_drop_gate(self.row_drop_gate(runs)):
            result = self.land_batch(rows)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assert_rolled_back(start)
        self.assertIn("send alpha:", result.stdout)
        self.assertIn("send beta:", result.stdout)
        self.assertIn("ancestor", result.stdout)

    def test_survivor_gate_red_prevents_publication(self) -> None:
        start, _, _, rows = self.prepare_row_drop()
        runs: list[RowDropRun] = []
        with self.mock_row_drop_gate(self.row_drop_gate(runs, survivor_red=True)):
            result = self.land_batch(rows)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assert_rolled_back(start)
        self.assertEqual(runs[-1], RowDropRun(False, False, True, False))
        self.assertEqual(sum(run.probe for run in runs), 4)
        self.assertEqual(result.stdout.count("send alpha:"), 1)
        self.assertEqual(result.stdout.count("send beta:"), 1)

    def test_an_interrupted_red_batch_merges_and_tests_all_rows_again(self) -> None:
        for survivors, beta_first in ((False, False), (True, False), (True, True)):
            with self.subTest(survivors=survivors, beta_first=beta_first):
                shutil.rmtree(self.root)
                _ = shutil.copytree(self.fixture_snapshot, self.root)
                self.bind_fixture(self.root)
                start, alpha, beta, rows = self.prepare_row_drop()
                if beta_first:
                    rows.reverse()
                runs: list[RowDropRun] = []
                gate = self.row_drop_gate(runs)

                def interrupt(command: list[str], folder: Path, *, merge_head: str = "",
                              raise_start_errors: bool = False) -> subprocess.CompletedProcess[str]:
                    if (checkpoint_gate.runs_gate(command) and "--module" not in command
                            and (not survivors or not (folder / "src/drop-alpha.txt").exists())):
                        raise KeyboardInterrupt
                    return gate(command, folder, merge_head=merge_head, raise_start_errors=raise_start_errors)

                with self.mock_row_drop_gate(gate):
                    with (patch.object(checkpoint_gate, "run_test_command", side_effect=interrupt),
                          self.assertRaises(KeyboardInterrupt)):
                        _ = self.land_batch(rows)
                    record = self.batch_record()
                    if survivors:
                        self.assertEqual(self.git("rev-parse", "HEAD^2"), beta)
                        recorded = record.read_text().splitlines()
                        expected = [beta, alpha] if beta_first else [alpha, beta]
                        self.assertEqual([line.split("\t", 1)[0] for line in recorded], [*expected, "in-flight"])
                    self.assertNotIn("\ndrop\t", record.read_text())
                    self.assertNotIn("\ngreen\t", record.read_text())
                    self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
                    untested = self.git("rev-parse", "HEAD")
                    runs.clear()
                    retry = self.land_batch(rows)
                self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
                self.assertIn(f"batch: restart — no test run ended green on {untested}", retry.stdout)
                self.assertNotIn("is already merged", retry.stdout)
                self.assertIn("batch: dropped — alpha phase 2", retry.stdout)
                self.assertEqual(runs[0], RowDropRun(False, True, True, False))
                self.assertEqual(runs[-1], RowDropRun(False, False, True, False))
                self.assertEqual(sum(run.probe for run in runs), 4)
                _ = self.assert_landed(start, [beta])
                self.assertFalse(record.exists())

    def test_crash_resume_of_partial_batch_red_stops_all_rows(self) -> None:
        start, alpha, beta, rows = self.prepare_row_drop()
        runs: list[RowDropRun] = []
        merge = merge_checkpoint.merge

        def interrupt(
            request: merge_checkpoint.MergeRequest, *,
            batch_checkout: merge_checkpoint.ResetBatchCheckout | merge_checkpoint.KeepBatchCheckout,
        ) -> str:
            assert isinstance(batch_checkout, merge_checkpoint.ResetBatchCheckout)
            if batch_checkout.dropped_commit:
                self.assertEqual(batch_checkout.dropped_commit, alpha)
                self.assertEqual(request.commit, beta)
                self.assertEqual(self.git("rev-parse", "HEAD"), start)
                self.assertFalse((self.checkout / ".git/MERGE_HEAD").exists())
                raise KeyboardInterrupt
            return merge(request, batch_checkout=batch_checkout)

        with self.mock_row_drop_gate(self.row_drop_gate(runs)):
            with (patch.object(merge_checkpoint, "merge", side_effect=interrupt),
                  self.assertRaises(KeyboardInterrupt)):
                _ = self.land_batch(rows)
            record = self.batch_record()
            saved = record.read_text() if record.exists() else ""
            self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
            runs.clear()
            resend = self.land_batch(rows)

        self.assertEqual(resend.returncode, 1, resend.stdout + resend.stderr)
        self.assertEqual(saved.splitlines(), [f"{alpha}\t{rows[0]}", f"{beta}\t{rows[1]}", "in-flight\t-"])
        self.assertIn("send alpha:", resend.stdout)
        self.assertIn("send beta:", resend.stdout)
        self.assertNotIn("batch: dropped", resend.stdout)
        self.assertEqual(runs, [RowDropRun(False, True, True, False)])
        self.assert_rolled_back(start)

    def test_dropped_row_gets_result_send_line_and_kept_log(self) -> None:
        _, alpha, beta, rows = self.prepare_row_drop()
        with self.mock_row_drop_gate(self.row_drop_gate([])):
            result = self.land_batch(rows)
        with patch.dict("os.environ", self.env):
            results = land_runs.last_results()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"batch: dropped — alpha phase 2 ({alpha[:12]})", result.stdout.splitlines())
        self.assertFalse(results[alpha]["landed"])
        self.assertEqual(results[alpha]["state"], "dropped")
        self.assertIn(RED_MODULE, results[alpha]["detail"])
        self.assertTrue(results[beta]["landed"])
        log, = (self.root / "buildlog").rglob("*.log.gz")
        self.assertIn("fixture test failure", gzip.decompress(log.read_bytes()).decode())
        notice, = (line for line in result.stdout.splitlines() if line.startswith("send alpha:"))
        self.assertIn(str(log), notice)
        self.assertIn(str(log), results[alpha]["detail"])

    def test_failed_probe_log_save_rolls_back_the_batch(self) -> None:
        start, _, _, rows = self.prepare_row_drop()
        with (self.mock_row_drop_gate(self.row_drop_gate([])),
              patch.object(build_record, "keep_log", side_effect=OSError("log write refused"))):
            result = self.land_batch(rows)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("could not keep the batch test log: log write refused", result.stdout)
        self.assert_rolled_back(start)

    def test_main_move_requires_survivor_retest(self) -> None:
        _, _, beta, rows = self.prepare_row_drop()
        runs: list[RowDropRun] = []
        with self.mock_row_drop_gate(self.row_drop_gate(runs, move_main=True)):
            result = self.land_batch(rows)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(runs[-2:], [RowDropRun(False, False, True, False), RowDropRun(False, False, True, True)])
        self.assertEqual(self.events("checkpoint-test"), [[], []])
        main = self.git("rev-parse", "HEAD^2")
        self.assertEqual([row["source_checkpoint"] for row in self.receipts()], [beta, main])
        self.assertEqual(self.git("show", "HEAD:src/main-moved.txt"), "new main change")

    def assert_red_batch(self, result: subprocess.CompletedProcess[str], alpha: str, beta: str) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
        self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"], result.stdout)
        self.assertIn(f"phase 2 ({alpha[:12]}): this row's tests include a red step", notices[0])
        self.assertIn(f"phase 2 ({beta[:12]}): this row's tests include no reported red step", notices[1])
        for notice in notices:
            self.assertIn("package alpha-proof", notice)
            self.assertIn(str(self.state / f"merge_{alpha[:7]}_test.log"), notice)
        self.assertEqual(self.events("verify.sh"), [["test", "alpha-proof"]])
        self.assertEqual(self.events("checkpoint-test"), [])

    def test_red_batch_returns_both_rows_and_the_next_item_merges(self) -> None:
        self.promotions = str(self.promote)
        self.production_doc()
        start = self.git("rev-parse", "HEAD")
        alpha = self.checkpoint("crates/alpha-proof/Cargo.toml",
                                '[package]\nname = "alpha-proof"\nversion = "0.1.0"\n')
        beta = self.beta_checkpoint("src/beta.txt", "clean beta change\n")
        (self.state / "fail-always-test-alpha-proof").touch()

        result = self.land_batch([self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)])

        self.assert_red_batch(result, alpha, beta)
        self.assert_rolled_back(start)
        next_item = self.land_batch([self.batch_line("beta", "2", beta)])
        self.assertEqual(next_item.returncode, 0, next_item.stdout + next_item.stderr)
        _ = self.assert_landed(start, [beta])

    def test_restarted_batch_returns_both_rows_after_one_red_test(self) -> None:
        self.promotions = str(self.promote)
        self.production_doc()
        start = self.git("rev-parse", "HEAD")
        alpha = self.checkpoint("crates/alpha-proof/Cargo.toml",
                                '[package]\nname = "alpha-proof"\nversion = "0.1.0"\n')
        beta = self.beta_checkpoint("src/beta.txt", "clean beta change\n")
        rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
        with (patch.object(merge_checkpoint, "prepare_checkpoint", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            _ = self.land_batch(rows)
        self.assertEqual([self.git("rev-parse", "HEAD^1^2"), self.git("rev-parse", "HEAD^2")], [alpha, beta])
        self.assertTrue(self.batch_record().exists())
        self.assertEqual(self.events("verify.sh"), [])
        (self.state / "fail-always-test-alpha-proof").touch()

        result = self.land_batch(rows)

        self.assertIn("batch: restart — no test run ended green on", result.stdout)
        self.assert_red_batch(result, alpha, beta)
        self.assert_rolled_back(start)
        next_item = self.land_batch([self.batch_line("beta", "2", beta)])
        self.assertEqual(next_item.returncode, 0, next_item.stdout + next_item.stderr)
        _ = self.assert_landed(start, [beta])

    def test_a_failed_validation_keeps_its_formatter_commit_out_of_the_checkout(self) -> None:
        self.promotions = str(self.promote)
        self.push = "validate_and_push"
        self.production_doc()
        start = self.git("rev-parse", "HEAD")
        alpha = self.checkpoint("src/formatter-trigger.txt", "format this\n")
        beta = self.beta_checkpoint("src/beta.txt", "clean beta change\n")
        write_stdlib_tool(self.bin / "validate_and_push.sh", VALIDATION_STUB + r'''
import subprocess
trigger = Path("src/formatter-trigger.txt")
if not trigger.is_file():
    raise SystemExit(0)
trigger.write_text("formatted\n")
subprocess.run(["git", "commit", "-am", "Format alpha"], check=True, timeout=TEST_HANG_GUARD_SECS)
trigger.write_text("formatted again\n")
subprocess.run(["git", "commit", "--amend", "-a", "--no-edit"], check=True, timeout=TEST_HANG_GUARD_SECS)
formatter = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, timeout=TEST_HANG_GUARD_SECS)
(state / "formatter-tip").write_text(formatter.strip())
print("=== STEP: taplo ===", flush=True)
print("error: invalid TOML", file=sys.stderr, flush=True)
raise SystemExit(1)
''')

        result = self.land_batch([self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)])

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        # Validation runs in a private copy, so its formatter commit never enters the checkout.
        formatter = (self.state / "formatter-tip").read_text()
        self.assertNotEqual(merge_checkpoint.git(self.checkout, "cat-file", "-e", f"{formatter}^{{commit}}").returncode, 0)
        self.assertIn("error: invalid TOML", result.stdout)
        notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
        self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"])
        self.assertEqual(len(self.events("validate_and_push.sh")), 1)
        self.assert_rolled_back(start)
        next_item = self.land_batch([self.batch_line("beta", "2", beta)])
        self.assertEqual(next_item.returncode, 0, next_item.stdout + next_item.stderr)
        _ = self.assert_landed(start, [beta])

    def test_an_operator_commit_during_batch_validation_never_reaches_origin(self) -> None:
        self.push = "validate_and_push"
        self.production_doc()
        start = self.git("rev-parse", "HEAD")
        alpha = self.checkpoint("src/formatter-trigger.txt", "format this\n")
        beta = self.beta_checkpoint("src/beta.txt", "clean beta change\n")
        # List 1122: an operator commits in the showrunner checkout while validation runs in its copy.
        write_stdlib_tool(self.bin / "validate_and_push.sh", VALIDATION_STUB + r'''
import subprocess
Path("src/formatter-trigger.txt").write_text("formatted\n")
subprocess.run(["git", "commit", "-am", "Format alpha"], check=True, timeout=TEST_HANG_GUARD_SECS)
''' + f'''
subprocess.run(["git", "-C", {str(self.checkout)!r}, "commit", "--allow-empty", "-m", "Operator commit"],
               check=True, timeout=TEST_HANG_GUARD_SECS)
''')

        result = self.land_batch([self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)])

        self.assertEqual(result.returncode, 77, result.stdout + result.stderr)
        self.assertIn("publication cancelled because the tree changed", result.stdout)
        self.assertEqual(self.git("log", "-1", "--format=%s"), "Operator commit")
        self.assertNotIn("Format alpha", self.git("log", "--format=%s"))
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
        self.assertEqual(self.events("push_direct.sh"), [])

    def test_a_branch_switch_during_validation_cancels_publication(self) -> None:
        for switch in self.batch_cases(("-c operator", "--detach")):
            with self.subTest(switch=switch):
                self.push = "validate_and_push"
                self.production_doc()
                start = self.git("rev-parse", "HEAD")
                alpha = self.checkpoint("src/formatter-trigger.txt", "format this\n")
                beta = self.beta_checkpoint("src/beta.txt", "clean beta change\n")
                # An operator switches the showrunner checkout while validation runs in its copy.
                write_stdlib_tool(self.bin / "validate_and_push.sh", VALIDATION_STUB + r'''
import subprocess
Path("src/formatter-trigger.txt").write_text("formatted\n")
subprocess.run(["git", "commit", "-am", "Format alpha"], check=True, timeout=TEST_HANG_GUARD_SECS)
''' + f'''
subprocess.run(["git", "-C", {str(self.checkout)!r}, "switch", *{switch.split()!r}], check=True, timeout=TEST_HANG_GUARD_SECS)
''')

                result = self.land_batch([self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)])

                self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "production"))
                self.assertNotIn("Format alpha", self.git("log", "--format=%s"))
                self.assertEqual(self.git("branch", "--show-current"), "operator" if switch == "-c operator" else "")
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
                self.assertEqual(result.returncode, 77, result.stdout + result.stderr)

    def test_batch_stop_keeps_the_gate_failure_and_notifies_pending_rows(self) -> None:
        cases = ("invalid result log", "completed later row", "reset fails", "later merge parent")
        for case in self.batch_cases(cases):
            with self.subTest(case=case):
                self.promotions = str(self.promote)
                self.production_doc()
                self.env["GATE_STATE_DIR"] = str(self.root / "merge-gate")
                with patch.dict("os.environ", self.env):
                    results = land_runs.results_path()
                start = self.git("rev-parse", "HEAD")
                alpha = self.checkpoint("crates/alpha-proof/Cargo.toml",
                                        '[package]\nname = "alpha-proof"\nversion = "0.1.0"\n')
                beta = self.beta_checkpoint("src/beta.txt", "clean beta change\n")
                alpha_row = self.batch_line("alpha", "2", alpha)
                beta_row = self.batch_line("beta", "2", beta)
                rows = [alpha_row, beta_row]
                expected = ["send alpha", "send beta"]
                rollback_tip = start
                beta_result: land_runs.LandResult | None = None
                if case == "invalid result log":
                    results.parent.mkdir(parents=True)
                    _ = results.write_bytes(b"\xff\n")
                elif case == "completed later row":
                    with (patch.object(merge_checkpoint, "finish_checkpoint", side_effect=KeyboardInterrupt),
                          self.assertRaises(KeyboardInterrupt)):
                        _ = self.land_batch(rows)
                    completed = self.land_batch([beta_row])
                    self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
                    rollback_tip = self.git("rev-parse", "HEAD")
                    with patch.dict("os.environ", self.env):
                        beta_result = land_runs.last_results()[beta]
                    self.assertTrue(beta_result["landed"])
                    _ = self.push_main_change("crates/alpha-proof/src/lib.rs", "pub fn main_fix() {}\n")
                    (self.state / "events.jsonl").unlink()
                    expected = ["send alpha"]
                elif case == "later merge parent":
                    later = self.checkpoint("src/later.txt", "change outside the package\n")
                    rows.insert(1, self.batch_line("alpha", "3", later))
                    expected.insert(1, "send alpha")
                    with (patch.object(merge_checkpoint, "prepare_checkpoint", side_effect=KeyboardInterrupt),
                          self.assertRaises(KeyboardInterrupt)):
                        _ = self.land_batch(rows)
                    self.assertEqual(self.git("rev-parse", "HEAD^1^2"), later)

                (self.state / "fail-always-test-alpha-proof").touch()
                if case == "reset fails":
                    with patch.object(merge_checkpoint, "reset_batch", side_effect=OSError("fixture reset failed")):
                        result = self.land_batch(rows)
                else:
                    result = self.land_batch(rows)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
                self.assertEqual([line.split(":", 1)[0] for line in notices], expected, result.stdout)
                self.assertTrue(all("package alpha-proof" in line for line in notices), result.stdout)
                self.assertEqual(self.events("verify.sh"), [["test", "alpha-proof"]])
                self.assertEqual(self.events("checkpoint-test"), [])
                if case == "invalid result log":
                    self.assertEqual(results.read_bytes(), b"\xff\n")
                    self.assertEqual(result.stdout.count("land result: not recorded"), 2)
                    self.assertLess(result.stdout.index(notices[-1]), result.stdout.index("land result: not recorded"))
                elif case == "completed later row":
                    with patch.dict("os.environ", self.env):
                        self.assertEqual(land_runs.last_results()[beta], beta_result)
                elif case == "reset fails":
                    self.assertIn("red: failed — package alpha-proof failed", result.stdout)
                    warning = "rollback failed: fixture reset failed"
                    self.assertIn(warning, result.stdout)
                    self.assertLess(result.stdout.index(notices[-1]), result.stdout.index(warning))
                    self.assertEqual(self.git("rev-parse", "HEAD^2"), beta)
                    self.assertTrue(self.batch_record().exists())
                    continue
                elif case == "later merge parent":
                    self.assertIn("this row's tests include no reported red step", notices[1])

                if case == "completed later row":
                    self.assertEqual(self.git("rev-parse", "HEAD"), rollback_tip)
                    self.assertFalse(self.batch_record().exists())
                    (self.state / "fail-always-test-alpha-proof").unlink()
                    next_checkpoint = self.beta_checkpoint("src/independent.txt", "independent beta change\n")
                    next_item = self.land_batch([self.batch_line("beta", "3", next_checkpoint)])
                    self.assertEqual(next_item.returncode, 0, next_item.stdout + next_item.stderr)
                    self.assertEqual(self.git("show", "origin/production:src/independent.txt"), "independent beta change")
                else:
                    self.assert_rolled_back(rollback_tip)
                    next_item = self.land_batch([beta_row])
                    self.assertEqual(next_item.returncode, 0, next_item.stdout + next_item.stderr)
                    _ = self.assert_landed(start, [beta])

    def test_resumed_batch_red_retest_uses_the_tested_tip_for_rollback(self) -> None:
        for change in self.batch_cases(("dirty file", "operator commit", "clean checkout")):
            with self.subTest(change=change):
                start = self.git("rev-parse", "HEAD")
                alpha = self.checkpoint()
                beta = self.beta_checkpoint("src/beta.txt", "clean beta change\n")
                rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
                with (patch.object(merge_checkpoint, "prepare_checkpoint", side_effect=KeyboardInterrupt),
                      self.assertRaises(KeyboardInterrupt)):
                    _ = self.land_batch(rows)
                initial_tip = self.git("rev-parse", "HEAD")
                main = self.push_main_change("main-retest.txt", "changes that require a retest\n")
                _ = self.git("update-ref", "refs/heads/main", start, cwd=self.origin)
                self.executable(self.bin / "checkpoint-test", STUB + f'''
import subprocess
if not Path("main-retest.txt").exists():
    subprocess.run(["git", "-C", {str(self.root / "main-fix-writer")!r}, "push", "origin", "main"],
                   check=True, timeout=TEST_HANG_GUARD_SECS)
    raise SystemExit(0)
tested_tip = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, timeout=TEST_HANG_GUARD_SECS)
(state / "retest-tip").write_text(tested_tip.strip())
if {change!r} == "dirty file":
    Path("main-retest.txt").write_text("operator edit\\n")
elif {change!r} == "operator commit":
    subprocess.run(["git", "commit", "--allow-empty", "-m", "Operator commit"],
                   check=True, timeout=TEST_HANG_GUARD_SECS)
raise SystemExit(1)
''')

                result = self.land_batch(rows)

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(self.events("checkpoint-test"), [[], []])
                tested_tip = (self.state / "retest-tip").read_text()
                self.assertNotEqual(tested_tip, initial_tip)
                self.assertEqual(self.git("rev-parse", f"{tested_tip}^2"), main)
                notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
                self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"])
                self.assertIn("red: failed — merge test 1 failed", result.stdout)
                for notice in notices:
                    self.assertIn("this row's tests include a red step; repair merge test 1", notice)
                    self.assertIn(str(self.state / f"merge_{alpha[:7]}_test.log"), notice)
                if change == "clean checkout":
                    self.assertNotIn("rollback failed:", result.stdout)
                    self.assert_rolled_back(start)
                    continue
                warning = result.stdout.split("rollback failed:", 1)
                self.assertEqual(len(warning), 2, result.stdout)
                self.assertIn(notices[-1], warning[0])
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
                if change == "dirty file":
                    self.assertIn("main-retest.txt", warning[1])
                    self.assertEqual(self.git("rev-parse", "HEAD"), tested_tip)
                    self.assertEqual((self.checkout / "main-retest.txt").read_text(), "operator edit\n")
                else:
                    self.assertIn(f"HEAD moved from {tested_tip}", warning[1])
                    self.assertEqual(self.git("show", "-s", "--format=%s", "HEAD"), "Operator commit")
                    self.assertEqual(self.git("rev-parse", "HEAD^"), tested_tip)

    def test_a_restart_keeps_an_operator_merge_of_a_pending_row_open(self) -> None:
        start = self.git("rev-parse", "HEAD")
        _ = self.checkpoint("src/alpha.txt", "alpha first change\n", push=False)
        alpha = self.checkpoint("src/beta.txt", "alpha second change\n")
        _ = self.beta_checkpoint("src/alpha.txt", "beta first change\n")
        beta = self.beta_checkpoint("src/beta.txt", "beta second change\n")
        rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
        untested = self.interrupt_batch_before_row(rows, beta)
        self.assertEqual(self.git("rev-parse", "HEAD^2"), alpha)
        conflict = subprocess.run(["git", "merge", "--no-ff", "--no-commit", beta], cwd=self.checkout, env=self.env,
                                  capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(conflict.returncode, 1, conflict.stdout + conflict.stderr)
        self.write(self.checkout, "src/alpha.txt", "operator resolution\n")
        _ = self.git("add", "src/alpha.txt")
        saved_index = (self.checkout / ".git/index").read_bytes()

        result = self.land_batch(rows)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"batch: held — could not start the batch again: the batch left the operator merge open: {beta}",
                      result.stdout)
        notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
        self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"])
        self.assertEqual(self.git("rev-parse", "HEAD"), untested)
        self.assertEqual(self.git("rev-parse", "MERGE_HEAD"), beta)
        self.assertEqual((self.checkout / ".git/index").read_bytes(), saved_index)
        self.assertEqual(self.git("show", ":src/alpha.txt"), "operator resolution")
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)

    def test_restarted_batch_captures_row_attribution_before_the_gate(self) -> None:
        start = self.git("rev-parse", "HEAD")
        manifest = "crates/alpha-proof/Cargo.toml"
        alpha = self.checkpoint(manifest, '[package]\nname = "alpha-proof"\n')
        later = self.checkpoint("src/later.txt", "change outside the package\n")
        beta = self.beta_checkpoint("crates/damaged/src/lib.rs", "pub fn beta() {}\n")
        rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta),
                self.batch_line("alpha", "3", later)]
        _ = self.interrupt_batch_before_row(rows, beta)
        self.assertEqual(self.git("rev-parse", "HEAD^2"), alpha)
        self.executable(self.bin / "verify.sh", STUB + f'''
Path({str(self.checkout / manifest)!r}).write_text("[package]\\n")
raise SystemExit(1)
''')

        result = self.land_batch(rows)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.events("verify.sh"), [["test", "alpha-proof"]])
        notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
        self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta", "send alpha"])
        self.assertIn(f"phase 2 ({alpha[:12]}): this row's tests include a red step", notices[0])
        self.assertIn("batch: restart — no test run ended green on", result.stdout)
        self.assertIn(f"phase 2 ({beta[:12]}): this row's tests include no reported red step", notices[1])
        self.assertIn(f"phase 3 ({later[:12]}): this row's tests include no reported red step", notices[2])
        self.assertIn("rollback failed:", result.stdout)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)

    def test_fetch_failure_returns_each_current_row_without_writing_results(self) -> None:
        for saved_results in self.batch_cases(("landed row", "invalid log")):
            with self.subTest(saved_results=saved_results):
                alpha = self.checkpoint()
                beta = self.beta_checkpoint("src/beta.txt", "clean beta change\n")
                self.env["GATE_STATE_DIR"] = str(self.root / "merge-gate")
                with patch.dict("os.environ", self.env):
                    results = land_runs.results_path()
                alpha_row = self.batch_line("alpha", "2", alpha)
                if saved_results == "landed row":
                    landed = self.land_batch([alpha_row])
                    self.assertEqual(landed.returncode, 0, landed.stdout + landed.stderr)
                    with patch.dict("os.environ", self.env):
                        self.assertTrue(land_runs.last_results()[alpha]["landed"])
                        self.assertNotIn(beta, land_runs.last_results())
                else:
                    results.parent.mkdir(parents=True)
                    _ = results.write_bytes(b"\xff\n")
                before = results.read_bytes()
                start = self.git("rev-parse", "HEAD")
                _ = self.git("remote", "set-url", "origin", str(self.root / "missing-origin"))

                result = self.land_batch([alpha_row, self.batch_line("beta", "2", beta)])

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
                self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"])
                for notice in notices:
                    self.assertIn("fetch failed", notice)
                    self.assertIn("send this checkpoint again when origin is available", notice)
                self.assertEqual(results.read_bytes(), before)
                self.assertNotIn("land result: not recorded", result.stdout)
                self.assertEqual(self.git("rev-parse", "HEAD"), start)
                self.assertFalse(self.batch_record().exists())

    def test_single_checkpoint_succeeds_when_the_completion_marker_fails(self) -> None:
        alpha = self.checkpoint(content="alpha change\n")
        touch = Path.touch

        def fail_marker(path: Path, mode: int = 0o666, exist_ok: bool = True) -> None:
            if path.name == "promotion":
                raise PermissionError("fixture cannot write the completion marker")
            touch(path, mode=mode, exist_ok=exist_ok)

        with patch.object(Path, "touch", fail_marker):
            result = self.run_checkpoint(alpha).process
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        tip = self.git("rev-parse", "production", cwd=self.origin)
        success = f"send alpha: phase 2 merged and pushed as {tip}; continue with the next step"
        self.assertEqual([line for line in result.stdout.splitlines() if line.startswith("send ")], [success])
        self.assertIn("fixture cannot write the completion marker", result.stdout)
        with patch.dict("os.environ", self.env):
            landed = land_runs.last_results()[alpha]
        self.assertTrue(landed["landed"])
        self.assertEqual(self.log.read_text().count(f"({alpha}) merged as {tip}"), 1)

        resumed = self.run_checkpoint(alpha).process
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertEqual([line for line in resumed.stdout.splitlines() if line.startswith("send ")], [success])
        self.assertEqual(self.log.read_text().count(f"({alpha}) merged as {tip}"), 1)


if __name__ == "__main__":
    _ = unittest.main()
