"""Check the first publication of a historical Closed item."""
from __future__ import annotations

import shutil
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import cast
from unittest.mock import patch

from scripts.production import list_records, staff, the_list
from scripts.review_links import item_links, list_page, question_record, settings_page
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
                           log=(list_records.ItemChange(opened, added, the_list.CLOSED_IMPORT_SOURCE),
                                list_records.ItemChange(closed, finished, "morty")))
            self.assertFalse(locked.records().path(item.id).exists())
            the_list.save_item(locked.records(), item)
            the_list.index_closed_imports(MORTY.id, [item.id])
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual((saved.number, saved.opened, saved.closed), (2, opened, closed))
        return saved

    def test_first_scan_skips_only_unchanged_closed_imports(self) -> None:
        item = self.save_import()
        normal = self.add("Normal work", number=3)
        _ = the_list.close(MORTY.id, normal.id, "Done.", source="morty")
        skipped: the_list.DeferredImports = {}
        with patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened:
            scan = the_list.list_projections(defer_imports=skipped)
        self.assertEqual({row.number for row in scan.rows}, {1, 3})
        self.assertEqual(skipped, {MORTY.id: ["L2"]})
        self.assertFalse(any(str(cast(Path, call.args[0])).endswith("/L2.json.z") for call in opened.call_args_list))
        self.assertEqual({row.number for row in the_list.list_projections().rows}, {1, 2, 3})
        _ = the_list.reopen(MORTY.id, item.id, source="morty")
        skipped.clear()
        self.assertEqual({row.number for row in the_list.list_projections(defer_imports=skipped).rows}, {1, 2, 3})
        self.assertFalse(skipped)

    def test_published_page_defers_imports_except_for_closed_and_direct_links(self) -> None:
        item = self.save_import()
        root = self.root / "reviews"
        with patch.object(settings_page, "studio_shows_closed", return_value=False):
            page = list_page.render(root, rows_from=list_page.StudioRows.PUBLISHED, include_counts=False)
            self.assertNotIn(item.title.encode(), page)
            link = list_page.render(root, rows_from=list_page.StudioRows.PUBLISHED, include_counts=False,
                                    query=f"item={MORTY.id}/{item.id}&reveal=1")
            self.assertIn(item.title.encode(), link)
        with patch.object(settings_page, "studio_shows_closed", return_value=True):
            page = list_page.render(root, rows_from=list_page.StudioRows.PUBLISHED, include_counts=False)
            self.assertIn(item.title.lower().encode(), page.lower())
            self.assertIn(item.title.encode(), list_page.render_closed_rows(root))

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
        # The shared fixture enables Closed. The first page of the server uses the default for these two visits.
        with (patch.object(settings_page, "studio_shows_closed", studio_shows_closed),
              self.studio_review_server() as origin):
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
