"""Check signed Plan approvals and the delivery of saved notices."""

import hashlib
import unittest
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from scripts.production import list_records, list_settings, plan_approval, staff, the_list
from scripts.production.list_records import ItemState, ListItem
from scripts.production.staff_rows_test_support import OWNER, RUNNER
from scripts.production.test_plan_approval import KEEPER, line, load, private_plan, saved_items
from scripts.review_links import change_page, list_page, question_record


def form(plan: ListItem, text: str, button: str = "Work on now") -> dict[str, str]:
    revision = hashlib.sha256(text.encode()).hexdigest()
    path = plan_approval.approved_text(KEEPER, revision)
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(text, encoding="utf-8")
    request, token = list_page.signed_item_request(list_page.ListRecord(KEEPER, plan),
                                                   list_page.form_secret(Path.home() / "reviews"))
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
            self.assertIs(state.get("plan_approved"), True)
            self.assertEqual(state.get("plan_lines"), [
                {"number": 2, "title": "Draft", "made": True, "result": "started", "reason": ""},
                {"number": 3, "title": "Review", "made": True, "result": "queued", "reason": ""},
                {"number": 4, "title": "Proof", "made": True, "result": "unchanged", "reason": "No owner"},
            ])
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
            self.assertEqual(repeated.get("plan_lines"), state.get("plan_lines"))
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

    def test_queue_reply_keeps_a_failed_line(self) -> None:
        with private_plan() as plan, deliveries() as attempts:
            _ = the_list.reserve_numbers(KEEPER, 1)
            body = urlencode(form(plan, line(99, "Unreserved") + line(2, "Draft"), "Add to queue"))
            delivery, state = list_page.save_action(Path.home() / "reviews", body)
            assert state is not None
            self.assertIs(state.get("plan_approved"), False)
            self.assertEqual(state.get("plan_lines"), [
                {"number": 99, "title": "Unreserved", "made": False, "result": "failed",
                 "reason": "L99: the number is not reserved"},
                {"number": 2, "title": "Draft", "made": True, "result": "queued", "reason": ""},
            ])
            self.assertIs(load(2).state, ItemState.QUEUED)
            list_page.deliver(delivery)
            self.assertEqual(attempts, [])

    def test_old_model_keeps_the_list_and_sends_nothing(self) -> None:
        with private_plan() as plan, deliveries() as attempts:
            list_settings.write_model(list_records.folder(KEEPER), list_settings.Model.OLD)
            _ = the_list.reserve_numbers(KEEPER, 1)
            body = urlencode(form(plan, line(2, "Draft") + "### Item — Publish\n**After:** none\n"))
            before = saved_items()
            delivery, state = list_page.save_action(Path.home() / "reviews", body)
            assert state is not None
            self.assertIs(state.get("plan_approved"), False)
            self.assertIsInstance(delivery, change_page.NoMessageDelivery)
            list_page.deliver(delivery)
            self.assertEqual(attempts, [])
            self.assertEqual(saved_items(), before)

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
