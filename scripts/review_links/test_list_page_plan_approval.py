"""Check signed Plan approvals and the delivery of saved notices."""

import hashlib
import io
import json
import time
import unittest
from collections.abc import Generator
from contextlib import ExitStack, contextmanager, redirect_stderr
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path
from typing import cast
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode

from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.list_stop import admission
from scripts.production import list_records, list_settings, plan_approval, plan_press, staff, the_list
from scripts.production.list_records import ItemState, ListItem
from scripts.production.staff_rows_test_support import OWNER, RUNNER
from scripts.production.test_plan_approval import KEEPER, busy_item, line, load, private_plan, saved_items
from scripts.review_links import change_page, list_page, question_record, send_hold, studio_page
from scripts.review_links.list_page_test_support import ListPageFixture, MORTY, OTHER, OWNER as PAGE_OWNER


def form(plan: ListItem, text: str, button: str = "Work on now", *, root: Path | None = None) -> dict[str, str]:
    revision = hashlib.sha256(text.encode()).hexdigest()
    path = plan_approval.approved_text(KEEPER, revision)
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(text, encoding="utf-8")
    request, token = list_page.signed_item_request(list_page.ListRecord(KEEPER, plan),
                                                   list_page.form_secret(root or Path.home() / "reviews"))
    return {"keeper": KEEPER, "id": plan.id, "request": request, "token": token,
            "action": "approve-plan", "revision": revision, "words": button, "until": ""}


@contextmanager
def deliveries(*, fail_first: bool = False) -> Generator[list[tuple[staff.StaffId, str]]]:
    attempts: list[tuple[staff.StaffId, str]] = []

    def send(recipient: staff.StaffId, sender: str, message: str, *, key: str) -> change_page.DeliveryConfirmed:
        del sender, key
        attempts.append((recipient, message))
        if fail_first and len(attempts) == 1:
            raise RuntimeError("Offline")
        return change_page.DeliveryConfirmed()

    with (patch.object(change_page, "send_to_staff", send),
          patch.object(change_page, "alert_delivery_failures", return_value=False)):
        yield attempts


class PlanActionTests(unittest.TestCase):
    def test_start_and_repeat(self) -> None:
        with private_plan() as plan, deliveries() as attempts:
            _ = the_list.reserve_numbers(KEEPER, 3)
            text = (line(2, "Draft") + line(3, "Review", after="item 2")
                    + "### Item 4 — Proof\n**After:** none\n### Item — Publish\n**After:** none\n")
            self.assertIsInstance(the_list.unread_update(plan), list_records.UnreadUpdate)
            body = urlencode(form(plan, text))
            root = Path.home() / "reviews"
            delivery, state = list_page.save_action(root, body)
            assert state is not None
            self.assertIs(load(plan.number).unread_at, list_records.NoTimestamp.UNSET)
            press = plan_press.read(KEEPER, plan.id)
            assert isinstance(press, plan_press.CompletePress)
            self.assertEqual([(row.number, row.title, row.made) for row in press.lines],
                             [(2, "Draft", True), (3, "Review", True), (4, "Proof", True)])
            self.assertEqual(press.texts, {2: "Started", 3: "Rank 1. After #2 Draft", 4: "Did not start: it has no owner."})
            self.assertIsInstance(press.lines[0].result, plan_approval.Started)
            self.assertIsInstance(press.lines[1].result, plan_approval.Moved)
            self.assertEqual(press.lines[2].result, plan_approval.Unchanged("No owner"))
            started = load(2)
            self.assertIs(started.state, ItemState.WORKING)
            start, = the_list.feedback_requests(started).values()
            correction, = the_list.feedback_requests(load(plan.number)).values()
            self.assertIn("- Publish: No item number.", correction.words)
            self.assertEqual(attempts, [])
            self.assertIsInstance(list_page.deliver_with_outcome(delivery), change_page.DeliveryConfirmed)
            expected = [(OWNER.id, start.words), (plan.producer, correction.words)]
            self.assertCountEqual(attempts, expected)
            before = saved_items()
            retry, repeated = list_page.save_action(root, body)
            assert repeated is not None
            self.assertEqual(plan_press.read(KEEPER, plan.id), press)
            self.assertIsInstance(retry, change_page.NoMessageDelivery)
            list_page.deliver(retry)
            self.assertCountEqual(attempts, expected)
            self.assertEqual(saved_items(), before)

    def test_reply_failure_keeps_each_start_notice(self) -> None:
        with private_plan() as plan, deliveries() as attempts:
            _ = the_list.reserve_numbers(KEEPER, 2)
            body = urlencode(form(plan, line(2, "Draft") + line(3, "Review", owner=RUNNER.name)))
            root = Path.home() / "reviews"
            with patch.object(list_page, "action_state", side_effect=OSError("Cannot read the reply data.")):
                delivery, state = list_page.save_action(root, body, include_detail=True)
            self.assertIsNone(state)
            first, = the_list.feedback_requests(load(2)).values()
            second, = the_list.feedback_requests(load(3)).values()
            expected = [(OWNER.id, first.words), (RUNNER.id, second.words)]
            list_page.deliver(delivery)
            self.assertCountEqual(attempts, expected)
            retry, _ = list_page.save_action(root, body, include_detail=True)
            list_page.deliver(retry)
            self.assertCountEqual(attempts, expected)

    def test_failed_notice_read_keeps_both_starts_for_delivery(self) -> None:
        with private_plan() as plan, deliveries() as attempts:
            _ = the_list.reserve_numbers(KEEPER, 2)
            body = urlencode(form(plan, line(2, "Draft") + line(3, "Review", owner=RUNNER.name)))
            approve = plan_approval.approve
            read = list_records.load
            fail_next = True

            def read_item(keeper: staff.StaffId, identity: str, *, sources: list[Path] | None = None) -> ListItem:
                nonlocal fail_next
                if fail_next and keeper == KEEPER and identity == "L2":
                    fail_next = False
                    raise OSError("Cannot read the first item.")
                return read(keeper, identity, sources=sources)

            with ExitStack() as patches:
                def approve_then_interrupt(keeper: staff.StaffId, identity: str, text: str,
                                           button: plan_approval.ApprovalButton,
                                           request: str) -> plan_approval.PlanApprovalResult:
                    result = approve(keeper, identity, text, button, request)
                    _ = patches.enter_context(patch.object(list_records, "load", read_item))
                    return result

                _ = patches.enter_context(patch.object(plan_approval, "approve", approve_then_interrupt))
                delivery, _ = list_page.save_action(Path.home() / "reviews", body)

            first, = the_list.feedback_requests(load(2)).values()
            second, = the_list.feedback_requests(load(3)).values()
            self.assertEqual(attempts, [])
            list_page.deliver(delivery)
            self.assertCountEqual(attempts, [(OWNER.id, first.words), (RUNNER.id, second.words)])

    def test_failed_start_notice_does_not_stop_the_next(self) -> None:
        with private_plan() as plan, deliveries(fail_first=True) as attempts:
            _ = the_list.reserve_numbers(KEEPER, 2)
            body = urlencode(form(plan, line(2, "Draft") + line(3, "Review", owner=RUNNER.name)))
            delivery, _ = list_page.save_action(Path.home() / "reviews", body)
            outcome = list_page.deliver_with_outcome(delivery)
            self.assertIsInstance(outcome, change_page.FailedDelivery)
            self.assertEqual([recipient for recipient, _ in attempts], [OWNER.id, RUNNER.id])
            second, = the_list.feedback_requests(load(3)).values()
            self.assertEqual(second.state, "sent")

    def test_queue_keeps_the_passed_item_pending_without_reply_data(self) -> None:
        with private_plan() as plan, deliveries() as attempts:
            _ = the_list.reserve_numbers(KEEPER, 2)
            body = urlencode(form(plan, line(3, "Busy") + line(2, "Draft"), "Add to queue"))
            # The pending reply uses no item detail, so the pass builds none.
            with busy_item(3), patch.object(list_page, "action_state", side_effect=AssertionError("Unused item detail.")):
                delivery, state = list_page.save_action(Path.home() / "reviews", body, include_detail=True)
            self.assertIsNone(state)
            assert isinstance(delivery, list_page.PlanApprovalDelivery)
            self.assertTrue(delivery.pending)
            press = plan_press.read(KEEPER, plan.id)
            assert isinstance(press, plan_press.OpenPress)
            self.assertEqual(press.lines, (plan_approval.LineResult(2, "Draft", True, plan_approval.Moved()),))
            self.assertIs(load(2).state, ItemState.QUEUED)
            list_page.deliver(delivery)
            self.assertEqual(attempts, [])

    def test_queue_places_and_an_unchanged_working_item(self) -> None:
        with private_plan() as plan:
            active = the_list.add(KEEPER, "Active", owner=OWNER.id, source="nate",
                                  changes={"state": ItemState.WORKING, "item_type": list_records.ItemType.BUG})
            _ = the_list.reserve_numbers(KEEPER, 2)
            text = line(active.number, "Active") + line(4, "Review") + line(3, "Publish")
            _, state = list_page.save_action(Path.home() / "reviews", urlencode(form(plan, text, "Add to queue")))
            assert state is not None
            rows = the_list.owner_queue(OWNER.id, saved_items().values(), staff.snapshot())
            ranks = {row.item.number: f"Rank {row.place}" for row in rows if row.place is not None}
            press = plan_press.read(KEEPER, plan.id)
            assert isinstance(press, plan_press.CompletePress)
            self.assertEqual(press.texts, {active.number: "No change", 4: ranks[4], 3: ranks[3]})
            the_list.move_before(KEEPER, "L3", "L4")
            current = the_list.owner_queue(OWNER.id, saved_items().values(), staff.snapshot())
            self.assertEqual([row.item.number for row in current if row.place is not None], [3, 4])
            self.assertEqual(plan_press.read(KEEPER, plan.id), press)

    def test_old_model_keeps_the_list_and_sends_nothing(self) -> None:
        with private_plan() as plan, deliveries() as attempts:
            list_settings.write_model(list_records.folder(KEEPER), list_settings.Model.OLD)
            _ = the_list.reserve_numbers(KEEPER, 1)
            body = urlencode(form(plan, line(2, "Draft") + "### Item — Publish\n**After:** none\n"))
            before = saved_items()
            delivery, state = list_page.save_action(Path.home() / "reviews", body)
            assert state is not None
            self.assertIs(plan_press.read(KEEPER, plan.id), plan_press.NoPress.ABSENT)
            self.assertIsInstance(delivery, change_page.NoMessageDelivery)
            list_page.deliver(delivery)
            self.assertEqual(attempts, [])
            # The press reads the shown update of the plan (List 6338). It changes nothing else.
            saved = saved_items()
            read = saved[plan.number]
            self.assertIs(read.unread_at, list_records.NoTimestamp.UNSET)
            self.assertEqual([entry.what for entry in read.log[len(plan.log):]], [list_records.MarkedRead()])
            before[plan.number] = replace(before[plan.number], unread_since=read.unread_since, log=read.log)
            self.assertEqual(saved, before)

    def test_the_old_model_pauses_an_open_approval_until_the_new_model_returns(self) -> None:
        with private_plan() as plan, deliveries() as attempts:
            root = Path.home() / "reviews"
            body = urlencode(form(plan, line(2, "Draft")))
            _ = the_list.reserve_numbers(KEEPER, 1)
            with busy_item(2):
                first, _ = list_page.save_action(root, body)
            assert isinstance(first, list_page.PlanApprovalDelivery)
            self.assertTrue(first.pending)
            press = plan_press.read(KEEPER, plan.id)
            assert isinstance(press, plan_press.OpenPress)
            list_settings.write_model(list_records.folder(KEEPER), list_settings.Model.OLD)
            before = saved_items()
            paused, _ = list_page.save_action(root, body)
            assert isinstance(paused, list_page.PlanApprovalDelivery)
            self.assertTrue(paused.pending)
            list_page.deliver(paused)
            self.assertEqual(attempts, [])
            self.assertEqual(saved_items(), before)
            self.assertEqual(plan_press.read(KEEPER, plan.id), press)
            list_settings.write_model(list_records.folder(KEEPER), list_settings.Model.NEW)
            done, _ = list_page.save_action(root, body)
            assert isinstance(done, list_page.PlanApprovalDelivery)
            self.assertFalse(done.pending)
            list_page.deliver(done)
            self.assertIsInstance(plan_press.read(KEEPER, plan.id), plan_press.CompletePress)
            self.assertEqual(load(2).working_count, 1)
            self.assertEqual([recipient for recipient, _ in attempts], [OWNER.id])

    def test_an_error_in_a_repeat_keeps_the_press_open(self) -> None:
        for module, name in ((list_records, "load"), (staff, "snapshot"), (list_settings, "read_model"),
                             (list_page, "_signed_list_request"), (list_page, "_mark_read_after_action")):
            with self.subTest(read=name), private_plan() as plan, deliveries() as attempts:
                root = Path.home() / "reviews"
                body = urlencode(form(plan, line(2, "Draft")))
                _ = the_list.reserve_numbers(KEEPER, 1)
                broken = list_records.ListError("Cannot read the record.")
                if name == "load":
                    with (patch.object(module, name, side_effect=broken),
                          self.assertRaisesRegex(list_records.ListError, "^Cannot read the record.$")):
                        _ = list_page.save_action(root, body)
                    self.assertIs(plan_press.read(KEEPER, plan.id), plan_press.NoPress.ABSENT)
                with busy_item(2):
                    first, _ = list_page.save_action(root, body)
                assert isinstance(first, list_page.PlanApprovalDelivery)
                self.assertTrue(first.pending)
                press = plan_press.read(KEEPER, plan.id)
                assert isinstance(press, plan_press.OpenPress)
                with patch.object(module, name, side_effect=broken):
                    second, _ = list_page.save_action(root, body)
                assert isinstance(second, list_page.PlanApprovalDelivery)
                self.assertTrue(second.pending)
                if name == "_mark_read_after_action":
                    # The press is complete, but its notices still wait for the repeat.
                    self.assertIsInstance(plan_press.read(KEEPER, plan.id), plan_press.CompletePress)
                else:
                    self.assertEqual(plan_press.read(KEEPER, plan.id), press)
                self.assertEqual(attempts, [])
                third, _ = list_page.save_action(root, body)
                assert isinstance(third, list_page.PlanApprovalDelivery)
                self.assertFalse(third.pending)
                list_page.deliver(third)
                self.assertIsInstance(plan_press.read(KEEPER, plan.id), plan_press.CompletePress)
                self.assertEqual([recipient for recipient, _ in attempts], [OWNER.id])
                invalid = urlencode({**form(plan, line(2, "Draft")), "token": "invalid",
                                     "request": parse_qs(body)["request"][0]})
                with self.assertRaisesRegex(question_record.AnswerRefused, "^the List token does not match this page$"):
                    _ = list_page.save_action(root, invalid)

    def test_a_damaged_press_file_keeps_a_running_press(self) -> None:
        with private_plan() as plan, deliveries() as attempts, redirect_stderr(io.StringIO()):
            root = Path.home() / "reviews"
            _ = the_list.reserve_numbers(KEEPER, 2)
            body = urlencode(form(plan, line(2, "Draft") + line(3, "Check")))
            with busy_item(3):
                first, _ = list_page.save_action(root, body)
            assert isinstance(first, list_page.PlanApprovalDelivery)
            self.assertTrue(first.pending)
            path = plan_press.path(KEEPER, plan.id)
            saved = path.read_bytes()
            for damaged in (b"{", b"[]", b"{}", b"\xff", saved.replace(b'"items"', b'"other"')):
                with self.subTest(damaged=damaged):
                    _ = path.write_bytes(damaged)
                    with self.assertRaises(plan_press.PressUnreadable):
                        _ = list_page.save_action(root, body)
                    self.assertEqual(path.read_bytes(), damaged)
            _ = path.write_bytes(saved)
            second, _ = list_page.save_action(root, body)
            assert isinstance(second, list_page.PlanApprovalDelivery)
            self.assertFalse(second.pending)
            list_page.deliver(second)
            press = plan_press.read(KEEPER, plan.id)
            assert isinstance(press, plan_press.CompletePress)
            self.assertEqual([row.number for row in press.lines], [2, 3])
            self.assertEqual(len(attempts), 2)

    def test_the_producer_gets_one_notice_for_all_lines_of_a_press(self) -> None:
        with private_plan() as plan, deliveries() as attempts, redirect_stderr(io.StringIO()):
            root = Path.home() / "reviews"
            _ = the_list.reserve_numbers(KEEPER, 2)
            body = urlencode(form(plan, line(2, "Draft") + line(3, "Check", after='"Proof"')
                                            + line(98, "Review") + line(99, "Publish")))
            with busy_item(3):
                first, _ = list_page.save_action(root, body)
            assert isinstance(first, list_page.PlanApprovalDelivery)
            self.assertTrue(first.pending)
            self.assertEqual(the_list.feedback_requests(load(plan.number)), {})
            for _ in range(2):
                delivery, _ = list_page.save_action(root, body)
                self.assertFalse(isinstance(delivery, list_page.PlanApprovalDelivery) and delivery.pending)
                list_page.deliver(delivery)
            notice, = the_list.feedback_requests(load(plan.number)).values()
            for title in ("Review", "Publish"):
                self.assertEqual(notice.words.count(f"- {title}: Did not start. "), 1)
            self.assertEqual(notice.words.count("- Check: "), 1)
            self.assertEqual([words for recipient, words in attempts if recipient == plan.producer], [notice.words])

    def test_a_new_press_sends_the_start_notices_of_the_open_press_that_it_replaces(self) -> None:
        with private_plan() as plan, deliveries() as attempts:
            root = Path.home() / "reviews"
            _ = the_list.reserve_numbers(KEEPER, 2)
            text = line(2, "Draft") + line(3, "Review", owner=RUNNER.name)
            with busy_item(3):
                first, _ = list_page.save_action(root, urlencode(form(plan, text)))
            assert isinstance(first, list_page.PlanApprovalDelivery)
            self.assertTrue(first.pending)
            self.assertEqual(attempts, [])
            body = urlencode(form(plan, text, "Add to queue"))
            for _ in range(2):
                delivery, _ = list_page.save_action(root, body)
                list_page.deliver(delivery)
            notice, = the_list.feedback_requests(load(2)).values()
            self.assertEqual(notice.state, "sent")
            self.assertEqual(attempts, [(OWNER.id, notice.words)])
            press = plan_press.read(KEEPER, plan.id)
            assert isinstance(press, plan_press.CompletePress)
            self.assertEqual(press.texts, {2: "No change", 3: "Rank 1"})

    def test_a_new_press_sends_the_failed_start_notice_of_the_complete_press_that_it_replaces(self) -> None:
        with private_plan() as plan, deliveries(fail_first=True) as attempts:
            root = Path.home() / "reviews"
            _ = the_list.reserve_numbers(KEEPER, 2)
            text = line(2, "Draft") + line(3, "Review", owner=RUNNER.name)
            first, _ = list_page.save_action(root, urlencode(form(plan, text)))
            self.assertIsInstance(list_page.deliver_with_outcome(first), change_page.FailedDelivery)
            press = plan_press.read(KEEPER, plan.id)
            assert isinstance(press, plan_press.CompletePress)
            self.assertEqual([recipient for recipient, _ in attempts], [OWNER.id, RUNNER.id])

            with deliveries() as later:
                for expected in ([2], []):
                    delivery, _ = list_page.save_action(root, urlencode(form(plan, text, "Add to queue")))
                    list_page.deliver(delivery)
                    press = plan_press.read(KEEPER, plan.id)
                    assert isinstance(press, plan_press.CompletePress)
                    self.assertEqual([row.number for row in press.earlier], expected)
                notice, = the_list.feedback_requests(load(2)).values()
                self.assertEqual(notice.state, "sent")
                self.assertEqual(later, [(OWNER.id, notice.words)])

    def test_a_failed_producer_notice_stays_pending_and_the_retry_sends_it_once(self) -> None:
        with private_plan() as plan, deliveries() as attempts:
            root = Path.home() / "reviews"
            body = urlencode(form(plan, "### Item — Publish\n**After:** none\n"))
            with patch.object(the_list, "save_feedback", side_effect=OSError("Cannot save the notice.")):
                first, _ = list_page.save_action(root, body)
            assert isinstance(first, list_page.PlanApprovalDelivery)
            self.assertTrue(first.pending)
            list_page.deliver(first)
            self.assertEqual(attempts, [])
            self.assertEqual(the_list.feedback_requests(load(plan.number)), {})
            retry, _ = list_page.save_action(root, body)
            assert isinstance(retry, list_page.PlanApprovalDelivery)
            self.assertFalse(retry.pending)
            list_page.deliver(retry)
            repeated, _ = list_page.save_action(root, body)
            list_page.deliver(repeated)
            saved = load(plan.number)
            notice, = the_list.feedback_requests(saved).values()
            self.assertIn("- Publish: No item number.", notice.words)
            self.assertEqual(notice.state, "sent")
            self.assertEqual(attempts, [(plan.producer, notice.words)])
            self.assertEqual([entry.what for entry in saved.log if isinstance(entry.what, list_records.PageFeedback)], [notice])

    def test_invalid_approval_form(self) -> None:
        with private_plan() as plan:
            fields = form(plan, line(2, "Draft"))
            root = Path.home() / "reviews"
            with self.assertRaisesRegex(question_record.AnswerRefused, "^the List token does not match this page$"):
                _ = list_page.save_action(root, urlencode({**fields, "token": "invalid"}))
            with self.assertRaisesRegex(question_record.AnswerRefused, "^use the form on this page$"):
                _ = list_page.save_action(root, urlencode({k: v for k, v in fields.items() if k != "revision"}))
            for field, value in (("revision", "A" * 64), ("revision", "a" * 63), ("revision", "g" * 64),
                                 ("words", "Approve")):
                with self.subTest(field=field, value=value), self.assertRaisesRegex(
                        question_record.AnswerRefused, "^use the form on this page$"):
                    _ = list_page.save_action(root, urlencode({**fields, field: value}))


class PlanStopTests(ListPageFixture):
    def test_release_starts_each_item_and_sends_each_notice_once(self) -> None:
        self.check_release(damaged=False)

    def test_a_damaged_press_file_keeps_the_stored_press_open(self) -> None:
        self.check_release(damaged=True)

    def check_release(self, *, damaged: bool) -> None:
        _ = write_config_fixture(conf.path("review_links"), "save.retry_seconds=1\n")
        keeper = MORTY.id
        list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
        plan = self.add("Approve the release", ItemState.NEW, item_type=list_records.ItemType.PLAN)
        _ = the_list.reserve_numbers(keeper, 2)
        text = line(2, "Draft", owner=PAGE_OWNER.name) + line(3, "Review", owner=OTHER.name)
        revision = hashlib.sha256(text.encode()).hexdigest()
        path = plan_approval.approved_text(keeper, revision)
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(text, encoding="utf-8")
        with (deliveries() as attempts, patch.object(send_hold, "RELEASE_GRACE_SECONDS", 0.0),
              self.studio_review_server() as origin):
            request, token = list_page.signed_item_request(list_page.ListRecord(keeper, plan),
                                                           list_page.form_secret(self.root / "reviews"))
            body = urlencode({"keeper": keeper, "id": plan.id, "request": request, "token": token,
                              "action": "approve-plan", "revision": revision, "words": "Work on now", "until": ""})
            headers = {"Origin": origin, "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
            connection = HTTPConnection(origin.removeprefix("http://"), timeout=TEST_HANG_GUARD_SECS)
            self.addCleanup(connection.close)
            admission.prepare()
            admission.write(admission.StopRecord("test", admission.StopState.STOPPED, self.root / "backup"))
            try:
                with patch.object(send_hold, "result_wait", return_value=0.1):
                    connection.request("POST", studio_page.PAGE_PATH, body, headers)
                    response = connection.getresponse()
                    data = response.read()
                    self.assertEqual(response.status, 202, data)
                    held = cast(send_hold.HeldFields, json.loads(data))
                self.assertEqual(attempts, [])
                self.assertEqual(the_list.records(keeper), [plan])
                press_file = plan_press.path(keeper, plan.id)
                if damaged:
                    _ = press_file.write_text("{", encoding="utf-8")
            finally:
                admission.write(admission.StopRecord("test", admission.StopState.RELEASED, self.root / "backup"))
            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
            if damaged:
                # A page render also reads the press file, also before the server starts the press.
                with patch.object(plan_approval, "approve", side_effect=plan_approval.approve) as approve:
                    while approve.call_count < 2:
                        self.assertLess(time.monotonic(), deadline, "The server did not repeat the press.")
                        time.sleep(0.01)
                hold_file = self.root / "reviews" / send_hold.HOLD_FOLDER / f"{held['hold']}.json"
                self.assertEqual(cast(send_hold.PendingFile, json.loads(hold_file.read_text()))["state"], "applying")
                self.assertEqual((press_file.read_text(), attempts, the_list.records(keeper)), ("{", [], [plan]))
                press_file.unlink()
            while True:
                connection.request("GET", f"{send_hold.HOLD_PATH}/{held['hold']}", headers=headers)
                response = connection.getresponse()
                result = response.read()
                if response.status != 202:
                    break
                self.assertLess(time.monotonic(), deadline, "The server did not finish the press.")
            self.assertEqual(response.status, 200, result)
            self.assertIsInstance(plan_press.read(keeper, plan.id), plan_press.CompletePress)
        expected: list[tuple[staff.StaffId, str]] = []
        for identity, owner in (("L2", PAGE_OWNER.id), ("L3", OTHER.id)):
            item = list_records.load(keeper, identity)
            self.assertEqual((item.state, item.working_count), (ItemState.WORKING, 1))
            notice, = the_list.feedback_requests(item).values()
            expected.append((owner, notice.words))
        self.assertCountEqual(attempts, expected)
