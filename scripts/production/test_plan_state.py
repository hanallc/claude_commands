"""Check the plan states in section 4 of plan version 7."""

import unittest
from dataclasses import replace
from datetime import UTC, datetime

from scripts.production import staff
from scripts.production.list_records import (
    EtaStatus, FieldChange, ItemChange, ItemState, ItemType, ListItem, NoSchedule, NoTimestamp,
    PlanApproved, RequestedBy, ScheduledRun,
)
from scripts.production.plan_state import counted

OWNER = staff.StaffId("00000000-0000-4000-8000-000000000001")
NOW = datetime(2026, 12, 22, tzinfo=UTC)
PLAN = ListItem(
    number=41, title="Prepare the release", item_type=ItemType.PLAN, owner=OWNER, producer=OWNER,
    unit="", state=ItemState.QUEUED, next_check=NoTimestamp.UNSET, eta=EtaStatus.NOT_ASKED,
    unread_since=NoTimestamp.UNSET, parked_until=NoTimestamp.UNSET, blocked_by=(), related_to=(),
    requested_by=RequestedBy.NATE, opened=NOW, updated=NOW, closed=NoTimestamp.UNSET,
    closing_words="", next_step="", latest_status="", evidence="", done_when="", log=(),
)
TASK = replace(PLAN, number=42, title="Check the release", item_type=ItemType.TASK, part_of=PLAN.number)
DELIVERED = replace(TASK, state=ItemState.DELIVERED)
CLOSED = replace(TASK, state=ItemState.CLOSED, closed=NOW, closing_words="The release is ready.")


class PlanStateTests(unittest.TestCase):
    def test_working_takes_priority_after_log_approval(self) -> None:
        approval = ItemChange(NOW, PlanApproved("v7", "Add to queue"), "nate")
        plan = replace(PLAN, state=ItemState.NEW, log=(approval,))
        working = replace(TASK, number=44, state=ItemState.WORKING)
        items = (CLOSED, replace(DELIVERED, number=43), working, replace(TASK, number=45))
        result = counted(plan, iter(items))
        self.assertEqual(result.state, ItemState.WORKING)
        self.assertFalse(result.needs_me)
        self.assertEqual((result.closed, result.total), (1, 4))
        self.assertEqual(result.text, "1 of 4 closed")
        self.assertEqual(plan.state, ItemState.NEW)

    def test_open_item_keeps_the_plan_queued(self) -> None:
        run = ScheduledRun(NOW, "Check the release")
        for state, schedule in ((ItemState.QUEUED, NoSchedule.UNSET), (ItemState.SCHEDULED, run),
                                (ItemState.ANSWERED, NoSchedule.UNSET)):
            with self.subTest(state=state):
                plan = replace(PLAN, state=ItemState.WORKING)
                result = counted(plan, (DELIVERED, replace(TASK, number=43, state=state, schedule=schedule)))
                self.assertEqual(result.state, ItemState.QUEUED)
                self.assertFalse(result.needs_me)
                self.assertEqual((result.closed, result.total), (0, 2))

    def test_delivery_counts_before_and_after_close(self) -> None:
        delivery = ItemChange(NOW, FieldChange("Updated", {"state": ItemState.DELIVERED}), "owner")
        close = ItemChange(NOW, FieldChange("Closed", {"closing_words": "The release is ready."}), "nate")
        for item, closed in ((DELIVERED, 1), (replace(CLOSED, log=(delivery, close)), 2)):
            with self.subTest(state=item.state):
                result = counted(PLAN, (item, replace(CLOSED, number=43)))
                self.assertEqual(result.state, ItemState.DELIVERED)
                self.assertFalse(result.needs_me)
                self.assertEqual((result.closed, result.total), (closed, 2))

    def test_all_closed_without_delivery_needs_me(self) -> None:
        update = ItemChange(NOW, FieldChange("Updated", {"state": ItemState.WORKING}), "owner")
        result = counted(PLAN, (replace(CLOSED, log=(update,)), replace(CLOSED, number=43)))
        self.assertEqual(result.state, ItemState.QUEUED)
        self.assertTrue(result.needs_me)
        self.assertEqual((result.closed, result.total), (2, 2))

    def test_empty_plan_ignores_unrelated_items(self) -> None:
        other = replace(TASK, part_of=40, state=ItemState.WORKING)
        result = counted(PLAN, (PLAN, other))
        self.assertEqual(result.state, ItemState.QUEUED)
        self.assertFalse(result.needs_me)
        self.assertEqual((result.closed, result.total), (0, 0))
        self.assertEqual(result.text, "0 of 0")

    def test_new_item_reopens_a_delivered_plan(self) -> None:
        plan = replace(PLAN, state=ItemState.DELIVERED)
        result = counted(plan, (DELIVERED, replace(TASK, number=43, state=ItemState.NEW)))
        self.assertEqual(result.state, ItemState.QUEUED)
        self.assertFalse(result.needs_me)
        self.assertEqual((result.closed, result.total), (0, 2))

    def test_closed_plan_stays_closed_and_leaves_work_unchanged(self) -> None:
        plan = replace(PLAN, state=ItemState.CLOSED, closed=NOW, closed_by="nate", closing_words="The plan is complete.")
        working = replace(TASK, state=ItemState.WORKING)
        result = counted(plan, (working,))
        self.assertEqual(result.state, ItemState.CLOSED)
        self.assertFalse(result.needs_me)
        self.assertEqual((result.closed, result.total), (0, 1))
        self.assertEqual(working.state, ItemState.WORKING)

    def test_new_plan_without_approval_stays_new(self) -> None:
        plan = replace(PLAN, state=ItemState.NEW)
        result = counted(plan, (CLOSED,))
        self.assertEqual(result.state, ItemState.NEW)
        self.assertFalse(result.needs_me)
        self.assertEqual((result.closed, result.total), (1, 1))
