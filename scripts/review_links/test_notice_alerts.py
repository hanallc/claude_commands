"""Check the lifetime of each List alert file."""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from unittest.mock import Mock, patch
from uuid import uuid4

from scripts.lib import conf, file_lock
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import review_hold, send
from scripts.production import list_records, staff, the_list
from scripts.review_links import change_page, go_ledger, list_page, notice_alerts, review_actions
from scripts.review_links.list_page_test_support import ListPageFixture, MORTY, OWNER


class NoticeAlerts(ListPageFixture):
    def test_only_open_notices_keep_files_after_a_complete_read(self) -> None:
        root = self.root / "reviews"
        folder = root / notice_alerts.FOLDER
        expected: set[str] = set()
        for end in ("pending", "receipt", "closed start", "replaced", "removed Go", "closed words"):
            with self.subTest(end=end):
                item = self.add(end)
                request = uuid4().hex
                action = "tell"
                if end == "closed start":
                    action = "follower-start"
                    request = f"list-follower:{MORTY.id}:{item.id}:{request}"
                elif end == "replaced":
                    action = "park"
                note = list_records.PageFeedback(request, "Check the notice.", action=action, recipient=OWNER.id,
                                                typed_words=end == "closed words")
                if end != "removed Go":
                    _ = the_list.save_feedback(MORTY.id, item.id, note)
                if end == "receipt":
                    the_list.deliver_feedback(MORTY.id, item.id, request, lambda _, saved: replace(saved, state="sent"))
                if end.startswith("closed"):
                    _ = the_list.close(MORTY.id, item.id, "The check passed.", source="morty")
                source = list_records.folder(MORTY.id) / f"{item.id}.md"
                name = notice_alerts.filename(list_page.feedback_key(source, item, note), OWNER.id)
                notice_alerts.Group(uuid4().hex, OWNER.current_session, 1).save(folder / name)
                if end in ("pending", "closed words"):
                    expected.add(name)
        bad = root / go_ledger.LEDGER_FOLDER / (uuid4().hex + ".json")
        bad.parent.mkdir(parents=True, exist_ok=True)
        _ = bad.write_text("{")
        with patch("builtins.print") as report:
            with patch.object(go_ledger, "read", side_effect=OSError("The disk is not ready.")):
                list_page.clear_closed_alerts(root)
                list_page.clear_closed_alerts(root)
            report.assert_called_once()
            self.assertIn(str(bad), str(report.call_args))
        self.assertEqual(len(list(folder.iterdir())), 6)
        # No send uses a damaged record.
        list_page.clear_closed_alerts(root)
        self.assertEqual({path.name for path in folder.iterdir()}, expected)

    def test_damage_retry_and_a_new_session_start_new_groups(self) -> None:
        root = self.root / "reviews"
        path = root / notice_alerts.FOLDER / notice_alerts.filename("key", OWNER.id)
        calls: list[str] = []

        def accept(_: change_page.DeliveryFailure, tries: int, key: str) -> bool:
            self.assertEqual(tries, 1)
            self.assertEqual(notice_alerts.read(path).accepted, notice_alerts.Accepted.NONE)
            calls.append(key)
            return True

        members = staff.snapshot()
        failure = change_page.DeliveryFailure(OWNER.id, "offline")
        for event in ("failure", "damage", "session", "retry"):
            with self.subTest(event=event):
                if event == "damage":
                    _ = path.write_text("{")
                    self.assertEqual(notice_alerts.read(path).stops, 0)
                if event == "session":
                    members = staff.StaffSnapshot((replace(OWNER, current_session=staff.StaffId("new")),))
                if event == "retry":
                    with change_page.retry_saved_words():
                        notice_alerts.start_group("key", OWNER.id, members)
                self.assertTrue(notice_alerts.apply("key", OWNER.id, members, failure, accept)[0])
                self.assertTrue(notice_alerts.apply("key", OWNER.id, members, failure, accept)[0])
        self.assertEqual(len(calls), 4)
        self.assertEqual(len(set(calls)), 4)
        self.assertFalse(notice_alerts.apply("key", OWNER.id, members, None, accept)[0])
        self.assertFalse(path.exists())

    def test_one_stop_alert_covers_the_list_and_the_sender(self) -> None:
        _ = write_config_fixture(conf.path("send"), "delivery_copy_limit=1\n")
        root = self.root / "reviews"
        path = root / notice_alerts.FOLDER / notice_alerts.filename("key", OWNER.id)
        stopped = change_page.UnconfirmedDelivery(OWNER.id, "", stopped=True)
        members = staff.snapshot()
        alerts: list[str] = []

        def accept(_: change_page.DeliveryFailure, _tries: int, key: str) -> bool:
            alerts.append(key)
            return True

        def sender_alerted() -> bool:
            notice = send.read_key_states()["key"].get("review_notices", {})[OWNER.id]
            return send.once_accepted("kept-handoff:" + notice)

        with (patch.object(send, "set_list_alert", side_effect=review_hold.MessageStateBusy("The lock is busy.")),
              patch("builtins.print")):
            self.assertTrue(notice_alerts.apply("key", OWNER.id, members, stopped, accept)[0])
        self.assertNotIn("key", send.read_key_states())
        # The next check marks the sender and sends no second alert.
        self.assertFalse(notice_alerts.apply("key", OWNER.id, members, stopped, accept)[0])
        self.assertTrue(sender_alerted())
        self.assertEqual(len(alerts), 1)
        members = staff.StaffSnapshot((replace(OWNER, current_session=staff.StaffId("new")),))
        with patch.object(send, "delivery_copy_limit", return_value=2):
            self.assertFalse(notice_alerts.apply("key", OWNER.id, members, stopped, accept)[0])
        self.assertFalse(sender_alerted())
        self.assertEqual(notice_alerts.read(path).stops, 1)

        def next_session(name: str) -> staff.StaffSnapshot:
            return staff.StaffSnapshot((replace(OWNER, current_session=staff.StaffId(name)),))

        # A hard failure after the stop alert keeps the mark. The next group removes it when the lock is free.
        self.assertTrue(notice_alerts.apply("key", OWNER.id, members, stopped, accept)[0])
        self.assertTrue(notice_alerts.apply("key", OWNER.id, members, change_page.DeliveryFailure(OWNER.id, "offline"), accept)[0])
        self.assertTrue(sender_alerted())
        members = next_session("third")
        with patch.object(send, "delivery_copy_limit", return_value=3):
            with (patch.object(send, "set_list_alert", side_effect=review_hold.MessageStateBusy("The lock is busy.")),
                  patch("builtins.print")):
                self.assertFalse(notice_alerts.apply("key", OWNER.id, members, stopped, accept)[0])
            self.assertTrue(sender_alerted())
            self.assertFalse(notice_alerts.apply("key", OWNER.id, members, stopped, accept)[0])
            self.assertFalse(sender_alerted())

        def accept_late(failure: change_page.DeliveryFailure, tries: int, key: str) -> bool:
            with patch.object(send, "delivery_copy_limit", return_value=3):
                _ = notice_alerts.apply("key", OWNER.id, next_session("fourth"), stopped, accept)
            return accept(failure, tries, key)

        # The alert of an older group does not mark the group that started during its send.
        self.assertTrue(notice_alerts.apply("key", OWNER.id, members, stopped, accept_late)[0])
        self.assertFalse(sender_alerted())

    def test_a_hard_failure_after_an_alert_gives_one_more_alert(self) -> None:
        """This is the open point. A person can get a stop alert and a failure alert in one group."""
        _ = write_config_fixture(conf.path("send"), "delivery_copy_limit=1\n")
        members = staff.snapshot()
        stopped = change_page.UnconfirmedDelivery(OWNER.id, "", stopped=True)
        failure = change_page.DeliveryFailure(OWNER.id, "offline")
        for key, busy in (("free", False), ("busy", True)):
            with self.subTest(key=key):
                accept = Mock(return_value=True)
                lock = file_lock.exclusive(send.STATE / ".lock") if busy else nullcontext()
                with lock, patch.object(notice_alerts, "SENDER_LOCK_SECONDS", 0.05 if busy else 2), patch("builtins.print"):
                    self.assertTrue(notice_alerts.apply(key, OWNER.id, members, stopped, accept)[0])
                    self.assertTrue(notice_alerts.apply(key, OWNER.id, members, failure, accept)[0])
                for later in (stopped, failure):
                    _ = notice_alerts.apply(key, OWNER.id, members, later, accept)
                self.assertEqual(accept.call_count, 2)
                # The busy lock kept the mark away from the sender, so its deadline can give a third alert.
                self.assertEqual(key in send.read_key_states(), not busy)

    def test_each_new_group_permits_one_new_alert(self) -> None:
        """The sender alerted first. Retry words also removes its mark after damage of the alert file."""
        _ = write_config_fixture(conf.path("send"), "delivery_copy_limit=3\n")
        path = notice_alerts.group_path("key", OWNER.id)
        stopped = change_page.UnconfirmedDelivery(OWNER.id, "", stopped=True)
        members = staff.snapshot()
        new_session = staff.StaffSnapshot((replace(OWNER, current_session=staff.StaffId("new")),))
        accept = Mock(return_value=True)

        def sender_alerted() -> bool:
            notice = send.read_key_states()["key"].get("review_notices", {})[OWNER.id]
            return send.once_accepted("kept-handoff:" + notice)

        for event, group in (("retry", members), ("damage", members), ("session", new_session)):
            with self.subTest(event=event):
                path.unlink(missing_ok=True)
                self.assertFalse(notice_alerts.apply("key", OWNER.id, members, stopped, accept)[0])
                self.assertTrue(notice_alerts.set_sender_alert("key", OWNER.id, accepted=True))
                notice_alerts.start_group("key", OWNER.id, members)
                self.assertTrue(sender_alerted())
                if event == "damage":
                    _ = path.write_text("{")
                    # Damage alone keeps the mark, because the person has the first alert.
                    notice_alerts.start_group("key", OWNER.id, members)
                    self.assertTrue(sender_alerted())
                with nullcontext() if event == "session" else change_page.retry_saved_words():
                    notice_alerts.start_group("key", OWNER.id, group)
                self.assertFalse(sender_alerted())
                self.assertTrue(notice_alerts.set_sender_alert("key", OWNER.id, accepted=True))
                # Later checks of the same group keep the mark of the new alert.
                notice_alerts.start_group("key", OWNER.id, group)
                self.assertFalse(notice_alerts.apply("key", OWNER.id, group, stopped, accept)[0])
                self.assertTrue(sender_alerted())
        accept.assert_not_called()

    def test_a_busy_message_lock_delays_only_its_own_notice(self) -> None:
        _ = write_config_fixture(conf.path("send"), "delivery_copy_limit=3\n")
        path = notice_alerts.group_path("key", OWNER.id)
        members = staff.snapshot()
        self.assertEqual(notice_alerts.SENDER_LOCK_SECONDS, 2)
        self.assertTrue(notice_alerts.set_sender_alert("key", OWNER.id, accepted=True))
        with (file_lock.exclusive(send.STATE / ".lock"), patch.object(notice_alerts, "SENDER_LOCK_SECONDS", 0.05),
              patch("builtins.print") as report, change_page.retry_saved_words()):
            notice_alerts.start_group("key", OWNER.id, members)
        # A busy lock is no error.
        report.assert_not_called()
        self.assertTrue(notice_alerts.read(path).clear_mark)
        with notice_alerts.group_lock(path):
            self.assertTrue(notice_alerts.apply("other", OWNER.id, members, change_page.DeliveryFailure(OWNER.id, "offline"),
                                                Mock(return_value=True))[0])
        # The next check removes the mark.
        stopped = change_page.UnconfirmedDelivery(OWNER.id, "", stopped=True)
        self.assertFalse(notice_alerts.apply("key", OWNER.id, members, stopped, Mock())[0])
        self.assertFalse(notice_alerts.read(path).clear_mark)

    def test_two_checks_at_the_same_time_use_one_alert_key(self) -> None:
        members = staff.snapshot()
        failure = change_page.DeliveryFailure(OWNER.id, "offline")
        keys: list[str] = []
        both = threading.Barrier(2, timeout=TEST_HANG_GUARD_SECS)

        def accept(_failed: change_page.DeliveryFailure, _tries: int, key: str) -> bool:
            keys.append(key)
            _ = both.wait()
            return True

        with ThreadPoolExecutor(2) as pool:
            checks = [pool.submit(notice_alerts.apply, "key", OWNER.id, members, failure, accept) for _ in range(2)]
            self.assertEqual([check.result(TEST_HANG_GUARD_SECS)[0] for check in checks], [True, True])
        self.assertEqual(len(keys), 2)
        self.assertEqual(len(set(keys)), 1)

    def test_a_busy_studio_lock_delays_the_alert_to_the_next_check(self) -> None:
        root = self.root / "reviews"
        item = self.add("Check the Studio alert")
        status = change_page.DeliveryStatus(root)
        request = uuid4().hex
        studio = review_actions.StudioNoticeDelivery(MORTY.id, item.id, request, status)
        failure = change_page.DeliveryFailure(OWNER.id, "offline")
        with patch.object(status, "send_pending_alerts") as sent, patch("builtins.print") as report:
            for busy in (True, False):
                lock = file_lock.exclusive(root.resolve() / ".review-link-delivery.lock") if busy else nullcontext()
                with lock, patch.object(list_page, "NOTICE_LOCK_SECONDS", 0.05 if busy else 2):
                    _ = list_page.apply_notices(MORTY.id, item, staff.snapshot(), request, (OWNER.id,), [failure], "Later.", studio=studio)
                self.assertEqual(sent.call_count, int(not busy))
            report.assert_not_called()

    def test_an_unreadable_queue_folder_is_reported_one_time(self) -> None:
        folder = send.STATE / "queue"
        folder.parent.mkdir(parents=True, exist_ok=True)
        _ = folder.write_text("")
        with patch("builtins.print") as report:
            self.assertEqual((notice_alerts.active_rows(), notice_alerts.active_rows()), ([], []))
        report.assert_called_once()
        self.assertIn(str(folder), str(report.call_args))
