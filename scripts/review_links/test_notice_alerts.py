"""Check the lifetime of each List alert file."""
from __future__ import annotations

from dataclasses import replace
from unittest.mock import patch
from uuid import uuid4

from scripts.production import list_records, staff, the_list
from scripts.review_links import change_page, go_ledger, list_page, notice_alerts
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
            list_page.clear_closed_alerts(root)
            list_page.clear_closed_alerts(root)
            report.assert_called_once()
            self.assertIn(str(bad), str(report.call_args))
        self.assertEqual(len(list(folder.iterdir())), 6)
        bad.unlink()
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
                        self.assertTrue(notice_alerts.apply("key", OWNER.id, members, failure, accept)[0])
                self.assertTrue(notice_alerts.apply("key", OWNER.id, members, failure, accept)[0])
                self.assertTrue(notice_alerts.apply("key", OWNER.id, members, failure, accept)[0])
        self.assertEqual(len(calls), 4)
        self.assertEqual(len(set(calls)), 4)
        self.assertFalse(notice_alerts.apply("key", OWNER.id, members, None, accept)[0])
        self.assertFalse(path.exists())
