"""Check both Plan buttons and recovery after each approval write."""
from __future__ import annotations

import hashlib
import io
import json
import os
import unittest
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager, redirect_stderr
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from scripts.lib import atomic_file
from scripts.list_stop import admission
from scripts.production import list_records, list_settings, plan_approval, plan_press, queue_order, record_store, staff, test_the_list, the_list
from scripts.production.list_records import (
    ItemChange, ItemMark, ItemState, ItemType, ListItem, PageFeedback, PlanApproved, StepStarted, UnassignedOwner,
)
from scripts.production.plan_approval import ApprovalButton, Failed, Moved, ProducerLine, Refused, Started, Unchanged
from scripts.production.staff_rows_test_support import OWNER, RUNNER
from scripts.production.test_the_list import BOB, MORTY, START
from scripts.review_links import list_page

KEEPER = MORTY.id
REQUEST = "a" * 32
BUTTONS: tuple[ApprovalButton, ...] = ("Work on now", "Add to queue")


@contextmanager
def private_plan() -> Generator[ListItem]:
    fixture = test_the_list.TheListTests()
    try:
        fixture.setUp()
        admission.prepare()
        with admission.operation():
            list_settings.write_model(list_records.folder(KEEPER), list_settings.Model.NEW)
            yield fixture.add("Improve the page", changes={"item_type": ItemType.PLAN, "state": ItemState.WORKING})
    finally:
        _ = fixture.doCleanups()


def line(number: int, title: str, *, owner: str = OWNER.name, after: str = "none") -> str:
    return f"### Item {number} — {title}\n**Owner:** {owner}\n**After:** {after}\n"


def load(number: int) -> ListItem:
    return list_records.load(KEEPER, f"L{number}")


def queued(title: str) -> ListItem:
    item = the_list.add(KEEPER, title, owner=OWNER.id, source="nate", changes={"item_type": ItemType.BUG})
    return the_list.queue_item(KEEPER, item.id, top=False, source="nate")


@contextmanager
def busy_item(number: int) -> Generator[None]:
    """Refuse the file of one item for a time."""
    def wait_for[**P, R](add: Callable[P, R]) -> Callable[P, R]:
        def held(*args: P.args, **kwargs: P.kwargs) -> R:
            if kwargs.get("number") == the_list.ReservedNumber(number):
                raise OSError("The item file is busy.")
            return add(*args, **kwargs)
        return held

    with patch.object(the_list, "add", wait_for(the_list.add)):
        yield


class Stopped(BaseException):
    """The process stopped after a successful write."""


def stop_after[**P, R](write: Callable[P, R], occurrence: int = 1) -> Callable[P, R]:
    def interrupted(*args: P.args, **kwargs: P.kwargs) -> R:
        nonlocal occurrence
        result = write(*args, **kwargs)
        occurrence -= 1
        if occurrence == 0:
            raise Stopped
        return result
    return interrupted


def saved_items() -> dict[int, ListItem]:
    """Ignore only the random step IDs when comparing two independent Lists."""
    def stable(entry: ItemChange) -> ItemChange:
        if isinstance(entry.what, StepStarted):
            return replace(entry, what=replace(entry.what, event_id="step"))
        return entry

    return {item.number: replace(item, log=tuple(map(stable, item.log)))
            for item in the_list.records(KEEPER, include_closed=True)}


class PlanApprovalTests(unittest.TestCase):
    def test_existing_states(self) -> None:
        for button in BUTTONS:
            with self.subTest(button=button), private_plan() as plan:
                items: list[ListItem] = []
                for state in (ItemState.NEW, ItemState.WORKING, ItemState.DELIVERED, ItemState.SCHEDULED,
                              ItemState.ANSWERED, ItemState.CLOSED):
                    changes: the_list.ItemChanges = {"state": state, "item_type": ItemType.BUG}
                    if state is ItemState.SCHEDULED:
                        changes.update(item_type=ItemType.SCHEDULED, schedule=list_records.ScheduledRun(START, "Read it."))
                    if state is ItemState.ANSWERED:
                        changes["item_type"] = ItemType.QUESTION
                    if state is ItemState.CLOSED:
                        changes["state"] = ItemState.NEW
                    item = the_list.add(KEEPER, f"Original {state}", owner=RUNNER.id, source="nate", changes=changes)
                    if state is ItemState.CLOSED:
                        item = the_list.close(KEEPER, item.id, "Complete.", source="nate")
                    items.append(load(item.number))
                text = "".join(line(item.number, f"Changed {item.number}") for item in items)
                result = plan_approval.approve(KEEPER, plan.id, text, button, REQUEST)
                self.assertTrue(result.approved)
                self.assertEqual([(row.number, row.made, row.result) for row in result.lines],
                                 [(item.number, False, Unchanged(item.state.value)) for item in items])
                self.assertEqual([load(item.number) for item in items], [replace(item, part_of=plan.number) for item in items])
                press = plan_press.read(KEEPER, plan.id)
                assert isinstance(press, plan_press.CompletePress)
                prefix = "Did not start: " if button == "Work on now" else "Not added: "
                self.assertEqual([press.texts[item.number] for item in items], [
                    prefix + f"it is New. Press {button} on the item.", "No change", prefix + "it is Delivered.",
                    prefix + "it is Scheduled. It starts at its time.", prefix + "it is Answered.", prefix + "it is Closed.",
                ])

    def test_a_present_item_becomes_part_of_the_plan(self) -> None:
        for button in BUTTONS:
            for stop in (0, 1, 2):
                with self.subTest(button=button, stop=stop), private_plan() as plan:
                    other = the_list.add(KEEPER, "Improve the server", owner=RUNNER.id, source="nate",
                                         changes={"item_type": ItemType.PLAN, "state": ItemState.WORKING})
                    ready, waiting, closed, elsewhere = (queued(title) for title in ("Draft", "Review", "Read", "Publish"))
                    waiting = the_list.wait_after(KEEPER, waiting.id, (plan.number,), "", source="nate")
                    closed = the_list.close(KEEPER, closed.id, "Complete.", source="nate")
                    elsewhere = the_list.update(KEEPER, elsewhere.id, {"part_of": other.number}, source="nate")
                    items = (ready, waiting, closed, elsewhere, load(plan.number))
                    text = "".join(line(item.number, item.title) for item in items)
                    order = queue_order.read(OWNER.id)
                    if stop:
                        with (patch.object(the_list, "save_item", stop_after(the_list.save_item, stop)),
                              self.assertRaises(Stopped)):
                            _ = plan_approval.approve(KEEPER, plan.id, text, button, REQUEST)
                        self.assertFalse(any(isinstance(entry.what, PlanApproved) for entry in load(plan.number).log))
                    result = plan_approval.approve(KEEPER, plan.id, text, button, REQUEST)
                    self.assertTrue(result.approved)
                    self.assertEqual([load(item.number).part_of for item in items],
                                     [plan.number, plan.number, plan.number, other.number, list_records.NoPlan.ABSENT])
                    self.assertFalse(any(row.made for row in result.lines))
                    self.assertEqual(load(closed.number), replace(closed, part_of=plan.number))
                    self.assertEqual(result.lines[4].result, Refused())
                    failure = "Did not start." if button == "Work on now" else "Not added to the queue."
                    self.assertEqual(result.for_producer, (
                        ProducerLine(elsewhere.title, f"Item {elsewhere.number} is part of Plan {other.number} and stays there."),
                        ProducerLine(plan.title, f"{failure} Item {plan.number} is this Plan. A Plan cannot be part of itself.")))
                    linked = load(waiting.number)
                    self.assertEqual(linked.blocked_by, ())
                    self.assertEqual(sum(isinstance(entry.what, str) and "now part of that Plan" in entry.what
                                         for entry in linked.log), 1)
                    if button == "Add to queue":
                        self.assertEqual(load(ready.number), replace(ready, part_of=plan.number))
                        self.assertEqual((linked.state, linked.marks), (waiting.state, waiting.marks))
                        self.assertEqual(load(elsewhere.number), elsewhere)
                        self.assertEqual(queue_order.read(OWNER.id), order)
                    before = saved_items()
                    self.assertEqual(plan_approval.approve(KEEPER, plan.id, text, button, REQUEST), result)
                    self.assertEqual(saved_items(), before)

    def test_a_blocked_task_that_waits_only_for_the_plan_starts_only_with_the_button(self) -> None:
        for button in BUTTONS:
            with self.subTest(button=button), private_plan() as plan:
                task = the_list.add(KEEPER, "Draft", owner=OWNER.id, source="nate", from_unit_queue=True, changes={
                    "state": ItemState.QUEUED, "item_type": ItemType.TASK, "marks": frozenset({ItemMark.BLOCKED}),
                    "blocked_by": (list_records.ItemDependency(plan.number, list_records.AFTER_CONDITION),)})
                self.assertEqual((task.state, task.marks), (ItemState.QUEUED, {ItemMark.BLOCKED}))
                result = plan_approval.approve(KEEPER, plan.id, line(task.number, task.title), button, REQUEST)
                self.assertTrue(result.approved)
                item = load(task.number)
                self.assertEqual((item.part_of, item.blocked_by, item.marks), (plan.number, (), list_records.NO_ITEM_MARKS))
                notices = tuple(the_list.feedback_requests(item).values())
                if button == "Add to queue":
                    self.assertEqual((item.state, item.working_count, notices), (ItemState.QUEUED, 0, ()))
                    self.assertEqual(result.lines[0].result, Unchanged("Queued"))
                else:
                    self.assertEqual((item.state, item.working_count), (ItemState.WORKING, 1))
                    notice, = notices
                    self.assertEqual((result.lines[0].result, notice.recipient), (Started(notice.request), OWNER.id))

    def test_an_item_does_not_wait_for_its_own_plan(self) -> None:
        for button in BUTTONS:
            with self.subTest(button=button), private_plan() as plan:
                present = queued("Review")
                _ = the_list.reserve_numbers(KEEPER, 2)
                text = (line(plan.number, plan.title) + line(present.number, "Review", after=f"item {plan.number}")
                        + line(3, "Draft", after=f"item {plan.number}")
                        + line(4, "Publish", after=f'"{plan.title}", item {present.number}'))
                result = plan_approval.approve(KEEPER, plan.id, text, button, REQUEST)
                self.assertTrue(result.approved)
                items = [load(number) for number in (present.number, 3, 4)]
                self.assertEqual([the_list.after_numbers(item) for item in items], [(), (), (present.number,)])
                self.assertEqual([(item.next_step, item.marks) for item in items], [("", list_records.NO_ITEM_MARKS)] * 3)
                reason = f"After names item {plan.number}, which is this Plan. The item does not wait for it."
                self.assertEqual(result.for_producer[:3],
                                 tuple(ProducerLine(title, reason) for title in ("Review", "Draft", "Publish")))
                self.assertEqual([issue.title for issue in result.for_producer[3:]], [plan.title])
                states = [item.state for item in items]
                if button == "Work on now":
                    self.assertEqual(states, [ItemState.WORKING, ItemState.WORKING, ItemState.QUEUED])
                else:
                    self.assertEqual(states, [ItemState.QUEUED] * 3)
                    self.assertEqual(queue_order.read(OWNER.id), (present.id, "L3", "L4"))

    def test_an_item_does_not_wait_for_the_title_of_a_plan_without_a_line(self) -> None:
        for button in BUTTONS:
            with self.subTest(button=button), private_plan() as plan:
                present = queued("Review")
                text = line(present.number, "Review", after=f'"{plan.title}"')
                self.assertTrue(plan_approval.approve(KEEPER, plan.id, text, button, REQUEST).approved)
                self.assertEqual(the_list.after_numbers(load(present.number)), ())

    def test_a_new_item_names_the_button_only_when_the_item_shows_it(self) -> None:
        for button in BUTTONS:
            with self.subTest(button=button), private_plan() as plan:
                cases = ((ItemType.BUG, OWNER.id, f" Press {button} on the item."), (ItemType.QUESTION, OWNER.id, ""),
                         (ItemType.PLAN, OWNER.id, ""), (ItemType.BUG, list_records.UnassignedOwner.NOT_RECORDED, ""))
                items = [the_list.add(KEEPER, f"Check {place}", owner=owner, source="nate",
                                      changes={"state": ItemState.NEW, "item_type": kind})
                         for place, (kind, owner, _) in enumerate(cases)]
                text = "".join(line(item.number, item.title) for item in items)
                _ = plan_approval.approve(KEEPER, plan.id, text, button, REQUEST)
                press = plan_press.read(KEEPER, plan.id)
                assert isinstance(press, plan_press.CompletePress)
                prefix = "Did not start" if button == "Work on now" else "Not added"
                self.assertEqual([press.texts[item.number] for item in items],
                                 [f"{prefix}: it is New.{end}" for _, _, end in cases])

    def test_work_on_now_starts_ready_tasks_questions_and_plans_and_moves_waiting_ones_first(self) -> None:
        for kind in (ItemType.TASK, ItemType.QUESTION, ItemType.PLAN):
            with self.subTest(kind=kind), private_plan() as plan:
                other = queued("Other work")
                ready = the_list.add(KEEPER, "Draft", owner=OWNER.id, source="nate", from_unit_queue=True,
                                     changes={"state": ItemState.QUEUED, "item_type": kind})
                waiting = the_list.add(KEEPER, "Review", owner=OWNER.id, source="nate", from_unit_queue=True,
                                       changes={"state": ItemState.QUEUED, "item_type": kind,
                                                "marks": frozenset({ItemMark.PAUSED})})
                self.assertEqual((ready.state, waiting.state), (ItemState.QUEUED, ItemState.QUEUED))
                text = line(ready.number, ready.title) + line(waiting.number, waiting.title)
                result = plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST)
                self.assertTrue(result.approved)
                started, moved = result.lines
                self.assertIsInstance(started.result, Started)
                self.assertIs(load(ready.number).state, ItemState.WORKING)
                self.assertEqual(moved.result, Moved())
                self.assertEqual(load(waiting.number), replace(waiting, part_of=plan.number))
                self.assertEqual(queue_order.read(OWNER.id), (waiting.id, other.id))

    def test_work_on_now_starts_the_item_and_notifies_the_owner_at_start(self) -> None:
        with private_plan() as plan:
            target = queued("Draft")
            start = the_list.work_on_now

            def reassign(keeper: staff.StaffId, identity: str, request: str, *,
                         check: Callable[[ListItem], None]) -> ListItem:
                _ = the_list.update(keeper, identity, {"owner": RUNNER.id}, source="nate")
                return start(keeper, identity, request, check=check)

            with patch.object(the_list, "work_on_now", reassign):
                result = plan_approval.approve(KEEPER, plan.id, line(target.number, target.title), "Work on now", REQUEST)
            self.assertTrue(result.approved)
            item = load(target.number)
            self.assertEqual((item.owner, item.state), (RUNNER.id, ItemState.WORKING))
            notice, = the_list.feedback_requests(item).values()
            self.assertEqual(result.lines[0].result, Started(notice.request))
            self.assertEqual(notice.recipient, RUNNER.id)

    def test_a_waiting_item_joins_the_current_owners_queue_in_plan_order(self) -> None:
        for button in BUTTONS:
            for placed in (False, True):
                with self.subTest(button=button, placed=placed), private_plan() as plan:
                    other = the_list.add(KEEPER, "Other work", owner=RUNNER.id, source="nate",
                                         changes={"item_type": ItemType.BUG})
                    _ = the_list.queue_item(KEEPER, other.id, top=False, source="nate")
                    _ = the_list.reserve_numbers(KEEPER, 3 if placed else 1)
                    text = line(3, "Review", after="item 2")
                    if placed:
                        text = (line(4, "Draft", owner=RUNNER.name, after="item 2") + text
                                + line(5, "Publish", owner=RUNNER.name, after="item 2"))
                    locked = queue_order.locked

                    @contextmanager
                    def reassign_before_lock(owner: staff.StaffId) -> Generator[None]:
                        if owner == OWNER.id:
                            _ = the_list.update(KEEPER, "L3", {"owner": RUNNER.id}, source="nate")
                        with locked(owner):
                            yield

                    with patch.object(queue_order, "locked", reassign_before_lock):
                        result = plan_approval.approve(KEEPER, plan.id, text, button, REQUEST)
                    self.assertTrue(result.approved)
                    item = load(3)
                    self.assertEqual((item.owner, item.state), (RUNNER.id, ItemState.QUEUED))
                    self.assertEqual([row.result for row in result.lines if row.number == 3], [Moved()])
                    self.assertEqual(queue_order.read(OWNER.id), ())
                    group = ("L4", "L3", "L5") if placed else ("L3",)
                    expected = (*group, other.id) if button == "Work on now" else (other.id, *group)
                    self.assertEqual(queue_order.read(RUNNER.id), expected)

    def test_an_arrived_item_that_does_not_load_keeps_its_queue_entry(self) -> None:
        with private_plan() as plan:
            _ = the_list.reserve_numbers(KEEPER, 2)
            text = line(2, "Draft") + line(3, "Review")
            waiting = ["L2", "L3"]
            locked, load_item = queue_order.locked, list_records.load

            def load_fails(keeper: staff.StaffId, identity: str) -> ListItem:
                if identity == "L2":
                    raise ValueError("Damaged record")
                return load_item(keeper, identity)

            @contextmanager
            def reassign_before_lock(owner: staff.StaffId) -> Generator[None]:
                if owner == OWNER.id and waiting:
                    moving = tuple(waiting)
                    waiting.clear()
                    with patch.object(queue_order, "locked", locked):
                        for identity in moving:
                            _ = the_list.update(KEEPER, identity, {"owner": RUNNER.id}, source="nate")
                with locked(owner):
                    if owner == RUNNER.id:
                        with patch.object(list_records, "load", load_fails):
                            yield
                    else:
                        yield

            with patch.object(queue_order, "locked", reassign_before_lock):
                result = plan_approval.approve(KEEPER, plan.id, text, "Add to queue", REQUEST)
            self.assertEqual([row.result for row in result.lines], [Refused(), Moved()])
            self.assertEqual(queue_order.read(RUNNER.id), ("L2", "L3"))

    def test_button_order_and_repeated_approval(self) -> None:
        for button in BUTTONS:
            with self.subTest(button=button), private_plan() as plan:
                first = queued("Other work")
                ready = queued("Existing work")
                paused = queued("Waiting work")
                paused = the_list.update(KEEPER, paused.id, {"marks": frozenset({ItemMark.PAUSED})}, source="nate")
                _ = the_list.reserve_numbers(KEEPER, 4)
                text = (line(6, "Publish", after='"Draft"') + line(5, "Review", after="item 7")
                        + line(paused.number, "Revised title") + line(ready.number, "Existing work")
                        + line(7, "Draft") + line(8, "Task: Check the result", owner=RUNNER.name))
                result = plan_approval.approve(KEEPER, plan.id, text, button, REQUEST)
                self.assertTrue(result.approved)
                self.assertEqual([(r.number, r.made) for r in result.lines],
                                 [(6, True), (5, True), (4, False), (3, False), (7, True), (8, True)])
                self.assertCountEqual([issue.title for issue in result.for_producer], ["Publish", "Review"])
                self.assertEqual(load(4), replace(paused, part_of=plan.number))
                self.assertEqual(load(8).item_type, ItemType.ENHANCEMENT)
                self.assertEqual(load(8).owner, RUNNER.id)
                for number in (5, 6):
                    self.assertEqual(the_list.after_numbers(load(number)), (7,))
                    self.assertEqual(load(number).state, ItemState.QUEUED)
                for number in (5, 6, 7, 8):
                    item = load(number)
                    self.assertEqual(item.part_of, plan.number)
                    self.assertEqual(item.log[0].source, f"plan {plan.number}, revision {result.revision}")
                self.assertEqual(result.revision, hashlib.sha256(text.encode()).hexdigest())
                copy = plan_approval.approved_text(KEEPER, result.revision)
                self.assertEqual(copy.read_text(encoding="utf-8"), text)
                event = ItemChange(START, PlanApproved(result.revision, button), list_records.PAGE_SOURCE)
                self.assertEqual(load(plan.number), replace(plan, log=(*plan.log, event)))
                if button == "Work on now":
                    self.assertEqual(queue_order.read(OWNER.id), ("L6", "L5", paused.id, first.id))
                    self.assertEqual(queue_order.read(RUNNER.id), ())
                    self.assertEqual([r.result for r in result.lines[:3]], [Moved(), Moved(), Moved()])
                    for row in result.lines[3:]:
                        started = load(row.number)
                        self.assertEqual((started.state, started.working_count), (ItemState.WORKING, 1))
                        notice, = [entry.what for entry in started.log if isinstance(entry.what, PageFeedback)]
                        self.assertEqual(row.result, Started(notice.request))
                        self.assertEqual(notice.recipient, started.owner)
                else:
                    self.assertEqual(queue_order.read(OWNER.id), (first.id, ready.id, paused.id, "L6", "L5", "L7"))
                    self.assertEqual(queue_order.read(RUNNER.id), ("L8",))
                    self.assertEqual(load(3), replace(ready, part_of=plan.number))
                    press = plan_press.read(KEEPER, plan.id)
                    assert isinstance(press, plan_press.CompletePress)
                    self.assertEqual((press.texts[3], press.texts[4]), ("No change", "No change"))
                    self.assertEqual([r.result for r in result.lines],
                                     [Moved(), Moved(), Unchanged("Queued"), Unchanged("Queued"), Moved(), Moved()])
                before = saved_items()
                order = queue_order.read(OWNER.id)
                self.assertEqual(plan_approval.approve(KEEPER, plan.id, text, button, REQUEST), result)
                self.assertEqual(saved_items(), before)
                self.assertEqual(queue_order.read(OWNER.id), order)

    def test_repeat_preserves_a_queue_move_after_a_partial_approval(self) -> None:
        with private_plan() as plan:
            other = queued("Other work")
            _ = the_list.reserve_numbers(KEEPER, 3)
            text = line(3, "First", after="item 2") + line(4, "Second", after="item 2") + line(5, "Last")
            with busy_item(5):
                first = plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST)
            self.assertFalse(first.approved)
            self.assertEqual(queue_order.read(OWNER.id), ("L3", "L4", other.id))
            the_list.move_before(KEEPER, "L4", "L3")
            done = plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST)
            self.assertTrue(done.approved)
            self.assertEqual(done.lines[:2], first.lines[:2])
            self.assertEqual(queue_order.read(OWNER.id), ("L4", "L3", other.id))
            self.assertEqual(load(5).working_count, 1)
            the_list.move_before(KEEPER, other.id, "L4")
            before = saved_items()
            stamp = record_store.file_stamp(plan_press.path(KEEPER, plan.id))
            self.assertEqual(plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST), done)
            self.assertEqual(record_store.file_stamp(plan_press.path(KEEPER, plan.id)), stamp)
            self.assertEqual(queue_order.read(OWNER.id), (other.id, "L4", "L3"))
            self.assertEqual(saved_items(), before)

    def test_work_on_now_inserts_the_second_waiting_item_after_the_first_on_retry(self) -> None:
        for moved, expected in ((False, ("L3", "L4", "L2")), (True, ("L2", "L3", "L4"))):
            with self.subTest(moved=moved), private_plan() as plan:
                other = queued("Other work")
                _ = the_list.reserve_numbers(KEEPER, 2)
                text = line(3, "First", after="item 2") + line(4, "Second", after="item 2")
                with busy_item(4):
                    first = plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST)
                self.assertFalse(first.approved)
                self.assertIsInstance(first.lines[1].result, Failed)
                self.assertEqual(queue_order.read(OWNER.id), ("L3", other.id))
                if moved:
                    the_list.move_before(KEEPER, other.id, "L3")
                done = plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST)
                self.assertTrue(done.approved)
                self.assertEqual(queue_order.read(OWNER.id), expected)

    def test_replaced_press_cannot_start_an_item_or_replace_the_new_result(self) -> None:
        with private_plan() as plan:
            _ = the_list.reserve_numbers(KEEPER, 2)
            text = line(2, "Draft") + line(3, "Publish")
            with busy_item(3):
                first = plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST)
            self.assertFalse(first.approved)
            later = "b" * 32
            done = plan_approval.approve(KEEPER, plan.id, text, "Add to queue", later)
            self.assertTrue(done.approved)
            self.assertEqual(done.earlier, first.lines[:1])
            self.assertEqual(plan_approval.approve(KEEPER, plan.id, text, "Add to queue", later), done)
            self.assertIs(load(3).state, ItemState.QUEUED)
            saved = plan_press.read(KEEPER, plan.id)
            assert isinstance(saved, plan_press.CompletePress)
            self.assertEqual((saved.request, saved.replaced), (later, (REQUEST,)))
            before = saved_items()
            order = queue_order.read(OWNER.id)
            retry = plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST)
            self.assertTrue(retry.approved)
            self.assertEqual(plan_press.read(KEEPER, plan.id), saved)
            self.assertEqual(saved_items(), before)
            self.assertEqual(queue_order.read(OWNER.id), order)

    def test_approval_log_failure_leaves_the_press_open_without_a_second_start(self) -> None:
        for error in (ValueError("Invalid log."), OSError("Write failed.")):
            with self.subTest(error=error), private_plan() as plan:
                _ = the_list.reserve_numbers(KEEPER, 1)
                text = line(2, "Draft")
                with patch.object(the_list, "record_plan_approval", side_effect=error):
                    first = plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST)
                self.assertFalse(first.approved)
                pending = plan_press.read(KEEPER, plan.id)
                assert isinstance(pending, plan_press.OpenPress)
                self.assertEqual(pending.request, REQUEST)
                self.assertEqual(load(plan.number), plan)
                started = load(2)
                self.assertEqual(started.working_count, 1)
                done = plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST)
                self.assertTrue(done.approved)
                self.assertIsInstance(plan_press.read(KEEPER, plan.id), plan_press.CompletePress)
                self.assertEqual(load(2), started)
                self.assertEqual([entry.what for entry in load(plan.number).log if isinstance(entry.what, PlanApproved)],
                                 [PlanApproved(done.revision, "Work on now")])

    def test_later_revision_keeps_removed_items_and_reservations(self) -> None:
        with private_plan() as plan:
            _ = the_list.reserve_numbers(KEEPER, 4)
            first = line(2, "Original") + line(3, "Removed")
            _ = plan_approval.approve(KEEPER, plan.id, first, "Add to queue", REQUEST)
            original, removed = load(2), load(3)
            later = line(5, "Added") + line(2, "Edited", owner=RUNNER.name, after="item 5")
            result = plan_approval.approve(KEEPER, plan.id, later, "Add to queue", "b" * 32)
            self.assertTrue(result.approved)
            self.assertEqual([(r.number, r.made) for r in result.lines], [(5, True), (2, False)])
            edited = load(2)
            self.assertEqual((edited.title, edited.owner, edited.state, the_list.after_numbers(edited)),
                             (original.title, original.owner, original.state, (5,)))
            self.assertEqual(load(3), removed)
            self.assertEqual(queue_order.read(OWNER.id), ("L2", "L3", "L5"))
            self.assertEqual(queued("Next item").number, 6)
            self.assertEqual(set(saved_items()), {1, 2, 3, 5, 6})

    def test_saved_producer_notice(self) -> None:
        draft = plan_approval.ProducerLine("Draft\nMore text", "No item number.")
        review = plan_approval.ProducerLine("Review", "The owner is unknown.")
        for lines, expected in (
            ((draft,), "1 line needs a change.\n- Draft: No item number."),
            ((draft, review), "2 lines need a change.\n- Draft: No item number.\n- Review: The owner is unknown."),
        ):
            with self.subTest(lines=lines), private_plan() as plan:
                marked = the_list.update(KEEPER, plan.id, {"producer": BOB.id, "marks": frozenset({ItemMark.NEEDS_ME})},
                                         source="nate")
                path = list_records.item_store(KEEPER).path(plan.id)
                before = record_store.file_stamp(path)
                empty = plan_approval.save_producer_notice(KEEPER, plan.id, (), REQUEST)
                self.assertIs(empty, the_list.NoPageRequest.ABSENT)
                self.assertEqual(record_store.file_stamp(path), before)
                notice = plan_approval.save_producer_notice(KEEPER, plan.id, lines, REQUEST)
                saved = load(plan.number)
                self.assertEqual((saved.state, saved.marks), (marked.state, marked.marks))
                message, = [entry.what for entry in saved.log if isinstance(entry.what, PageFeedback)]
                self.assertEqual(message, notice)
                self.assertEqual((message.request, message.action, message.origin, message.recipient),
                                 (REQUEST + "-words", "action-words", list_records.PageNoticeOrigin.STUDIO, BOB.id))
                self.assertEqual(message.words, f"Plan item {plan.number}: {expected}\n"
                                 + "Correct the plan or the item. If you change the plan, save it with plan_tool.py save.")
                self.assertEqual(message.form_words, message.words)
                self.assertEqual(the_list.action_words_notice(saved, REQUEST), message)
                self.assertEqual(list(list_page.unconfirmed_list_words(saved)), [(REQUEST, message)])
                stamp = record_store.file_stamp(path)
                retry = plan_approval.save_producer_notice(KEEPER, plan.id, (review,), REQUEST)
                self.assertEqual(retry, message)
                self.assertEqual(record_store.file_stamp(path), stamp)

    def test_producer_lines(self) -> None:
        for button in BUTTONS:
            with self.subTest(button=button), private_plan() as plan:
                _ = the_list.reserve_numbers(KEEPER, 3)
                text = ('### Item — Draft\n**After:** none\n'
                        + line(2, "Publish", after='"Draft"') + line(2, "Repeated")
                        + '### Item 3 — Unassigned\n**After:** none\n'
                        + line(4, "Unknown", owner="unlisted"))
                result = plan_approval.approve(KEEPER, plan.id, text, button, REQUEST)
                self.assertTrue(result.approved)
                self.assertEqual([row.title for row in result.lines], ["Publish", "Unassigned", "Unknown"])
                self.assertCountEqual([issue.title for issue in result.for_producer],
                                      ["Draft", "Publish", "Repeated", "Unknown"])
                self.assertEqual(set(saved_items()), {1, 2, 3, 4})
                self.assertEqual(load(2).title, "Publish")
                self.assertIn('After "Draft"', load(2).next_step)
                self.assertIn(ItemMark.BLOCKED, load(2).marks)
                self.assertEqual(queue_order.read(OWNER.id), ("L2",))
                for row in result.lines[1:]:
                    item = load(row.number)
                    self.assertIs(item.owner, UnassignedOwner.NOT_RECORDED)
                    self.assertIs(item.state, ItemState.QUEUED)
                    self.assertIsInstance(row.result, Unchanged)
                    if button == "Work on now":
                        self.assertEqual(row.result, Unchanged("No owner"))

        for case, text, title in (
            ("no number", '### Item — Draft\n**After:** none\n' * 2, "Draft"),
            ("same number", line(2, "First") + line(2, "Repeated") * 2, "Repeated"),
        ):
            with self.subTest(case=case), private_plan() as plan:
                _ = the_list.reserve_numbers(KEEPER, 1)
                result = plan_approval.approve(KEEPER, plan.id, text, "Add to queue", REQUEST)
                self.assertEqual([issue.title for issue in result.for_producer], [title, title])

    def test_unresolved_title_blocks_start_after_delivery(self) -> None:
        with private_plan() as plan:
            _ = the_list.reserve_numbers(KEEPER, 2)
            text = line(2, "Draft") + line(3, "Publish", after='item 2, "Proof"')
            result = plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST)
            self.assertTrue(result.approved)
            self.assertEqual([issue.title for issue in result.for_producer], ["Publish"])
            facts = the_list.DeliveryFacts("Read the draft", "Studio", "I opened the draft.")
            _ = the_list.deliver(KEEPER, "L2", facts, source=OWNER.name)
            self.assertIs(load(2).state, ItemState.DELIVERED)
            waiting = load(3)
            self.assertIs(waiting.state, ItemState.QUEUED)
            self.assertIn(ItemMark.BLOCKED, waiting.marks)
            self.assertEqual(the_list.after_numbers(waiting), ())
            self.assertEqual(waiting.next_step.splitlines(), ["After item 2", 'After "Proof"'])

    def test_pause_between_readiness_and_start(self) -> None:
        with private_plan() as plan:
            first = queued("Other work")
            target = queued("Draft")

            def pause_before[**P, R](start: Callable[P, R]) -> Callable[P, R]:
                def paused(*args: P.args, **kwargs: P.kwargs) -> R:
                    _ = the_list.update(KEEPER, target.id, {"marks": frozenset({ItemMark.PAUSED})}, source="nate")
                    return start(*args, **kwargs)
                return paused

            with patch.object(the_list, "work_on_now", pause_before(the_list.work_on_now)):
                result = plan_approval.approve(KEEPER, plan.id, line(target.number, "Draft"), "Work on now", REQUEST)
            row, = result.lines
            self.assertEqual(row.result, Moved())
            item = load(target.number)
            self.assertIs(item.state, ItemState.QUEUED)
            self.assertIn(ItemMark.PAUSED, item.marks)
            self.assertEqual(queue_order.read(OWNER.id), (target.id, first.id))

    def test_failure_keeps_other_lines(self) -> None:
        with private_plan() as plan:
            _ = the_list.reserve_numbers(KEEPER, 3)
            text = line(2, "First") + line(4, "Busy") + line(3, "Last")
            with busy_item(4):
                result = plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST)
            self.assertFalse(result.approved)
            first, failed, last = result.lines
            self.assertIsInstance(failed.result, Failed)
            self.assertFalse(failed.made)
            self.assertEqual(load(plan.number), plan)
            for row in (first, last):
                self.assertIsInstance(row.result, Started)
                self.assertIs(load(row.number).state, ItemState.WORKING)
            done = plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST)
            self.assertTrue(done.approved)
            self.assertIsInstance(done.lines[1].result, Started)
            self.assertEqual((done.lines[0], done.lines[2]), (first, last))
            self.assertEqual(done.for_producer, ())

        for case, after, second_owner in (
            ("busy prerequisite", "item 4", OWNER),
            ("busy queue", "none", RUNNER),
            ("busy staff row", "none", RUNNER),
        ):
            with self.subTest(case=case), private_plan() as plan:
                _ = the_list.reserve_numbers(KEEPER, 3)
                text = line(2, "First", after=after) + line(3, "Second", owner=second_owner.name)
                read = queue_order.read

                def read_queue(owner: staff.StaffId) -> tuple[str, ...]:
                    if owner == OWNER.id and case == "busy staff row":
                        raise staff.StaffSlotBusy("Another operation holds this row.") from BlockingIOError()
                    if owner == OWNER.id:
                        raise OSError("The queue file is busy.")
                    return read(owner)

                if case != "busy prerequisite":
                    fault = patch.object(queue_order, "read", read_queue)
                else:
                    text = line(4, "Prerequisite") + text
                    fault = busy_item(4)
                with fault:
                    result = plan_approval.approve(KEEPER, plan.id, text, "Add to queue", REQUEST)
                failed, moved = result.lines[-2:]
                self.assertTrue(failed.made)
                self.assertIsInstance(failed.result, Failed)
                self.assertEqual(moved.result, Moved())
                self.assertEqual(queue_order.read(second_owner.id), ("L3",))
                self.assertFalse(result.approved)
                self.assertEqual(load(plan.number), plan)

                retry = plan_approval.approve(KEEPER, plan.id, text, "Add to queue", REQUEST)
                self.assertTrue(retry.approved)
                self.assertEqual({row.result for row in retry.lines}, {Moved()})
                self.assertEqual(retry.for_producer, ())
                if case != "busy prerequisite":
                    self.assertEqual(queue_order.read(OWNER.id), ("L2",))
                    self.assertEqual(queue_order.read(RUNNER.id), ("L3",))
                else:
                    self.assertEqual(the_list.after_numbers(load(2)), (4,))
                    self.assertEqual(queue_order.read(OWNER.id), ("L4", "L2", "L3"))

    def test_a_fault_that_cannot_end_by_itself_completes_the_press(self) -> None:
        for case, buttons in (("number not reserved", BUTTONS), ("rule refuses the start", BUTTONS[:1]),
                              ("producer not active", BUTTONS), ("record does not load", BUTTONS),
                              ("missing prerequisite", BUTTONS), ("invalid queue", BUTTONS[1:])):
            for button in buttons:
                with self.subTest(case=case, button=button), private_plan() as plan, ExitStack() as faults:
                    log = faults.enter_context(redirect_stderr(io.StringIO()))
                    _ = the_list.reserve_numbers(KEEPER, 1 if case == "number not reserved" else 2)
                    producer = MORTY.name
                    match case:
                        case "rule refuses the start":
                            start = the_list.work_on_now

                            def refuse(keeper: staff.StaffId, identity: str, request: str, *,
                                       check: Callable[[ListItem], None],
                                       start: Callable[..., ListItem] = start) -> ListItem:
                                if identity == "L3":
                                    raise list_records.ListError("A rule refuses\nthe start.")
                                return start(keeper, identity, request, check=check)

                            _ = faults.enter_context(patch.object(the_list, "work_on_now", refuse))
                        case "producer not active":
                            _ = the_list.update(KEEPER, plan.id, {"producer": BOB.id}, source="nate")
                            rows = [row.to_json() for row in staff.snapshot().rows if row.id != BOB.id]
                            _ = Path(os.environ["STAFF_FILE"]).write_text(json.dumps({"schema": 1, "rows": rows}), encoding="utf-8")
                            producer = "the producer"
                        case "record does not load":
                            _ = list_records.item_store(KEEPER).path("L3").write_text("{", encoding="utf-8")
                        case "invalid queue":
                            with queue_order.locked(OWNER.id):
                                _ = queue_order.path(OWNER.id).write_text('{"items": 42}', encoding="utf-8")
                        case _:
                            pass
                    after = "item 99" if case == "missing prerequisite" else "none"
                    text = line(2, "Draft", owner=RUNNER.name) + line(3, "Review", after=after)
                    result = plan_approval.approve(KEEPER, plan.id, text, button, REQUEST)
                    self.assertTrue(result.approved)
                    draft, review = result.lines
                    self.assertEqual(review.result, Refused())
                    press = plan_press.read(KEEPER, plan.id)
                    assert isinstance(press, plan_press.CompletePress)
                    prefix = "Did not start" if button == "Work on now" else "Not added"
                    self.assertEqual(press.texts[3], f"{prefix}: {producer} must repair this item.")
                    refused = [draft, review] if case == "producer not active" else [review]
                    if case != "producer not active":
                        self.assertIsInstance(draft.result, Started if button == "Work on now" else Moved)
                    self.assertEqual([issue.title for issue in result.for_producer], [row.title for row in refused])
                    for issue in result.for_producer:
                        self.assertNotIn("\n", issue.reason)
                    logged = log.getvalue()
                    self.assertEqual(logged.count(f"Plan item {plan.number}, item "), len(refused))
                    if case == "missing prerequisite":
                        self.assertIn(ItemMark.BLOCKED, load(3).marks)
                        self.assertEqual(load(3).next_step, "After item 99")
                    self.assertEqual(plan_approval.approve(KEEPER, plan.id, text, button, REQUEST), result)
                    self.assertEqual(log.getvalue(), logged)

    def test_a_new_press_writes_the_link_that_the_replaced_press_left_open(self) -> None:
        for case, after, links in (("same link", "item 2", (2,)), ("no link", "none", ())):
            with self.subTest(case=case), private_plan() as plan:
                _ = the_list.reserve_numbers(KEEPER, 2)
                text = line(2, "Draft", after="item 99") + line(3, "Review", after="item 2")
                with patch.object(the_list, "wait_after", side_effect=Stopped), self.assertRaises(Stopped):
                    _ = plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST)
                self.assertIn(ItemMark.BLOCKED, load(3).marks)
                later = line(2, "Draft") + line(3, "Review", after=after)
                result = plan_approval.approve(KEEPER, plan.id, later, "Work on now", "b" * 32)
                self.assertTrue(result.approved)
                self.assertEqual(result.for_producer, ())
                draft, review = result.lines
                self.assertIsInstance(draft.result, Started)
                item = load(3)
                self.assertEqual((item.next_step, the_list.after_numbers(item)), ("", links))
                self.assertNotIn(ItemMark.BLOCKED, item.marks)
                if links:
                    self.assertEqual((review.result, item.state), (Moved(), ItemState.QUEUED))
                else:
                    self.assertIsInstance(review.result, Started)

    def test_a_changed_next_step_stays_blocked_with_its_after_link(self) -> None:
        reason = "The next step changed, so the item stays Blocked. Remove Blocked from the item if it waits for nothing else."
        for case, words, other in (("replaced", "Read the notes", False), ("other condition", "Read the notes", True),
                                   ("second wait", "After item 3\nAfter the reply of the vendor", False)):
            with self.subTest(case=case), private_plan() as plan:
                _ = the_list.reserve_numbers(KEEPER, 2)
                text = line(3, "Draft") + line(2, "Review", after="item 3")
                with busy_item(3):
                    self.assertFalse(plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST).approved)
                if case == "second wait":
                    _ = the_list.wait_after(KEEPER, "L2", (), "After the reply of the vendor", source="nate")
                else:
                    changes: the_list.ItemChanges = {"next_step": words}
                    if other:
                        changes["blocked_by"] = (list_records.ItemDependency(plan.number, "the proof is ready"),)
                    _ = the_list.update(KEEPER, "L2", changes, source="nate")
                result = plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST)
                self.assertTrue(result.approved)
                item = load(2)
                self.assertEqual((item.next_step, the_list.after_numbers(item), item.state), (words, (3,), ItemState.QUEUED))
                self.assertIn(ItemMark.BLOCKED, item.marks)
                self.assertEqual([(issue.title, issue.reason) for issue in result.for_producer], [("Review", reason)])

    def test_the_first_link_keeps_the_mark_of_a_different_condition(self) -> None:
        with private_plan() as plan:
            _ = the_list.reserve_numbers(KEEPER, 2)
            text = line(3, "Draft") + line(2, "Review", after="item 3")
            with busy_item(3):
                self.assertFalse(plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST).approved)
            condition = list_records.ItemDependency(plan.number, "the proof is ready")
            _ = the_list.update(KEEPER, "L2", {"blocked_by": (condition,)}, source="nate")
            self.assertEqual(load(2).next_step, "After item 3")
            result = plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST)
            self.assertTrue(result.approved)
            item = load(2)
            self.assertEqual((item.next_step, item.state), ("", ItemState.QUEUED))
            self.assertEqual(item.blocked_by, (condition, list_records.ItemDependency(3, list_records.AFTER_CONDITION)))
            self.assertIn(ItemMark.BLOCKED, item.marks)
            self.assertEqual(result.for_producer, ())

    def test_an_item_that_a_person_made_gets_its_after_link_and_waits(self) -> None:
        for button in BUTTONS:
            with self.subTest(button=button), private_plan() as plan:
                draft, review, own = queued("Draft"), queued("Review"), queued("Check")
                waiting = the_list.add(KEEPER, "Publish", owner=OWNER.id, source="nate",
                                       changes={"state": ItemState.NEW, "item_type": ItemType.BUG})
                working = the_list.add(KEEPER, "Measure", owner=OWNER.id, source="nate",
                                       changes={"state": ItemState.WORKING, "item_type": ItemType.BUG})
                _ = the_list.wait_after(KEEPER, own.id, (review.number,), "Wait for the vendor", source="nate")
                self.assertIn(ItemMark.BLOCKED, load(own.number).marks)
                text = line(draft.number, "Draft") + "".join(
                    line(item.number, item.title, after=f"item {draft.number}") for item in (review, own, waiting, working))
                with patch.object(the_list, "record_plan_approval", side_effect=OSError("The log is busy.")):
                    self.assertFalse(plan_approval.approve(KEEPER, plan.id, text, button, REQUEST).approved)
                before = {number: item for number, item in saved_items().items() if number != plan.number}
                result = plan_approval.approve(KEEPER, plan.id, text, button, REQUEST)
                self.assertTrue(result.approved)
                self.assertEqual(result.for_producer, ())
                self.assertEqual({number: item for number, item in saved_items().items() if number != plan.number}, before)
                links = {item.number: the_list.after_numbers(load(item.number)) for item in (review, own, waiting, working)}
                self.assertEqual(links, {review.number: (draft.number,), own.number: (review.number, draft.number),
                                         waiting.number: (draft.number,), working.number: ()})
                self.assertEqual([load(item.number).state for item in (review, own, waiting, working)],
                                 [ItemState.QUEUED, ItemState.QUEUED, ItemState.NEW, ItemState.WORKING])
                held = load(own.number)
                self.assertEqual(held.next_step, "Wait for the vendor")
                self.assertIn(ItemMark.BLOCKED, held.marks)
                if button == "Work on now":
                    self.assertIsInstance(result.lines[0].result, Started)
                    self.assertEqual(result.lines[1].result, Moved())

    def test_an_impossible_link_does_not_start_an_item_that_a_person_made(self) -> None:
        for case, after in (("missing item", "item 99"), ("circle", "item 3"), ("unknown title", '"Proof"')):
            with self.subTest(case=case), private_plan() as plan:
                review, draft = queued("Review"), queued("Draft")
                self.assertEqual((review.number, draft.number), (2, 3))
                _ = the_list.wait_after(KEEPER, draft.id, (review.number,), "", source="nate")
                before = load(2)
                text = line(3, "Draft") + line(2, "Review", after=after)
                with redirect_stderr(io.StringIO()):
                    result = plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST)
                self.assertTrue(result.approved)
                self.assertEqual(result.lines[1].result, Refused())
                self.assertEqual([issue.title for issue in result.for_producer], ["Review"])
                self.assertEqual(load(2), replace(before, part_of=plan.number))

    def test_one_revision_writes_a_link_one_time(self) -> None:
        for case in ("written by the press", "own link"):
            with self.subTest(case=case), private_plan() as plan:
                minutes = 0

                def moment() -> datetime:
                    nonlocal minutes
                    minutes += 1
                    return START + timedelta(minutes=minutes)

                with patch.object(the_list, "now", moment):
                    _ = the_list.add(KEEPER, "Draft", owner=RUNNER.id, source="nate",
                                     changes={"state": ItemState.WORKING, "item_type": ItemType.BUG})
                    review = queued("Review")
                    if case == "own link":
                        _ = the_list.wait_after(KEEPER, review.id, (2,), "", source="nate")
                    text = line(2, "Draft") + line(3, "Review", after="item 2")
                    self.assertTrue(plan_approval.approve(KEEPER, plan.id, text, "Add to queue", REQUEST).approved)
                    self.assertEqual(the_list.after_numbers(load(3)), (2,))
                    _ = the_list.update(KEEPER, "L3", {"blocked_by": ()}, source="nate")
                    result = plan_approval.approve(KEEPER, plan.id, text, "Add to queue", "b" * 32)
                    self.assertEqual((the_list.after_numbers(load(3)), result.for_producer), ((), ()))
                    later = text + line(4, "Publish")
                    _ = the_list.reserve_numbers(KEEPER, 1)
                    self.assertTrue(plan_approval.approve(KEEPER, plan.id, later, "Work on now", "c" * 32).approved)
                    self.assertEqual(the_list.after_numbers(load(3)), (2,))
                    self.assertIs(load(3).state, ItemState.QUEUED)

    def test_a_new_revision_keeps_a_wait_that_replaced_the_after_words(self) -> None:
        with private_plan() as plan:
            _ = the_list.reserve_numbers(KEEPER, 2)
            first = line(2, "Review", after='"Proof"') + line(3, "Draft")
            self.assertTrue(plan_approval.approve(KEEPER, plan.id, first, "Add to queue", REQUEST).approved)
            self.assertEqual(load(2).next_step, 'After "Proof"')
            _ = the_list.update(KEEPER, "L2", {"next_step": "Wait for the reply of the vendor"}, source="nate")
            second = line(3, "Draft") + line(2, "Review", after="item 3")
            result = plan_approval.approve(KEEPER, plan.id, second, "Work on now", "b" * 32)
            self.assertTrue(result.approved)
            item = load(2)
            self.assertEqual((item.next_step, the_list.after_numbers(item), item.state),
                             ("Wait for the reply of the vendor", (3,), ItemState.QUEUED))
            self.assertIn(ItemMark.BLOCKED, item.marks)
            self.assertEqual([issue.title for issue in result.for_producer], ["Review"])

    def test_a_removed_after_line_with_a_changed_next_step_gives_the_producer_one_line(self) -> None:
        with private_plan() as plan:
            _ = the_list.reserve_numbers(KEEPER, 3)
            first = line(2, "Review", after='"Proof"') + line(3, "Check")
            self.assertTrue(plan_approval.approve(KEEPER, plan.id, first, "Add to queue", REQUEST).approved)
            _ = the_list.update(KEEPER, "L2", {"next_step": "Wait for the reply of the vendor"}, source=OWNER.name)
            # This mark is not from the plan, so it gives no line.
            _ = the_list.update(KEEPER, "L3", {"marks": frozenset({ItemMark.BLOCKED}), "next_step": "Wait for the vendor"},
                                source=OWNER.name)
            second = line(2, "Review") + line(3, "Check") + line(4, "Draft")
            with busy_item(4):
                self.assertFalse(plan_approval.approve(KEEPER, plan.id, second, "Work on now", "b" * 32).approved)
            for _ in range(2):
                result = plan_approval.approve(KEEPER, plan.id, second, "Work on now", "b" * 32)
                self.assertTrue(result.approved)
                self.assertEqual([(issue.title, issue.reason) for issue in result.for_producer],
                                 [("Review", "The next step changed, so the item stays Blocked. "
                                   + "Remove Blocked from the item if it waits for nothing else.")])
            item = load(2)
            self.assertEqual((item.next_step, item.state), ("Wait for the reply of the vendor", ItemState.QUEUED))
            self.assertIn(ItemMark.BLOCKED, item.marks)

    def test_a_new_block_after_the_links_were_written_gives_no_line(self) -> None:
        with private_plan() as plan:
            _ = the_list.reserve_numbers(KEEPER, 2)
            first = line(2, "Review", after="item 99")
            with patch.object(the_list, "wait_after", side_effect=Stopped), self.assertRaises(Stopped):
                _ = plan_approval.approve(KEEPER, plan.id, first, "Add to queue", REQUEST)
            later = line(2, "Review")
            self.assertTrue(plan_approval.approve(KEEPER, plan.id, later, "Add to queue", "b" * 32).approved)
            self.assertNotIn(ItemMark.BLOCKED, load(2).marks)
            _ = the_list.update(KEEPER, "L2", {"marks": frozenset({ItemMark.BLOCKED}), "next_step": "Wait for the vendor"},
                                source=OWNER.name)
            result = plan_approval.approve(KEEPER, plan.id, later, "Work on now", "c" * 32)
            self.assertEqual(result.for_producer, ())

    def test_an_item_after_a_finished_plan_starts(self) -> None:
        with private_plan() as plan:
            before = the_list.add(KEEPER, "Earlier work", owner=OWNER.id, source="nate",
                                  changes={"item_type": ItemType.PLAN, "state": ItemState.NEW})
            _ = the_list.record_plan_approval(KEEPER, before.id, PlanApproved("b" * 64, "Add to queue"))
            member = the_list.add(KEEPER, "Build", owner=RUNNER.id, source="nate",
                                  changes={"item_type": ItemType.BUG, "state": ItemState.WORKING, "part_of": before.number})
            open_item = the_list.add(KEEPER, "Proof", owner=RUNNER.id, source="nate",
                                     changes={"item_type": ItemType.BUG, "state": ItemState.WORKING})
            _ = the_list.reserve_numbers(KEEPER, 2)
            text = (line(5, "Draft", after=f"item {before.number}")
                    + line(6, "Review", after=f"item {before.number}, item {open_item.number}"))
            # The delivery comes after the links, as when the items wait in the queue.
            _ = plan_approval.approve(KEEPER, plan.id, text, "Add to queue", REQUEST)
            facts = the_list.DeliveryFacts("Read the build", "Studio", "I opened the build.")
            _ = the_list.deliver(KEEPER, member.id, facts, source=RUNNER.name)
            self.assertIs(load(before.number).state, ItemState.NEW)
            result = plan_approval.approve(KEEPER, plan.id, text, "Work on now", "b" * 32)
            self.assertTrue(result.approved)
            draft, review = result.lines
            self.assertIsInstance(draft.result, Started)
            self.assertEqual(review.result, Moved())
            press = plan_press.read(KEEPER, plan.id)
            assert isinstance(press, plan_press.CompletePress)
            self.assertEqual(press.texts, {5: "Started", 6: f"Rank 1. After #{open_item.number} Proof"})

    def test_a_task_that_waits_for_a_different_condition_goes_first_with_no_correction(self) -> None:
        with private_plan() as plan:
            before = the_list.add(KEEPER, "Proof", owner=RUNNER.id, source="nate",
                                  changes={"item_type": ItemType.BUG, "state": ItemState.WORKING})
            other = queued("Other work")
            task = the_list.add(KEEPER, "Draft", owner=OWNER.id, source="nate", from_unit_queue=True, changes={
                "state": ItemState.QUEUED, "item_type": ItemType.TASK,
                "blocked_by": (list_records.ItemDependency(before.number, "the proof is ready"),)})
            result = plan_approval.approve(KEEPER, plan.id, line(task.number, task.title), "Work on now", REQUEST)
            self.assertTrue(result.approved)
            self.assertEqual((result.lines[0].result, result.for_producer), (Moved(), ()))
            self.assertIs(load(task.number).state, ItemState.QUEUED)
            self.assertEqual(queue_order.read(OWNER.id), (task.id, other.id))

    def test_a_damaged_queue_keeps_the_result_of_a_saved_start(self) -> None:
        with private_plan() as plan:
            target = queued("Draft")
            with queue_order.locked(OWNER.id):
                _ = queue_order.path(OWNER.id).write_text('{"items": 42}', encoding="utf-8")
            with redirect_stderr(io.StringIO()) as log:
                result = plan_approval.approve(KEEPER, plan.id, line(target.number, target.title), "Work on now", REQUEST)
            self.assertIn(f"Plan start of item {target.number}: ", log.getvalue())
            self.assertTrue(result.approved)
            item = load(target.number)
            self.assertIs(item.state, ItemState.WORKING)
            notice, = the_list.feedback_requests(item).values()
            self.assertEqual((result.lines[0].result, result.for_producer), (Started(notice.request), ()))

    def test_a_repeat_prints_an_error_only_when_its_text_changes(self) -> None:
        with private_plan() as plan, redirect_stderr(io.StringIO()) as log:
            _ = the_list.reserve_numbers(KEEPER, 1)
            text = line(2, "Draft")
            for words, count in (("The file is busy.", 1), ("The file is busy.", 1), ("The disk is full.", 2)):
                with patch.object(the_list, "add", side_effect=OSError(words)):
                    self.assertFalse(plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST).approved)
                self.assertEqual(log.getvalue().count(f"Plan item {plan.number}, item 2: "), count)
            for name in ("a", "b"):
                with patch.object(the_list, "add", side_effect=OSError(28, "No space", f"/state/{name}.tmp")):
                    self.assertFalse(plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST).approved)
            self.assertEqual(log.getvalue().count("No space"), 1)
            for _ in range(2):
                with patch.object(the_list, "record_plan_approval", side_effect=OSError("The log is busy.")):
                    self.assertFalse(plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST).approved)
            self.assertEqual(log.getvalue().count("The log is busy."), 1)
            self.assertTrue(plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST).approved)

    def test_retry_after_each_write(self) -> None:
        text = line(3, "Review", after="item 4") + line(4, "Draft") + line(2, "Existing")

        def prepare() -> None:
            _ = queued("Existing")
            _ = the_list.reserve_numbers(KEEPER, 2)

        with private_plan() as plan:
            prepare()
            complete = plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST)
            self.assertTrue(complete.approved)
            expected = saved_items()
            self.assertEqual(set(expected), {1, 2, 3, 4})
            self.assertEqual((expected[3].next_step, expected[3].marks, the_list.after_numbers(expected[3])),
                             ("", list_records.NO_ITEM_MARKS, (4,)))
            order = queue_order.read(OWNER.id)
            self.assertEqual(order, ("L3",))

        # Two additions, the Plan of L2 and one link precede the two starts. Stop before L2 leaves the queue.
        for stage, interrupt in (
            ("text", patch.object(atomic_file, "write_text_atomic", stop_after(atomic_file.write_text_atomic))),
            ("open press", patch.object(plan_press, "write", stop_after(plan_press.write))),
            ("first saved result", patch.object(plan_press, "write", stop_after(plan_press.write, 2))),
            ("first item", patch.object(the_list, "add", stop_after(the_list.add))),
            ("last item", patch.object(the_list, "add", stop_after(the_list.add, 2))),
            ("link", patch.object(the_list, "wait_after", stop_after(the_list.wait_after))),
            ("start", patch.object(the_list, "save_item", stop_after(the_list.save_item, 6))),
            ("order", patch.object(queue_order, "write", stop_after(queue_order.write, 2))),
            ("approval", patch.object(the_list, "record_plan_approval", stop_after(the_list.record_plan_approval))),
        ):
            with self.subTest(stage=stage), private_plan() as plan:
                prepare()
                with interrupt, self.assertRaises(Stopped):
                    _ = plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST)
                self.assertEqual(plan_approval.approved_text(KEEPER, complete.revision).read_text(encoding="utf-8"), text)
                if stage in ("first item", "last item"):
                    held = load(3)
                    self.assertEqual((held.next_step, held.blocked_by), ("After item 4", ()))
                    self.assertIn(ItemMark.BLOCKED, held.marks)
                if stage == "start":
                    self.assertIs(load(2).state, ItemState.WORKING)
                    self.assertIn("L2", queue_order.read(OWNER.id))
                if stage != "approval":
                    self.assertEqual(load(plan.number), plan)
                retry = plan_approval.approve(KEEPER, plan.id, text, "Work on now", REQUEST)
                self.assertEqual(retry, complete)
                self.assertEqual(saved_items(), expected)
                self.assertEqual(queue_order.read(OWNER.id), order)
