"""Test questions on the List in a temporary home."""
import io
import multiprocessing
import os
import unittest
from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stderr
from dataclasses import replace
from itertools import product
from multiprocessing.synchronize import Barrier
from typing import override
from unittest.mock import patch
from uuid import uuid4

from scripts.production import list_exchange, list_questions, list_settings, queue_order, record_store, staff, test_the_list, the_list
from scripts.production import list_records as r
from scripts.production.staff_rows_test_support import RUNNER
from scripts.production.test_the_list import BOB, MORTY, START

KEEPER = MORTY.id
WORK = r.FoundWork("Fix the link", "The link opens the wrong page.", "The link opens Studio.",
                   r.ItemType.BUG, r.FoundWorkAnswer.START, "The reader needs the page.")
barrier: Barrier


def prepare(start: Barrier) -> None:
    global barrier
    barrier = start


def compete(identity: str, choice: r.FoundWorkAnswer) -> str:
    _ = barrier.wait()
    try:
        _ = the_list.answer_question(KEEPER, identity, "W1", choice, "", choice.value)
    except r.ListError as error:
        return str(error)
    return "saved"


class QuestionTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.fixture: test_the_list.TheListTests = test_the_list.TheListTests()
        self.store: record_store.NumberedRecords = r.item_store(KEEPER)

    @override
    def setUp(self) -> None:
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        _ = os.environ.pop("SHOWRUNNER_STATE_DIR", None)
        list_settings.write_model(self.store.folder(), list_settings.Model.NEW)

    def test_marks(self) -> None:
        item = self.fixture.add()
        key = KEEPER, item.id
        mark = r.ItemMark.WAITING_ON_QUESTION
        first = the_list.ask_question(*key, RUNNER, "Which page?", waits=True, request="one")
        self.assertEqual(r.load(*key).marks, {mark})
        second = the_list.ask_question(*key, MORTY, "Which link?", waits=True, request="two")
        third = the_list.ask_question(*key, RUNNER, "Which icon?", waits=False, request="three")
        changed = the_list.update(*key, {"marks": frozenset({r.ItemMark.PAUSED})}, source="nate")
        self.assertEqual(changed.marks, {mark, r.ItemMark.PAUSED})
        changed = the_list.update(*key, {"state": r.ItemState.DELIVERED}, source="nate")
        self.assertNotIn(mark, changed.marks)
        changed = the_list.update(*key, {"state": r.ItemState.WORKING}, source="nate")
        self.assertIn(mark, changed.marks)
        changed = the_list.withdraw_question(*key, RUNNER, first.question_id, "I found the page.")
        self.assertIn(mark, changed.marks)
        self.assertEqual(changed.unread_since, START)
        with self.assertRaises(the_list.ActionChanged):
            _ = the_list.answer_question(*key, first.question_id, r.WordsOnly.ANSWER, "Home", "late")
        list_settings.write_model(self.store.folder(), list_settings.Model.OLD)
        changed = the_list.answer_question(*key, second.question_id, r.WordsOnly.ANSWER, "Home", "reply")
        self.assertNotIn(mark, changed.marks)
        self.assertEqual(changed.unread_since, START)
        self.assertEqual(list_questions.open_questions(changed), (third,))
        closed = the_list.close(*key, "Complete.", source="nate")
        self.assertEqual(list_questions.open_questions(r.load(*key)), ())
        self.assertEqual(sum(isinstance(entry.what, r.AgentQuestionWithdrawn) for entry in closed.log), 2)

    def test_found_work(self) -> None:
        cases = [(choice, WORK) for choice in r.FoundWorkAnswer]
        cases.extend((answer, replace(WORK, item_type=kind, words=WORK.words * 8))
                     for kind in (r.ItemType.ENHANCEMENT, r.ItemType.FEATURE, r.ItemType.INVESTIGATION, r.ItemType.TASK)
                     for answer in (r.FoundWorkAnswer.START, r.FoundWorkAnswer.QUEUE))
        for choice, work in cases:
            with self.subTest(choice=choice, kind=work.item_type):
                item = self.fixture.add(changes={"state": r.ItemState.DELIVERED})
                key = KEEPER, item.id
                q = the_list.found_work(*key, RUNNER, work, request="ask")
                self.assertFalse(r.load(*key).marks)
                args = (*key, q.question_id, choice, "Use Studio.", "answer")
                changed = the_list.answer_question(*args)
                self.assertEqual(the_list.answer_question(*args), changed)
                self.assertEqual(the_list.answer_question(*key, q.question_id, choice, "", "repeat"), changed)
                self.assertEqual(r.load(*key), changed)
                message = the_list.feedback_requests(changed)["answer"]
                self.assertEqual(message.recipient, RUNNER.id)
                for part in (work.words, choice.label, "Use Studio."):
                    self.assertIn(part, message.words)
                self.assertEqual(changed.state, r.ItemState.WORKING if choice is r.FoundWorkAnswer.ADD else item.state)
                status = changed.agent_questions[0].status
                assert isinstance(status, r.AgentQuestionAnswer)
                self.assertEqual(status.answer, choice)
                if choice in (r.FoundWorkAnswer.START, r.FoundWorkAnswer.QUEUE):
                    child = r.load(KEEPER, f"L{status.number}")
                    self.assertIn(child.id, message.words)
                    self.assertEqual((child.title, child.description, child.done_when, child.item_type),
                                     (work.title, work.words, work.done_when, work.item_type))
                    self.assertEqual(child.latest_status, f"Found work on {item.id} {q.question_id}.")
                    design = (r.DesignNeeded() if work.item_type in (r.ItemType.BUG, r.ItemType.ENHANCEMENT, r.ItemType.FEATURE)
                              else r.NoDesign.ABSENT)
                    self.assertEqual((child.owner, child.producer, child.related_to, child.requested_by, child.design),
                                     (item.owner, item.producer, (item.number,), r.RequestedBy.NATE, design))
                    if choice is r.FoundWorkAnswer.START:
                        self.assertEqual((child.state, child.eta), (r.ItemState.WORKING, r.EtaStatus.NO_ETA_YET))
                        self.assertIn(the_list.start_words(KEEPER, child), message.words)
                    else:
                        self.assertEqual(child.state, r.ItemState.QUEUED)
                        self.assertEqual(queue_order.read(RUNNER.id)[-1], child.id)
                else:
                    self.assertIs(status.number, r.NoNewItem.ABSENT)

    def test_commands(self) -> None:
        item = self.fixture.add()
        command = self.fixture.command
        missing = the_list.add(KEEPER, "Choose an owner", owner=r.UnassignedOwner.NATE, source="nate",
                               changes={"item_type": r.ItemType.BUG})
        with self.assertRaisesRegex(r.ListError, "has no owner. Set the owner first"):
            _ = the_list.ask_question(KEEPER, missing.id, MORTY, "Which link?", waits=True, request="owner")
        with self.assertRaisesRegex(r.ListError, "has no owner. Set the owner first"):
            _ = the_list.found_work(KEEPER, missing.id, MORTY, WORK, request="found")
        args = ("found-work", item.id, "--title", WORK.title, "--words", WORK.words,
                "--done-when", WORK.done_when, "--request", "ask")
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": RUNNER.current_session}):
            for kind, reason in (("Plan", "start: now"), ("Bug", "later: now"), ("Bug", "add: ")):
                code, output, error = command(*args, "--item-type", kind, "--recommend", reason)
                self.assertEqual((code, output, len(error.splitlines())), (1, "", 1))
            full = (*args, "--item-type", "Bug", "--recommend", "start: now")
            long = "a" * 201
            code, output, error = command(*full, "--title", long)
            self.assertEqual((code, output), (1, ""))
            self.assertIn("A title has 201 characters. The limit is 200.", error)
            self.assertEqual(command(*full), (0, f"asked W1 on {item.id}\n", ""))
            before = self.store.path(item.id).read_bytes()
            self.assertEqual(command(*full), (0, f"asked W1 on {item.id}\n", ""))
            self.assertEqual(before, self.store.path(item.id).read_bytes())
            self.assertEqual(command("question", item.id, "--words", "Why?", "--work", "waits", "--request", "ask2"),
                             (0, f"asked W2 on {item.id}\n", ""))
            self.assertEqual(command("question-withdraw", item.id, "--question", "W2", "--reason", "Done")[0], 0)
            _ = the_list.close(KEEPER, item.id, "Complete.", source="nate")
            self.assertEqual(command(*full, "--request", "different")[0], 1)

    def test_old_model(self) -> None:
        list_settings.write_model(self.store.folder(), list_settings.Model.OLD)
        item = self.fixture.add()
        before = self.store.path(item.id).read_bytes()
        self.assertEqual(before, b"""---
id: "L1"
number: "1"
title: "Deliver the page"
owner: "32102748-cf44-498e-9a53-b710c2a70916"
producer: "536997b5-4415-4cb1-b683-d777e02e9a22"
unit: ""
state: "New"
next_check: ""
eta: "Not asked"
eta_kind: "time or status"
unread_since: "2026-11-16T18:00:00+00:00"
parked_until: ""
blocked_by: "[]"
related_to: "[]"
reviews: "[]"
tags: "[]"
marks: "[]"
requested_by: "nate"
opened: "2026-11-16T18:00:00+00:00"
updated: "2026-11-16T18:00:00+00:00"
closed: ""
closing_words: ""
item_type: "Enhancement"
next_step_length: "0"
latest_status_length: "0"
evidence_length: "0"
done_when_length: "0"
---

## Next step



## Latest status



## Evidence



## Done when



## Log

- {"time": "2026-11-16T18:00:00+00:00", "source": "nate", "action": "Added", "fields": {"title": "Deliver the page", "owner": "32102748-cf44-498e-9a53-b710c2a70916", "producer": "536997b5-4415-4cb1-b683-d777e02e9a22", "state": "New", "eta": {"value": "Not asked", "kind": "time or status"}, "next_step": "", "latest_status": "", "requested_by": "nate", "item_type": "Enhancement"}}""")
        with self.assertRaises(r.ListError):
            _ = the_list.found_work(KEEPER, item.id, RUNNER, WORK, request="ask")
        self.assertNotIn(b"agent_questions", before)
        self.assertEqual(self.store.path(item.id).read_bytes(), before)

    def test_interrupted_answer(self) -> None:
        from scripts.review_links import list_page

        write = record_store.NumberedRecords.write
        choices = (r.FoundWorkAnswer.START, r.FoundWorkAnswer.QUEUE)
        routes = ("owner", "withdraw", "close", "same", "different", "restart")
        for choice, child_saved, route in product(choices, (False, True), routes):
            with self.subTest(choice=choice, child_saved=child_saved, route=route):
                identity = self.fixture.add().id
                key = KEEPER, identity
                q = the_list.found_work(*key, RUNNER, WORK, request="ask")
                before = set(self.store.folder().glob("L*.md"))
                claim = self.store.folder() / f".found-work-{identity}-{q.question_id}"

                def interrupt(store: record_store.NumberedRecords, key: str, fields: Mapping[str, str], body: str) -> None:
                    if key == identity or not child_saved:
                        raise OSError("Interrupted write")
                    write(store, key, fields, body)

                with patch.object(record_store.NumberedRecords, "write", interrupt), self.assertRaises(OSError):
                    _ = the_list.answer_question(*key, q.question_id, choice, "Use Studio.", "original")
                self.assertEqual(len(set(self.store.folder().glob("L*.md"))), len(before) + int(child_saved))
                refusal_text = ""
                if route == "owner":
                    self.assertTrue(the_list.move_owner(*key, RUNNER.id, BOB.id, source="nate"))
                    self.assertEqual(r.load(*key).owner, BOB.id)
                elif route == "close":
                    self.assertEqual(the_list.close(*key, "Done.", source="nate").state, r.ItemState.CLOSED)
                elif route == "same":
                    with self.assertRaises(the_list.ActionChanged):
                        _ = the_list.answer_question(*key, q.question_id, choice, "Changed words.", "new-request")
                    args = *key, q.question_id, choice, "", "repeat"
                    saved = the_list.answer_question(*args)
                    self.assertEqual(the_list.answer_question(*args), saved)
                elif route == "restart":
                    deliveries: list[list_page.ListFeedbackDelivery] = []
                    broken = claim.with_name(".found-work-L999-W1")
                    _ = broken.write_text("{")
                    errors = io.StringIO()
                    with redirect_stderr(errors):
                        list_page.recover_pending(self.fixture.root / "reviews", send_notice=deliveries.append)
                    broken.unlink()
                    self.assertEqual(len(errors.getvalue().splitlines()), 1, errors.getvalue())
                    self.assertIn(broken.name, errors.getvalue())
                    self.assertEqual([d.request for d in deliveries if d.identity == identity], ["original"])
                else:
                    with self.assertRaises(r.ListError) as refusal:
                        if route == "withdraw":
                            _ = the_list.withdraw_question(*key, RUNNER, q.question_id, "Done.")
                        else:
                            _ = the_list.answer_question(*key, q.question_id, r.FoundWorkAnswer.DENY, "", "deny")
                    refusal_text = str(refusal.exception)
                child_path, = set(self.store.folder().glob("L*.md")) - before
                child = r.load(KEEPER, child_path.stem)
                if route in ("different", "withdraw"):
                    self.assertIn(f"See {child.id}.", refusal_text)
                    if route == "withdraw":
                        self.assertIn("is no longer open", refusal_text)
                parent = r.load(*key)
                status = parent.agent_questions[0].status
                assert isinstance(status, r.AgentQuestionAnswer)
                self.assertEqual((status.answer, status.words, status.number), (choice, "Use Studio.", child.number))
                self.assertEqual(child.owner, RUNNER.id)
                notice, = the_list.feedback_requests(parent).values()
                self.assertEqual((notice.recipient, notice.request), (RUNNER.id, "original"))
                self.assertIn(child.id, notice.words)
                self.assertIn("Use Studio.", notice.words)
                self.assertEqual(queue_order.read(RUNNER.id).count(child.id), int(choice is r.FoundWorkAnswer.QUEUE))
                if choice is r.FoundWorkAnswer.START:
                    self.assertEqual(notice.words.count(the_list.start_words(KEEPER, child)), 1)
                self.assertFalse(claim.exists())

    def test_two_processes(self) -> None:
        identity = self.fixture.add().id
        _ = the_list.found_work(KEEPER, identity, RUNNER, WORK, request="ask")
        context = multiprocessing.get_context("fork")
        start = context.Barrier(2, timeout=15)
        choices = (r.FoundWorkAnswer.START, r.FoundWorkAnswer.QUEUE)
        with ProcessPoolExecutor(2, mp_context=context, initializer=prepare, initargs=(start,)) as pool:
            results = list(pool.map(compete, (identity, identity), choices))
        self.assertEqual(results.count("saved"), 1, results)
        child, = [row for row in the_list.records(KEEPER) if row.id != identity]
        status = r.load(KEEPER, identity).agent_questions[0].status
        assert isinstance(status, r.AgentQuestionAnswer)
        self.assertEqual((status.number, status.answer), (child.number, choices[results.index("saved")]))

    def test_turn_into(self) -> None:
        for target in (r.ItemType.BUG, r.ItemType.ENHANCEMENT, r.ItemType.INVESTIGATION, r.ItemType.PROPOSAL,
                       r.ItemType.TASK, r.ItemType.PLAN):
            key = f"submission/question/convert-{target.value.lower()}"
            exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
                list_exchange.Direction.ANSWER_TO_NATE, "Which width?", START, list_exchange.Nate.USER, RUNNER.id,
                list_exchange.ExchangeAnswer("Use 800 pixels.", START, list_exchange.AnswerRead.UNREAD))
            with the_list.lock_exchange_source(key) as source:
                row = the_list.file_exchanges(source, (exchange,), exchange.question,
                    linked=the_list.NextNumber.AVAILABLE, owner=RUNNER.id, members=staff.snapshot())
            item = the_list.mark_read(row.keeper, f"L{row.number}", source="nate")
            request = uuid4().hex
            task = target is r.ItemType.TASK
            assignment = the_list.TaskAssignment(BOB.id, request) if task else the_list.WorkItemAssignment.KEEP
            args = row.keeper, item.id, target, request
            saved = the_list.turn_into(*args, assignment=assignment)
            self.assertEqual(the_list.turn_into(*args, assignment=assignment), saved)
            if not task:
                with self.assertRaises(the_list.ActionChanged):
                    _ = the_list.turn_into(row.keeper, item.id, target, "later")
            self.assertEqual((saved.number, saved.item_type, saved.tags), (item.number, target, item.tags))
            self.assertEqual(saved.state, r.ItemState.WORKING if task else r.ItemState.NEW)
            self.assertEqual(saved.owner, BOB.id if task else item.producer if target is r.ItemType.PLAN else item.owner)
            if saved.owner != item.owner:
                self.assertIn(item.owner, [notice.recipient for notice in the_list.feedback_requests(saved).values()])
            if target in (r.ItemType.INVESTIGATION, r.ItemType.PROPOSAL, r.ItemType.ENHANCEMENT):
                _ = the_list.queue_item(row.keeper, item.id, top=False, source="nate")
                q = the_list.ask_question(row.keeper, item.id, RUNNER, "What size?", waits=True, request="size")
                plan = the_list.turn_into(row.keeper, item.id, r.ItemType.PLAN, "plan")
                self.assertEqual(plan.unread_since, START)
                self.assertEqual((plan.state, plan.design, plan.owner), (r.ItemState.NEW, r.DesignNeeded(), item.producer))
                self.assertEqual(list_questions.open_questions(plan), (q,))
                self.assertNotIn(item.id, queue_order.read(RUNNER.id))
            else:
                with self.assertRaises(r.ListError):
                    _ = the_list.turn_into(row.keeper, item.id, r.ItemType.PLAN, "plan")
