"""A killed checkpoint resumes unfinished work using its own merge evidence."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import cast, final
from unittest.mock import patch
import json
import subprocess
import sys
import unittest

from scripts.production import change_review, checkpoint_gate, merge_checkpoint, staff, unit_lookup
from scripts.production.checkpoint_run_test_support import (
    CheckpointRerunFixture, Killed, setUpModule as setUpModule,
)
from scripts.production.staff_test_support import isolated_staff_file


@final
class CheckpointRerunTests(CheckpointRerunFixture):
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

        def unreadable_staff() -> AbstractContextManager[object]:
            error = staff.StaffUnreadable("invalid staff JSON")
            return patch.object(change_review, "publication_changes", side_effect=error)

        with self.review_publisher(unreadable_staff):
            result = self.run_checkpoint(checkpoint).process
        # A list that was not written fails the run, so the merge cannot finish without its entries (astra P1-1).
        self.assertIn("invalid staff JSON", result.stdout)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("change review: failed", result.stdout)
        self.assertIn("retry after the repair", result.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), merge)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), merge)
        self.assert_entries_added(review, merge)

    def test_a_scan_fetch_failure_fails_the_merge_run(self) -> None:
        # astra round 3 P1-1 (List 2467 rule 1): a scan that cannot fetch main adds no entry, so the run fails.
        _, checkpoint = self.review_checkpoint("A change | Open it | Result")

        def refuse_fetch() -> AbstractContextManager[object]:
            real = cast(Callable[..., object], subprocess.run)

            def run(command: list[str], *args: object, **options: object) -> object:
                if list(command)[-3:] == ["fetch", "origin", "main"]:
                    return subprocess.CompletedProcess(command, 1, "", "fetch refused")
                return real(command, *args, **options)

            return patch.object(subprocess, "run", side_effect=run)

        with self.review_publisher(refuse_fetch):
            result = self.run_checkpoint(checkpoint).process
        self.assertIn("git fetch origin main failed; retry after the repair", result.stdout)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_list_write_failure_fails_the_merge_run(self) -> None:
        # astra round 2 P1-1 (List 2467): the publisher exit status carries a list that was not written.
        _, checkpoint = self.review_checkpoint("A change | Open it | Result")

        def disk_full() -> AbstractContextManager[object]:
            failed = change_review.ReviewListWriteFailed(Path(sys.argv[3]), [], OSError("disk full"))
            return patch.object(change_review, "list_ready_rows", side_effect=failed)

        with self.review_publisher(disk_full):
            result = self.run_checkpoint(checkpoint).process
        self.assertIn("not written: disk full", result.stdout)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("publication exited 1", result.stdout + result.stderr)

    def test_handoff_reports_the_review_list_when_publication_fails(self) -> None:
        review, checkpoint = self.review_checkpoint("A change | Open it | Result")
        _ = self.child_production()
        failure = checkpoint_gate.Stop("change review", "failed", f"{review}: publication exited 1",
                                       merge_checkpoint.PUBLICATION_RETRY)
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

    def test_handoff_killed_after_push_retries_promotion_before_acknowledgment(self) -> None:
        self.assert_handoff_promotion_recovered(False)

    def test_handoff_failed_promotion_retries_before_acknowledgment(self) -> None:
        self.assert_handoff_promotion_recovered(True)


if __name__ == "__main__":
    _ = unittest.main()
