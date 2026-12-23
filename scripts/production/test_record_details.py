"""List updates keep the details of each record."""

import json
import unittest
from collections.abc import Generator
from contextlib import contextmanager
from datetime import timedelta
from typing import override
from uuid import uuid4

from scripts.production import list_exchange, list_records, list_settings, test_the_list, the_list
from scripts.production.staff_rows_test_support import OTHER
from scripts.production.test_the_list import BOB, MORTY, START


class RecordDetailsTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.fixture: test_the_list.TheListTests = test_the_list.TheListTests()

    @override
    def setUp(self) -> None:
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def test_item_without_details_omits_the_header(self) -> None:
        item = self.fixture.add()
        _ = the_list.update(MORTY.id, item.id, {"title": "Check the page"}, source="morty")
        self.assertNotIn("record_details", list_records.item_store(MORTY.id).read(item.id).fields)

    def test_updates_keep_record_details(self) -> None:
        for model in list_settings.Model:
            with self.subTest(model=model):
                list_settings.write_model(list_records.folder(MORTY.id), model)
                self.check_updates()

    def check_updates(self) -> None:
        other = self.fixture.add("Prepare the page")
        _ = the_list.close(MORTY.id, other.id, "The page is ready.", source="nate")
        item = self.fixture.add(changes={"item_type": list_records.ItemType.BUG})
        keys = MORTY.id, item.id
        store = list_records.item_store(MORTY.id)
        first, second = f"runner/C{other.number}", f"runner/C{item.number}"
        details = {first: {"title": "Café"}, second: {"words": "東京", "lines": [1, 2]}}
        fields, body = store.read(item.id)
        fields["record_details"] = json.dumps(details, ensure_ascii=False)
        store.write(item.id, fields, body)

        @contextmanager
        def action(name: str) -> Generator[None]:
            with self.subTest(action=name):
                before = store.text(item.id)
                yield
                self.assertNotEqual(store.text(item.id), before)
                self.assertEqual(list_records.load(*keys).record_details, details)

        updates: list[the_list.ItemChanges] = [
            {"title": "Check the heading"},
            {"description": "Read the heading on the page."},
            {"state": list_records.ItemState.WORKING, "eta": list_records.EtaStatus.NO_ETA_YET},
            {"latest_status": "The page opens.", "next_step": "Read the heading.", "eta": START + timedelta(days=1)},
            {"owner": OTHER.id},
            {"producer": BOB.id},
            {"item_type": list_records.ItemType.TASK},
            {"tags": (list_records.Tag("pages"),)},
            {"related_to": (other.number,)},
            {"blocked_by": (list_records.ItemDependency(other.number, the_list.AFTER_CONDITION),)},
            {"marks": frozenset({list_records.ItemMark.PAUSED})},
            {"marks": list_records.NO_ITEM_MARKS},
        ]
        for changes in updates:
            with action(next(iter(changes))):
                _ = the_list.update(*keys, changes, source="morty")
        with action("link"):
            _ = the_list.link(*keys, (first,), source="morty")
        with action("message"):
            message = the_list.save_message(*keys, sender=list_exchange.Nate.USER, recipient=OTHER.id,
                                            action=list_exchange.ConversationAction.ASK, words="What changed?",
                                            request="question", notify=True)
            assert message is not None
        with action("reply"):
            _ = the_list.save_message(*keys, sender=OTHER.id, action=list_exchange.ConversationAction.REPLY,
                                      words="The heading changed.", request="reply", reply_to=message.message.id)
        with action("ask"):
            ask = self.fixture.open_go_request(item)
        with action("answer"):
            _ = the_list.give_go(*keys, ask.ask_id, uuid4().hex, source="nate")
        for key in (first, second):
            with action(key):
                _ = the_list.file_change_verdict_report(item.id, key, "Fix the heading.", title="Check the heading")
        with action("deliver"):
            facts = the_list.DeliveryFacts("Read the heading", "Studio", "I read the heading on the page.")
            _ = the_list.deliver(*keys, facts, source="morty")
        with action("close"):
            _ = the_list.close(*keys, "The heading is correct.", source="nate")
        with action("reopen"):
            _ = the_list.reopen(*keys, source="morty")
