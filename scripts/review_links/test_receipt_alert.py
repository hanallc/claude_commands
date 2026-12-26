"""A held save gives its producer one alert after one hour."""
from __future__ import annotations

import base64
import json
import os
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import redirect_stderr
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from io import StringIO
from pathlib import Path
from typing import Literal, cast, override
from unittest.mock import Mock, patch
from urllib.parse import urlencode
from uuid import uuid4

from scripts.build_queue import kill_action
from scripts.lib import conf, user_zone
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import send
from scripts.message.send_result import HandoffWait
from scripts.production import change_review, list_records, staff, the_list
from scripts.production.staff_test_support import fixture_member
from scripts.review_links import (
    change_page, console_tune, images, new_item_dialog, page_frame, picture_saves, receipt_alert,
    review_actions, review_items, review_page, review_submissions, save_log, send_hold, serve,
)
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture, setUpModule as setUpModule
from scripts.review_links.test_send_hold import Replays

START = 1800000000.0
STAMP = "2027-01-15T08:00:00+00:00"
WORDS = "Keep these private words."
HELD = change_page.DeliveryUnconfirmed(needs_staff_receipt=True, held=True)
KEPT = replace(HELD, kept=True)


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
            ("question", False),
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
                        # Only words that the sender keeps end the send. Other words go again.
                        self.assertEqual(bool(status.slots(page, delivery.row).intents()), not kept)
                        self.assertEqual(change_page.has_unsent_questions(status), not kept)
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

    def picture_holds(self, folder: Path) -> send_hold.Holds:
        holds = send_hold.Holds(folder, Replays(), picture_receipt=partial(picture_saves.batch, self.root))
        self.addCleanup(holds.stop_if_idle)
        return holds

    def apply_with_pictures(self, holds: send_hold.Holds, keeper: staff.StaffRow, item: str) -> str:
        """Apply the words of a save that has two pictures. Return the hold ID."""
        key = send_hold.new_hold_id()
        body = urlencode({"action": "tell", "keeper": keeper.id, "id": item, "words": WORDS}).encode()
        with holds.direct(page_frame.LIST_PAGE_PATH, {send_hold.PICTURES_HEADER: "2"}, body, key) as save:
            assert isinstance(save, send_hold.DirectSave)
            save.result = send_hold.HeldResponse(200, "application/json", b"{}")
        return key

    def test_a_missing_picture_gives_one_alert_after_the_limit(self) -> None:
        set_alert_hour()
        keeper = self.configure_list_keeper()
        item = the_list.add(keeper.id, "The title", owner=keeper.id, source="nate", changes={"producer": keeper.id})
        for case in ("released", "confirmed", "old confirmed", "restart", "stop", "complete"):
            with (self.subTest(case=case), patch.object(time, "time", return_value=START) as clock,
                  patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
                folder = self.root / f"pictures {case}"
                holds = self.picture_holds(folder)
                key = self.apply_with_pictures(holds, keeper, item.id)
                file = folder / f"{key}.json"
                start = START
                holds.record_picture(key, "1", {"result": "stored"})
                # A late confirmation does not start the time again.
                clock.return_value = START + 1800
                if case != "released":
                    holds.confirm(key)
                if case == "complete":
                    holds.record_picture(key, "2", {"result": "unreadable"})
                if case == "old confirmed":
                    # A file from an earlier server has only the time of the confirmation.
                    saved = cast(send_hold.ConfirmedFile, json.loads(file.read_text()))
                    assert "pictures" in saved
                    del saved["pictures"]["alert"]
                    _ = file.write_text(json.dumps(saved))
                    start += 1800
                if case in ("old confirmed", "restart"):
                    self.assertTrue(holds.stop_if_idle())
                    holds = self.picture_holds(folder)
                    holds.recover()
                if case == "stop":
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
                receipt_alert.check_saves(holds, stopped=False)
                if case == "released":
                    holds.confirm(key)
                self.assertTrue(holds.stop_if_idle())
                restarted = self.picture_holds(folder)
                restarted.recover()
                clock.return_value = start + 7200
                receipt_alert.check_saves(restarted, stopped=False)
                if case == "complete":
                    alert.assert_not_called()
                    continue
                text = (f"A picture of a save did not arrive\nItem: {item.id} The title\nPictures that arrived: 1 of 2\n"
                        + "Last error: The browser has not sent each picture.\nThe words are saved.")
                alert.assert_called_once_with(
                    keeper.id, change_page.SENDER, text, purpose="alert",
                    key=change_page.review_delivery_key(self.root, "", key, purpose="picture"))
                self.assertEqual(restarted.pictures(key)["results"], {"1": {"result": "stored"}})

    def test_one_fault_does_not_stop_the_other_picture_alerts(self) -> None:
        set_alert_hour()
        keeper = self.configure_list_keeper()
        item = the_list.add(keeper.id, "The title", owner=keeper.id, source="nate", changes={"producer": keeper.id})
        holds = self.picture_holds(self.root / "pictures")
        errors = StringIO()
        with (patch.object(time, "time", return_value=START) as clock, redirect_stderr(errors),
              patch.object(receipt_alert, "send_to_staff") as alert):
            for _ in range(2):
                _ = self.apply_with_pictures(holds, keeper, item.id)
            clock.return_value = START + 3600
            # A temporary read fault does not select another recipient.
            with patch.object(list_records, "load", side_effect=PermissionError("The item is not readable.")):
                receipt_alert.check_saves(holds, stopped=False)
            alert.assert_not_called()
            alert.side_effect = (OSError("The sender is not available."), change_page.DeliveryConfirmed())
            receipt_alert.check_saves(holds, stopped=False)
            self.assertEqual(alert.call_count, 2)
            alert.side_effect = None
            alert.return_value = change_page.DeliveryConfirmed()
            receipt_alert.check_saves(holds, stopped=False)
            self.assertEqual(alert.call_count, 3)
            self.assertEqual(alert.call_args_list[0], alert.call_args_list[2])
            self.assertEqual({call.args[0] for call in alert.call_args_list}, {keeper.id})
        self.assertIn("The sender is not available.", errors.getvalue())

    def damaged_press(self, folder: Path, target: save_log.Target, content: str = "{damaged") -> tuple[send_hold.Holds, Path]:
        """Start a server that finds one damaged press of this item, stored at START."""
        file = folder / send_hold.HOLD_FOLDER / f"{send_hold.new_hold_id()}.json"
        file.parent.mkdir(parents=True, exist_ok=True)
        _ = file.write_text(content)
        os.utime(file, (START, START))
        if target.item:
            save_log.record(folder, file.stem, target, "stored", START)
        holds = send_hold.Holds(file.parent, Replays(), check=lambda path, headers, body, key: send_hold.NotDone())
        self.addCleanup(holds.stop_if_idle)
        holds.recover()
        return holds, file

    def test_a_damaged_press_gives_one_alert_after_the_limit(self) -> None:
        set_alert_hour()
        keeper = self.configure_list_keeper()
        item = the_list.add(keeper.id, "The title", owner=keeper.id, source="nate", changes={"producer": keeper.id})
        holder = replace(keeper, id=staff.StaffId("alert-holder"), name="holder", duties=(staff.Duty.UNROUTED_ALERTS,))
        body = urlencode({"action": "tell", "keeper": keeper.id, "id": item.id, "words": WORDS}).encode()
        for case in ("known", "studio", "incomplete", "missing item", "unknown", "stop", "new POST"):
            with (self.subTest(case=case), patch.object(time, "time", return_value=START) as clock,
                  staff.supplied_snapshot(staff.StaffSnapshot((keeper, holder))), redirect_stderr(StringIO()),
                  patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
                number = {"studio": f"{keeper.id}/{item.id}", "missing item": "L999", "unknown": ""}.get(case, item.id)
                content = '{"state": "pending", "body": "d29yZHM="}' if case == "incomplete" else "{damaged"
                root = self.root / f"damaged {case}"
                holds, file = self.damaged_press(root, save_log.Target(number, "tell"), content)
                start = START
                if case == "stop":
                    receipt_alert.check_saves(holds, stopped=True)
                    start += 7200
                    clock.return_value = start
                    receipt_alert.check_saves(holds, stopped=True)
                    receipt_alert.check_saves(holds, stopped=False)
                clock.return_value = start + 3599
                receipt_alert.check_saves(holds, stopped=False)
                alert.assert_not_called()
                if case == "new POST":
                    _ = holds.hold(page_frame.LIST_PAGE_PATH, {}, body, 86400, request_id=file.stem)
                    self.assertIsInstance(holds.result(file.stem, wait=TEST_HANG_GUARD_SECS), send_hold.HeldResponse)
                clock.return_value = start + 3600
                receipt_alert.check_saves(holds, stopped=False)
                receipt_alert.check_saves(holds, stopped=False)
                if case == "new POST":
                    alert.assert_not_called()
                    self.assertEqual(holds.damaged_files(), {})
                    continue
                # A restart and the removal of old files keep the mark of the alert.
                self.assertTrue(holds.stop_if_idle())
                clock.return_value = start + 3 * send_hold.result_keep_seconds()
                restarted = send_hold.Holds(file.parent, Replays())
                self.addCleanup(restarted.stop_if_idle)
                restarted.recover()
                receipt_alert.check_saves(restarted, stopped=False)
                written = user_zone.shown_time(datetime.fromtimestamp(START, UTC), labeled=True)
                action, state = ("tell", "stored") if number else ("unknown", "none")
                text = (f"The server cannot read a stored press\nItem: {number or 'none'}\nAction: {action}\n"
                        + f"Last record in the save log: {state}\nFile time: {written}\nFile: {file}\n"
                        + "Last error: The file of the press is damaged.\n"
                        + "Read the words in the file. If the item does not have this press, apply it for nate.\n"
                        + "The browser of nate can send the press again.\n"
                        + "Do not apply it if the last record is applied, confirmed, refused, undone or kept by rule 3.")
                alert.assert_called_once_with(
                    holder.id if case in ("missing item", "unknown") else keeper.id, change_page.SENDER, text, purpose="alert",
                    key=change_page.review_delivery_key(file, "", file.stem, purpose="damaged"))
                self.assertEqual(file.read_text(), content)
                marks = root / f"{send_hold.HOLD_FOLDER}-damaged.json"
                self.assertIn(file.name, marks.read_text())
                file.unlink()
                restarted.expire()
                self.assertEqual(cast(object, json.loads(marks.read_text())), {})

    def test_one_fault_does_not_stop_the_other_damaged_press_alerts(self) -> None:
        set_alert_hour()
        keeper = self.configure_list_keeper()
        item = the_list.add(keeper.id, "The title", owner=keeper.id, source="nate", changes={"producer": keeper.id})
        target = save_log.Target(item.id, "tell")
        errors = StringIO()
        with (patch.object(time, "time", return_value=START) as clock, redirect_stderr(errors),
              patch.object(save_log, "last_records", wraps=save_log.last_records) as read_log,
              patch.object(receipt_alert, "send_to_staff") as alert):
            _ = self.damaged_press(self.root / "damaged", target)
            holds, _ = self.damaged_press(self.root / "damaged", target)
            receipt_alert.check_saves(holds, stopped=False)
            read_log.assert_not_called()
            clock.return_value = START + 3600
            alert.side_effect = (OSError("The sender is not available."), change_page.DeliveryConfirmed(),
                                 change_page.DeliveryConfirmed())
            for _ in range(3):
                receipt_alert.check_saves(holds, stopped=False)
            self.assertEqual(alert.call_count, 3)
            self.assertEqual(alert.call_args_list[0], alert.call_args_list[2])
            # The first pass has two late files, the second pass has one and the third pass has none.
            self.assertEqual(read_log.call_count, 2)
        self.assertIn("The sender is not available.", errors.getvalue())

    def test_a_missing_picture_or_a_damaged_press_starts_the_alert_check(self) -> None:
        idle = Mock(is_alive=Mock(return_value=False))
        damaged: dict[Path, send_hold.StoredAlert] = {self.root / "press.json": {"since": START}}
        cases: tuple[tuple[dict[str, float], dict[Path, send_hold.StoredAlert]], ...] = (
            ({}, {}), ({send_hold.new_hold_id(): START}, {}), ({}, damaged))
        for waits, files in cases:
            with (self.subTest(waits=bool(waits), files=bool(files)), patch.object(self.server, "watch_disks", False),
                  patch.object(self.server, "next_code_check", 0.0),
                  patch.object(self.server, "next_list_projection_check", float("inf")),
                  patch.object(self.server, "next_tailscale_check", float("inf")),
                  patch.object(serve, "loaded_module_stamps", return_value={}),
                  patch.object(self.server, "review_words_recovery", None),
                  patch.object(self.server.send_holds, "picture_waits", return_value=waits),
                  patch.object(self.server.send_holds, "damaged_files", return_value=files),
                  patch.object(self.server, "recovery_thread", return_value=idle),
                  patch.object(self.server, "start_recovery_thread", return_value=idle) as start):
                serve.ReviewLinksServer.service_actions(self.server)
                self.assertEqual("Review words recovery" in [call.args[0] for call in start.call_args_list], bool(waits or files))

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

    def test_a_failed_save_gives_one_alert_after_five_minutes(self) -> None:
        set_alert_hour()
        _ = write_config_fixture(conf.path("review_links"), "save.failed_alert_minutes=5\nsave.retry_seconds=86400\n")
        keeper = self.configure_list_keeper()
        item = the_list.add(keeper.id, "The Plan", owner=keeper.id, source="nate", changes={})
        source = list_records.folder(keeper.id) / f"{item.id}.md"
        body = urlencode({"action": "park", "keeper": keeper.id, "id": item.id}).encode()
        failed = send_hold.HeldResponse(503, "application/json", b'{"reason":"The disk is full."}')
        waits = send_hold.HeldResponse(202, "application/json", b'{"pending":true}')
        failed_text = (f"The server could not apply a save\nPage: {page_frame.LIST_PAGE_PATH}\nItem: {item.id} The Plan\n"
                       + "Button: Park\nLater saves that wait behind it: 1\nThe save is stored. The server repeats it.")
        waiting_text = (f"A save needs attention\nPage: {page_frame.LIST_PAGE_PATH}\nAction: park\nItem: {item.id}\n"
                        + "Last error: The save has not finished.\nThe save is stored. The server repeats it.")

        def not_done(_path: str, _headers: Mapping[str, str], _body: bytes, _request: str) -> send_hold.Receipt:
            return send_hold.NotDone()

        for case, first, second, limit, text in (
                ("failed", failed, failed, 300, failed_text), ("restart", failed, failed, 300, failed_text),
                ("stop", failed, failed, 1300, failed_text), ("waits", waits, waits, 3600, waiting_text),
                ("failed, then waits", failed, waits, 3600, waiting_text)):
            with (self.subTest(case=case), patch.object(time, "time", return_value=START) as clock,
                  patch.object(send_hold, "RELEASE_GRACE_SECONDS", 0.0),
                  patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
                folder = self.root / case
                replayed = threading.Event()

                def replay(_path: str, _headers: Mapping[str, str], _body: bytes,
                           reply: send_hold.HeldResponse = second, done: threading.Event = replayed) -> send_hold.HeldResponse:
                    done.set()
                    return reply

                def open_holds(path: Path = folder, send: send_hold.Replay = replay) -> send_hold.Holds:
                    holds = send_hold.Holds(path, send, check=not_done)
                    self.addCleanup(holds.stop_when_idle, TEST_HANG_GUARD_SECS)
                    return holds

                holds = open_holds()
                key = send_hold.new_hold_id()
                with holds.direct(page_frame.LIST_PAGE_PATH, {}, body, key) as action:
                    assert isinstance(action, send_hold.DirectSave)
                    _ = action.defer_reply(first)
                _ = holds.hold(page_frame.LIST_PAGE_PATH, {}, body, 86400)
                receipt_alert.check_saves(holds, stopped=False)
                file = folder / f"{key}.json"
                self.assertEqual("failed_since" in cast(send_hold.PendingFile, json.loads(file.read_text())), first is failed)
                if case == "restart":
                    self.assertTrue(holds.stop_if_idle())
                    clock.return_value = START + 200
                    holds = open_holds()
                    holds.recover()
                    self.assertTrue(replayed.wait(TEST_HANG_GUARD_SECS))
                if case == "stop":
                    receipt_alert.check_saves(holds, stopped=True)
                    clock.return_value = START + 1000
                    receipt_alert.check_saves(holds, stopped=False)
                if case == "failed, then waits":
                    self.assertTrue(holds.send_now(key))
                    self.assertTrue(replayed.wait(TEST_HANG_GUARD_SECS))
                    self.assertTrue(holds.stop_when_idle(TEST_HANG_GUARD_SECS))
                    receipt_alert.check_saves(holds, stopped=False)
                    self.assertNotIn("failed_since", cast(dict[str, object], json.loads(file.read_text())))
                clock.return_value = START + limit - 1
                receipt_alert.check_saves(holds, stopped=False)
                alert.assert_not_called()
                clock.return_value = START + limit
                receipt_alert.check_saves(holds, stopped=False)
                alert.assert_called_once_with(keeper.id, change_page.SENDER, text, purpose="alert",
                                              key=change_page.review_delivery_key(source, item.id, key, purpose="save"))
                clock.return_value = START + 8000
                receipt_alert.check_saves(holds, stopped=False)
                self.assertTrue(holds.stop_when_idle(TEST_HANG_GUARD_SECS))
                holds = open_holds()
                holds.recover()
                receipt_alert.check_saves(holds, stopped=False)
                alert.assert_called_once()

    def open_alerts(self, keeper: staff.StaffRow) -> tuple[Callable[[], None], ...]:
        """Start one open save, one held change message, one held Review message and one save without its pictures."""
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
        item = the_list.add(keeper.id, "The title", owner=keeper.id, source="nate", changes={"producer": keeper.id})
        pictures = self.picture_holds(self.root / "pictures")
        _ = self.apply_with_pictures(pictures, keeper, item.id)
        checks.append(partial(receipt_alert.check_saves, pictures, stopped=False))
        damaged, _ = self.damaged_press(self.root / "damaged", save_log.Target(item.id, "tell"))
        checks.append(partial(receipt_alert.check_saves, damaged, stopped=False))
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

    def test_the_save_that_an_open_approval_waits_for_gives_the_alert(self) -> None:
        set_alert_hour()
        keeper = self.configure_list_keeper()
        item = the_list.add(keeper.id, "The Plan", owner=keeper.id, source="nate", changes={})
        source = list_records.folder(keeper.id) / f"{item.id}.md"

        def body(action: str) -> bytes:
            return urlencode({"action": action, "keeper": keeper.id, "id": item.id}).encode()

        def key_of(save: str, purpose: Literal["save", "approval"]) -> str:
            return change_page.review_delivery_key(source, item.id, save, purpose=purpose)

        for case in ("before", "after"):
            with (self.subTest(alert_of_the_approval=case), patch.object(time, "time", return_value=START) as clock,
                  patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
                holds = serve.StudioSendHolds(self.root / f"holds-{case}", Replays())
                self.addCleanup(holds.stop_if_idle)
                approval = holds.hold(page_frame.LIST_PAGE_PATH, {}, body("approve-plan"), 86400)["hold"]
                holds.pending_retry(approval)
                receipt_alert.check_saves(holds, stopped=False)
                start, expected = START + 10, list[str]()
                if case == "before":
                    start, expected = START + 3700, [key_of(approval, "approval")]
                    clock.return_value = START + 3600
                    receipt_alert.check_saves(holds, stopped=False)
                clock.return_value = start
                tell = holds.hold(page_frame.LIST_PAGE_PATH, {}, body("tell"), 86400)["hold"]
                for seconds in (0, 3599):
                    clock.return_value = start + seconds
                    receipt_alert.check_saves(holds, stopped=False)
                    self.assertEqual([call.kwargs["key"] for call in alert.call_args_list], expected)
                clock.return_value = start + 3600
                receipt_alert.check_saves(holds, stopped=False)
                receipt_alert.check_saves(holds, stopped=False)
                self.assertEqual([call.kwargs["key"] for call in alert.call_args_list], [*expected, key_of(tell, "save")])
                self.assertIn("Action: tell\n", cast(str, alert.call_args.args[2]))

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
        keeper = self.configure_list_keeper()
        source = self.root / "changes"
        _ = source.write_text("Change")
        status = self.server.delivery_status
        receipt_alert.check_messages(status)
        page = change_page.ReviewPage(source, self.root, ("C1",), "")
        attempt = status.begin(page, "C1", "verdict", recipients=(keeper.id,))
        delivery = change_page.MessageDelivery(page, "C1", (keeper.id,), WORDS, attempt)
        with (patch.object(time, "time", return_value=START) as clock,
              patch.object(staff, "delivery_recorded", return_value=False),
              patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
            with patch.object(receipt_alert, "_pending", set[Path]()):
                receipt_alert.watch_message(status, delivery, (keeper.id,))
            with patch.object(receipt_alert, "_pending", set[Path]()):
                self.assertTrue(receipt_alert.has_pending(status))
            with patch.object(receipt_alert, "_pending", set[Path]()):
                clock.return_value = START + 3600
                receipt_alert.check_messages(status)
                alert.assert_called_once()

    def check_sender_record(self, record: Callable[[str, staff.StaffId], None], alerts: int,
                            outcome: change_page.DeliveryUnconfirmed = KEPT) -> None:
        """Check a saved Review and a change message after the sender writes its record."""
        set_alert_hour()
        keeper = self.configure_list_keeper()
        source = self.root / "changes"
        _ = source.write_text("Change")
        change = change_page.ReviewPage(source, self.root, ("C1",), "")
        attempt = self.server.delivery_status.begin(change, "C1", "verdict", recipients=(keeper.id,))
        review, _ = review_actions.save_unapplied_words(uuid4().hex, keeper.id, "Title", "Feedback", WORDS,
                                                        lambda notice: "saved", self.server.delivery_status, revision="")
        assert isinstance(review, change_page.MessageDelivery)
        for kind, delivery in (("change", change_page.MessageDelivery(change, "C1", (keeper.id,), WORDS, attempt)),
                               ("review", review)):
            with (self.subTest(kind=kind), patch.object(send, "STATE", self.root / f"sender-{kind}"),
                  patch.object(time, "time", return_value=START) as clock,
                  patch.object(staff, "delivery_recorded", return_value=False),
                  patch.object(change_page, "send_to_staff", return_value=outcome),
                  patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
                status = change_page.DeliveryStatus(self.root)
                change_page.deliver(delivery, status)
                send.STATE.mkdir(parents=True, exist_ok=True)
                record(change_page.review_delivery_key(delivery.page.review_list, delivery.row, delivery.attempt), keeper.id)
                clock.return_value = START + 3600
                receipt_alert.check_messages(status)
                self.assertEqual(alert.call_count, alerts)
                # The mark ends the watch, so a later loss of the sender record gives no alert.
                (send.STATE / "keys.json").unlink()
                receipt_alert.check_messages(status)
                self.assertEqual(alert.call_count, alerts)

    def test_an_alert_of_the_sender_leaves_no_second_alert(self) -> None:
        def ended(key: str, person: staff.StaffId) -> None:
            with send.key_states() as states:
                states[key] = {"last": {}, "review_notices": {person: "notice"}}
                states["kept-handoff:notice"] = {"last": {"session:reader": STAMP}, "once_accepted": True}

        self.check_sender_record(ended, 0)

    def test_an_alert_of_the_sender_that_no_session_has_gives_the_alert(self) -> None:
        cases: dict[str, send.KeyState] = {
            "queued": {"last": {"staff:reader": STAMP}, "once_accepted": True,
                       "handoffs": {"staff:reader": {"accepted_at": STAMP, "wait": HandoffWait.QUEUED}}},
            "no send time": {"last": {}, "once_accepted": True},
            "not accepted": {"last": {"staff:reader": STAMP}}}
        for case, alert in cases.items():
            def waiting(key: str, person: staff.StaffId, alert: send.KeyState = alert) -> None:
                with send.key_states() as states:
                    states[key] = {"last": {}, "review_notices": {person: "notice"}}
                    states["kept-handoff:notice"] = alert

            with self.subTest(alert=case):
                self.check_sender_record(waiting, 1)

    def test_a_wait_without_a_sender_alert_gives_the_alert(self) -> None:
        def paused(key: str, person: staff.StaffId) -> None:
            with send.key_states() as states:
                states[key] = {"last": {person: STAMP}, "review_notices": {person: "notice"},
                               "handoffs": {person: {"accepted_at": STAMP, "wait": HandoffWait.RESUME}}}

        def damaged(key: str, person: staff.StaffId) -> None:
            _ = (send.STATE / "keys.json").write_text(f"broken {key} {person}")

        for record in (paused, damaged):
            with self.subTest(record=record.__name__):
                self.check_sender_record(record, 1)
        with self.subTest(record="paused at the send"):
            self.check_sender_record(paused, 1, replace(KEPT, not_arrived="The recipient is paused."))

    def test_a_tracked_review_waits_for_a_paused_recipient(self) -> None:
        set_alert_hour()
        keeper = self.configure_list_keeper()
        other = fixture_member("producer", name="dwight")
        status = change_page.DeliveryStatus(self.root)
        review, _ = review_actions.save_unapplied_words("both", keeper.id, "Title", "Feedback", WORDS,
                                                        lambda notice: "saved", status, revision="")
        assert isinstance(review, change_page.MessageDelivery)

        def has_receipt(person: staff.StaffId, _key: str) -> bool:
            return person == keeper.id

        with (patch.object(time, "time", return_value=START) as clock,
              patch.object(staff, "delivery_recorded", side_effect=has_receipt),
              patch.object(change_page, "send_to_staff",
                           side_effect=[HELD, replace(HELD, not_arrived="The recipient is paused.")]),
              patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
            change_page.deliver(replace(review, recipients=(keeper.id, other.id)), status)
            clock.return_value = START + 3600
            receipt_alert.check_messages(status)
            self.assertIn(f"Recipient: {other.id}\n", cast(str, alert.call_args.args[2]))
            alert.assert_called_once()

    def test_a_pass_reads_the_sender_record_once_and_only_for_an_alert(self) -> None:
        set_alert_hour()
        keeper = self.configure_list_keeper()
        source = self.root / "changes"
        _ = source.write_text("Change")
        status = change_page.DeliveryStatus(self.root)
        change = change_page.ReviewPage(source, self.root, ("C1", "C2"), "")
        with (patch.object(time, "time", return_value=START) as clock,
              patch.object(staff, "delivery_recorded", return_value=False),
              patch.object(send, "read_key_states", return_value={}) as record,
              patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
            for row in ("C1", "C2"):
                receipt_alert.watch_message(status, change_page.MessageDelivery(change, row, (keeper.id,), WORDS, row), (keeper.id,))
            receipt_alert.check_messages(status)
            clock.return_value = START + 3600
            with patch.object(receipt_alert, "_route", return_value=None):
                receipt_alert.check_messages(status)
            record.assert_not_called()
            receipt_alert.check_messages(status)
            record.assert_called_once()
            self.assertEqual(alert.call_count, 2)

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
            with patch.object(review_actions, "_ensure_list_filing", side_effect=OSError("The item is damaged.")):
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
                    # Before the first message fails, no other alert names the open save.
                    marker_text = marker.read_text()
                    fields = cast(dict[str, object], json.loads(marker_text))
                    del fields["held_at"]
                    _ = marker.write_text(json.dumps(fields))
                    receipt_alert.check_saves(holds, stopped=False)
                    self.assertEqual(alert.call_count, 2)
                    _ = marker.write_text(marker_text)
            review_actions.retry_submission_deliveries(restarted, review_page.PAGE_PATH)
            sent.assert_called_once()
            self.assertFalse(marker.exists())
