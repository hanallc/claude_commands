"""Exercise the stored request and the producer delivery together."""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode

from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import list_records, staff, the_list
from scripts.review_links import (
    go_ledger, list_page, review_link, review_page, save_receipts, send_hold, studio_page, unapplied_saves,
)
from scripts.review_links.review_links_test_support import (
    ReviewLinksServerFixture, capture_sender, setUpModule as setUpModule,
)


class UnappliedTests(ReviewLinksServerFixture):
    def prepare_server(self) -> None:
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        _ = self.enterContext(patch.object(review_link, "review_root", return_value=self.root))

    def submit(self, path: str, body: str, request: str) -> tuple[int, dict[str, object]]:
        headers = {"Content-Type": "application/x-www-form-urlencoded", send_hold.REQUEST_HEADER: request}
        status, _, result = self.held_http("POST", path, body.encode(), headers=headers)
        return status, result

    def test_changed_go_keeps_one_message_until_the_new_answer(self) -> None:
        self.prepare_server()
        keeper, unit, item, ask, body = self.go_fixture()
        reason = "it now includes the new alert."
        the_list.withdraw_ask(keeper.id, item.id, ask.ask_id, reason, caller=keeper)
        current = the_list.add_ask(keeper.id, item.id, kind=list_records.AskKind.GO, target=unit.id,
                                   what="Merge the alert.", why="The change needs your Go.",
                                   config=False, requester=keeper.id, source="morty")
        words = "Also add <free space> of the Mac."
        request = send_hold.new_hold_id()
        form = body + "&" + urlencode({"words": words})
        with capture_sender("send_message") as send:
            status, result = self.submit(go_ledger.GO_PATH, form, request)
            self.assertEqual((status, result.get("applied")), (200, False), result)
            _ = self.submit(go_ledger.GO_PATH, form, request)
            send.assert_called_once()
            self.assertIn(words, str(send.call_args))
            self.assertIn("Go", str(send.call_args))
        saved = list_records.load(keeper.id, item.id)
        self.assertEqual(the_list.open_asks(saved), (current,))
        self.assertEqual(self.go_ledger_records(), [])
        self.assertEqual(list(the_list.feedback_requests(saved)), [request])
        shown = unapplied_saves.note_html(keeper.id, item.id)
        self.assertIn("Your Go at", shown)
        self.assertIn(reason, shown)
        self.assertIn("&lt;free space&gt;", shown)
        token = list_page.signed_token(list_page.form_secret(self.root), keeper.id, item.id,
                                       go_ledger.token_prefix(current.ask_id))
        fields = {key: value[0] for key, value in parse_qs(body).items()}
        _ = list_page.save_go_no(self.root, urlencode({**fields, "ask": current.ask_id, "token": token}))
        self.assertEqual(unapplied_saves.note_html(keeper.id, item.id), "")

    def test_closed_item_keeps_the_edit_after_a_stop(self) -> None:
        self.prepare_server()
        keeper, item = self.list_keeper_item("First title")
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((keeper,))))
        request, token = list_page.signed_item_request(list_page.ListRecord(keeper.id, item), list_page.form_secret(self.root))
        words = "Second title"
        form = urlencode(dict(keeper=keeper.id, id=item.id, request=request, token=token,
                              action="edit-title", words=json.dumps([item.title, words]), until=""))
        closed = the_list.close(keeper.id, item.id, "Work complete.", source="morty")
        with self.assertRaises(the_list.ActionChanged) as refusal:
            _ = list_page.save_action(self.root, form)
        hold = send_hold.new_hold_id()
        note = unapplied_saves.keep(self.root, parse_qs(form), hold, "Edit title", str(refusal.exception), datetime.now(UTC))
        _ = the_list.save_feedback(keeper.id, item.id, note.feedback())
        self.assertIsInstance(save_receipts.check(studio_page.PAGE_PATH, {}, form.encode(), hold), send_hold.Partly)
        with capture_sender("send_message") as send:
            list_page.recover_pending(self.root)
            list_page.recover_pending(self.root)
            send.assert_called_once()
            self.assertIn(words, str(send.call_args))
        saved = list_records.load(keeper.id, item.id)
        self.assertEqual((saved.state, saved.title), (closed.state, item.title))
        self.assertIn(words, unapplied_saves.note_html(keeper.id, item.id))
        self.assertEqual(save_receipts.check(studio_page.PAGE_PATH, {}, form.encode(), hold),
                         send_hold.Done(note.reply(), kept=True))

    def test_changed_review_question_preserves_the_conversation(self) -> None:
        self.prepare_server()
        case, key, row = self.filed_studio_team_question()
        words = "Keep the wide layout."
        form = case.body(key, "answer", words) + "&revision=" + "0" * 64
        with capture_sender("send_message") as send:
            status, result = self.submit(review_page.PAGE_PATH, form, send_hold.new_hold_id())
            self.assertEqual((status, result.get("applied")), (200, False), result)
            send.assert_called_once()
            self.assertIn(str(row.item.producer), str(send.call_args))
        saved = list_records.load(row.keeper, row.item.id)
        self.assertEqual((saved.state, saved.conversation), (row.item.state, row.item.conversation))
        feedback, = the_list.feedback_requests(saved).values()
        self.assertEqual((feedback.action, feedback.form_words), ("not-applied", words))
        self.assertIn(words, unapplied_saves.note_html(row.keeper, saved.id))
        page = self.server.review_cache.get()
        inline = page.body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', inline)
        assert shown is not None
        answer = "Use the compact layout."
        current = case.body(key, "answer", answer) + "&" + urlencode({"revision": shown[1].decode()})
        with capture_sender("send_to_staff") as delivery:
            status, reply = self.post(review_page.PAGE_PATH, current)
            self.assertEqual(status, 200, reply)
            delivery.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
            self.assert_studio_question_message(delivery, row, answer)
        self.assertEqual(unapplied_saves.note_html(row.keeper, saved.id), "")
        detail = self.studio_detail(row.keeper, saved).body.decode()
        self.assertIn("nate ·", detail)
        self.assertIn(words, detail)

    def test_disk_error_retries_the_original_edit(self) -> None:
        self.prepare_server()
        keeper, item = self.list_keeper_item("First title")
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((keeper,))))
        request, token = list_page.signed_item_request(list_page.ListRecord(keeper.id, item), list_page.form_secret(self.root))
        form = urlencode(dict(keeper=keeper.id, id=item.id, request=request, token=token,
                              action="edit-title", words=json.dumps([item.title, "New title"]), until=""))
        hold = send_hold.new_hold_id()
        delay = conf.read_or_repository("review_links", missing_keys_from_repository=True).whole("save.retry_seconds")
        started = time.monotonic()
        with patch.object(the_list, "save_title", side_effect=OSError("The disk is full.")):
            status, result = self.submit(studio_page.PAGE_PATH, form, hold)
            self.assertEqual(status, 503, result)
        self.assertEqual(list_records.load(keeper.id, item.id).title, item.title)
        result_after_retry = self.server.send_holds.result(hold, wait=TEST_HANG_GUARD_SECS)
        assert isinstance(result_after_retry, send_hold.HeldResponse)
        self.assertEqual(result_after_retry.status, 200, result_after_retry.body)
        self.assertGreaterEqual(time.monotonic() - started, delay)
        saved = list_records.load(keeper.id, item.id)
        self.assertEqual(saved.title, "New title")
        self.assertFalse(the_list.feedback_requests(saved))
