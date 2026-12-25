"""Check the study and task workflows in a temporary List."""
import hashlib
import json
import os
import unittest
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import timedelta
from typing import override
from unittest.mock import patch

from scripts.agents import remote
from scripts.production import list_records as r
from scripts.production import list_settings, queue_order, record_store, repeat_rule, staff, test_the_list, the_list
from scripts.review_links import change_page, decision_items, list_page, review_items, review_submissions
from scripts.review_links.validation_log import ValidationLogStart
from scripts.production.list_destination import ListDestination
from scripts.production.list_records import ItemState, ItemType
from scripts.production.staff_rows_test_support import OTHER, RUNNER
from scripts.production.test_the_list import MORTY, START

KEEPER = MORTY.id
PROOF = the_list.DeliveryFacts("Read the chart", "Studio", "See https://example.org/report")
RUN = r.ScheduledRun(START, "Read the chart.")


class WorkflowTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.fixture: test_the_list.TheListTests = test_the_list.TheListTests()

    @override
    def setUp(self) -> None:
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        _ = os.environ.pop("SHOWRUNNER_STATE_DIR", None)
        list_settings.write_model(r.folder(KEEPER), list_settings.Model.NEW)

    def test_old_model(self) -> None:
        list_settings.write_model(r.folder(KEEPER), list_settings.Model.OLD)
        task = self.fixture.add(changes={"item_type": ItemType.TASK})
        timed = self.fixture.add(changes={"item_type": ItemType.TASK, "state": ItemState.SCHEDULED, "schedule": RUN})
        store = r.item_store(KEEPER)
        original = [store.path(row.id).read_bytes() for row in (task, timed)]
        _ = the_list.deliver(KEEPER, task.id, PROOF, source="morty")
        original.append(store.path(task.id).read_bytes())
        # Step 19 wrote these three records with the same clock and staff.
        self.assertEqual([hashlib.sha256(data).hexdigest() for data in original], [
            "bd6ff6247c71e2a871ca1f5e752cecb893d5965c34a14685306cfbb1c598e850",
            "b5bd277984097a1fa168fee3cb183027b6e89c94efac17f50f8e65958bfdfa5f",
            "517062be9c925ba795733fbec8e4eb7ebb3e6a796ccd8e4b708165d86485b6a9",
        ])

    def test_task(self) -> None:
        task = self.fixture.add(changes={"item_type": ItemType.TASK})
        self.assertEqual((task.state, task.eta), (ItemState.WORKING, r.EtaStatus.NO_ETA_YET))
        outside = self.fixture.add(changes={"item_type": ItemType.TASK, "state": ItemState.QUEUED})
        self.assertEqual((outside.state, outside.eta), (ItemState.WORKING, r.EtaStatus.NO_ETA_YET))
        timed = self.fixture.add(changes={"item_type": ItemType.TASK, "schedule": RUN})
        self.assertEqual((timed.item_type, timed.state), (ItemType.TASK, ItemState.SCHEDULED))
        with self.assertRaisesRegex(r.ListError, "owner"):
            _ = the_list.add(KEEPER, "Count the jobs", source="nate", owner=r.UnassignedOwner.NATE,
                             changes={"item_type": ItemType.TASK})
        with self.assertRaisesRegex(r.ListError, "starts now"):
            _ = self.fixture.add(changes={"item_type": ItemType.TASK, "state": ItemState.NEW})
        with self.assertRaisesRegex(r.ListError, "starts now"):
            _ = the_list.update(KEEPER, task.id, {"state": ItemState.NEW}, source="morty")
        link = r.ItemDependency(task.number, r.AFTER_CONDITION)
        after: the_list.ItemChanges = {"item_type": ItemType.TASK, "blocked_by": (link,)}
        first = self.fixture.add(changes=after)
        delayed = self.fixture.add(changes={**after, "start_delay_hours": 2})
        self.assertEqual(queue_order.read(RUNNER.id), (first.id, delayed.id))
        for item in (first, delayed):
            self.assertEqual((item.state, item.marks), (ItemState.QUEUED, frozenset()))
        _ = the_list.deliver(KEEPER, task.id, PROOF, source="morty")
        started = r.load(KEEPER, first.id)
        self.assertEqual((started.state, started.eta, started.marks), (ItemState.WORKING, r.EtaStatus.NO_ETA_YET, frozenset()))
        pending = r.load(KEEPER, delayed.id)
        self.assertEqual((pending.state, pending.schedule), (ItemState.SCHEDULED,
                         r.ScheduledRun(START + timedelta(hours=2), delayed.title)))
        self.assertEqual(queue_order.read(RUNNER.id), ())
        self.assertEqual([owner for owner, words in self.fixture.notices if "can start" in words], [RUNNER.id, RUNNER.id])
        self.assertEqual(self.fixture.add(changes=after).state, ItemState.WORKING)
        list_settings.write_model(r.folder(KEEPER), list_settings.Model.OLD)
        legacy = self.fixture.add(changes={"item_type": ItemType.TASK})
        list_settings.write_model(r.folder(KEEPER), list_settings.Model.NEW)
        self.assertEqual(the_list.start_item(KEEPER, legacy.id, {}, source="morty").state, ItemState.WORKING)

    def test_task_makers(self) -> None:
        identity = the_list.add_change_item("Check the change", owner=RUNNER.id, review_key="runner/C1", source="morty")
        task = r.load(KEEPER, identity)
        self.assertEqual((task.state, task.eta), (ItemState.WORKING, r.EtaStatus.NO_ETA_YET))
        for kind in (r.ReportKind.VALIDATION, r.ReportKind.TASK):
            report = r.ListReport(kind, f"runner/C{task.number + 1}", "Read the page.")
            dest = the_list.file_report(KEEPER, report, "Check the page", owner=RUNNER.id, producer=KEEPER,
                                        unit="", source="morty")
            task = r.load(KEEPER, f"L{dest.number}")
            self.assertEqual((task.state, task.eta), (ItemState.WORKING, r.EtaStatus.NO_ETA_YET))
            with self.assertRaisesRegex(r.ListError, the_list.DELIVER_COMMAND):
                _ = the_list.update(KEEPER, task.id, {"state": ItemState.DELIVERED}, source="morty")
        link = r.ItemDependency(1, r.AFTER_CONDITION)
        queued = self.fixture.add(changes={"item_type": ItemType.TASK, "blocked_by": (link,)})
        timed = self.fixture.add(changes={"item_type": ItemType.SCHEDULED, "schedule": RUN})
        for row, expected in ((task, ItemState.WORKING), (timed, ItemState.WORKING), (queued, ItemState.QUEUED)):
            _ = the_list.close(KEEPER, row.id, "Finished.", source="nate")
            opened = the_list.reopen(KEEPER, row.id, source="morty")
            self.assertEqual((opened.state, opened.schedule), (expected, r.NoSchedule.UNSET))
            if expected is ItemState.WORKING:
                self.assertEqual(opened.eta, r.EtaStatus.NO_ETA_YET)

    def test_dependencies(self) -> None:
        for route in ("state", "deliver", "add", "remove", "convert", "convert-words", "sequence", "schedule", "mixed",
                      "unlink", "order", "condition-done", "condition-removed", "paused", "keep-delay"):
            with self.subTest(route=route):
                first = self.fixture.add(changes={"item_type": ItemType.BUG})
                condition = "Check the chart" if route.startswith("condition-") else r.AFTER_CONDITION
                link = r.ItemDependency(first.number, condition)
                links = (link,)
                if route == "mixed":
                    second = self.fixture.add(changes={"item_type": ItemType.BUG})
                    links += (r.ItemDependency(second.number, "Check the chart"),)
                if route == "keep-delay":
                    done = self.fixture.add(changes={"item_type": ItemType.BUG})
                    _ = the_list.close(KEEPER, done.id, "Done.", source="nate")
                    links += (r.ItemDependency(done.number, r.AFTER_CONDITION),)
                kind = ItemType.BUG if route in ("convert", "convert-words") else ItemType.TASK
                initial = () if route in ("add", "sequence") else links
                fields: the_list.ItemChanges = {"item_type": kind, "blocked_by": initial}
                if route in ("convert", "convert-words"):
                    fields["marks"] = frozenset({r.ItemMark.BLOCKED})
                if route in ("paused", "keep-delay"):
                    fields["marks"] = frozenset({r.ItemMark.PAUSED})
                if route in ("remove", "unlink", "order", "keep-delay"):
                    fields["start_delay_hours"] = 2
                task = self.fixture.add(changes=fields)
                key = KEEPER, task.id
                if route == "state":
                    for state in (ItemState.WORKING, ItemState.SCHEDULED):
                        with self.assertRaisesRegex(r.ListError, "Start the Task after"):
                            _ = the_list.update(*key, {"state": state}, source="morty")
                elif route == "deliver":
                    with self.assertRaisesRegex(r.ListError, "Start the Task after"):
                        _ = the_list.deliver(*key, PROOF, source="morty")
                elif route == "add":
                    _ = the_list.update(*key, {"blocked_by": links}, source="morty")
                elif route == "convert-words":
                    words = "Wait for approval."
                    _ = the_list.update(*key, {"item_type": ItemType.TASK, "next_step": words}, source="morty")
                    saved = r.load(*key)
                    self.assertEqual((saved.item_type, saved.state, saved.marks, saved.next_step),
                                     (ItemType.TASK, ItemState.QUEUED, {r.ItemMark.BLOCKED}, words))
                    continue
                elif route == "convert":
                    converted = the_list.update(*key, {"item_type": ItemType.TASK}, source="morty")
                    self.assertEqual((converted.state, converted.marks), (ItemState.QUEUED, r.NO_ITEM_MARKS))
                    bug = the_list.update(*key, {"item_type": ItemType.BUG}, source="morty")
                    self.assertNotIn(r.ItemMark.BLOCKED, bug.marks)
                    self.fixture.notices.clear()
                    _ = the_list.close(KEEPER, first.id, "Finished.", source="nate")
                    saved = r.load(*key)
                    self.assertEqual(saved.state, ItemState.QUEUED)
                    self.assertNotIn(r.ItemMark.BLOCKED, saved.marks)
                    self.assertEqual([owner for owner, text in self.fixture.notices
                                      if text.startswith(f"Item {task.number} can start")], [RUNNER.id])
                    continue
                elif route == "sequence":
                    words = json.dumps([task.number, "after", [first.number]])
                    _ = the_list.save_sequence_add(KEEPER, first.id, r.PageRequest(route, "sequence-add", words))
                elif route == "schedule":
                    with self.assertRaisesRegex(r.ListError, "start time"):
                        _ = self.fixture.add(changes={"item_type": kind, "schedule": RUN, "blocked_by": links})
                    with self.assertRaisesRegex(r.ListError, "start time"):
                        _ = the_list.update(*key, {"schedule": RUN}, source="morty")
                elif route == "mixed":
                    _ = the_list.close(KEEPER, first.id, "Done.", source="nate")
                    self.assertEqual(r.load(*key).state, ItemState.QUEUED)
                    _ = the_list.close(KEEPER, f"L{links[-1].number}", "Done.", source="nate")
                else:
                    count = len(self.fixture.notices)
                    if route in ("paused", "keep-delay"):
                        self.assertEqual(task.marks, {r.ItemMark.PAUSED})
                    if route in ("condition-done", "paused"):
                        _ = the_list.close(KEEPER, first.id, "Done.", source="nate")
                    elif route == "keep-delay":
                        _ = the_list.update(*key, {"blocked_by": links[1:]}, source="morty")
                    elif route in ("remove", "condition-removed"):
                        _ = the_list.update(*key, {"blocked_by": ()}, source="morty")
                    elif route == "unlink":
                        words = json.dumps([first.number, [], "after"])
                        _ = the_list.save_related_item_action(*key, r.PageRequest(route, "unlink-item", words))
                    else:
                        words = json.dumps([first.number, "related"])
                        _ = the_list.save_link_order(*key, r.PageRequest(route, "link-order", words))
                    self.assertEqual(len(self.fixture.notices), count + 1)
                    owner, words = self.fixture.notices[-1]
                    self.assertEqual(owner, RUNNER.id)
                    self.assertIn(f"Item {task.number} can start", words)
                saved = r.load(*key)
                if route in ("remove", "unlink", "order"):
                    self.assertEqual(saved.start_delay_hours, 0)
                if route == "keep-delay":
                    self.assertEqual(saved.state, ItemState.SCHEDULED)
                    self.assertEqual(saved.schedule, r.ScheduledRun(START + timedelta(hours=2), task.title))
                elif route in ("mixed", "unlink", "remove", "order", "condition-done", "condition-removed", "paused"):
                    self.assertEqual(saved.state, ItemState.WORKING)
                    self.assertNotIn(task.id, queue_order.read(RUNNER.id))
                else:
                    self.assertEqual((saved.state, saved.marks), (ItemState.QUEUED, r.NO_ITEM_MARKS))
                    self.assertIn(task.id, queue_order.read(RUNNER.id))

    def test_a_new_owner_gets_a_queued_item_of_each_type_last(self) -> None:
        def add(title: str, kind: ItemType, owner: staff.StaffId) -> r.ListItem:
            item = the_list.add(KEEPER, title, owner=owner, source="nate", changes={"item_type": kind})
            return the_list.queue_item(KEEPER, item.id, top=False, source="morty")

        for kind in (ItemType.BUG, ItemType.ENHANCEMENT, ItemType.INVESTIGATION):
            with self.subTest(kind=kind):
                kept, item = add("Kept", kind, RUNNER.id), add("Moved", kind, RUNNER.id)
                _ = add("Earlier", kind, OTHER.id)
                old, new = queue_order.read(RUNNER.id), queue_order.read(OTHER.id)
                _ = the_list.update(KEEPER, item.id, {"owner": OTHER.id}, source="morty")
                later = add("Later", kind, OTHER.id)
                self.assertEqual(queue_order.read(OTHER.id), (*new, item.id, later.id))
                self.assertEqual(queue_order.read(RUNNER.id), old[:-1])
                self.assertTrue(the_list.move_owner(KEEPER, item.id, OTHER.id, RUNNER.id, source="morty"))
                later = add("Later", kind, RUNNER.id)
                self.assertEqual(queue_order.read(RUNNER.id), (*old, later.id))
                self.assertEqual(queue_order.read(OTHER.id)[:-1], new)
                _ = the_list.update(KEEPER, kept.id, {"owner": r.UnassignedOwner.NATE}, source="morty")
                self.assertNotIn(kept.id, queue_order.read(RUNNER.id))
                item, order = add("Old entry", kind, RUNNER.id), queue_order.read(OTHER.id)
                with queue_order.locked(OTHER.id):
                    queue_order.write(OTHER.id, (order[0], item.id, *order[1:]))
                _ = the_list.update(KEEPER, item.id, {"owner": OTHER.id}, source="morty")
                self.assertEqual(queue_order.read(OTHER.id), (*order, item.id))

    def test_a_validation_report_puts_a_queued_item_last_for_its_new_owner(self) -> None:
        def add(title: str, owner: staff.StaffId, *reviews: str) -> r.ListItem:
            item = the_list.add(KEEPER, title, owner=owner, source="nate", changes={"item_type": ItemType.BUG})
            the_list.save_item(r.item_store(KEEPER), replace(item, reviews=reviews))
            return the_list.queue_item(KEEPER, item.id, top=False, source="morty")

        key = f"{RUNNER.id}/C1"
        report = r.ListReport(r.ReportKind.VALIDATION, key, "Check the switch.", validation_log=ValidationLogStart(3))
        first, item, last = add("First", RUNNER.id), add("Moved", RUNNER.id, key), add("Last", RUNNER.id)
        earlier = add("Earlier", OTHER.id)

        def file() -> None:
            destination = the_list.file_report(KEEPER, report, item.title, owner=OTHER.id, producer=item.producer,
                                               unit=item.unit, source="nate via Review", retry=the_list.ReportRetry.UPDATE)
            self.assertEqual(destination, ListDestination(KEEPER, item.number))

        lock, list_locks = queue_order.locked, list[bool]()

        def locked(owner: staff.StaffId) -> AbstractContextManager[None]:
            list_locks.append(record_store.holds_list_lock())
            return lock(owner)

        with patch.object(queue_order, "locked", locked):
            file()
        self.assertEqual(r.load(KEEPER, item.id).owner, OTHER.id)
        self.assertEqual(queue_order.read(OTHER.id), (earlier.id, item.id))
        self.assertEqual(queue_order.read(RUNNER.id), (first.id, last.id))
        self.assertEqual(list_locks, [False, False])
        later = add("Later", OTHER.id)
        file()
        self.assertEqual(queue_order.read(OTHER.id), (earlier.id, item.id, later.id))

    def test_queue_error_and_retry(self) -> None:
        first = self.fixture.add(changes={"item_type": ItemType.TASK})
        link = r.ItemDependency(first.number, r.AFTER_CONDITION)
        fields: the_list.ItemChanges = {"item_type": ItemType.TASK, "blocked_by": (link,)}
        task = self.fixture.add(changes=fields)
        _ = the_list.update(KEEPER, task.id, {"owner": OTHER.id}, source="morty")
        self.assertEqual(queue_order.read(RUNNER.id), ())
        self.assertEqual(queue_order.read(OTHER.id), (task.id,))
        self.assertTrue(the_list.move_owner(KEEPER, task.id, OTHER.id, RUNNER.id, source="morty"))
        self.assertEqual(queue_order.read(OTHER.id), ())
        self.assertEqual(queue_order.read(RUNNER.id), (task.id,))
        self.assertTrue(the_list.move_owner(KEEPER, task.id, RUNNER.id, OTHER.id, source="morty"))
        with patch.object(queue_order, "write", side_effect=OSError("Disk full")):
            other = self.fixture.add(changes=fields)
            with patch.object(the_list, "_start_followers", side_effect=InterruptedError), self.assertRaises(InterruptedError):
                _ = the_list.deliver(KEEPER, first.id, PROOF, source="morty")
            for _ in range(2):
                _ = the_list.deliver(KEEPER, first.id, PROOF, source="morty")
        for row in (task, other):
            self.assertEqual(r.load(KEEPER, row.id).state, ItemState.WORKING)
        self.assertCountEqual([owner for owner, text in self.fixture.notices if "can start" in text], [OTHER.id, RUNNER.id])

        for model in list_settings.Model:
            with self.subTest(model=model):
                list_settings.write_model(r.folder(KEEPER), model)
                leader = self.fixture.add("Leader", changes={"state": ItemState.WORKING, "item_type": ItemType.BUG})
                dependency = r.ItemDependency(leader.number, r.AFTER_CONDITION)
                waiting: the_list.ItemChanges = {"item_type": ItemType.TASK, "blocked_by": (dependency,)}
                if model is list_settings.Model.OLD:
                    waiting["marks"] = frozenset({r.ItemMark.BLOCKED})
                follower = self.fixture.add("Follower", changes=waiting)
                self.fixture.send_patch.stop()
                with patch.object(change_page, "send_to_staff", side_effect=SystemExit) as stopped, self.assertRaises(SystemExit):
                    _ = the_list.close(KEEPER, leader.id, "Done.", source="nate")
                self.assertEqual(r.load(KEEPER, follower.id).state, ItemState.WORKING)
                with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
                    for _ in range(2):
                        list_page.recover_pending(self.fixture.root / "reviews")
                        sent.assert_called_once()
                        self.assertEqual(sent.call_args, stopped.call_args)
                        self.assertTrue(sent.call_args.kwargs["key"])
                        self.assertEqual(sent.call_args.args[0], RUNNER.id)
                        self.assertEqual(sent.call_args.args[2], f"Item {follower.number} can start: Follower\n"
                                         + f"The items before it are done: item {leader.number} (Leader). The item is Working now.")

                _ = self.fixture.send_patch.start()

    def test_close_retry_checks_each_dependency_again(self) -> None:
        first = self.fixture.add(changes={"item_type": ItemType.BUG})
        link = r.ItemDependency(first.number, r.AFTER_CONDITION)
        task = self.fixture.add(changes={"item_type": ItemType.TASK, "blocked_by": (link,)})
        with patch.object(the_list, "_start_followers", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            _ = the_list.close(KEEPER, first.id, "Done.", source="nate")
        self.assertEqual(r.load(KEEPER, task.id).state, ItemState.QUEUED)
        for _ in range(2):
            _ = the_list.close(KEEPER, first.id, "Done.", source="nate")
        self.assertEqual(r.load(KEEPER, task.id).state, ItemState.WORKING)
        self.assertEqual([owner for owner, text in self.fixture.notices if "can start" in text], [RUNNER.id])

    def test_runs(self) -> None:
        with self.assertRaisesRegex(r.ListError, "start time"):
            _ = self.fixture.add(changes={"item_type": ItemType.SCHEDULED})
        for count in (1, 2):
            with self.subTest(count=count):
                schedule = RUN if count == 1 else r.ScheduledSeries(RUN, repeat_rule.parse("FREQ=DAILY;COUNT=2"), 730)
                item = self.fixture.add(changes={"item_type": ItemType.SCHEDULED, "schedule": schedule})
                key = KEEPER, item.id
                self.assertEqual(item.state, ItemState.SCHEDULED)
                for day in range(count):
                    sent: list[tuple[str, r.RunNotice]] = []
                    with (patch.object(remote, "local_machine", return_value="natedev"),
                          patch.object(the_list, "now", return_value=START + timedelta(days=day)),
                          test_the_list.accept_scheduled_sends(lambda identity, notice: sent.append((identity, notice))),
                          test_the_list.fixed_scheduled_clock()):
                        the_list.fire_scheduled(test_the_list.UPKEEP_INTERVAL)
                        self.assertEqual(sent.count((item.id, r.RunNotice.OWNER_START)), 1)
                        self.assertEqual(r.load(*key).state, ItemState.WORKING)
                        the_list.confirm_scheduled(*key, RUNNER)
                        missing = the_list.DeliveryFacts(PROOF.how, PROOF.where)
                        self.assertEqual(the_list.deliver(*key, missing, source="morty").item.state, ItemState.WORKING)
                        saved = the_list.deliver(*key, PROOF, source="morty").item
                        expected = ItemState.SCHEDULED if day + 1 < count else ItemState.DELIVERED
                        self.assertEqual(saved.state, expected)
                        self.assertEqual([proof.words for proof in saved.proofs], [PROOF.proof] * (day + 1))
                        self.assertIn(PROOF.proof, saved.latest_status)
                        self.assertIn(PROOF.proof, str(saved.log[-1].what))
                        self.assertIsInstance(the_list.deliver(*key, PROOF, source="morty"), the_list.UnchangedEdit)
                        self.assertEqual(r.load(*key), saved)
                self.assertEqual(the_list.close(*key, "Done.", source="nate").state, ItemState.CLOSED)

    def test_delivery_during_next_start(self) -> None:
        schedule = r.ScheduledSeries(RUN, repeat_rule.parse("FREQ=DAILY;COUNT=2"), 730)
        item = self.fixture.add(changes={"item_type": ItemType.SCHEDULED, "schedule": schedule})
        key = KEEPER, item.id
        status = the_list.delivery_status

        def next_run(facts: the_list.DeliveryFacts, when: str) -> str:
            with patch.object(the_list, "now", return_value=START + timedelta(days=1)):
                the_list.fire_scheduled(test_the_list.UPKEEP_INTERVAL)
            return status(facts, when)

        with (patch.object(remote, "local_machine", return_value="natedev"),
              test_the_list.accept_scheduled_sends(lambda _identity, _notice: None), test_the_list.fixed_scheduled_clock()):
            the_list.fire_scheduled(test_the_list.UPKEEP_INTERVAL)
            the_list.confirm_scheduled(*key, RUNNER)
            first = the_list.deliver(*key, PROOF, source="morty").item
            with patch.object(the_list, "delivery_status", next_run), self.assertRaisesRegex(r.ListError, "run changed"):
                _ = the_list.deliver(*key, PROOF, source="morty")
            current = r.load(*key)
            self.assertEqual((current.state, current.proofs), (ItemState.WORKING, first.proofs))

    def test_study(self) -> None:
        for kind in (ItemType.INVESTIGATION, ItemType.PROPOSAL):
            for target, link in ((ItemType.ENHANCEMENT, PROOF.proof), (ItemType.BUG, "/tmp/study.md")):
                with self.subTest(kind=kind, target=target):
                    item = self.fixture.add(changes={"item_type": kind, "description": "Read the chart."})
                    key = KEEPER, item.id
                    _ = the_list.work_on_now(*key, "start")
                    with self.assertRaisesRegex(r.ListError, "report"):
                        _ = the_list.deliver(*key, the_list.DeliveryFacts("Read", "Studio", "Checked."), source="morty")
                    with self.assertRaisesRegex(r.ListError, the_list.DELIVER_COMMAND):
                        _ = the_list.update(*key, {"state": ItemState.DELIVERED}, source="morty")
                    facts = the_list.DeliveryFacts("Read", "Studio", link)
                    saved = the_list.deliver(*key, facts, source="morty").item
                    self.assertEqual(the_list.study_report_link(saved), link.removeprefix("See "))
                    self.assertEqual(the_list.turn_targets(saved), (ItemType.ENHANCEMENT, ItemType.BUG, ItemType.PLAN))
                    _ = the_list.update(*key, {"state": ItemState.WORKING}, source="morty")
                    with self.assertRaisesRegex(r.ListError, "report URL"):
                        _ = the_list.deliver(*key, the_list.DeliveryFacts("Read", "Studio", "Checked."), source="morty")
                    saved = the_list.deliver(*key, facts, source="morty").item
                    converted = the_list.turn_into(*key, target, "convert")
                    self.assertEqual((converted.item_type, converted.state, converted.design),
                                     (target, ItemState.NEW, r.DesignNeeded()))
                    self.assertEqual((converted.description, converted.proofs, converted.log[:len(saved.log)]),
                                     (saved.description, saved.proofs, saved.log))
                    self.assertEqual(the_list.turn_into(*key, target, "convert"), converted)

    def test_requester(self) -> None:
        proposal = the_list.add(KEEPER, "Review the chart", source="morty", owner=RUNNER.id, requested_by=KEEPER,
                                changes={"item_type": ItemType.PROPOSAL})
        self.assertEqual((proposal.item_type, proposal.state, proposal.requested_by),
                         (ItemType.PROPOSAL, ItemState.NEW, KEEPER))
        item = the_list.add(KEEPER, "Study the chart", source="morty", owner=RUNNER.id, requested_by=KEEPER,
                            changes={"item_type": ItemType.INVESTIGATION})
        changed = the_list.update(KEEPER, item.id, {"item_type": ItemType.PROPOSAL}, source="morty")
        self.assertEqual((changed.item_type, changed.requested_by), (ItemType.PROPOSAL, KEEPER))
        proposal = self.fixture.add(changes={"item_type": ItemType.PROPOSAL})
        self.assertEqual((proposal.state, proposal.requested_by), (ItemState.NEW, r.RequestedBy.NATE))

        members = staff.snapshot()
        filing: review_submissions.ListFilingRoute = {"keeper": KEEPER, "producer": KEEPER, "owner": RUNNER.id,
                                                      "unit": "", "source": "morty", "author": RUNNER.id}
        submission = review_items.ReviewItem("runner/P1", "P1", review_items.ReviewType.PROPOSAL, RUNNER.id,
            RUNNER.id, "Study the page", review_items.ReviewState.OPEN, review_items.ReviewTimes(START, START),
            (review_items.ReviewLog(START, "nate", "moved to List item 3"),), (),
            review_items.ProposalLedgerSource(r.folder(KEEPER) / "proposals"))
        decision = decision_items.DECISIONS["proposal"]
        destination = decision_items.file_item(decision, submission, members, filing=filing)
        filed = r.load(KEEPER, f"L{destination.number}")
        self.assertEqual((r.item_type(filed), filed.requested_by), (ItemType.PROPOSAL, RUNNER.id))
        del filing["author"]
        submission = replace(submission, key="runner/P2", id="P2")
        destination = decision_items.file_item(decision, submission, members, filing=filing)
        self.assertEqual(r.load(KEEPER, f"L{destination.number}").requested_by, r.RequestedBy.NATE)
