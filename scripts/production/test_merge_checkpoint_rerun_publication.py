"""A killed checkpoint resumes unfinished work using its own merge evidence."""
from __future__ import annotations

from collections.abc import Callable
from typing import final
from unittest.mock import patch
import unittest

from scripts.production import change_review, merge_checkpoint
from scripts.production.checkpoint_run_test_support import (
    Killed, MergeGroupRerunFixture, setUpModule as setUpModule,
)


@final
class MergeGroupRerunTests(MergeGroupRerunFixture):
    def test_group_resumes_each_publication_step_before_and_after_its_effect(self) -> None:
        steps: tuple[tuple[object, str, Callable[..., object]], ...] = (
            (change_review, "add_changes", change_review.add_changes),
            (merge_checkpoint, "push_git", merge_checkpoint.push_git),
            (merge_checkpoint, "promote_local_checkout", merge_checkpoint.promote_local_checkout),
            (merge_checkpoint, "finish_checkpoint", merge_checkpoint.finish_checkpoint),
        )
        rows = self._three_rows()
        snapshot = self.save_fixture("three-rows")
        environment = self.env.copy()
        for module, name, action in steps:
            for after in (False, True):
                with self.subTest(action=name, after=after):
                    self.restore_fixture(snapshot)
                    self.env = environment.copy()
                    self.queued_commits.clear()
                    self.gates.clear()
                    self.extra_markers.clear()
                    self.reload_part.reset_mock()
                    self.last_batch_output = ""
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


if __name__ == "__main__":
    _ = unittest.main()
