"""A killed checkpoint resumes unfinished work using its own merge evidence."""
from __future__ import annotations

from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from typing import final
from unittest.mock import patch
import runpy
import signal
import sys
import time
import unittest

from scripts.production import change_review, merge_checkpoint, staff, unit_lookup
from scripts.production.checkpoint_run_test_support import CheckpointRerunFixture, setUpModule as setUpModule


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
class CheckpointRerunTests(CheckpointRerunFixture):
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

    def test_review_rows_recover_after_merge_before_tests(self) -> None:
        self.assert_review_recovered("tests")

    def test_review_rows_recover_after_push_before_recording(self) -> None:
        self.assert_review_recovered("publish_review_after_promotion")


if __name__ == "__main__":
    _ = unittest.main()
