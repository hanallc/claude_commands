"""Land ordered checkpoint batches against private Git repositories."""
from __future__ import annotations

from pathlib import Path
from typing import final
from unittest.mock import Mock, patch
import signal
import subprocess
import unittest

from scripts.aws_target.daily_limit import OUTSIDE_DAILY_LIMIT_FLAG, OutsideDailyLimit, command_daily_limit
from scripts.lib import atomic_file
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import checkpoint_gate, land_runs, merge_checkpoint
from scripts.production.checkpoint_run_test_support import MergeCheckpointBatchFixture, setUpModule as setUpModule
from scripts.production.production_doc import ProductionDocument


@final
class MergeCheckpointBatchTests(MergeCheckpointBatchFixture):
    def test_a_missing_batch_test_program_records_a_failure_for_each_row(self) -> None:
        self.production_doc(merge_tests_line="- **Merge tests:** `missing-checkpoint-gate`")
        published = self.git("rev-parse", "production", cwd=self.origin)
        alpha = self.checkpoint()
        beta = self.beta_checkpoint("src/beta.txt", "Beta change\n")

        result = self.land_batch([self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)])

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("test: failed — Merge tests entry `missing-checkpoint-gate`", result.stdout)
        self.assertIn("send alpha:", result.stdout)
        self.assertIn("send beta:", result.stdout)
        with patch.dict("os.environ", self.env):
            records = land_runs.last_results()
        for checkpoint in (alpha, beta):
            record = records[checkpoint]
            self.assertEqual((record["landed"], record["step"], record["state"]), (False, "test", "failed"))
            self.assertIn("missing-checkpoint-gate", record["detail"])
        self.assertFalse(self.batch_record().exists())
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), published)

    def test_as_built_batch_with_a_markdown_symlink_runs_no_tests(self) -> None:
        path = "docs/as-built/alpha.md"
        link = self.unit / path
        link.parent.mkdir(parents=True)
        link.symlink_to("../../README.md")
        _ = self.git("add", path, cwd=self.unit)
        _ = self.git("commit", "-m", "docs(alpha): as-built", cwd=self.unit)
        alpha = self.git("rev-parse", "HEAD", cwd=self.unit)
        _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)

        result = self.land_batch([self.batch_line("alpha", "2", alpha, "--as-built")])

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.events("checkpoint-test"), [])
        self.assertIn("test: ok — shrink and as-built have no package tests", result.stdout)

    def test_a_stale_batch_with_a_pruned_checkpoint_allows_new_rows(self) -> None:
        tree = self.git("rev-parse", "HEAD^{tree}")
        pruned = self.git("commit-tree", tree, "-p", "HEAD", "-m", "Unpublished checkpoint")
        object_path = self.git("rev-parse", "--git-path", f"objects/{pruned[:2]}/{pruned[2:]}")
        (self.checkout / object_path).unlink()
        record = self.batch_record()
        record.parent.mkdir(parents=True, exist_ok=True)
        _ = record.write_text(f"{pruned}\t{self.batch_line('alpha', '2', pruned)}\nin-flight\t-\n")
        beta = self.beta_checkpoint("src/beta.txt", "independent beta change\n")

        result = self.land_batch([self.batch_line("beta", "2", beta)])

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("batch: retired — the stale batch record", result.stdout)
        self.assertEqual(self.git("rev-parse", "production^2", cwd=self.origin), beta)
        self.assertFalse(record.exists())

    def test_a_batch_keeps_an_invalid_record(self) -> None:
        blob = self.git("rev-parse", "HEAD:README.md")
        alpha = self.checkpoint()
        beta = self.beta_checkpoint("src/beta.txt", "independent beta change\n")
        row = self.batch_line("beta", "2", beta)
        drop = f"in-flight\t-\ndropped\t{alpha}\n"
        cases = (
            (f"{blob}\t{self.batch_line('alpha', '2', blob)}\nin-flight\t-\n".encode(), "expected commit type", False),
            (f"{beta}\t{row}\nbad state\n".encode(), "invalid batch merge state", True),
            (b"\xff\n", "invalid start byte", True),
            (f"{alpha}\t{self.batch_line('alpha', '2', alpha)} 'unclosed\n{beta}\t{row}\n{drop}".encode(),
             "No closing quotation", True),
        )
        record = self.batch_record()
        record.parent.mkdir(parents=True, exist_ok=True)
        clear_step = "check that no batch runs, remove this file, then resend the batch"
        for saved, detail, bad_record in cases:
            with self.subTest(detail=detail):
                _ = record.write_bytes(saved)

                result = self.land_batch([row])

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(detail, result.stdout)
                self.assertEqual(record.read_bytes(), saved)
                if bad_record:
                    self.assertTrue(any(str(record) in line and detail in line and clear_step in line
                                        for line in result.stdout.splitlines()), result.stdout)

    def test_a_stale_batch_allows_a_moved_checkpoint_ref(self) -> None:
        self.promotions = str(self.promote)
        self.production_doc()
        start = self.git("rev-parse", "HEAD")
        first = self.checkpoint(content="alpha batch change\n")
        second = self.beta_checkpoint("src/beta.txt", "beta batch change\n")
        ref = "refs/tags/beta-checkpoint"
        _ = self.git("update-ref", ref, second, cwd=self.other)
        lines = [self.batch_line("alpha", "2", first), self.batch_line("beta", "2", ref)]
        _ = self.interrupt_batch(*lines)
        self.assertEqual(self.git("rev-parse", "HEAD^2", cwd=self.gate_checkout), second)
        self.assertEqual(self.git("rev-parse", "HEAD^1^2", cwd=self.gate_checkout), first)

        moved = self.beta_checkpoint("src/beta.txt", "later beta change\n")
        _ = self.git("update-ref", ref, moved, second, cwd=self.other)
        (self.state / "pushed-refs").unlink()
        result = self.land_batch(lines)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("batch: retired — the stale batch record", result.stdout)
        _ = self.assert_landed(start, [first, moved])

    def test_a_stop_before_refresh_preserves_the_record_for_the_old_commit(self) -> None:
        self.promotions = str(self.promote)
        self.production_doc()
        start = self.git("rev-parse", "HEAD")
        first = self.checkpoint(content="alpha batch change\n")
        second = self.beta_checkpoint("src/beta.txt", "beta batch change\n")
        ref = "refs/remotes/origin/beta-branch"
        _ = self.git("update-ref", "-d", ref)
        lines = [self.batch_line("alpha", "2", first), self.batch_line("beta", "2", ref)]
        merge = merge_checkpoint.merge

        def stop_after_first_merge(request: merge_checkpoint.MergeRequest, *,
                                   batch_checkout: merge_checkpoint.BatchGateRun) -> str:
            self.assertEqual(request.commit, first)
            _ = merge(request, batch_checkout=batch_checkout)
            raise KeyboardInterrupt

        with (patch.object(merge_checkpoint, "merge", side_effect=stop_after_first_merge),
              self.assertRaises(KeyboardInterrupt)):
            _ = self.land_batch(lines)
        self.assertEqual(self.git("rev-parse", "HEAD^2", cwd=self.gate_checkout), first)

        record = self.batch_record()
        saved = record.read_bytes()
        self.assertIn(second.encode(), saved)
        moved = self.beta_checkpoint("src/beta.txt", "later beta change\n")
        _ = self.git("update-ref", ref, second, moved)
        self.assertEqual(self.git("rev-parse", ref), second)
        self.assertEqual(self.git("rev-parse", "beta-branch", cwd=self.origin), moved)
        previous = signal.getsignal(signal.SIGTERM)

        def stop_before_refresh(
                _requests: tuple[merge_checkpoint.MergeRequest, ...],
        ) -> tuple[merge_checkpoint.MergeRequest, ...]:
            handler = signal.getsignal(signal.SIGTERM)
            if handler is previous or not callable(handler):
                self.fail("the batch run has no stop handler")
            signal.raise_signal(signal.SIGTERM)
            self.fail("SIGTERM did not stop the batch")

        with patch.object(merge_checkpoint, "resolve_batch_checkpoints", side_effect=stop_before_refresh):
            stopped = self.land_batch(lines)
        self.assertEqual(stopped.returncode, 1, stopped.stdout + stopped.stderr)
        self.assertIn("batch: stopped", stopped.stdout)
        self.assertEqual(record.read_bytes(), saved)

        (self.state / "pushed-refs").unlink()
        result = self.land_batch(lines)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("batch: retired — the stale batch record", result.stdout)
        _ = self.assert_landed(start, [first, moved])

    def test_a_stopped_batch_resumes_an_annotated_tag_object(self) -> None:
        commit = self.checkpoint(content="alpha batch change\n")
        _ = self.git("tag", "-a", "-m", "Checkpoint", "alpha-checkpoint", commit, cwd=self.unit)
        tag = self.git("rev-parse", "refs/tags/alpha-checkpoint", cwd=self.unit)
        self.assertNotEqual(tag, commit)
        line = self.batch_line("alpha", "2", tag)
        unpublished = self.interrupt_batch(line)
        self.assertEqual(self.git("rev-parse", "HEAD^2", cwd=self.gate_checkout), commit)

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
                self.assertEqual(self.git("rev-parse", "HEAD^2", cwd=self.gate_checkout), second)
                self.assertEqual(self.git("rev-parse", "HEAD^1^2", cwd=self.gate_checkout), first)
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
        line = self.batch_line("alpha", "2", commit)
        record.parent.mkdir(parents=True, exist_ok=True)
        _ = record.write_text(f"{commit}\t{line}\nin-flight\t-\n", encoding="utf-8")
        real_unlink = Path.unlink

        def refuse_record(path: Path, missing_ok: bool = False) -> None:
            if path == record:
                raise PermissionError("fixture cannot remove the batch record")
            real_unlink(path, missing_ok=missing_ok)

        with patch.object(Path, "unlink", refuse_record):
            result = self.land_batch([line])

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

    def test_unpushed_merges_without_a_batch_record_are_tested_again(self) -> None:
        published = self.git("rev-parse", "HEAD")
        commit = self.checkpoint(content="alpha batch change\n")
        line = self.batch_line("alpha", "2", commit)
        unpublished = self.interrupt_batch(line)
        self.batch_record().unlink()
        result = self.land_batch([line])
        self.assert_restarted(result, unpublished, [commit])
        self.assertEqual(self.git("rev-parse", "production^1", cwd=self.origin), published)
        self.assertEqual(self.events("checkpoint-test"), [[], []])

    def test_a_stale_batch_accepts_new_rows_or_retests_matching_rows(self) -> None:
        for matching in self.batch_cases((False, True)):
            with self.subTest(matching=matching):
                self.promotions = str(self.promote)
                self.production_doc()
                start = self.git("rev-parse", "HEAD")
                first = self.checkpoint(content="alpha batch change\n")
                original = self.batch_line("alpha", "2", first)
                unpublished = self.interrupt_batch(original)
                self.assertEqual(self.git("rev-parse", "HEAD^2", cwd=self.gate_checkout), first)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)

                if matching:
                    equivalent = "  " + original.replace("alpha 2", "'alpha' 2", 1)
                    same = self.land_batch([equivalent])
                    self.assert_restarted(same, unpublished, [first])
                else:
                    second = self.beta_checkpoint("src/beta.txt", "beta batch change\n")
                    (self.state / "pushed-refs").unlink()
                    changed = self.land_batch([original, self.batch_line("beta", "2", second)])
                    self.assertEqual(changed.returncode, 0, changed.stdout + changed.stderr)
                    self.assertIn("batch: retired — the stale batch record", changed.stdout)
                    _ = self.assert_landed(start, [first, second])

    def test_a_stop_signal_at_batch_record_publication_respects_the_saved_state(self) -> None:
        for green in self.batch_cases((False, True)):
            with self.subTest(green=green):
                start = self.git("rev-parse", "HEAD")
                alpha = self.checkpoint()
                beta = self.beta_checkpoint("src/beta.txt", "independent beta change\n")
                rows = [self.batch_line("alpha", "2", alpha)]
                record = self.batch_record().resolve()
                previous = signal.getsignal(signal.SIGTERM)

                def stop_after_write(path: Path, content: str) -> None:
                    atomic_file.write_text_atomic(path, content)
                    if path.resolve() == record and ("\ngreen\t" in content) == green:
                        handler = signal.getsignal(signal.SIGTERM)
                        if handler is previous or not callable(handler):
                            self.fail("the batch run has no stop handler")
                        signal.raise_signal(signal.SIGTERM)

                with patch.object(merge_checkpoint, "write_text_atomic", side_effect=stop_after_write):
                    stopped = self.land_batch(rows)

                self.assertEqual(stopped.returncode, 1, stopped.stdout + stopped.stderr)
                self.assertIn("batch: stopped — the batch run was stopped", stopped.stdout)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
                if green:
                    tip = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
                    self.assertIn(f"green\t{tip}", record.read_text().splitlines())
                    resumed = self.land_batch(rows)
                    self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
                    self.assertIn(f"a test run ended green on {tip}", resumed.stdout)
                else:
                    self.assertFalse(record.exists())
                    fresh = self.land_batch([self.batch_line("beta", "2", beta)])
                    self.assertEqual(fresh.returncode, 0, fresh.stdout + fresh.stderr)
                    self.assertEqual(self.git("rev-parse", "production^2", cwd=self.origin), beta)

    def test_a_stop_signal_during_fetch_leaves_retirement_to_the_next_batch(self) -> None:
        for matching in self.batch_cases((False, True)):
            with self.subTest(matching=matching):
                alpha = self.checkpoint()
                beta = self.beta_checkpoint("src/beta.txt", "independent beta change\n")
                alpha_row = self.batch_line("alpha", "2", alpha)
                beta_row = self.batch_line("beta", "2", beta)
                _ = self.interrupt_batch(alpha_row)
                record = self.batch_record()
                saved = record.read_text()
                previous = signal.getsignal(signal.SIGTERM)

                def stop_during_fetch(_production: ProductionDocument, _step: str) -> str:
                    handler = signal.getsignal(signal.SIGTERM)
                    if handler is previous or not callable(handler):
                        self.fail("the batch run has no stop handler")
                    signal.raise_signal(signal.SIGTERM)
                    self.fail("SIGTERM did not stop the batch")

                with patch.object(merge_checkpoint, "fetch_gate_base", side_effect=stop_during_fetch):
                    stopped = self.land_batch([alpha_row if matching else beta_row])

                self.assertEqual(stopped.returncode, 1, stopped.stdout + stopped.stderr)
                self.assertIn("batch: stopped — the batch run was stopped", stopped.stdout)
                self.assertEqual(record.read_text(), saved)
                fresh = self.land_batch([beta_row])
                self.assertEqual(fresh.returncode, 0, fresh.stdout + fresh.stderr)
                self.assertIn("batch: retired — the stale batch record", fresh.stdout)
                self.assertFalse(record.exists())
                self.assertEqual(self.git("rev-parse", "production^2", cwd=self.origin), beta)


if __name__ == "__main__":
    _ = unittest.main()
