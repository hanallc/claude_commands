"""Test the record family of each old key and the save route of a moved family."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from unittest.mock import patch
from urllib.parse import urlencode

from scripts.lib import conf
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import change_move, change_review, family_move, list_records, list_settings, staff, update_registration
from scripts.production.list_settings import Family, Route
from scripts.review_links import change_page, family_routes, page_frame, review_items, review_page, send_hold, studio_page
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture, retained_body


class FamilyRouteTests(ReviewLinksServerFixture):
    def test_each_old_key_has_one_family(self) -> None:
        _, _, row = self.filed_studio_team_question()
        folder = list_records.folder(row.keeper)
        keys = (
                ("question/01a18dbb/L3103.md", Family.QUESTIONS), ("investigation/01a18dbb/I10", Family.INVESTIGATIONS),
                ("proposal//home/user/proposals/one file.md", Family.PROPOSALS), ("efficiency//home/user/ledger.md/0", Family.EFFICIENCY),
                ("cargo-liner/C330", Family.CHANGES), ("question/C330", Family.CHANGES),
                ("action/one", None), ("C330", None), ("", None), ("question", None), ("proposal/", None))
        for key, family in keys:
            with self.subTest(key=key):
                self.assertIs(family_routes.family_of(key), family)
        for selected in Family:
            for route in (Route.MOVED, Route.SOURCE):
                list_settings.write_routes(folder, {selected: route})
                for key, family in keys:
                    with self.subTest(selected=selected, route=route, key=key):
                        self.assertEqual(family_routes.is_moved(key), family is selected and route is Route.MOVED)

    def test_source_routes_keep_the_same_cards_and_item_links(self) -> None:
        case, question, row = self.filed_studio_team_question(changes=1)
        proposal, efficiency = case.decisions()
        investigation = review_items.investigation_record_key(case.legacy_investigation())
        before = review_page.build_snapshot(case.root)
        list_settings.write_routes(list_records.folder(row.keeper), {family: Route.SOURCE for family in Family})
        after = review_page.build_snapshot(case.root)
        self.assertEqual(after.entries, before.entries)
        for key in (question, investigation, proposal, efficiency, "page-owner/C1"):
            with self.subTest(key=key):
                self.assertEqual(after.saved_item_url(key), before.saved_item_url(key))
                self.assertEqual(after.filed_item_url(case.root, key), before.filed_item_url(case.root, key))
                body = retained_body(before, key)
                self.assertNotEqual(body, review_page.CARD_ERROR)
                self.assertEqual(retained_body(after, key), body)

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

        with (patch.object(self.server.review_cache, "save", side_effect=ValueError("The save started.")) as save,
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent):
            headers = {review_page.SAVE_ATTEMPT_HEADER: "b" * 32}
            status, body = self.post(review_page.PAGE_PATH, form, headers=headers)
            self.assertEqual(status, 200, body)
            reply = cast(dict[str, str], json.loads(body))
            self.assertEqual(reply["studio_url"], snapshot.saved_item_url(key))
            self.assertEqual(reply["outcome"], "saved")
            self.assertEqual(self.post(review_page.PAGE_PATH, form, headers=headers), (status, body))
            self.assertEqual(sent.call_count, 1)
            _ = write_config_fixture(conf.path("review_links"), "undo_seconds=30\n")
            held = "a" * 24
            headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: held,
                       review_page.SAVE_ATTEMPT_HEADER: "c" * 32}
            status, body = self.post(review_page.PAGE_PATH, form.replace("wide", "compact"),
                                     origin=f"http://127.0.0.1:{self.port}", headers=headers)
            self.assertEqual(status, 202, body)
            self.assertTrue(self.server.send_holds.has_hold(held))
            self.assertTrue(self.server.send_holds.send_now(held))
            status, _, result = self.held_result(f"{send_hold.HOLD_PATH}/{held}")
            self.assertEqual(status, 200, result)
            self.assertEqual(result["studio_url"], reply["studio_url"])
            _ = self.post(review_page.PAGE_PATH, form, headers={send_hold.REPLAY_HEADER: "1",
                                                               review_page.SAVE_ATTEMPT_HEADER: "b" * 32})
            save.assert_not_called()
            self.assertEqual(sent.call_count, 2)
            current = list_records.load(row.keeper, row.item.id)
            for label in ("wide", "compact"):
                words = f"Use the {label} layout."
                notice, = [entry.what for entry in current.log if isinstance(entry.what, list_records.PageFeedback)
                           and words in entry.what.words]
                self.assertIn(review_page.card_url(key), notice.words)
                self.assertIn("Answer", notice.words)
                self.assertEqual(notice.state, "sent")
                self.assertEqual(sum(words in call.args[2] for call in sent.call_args_list), 1)

    def test_an_old_question_file_is_closed_and_read_only_after_the_move(self) -> None:
        _, key, row = self.filed_studio_team_question()
        source = self.server.review_cache.get().records[key].source
        assert isinstance(source, review_items.QuestionSource)
        path, owner = source.record.path, staff.StaffId(key.split("/")[1])
        self.assertFalse(update_registration.list_question_path(path))
        record = update_registration.read_question_record(path, owner)
        self.assertEqual(record.status, "open")
        before = path.read_bytes()

        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})

        sources: list[Path] = []
        self.assertEqual(update_registration.selected_question_records([path], ("open",), None, sources, owner), [])
        self.assertIn(list_records.folder(row.keeper) / list_settings.ROUTES_FILE, sources)
        self.assertEqual(update_registration.read_question_record(path, owner).status, "closed")
        with self.assertRaisesRegex(update_registration.RegistrationFailure, "The old file is read only"):
            update_registration.write_question_record(record)
        self.assertEqual(path.read_bytes(), before)

    def test_a_withdrawn_change_opens_the_item_in_its_row(self) -> None:
        case, _, listed = self.filed_studio_team_question(changes=2)
        path, production = case.fixture.review_list, case.fixture.production
        change_review.save_item_link(path, "C1", listed.item.id, production)
        with patch.object(change_review, "_caller_name", return_value="fixture"):
            for row in ("C1", "C2"):
                self.assertTrue(change_review.withdraw_row(
                    path, row, "The change did not reach main.", datetime.now(UTC), production))
        folder = list_records.folder(listed.keeper)
        list_settings.write_routes(folder, {Family.CHANGES: Route.SOURCE})
        snapshot = review_page.build_snapshot(case.root)
        key = "page-owner/C1"
        self.assertEqual(snapshot.filed_item_url(case.root, key, include_done=True), "")
        history = change_move.read(key, path, list_records.load(listed.keeper, listed.item.id),
                                   change_review.review_routing((path,)).record)
        change_move.save(listed.keeper, listed.item.id, history, datetime.now(UTC))
        planned = family_move.PlannedRecord(key=key, path=str(path), digest="", item=listed.item.id,
                                            open=False, group="history")
        family_move.write_plan(family_move.Plan(Family.CHANGES, listed.keeper, (planned,)))
        list_settings.write_routes(folder, {Family.CHANGES: Route.MOVED})
        url = studio_page.PAGE_PATH + page_frame.list_item_fragment(listed.keeper, listed.item.number)
        self.assertEqual(snapshot.filed_item_url(case.root, key, include_done=True), url)
        self.assertEqual(snapshot.filed_item_url(case.root, "page-owner/C2", include_done=True), "")
        page = self.request(review_page.PAGE_PATH + "?" + urlencode({"filed": key}))
        self.assertEqual(cast(dict[str, str], json.loads(page.body))["url"], url)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            status, body = self.post(review_page.PAGE_PATH, case.body(key, "feedback", "Use blue."))
            self.assertEqual(status, 200, body)
            reply = cast(dict[str, object], json.loads(body))
            self.assertEqual((reply["applied"], reply["reason"], reply["words_saved"]), (False, "This item is already Done.", True))
            sent.assert_called_once()
            self.assertIn("Use blue.", cast(str, sent.call_args.args[2]))
