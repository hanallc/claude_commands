"""Tests for the old changes of List 2929."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from scripts.production import change_review, old_changes


def _git(repository: Path, *arguments: str, when: str = "2026-11-20T10:00:00+00:00") -> None:
    environment = {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_NAME": "t",
                   "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    _ = subprocess.run(["git", "-C", str(repository), *arguments], check=True, capture_output=True,
                       env={**os.environ, **environment})


class NamedItemsTest(unittest.TestCase):
    def test_a_message_that_names_one_item_names_it(self) -> None:
        self.assertEqual(old_changes.named_items("fix(list): keep the order (L1035)", ""), {"1035"})
        self.assertEqual(old_changes.named_items("fix: a thing", "This is List 681 work."), {"681"})

    def test_a_backlog_item_number_is_not_a_list_item(self) -> None:
        self.assertEqual(old_changes.named_items("docs: plan", "Backlog item 7 says no."), set())

    def test_a_message_that_names_several_items_keeps_its_trailer_and_subject(self) -> None:
        body = "List 12 and List 13 came before.\n\nChange-Review-Item: L40\n"
        self.assertEqual(old_changes.named_items("fix: List 41 repair", body), {"40", "41"})


class TextTest(unittest.TestCase):
    def test_a_change_review_line_gives_the_change_and_check_words(self) -> None:
        body = "Change-Review: Rows show icons | open the Builds page | each machine shows as its icon | item L7\n"
        self.assertEqual(old_changes._text("7", "fix: icons", body),  # pyright: ignore[reportPrivateUsage]
                         ("Rows show icons", "open the Builds page. You see: each machine shows as its icon", True))

    def test_a_message_with_no_change_review_line_gives_its_subject(self) -> None:
        self.assertEqual(old_changes._text("7", "fix: keep the order (L7)", "words"),  # pyright: ignore[reportPrivateUsage]
                         ("Keep the order", "", False))


class PlainSubjectTest(unittest.TestCase):
    def test_the_prefix_and_item_references_go(self) -> None:
        self.assertEqual(old_changes.plain_subject("fix(notifier): health reports a failed job (List 341)"),
                         "Health reports a failed job")
        self.assertEqual(old_changes.plain_subject("fix(worktrees): L714 — a folder move leaves nothing"),
                         "A folder move leaves nothing")

    def test_an_item_reference_with_a_second_name_goes(self) -> None:
        self.assertEqual(old_changes.plain_subject("test(review-links): L853/I211 Not fixed tests wait"),
                         "Not fixed tests wait")

    def test_a_merge_type_subject_gives_no_change_words(self) -> None:
        self.assertEqual(old_changes._text("442", "merge(x): origin/main eb52c39e50 before the run (L442)", ""),  # pyright: ignore[reportPrivateUsage]
                         ("", "", False))

    def test_a_merge_subject_gives_no_change_words(self) -> None:
        self.assertEqual(old_changes._text("945", "Merge origin/main (33d48c437f, List 945 fix) into countsfast", ""),  # pyright: ignore[reportPrivateUsage]
                         ("", "", False))


class MergeItemsTest(unittest.TestCase):
    def test_a_merge_names_the_items_of_the_commits_it_merges_and_marks_its_date(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            repository = Path(folder)
            _git(repository, "init", "-q", "-b", "main")
            _git(repository, "commit", "-q", "--allow-empty", "-m", "start")
            _git(repository, "checkout", "-q", "-b", "work")
            _git(repository, "commit", "-q", "--allow-empty", "-m", "fix: the order (L7)")
            _git(repository, "checkout", "-q", "main")
            _git(repository, "merge", "-q", "--no-ff", "-m", "merge work", "work")
            _git(repository, "commit", "-q", "--allow-empty", "-m", "fix: List 8 later", when="2026-12-05T10:00:00+00:00")
            found = old_changes.merge_items(repository, "main")
        self.assertEqual([(text.before, text.change) for text in found["7"].values()], [(True, "The order")])
        self.assertEqual([text.before for text in found["8"].values()], [False])


class WriteRowsTest(unittest.TestCase):
    def test_the_rehearsal_writes_closed_rows_to_the_copy_only(self) -> None:
        with tempfile.TemporaryDirectory() as lists, tempfile.TemporaryDirectory() as copies:
            path = Path(lists) / f"{change_review.PREFIX}sdlc.md"
            rows = [old_changes.OldChange("7", "863ad4a4bb", "Worker panes", "Each worker has a pane.", "sdlc"),
                    old_changes.OldChange("9", "", "A | B", "nate sees B.", "sdlc")]
            with mock.patch.object(change_review, "lists_directory", return_value=Path(lists)):
                rehearsal = change_review.ListRehearsal(Path(copies))
                written = old_changes.write_rows(path, rows, Path(lists), date(2026, 12, 15), rehearsal)
                saved = change_review.review_rows(rehearsal.copy(path))
                pending = change_review.pending(rehearsal.copy(path))
        self.assertFalse(path.exists())
        self.assertEqual([row["#"] for row in written], ["C1", "C2"])
        self.assertEqual({row["Verdict"] for row in saved}, {old_changes.OLD_VERDICT})
        self.assertEqual(sorted(row["Merged"] for row in saved), ["863ad4a4", old_changes.WHOLE_ITEM])
        self.assertEqual(pending, [])


if __name__ == "__main__":
    _ = unittest.main()
