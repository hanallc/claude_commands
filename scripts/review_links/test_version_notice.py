"""Test the revision scan and the saved notice."""

from dataclasses import asdict
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts.production import staff, the_list
from scripts.review_links import list_page, version_notice


def commit(checkout: Path, subject: str) -> None:
    _ = version_notice.git(checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                           "commit", "--allow-empty", "-m", subject)


def record(number: int, title: str, state: the_list.ItemState = the_list.ItemState.DELIVERED) -> list_page.ListRecord:
    return list_page.ListRecord(staff.StaffId("fixture"), Mock(spec=the_list.ListItem,
        id=f"L{number}", number=number, title=title, state=state, latest_status=""))


def new_checkout(test: unittest.TestCase) -> tuple[Path, Path]:
    folder = Path(test.enterContext(tempfile.TemporaryDirectory()))
    checkout = folder / "checkout"
    checkout.mkdir()
    _ = version_notice.git(checkout, "init", "-b", "main")
    commit(checkout, "Initial commit")
    version_notice.start(folder, checkout)
    return folder, checkout


class VersionNoticeTests(unittest.TestCase):
    def test_scan_keeps_one_line_per_list_item_across_merged_commits(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        checkout = folder / "checkout"
        checkout.mkdir()
        git = version_notice.git
        _ = git(checkout, "init", "-b", "main")

        commit(checkout, "Initial commit")
        version_notice.start(folder, checkout)
        _ = git(checkout, "switch", "-c", "feature")
        commit(checkout, "Open the shared overlay (List 493)")
        commit(checkout, "Keep the same item for List 493")
        _ = git(checkout, "switch", "main")
        commit(checkout, "Update Review (List 499)")
        _ = git(checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                "merge", "--no-ff", "feature", "-m", "Merge a console change")
        rows = [record(493, "Open the shared overlay"), record(499, "Show the List item number")]
        with patch.object(list_page, "records", return_value=rows) as records:
            version_notice.start(folder, checkout)
            version_notice.start(folder, checkout)
        records.assert_called_once_with(include_closed=True)
        notice = version_notice.read(folder)
        self.assertEqual(len(notice.changes), 2)
        self.assertEqual({(change.number, change.key, change.title) for change in notice.changes},
                         {(493, "fixture/L493", "Open the shared overlay"),
                          (499, "fixture/L499", "Show the List item number")})
        commit(checkout, "Update the console tests")
        with patch.object(list_page, "records", return_value=rows):
            version_notice.start(folder, checkout)
        updated = version_notice.read(folder)
        self.assertNotEqual(updated.revision, notice.revision)
        self.assertEqual(updated.changes, notice.changes)

    def test_missing_revision_sets_a_new_baseline_and_keeps_uncleared_lines(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        checkout = folder / "checkout"
        checkout.mkdir()
        git = version_notice.git
        _ = git(checkout, "init", "-b", "main")
        commit(checkout, "Update the Studio filters (List 504)")
        kept = version_notice.Change(493, "fixture/L493", "Open the shared overlay")
        cleared = version_notice.Change(499, "fixture/L499", "Show the List item number", cleared=True)
        previous = version_notice.Notice("a" * 40, (kept, cleared))
        _ = (folder / version_notice.FILE).write_text(json.dumps(asdict(previous)), encoding="utf-8")

        rows = [record(493, kept.title), record(504, "Update the Studio filters", the_list.ItemState.WORKING)]
        with patch.object(list_page, "records", return_value=rows):
            version_notice.start(folder, checkout)

        revision = git(checkout, "rev-parse", "--verify", "HEAD").strip()
        self.assertEqual(version_notice.read(folder), version_notice.Notice(revision, (kept,)))

    def test_failed_scan_keeps_a_resolvable_baseline_for_the_next_start(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        checkout = folder / "checkout"
        checkout.mkdir()
        git = version_notice.git
        _ = git(checkout, "init", "-b", "main")
        commit(checkout, "Initial commit")
        baseline = git(checkout, "rev-parse", "--verify", "HEAD").strip()
        kept = version_notice.Change(493, "fixture/L493", "Open the shared overlay")
        previous = version_notice.Notice(baseline, (kept,))
        _ = (folder / version_notice.FILE).write_text(json.dumps(asdict(previous)), encoding="utf-8")
        commit(checkout, "Update the Studio filters (List 504)")
        revision = git(checkout, "rev-parse", "--verify", "HEAD").strip()
        fail = subprocess.CalledProcessError(128, ["git", "log"], stderr="Could not read an intervening commit.")

        def fail_scan(checkout: Path, *arguments: str) -> str:
            if arguments[0] == "log":
                raise fail
            return git(checkout, *arguments)

        change = version_notice.Change(504, "fixture/L504", "Update the Studio filters")
        row = record(change.number, change.title)
        with patch.object(list_page, "records", return_value=[row]) as records:
            with patch.object(version_notice, "git", side_effect=fail_scan):
                with self.assertRaises(subprocess.CalledProcessError) as raised:
                    version_notice.start(folder, checkout)
            self.assertIs(raised.exception, fail)
            self.assertEqual(version_notice.read(folder), previous)
            records.assert_not_called()
            version_notice.start(folder, checkout)

        self.assertEqual(version_notice.read(folder), version_notice.Notice(revision, (change, kept)))

    def test_first_start_records_head_without_a_message(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with (patch.object(version_notice, "git", return_value="a" * 40 + "\n") as git,
              patch.object(list_page, "records") as records):
            version_notice.start(folder, folder)
        git.assert_called_once_with(folder, "rev-parse", "--verify", "HEAD")
        records.assert_not_called()
        self.assertEqual(version_notice.read(folder), version_notice.Notice("a" * 40))

    def test_an_unfinished_item_waits_and_shows_when_its_work_is_finished(self) -> None:
        folder, checkout = new_checkout(self)
        commit(checkout, "Start the Studio change (List 696)")
        commit(checkout, "Close the old notice (List 670)")
        working = [record(696, "Studio change", the_list.ItemState.WORKING),
                   record(670, "Old notice", the_list.ItemState.CLOSED)]
        with patch.object(list_page, "records", return_value=working):
            version_notice.start(folder, checkout)
        waiting = version_notice.read(folder)
        self.assertEqual((waiting.changes, waiting.pending), ((), (696,)))
        self.assertEqual(waiting.payload("t")["changes"], [])

        commit(checkout, "Update the console tests")
        delivered = [record(696, "Studio change", the_list.ItemState.DELIVERED)]
        with patch.object(list_page, "records", return_value=delivered):
            version_notice.start(folder, checkout)
        shown = version_notice.read(folder)
        self.assertEqual((shown.changes, shown.pending),
                         ((version_notice.Change(696, "fixture/L696", "Studio change"),), ()))

    def test_a_shown_line_whose_item_is_working_again_waits(self) -> None:
        folder, checkout = new_checkout(self)
        shown = version_notice.Change(626, "fixture/L626", "Mac mirror")
        baseline = version_notice.read(folder).revision
        _ = (folder / version_notice.FILE).write_text(
            json.dumps(asdict(version_notice.Notice(baseline, (shown,)))), encoding="utf-8")
        commit(checkout, "Update the console tests")
        with patch.object(list_page, "records",
                          return_value=[record(626, "Mac mirror", the_list.ItemState.WORKING)]):
            version_notice.start(folder, checkout)
        notice = version_notice.read(folder)
        self.assertEqual((notice.changes, notice.pending), ((), (626,)))

    def test_a_record_without_pending_reads_as_no_waiting_items(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = (folder / version_notice.FILE).write_text(
            json.dumps({"revision": "a" * 40, "changes": []}), encoding="utf-8")
        self.assertEqual(version_notice.read(folder), version_notice.Notice("a" * 40))
