"""A killed checkpoint resumes unfinished work using its own merge evidence."""
from __future__ import annotations

from scripts.production import checkpoint_gate

import argparse
import builtins
import fcntl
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
import time
from tempfile import TemporaryDirectory
from types import ModuleType
from typing import TextIO, Unpack, cast, final
import unittest
from unittest.mock import patch

from scripts.production import merge_checkpoint
from scripts.production import change_review
from scripts.production import delivery_store, land_queue, land_runs, merge_bisect, merge_group_record, merge_records, staff, unit_lookup
from scripts.production import test_merge_checkpoint_batch as group_tests
from scripts.lib import code_pin, main_push_lock
from scripts.production.change_review_test_support import fixture_list_items
from scripts.production.cli_fixture import process_boundary
from scripts.production.production_doc import ProductionDocument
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


    def test_a_stopped_scan_reports_its_counts_and_no_failure(self) -> None:
        """List 2607: the publisher scan stops at its limit; the row says ok and names the merges left."""
        root = Path(self.enterContext(TemporaryDirectory()))
        doc = root / "production.md"
        review_list = root / "review list.md"
        _ = doc.write_text(f"- **Change review:** `{review_list}` — review list\n", encoding="utf-8")
        limits: list[change_review.ScanLimit] = []

        def stopped_scan(*_args: object, limit: change_review.ScanLimit | None = None,
                         **_options: object) -> list[change_review.WrittenReviewRow]:
            assert limit is not None
            limits.append(limit)
            limit.read, limit.recorded, limit.left = 40, 38, 2500
            return []

        output = StringIO()
        script = str(Path(__file__).with_name("merge_checkpoint.py"))
        with (patch.object(change_review, "showrunner_of", side_effect=FileNotFoundError(doc)),
              patch.object(change_review, "list_ready_rows", side_effect=stopped_scan),
              patch.object(signal, "signal"), patch.object(signal, "pthread_sigmask"),
              patch.object(sys, "stdin", StringIO()),
              patch.object(sys, "argv", [script, "--publish-review", str(root), str(doc), "main", "--scan-seconds", "60",
                                         "--require-merge", "a" * 40]),
              redirect_stdout(output), self.assertRaises(SystemExit) as exit_status):
            _ = runpy.run_path(script, run_name="__main__")

        self.assertEqual(exit_status.exception.code, 0)
        self.assertIn("change review: ok — the scan stopped at its time limit: 40 merge(s) read, 38 recorded, "
                      + "2500 older merge(s) left for the next merge run", output.getvalue())
        self.assertNotIn("failed", output.getvalue())
        self.assertGreater(limits[0].stop_at, time.monotonic() + 50)
        self.assertEqual(limits[0].required, frozenset({"a" * 40}))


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
        for interruption in ("beta already published", "unpublished shared file", "published before validator exit",
                             "before beta merge", "showrunner has a local edit"):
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
                    landed = invoke_checkpoint(["--production", "example", *batch_items["beta"]],
                                               self.env, self.checkout, self.root)
                    self.assertEqual(landed.returncode, 0, landed.stdout + landed.stderr)
                    start = self.git("rev-parse", "HEAD")
                    self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
                self.push = "validate_and_push"
                self.production_doc()
                batch = self.root / "batch.txt"
                lines = [shlex.join(item) for item in batch_items.values()]
                _ = batch.write_text("\n".join(lines) + "\n")
                with patch.dict("os.environ", self.env):
                    for unit, invocation in zip(batch_items, lines, strict=True):
                        land_queue.add(f"{unit} 2", invocation=invocation, destination="example",
                                       branch="production", policy="all", approved_by="fixture-producer")

                merged_marker = self.state / "rerun-merged-alpha"
                merge_wrapper = ""
                if partial:
                    real_git = shutil.which("git")
                    assert real_git is not None
                    # Kill the first run after the alpha merge. Record the merge on recovery.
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
first_attempt = state / "first-push-attempt"
if {published!r}:
    raise SystemExit(0)
if not {partial!r} and not first_attempt.is_file():
    first_attempt.touch()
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
                if published:
                    event_stub = STUB.split('if name == "ssh":', 1)[0]
                    self.executable(self.root / "home-stubs/push_direct.sh", event_stub + f"""
import signal
import subprocess
assert args[0] == "--publish-only"
subprocess.run(["git", "push", "origin", args[1] + ":refs/heads/production"],
               check=True, timeout=TEST_HANG_GUARD_SECS)
print("publication finished", flush=True)
print({cause!r}, file=sys.stderr, flush=True)
os.kill(os.getppid(), signal.SIGKILL)
""")
                args = ["--production", "example", "--batch", str(batch)]
                interrupted = self.invoke(args)
                self.assertEqual(interrupted.returncode, -signal.SIGKILL, interrupted.stdout + interrupted.stderr)
                combined = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
                self.assertEqual(self.git("rev-parse", "HEAD^2", cwd=self.gate_checkout), alpha if partial else beta)
                self.assertEqual(self.git("rev-parse", "HEAD"), start)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), combined if published else start)
                with patch.dict("os.environ", self.env):
                    claim = land_queue.recover_group()
                    assert claim is not None
                    saved = merge_group_record.load(claim.group_id)
                    results_before = land_runs.last_results()
                self.assertEqual([member.row.commit for member in saved.members], [alpha, beta])
                if partial:
                    self.assertIs(saved.step, merge_group_record.Step.GATING)
                    self.assertEqual(saved.evidence, ())
                else:
                    self.assertIs(saved.step, merge_group_record.Step.PUSHING if published
                                  else merge_group_record.Step.ADDING_ENTRIES)
                    (evidence,) = saved.evidence
                    self.assertTrue(evidence.result.green)
                    self.assertEqual(evidence.commit, combined)
                gate_attempts = len(self.events("checkpoint-test"))
                if partial:
                    self.executable(self.bin / "git", merge_wrapper.replace("__ON_MERGE__", ": > " + shlex.quote(str(merged_marker))))
                resumed_args = ["--production", claim.destination, "--batch", str(claim.batch)]
                # The resumed batch can replace its process image.
                result = self.invoke(resumed_args)
                with patch.dict("os.environ", self.env):
                    recovered = merge_group_record.load(claim.group_id)
                    results_after = land_runs.last_results()
                if partial:
                    self.assertTrue(merged_marker.exists())
                    self.assertEqual(len(self.events("checkpoint-test")), gate_attempts + 1)
                    self.assertTrue(recovered.evidence[0].result.green)
                else:
                    self.assertEqual(len(self.events("checkpoint-test")), gate_attempts)
                    self.assertEqual(recovered.ledger, saved.ledger)
                log_folder = Path(self.env["GATE_STATE_DIR"]) / "groups" / "logs" / claim.group_id
                push_logs = tuple(log_folder.glob(f"merge_{alpha[:7]}_push.log"))
                self.assertEqual(len(push_logs), 1, result.stdout + result.stderr)
                push_log, = push_logs
                if published:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(len(self.events("validate_and_push.sh")), 1)
                    self.assertEqual(len(self.events("push_direct.sh")), 1)
                    self.assertIn(f"publication finished\n{cause}\n", push_log.read_text())
                    self.assertIs(recovered.step, merge_group_record.Step.DONE)
                    self.assertEqual([member.published_tip for member in recovered.members], [combined, combined])
                    self.assertTrue(all(results_after[commit]["landed"] for commit in (alpha, beta)))
                else:
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertEqual(len(self.events("validate_and_push.sh")), 1 if partial else 2)
                    self.assertIn(f"error: invalid TOML — log {push_log}", result.stdout)
                    notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
                    self.assertEqual([line.split(":", 1)[0] for line in notices],
                                     ["send alpha"] if beta_already_published else ["send alpha", "send beta"])
                    self.assertTrue(all(f"error: invalid TOML — log {push_log}" in line for line in notices))
                    if beta_already_published:
                        self.assertTrue(results_before[beta]["landed"])
                        self.assertEqual(results_after[beta], results_before[beta])
                    else:
                        beta_land = results_after[beta]
                        self.assertEqual((beta_land["unit"], beta_land["landed"], beta_land["step"], beta_land["state"]),
                                         ("beta", False, "push", "failed"))
                        self.assertEqual(beta_land.get("group_id"), claim.group_id)
                    alpha_land = results_after[alpha]
                    self.assertEqual((alpha_land["unit"], alpha_land["landed"], alpha_land["step"], alpha_land["state"]),
                                     ("alpha", False, "push", "failed"))
                    self.assertEqual(alpha_land.get("group_id"), claim.group_id)
                    self.assertIs(recovered.step, merge_group_record.Step.ADDING_ENTRIES)
                    self.assertEqual(self.git("rev-parse", "HEAD"), start)
                    if showrunner_is_edited:
                        self.assertEqual((self.checkout / path).read_text(), formatter_edit)
                        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.gate_checkout), combined)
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
        # A list that was not written fails the run, so the merge cannot finish without its entries (astra P1-1).
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("change review: failed", result.stdout)
        self.assertIn("retry after the repair", result.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), merge)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), merge)
        self.assert_entries_added(review, merge)

    def test_a_scan_fetch_failure_fails_the_merge_run(self) -> None:
        # astra round 3 P1-1 (List 2467 rule 1): a scan that cannot fetch main adds no entry, so the run fails.
        _, checkpoint = self.review_checkpoint("A change | Open it | Result")
        with self.review_publisher("""\
import subprocess
real = subprocess.run

def run(command, *args, **options):
    if list(command)[-3:] == ["fetch", "origin", "main"]:
        return subprocess.CompletedProcess(command, 1, "", "fetch refused")
    return real(command, *args, **options)

with patch.object(subprocess, "run", side_effect=run):
    raise SystemExit(merge_checkpoint._publish_review_command(sys.argv[2:]))
"""):
            result = self.run_checkpoint(checkpoint).process
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("git fetch origin main failed; retry after the repair", result.stdout)

    def test_a_list_write_failure_fails_the_merge_run(self) -> None:
        # astra round 2 P1-1 (List 2467): the publisher exit status carries a list that was not written.
        _, checkpoint = self.review_checkpoint("A change | Open it | Result")
        with self.review_publisher("""\
from pathlib import Path
failed = change_review.ReviewListWriteFailed(Path(sys.argv[3]), [], OSError("disk full"))
with patch.object(change_review, "list_ready_rows", side_effect=failed):
    raise SystemExit(merge_checkpoint._publish_review_command(sys.argv[2:]))
"""):
            result = self.run_checkpoint(checkpoint).process
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("not written: disk full", result.stdout)
        self.assertIn("publication exited 1", result.stdout + result.stderr)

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


@final
class MergeGroupRerunTests(group_tests.GroupBatchFixture):
    def _resume_batch(self, *rows: group_tests.GroupRow) -> subprocess.CompletedProcess[str]:
        commits = {row.commit for row in rows}
        path = self.root / "resumed-batch.txt"
        lines = [member.line for member in self.group().members if not commits or member.row.commit in commits]
        _ = path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result = self.invoke(["--production", "example", "--batch", str(path)])
        self.last_batch_output = result.stdout + result.stderr
        return result

    def _three_rows(self) -> tuple[group_tests.GroupRow, group_tests.GroupRow, group_tests.GroupRow]:
        return self.row("alpha", 1), self.row("beta", 2), self.row("delta", 3)

    def _verdict(self, call: group_tests.GroupGateCall) -> tuple[int, str]:
        return self.red(group_tests.GROUP_X) if "beta" in call.present else self.red()

    def _check_completed(self, rows: tuple[group_tests.GroupRow, group_tests.GroupRow, group_tests.GroupRow]) -> None:
        alpha, beta, delta = rows
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK,
                      delta=merge_bisect.Outcome.MERGED)
        self.assert_group_entries(alpha, delta)
        group = self.group()
        self.assertIs(group.step, merge_group_record.Step.DONE)
        returned, = group.returns
        self.assertEqual((returned.row.commit, returned.item), (beta.commit, beta.item))
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            results = land_runs.last_results()
        self.assertTrue(results[alpha.commit]["landed"])
        self.assertTrue(results[delta.commit]["landed"])
        self.assertEqual(results[beta.commit]["state"], "returned")

    @staticmethod
    def _stop_at(operation: Callable[..., object], *, after: bool) -> Callable[..., object]:
        def run(*args: object, **kwargs: object) -> None:
            if after:
                _ = operation(*args, **kwargs)
            raise Killed()

        return run

    def _advance_production(self, path: str) -> str:
        folder = self.root / "production-writer"
        _ = self.git("worktree", "add", "--detach", str(folder), self.start)
        self.write(folder, path, "Production change.\n")
        _ = self.git("add", "--", path, cwd=folder)
        _ = self.git("commit", "-m", "Advance production", cwd=folder)
        _ = self.git("push", "origin", "HEAD:production", cwd=folder)
        return self.git("rev-parse", "HEAD", cwd=folder)

    def test_resume_writes_the_missing_delivery_record_before_publication(self) -> None:
        alpha = self.row("alpha", 1, additional_item=2)
        save = delivery_store.save
        saved: list[str] = []

        def interrupt(record: delivery_store.DeliveryRecord) -> None:
            if record.source == alpha.commit:
                if saved:
                    raise Killed()
                saved.append(record.item)
            save(record)

        with self.gate(lambda _: self.red()):
            with patch.object(merge_records, "save", side_effect=interrupt):
                try:
                    _ = self.batch(alpha)
                except Killed:
                    pass
                else:
                    self.fail(self.last_batch_output)
            self.assertEqual(saved, ["L1"])
            self.assertEqual(self.origin_tip("production"), self.start)
            self.assertEqual(self.entries(), set())
            result = self.batch(alpha)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        (member,) = self.group().members
        keys = self.entries()
        self.assertEqual(len(keys), 2)
        for item in ("L1", "L2"):
            self.assertTrue(change_review.entry_added(keys, item, member.completion_receipt), keys)
        self.assertEqual(len(member.entry_receipts), 2)

    def test_resend_with_changed_invocation_or_policy_runs_the_gate(self) -> None:
        for change_policy in (False, True):
            with self.subTest(change_policy=change_policy):
                if change_policy:
                    shutil.rmtree(self.root)
                    self.setUp()
                alpha = self.row("alpha", 1)
                scratch = self.state
                with self.gate(lambda _: self.red()):
                    with patch.object(merge_checkpoint, "publish_checkpoint", side_effect=Killed), self.assertRaises(Killed):
                        _ = self.batch(alpha)
                    self.assertEqual(len(self.gates), 1)
                    self.assertEqual(self.origin_tip("production"), self.start)
                    if change_policy:
                        self.production_doc(merge_tests_line="- **Merge tests:** `checkpoint-test`", change_review=self.review)
                    else:
                        scratch = self.root / "other-scratch"
                        scratch.mkdir()
                    result = self.batch(alpha, scratch=scratch)
                self.assertEqual(result.returncode, 0, self.last_batch_output)
                self.assertTrue(any("alpha" in call.present for call in self.gates[1:]), self.last_batch_output)
                if change_policy:
                    self.assertEqual(self.gates[-1].command, ("checkpoint-test",))

    def test_resume_files_saved_retry_before_integrating_conflicting_main(self) -> None:
        path = "src/integration-conflict.txt"
        _ = self._advance_production(path)
        alpha = self.row("alpha", 1)
        self.production_doc(merge_tests_line="- **Merge tests:** `verify.sh test p`", change_review=self.review)
        save = merge_checkpoint._save_group_failure_receipts  # pyright: ignore[reportPrivateUsage]

        def interrupt(batch: merge_checkpoint._GroupBatch, group: merge_group_record.GroupRecord,  # pyright: ignore[reportPrivateUsage]
                      *, final: bool = False) -> merge_group_record.GroupRecord:
            if group.missing_failure_items:
                raise Killed()
            return save(batch, group, final=final)

        retry = group_tests.GROUP_Y
        with self.gate(lambda _: (0, f"killed for memory: {retry}; retrying once\n")):
            with patch.object(merge_checkpoint, "_save_group_failure_receipts", side_effect=interrupt), self.assertRaises(Killed):
                _ = self.batch(alpha)
            interrupted = self.group()
            self.assertEqual({key.name for key in interrupted.missing_failure_items}, {retry})
            self.assertEqual(self.blocking_items(), ())
            main = self.push_main_change(path, "Conflicting main change.\n")
            result = self.batch(alpha)
        self.assertNotEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual({item.key.name for item in self.group().failure_items}, {retry})
        (filed,) = self.blocking_items()
        self.assertIn(retry, filed.item.title)
        self.assertEqual(self.origin_tip(), main)

    def test_changed_inputs_file_a_partial_red_before_restarting(self) -> None:
        alpha = self.row("alpha", 1)
        gate_command = group_tests.GROUP_GATE
        self.production_doc(merge_tests_line=f"- **Merge tests:** `{gate_command}` and `checkpoint-test`",
                            change_review=self.review)

        def partial(call: group_tests.GroupGateCall) -> tuple[int, str]:
            if checkpoint_gate.runs_gate(call.command):
                return self.red(group_tests.GROUP_X)
            raise OSError("Fixture runner is unavailable")

        def stop_before_plan(group: merge_group_record.GroupRecord, result: merge_bisect.GateResult,
                             *, subset_run_limit: int) -> merge_bisect.Plan:
            del subset_run_limit
            gate = group.progress
            assert isinstance(gate, merge_group_record.Gating)
            evidence = merge_group_record.Evidence(gate.subset_id, gate.run.base_commit, gate.run.purpose, result)
            _ = group.update(evidence=(evidence,))
            raise Killed()

        with (self.gate(partial),
              patch.object(merge_group_record.GroupRecord, "start_plan", autospec=True, side_effect=stop_before_plan),
              self.assertRaises(Killed)):
            _ = self.batch(alpha)
        interrupted = self.group()
        saved, = interrupted.evidence
        self.assertFalse(saved.result.complete)
        self.assertEqual({name for verdict in saved.result.results.values() if isinstance(verdict, merge_bisect.Failed)
                          for name in verdict.names}, {group_tests.GROUP_X})
        self.assertEqual(interrupted.failure_items, ())
        self.production_doc(merge_tests_line=f"- **Merge tests:** `{gate_command}`", change_review=self.review)

        with self.gate(lambda _: self.red()):
            result = self.batch(alpha)

        self.assertEqual(result.returncode, 0, self.last_batch_output)
        receipt, = self.group().failure_items
        self.assertEqual((receipt.key.run_id, receipt.key.name), (saved.subset_id, group_tests.GROUP_X))
        self.assert_group_entries(alpha)

    def test_changed_scratch_keeps_both_attempts_for_the_same_tree_and_command(self) -> None:
        alpha = self.row("alpha", 1)
        scratch = self.root / "other-scratch"
        scratch.mkdir()

        def verdict(_: group_tests.GroupGateCall) -> tuple[int, str]:
            return self.red(group_tests.GROUP_X) if len(self.gates) == 1 else self.red()

        with self.gate(verdict):
            with patch.object(merge_checkpoint, "publish_checkpoint", side_effect=Killed), self.assertRaises(Killed):
                _ = self.batch(alpha)
            target = self.gates[0]
            attempts = [entry for entry in self.group().ledger if entry.tree == target.tree]
            self.assertEqual([entry.attempt for entry in attempts], [1, 2])
            self.assertEqual(self.origin_tip("production"), self.start)
            _ = self.batch(alpha, scratch=scratch)

        calls = [call for call in self.gates if (call.tree, call.command) == (target.tree, target.command)]
        self.assertEqual(len(calls), 2, self.last_batch_output)
        self.assertEqual([entry for entry in self.group().ledger if entry.tree == target.tree], attempts)

    def test_changed_invocation_keeps_the_saved_pass_and_attempts(self) -> None:
        def verdict(call: group_tests.GroupGateCall) -> tuple[int, str]:
            attempts = sum((gate.tree, gate.command) == (call.tree, call.command) for gate in self.gates)
            return self.red(group_tests.GROUP_X) if "alpha" in call.present and attempts != 2 else self.red()

        for option in ("--holds 1", "--trailer 'Fixture: changed'"):
            with self.subTest(option=option):
                changes_commit = option.startswith("--trailer")
                if changes_commit:
                    shutil.rmtree(self.root)
                    self.setUp()
                alpha = self.row("alpha", 1)
                with self.gate(verdict):
                    with patch.object(merge_checkpoint, "publish_checkpoint", side_effect=Killed), self.assertRaises(Killed):
                        _ = self.batch(alpha)
                    saved = self.group()
                    target = self.gates[0]
                    attempts = tuple(entry for entry in saved.ledger if entry.tree == target.tree)
                    self.assertEqual([type(entry.result) for entry in attempts], [merge_bisect.Failed, merge_bisect.Passed])
                    batch = self.root / "changed-invocation.txt"
                    _ = batch.write_text(f"{saved.members[0].line} {option}\n", encoding="utf-8")
                    result = self.invoke(["--production", "example", "--batch", str(batch)])

                # List 2467 rule D: a started group refuses a change to the merge message and runs no gate.
                self.assertEqual(result.returncode != 0, changes_commit, result.stdout + result.stderr)
                self.outcomes(alpha=merge_bisect.Outcome.PENDING if changes_commit else merge_bisect.Outcome.MERGED)
                calls = [call for call in self.gates if (call.tree, call.command) == (target.tree, target.command)]
                self.assertEqual(len(calls), 2)
                plan = self.group().plan
                assert plan is not None
                self.assertEqual([entry.result for entry in plan.ledger if entry.tree == target.tree],
                                 [entry.result for entry in attempts])

    def test_rewound_merge_branch_runs_gate_without_removed_history(self) -> None:
        path = "src/rewound.txt"
        self.extra_markers.add(path)
        removed = self._advance_production(path)
        alpha = self.row("alpha", 1)
        with self.gate(lambda _: self.red()):
            with patch.object(merge_checkpoint, "push_git", side_effect=Killed), self.assertRaises(Killed):
                _ = self.batch(alpha)
            self.assertEqual(self.gates[-1].present, {"alpha", path})
            _ = self.git("push", "--force", "origin", f"{self.start}:production")
            before = len(self.gates)
            result = self.batch(alpha)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertTrue(any(call.present == frozenset({"alpha"}) for call in self.gates[before:]), self.last_batch_output)
        self.assertNotEqual(self.git("merge-base", removed, self.origin_tip("production")), removed)
        self.assert_group_entries(alpha)

    def test_return_rechecks_a_failure_that_new_main_fixes(self) -> None:
        alpha = self.row("alpha", 1)
        fixed = "src/fix-on-main.txt"
        self.extra_markers.add(fixed)
        fetch = merge_checkpoint.fetch_gate_base
        moved: list[str] = []

        def move_before_return(production: ProductionDocument, step: str) -> str:
            if step == "return" and not moved:
                moved.append(self.push_main_change(fixed, "Repair the failing test.\n"))
            return fetch(production, step)

        def gate(call: group_tests.GroupGateCall) -> tuple[int, str]:
            return self.red(group_tests.GROUP_X) if "alpha" in call.present and fixed not in call.present else self.red()

        with self.gate(gate), patch.object(merge_checkpoint, "fetch_gate_base", side_effect=move_before_return):
            result = self.batch(alpha)
        self.assertEqual(len(moved), 1, self.last_batch_output)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertTrue(any(call.present == frozenset({"alpha", fixed}) for call in self.gates))
        self.assertEqual(self.group().returns, ())
        self.outcomes(alpha=merge_bisect.Outcome.MERGED)

    def test_main_cannot_move_between_the_return_fetch_and_receipt(self) -> None:
        alpha = self.row("alpha", 1)
        self.queue_rows(alpha)
        fixed = "src/fix-on-main.txt"
        self.extra_markers.add(fixed)
        fetch = merge_checkpoint.fetch_gate_base
        published: list[bool] = []

        def publish_repair(checkout: Path) -> bool:
            path = main_push_lock.common_directory(checkout) / "main-push.lock"
            with path.open("a") as publisher:
                try:
                    fcntl.flock(publisher, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return False
                _ = self.push_main_change(fixed, "Repair the failing test.\n")
                return True

        def try_to_publish_after_fetch(production: ProductionDocument, step: str) -> str:
            tip = fetch(production, step)
            if step == "return":
                published.append(publish_repair(production.checkout))
            return tip

        def gate(call: group_tests.GroupGateCall) -> tuple[int, str]:
            return self.red(group_tests.GROUP_X) if "alpha" in call.present and fixed not in call.present else self.red()

        with self.gate(gate), patch.object(merge_checkpoint, "fetch_gate_base", side_effect=try_to_publish_after_fetch):
            result = self.batch(alpha)

        self.assertEqual(published, [False], self.last_batch_output)
        self.assertEqual(self.origin_tip(), self.start)
        self.assertIn(f"Decided on pinned main {self.start}.", result.stdout)
        self.outcomes(alpha=merge_bisect.Outcome.SENT_BACK)
        returned, = self.group().returns
        self.assertEqual(returned.receipt, alpha.commit)
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertEqual(land_queue.read_items(), [])
        self.assertTrue(publish_repair(self.gate_checkout))
        self.assertNotEqual(self.origin_tip(), self.start)

    def test_group_recovery_keeps_a_held_descendant_without_a_queue_row(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, ancestor=alpha)
        self.queue_rows(alpha, beta)
        gate_state = {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}
        with patch.dict("os.environ", gate_state):
            rows = land_queue.read_items()
        assert not isinstance(rows, land_queue.NoLine)
        descendant = next(row for row in rows if row["commits"] == [beta.commit])
        original = merge_checkpoint._return_group_decisions  # pyright: ignore[reportPrivateUsage]

        def stop_after_return(batch: merge_checkpoint._GroupBatch,  # pyright: ignore[reportPrivateUsage]
                              group: merge_group_record.GroupRecord) -> merge_group_record.GroupRecord:
            with land_queue.edited() as rows:
                rows.clear()
            _ = original(batch, group)
            raise Killed()

        def verdict(call: group_tests.GroupGateCall) -> tuple[int, str]:
            return self.red(group_tests.GROUP_X) if "alpha" in call.present else self.red()

        with self.gate(verdict):
            with (patch.object(merge_checkpoint, "_return_group_decisions", side_effect=stop_after_return),
                  self.assertRaises(Killed)):
                _ = self.batch(alpha, beta)
            saved = self.group()
            result = self._resume_batch()

        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.outcomes(alpha=merge_bisect.Outcome.SENT_BACK, beta=merge_bisect.Outcome.HELD_WITH_ANCESTOR)
        recovered = self.group()
        self.assertIsNot(recovered.step, merge_group_record.Step.DONE)
        self.assertEqual(recovered.group_id, saved.group_id)
        self.assertEqual(recovered.evidence, saved.evidence)
        with patch.dict("os.environ", gate_state):
            claim = land_queue.recover_group()
            self.assertIsNotNone(claim)
            assert claim is not None
            self.assertEqual(claim.group_id, saved.group_id)
            with land_queue.edited() as rows:
                rows.append(descendant)
        with self.gate(verdict):
            result = self._resume_batch()
        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.assertIs(self.group().step, merge_group_record.Step.DONE)
        with patch.dict("os.environ", gate_state):
            rows = land_queue.read_items()
        assert not isinstance(rows, land_queue.NoLine)
        descendant, = rows
        self.assertEqual(descendant.get("held_on"), [f"ancestor:{alpha.commit}"])

    def test_descendant_does_not_stay_held_after_its_ancestor_merges(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, ancestor=alpha)
        self.queue_rows(alpha, beta)
        fixed = "src/fix-ancestor.txt"
        self.extra_markers.add(fixed)
        blocker = f"ancestor:{alpha.commit}"

        def stop_after_descendant_hold(_batch: merge_checkpoint._GroupBatch,  # pyright: ignore[reportPrivateUsage]
                                       group: merge_group_record.GroupRecord) -> merge_group_record.GroupRecord:
            plan = group.plan
            assert plan is not None
            decision, = (row for row in merge_bisect.results(plan).rows if plan.row_commits[row.row] == beta.commit)
            self.assertIs(decision.outcome, merge_bisect.Outcome.HELD_WITH_ANCESTOR)
            descendant, = (member.row for member in group.members if member.row.commit == beta.commit)
            land_queue._add_holds(("beta 2",), (blocker,))  # pyright: ignore[reportPrivateUsage]
            _ = group.set_outcome(descendant, decision.outcome)
            raise Killed()

        def verdict(call: group_tests.GroupGateCall) -> tuple[int, str]:
            return self.red(group_tests.GROUP_X) if "alpha" in call.present and fixed not in call.present else self.red()

        with self.gate(verdict):
            with (patch.object(merge_checkpoint, "_return_group_decisions", side_effect=stop_after_descendant_hold),
                  self.assertRaises(Killed)):
                _ = self.batch(beta, alpha)
            self.outcomes(alpha=merge_bisect.Outcome.PENDING, beta=merge_bisect.Outcome.HELD_WITH_ANCESTOR)
            self.assertEqual(self.group().returns, ())
            _ = self.push_main_change(fixed, "Repair the ancestor's failing test.\n")
            result = self._resume_batch()

        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.MERGED)
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            queue = land_queue.read_items()
        assert not isinstance(queue, land_queue.NoLine)
        self.assertFalse(any(blocker in row.get("held_on", []) for row in queue))

    def test_a_row_on_main_completes_with_a_record_and_an_entry_for_each_saved_item(self) -> None:
        alpha = self.row("alpha", 1)
        with self.gate(lambda _: self.red()):
            with patch.object(merge_checkpoint, "_run_group_gate", side_effect=Killed), self.assertRaises(Killed):
                _ = self.batch(alpha)
            _ = self.git("push", "origin", f"{alpha.commit}:main", cwd=self.other)
            _ = self.push_main_change("src/main.txt", "New main.\n")
            result = self.batch(alpha)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        member, = self.group().members
        self.assertIs(member.outcome, merge_bisect.Outcome.MERGED)
        receipt, = member.entry_receipts
        item, merge = receipt.split()
        self.assertEqual(item, "L1")
        self.assertTrue(change_review.entry_added(self.entries(), "L1", merge), self.entries())

    def test_a_started_group_refuses_a_changed_list_item_and_keeps_its_items(self) -> None:
        beta = self.row("beta", 1, names_item=False)
        fixture_list_items(self.env, 2)
        with self.gate(lambda _: self.red()):
            with patch.object(merge_checkpoint, "_run_group_gate", side_effect=Killed), self.assertRaises(Killed):
                _ = self.batch(beta)
            original = self.group()
            result = self.batch(beta._replace(item="L2"))
        self.assertNotEqual(result.returncode, 0, self.last_batch_output)
        self.assertIn(f"Group {original.group_id} has started", self.last_batch_output)
        self.assertIn("the merge run scan adds the change of each of its commits", self.last_batch_output)
        self.assertNotIn("merge_records.py record", self.last_batch_output)
        self.assertEqual(self.group(), original)
        self.assertFalse(self.gates)

    def test_a_started_group_refuses_a_changed_row_in_a_reordered_or_partial_resend(self) -> None:
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2, names_item=False)
        fixture_list_items(self.env, 3)
        with self.gate(lambda _: self.red()):
            with patch.object(merge_checkpoint, "_run_group_gate", side_effect=Killed), self.assertRaises(Killed):
                _ = self.batch(alpha, beta)
            original = self.group()
            for rows in ((beta._replace(item="L3"), alpha), (beta._replace(item="L3"),)):
                with self.subTest(rows=[row.unit for row in rows]):
                    result = self.batch(*rows)
                    self.assertNotEqual(result.returncode, 0, self.last_batch_output)
                    self.assertIn(f"Group {original.group_id} has started", self.last_batch_output)
                    self.assertEqual(self.group(), original)
        self.assertFalse(self.gates)

    def test_a_group_that_has_not_started_resolves_a_changed_list_item(self) -> None:
        beta = self.row("beta", 1, names_item=False)
        fixture_list_items(self.env, 2)
        with self.gate(lambda _: self.red()):
            with patch.object(merge_checkpoint, "_start_group", side_effect=Killed), self.assertRaises(Killed):
                _ = self.batch(beta)
            self.assertIs(self.group().step, merge_group_record.Step.CLAIMED)
            result = self.batch(beta._replace(item="L2"))
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        member, = self.group().members
        self.assertEqual(member.items, ("L2",))
        self.assertTrue(change_review.entry_added(self.entries(), "L2", member.completion_receipt), self.entries())

    def test_return_removes_its_request_and_keeps_legacy_queue_entries(self) -> None:
        beta = self.row("beta", 1)
        delta = self.row("delta", 2)
        batch = self.root / "queued-batch.txt"
        contents = f"beta 2 {beta.commit}\ndelta 2 {delta.commit}\n"
        _ = batch.write_text(contents, encoding="utf-8")
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            land_queue.add("direct batch", batch="", commits=[beta.commit[:12], delta.commit], first=False, before=None)
            land_queue.add("queued batch", batch=str(batch), commits=[], first=False, before=None)
            with land_queue.edited() as items:
                items[-1].update(destination="example", branch="production")
        with self.gate(self._verdict):
            result = self.batch(beta)
        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.outcomes(beta=merge_bisect.Outcome.SENT_BACK)
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            queue = land_queue.read_items()
        assert not isinstance(queue, land_queue.NoLine)
        direct, stored = queue
        self.assertEqual((direct["label"], direct["commits"]), ("direct batch", [beta.commit[:12], delta.commit]))
        self.assertEqual((stored["label"], stored["batch"]), ("queued batch", str(batch)))
        self.assertEqual(batch.read_text(encoding="utf-8"), contents)

    def test_return_recovery_keeps_the_same_commit_for_another_destination(self) -> None:
        beta = self.row("beta", 1)
        self.queue_rows(beta)
        gate_state = {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}
        # Rows for another target, saved before List 2467 one source checked the target at add.
        with (patch.dict("os.environ", gate_state),
              patch.object(merge_checkpoint, "validate_queued_checkpoint", return_value=())):
            original = land_queue.read_items()
            assert not isinstance(original, land_queue.NoLine)
            row, = original
            invocation = row.get("invocation", "")
            land_queue.add("other destination", invocation=invocation, destination="other", branch="production",
                           policy="all")
            land_queue.add("other branch", invocation=invocation, destination="example", branch="other", policy="all")
        save = merge_group_record.GroupRecord.update

        def stop_after_receipt(group: merge_group_record.GroupRecord,
                               **changes: Unpack[merge_group_record._Update],  # pyright: ignore[reportPrivateUsage]
                               ) -> merge_group_record.GroupRecord:
            saved = save(group, **changes)
            if any(entry.receipt for entry in changes.get("returns", ())):
                raise Killed()
            return saved

        with self.gate(self._verdict):
            with patch.object(merge_group_record.GroupRecord, "update", new=stop_after_receipt), self.assertRaises(Killed):
                _ = self.batch(beta)
            saved = self.group()
            self.assertEqual(saved.returns[0].receipt, beta.commit)
            result = self._resume_batch()
        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.outcomes(beta=merge_bisect.Outcome.SENT_BACK)
        with patch.dict("os.environ", gate_state):
            queue = land_queue.read_items()
        assert not isinstance(queue, land_queue.NoLine)
        self.assertEqual([(row["label"], row["commits"]) for row in queue],
                         [("other destination", [beta.commit]), ("other branch", [beta.commit])])

    def test_return_preserves_a_queued_row_with_a_branch_revision(self) -> None:
        beta = self.row("beta", 1)
        delta = self.row("delta", 2)
        revision = "delta-branch^{commit}"
        self.assertEqual(self.git("rev-parse", revision), delta.commit)
        kept = f"--started {shlex.quote(STARTED)} delta 2 {revision} --list-item {delta.item}\n"
        batch = self.root / "queued-batch.txt"
        _ = batch.write_text(f"beta 2 {beta.commit}\n{kept}", encoding="utf-8")
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            land_queue.add("queued batch", batch=str(batch), commits=[], first=False, before=None)
            with land_queue.edited() as items:
                items[-1].update(destination="example", branch="production")
        contents = f"--started {shlex.quote(STARTED)} beta 2 {beta.commit}\n{kept}"
        _ = batch.write_text(contents, encoding="utf-8")

        with self.gate(self._verdict):
            result = self.batch(beta)

        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.outcomes(beta=merge_bisect.Outcome.SENT_BACK)
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            queue = land_queue.read_items()
        assert not isinstance(queue, land_queue.NoLine)
        self.assertEqual(len(queue), 1, queue)
        stored, = queue
        self.assertEqual(stored["label"], "queued batch")
        self.assertEqual(Path(stored["batch"]).read_text(encoding="utf-8"), contents)

    def test_group_resumes_each_publication_step_before_and_after_its_effect(self) -> None:
        steps: tuple[tuple[object, str, Callable[..., object]], ...] = (
            (change_review, "add_changes", change_review.add_changes),
            (merge_checkpoint, "push_git", merge_checkpoint.push_git),
            (merge_checkpoint, "promote_local_checkout", merge_checkpoint.promote_local_checkout),
            (merge_checkpoint, "finish_checkpoint", merge_checkpoint.finish_checkpoint),
        )
        for index, (module, name, action) in enumerate(steps):
            for after in (False, True):
                with self.subTest(action=name, after=after):
                    if index or after:
                        shutil.rmtree(self.root)
                        self.setUp()
                    rows = self._three_rows()
                    with self.gate(self._verdict):
                        with patch.object(module, name, side_effect=self._stop_at(action, after=after)), self.assertRaises(Killed):
                            _ = self.batch(*rows)
                        interrupted = self.group()
                        entries = self.entries()
                        production_tip = self.origin_tip("production")
                        main_tip = self.origin_tip()
                        result = self._resume_batch()
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertEqual(self.group().group_id, interrupted.group_id)
                    recovered_entries = self.entries()
                    self.assertTrue(entries <= recovered_entries, (entries, recovered_entries, self.last_batch_output))
                    for tip in (production_tip, main_tip):
                        self.assertEqual(self.git("merge-base", tip, self.origin_tip()), tip)
                    self._check_completed(rows)

    def test_recovery_sends_a_return_notice_after_a_stop_before_the_print(self) -> None:
        beta = self.row("beta", 1)
        self.queue_rows(beta)
        old_print = builtins.print
        prefix = f"send beta: phase 2 ({beta.commit[:12]}). List item {beta.item}."

        def stop_before_notice(*words: object, sep: str | None = " ", end: str | None = "\n",
                               file: TextIO | None = None, flush: bool = False) -> None:
            if words and isinstance(words[0], str) and words[0].startswith(prefix):
                raise Killed()
            old_print(*words, sep=sep, end=end, file=file, flush=flush)

        with self.gate(self._verdict):
            with patch.object(builtins, "print", side_effect=stop_before_notice), self.assertRaises(Killed):
                _ = self.batch(beta)
            interrupted = self.group()
            self.assertIs(interrupted.step, merge_group_record.Step.RETURNING)
            with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
                queued = land_queue.read_items()
            assert not isinstance(queued, land_queue.NoLine)
            self.assertEqual([row["commits"] for row in queued], [[beta.commit]])
            result = self.batch(beta)

        self.assertEqual(result.returncode, 1, self.last_batch_output)
        self.assertIn(f"{prefix} Red tests {group_tests.GROUP_X}.", result.stdout)
        self.assertEqual(self.group().group_id, interrupted.group_id)
        self.outcomes(beta=merge_bisect.Outcome.SENT_BACK)
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertEqual(land_queue.read_items(), [])

    def test_recovery_cancels_the_return_if_main_contains_the_checkpoint(self) -> None:
        beta = self.row("beta", 1)
        self.queue_rows(beta)
        prefix = f"send beta: phase 2 ({beta.commit[:12]}). List item {beta.item}."
        old_print = builtins.print

        def stop_before_notice(*words: object, sep: str | None = " ", end: str | None = "\n",
                               file: TextIO | None = None, flush: bool = False) -> None:
            if words and isinstance(words[0], str) and words[0].startswith(prefix):
                raise Killed()
            old_print(*words, sep=sep, end=end, file=file, flush=flush)

        with self.gate(self._verdict):
            with patch.object(builtins, "print", side_effect=stop_before_notice), self.assertRaises(Killed):
                _ = self.batch(beta)
            interrupted = self.group()
            self.assertIs(interrupted.step, merge_group_record.Step.RETURNING)
            intent, = interrupted.returns
            self.assertEqual(intent.receipt, "")
            _ = self.git("push", "origin", f"{beta.commit}:main")
            result = self.batch(beta)

        self.assertNotIn(prefix, result.stdout)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        recovered = self.group()
        self.assertEqual(recovered.returns, ())
        member, = recovered.members
        self.assertIs(member.outcome, merge_bisect.Outcome.MERGED)
        self.assertEqual(member.entry_receipts, (f"{beta.item} {beta.commit}",))
        self.assertEqual(self.origin_tip("production"), self.start)
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertTrue(land_runs.last_results()[beta.commit]["landed"])
            self.assertEqual(land_queue.read_items(), [])

    def test_recovery_retests_a_saved_return_after_main_repairs_the_failure(self) -> None:
        beta = self.row("beta", 1)
        self.queue_rows(beta)
        repair = "src/main-repair.txt"
        self.extra_markers.add(repair)

        def gate(call: group_tests.GroupGateCall) -> tuple[int, str]:
            return self._verdict(call) if repair not in call.present else self.red()

        with self.gate(gate):
            with patch.object(merge_checkpoint, "_group_land_receipt", side_effect=Killed), self.assertRaises(Killed):
                _ = self.batch(beta)
            saved = self.group()
            self.assertIs(saved.step, merge_group_record.Step.RETURNING)
            self.assertFalse(saved.returns[0].receipt)
            new_main = self.push_main_change(repair, "Repair the test.\n")
            previous_calls = len(self.gates)
            result = self.batch(beta)

        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertIn(frozenset({"beta", repair}), [call.present for call in self.gates[previous_calls:]])
        recovered = self.group()
        self.assertEqual(recovered.group_id, saved.group_id)
        self.assertEqual(recovered.pinned.main_commit, new_main)
        self.assertEqual(recovered.ledger[:len(saved.ledger)], saved.ledger)
        self.assertEqual(recovered.returns, ())
        self.outcomes(beta=merge_bisect.Outcome.MERGED)

    def test_recovery_tests_new_main_without_the_saved_validation_tip(self) -> None:
        alpha, beta = self.row("alpha", 1), self.row("beta", 2)
        self.push = "validate_and_push"
        self.production_doc(merge_tests_line=f"- **Merge tests:** `{group_tests.GROUP_GATE}`", change_review=self.review)
        formatted, moved = "src/formatted.txt", "src/new-main.txt"
        self.extra_markers.update((formatted, moved))
        self.executable(self.bin / "validate_and_push.sh", STUB + '''
import subprocess

changed = Path("src/formatted.txt")
changed.write_text("Formatted.\\n")
subprocess.run(["git", "add", str(changed)], check=True, timeout=TEST_HANG_GUARD_SECS)
subprocess.run(["git", "commit", "-m", "Format the part"], check=True, timeout=TEST_HANG_GUARD_SECS)
''')
        run_gate = merge_checkpoint._run_group_gate  # pyright: ignore[reportPrivateUsage]
        validation_tips: list[str] = []

        def stop_before_the_validation_gate(batch: merge_checkpoint._GroupBatch,  # pyright: ignore[reportPrivateUsage]
                                            group: merge_group_record.GroupRecord) -> merge_group_record.GroupRecord:
            refs = self.git("for-each-ref", "--format=%(refname) %(objectname)",
                            f"refs/checkpoint-groups/{group.group_id}", cwd=self.gate_checkout)
            for line in refs.splitlines():
                ref, tip = line.split()
                if "validation" in ref:
                    validation_tips.append(tip)
                    raise Killed()
            return run_gate(batch, group)

        def gate(call: group_tests.GroupGateCall) -> tuple[int, str]:
            if moved in call.present:
                return self.red(group_tests.GROUP_MAIN)
            return self._verdict(call)

        with self.gate(gate):
            with patch.object(merge_checkpoint, "_run_group_gate", side_effect=stop_before_the_validation_gate):
                with self.assertRaises(Killed):
                    _ = self.batch(alpha, beta)
            interrupted = self.group()
            self.assertIs(interrupted.step, merge_group_record.Step.GATING)
            (validation_tip,) = validation_tips
            new_main = self.push_main_change(moved, "Advance main.\n")
            previous_calls = len(self.gates)
            _ = self._resume_batch()

        recovered = self.group()
        self.assertEqual(recovered.group_id, interrupted.group_id)
        new_gate = self.gates[previous_calls]
        self.assertEqual((new_gate.commit, new_gate.present), (new_main, frozenset({moved})))
        self.assertNotIn(validation_tip, {call.commit for call in self.gates[previous_calls:]})
        validation_refs = self.git("for-each-ref", "--format=%(objectname)",
                                   f"refs/checkpoint-groups/{recovered.group_id}/validation", cwd=self.gate_checkout)
        self.assertNotIn(validation_tip, validation_refs.splitlines())
        self.assertEqual(recovered.evidence[-1].purpose, merge_bisect.Purpose.MAIN)
        self.assertEqual(recovered.evidence[-1].commit, new_main)
        self.assertEqual(self.origin_tip("production"), self.start)

    def test_pending_checkpoint_resumes_the_live_group_and_ledger(self) -> None:
        alpha, beta = self.row("alpha", 1), self.row("beta", 2)
        queued = self.root / "queued-batch.txt"
        contents = f"alpha 2 {alpha.commit}\nbeta 2 {beta.commit}\n"
        _ = queued.write_text(contents, encoding="utf-8")
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            land_queue.add("queued batch", batch=str(queued), commits=[], first=False, before=None)
            with land_queue.edited() as items:
                items[-1].update(destination="example", branch="production")
        save_outcome = merge_group_record.GroupRecord.set_outcome

        def stop_after_the_first_return(group: merge_group_record.GroupRecord, row: land_queue.BatchCommit,
                                        outcome: merge_bisect.Outcome,
                                        **changes: Unpack[merge_group_record._MemberUpdate],  # pyright: ignore[reportPrivateUsage]
                                        ) -> merge_group_record.GroupRecord:
            updated = save_outcome(group, row, outcome, **changes)
            if row.commit == alpha.commit and outcome is merge_bisect.Outcome.SENT_BACK:
                raise Killed()
            return updated

        def gate(call: group_tests.GroupGateCall) -> tuple[int, str]:
            names = {"alpha": group_tests.GROUP_X, "beta": group_tests.GROUP_Y}
            return self.red(*(names[row] for row in sorted(call.present)))

        with self.gate(gate):
            with patch.object(merge_group_record.GroupRecord, "set_outcome", new=stop_after_the_first_return):
                with self.assertRaises(Killed):
                    _ = self.batch(alpha, beta)
            interrupted = self.group()
            self.assertIs(interrupted.members[0].outcome, merge_bisect.Outcome.SENT_BACK)
            self.assertIs(interrupted.members[1].outcome, merge_bisect.Outcome.PENDING)
            self.assertIsNone(interrupted.hold)
            with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
                rows = land_queue.read_items()
            assert not isinstance(rows, land_queue.NoLine)
            row, approved = rows
            self.assertEqual(row["label"], "queued batch")
            self.assertEqual(approved["commits"], [beta.commit])
            self.assertEqual(approved.get("claimed_by"), interrupted.group_id)
            self.assertEqual(Path(row["batch"]).read_text(encoding="utf-8"), contents)
            previous_calls = len(self.gates)
            result = self._resume_batch(beta)

        self.assertEqual(result.returncode, 1, self.last_batch_output)
        recovered = self.group()
        self.assertEqual(recovered.group_id, interrupted.group_id)
        # The resume keeps the ledger and does not test alpha again. Plain halving tests beta alone after alpha.
        self.assertEqual(recovered.ledger[:len(interrupted.ledger)], interrupted.ledger)
        self.assertTrue(all(call.present == frozenset({"beta"}) for call in self.gates[previous_calls:]), self.gates[previous_calls:])
        self.outcomes(alpha=merge_bisect.Outcome.SENT_BACK, beta=merge_bisect.Outcome.SENT_BACK)
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertEqual(land_queue.read_items(), [row])

    def test_group_resumes_between_two_parts_without_republishing_the_first(self) -> None:
        rows = self._three_rows()
        first_tip: list[str] = []

        def stop_between_parts(call: group_tests.GroupGateCall) -> tuple[int, str]:
            if call.main != self.start and "delta" in call.present:
                first_tip.append(call.main)
                self.assertEqual(call.promoted, call.main)
                raise Killed()
            return self._verdict(call)

        with self.gate(stop_between_parts), self.assertRaises(Killed):
            _ = self.batch(*rows)
        (published,) = first_tip
        one_entry, = self.entries()
        self.assertEqual(one_entry[0], rows[0].item)
        interrupted = self.group()
        with self.gate(self._verdict):
            result = self._resume_batch()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        group = self.group()
        self.assertEqual(group.group_id, interrupted.group_id)
        self.assertEqual(group.members[0].published_tip, published)
        self._check_completed(rows)

    def test_group_completes_after_the_push_succeeds_and_promotion_fails(self) -> None:
        rows = self._three_rows()
        problem = checkpoint_gate.Stop("promote", "failed", "Fixture promotion failed.", "Retry the promotion.")
        with self.gate(self._verdict):
            with patch.object(merge_checkpoint, "promote_local_checkout", side_effect=problem):
                stopped = self.batch(*rows)
            self.assertNotEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
            published = self.origin_tip("production")
            self.assertNotEqual(published, self.start)
            self.assertEqual(self.origin_tip(), self.start)
            recorded = self.group()
            result = self._resume_batch()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.group().group_id, recorded.group_id)
        self.assertEqual(self.group().members[0].published_tip, published)
        self.assertEqual(sum(call.commit == published for call in self.gates), 1)
        self._check_completed(rows)

    def test_foreign_merge_tip_makes_the_part_run_again(self) -> None:
        rows = self._three_rows()
        with self.gate(self._verdict):
            with patch.object(merge_checkpoint, "push_git", side_effect=Killed), self.assertRaises(Killed):
                _ = self.batch(*rows)
            interrupted = self.group()
            self.assertIs(interrupted.step, merge_group_record.Step.PUSHING)
            initial_tree = self.git("rev-parse", f"{interrupted.tip}^{{tree}}")
            foreign = self.root / "foreign"
            _ = self.git("worktree", "add", "--detach", str(foreign), self.start)
            path = "src/foreign.txt"
            self.write(foreign, path, "Independent change.\n")
            _ = self.git("add", "--", path, cwd=foreign)
            _ = self.git("commit", "-m", "Move the merge branch", cwd=foreign)
            tip = self.git("rev-parse", "HEAD", cwd=foreign)
            _ = self.git("push", "origin", "HEAD:production", cwd=foreign)
            self.extra_markers.add(path)
            previous_calls = len(self.gates)
            result = self.batch(*rows)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.group().group_id, interrupted.group_id)
        self.assertEqual(self.git("merge-base", tip, self.origin_tip()), tip)
        self.assertTrue(any(call.tree != initial_tree and {"alpha", path} <= call.present
                            for call in self.gates[previous_calls:]))
        self._check_completed(rows)


if __name__ == "__main__":
    _ = unittest.main()
