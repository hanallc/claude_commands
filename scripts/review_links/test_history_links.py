"""Test the review lines in List history."""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace
from unittest.mock import patch

from scripts.production import list_records, the_list
from scripts.review_links import change_page, history_links, list_page, staff_names
from scripts.review_links.list_page_test_support import ListPageFixture, MORTY, NOW


def linked(*keys: str) -> list_records.ReviewLinksChanged:
    return list_records.ReviewLinksChanged("Linked reviews", keys)


class HistoryLinkTests(ListPageFixture):
    def history(self, content: str | list_records.ReviewLinksChanged) -> list_records.ListItem:
        return replace(self.add("Check the window"), log=(list_records.ItemChange(NOW, content, "test source"),))

    def markup(self, item: list_records.ListItem, holders: Mapping[str, the_list.ReviewHolder] = history_links.NO_HOLDERS) -> str:
        return list_page.item_log(list_page.ListRecord(MORTY.id, item), NOW, staff_names.read(),
                                  frozenset(), holders=holders).markup

    def test_change_title(self) -> None:
        item = self.history(linked("runner/C2"))
        item = replace(item, report=list_records.ListReport(list_records.ReportKind.CHANGE, "runner/C1", "First"),
                       later_reports=(list_records.ListReport(list_records.ReportKind.CHANGE, "runner/C2", "Second"),))
        self.assertIn("Linked change: Second", self.markup(item))

    def test_kinds_without_change_titles(self) -> None:
        item = self.add("Check the window")
        for key, kind, words in (
            ("investigation/1", list_records.ReportKind.INVESTIGATION, "an investigation"),
            ("proposal/2", list_records.ReportKind.PROPOSAL, "a proposal"),
            ("efficiency/3", list_records.ReportKind.EFFICIENCY, "an efficiency"),
            ("question/4", list_records.ReportKind.QUESTION, "a question"),
            ("runner/C5", list_records.ReportKind.CHANGE, "a change"),
            ("other/6", list_records.ReportKind.TASK, "an old item"),
        ):
            with self.subTest(key=key):
                report = list_records.ListReport(kind, key, "" if kind is list_records.ReportKind.CHANGE else "Hidden")
                labels = history_links.LinkLabels(replace(item, report=report))
                self.assertEqual(labels.words(linked(key)), f"Linked: {words}")

    def test_other_item_title(self) -> None:
        item = self.history("Linked reviews: proposal/2")
        title = "A long title that must fit the space on a single line of the history without the last words"
        holder = self.add(title)
        _ = the_list.link(MORTY.id, holder.id, ("proposal/2",), source="test source")
        with patch.object(list_records, "load", wraps=list_records.load) as read:
            holders = history_links.holders(item)
            read.assert_called_once_with(MORTY.id, holder.id)
        self.assertIn(f"Linked: List {holder.number} A long title that must fit the space on a single line of the history…",
                      self.markup(item, holders))
        self.assertEqual(the_list.review_holders(frozenset({"proposal/2"}), holder.number), {})

    def test_open_item_names_the_other_item(self) -> None:
        item, holder = self.add("Check the window"), self.add("Read the proposal")
        for row in (item, holder):
            _ = the_list.link(MORTY.id, row.id, ("proposal/2",), source="test source")
        detail = list_page.render_item_detail(
            self.root / "reviews", list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, item.id)),
            status=change_page.DeliveryStatus(self.root / "reviews"), review_records={}).decode()
        self.assertIn(f"Linked: List {holder.number} Read the proposal", re.sub(r"<[^>]+>", "", detail))
        # The number opens the other item, as in each text of an item.
        line = detail.split("Linked: List ", 1)[1].split("</div>", 1)[0]
        self.assertIn(f'data-list-linked-card aria-haspopup="dialog" href="{list_page.item_card_href(list_page.ListRecord(MORTY.id, holder))}"', line)

    def test_counts_before_other_items(self) -> None:
        link = linked("proposal/1", "runner/C2", "investigation/1", "runner/C3", "question/2",
                      "efficiency/1", "investigation/2", "efficiency/2")
        item = replace(self.history(link), report=list_records.ListReport(list_records.ReportKind.CHANGE, "runner/C2", "First"))
        holders = {"proposal/1": the_list.ReviewHolder(8, "Check the door")}
        self.assertIn("Linked: 2 changes, 2 investigations, a question, 2 efficiencies, List 8 Check the door",
                      self.markup(item, holders))

    def test_unlinked(self) -> None:
        item = self.history(list_records.ReviewLinksChanged("Unlinked reviews", ("proposal/2",)))
        self.assertIn("Unlinked: a proposal", self.markup(item))

    def test_unlinked_change(self) -> None:
        item = self.history(list_records.ReviewLinksChanged("Unlinked reviews", ("runner/C1",)))
        report = list_records.ListReport(list_records.ReportKind.CHANGE, "runner/C1", "Save the time")
        self.assertIn("Unlinked change: Save the time", self.markup(replace(item, report=report)))

    def test_old_line_with_one_key(self) -> None:
        log = self.markup(self.history("Unlinked reviews: question/1"))
        self.assertIn("Unlinked: a question", log)
        self.assertNotIn("test source", log)

    def test_old_line_with_two_keys(self) -> None:
        self.assertIn("Linked: 2 changes", self.markup(self.history("Linked reviews: runner/C1, runner/C2")))

    def test_similar_text_keeps_the_source(self) -> None:
        for text in ("Linked reviews: proposal/2 later", "Linked reviews: proposal/2, other",
                     "Linked reviews: proposal/2,question/1", "I linked reviews: proposal/2"):
            with self.subTest(text=text):
                log = self.markup(self.history(text))
                self.assertIn(text, log)
                self.assertIn("test source", log)

    def test_link_line_omits_key_and_source(self) -> None:
        log = self.markup(self.history(linked("runner/C1")))
        self.assertIn("Linked: a change", log)
        self.assertNotIn("runner/C1", log)
        self.assertNotIn("test source", log)

    def test_escaped_title(self) -> None:
        item = self.history(linked("runner/C1"))
        report = list_records.ListReport(list_records.ReportKind.CHANGE, "runner/C1", "Show <time> & date")
        self.assertIn("Linked change: Show &lt;time&gt; &amp; date", self.markup(replace(item, report=report)))

    def test_question_hides_link_lines(self) -> None:
        question = list_records.NativeQuestionItem(list_records.QuestionItemKind.FROM_NATE, "submission/question/test")
        item = replace(self.history(linked("question/1")), native_question=question, item_type=list_records.ItemType.QUESTION)
        self.assertEqual(self.markup(item), "")

    def test_unreadable_holder(self) -> None:
        item = self.history(linked("proposal/2"))
        holder = self.add("Read the proposal")
        _ = the_list.link(MORTY.id, holder.id, ("proposal/2",), source="test source")
        with patch.object(list_records, "load", side_effect=OSError) as read:
            holders = history_links.holders(item)
            read.assert_called_once_with(MORTY.id, holder.id)
        self.assertIn("Linked: a proposal", self.markup(item, holders))

    def test_no_lookup_for_titled_changes(self) -> None:
        item = replace(self.history(linked("runner/C1", "runner/C2")),
                       report=list_records.ListReport(list_records.ReportKind.CHANGE, "runner/C1", "First"),
                       later_reports=(list_records.ListReport(list_records.ReportKind.CHANGE, "runner/C2", "Second"),))
        with patch.object(the_list, "review_holders") as lookup:
            self.assertEqual(history_links.holders(item), {})
            lookup.assert_not_called()
