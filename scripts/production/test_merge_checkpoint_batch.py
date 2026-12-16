"""Land ordered checkpoint batches against private Git repositories."""

from __future__ import annotations

import fcntl
from collections.abc import Callable, Generator, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager, redirect_stdout
from io import StringIO
import os
from pathlib import Path
from queue import Queue
import select
import shlex
import signal
import subprocess
import sys
import unittest
from typing import NamedTuple, final, override
from unittest.mock import Mock, call, patch

from scripts.production import list_records
from scripts.aws_target.daily_limit import OUTSIDE_DAILY_LIMIT_FLAG, OutsideDailyLimit, command_daily_limit
from scripts.build_queue.admission_records import ItemRecord
from scripts.production import change_review, checkpoint_gate, delivery_store, land_queue, land_runs, merge_bisect, merge_checkpoint, merge_group_record, merge_records, promotion, staff
from scripts.production.change_review_test_support import fixture_list_items, registered_fixture_image
from scripts.production.production_doc import ProductionDocument, read_production
from scripts.production.staff_test_support import fixture_member, recorded_showrunner, unit_membership
from scripts.agents.remote import local_machine
from scripts.lib import atomic_file, code_pin, main_push_lock, process_group
from scripts.lib.checkout_test_support import write_stdlib_tool
from scripts.lib.fsync_test_support import fsync_skipped
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production.merge_checkpoint_test_support import (
    DELIVERS, MergeCheckpointFixture, ShowrunnerCheckoutState, STARTED, STUB, TRIAL, configure_test_environment,
    invoke_checkpoint,
)


def setUpModule() -> None:
    configure_test_environment()


def is_checkpoint_merge(arguments: tuple[str, ...]) -> bool:
    return arguments[:1] == ("merge",) and "--no-ff" in arguments


VALIDATION_STUB = STUB.split("\n", 1)[1]


def seed_legacy_batch(fixture: MergeCheckpointFixture, lines: Iterable[str]) -> None:
    """Save the exact pending batch before a subprocess resumes it."""
    path = Path(fixture.git("rev-parse", "--path-format=absolute", "--git-path", "checkpoint-batches/production"))
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = "".join(f"{shlex.split(line)[2]}\t{line}\n" for line in lines)
    _ = path.write_text(rows + "in-flight\t-\n", encoding="utf-8")


@final
class LegacyBatchFinished(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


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
        _ = self.env.setdefault("GATE_STATE_DIR", str(self.root / "gate-state"))
        pushed = shlex.quote(str(self.state / "pushed-refs"))
        self.executable(self.origin / "hooks/post-receive", f"#!/bin/sh\nexec cat >> {pushed}\n")
        run_batch = merge_checkpoint.run_batch

        def resume(batch: merge_checkpoint._GroupBatch) -> None:  # pyright: ignore[reportPrivateUsage]
            production = batch.production
            requests = tuple(batch.requests.values())
            upstream = self.git("rev-parse", f"refs/remotes/origin/{production.merge_branch}", cwd=production.checkout)
            with merge_checkpoint.batch_resume_record(production, requests, upstream) as record:
                try:
                    dropped = record.legacy_exclusion
                    if isinstance(dropped, merge_checkpoint.DroppedBatchCheckpoint) and dropped.detail:
                        owner = next(item for item in requests if item.commit == dropped.commit)
                        saved_owner = merge_checkpoint.SavedDropOwner(owner.unit.name, owner.phase)
                        if error := merge_checkpoint.saved_drop_result_error(production.name, saved_owner, dropped):
                            raise LegacyBatchFinished(merge_checkpoint.hold_for_drop_result(record, owner, error))
                    remaining, resumed = merge_checkpoint.resume_merged_items(record)
                    status = (merge_checkpoint.run_pending_batch(remaining, record) or resumed) if remaining else resumed
                    if status == 0:
                        record.keep_dropped_for_retry = False
                except merge_checkpoint.BatchStopped:
                    status = merge_checkpoint.finish_interrupted_batch(record, requests)
            raise LegacyBatchFinished(status)

        def run_legacy(requests: tuple[merge_checkpoint.MergeRequest, ...]) -> int:
            with patch.object(merge_checkpoint, "_matching_group", side_effect=resume):
                try:
                    return run_batch(requests)
                except LegacyBatchFinished as result:
                    return result.status

        with patch.object(merge_checkpoint, "run_batch", side_effect=run_legacy):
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

    def stub_checkout_messages(self) -> None:
        common = Path(self.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
        lock_path = common / "main-push.lock"
        lock_probe = f'''
import fcntl
from pathlib import Path
with Path({str(lock_path)!r}).open("a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
'''
        registry = self.bin / "showrunners.py"
        self.executable(registry, "#!/usr/bin/env python3\nimport sys\n"
                        + lock_probe
                        + "assert sys.argv[1:] == ['address', 'example']\n"
                        + "print('session:fake-showrunner')\n")
        self.env["MERGE_CHECKPOINT_SHOWRUNNERS"] = str(registry)
        self.executable(self.bin / "send.py", STUB + lock_probe)
        self.env["MERGE_CHECKPOINT_SEND"] = str(self.bin / "send.py")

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
                        ["--to", "session:fake-showrunner", "--from", "example", "--text", message, "--timeout", "10"],
                    ])
                else:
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
        tip = self.git("rev-parse", "production", cwd=self.origin)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), tip)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tip)
        for unit in ("alpha", "beta"):
            self.assertEqual(result.stdout.count(f"send {unit}: phase 2 on main {tip};"), 1, result.stdout)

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
        self.assertEqual(self.events("checkpoint-test"), [])
        tip = self.git("rev-parse", "production", cwd=self.origin)
        for commit in (alpha, beta, main):
            self.assertEqual(self.git("merge-base", commit, tip), commit)
        self.assertFalse(self.batch_record().exists())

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

    def assert_rolled_back(self, start: str) -> None:
        self.assertEqual(self.git("rev-parse", "HEAD"), start)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertFalse((self.checkout / ".git/MERGE_HEAD").exists())
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
        self.assertFalse(self.batch_record().exists())
        self.assertEqual(self.receipts(), [])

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

    def interrupted_batch(self) -> tuple[str, str, str, list[str]]:
        """Two rows whose batch stops after the merges, before any test run."""
        self.promotions = str(self.promote)
        self.production_doc()
        start = self.git("rev-parse", "HEAD")
        alpha = self.checkpoint("src/alpha.txt", "alpha change\n")
        beta = self.beta_checkpoint("src/beta.txt", "beta change\n")
        rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
        return start, alpha, beta, rows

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

    def test_batch_publication_keeps_showrunner_work_added_during_tests(self) -> None:
        cases = (("dirty files", False), ("diverged tip", False), ("dirty files", True))
        for edit, send_fails in self.batch_cases(cases):
            with self.subTest(edit=edit, send_fails=send_fails):
                self.stub_checkout_messages()
                if send_fails:
                    sender = self.bin / "send.py"
                    self.executable(sender, sender.read_text() + 'print("fixture send failed", file=sys.stderr)\n'
                                    + 'raise SystemExit(1)\n')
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
                reason = ("the checkout has local changes" if edit == "dirty files"
                          else f"the checkout cannot fast-forward to {published}")
                message = (f"showrunner checkout {self.checkout} kept at {expected_checkout.head[:7]} "
                           f"(the merged tip is {published[:7]}): {reason}. Clear the cause; the next merge moves it.")
                self.assertEqual(self.events("send.py"), [
                    ["--to", "session:fake-showrunner", "--from", "example", "--text", message, "--timeout", "10"],
                ])
                errors = [line for line in result.stdout.splitlines() if line.startswith("showrunner checkout message:")]
                self.assertEqual(errors, ["showrunner checkout message: send.py: stderr: fixture send failed"]
                                 if send_fails else [])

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
        success = (f"send alpha: phase 2 published to production as {tip}, not on main; "
                   + "wait for the on-main notice before the next step")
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


GROUP_X = "production/test_x.py"
GROUP_Y = "production/test_y.py"
GROUP_MAIN = "production/test_main.py"
GROUP_GATE = "python3 scripts/production/gate.py --tests-only"


class GroupRow(NamedTuple):
    unit: str
    commit: str
    item: str
    path: str
    names_item: bool = True


class GroupGateCall(NamedTuple):
    command: tuple[str, ...]
    commit: str
    tree: str
    present: frozenset[str]
    main: str
    promoted: str


class GroupBatchFixture(MergeCheckpointFixture):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.review: Path = Path()
        self.start: str = ""
        self.group_rows: dict[str, GroupRow] = {}
        self.queued_commits: set[str] = set()
        self.extra_markers: set[str] = set()
        self.gates: list[GroupGateCall] = []
        self.last_batch_output: str = ""
        self.reload_part: Mock = Mock()
        self.exec_next_group_part: Callable[[str], None] = merge_checkpoint._exec_next_group_part  # pyright: ignore[reportPrivateUsage]

    @override
    def setUp(self) -> None:
        _ = self.enterContext(fsync_skipped())
        super().setUp()
        self.reload_part = self.enterContext(patch.object(merge_checkpoint, "_exec_next_group_part"))
        self.review = Path(self.env["HOME"]) / "rust/hanadocs/change-review/change-review - example.md"
        self.env.update(GATE_STATE_DIR=str(self.root / "group-state"), BUILDLOG_DIR=str(self.root / "buildlog"))
        self.promotions: str = str(self.promote)
        self.start = self.git("rev-parse", "HEAD")
        self.group_rows.clear()
        self.extra_markers.clear()
        self.gates.clear()
        self.production_doc(merge_tests_line=f"- **Merge tests:** `{GROUP_GATE}`", change_review=self.review)

    def row(self, unit: str, number: int, *, path: str = "", content: str = "Change\n",
            ancestor: GroupRow | None = None, additional_item: int | None = None, names_item: bool = True,
            review_line: bool = True, subject: str = "", review_text: str = "") -> GroupRow:
        path = path or f"src/{unit}-part.txt"
        fixture_list_items(self.env, number)
        image = registered_fixture_image(Path(self.env["REVIEW_LINKS_ROOT"]), "012345abcdef")
        trees = {"alpha": (self.unit, "alpha-branch"), "beta": (self.other, "beta-branch")}
        if unit in trees:
            folder, branch = trees[unit]
        else:
            folder, branch = self.root / unit, f"{unit}-branch"
            _ = self.git("worktree", "add", "-b", branch, str(folder), self.start)
            owner = staff.showrunner_owner("example", staff.snapshot())
            _ = fixture_member("unit", name=unit, parent=owner.id,
                               worktree=staff.PresentWorktree(local_machine(), folder))
            self.write(folder, ".unit.toml", f'plan = "docs/plans/{unit}.md"\nresponsibilities = []\n')
        if ancestor is not None:
            _ = self.git("merge", "--ff-only", ancestor.commit, cwd=folder)
        self.write(folder, path, content)
        _ = self.git("add", "--", path, cwd=folder)
        item = f"L{number}"
        trailer = f"Change-Review-Item: {item}\n" if names_item else ""
        review = review_text.replace("{image}", image) or (
            f"Change-Review: Change {unit} | Open the change | The change appears | image {image}")
        message = f"{subject or f'Change {unit}'}\n\n{trailer}{review if review_line else ''}".rstrip()
        _ = self.git("commit", "-m", message, cwd=folder, fixture_trailer=False)
        if additional_item is not None:
            fixture_list_items(self.env, additional_item)
            self.write(folder, path, content + "Second change.\n")
            _ = self.git("add", "--", path, cwd=folder)
            message = f"Change {unit} again\n\nChange-Review-Item: L{additional_item}\nChange-Review: none — fixture"
            _ = self.git("commit", "-m", message, cwd=folder, fixture_trailer=False)
        commit = self.git("rev-parse", "HEAD", cwd=folder)
        _ = self.git("push", "origin", branch, cwd=folder)
        row = GroupRow(unit, commit, item, path, names_item)
        self.group_rows[unit] = row
        return row

    def batch(self, *rows: GroupRow, scratch: Path | None = None,
              approve: bool = True, phase: str = "2") -> subprocess.CompletedProcess[str]:
        if approve:
            self.queue_rows(*(row for row in rows if row.commit not in self.queued_commits), phase=phase)
        path = self.root / "group-batch.txt"
        lines = [shlex.join((row.unit, phase, row.commit, "--started", STARTED, "--review-trial", TRIAL,
                             "--list-item", row.item, "--delivers", f"Delivers List {row.item[1:]}." if row.names_item else "Change code.",
                             "--scratch", str(scratch or self.state))) for row in rows]
        _ = path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result = self.invoke(["--production", "example", "--batch", str(path)])
        self.last_batch_output = result.stdout + result.stderr
        return result

    def queue_rows(self, *rows: GroupRow, approved_by: str | None = "fixture-producer",
                   delivers: str | None = None, phase: str = "2") -> None:
        # The queued line matches the line that batch() sends, so a resend changes no input (List 2467 rule D).
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            for row in rows:
                words = delivers or f"Delivers List {row.item[1:]}."
                invocation = shlex.join((row.unit, phase, row.commit, "--started", STARTED, "--review-trial", TRIAL,
                                         "--list-item", row.item, "--delivers", words if row.names_item else "Change code.",
                                         "--scratch", str(self.state)))
                land_queue.add(f"{row.unit} {phase}", invocation=invocation, destination="example", branch="production",
                               policy="all", approved_by=approved_by)
                self.queued_commits.add(row.commit)

    def origin_tip(self, branch: str = "main") -> str:
        return self.git("rev-parse", branch, cwd=self.origin)

    def gate(self, verdict: Callable[[GroupGateCall], tuple[int, str]]) -> AbstractContextManager[object]:
        def run(command: list[str], folder: Path, *, merge_head: str = "",
                raise_start_errors: bool = False) -> subprocess.CompletedProcess[str]:
            del raise_start_errors
            commit = self.git("rev-parse", "HEAD", cwd=folder)
            if merge_head:
                self.assertEqual(commit, merge_head)
            tree = self.git("rev-parse", "HEAD^{tree}", cwd=folder)
            checkout = Path(self.git("rev-parse", "--show-toplevel", cwd=folder))
            present = {unit for unit, row in self.group_rows.items() if (checkout / row.path).is_file()}
            present.update(path for path in self.extra_markers if (checkout / path).is_file())
            call = GroupGateCall(tuple(command), commit, tree, frozenset(present), self.origin_tip(),
                                 self.git("rev-parse", "HEAD", cwd=self.promote))
            self.gates.append(call)
            status, output = verdict(call)
            return subprocess.CompletedProcess(command, status, output, "")

        return patch.object(checkpoint_gate, "run_test_command", side_effect=run)

    def group(self) -> merge_group_record.GroupRecord:
        folder = Path(self.env["GATE_STATE_DIR"]) / "groups"
        records = (*folder.glob("g-*.json"), *(folder / "done").glob("g-*.json"))
        self.assertEqual(len(records), 1, self.last_batch_output)
        record, = records
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            return merge_group_record.load(record.stem)

    def entries(self) -> set[tuple[str, str]]:
        return change_review.entry_keys((self.review,)) if self.review.is_file() else set()

    def blocking_items(self) -> tuple[list_records.ScannedListRow, ...]:
        with patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": self.env["SHOWRUNNER_STATE_DIR"]}):
            return tuple(row for row in list_records.scan_list_records() if list_records.Tag("merge blocking") in row.item.tags)

    def outcomes(self, **expected: merge_bisect.Outcome) -> None:
        record = self.group()
        self.assertEqual({member.row.unit: member.outcome for member in record.members}, expected,
                         self.last_batch_output)
        for member in record.members:
            if member.outcome is merge_bisect.Outcome.MERGED:
                self.assertTrue(member.entry_receipts, member)
                self.assertTrue(member.completion_receipt, member)
                self.assertEqual(self.git("merge-base", member.row.commit, member.published_tip), member.row.commit)

    def assert_group_entries(self, *rows: GroupRow) -> None:
        self.assertCountEqual([item for item, _ in self.entries()], [row.item for row in rows])
        history = self.receipts()
        self.assertCountEqual([receipt["source_checkpoint"] for receipt in history], [row.commit for row in rows])
        self.assertEqual(len(change_review.review_snapshot(self.review).pending), len(rows))

    @staticmethod
    def red(*names: str) -> tuple[int, str]:
        return (1, "".join(f"--- {name} exit=1 ---\nTest failed.\n" for name in names)) if names else (0, "")


@final
class MergeGroupBatchTests(GroupBatchFixture):
    def test_next_group_publishes_rows_after_a_review_scan_failure(self) -> None:
        alpha = self.row("alpha", 1)
        with (self.gate(lambda _: self.red()),
              patch.object(merge_checkpoint, "_run_review_publisher",
                           return_value="publication exceeded its 120-second deadline") as publisher):
            first = self.batch(alpha)

        self.assertEqual(first.returncode, 0, self.last_batch_output)
        publisher.assert_called_once()
        notices = [line for line in first.stdout.splitlines() if line.startswith("change review: deferred")]
        self.assertEqual(notices, [f"change review: deferred — {self.review}: publication exceeded its 120-second deadline. "
                                   + "The next scan for this branch adds the remaining rows."])
        done = self.group()
        self.assertIs(done.step, merge_group_record.Step.DONE)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED)
        self.assertEqual(done.members[0].published_tip, self.origin_tip())
        self.assertNotIn("Change alpha", [row["Change"] for row in change_review.pending(self.review)])
        beta = self.row("beta", 2)

        with self.gate(lambda _: self.red()):
            second = self.batch(beta)

        self.assertEqual(second.returncode, 0, self.last_batch_output)
        self.assertNotEqual(done.members[0].published_tip, self.origin_tip())
        self.assertCountEqual([row["Change"] for row in change_review.pending(self.review)], ["Change alpha", "Change beta"])
        self.assert_group_entries(alpha, beta)

    def test_group_member_saves_the_explicit_list_item_from_the_queue(self) -> None:
        alpha = self.row("alpha", 2467, names_item=False)
        beta = self.row("beta", 2468)
        self.queue_rows(alpha, beta, delivers="Delivers the checkpoint work.")

        with self.gate(lambda _: self.red()):
            result = self.batch(beta, approve=False)

        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assert_group_entries(alpha, beta)
        with patch.dict(os.environ, {"UNIT_HISTORY_DIR": self.env["UNIT_HISTORY_DIR"]}):
            records = delivery_store.records()
        self.assertEqual({record.item for record in records if record.source == alpha.commit}, {alpha.item})

    def test_pre_group_resume_refuses_to_run_without_a_claim(self) -> None:
        alpha = self.row("alpha", 1)
        line = shlex.join((alpha.unit, "2", alpha.commit, "--started", STARTED, "--review-trial", TRIAL,
                           "--list-item", alpha.item, "--delivers", f"Delivers List {alpha.item[1:]}.",
                           "--scratch", str(self.state)))
        seed_legacy_batch(self, [line])

        with patch.object(merge_checkpoint, "batch_resume_record") as resume:
            result = self.batch(alpha, approve=False)

        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.assertRegex(result.stdout, r"migrate[^\n]*recover-group")
        resume.assert_not_called()
        self.assertEqual(self.gates, [])
        self.assertEqual(list((Path(self.env["GATE_STATE_DIR"]) / "groups").rglob("g-*.json")), [])

    def test_direct_batch_claims_earlier_compatible_rows_in_line_order(self) -> None:
        alpha, beta = self.row("alpha", 1), self.row("beta", 2)
        invocation = shlex.join((alpha.unit, "2", alpha.commit, "--started", STARTED, "--review-trial", TRIAL,
                                 "--delivers", DELIVERS, "--scratch", str(self.state)))
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            land_queue.add("alpha 2", invocation=invocation, destination="example", branch="production", policy="all",
                           approved_by="fixture-producer")
        self.queue_rows(beta)

        with self.gate(lambda _: self.red()):
            result = self.batch(beta, approve=False)

        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual([(member.row.commit, member.item) for member in self.group().members],
                         [(alpha.commit, alpha.item), (beta.commit, beta.item)])
        self.assert_group_entries(alpha, beta)

    def test_direct_batch_lands_the_other_rows_after_returning_a_bad_review_trial(self) -> None:
        alpha, beta, delta = self.row("alpha", 1), self.row("beta", 2), self.row("delta", 3)
        self.queue_rows(alpha, beta, delta)
        bad_trial = "review trial: none (docs only, director-written)"
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}), land_queue.edited() as rows:
            saved_beta = rows[1]
            self.assertEqual(saved_beta["commits"], [beta.commit])
            invocation = saved_beta.get("invocation", "")
            saved_beta["invocation"] = invocation.replace(shlex.quote(TRIAL), shlex.quote(bad_trial))

        with self.gate(lambda _: self.red()):
            result = self.batch(alpha, beta, delta, approve=False)

        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertIn(f"send beta: phase 2 ({beta.commit[:12]}): --review-trial must read:", result.stderr)
        tested, = self.gates
        self.assertEqual(tested.present, frozenset({"alpha", "delta"}))
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, delta=merge_bisect.Outcome.MERGED)
        self.assert_group_entries(alpha, delta)

    def test_direct_batch_claim_skips_invalid_invocations_and_lists_the_reasons(self) -> None:
        alpha, beta = self.row("alpha", 1), self.row("beta", 2)
        bad_rows = (
            ("bad unit", "alpha/typo", "example", "production"),
            ("bad destination", alpha.unit, "no-such-production", "production"),
            ("bad branch", alpha.unit, "example", "no-such-branch"),
        )

        def invocation(unit: str) -> str:
            return shlex.join((unit, "2", alpha.commit, "--started", STARTED, "--review-trial", TRIAL,
                               "--delivers", DELIVERS, "--list-item", alpha.item))

        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            # Add resolves the items of a row, so it refuses an invalid row at once (List 2467 one source).
            with self.assertRaisesRegex(land_queue.Refusal, "alpha/typo"):
                land_queue.add("bad unit", invocation=invocation("alpha/typo"), destination="example",
                               branch="production", policy="all", approved_by="fixture-producer")
            # A row saved before that check, or one whose production changed later, can still reach the claim.
            with patch.object(land_queue, "_resolve_row_items", return_value=()):
                for label, unit, destination, branch in bad_rows:
                    land_queue.add(label, invocation=invocation(unit), destination=destination, branch=branch,
                                   policy="all", approved_by="fixture-producer")
        self.queue_rows(beta)

        with self.gate(lambda _: self.red()):
            result = self.batch(beta, approve=False)

        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual([member.row.commit for member in self.group().members], [beta.commit])
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            listing = land_queue.listing()
        self.assertRegex(listing, r"bad unit:[^\n]*alpha/typo")
        self.assertRegex(listing, r"bad destination:[^\n]*no-such-production")
        self.assertRegex(listing, r"bad branch:[^\n]*no-such-branch")

    def test_direct_batch_keeps_a_legacy_row_without_a_saved_request_id(self) -> None:
        alpha = self.row("alpha", 1)
        # The saved line matches the line the batch submits: a started group takes no changed merge message.
        line = shlex.join((alpha.unit, "2", alpha.commit, "--started", STARTED, "--review-trial", TRIAL,
                           "--list-item", alpha.item, "--delivers", f"Delivers List {alpha.item[1:]}.",
                           "--scratch", str(self.state)))
        path = self.root / "legacy-batch.txt"
        _ = path.write_text(line + "\n", encoding="utf-8")
        row = land_queue.BatchCommit(alpha.unit, "2", alpha.commit)
        member = merge_group_record.Member(row, line, alpha.item, "Legacy change", "fixture-producer", alpha.commit)
        pinned = merge_group_record.Pinned("production", "example", [], self.start, self.start)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            saved = merge_group_record.create((member,), pinned, upstream_commit=self.start)
            with land_queue.edited() as rows:
                rows.append({"label": "example batch", "batch": str(path), "commits": [], "added": STARTED,
                             "destination": "example", "branch": "production"})

        with self.gate(lambda _: self.red()):
            result = self.batch(alpha, approve=False)

        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual(self.group().group_id, saved.group_id)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertEqual(land_queue.read_items(), [
                {"label": "example batch", "batch": str(path), "commits": [], "added": STARTED,
                 "destination": "example", "branch": "production"},
            ])

    def test_stopping_a_direct_batch_resume_keeps_the_merge_result_and_group_id(self) -> None:
        alpha, beta = self.row("alpha", 1), self.row("beta", 2)
        self.queue_rows(alpha, beta)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            claim = land_queue.claim_group()
            assert claim is not None
            group = merge_group_record.load(claim.group_id)
            first = group.members[0].row
            _ = group.set_outcome(first, merge_bisect.Outcome.MERGED, published_tip=self.start,
                                  completion_receipt="merged")
            land_runs.record_result(commit=first.commit, production="example", unit=first.unit, phase=first.phase,
                                    landed=True, group_id=group.group_id)
            merged = land_runs.last_results()[first.commit]

        with patch.object(merge_checkpoint, "merge_lock", side_effect=merge_checkpoint.BatchStopped):
            result = self.batch(alpha, beta._replace(commit=beta.commit[:12]), approve=False)

        self.assertEqual(result.returncode, 1, self.last_batch_output)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            results = land_runs.last_results()
        self.assertEqual(set(results), {alpha.commit, beta.commit})
        self.assertEqual(results[alpha.commit], merged)
        self.assertEqual(results[beta.commit]["state"], "stopped")
        self.assertEqual(results[beta.commit].get("group_id"), group.group_id)

    def test_direct_batch_claims_rows_with_no_go(self) -> None:
        # nate, Dec 11 (List 2467): no row waits for a producer go before its claim and test run.
        alpha, beta = self.row("alpha", 1), self.row("beta", 2)
        self.queue_rows(alpha, beta, approved_by=None)

        def gate(_: GroupGateCall) -> tuple[int, str]:
            group = self.group()
            queue = land_queue.read_items()
            assert not isinstance(queue, land_queue.NoLine)
            self.assertEqual([row.get("claimed_by") for row in queue], [group.group_id, group.group_id])
            self.assertIsNone(land_queue.claim_group())
            return self.red()

        with self.gate(gate):
            result = self.batch(alpha, beta, approve=False)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual([(member.approved_by, member.approved_commit) for member in self.group().members],
                         [("", "") for _ in (alpha, beta)])

    def test_missing_list_item_releases_an_unstarted_claim(self) -> None:
        alpha = self.row("alpha", 1)
        line = shlex.join((alpha.unit, "2", alpha.commit, "--started", STARTED, "--review-trial", TRIAL,
                           "--delivers", DELIVERS, "--scratch", str(self.state)))
        path = self.root / "missing-item.txt"
        _ = path.write_text(line + "\n", encoding="utf-8")
        stop = checkpoint_gate.Stop("test", "blocked", "No List item.", "Resubmit with --list-item.")
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            land_queue.add("alpha 2", invocation=line, destination="example", branch="production", policy="all",
                           approved_by="fixture-producer")
            with patch.object(merge_checkpoint, "_checkpoint_item", side_effect=stop):
                result = self.invoke(["--production", "example", "--batch", str(path)])
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("No List item.", result.stdout)
            queue = land_queue.read_items()
            assert not isinstance(queue, land_queue.NoLine)
            row, = queue
            self.assertEqual(row["commits"], [alpha.commit])
            self.assertFalse(row.get("claimed_by"))
            self.assertEqual(self.gates, [])
            self.assertIsNone(land_queue.recover_group())
            land_queue.withdraw("alpha 2")
            self.assertEqual(land_queue.read_items(), [])

    def test_a_legacy_row_without_items_returns_alone_and_the_rest_merge(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, names_item=False)
        # Rows and a claim saved before List 2467 one source, with no items, as recovery finds them.
        with (patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}),
              patch.object(merge_checkpoint, "validate_queued_checkpoint", return_value=())):
            for row in (alpha, beta):
                invocation = shlex.join((row.unit, "2", row.commit, "--started", STARTED, "--review-trial", TRIAL,
                                         "--delivers", f"Delivers the {row.unit} change.", "--scratch", str(self.state)))
                land_queue.add(f"{row.unit} 2", invocation=invocation, destination="example", branch="production",
                               policy="all", approved_by="fixture-producer")
            claim = land_queue.claim_group()
        assert claim is not None
        unchecked = claim.group_id
        self.assertEqual([member.row.unit for member in self.group().members], ["alpha", "beta"])

        def run_group() -> int:
            return land_queue.main(["run-group", unchecked])

        with self.gate(lambda _: self.red()), patch.object(merge_checkpoint, "main", run_group):
            _ = invoke_checkpoint([], self.env, self.checkout, self.root)

        # Rule B: the row whose items are not clear returns alone; the other row merges.
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        returned, = self.group().returns
        self.assertEqual(returned.row.commit, beta.commit)
        self.assertIn("names no List item", returned.detail)
        self.assertTrue(self.gates)
        self.assertTrue(all("beta" not in call.present for call in self.gates))

    def test_a_row_with_no_review_line_returns_alone_and_the_rest_merge(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, review_line=False)
        with self.gate(lambda _: self.red()):
            _ = self.batch(alpha, beta)
        # Rule B: a refused row input returns the row alone. It does not hold the group.
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        returned, = self.group().returns
        self.assertEqual(returned.row.commit, beta.commit)
        self.assertIn(f"{beta.commit[:8]} Change beta: no Change-Review line", returned.detail)

    def test_a_row_with_review_lines_on_a_merge_commit_returns_alone_and_the_rest_merge(self) -> None:
        # astra round 2 P1-5 (List 2467): review lines on a merge commit are a row input fault, not a group hold.
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        _ = self.git("checkout", "-q", "-b", "beta-side", self.start, cwd=self.other)
        self.write(self.other, "src/beta-side.txt", "Side change\n")
        _ = self.git("add", "--", "src/beta-side.txt", cwd=self.other)
        _ = self.git("commit", "-m", "Side change\n\nChange-Review-Item: L2\nChange-Review: none — fixture",
                     cwd=self.other, fixture_trailer=False)
        _ = self.git("checkout", "-q", "beta-branch", cwd=self.other)
        _ = self.git("merge", "--no-ff", "beta-side", "-m",
                     "Merge the side\n\nChange-Review-Item: L2\nChange-Review: Side | Open the side | It appears",
                     cwd=self.other)
        _ = self.git("push", "origin", "beta-branch", cwd=self.other)
        beta = beta._replace(commit=self.git("rev-parse", "HEAD", cwd=self.other))
        self.group_rows["beta"] = beta
        with self.gate(lambda _: self.red()):
            _ = self.batch(alpha, beta)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        returned, = self.group().returns
        self.assertEqual(returned.row.commit, beta.commit)
        self.assertIn("Make the merge again without the lines", returned.detail)

    def test_a_held_ancestry_stop_of_one_row_returns_that_row_alone(self) -> None:
        # astra round 3 P1-5 (List 2467 rule 2): a closing-ancestry refusal of one row does not hold the group.
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        original = merge_checkpoint.ancestry

        def ancestry(request: merge_checkpoint.MergeRequest) -> bool:
            if request.commit == beta.commit:
                raise checkpoint_gate.Stop("ancestry", "held", f"unmerged commit {beta.commit[:12]}: Change beta",
                                           "wait for it to merge, then resend the shrink")
            return original(request)

        with self.gate(lambda _: self.red()), patch.object(merge_checkpoint, "ancestry", side_effect=ancestry):
            _ = self.batch(alpha, beta)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        returned, = self.group().returns
        self.assertEqual(returned.row.commit, beta.commit)
        self.assertIn(f"unmerged commit {beta.commit[:12]}", returned.detail)

    def test_a_row_whose_list_item_and_trailer_differ_is_refused_at_add(self) -> None:
        alpha = self.row("alpha", 1)
        invocation = shlex.join((alpha.unit, "2", alpha.commit, "--started", STARTED, "--review-trial", TRIAL,
                                 "--list-item", "L6", "--delivers", DELIVERS, "--scratch", str(self.state)))
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            with self.assertRaises(land_queue.Refusal) as refused:
                land_queue.add("alpha 2", invocation=invocation, destination="example", branch="production",
                               policy="all", approved_by="fixture-producer")
            self.assertIsInstance(land_queue.read_items(), land_queue.NoLine)
        self.assertIn(f"names {alpha.item}, but --list-item is L6", str(refused.exception))

    def test_a_shrink_outside_its_scope_is_refused_at_add(self) -> None:
        alpha = self.row("alpha", 1)
        invocation = shlex.join((alpha.unit, "2", alpha.commit, "--shrink", "--started", STARTED,
                                 "--review-trial", TRIAL, "--list-item", alpha.item, "--scratch", str(self.state)))
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            with self.assertRaises(land_queue.Refusal) as refused:
                land_queue.add("alpha 2", invocation=invocation, destination="example", branch="production",
                               policy="all", approved_by="fixture-producer")
            self.assertIsInstance(land_queue.read_items(), land_queue.NoLine)
        self.assertIn("shrink paths must be", str(refused.exception))

    def test_run_group_passes_the_claim_to_the_batch_runner(self) -> None:
        alpha = self.row("alpha", 1)
        label = "alpha 2"
        invocation = shlex.join((alpha.unit, "2", alpha.commit, "--started", STARTED, "--review-trial", TRIAL,
                                 "--list-item", alpha.item, "--delivers", DELIVERS, "--scratch", str(self.state)))
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            land_queue.add(label, invocation=invocation, destination="example", branch="production", policy="all")
            land_queue.approve(label, alpha.commit, "producer")
            claim = land_queue.claim_group()
        assert claim is not None

        def run_group() -> int:
            return land_queue.main(["run-group", claim.group_id])

        with (self.gate(lambda _: self.red()), patch.object(merge_checkpoint, "main", run_group),
              patch.object(merge_checkpoint, "run_batch", wraps=merge_checkpoint.run_batch) as run_batch):
            result = invoke_checkpoint([], self.env, self.checkout, self.root)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        run_batch.assert_called_once()
        self.assertEqual(run_batch.call_args.kwargs, {"group_id": claim.group_id})
        group = self.group()
        self.assertEqual((group.group_id, group.step), (claim.group_id, merge_group_record.Step.DONE))
        self.assertEqual(group.members[0].approved_by, "producer")
        self.assert_group_entries(alpha)

    def test_later_item_lookup_keeps_earlier_verdicts_and_retry_receipt(self) -> None:
        self.production_doc(merge_tests_line="- **Merge tests:** `checkpoint-test`", change_review=self.review)
        alpha, beta, delta = (self.row(unit, index, path=f"crates/{unit}/Cargo.toml",
                                      content=f'[package]\nname = "{unit}"\nversion = "0.1.0"\n')
                              for index, unit in enumerate(("alpha", "beta", "delta"), 1))
        original_item = merge_checkpoint._checkpoint_item  # pyright: ignore[reportPrivateUsage]

        def lookup(request: merge_checkpoint.MergeRequest) -> ItemRecord:
            if request.commit == delta.commit:
                raise OSError("Fixture List lookup failed")
            return original_item(request)

        def gate(call: GroupGateCall) -> tuple[int, str]:
            if call.command[-2:] == ("test", "alpha"):
                return 0, f"killed for memory: {GROUP_Y}; retrying once\n"
            return self.red()

        with self.gate(gate), patch.object(merge_checkpoint, "_checkpoint_item", side_effect=lookup):
            result = self.batch(alpha, beta, delta)
        self.assertNotEqual(result.returncode, 0, self.last_batch_output)
        initial = self.group().evidence[0].result
        by_name = {command.args[-1]: verdict for command, verdict in initial.results.items()}
        self.assertIsInstance(by_name["alpha"], merge_bisect.Passed)
        self.assertIsInstance(by_name["beta"], merge_bisect.Passed)
        self.assertIsInstance(by_name["delta"], merge_bisect.NoVerdict)
        self.assertIn(GROUP_Y, {receipt.key.name for receipt in self.group().failure_items})
        self.assertEqual(self.origin_tip("production"), self.start)

    def test_group_resumes_after_an_interrupted_row_merge(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        git = merge_checkpoint.git

        def interrupt(checkout: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
            if is_checkpoint_merge(arguments) and arguments[-1] == beta.commit:
                self.assertEqual(checkout, self.gate_checkout)
                result = git(checkout, *arguments[:-1], "--no-commit", beta.commit)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                raise KeyboardInterrupt
            return git(checkout, *arguments)

        with self.gate(lambda _: self.red()):
            with patch.object(merge_checkpoint, "git", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
                _ = self.batch(alpha, beta)
            self.assertEqual(self.git("rev-parse", "MERGE_HEAD", cwd=self.gate_checkout), beta.commit)
            group_id = self.group().group_id
            result = self.batch(alpha, beta)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual(self.group().group_id, group_id)
        self.assertEqual(self.git("status", "--porcelain", cwd=self.gate_checkout), "")
        self.assertEqual(self.git("rev-parse", "--revs-only", "MERGE_HEAD", cwd=self.gate_checkout), "")
        self.assert_group_entries(alpha, beta)

    def test_search_limit_gets_a_new_subset_budget_after_main_moves(self) -> None:
        rows = tuple(self.row(unit, index) for index, unit in enumerate(("alpha", "beta", "delta"), 1))
        fixed = "src/new-main.txt"
        self.extra_markers.add(fixed)

        def gate(call: GroupGateCall) -> tuple[int, str]:
            members = call.present - {fixed}
            if not members or fixed in call.present and members == frozenset({"alpha", "delta"}):
                return self.red()
            return self.red(GROUP_X)

        with self.gate(gate), patch.object(merge_checkpoint, "_subset_run_limit", return_value=1):
            _ = self.batch(*rows)
            previous = self.group()
            assert previous.hold is not None
            self.assertIs(previous.hold.reason, merge_group_record.HoldReason.SEARCH_LIMIT)
            main = self.push_main_change(fixed, "New main.\n")
            _ = self.batch(*rows)
        current = self.group()
        self.assertEqual(current.group_id, previous.group_id)
        self.assertTrue(any(run.purpose is merge_bisect.Purpose.SUBSET and run.base_commit == main
                            for run in current.evidence), self.last_batch_output)

    def test_a_main_move_returns_a_row_that_no_longer_merges_before_any_gate(self) -> None:
        # List 2467 (group 7, Dec 11): after each main move the group ran only a main check, which has no rows, so a row
        # that no longer merged on main never went back. The move now checks each pending row and returns it at once.
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, path="src/shared.txt", content="Beta\n")
        delta = self.row("delta", 3)
        # Main adds the file of beta during the first gate, so beta conflicts with the new main.
        fixed = beta.path
        self.extra_markers.add(fixed)
        moved: list[str] = []

        def gate(call: GroupGateCall) -> tuple[int, str]:
            if not moved:
                moved.append(self.push_main_change(fixed, "Main\n"))
                return self.red(GROUP_X)
            # On the new main the file of beta is the file of main, so the marker of beta shows in each gate.
            return self.red(GROUP_X) if call.present - {fixed, "beta"} - {"alpha", "delta"} else self.red()

        with self.gate(gate):
            _ = self.batch(alpha, beta, delta)
        main, = moved
        group = self.group()
        returned = next(entry for entry in group.returns if entry.row.commit == beta.commit)
        self.assertEqual(returned.detail, f"Conflicts with main {main[:12]} by itself. Merge main into it and send a new tip.")
        self.assertIn(f"Merge check on main move: {beta.commit} on ", Path(returned.log).read_text(encoding="utf-8"))
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.NEEDS_REBASE,
                      delta=merge_bisect.Outcome.MERGED)

    def test_unrelated_legacy_batch_does_not_stop_green_group_parts(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        delta = self.row("delta", 3)
        legacy = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "checkpoint-batches/production"))
        legacy.parent.mkdir(parents=True, exist_ok=True)
        _ = legacy.write_text(f"{delta.commit}\tdelta 2 {delta.commit}\nin-flight\t-\n", encoding="utf-8")

        with self.gate(lambda call: self.red(GROUP_X) if "beta" in call.present else self.red()):
            _ = self.batch(alpha, beta)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        self.assert_group_entries(alpha)

    def test_green_group_publishes_its_one_tested_tip_once(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        with self.gate(lambda _: self.red()):
            result = self.batch(alpha, beta)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            first_entries = self.entries()
            first_receipts = self.receipts()
            repeated = self.batch(alpha, beta)
        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        tested, = self.gates
        self.assertEqual(tested.present, frozenset({"alpha", "beta"}))
        self.assertEqual(self.origin_tip(), tested.commit)
        self.assertEqual(self.entries(), first_entries)
        self.assertEqual(self.receipts(), first_receipts)
        self.assertEqual(self.reload_part.call_args_list, [call(self.group().group_id)] * 2)
        self.assert_group_entries(alpha, beta)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.MERGED)

    def test_docs_only_group_skips_missing_merge_test_program(self) -> None:
        self.production_doc(merge_tests_line="- **Merge tests:** `missing-checkpoint-gate`", change_review=self.review)
        alpha = self.row("alpha", 1, path="docs/alpha.md")
        beta = self.row("beta", 2, path="doc/README.md")

        with self.gate(lambda _: self.red("unexpected test")):
            result = self.batch(alpha, beta)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("test: skipped — docs-only (2 Markdown files)", result.stdout)
        self.assertEqual(self.gates, [])
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.MERGED)

    def invoke_group_reload_image(self, script: str) -> subprocess.CompletedProcess[str]:
        installed = self.root / "installed"
        source = str(code_pin.CODE_ROOT)
        bootstrap = f"""\
import os
import sys
from pathlib import Path
sys.path.insert(0, {source!r})
from scripts.lib import code_pin, main_push_lock
from scripts.production import merge_checkpoint
code_pin.CODE_ROOT = Path({str(installed)!r})
os.environ['FIXTURE_RUNNER_PID'] = str(os.getpid())
sys.argv = ['land_queue.py', 'run-group', 'g-fixture']
with main_push_lock.merge_lock(Path.cwd(), 'example'):
    merge_checkpoint._exec_next_group_part('g-fixture')
"""
        self.write(installed, "scripts/production/merge_checkpoint.py", f"""\
import sys
sys.path.insert(0, {source!r})
{script}
""")
        return subprocess.run([sys.executable, "-I", "-B", "-c", bootstrap], cwd=self.checkout,
                              env=self.env, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)

    def test_group_reload_keeps_the_code_lock_through_the_named_import(self) -> None:
        result = self.invoke_group_reload_image("""\
import fcntl
from importlib.abc import MetaPathFinder
import os
from pathlib import Path
from unittest import TestCase
from scripts import production
from scripts.lib import main_push_lock, waiting_rows
from scripts.production import gate, land_queue, merge_checkpoint
assert str(os.getpid()) == os.environ['FIXTURE_RUNNER_PID']
assert sys.argv[1:] == ['run-group', 'g-fixture']
_, merge_word, code_word = os.environ[merge_checkpoint.GROUP_RELOAD_ENV].split()
checkout = Path.cwd()
merge_path = main_push_lock.common_directory(checkout) / 'showrunner-merge-example.lock'
code_path = waiting_rows.journal_path().with_suffix('.lock')
for path, word in ((merge_path, merge_word), (code_path, code_word)):
    assert os.path.samestat(path.stat(), os.fstat(int(word)))
    with path.open('a') as other, TestCase().assertRaises(BlockingIOError):
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

imported = False

class CheckImportLock(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        global imported
        if fullname == 'scripts.production.merge_checkpoint':
            with code_path.open('a') as other, TestCase().assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            imported = True
        return None

def run_claim(group_id, *, inherited_merge_fd, daily_limit_words):
    from scripts.production import merge_checkpoint
    assert imported
    assert merge_checkpoint is sys.modules['scripts.production.merge_checkpoint']
    assert (group_id, inherited_merge_fd, daily_limit_words) == ('g-fixture', int(merge_word), '')
    assert not os.get_inheritable(inherited_merge_fd)
    with main_push_lock.merge_lock(checkout, 'example', inherited_fd=inherited_merge_fd):
        assert main_push_lock.held_merge_lock_fds() == (inherited_merge_fd,)
    with gate.hold_checkout_code(fcntl.LOCK_EX | fcntl.LOCK_NB):
        pass
    return 0

del production.merge_checkpoint
del sys.modules['scripts.production.merge_checkpoint']
sys.meta_path.insert(0, CheckImportLock())
land_queue.run_claim = run_claim
raise SystemExit(merge_checkpoint.main())
""")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_group_reload_handles_sigterm_sent_before_the_imports(self) -> None:
        result = self.invoke_group_reload_image("""\
import os
import signal
os.kill(os.getpid(), signal.SIGTERM)
assert signal.SIGTERM in signal.sigpending()
from scripts.production import merge_checkpoint
raise SystemExit(merge_checkpoint.main())
""")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("batch: stopped", result.stdout)

    def test_package_removed_from_the_candidate_drops_its_gate_command(self) -> None:
        self.production_doc(merge_tests_line="- **Merge tests:** `checkpoint-test`", change_review=self.review)
        alpha = self.row("alpha", 1, path="crates/p/Cargo.toml",
                         content='[package]\nname = "p"\nversion = "0.1.0"\n')
        beta = self.row("beta", 2, path="crates/q/Cargo.toml",
                        content='[package]\nname = "q"\nversion = "0.1.0"\n')

        def gate(call: GroupGateCall) -> tuple[int, str]:
            if call.present == frozenset({"alpha"}) and "test" in call.command:
                self.assertEqual(call.command[-2:], ("test", "p"))
            if call.command[-2:] == ("test", "q"):
                return 1, "        FAIL [   1.000s] (1/2) q::tests fails_q\n"
            return self.red()

        with self.gate(gate):
            _ = self.batch(alpha, beta)
        self.assertTrue(any(call.present == frozenset({"alpha"}) for call in self.gates), self.last_batch_output)
        self.assertTrue(any(call.command[-2:] == ("test", "q") for call in self.gates))
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        self.assert_group_entries(alpha)

    def test_carried_ancestor_and_descendant_each_get_their_own_entry(self) -> None:
        alpha = self.row("alpha", 1)
        delta = self.row("delta", 2)
        beta = self.row("beta", 3, ancestor=alpha)

        def gate(call: GroupGateCall) -> tuple[int, str]:
            return self.red(*(name for name, failed in ((GROUP_X, "delta" in call.present),
                                                          (GROUP_Y, "alpha" in call.present and "beta" not in call.present))
                               if failed))

        with self.gate(gate):
            _ = self.batch(alpha, delta, beta)
        group = self.group()
        self.assertEqual([member.row.commit for member in group.members], [alpha.commit, delta.commit, beta.commit])
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, delta=merge_bisect.Outcome.SENT_BACK,
                      beta=merge_bisect.Outcome.MERGED)
        self.assert_group_entries(alpha, beta)
        alpha_record, _, beta_record = group.members
        self.assertEqual(alpha_record.published_tip, beta_record.published_tip)
        self.assertNotEqual(alpha_record.entry_receipts, beta_record.entry_receipts)
        self.assertNotEqual(alpha_record.completion_receipt, beta_record.completion_receipt)

    def test_a_gate_that_passes_on_the_same_tree_files_before_publication(self) -> None:
        alpha = self.row("alpha", 1)

        def verdict(_call: GroupGateCall) -> tuple[int, str]:
            return self.red(GROUP_Y) if len(self.gates) == 1 else self.red()

        publish = merge_checkpoint.publish_checkpoint

        def checked_publish(request: merge_checkpoint.MergeRequest, folder: Path, tip: str, *,
                            before_publish: Callable[[str], None] | None = None) -> str:
            filed, = self.blocking_items()
            self.assertEqual(filed.item.title, f"Test {GROUP_Y} fails intermittently")
            self.assertIn(GROUP_Y, {failure.key.name for failure in self.group().failure_items})
            return publish(request, folder, tip, before_publish=before_publish)

        with self.gate(verdict), patch.object(merge_checkpoint, "publish_checkpoint", side_effect=checked_publish):
            _ = self.batch(alpha)
        self.assertEqual([call.tree for call in self.gates if "alpha" in call.present],
                         [self.gates[0].tree, self.gates[0].tree])
        self.outcomes(alpha=merge_bisect.Outcome.MERGED)
        self.assert_group_entries(alpha)

    def test_new_main_runs_before_the_previously_green_part_can_publish(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        main_path = "src/main-failed.txt"
        self.extra_markers.add(main_path)
        new_main: list[str] = []

        def gate(call: GroupGateCall) -> tuple[int, str]:
            if call.present == frozenset({"alpha"}) and not new_main:
                new_main.append(self.push_main_change(main_path, "Main test fails.\n"))
            if main_path in call.present:
                self.assertEqual(call.present, {main_path})
                return self.red(GROUP_MAIN)
            return self.red(GROUP_X) if "beta" in call.present else self.red()

        self.queue_rows(alpha, beta)
        with self.gate(gate):
            result = self.batch(alpha, beta)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.origin_tip(), new_main[0])
        self.assertEqual(self.origin_tip("production"), self.start)
        self.assertEqual(self.entries(), set())
        group = self.group()
        self.assertIsNotNone(group.hold)
        assert group.hold is not None
        self.assertIs(group.hold.reason, merge_group_record.HoldReason.MAIN_RED)
        receipt, = {item.receipt for item in group.failure_items if item.key.name == GROUP_MAIN}
        self.assertIn(receipt, group.hold.items)
        self.outcomes(alpha=merge_bisect.Outcome.PENDING, beta=merge_bisect.Outcome.PENDING)

    def test_validation_format_commit_runs_the_full_gate_before_push(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        self.push = "validate_and_push"
        self.production_doc(merge_tests_line=f"- **Merge tests:** `{GROUP_GATE}` and `checkpoint-test`",
                            change_review=self.review)
        self.extra_markers.add("src/formatted.txt")
        self.executable(self.bin / "validate_and_push.sh", STUB + '''
import subprocess

changed = Path("src/formatted.txt")
if not changed.exists():
    changed.write_text("Formatted.\\n")
    subprocess.run(["git", "add", str(changed)], check=True, timeout=TEST_HANG_GUARD_SECS)
    subprocess.run(["git", "commit", "-m", "Format the part"], check=True, timeout=TEST_HANG_GUARD_SECS)
''')

        formatted_calls: list[GroupGateCall] = []

        def gate(call: GroupGateCall) -> tuple[int, str]:
            if "src/formatted.txt" in call.present and not formatted_calls:
                formatted_calls.append(call)
                self.assertEqual(call.main, self.start)
                self.assertEqual(self.origin_tip("production"), self.start)
            return self.red(GROUP_X) if "beta" in call.present and checkpoint_gate.runs_gate(call.command) else self.red()

        with self.gate(gate):
            _ = self.batch(alpha, beta)
        tip = self.origin_tip()
        first_formatted, = formatted_calls
        self.assertEqual(first_formatted.commit, tip)
        commands = [call.command for call in self.gates if call.commit == tip]
        self.assertEqual(len(commands), 2, commands)
        self.assertTrue(any(checkpoint_gate.runs_gate(command) for command in commands))
        self.assertTrue(any(command == ("checkpoint-test",) for command in commands))
        self.assertEqual(self.group().members[0].published_tip, tip)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)

    def test_green_group_reloads_before_filing_its_memory_retry(self) -> None:
        alpha = self.row("alpha", 1)
        self.production_doc(merge_tests_line="- **Merge tests:** `verify.sh test p`", change_review=self.review)
        publish = merge_checkpoint.publish_checkpoint
        steps = Mock()
        steps.attach_mock(self.reload_part, "reload")

        def checked_publish(request: merge_checkpoint.MergeRequest, folder: Path, tip: str, *,
                            before_publish: Callable[[str], None] | None = None) -> str:
            filed, = self.blocking_items()
            receipt, = self.group().failure_items
            self.assertEqual(receipt.key.name, GROUP_Y)
            self.assertIn(GROUP_Y, filed.item.title)
            self.assertEqual(self.origin_tip("production"), self.start)
            return publish(request, folder, tip, before_publish=before_publish)

        with (self.gate(lambda _: (0, f"killed for memory: {GROUP_Y}; retrying once\n")),
              patch.object(merge_checkpoint, "file_blocking", wraps=merge_checkpoint.file_blocking) as filing,
              patch.object(merge_checkpoint, "publish_checkpoint", side_effect=checked_publish) as publication,
              patch.object(land_queue, "close_group", wraps=land_queue.close_group) as close):
            steps.attach_mock(filing, "file")
            steps.attach_mock(publication, "publish")
            steps.attach_mock(close, "close")
            _ = self.batch(alpha)
        self.assertEqual([step[0] for step in steps.mock_calls], ["reload", "file", "publish", "reload", "close"])
        self.assertEqual(len(self.gates), 1)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED)

    def test_a_group_whose_only_red_passed_alone_merges_whole_and_files_it(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        self.queue_rows(alpha, beta)
        load_red = (1, f"--- {GROUP_Y} passed on rerun alone; first run exit=1 ---\nTest failed under load.\n"
                    + "types or suites failed\n")
        with self.gate(lambda _: load_red):
            result = self.batch(alpha, beta)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual(len(self.gates), 1)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.MERGED)
        filed, = self.blocking_items()
        self.assertIn(GROUP_Y, filed.item.title)

    def test_a_group_red_that_fails_again_alone_starts_the_bisect(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        self.queue_rows(alpha, beta)

        def verdict(call: GroupGateCall) -> tuple[int, str]:
            if "beta" not in call.present:
                return self.red()
            return (1, f"--- {GROUP_Y} first run exit=1 ---\nTest failed.\n"
                    + f"--- {GROUP_Y} rerun alone exit=1 ---\nTest failed.\ntypes or suites failed\n")

        with self.gate(verdict):
            _ = self.batch(alpha, beta)
        self.assertGreater(len(self.gates), 1)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)

    def test_green_group_with_a_filing_failure_does_not_push(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        self.production_doc(merge_tests_line="- **Merge tests:** `verify.sh test p`", change_review=self.review)
        self.queue_rows(alpha, beta)
        with (self.gate(lambda _: (0, f"killed for memory: {GROUP_Y}; retrying once\n")),
              patch.object(merge_checkpoint, "file_blocking", side_effect=OSError("List write failed"))):
            result = self.batch(alpha, beta)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.origin_tip(), self.origin_tip("production")), (self.start, self.start))
        self.assertEqual(self.entries(), set())
        group = self.group()
        assert group.hold is not None
        self.assertIs(group.hold.reason, merge_group_record.HoldReason.FILING_FAILED)
        self.outcomes(alpha=merge_bisect.Outcome.PENDING, beta=merge_bisect.Outcome.PENDING)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            rows = land_queue.read_items()
        assert not isinstance(rows, land_queue.NoLine)
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertTrue(any(entry.startswith("filing-failed:") and GROUP_Y in entry
                                for entry in row.get("held_on", [])), row)

    def test_each_part_reloads_after_its_gate_and_publishes_the_saved_tip(self) -> None:
        self.promotions = ""
        self.production_doc(merge_tests_line=f"- **Merge tests:** `{GROUP_GATE}`", change_review=self.review)
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        args = ["--production", "example", "--batch", str(self.root / "group-batch.txt")]
        installed = code_pin.CODE_ROOT / "scripts/production/merge_checkpoint.py"
        inherited: list[tuple[str, int, int]] = []
        tested_parts: list[tuple[str, str]] = []

        def verdict(call: GroupGateCall) -> tuple[int, str]:
            if call.present == frozenset({"alpha", "beta"}) and self.origin_tip("production") == self.start:
                return self.red(GROUP_X)
            return self.red()

        def replace_image(_executable: str, _argv: list[str]) -> None:
            group_id, merge_word, code_word = os.environ[merge_checkpoint.GROUP_RELOAD_ENV].split()
            merge_fd, code_fd = int(merge_word), int(code_word)
            for descriptor in (merge_fd, code_fd):
                self.assertTrue(os.get_inheritable(descriptor))
                _ = os.fstat(descriptor)
            self.assertEqual(main_push_lock.held_merge_lock_fds(), (merge_fd,))
            group = self.group()
            assert group.plan is not None
            action = merge_bisect.next_action(group.plan)
            if isinstance(action, merge_bisect.Publish):
                self.assertIs(group.step, merge_group_record.Step.PLANNING)
                self.assertTrue(any(entry.result.green and entry.result.commit == action.commit for entry in group.evidence))
                tested_parts.append((self.origin_tip("production"), action.commit))
            inherited.append((group_id, os.dup(merge_fd), os.dup(code_fd)))
            raise SystemExit(90)

        def resume() -> subprocess.CompletedProcess[str]:
            group_id, merge_fd, code_fd = inherited.pop()
            self.assertEqual(group_id, self.group().group_id)
            result = invoke_checkpoint(args, {**self.env, merge_checkpoint.GROUP_RELOAD_ENV:
                                              f"{group_id} {merge_fd} {code_fd}"}, self.checkout, self.root)
            self.last_batch_output += result.stdout + result.stderr
            return result

        self.reload_part.side_effect = self.exec_next_group_part
        with self.gate(verdict), patch.object(os, "execv", side_effect=replace_image) as execute:
            try:
                result = self.batch(alpha, beta)
                self.assertEqual(result.returncode, 90, self.last_batch_output)
                initial = self.group()
                self.assertEqual(initial.counts.pending, 2)
                self.assertEqual(self.origin_tip("production"), self.start)
                self.assertEqual(self.entries(), set())
                Path(args[-1]).unlink()

                for _ in range(12):
                    if result.returncode != 90:
                        break
                    result = resume()
                self.assertEqual(result.returncode, 0, self.last_batch_output)
            finally:
                for _, merge_fd, code_fd in inherited:
                    os.close(merge_fd)
                    os.close(code_fd)
        reload_args = [sys.executable, "-I", "-B", str(installed), *args]
        self.assertEqual(execute.call_args_list, [call(sys.executable, reload_args)] * self.reload_part.call_count)
        self.assertEqual(self.reload_part.call_args_list, [call(initial.group_id)] * execute.call_count)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.MERGED)
        self.assert_group_entries(alpha, beta)
        group = self.group()
        self.assertEqual(group.group_id, initial.group_id)
        first, second = (member.published_tip for member in group.members)
        self.assertEqual(tested_parts, [(self.start, first), (first, second)])
        # The first gate tests the whole group. When the second part merges in the same second, its tip is
        # the same commit, so only the gates after the first one count.
        self.assertEqual(self.gates[0].present, frozenset({"alpha", "beta"}))
        for tip in (first, second):
            self.assertEqual(len([gate for gate in self.gates[1:] if gate.commit == tip]), 1)
        self.assertEqual(self.origin_tip("production"), second)
        self.assertEqual(self.origin_tip(), self.start)

    def test_three_rows_keep_two_entries_and_a_separate_return(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        delta = self.row("delta", 3)
        with self.gate(lambda call: self.red(GROUP_X) if "beta" in call.present else self.red()):
            _ = self.batch(alpha, beta, delta)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK,
                      delta=merge_bisect.Outcome.MERGED)
        self.assert_group_entries(alpha, delta)
        group = self.group()
        returned, = group.returns
        self.assertEqual((returned.row.commit, returned.item, returned.failures), (beta.commit, beta.item, (GROUP_X,)))
        self.assertTrue(returned.log and returned.time)
        first_tip = group.members[0].published_tip
        second_tip = group.members[-1].published_tip
        self.assertNotEqual(first_tip, second_tip)
        second_gate = next(call for call in self.gates if call.commit == second_tip)
        self.assertEqual((second_gate.main, second_gate.promoted), (first_tip, first_tip))

    def assert_input_refusal_returns_only_beta(self, alpha: GroupRow, beta: GroupRow, delta: GroupRow) -> None:
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK,
                      delta=merge_bisect.Outcome.MERGED)
        self.assert_group_entries(alpha, delta)
        group = self.group()
        self.assertIs(group.step, merge_group_record.Step.DONE)
        self.assertIsNone(group.hold)
        returned, = group.returns
        reason = merge_records.refusal(merge_records.DeliveryKind.MERGE, beta.commit)
        self.assertEqual((returned.row.commit, returned.detail, returned.receipt), (beta.commit, reason, beta.commit))
        self.assertIn(f"send beta: phase 2 ({beta.commit[:12]}). List item {beta.item}. {reason}", self.last_batch_output)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            results = land_runs.last_results()
            self.assertEqual(results[beta.commit]["state"], "returned")
            self.assertIn(reason, results[beta.commit]["detail"])
            self.assertEqual(land_queue.read_items(), [])
        self.assertTrue(self.gates)
        self.assertTrue(all(call.present == frozenset({"alpha", "delta"}) for call in self.gates))
        self.assertNotIn(beta.path, group.scope)

    def test_a_requested_return_takes_one_claimed_row_out_and_the_rest_merge(self) -> None:
        # Group 8 (Dec 12): the line asks the running group to return beta. The group returns it after its step.
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        delta = self.row("delta", 3)

        def gate(call: GroupGateCall) -> tuple[int, str]:
            if len(self.gates) == 1:
                with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
                    _ = land_queue.return_member("beta 2")
            return self.red(GROUP_X) if "beta" in call.present else self.red()

        with self.gate(gate):
            _ = self.batch(alpha, beta, delta)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK,
                      delta=merge_bisect.Outcome.MERGED)
        self.assert_group_entries(alpha, delta)
        group = self.group()
        returned, = group.returns
        self.assertEqual((returned.row.commit, returned.failures, returned.receipt, returned.requested),
                         (beta.commit, (), beta.commit, True))
        detail = f"The land line asked the group to return this row. Group {group.group_id}."
        self.assertIn(f"send beta: phase 2 ({beta.commit[:12]}). List item {beta.item}. {detail}", self.last_batch_output)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertEqual(land_runs.last_results()[beta.commit]["state"], "returned")
            self.assertEqual(land_queue.read_items(), [])
        self.assertEqual(self.gates[0].present, frozenset({"alpha", "beta", "delta"}))
        self.assertTrue(all(call.present == frozenset({"alpha", "delta"}) for call in self.gates[1:]))

    def fail_validation_while(self, marker: str, *, span: str) -> None:
        """Fail the push validation with a cargo-mend warning while the tested tree holds the marker file."""
        self.push = "validate_and_push"
        self.production_doc(merge_tests_line=f"- **Merge tests:** `{GROUP_GATE}`", change_review=self.review)
        write_stdlib_tool(self.bin / "validate_and_push.sh", VALIDATION_STUB + f"""
if Path({marker!r}).is_file() and not (state / "validation-green").exists():
    print("=== STEP: cargo-mend (in-repo build) ===", flush=True)
    print("warning: `pub` is broader than this nested module boundary", flush=True)
    print(" --> {span}:5:1", flush=True)
    print("summary: 1 mend warning", flush=True)
    print("!!! VALIDATION FAILED at step: cargo-mend (in-repo build) !!!", flush=True)
    raise SystemExit(1)
""")

    def test_a_push_validation_failure_in_one_row_returns_that_row_and_the_rest_merge(self) -> None:
        # Group 52 (Dec 13): a cargo-mend warning in the row's own file stopped the group at adding_entries.
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        self.fail_validation_while(beta.path, span=beta.path)

        with self.gate(lambda _: self.red()):
            _ = self.batch(alpha, beta)

        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        self.assert_group_entries(alpha)
        group = self.group()
        self.assertIs(group.step, merge_group_record.Step.DONE)
        returned, = group.returns
        self.assertEqual((returned.row.commit, returned.receipt, returned.requested), (beta.commit, beta.commit, False))
        self.assertIn("The push validation failed in the files of this row: ", returned.detail)
        self.assertIn(f"send beta: phase 2 ({beta.commit[:12]})", self.last_batch_output)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertEqual(land_runs.last_results()[beta.commit]["state"], "returned")
            self.assertEqual(land_queue.read_items(), [])

    def test_a_group_publish_wakes_the_merge_unit_of_its_destination(self) -> None:
        # List 2467 (Dec 14): a group published to cargo-liner-merges-integration, and its CI and land began 54 min late.
        self.promotions = ""
        self.production_doc(merge_tests_line=f"- **Merge tests:** `{GROUP_GATE}`", change_review=self.review)
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        wakes: list[tuple[str, str, str, str]] = []

        def wake(production: str, branch: str, group_id: str, tip: str) -> None:
            wakes.append((production, branch, group_id, tip))

        with self.gate(lambda _: self.red()), patch.object(land_queue, "wake_published", side_effect=wake):
            result = self.batch(alpha, beta)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.MERGED)
        group = self.group()
        tip = self.origin_tip("production")
        self.assertEqual({member.published_tip for member in group.members}, {tip})
        self.assertEqual(wakes, [(group.pinned.production, group.pinned.merge_branch, group.group_id, tip)])
        self.assertEqual(self.origin_tip(), self.start)
        self.assertCountEqual([line for line in result.stdout.splitlines() if line.startswith("send ")], [
            f"send {member.row.unit}: phase 2 published to production as {member.completion_receipt}, not on main; "
            + "wait for the on-main notice before the next step" for member in group.members
        ])

        def install(approved: promotion.ApprovedPromotion) -> None:
            _ = approved.land(self.checkout)

        with patch.dict(os.environ, self.env, clear=True), redirect_stdout(StringIO()) as output:
            for _ in range(2):
                _ = promotion.publish(promotion.CollectedCi(self.doc), self.checkout, "production", tip, install)
        self.assertEqual(self.origin_tip(), tip)
        self.assertCountEqual([line for line in output.getvalue().splitlines() if line.startswith("send ")], [
            f"send {row.unit}: phase 2 on main {tip}; continue with the next step" for row in (alpha, beta)
        ])

    def test_a_push_with_no_connection_keeps_the_group_open_for_run_group(self) -> None:
        # List 2831 (Dec 14): a DNS fault failed a group push, and the stop told the units the showrunner would inspect it.
        alpha = self.row("alpha", 1)
        real_git = merge_checkpoint.git
        failed: list[tuple[str, ...]] = []

        def git(checkout: Path, *args: str, berth_session: str = "") -> subprocess.CompletedProcess[str]:
            if args[:1] == ("push",) and not failed:
                failed.append(args)
                return subprocess.CompletedProcess(["git", *args], 128, "", (
                    "ssh: Could not resolve hostname github.com: Temporary failure in name resolution\n"
                    "fatal: Could not read from remote repository.\n"))
            return real_git(checkout, *args, berth_session=berth_session)

        with self.gate(lambda _: self.red()), patch.object(merge_checkpoint, "git", side_effect=git):
            stopped = self.batch(alpha)
        self.assertEqual(stopped.returncode, 1, self.last_batch_output)
        self.assertTrue(failed, self.last_batch_output)
        group = self.group()
        self.assertIsNot(group.step, merge_group_record.Step.DONE)
        self.assertIn(f"Group {group.group_id} stays open: the next claim-group returns it", self.last_batch_output)
        self.assertNotIn("send alpha:", self.last_batch_output)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertNotIn(alpha.commit, land_runs.last_results())
            # The next line pass returns the open group with no hand step.
            claim = land_queue.claim_group()
        self.assertEqual(claim.group_id if claim is not None else "", group.group_id)

        with self.gate(lambda _: self.red()):
            resumed = self.batch(alpha, approve=False)
        self.assertEqual(resumed.returncode, 0, self.last_batch_output)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertIsNone(land_queue.claim_group())

    def test_a_requested_return_at_adding_entries_takes_the_row_out(self) -> None:
        # Group 52 (Dec 13): a failure in no row's own files stops the group at adding_entries.
        # The line then asks it to return beta; the next run returns beta there and merges alpha.
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        self.fail_validation_while(beta.path, span="src/shared.txt")

        with self.gate(lambda _: self.red()):
            stopped = self.batch(alpha, beta)
            self.assertEqual(stopped.returncode, 1, self.last_batch_output)
            self.assertIs(self.group().step, merge_group_record.Step.ADDING_ENTRIES)
            with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
                _ = land_queue.return_member("beta 2")
            _ = (self.state / "validation-green").write_text("", encoding="utf-8")
            _ = self.batch(alpha, beta, approve=False)

        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        self.assert_group_entries(alpha)
        returned, = self.group().returns
        self.assertEqual((returned.row.commit, returned.requested), (beta.commit, True))

    def test_refused_merge_record_returns_one_row_and_merges_the_rest(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, names_item=False)
        delta = self.row("delta", 3)
        with self.gate(lambda _: self.red()), self.legacy_refusal(alpha, beta, delta):
            result = self.batch(alpha, beta, delta)
        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.assert_input_refusal_returns_only_beta(alpha, beta, delta)

    def legacy_refusal(self, *rows: GroupRow) -> AbstractContextManager[object]:
        """Refuse the merge record of each row whose commit names no item, at the gate merge.

        Add and the claim save the items of a row now, so only a row saved before that reaches this refusal.
        """
        delivery_items = merge_records.delivery_items
        unnamed = {row.commit for row in rows if not row.names_item}

        def old_refusal(repo: Path, kind: merge_records.DeliveryKind, source: str, base: str, *, phase: str = "",
                        subject: str = "", list_item: str | None = None) -> tuple[str, ...]:
            # The old code raised the plain MergeRecordRefused for a row whose commit names no item.
            # The --list-item fallback now names one, so the fixture makes the old refusal itself.
            if source in unnamed:
                raise merge_records.MergeRecordRefused(merge_records.refusal(kind, source))
            return delivery_items(repo, kind, source, base, phase=phase, subject=subject, list_item=list_item)

        # The old claim and group start saved no items, so the refusal came at the gate merge of the row.
        def no_items(_batch: object, members: tuple[merge_group_record.Member, ...], *_: object
                     ) -> tuple[merge_group_record.Member, ...]:
            return members

        @contextmanager
        def patched() -> Generator[None]:
            with (patch.object(merge_records, "delivery_items", side_effect=old_refusal),
                  patch.object(merge_checkpoint, "validate_queued_checkpoint", return_value=()),
                  patch.object(merge_checkpoint, "_resolve_member_items", side_effect=no_items)):
                yield

        return patched()

    def save_legacy_merge_record_hold(self, *rows: GroupRow) -> merge_group_record.GroupRecord:
        # The old code had no row refusal class, so the refused record held the whole group.
        with self.legacy_refusal(*rows), patch.object(merge_checkpoint, "_row_refusal", return_value=False):
            result = self.batch(*rows)
        self.assertEqual(result.returncode, 1, self.last_batch_output)
        held = self.group()
        self.assertEqual(held.hold, merge_group_record.Hold(merge_group_record.HoldReason.NO_VERDICT, (),
                                                          merge_group_record.Release.RESEND))
        self.assertFalse(held.returns)
        self.assertFalse(self.gates)
        return held

    def test_saved_merge_record_hold_returns_one_row_and_merges_the_rest(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, names_item=False)
        delta = self.row("delta", 3)
        with self.gate(lambda _: self.red()):
            held = self.save_legacy_merge_record_hold(alpha, beta, delta)
            result = self.batch(beta)
        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.assertEqual(self.group().group_id, held.group_id)
        self.assert_input_refusal_returns_only_beta(alpha, beta, delta)

    def test_saved_refusal_refuses_a_corrected_line_and_keeps_the_group(self) -> None:
        # A started group takes no changed merge message (List 2467 rule D). The row returns on a resend first.
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, names_item=False)
        delta = self.row("delta", 3)
        with self.gate(lambda _: self.red()):
            held = self.save_legacy_merge_record_hold(alpha, beta, delta)
            result = self.batch(alpha, GroupRow(beta.unit, beta.commit, beta.item, beta.path, True), delta)
        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.assertIn(f"Group {held.group_id} has started", self.last_batch_output)
        self.assertIn("merge message for beta 2", self.last_batch_output)
        group = self.group()
        self.assertEqual(group.group_id, held.group_id)
        self.assertFalse(group.returns)
        self.assertEqual([member.outcome for member in group.members], [merge_bisect.Outcome.PENDING] * 3)
        self.assertFalse(self.gates)

    def test_saved_group_completes_a_row_already_on_main_and_merges_the_rest(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, names_item=False)
        delta = self.row("delta", 3)
        with self.gate(lambda _: self.red()):
            held = self.save_legacy_merge_record_hold(alpha, beta, delta)
            _ = self.git("push", "origin", f"{beta.commit}:main", cwd=self.other)
            main = self.push_main_change("src/main.txt", "New main.\n")
            result = self.batch(beta)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        group = self.group()
        self.assertEqual(group.group_id, held.group_id)
        self.assertIs(group.step, merge_group_record.Step.DONE)
        self.assertIsNone(group.hold)
        self.assertFalse(group.returns)
        self.assertFalse(self.blocking_items())
        self.assertEqual([member.outcome for member in group.members], [merge_bisect.Outcome.MERGED] * 3)
        self.assertEqual(group.members[1].published_tip, main)
        self.assertEqual([line for line in result.stdout.splitlines() if line.startswith("send beta:")], [
            f"send beta: phase 2 on main {main}; continue with the next step",
        ])
        # The row on main gets an entry for its --list-item too (List 2467 rule A2).
        self.assertCountEqual([item for item, _ in self.entries()], [alpha.item, beta.item, delta.item])
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            landed = land_runs.last_results()[beta.commit]
            self.assertEqual((landed.get("group_id"), landed["landed"], landed["state"]), (group.group_id, True, ""))
            self.assertEqual(land_queue.read_items(), [])

    def test_refused_merge_record_keeps_its_descendant_out_of_the_gate(self) -> None:
        alpha = self.row("alpha", 1, names_item=False)
        beta = self.row("beta", 2, ancestor=alpha)
        delta = self.row("delta", 3)
        with self.gate(lambda _: self.red()), self.legacy_refusal(alpha, beta, delta):
            result = self.batch(alpha, beta, delta)
        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.outcomes(alpha=merge_bisect.Outcome.SENT_BACK, beta=merge_bisect.Outcome.HELD_WITH_ANCESTOR,
                      delta=merge_bisect.Outcome.MERGED)
        self.assert_group_entries(delta)
        self.assertTrue(self.gates)
        self.assertTrue(all(call.present == frozenset({"delta"}) for call in self.gates))
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            rows = land_queue.read_items()
            assert not isinstance(rows, land_queue.NoLine)
            row, = rows
            self.assertEqual(row["label"], "beta 2")
            self.assertEqual(row.get("held_on"), [f"ancestor:{alpha.commit}"])

    def test_failed_entry_add_stops_the_first_green_part_before_push(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        delta = self.row("delta", 3)
        self.queue_rows(alpha, beta, delta)
        with (self.gate(lambda call: self.red(GROUP_X) if "beta" in call.present else self.red()),
              patch.object(change_review, "add_changes", side_effect=change_review.ChangeReviewError("List write failed"))
              as add):
            result = self.batch(alpha, beta, delta)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        add.assert_called_once()
        self.assertEqual((self.origin_tip(), self.origin_tip("production")), (self.start, self.start))
        self.assertEqual(self.entries(), set())
        group = self.group()
        assert group.hold is not None
        self.assertIs(group.hold.reason, merge_group_record.HoldReason.ENTRY_FAILED)
        self.outcomes(alpha=merge_bisect.Outcome.PENDING, beta=merge_bisect.Outcome.PENDING,
                      delta=merge_bisect.Outcome.PENDING)

    def test_one_bad_row_in_four_returns_with_its_test(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        gamma = self.row("gamma", 3)
        delta = self.row("delta", 4)
        with self.gate(lambda call: self.red(GROUP_X) if "beta" in call.present else self.red()):
            _ = self.batch(alpha, beta, gamma, delta)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK,
                      gamma=merge_bisect.Outcome.MERGED, delta=merge_bisect.Outcome.MERGED)
        self.assert_group_entries(alpha, gamma, delta)
        returned, = self.group().returns
        self.assertEqual((returned.row.commit, returned.failures), (beta.commit, (GROUP_X,)))

    def test_independent_rows_return_with_only_their_own_tests(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)

        def gate(call: GroupGateCall) -> tuple[int, str]:
            return self.red(*(name for unit, name in (("alpha", GROUP_X), ("beta", GROUP_Y)) if unit in call.present))

        with self.gate(gate):
            _ = self.batch(alpha, beta)
        self.outcomes(alpha=merge_bisect.Outcome.SENT_BACK, beta=merge_bisect.Outcome.SENT_BACK)
        self.assertEqual({entry.item: entry.failures for entry in self.group().returns},
                         {alpha.item: (GROUP_X,), beta.item: (GROUP_Y,)})
        self.assertEqual(self.origin_tip(), self.start)
        self.assertEqual(self.entries(), set())

    def test_pair_that_only_fails_together_returns_the_second_for_rebase(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        with self.gate(lambda call: self.red(GROUP_X) if {"alpha", "beta"} <= call.present else self.red()):
            _ = self.batch(alpha, beta)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.NEEDS_REBASE)
        self.assert_group_entries(alpha)
        returned, = self.group().returns
        self.assertEqual(returned.row.commit, beta.commit)
        self.assertIn("passes on main", returned.detail.lower())
        self.assertIn("rebase on main", returned.detail.lower())
        log = Path(returned.log).read_text(encoding="utf-8")
        self.assertIn(f" on {self.start}\n", log)
        self.assertIn(f"Merge check {beta.commit} exit=0\n", log)
        self.assertNotIn(f"Merge check {alpha.commit} ", log)

    def test_a_row_that_conflicts_with_main_by_itself_returns_and_the_others_merge_whole(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, path="src/shared.txt", content="Beta\n")
        delta = self.row("delta", 3)
        main = self.push_main_change("src/shared.txt", "Main\n")

        with self.gate(lambda _: self.red()):
            _ = self.batch(alpha, beta, delta)

        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.NEEDS_REBASE,
                      delta=merge_bisect.Outcome.MERGED)
        # Main adds src/shared.txt, so the marker of beta shows in every gate.
        self.assertEqual([call.present for call in self.gates], [frozenset({"alpha", "beta", "delta"})])
        group = self.group()
        returned, = group.returns
        self.assertEqual(returned.row.commit, beta.commit)
        self.assertEqual(returned.detail, f"Conflicts with main {main[:12]} by itself. Merge main into it and send a new tip.")
        self.assertIn(f"Merge check {beta.commit} alone exit=1\n", Path(returned.log).read_text(encoding="utf-8"))

    def test_conflict_return_cites_the_run_that_found_the_conflict(self) -> None:
        alpha = self.row("alpha", 1, path="src/shared.txt", content="Alpha\n")
        beta = self.row("beta", 2, path=alpha.path, content="Beta\n")
        delta = self.row("delta", 3)

        with self.gate(lambda call: self.red(GROUP_X) if "delta" in call.present else self.red()):
            _ = self.batch(alpha, beta, delta)

        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.NEEDS_REBASE,
                      delta=merge_bisect.Outcome.SENT_BACK)
        group = self.group()
        returned = next(entry for entry in group.returns if entry.row.commit == beta.commit)
        log = Path(returned.log).read_text(encoding="utf-8")
        conflict_base = group.members[0].published_tip
        self.assertIn(f" on {conflict_base}\n", log)
        # Beta conflicts with alpha, so it does not merge alone on the tip that holds alpha.
        self.assertIn(f"Merge check {beta.commit} alone exit=1\n", log)
        self.assertEqual(group.members[1].log, returned.log)
        self.assertIn(f"List item {beta.item}. {returned.detail} Decided on pinned main {self.start}. "
                      + f"Test log {returned.log}.", self.last_batch_output)
        failed = next(entry for entry in group.returns if entry.row.commit == delta.commit)
        self.assertIn(f"--- {GROUP_X} exit=1 ---", Path(failed.log).read_text(encoding="utf-8"))

    def test_row_that_needs_a_row_in_the_other_half_can_merge(self) -> None:
        alpha = self.row("alpha", 1)
        delta = self.row("delta", 2)
        beta = self.row("beta", 3)

        def gate(call: GroupGateCall) -> tuple[int, str]:
            names = [GROUP_X] if "delta" in call.present else []
            if "alpha" in call.present and "beta" not in call.present:
                names.append(GROUP_Y)
            return self.red(*names)

        with self.gate(gate):
            _ = self.batch(alpha, delta, beta)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, delta=merge_bisect.Outcome.SENT_BACK,
                      beta=merge_bisect.Outcome.MERGED)
        self.assert_group_entries(alpha, beta)
        self.assertTrue(any(call.present == frozenset({"alpha"}) for call in self.gates))

    def test_green_ancestor_merges_and_descendant_returns(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, ancestor=alpha)
        with self.gate(lambda call: self.red(GROUP_X) if "beta" in call.present else self.red()):
            _ = self.batch(alpha, beta)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        self.assert_group_entries(alpha)
        self.assertEqual(self.git("merge-base", beta.commit, self.origin_tip()), alpha.commit)

    def test_a_green_part_records_the_item_of_a_shared_ancestor_whose_other_row_failed(self) -> None:
        fixture_list_items(self.env, 1, 2)
        gamma = self.row("gamma", 3)
        alpha = self.row("alpha", 1, ancestor=gamma)
        beta = self.row("beta", 2, ancestor=gamma)
        with self.gate(lambda call: self.red(GROUP_X) if "alpha" in call.present else self.red()):
            _ = self.batch(alpha, beta)
        self.outcomes(alpha=merge_bisect.Outcome.SENT_BACK, beta=merge_bisect.Outcome.MERGED)
        published = next(member for member in self.group().members if member.row.commit == beta.commit)
        keys = self.entries()
        for item in ("L2", "L3"):
            self.assertTrue(change_review.entry_added(keys, item, published.completion_receipt), keys)
        self.assertEqual(sorted(receipt.split()[0] for receipt in published.entry_receipts), ["L2", "L3"])

    def test_one_row_with_a_shared_ancestor_of_another_item_shows_both_changes(self) -> None:
        # nate, List 2607: a merge never finishes without adding its items. The row names only L1.
        fixture_list_items(self.env, 1, 2)
        gamma = self.row("gamma", 3)
        alpha = self.row("alpha", 1, ancestor=gamma)
        with self.gate(lambda _: self.red()):
            result = self.batch(alpha)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual(sorted(item for item, _ in self.entries()), ["L1", "L3"], self.last_batch_output)

    def test_a_checkpoint_tip_of_an_item_phase_keeps_the_change_of_a_carried_item(self) -> None:
        # astra P1-1 (List 2467): the phase l1 resolves only L1, and the checkpoint tip replaces its own ancestors.
        # The carried L3 ancestor is not work of the checkpoint, so its change still goes on L3 in the same run.
        fixture_list_items(self.env, 1)
        gamma = self.row("gamma", 3)
        alpha = self.row("alpha", 1, ancestor=gamma, subject="checkpoint(alpha): phase l1")
        with self.gate(lambda _: self.red()):
            result = self.batch(alpha, phase="l1")
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual(sorted(item for item, _ in self.entries()), ["L1", "L3"], self.last_batch_output)

    def test_a_checkpoint_tip_of_an_item_phase_gives_an_entry_to_a_carried_item_with_no_visible_change(self) -> None:
        # astra round 2 P1-2 (List 2467): the carried L3 ancestor has only a Change-Review: none line.
        # L3 has no delivery record, so the scan writes a text entry for L3 from that line.
        fixture_list_items(self.env, 1)
        gamma = self.row("gamma", 3, review_text="Change-Review: none — internal repair")
        alpha = self.row("alpha", 1, ancestor=gamma, subject="checkpoint(alpha): phase l1")
        with self.gate(lambda _: self.red()):
            result = self.batch(alpha, phase="l1")
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual(sorted(item for item, _ in self.entries()), ["L1", "L3"], self.last_batch_output)

    def test_a_checkpoint_tip_of_an_item_phase_keeps_a_carried_item_named_in_an_item_cell(self) -> None:
        # astra round 2 P1-3 (List 2467): the carried L3 ancestor names L3 only in the item cell of its line.
        fixture_list_items(self.env, 1)
        gamma = self.row("gamma", 3, names_item=False,
                         review_text="Change-Review: Change gamma | Open the change | It appears | item L3 | image {image}")
        alpha = self.row("alpha", 1, ancestor=gamma, subject="checkpoint(alpha): phase l1")
        with self.gate(lambda _: self.red()):
            result = self.batch(alpha, phase="l1")
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual(sorted(item for item, _ in self.entries()), ["L1", "L3"], self.last_batch_output)

    def assert_carried_entry(self, gamma: GroupRow) -> None:
        alpha = self.row("alpha", 1, ancestor=gamma, subject="checkpoint(alpha): phase l1")
        with self.gate(lambda _: self.red()):
            result = self.batch(alpha, phase="l1")
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual(sorted(item for item, _ in self.entries()), ["L1", "L3"], self.last_batch_output)

    def test_a_carried_checkpoint_with_no_visible_change_gets_an_entry(self) -> None:
        # astra round 3 P1-2 (List 2467 rule 1): the checkpoint(...) subject of the carried commit changes nothing.
        fixture_list_items(self.env, 1)
        self.assert_carried_entry(self.row("gamma", 3, subject="checkpoint(gamma): phase l3",
                                           review_text="Change-Review: none — internal repair"))

    def test_a_trailer_does_not_hide_a_different_item_cell_on_a_carried_commit(self) -> None:
        # astra round 3 P1-3 (List 2467 rule 1): the ancestor trailer names L1, and its line names L3.
        fixture_list_items(self.env, 3)
        self.assert_carried_entry(self.row(
            "gamma", 1, review_text="Change-Review: Change gamma | Open the change | It appears | item L3 | image {image}"))

    def test_a_carried_change_that_waits_for_a_step_gets_an_entry_now(self) -> None:
        # astra round 3 P1-4 (List 2467 rule 1): an after deploy line does not cover its item in this run.
        fixture_list_items(self.env, 1)
        self.assert_carried_entry(self.row(
            "gamma", 3, review_text="Change-Review: Change gamma | Open the change | It appears | after deploy | image {image}"))

    def test_two_carried_commits_on_one_item_each_get_an_entry(self) -> None:
        # astra round 4 P1-2 (List 2467 rule 1): an entry answers one (commit, item) pair, not the item.
        fixture_list_items(self.env, 1)
        gamma = self.row("gamma", 3, review_text="Change-Review: none — first repair")
        delta = self.row("delta", 3, ancestor=gamma, path="src/delta-part.txt",
                         review_text="Change-Review: none — second repair")
        alpha = self.row("alpha", 1, ancestor=delta, subject="checkpoint(alpha): phase l1")
        with self.gate(lambda _: self.red()):
            result = self.batch(alpha, phase="l1")
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        text = self.review.read_text(encoding="utf-8")
        self.assertIn("No visible change: first repair", text, self.last_batch_output)
        self.assertIn("No visible change: second repair", text, self.last_batch_output)

    def test_a_carried_commit_with_the_title_of_its_checkpoint_keeps_its_item(self) -> None:
        # astra round 4 P1-3 (List 2467 rule 1): the checkpoint replaces only the items it names itself.
        fixture_list_items(self.env, 1)
        line = "Change-Review: Same change | Open the change | It appears | image {image}"
        gamma = self.row("gamma", 3, review_text=line)
        alpha = self.row("alpha", 1, ancestor=gamma, subject="checkpoint(alpha): phase l1", review_text=line)
        with self.gate(lambda _: self.red()):
            result = self.batch(alpha, phase="l1")
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual(sorted(item for item, _ in self.entries()), ["L1", "L3"], self.last_batch_output)

    def test_a_carried_merge_commit_trailer_gets_an_entry(self) -> None:
        # astra round 4 P1-4 (List 2467 rule 1): a merge commit that the row carries names L3 in its trailer.
        fixture_list_items(self.env, 1, 3)
        gamma = self.row("gamma", 3, names_item=False, review_text="Change-Review: none — gamma part")
        _ = self.git("merge", "--no-ff", gamma.commit, "-m",
                     "Merge gamma\n\nChange-Review-Item: L3\nChange-Review: none — carried merge",
                     cwd=self.unit, fixture_trailer=False)
        alpha = self.row("alpha", 1, subject="checkpoint(alpha): phase l1")
        with self.gate(lambda _: self.red()):
            result = self.batch(alpha, phase="l1")
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual(sorted(item for item, _ in self.entries()), ["L1", "L3"], self.last_batch_output)

    def test_a_carried_line_whose_image_fails_still_gets_an_entry(self) -> None:
        # astra round 4 P1-5 (List 2467 rule 1): a ready line counts only when its row is written.
        fixture_list_items(self.env, 1)
        self.assert_carried_entry(self.row(
            "gamma", 3, review_text="Change-Review: Change gamma | Open the change | It appears | image fedcba987654"))

    def test_two_changes_on_one_list_item_get_distinct_entries(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 1)
        with self.gate(lambda _: self.red()):
            result = self.batch(alpha, beta)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_group_entries(alpha, beta)
        self.assertEqual(len({merge for _, merge in self.entries()}), 2)


if __name__ == "__main__":
    _ = unittest.main()
