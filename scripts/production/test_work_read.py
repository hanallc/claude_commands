"""Check what an owner sees and can do in the List."""

import unittest
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

from scripts.production import staff, staff_rows_test_support, the_list
from scripts.production.list_records import (
    DesignNeeded, DesignReady, DesignStarted, EtaStatus, ItemChange, ItemDependency, ItemMark,
    ItemState, ItemType, ListItem, NoStep, NoTimestamp, PlanApproved, RequestedBy, ScheduledRun,
    NoItemType, QuestionItemKind, StepStarted, UnassignedOwner, WorkStep,
)
from scripts.production.work_read import NoPlace, WorkAction, WorkCase, WorkRow, work_read

OWNER = staff.StaffId("00000000-0000-4000-8000-000000000001")
OTHER = staff.StaffId("00000000-0000-4000-8000-000000000002")
NOW = datetime(2026, 12, 22, 15, tzinfo=UTC)
ZONE = timezone(timedelta(hours=-5))
OUT = NoPlace.NOT_IN_QUEUE
NO_STYLE_ITEMS: frozenset[int] = frozenset()
TASK = ListItem(
    number=1, title="Check the release", item_type=ItemType.TASK, owner=OWNER, producer=OWNER,
    unit="", state=ItemState.QUEUED, next_check=NoTimestamp.UNSET, eta=EtaStatus.NOT_ASKED,
    unread_since=NoTimestamp.UNSET, parked_until=NoTimestamp.UNSET, blocked_by=(), related_to=(),
    requested_by=RequestedBy.NATE, opened=NOW, updated=NOW, closed=NoTimestamp.UNSET,
    closing_words="", next_step="", latest_status="", evidence="", done_when="", log=(),
)
WORKING = replace(TASK, state=ItemState.WORKING)
NEW = replace(TASK, state=ItemState.NEW, item_type=ItemType.FEATURE, design=DesignNeeded())
CLOSED = replace(TASK, state=ItemState.CLOSED, closed=NOW, closing_words="The release is ready.")
PLAN = replace(TASK, item_type=ItemType.PLAN, title="Prepare the release")


def after(number: int) -> ItemDependency:
    return ItemDependency(number, "Delivered")


class WorkReadTests(unittest.TestCase):
    def rows(self, owner: staff.StaffId, items: Iterable[ListItem], *, order: tuple[str, ...],
             now: datetime, zone: timezone, style_items: frozenset[int] = NO_STYLE_ITEMS) -> tuple[WorkRow[ListItem], ...]:
        records = tuple(items)
        summaries = tuple(the_list.list_summary(OWNER, item) for item in records)
        full = work_read(owner, iter(records), order=order, now=now, zone=zone, style_items=style_items)
        saved = work_read(owner, iter(summaries), order=order, now=now, zone=zone, style_items=style_items)
        expected = tuple(WorkRow(the_list.list_summary(OWNER, row.item), row.state, row.case, row.action,
                                 row.place, row.reasons, row.step) for row in full)
        self.assertEqual(saved, expected)
        return full

    def check_row(self, row: WorkRow[ListItem], item: ListItem, case: WorkCase, action: WorkAction,
                  place: int | NoPlace, reasons: tuple[str, ...] = (),
                  step: WorkStep | NoStep = NoStep.ABSENT) -> None:
        self.assertEqual(row.item, item)
        self.assertEqual((row.case, row.action, row.place), (case, action, place))
        self.assertEqual(tuple(reason.text for reason in row.reasons), reasons)
        self.assertEqual(row.step, step)

    def test_hidden_items(self) -> None:
        items = (
            replace(TASK, item_type=ItemType.QUESTION),
            replace(TASK, number=2, state=ItemState.ANSWERED),
            replace(TASK, number=3, state=ItemState.DELIVERED),
            replace(CLOSED, number=4),
            replace(TASK, number=5, owner=UnassignedOwner.NOT_RECORDED),
            replace(TASK, number=6, item_type=NoItemType.ABSENT, keyless_question_kind=QuestionItemKind.TO_NATE),
        )
        self.assertEqual(self.rows(OWNER, items, order=(), now=NOW, zone=ZONE), ())

    def test_state_order_and_design_actions(self) -> None:
        event = StepStarted("test", 1, "check", "worker", WorkStep.TESTING, NOW)
        active = replace(WORKING, number=9, working_count=1, log=(ItemChange(NOW, event, "owner"),))
        scheduled = replace(TASK, number=5, state=ItemState.SCHEDULED, item_type=ItemType.SCHEDULED,
                            schedule=ScheduledRun(NOW, "Check the release"))
        started = replace(NEW, number=2, design=DesignStarted("run-2", NOW))
        ready = replace(NEW, number=3, design=DesignReady())
        queued = replace(TASK, number=7)
        items = (ready, started, NEW, scheduled, queued, active, replace(WORKING, number=8))
        rows = self.rows(OWNER, iter(items), order=(), now=NOW, zone=ZONE, style_items=frozenset({5}))
        self.assertEqual([row.item.number for row in rows], [8, 9, 7, 5, 1, 2, 3])
        self.assertEqual([row.state for row in rows], [row.item.state for row in rows])
        self.check_row(rows[1], active, WorkCase.WORKING, WorkAction.CONTINUE, OUT, step=WorkStep.TESTING)
        self.check_row(rows[2], queued, WorkCase.READY, WorkAction.TAKE, 1)
        self.check_row(rows[3], scheduled, WorkCase.SCHEDULED, WorkAction.NOTHING, OUT)
        self.check_row(rows[4], NEW, WorkCase.DESIGN_NEEDED, WorkAction.TAKE_DESIGN, OUT)
        self.check_row(rows[5], started, WorkCase.DESIGN_STARTED, WorkAction.CONTINUE_DESIGN, OUT)
        self.check_row(rows[6], ready, WorkCase.WAITS_FOR_BUTTON, WorkAction.NOTHING, OUT)

    def test_marks_in_each_state(self) -> None:
        for item, place, case, action in (
            (WORKING, OUT, WorkCase.WORKING, WorkAction.CONTINUE),
            (TASK, 1, WorkCase.READY, WorkAction.TAKE),
            (NEW, OUT, WorkCase.DESIGN_NEEDED, WorkAction.TAKE_DESIGN),
        ):
            for mark in ItemMark:
                with self.subTest(state=item.state, mark=mark):
                    marked = replace(item, marks=frozenset({mark}))
                    row, = self.rows(OWNER, (marked,), order=(), now=NOW, zone=ZONE)
                    if mark is ItemMark.NEW_ANSWER:
                        self.check_row(row, marked, case, action, place)
                    else:
                        self.check_row(row, marked, WorkCase.HELD, WorkAction.NOTHING, place, (mark.value,))

    def test_style_and_hold_priority(self) -> None:
        marks = frozenset({ItemMark.PAUSED, ItemMark.NEEDS_ME, ItemMark.BLOCKED, ItemMark.WAITING_ON_QUESTION})
        for item in (WORKING, NEW):
            with self.subTest(state=item.state):
                held = replace(item, marks=marks, blocked_by=(after(99),))
                style = replace(item, number=2)
                first, second = self.rows(OWNER, (style, held), order=(), now=NOW, zone=ZONE,
                                          style_items=frozenset({1, 2}))
                self.check_row(first, held, WorkCase.HELD, WorkAction.NOTHING, OUT,
                               ("Needs me", "Waiting on question", "Blocked", "Paused"))
                self.check_row(second, style, WorkCase.STYLE, WorkAction.TAKE_STYLE_TICKETS, OUT)

    def test_queue_places_and_extra_task_take(self) -> None:
        held = replace(TASK, number=8, marks=frozenset({ItemMark.PAUSED}), blocked_by=(after(99),))
        top = replace(TASK, number=7)
        style = replace(TASK, number=6)
        ordinary = TASK
        feature = replace(TASK, number=2, item_type=ItemType.FEATURE, blocked_by=(after(5),))
        last = replace(TASK, number=3, blocked_by=(after(5),))
        items = (last, feature, ordinary, style, top, held, replace(CLOSED, number=5))
        rows = self.rows(OWNER, iter(items), order=(held.id, top.id, style.id), now=NOW, zone=ZONE,
                         style_items=frozenset({8, 6}))
        first, second, third, fourth, fifth, sixth = rows
        self.check_row(first, held, WorkCase.HELD, WorkAction.NOTHING, 1, ("Paused", "After item 99: no such item"))
        self.check_row(second, top, WorkCase.READY, WorkAction.TAKE, 2)
        self.check_row(third, style, WorkCase.STYLE, WorkAction.TAKE_STYLE_TICKETS, 3)
        self.check_row(fourth, ordinary, WorkCase.READY, WorkAction.NOTHING, 4)
        self.check_row(fifth, feature, WorkCase.READY, WorkAction.NOTHING, 5)
        self.check_row(sixth, last, WorkCase.READY, WorkAction.TAKE, 6)

    def test_task_waits_for_any_link_condition(self) -> None:
        open_item = replace(WORKING, number=4, owner=OTHER)
        for target, reason in ((4, "After item 4"), (99, "After item 99: no such item")):
            with self.subTest(target=target):
                task = replace(TASK, blocked_by=(ItemDependency(target, "Review"),))
                bug = replace(task, number=2, item_type=ItemType.BUG)
                first, second = self.rows(OWNER, (task, bug, open_item), order=(), now=NOW, zone=ZONE)
                self.check_row(first, task, WorkCase.NOT_READY, WorkAction.NOTHING, 1, (reason,))
                self.check_row(second, bug, WorkCase.READY, WorkAction.TAKE, 2)

    def test_other_owner_cycle_and_time(self) -> None:
        linked = replace(TASK, blocked_by=(after(4),))
        other = replace(TASK, number=4, owner=OTHER, blocked_by=(after(1),))
        later = replace(TASK, number=2, not_before=NOW + timedelta(minutes=30))
        ready = replace(TASK, number=3)
        rows = self.rows(OWNER, (linked, other, later, ready), order=(), now=NOW, zone=ZONE)
        first, second, third = rows
        self.check_row(first, linked, WorkCase.NOT_READY, WorkAction.NOTHING, 1,
                       ("After item 4", "After links make a circle"))
        self.check_row(second, later, WorkCase.NOT_READY, WorkAction.NOTHING, 2, ("Not before 10:30 UTC-05:00",))
        self.check_row(third, ready, WorkCase.READY, WorkAction.TAKE, 3)

    def test_plan_counts_and_queue_priority(self) -> None:
        approval = ItemChange(NOW, PlanApproved("v7", "Add to queue"), "nate")
        active = replace(PLAN, number=2, state=ItemState.NEW, log=(approval,))
        delivered = replace(PLAN, number=3)
        closed = replace(CLOSED, number=4, item_type=ItemType.PLAN)
        draft = replace(PLAN, number=5, state=ItemState.NEW)
        top = replace(TASK, number=6)
        items = (
            PLAN, active, delivered, closed, draft, top,
            replace(WORKING, number=7, owner=OTHER, part_of=2),
            replace(TASK, number=8, owner=OTHER, part_of=3, state=ItemState.DELIVERED),
            replace(TASK, number=9, owner=OTHER, part_of=1),
        )
        rows = self.rows(OWNER, iter(items), order=(PLAN.id, top.id), now=NOW, zone=ZONE, style_items=frozenset({1}))
        working, ready, queued, new = rows
        self.assertEqual((working.state, queued.state), (ItemState.WORKING, ItemState.QUEUED))
        self.check_row(working, active, WorkCase.PLAN, WorkAction.NOTHING, OUT)
        self.check_row(ready, top, WorkCase.READY, WorkAction.TAKE, 1)
        self.check_row(queued, PLAN, WorkCase.PLAN, WorkAction.NOTHING, OUT)
        self.check_row(new, draft, WorkCase.WAITS_FOR_BUTTON, WorkAction.NOTHING, OUT)

    def test_after_link_uses_the_counted_plan_state(self) -> None:
        reopened = replace(PLAN, number=2, owner=OTHER, state=ItemState.DELIVERED)
        delivered = replace(PLAN, number=3, owner=OTHER)
        waits = replace(TASK, blocked_by=(after(2),))
        starts = replace(TASK, number=4, blocked_by=(after(3),))
        draft = replace(PLAN, number=2, owner=OTHER, state=ItemState.NEW)
        closed = replace(CLOSED, number=3, owner=OTHER, item_type=ItemType.PLAN)
        finished = replace(TASK, state=ItemState.DELIVERED)
        for pending, complete, pending_member, complete_member in (
            (reopened, delivered, NEW, finished),
            (draft, closed, finished, WORKING),
        ):
            items = (waits, starts, pending, complete,
                     replace(pending_member, number=5, owner=OTHER, part_of=2),
                     replace(complete_member, number=6, owner=OTHER, part_of=3))
            first, second = self.rows(OWNER, iter(items), order=(), now=NOW, zone=ZONE)
            with self.subTest(plan=pending.state):
                self.check_row(first, waits, WorkCase.NOT_READY, WorkAction.NOTHING, 1, ("After item 2",))
            with self.subTest(plan=complete.state):
                self.check_row(second, starts, WorkCase.READY, WorkAction.TAKE, 2)

    def test_owner_move(self) -> None:
        moved = replace(TASK, owner=OTHER)
        unit = staff_rows_test_support.OWNER
        runner = staff_rows_test_support.RUNNER
        for item, current, absent in (
            (TASK, OWNER, OTHER), (moved, OTHER, OWNER),
            (replace(TASK, owner=runner.id, unit=unit.name), runner.id, unit.id),
            (replace(TASK, owner=runner.id, unit="unknown-unit"), runner.id, unit.id),
            (replace(TASK, owner=runner.id, unit=""), runner.id, unit.id),
        ):
            with self.subTest(owner=current, unit=item.unit):
                self.assertEqual(self.rows(absent, (item,), order=(item.id,), now=NOW, zone=ZONE), ())
                row, = self.rows(current, (item,), order=(), now=NOW, zone=ZONE)
                self.check_row(row, item, WorkCase.READY, WorkAction.TAKE, 1)
