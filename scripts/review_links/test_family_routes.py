"""Test the record family of each old key and the save route of a moved family."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import cast
from unittest.mock import patch
from urllib.parse import urlencode

from scripts.production import change_review, list_records, list_settings
from scripts.production.list_settings import Family, Route
from scripts.review_links import family_routes, page_frame, review_page, send_hold, studio_page
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture


class FamilyRouteTests(ReviewLinksServerFixture):
    def test_each_old_key_has_one_family(self) -> None:
        for key, family in (
                ("question/01a18dbb/L3103.md", Family.QUESTIONS), ("investigation/01a18dbb/I10", Family.INVESTIGATIONS),
                ("proposal//home/user/proposals/one file.md", Family.PROPOSALS), ("efficiency//home/user/ledger.md/0", Family.EFFICIENCY),
                ("cargo-liner/C330", Family.CHANGES), ("action/one", None), ("C330", None), ("", None)):
            with self.subTest(key=key):
                self.assertIs(family_routes.family_of(key), family)

    def test_an_old_form_opens_the_item_after_its_family_moves(self) -> None:
        case, key, row = self.filed_studio_team_question()
        snapshot = self.server.review_cache.get()
        revision = review_page.record_revision(snapshot.records[key], snapshot.assets)
        form = case.body(key, "answer", "Use the wide layout.") + "&" + urlencode({"revision": revision})
        folder = list_records.folder(row.keeper)

        list_settings.write_routes(folder, {Family.CHANGES: Route.MOVED})
        self.assertFalse(family_routes.is_moved(key))
        list_settings.write_routes(folder, {Family.QUESTIONS: Route.MOVED})
        self.assertTrue(family_routes.is_moved(key))

        with patch.object(self.server.review_cache, "save", side_effect=ValueError("The save started.")) as save:
            for headers in ({}, {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: "a" * 24}):
                with self.subTest(headers=headers):
                    status, body = self.post(review_page.PAGE_PATH, form, headers=headers)
                    self.assertEqual(status, 410, body)
                    self.assertEqual(cast(dict[str, str], json.loads(body))["studio_url"], snapshot.saved_item_url(key))
            self.assertFalse(self.server.send_holds.has_hold("a" * 24))
            save.assert_not_called()
            _ = self.post(review_page.PAGE_PATH, form, headers={send_hold.REPLAY_HEADER: "1"})
            save.assert_called_once()

    def test_a_withdrawn_change_opens_the_item_in_its_row(self) -> None:
        case, _, listed = self.filed_studio_team_question(changes=2)
        path, production = case.fixture.review_list, case.fixture.production
        change_review.save_item_link(path, "C1", listed.item.id, production)
        with patch.object(change_review, "_caller_name", return_value="fixture"):
            for row in ("C1", "C2"):
                self.assertTrue(change_review.withdraw_row(
                    path, row, "The change did not reach main.", datetime.now(UTC), production))
        snapshot = review_page.build_snapshot(case.root)

        for row, url in (("C1", studio_page.PAGE_PATH + page_frame.list_item_fragment(listed.keeper, listed.item.number)),
                         ("C2", "")):
            with self.subTest(row=row):
                self.assertEqual(snapshot.filed_item_url(case.root, "page-owner/" + row, include_done=True), url)
