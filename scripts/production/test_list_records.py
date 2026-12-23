"""Check how the List reads feedback from newer writers."""

from __future__ import annotations

from unittest.mock import patch

from scripts.production import list_records, staff, the_list
from scripts.review_links import change_page, list_page, staff_names
from scripts.review_links.list_page_test_support import ListPageFixture, MORTY, NOW, OWNER


class ListRecordTests(ListPageFixture):
    def test_feedback_actions_from_newer_writers(self) -> None:
        store = list_records.item_store(MORTY.id)
        names = staff_names.StaffNames(staff.snapshot(), read_colors=False)
        words = "Check the diagram at https://example.invalid/diagram."
        item = self.add("Check the page")
        notice = list_records.PageFeedback("request", words, action="action-words",
                                           recipient=OWNER.id, origin=list_records.PageNoticeOrigin.STUDIO)
        _ = the_list.save_feedback(MORTY.id, item.id, notice)
        path = store.path(item.id)
        original = path.read_text()
        cases = (("producer-assignment", False), ("owner-assignment", False),
                 ("scheduled-assignment", False), ("start-assignment", False),
                 ("not-applied", True), ("moved-form", True))
        for action, visible in cases:
            with self.subTest(action=action):
                _ = path.write_text(original.replace('"action-words"', f'"{action}"'))
                loaded = list_records.load(MORTY.id, item.id)
                saved = the_list.feedback_requests(loaded)["request"]
                self.assertEqual(saved.action, action)
                self.assertEqual(saved.studio_save_notice, action == "moved-form")
                with store.locked():
                    the_list.save_item(store, loaded)
                current = list_records.load(MORTY.id, item.id)
                self.assertEqual(current, loaded)
                log = list_page.item_log(list_page.ListRecord(MORTY.id, current), NOW, names, frozenset())
                self.assertEqual("Check the diagram" in log.markup, visible)
                links = [source.text for source in list_page.item_link_sources(current, current.log, current.next_step)]
                self.assertEqual(words in links, visible)
                facts, _ = list_page.project_studio_row(MORTY.id, current, "revision")
                self.assertIs(facts.get("feedback_recovery"), True)
                if not visible:
                    self.assertEqual(facts["feedback"], ("", "", ""))
                    self.assertIs(the_list.feedback_notice_time(current), list_records.NoTimestamp.UNSET)
                    self.assertEqual(list(list_page.unconfirmed_list_words(current)), [])
                with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send,
                      patch.object(the_list, "deliver_assignment") as assign):
                    list_page.recover_pending(self.root / "reviews")
                    if visible:
                        key = change_page.review_delivery_key(path, item.id, saved.request)
                        send.assert_called_once_with(OWNER.id, change_page.SENDER, words, key=key)
                        assign.assert_not_called()
                    else:
                        assign.assert_called_once()
                        send.assert_not_called()
                after = list_records.load(MORTY.id, item.id)
                self.assertEqual(the_list.feedback_requests(after)["request"].state, "sent" if visible else "pending")

        _ = path.write_text(original.replace('"action-words"', '"unknown-action"'))
        with self.assertRaisesRegex(list_records.ListError, "invalid List feedback action"):
            _ = list_records.load(MORTY.id, item.id)
