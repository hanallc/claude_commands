"""Land ordered checkpoint batches against private Git repositories."""
from __future__ import annotations

from typing import final
import unittest

from scripts.production.change_review_test_support import fixture_list_items
from scripts.production.checkpoint_run_test_support import MergeGroupBatchFixture, setUpModule as setUpModule


@final
class MergeGroupBatchTests(MergeGroupBatchFixture):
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

    def test_a_merge_commit_of_main_gives_no_entry(self) -> None:
        # List 6262: the row joined main, and the merge commit names L3, an item that main already has.
        fixture_list_items(self.env, 1, 3)
        main = self.push_main_change("docs/main-part.md", "Main part\n")
        _ = self.git("fetch", "origin", "refs/heads/main", cwd=self.unit)
        _ = self.git("merge", "--no-ff", main, "-m",
                     "Merge main\n\nChange-Review-Item: L3\nChange-Review: none — a merge of main",
                     cwd=self.unit, fixture_trailer=False)
        alpha = self.row("alpha", 1)
        with self.gate(lambda _: self.red()):
            result = self.batch(alpha)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual(sorted(item for item, _ in self.entries()), ["L1"], self.last_batch_output)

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
