"""A killed checkpoint resumes unfinished work using its own merge evidence."""
from __future__ import annotations

from scripts.production import checkpoint_gate

import argparse
import json
from collections.abc import Callable
from contextlib import AbstractContextManager, redirect_stdout
from dataclasses import replace
from datetime import datetime
from io import StringIO
from pathlib import Path
import runpy
import shlex
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import ModuleType
from typing import cast, final
import unittest
from unittest.mock import patch

from scripts.production import merge_checkpoint
from scripts.production import change_review
from scripts.production import land_runs, staff, unit_lookup
from scripts.lib import code_pin
from scripts.production.cli_fixture import process_boundary
from scripts.production.staff_test_support import isolated_staff_file
from scripts.production.merge_checkpoint_test_support import (
    DELIVERS, MergeCheckpointFixture, STARTED, STUB, TRIAL, configure_test_environment, invoke_checkpoint,
)


class Killed(BaseException):
    """Leave disk state intact, as a process killed without exception cleanup would."""


def setUpModule() -> None:
    configure_test_environment()


class PublisherListTests(unittest.TestCase):
    def test_publisher_resolves_the_list_after_the_document_is_removed(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        doc = root / "production.md"
        review_list = root / "review list.md"
        _ = doc.write_text(f"- **Change review:** `{review_list}` — review list\n", encoding="utf-8")
        read_text = Path.read_text

        def read_and_remove(path: Path, *, encoding: str) -> str:
            text = read_text(path, encoding=encoding)
            path.unlink()
            return text

        output = StringIO()
        script = str(Path(__file__).with_name("merge_checkpoint.py"))
        with (patch.object(Path, "read_text", autospec=True, side_effect=read_and_remove) as read,
              patch.object(change_review, "showrunner_of", side_effect=FileNotFoundError(doc)),
              patch.object(change_review, "list_ready_rows", return_value=[]),
              patch.object(signal, "signal"), patch.object(signal, "pthread_sigmask"),
              patch.object(sys, "stdin", StringIO()),
              patch.object(sys, "argv", [script, "--publish-review", str(root), str(doc), "main"]),
              redirect_stdout(output), self.assertRaises(SystemExit) as exit_status):
            _ = runpy.run_path(script, run_name="__main__")

        self.assertEqual(exit_status.exception.code, 0)
        self.assertIn(f"0 row(s) added to {review_list}", output.getvalue())
        self.assertFalse(doc.exists())
        read.assert_called_once_with(doc, encoding="utf-8")


@final
class CheckpointRerunTests(MergeCheckpointFixture):
    def review_checkpoint(self, *changes: str, unit: str = "alpha") -> tuple[Path, str]:
        review = Path(self.env["HOME"]) / "rust/hanadocs/change-review/change-review - example.md"
        self.promotions = str(self.promote)
        self.production_doc(change_review=review)
        return review, self.dated_checkpoint(f"checkpoint({unit}): change\n\n" + "\n".join(
            f"Change-Review: {change} | image 012345abcdef" for change in changes))

    def test_checkpoint_reuses_its_staff_snapshot_after_the_file_changes(self) -> None:
        review, checkpoint = self.review_checkpoint("One change | Open it | Result")
        with patch.dict("os.environ", self.env):
            original = staff.snapshot()
            unit = unit_lookup.unit_row("alpha", original)
            alternate = unit_lookup.unit_row("beta", original)

        def change_route(path: Path) -> None:
            rows = tuple(replace(row, name="beta") if row.id == unit.id
                         else replace(row, name="alpha") if row.id == alternate.id else row
                         for row in original.rows)
            _ = path.write_text(staff.StaffSnapshot(rows).encode())
            self.assertEqual(unit_lookup.unit_row("alpha", staff.local_snapshot()).id, alternate.id)

        readers = ModuleType("checkpoint_staff_fixture")
        vars(readers).update(vars(staff))
        with (patch.object(readers, "snapshot", wraps=staff.snapshot) as snapshot,
              patch.object(merge_checkpoint, "staff", readers),
              patch.object(change_review, "staff", readers),
              self.after_input(change_route)):
            result = self.run_checkpoint(checkpoint).process
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(snapshot.call_count, 1)
        self.assertEqual([row["Producer"] for row in change_review.pending(review)],
                         [unit.id], result.stdout)

    def save_case(self) -> Path:
        snapshot = self.root.with_name("rerun-seed")
        _ = shutil.copytree(self.root, snapshot)
        self.addCleanup(shutil.rmtree, snapshot)
        # Merge commits must be identical in the uninterrupted and resumed cases.
        self.env["GIT_COMMITTER_DATE"] = "2026-11-06T12:00:00-05:00"
        self.env["GIT_AUTHOR_DATE"] = self.env["GIT_COMMITTER_DATE"]
        return snapshot

    def review_publisher(self, fixture: str) -> AbstractContextManager[object]:
        root = self.root.parent / "review-publisher"
        self.write(root, "scripts/production/merge_checkpoint.py", f"""\
import os
import sys
from datetime import datetime
from unittest.mock import patch

sys.path.insert(0, {str(code_pin.CODE_ROOT)!r})
from scripts.production import change_review, merge_checkpoint, staff

{fixture}
""")
        return patch.object(code_pin, "CODE_ROOT", root)

    def after_input(self, change: Callable[[Path], object]) -> AbstractContextManager[object]:
        """Change the staff file after the checkpoint reads its unit from that file."""
        staff_file = Path(self.env["STAFF_FILE"])
        read = merge_checkpoint.request_from

        def request_from(args: argparse.Namespace) -> merge_checkpoint.MergeRequest:
            request = read(args)
            _ = change(staff_file)
            return request

        return patch.object(merge_checkpoint, "request_from", side_effect=request_from)

    def restore_case(self, snapshot: Path) -> None:
        shutil.rmtree(self.root)
        _ = shutil.copytree(snapshot, self.root)

    def assert_review_recovered(self, stop: str) -> None:
        review, checkpoint = self.review_checkpoint("First change | Open first | First result", "Second change | Open second | Second result")
        snapshot = self.save_case()
        # One clock for every row time: the rows added before the push (this process) and the
        # publisher (its own process) both read GIT_COMMITTER_DATE, so a minute boundary changes no row.
        _ = self.enterContext(patch.object(change_review, "now",
                                           return_value=datetime.fromisoformat(self.env["GIT_COMMITTER_DATE"])))
        _ = self.enterContext(self.review_publisher("""\
with patch.object(change_review, "now", return_value=datetime.fromisoformat(os.environ["GIT_COMMITTER_DATE"])):
    raise SystemExit(merge_checkpoint._publish_review_command(sys.argv[2:]))
"""))
        uninterrupted = self.run_checkpoint(checkpoint).process
        self.assertEqual(uninterrupted.returncode, 0, uninterrupted.stdout + uninterrupted.stderr)
        expected = review.read_bytes()
        merge = self.git("rev-parse", "HEAD")
        expected_tests = self.events("checkpoint-test")
        self.restore_case(snapshot)
        showrunner = self.showrunner_state()
        with patch.object(merge_checkpoint, stop, side_effect=Killed), self.assertRaises(Killed):
            _ = self.run_checkpoint(checkpoint)
        if stop == "tests":
            self.assertFalse(review.exists())
        else:
            self.assert_entries_added(review, merge)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.gate_checkout), merge)
        if stop == "tests":
            self.assertEqual(self.showrunner_state(), showrunner)
            self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), showrunner.head)
        else:
            self.assertEqual(self.git("rev-parse", "HEAD"), merge)
        resumed = self.run_checkpoint(checkpoint).process
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertTrue(review.exists(), "rerun must restore the missing Change-Review rows")
        self.assertEqual(review.read_bytes(), expected)
        self.assertEqual(self.git("rev-parse", "HEAD"), merge)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), merge)
        self.assertEqual(self.events("checkpoint-test"), expected_tests)
        repeated = self.run_checkpoint(checkpoint).process
        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        self.assertNotIn("change review: failed", repeated.stdout)
        self.assertEqual(review.read_bytes(), expected)

    def test_review_rows_recover_after_merge_before_tests(self) -> None:
        self.assert_review_recovered("tests")

    def test_review_rows_recover_after_push_before_recording(self) -> None:
        self.assert_review_recovered("publish_review_after_promotion")

    @process_boundary
    def test_interrupted_batch_push_recovers_validation_evidence(self) -> None:
        for interruption in ("unpublished shared file", "published before validator exit", "before beta merge",
                             "beta already published", "showrunner has a local edit"):
            with self.subTest(interruption=interruption):
                shutil.rmtree(self.root)
                _ = shutil.copytree(self.fixture_snapshot, self.root)
                self.bind_fixture(self.root)
                beta_already_published = interruption == "beta already published"
                partial = interruption == "before beta merge" or beta_already_published
                published = interruption == "published before validator exit"
                showrunner_is_edited = interruption == "showrunner has a local edit"
                self.env["GATE_STATE_DIR"] = str(self.root / "merge-gate")
                path = "src/shared.toml"
                middle = "".join(f"key{index} = {index}\n" for index in range(12))
                self.write(self.checkout, path, f"alpha = 0\n{middle}beta = 0\n")
                _ = self.git("add", path)
                _ = self.git("commit", "-m", "Add shared settings")
                start = self.git("rev-parse", "HEAD")
                _ = self.git("push", "origin", "production", "production:main")
                for tree in (self.unit, self.other):
                    _ = self.git("merge", "--ff-only", start, cwd=tree)
                alpha = self.checkpoint(path, f"alpha = 1\n{middle}beta = 0\n")
                beta_path = "src/beta.txt" if partial else path
                self.write(self.other, beta_path, "beta change\n" if partial else f"alpha = 0\n{middle}beta = 1\n")
                _ = self.git("add", beta_path, cwd=self.other)
                _ = self.git("commit", "-m", "Change beta settings", cwd=self.other)
                beta = self.git("rev-parse", "HEAD", cwd=self.other)
                _ = self.git("push", "origin", "beta-branch", cwd=self.other)
                batch_items = {unit: [
                    unit, "2", commit, "--started", STARTED, "--review-trial", TRIAL,
                    "--delivers", DELIVERS, "--scratch", str(self.state),
                ] for unit, commit in (("alpha", alpha), ("beta", beta))}
                if beta_already_published:
                    self.push = "git"
                    self.production_doc()
                    # Only the interrupted run needs its own process: the kill stops it.
                    landed = invoke_checkpoint(["--production", "example", *batch_items["beta"]],
                                               self.env, self.checkout, self.root)
                    self.assertEqual(landed.returncode, 0, landed.stdout + landed.stderr)
                    start = self.git("rev-parse", "HEAD")
                    self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
                self.push = "validate_and_push"
                self.production_doc()
                batch = self.root / "batch.txt"
                _ = batch.write_text("".join(shlex.join(item) + "\n" for item in batch_items.values()))

                merged_marker = self.state / "rerun-merged-alpha"
                merge_wrapper = ""
                if partial:
                    real_git = shutil.which("git")
                    assert real_git is not None
                    # A shell wrapper: each git call of the checkpoint passes through it, and sh starts fast.
                    # After the alpha merge, the first run is killed; the rerun only writes the marker.
                    git, checkout, merged = (shlex.quote(word) for word in (real_git, str(self.gate_checkout), alpha))
                    merge_wrapper = f"""#!/bin/sh
eval "last=\\${{$#}}"
if [ "$#" -ge 5 ] && [ "$1" = -C ] && [ "$2" = {checkout} ] && [ "$3" = merge ] && [ "$last" = {merged} ]; then
    index=0
    for word in "$@"; do
        index=$((index + 1))
        if [ "$index" -ge 4 ] && [ "$index" -lt "$#" ] && [ "$word" = --no-ff ]; then
            {git} "$@"
            status=$?
            if [ "$status" -eq 0 ]; then __ON_MERGE__; fi
            exit "$status"
        fi
    done
fi
exec {git} "$@"
"""
                    self.executable(self.bin / "git", merge_wrapper.replace("__ON_MERGE__", 'kill -KILL "$PPID"'))
                cause = "fatal: CI discovery failed after publication"
                formatter_edit = "operator edit\n"
                self.executable(self.bin / "validate_and_push.sh", STUB + f"""
import signal
import subprocess
first_attempt = state / "first-push-attempt"
if not {partial!r} and not first_attempt.is_file():
    first_attempt.touch()
    if {published!r}:
        print("=== STEP: direct push to production ===", flush=True)
        subprocess.run(["git", "push", "origin", "HEAD:refs/heads/production"],
                       check=True, timeout=TEST_HANG_GUARD_SECS)
        print("publication finished", flush=True)
        print({cause!r}, file=sys.stderr, flush=True)
    os.kill(os.getppid(), signal.SIGKILL)
else:
    if {showrunner_is_edited!r}:
        Path({str(self.checkout / path)!r}).write_text({formatter_edit!r})
    print("=== STEP: taplo ===", flush=True)
    print("error: invalid TOML", file=sys.stderr, flush=True)
    print("  ┌─ {path}:2:5", file=sys.stderr, flush=True)
    print("!!! VALIDATION FAILED at step: taplo !!!", flush=True)
raise SystemExit(1)
""")
                args = ["--production", "example", "--batch", str(batch)]
                interrupted = self.invoke(args)
                self.assertEqual(interrupted.returncode, -signal.SIGKILL, interrupted.stdout + interrupted.stderr)
                combined = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
                self.assertEqual(self.git("rev-parse", "HEAD^2", cwd=self.gate_checkout), alpha if partial else beta)
                self.assertEqual(self.git("rev-parse", "HEAD"), start)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), combined if published else start)
                batch_record = Path(self.git("rev-parse", "--path-format=absolute", "--git-path",
                                             "checkpoint-batches/production"))
                if partial:
                    self.assertIn(beta, batch_record.read_text())
                elif showrunner_is_edited:
                    self.assertIn(f"green\t{combined}\n", batch_record.read_text())
                with patch.dict("os.environ", self.env):
                    results_before = land_runs.last_results()
                if partial:
                    # The rerun runs in the test process, so the wrapper records the merge and kills nothing.
                    self.executable(self.bin / "git", merge_wrapper.replace("__ON_MERGE__", ": > " + shlex.quote(str(merged_marker))))
                result = invoke_checkpoint(args, self.env, self.checkout, self.root)
                if partial:
                    # No test run ended green on the interrupted tip, so the rerun merges alpha again.
                    self.assertTrue(merged_marker.exists())
                    self.assertIn("batch: restart — no test run ended green on", result.stdout)
                push_log = self.state / f"merge_{alpha[:7]}_push.log"
                if published:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(len(self.events("validate_and_push.sh")), 1)
                    self.assertIn(f"publication finished\n{cause}\n", push_log.read_text())
                else:
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertEqual(len(self.events("validate_and_push.sh")), 1 if partial else 2)
                    self.assertIn(f"error: invalid TOML — log {push_log}", result.stdout)
                    notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
                    if beta_already_published:
                        # The restart leaves the published beta merge; it resumes before alpha merges again.
                        self.assertEqual(notices, [
                            f"send beta: phase 2 merged and pushed as {start}; continue with the next step",
                            f"send alpha: repair the push failure in {path} and send a new checkpoint",
                        ])
                        with patch.dict("os.environ", self.env):
                            beta_land = land_runs.last_results()[beta]
                        self.assertTrue(results_before[beta]["landed"])
                        self.assertEqual({**beta_land, "time": ""}, {**results_before[beta], "time": ""})
                        self.assertFalse(batch_record.exists())
                        self.assertEqual(self.git("rev-parse", "HEAD"), start)
                    elif partial:
                        self.assertEqual(notices, [
                            f"send alpha: repair the push failure in {path} and send a new checkpoint",
                            "send beta: nothing was pushed; the push failed in alpha's change; "
                            + "send this checkpoint again after that repair",
                        ])
                        with patch.dict("os.environ", self.env):
                            beta_land = land_runs.last_results()[beta]
                        self.assertEqual((beta_land["unit"], beta_land["landed"], beta_land["step"], beta_land["state"]),
                                         ("beta", False, "push", "failed"))
                        self.assertFalse(batch_record.exists())
                        self.assertEqual(self.git("rev-parse", "HEAD"), start)
                    else:
                        self.assertEqual(notices, [f"send {unit}: the showrunner will inspect the failed command"
                                                   for unit in ("alpha", "beta")])
                    if showrunner_is_edited:
                        self.assertEqual((self.checkout / path).read_text(), formatter_edit)
                        self.assertEqual(self.git("rev-parse", "HEAD"), start)
                        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.gate_checkout), combined)
                        self.assertFalse(batch_record.exists())
                    self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)

    def test_review_rows_written_before_receipt_are_not_duplicated(self) -> None:
        review, checkpoint = self.review_checkpoint("A change | Open it | Result")
        original = Path.touch

        def touch(path: Path, mode: int = 0o666, exist_ok: bool = True) -> None:
            if path.name == "promotion":
                raise Killed
            original(path, mode=mode, exist_ok=exist_ok)

        # The list write completes before the promotion receipt records completion.
        with patch.object(Path, "touch", touch), self.assertRaises(Killed):
            _ = self.run_checkpoint(checkpoint)
        expected = review.read_bytes()
        result = self.run_checkpoint(checkpoint).process
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("change review: failed", result.stdout)
        self.assertEqual(review.read_bytes(), expected)

    def assert_staff_refusal(self, refused: subprocess.CompletedProcess[str], review: Path,
                             baseline: str, origin: str) -> None:
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("change review: failed", refused.stdout)
        self.assertIn("the staff record is read before the push", refused.stdout)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), origin)
        self.assertEqual(self.git("rev-parse", "HEAD"), baseline)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertFalse(review.exists())
        self.assertEqual(self.events("checkpoint-test"), [])

    def test_an_unreadable_staff_record_stops_before_push_and_a_repair_writes_each_change_once(self) -> None:
        review, checkpoint = self.review_checkpoint("First change | Open first | First result", "Second change | Open second | Second result")
        baseline = self.git("rev-parse", "HEAD")
        origin = self.git("rev-parse", "production", cwd=self.origin)
        staff_file = Path(self.env["STAFF_FILE"])
        saved_staff = staff_file.read_bytes()
        _ = staff_file.write_bytes(b"invalid staff JSON\n")
        refused = self.run_checkpoint(checkpoint).process
        self.assert_staff_refusal(refused, review, baseline, origin)

        _ = staff_file.write_bytes(saved_staff)
        repaired = self.run_checkpoint(checkpoint).process
        self.assertEqual(repaired.returncode, 0, repaired.stdout + repaired.stderr)
        merge = self.git("rev-parse", "HEAD")
        self.assertNotEqual(merge, baseline)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), merge)
        self.assertEqual([row["Change"] for row in change_review.pending(review)],
                         ["First change", "Second change"])

    def test_an_unreadable_staff_record_undoes_a_resumed_unpushed_merge_before_tests(self) -> None:
        review, checkpoint = self.review_checkpoint("A change | Open it | Result")
        baseline = self.git("rev-parse", "HEAD")
        origin = self.git("rev-parse", "production", cwd=self.origin)
        with patch.object(merge_checkpoint, "checkpoint_tests", side_effect=Killed), self.assertRaises(Killed):
            _ = self.run_checkpoint(checkpoint)
        self.assertNotEqual(self.git("rev-parse", "HEAD", cwd=self.gate_checkout), baseline)
        self.assertEqual(self.git("rev-parse", "HEAD"), baseline)
        self.assertEqual(self.events("checkpoint-test"), [])
        with patch.object(change_review, "publication_changes", side_effect=staff.StaffUnreadable("invalid staff JSON")):
            refused = self.run_checkpoint(checkpoint).process
        self.assert_staff_refusal(refused, review, baseline, origin)

    def test_a_production_without_a_review_list_pushes_with_an_unreadable_staff_record(self) -> None:
        self.production_doc(with_change_review=False)
        checkpoint = self.dated_checkpoint(
            "checkpoint(alpha): change\n\nChange-Review: A change | Open it | Result | image 012345abcdef")
        with self.after_input(Path.unlink):
            result = self.run_checkpoint(checkpoint).process
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("the production doc has no Change review line; no rows written", result.stdout)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), self.git("rev-parse", "HEAD"))

    def test_a_merge_keeps_its_units_producer_after_the_staff_row_goes(self) -> None:
        review, checkpoint = self.review_checkpoint("First change | Open first | First result",
                                                    "Second change | Open second | Second result")
        with isolated_staff_file(Path(self.env["STAFF_FILE"]), self.env):
            unit_staff_id = unit_lookup.unit_row("alpha", staff.snapshot()).id

        def unregister(staff_file: Path) -> None:
            document = cast(dict[str, list[dict[str, object]]], json.loads(staff_file.read_text(encoding="utf-8")))
            document["rows"] = [row for row in document["rows"] if row["name"] != "alpha"]
            _ = staff_file.write_text(json.dumps(document), encoding="utf-8")

        with self.after_input(unregister):
            result = self.run_checkpoint(checkpoint).process
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        notes = [line for line in result.stdout.splitlines() if line.startswith("change review: no staff row for unit")]
        self.assertEqual(notes, [])
        self.assertEqual([row["Producer"] for row in change_review.pending(review)], [unit_staff_id, unit_staff_id])

    def test_an_already_pushed_merge_keeps_the_row_failure_report_for_an_unreadable_staff_record(self) -> None:
        review, checkpoint = self.review_checkpoint("A change | Open it | Result")
        with patch.object(merge_checkpoint, "publish_review_after_promotion", side_effect=Killed), self.assertRaises(Killed):
            _ = self.run_checkpoint(checkpoint)
        merge = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), merge)
        with self.review_publisher("""\
with patch.object(change_review, "publication_changes", side_effect=staff.StaffUnreadable("invalid staff JSON")):
    raise SystemExit(merge_checkpoint._publish_review_command(sys.argv[2:]))
"""):
            result = self.run_checkpoint(checkpoint).process
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("change review: failed", result.stdout)
        self.assertIn("retry after the repair", result.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), merge)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), merge)
        self.assert_entries_added(review, merge)

    def test_handoff_reports_the_review_list_when_publication_fails(self) -> None:
        review, checkpoint = self.review_checkpoint("A change | Open it | Result")
        _ = self.child_production()
        failure = checkpoint_gate.Stop("change review", "failed", f"{review}: publication exited 1",
                                       "repair publication and resend the checkpoint")
        with patch.object(merge_checkpoint, "publish_review_after_promotion", side_effect=failure):
            result = self.run_handoff(checkpoint)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"change review: failed — {review}: publication exited 1", result.stdout)

    def test_handoff_killed_after_merge_retests_before_push(self) -> None:
        _ = self.child_production()
        checkpoint = self.checkpoint()
        snapshot = self.save_case()
        uninterrupted = self.run_handoff(checkpoint)
        self.assertEqual(uninterrupted.returncode, 0, uninterrupted.stdout + uninterrupted.stderr)
        merge = self.git("rev-parse", "HEAD")
        expected_tests = self.events("checkpoint-test")
        self.assertTrue(expected_tests)
        self.restore_case(snapshot)
        showrunner = self.showrunner_state()
        with patch.object(merge_checkpoint, "checkpoint_tests", side_effect=Killed), self.assertRaises(Killed):
            _ = self.run_handoff(checkpoint)
        self.assertEqual(self.showrunner_state(), showrunner)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.gate_checkout), merge)
        self.assertNotEqual(self.git("rev-parse", "production", cwd=self.origin), merge)
        self.assertEqual(self.events("checkpoint-test"), [])
        result = self.run_handoff(checkpoint)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.events("checkpoint-test"), expected_tests)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), merge)
        self.assertEqual(self.git("rev-parse", "HEAD"), merge)
        self.assertEqual(len(self.events("send.py")), 1)

    def assert_handoff_promotion_recovered(self, failed_promotion: bool) -> None:
        self.promotions = str(self.promote)
        self.production_doc()
        _ = self.child_production()
        checkpoint = self.checkpoint()
        snapshot = self.save_case()
        uninterrupted = self.run_handoff(checkpoint)
        self.assertEqual(uninterrupted.returncode, 0, uninterrupted.stdout + uninterrupted.stderr)
        merge = self.git("rev-parse", "HEAD")
        expected_tests = self.events("checkpoint-test")
        expected_notice = self.events("send.py")
        expected_log = self.log.read_text().split(": ", 1)[1]
        self.restore_case(snapshot)
        if failed_promotion:
            with patch.object(merge_checkpoint, "promote", side_effect=checkpoint_gate.Stop(
                    "promote", "failed", "injected failure", "retry promotion")):
                failed = self.run_handoff(checkpoint)
            self.assertNotEqual(failed.returncode, 0)
        else:
            with patch.object(merge_checkpoint, "promote", side_effect=Killed), self.assertRaises(Killed):
                _ = self.run_handoff(checkpoint)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), merge)
        self.assertNotEqual(self.git("rev-parse", "HEAD", cwd=self.promote), merge)
        self.assertEqual(self.events("send.py"), [])
        result = self.run_handoff(checkpoint)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), merge)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), merge)
        self.assertEqual(self.git("rev-parse", "HEAD"), merge)
        self.assertEqual(self.events("checkpoint-test"), expected_tests)
        self.assertEqual(self.events("send.py"), expected_notice)
        self.assertEqual(self.log.read_text().split(": ", 1)[1], expected_log)
        self.assertEqual(self.events("style_sync.py"), [["notify", "--repo-dir", str(self.checkout),
                                                        "--branch", "production", "--tip", merge]])

    def test_handoff_killed_after_push_retries_promotion_before_acknowledgment(self) -> None:
        self.assert_handoff_promotion_recovered(False)

    def test_handoff_failed_promotion_retries_before_acknowledgment(self) -> None:
        self.assert_handoff_promotion_recovered(True)


if __name__ == "__main__":
    _ = unittest.main()
