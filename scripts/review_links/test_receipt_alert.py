"""A held save gives its producer one alert after one hour."""
from __future__ import annotations

import base64
import json
import os
import time
from collections.abc import Callable
from contextlib import redirect_stderr
from dataclasses import replace
from functools import partial
from io import StringIO
from pathlib import Path
from typing import Literal, cast, override
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from scripts.build_queue import kill_action
from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import change_review, list_records, staff, the_list
from scripts.review_links import (
    change_page, console_tune, go_ledger, images, list_page, new_item_dialog, page_frame, receipt_alert,
    review_actions, review_items, review_page, review_submissions, send_hold, serve,
)
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture, setUpModule as setUpModule
from scripts.review_links.server_test_support import started_review_server
from scripts.review_links.test_send_hold import Replays

START = 1800000000.0
WORDS = "Keep these private words."
HELD = change_page.DeliveryUnconfirmed(needs_staff_receipt=True, held=True)


def message(title: str, source: Path, row: str, recipients: str, where: str) -> str:
    return (f"{title}\nList: {source}\nRow: {row}\nRecipient: {recipients}\n"
            + "Last error: The sender has not confirmed delivery.\n"
            + f"The user's answer is saved {where}. Read it there. No second message goes out.")


def set_alert_hour() -> None:
    _ = write_config_fixture(conf.path("review_links"), "save.receipt_alert_minutes=60\nunrouted_alert_recipient=unrouted-alerts\n")


class ReceiptAlertTests(ReviewLinksServerFixture):
    def test_message_receipts_and_old_holds(self) -> None:
        keeper = self.configure_list_keeper()
        item = the_list.add(keeper.id, "The title", owner=keeper.id, source="nate", changes={})
        for case in ("item", "change", "old", "early", "retry", "duty"):
            with self.subTest(case=case):
                source = list_records.folder(keeper.id) / f"{item.id}.md" if case == "item" else self.root / case
                row = item.id if case == "item" else "C1"
                page = change_page.ReviewPage(source, source.parent, (row,), "")
                self.check_message(case, keeper, page, row)

    def check_message(self, case: str, keeper: staff.StaffRow, page: change_page.ReviewPage, row: str) -> None:
        status = change_page.DeliveryStatus(self.root)
        recipient = staff.StaffId("missing-owner") if case == "duty" else keeper.id
        watcher = change_page.DeliveryStatus(self.root)
        receipt_alert.check_messages(watcher)
        tracked = case in ("old", "retry")
        if tracked:
            delivery, _ = review_actions.save_unapplied_words(case, recipient, "Title", "Feedback", WORDS,
                                                              lambda notice: "saved", status, revision="")
            assert isinstance(delivery, change_page.MessageDelivery)
            page, row, attempt = delivery.page, delivery.row, delivery.attempt
        else:
            if case != "item":
                _ = page.review_list.write_text("Change")
            attempt = status.begin(page, row, "verdict", recipients=(recipient,))
            delivery = change_page.MessageDelivery(page, row, (recipient,), WORDS, attempt)
        target = replace(keeper, duties=(staff.Duty.UNROUTED_ALERTS,))
        set_alert_hour()
        with (patch.object(time, "time", return_value=START) as clock,
              patch.object(staff, "delivery_recorded", return_value=False) as recorded,
              patch.object(change_page, "send_to_staff", return_value=replace(HELD, kept=True)) as sent,
              patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
            change_page.deliver(delivery, status)
            path = status.closeout_path(page, row)
            fields = status.closeout_fields(page, row)
            dispatch = fields.get("review_dispatch")
            if tracked:
                assert dispatch is not None
                self.assertEqual(dispatch.get("held_at"), START)
            else:
                self.assertFalse(status.slots(page, row).intents())
            status = watcher
            start = START
            if case == "old":
                assert dispatch is not None
                _ = dispatch.pop("held_at")
                status.write_closeout(path, fields)
                start += 7200
                clock.return_value = start
                status = change_page.DeliveryStatus(self.root)
            receipt_alert.check_messages(status)
            clock.return_value = start + 3599
            receipt_alert.check_messages(status)
            alert.assert_not_called()
            recorded.return_value = case == "early"
            clock.return_value = start + 3600
            if case == "duty":
                with staff.supplied_snapshot(staff.StaffSnapshot((replace(target, name="nate"),))):
                    receipt_alert.check_messages(status)
                alert.assert_not_called()
            previous = alert.call_args
            if case == "retry":
                alert.return_value = change_page.DeliveryUnconfirmed()
                receipt_alert.check_messages(status)
                alert.assert_called_once()
                previous = alert.call_args
                alert.reset_mock()
                alert.return_value = change_page.DeliveryConfirmed()
            members = (target,)
            if case == "retry":
                successor = replace(target, id=staff.StaffId("other-producer"), name="other")
                members = (replace(target, kind="unit", duties=()), successor)
            with staff.supplied_snapshot(staff.StaffSnapshot(members)):
                receipt_alert.check_messages(status)
                receipt_alert.check_messages(status)
            restarted = change_page.DeliveryStatus(self.root)
            receipt_alert.check_messages(restarted)
            change_page.deliver(delivery, restarted)
            if case == "early":
                alert.assert_not_called()
            else:
                where = "in the item" if tracked or case == "item" else "with the change"
                text = message("Change review delivery needs attention", page.review_list, row, recipient, where)
                alert.assert_called_once_with(keeper.id, change_page.SENDER, text, purpose="alert",
                                              key=change_page.review_delivery_key(page.review_list, row, attempt, purpose="receipt"))
                if case == "retry":
                    self.assertEqual(alert.call_args, previous)
            recorded.return_value = True
            if case == "old":
                with patch.object(restarted, "finish_intent_locked", side_effect=OSError("Write interrupted.")):
                    receipt_alert.check_messages(restarted)
                self.assertTrue(restarted.slots(page, row).intents())
            receipt_alert.check_messages(restarted)
            self.assertFalse(restarted.slots(page, row).intents())
            sent.assert_called_once()

    def test_change_attempts_keep_separate_receipts_and_the_saved_page(self) -> None:
        case = self.review_fixture(changes=1)
        page = change_page.ReviewPage(case.fixture.review_list, case.fixture.production, ("C1",), "test-form")
        status = case.status
        set_alert_hour()
        keeper = self.configure_list_keeper()
        recipients = (keeper.id, case.fixture.showrunner_id, case.fixture.unit.id)
        watcher = change_page.DeliveryStatus(case.root)
        receipt_alert.check_messages(watcher)
        validation = status.begin(page, "C1", "validation", "Check this.", recipients=recipients)
        verdict = status.begin(page, "C1", "verdict", recipients=recipients, linked_verdict=True)
        attempts = ((validation, "Check this."), (verdict, "Works."))
        with (patch.object(time, "time", return_value=START) as clock,
              patch.object(staff, "delivery_recorded", return_value=False),
              patch.object(change_page, "send_to_staff", side_effect=[
                  replace(HELD, kept=True), change_page.DeliveryConfirmed(), change_page.DeliveryConfirmed()
              ] * 2) as sent,
              patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
            for attempt, words in attempts:
                change_page.deliver(change_page.MessageDelivery(page, "C1", recipients, words, attempt), status)
            base = change_page.render(page, status)
            self.assertEqual(change_page.render(page, status, delivery_attempt=verdict, delivery_row="C1"), base)
            clock.return_value = START + 3600
            receipt_alert.check_messages(watcher)
            receipt_alert.check_messages(watcher)
            self.assertCountEqual([(call.args[0], call.args[2]) for call in sent.call_args_list],
                                  [(target, words) for target in recipients for _, words in attempts])
            self.assertCountEqual([call.kwargs["key"] for call in alert.call_args_list],
                                  [change_page.review_delivery_key(page.review_list, "C1", attempt, purpose="receipt")
                                   for attempt, _ in attempts])

    def test_change_failure_and_question_keep_the_held_recipient(self) -> None:
        cases: tuple[tuple[Literal["verdict", "validation", "question"], bool], ...] = (
            ("verdict", True), ("verdict", False), ("validation", True), ("question", True),
        )
        for kind, kept in cases:
            with self.subTest(kind=kind, kept=kept):
                case = self.review_fixture(changes=1)
                page = change_page.ReviewPage(case.fixture.review_list, case.fixture.production, ("C1",), "test-form")
                status = case.status
                set_alert_hour()
                if kind == "question":
                    form = dict(row="C1", token=page.token, outcome="question", feedback="Which groups?")
                    delivery = change_page.submit(page, urlencode(form), status)
                    assert isinstance(delivery, change_page.MessageDelivery)
                    held = delivery.recipients[0]
                    _ = self.map_list_recipient(held)
                else:
                    held = self.configure_list_keeper().id
                    recipients = (held, case.fixture.unit.id)
                    attempt = status.begin(page, "C1", kind, WORDS, recipients=recipients)
                    delivery = change_page.MessageDelivery(page, "C1", recipients, WORDS, attempt)
                with (patch.object(time, "time", return_value=START) as clock,
                      patch.object(staff, "delivery_recorded", return_value=False),
                      patch.object(change_page, "send_to_staff", side_effect=[
                          replace(HELD, kept=kept), RuntimeError("Offline.")]) as sent,
                      patch.object(change_page, "alert_delivery_failures") as failed,
                      patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
                    change_page.deliver(delivery, status)
                    if kind == "question":
                        failed.assert_not_called()
                        self.assertFalse(status.slots(page, delivery.row).intents())
                    else:
                        failed.assert_called_once()
                        self.assertEqual(failed.call_args.args[0], [change_page.DeliveryFailure(case.fixture.unit.id, "Offline.")])
                    clock.return_value = START + 3599
                    receipt_alert.check_messages(status)
                    alert.assert_not_called()
                    clock.return_value = START + 3600
                    receipt_alert.check_messages(status)
                    receipt_alert.check_messages(status)
                    alert.assert_called_once()
                    self.assertIn(f"Recipient: {held}\n", cast(str, alert.call_args.args[2]))
                    self.assertEqual(sent.call_count, len(delivery.recipients))

    def test_linked_feedback_alerts_the_item_producer(self) -> None:
        case = self.review_fixture(changes=1)
        set_alert_hour()
        keeper = self.configure_list_keeper()
        item = the_list.add(keeper.id, "Review the change", owner=keeper.id, source="nate", changes={})
        change = next(entry for entry in review_items.read(case.root) if isinstance(entry.source, review_items.ChangeSource))
        source = change.source
        assert isinstance(source, review_items.ChangeSource)
        linked = replace(source, row={**source.row, change_review.ITEM: item.id})
        runner = case.fixture.showrunner_id
        delivery, _ = review_actions.save_action_feedback(
            replace(change, source=linked, owner=runner), "feedback", "Feedback", WORDS,
            lambda notice: "saved", case.status, revision="")
        with (patch.object(time, "time", return_value=START) as clock,
              patch.object(staff, "delivery_recorded", return_value=False),
              patch.object(change_page, "send_to_staff", return_value=HELD),
              patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
            change_page.deliver(delivery, case.status)
            clock.return_value = START + 3600
            receipt_alert.check_messages(case.status)
            alert.assert_called_once()
            self.assertEqual(alert.call_args.args[0], keeper.id)

    def test_damaged_dispatch_keeps_its_watch_and_the_other_watches(self) -> None:
        set_alert_hour()
        keeper = self.configure_list_keeper()
        status = self.server.delivery_status
        with (patch.object(time, "time", return_value=START) as clock,
              patch.object(staff, "delivery_recorded", return_value=False),
              patch.object(change_page, "send_to_staff", return_value=HELD),
              patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
            paths: list[Path] = []
            for key in ("first", "second"):
                delivery, _ = review_actions.save_unapplied_words(key, keeper.id, "Title", "Feedback", WORDS,
                                                                  lambda notice: "saved", status, revision="")
                assert isinstance(delivery, change_page.MessageDelivery)
                change_page.deliver(delivery, status)
                paths.append(status.closeout_path(delivery.page, delivery.row))
            original = paths[0].read_bytes()
            fields = cast(dict[str, object], json.loads(original))
            _ = paths[0].write_text(json.dumps({**fields, "review_dispatch": "damaged"}))
            clock.return_value = START + 3600
            receipt_alert.check_messages(status)
            alert.assert_called_once()
            _ = paths[0].write_bytes(original)
            receipt_alert.check_messages(status)
            self.assertEqual(len({call.kwargs["key"] for call in alert.call_args_list}), 2)

    def test_new_go_hold_during_receipt_check_survives(self) -> None:
        set_alert_hour()
        keeper, unit, item, _, body = self.go_fixture()

        def send(target: staff.StaffId, *args: object, **options: object) -> change_page.DeliveryOutcome:
            del args, options
            return HELD if target == keeper.id else change_page.DeliveryUnconfirmed(needs_staff_receipt=True)

        with patch.object(time, "time", return_value=START) as clock:
            code, reply, _ = self.post_go(body, send_error=send)
            self.assertEqual(code, 200, reply)
            request = self.go_ledger_records()[0].stem
            added = False

            def received(target: staff.StaffId, key: str) -> bool:
                nonlocal added
                if target == keeper.id and not added:
                    added = True
                    _ = receipt_alert.send_list(keeper.id, item.id, request, (unit.id,), WORDS, key=key,
                                                kind=receipt_alert.ListSendKind.GO, root=self.root, pending_recipients=None)
                return target == keeper.id

            with (patch.object(staff, "delivery_recorded", side_effect=received),
                  patch.object(change_page, "send_to_staff", return_value=HELD),
                  patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
                receipt_alert.check_messages(self.server.delivery_status)
                clock.return_value = START + 3600
                receipt_alert.check_messages(self.server.delivery_status)
                alert.assert_called_once()
                self.assertIn(f"Recipient: {unit.id}\n", cast(str, alert.call_args.args[2]))

    def test_list_retry_remembers_each_success_and_discards_only_a_missing_item(self) -> None:
        keeper, unit, item, _, _ = self.go_fixture()
        source = list_records.folder(keeper.id) / f"{item.id}.md"
        request = uuid4().hex
        _ = the_list.save_feedback(keeper.id, item.id, list_records.PageFeedback(request, WORDS))
        key = change_page.review_delivery_key(source, item.id, request)
        with (patch.object(staff, "delivery_recorded", return_value=False),
              patch.object(change_page, "send_to_staff", side_effect=[
                  HELD, RuntimeError("Offline."), change_page.DeliveryConfirmed()]) as sent):
            for _ in range(3):
                _ = receipt_alert.send_list(keeper.id, item.id, request, (keeper.id, unit.id), WORDS, key=key,
                                            kind=receipt_alert.ListSendKind.FEEDBACK, root=self.root, pending_recipients=None)
            self.assertEqual([call.args[0] for call in sent.call_args_list], [keeper.id, unit.id, unit.id])
            saved, = self.root.glob(receipt_alert.LIST_WAIT + "*.json")
            original = saved.read_bytes()
            _ = source.write_text("Damaged record")
            receipt_alert.check_messages(self.server.delivery_status)
            self.assertEqual(saved.read_bytes(), original)
            source.unlink()
            receipt_alert.check_messages(self.server.delivery_status)
            self.assertEqual(list(self.root.glob(receipt_alert.LIST_WAIT + "*.json")), [])

    def test_go_keeps_pending_words_while_another_recipient_has_a_hold(self) -> None:
        keeper, unit, _, _, body = self.go_fixture()
        body += "&" + urlencode({"words": WORDS})

        def pending(target: staff.StaffId, *args: object, **options: object) -> change_page.DeliveryOutcome:
            del args, options
            return HELD if target == unit.id else change_page.DeliveryUnconfirmed()

        with patch.object(staff, "delivery_recorded", return_value=False):
            code, reply, first = self.post_go(body, send_error=pending)
            self.assertEqual(code, 200, reply)
            request = self.go_ledger_records()[0].stem
            self.assertCountEqual([call.args[0] for call in first.call_args_list], [keeper.id, unit.id])
            self.assertEqual(go_ledger.read(self.root, request).get("words_unconfirmed"), [keeper.id])
            with patch.object(change_page, "send_to_staff", side_effect=pending) as retry:
                _ = list_page.deliver_go(self.root, request, retry_words=True)
                self.assertEqual([call.args[0] for call in retry.call_args_list], [keeper.id])
                self.assertEqual(go_ledger.read(self.root, request).get("words_unconfirmed"), [keeper.id])
            with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as confirm:
                _ = list_page.deliver_go(self.root, request, retry_words=True)
                self.assertEqual(confirm.call_args_list, retry.call_args_list)
            entry = go_ledger.read(self.root, request)
            self.assertFalse(entry.get("words_unconfirmed"))
            self.assertEqual(entry["sent"], {keeper.id: True, unit.id: False})

    def test_go_waits_for_the_next_step_receipt_write(self) -> None:
        keeper, unit, item, _, body = self.go_fixture(waiting=True)
        code, reply, _ = self.post_go(body, send_error=lambda *args, **options: HELD)
        self.assertEqual(code, 200, reply)
        request = self.go_ledger_records()[0].stem
        with (patch.object(staff, "delivery_recorded", return_value=True),
              patch.object(change_page, "send_to_staff") as sent):
            with patch.object(the_list, "deliver_feedback", side_effect=OSError("Write failed.")):
                receipt_alert.check_messages(self.server.delivery_status)
            self.assertFalse(go_ledger.read(self.root, request)["sent"][keeper.id])
            receipt_alert.check_messages(self.server.delivery_status)
            _ = list_page.deliver_go(self.root, request, retry_words=True)
            self.assertEqual(go_ledger.read(self.root, request)["sent"], {keeper.id: True, unit.id: True})
            notices = the_list.feedback_requests(list_records.load(keeper.id, item.id))
            self.assertEqual(notices[the_list.go_next_step_request(request)].state, "sent")
            sent.assert_not_called()

    def test_list_feedback_and_go_wait_for_each_recipient(self) -> None:
        set_alert_hour()
        keeper, unit, item, _, body = self.go_fixture()
        source = list_records.folder(keeper.id) / f"{item.id}.md"
        def hold_message(*_args: object, **_kwargs: object) -> change_page.DeliveryOutcome:
            return HELD

        for go in (False, True):
            with (self.subTest(go=go), patch.object(time, "time", return_value=START) as clock,
                  patch.object(staff, "delivery_recorded", return_value=False) as recorded,
                  patch.object(change_page, "send_to_staff", return_value=HELD) as sent,
                  patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
                if go:
                    code, reply, first = self.post_go(body, send_error=hold_message)
                    self.assertEqual(code, 200, reply)
                    request = self.go_ledger_records()[0].stem
                    _ = list_page.deliver_go(self.root, request, retry_words=True)
                    recipients = sorted((keeper.id, unit.id))
                    self.assertEqual(sorted(cast(str, call.args[0]) for call in first.call_args_list), recipients)
                    sent.assert_not_called()
                else:
                    request = uuid4().hex
                    _ = the_list.save_feedback(keeper.id, item.id, list_records.PageFeedback(request, WORDS))
                    feedback = review_actions.ListFeedbackDelivery(keeper.id, item.id, request)
                    _ = list_page.deliver_with_outcome(feedback)
                    _ = list_page.deliver_with_outcome(feedback)
                    recipients = [keeper.id]
                    sent.assert_called_once()
                saved, = self.root.glob(receipt_alert.LIST_WAIT + "*.json")
                clock.return_value = START + 3599
                receipt_alert.check_messages(self.server.delivery_status)
                alert.assert_not_called()
                clock.return_value = START + 3600
                receipt_alert.check_messages(self.server.delivery_status)
                receipt_alert.check_messages(self.server.delivery_status)
                with started_review_server(("127.0.0.1", 0), self.root) as server:
                    server.retry_studio_notices()
                    restarted = server.delivery_status
                    receipt_alert.check_messages(restarted)
                title = "List Go needs attention" if go else "List feedback needs attention"
                text = message(title, source, item.id, ", ".join(recipients), "in the item")
                alert.assert_called_once_with(keeper.id, change_page.SENDER, text, purpose="alert",
                                              key=change_page.review_delivery_key(source, item.id, request, purpose="receipt"))
                recorded.return_value = True
                if go:
                    closed_ask = go_ledger.closed_ask

                    def finish_after_read(entry: go_ledger.GoRecord, *, for_delivery: bool = False
                                          ) -> tuple[staff.StaffId, list_records.ListItem, list_records.Ask] | None:
                        self.assertEqual(entry["sent"], {keeper.id: False, unit.id: False})
                        receipt_alert.check_messages(restarted)
                        self.assertTrue(all(go_ledger.read(self.root, request)["sent"].values()))
                        return closed_ask(entry, for_delivery=for_delivery)

                    with patch.object(go_ledger, "closed_ask", finish_after_read):
                        _ = list_page.deliver_go(self.root, request, retry_words=True)
                receipt_alert.check_messages(restarted)
                receipt_alert.check_messages(restarted)
                self.assertFalse(saved.exists())
                self.assertEqual(sent.call_count, 0 if go else 1)
                if go:
                    self.assertTrue(all(go_ledger.read(self.root, request)["sent"].values()))
                else:
                    updated = list_records.load(keeper.id, item.id)
                    self.assertEqual(the_list.feedback_requests(updated)[request].state, "sent")

    def test_open_approval_excludes_the_list_stop_and_survives_restart(self) -> None:
        set_alert_hour()
        keeper = self.configure_list_keeper()
        item = the_list.add(keeper.id, "The Plan", owner=keeper.id, source="nate", changes={})
        source = list_records.folder(keeper.id) / f"{item.id}.md"
        body = urlencode({"action": "approve-plan", "keeper": keeper.id, "id": item.id}).encode()
        for case in ("open", "stop", "outage", "finished"):
            with (self.subTest(case=case), patch.object(time, "time", return_value=START) as clock,
                  patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
                folder = self.root / case
                holds = send_hold.Holds(folder, Replays())
                self.addCleanup(holds.stop_if_idle)
                key = holds.hold(page_frame.LIST_PAGE_PATH, {}, body, 86400)["hold"]
                start = START
                if case == "finished":
                    self.assertTrue(holds.send_now(key))
                    self.assertIsInstance(holds.result(key, wait=TEST_HANG_GUARD_SECS), send_hold.HeldResponse)
                if case == "outage":
                    self.assertTrue(holds.stop_if_idle())
                    clock.return_value = START + 1800
                    holds = send_hold.Holds(folder, Replays())
                    self.addCleanup(holds.stop_if_idle)
                    holds.recover()
                receipt_alert.check_saves(holds, stopped=False)
                alert.assert_not_called()
                if case == "stop":
                    clock.return_value = start + 1800
                    receipt_alert.check_saves(holds, stopped=True)
                    start += 7200
                    clock.return_value = start
                    receipt_alert.check_saves(holds, stopped=True)
                    receipt_alert.check_saves(holds, stopped=False)
                clock.return_value = start + 3599
                receipt_alert.check_saves(holds, stopped=False)
                alert.assert_not_called()
                clock.return_value = start + 3600
                receipt_alert.check_saves(holds, stopped=False)
                self.assertTrue(holds.stop_if_idle())
                restarted = send_hold.Holds(folder, Replays())
                self.addCleanup(restarted.stop_if_idle)
                restarted.recover()
                receipt_alert.check_saves(restarted, stopped=False)
                if case == "finished":
                    alert.assert_not_called()
                else:
                    text = (f"An approval needs attention\nList: {source}\nRow: {item.id}\n"
                            + "Last error: The approval has not finished.\nThe press is saved. The server repeats it.")
                    alert.assert_called_once_with(keeper.id, change_page.SENDER, text, purpose="alert",
                                                  key=change_page.review_delivery_key(source, item.id, key, purpose="approval"))

    def test_each_open_save_gives_one_alert_to_staff(self) -> None:
        set_alert_hour()
        keeper = self.configure_list_keeper()
        item = the_list.add(keeper.id, "The item", owner=keeper.id, source="nate", changes={})
        holder = replace(keeper, id=staff.StaffId("alert-holder"), name="holder", duties=(staff.Duty.UNROUTED_ALERTS,))
        saves: tuple[tuple[str, bytes, staff.StaffId, str], ...] = (
            (serve.QUEUE_MOVE_PATH, b'{"kind": "QueueMoveRequest"}', holder.id, "Action: QueueMoveRequest"),
            (kill_action.PATH, b"reference=run", holder.id, "Action: build-kill"),
            (console_tune.PAGE_PATH, b"page=aws&key=daily_limit&value=20", holder.id, "Item: daily_limit"),
            (images.PAGE_PATH, b"image=\xff&action=delete", holder.id, "Action: images.html"),
            (page_frame.LIST_PAGE_PATH, urlencode({"action": "park", "keeper": keeper.id, "id": item.id}).encode(),
             keeper.id, f"Item: {item.id}"),
            (page_frame.STUDIO_PAGE_PATH, urlencode({"studio_item": f"{keeper.id}/{item.id}"}).encode(),
             keeper.id, f"Item: {item.id}"),
            (page_frame.LIST_PAGE_PATH, urlencode({"action": "park", "keeper": keeper.id, "id": "L999"}).encode(),
             holder.id, "Item: L999"),
        )
        for number, (path, body, recipient, words) in enumerate(saves):
            with (self.subTest(path=path, body=body), patch.object(time, "time", return_value=START) as clock,
                  staff.supplied_snapshot(staff.StaffSnapshot((keeper, holder))),
                  patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
                holds = send_hold.Holds(self.root / f"holds-{number}", Replays())
                self.addCleanup(holds.stop_if_idle)
                _ = holds.hold(path, {}, body, 86400)
                receipt_alert.check_saves(holds, stopped=False)
                clock.return_value = START + 3599
                receipt_alert.check_saves(holds, stopped=False)
                alert.assert_not_called()
                clock.return_value = START + 3600
                receipt_alert.check_saves(holds, stopped=False)
                receipt_alert.check_saves(holds, stopped=False)
                alert.assert_called_once()
                self.assertEqual(alert.call_args.args[0], recipient)
                self.assertIn(words + "\n", cast(str, alert.call_args.args[2]))

    def open_alerts(self, keeper: staff.StaffRow) -> tuple[Callable[[], None], ...]:
        """Start one open save, one held change message and one held Review message."""
        holds = send_hold.Holds(self.root / "holds", Replays())
        self.addCleanup(holds.stop_if_idle)
        _ = holds.hold(serve.QUEUE_MOVE_PATH, {}, b"{}", 86400)
        receipt_alert.check_saves(holds, stopped=False)
        checks: list[Callable[[], None]] = [lambda: receipt_alert.check_saves(holds, stopped=False)]
        for name in ("change", "review"):
            root = self.root / name
            root.mkdir()
            status = change_page.DeliveryStatus(root)
            if name == "change":
                source = root / "changes"
                _ = source.write_text("Change")
                page = change_page.ReviewPage(source, root, ("C1",), "")
                attempt = status.begin(page, "C1", "verdict", recipients=(keeper.id,))
                delivery = change_page.MessageDelivery(page, "C1", (keeper.id,), WORDS, attempt)
            else:
                delivery, _ = review_actions.save_unapplied_words(name, keeper.id, "Title", "Feedback", WORDS,
                                                                  lambda notice: "saved", status, revision="")
            change_page.deliver(delivery, status)
            checks.append(partial(receipt_alert.check_messages, status))
        return tuple(checks)

    def test_a_final_send_failure_goes_to_the_duty_holder_and_then_waits(self) -> None:
        set_alert_hour()
        keeper = self.configure_list_keeper()
        holder = replace(keeper, id=staff.StaffId("alert-holder"), name="holder", duties=(staff.Duty.UNROUTED_ALERTS,))
        with (patch.object(time, "time", return_value=START) as clock,
              staff.supplied_snapshot(staff.StaffSnapshot((keeper, holder))),
              patch.object(staff, "delivery_recorded", return_value=False),
              patch.object(change_page, "send_to_staff", return_value=HELD),
              patch.object(receipt_alert, "send_to_staff") as alert, redirect_stderr(StringIO())):
            for number, check in enumerate(self.open_alerts(keeper)):
                # The open save has no List item, so its first recipient is the duty holder.
                recipients = [holder.id] if number == 0 else [keeper.id, holder.id]
                with self.subTest(number=number):
                    alert.reset_mock()
                    alert.side_effect = change_page.FinalSendFailure("The session is closed.")
                    for seconds in (3600, 3605, 3610, 7199):
                        clock.return_value = START + seconds
                        check()
                    self.assertEqual([call.args[0] for call in alert.call_args_list], recipients)
                    alert.reset_mock(side_effect=True)
                    alert.return_value = change_page.DeliveryConfirmed()
                    clock.return_value = START + 7210
                    check()
                    check()
                    alert.assert_called_once()
                    self.assertEqual(alert.call_args.args[0], recipients[0])
                clock.return_value = START

    def test_only_the_oldest_save_of_an_order_group_gives_an_alert(self) -> None:
        class Shared(send_hold.Holds):
            @override
            def shared_values(self, saved: send_hold.PendingFile) -> frozenset[str]:
                return frozenset((base64.b64decode(saved["body"]).decode(),))

        set_alert_hour()
        holder = replace(self.configure_list_keeper(), duties=(staff.Duty.UNROUTED_ALERTS,))
        with (patch.object(time, "time", return_value=START) as clock,
              staff.supplied_snapshot(staff.StaffSnapshot((holder,))),
              patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
            holds = Shared(self.root / "holds", Replays())
            self.addCleanup(holds.stop_if_idle)
            keys: list[str] = []
            for second, values in enumerate(("queue/a", "queue/*", "queue/a", "priority/a")):
                clock.return_value = START + second
                keys.append(holds.hold(serve.QUEUE_MOVE_PATH, {}, values.encode(), 86400)["hold"])

            def alerted(seconds: int) -> list[str]:
                clock.return_value = START + seconds
                receipt_alert.check_saves(holds, stopped=False)
                return [key for key in keys if any(cast(str, call.kwargs["key"]) == change_page.review_delivery_key(
                    Path(serve.QUEUE_MOVE_PATH), "", key, purpose="save") for call in alert.call_args_list)]

            self.assertEqual(alerted(4000), [keys[0], keys[3]])
            self.assertIs(holds.undo(keys[0]), send_hold.UndoResult.UNDONE)
            # The next save had no turn before now, so its time limit starts here.
            self.assertEqual(alerted(4005), [keys[0], keys[3]])
            self.assertEqual(alerted(7604), [keys[0], keys[3]])
            self.assertEqual(alerted(7605), [keys[0], keys[1], keys[3]])
            self.assertEqual(alert.call_count, 3)

    def test_an_open_save_gets_no_write_before_its_alert(self) -> None:
        set_alert_hour()
        holder = replace(self.configure_list_keeper(), duties=(staff.Duty.UNROUTED_ALERTS,))
        with (patch.object(time, "time", return_value=START) as clock,
              staff.supplied_snapshot(staff.StaffSnapshot((holder,))),
              patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
            holds = send_hold.Holds(self.root / "holds", Replays())
            self.addCleanup(holds.stop_if_idle)
            key = holds.hold(serve.QUEUE_MOVE_PATH, {}, b"{}", 86400)["hold"]
            file = self.root / "holds" / f"{key}.json"
            for seconds, stopped, writes in ((0, False, False), (3599, False, False), (3600, True, False), (3700, True, False),
                                             (3800, False, True), (3805, False, False), (7399, False, False)):
                before = file.stat().st_mtime_ns
                clock.return_value = START + seconds
                receipt_alert.check_saves(holds, stopped=stopped)
                self.assertEqual(file.stat().st_mtime_ns != before, writes, seconds)
            alert.assert_not_called()
            clock.return_value = START + 7400
            receipt_alert.check_saves(holds, stopped=False)
            alert.assert_called_once()

    def test_a_failed_folder_read_keeps_the_server_running(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        receipt_alert.check_messages(status)
        errors = StringIO()
        with (patch.object(os, "scandir", side_effect=OSError(24, "Too many open files")), redirect_stderr(errors)):
            for _ in range(2):
                self.assertFalse(receipt_alert.has_pending(status))
                receipt_alert.check_messages(status)
        self.assertEqual(errors.getvalue().count("Too many open files"), 1)

    def test_a_held_alert_keeps_one_key_for_the_next_pass(self) -> None:
        set_alert_hour()
        keeper = replace(self.configure_list_keeper(), duties=(staff.Duty.UNROUTED_ALERTS,))
        with (patch.object(time, "time", return_value=START) as clock,
              staff.supplied_snapshot(staff.StaffSnapshot((keeper,))),
              patch.object(staff, "delivery_recorded", return_value=False),
              patch.object(change_page, "send_to_staff", return_value=HELD),
              patch.object(receipt_alert, "send_to_staff") as alert):
            checks = self.open_alerts(keeper)
            clock.return_value = START + 3600
            for number, check in enumerate(checks):
                with self.subTest(number=number):
                    alert.reset_mock()
                    alert.return_value = replace(HELD, kept=True)
                    check()
                    # The sender skips a second send with the same key and recipient.
                    alert.return_value = change_page.DeliveryConfirmed(True)
                    check()
                    check()
                    first, second = alert.call_args_list
                    self.assertEqual(first, second)

    def test_a_watch_from_another_process_is_checked_without_a_restart(self) -> None:
        set_alert_hour()
        keeper, _, item, _, _ = self.go_fixture()
        source = list_records.folder(keeper.id) / f"{item.id}.md"
        status = self.server.delivery_status
        receipt_alert.check_messages(status)
        request = uuid4().hex
        _ = the_list.save_feedback(keeper.id, item.id, list_records.PageFeedback(request, WORDS))
        with (patch.object(time, "time", return_value=START) as clock,
              patch.object(staff, "delivery_recorded", return_value=False),
              patch.object(change_page, "send_to_staff", return_value=HELD),
              patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
            with patch.object(receipt_alert, "_pending", set[Path]()):
                _ = receipt_alert.send_list(keeper.id, item.id, request, (keeper.id,), WORDS,
                                            key=change_page.review_delivery_key(source, item.id, request),
                                            kind=receipt_alert.ListSendKind.FEEDBACK, root=self.root, pending_recipients=None)
            with patch.object(receipt_alert, "_pending", set[Path]()):
                self.assertTrue(receipt_alert.has_pending(status))
            with patch.object(receipt_alert, "_pending", set[Path]()):
                clock.return_value = START + 3600
                receipt_alert.check_messages(status)
                alert.assert_called_once()

    def test_a_failed_watch_write_keeps_the_immediate_alert(self) -> None:
        case = self.review_fixture(changes=1)
        page = change_page.ReviewPage(case.fixture.review_list, case.fixture.production, ("C1",), "test-form")
        held = self.configure_list_keeper().id
        recipients = (held, case.fixture.unit.id)
        attempt = case.status.begin(page, "C1", "validation", WORDS, recipients=recipients)
        delivery = change_page.MessageDelivery(page, "C1", recipients, WORDS, attempt)
        with (patch.object(change_page, "send_to_staff", side_effect=[HELD, RuntimeError("Offline.")]),
              patch.object(receipt_alert, "watch_message", side_effect=OSError("The disk is full.")),
              patch.object(change_page, "alert_delivery_failures") as failed, redirect_stderr(StringIO())):
            change_page.deliver(delivery, case.status)
            self.assertCountEqual([failure.recipient for call in failed.call_args_list
                                   for failure in cast(list[change_page.DeliveryFailure], call.args[0])], recipients)

    def test_a_first_message_without_a_claim_gives_one_alert(self) -> None:
        case = self.review_fixture()
        set_alert_hour()
        keeper = self.configure_list_keeper()
        request = case.submission_request(new_item_dialog.SubmissionKind.BUG, keeper.id)
        saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        marker = review_submissions.initial_marker(saved.address)
        with (patch.object(time, "time", return_value=START) as clock, redirect_stderr(StringIO()),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent,
              patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
            with patch.object(review_actions, "ensure_submission_list_item", side_effect=OSError("The item is damaged.")):
                case.status.keep_first_message(marker)
                for seconds in (0, 3599):
                    clock.return_value = START + seconds
                    review_actions.retry_submission_deliveries(case.status, review_page.PAGE_PATH)
                alert.assert_not_called()
                clock.return_value = START + 3600
                alert.side_effect = change_page.FinalSendFailure("The session is closed.")
                review_actions.retry_submission_deliveries(case.status, review_page.PAGE_PATH)
                alert.reset_mock(side_effect=True)
                review_actions.retry_submission_deliveries(case.status, review_page.PAGE_PATH)
                restarted = change_page.DeliveryStatus(case.root)
                review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
                review_actions.retry_submission_deliveries(restarted, review_page.PAGE_PATH)
                alert.assert_called_once()
                holder = staff.snapshot().by_id(cast(staff.StaffId, alert.call_args.args[0]))
                assert holder is not None
                self.assertNotEqual(holder.id, keeper.id)
                self.assertIn(staff.Duty.UNROUTED_ALERTS, holder.duties)
                self.assertIn(request.request_id, cast(str, alert.call_args.args[2]))
                self.assertNotIn(request.words, cast(str, alert.call_args.args[2]))
                holds = send_hold.Holds(self.root / "holds", Replays())
                self.addCleanup(holds.stop_if_idle)
                _ = holds.hold(new_item_dialog.NEW_ITEM_PATH, {}, json.dumps({"request_id": request.request_id}).encode(), 86400)
                clock.return_value = START + 10800
                with patch.object(receipt_alert, "_route", return_value=receipt_alert.AlertRoute(key="save", recipient=keeper.id)):
                    receipt_alert.check_saves(holds, stopped=False)
                    alert.assert_called_once()
                    # Without the marker, no other alert names the open save.
                    marker_text = marker.read_text()
                    marker.unlink()
                    receipt_alert.check_saves(holds, stopped=False)
                    self.assertEqual(alert.call_count, 2)
                    _ = marker.write_text(marker_text)
            review_actions.retry_submission_deliveries(restarted, review_page.PAGE_PATH)
            sent.assert_called_once()
            self.assertFalse(marker.exists())
