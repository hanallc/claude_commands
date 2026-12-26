"""Exercise the stored request and the producer delivery together."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import cast
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode

from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import list_records, staff, the_list
from scripts.review_links import (
    change_page, go_ledger, list_page, new_item, review_actions, review_items, review_link, review_page, save_receipts, send_hold,
    serve, staff_names, studio_page, unapplied_saves,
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

    def restart_server(self, root: Path) -> serve.ReviewLinksServer:
        """Start a second server on the same root and wait for the end of its recovery."""
        recovered = Event()

        def last_recovery(_root: Path, *, stopping: Callable[[], bool]) -> None:
            del stopping
            recovered.set()

        with patch.object(new_item, "recover_scheduled_notices", side_effect=last_recovery):
            restarted = self.enterContext(serve.ReviewLinksServer(("127.0.0.1", 0), root))
            self.assertTrue(recovered.wait(TEST_HANG_GUARD_SECS), "The start did not finish its recovery.")
        return restarted

    def test_changed_go_keeps_one_message_until_the_new_answer(self) -> None:
        self.prepare_server()
        keeper, unit, item, ask, body = self.go_fixture()
        reason = "it now includes the new alert."
        the_list.withdraw_ask(keeper.id, item.id, ask.ask_id, reason, caller=keeper)
        other = the_list.add_ask(keeper.id, item.id, kind=list_records.AskKind.GO, target=keeper.id,
                                 what="Check the page.", why="Check the labels.", config=False,
                                 requester=keeper.id, source="morty")
        current = the_list.add_ask(keeper.id, item.id, kind=list_records.AskKind.GO, target=unit.id,
                                   what="Merge the alert.", why="The change needs your Go.",
                                   config=False, requester=keeper.id, source="morty")
        other_token = list_page.signed_token(list_page.form_secret(self.root), keeper.id, item.id,
                                             go_ledger.token_prefix(other.ask_id))
        fields = {key: value[0] for key, value in parse_qs(body).items()}
        other_body = urlencode({**fields, "ask": other.ask_id, "token": other_token})
        _ = list_page.save_go_no(self.root, other_body)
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
        self.assertEqual(list(the_list.feedback_requests(saved)), [f"{other.ask_id}-no", request])
        shown = unapplied_saves.note_html(keeper.id, item.id)
        note = unapplied_saves.find(self.root, request)
        assert isinstance(note, unapplied_saves.Note)
        self.assertEqual(note.replacement, current.ask_id)
        _ = list_page.save_go_no(self.root, other_body, replay=True)
        self.assertEqual(shown, unapplied_saves.note_html(keeper.id, item.id))
        self.assertIn("Your Go at", shown)
        self.assertIn(reason, shown)
        self.assertIn("&lt;free space&gt;", shown)
        token = list_page.signed_token(list_page.form_secret(self.root), keeper.id, item.id,
                                       go_ledger.token_prefix(current.ask_id))
        _ = list_page.save_go_no(self.root, urlencode({**fields, "ask": current.ask_id, "token": token}))
        self.assertEqual(unapplied_saves.note_html(keeper.id, item.id), "")

    def test_a_note_shows_the_picture_of_its_words(self) -> None:
        note = unapplied_saves.Note(staff.StaffId("morty"), "L1", "1", "1", "Go", "2026-12-01T10:00:00+00:00", unapplied_saves.UNSAVED_REASON,
                                    "", f"Image: /old/pasted/{'0' * 20}.png", staff.StaffId("sdlc"), "", "", "")
        with patch.object(unapplied_saves, "_item_notes", return_value=(note,)):
            shown = unapplied_saves.note_html("morty", "L1")
        self.assertNotIn("/old/pasted", shown)
        self.assertIn("Picture not found", shown)

    def test_words_of_a_lost_go_reach_the_producer_once(self) -> None:
        self.prepare_server()
        keeper, _unit, item, _ask, body = self.go_fixture()
        words = "Keep the <old> notes."
        lost = body + "&" + urlencode({"words": words, "delivery-mode": "lost"})
        code, reply, _ = self.post_go(body + "&" + urlencode({"words": words}))
        self.assertEqual(code, 200, reply)
        saved = list_records.load(keeper.id, item.id)
        before = list(the_list.feedback_requests(saved))
        record, = self.go_ledger_records()
        ledger = record.parent

        def refused(form: str, expected: int) -> None:
            self.assertEqual(self.post(go_ledger.GO_PATH, form)[0], expected)
            self.assertEqual(unapplied_saves.note_html(keeper.id, item.id), "")
            self.assertEqual(save_receipts.check(go_ledger.GO_PATH, {}, lost.encode(), ""), save_receipts.NotDone())

        with (capture_sender("send_message") as send,
              patch.object(the_list, "give_go", side_effect=AssertionError("The words are not a Go."))):
            refused(lost, 400)
            moved = ledger.rename(ledger.with_name("moved-ledger"))
            with self.assertRaises(FileNotFoundError):
                _ = list_page.keep_lost_go_words(self.root, self.root, lost)
            _ = moved.rename(ledger)
            record.unlink()
            refused(body + "&delivery-mode=lost", 400)
            send.assert_not_called()
            for _ in range(2):
                code, reply = self.post(go_ledger.GO_PATH, lost)
                self.assertEqual(code, 200, reply)
                self.assertIs(cast(dict[str, object], json.loads(reply))["applied"], False)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0], f"staff:{keeper.id}")
            self.assertIn("The action was not applied. The server lost the record of this Go. The ask stays closed. "
                          + "Open a new ask if the work still needs a Go.\n" + words, str(cast(object, send.call_args.args[2])))
        current = list_records.load(keeper.id, item.id)
        self.assertEqual((current.asks, current.state), (saved.asks, saved.state))
        self.assertEqual(self.go_ledger_records(), [])
        added = [notice for request, notice in the_list.feedback_requests(current).items() if request not in before]
        self.assertEqual([(notice.action, notice.recipient, notice.state) for notice in added],
                         [("not-applied", keeper.id, "sent")])
        self.assertRegex(unapplied_saves.note_html(keeper.id, item.id),
                         r"Your Go at [^<]+ was not applied\.</strong> The server lost its record\.\n"
                         + "You wrote: “Keep the &lt;old&gt; notes.”")
        entry, = (entry for entry in list_page.records() if entry.item.id == item.id)
        self.assertNotIn("Go sent to", list_page.ask_boxes(entry, "secret", staff_names.StaffNames(staff.snapshot()),
                                       list_page.AnswerLinks(entry.keeper, list_page.ListLinks.empty(entry.keeper), 0)))
        receipt = save_receipts.check(go_ledger.GO_PATH, {}, lost.encode(), "")
        assert isinstance(receipt, save_receipts.Done)
        self.assertTrue(receipt.kept)

    def test_unsent_go_words_of_a_closed_item_reach_the_producer_once(self) -> None:
        self.prepare_server()
        keeper, unit, item, _, body = self.go_fixture()
        choice = the_list.add_ask(keeper.id, item.id, kind=list_records.AskKind.CHOICE, target=unit.id, what="Which view?",
                                  why="The page has two views.", config=False, requester=keeper.id, source=keeper.name,
                                  details=list_records.ChoiceDetails(("Keep", "Undo"), "The team updates the page.")).ask
        token = list_page.signed_token(list_page.form_secret(self.root), keeper.id, item.id, go_ledger.token_prefix(choice.ask_id))
        answer = urlencode({**{name: value for name, (value,) in parse_qs(body).items()}, "ask": choice.ask_id, "token": token,
                            "answer": "Undo"})

        def form(words: str, base: str = body) -> str:
            return base + "&" + urlencode({"words": words})

        unsent = "&delivery-mode=unsent"
        self.assertEqual(self.post_go(form("These words are saved."))[0], 200)
        for refused in (form("These words are saved."), body):
            self.assertEqual(self.post(go_ledger.GO_PATH, refused + unsent)[0], 400)
        self.assertEqual(unapplied_saves.note_html(keeper.id, item.id), "")
        waiting = form("Show both views.", answer)
        with capture_sender("send_message") as send:
            for _ in range(2):
                self.assertEqual(self.post(go_ledger.GO_PATH, waiting + unsent)[0], 200)
                self.assertEqual(list_page.go_words_states(self.root, self.root, [waiting]), ["unsaved"], "nate can press again.")
                self.assertEqual(list_page.closed_go_items(self.root, [waiting]), [False])
                self.assertEqual(list_page.go_words_fields(self.root, [waiting, "keeper=x"]), [True, True])
            send.assert_called_once()
        _ = the_list.close(keeper.id, item.id, "The work is done.", source=keeper.name)
        self.assertEqual(list_page.go_words_states(self.root, self.root, [waiting]), ["delivered"])
        self.assertEqual(list_page.closed_go_items(self.root, [waiting, "keeper=x"]), [True, False])
        self.assertEqual(list_page.go_words_fields(self.root, [waiting, "keeper=x"]), [False, True])
        with patch.object(list_records, "load", side_effect=OSError("The item is unreadable.")):
            self.assertEqual(list_page.closed_go_items(self.root, [waiting]), [False])
            self.assertEqual(list_page.go_words_fields(self.root, [waiting]), [True])
        saved = list_records.load(keeper.id, item.id)
        self.assertIs(saved.state, list_records.ItemState.CLOSED)
        other = "The saved Go does not have these words. The words do not change it."
        cases = ((form("Keep the <old> notes."), "other", other), (form("Keep the logs."), "other", other),
                 (form("Use the old view.", answer), "unsaved",
                  "The action was not applied. The server did not save it. These words do not count as a Go or an answer."))
        for signed, state, text in cases:
            words = parse_qs(signed)["words"][0]
            with (self.subTest(words=words), capture_sender("send_message") as send,
                  patch.object(the_list, "give_go", side_effect=AssertionError("The words are not a Go."))):
                self.assertEqual(list_page.go_words_states(self.root, self.root, [signed]), [state])
                self.assertEqual(save_receipts.check(go_ledger.GO_PATH, {}, (signed + unsent).encode(), ""), save_receipts.NotDone())
                for _ in range(2):
                    code, reply = self.post(go_ledger.GO_PATH, signed + unsent)
                    self.assertEqual(code, 200, reply)
                    self.assertIs(cast(dict[str, object], json.loads(reply))["applied"], False)
                send.assert_called_once()
                self.assertEqual(send.call_args.args[0], f"staff:{keeper.id}")
                self.assertIn(f"{text}\n{words}", str(cast(object, send.call_args.args[2])))
                self.assertEqual(list_page.go_words_states(self.root, self.root, [signed]), ["delivered"])
                self.assertIsInstance(save_receipts.check(go_ledger.GO_PATH, {}, (signed + unsent).encode(), ""), save_receipts.Done)
        current = list_records.load(keeper.id, item.id)
        self.assertEqual((current.asks, current.state), (saved.asks, saved.state))
        entry, = (entry for entry in list_page.records(include_closed=True) if entry.item.id == item.id)
        shown = list_page.render_item_detail(self.root, entry, status=change_page.DeliveryStatus(self.root),
                                             review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        for text in ("Your words are not in the saved Go.</strong> \nYou wrote: “Keep the &lt;old&gt; notes.”",
                     "Your words are not in the saved Go.</strong> \nYou wrote: “Keep the logs.”",
                     "Your Undo was not applied.</strong> The server did not save it.\nYou wrote: “Use the old view.”"):
            self.assertIn(text, shown)

    def test_a_lost_go_shows_without_words_and_ends_each_status_request(self) -> None:
        self.prepare_server()
        keeper, unit, item, ask, body = self.go_fixture()
        given = body + "&" + urlencode({"words": "Keep the old notes."})
        token = list_page.signed_token(list_page.form_secret(self.root), keeper.id, "L999999", go_ledger.token_prefix(ask.ask_id))
        removed = urlencode({**{name: value for name, (value,) in parse_qs(body).items()}, "id": "L999999", "token": token})
        self.assertEqual(list_page.go_words_states(self.root, self.root, [body, removed]), ["unsaved", "unsaved"])
        self.assertEqual(self.post_go(given)[0], 200)

        def shown() -> str:
            entry, = (entry for entry in list_page.records() if entry.item.id == item.id)
            return list_page.ask_boxes(entry, "secret", staff_names.StaffNames(staff.snapshot()),
                                       list_page.AnswerLinks(entry.keeper, list_page.ListLinks.empty(entry.keeper), 0))

        def states() -> list[list_page.GoWordsState]:
            return list_page.go_words_states(self.root, self.root, [given, "keeper=x"])

        self.assertIn("Go sent to", shown())
        self.assertIn(states(), (["waiting", "unknown"], ["delivered", "unknown"]))
        record, = self.go_ledger_records()
        saved = record.read_bytes()
        moved = record.parent.rename(record.parent.with_name("moved-ledger"))
        self.assertIn("Go sent to", shown(), "A missing folder is no loss.")
        self.assertEqual(states(), ["unknown", "unknown"])
        _ = moved.rename(record.parent)
        record.unlink()
        self.assertRegex(shown(), r"Your Go at [^<]+ was not applied\.</strong> The server lost its record\.</div>")
        self.assertNotIn("Go sent to", shown())
        self.assertEqual(states(), ["lost", "unknown"])
        for mode in ("status", "retry"):
            form = given + "&delivery-mode=" + mode
            code, reply = self.post(go_ledger.GO_PATH, form)
            self.assertEqual((code, json.loads(reply)), (200, {"words_receipt": True, "words_delivery": "lost"}))
            self.assertEqual(save_receipts.check(go_ledger.GO_PATH, {}, form.encode(), ""),
                             save_receipts.Done({"words_receipt": True, "words_delivery": "lost"}))
        _ = record.write_bytes(saved)
        go_id = next(entry.go_id for entry in list_records.load(keeper.id, item.id).asks if entry.ask_id == ask.ask_id)
        _ = the_list.start_go(keeper.id, item.id, ask.ask_id, go_id, caller=unit.id)
        record.unlink()
        self.assertNotIn("not applied", shown(), "The team started the Go before the loss.")

    def test_a_lost_answer_stays_an_answer(self) -> None:
        self.prepare_server()
        keeper, unit, item, _ask, _body = self.go_fixture()
        approval = the_list.add_ask(keeper.id, item.id, kind=list_records.AskKind.APPROVAL, target=unit.id, what="Approve the page.",
                                    why="Check the page.", config=False, requester=keeper.id, source="morty")
        choice = the_list.add_ask(keeper.id, item.id, kind=list_records.AskKind.CHOICE, target=unit.id, what="Which view?",
                                  why="The report has two views.", config=False, requester=keeper.id, source="morty",
                                  details=list_records.ChoiceDetails(("Keep", "Undo"), "The team updates the report.")).ask
        for ask, answer, text in ((approval, "", "nate pressed Approved on"), (choice, "Undo", "nate pressed Undo on")):
            with self.subTest(kind=ask.kind):
                token = list_page.signed_token(list_page.form_secret(self.root), keeper.id, item.id,
                                               go_ledger.token_prefix(ask.ask_id))
                form = urlencode({"keeper": keeper.id, "id": item.id, "ask": ask.ask_id, "token": token,
                                  "page": list_page.PAGE_PATH, "words": "Keep the notes.", **({"answer": answer} if answer else {})})
                before = set(self.go_ledger_records())
                self.assertEqual(self.post_go(form)[0], 200)
                record, = set(self.go_ledger_records()) - before
                record.unlink()
                with capture_sender("send_message") as send:
                    if answer:
                        wrong = form.replace("answer=Undo", "answer=Keep") + "&delivery-mode=lost"
                        self.assertEqual(self.post(go_ledger.GO_PATH, wrong)[0], 400)
                        send.assert_not_called()
                    self.assertEqual(self.post(go_ledger.GO_PATH, form + "&delivery-mode=lost")[0], 200)
                message = str(cast(object, send.call_args.args[2]))
                self.assertIn(text, message)
                self.assertIn("The item has this " + ("answer" if answer else "approval"), message)
                self.assertNotIn("not applied", message)
                self.assertNotIn("not applied", unapplied_saves.note_html(keeper.id, item.id))

    def test_lost_go_note_ends_with_a_later_go(self) -> None:
        self.prepare_server()
        keeper, unit, item, _ask, body = self.go_fixture()
        given = body + "&" + urlencode({"words": "Keep the old notes."})
        self.assertEqual(self.post_go(given)[0], 200)
        record, = self.go_ledger_records()
        record.unlink()
        with capture_sender("send_message"):
            self.assertEqual(self.post(go_ledger.GO_PATH, given + "&delivery-mode=lost")[0], 200)
        self.assertIn("was not applied", unapplied_saves.note_html(keeper.id, item.id))
        later = the_list.add_ask(keeper.id, item.id, kind=list_records.AskKind.GO, target=unit.id, what="Merge it again.",
                                 why="The first Go is gone.", config=False, requester=keeper.id, source="morty")
        _ = the_list.give_go(keeper.id, item.id, later.ask_id, "later-go", source="nate")
        for _ in range(2):
            unapplied_saves.clear(self.root, keeper.id, item.id, later.ask_id)
            self.assertEqual(unapplied_saves.note_html(keeper.id, item.id), "")
            entry, = (entry for entry in list_page.records() if entry.item.id == item.id)
            boxes = list_page.ask_boxes(entry, "secret", staff_names.StaffNames(staff.snapshot()),
                                       list_page.AnswerLinks(entry.keeper, list_page.ListLinks.empty(entry.keeper), 0))
            self.assertEqual(boxes.count("Go sent to"), 1, "Only the later Go shows as sent.")

    def test_words_of_a_running_go_reach_the_producer_without_a_note(self) -> None:
        self.prepare_server()
        keeper, unit, item, ask, body = self.go_fixture()
        given = body + "&" + urlencode({"words": "Keep the old notes."})
        self.assertEqual(self.post_go(given)[0], 200)
        go_id = next(entry.go_id for entry in list_records.load(keeper.id, item.id).asks if entry.ask_id == ask.ask_id)
        _ = the_list.start_go(keeper.id, item.id, ask.ask_id, go_id, caller=unit.id)
        record, = self.go_ledger_records()
        record.unlink()
        with capture_sender("send_message") as send:
            self.assertEqual(self.post(go_ledger.GO_PATH, given + "&delivery-mode=lost")[0], 200)
        send.assert_called_once()
        message = str(cast(object, send.call_args.args[2]))
        self.assertIn("The team has the Go. The server lost these words.\nKeep the old notes.", message)
        self.assertNotIn("not applied", message)
        self.assertEqual(unapplied_saves.note_html(keeper.id, item.id), "")

    def test_closed_ask_and_moved_review_keep_separate_notes(self) -> None:
        self.prepare_server()
        keeper, unit, item, ask, body = self.go_fixture()
        approval = the_list.add_ask(keeper.id, item.id, kind=list_records.AskKind.APPROVAL, target=unit.id,
                                    what="Approve the page.", why="Check the page.", config=False,
                                    requester=keeper.id, source="morty")
        closed = the_list.close(keeper.id, item.id, "Work complete.", source="morty")
        assert isinstance(closed.closed, datetime)
        folder = self.root / unapplied_saves.FOLDER
        folder.mkdir(exist_ok=True)
        bad = folder / ("bad." + send_hold.new_hold_id() + ".json")
        _ = bad.write_text("{")
        fields = parse_qs(body)
        fields["ask"] = [approval.ask_id]
        reason = "This ask is no longer open."
        first = unapplied_saves.keep(self.root, fields, send_hold.new_hold_id(),
                                      unapplied_saves.button_name(go_ledger.GO_PATH, fields), reason, closed.closed)
        self.assertEqual((first.reason, first.changed, first.action), (reason, closed.closed.isoformat(), "Approved"))
        self.assertNotIn("The request changed", unapplied_saves.note_html(keeper.id, item.id))
        review = {"row": ["page-owner/C1"], "studio_item": [f"{keeper.id}/{item.id}"], "feedback": ["Original item."]}
        next_note = unapplied_saves.keep(self.root, review, send_hold.new_hold_id(), "Works", reason,
                                          closed.closed + timedelta(seconds=1))
        self.assertIn("Original item.", unapplied_saves.note_html(keeper.id, item.id))
        self.assertEqual(unapplied_saves.find(self.root, first.hold), first)
        path = next(folder.glob(f"*.{next_note.hold}.json"))
        _ = path.write_text("[]")
        self.assertIn(reason, unapplied_saves.note_html(keeper.id, item.id))
        unapplied_saves.clear(self.root, keeper.id, item.id, ask.ask_id)
        self.assertEqual(unapplied_saves.find(self.root, first.hold), first)

    def test_closed_item_keeps_the_edit_after_a_stop(self) -> None:
        self.prepare_server()
        for action, words in (("edit-title", "Second title"), ("schedule", "Check the new alert.")):
            for stop in ("note", "delivery"):
                with self.subTest(action=action, stop=stop):
                    self.check_closed_save(action, words, stop)

    def check_closed_save(self, action: str, words: str, stop: str) -> None:
        keeper, item = self.list_keeper_item("First title")
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((keeper,))))
        request, token = list_page.signed_item_request(list_page.ListRecord(keeper.id, item), list_page.form_secret(self.root))
        fields = dict(keeper=keeper.id, id=item.id, request=request, token=token,
                      action=action, words=json.dumps([item.title, words]), until="")
        if action == "schedule":
            fields.update(words="", schedule_words=words, until=(datetime.now(UTC) + timedelta(days=2)).isoformat(timespec="seconds"))
        form = urlencode(fields)
        closed = the_list.close(keeper.id, item.id, "Work complete.", source="morty")
        with self.assertRaises(the_list.ActionChanged):
            _ = list_page.save_action(self.root, form)
        hold = send_hold.new_hold_id()
        host = f"127.0.0.1:{self.port}"
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Origin": f"http://{host}", "Host": host}
        with self.server.send_holds.direct(studio_page.PAGE_PATH, headers, form.encode(), hold, token_checked=True) as stored:
            self.assertIsInstance(stored, send_hold.DirectSave)
        self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))

        def restart() -> serve.StudioSendHolds:
            holds = serve.StudioSendHolds(self.root / send_hold.HOLD_FOLDER,
                                          send_hold.replay_to(self.server.bound_address, self.port))
            self.server.send_holds = holds
            holds.recover()
            return holds

        interrupted = Event()
        finish = unapplied_saves.finish

        def interrupt(note: unapplied_saves.Note, deliver: Callable[[review_actions.ListFeedbackDelivery], None]) -> None:
            if stop == "delivery":
                _ = finish(note, deliver)
            interrupted.set()
            raise OSError("Stop before the result write.")

        with capture_sender("send_message") as send:
            with patch.object(unapplied_saves, "finish", interrupt):
                holds = restart()
                self.assertTrue(interrupted.wait(TEST_HANG_GUARD_SECS), holds.result(hold, wait=0))
                self.assertTrue(holds.stop_when_idle(TEST_HANG_GUARD_SECS))
            if stop == "note":
                self.assertIsInstance(save_receipts.check(studio_page.PAGE_PATH, {}, form.encode(), hold), send_hold.Partly)
            result = restart().result(hold, wait=TEST_HANG_GUARD_SECS)
            assert isinstance(result, send_hold.HeldResponse), result
            self.assertEqual(result.status, 200, result.body)
            list_page.recover_pending(self.root)
            list_page.recover_pending(self.root)
            send.assert_called_once()
            self.assertIn(words, str(send.call_args))
        saved = list_records.load(keeper.id, item.id)
        self.assertEqual((saved.state, saved.title), (closed.state, item.title))
        self.assertEqual(list(the_list.feedback_requests(saved)), [request])
        self.assertIn(words, unapplied_saves.note_html(keeper.id, item.id))
        note = unapplied_saves.find(self.root, hold)
        assert isinstance(note, unapplied_saves.Note)
        self.assertEqual(save_receipts.check(studio_page.PAGE_PATH, {}, form.encode(), hold),
                         send_hold.Done(note.reply(), kept=True))

    def test_unconfirmed_producer_message_does_not_delay_the_item(self) -> None:
        self.prepare_server()
        keeper, item = self.list_keeper_item("First title")
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((keeper,))))
        request, token = list_page.signed_item_request(list_page.ListRecord(keeper.id, item), list_page.form_secret(self.root))
        fields = dict(keeper=keeper.id, id=item.id, request=request, token=token, action="edit-title", until="")
        old = urlencode({**fields, "words": json.dumps(["Older title", "Kept title"])})
        hold = send_hold.new_hold_id()
        with patch.object(change_page, "send_once",
                          return_value=[change_page.UnconfirmedDelivery(keeper.id, "The sender has not confirmed delivery.")]):
            status, result = self.submit(studio_page.PAGE_PATH, old, hold)
            self.assertEqual((status, result.get("applied")), (200, False), result)
            feedback, = the_list.feedback_requests(list_records.load(keeper.id, item.id)).values()
            self.assertEqual((feedback.state, feedback.form_words), ("pending", "Kept title"))
            request, token = list_page.signed_item_request(
                list_page.ListRecord(keeper.id, list_records.load(keeper.id, item.id)), list_page.form_secret(self.root))
            new = urlencode({**fields, "request": request, "token": token,
                             "words": json.dumps([item.title, "Second title"])})
            status, result = self.submit(studio_page.PAGE_PATH, new, send_hold.new_hold_id())
            self.assertEqual((status, result.get("title")), (200, "Second title"), result)
        with capture_sender("send_message") as send:
            # The start of the server reads the message from the item. The later retry sends no copy.
            list_page.recover_pending(self.root, send_notice=self.server.deliver_list_notice)
            self.server.resend_list_words()
            send.assert_called_once()
            self.assertIn("Kept title", str(send.call_args))

    def test_start_without_delivery_sends_the_item_message_later(self) -> None:
        self.prepare_server()
        keeper, item = self.list_keeper_item("First title")
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((keeper,))))
        request, token = list_page.signed_item_request(list_page.ListRecord(keeper.id, item), list_page.form_secret(self.root))
        form = urlencode(dict(keeper=keeper.id, id=item.id, request=request, token=token, action="edit-title", until="",
                              words=json.dumps(["Older title", "Kept title"])))
        with patch.object(change_page, "send_once",
                          return_value=[change_page.UnconfirmedDelivery(keeper.id, "The sender has not confirmed delivery.")]):
            status, result = self.submit(studio_page.PAGE_PATH, form, send_hold.new_hold_id())
            self.assertEqual((status, result.get("applied")), (200, False), result)
            restarted = self.restart_server(self.root)
            restarted.resend_list_words()
        with capture_sender("send_message") as send:
            restarted.resend_list_words()
            restarted.resend_list_words()
            send.assert_called_once()
            self.assertIn("Kept title", str(send.call_args))
        feedback, = the_list.feedback_requests(list_records.load(keeper.id, item.id)).values()
        self.assertEqual(feedback.state, "sent")

    def test_start_without_delivery_sends_the_review_message_later(self) -> None:
        case = self.review_fixture(changes=1)
        with patch.object(review_link, "review_root", return_value=case.root):
            fields = parse_qs(case.body("page-owner/C1", "feedback", "Keep the old note."))
            note = unapplied_saves.keep(case.root, fields, send_hold.new_hold_id(), "Send feedback",
                                        "The item changed.", datetime.now(UTC))
            with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed()):
                self.assertFalse(unapplied_saves.finish(note, list_page.deliver))
                # A later answer on the row removes the note. The message must still reach the producer.
                unapplied_saves.clear_review(case.root, note.row)
                restarted = self.restart_server(case.root)
                restarted.retry_review_words()
            with capture_sender("send_message") as send:
                restarted.retry_review_words()
                restarted.retry_review_words()
                send.assert_called_once()
                self.assertIn("Keep the old note.", str(send.call_args))

    def test_start_sends_the_words_of_an_older_review_receipt_later(self) -> None:
        case = self.review_fixture(changes=1)
        with patch.object(review_link, "review_root", return_value=case.root):
            item, = review_items.read(case.root, members=staff.snapshot(), reply_target="page-owner/C1")
            _ = review_actions.save_action_feedback(
                item, "decline", "Decline", "Keep the old label.", lambda _delivery: "declined",
                change_page.DeliveryStatus(case.root), revision="")
            keys: list[str] = []
            results: list[change_page.DeliveryOutcome] = [
                change_page.DeliveryUnconfirmed(needs_staff_receipt=True)]

            def send(_recipient: staff.StaffId, _sender: str, message: str, *, key: str,
                     purpose: str = "") -> change_page.DeliveryOutcome:
                self.assertEqual(purpose, "")
                self.assertIn("Keep the old label.", message)
                keys.append(key)
                return results[-1]

            with patch.object(change_page, "send_to_staff", side_effect=send):
                restarted = self.restart_server(case.root)
                self.assertEqual(len(keys), 1)
                results.append(change_page.DeliveryConfirmed())
                restarted.retry_review_words()
                restarted.retry_review_words()
            self.assertEqual(keys, [keys[0]] * 2)

    def test_start_keeps_an_unreadable_review_message_for_a_later_read(self) -> None:
        case = self.review_fixture(changes=1)
        with patch.object(review_link, "review_root", return_value=case.root):
            fields = parse_qs(case.body("page-owner/C1", "feedback", "Keep the old note."))
            note = unapplied_saves.keep(case.root, fields, send_hold.new_hold_id(), "Send feedback",
                                        "The item changed.", datetime.now(UTC))
            with patch.object(change_page, "send_to_staff",
                              return_value=change_page.DeliveryUnconfirmed(needs_staff_receipt=True)):
                self.assertFalse(unapplied_saves.finish(note, list_page.deliver))
            unapplied_saves.clear_review(case.root, note.row)
            with capture_sender("send_message") as send:
                with patch.object(change_page, "stored_record", side_effect=OSError("The file does not open.")):
                    restarted = self.restart_server(case.root)
                    restarted.retry_review_words()
                send.assert_not_called()
                restarted.retry_review_words()
                restarted.retry_review_words()
                send.assert_called_once()
                self.assertIn("Keep the old note.", str(send.call_args))

    def test_failed_item_delivery_at_the_start_does_not_stop_the_later_items(self) -> None:
        self.prepare_server()
        keeper, first = self.list_keeper_item("First title")
        members = staff.StaffSnapshot((keeper,))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=members))
        _ = self.enterContext(patch.object(staff, "authority_snapshot", return_value=members))
        second = the_list.add(keeper.id, "Second title", owner=list_records.UnassignedOwner.NATE, source="nate", changes={})
        with patch.object(change_page, "send_once",
                          return_value=[change_page.UnconfirmedDelivery(keeper.id, "The sender has not confirmed delivery.")]):
            for item in (first, second):
                request, token = list_page.signed_item_request(list_page.ListRecord(keeper.id, item),
                                                               list_page.form_secret(self.root))
                form = urlencode(dict(keeper=keeper.id, id=item.id, request=request, token=token, action="edit-title",
                                      until="", words=json.dumps(["Older title", f"Kept {item.id}"])))
                status, result = self.submit(studio_page.PAGE_PATH, form, send_hold.new_hold_id())
                self.assertEqual((status, result.get("applied")), (200, False), result)
        tried: list[str] = []
        deliver = list_page.deliver_with_outcome

        def fail_first(delivery: review_actions.ListFeedbackDelivery) -> change_page.DeliveryOutcome:
            tried.append(delivery.identity)
            if len(tried) == 1:
                raise RuntimeError("The sender stopped.")
            return deliver(delivery)

        with capture_sender("send_message") as send:
            with patch.object(list_page, "deliver_with_outcome", side_effect=fail_first):
                restarted = self.restart_server(self.root)
            self.assertCountEqual(tried, (first.id, second.id))
            send.assert_called_once()
            self.assertIn(f"Kept {tried[1]}", str(send.call_args))
            restarted.resend_list_words()
            restarted.resend_list_words()
            self.assertEqual(send.call_count, 2)
            self.assertIn(f"Kept {tried[0]}", str(send.call_args))

    def test_missing_record_keeps_the_key_of_the_first_send(self) -> None:
        for held in (False, True):
            for restart in (False, True):
                with self.subTest(held=held, restart=restart):
                    self.check_missing_record(held, restart)

    def check_missing_record(self, held: bool, restart: bool) -> None:
        """The producer gets the words at the first send, but the result does not confirm it."""
        case = self.review_fixture(changes=1)
        with patch.object(review_link, "review_root", return_value=case.root):
            fields = parse_qs(case.body("page-owner/C1", "feedback", "Keep the old note."))
            note = unapplied_saves.keep(case.root, fields, send_hold.new_hold_id(), "Send feedback",
                                        "The item changed.", datetime.now(UTC))
            received: dict[str, str] = {}
            results: list[change_page.DeliveryOutcome] = [change_page.DeliveryUnconfirmed(held=held)]

            def send(recipient: staff.StaffId, _sender: str, message: str, *, key: str) -> change_page.DeliveryOutcome:
                self.assertEqual(recipient, note.producer)
                _ = received.setdefault(key, message)
                return results[-1]

            missing = review_items.ReviewRecordMissing("This item is no longer on the list.")
            with patch.object(change_page, "send_to_staff", side_effect=send):
                self.assertFalse(unapplied_saves.finish(note, list_page.deliver))
                with patch.object(review_items, "read_reply_target", side_effect=missing):
                    self.assertFalse(unapplied_saves.finish(note, list_page.deliver))
                    results.append(change_page.DeliveryConfirmed())
                    with patch.object(staff, "delivery_recorded", return_value=held):
                        if restart:
                            self.restart_server(case.root).retry_review_words()
                        _ = unapplied_saves.finish(note, list_page.deliver)
                    self.assertTrue(unapplied_saves.finish(note, list_page.deliver))
            message, = received.values()
            self.assertIn("Keep the old note.", message)

    def test_missing_record_without_a_first_send_survives_a_restart(self) -> None:
        case = self.review_fixture(changes=1)
        missing = review_items.ReviewRecordMissing("This item is no longer on the list.")
        with (patch.object(review_link, "review_root", return_value=case.root),
              patch.object(review_items, "read_reply_target", side_effect=missing)):
            fields = parse_qs(case.body("page-owner/C1", "feedback", "Keep the old note."))
            for durable in (False, True):
                with self.subTest(durable=durable):
                    note = unapplied_saves.keep(case.root, fields, send_hold.new_hold_id(), "Send feedback",
                                                str(missing), datetime.now(UTC))
                    with patch.object(change_page, "send_to_staff",
                                      return_value=change_page.DeliveryUnconfirmed(held=durable, kept=durable)):
                        self.assertEqual(unapplied_saves.finish(note, list_page.deliver), durable)
                    with capture_sender("send_message") as send:
                        restarted = self.restart_server(case.root)
                        restarted.retry_review_words()
                    messages = self.sent_messages(send).get(f"staff:{note.producer}", [])
                    self.assertEqual(len(messages), 0 if durable else 1, messages)
                    self.assertTrue(all("Keep the old note." in message for message in messages))
                    self.assertTrue(unapplied_saves.finish(note, list_page.deliver))

    def test_kept_repair_completes_the_browser_request(self) -> None:
        self.prepare_server()
        _, fields, hold = self.held_repair()
        _ = the_list.close(staff.StaffId(fields["keeper"]), fields["id"], "Complete.", source="morty")
        with capture_sender("send_message") as send:
            self.assertTrue(self.server.send_holds.send_now(hold))
            result = self.server.send_holds.result(hold, wait=TEST_HANG_GUARD_SECS)
            assert isinstance(result, send_hold.HeldResponse), result
            self.assertEqual(result.status, 200, result.body)
            self.assertIn("Not fixed", str(send.call_args))
            reply = cast(dict[str, object], json.loads(result.body))
            self.assertEqual(reply["not_fixed_receipt"], {"request": fields["request"], "state": "delivered"})

    def test_review_without_a_list_item_keeps_one_comment(self) -> None:
        case = self.review_fixture(changes=1)
        proposal, _ = case.decisions()
        with patch.object(review_link, "review_root", return_value=case.root):
            for key in (proposal, "page-owner/C1"):
                with self.subTest(key=key), capture_sender("send_message") as send:
                    before = review_items.read_reply_target(case.root, key, staff.snapshot())
                    fields = parse_qs(case.body(key, "feedback", "Keep the old note."))
                    note = unapplied_saves.keep(case.root, fields, send_hold.new_hold_id(), "Send feedback",
                                                "The item changed.", datetime.now(UTC))
                    for _ in range(2):
                        _ = unapplied_saves.finish(note, list_page.deliver)
                    after = review_items.read_reply_target(case.root, key, staff.snapshot())
                    self.assertEqual(before.state, after.state)
                    self.assertEqual([event.words for event in after.log if "Keep the old note." in event.words],
                                     [note.message("The item changed.")])
                    self.assertIn("Reason: The item changed.", note.message(note.reason))
                    send.assert_called_once()
                    self.assertIn("Reason: The item changed.", str(send.call_args))
                    self.assertIn(before.owner, str(send.call_args))

    def test_review_words_go_to_the_producer_after_a_restart(self) -> None:
        case = self.review_fixture(changes=1)
        with patch.object(review_link, "review_root", return_value=case.root):
            fields = parse_qs(case.body("page-owner/C1", "feedback", "Keep the old note."))
            note = unapplied_saves.keep(case.root, fields, send_hold.new_hold_id(), "Send feedback",
                                        "The item changed.", datetime.now(UTC))
            with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed()):
                self.assertFalse(unapplied_saves.finish(note, list_page.deliver))
            with capture_sender("send_message") as send:
                change_page.recover_pending(change_page.DeliveryStatus(case.root))
                send.assert_called_once()
                self.assertIn("Keep the old note.", str(send.call_args))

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
            self.assertEqual((status, result.get("hold")), (202, hold), result)
        self.assertEqual(list_records.load(keeper.id, item.id).title, item.title)
        result_after_retry = self.server.send_holds.result(hold, wait=TEST_HANG_GUARD_SECS)
        assert isinstance(result_after_retry, send_hold.HeldResponse)
        self.assertEqual(result_after_retry.status, 200, result_after_retry.body)
        self.assertGreaterEqual(time.monotonic() - started, delay)
        saved = list_records.load(keeper.id, item.id)
        self.assertEqual(saved.title, "New title")
        self.assertFalse(the_list.feedback_requests(saved))
