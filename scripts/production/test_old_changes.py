"""Tests for the old changes of List 2929."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

from scripts.production import change_review, list_destination, list_records, list_settings, old_changes, producer_names, staff, the_list
from scripts.review_links import list_page


def _git(repository: Path, *arguments: str, when: str = "2026-11-20T10:00:00+00:00") -> None:
    environment = {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_NAME": "t",
                   "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    _ = subprocess.run(["git", "-C", str(repository), *arguments], check=True, capture_output=True,
                       env={**os.environ, **environment})


def _item(*, title: str = "Bug: the page stops", done_when: str = "", closing_words: str = "",
          item_type: list_records.ItemType | list_records.NoItemType = list_records.ItemType.BUG) -> list_records.ListItem:
    owner = staff.StaffId("01a18dbb-7e8f-7641-b3dd-bb2071ab9d7a")
    return list_records.ListItem(
        number=945, title=title, owner=owner, producer=owner, unit="", state=list_records.ItemState.DELIVERED,
        next_check=list_records.NoTimestamp.UNSET, eta=list_records.EtaStatus.NOT_ASKED, unread_since=list_records.NoTimestamp.UNSET,
        parked_until=list_records.NoTimestamp.UNSET, blocked_by=(), related_to=(), requested_by=list_records.RequestedBy.NATE,
        opened=list_records.NoTimestamp.UNSET, updated=list_records.NoTimestamp.UNSET, closed=list_records.NoTimestamp.UNSET,
        closing_words=closing_words, next_step="", latest_status="", evidence="", done_when=done_when, log=(),
        item_type=item_type)


class RowTextTest(unittest.TestCase):
    def test_a_check_with_the_words_of_the_change_says_no_check(self) -> None:
        item = _item(done_when="A test run starts again.")
        row = old_changes._merge_row(item, "4f67de50aa", old_changes.MergeText(True, "", ""), "sdlc", frozenset())  # pyright: ignore[reportPrivateUsage]
        self.assertEqual((row.change, row.check), ("A test run starts again.", old_changes.NO_CHECK))

    def test_a_subject_row_takes_the_done_when_line_as_its_check(self) -> None:
        item = _item(done_when="A test run starts again.")
        row = old_changes._merge_row(item, "4f67de50aa", old_changes.MergeText(True, "Cost read", ""), "sdlc", frozenset())  # pyright: ignore[reportPrivateUsage]
        self.assertEqual((row.change, row.check), ("Cost read", "A test run starts again."))

    def test_a_whole_item_never_shows_the_bare_fault_title(self) -> None:
        self.assertEqual(old_changes.whole_item_change(_item(closing_words="Closed by nate on the Studio."), frozenset()),
                         "Repaired: the page stops")
        self.assertEqual(old_changes.whole_item_change(_item(title="Bring the tool up to date",
                                                             item_type=list_records.ItemType.TASK), frozenset()),
                         "Done: Bring the tool up to date")

    def test_a_close_note_from_a_renamed_producer_is_a_note_by_either_name(self) -> None:
        owner = staff.StaffId("01a18dbb-7e8f-7641-b3dd-bb2071ab9d7a")
        producer = staff.StaffRow(owner, "producer", "ada", staff.StaffRoot(), current_session=owner, former_names=("morty",))
        unit = staff.StaffRow(staff.StaffId("unit-id"), "unit", "grace", staff.ReportsTo(owner), current_session=owner)
        names = producer_names.producer_names(staff.StaffSnapshot((producer, unit)))
        self.assertEqual(names, frozenset(("ada", "morty")))
        for note in ("Ada closed it after the check.", "morty: delivered on the Studio page."):
            self.assertEqual(old_changes.whole_item_change(_item(closing_words=note), names), "Repaired: the page stops")
        self.assertEqual(old_changes.whole_item_change(_item(closing_words="Grace kept the order."), names),
                         "Grace kept the order.")
        self.assertEqual(old_changes.whole_item_change(_item(closing_words="Adapters keep the order."), names),
                         "Adapters keep the order.")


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

    def test_a_join_subject_gives_no_change_words(self) -> None:
        self.assertEqual(old_changes._text("575", "Join /577 typefocus (f818c8c063) into killrace", ""),  # pyright: ignore[reportPrivateUsage]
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


class PlannedTest(unittest.TestCase):
    def test_an_item_with_only_later_merges_and_no_row_gets_a_whole_item_row(self) -> None:
        # List 2929: add-entries ties a merge to an item only by its item line. A hana merge names its item only in
        # its subject, so a Dec 11 hana merge left its item with no row.
        later = replace(_item(done_when="The prompt is centred."), number=2579)
        proposal = replace(_item(item_type=list_records.ItemType.PROPOSAL), number=2580)
        merges = {"2579": {"44c2c43612": old_changes.MergeText(False, "Centred prompts", "")},
                  "2580": {"44c2c43612": old_changes.MergeText(False, "Centred prompts", "")}}
        with mock.patch.object(the_list, "records", return_value=[later, proposal]), \
                mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(())), \
                mock.patch.object(old_changes, "merge_items", return_value=merges):
            plan = old_changes.planned([], old_changes.ListNames({Path("/repo"): "sdlc"}, "sdlc"))
        self.assertEqual([(row.item, row.merge, row.change) for row in plan.rows],
                         [("2579", "", "The prompt is centred.")])
        self.assertEqual(plan.skipped, {"no change: the item was a proposal": 1})

    def test_a_whole_item_row_from_dec_16_on_is_a_normal_row_and_a_never_started_item_gets_its_reason(self) -> None:
        # morty, List 2929: "before Dec 16, no check" must be true on each row; item 2992 never started.
        def delivered(number: int, at: datetime) -> list_records.ListItem:
            change = list_records.ItemChange(at, list_records.FieldChange(
                "Updated", {"state": list_records.ItemState.DELIVERED}), "unit")
            return replace(_item(done_when="The page loads."), number=number, log=(change,))
        early = delivered(2651, datetime(2026, 12, 12, 11, 59, tzinfo=timezone.utc))
        late = delivered(283, datetime(2026, 12, 16, 13, 30, tzinfo=timezone.utc))
        never = replace(_item(), number=2992, state=list_records.ItemState.CLOSED, closing_words="Close 2992",
                        latest_status="Not started, and no work is ordered.")
        with mock.patch.object(the_list, "records", return_value=[early, late, never]), \
                mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(())), \
                mock.patch.object(old_changes, "merge_items", return_value={}):
            plan = old_changes.planned([], old_changes.ListNames({Path("/repo"): "sdlc"}, "sdlc"))
        self.assertEqual([(row.item, row.finished) for row in plan.rows],
                         [("283", datetime(2026, 12, 16, 13, 30, tzinfo=timezone.utc)), ("2651", None)])
        self.assertEqual(plan.skipped, {"no change: the item closed with no work": 1})


class WriteRowsTest(unittest.TestCase):
    def test_moved_command_leaves_the_table(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            table = root / f"{change_review.PREFIX}sdlc.md"
            _ = table.write_text("Original table.")
            list_settings.write_routes(root, {list_settings.Family.CHANGES: list_settings.Route.MOVED})
            with (mock.patch.object(staff, "list_keeper_id", return_value=staff.StaffId("keeper")),
                  mock.patch.object(list_records, "folder", return_value=root),
                  mock.patch.object(change_review, "lists_directory", return_value=root)):
                for write in (False, True):
                    report = old_changes.run(root, old_changes.ListNames({}, "sdlc"), write=write, examples=1)
                    self.assertEqual(report, ["Changes are on the List now, so this command wrote nothing."])
                    self.assertEqual(table.read_text(), "Original table.")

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
        self.assertEqual({change_review.current_verdict(row).kind for row in saved},
                         {change_review.ChangeVerdictKind.BACKFILL_CLOSED})
        self.assertEqual(sorted(row["Merged"] for row in saved), ["863ad4a4", old_changes.WHOLE_ITEM])
        self.assertEqual(pending, [])

    def test_a_row_with_a_finish_time_goes_to_to_review_with_that_time(self) -> None:
        with tempfile.TemporaryDirectory() as lists, tempfile.TemporaryDirectory() as copies:
            path = Path(lists) / f"{change_review.PREFIX}sdlc.md"
            finished = datetime(2026, 12, 16, 20, 30, tzinfo=timezone.utc)
            rows = [old_changes.OldChange("283", "", "A hover shows the email.", old_changes.NO_CHECK, "sdlc",
                                          finished, "01a18dbb-7e8f-7641-b3dd-bb2071ab9d7a")]
            with mock.patch.object(change_review, "lists_directory", return_value=Path(lists)):
                rehearsal = change_review.ListRehearsal(Path(copies))
                _ = old_changes.write_rows(path, rows, Path(lists), date(2026, 12, 17), rehearsal)
                saved = change_review.review_rows(rehearsal.copy(path))
                pending = change_review.pending(rehearsal.copy(path))
        self.assertEqual([row.get("Verdict", "") for row in saved], [""])
        self.assertEqual([(row["Merged"], row[change_review.ITEM], row[change_review.PRODUCER]) for row in pending],
                         [(f"2026-12-16 20:30 · {old_changes.WHOLE_ITEM}", "L283", "01a18dbb-7e8f-7641-b3dd-bb2071ab9d7a")])


class LinkRowsTest(unittest.TestCase):
    def test_each_written_row_goes_on_its_item_once(self) -> None:
        held = replace(_item(title="Fix: one control"), reviews=("sdlc/C2",))
        record = list_records.ScannedListRow(old_changes.KEEPER, held)
        written = [{"#": "C1", change_review.ITEM: "L945"}, {"#": "C2", change_review.ITEM: "L945"},
                   {"#": "C3", change_review.ITEM: "L9999"}]
        with mock.patch.object(the_list, "change_item_records", return_value={"L945": record}), \
                mock.patch.object(the_list, "link_published_change") as link:
            self.assertEqual(old_changes.link_rows("sdlc", written), 1)
        link.assert_called_once_with(list_destination.ListDestination(old_changes.KEEPER, 945), "sdlc/C1")


class OnMainCellTest(unittest.TestCase):
    def test_a_whole_item_row_shows_on_main_and_reads_no_merge(self) -> None:
        # nate, Dec 17: the work of an item closed before Dec 16 is on main, so its row says on main.
        main = change_review.MainReader()
        with mock.patch.object(change_review.MainReader, "on_main", side_effect=AssertionError("read main")):
            self.assertEqual(list_page.on_main_cell(old_changes.WHOLE_ITEM, main), list_page.ON_MAIN)
            self.assertEqual(list_page.on_main_cell(f"2026-12-16 20:30 · {old_changes.WHOLE_ITEM}", main),
                             list_page.ON_MAIN)



class OptionsTest(unittest.TestCase):
    def test_the_repositories_and_the_default_list_come_from_the_options(self) -> None:
        with mock.patch.object(old_changes, "run", return_value=[]) as run:
            status = old_changes.main(["--production", "doc.md", "--repository", "~/one=alpha",
                                       "--repository", "/two=beta", "--default-list", "gamma"])
        self.assertEqual(status, 0)
        self.assertEqual(run.call_args.args, (Path("doc.md"), old_changes.ListNames(
            {Path("~/one").expanduser(): "alpha", Path("/two"): "beta"}, "gamma")))

    def test_a_missing_option_or_a_pair_with_no_list_is_refused(self) -> None:
        for arguments in (["--default-list", "gamma"], ["--repository", "/two=beta"],
                          ["--repository", "/two", "--default-list", "gamma"]):
            with (self.subTest(arguments=arguments), mock.patch.object(old_changes, "run") as run,
                  contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stopped):
                _ = old_changes.main(["--production", "doc.md", *arguments])
            self.assertEqual(stopped.exception.code, 2)
            run.assert_not_called()


if __name__ == "__main__":
    _ = unittest.main()
