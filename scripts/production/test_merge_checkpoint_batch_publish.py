"""Land ordered checkpoint batches against private Git repositories."""
from __future__ import annotations

from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import final
from unittest.mock import patch
import os
import select
import signal
import subprocess
import sys
import unittest

from scripts.lib import main_push_lock
from scripts.lib.checkout_test_support import write_stdlib_tool
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import land_queue, merge_checkpoint, merge_group_record
from scripts.production.checkpoint_run_test_support import (
    MergeCheckpointBatchFixture, VALIDATION_STUB, setUpModule as setUpModule,
)
from scripts.production.merge_checkpoint_test_support import STUB
from scripts.production.production_doc import ProductionDocument


@final
class MergeCheckpointBatchTests(MergeCheckpointBatchFixture):
    def test_a_stop_signal_reports_the_stop_when_origin_is_unresponsive(self) -> None:
        start = self.git("rev-parse", "HEAD")
        alpha = self.checkpoint()
        previous = signal.getsignal(signal.SIGTERM)
        git = merge_checkpoint.git
        origin_stalled = False

        def git_with_stalled_origin(checkout: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
            if origin_stalled and arguments[:1] == ("fetch",):
                self.fail("stop cleanup tried to fetch from an unresponsive origin")
            return git(checkout, *arguments)

        def stop_in_gate(*_args: object) -> str:
            nonlocal origin_stalled
            origin_stalled = True
            self.assertTrue(self.batch_record().is_file())
            handler = signal.getsignal(signal.SIGTERM)
            if handler is previous or not callable(handler):
                self.fail("the batch run has no stop handler")
            signal.raise_signal(signal.SIGTERM)
            self.fail("SIGTERM did not stop the batch")

        with (patch.object(merge_checkpoint, "git", side_effect=git_with_stalled_origin),
              patch.object(merge_checkpoint, "run_batch_tests", side_effect=stop_in_gate)):
            stopped = self.land_batch([self.batch_line("alpha", "2", alpha)])

        self.assertTrue(origin_stalled)
        self.assertEqual(stopped.returncode, 1, stopped.stdout + stopped.stderr)
        self.assertIn("batch: stopped — the batch run was stopped", stopped.stdout)
        self.assertIn("the batch run was stopped; the row waits in the line; send nothing", stopped.stdout)
        self.assertNotIn("send this checkpoint again", stopped.stdout)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
        self.assertFalse(self.batch_record().exists())

    def test_a_stop_signal_during_batch_input_reports_a_stop(self) -> None:
        alpha = self.checkpoint()
        previous = signal.getsignal(signal.SIGTERM)

        def stop_during_input(*_args: object) -> tuple[merge_checkpoint.MergeRequest, ...]:
            handler = signal.getsignal(signal.SIGTERM)
            if handler is previous or not callable(handler):
                self.fail("batch input has no stop handler")
            signal.raise_signal(signal.SIGTERM)
            self.fail("SIGTERM did not stop batch input")

        with patch.object(merge_checkpoint, "batch_requests", side_effect=stop_during_input):
            stopped = self.land_batch([self.batch_line("alpha", "2", alpha)])

        self.assertEqual(stopped.returncode, 1, stopped.stdout + stopped.stderr)
        self.assertIn("batch: stopped — the batch run was stopped", stopped.stdout)
        self.assertFalse(self.batch_record().exists())

    def test_a_stop_before_the_merge_lock_yields_leaves_retirement_to_the_next_batch(self) -> None:
        alpha = self.checkpoint()
        beta = self.beta_checkpoint("src/beta.txt", "independent beta change\n")
        alpha_row = self.batch_line("alpha", "2", alpha)
        beta_row = self.batch_line("beta", "2", beta)
        _ = self.interrupt_batch(alpha_row)
        record = self.batch_record()
        saved = record.read_bytes()
        previous = signal.getsignal(signal.SIGTERM)

        @contextmanager
        def stop_with_lock(checkout: Path, name: str) -> Generator[None]:
            with main_push_lock.merge_lock(checkout, name):
                handler = signal.getsignal(signal.SIGTERM)
                if handler is previous or not callable(handler):
                    self.fail("the batch run has no stop handler")
                signal.raise_signal(signal.SIGTERM)
                yield

        with patch.object(merge_checkpoint, "merge_lock", side_effect=stop_with_lock):
            stopped = self.land_batch([alpha_row])
        self.assertEqual(stopped.returncode, 1, stopped.stdout + stopped.stderr)
        self.assertIn("batch: stopped", stopped.stdout)
        self.assertEqual(record.read_bytes(), saved)

        fresh = self.land_batch([beta_row])
        self.assertEqual(fresh.returncode, 0, fresh.stdout + fresh.stderr)
        self.assertIn("batch: retired — the stale batch record", fresh.stdout)
        self.assertEqual(self.git("rev-parse", "production^2", cwd=self.origin), beta)

    def test_a_stop_signal_in_a_resumed_batch_leaves_the_showrunner_checkout_unchanged(self) -> None:
        self.promotions = str(self.promote)
        self.production_doc()
        start = self.git("rev-parse", "HEAD")
        showrunner = self.showrunner_state()
        alpha = self.checkpoint("src/alpha.txt", "alpha change\n")
        beta = self.beta_checkpoint("src/beta.txt", "beta change\n")
        rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
        with (patch.object(merge_checkpoint, "prepare_checkpoint", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            _ = self.land_batch(rows)
        self.assertEqual([self.git("rev-parse", "HEAD^1^2", cwd=self.gate_checkout), self.git("rev-parse", "HEAD^2", cwd=self.gate_checkout)], [alpha, beta])
        untested = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)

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
        self.assertIn(f"batch: restart — no test run ended green on {untested}; merge and test again from {start}",
                      result.stdout.splitlines())
        self.assertIn("batch: stopped — the batch run was stopped", result.stdout)
        self.assertIn("send alpha:", result.stdout)
        self.assertIn("send beta:", result.stdout)
        self.assert_rolled_back(start)
        self.assertEqual(self.showrunner_state(), showrunner)

    def test_batch_resolves_a_reflog_revision_in_the_invocation_checkout(self) -> None:
        start, alpha, beta, rows = self.interrupted_batch()
        _ = self.git("reset", "--hard", alpha)
        _ = self.git("reset", "--hard", start)
        self.assertEqual(self.git("rev-parse", "HEAD@{1}"), alpha)
        rows[0] = self.batch_line("alpha", "2", "HEAD@{1}")

        result = self.land_batch(rows)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        _ = self.assert_landed(start, [alpha, beta])

    def test_batch_resolves_the_fetched_production_revision(self) -> None:
        checkpoint, published = self.advance_origin_past_tracking_ref()

        result = self.land_batch([self.batch_line("alpha", "2", "origin/production^2")])

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"send alpha: phase 2 published to production as {published}, not on main;", result.stdout)
        self.assertEqual(self.git("rev-parse", "origin/production^2"), checkpoint)
        self.assertEqual(self.git("rev-parse", "HEAD"), published)

    def test_a_rerun_without_a_green_test_run_merges_and_tests_every_row_again(self) -> None:
        start, alpha, beta, rows = self.interrupted_batch()
        with (patch.object(merge_checkpoint, "prepare_checkpoint", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            _ = self.land_batch(rows)
        self.assertEqual([self.git("rev-parse", ref, cwd=self.gate_checkout)
                          for ref in ("HEAD^1^2", "HEAD^2")], [alpha, beta])
        self.assertEqual(self.git("rev-parse", "HEAD"), start)
        self.assertNotIn("green", self.batch_record().read_text())
        untested = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)

        with patch.object(merge_checkpoint, "run_batch_tests", wraps=merge_checkpoint.run_batch_tests) as tests:
            result = self.land_batch(rows)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"batch: restart — no test run ended green on {untested}; merge and test again from {start}",
                      result.stdout.splitlines())
        self.assertNotIn("is already merged", result.stdout)
        self.assertEqual(tests.call_count, 1)
        _ = self.assert_landed(start, [alpha, beta])

    def test_a_rerun_after_a_green_test_run_publishes_the_tested_commit_without_tests(self) -> None:
        start, _, _, rows = self.interrupted_batch()
        with (patch.object(merge_checkpoint, "publish_checkpoint", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            _ = self.land_batch(rows)
        green = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
        self.assertEqual(self.git("rev-parse", "HEAD"), start)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
        saved = self.batch_record().read_bytes()
        self.assertTrue(saved.endswith(f"in-flight\t-\ngreen\t{green}\n".encode()))
        self.assertEqual(self.events("checkpoint-test"), [[]])

        with patch.object(merge_checkpoint, "run_batch_tests", wraps=merge_checkpoint.run_batch_tests) as tests:
            result = self.land_batch(rows)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"batch: resume — a test run ended green on {green}; publishing that commit", result.stdout)
        self.assertIn(f"test: ok — a batch test run ended green on {green}", result.stdout)
        self.assertEqual(tests.call_count, 0)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), green)
        self.assertEqual(self.git("rev-parse", "HEAD"), green, result.stdout)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), green)

    def test_changed_rows_run_their_gate_after_a_stop_during_validation(self) -> None:
        self.push = "validate_and_push"
        start, _, beta, rows = self.interrupted_batch()
        validation = self.bin / "validate_and_push.sh"
        self.executable(validation, STUB + '''
import signal
if "--validate-only" in args:
    os.kill(os.getppid(), signal.SIGTERM)
''')

        stopped = self.land_batch(rows)

        self.assertEqual(stopped.returncode, 1, stopped.stdout + stopped.stderr)
        self.assertIn("batch: stopped", stopped.stdout)
        green = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
        self.assertIn(f"green\t{green}", self.batch_record().read_text().splitlines())
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
        self.assertEqual(self.events("checkpoint-test"), [[]])
        self.executable(validation, STUB)

        with patch.object(merge_checkpoint, "run_batch_tests", wraps=merge_checkpoint.run_batch_tests) as tests:
            result = self.land_batch([rows[1]])

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("batch: retired — the stale batch record", result.stdout)
        self.assertEqual(tests.call_count, 1)
        self.assertEqual(self.events("checkpoint-test"), [[], []])
        _ = self.assert_landed(start, [beta])

    def test_a_live_publisher_holds_the_merge_lock_after_the_batch_dies(self) -> None:
        self.push = "validate_and_push"
        start, alpha, beta, rows = self.interrupted_batch()
        rows = [f"{line} --list-item L1" for line in rows]
        self.env["GATE_STATE_DIR"] = str(self.root / "gate-state")
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            for label, line in zip(("alpha 2", "beta 2"), rows, strict=True):
                land_queue.add(label, invocation=line, destination="example", branch="production", policy="all",
                               approved_by="fixture-producer")
            claim = land_queue.claim_group()
        assert claim is not None
        ready = self.state / "publisher-ready"
        release = self.state / "publisher-release"
        os.mkfifo(ready)
        os.mkfifo(release)
        ready_fd = os.open(ready, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, ready_fd)
        release_fd = os.open(release, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, release_fd)
        self.executable(self.root / "home-stubs/push_direct.sh", STUB.replace(
            '    target = "refs/heads/"', '''    with (state / "publisher-ready").open("w") as notice:
        _ = notice.write("1")
    with (state / "publisher-release").open() as permission:
        _ = permission.read(1)
    target = "refs/heads/"''', 1).replace(
            '    print(args[1], "pushed")', '''    print(args[1], "pushed")
    with (state / "publisher-ready").open("w") as notice:
        _ = notice.write("2")''', 1))
        batch = self.root / "publisher-batch.txt"
        _ = batch.write_text("\n".join(rows) + "\n", encoding="utf-8")
        output = self.root / "publisher-batch.log"
        command = [sys.executable, merge_checkpoint.__file__, "--production", "example", "--batch", str(batch)]
        with (output.open("w") as log,
              subprocess.Popen(command, cwd=self.checkout, env=self.env, stdout=log, stderr=subprocess.STDOUT) as parent):
            waiting = False
            try:
                readable, _, _ = select.select([ready_fd], [], [], TEST_HANG_GUARD_SECS)
                self.assertTrue(readable, output.read_text())
                self.assertEqual(os.read(ready_fd, 1), b"1")
                waiting = True
                green = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
                with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
                    saved = merge_group_record.load(claim.group_id)
                self.assertEqual((saved.step, saved.tip), (merge_group_record.Step.PUSHING, green))
                self.assertTrue(any(evidence.commit == green and evidence.result.green for evidence in saved.evidence))
                parent.kill()
                self.assertEqual(parent.wait(timeout=TEST_HANG_GUARD_SECS), -signal.SIGKILL)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
                self.assertTrue(main_push_lock.merge_running(self.checkout))
            finally:
                _ = os.write(release_fd, b"1")
                if waiting:
                    readable, _, _ = select.select([ready_fd], [], [], TEST_HANG_GUARD_SECS)
                    self.assertTrue(readable, output.read_text())
                    self.assertEqual(os.read(ready_fd, 1), b"2")
                if parent.poll() is None:
                    parent.kill()

        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), green)
        self.assertEqual(self.git("rev-parse", "HEAD"), start)
        # The recovered group reloads its code with exec, so it runs in its own process.
        result = subprocess.run(command, cwd=self.checkout, env=self.env, capture_output=True, text=True,
                                check=False, timeout=TEST_HANG_GUARD_SECS)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            recovered = merge_group_record.load(claim.group_id)
        self.assertEqual(recovered.step, merge_group_record.Step.DONE)
        self.assertEqual([(member.row.commit, member.published_tip) for member in recovered.members],
                         [(alpha, green), (beta, green)])
        self.assertEqual(self.git("rev-parse", "HEAD"), green)
        self.assertEqual(self.events("checkpoint-test"), [[]])

    def test_an_interrupted_settings_only_push_keeps_a_pending_record_for_published_rows(self) -> None:
        for interruption in self.batch_cases(("crash", "signal", "confirmed push", "before tracking update")):
            with self.subTest(interruption=interruption):
                if interruption == "confirmed push":
                    self.push = "validate_and_push"
                    self.production_doc()
                start = self.git("rev-parse", "HEAD")
                alpha = self.checkpoint()
                beta = self.beta_checkpoint("src/beta.txt", "independent beta change\n")
                row = self.batch_line("alpha", "2", alpha)
                record = self.batch_record()
                test = merge_checkpoint.run_batch_tests
                publish = merge_checkpoint.publish_checkpoint
                fetch = merge_checkpoint.fetch_gate_base
                git = merge_checkpoint.git
                origin_stalled = False
                settings: list[str] = []
                previous = signal.getsignal(signal.SIGTERM)

                def test_then_move_main(
                        reference: merge_checkpoint.MergeRequest, paths: tuple[str, ...],
                        requests: Iterable[merge_checkpoint.MergeRequest],
                        paths_for_row: Callable[[merge_checkpoint.MergeRequest], tuple[str, ...] | None],
                        log: Path, rollback: merge_checkpoint.BatchGateRun,
                ) -> str:
                    result = test(reference, paths, requests, paths_for_row, log, rollback)
                    settings.append(self.push_main_change("config/alpha.conf", "limit=2\n", "tune(alpha): limit=2"))
                    return result

                def fetch_before_push(production: ProductionDocument, step: str) -> str:
                    if origin_stalled:
                        self.fail("stop cleanup tried to fetch from an unresponsive origin")
                    return fetch(production, step)

                def push_without_tracking_update(checkout: Path, *args: str) -> subprocess.CompletedProcess[str]:
                    nonlocal origin_stalled
                    if interruption != "before tracking update" or args[:2] != ("push", "origin"):
                        return git(checkout, *args)
                    tracking_ref = "refs/remotes/origin/production"
                    self.assertEqual(self.git("rev-parse", tracking_ref, cwd=checkout), start)
                    # A push to the repository path leaves the named remote tracking ref at its old tip.
                    _ = self.git("push", str(self.origin), *args[2:], cwd=checkout)
                    self.assertEqual(self.git("rev-parse", tracking_ref, cwd=checkout), start)
                    origin_stalled = True
                    handler = signal.getsignal(signal.SIGTERM)
                    if handler is previous or not callable(handler):
                        self.fail("the batch run has no stop handler")
                    signal.raise_signal(signal.SIGTERM)
                    self.fail("SIGTERM did not stop the batch")

                def push_then_stop(request: merge_checkpoint.MergeRequest, log_folder: Path, tested_tip: str) -> str:
                    nonlocal origin_stalled
                    _ = publish(request, log_folder, tested_tip)
                    origin_stalled = True
                    if interruption == "confirmed push":
                        self.assertTrue(merge_checkpoint.CHECKPOINT_PUBLISHED.get())
                        _ = self.git("update-ref", "refs/remotes/origin/production", start)
                        raise merge_checkpoint.BatchStopped()
                    if interruption == "signal":
                        handler = signal.getsignal(signal.SIGTERM)
                        if handler is previous or not callable(handler):
                            self.fail("the batch run has no stop handler")
                        signal.raise_signal(signal.SIGTERM)
                        self.fail("SIGTERM did not stop the batch")
                    raise KeyboardInterrupt

                with (patch.object(merge_checkpoint, "fetch_gate_base", side_effect=fetch_before_push),
                      patch.object(merge_checkpoint, "git", side_effect=push_without_tracking_update),
                      patch.object(merge_checkpoint, "run_batch_tests", side_effect=test_then_move_main),
                      patch.object(merge_checkpoint, "publish_checkpoint", side_effect=push_then_stop)):
                    if interruption != "crash":
                        stopped = self.land_batch([row])
                        self.assertEqual(stopped.returncode, 1, stopped.stdout + stopped.stderr)
                        self.assertIn("batch: stopped", stopped.stdout)
                    else:
                        with self.assertRaises(KeyboardInterrupt):
                            _ = self.land_batch([row])

                pushed = self.git("rev-parse", "production", cwd=self.origin)
                setting, = settings
                self.assertEqual(self.git("merge-base", "--is-ancestor", alpha, pushed, cwd=self.origin), "")
                self.assertEqual(self.git("merge-base", "--is-ancestor", setting, pushed, cwd=self.origin), "")
                saved = record.read_bytes()
                self.assertTrue(saved.endswith(b"in-flight\t-\n"), saved)
                _ = self.git("update-ref", "refs/remotes/origin/production", start)

                refusal = self.land_batch([self.batch_line("beta", "2", beta)])
                self.assertEqual(refusal.returncode, 1, refusal.stdout + refusal.stderr)
                self.assertIn("resend the original batch", refusal.stdout)
                self.assertEqual(record.read_bytes(), saved)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), pushed)

    def test_retained_batch_with_a_docs_first_row_reports_a_red_retest_for_all_rows(self) -> None:
        for kind, path in self.batch_cases((("", "doc/README.md"),
                                            ("--shrink", "docs/plans/alpha.md"),
                                            ("--as-built", "docs/as-built/alpha.md"))):
            with self.subTest(kind=kind):
                start = self.git("rev-parse", "HEAD")
                alpha = self.checkpoint(path, "Phase 2 is complete\n")
                beta = self.beta_checkpoint("src/beta.txt", "beta change\n")
                flags = (kind,) if kind else ()
                rows = [self.batch_line("alpha", "2", alpha, *flags), self.batch_line("beta", "2", beta)]
                with (patch.object(merge_checkpoint, "publish_checkpoint", side_effect=KeyboardInterrupt),
                      self.assertRaises(KeyboardInterrupt)):
                    _ = self.land_batch(rows)
                green = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
                self.assertIn(f"green\t{green}", self.batch_record().read_text().splitlines())
                self.assertEqual(self.events("checkpoint-test"), [[]])
                _ = self.push_main_change("src/main-retest.txt", "New main change\n")
                (self.state / "fail-checkpoint-test").touch()

                retry = self.land_batch(rows)

                self.assertEqual(retry.returncode, 1, retry.stdout + retry.stderr)
                self.assertIn(f"batch: resume — a test run ended green on {green}; publishing that commit",
                              retry.stdout.splitlines())
                self.assertEqual(self.events("checkpoint-test"), [[], []])
                notices = [line for line in retry.stdout.splitlines() if line.startswith("send ")]
                self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"])
                self.assertIn("this row's tests include no reported red step; merge test 1 failed", notices[0])
                self.assertIn("this row's tests include a red step; repair merge test 1", notices[1])
                self.assert_rolled_back(start)

    def test_a_green_record_for_another_commit_restarts_from_the_showrunner_tip(self) -> None:
        start, alpha, beta, rows = self.interrupted_batch()
        with (patch.object(merge_checkpoint, "publish_checkpoint", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            _ = self.land_batch(rows)
        green = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
        _ = self.git("commit", "--allow-empty", "-m", "Unverified gate commit", cwd=self.gate_checkout)
        moved = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
        _ = self.git("commit", "--allow-empty", "-m", "New showrunner tip")
        showrunner_tip = self.git("rev-parse", "HEAD")

        with patch.object(merge_checkpoint, "run_batch_tests", wraps=merge_checkpoint.run_batch_tests) as tests:
            result = self.land_batch(rows)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("send alpha:", result.stdout)
        self.assertIn("send beta:", result.stdout)
        self.assertIn(f"batch: restart — no test run ended green on {moved}; merge and test again from {showrunner_tip}",
                      result.stdout.splitlines())
        self.assertEqual(tests.call_count, 1)
        self.assertEqual(self.git("rev-parse", "HEAD~2"), showrunner_tip)
        _ = self.assert_landed(showrunner_tip, [alpha, beta])
        ancestors = self.git("rev-list", f"{start}..production", cwd=self.origin).splitlines()
        self.assertNotIn(green, ancestors)
        self.assertNotIn(moved, ancestors)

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


if __name__ == "__main__":
    _ = unittest.main()
