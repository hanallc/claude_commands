"""Check wait history and the saved result of a wait."""

import io
import json
import os
import unittest
from contextlib import redirect_stderr
from dataclasses import replace
from datetime import timedelta
from functools import cached_property
from typing import override
from unittest.mock import patch

from scripts.production import followers, list_settings, queue_order, record_store, staff, test_the_list, the_list
from scripts.production import list_records as r
from scripts.production.list_records import ItemMark, ItemState, ItemType
from scripts.production.staff_rows_test_support import RUNNER
from scripts.production.test_list_workflows import KEEPER, PROOF
from scripts.production.test_the_list import START
from scripts.production.test_work_read import TASK
from scripts.review_links import list_page, staff_names

LATER = START + timedelta(hours=1)
LAST = LATER + timedelta(hours=1)
BLOCKED = frozenset({ItemMark.BLOCKED})


def link(number: int) -> r.ItemDependency:
    return r.ItemDependency(number, r.AFTER_CONDITION)


def notices(item: r.ListItem) -> list[r.PageFeedback]:
    return [entry.what for entry in item.log
            if isinstance(entry.what, r.PageFeedback) and entry.what.action == "follower-start"]


class WaitTests(unittest.TestCase):
    def test_last_unbroken_completion(self) -> None:
        delivered = r.ItemChange(START, r.FieldChange("Updated", {"state": ItemState.DELIVERED}), "runner")
        closed = r.ItemChange(LAST, r.FieldChange("Closed", {"state": ItemState.CLOSED}), "nate")
        reopened = r.ItemChange(LATER, r.FieldChange("Updated", {"state": ItemState.WORKING}), "runner")
        first = replace(TASK, number=2, state=ItemState.CLOSED, closed=LAST, log=(delivered, closed))
        second = replace(TASK, number=3, state=ItemState.CLOSED, closed=LATER)
        waits = replace(TASK, opened=START, blocked_by=(link(2), link(3)))
        self.assertEqual(followers.wait_end(waits, (first, second)), LATER)
        for change in (reopened, replace(reopened, what="Reopened")):
            with self.subTest(event=change.what):
                again = replace(first, log=(delivered, change, closed))
                self.assertEqual(followers.wait_end(waits, (again, second)), LAST)
        mixed = replace(waits, blocked_by=(link(2), r.ItemDependency(3, "Review")))
        self.assertEqual(followers.wait_end(mixed, (first, second)), LATER)
        self.assertIs(followers.wait_end(replace(mixed, item_type=ItemType.BUG), (first, second)),
                      followers.NoWaitEnd.ABSENT)

    def test_wait_must_exist_at_the_end(self) -> None:
        done = replace(TASK, number=2, state=ItemState.CLOSED, closed=LATER)
        waits = replace(TASK, opened=START, blocked_by=(link(2),), item_type=ItemType.BUG)
        queued = r.ItemChange(LATER, r.FieldChange("Updated", {"state": ItemState.QUEUED}), "runner")
        linked = r.ItemChange(LATER, r.FieldChange("Updated", {"blocked_by": waits.blocked_by}), "runner")
        handled = r.ItemChange(LATER, r.PageFeedback("ready", "Ready", action="follower-start"), "runner")
        previous = replace(handled, time=START)
        self.assertEqual(followers.wait_end(replace(waits, log=(previous, queued, linked)), (done,)), LATER)
        working = replace(waits, state=ItemState.WORKING)
        self.assertEqual(followers.wait_end(replace(working, marks=BLOCKED), (done,)), LATER)
        question = replace(working, item_type=ItemType.QUESTION, marks=BLOCKED)
        for item in (working, question, replace(waits, blocked_by=()), replace(waits, log=(handled,)),
                     replace(waits, log=(replace(queued, time=LAST),)),
                     replace(waits, log=(replace(linked, time=LAST),))):
            with self.subTest(state=item.state, links=item.blocked_by, log=item.log):
                self.assertIs(followers.wait_end(item, (done,)), followers.NoWaitEnd.ABSENT)
        self.assertIs(followers.wait_end(waits, (replace(done, state=ItemState.WORKING),)),
                      followers.NoWaitEnd.ABSENT)


class SavedFollowerTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.fixture: test_the_list.TheListTests = test_the_list.TheListTests()

    @override
    def setUp(self) -> None:
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        _ = os.environ.pop("SHOWRUNNER_STATE_DIR", None)
        list_settings.write_model(r.folder(KEEPER), list_settings.Model.NEW)

    @cached_property
    def leader(self) -> r.ListItem:
        return self.fixture.add("Prepare the chart", changes={"item_type": ItemType.TASK})

    def follower(self, title: str, state: ItemState, *, marks: frozenset[ItemMark] = BLOCKED,
                 delay: int = 0) -> r.ListItem:
        return self.fixture.add(title, changes={
            "item_type": ItemType.BUG, "state": state, "marks": marks,
            "blocked_by": (link(self.leader.number),), "start_delay_hours": delay,
        })

    def test_delivery_and_repeat(self) -> None:
        queued = self.follower("Review the chart", ItemState.QUEUED, delay=2)
        active = self.follower("Fix the labels", ItemState.WORKING)
        fresh = self.follower("Choose the colors", ItemState.NEW)
        task = self.fixture.add("Send the chart", changes={
            "item_type": ItemType.TASK, "blocked_by": (link(self.leader.number),)})
        _ = the_list.queue_item(KEEPER, queued.id, top=False, source="runner")
        self.fixture.notices.clear()
        with patch.object(the_list, "now", return_value=LATER):
            for _ in range(2):
                _ = the_list.deliver(KEEPER, self.leader.id, PROOF, source="runner")
        with patch.object(the_list, "now", return_value=LAST):
            _ = the_list.close(KEEPER, self.leader.id, "Done.", source="nate")
        self.fixture.check_working(task.id, 1, r.WorkStep.TASK_WORKING)
        self.assertEqual(queue_order.read(RUNNER.id), (queued.id, active.id))
        for item in (queued, active):
            saved = r.load(KEEPER, item.id)
            self.assertEqual((saved.state, saved.marks), (ItemState.QUEUED, r.NO_ITEM_MARKS))
            self.assertEqual(len(notices(saved)), 1)
        delayed = r.load(KEEPER, queued.id)
        self.assertEqual((delayed.start_delay_hours, delayed.not_before), (0, LATER + timedelta(hours=2)))
        untouched = r.load(KEEPER, fresh.id)
        self.assertEqual((untouched.state, notices(untouched)), (ItemState.NEW, []))
        messages = [text for owner, text in self.fixture.notices if owner == RUNNER.id and "can start" in text]
        self.assertEqual(len(messages), 3)
        self.assertTrue(any("The item is Queued. It can start at" in text and "16:00 EST" in text
                            for text in messages), messages)

    def test_held_end_remains_available(self) -> None:
        held = self.follower("Check the scale", ItemState.QUEUED, marks=BLOCKED | {ItemMark.PAUSED})
        unassigned = the_list.add(KEEPER, "Check the units", owner=r.UnassignedOwner.NOT_RECORDED,
                                  source="nate", changes={"item_type": ItemType.BUG, "state": ItemState.QUEUED,
                                                          "blocked_by": held.blocked_by, "marks": BLOCKED})
        active = self.follower("Fix the scale", ItemState.WORKING, marks=held.marks)
        self.fixture.notices.clear()
        with patch.object(the_list, "_start_followers", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            _ = the_list.close(KEEPER, self.leader.id, "Done.", source="nate")
        with patch.object(the_list, "now", return_value=LATER):
            done = the_list.close(KEEPER, self.leader.id, "Done.", source="nate")
        paused = r.load(KEEPER, active.id)
        self.assertEqual((paused.state, paused.marks, paused.updated), (ItemState.QUEUED, {ItemMark.PAUSED}, LATER))
        self.assertEqual(notices(paused), [])
        saved = r.load(KEEPER, held.id)
        self.assertEqual(saved.marks, {ItemMark.PAUSED})
        self.assertEqual(notices(saved), [])
        self.assertFalse(any("can start" in notice[1] for notice in self.fixture.notices))
        self.assertEqual(followers.wait_end(saved, (done,)), START)
        pending = r.load(KEEPER, unassigned.id)
        self.assertEqual(notices(pending), [])
        self.assertEqual(followers.wait_end(pending, (done,)), START)
        with patch.object(the_list, "now", return_value=LAST):
            for item in (held, active):
                _ = the_list.update(KEEPER, item.id, {"marks": r.NO_ITEM_MARKS}, source="runner")
            for _ in range(2):
                _ = the_list.close(KEEPER, self.leader.id, "Done.", source="nate")
        for item in (held, active):
            self.assertEqual(len(notices(r.load(KEEPER, item.id))), 1)
            self.assertEqual([owner for owner, text in self.fixture.notices
                              if text.startswith(f"Item {item.number} can start")], [RUNNER.id])

    def test_one_failed_save_does_not_stop_other_followers(self) -> None:
        items = (self.follower("Check the title", ItemState.QUEUED),
                 self.follower("Check the units", ItemState.QUEUED))
        save = the_list.save_item
        failed: list[str] = []

        def fail_first(store: record_store.NumberedRecords, item: r.ListItem, *,
                       previous_producer: staff.StaffId | None = None) -> None:
            if not failed and item.id in (items[0].id, items[1].id):
                failed.append(item.id)
                raise OSError("Disk full")
            save(store, item, previous_producer=previous_producer)

        self.fixture.notices.clear()
        errors = io.StringIO()
        with patch.object(the_list, "save_item", new=fail_first), redirect_stderr(errors):
            _ = the_list.close(KEEPER, self.leader.id, "Done.", source="nate")
        identity, = failed
        line, = errors.getvalue().splitlines()
        self.assertIn(identity, line)
        self.assertIn("Disk full", line)
        self.assertEqual(notices(r.load(KEEPER, identity)), [])
        other, = (item for item in items if item.id != identity)
        notice, = notices(r.load(KEEPER, other.id))
        self.assertEqual(self.fixture.notices, [(RUNNER.id, notice.words)])

    def test_unlink_saves_the_notice_before_send(self) -> None:
        item = self.follower("Check the labels", ItemState.QUEUED)
        words = json.dumps([self.leader.number, [], "after"])
        request = r.PageRequest("unlink", "unlink-item", words)
        with patch.object(the_list, "_send_assignment_notice", side_effect=SystemExit), self.assertRaises(SystemExit):
            _ = the_list.save_related_item_action(KEEPER, item.id, request)
        saved = r.load(KEEPER, item.id)
        self.assertEqual((saved.state, saved.blocked_by, saved.marks), (ItemState.QUEUED, (), r.NO_ITEM_MARKS))
        notice, = notices(saved)
        self.assertEqual(notice.state, "pending")
        self.fixture.notices.clear()
        for _ in range(2):
            the_list.deliver_start_notice(KEEPER, item.id, notice)
        self.assertEqual(self.fixture.notices, [(RUNNER.id, notice.words)])
        self.assertTrue(notice.words.endswith("The item is Queued."))
        sent = r.load(KEEPER, item.id)
        self.assertFalse(the_list.feedback_requests(sent))
        names = staff_names.StaffNames(staff.snapshot())
        for row, visible in ((saved, True), (sent, False)):
            receipt, = notices(row)
            log = list_page.item_log(list_page.ListRecord(KEEPER, row), START, names, frozenset())
            self.assertEqual("The item is Queued." in log.markup, visible)
            self.assertEqual(list(list_page.log_link_text(receipt)), [("Feedback", notice.words)] if visible else [])

    def test_work_on_now_overrides_the_wait(self) -> None:
        item = self.follower("Fix the scale", ItemState.QUEUED, marks=BLOCKED | {ItemMark.PAUSED})
        started = the_list.work_on_now(KEEPER, item.id, "start")
        self.assertEqual((started.state, started.marks), (ItemState.WORKING, r.NO_ITEM_MARKS))
        _ = the_list.close(KEEPER, self.leader.id, "Done.", source="nate")
        saved = r.load(KEEPER, item.id)
        self.assertEqual((saved.state, notices(saved)), (ItemState.WORKING, []))
