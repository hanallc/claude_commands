"""Check the first publication of a historical Closed item."""
from __future__ import annotations

import shutil
import unittest
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

from scripts.production import list_records, staff, the_list
from scripts.review_links import item_links, question_record, settings_page
from scripts.review_links.list_page_test_support import ListPageFixture, MORTY, NOW
from scripts.review_links.settings_page import studio_shows_closed


class ClosedImportTests(ListPageFixture):
    def save_import(self) -> list_records.ListItem:
        control = self.add("Current work", number=1)
        opened = NOW - timedelta(days=100)
        closed = NOW - timedelta(days=90)
        words = "The archive check passed."
        title = "Archived result"
        eta = list_records.EtaRange(opened, closed)
        added = list_records.FieldChange("Added", {
            "title": title, "owner": control.owner, "producer": control.producer, "state": list_records.ItemState.CLOSED,
            "eta": eta, "next_step": control.next_step, "latest_status": control.latest_status,
        })
        finished = list_records.FieldChange("Closed", {"closing_words": words})
        with the_list.locked_store(MORTY.id) as locked:
            number, = the_list.reserve_change_backfill_numbers(MORTY.id, 1, {control.id})
            item = replace(control, number=number, title=title, state=list_records.ItemState.CLOSED,
                           unread_since=list_records.NoTimestamp.UNSET, opened=opened, updated=closed, closed=closed,
                           closing_words=words, eta=eta,
                           log=(list_records.ItemChange(opened, added, "morty"),
                                list_records.ItemChange(closed, finished, "morty")))
            self.assertFalse(locked.records().path(item.id).exists())
            the_list.save_item(locked.records(), item)
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual((saved.number, saved.opened, saved.closed), (2, opened, closed))
        return saved

    def test_closed_import_has_no_alerts_and_requires_include_closed(self) -> None:
        item = self.save_import()
        self.assertEqual(item.state, list_records.ItemState.CLOSED)
        self.assertFalse(item.marks)
        self.assertIs(item.unread_since, list_records.NoTimestamp.UNSET)
        self.assertFalse(list_records.unread_answer_ids(item))
        self.assertEqual(the_list.late_reason(item, NOW), "")
        self.assertFalse(the_list.question_late(item, MORTY.id))
        # A producer reminder makes an unanswered question late only while the item is open.
        question = question_record.Question("Q1", NOW.isoformat(), "Keep the result?")
        waiting = replace(item, questions=(question,))
        receipts = list_records.folder(MORTY.id) / ".question-reminders"
        receipts.mkdir(exist_ok=True)
        (receipts / f"{item.id}-Q1-producer").touch()
        working = replace(waiting, state=list_records.ItemState.WORKING, closed=list_records.NoTimestamp.UNSET)
        self.assertTrue(the_list.question_late(working, MORTY.id))
        self.assertFalse(the_list.question_late(waiting, MORTY.id))
        ordinary = the_list.table(MORTY.id)
        self.assertIn("Current work", ordinary)
        self.assertNotIn(item.title, ordinary)
        self.assertIn(item.title, the_list.table(MORTY.id, include_closed=True))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_closed_import_visibility_search_and_direct_link(self) -> None:
        item = self.save_import()
        targets = item_links.item_link_targets([list_records.ScannedListRow(MORTY.id, item)], staff.snapshot(),
                                               folder_aliases={})
        link = targets[item.number].fragment()
        self.assertFalse(studio_shows_closed(self.root / "reviews"))
        with self.studio_review_server() as origin:
            # The shared fixture enables Closed. Use the default for the first two visits.
            with patch.object(settings_page, "studio_shows_closed", studio_shows_closed):
                self.open_studio_review_fixture(origin)
                self.studio_review_check(r"""
 const hidden=()=>!row(2) || row(2).hidden;
 check(!row(1).hidden && hidden(),'The normal List shows only current work.');
 check(!document.querySelector('#filter-show-closed'),'Closed is off by default.');
 document.querySelector('#filter-show-all').click();
 check(hidden() && document.querySelector('#filter-show-all').dataset.filterCount==='1','All excludes the import.');
 const search=document.querySelector('#list-search');
 search.value='Archived';search.dispatchEvent(new Event('input',{bubbles:true}));
 await until(()=>row(1).hidden);
 check(hidden(),'Search excludes the import when Closed is off.');
""")
                self.chrome().navigate("about:blank")
                self.open_studio_review_fixture(origin, link)
                self.studio_review_check(r"""
 await until(()=>row(2) && recordIsOpen(row(2)) && recordDetails(row(2))?.querySelector('.list-panel'));
 check(!row(2).hidden && row(2).textContent.includes('Archived result'),'The direct link opens the import.');
""")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 document.querySelector('#filter-show-closed').click();
 await until(()=>row(2) && !row(2).hidden && row(1).hidden);
 document.querySelector('#filter-show-all').click();
 await until(()=>!row(1).hidden);
 check(!row(2).hidden,'All shows the import when Closed is on.');
 const count=name=>document.querySelector('#filter-show-'+name).dataset.filterCount;
 check(count('all')==='2' && count('closed')==='1','All includes the Closed import.');
 check(row(2).dataset.state==='Closed' && row(2).dataset.unread==='false','The import is Closed and read.');
 check(row(2).dataset.unreadAnswer==='false' && count('answered')==='0','The import has no Answered mark.');
 const search=document.querySelector('#list-search');
 search.value='Archived';search.dispatchEvent(new Event('input',{bubbles:true}));
 await until(()=>row(1).hidden);
 check(!row(2).hidden,'Search finds the import when Closed is on.');
""")
