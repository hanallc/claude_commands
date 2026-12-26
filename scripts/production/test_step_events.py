"""Check step events and Working counts across List changes."""

import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from scripts.production import list_records, staff, test_the_list, the_list
from scripts.production.list_records import (
    EtaStatus, ItemChange, ItemState, ItemType, ListItem, NoItemType, NoStep, NoTimestamp,
    RequestedBy, StepStarted, WorkStep, shown_step,
)
from scripts.production.step_events import begin_again, first_step, record, return_step, transition, working_count

OWNER = staff.StaffId("00000000-0000-4000-8000-000000000001")
START = datetime(2026, 12, 22, 2, tzinfo=UTC)
WORKING = ListItem(
    number=1, title="Check the page", owner=OWNER, producer=OWNER, unit="", state=ItemState.WORKING,
    next_check=NoTimestamp.UNSET, eta=EtaStatus.NOT_ASKED, unread_since=NoTimestamp.UNSET,
    parked_until=NoTimestamp.UNSET, blocked_by=(), related_to=(), requested_by=RequestedBy.NATE,
    opened=START, updated=START, closed=NoTimestamp.UNSET, closing_words="", next_step="", latest_status="",
    evidence="", done_when="", log=(), working_count=3, item_type=ItemType.BUG,
)
WRITING = StepStarted("e1", 3, "tool", "worker", WorkStep.WRITING, START + timedelta(minutes=2))
FIRST = START + timedelta(minutes=3)
SECOND = START + timedelta(minutes=4)


class StepEventTests(unittest.TestCase):
    def test_first_step(self) -> None:
        for kind, expected in (
            (ItemType.BUG, WorkStep.WRITING),
            (ItemType.ENHANCEMENT, WorkStep.WRITING),
            (ItemType.FEATURE, WorkStep.WRITING),
            (ItemType.INVESTIGATION, WorkStep.INVESTIGATING),
            (ItemType.PROPOSAL, WorkStep.INVESTIGATING),
            (ItemType.TASK, WorkStep.TASK_WORKING),
            (ItemType.SCHEDULED, WorkStep.TASK_WORKING),
            (ItemType.QUESTION, NoStep.ABSENT),
            (ItemType.PLAN, NoStep.ABSENT),
        ):
            with self.subTest(kind=kind):
                self.assertIs(first_step(kind), expected)

        with self.subTest(kind="keyless Question with a Bug report"):
            question = replace(WORKING, item_type=NoItemType.ABSENT,
                               report=list_records.ListReport(list_records.ReportKind.BUG, "key", "Bug"),
                               keyless_question_kind=list_records.QuestionItemKind.TO_NATE)
            before = replace(question, state=ItemState.NEW)
            saved = transition(before, question, FIRST, "morty")
            self.assertIs(shown_step(saved), NoStep.ABSENT)

    def test_return_step(self) -> None:
        for kind, current, found_kind, expected in (
            (ItemType.FEATURE, WorkStep.TESTING, ItemType.TASK, WorkStep.WRITING),
            (ItemType.PROPOSAL, WorkStep.REPORTING, ItemType.BUG, WorkStep.INVESTIGATING),
            (ItemType.TASK, WorkStep.REVIEWING, ItemType.TASK, WorkStep.WRITING),
            (ItemType.TASK, WorkStep.TASK_WORKING, ItemType.BUG, WorkStep.WRITING),
            (ItemType.TASK, WorkStep.REPORTING, ItemType.TASK, WorkStep.TASK_WORKING),
        ):
            with self.subTest(kind=kind, current=current, found=found_kind):
                item = record(replace(WORKING, item_type=kind), replace(WRITING, step=current),
                              source="morty", moment=FIRST)
                found = list_records.FoundWork("Check the link", "The link fails.", "The link opens.",
                                               found_kind, list_records.FoundWorkAnswer.ADD, "The page needs it.")
                self.assertIs(return_step(item, found), expected)

        task = replace(WORKING, item_type=ItemType.TASK)
        found_task = list_records.FoundWork("Check the link", "The link fails.", "The link opens.",
                                            ItemType.TASK, list_records.FoundWorkAnswer.ADD, "The page needs it.")
        proving = replace(WRITING, event_id="proof", step=WorkStep.PROVING, started=SECOND)
        for earlier, expected in (
            (replace(WRITING, step=WorkStep.TASK_WORKING), WorkStep.TASK_WORKING),
            (WRITING, WorkStep.WRITING),
            (replace(WRITING, working_count=2), WorkStep.TASK_WORKING),
        ):
            with self.subTest(earlier=earlier):
                started = record(task, earlier, source="morty", moment=FIRST)
                proof = record(started, proving, source="morty", moment=SECOND)
                self.assertIs(return_step(proof, found_task), expected)

    def test_repeated_id(self) -> None:
        item = record(WORKING, WRITING, source="morty", moment=FIRST)
        for step in (WorkStep.WRITING, WorkStep.TESTING):
            with self.subTest(step=step):
                retry = record(item, replace(WRITING, step=step), source="bob", moment=SECOND)
                self.assertIs(retry, item)
                self.assertIs(shown_step(retry), WorkStep.WRITING)

    def test_log_order_and_shown_step(self) -> None:
        item = record(WORKING, WRITING, source="morty", moment=FIRST)
        for name, count, started, expected in (
            ("late", 3, START, WorkStep.WRITING),
            ("tie", 3, WRITING.started, WorkStep.TESTING),
            ("old count", 2, FIRST, WorkStep.WRITING),
        ):
            with self.subTest(case=name):
                event = StepStarted("e2", count, "tool", "worker", WorkStep.TESTING, started)
                result = record(item, event, source="bob", moment=SECOND)
                self.assertEqual(result.log, (ItemChange(FIRST, WRITING, "morty"), ItemChange(SECOND, event, "bob")))
                self.assertEqual(result.updated, WORKING.updated)
                self.assertEqual(result.unread_since, WORKING.unread_since)
                self.assertIs(shown_step(result), expected)

    def test_close_and_reopen(self) -> None:
        item = record(WORKING, WRITING, source="morty", moment=FIRST)
        closing = replace(item, state=ItemState.CLOSED, closed=SECOND, working_count=0, item_type=ItemType.TASK)
        closed = replace(closing, working_count=working_count(item, closing))
        self.assertEqual(closed.working_count, 3)
        self.assertIs(shown_step(closed), NoStep.ABSENT)
        self.assertEqual(begin_again(closed), closed)

        reopening = replace(closed, state=ItemState.WORKING, closed=NoTimestamp.UNSET)
        reopened = replace(reopening, working_count=working_count(closed, reopening))
        self.assertEqual(reopened.working_count, 4)
        self.assertIs(shown_step(reopened), NoStep.ABSENT)

    def test_working_changes(self) -> None:
        item = record(WORKING, WRITING, source="morty", moment=FIRST)
        again = begin_again(item)
        self.assertEqual(again, replace(item, working_count=4))
        for name, after, count, step in (
            ("new title", replace(item, title="Check the List"), 3, WorkStep.WRITING),
            ("new type", replace(item, item_type=ItemType.FEATURE), 4, NoStep.ABSENT),
            ("begin again", again, 4, NoStep.ABSENT),
            ("both", replace(again, item_type=ItemType.FEATURE), 4, NoStep.ABSENT),
        ):
            with self.subTest(case=name):
                saved = replace(after, working_count=working_count(item, after))
                self.assertEqual(saved.working_count, count)
                self.assertIs(shown_step(saved), step)

        titled = replace(item, title="Bug: the page is slow", item_type=NoItemType.ABSENT)
        self.assertEqual(working_count(titled, replace(titled, item_type=ItemType.BUG)), 3)

    def test_retry_after_restart(self) -> None:
        fixture = test_the_list.TheListTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        item = fixture.add(changes={"state": ItemState.WORKING})
        store = list_records.item_store(test_the_list.MORTY.id)
        with store.locked():
            the_list.save_item(store, record(replace(item, working_count=3), WRITING, source="morty", moment=FIRST))
        loaded = list_records.load(test_the_list.MORTY.id, item.id)
        retry = record(loaded, WRITING, source="morty", moment=SECOND)
        self.assertIs(retry, loaded)
        self.assertEqual([entry.what for entry in retry.log if isinstance(entry.what, StepStarted)], [WRITING])
        self.assertIs(shown_step(retry), WorkStep.WRITING)
