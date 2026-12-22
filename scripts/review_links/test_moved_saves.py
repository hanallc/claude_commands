"""Test old forms and late attachments across the change of route."""
from __future__ import annotations

import base64
import json
from dataclasses import replace
from typing import cast
from unittest.mock import patch
from urllib.parse import urlencode

from scripts.production import list_records, list_settings, staff, the_list, update_registration
from scripts.production.list_destination import ListDestination
from scripts.production.list_settings import Family, Route
from scripts.review_links import answer_sources, change_page, for_you_page, list_page, new_item_dialog
from scripts.review_links import review_actions, review_items, review_page, review_submissions, send_hold
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture
from scripts.review_links.test_review_submissions import PNG


class MovedSaveTests(ReviewLinksServerFixture):
    def test_release_saves_to_the_closed_item_after_the_move(self) -> None:
        case, key, row = self.filed_studio_team_question()
        form = case.body(key, "answer", "Keep this layout.")
        held = "d" * 24
        headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: held,
                   review_page.SAVE_ATTEMPT_HEADER: "e" * 32}
        with self.list_stop():
            status, body = self.post(review_page.PAGE_PATH, form, origin=f"http://127.0.0.1:{self.port}", headers=headers)
            self.assertEqual(status, 202, body)
        before = the_list.close(row.keeper, row.item.id, "Finished the work.", source=case.fixture.unit.name,
                                assigned_to=the_list.ListCloseCaller(case.fixture.unit, True))
        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            self.assertTrue(self.server.send_holds.send_now(held))
            status, _, result = self.held_http("GET", f"{send_hold.HOLD_PATH}/{held}")
            self.assertEqual(status, 200, result)
            self.assertIn("reveal=1", str(result["studio_url"]))
            sent.assert_called_once()
            self.assertEqual(sent.call_args.args[0], before.owner)
        item = list_records.load(row.keeper, row.item.id)
        self.assertIs(item.state, list_records.ItemState.CLOSED)
        self.assertEqual((item.owner, item.marks), (before.owner, before.marks))
        notice, = [entry.what for entry in item.log if isinstance(entry.what, list_records.PageFeedback)]
        self.assertEqual(notice.request, held)
        self.assertIn("Keep this layout.", notice.words)

    def test_restart_sends_the_pending_message_once(self) -> None:
        case, key, row = self.filed_studio_team_question()
        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        with patch.object(list_page, "deliver"):
            status, body = self.post(review_page.PAGE_PATH, case.body(key, "answer", "Use blue."))
            self.assertEqual(status, 200, body)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            list_page.recover_pending(case.root)
            list_page.recover_pending(case.root)
            sent.assert_called_once()
            self.assertIn("Use blue.", cast(str, sent.call_args.args[2]))
        item = list_records.load(row.keeper, row.item.id)
        notice, = [entry.what for entry in item.log if isinstance(entry.what, list_records.PageFeedback)]
        self.assertEqual(notice.state, "sent")

    def test_closed_record_files_one_task(self) -> None:
        case, _, row = self.filed_studio_team_question()
        key = case.question("Choose the other layout.")
        path = case.question_path(key)
        record = update_registration.read_question_record(path)
        update_registration.write_question_record(replace(record, status="closed"))
        original = path.read_bytes()
        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        form = case.body(key, "answer", "Use green.")
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            status, body = self.post(review_page.PAGE_PATH, form)
            self.assertEqual(status, 200, body)
            self.assertEqual(self.post(review_page.PAGE_PATH, form), (status, body))
            sent.assert_called_once()
            self.assertEqual(sent.call_args.args[0], row.keeper)
        item, = [item for item in the_list.records(row.keeper) if item.id != row.item.id]
        self.assertIn(f"L{item.number}", cast(dict[str, str], json.loads(body))["studio_url"])
        assert isinstance(item.report, list_records.ListReport)
        self.assertEqual(item.report.words.count("Use green."), 1)
        self.assertIn("Answer", item.report.words)
        self.assertIn(review_page.card_url(key), item.report.words)
        self.assertEqual(path.read_bytes(), original)

    def test_close_item_keeps_the_refusal_open(self) -> None:
        case, _, row = self.filed_studio_team_question()
        record = case.file_refusal(case.fixture.unit)
        key = review_items.question_record_key(record)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        identity = f"L{route.destination.number}"
        before = list_records.load(row.keeper, identity)
        card = "close-refusal/" + key.split("/", 1)[1] + "/" + update_registration.staff_question_exchange_id(record.item)
        form = urlencode({"card": card, "token": self.server.new_item_token})
        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        with (patch.object(self.server, "review_cache", cache),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent):
            for _ in range(2):
                status, body = self.post(for_you_page.CLEAR_PATH, form, origin=f"http://127.0.0.1:{self.port}")
                self.assertEqual(status, 200, body)
                self.assertIn(identity, cast(dict[str, str], json.loads(body))["studio_url"])
            sent.assert_called_once()
        after = list_records.load(row.keeper, identity)
        self.assertEqual((after.state, after.marks, after.owner), (before.state, before.marks, before.owner))
        notice, = [entry.what for entry in after.log if isinstance(entry.what, list_records.PageFeedback)]
        self.assertIn("Close item", notice.words)
        self.assertIn(review_page.card_url(key), notice.words)

    def test_late_screenshot_uses_the_original_submission(self) -> None:
        case, _, row = self.filed_studio_team_question()
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, row.keeper),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = self.staged_legacy_question(request)
        original = saved.path.read_bytes()
        record = update_registration.read_question_record(saved.path)
        review_actions.ensure_submission_list_item(saved.address)
        item, = [item for item in the_list.records(row.keeper) if item.id != row.item.id]
        moved = answer_sources.moved_question(record, item, ListDestination(row.keeper, item.number),
                                             staff.snapshot(), was_open=True)
        the_list.save_moved_history(row.keeper, item.id, moved)
        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        scoped = new_item_dialog.read_submission_key(saved.key)
        for expected in (review_submissions.ScreenshotAttachment.ATTACHED,
                         review_submissions.ScreenshotAttachment.ALREADY_ATTACHED):
            self.assertIs(review_submissions.attach_submission_screenshot(scoped, base64.b64decode(PNG)), expected)
        current = update_registration.read_question_record(list_records.item_store(row.keeper).path(item.id))
        self.assertIn(review_submissions.PAGE_SCREENSHOT, update_registration.review_submission(current).images)
        self.assertEqual(saved.path.read_bytes(), original)
