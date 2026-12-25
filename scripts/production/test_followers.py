"""Check wait history and the saved result of a wait."""

import io
import json
import os
import subprocess
import unittest
from collections.abc import Callable
from contextlib import nullcontext, redirect_stderr
from dataclasses import replace
from datetime import timedelta
from functools import cached_property
from typing import cast, override
from unittest.mock import Mock, patch

from scripts.lib import file_lock
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message.send import delivery_copy_limit
from scripts.production import change_routing, list_destination, list_exchange, update_registration
from scripts.production import followers, list_settings, queue_order, record_store, staff, test_the_list, the_list
from scripts.production import list_records as r
from scripts.production.list_records import ItemMark, ItemState, ItemType
from scripts.production.staff_rows_test_support import RUNNER
from scripts.production.test_list_workflows import KEEPER, PROOF
from scripts.production.test_not_before import turn
from scripts.production.test_the_list import START
from scripts.production.test_work_read import TASK
from scripts.review_links import answer_sources, change_page, list_page, notice_alerts, staff_names, test_answer_sources

LATER = START + timedelta(hours=1)
LAST = LATER + timedelta(hours=1)
BLOCKED = frozenset({ItemMark.BLOCKED})


def link(number: int) -> r.ItemDependency:
    return r.ItemDependency(number, r.AFTER_CONDITION)


def notices(item: r.ListItem) -> list[r.PageFeedback]:
    return [entry.what for entry in item.log
            if isinstance(entry.what, r.PageFeedback) and entry.what.action == "follower-start"]


class WaitTests(unittest.TestCase):
    def test_blocked_by_links_only(self) -> None:
        marked = r.ItemChange(START, r.FieldChange("Updated", {"marks": BLOCKED}), "runner")
        words = r.ItemChange(LATER, r.FieldChange("Updated", {"marks": BLOCKED, "next_step": "Wait for approval."}), "runner")
        clear = r.ItemChange(LATER, r.FieldChange("Updated", {"marks": r.NO_ITEM_MARKS}), "runner")
        item = replace(TASK, blocked_by=(link(2),), marks=BLOCKED, log=(marked,))
        for case, row, expected in (
            ("link", item, True),
            ("words", replace(item, log=(words,)), False),
            ("later words", replace(item, log=(marked, words)), False),
            ("previous mark", replace(item, log=(words, clear, replace(marked, time=LAST))), True),
            ("other condition", replace(item, blocked_by=(link(2), r.ItemDependency(3, "Review"))), False),
            ("no link", replace(item, blocked_by=()), False),
            ("no mark", replace(item, marks=r.NO_ITEM_MARKS), False),
            ("no history", replace(item, log=()), True),
        ):
            with self.subTest(case=case):
                self.assertEqual(followers.blocked_by_links_only(row), expected)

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

    def test_closed_plan_ends_the_wait_only_once(self) -> None:
        waits = replace(TASK, opened=START, blocked_by=(link(2),))
        approval = r.ItemChange(START, r.PlanApproved("v7", "Add to queue"), "nate")
        plan = replace(TASK, number=2, item_type=ItemType.PLAN, state=ItemState.CLOSED, closed=LAST, log=(approval,))
        member = replace(TASK, number=3, part_of=plan.number, state=ItemState.WORKING, opened=START)
        delivered = r.ItemChange(LATER, r.FieldChange("Updated", {"state": ItemState.DELIVERED}), "runner")
        done = replace(member, number=4, state=ItemState.DELIVERED, log=(delivered,))
        for members, end in (((), LAST), ((member,), LAST), ((done, member), LAST), ((done,), LATER)):
            with self.subTest(members=[item.number for item in members]):
                self.assertEqual(followers.wait_end(waits, (plan, *members)), end)
        queued = r.ItemChange(START, r.FieldChange("Added", {"state": ItemState.QUEUED}), "runner")
        later = LAST + timedelta(hours=1)
        reopened = r.ItemChange(later, r.Reopened(), "nate")
        open_again = replace(done, state=ItemState.WORKING, log=(delivered, reopened))
        late = replace(done, log=(queued, replace(delivered, time=later)))
        for name, closed, child, expected in (
            ("no approval", replace(plan, log=()), done, LAST),
            ("reopened after close", plan, open_again, LATER),
            ("delivered after close", plan, late, LAST),
            ("saved queue state", replace(plan, log=(queued,)), done, LATER),
        ):
            with self.subTest(history=name):
                self.assertEqual(followers.wait_end(waits, (closed, child)), expected)
        handled = r.ItemChange(LATER, r.PageFeedback("sent", "Ready", "sent", action="follower-start"), "runner")
        self.assertIs(followers.wait_end(replace(waits, log=(handled,)), (plan, done)), followers.NoWaitEnd.ABSENT)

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
        with patch.object(list_settings, "now", return_value=START - timedelta(minutes=1)):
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

    def test_switch_time_and_extra_settings(self) -> None:
        folder = r.folder(KEEPER)
        path = folder / list_settings.MODEL_FILE
        _ = path.write_text(json.dumps({"model": "old", "extra": "keep"}))
        with patch.object(list_settings, "now", return_value=START):
            list_settings.write_model(folder, list_settings.Model.NEW)
        with patch.object(list_settings, "now", return_value=LATER):
            list_settings.write_model(folder, list_settings.Model.NEW)
        self.assertEqual(list_settings.read_model(folder), list_settings.Model.NEW)
        self.assertEqual(list_settings.read_since(folder), START)
        self.assertEqual(r.json_fields(cast(object, json.loads(path.read_text())))["extra"], "keep")
        list_settings.write_model(folder, list_settings.Model.OLD)
        with patch.object(list_settings, "now", return_value=LAST):
            list_settings.write_model(folder, list_settings.Model.NEW)
        self.assertEqual(list_settings.read_since(folder), LAST)

    def test_missed_close_and_release_of_a_hold(self) -> None:
        task = self.fixture.add("Send the chart", changes={
            "item_type": ItemType.TASK, "blocked_by": (r.ItemDependency(self.leader.number, "Review"),)})
        held = self.follower("Check the labels", ItemState.QUEUED, marks=BLOCKED | {ItemMark.PAUSED})
        self.fixture.notices.clear()
        with patch.object(the_list, "_start_followers", side_effect=SystemExit), self.assertRaises(SystemExit):
            _ = the_list.close(KEEPER, self.leader.id, "Done.", source="nate")
        self.assertEqual(r.load(KEEPER, task.id).state, ItemState.QUEUED)
        with patch.object(the_list, "now", return_value=LATER):
            result = self.fixture.command("update", "--id", task.id, "--blocked-by",
                                          f"{self.leader.id}:Review", "--source", "morty")
            self.assertEqual(result, (0, "", ""))
        updated = r.load(KEEPER, task.id)
        self.assertEqual(updated.blocked_by, task.blocked_by)
        for entry in updated.log[len(task.log):]:
            if isinstance(entry.what, r.FieldChange):
                self.assertNotIn("blocked_by", entry.what.fields)
        turn(LATER)
        self.fixture.check_working(task.id, 1, r.WorkStep.TASK_WORKING)
        self.assertEqual(notices(r.load(KEEPER, held.id)), [])
        self.assertEqual(len(self.fixture.notices), 1)
        _ = the_list.update(KEEPER, held.id, {"marks": r.NO_ITEM_MARKS}, source="runner")
        turn(LAST)
        with patch.object(record_store.NumberedRecords, "locked", side_effect=AssertionError("second write lock")):
            turn(LAST)
        self.fixture.check_working(task.id, 1, r.WorkStep.TASK_WORKING)
        for item in (task, held):
            notice, = notices(r.load(KEEPER, item.id))
            self.assertEqual(self.fixture.notices.count((RUNNER.id, notice.words)), 1)
        self.assertEqual(len(self.fixture.notices), 2)

    def test_repair_uses_the_report_type_and_keeps_question_history(self) -> None:
        report = r.ListReport(r.ReportKind.VALIDATION, "runner/C1", "Review the chart.")
        destination = the_list.file_report(KEEPER, report, "Validate the chart", owner=RUNNER.id,
                                           producer=KEEPER, unit="", source="morty")
        task = the_list.update(KEEPER, f"L{destination.number}", {
            "blocked_by": (r.ItemDependency(self.leader.number, "Review"),)}, source="morty")
        self.assertEqual(task.state, ItemState.QUEUED)
        bug = self.follower("Correct the scale", ItemState.QUEUED, marks=r.NO_ITEM_MARKS)
        key = f"question/{RUNNER.id}/chart.md"
        exchange = list_exchange.FiledExchange(
            list_exchange.Source.STAFF_QUESTION, key, "initial", list_exchange.Direction.QUESTION_TO_NATE,
            "Which scale?", START, RUNNER.id, list_exchange.Nate.USER, list_exchange.QuestionWithoutAnswer.CLOSED)
        origin = r.NativeQuestionItem(r.QuestionItemKind.TO_NATE, key)
        store = r.item_store(KEEPER)
        with store.locked():
            the_list.save_item(store, replace(bug, native_question=origin, filed_exchanges=(exchange,)))
        self.fixture.notices.clear()
        with patch.object(the_list, "_start_followers", side_effect=SystemExit), self.assertRaises(SystemExit):
            _ = the_list.close(KEEPER, self.leader.id, "Done.", source="nate")
        turn(LATER)
        self.assertEqual(r.load(KEEPER, task.id).state, ItemState.WORKING)
        saved = r.load(KEEPER, bug.id)
        self.assertEqual((saved.state, saved.native_question), (ItemState.QUEUED, origin))
        self.assertNotIn(ItemMark.BLOCKED, saved.marks)
        for item in (task, bug):
            notice, = notices(r.load(KEEPER, item.id))
            self.assertEqual(self.fixture.notices.count((RUNNER.id, notice.words)), 1)

    def test_stopped_notice_counts_and_alerts_and_next_item_runs(self) -> None:
        first = self.follower("Check the title", ItemState.QUEUED, marks=r.NO_ITEM_MARKS)
        second = self.follower("Check the units", ItemState.QUEUED, marks=r.NO_ITEM_MARKS)
        with patch.object(the_list, "_start_followers", side_effect=SystemExit), self.assertRaises(SystemExit):
            _ = the_list.close(KEEPER, self.leader.id, "Done.", source="nate")
        limit = test_the_list.scheduled_send_seconds()
        self.fixture.send_patch.stop()

        def send(command: list[str], *, timeout: float, input: str, **options: object) -> subprocess.CompletedProcess[str]:
            del options
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, limit)
            if first.title in input:
                raise subprocess.TimeoutExpired(command, timeout)
            return subprocess.CompletedProcess(command, 0, "SENT: delivered", "")

        copies = delivery_copy_limit()
        run = Mock(side_effect=send)
        with (patch.object(subprocess, "run", new=run),
              patch.object(change_page, "alert_delivery_failures", return_value=True) as alert):
            for count in range(1, copies + 2):
                turn(LATER + timedelta(minutes=count))
                pending, = notices(r.load(KEEPER, first.id))
                sent, = notices(r.load(KEEPER, second.id))
                self.assertEqual((pending.state, sent.state), ("pending", "sent"))
                path = self.fixture.root / "reviews" / notice_alerts.FOLDER / notice_alerts.filename(pending.request, RUNNER.id)
                self.assertEqual(notice_alerts.read(path).stops, count)
                self.assertEqual(alert.call_count, int(count >= copies))
        failure, = cast(list[change_page.DeliveryFailure], alert.call_args.args[0])
        self.assertEqual(failure.recipient, RUNNER.id)
        self.assertEqual(run.call_count, copies + 2)

    def test_no_repair_without_a_later_end(self) -> None:
        task = self.fixture.add("Send the chart", changes={
            "item_type": ItemType.TASK, "blocked_by": (link(self.leader.number),)})
        self.fixture.notices.clear()
        with patch.object(the_list, "_start_followers", side_effect=SystemExit), self.assertRaises(SystemExit):
            _ = the_list.close(KEEPER, self.leader.id, "Done.", source="nate")
        path = r.folder(KEEPER) / list_settings.MODEL_FILE
        for settings in ({"model": "old"}, {"model": "new"}, {"model": "new", "since": START.isoformat()},
                         {"model": "new", "since": LATER.isoformat()}):
            with self.subTest(settings=settings):
                _ = path.write_text(json.dumps(settings))
                turn(LAST)
                self.assertEqual(r.load(KEEPER, task.id), task)
                self.assertEqual(self.fixture.notices, [])

    def test_plan_finishes_with_the_last_member(self) -> None:
        base = self.fixture.add("Prepare the report", changes={"item_type": ItemType.BUG, "state": ItemState.QUEUED})
        store = r.item_store(KEEPER)
        with store.locked():
            the_list.save_item(store, replace(base, item_type=ItemType.PLAN))
        first = self.fixture.add("Check the title", changes={"item_type": ItemType.TASK})
        last = self.fixture.add("Check the units", changes={"item_type": ItemType.TASK})
        with store.locked():
            for member in (first, last):
                the_list.save_item(store, replace(member, part_of=base.number))
        task = self.fixture.add("Send the report", changes={
            "item_type": ItemType.TASK, "blocked_by": (link(base.number),)})
        _ = the_list.deliver(KEEPER, first.id, PROOF, source="runner")
        list_settings.write_model(store.folder(), list_settings.Model.OLD)
        with patch.object(list_settings, "now", return_value=LATER):
            list_settings.write_model(store.folder(), list_settings.Model.NEW)
        turn(LATER)
        self.assertEqual(r.load(KEEPER, task.id).state, ItemState.QUEUED)
        with patch.object(the_list, "now", return_value=LAST):
            _ = the_list.deliver(KEEPER, last.id, PROOF, source="runner")
        self.assertEqual(r.load(KEEPER, base.id).state, ItemState.QUEUED)
        self.assertEqual(r.load(KEEPER, task.id).state, ItemState.QUEUED)
        self.fixture.notices.clear()
        turn(LAST)
        turn(LAST)
        self.fixture.check_working(task.id, 1, r.WorkStep.TASK_WORKING)
        notice, = notices(r.load(KEEPER, task.id))
        self.assertEqual(self.fixture.notices, [(RUNNER.id, notice.words)])

        with patch.object(the_list, "now", return_value=LAST + timedelta(minutes=1)):
            bug = self.fixture.add("Fix the report", changes={"item_type": ItemType.BUG})
            request = r.PageRequest("after-plan", "link-item", json.dumps([base.number, "after"]))
            linked = the_list.save_link_item(KEEPER, bug.id, request)
            self.assertEqual(linked.blocked_by, (link(base.number),))
            self.assertNotIn(ItemMark.BLOCKED, linked.marks)
            follow = self.fixture.add("Archive the report", changes={
                "item_type": ItemType.TASK, "blocked_by": (link(base.number),)})
            self.assertEqual(follow.state, ItemState.WORKING)

    def test_plan_members_change_after_the_scan(self) -> None:
        base = self.fixture.add("Check the plan", changes={"item_type": ItemType.BUG, "state": ItemState.QUEUED})
        first = self.fixture.add("Check the title", changes={"item_type": ItemType.TASK})
        extra = self.fixture.add("Check the labels", changes={"item_type": ItemType.TASK})
        store = r.item_store(KEEPER)
        with store.locked():
            the_list.save_item(store, replace(base, item_type=ItemType.PLAN))
            the_list.save_item(store, replace(first, part_of=base.number))
        task = self.fixture.add("Send the chart", changes={
            "item_type": ItemType.TASK, "blocked_by": (link(base.number),)})
        _ = the_list.deliver(KEEPER, first.id, PROOF, source="runner")

        candidates = followers.WaitScan.candidates

        def add_member(scan: followers.WaitScan) -> set[int]:
            selected = candidates(scan)
            with store.locked():
                the_list.save_item(store, replace(extra, part_of=base.number))
            return selected

        with patch.object(followers.WaitScan, "candidates", new=add_member):
            turn(LATER)
        self.assertEqual(r.load(KEEPER, extra.id).part_of, base.number)
        self.assertEqual(r.load(KEEPER, task.id).state, ItemState.QUEUED)
        bug = self.fixture.add("Fix the scale", changes={"item_type": ItemType.BUG, "state": ItemState.WORKING})
        request = r.PageRequest("wait-for-plan", "link-item", json.dumps([base.number, "after"]))
        path = store.path(extra.id)
        original = path.read_bytes()
        try:
            _ = path.write_bytes(b"---\npart_of: \xff\n---\n")
            with redirect_stderr(io.StringIO()):
                turn(LATER)
                linked = the_list.save_link_item(KEEPER, bug.id, request)
            self.assertEqual(linked.blocked_by, (link(base.number),))
            self.assertNotIn(ItemMark.BLOCKED, linked.marks)
            self.assertEqual(linked.state, ItemState.QUEUED)
            self.assertEqual(queue_order.read(RUNNER.id)[:1], (bug.id,))
            self.assertEqual(r.load(KEEPER, task.id).state, ItemState.QUEUED)
        finally:
            _ = path.write_bytes(original)
        with patch.object(the_list, "now", return_value=LAST):
            _ = the_list.deliver(KEEPER, extra.id, PROOF, source="runner")
        self.fixture.notices.clear()
        turn(LAST)
        turn(LAST)
        self.fixture.check_working(task.id, 1, r.WorkStep.TASK_WORKING)
        notice, = notices(r.load(KEEPER, task.id))
        bug_notice, = notices(r.load(KEEPER, bug.id))
        self.assertCountEqual(self.fixture.notices, [(RUNNER.id, notice.words), (RUNNER.id, bug_notice.words)])

    def test_link_places_work_first_in_the_queue(self) -> None:
        working, queued = ItemState.WORKING, ItemState.QUEUED
        bug, empty = ItemType.BUG, r.NO_ITEM_MARKS
        done = self.fixture.add("Completed check", changes={"item_type": bug})
        _ = the_list.close(KEEPER, done.id, "Checked.", source="nate")
        first = self.fixture.add("First check", changes={"item_type": bug})
        _ = the_list.queue_item(KEEPER, first.id, top=False, source="runner")
        for route, kind, initial, marks, target, expected in (
            ("page", bug, ItemState.NEW, empty, self.leader, ItemState.NEW),
            ("page", bug, queued, empty, self.leader, queued),
            ("page", bug, working, empty, self.leader, queued),
            ("page", bug, working, BLOCKED, self.leader, queued),
            ("page", bug, working, empty, done, working),
            ("page", ItemType.QUESTION, working, empty, self.leader, working),
            ("page", ItemType.TASK, working, empty, self.leader, queued),
            ("update", bug, working, empty, self.leader, queued),
            ("update", ItemType.QUESTION, working, empty, self.leader, working),
            ("explicit", bug, working, empty, self.leader, working),
        ):
            with self.subTest(route=route, kind=kind, initial=initial, marks=marks, target=target.id):
                item = self.fixture.add("Check the page", changes={"item_type": kind, "state": initial, "marks": marks,
                                                                  "work_group": "chart" if initial is working else ""})
                if initial is queued:
                    _ = the_list.queue_item(KEEPER, item.id, top=True, source="runner")
                order = queue_order.read(RUNNER.id)
                if route == "page":
                    request = r.PageRequest("link-" + item.id, "link-item", json.dumps([target.number, "after"]))
                    _ = the_list.save_link_item(KEEPER, item.id, request)
                else:
                    changes: the_list.ItemChanges = {"blocked_by": (link(target.number),)}
                    if route == "explicit":
                        changes["state"] = working
                    with patch.object(the_list, "now", return_value=LATER):
                        _ = the_list.update(KEEPER, item.id, changes, source="runner")
                saved = r.load(KEEPER, item.id)
                self.assertEqual((saved.state, saved.marks, saved.blocked_by), (expected, marks, (link(target.number),)))
                if initial is working and expected is queued:
                    self.assertEqual(saved.work_group, "")
                    if route == "update":
                        self.assertEqual(saved.state_entered, LATER)
                    order = (item.id, *order)
                elif initial is working:
                    self.assertEqual(saved.work_group, item.work_group)
                self.assertEqual(queue_order.read(RUNNER.id), order)

    def test_end_of_wait_with_and_without_words(self) -> None:
        working, queued, new = ItemState.WORKING, ItemState.QUEUED, ItemState.NEW
        empty = r.NO_ITEM_MARKS
        for initial, words, expected, marks, count in (
            (queued, False, queued, empty, 1),
            (queued, True, queued, BLOCKED, 0),
            (working, False, queued, empty, 1),
            (working, True, queued, BLOCKED, 0),
            (new, False, new, empty, 0),
            (new, True, new, BLOCKED, 0),
        ):
            with self.subTest(initial=initial, words=words):
                before = self.fixture.add("Prepare the chart", changes={"item_type": ItemType.TASK})
                item = self.fixture.add("Review the chart", changes={
                    "item_type": ItemType.BUG, "state": initial, "blocked_by": (link(before.number),),
                    "marks": empty if words else BLOCKED})
                if words:
                    _ = the_list.wait_after(KEEPER, item.id, (), "Wait for approval.", source="runner")
                order = queue_order.read(RUNNER.id)
                self.fixture.notices.clear()
                _ = the_list.close(KEEPER, before.id, "Done.", source="nate")
                saved = r.load(KEEPER, item.id)
                self.assertEqual((saved.state, saved.marks), (expected, marks))
                self.assertEqual(queue_order.read(RUNNER.id), (*order, item.id) if initial is working else order)
                self.assertEqual(len(notices(saved)), count)
                self.assertEqual(len(self.fixture.notices), count)

        tasks: list[r.ListItem] = []
        for hours in (1, 3):
            task = self.fixture.add("Send the chart", changes={"item_type": ItemType.TASK,
                                    "blocked_by": (link(self.leader.number),), "start_delay_hours": hours})
            tasks.append(the_list.wait_after(KEEPER, task.id, (), "Wait for approval.", source="runner"))
        self.fixture.notices.clear()
        _ = the_list.close(KEEPER, self.leader.id, "Done.", source="nate")
        turn(LATER)
        for task in tasks:
            due = START + timedelta(hours=task.start_delay_hours)
            held = r.load(KEEPER, task.id)
            self.assertEqual((held.state, held.marks, held.start_delay_hours, held.not_before), (queued, BLOCKED, 0, due))
            self.assertEqual(notices(held), [])
            with patch.object(the_list, "now", return_value=LAST):
                _ = the_list.update(KEEPER, task.id, {"marks": empty}, source="runner")
            self.assertEqual(r.load(KEEPER, task.id).state, queued)
        turn(LAST)
        for task in tasks:
            with self.subTest(delay=task.start_delay_hours):
                saved = r.load(KEEPER, task.id)
                self.assertIs(saved.not_before, r.NoTimestamp.UNSET)
                self.assertEqual(len(notices(saved)), 1)
                if task.start_delay_hours == 1:
                    self.fixture.check_working(task.id, 1, r.WorkStep.TASK_WORKING)
                else:
                    self.assertIs(saved.state, ItemState.SCHEDULED)
                    assert isinstance(saved.schedule, r.ScheduledRun)
                    self.assertEqual(saved.schedule.start, START + timedelta(hours=3))

    def test_a_task_starts_at_the_later_of_its_time_and_its_delay(self) -> None:
        for words in (False, True):
            for due, start in ((START - timedelta(hours=1), START + timedelta(hours=3)),
                               (START + timedelta(hours=5), START + timedelta(hours=5))):
                with self.subTest(words=words, due=due):
                    before = self.fixture.add("Prepare the chart", changes={"item_type": ItemType.TASK})
                    task = self.fixture.add("Send the chart", changes={
                        "item_type": ItemType.TASK, "blocked_by": (link(before.number),), "start_delay_hours": 3,
                        "not_before": due})
                    if words:
                        _ = the_list.wait_after(KEEPER, task.id, (), "Wait for approval.", source="runner")
                    _ = the_list.close(KEEPER, before.id, "Done.", source="nate")
                    saved = r.load(KEEPER, task.id)
                    self.assertEqual(saved.start_delay_hours, 0)
                    if words:
                        self.assertEqual((saved.state, saved.not_before), (ItemState.QUEUED, start))
                    else:
                        self.assertEqual((saved.state, saved.not_before), (ItemState.SCHEDULED, r.NoTimestamp.UNSET))
                        assert isinstance(saved.schedule, r.ScheduledRun)
                        self.assertEqual(saved.schedule.start, start)

    def test_delivery_and_repeat(self) -> None:
        queued = self.follower("Review the chart", ItemState.QUEUED, marks=r.NO_ITEM_MARKS, delay=2)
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
        items = (self.follower("Check the title", ItemState.QUEUED, marks=r.NO_ITEM_MARKS),
                 self.follower("Check the units", ItemState.QUEUED, marks=r.NO_ITEM_MARKS))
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

    def test_job_retries_the_saved_notice_after_a_stop(self) -> None:
        for remove in (False, True):
            with self.subTest(remove=remove):
                before = self.fixture.add("Prepare the chart", changes={"item_type": ItemType.TASK})
                item = self.fixture.add("Check the units", changes={
                    "item_type": ItemType.BUG, "state": ItemState.QUEUED,
                    "blocked_by": (link(before.number),)})
                with patch.object(the_list, "_send_assignment_notice", side_effect=SystemExit), self.assertRaises(SystemExit):
                    _ = the_list.close(KEEPER, before.id, "Done.", source="nate")
                saved = r.load(KEEPER, item.id)
                pending, = notices(saved)
                self.assertEqual(pending.state, "pending")
                if remove:
                    words = json.dumps([before.number, [], "after"])
                    request = r.PageRequest("remove", "unlink-item", words)
                    _ = the_list.save_related_item_action(KEEPER, item.id, request)
                    self.assertEqual(r.load(KEEPER, item.id).blocked_by, ())
                with patch.object(the_list, "_send_assignment_notice") as send:
                    turn(LATER)
                    turn(LAST)
                send.assert_called_once_with(RUNNER, pending.words, once_key=pending.request)
                settled, = notices(r.load(KEEPER, item.id))
                self.assertEqual(settled, replace(pending, state="sent"))

    def test_unlink_saves_the_notice_before_send(self) -> None:
        item = self.follower("Check the labels", ItemState.QUEUED, marks=r.NO_ITEM_MARKS)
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


class QuestionRecoveryTests(unittest.TestCase):
    def test_close_and_filing_resume_once(self) -> None:
        for route in ("close", "filing"):
            with self.subTest(route=route):
                self.check_question(route)

    def test_question_end_sends_the_start_notice_without_locks(self) -> None:
        for route in ("close", "filing"):
            with self.subTest(route=route):
                self.check_locks_at_the_send(route)

    def check_locks_at_the_send(self, route: str) -> None:
        keeper, asker = test_answer_sources.KEEPER.id, test_answer_sources.ASKER
        end = test_answer_sources.FIRST_REPLY
        record, question, task = self.question_with_follower()
        root = change_routing.review_root()
        changes = (root / ".review-link-delivery.lock", root / ".change-image-references.lock") if route == "close" else ()
        locks = (*changes, update_registration.outstanding_path_for_owner(record.owner).with_suffix(".lock"),
                 record_store.state_root() / ".list-allocation.lock", r.item_store(keeper).lock_path())
        held: list[file_lock.LockAvailability] = []

        def stop(owner: staff.StaffRow, words: str, *, once_key: str) -> None:
            self.assertEqual((owner, once_key), (asker, notices(r.load(keeper, task.id))[0].request))
            self.assertIn(f"Item {task.number} can start", words)
            self.assertEqual([lock for lock in locks if not lock.exists()], [])
            held.extend(map(file_lock.probe_existing_exclusive, locks))
            raise SystemExit

        with (patch.object(the_list, "now", return_value=end), patch.object(the_list, "_send_assignment_notice", stop),
              self.assertRaises(SystemExit)):
            self.end_question(route, record, question)
        self.assertEqual(held, [file_lock.LockAvailability.AVAILABLE] * len(locks))
        self.assertIs(r.load(keeper, question.id).state, ItemState.CLOSED)
        started = r.load(keeper, task.id)
        pending, = notices(started)
        self.assertEqual((started.state, pending.state), (ItemState.WORKING, "pending"))
        with patch.object(the_list, "_send_assignment_notice") as send:
            turn(end)
            turn(end)
        send.assert_called_once_with(asker, pending.words, once_key=pending.request)
        settled, = notices(r.load(keeper, task.id))
        self.assertEqual(settled, replace(pending, state="sent"))

    def test_question_close_sends_the_start_notice_once(self) -> None:
        """The close can fail after its write. The scheduled job can send the saved notice first."""
        keeper, asker = test_answer_sources.KEEPER.id, test_answer_sources.ASKER
        end = test_answer_sources.FIRST_REPLY
        deliver = the_list.deliver_feedback

        def job_first(owner: staff.StaffId, identity: str, request: str,
                      send: Callable[[r.ListItem, r.PageFeedback], r.PageFeedback]) -> None:
            with patch.object(the_list, "deliver_feedback", deliver):
                turn(end)
            deliver(owner, identity, request, send)

        for case in ("error after the write", "job sends first"):
            with self.subTest(case=case):
                _, question, task = self.question_with_follower()
                fails = case == "error after the write"
                failure = (patch.object(the_list, "_question_close_notice_pending", side_effect=OSError("Disk full"))
                           if fails else patch.object(the_list, "deliver_feedback", job_first))
                with (patch.object(the_list, "now", return_value=end), failure,
                      patch.object(the_list, "_send_assignment_notice", return_value=the_list.AssignmentDelivery.ACCEPTED) as send,
                      self.assertRaisesRegex(OSError, "Disk full") if fails else nullcontext()):
                    _ = the_list.close(keeper, question.id, "Done.", source=asker.name,
                                       assigned_to=the_list.ListCloseCaller(asker, False))
                    turn(end)
                turned = r.load(keeper, task.id)
                notice, = notices(turned)
                self.assertEqual((turned.state, notice.state), (ItemState.WORKING, "sent"))
                with patch.object(the_list, "_send_assignment_notice") as repeated:
                    turn(end)
                repeated.assert_not_called()
                send.assert_called_once_with(asker, notice.words, once_key=notice.request)

    def question_with_follower(self) -> tuple[update_registration.QuestionRecord, r.ListItem, r.ListItem]:
        fixture = test_answer_sources.AnswerSourceTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        for name in ("send", "postmaster", "codex_daemon"):
            _ = write_config_fixture(fixture.root / "config" / f"{name}.conf")
        _ = write_config_fixture(fixture.root / "config" / "the_list.conf", "late_working_time=23:59\n")
        keeper = test_answer_sources.KEEPER.id
        asker = test_answer_sources.ASKER
        start = test_answer_sources.START
        with patch.object(list_settings, "now", return_value=start):
            list_settings.write_model(r.folder(keeper), list_settings.Model.NEW)
        record = fixture.cut_native_question("choose-runner")
        with patch.object(the_list, "now", return_value=start):
            answer_sources.file_saved_question(record, test_answer_sources.MEMBERS, required=True)
            question, = the_list.records(keeper)
            _ = the_list.update(keeper, question.id, {"marks": r.NO_ITEM_MARKS}, source="morty")
            task = the_list.add(keeper, "Run the check", owner=asker.id, source="nate", changes={
                "item_type": ItemType.TASK, "blocked_by": (link(question.number),)})
        return record, question, task

    def end_question(self, route: str, record: update_registration.QuestionRecord, question: r.ListItem) -> None:
        keeper, asker = test_answer_sources.KEEPER.id, test_answer_sources.ASKER
        if route == "close":
            _ = the_list.close(keeper, question.id, "Done.", source=asker.name,
                               assigned_to=the_list.ListCloseCaller(asker, False))
            return
        withdrawal = update_registration.ListQuestionWithdrawal(
            list_destination.ListDestination(keeper, question.number), asker.id, asker.name, "Done.",
            test_answer_sources.FIRST_REPLY, update_registration.WithdrawalListState.NEW)
        with update_registration.outstanding_lock(update_registration.outstanding_path_for_owner(record.owner)):
            saved = update_registration.save_list_question_withdrawal(record, withdrawal)
        answer_sources.file_saved_question(saved, test_answer_sources.MEMBERS, required=True)

    def check_question(self, route: str) -> None:
        keeper = test_answer_sources.KEEPER.id
        asker = test_answer_sources.ASKER
        end = test_answer_sources.FIRST_REPLY
        record, question, task = self.question_with_follower()
        with (patch.object(the_list, "now", return_value=end),
              patch.object(the_list, "_start_followers", side_effect=SystemExit), self.assertRaises(SystemExit)):
            self.end_question(route, record, question)
        self.assertEqual(r.load(keeper, question.id).state, ItemState.CLOSED)
        self.assertEqual(r.load(keeper, task.id).state, ItemState.QUEUED)
        with patch.object(the_list, "_send_assignment_notice") as send:
            turn(end)
            turn(end)
        started = r.load(keeper, task.id)
        self.assertEqual((started.state, started.working_count), (ItemState.WORKING, 1))
        notice, = notices(started)
        self.assertIn(f"Item {task.number} can start", notice.words)
        send.assert_called_once_with(asker, notice.words, once_key=notice.request)
