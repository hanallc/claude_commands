"""Land ordered checkpoint batches against private Git repositories."""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from typing import final
from unittest.mock import patch
import fcntl
import os
import signal
import subprocess
import sys
import unittest

from scripts.lib import code_pin
from scripts.lib.checkout_test_support import write_stdlib_tool
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import change_review, checkpoint_gate, merge_checkpoint, staff
from scripts.production.checkpoint_run_test_support import (
    GROUP_MAIN as GROUP_MAIN, GROUP_X as GROUP_X, GroupBatchFixture as GroupBatchFixture,
    GroupGateCall as GroupGateCall, MergeCheckpointBatchFixture, VALIDATION_STUB, use_forked_publisher,
)
from scripts.production.merge_checkpoint_test_support import BatchInputs, STUB, configure_test_environment
from scripts.production.production_doc import read_production
from scripts.production.staff_test_support import recorded_showrunner, unit_membership


def setUpModule() -> None:
    configure_test_environment()
    use_forked_publisher()


@final
class MergeCheckpointBatchTests(MergeCheckpointBatchFixture):
    def test_two_code_items_share_tests_push_and_promotion(self) -> None:
        outcomes = (
            "shared list", "stop after publication", "stop after CI follow", "follow fails",
            "one unit push failure", "unmatched push failure",
            "earlier step push failure", "separate lists", "second list fails",
            "second directory sync fails", "unrelated branch renamed", "unpublished main integration",
            "promotion changes review code", "review code already moved", "stop during review publication",
            "publisher exits before writing", "stop before staff delivery",
        )
        self.push = "git"
        self.promotions = str(self.promote)
        review = Path(self.env["HOME"]) / "rust/hanadocs/change-review/change-review - example.md"
        subject = ("checkpoint(alpha): batch change\n\n"
                   "Change-Review: Alpha changes | Open alpha | The alpha change appears | image 012345abcdef")
        inputs: dict[str, BatchInputs] = {}
        for beta_path in ("src/beta.txt", "src/beta.toml"):
            if inputs:
                self.restore_fixture(self.fixture_snapshot)
            self.production_doc(change_review=review)
            first = self.checkpoint(subject=subject)
            second = self.beta_checkpoint(beta_path, "beta batch change\n", visible=True)
            inputs[beta_path] = self.save_batch_inputs(first, second)

        for outcome in outcomes:
            with self.subTest(outcome=outcome):
                self.push = "git"
                moved_during_batch = outcome in ("promotion changes review code", "stop during review publication")
                push_failed = outcome.endswith("push failure")
                beta_path = "src/beta.toml" if push_failed else "src/beta.txt"
                # These cases change the history or the reader before the checkpoints.
                prepare_history = moved_during_batch or outcome in ("unrelated branch renamed", "unpublished main integration")
                if prepare_history:
                    self.restore_fixture(self.fixture_snapshot)
                    self.production_doc(change_review=review)
                else:
                    snapshot, first, second = inputs[beta_path]
                    self.restore_fixture(snapshot)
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
                alpha_path, alpha_content = "src/alpha.txt", "alpha change\n"
                code_checkout = code_pin.CODE_ROOT
                updated_reader = moved_during_batch or outcome == "review code already moved"
                if updated_reader or outcome == "second directory sync fails":
                    source = Path(change_review.__file__).resolve()
                    code_checkout = self.promote if moved_during_batch else self.root / "review-code"
                    scripts = code_checkout / "scripts"
                    (scripts / "production").mkdir(parents=True)
                    for entry in source.parents[1].iterdir():
                        if entry.name != "production":
                            (scripts / entry.name).symlink_to(entry)
                    for entry in source.parent.glob("*.py"):
                        if entry != source:
                            (scripts / "production" / entry.name).symlink_to(entry)
                    reader = "scripts/production/change_review.py"
                    content = source.read_text()
                    if updated_reader:
                        content = content.replace("\nSHORT = 8\n", "\nSHORT = 9\n", 1)
                    else:
                        content += f"""

from scripts.lib import atomic_file as fixture_atomic_file

fixture_sync_folder = fixture_atomic_file.sync_folder


def fail_beta_directory_sync(folder):
    review = Path({str(beta_review)!r})
    if folder == review.parent and review.is_file() and "Beta changes" in review.read_text():
        raise OSError("fixture directory sync failed")
    fixture_sync_folder(folder)


fixture_atomic_file.sync_folder = fail_beta_directory_sync
"""
                    if moved_during_batch:
                        alpha_path, alpha_content = reader, content
                    else:
                        self.write(code_checkout, reader, content)
                        _ = self.git("init", "-b", "main", cwd=code_checkout)
                        _ = self.git("add", reader, cwd=code_checkout)
                        _ = self.git("-c", "user.name=Checkpoint Test", "-c", "user.email=test@example.invalid",
                                     "commit", "-m", "Install the review reader", cwd=code_checkout)
                if prepare_history:
                    first = self.checkpoint(alpha_path, alpha_content, subject=subject)
                    second = self.beta_checkpoint(beta_path, "beta batch change\n", visible=True)
                published_with_follow_error = outcome in (
                    "stop after publication", "stop after CI follow", "follow fails", "stop during review publication",
                    "stop before staff delivery",
                )
                if published_with_follow_error:
                    self.push = "validate_and_push"
                    self.production_doc(change_review=review)
                    if outcome == "follow fails":
                        self.executable(self.root / "home-stubs/push_direct.sh", STUB + "raise SystemExit(1)\n")
                if push_failed:
                    self.push = "validate_and_push"
                    self.production_doc(change_review=review)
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
print(f"  ┌─ {{Path.cwd() / {failed_file!r}}}:2:5", file=sys.stderr, flush=True)
print("!!! VALIDATION FAILED at step: taplo !!!", flush=True)
print("still waiting for memory: src/alpha.txt", file=sys.stderr, flush=True)
"""
                    write_stdlib_tool(self.bin / "validate_and_push.sh", VALIDATION_STUB + failure_command + "raise SystemExit(1)\n")
                batch = [self.batch_line("alpha", "2", first), self.batch_line("beta", "2", second)]
                showrunner = self.showrunner_state()
                stop_sent = False
                reviews_at_stop: list[str] = []

                def stop_publisher(child: subprocess.Popen[str]) -> subprocess.Popen[str]:
                    nonlocal stop_sent
                    if isinstance(child.args, list) and "--publish-review" in child.args:
                        stop_sent = True
                        if outcome == "publisher exits before writing":
                            child.kill()
                        elif outcome == "stop before staff delivery":
                            staff_file = Path(self.env["STAFF_FILE"])
                            saved = staff_file.read_bytes()
                            _ = staff_file.write_text("invalid staff JSON")

                            def stop(*delivery: object) -> None:
                                self.assertEqual(delivery[0], signal.SIGTERM)
                                reviews_at_stop.append(review.read_text() if review.exists() else "")
                                _ = staff_file.write_bytes(saved)

                            _ = signal.signal(signal.SIGTERM, stop)
                            signal.raise_signal(signal.SIGTERM)
                        else:
                            signal.raise_signal(signal.SIGTERM)
                            child.terminate()
                    return child

                if outcome == "stop after publication":
                    validation_push = merge_checkpoint.run_validation_push

                    def stop_after_push(command: list[str], checkout: Path, log: Path, environment: dict[str, str],
                                        *, pass_fds: tuple[int, ...] = ()) -> str:
                        output = validation_push(command, checkout, log, environment, pass_fds=pass_fds)
                        if "--publish-only" in command:
                            published = command[-1]
                            self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), published)
                            handler = signal.getsignal(signal.SIGTERM)
                            if not callable(handler):
                                self.fail("the batch run has no stop handler")
                            handler(signal.SIGTERM, None)
                        return output

                    with patch.object(merge_checkpoint, "run_validation_push", side_effect=stop_after_push):
                        result = self.land_batch(batch)
                elif outcome == "stop after CI follow":
                    report = checkpoint_gate.report

                    def stop_at_push_report(step: str, state: str, detail: str) -> None:
                        nonlocal stop_sent
                        if not stop_sent and (step, state) == ("push", "ok") and detail.startswith("validated and pushed "):
                            _, follow = self.events("push_direct.sh")
                            self.assertEqual(follow[0], "--follow-published")
                            self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), follow[1])
                            stop_sent = True
                            signal.raise_signal(signal.SIGTERM)
                        report(step, state, detail)

                    with patch.object(checkpoint_gate, "report", side_effect=stop_at_push_report):
                        result = self.land_batch(batch)
                    self.assertTrue(stop_sent)
                elif outcome == "second directory sync fails":
                    with (patch.object(code_pin, "CODE_ROOT", code_checkout),
                          patch.object(merge_checkpoint, "subprocess", subprocess)):
                        result = self.land_batch(batch)
                elif updated_reader or outcome in ("publisher exits before writing", "stop before staff delivery"):
                    try:
                        with (patch.object(code_pin, "CODE_ROOT", code_checkout),
                              patch.object(merge_checkpoint, "subprocess", subprocess)):
                            if outcome in ("stop during review publication", "publisher exits before writing",
                                           "stop before staff delivery"):
                                with self.at_publisher_start(stop_publisher):
                                    result = self.land_batch(batch)
                            else:
                                result = self.land_batch(batch)
                            if outcome == "publisher exits before writing":
                                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                                self.assertIn(f"change review: failed — {review}:", result.stdout)
                                self.assert_entries_added(review, *self.git("rev-list", "--first-parent", "-n", "2", "HEAD").split())
                                result = self.land_batch(batch)
                    finally:
                        sys.meta_path[:] = [finder for finder in sys.meta_path
                                            if not isinstance(finder, code_pin.PinnedCode) or finder.root != code_checkout]
                else:
                    result = self.land_batch(batch)
                if outcome == "second list fails":
                    # List 2607: a change that cannot go on its item stops the promotion before main moves.
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), start)
                    self.assertEqual(beta_review.read_text(), "# Incomplete list\n")
                    self.assertIn(f"{beta_review} has no `## To review` section", result.stdout)
                    self.assertEqual(result.stdout.count("main did not move"), 2, result.stdout)
                    continue
                if outcome == "second directory sync fails":
                    # List 2467 rule 1 (astra P1-6): rows of an unconfirmed list write can lack their item links,
                    # so the run fails. The merges are on main, and the next merge run binds the rows.
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    _ = self.assert_landed(start, [first, second])
                    self.assertIn(f"change review: failed — {beta_review}: durability unconfirmed", result.stdout)
                    self.assertIn("fixture directory sync failed", result.stdout)
                    self.assertNotIn(f"{beta_review} not written", result.stdout)
                    lines = [line for line in result.stdout.splitlines() if "row(s) added to" in line]
                    self.assertEqual(len(lines), 2, result.stdout)
                    for path, change in ((review, "Alpha changes"), (beta_review, "Beta changes")):
                        self.assertTrue(any(f"1 row(s) added to {path}; | C1 | {change} |" in line for line in lines), lines)
                    for unit in ("alpha", "beta"):
                        self.assertIn(f"send {unit}: phase 2 (", result.stdout)
                    self.assertEqual(result.stdout.count("nothing to resend: the merge is on main"), 2, result.stdout)
                    continue
                if push_failed:
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertEqual(self.showrunner_state(), showrunner)
                    self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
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
                    if published_with_follow_error:
                        self.assertNotIn("batch: stopped", result.stdout)
                        self.assertNotIn("push: failed", result.stdout)
                        actions = [args[0] for args in self.events("push_direct.sh")]
                        self.assertEqual(actions.count("--publish-only"), 1)
                        if outcome == "follow fails":
                            self.assertIn("--follow-published", actions)
                            self.assertIn("CI follow: warning", result.stdout)
                    main = self.git("rev-parse", "main", cwd=self.origin)
                    for unit in ("alpha", "beta"):
                        self.assertEqual(result.stdout.count(f"send {unit}: phase 2 on main {main};"), 1)
                    self.assertEqual([call[call.index("--unit") + 1] for call in self.events("review_regime.py")],
                                     ["alpha", "beta"])
                    if outcome in ("stop during review publication", "publisher exits before writing",
                                   "stop before staff delivery"):
                        self.assertTrue(stop_sent)
                        self.assertTrue(review.is_file(), result.stdout + result.stderr)
                    if outcome == "stop before staff delivery":
                        self.assertEqual(reviews_at_stop, [review.read_text()])
                    self.assertIn("Alpha changes", review.read_text())
                    self.assertIn("Beta changes", beta_review.read_text())
                    if updated_reader:
                        self.assertIn(f" · {merges[1][:9]} |", beta_review.read_text(), result.stdout + result.stderr)
                    self.assertIn("alpha phase 2", self.log.read_text())
                    self.assertIn("beta phase 2", beta_log.read_text())
                    if outcome == "separate lists":
                        lines = [line for line in result.stdout.splitlines() if "row(s) added to" in line]
                        self.assertEqual(len(lines), 2, result.stdout)
                        for path, change in ((review, "Alpha changes"), (beta_review, "Beta changes")):
                            self.assertTrue(any(f"1 row(s) added to {path}; | C1 | {change} |" in line
                                                for line in lines), lines)

    @patch.object(merge_checkpoint, "subprocess", subprocess)
    def test_checkout_moves_wait_for_review_publication(self) -> None:
        for use_installed_code in self.batch_cases((True, False)):
            self.stub_checkout_messages()
            with self.subTest(use_installed_code=use_installed_code), patch.dict(os.environ, self.env, clear=True):
                self.production_doc()
                production = merge_checkpoint.open_gate_checkout(read_production("example"))
                start = self.git("rev-parse", "HEAD")
                tip = self.checkpoint()
                mover_root = self.checkout if use_installed_code else self.root / "numbered-copy"
                blocked: Queue[bool] = Queue()
                flock = fcntl.flock

                def observe_lock(descriptor: int, operation: int) -> None:
                    if operation == fcntl.LOCK_EX:
                        try:
                            flock(descriptor, operation | fcntl.LOCK_NB)
                        except BlockingIOError:
                            blocked.put(True)
                        else:
                            blocked.put(False)
                            return
                    flock(descriptor, operation)

                def move_checkout() -> None:
                    with patch.object(code_pin, "CODE_ROOT", mover_root), patch.object(code_pin, "pin_before_move"):
                        merge_checkpoint.advance_showrunner_checkout(production, tip)

                with ThreadPoolExecutor(max_workers=1) as worker:
                    moves: list[Future[None]] = []
                    observations: list[tuple[bool, str]] = []

                    def start_mover(child: subprocess.Popen[str]) -> subprocess.Popen[str]:
                        if isinstance(child.args, list) and "--publish-review" in child.args:
                            move = worker.submit(move_checkout)
                            moves.append(move)
                            move.add_done_callback(lambda future: blocked.put(False))
                            observations.append((blocked.get(timeout=TEST_HANG_GUARD_SECS),
                                                 self.git("rev-parse", "HEAD")))
                        return child

                    with patch.object(fcntl, "flock", observe_lock), self.at_publisher_start(start_mover):
                        merge_checkpoint.publish_review_after_promotion(production)
                    move, = moves
                    move.result(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(observations, [(True, start)])
                self.assertEqual(self.git("rev-parse", "HEAD"), tip)
                self.assertEqual(self.events("send.py"), [])

    @patch.object(merge_checkpoint, "subprocess", subprocess)
    def test_failed_review_publication_leaves_the_git_batch_pending(self) -> None:
        for outcome in self.batch_cases(("deadline", "git stop")):
            with self.subTest(outcome=outcome):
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
                fetch_lock = self.root / "fetch.lock"
                config = Path(self.env["CONF_DIR"]) / "merge_checkpoint.conf"
                script = """\
import subprocess
import sys

assert sys.stdin.read()
print("publisher output", flush=True)
print("publisher diagnostic", file=sys.stderr, flush=True)
"""
                if outcome == "deadline":
                    _ = config.write_text("# whole: 1..\nreview_publication_timeout_seconds=2\n")
                    fetch = """\
import fcntl
import signal
import sys
with open(sys.argv[1], "a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    print("fetch blocked", flush=True)
    signal.pause()
"""
                    script += f"subprocess.run([sys.executable, '-c', {fetch!r}, {str(fetch_lock)!r}], check=True)\n"
                else:
                    script += "raise SystemExit(23)\n"
                self.write(code, "scripts/production/merge_checkpoint.py", script)
                stops: list[int] = []

                def send_stop(child: subprocess.Popen[str]) -> subprocess.Popen[str]:
                    if outcome == "git stop":
                        self.assertFalse(merge_checkpoint.CHECKPOINT_PUBLISHED.get())
                        stops.append(child.pid)
                        signal.raise_signal(signal.SIGTERM)
                    return child

                with patch.object(code_pin, "CODE_ROOT", code), self.at_publisher_start(send_stop):
                    failed = self.land_batch(batch)
                self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
                self.assertIn("publisher diagnostic", failed.stderr)
                reason = ("publication exceeded its 2-second deadline" if outcome == "deadline"
                          else "publication exited 23")
                report = f"change review: failed — {review}: {reason}"
                self.assertIn(report, failed.stdout)
                self.assertIn(f"{reason}; {merge_checkpoint.PUBLICATION_RETRY}", failed.stdout)
                self.assertNotIn("resend the checkpoint", failed.stdout)
                self.assertLess(failed.stdout.index("publisher output"), failed.stdout.index(report))
                self.assert_entries_added(review, *self.git("rev-list", "--first-parent", "-n", "2", "HEAD").split())
                completed = self.checkout / self.git("rev-parse", "--git-path", "checkpoint-completed")
                self.assertEqual(list(completed.glob("*/promotion")), [])
                if outcome == "deadline":
                    self.assertIn("fetch blocked", failed.stdout)
                    with fetch_lock.open("a") as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    config.unlink()
                else:
                    self.assertEqual(len(stops), 1)
                    self.assertIn("batch: stopped", failed.stdout)
                    self.assertLess(failed.stdout.index(report), failed.stdout.index("batch: stopped"))
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin),
                                 self.git("rev-parse", "main", cwd=self.origin))
                resumed = self.land_batch(batch)
                self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
                _ = self.assert_landed(start, [first, second])
                self.assertEqual([row["Change"] for row in change_review.pending(review)], ["Alpha changes", "Beta changes"])


if __name__ == "__main__":
    _ = unittest.main()
