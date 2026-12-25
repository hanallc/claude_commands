"""Repeat a stored List press after the secret file of the pages changed."""

from __future__ import annotations

import base64
import json
import time
from http.client import HTTPConnection
from typing import cast
from unittest.mock import patch
from urllib.parse import SplitResult, parse_qs, urlencode

from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import list_records, staff, the_list
from scripts.review_links import (
    change_browser, change_page, go_ledger, list_page, receipt_alert, save_receipts, send_hold, serve,
    studio_page, unapplied_saves,
)
from scripts.review_links.review_links_test_support import (
    ReviewLinksServerFixture, capture_sender, setUpModule as setUpModule,
)

WORDS = "Use the wide layout."


class StoredSignatureTests(ReviewLinksServerFixture):
    def press(self, path: str, body: str) -> str:
        """Press a button and return the ID of the stored press."""
        hold = send_hold.new_hold_id()
        headers = {"Content-Type": "application/x-www-form-urlencoded", send_hold.REQUEST_HEADER: hold}
        status, _, result = self.held_http("POST", path, body.encode(), headers=headers)
        self.assertEqual((status, result.get("hold")), (202, hold), result)
        return hold

    def write_secret(self, text: str) -> None:
        _ = (change_page.console_folder(self.root) / change_page.BROWSER_MANIFEST).write_text(text, encoding="utf-8")

    def tell_form(self, keeper: staff.StaffRow, item: list_records.ListItem, action: str = "tell") -> str:
        request, token = list_page.signed_item_request(list_page.ListRecord(keeper.id, item), list_page.form_secret(self.root))
        return urlencode({"keeper": keeper.id, "id": item.id, "request": request, "token": token,
                          "action": action, "words": WORDS, "until": ""})

    def test_a_checked_press_applies_after_the_secret_changed(self) -> None:
        _ = change_page.console_folder(self.root)
        keeper, _, item, ask, go = self.go_fixture()
        go += "&" + urlencode({"words": WORDS})
        secret = (change_page.console_folder(self.root) / change_page.BROWSER_MANIFEST).read_text(encoding="utf-8")
        with capture_sender("send_message"), patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
            for path, body in ((studio_page.PAGE_PATH, self.tell_form(keeper, item)), (go_ledger.GO_PATH, go)):
                with self.subTest(path=path):
                    with self.list_stop():
                        hold = self.press(path, body)
                        self.write_secret(json.dumps({"token": "secret after " + path, "initial": ""}))
                    status, _, result = self.held_result(f"{send_hold.HOLD_PATH}/{hold}")
                    self.assertEqual(status, 200, result)
                    self.assertIsNot(result.get("applied"), False, result)
                    self.write_secret(secret)
        saved = list_records.load(keeper.id, item.id)
        self.assertIn(WORDS, [notice.words for notice in the_list.feedback_requests(saved).values()])
        closed, = (entry for entry in saved.asks if entry.ask_id == ask.ask_id)
        self.assertEqual(go_ledger.read(self.root, closed.go_id).get("feedback"), WORDS)

    def test_a_checked_no_applies_after_the_secret_changed(self) -> None:
        _ = change_page.console_folder(self.root)
        keeper, _, item, ask, body = self.go_fixture()
        with capture_sender("send_message"), self.list_stop():
            hold = self.press(go_ledger.GO_NO_PATH, body)
            self.write_secret("{")
        status, _, result = self.held_result(f"{send_hold.HOLD_PATH}/{hold}")
        self.assertEqual(status, 200, result)
        closed, = (entry for entry in list_records.load(keeper.id, item.id).asks if entry.ask_id == ask.ask_id)
        self.assertIsInstance(closed.status, list_records.GoClosedNo)

    def test_a_checked_no_applies_when_the_secret_changes_before_its_first_run(self) -> None:
        _ = change_page.console_folder(self.root)
        keeper, _, item, ask, body = self.go_fixture()
        apply_post = serve.ReviewLinksHandler.apply_post
        stored: list[str] = []

        def change_secret_first(handler: serve.ReviewLinksHandler, route: SplitResult) -> None:
            stored.extend(self.server.send_holds.open_saves())
            self.write_secret(json.dumps({"token": "another secret", "initial": ""}))
            apply_post(handler, route)

        hold = send_hold.new_hold_id()
        headers = {"Content-Type": "application/x-www-form-urlencoded", send_hold.REQUEST_HEADER: hold}
        with (capture_sender("send_message"), patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
              patch.object(serve.ReviewLinksHandler, "apply_post", change_secret_first)):
            status, _, result = self.held_http("POST", go_ledger.GO_NO_PATH, body.encode(), headers=headers)
            self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
        self.assertEqual((status, stored), (200, [hold]), result)
        closed, = (entry for entry in list_records.load(keeper.id, item.id).asks if entry.ask_id == ask.ask_id)
        self.assertIsInstance(closed.status, list_records.GoClosedNo)

    def test_a_checked_no_status_answers_after_the_secret_changed(self) -> None:
        _ = change_page.console_folder(self.root)
        _, _, _, _, body = self.go_fixture()
        with capture_sender("send_message"), patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
            with self.list_stop():
                hold = self.press(go_ledger.GO_NO_PATH, body)
            self.assertEqual(self.held_result(f"{send_hold.HOLD_PATH}/{hold}")[0], 200)
            with self.list_stop():
                hold = self.press(go_ledger.GO_NO_PATH, body + "&" + urlencode({"delivery-mode": "status"}))
                self.write_secret("{")
            status, _, result = self.held_result(f"{send_hold.HOLD_PATH}/{hold}")
        self.assertEqual(status, 200, result)
        self.assertIn("words_delivery", result)

    def test_checked_words_without_a_go_are_kept_after_the_secret_changed(self) -> None:
        _ = change_page.console_folder(self.root)
        _, _, _, _, body = self.go_fixture()
        body += "&" + urlencode({"words": WORDS, "delivery-mode": "unsent"})
        secret = (change_page.console_folder(self.root) / change_page.BROWSER_MANIFEST).read_text(encoding="utf-8")
        with capture_sender("send_message"), patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
            with self.list_stop():
                hold = self.press(go_ledger.GO_PATH, body)
                self.write_secret("{")
            status, _, result = self.held_result(f"{send_hold.HOLD_PATH}/{hold}")
            receipt = save_receipts.check(go_ledger.GO_PATH, {}, body.encode(), hold)
        self.assertEqual(status, 200, result)
        self.assertIsInstance(receipt, send_hold.Done)
        self.write_secret(secret)
        self.assertIsInstance(list_page.unsent_go_note(self.root, self.root, body), unapplied_saves.Note)

    def test_a_wrong_token_is_refused_before_the_store_in_a_list_stop(self) -> None:
        keeper, _, item, _, go = self.go_fixture()
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        with self.list_stop():
            for path, body in ((studio_page.PAGE_PATH, self.tell_form(keeper, item)), (go_ledger.GO_PATH, go), (go_ledger.GO_NO_PATH, go)):
                with self.subTest(path=path):
                    wrong = urlencode({key: value[0] for key, value in parse_qs(body, keep_blank_values=True).items()} | {"token": "wrong"})
                    status, _, result = self.held_http("POST", path, wrong.encode(), headers=headers)
                    self.assertEqual((status, result.get("reason")), (400, "the List token does not match this page"))
            self.assertEqual(self.server.send_holds.open_saves(), {})

    def test_a_press_without_a_check_stays_open_and_keeps_its_words(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "save.retry_seconds=1\n")
        _ = change_page.console_folder(self.root)
        keeper, _, item, _, go = self.go_fixture()
        secret = (change_page.console_folder(self.root) / change_page.BROWSER_MANIFEST).read_text(encoding="utf-8")
        before = list_records.load(keeper.id, item.id)
        go += "&" + urlencode({"words": WORDS})
        for path, body in ((studio_page.PAGE_PATH, self.tell_form(keeper, item)),
                           (studio_page.PAGE_PATH, self.tell_form(keeper, item, "queue-start")),
                           (go_ledger.GO_PATH, go), (go_ledger.GO_NO_PATH, go)):
            for changed in (json.dumps({"token": "another secret", "initial": ""}), "{"):
                with self.subTest(path=path, action=parse_qs(body).get("action"), changed=changed):
                    kept: list[bool] = []
                    keep = serve.ReviewLinksHandler.keep_unproved

                    def record(handler: serve.ReviewLinksHandler, error: ValueError, *, results: list[bool] = kept) -> bool:
                        results.append(keep(handler, error))
                        return results[-1]

                    with patch.object(serve.ReviewLinksHandler, "keep_unproved", record):
                        with patch.object(change_browser, "browser_manifest", side_effect=PermissionError("Not readable.")):
                            hold = self.press(path, body)
                        self.write_secret(changed)
                        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
                        while len(kept) < 2:
                            self.assertLess(time.monotonic(), deadline, "The server did not repeat the press.")
                            time.sleep(0.01)
                        self.assertTrue(all(kept))
                    self.assertEqual(list_records.load(keeper.id, item.id), before)
                    file = self.root / send_hold.HOLD_FOLDER / f"{hold}.json"
                    saved = cast(send_hold.PendingFile, json.loads(file.read_text(encoding="utf-8")))
                    self.assertEqual(parse_qs(base64.b64decode(saved["body"]).decode())["words"], [WORDS])
                    with (patch.object(receipt_alert, "_late", return_value=True),
                          patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
                        receipt_alert.check_saves(self.server.send_holds, stopped=False)
                    alert.assert_called_once()
                    self.assertEqual(cast(str, alert.call_args.args[0]), keeper.id)
                    self.write_secret(secret)
                    self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
                    file.unlink()
                    self.server.send_holds = self.new_holds()

    def new_holds(self) -> serve.StudioSendHolds:
        return serve.StudioSendHolds(self.root / send_hold.HOLD_FOLDER,
                                     send_hold.replay_to(self.server.bound_address, self.port))

    def test_a_kept_press_applies_when_the_secret_is_good_again(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "save.retry_seconds=1\n")
        _ = change_page.console_folder(self.root)
        keeper, _, item, _, _ = self.go_fixture()
        body = self.tell_form(keeper, item)
        with capture_sender("send_message"), patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
            with patch.object(change_browser, "browser_manifest", side_effect=PermissionError("Not readable.")):
                hold = self.press(studio_page.PAGE_PATH, body)
            self.assertEqual(self.held_result(f"{send_hold.HOLD_PATH}/{hold}")[0], 200)
        notices = the_list.feedback_requests(list_records.load(keeper.id, item.id)).values()
        self.assertEqual([notice.words for notice in notices], [WORDS])

    def test_a_request_without_the_proof_of_the_store_changes_nothing(self) -> None:
        keeper, _, item, _, go = self.go_fixture()
        before = list_records.load(keeper.id, item.id)
        host = f"127.0.0.1:{self.port}"
        for path, body in ((studio_page.PAGE_PATH, self.tell_form(keeper, item)), (go_ledger.GO_PATH, go), (go_ledger.GO_NO_PATH, go)):
            wrong = urlencode({key: value[0] for key, value in parse_qs(body, keep_blank_values=True).items()} | {"token": "wrong"})
            for headers, expected in (({}, 400), ({send_hold.REPLAY_HEADER: "1"}, 503),
                                      ({send_hold.REPLAY_HEADER: "1", send_hold.REPLAY_PROOF_HEADER: "a" * 24 + "." + "0" * 64}, 503)):
                with self.subTest(path=path, headers=headers):
                    connection = HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)
                    self.addCleanup(connection.close)
                    connection.request("POST", path, wrong, {"Host": host, "Origin": f"http://{host}",
                                                             "Content-Type": "application/x-www-form-urlencoded", **headers})
                    response = connection.getresponse()
                    self.assertEqual(response.status, expected, response.read())
        self.assertEqual(list_records.load(keeper.id, item.id), before)
