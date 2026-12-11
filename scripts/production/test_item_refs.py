"""Tests for List references in phase IDs and commit text."""

import unittest

from scripts.production import item_refs


class ItemRefsTests(unittest.TestCase):
    def test_the_phase_record_names_the_item_first(self) -> None:
        self.assertEqual(item_refs.resolve_items("l2607", ["Change-Review-Item: L5"], ["List 9"]), ("L2607",))

    def test_a_localization_phase_names_no_item(self) -> None:
        self.assertEqual(item_refs.phase_item("l10n-dates"), "")
        self.assertEqual(item_refs.resolve_items("l10n", ["Change-Review-Item: L5"], []), ("L5",))

    def test_an_item_trailer_comes_before_list_words_in_the_subjects(self) -> None:
        self.assertEqual(item_refs.resolve_items("2", ["work\n\nChange-Review-Item: L5\n"], ["List 9"]), ("L5",))
        self.assertEqual(item_refs.resolve_items("2", ["work"], ["fix the gate (List 9)"]), ("L9",))

    def test_review_lines_supply_items_when_there_is_no_valid_item_trailer(self) -> None:
        messages = (
            "Change-Review-Item: L0",
            "Change-Review: Change | Try | See | after restart | item L7 | image abcdef012345",
            "Change-Review: Change | Try | See | item L8 | image invalid",
            "Change-Review: List 3 and 7 — Older review line",
        )
        self.assertEqual(item_refs.resolve_items("", messages, ("List 9",)), ("L3", "L7"))
        self.assertEqual(item_refs.resolve_items("", (*messages, "Change-Review-Item: L5"), ("List 9",)), ("L5",))
