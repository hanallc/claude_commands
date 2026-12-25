"""Test the push to nate about an alert of cargo-courier that its receiver did not get."""
from __future__ import annotations

from collections.abc import Callable
import json
import os
import time
from typing import cast, override
from unittest import mock
import uuid

from scripts.alerts import switch
from scripts.message import courier_unread, send
from scripts.message.send_test_support import setUpModule as setUpModule
from scripts.message.test_courier_guard import MEMBER, CourierGuardFixture
from scripts.notify import push_texts
from scripts.production import courier_index, staff


class CourierUnreadTests(CourierGuardFixture):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.holder: staff.StaffId = staff.StaffId("")

    @override
    def setUp(self) -> None:
        super().setUp()
        self.holder = self.add_reader()

    def save(self, body: str, minutes: float, *, reason: str = "service_notice", priority: str = "urgent",
             member: str = "") -> Callable[[], None]:
        """Save one message as cargo-courier does, and return its removal."""
        folder = courier_index.pending_folder(f"staff-{member or self.holder}")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{uuid.uuid4()}.json"
        _ = path.write_text(json.dumps({"from": {"name": "cargo-courier", "identity": {"kind": "unavailable", "reason": reason}},
                                        "priority": priority, "body": body}))
        at = time.time() - minutes * 60
        os.utime(path, (at, at))
        return path.unlink

    def pushes(self, minutes: float = 0, *, sent: bool = True) -> list[str]:
        """Run one check, and return the text of each push to nate."""
        with mock.patch.object(push_texts, "send_user_push", return_value=sent) as push:
            courier_unread.report_unread(send.STATE, time.time() + minutes * 60)
        return [cast(push_texts.RenderedPush, call.args[0]).message for call in push.call_args_list]

    def test_nate_gets_one_push_for_one_condition(self) -> None:
        remove_first = self.save("The first alert.", 14)
        self.assertEqual(self.pushes(), [])
        text, = self.pushes(1)
        self.assertIn('this report: "The first alert."', text)
        # A second alert in the same condition gives no second push.
        remove_second = self.save("The second alert.", 20)
        remove_first()
        self.assertEqual(self.pushes(1), [])
        remove_second()
        self.assertEqual(self.pushes(1), [])
        _ = self.save("The third alert.", 15)
        self.assertEqual(len(self.pushes()), 1)

    def test_only_a_late_alert_for_the_holder_gives_a_push(self) -> None:
        _ = self.save("A message of a session.", 60, reason="no_session")
        _ = self.save("A notice for a sender.", 60, priority="routine")
        _ = self.save("An alert before the duty moved.", 60, member=MEMBER)
        folder = courier_index.pending_folder(f"staff-{self.holder}")
        for name, content in (("half", '{"from"'), ("list", "[]"), ("empty", '{"from": null}')):
            path = folder / f"{name}.json"
            _ = path.write_text(content)
            os.utime(path, (0, 0))
        self.assertEqual(self.pushes(), [])

    def test_a_push_that_fails_is_sent_again(self) -> None:
        _ = self.save("The alert.", 15)
        self.assertEqual([len(self.pushes(sent=sent)) for sent in (False, True, True)], [1, 1, 0])

    def test_mail_that_send_py_took_gives_no_push(self) -> None:
        _ = self.save("The alert.", 15)
        courier_index.save_stop(staff.record_path(), f"staff-{self.holder}", courier_index.MailboxStop.TAKEN, self.holder)
        self.assertEqual(self.pushes(), [])

    def test_nate_gets_no_push_when_the_alert_is_off(self) -> None:
        _ = self.save("The alert.", 15)
        with mock.patch.object(switch, "allowed", return_value=False):
            self.assertEqual(self.pushes(), [])
