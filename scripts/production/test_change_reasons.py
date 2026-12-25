"""Tests for the one line of an item with no change row (Lists 2929 and 2963)."""

from __future__ import annotations

import unittest

from scripts.production import change_reasons, staff, list_records, workflow
from scripts.review_links import list_page


def _item(state: list_records.ItemState, *, closing_words: str = "",
          item_type: list_records.ItemType | list_records.NoItemType = list_records.ItemType.BUG) -> list_records.ListItem:
    owner = staff.StaffId("01a18dbb-7e8f-7641-b3dd-bb2071ab9d7a")
    return list_records.ListItem(
        number=12, title="An item", owner=owner, producer=owner, unit="", state=state,
        next_check=list_records.NoTimestamp.UNSET, eta=list_records.EtaStatus.NOT_ASKED, unread_since=list_records.NoTimestamp.UNSET,
        parked_until=list_records.NoTimestamp.UNSET, blocked_by=(), related_to=(), requested_by=list_records.RequestedBy.NATE,
        opened=list_records.NoTimestamp.UNSET, updated=list_records.NoTimestamp.UNSET, closed=list_records.NoTimestamp.UNSET,
        closing_words=closing_words, next_step="", latest_status="", evidence="", done_when="", log=(),
        item_type=item_type)


class EmptyLineTest(unittest.TestCase):
    def test_an_open_item_says_why_it_has_no_change_yet(self) -> None:
        self.assertEqual(change_reasons.empty_line(_item(list_records.ItemState.NEW)),
                         "No changes yet: the work did not start")
        self.assertEqual(change_reasons.empty_line(_item(list_records.ItemState.WORKING)),
                         "No changes yet: the work is not finished")

    def test_a_finished_item_with_no_work_says_no_change_and_why(self) -> None:
        question = _item(list_records.ItemState.CLOSED, item_type=list_records.ItemType.QUESTION)
        self.assertEqual(change_reasons.empty_line(question), "No change: the item was a question")
        duplicate = _item(list_records.ItemState.CLOSED, closing_words="Duplicate of List 40.")
        self.assertEqual(change_reasons.empty_line(duplicate), "No change: the item closed with no work")

    def test_a_finished_item_with_work_but_no_row_says_none_was_recorded(self) -> None:
        self.assertEqual(change_reasons.empty_line(_item(list_records.ItemState.DELIVERED)),
                         "No change: no change was recorded")

    def test_an_item_with_only_withdrawn_changes_says_so(self) -> None:
        for state, line in ((list_records.ItemState.NEW, "No changes yet: each change was withdrawn"),
                            (list_records.ItemState.WORKING, "No changes yet: each change was withdrawn"),
                            (list_records.ItemState.DELIVERED, "No change: each change was withdrawn"),
                            (list_records.ItemState.CLOSED, "No change: each change was withdrawn")):
            with self.subTest(state=state):
                self.assertEqual(change_reasons.empty_line(_item(state), withdrawn=True), line)


class EmptySectionTest(unittest.TestCase):
    def test_an_item_with_no_change_shows_the_section_with_its_one_line(self) -> None:
        section = list_page.render_item_changes(_item(list_records.ItemState.NEW), list_page.ItemChangesSection(), None,
                                                frozenset(), staff.StaffSnapshot(()), definition=workflow.FIXED)
        self.assertIn('<section class="list-changes"', section)
        self.assertIn("<h3>Changes</h3>", section)
        self.assertIn('<p class="change-empty">No changes yet: the work did not start</p>', section)


if __name__ == "__main__":
    _ = unittest.main()
