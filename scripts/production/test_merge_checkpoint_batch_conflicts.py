"""Land ordered checkpoint batches against private Git repositories."""
from __future__ import annotations

from pathlib import Path
from typing import final
from unittest.mock import patch
import os
import unittest

from scripts.production import change_review, land_queue, land_runs, merge_bisect, merge_group_record
from scripts.production.change_review_test_support import fixture_list_items
from scripts.production.checkpoint_run_test_support import (
    GROUP_X, GROUP_Y, GroupGateCall, GroupRow, MergeGroupBatchFixture, setUpModule as setUpModule,
)


@final
class MergeGroupBatchTests(MergeGroupBatchFixture):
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

    def test_failed_entry_add_stops_the_good_rows_before_push(self) -> None:
        # delta is the one green part of the first level and publishes first. Its List write fails, so the group
        # holds before beta is decided (List 2714).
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

    def test_pair_that_only_fails_together_sends_back_the_second(self) -> None:
        # Plain halving merges the first row, then the second row fails on that tip and goes back with the log.
        alpha = self.row("alpha", 1)
        beta = self.row("beta", 2)
        with self.gate(lambda call: self.red(GROUP_X) if {"alpha", "beta"} <= call.present else self.red()):
            _ = self.batch(alpha, beta)
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK)
        self.assert_group_entries(alpha)
        returned, = self.group().returns
        self.assertEqual(returned.row.commit, beta.commit)
        self.assertIn("red tests", returned.detail.lower())
        log = Path(returned.log).read_text(encoding="utf-8")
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

    def test_row_that_needs_a_later_row_merges_after_it(self) -> None:
        # beta is the one green part of the first level and merges at once. alpha then passes on the tip that holds
        # beta, so it merges too (List 2714).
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
        self.assertEqual({entry.item: entry.failures for entry in self.group().returns}, {delta.item: (GROUP_X,)})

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


if __name__ == "__main__":
    _ = unittest.main()
