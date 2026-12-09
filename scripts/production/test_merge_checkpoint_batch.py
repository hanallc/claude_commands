"""Land ordered checkpoint batches against private Git repositories."""

from __future__ import annotations

import fcntl
import gzip
from collections.abc import Callable, Generator, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager
import os
from pathlib import Path
from queue import Queue
import select
import shlex
import shutil
import signal
import subprocess
import sys
import unittest
from typing import NamedTuple, cast, final, override
from unittest.mock import Mock, patch

from scripts.aws_target.daily_limit import OUTSIDE_DAILY_LIMIT_FLAG, OutsideDailyLimit, command_daily_limit
from scripts.buildlog import record as build_record
from scripts.production import change_review, checkpoint_gate, land_runs, merge_checkpoint, staff
from scripts.production.production_doc import ProductionDocument, read_production
from scripts.production.staff_test_support import recorded_showrunner, unit_membership
from scripts.lib import atomic_file, code_pin, git_files, main_push_lock, process_group
from scripts.lib.checkout_test_support import write_stdlib_tool
from scripts.lib.fsync_test_support import fsync_skipped
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_names import NAMES_TOML
from scripts.production.merge_checkpoint_test_support import (
    DELIVERS, MergeCheckpointFixture, ShowrunnerCheckoutState, STARTED, STUB, TRIAL, configure_test_environment,
)
from scripts.production.test_roles_audit import WORKER_TERMS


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

    def at_publisher_start(self, action: Callable[[subprocess.Popen[str]], subprocess.Popen[str]]) -> AbstractContextManager[object]:
        watch = process_group.watch_group_leader_exit
        observed: set[int] = set()

        def watch_publisher(child: subprocess.Popen[str]) -> AbstractContextManager[Callable[[float], None]]:
            if child.pid in observed or not isinstance(child.args, list) or "--publish-review" not in child.args:
                return watch(child)
            observed.add(child.pid)
            return watch(action(child))

        return patch.object(process_group, "watch_group_leader_exit", side_effect=watch_publisher)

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
            "shared list", "stop after publication", "stop after CI follow", "follow fails",
            "one unit push failure", "unmatched push failure",
            "earlier step push failure", "separate lists", "second list fails",
            "second directory sync fails", "unrelated branch renamed", "unpublished main integration",
            "promotion changes review code", "review code already moved", "stop during review publication",
            "publisher exits before writing", "stop before staff delivery",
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
                alpha_path, alpha_content = "src/alpha.txt", "alpha change\n"
                code_checkout = code_pin.CODE_ROOT
                moved_during_batch = outcome in ("promotion changes review code", "stop during review publication")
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
                first = self.checkpoint(alpha_path, alpha_content, subject="checkpoint(alpha): batch change\n\n"
                                        + "Change-Review: Alpha changes | Open alpha | The alpha change appears | image 012345abcdef")
                file_diagnostic = outcome in ("one unit push failure", "unmatched push failure", "earlier step push failure")
                beta_path = "src/beta.toml" if file_diagnostic else "src/beta.txt"
                second = self.beta_checkpoint(beta_path, "beta batch change\n", visible=True)
                push_failed = outcome.endswith("push failure")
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
                    with patch.object(code_pin, "CODE_ROOT", code_checkout):
                        result = self.land_batch(batch)
                elif updated_reader or outcome in ("publisher exits before writing", "stop before staff delivery"):
                    try:
                        with patch.object(code_pin, "CODE_ROOT", code_checkout):
                            if outcome in ("stop during review publication", "publisher exits before writing",
                                           "stop before staff delivery"):
                                with self.at_publisher_start(stop_publisher):
                                    result = self.land_batch(batch)
                            else:
                                result = self.land_batch(batch)
                            if outcome == "publisher exits before writing":
                                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                                self.assertIn(f"change review: failed — {review}:", result.stdout)
                                self.assertFalse(review.exists())
                                result = self.land_batch(batch)
                    finally:
                        sys.meta_path[:] = [finder for finder in sys.meta_path
                                            if not isinstance(finder, code_pin.PinnedCode) or finder.root != code_checkout]
                else:
                    result = self.land_batch(batch)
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
                    for unit, merge in zip(("alpha", "beta"), merges):
                        self.assertEqual(result.stdout.count(f"send {unit}: phase 2 merged and pushed as {merge};"), 1)
                    self.assertEqual([call[call.index("--unit") + 1] for call in self.events("review_regime.py")],
                                     ["alpha", "beta"])
                    if outcome in ("stop during review publication", "publisher exits before writing",
                                   "stop before staff delivery"):
                        self.assertTrue(stop_sent)
                        self.assertTrue(review.is_file(), result.stdout + result.stderr)
                    if outcome == "stop before staff delivery":
                        self.assertEqual(reviews_at_stop, [review.read_text()])
                    self.assertIn("Alpha changes", review.read_text())
                    if outcome == "second list fails":
                        self.assertEqual(beta_review.read_text(), "# Incomplete list\n")
                        self.assertIn(f"1 row(s) added to {review}; | C1 | Alpha changes |", result.stdout)
                        self.assertIn(f"change review: failed — {beta_review} not written:", result.stdout)
                        self.assertNotIn(f"{review} not written", result.stdout)
                    else:
                        self.assertIn("Beta changes", beta_review.read_text())
                    if updated_reader:
                        self.assertIn(f" · {merges[1][:9]} |", beta_review.read_text(), result.stdout + result.stderr)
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

    def test_checkout_moves_wait_for_review_publication(self) -> None:
        for use_installed_code in self.batch_cases((True, False)):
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
                self.assertLess(failed.stdout.index("publisher output"), failed.stdout.index(report))
                self.assertFalse(review.exists())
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
        return self.git("rev-parse", "HEAD", cwd=self.gate_checkout)

    def interrupt_batch_before_row(self, rows: list[str], commit: str) -> str:
        merge_row = merge_checkpoint.merge_checked_checkpoint

        def merge_until_row(
            request: merge_checkpoint.MergeRequest, *, batch_checkout: merge_checkpoint.BatchGateRun,
        ) -> merge_checkpoint.CheckedCheckpointMerge:
            if request.commit == commit:
                raise KeyboardInterrupt
            return merge_row(request, batch_checkout=batch_checkout)

        with (patch.object(merge_checkpoint, "merge_checked_checkpoint", merge_until_row),
              self.assertRaises(KeyboardInterrupt)):
            _ = self.land_batch(rows)
        return self.git("rev-parse", "HEAD", cwd=self.gate_checkout)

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
        self.assertEqual(result.stdout.count("Markdown scans: ok — model name scan"), 1)
        self.assertEqual(self.events("checkpoint-test"), [])
        tip = self.git("rev-parse", "production", cwd=self.origin)
        for commit in (alpha, beta, main):
            self.assertEqual(self.git("merge-base", commit, tip), commit)
        self.assertFalse(self.batch_record().exists())

    def test_docs_only_batch_stops_when_the_model_name_scan_fails(self) -> None:
        published = self.git("rev-parse", "production", cwd=self.origin)
        alpha = self.checkpoint("docs/accounts.md", "# Accounts\n")
        beta = self.beta_checkpoint("doc/README.md", "Use /ag" + "ent.\n")

        result = self.land_batch([self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)])

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("red: failed — model name scan: doc/README.md:1:", result.stdout)
        self.assertEqual(self.events("checkpoint-test"), [])
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), published)

    def test_mixed_batch_scans_the_as_built_document_after_the_gate_passes(self) -> None:
        _ = self.checkpoint("config/names.toml", NAMES_TOML, push=False)
        policy = self.checkpoint("scripts/production/role_terms.toml", WORKER_TERMS, push=False)
        _ = self.git("merge", "--ff-only", policy)
        _ = self.git("push", "origin", "production", "production:main")
        path = "docs/as-built/alpha.md"
        alpha = self.checkpoint(path, "Dispatch Codex " + "seats.\nUse /ag" + "ent.\n", subject="docs(alpha): as-built")
        beta = self.beta_checkpoint("src/beta.txt", "Beta change\n")
        rows = [self.batch_line("alpha", "2", alpha, "--as-built"), self.batch_line("beta", "2", beta)]

        result = self.land_batch(rows)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.events("checkpoint-test"), [[]])
        self.assertIn(f"red: failed — role terms audit: {path}:1:", result.stdout)
        self.assertIn(f"model name scan: {path}:2:", result.stdout)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), policy)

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

    def test_a_batch_retry_reuses_green_only_if_the_record_includes_the_shrink_tests(self) -> None:
        for legacy in self.batch_cases((False, True)):
            with self.subTest(legacy=legacy):
                fixture = self.checkpoint("scripts/test_plan.py",
                                          'PLAN = "docs/plans/sdlc-phases-design.md"\n', push=False)
                _ = self.git("merge", "--ff-only", fixture)
                _ = self.git("push", "origin", "production", "production:main")
                published = self.git("rev-parse", "production", cwd=self.origin)
                alpha = self.checkpoint("docs/plans/sdlc-phases-design.md", "# Updated design\n",
                                        subject="shrink(sdlc-phases-design): phase 2 — Complete the phase")
                beta = self.beta_checkpoint("src/beta.txt", "Beta change\n")
                rows = [self.batch_line("alpha", "2", alpha, "--shrink"), self.batch_line("beta", "2", beta)]
                hook = self.origin / "hooks/pre-receive"
                self.executable(hook, "#!/bin/sh\nexit 1\n")

                failed = self.land_batch(rows)

                self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
                self.assertIn("push: failed", failed.stdout)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), published)
                self.assertEqual(self.events("checkpoint-test"), [[]])
                tested = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
                hook.unlink()
                if legacy:
                    record = self.batch_record()
                    saved = record.read_text(encoding="utf-8")
                    _ = record.write_text(saved.replace(f"green\t{tested}\tclosing-tests\n", f"green\t{tested}\n"),
                                          encoding="utf-8")

                retry = self.land_batch(rows)

                self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
                if legacy:
                    self.assertIn("batch: restart", retry.stdout)
                    self.assertEqual(self.events("checkpoint-test"), [[], []])
                else:
                    self.assertIn(f"test: ok — a batch test run ended green on {tested}", retry.stdout)
                    self.assertEqual(self.events("checkpoint-test"), [[]])
                    self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), tested)
                self.assertFalse(self.batch_record().exists())

    def test_as_built_batch_with_a_markdown_symlink_runs_merge_tests(self) -> None:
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
        self.assertEqual(self.events("checkpoint-test"), [[]])
        self.assertNotIn("test: skipped", result.stdout)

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

    def test_a_stop_signal_leaves_the_showrunner_checkout_unchanged(self) -> None:
        start, _, _, rows = self.prepare_row_drop()
        showrunner = self.showrunner_state()
        gate = self.row_drop_gate([])
        before = signal.getsignal(signal.SIGTERM)

        def stop(command: list[str], folder: Path, *, merge_head: str = "",
                 raise_start_errors: bool = False) -> subprocess.CompletedProcess[str]:
            if checkpoint_gate.runs_gate(command) and "--module" not in command:
                self.assertEqual(folder, self.gate_checkout)
                self.assertEqual(self.showrunner_state(), showrunner)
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
        self.assertEqual(self.showrunner_state(), showrunner)
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_a_stop_signal_in_the_module_probes_leaves_the_showrunner_checkout_unchanged(self) -> None:
        start, _, _, rows = self.prepare_row_drop()
        showrunner = self.showrunner_state()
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
        self.assertEqual(self.showrunner_state(), showrunner)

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

    def interrupted_batch(self) -> tuple[str, str, str, list[str]]:
        """Two rows whose batch stops after the merges, before any test run."""
        self.promotions = str(self.promote)
        self.production_doc()
        start = self.git("rev-parse", "HEAD")
        alpha = self.checkpoint("src/alpha.txt", "alpha change\n")
        beta = self.beta_checkpoint("src/beta.txt", "beta change\n")
        rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
        return start, alpha, beta, rows

    def test_retry_clears_an_open_gate_merge_with_a_current_or_legacy_record(self) -> None:
        for legacy in self.batch_cases((False, True)):
            with self.subTest(legacy=legacy):
                start, alpha, beta, rows = self.interrupted_batch()
                git = merge_checkpoint.git

                def interrupt(checkout: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
                    if is_checkpoint_merge(arguments) and arguments[-1] == beta:
                        result = git(checkout, *arguments[:-1], "--no-commit", beta)
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        raise KeyboardInterrupt
                    return git(checkout, *arguments)

                with patch.object(merge_checkpoint, "git", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
                    _ = self.land_batch(rows)
                untested = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
                self.assertEqual(self.git("rev-parse", f"{untested}^2"), alpha)
                self.assertEqual(self.git("rev-parse", "MERGE_HEAD", cwd=self.gate_checkout), beta)
                if legacy:
                    _ = self.batch_record().write_text(f"{alpha}\t{rows[0]}\n{beta}\t{rows[1]}\n")

                retry = self.land_batch(rows)

                self.assertIn(f"batch: restart — no test run ended green on {untested}; merge and test again from {start}",
                              retry.stdout.splitlines())
                self.assertEqual(self.git("status", "--porcelain", cwd=self.gate_checkout), "")
                self.assertEqual(self.git("rev-parse", "--revs-only", "MERGE_HEAD", cwd=self.gate_checkout), "")
                self.assertEqual(self.events("checkpoint-test"), [[]])
                self.assert_restarted(retry, untested, [alpha, beta])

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
        self.assertIn(f"send alpha: phase 2 merged and pushed as {published};", result.stdout)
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
        start, _, _, rows = self.interrupted_batch()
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
                saved = self.batch_record().read_bytes()
                self.assertIn(f"green\t{green}\n".encode(), saved)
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

        changed = self.land_batch([rows[1]])

        self.assertEqual(changed.returncode, 1, changed.stdout + changed.stderr)
        self.assertIn("the queued batch arguments or checkpoint commits changed; resend the original batch", changed.stdout)
        self.assertEqual(self.batch_record().read_bytes(), saved)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), green)
        self.assertEqual(self.git("rev-parse", "HEAD"), start)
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

                def push_then_stop(request: merge_checkpoint.MergeRequest, log_folder: Path, tested_tip: str,
                                   *, markdown: merge_checkpoint.MarkdownScans | None = None) -> str:
                    nonlocal origin_stalled
                    _ = publish(request, log_folder, tested_tip, markdown=markdown)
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
        for kind, path in self.batch_cases((("--shrink", "docs/plans/alpha.md"),
                                            ("--as-built", "docs/as-built/alpha.md"))):
            with self.subTest(kind=kind):
                start = self.git("rev-parse", "HEAD")
                alpha = self.checkpoint(path, "Phase 2 is complete\n")
                beta = self.beta_checkpoint("src/beta.txt", "beta change\n")
                rows = [self.batch_line("alpha", "2", alpha, kind), self.batch_line("beta", "2", beta)]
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
        cases = (("before full gate", False), ("before survivor gate", False),
                 ("before survivor gate", True), ("after survivor gate", False))
        for stop, beta_first in self.batch_cases(cases):
            with self.subTest(stop=stop, beta_first=beta_first):
                start, alpha, beta, rows = self.prepare_row_drop()
                if beta_first:
                    rows.reverse()
                runs: list[RowDropRun] = []
                gate = self.row_drop_gate(runs)
                guarded_drops: list[str] = []
                require_drop_absent = merge_checkpoint.require_drop_absent

                def check_drop(checkout: merge_checkpoint.BatchGateRun, tip: str) -> None:
                    if isinstance(checkout.dropped_commit, merge_checkpoint.DroppedBatchCheckpoint):
                        guarded_drops.append(checkout.dropped_commit.commit)
                    require_drop_absent(checkout, tip)

                def interrupt(command: list[str], folder: Path, *, merge_head: str = "",
                              raise_start_errors: bool = False) -> subprocess.CompletedProcess[str]:
                    if (checkpoint_gate.runs_gate(command) and "--module" not in command
                            and (stop == "before full gate" or stop == "before survivor gate"
                                 and not (folder / "src/drop-alpha.txt").exists())):
                        raise KeyboardInterrupt
                    return gate(command, folder, merge_head=merge_head, raise_start_errors=raise_start_errors)

                with self.mock_row_drop_gate(gate):
                    publish = merge_checkpoint.publish_checkpoint
                    with (patch.object(checkpoint_gate, "run_test_command", side_effect=interrupt),
                          patch.object(merge_checkpoint, "publish_checkpoint",
                                       side_effect=KeyboardInterrupt if stop == "after survivor gate" else publish),
                          self.assertRaises(KeyboardInterrupt)):
                        _ = self.land_batch(rows)
                    record = self.batch_record()
                    untested = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
                    if stop != "before full gate":
                        self.assertEqual(self.git("rev-parse", "HEAD^2", cwd=self.gate_checkout), beta)
                        recorded = record.read_text().splitlines()
                        expected = [beta, alpha] if beta_first else [alpha, beta]
                        self.assertEqual([line.split("\t", 1)[0] for line in recorded[:3]], [*expected, "in-flight"])
                        self.assertIn(f"dropped\t{alpha}", recorded)
                    if stop == "after survivor gate":
                        self.assertIn(f"green\t{untested}", record.read_text().splitlines())
                        checkout = git_files.at(self.checkout)
                        for protected_tip in (alpha, beta, untested):
                            self.assertEqual(merge_checkpoint.saved_batch_use(checkout, protected_tip),
                                             merge_checkpoint.SavedBatchUsesTip(record))
                        self.assertIsInstance(merge_checkpoint.saved_batch_use(checkout, start),
                                              merge_checkpoint.NoSavedBatchUse)
                    else:
                        self.assertNotIn("\ngreen\t", record.read_text())
                    self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
                    runs.clear()
                    with patch.object(merge_checkpoint, "require_drop_absent", side_effect=check_drop):
                        retry = self.land_batch(rows)
                self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
                if stop == "after survivor gate":
                    self.assertIn(f"batch: resume — a test run ended green on {untested}; publishing that commit",
                                  retry.stdout.splitlines())
                    self.assertEqual(runs, [])
                    self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), untested)
                else:
                    self.assertIn(f"batch: restart — no test run ended green on {untested}; merge and test again from {start}",
                                  retry.stdout.splitlines())
                    self.assertNotIn("is already merged", retry.stdout)
                if stop == "before full gate":
                    self.assertIn("batch: dropped — alpha phase 2", retry.stdout)
                    self.assertEqual(runs[0], RowDropRun(False, True, True, False))
                    self.assertEqual(runs[-1], RowDropRun(False, False, True, False))
                    self.assertEqual(sum(run.probe for run in runs), 4)
                else:
                    self.assertNotIn("batch: dropped", retry.stdout)
                    if stop == "before survivor gate":
                        self.assertEqual(runs, [RowDropRun(False, False, True, False)])
                self.assertIn(alpha, guarded_drops)
                _ = self.assert_landed(start, [beta])
                self.assertFalse(record.exists())

    def test_crash_resume_of_partial_batch_red_stops_all_rows(self) -> None:
        start, alpha, beta, rows = self.prepare_row_drop()
        runs: list[RowDropRun] = []
        merge = merge_checkpoint.merge

        def interrupt(
            request: merge_checkpoint.MergeRequest, *,
            batch_checkout: merge_checkpoint.BatchGateRun | merge_checkpoint.NoBatchGateRun,
        ) -> str:
            assert isinstance(batch_checkout, merge_checkpoint.BatchGateRun)
            if isinstance(batch_checkout.dropped_commit, merge_checkpoint.DroppedBatchCheckpoint):
                self.assertEqual(batch_checkout.dropped_commit.commit, alpha)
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
            saved = record.read_text()
            self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
        with patch.dict("os.environ", self.env):
            drop_detail = land_runs.last_results()[alpha]["detail"]
        runs.clear()
        with self.mock_row_drop_gate(self.row_drop_gate(runs, survivor_red=True)):
            resend = self.land_batch(rows)

        self.assertEqual(resend.returncode, 1, resend.stdout + resend.stderr)
        self.assertEqual(saved.splitlines(), [f"{alpha}\t{rows[0]}", f"{beta}\t{rows[1]}", "in-flight\t-",
                                             f"dropped\t{alpha}", f"drop-detail\t{drop_detail}"])
        self.assertIn("send beta:", resend.stdout)
        self.assertIn(f"batch: restart — no test run ended green on {start}; merge and test again from {start}",
                      resend.stdout.splitlines())
        self.assertNotIn("batch: dropped", resend.stdout)
        self.assertEqual(runs, [RowDropRun(False, False, True, False)])
        self.assert_rolled_back(start)

    def test_batch_retry_keeps_the_drop_across_a_land_result_write_failure(self) -> None:
        cases = (("write fails", False), ("interrupted before write", False), ("write fails", True))
        for failure, changed in self.batch_cases(cases):
            with self.subTest(failure=failure, changed=changed):
                start, alpha, beta, rows = self.prepare_row_drop()
                showrunner = self.showrunner_state()
                saved_at_write: list[str] = []
                record_result = land_runs.record_result

                def fail_drop_result(*, commit: str, production: str, unit: str, phase: str,
                                     landed: bool, step: str, state: str, detail: str) -> None:
                    if commit == alpha and state == "dropped":
                        saved_at_write.extend(self.batch_record().read_text().splitlines())
                        if failure == "interrupted before write":
                            raise KeyboardInterrupt
                        raise OSError("fixture drop result write failed")
                    record_result(commit=commit, production=production, unit=unit, phase=phase,
                                  landed=landed, step=step, state=state, detail=detail)

                runs: list[RowDropRun] = []
                with (self.mock_row_drop_gate(self.row_drop_gate(runs)),
                      patch.object(land_runs, "record_result", side_effect=fail_drop_result)):
                    if failure == "interrupted before write":
                        with self.assertRaises(KeyboardInterrupt):
                            _ = self.land_batch(rows)
                    else:
                        result = self.land_batch(rows)
                        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                        self.assertIn("fixture drop result write failed", result.stdout)
                self.assertEqual(self.showrunner_state(), showrunner)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
                with patch.dict("os.environ", self.env):
                    land_results = land_runs.last_results()
                self.assertFalse(alpha in land_results and land_results[alpha]["state"] == "dropped")

                if changed:
                    saved = self.batch_record().read_bytes()
                    with patch.object(land_runs, "record_result", side_effect=fail_drop_result):
                        refused = self.land_batch([rows[1]])
                    self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                    self.assertIn("could not record the drop of alpha phase 2", refused.stdout)
                    self.assertEqual(self.batch_record().read_bytes(), saved)
                    self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
                runs.clear()
                with self.mock_row_drop_gate(self.row_drop_gate(runs)):
                    retry = self.land_batch([rows[1]] if changed else rows)

                self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
                if changed:
                    self.assertIn("batch: retired — the stale batch record", retry.stdout)
                self.assertEqual(runs, [RowDropRun(False, False, True, False)])
                self.assertIn(f"dropped\t{alpha}", saved_at_write)
                self.assertNotIn("batch: dropped", retry.stdout)
                with patch.dict("os.environ", self.env):
                    dropped = land_runs.last_results()[alpha]
                self.assertFalse(dropped["landed"])
                self.assertEqual(dropped["state"], "dropped")
                self.assertIn(RED_MODULE, dropped["detail"])
                self.assertIn(f"drop-detail\t{dropped['detail']}", saved_at_write)
                _ = self.assert_landed(start, [beta])

    def test_batch_reports_the_drop_once_when_a_signal_is_pending(self) -> None:
        for stop_at in self.batch_cases(("drop result", "survivor gate")):
            with self.subTest(stop_at=stop_at):
                start, alpha, beta, rows = self.prepare_row_drop()
                showrunner = self.showrunner_state()
                record_result = land_runs.record_result
                pending: list[bool] = []

                def record_then_stop(*, commit: str, production: str, unit: str, phase: str,
                                     landed: bool, step: str, state: str, detail: str) -> None:
                    record_result(commit=commit, production=production, unit=unit, phase=phase,
                                  landed=landed, step=step, state=state, detail=detail)
                    if stop_at == "drop result" and commit == alpha and state == "dropped":
                        signal.raise_signal(signal.SIGTERM)
                        pending.append(signal.SIGTERM in cast(set[signal.Signals], signal.sigpending()))

                runs: list[RowDropRun] = []
                gate = self.row_drop_gate(runs)

                def run_then_stop(command: list[str], folder: Path, *, merge_head: str = "",
                                  raise_start_errors: bool = False) -> subprocess.CompletedProcess[str]:
                    result = gate(command, folder, merge_head=merge_head, raise_start_errors=raise_start_errors)
                    if (stop_at == "survivor gate" and checkpoint_gate.runs_gate(command) and "--module" not in command
                            and (folder / "src/keep-beta.txt").exists() and not (folder / "src/drop-alpha.txt").exists()):
                        self.assertEqual(land_runs.last_results()[alpha]["state"], "dropped")
                        signal.raise_signal(signal.SIGTERM)
                        self.fail("SIGTERM did not stop the survivor gate")
                    return result

                with (self.mock_row_drop_gate(run_then_stop),
                      patch.object(land_runs, "record_result", side_effect=record_then_stop)):
                    stopped = self.land_batch(rows)

                self.assertEqual(stopped.returncode, 1, stopped.stdout + stopped.stderr)
                self.assertIn("batch: stopped", stopped.stdout)
                if stop_at == "drop result":
                    self.assertEqual(pending, [True])
                else:
                    self.assertEqual(runs[-1], RowDropRun(False, False, True, False))
                self.assertEqual(self.showrunner_state(), showrunner)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
                record = self.batch_record()
                self.assertIn(f"dropped\t{alpha}", record.read_text().splitlines())
                with patch.dict("os.environ", self.env):
                    drop_result = land_runs.last_results()[alpha]
                runs.clear()
                with self.mock_row_drop_gate(self.row_drop_gate(runs)):
                    retry = self.land_batch([rows[1]])

                self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
                self.assertIn("batch: retired — the stale batch record", retry.stdout)
                self.assertEqual(runs, [RowDropRun(False, False, True, False)])
                with patch.dict("os.environ", self.env):
                    self.assertEqual(land_runs.last_results()[alpha], drop_result)
                notices = [line for line in (stopped.stdout + retry.stdout).splitlines() if line.startswith("send alpha:")]
                self.assertEqual(len(notices), 1, stopped.stdout + retry.stdout)
                self.assertIn(f"phase 2 ({alpha[:12]}): red modules {RED_MODULE}", notices[0])
                self.assertIn("Repair the red modules and send a new checkpoint", notices[0])
                _ = self.assert_landed(start, [beta])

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
        showrunner = self.showrunner_state()

        result = self.land_batch([self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)])

        self.assert_red_batch(result, alpha, beta)
        self.assert_rolled_back(start)
        self.assertEqual(self.showrunner_state(), showrunner)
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
        self.assertEqual([self.git("rev-parse", "HEAD^1^2", cwd=self.gate_checkout), self.git("rev-parse", "HEAD^2", cwd=self.gate_checkout)], [alpha, beta])
        self.assertTrue(self.batch_record().exists())
        self.assertEqual(self.events("verify.sh"), [])
        (self.state / "fail-always-test-alpha-proof").touch()
        untested = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)

        result = self.land_batch(rows)

        self.assertIn(f"batch: restart — no test run ended green on {untested}; merge and test again from {start}",
                      result.stdout.splitlines())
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

    def test_batch_publication_keeps_showrunner_work_added_during_tests(self) -> None:
        for edit in self.batch_cases(("dirty files", "diverged tip")):
            with self.subTest(edit=edit):
                self.push = "validate_and_push"
                self.production_doc()
                start = self.git("rev-parse", "HEAD")
                alpha = self.checkpoint("src/formatter-trigger.txt", "format this\n")
                beta = self.beta_checkpoint("src/beta.txt", "clean beta change\n")
                tested: list[str] = []
                kept: list[ShowrunnerCheckoutState] = []
                run_command = checkpoint_gate.run_test_command

                def run(command: list[str], folder: Path, *, merge_head: str = "",
                        raise_start_errors: bool = False) -> subprocess.CompletedProcess[str]:
                    if command == ["checkpoint-test"]:
                        self.assertEqual(folder, self.gate_checkout)
                        self.assertEqual(self.git("rev-parse", "HEAD"), start)
                        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
                        tested.append(self.git("rev-parse", "HEAD", cwd=folder))
                        self.write(self.checkout, "README.md", "Operator draft\n")
                        _ = self.git("add", "README.md")
                        if edit == "diverged tip":
                            _ = self.git("commit", "-m", "Operator commit during tests")
                        else:
                            self.write(self.checkout, "README.md", "Operator unstaged edit\n")
                            self.write(self.checkout, "operator-notes.txt", "Keep these notes\n")
                        kept.append(self.showrunner_state())
                    return run_command(command, folder, merge_head=merge_head, raise_start_errors=raise_start_errors)

                write_stdlib_tool(self.bin / "validate_and_push.sh", VALIDATION_STUB + r'''
import subprocess
Path("src/formatter-trigger.txt").write_text("formatted\n")
subprocess.run(["git", "commit", "-am", "Format alpha"], check=True, timeout=TEST_HANG_GUARD_SECS)
''')
                with patch.object(checkpoint_gate, "run_test_command", side_effect=run):
                    result = self.land_batch([self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)])

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                tested_tip, = tested
                expected_checkout, = kept
                self.assertEqual(self.showrunner_state(), expected_checkout)
                notes = [line for line in result.stdout.splitlines() if line.startswith("showrunner checkout: kept")]
                self.assertEqual(len(notes), 1, result.stdout)
                if edit == "dirty files":
                    self.assertRegex(notes[0], r"(?i)dirty|uncommitted|local changes")
                else:
                    self.assertRegex(notes[0], r"(?i)diverg|ancestor|does not contain|fast.forward")
                    self.assertNotIn(expected_checkout.head,
                                     self.git("rev-list", f"{start}..production", cwd=self.origin).splitlines())
                published = self.git("rev-parse", "production", cwd=self.origin)
                self.assertEqual(self.git("rev-parse", "production^", cwd=self.origin), tested_tip)
                self.assertEqual(self.git("show", "production:src/formatter-trigger.txt", cwd=self.origin), "formatted")
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.gate_checkout), published)

    def test_a_branch_switch_during_validation_preserves_the_showrunner_checkout(self) -> None:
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
                self.assertNotEqual(self.git("rev-parse", "production", cwd=self.origin), start)
                self.assertEqual(self.git("rev-parse", "HEAD"), start)
                self.assertIn("showrunner checkout: kept", result.stdout)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_branch_switch_after_the_fast_forward_check_keeps_both_branches(self) -> None:
        start = self.git("rev-parse", "HEAD")
        _ = self.git("branch", "operator", start)
        alpha = self.checkpoint()
        beta = self.beta_checkpoint("src/beta.txt", "beta change\n")
        rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
        pin_before_move = code_pin.pin_before_move

        def switch_branch(checkout: Path) -> code_pin.PinnedCode | None:
            pin = pin_before_move(checkout)
            if checkout == self.checkout:
                _ = self.git("switch", "operator")
            return pin

        with patch.object(code_pin, "pin_before_move", side_effect=switch_branch):
            result = self.land_batch(rows)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("showrunner checkout: kept", result.stdout)
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD"), "operator")
        self.assertEqual(self.git("rev-parse", "HEAD", "production").splitlines(), [start, start])
        self.assertEqual(self.git("status", "--porcelain"), "")
        published = self.git("rev-parse", "production", cwd=self.origin)
        self.assertEqual(self.git("rev-parse", f"{published}^1^2", f"{published}^2").splitlines(), [alpha, beta])

    def test_batch_stop_keeps_the_gate_failure_and_notifies_pending_rows(self) -> None:
        cases = ("invalid result log", "completed later row", "dirty showrunner", "later merge parent")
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
                    self.assertEqual(self.git("rev-parse", "HEAD^1^2", cwd=self.gate_checkout), later)

                (self.state / "fail-always-test-alpha-proof").touch()
                if case == "dirty showrunner":
                    self.write(self.checkout, "README.md", "Operator draft\n")
                showrunner = self.showrunner_state()
                result = self.land_batch(rows)
                self.assertEqual(self.showrunner_state(), showrunner)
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
                elif case == "dirty showrunner":
                    self.assertIn("red: failed — package alpha-proof failed", result.stdout)
                    self.assertEqual((self.checkout / "README.md").read_text(), "Operator draft\n")
                    self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), rollback_tip)
                    self.assertEqual(self.receipts(), [])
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

    def test_resumed_batch_red_retest_preserves_the_showrunner_checkout(self) -> None:
        for change in self.batch_cases(("dirty file", "operator commit", "clean checkout")):
            with self.subTest(change=change):
                start = self.git("rev-parse", "HEAD")
                alpha = self.checkpoint()
                beta = self.beta_checkpoint("src/beta.txt", "clean beta change\n")
                rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
                with (patch.object(merge_checkpoint, "prepare_checkpoint", side_effect=KeyboardInterrupt),
                      self.assertRaises(KeyboardInterrupt)):
                    _ = self.land_batch(rows)
                initial_tip = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
                showrunner = self.showrunner_state()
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
    Path({str(self.checkout / "README.md")!r}).write_text("operator edit\\n")
elif {change!r} == "operator commit":
    subprocess.run(["git", "-C", {str(self.checkout)!r}, "commit", "--allow-empty", "-m", "Operator commit"],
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
                if change == "dirty file":
                    self.assertEqual(self.git("rev-parse", "HEAD"), start)
                    self.assertEqual((self.checkout / "README.md").read_text(), "operator edit\n")
                elif change == "operator commit":
                    self.assertEqual(self.git("show", "-s", "--format=%s", "HEAD"), "Operator commit")
                    self.assertEqual(self.git("rev-parse", "HEAD^"), start)
                else:
                    self.assertEqual(self.showrunner_state(), showrunner)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
                self.assertEqual(self.receipts(), [])

    def test_a_restart_keeps_an_operator_merge_of_a_pending_row_open(self) -> None:
        start = self.git("rev-parse", "HEAD")
        _ = self.checkpoint("src/alpha.txt", "alpha first change\n", push=False)
        alpha = self.checkpoint("src/beta.txt", "alpha second change\n")
        _ = self.beta_checkpoint("src/alpha.txt", "beta first change\n")
        beta = self.beta_checkpoint("src/beta.txt", "beta second change\n")
        rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
        untested = self.interrupt_batch_before_row(rows, beta)
        self.assertEqual(self.git("rev-parse", "HEAD^2", cwd=self.gate_checkout), alpha)
        _ = self.git("merge", "--no-ff", "--no-commit", beta)
        self.write(self.checkout, "src/alpha.txt", "operator resolution\n")
        _ = self.git("add", "src/alpha.txt")
        saved_index = (self.checkout / ".git/index").read_bytes()

        result = self.land_batch(rows)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"batch: restart — no test run ended green on {untested}; merge and test again from {start}",
                      result.stdout.splitlines())
        self.assertIn("conflicts: held", result.stdout)
        notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
        self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"])
        self.assertEqual(self.git("rev-parse", "HEAD"), start)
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
        untested = self.interrupt_batch_before_row(rows, beta)
        self.assertEqual(self.git("rev-parse", "HEAD^2", cwd=self.gate_checkout), alpha)
        self.executable(self.bin / "verify.sh", STUB + f'''
Path({str(self.gate_checkout / manifest)!r}).write_text("[package]\\n")
raise SystemExit(1)
''')

        result = self.land_batch(rows)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.events("verify.sh"), [["test", "alpha-proof"]])
        notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
        self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta", "send alpha"])
        self.assertIn(f"phase 2 ({alpha[:12]}): this row's tests include a red step", notices[0])
        self.assertIn(f"batch: restart — no test run ended green on {untested}; merge and test again from {start}",
                      result.stdout.splitlines())
        self.assertIn(f"phase 2 ({beta[:12]}): this row's tests include no reported red step", notices[1])
        self.assertIn(f"phase 3 ({later[:12]}): this row's tests include no reported red step", notices[2])
        self.assertEqual(self.git("rev-parse", "HEAD"), start)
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
