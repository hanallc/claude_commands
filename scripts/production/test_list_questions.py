"""Test questions on the List in a temporary home."""
import io
import json
import multiprocessing
import os
import unittest
from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stderr
from dataclasses import replace
from datetime import timedelta
from itertools import product
from multiprocessing.synchronize import Barrier
from pathlib import Path
from typing import cast, override
from unittest.mock import patch
from uuid import uuid4

from scripts.lib import after_locks, file_lock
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


class NativeQuestionTests(unittest.TestCase):
    def test_open_question_to_nate_is_working(self) -> None:
        from scripts.lint.memory_test_support import write_config_fixture
        from scripts.production import update_registration
        from scripts.review_links import answer_sources, test_answer_sources as sources

        fixture = sources.AnswerSourceTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        _ = write_config_fixture(fixture.root / "config/the_list.conf", "late_working_time=09:00\n")
        for name in ("send", "postmaster", "codex_daemon"):
            _ = write_config_fixture(fixture.root / "config" / f"{name}.conf")
        keeper = sources.KEEPER.id
        members = sources.MEMBERS
        model = list_settings.Model.NEW
        record = fixture.cut_native_question("Choose the runner")
        answer_sources.file_saved_question(record, members)
        legacy, = the_list.records(keeper)
        list_settings.write_model(r.folder(keeper), model)
        preview = the_list.project_question_migration(legacy, model=model)
        the_list.migrate_question_item(keeper, legacy.id, legacy.native_question)
        migrated = r.load(keeper, legacy.id)
        self.assertEqual((preview.state, preview.marks), (migrated.state, migrated.marks))
        self.assertIs(migrated.state, r.ItemState.WORKING)
        answered = fixture.cut_native_question("Choose the runner", answered=True)
        answer_sources.file_saved_question(answered, members)
        self.assertNotIn(r.ItemMark.NEEDS_ME, r.load(keeper, legacy.id).marks)

        notices: list[str] = []

        def save_notice(recipient: staff.StaffRow, text: str, *, once_key: str, accept_deferred: bool = False) -> None:
            if accept_deferred:
                self.assertEqual(once_key, f"list-late:{due.date()}:{recipient.id}")
            notices.append(text)

        for day, closer in enumerate((sources.ASKER, sources.KEEPER)):
            with self.subTest(closer=closer.name):
                record = fixture.cut_native_question(closer.name)
                answer_sources.file_saved_question(record, members)
                key = update_registration.staff_question_source_key(record)
                item, = (row for row in the_list.records(keeper)
                         if row.native_question == r.NativeQuestionItem(r.QuestionItemKind.TO_NATE, key))
                self.assertEqual((item.state, item.marks), (r.ItemState.WORKING, {r.ItemMark.NEEDS_ME}))
                self.assertEqual([entry.source for entry in item.log], [sources.ASKER.id] * 3)
                self.assertIs(r.shown_step(item), r.NoStep.ABSENT)
                self.assertEqual(the_list.late_reason(item, START), "")
                with self.assertRaisesRegex(r.ListError, "You cannot set a question's state directly"):
                    _ = the_list.start_item(keeper, item.id, {}, source=closer.name)
                if closer is sources.KEEPER:
                    self.assertEqual(item.producer, closer.id)
                due = sources.START.replace(hour=23) + timedelta(days=day)
                notices.clear()
                with patch.object(the_list, "_send_assignment_notice", save_notice):
                    the_list.remind_late_producers(r.item_store(keeper), members, due)
                    messages = "\n".join(notices)
                    self.assertIn(f"{legacy.id} {legacy.title}", messages)
                    self.assertNotIn(f"{item.id} {item.title}", messages)
                    closed = the_list.close(keeper, item.id, "The runner is ready.", source=closer.name,
                                            assigned_to=the_list.ListCloseCaller(closer, True))
                self.assertIs(closed.state, r.ItemState.CLOSED)
                withdrawal = update_registration.list_question_withdrawal(update_registration.read_question_record(record.path))
                assert isinstance(withdrawal, update_registration.ListQuestionWithdrawal)
                self.assertIs(withdrawal.list_state, update_registration.WithdrawalListState.NEW)
                opened = the_list.reopen(keeper, item.id, source=closer.name)
                self.assertIs(opened.state, r.ItemState.WORKING)
                self.assertTrue(the_list.question_can_ask_followup(opened, frozenset()))

        def file(*exchanges: list_exchange.Exchange) -> r.ListItem:
            with the_list.lock_exchange_source(exchanges[0].source_key) as source:
                destination = the_list.file_exchanges(source, exchanges, "Choose the runner",
                    linked=the_list.NextNumber.AVAILABLE, owner=sources.ASKER.id, members=members)
            return r.load(keeper, f"L{destination.number}")

        key = f"question/{sources.OWNER.id}/refusal.md"
        prompt = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "initial",
            list_exchange.Direction.QUESTION_TO_NATE, "Use this runner?", sources.START, sources.ASKER.id,
            list_exchange.Nate.USER, list_exchange.QuestionWithoutAnswer.CLOSED)
        self.assertIs(file(prompt).state, r.ItemState.CLOSED)
        retry = replace(prompt, exchange_id="refusal:2", answer=list_exchange.QuestionWithoutAnswer.OPEN)
        reopened = file(prompt, retry)
        self.assertEqual((reopened.state, reopened.marks), (r.ItemState.WORKING, {r.ItemMark.NEEDS_ME}))
        self.assertEqual([entry.source for entry in reopened.log[-2:]], [sources.ASKER.id] * 2)
        ask = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "How long?", sources.SECOND_ASK, list_exchange.Nate.USER,
            sources.ASKER.id, list_exchange.QuestionWithoutAnswer.OPEN)
        self.assertTrue(the_list.has_open_followup(file(prompt, retry, ask)))
        reply = replace(ask, answer=list_exchange.ExchangeAnswer("Two minutes.", sources.SECOND_REPLY,
                                                                list_exchange.AnswerRead.UNREAD))
        returned = file(prompt, retry, reply)
        self.assertIs(returned.state, r.ItemState.ANSWERED)
        self.assertNotIn(r.ItemMark.NEEDS_ME, returned.marks)
        read = the_list.mark_read(keeper, returned.id, source=r.PAGE_SOURCE)
        self.assertIs(read.state, r.ItemState.WORKING)

        private = r.UnallocatedQuestions(sources.OWNER.id)
        pending = update_registration.QuestionRecord(private.path("L1"), sources.OWNER.id, sources.ASKER.id,
            {"text": "Select a runner", "question": "Which runner?", "since": sources.FILED,
             "asked_by": sources.ASKER.id, "review_id": "Q1"}, "open")
        public = replace(pending, path=the_list.allocate_question(sources.ASKER.id, members),
                         item={**pending.item, "review_id": "Q2"})
        answer_sources.create_question(public, members)
        answer_sources.create_question(pending, members)
        original = r.load_question_item(pending.path)
        self.assertIs(original.state, r.ItemState.WORKING)
        the_list.allocate_saved_question(pending, members)
        allocated, = (row for row in the_list.records(keeper) if row.native_question == original.native_question)
        offline = staff.StaffSnapshot((replace(sources.ASKER, name="nate via Studio"), sources.OWNER))
        delayed = replace(pending, path=private.path("L2"), item={**pending.item, "review_id": "Q3"})
        answer_sources.create_question(delayed, offline)
        waiting = r.load_question_item(delayed.path)
        self.assertIs(waiting.state, r.ItemState.NEW)
        the_list.allocate_saved_question(delayed, members)
        published, = (row for row in the_list.records(keeper) if row.native_question == waiting.native_question)
        self.assertIs(published.state, r.ItemState.WORKING)
        saved = r.load_question_item(public.path)
        for stage, question in (("public", saved), ("private", original), ("allocated", allocated),
                                ("published", published)):
            with self.subTest(stage=stage):
                self.assertEqual([entry.source for entry in question.log], [sources.ASKER.id] * 3)
        # Restore the private copy as if the link write stopped after the public save.
        conversation = original.conversation
        assert conversation is not None
        notice = list_exchange.Message("read", list_exchange.Nate.USER, "Read", sources.SECOND_REPLY,
            reply_to=conversation.first, action=list_exchange.ConversationAction.MARK_READ)
        with private.locked():
            the_list.save_item(private, replace(original, conversation=conversation.append(notice)))
        _ = update_registration.question_link(pending).write_text(f"{pending.owner}/{pending.path.name}\n")
        the_list.allocate_saved_question(pending, members)
        merged, = (row for row in the_list.records(keeper) if row.native_question == original.native_question)
        assert merged.conversation is not None
        self.assertEqual(merged.conversation.messages[-1], notice)
        self.assertEqual((merged.state, merged.marks), (r.ItemState.WORKING, {r.ItemMark.NEEDS_ME}))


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
        for question_id, reason in ((first.question_id, f"This question on {item.id} is no longer open."),
                                    ("W4", f"{item.id} does not have this question.")):
            with self.assertRaises(the_list.ActionChanged) as error:
                _ = the_list.answer_question(*key, question_id, r.WordsOnly.ANSWER, "Home", "late")
            self.assertEqual(str(error.exception), reason)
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

    def test_edits_during_found_answer(self) -> None:
        from scripts.production import update_registration
        from scripts.review_links import answer_sources

        write = record_store.NumberedRecords.write

        def interrupt(store: record_store.NumberedRecords, key: str, fields: Mapping[str, str], body: str) -> None:
            if store.folder() == self.store.folder() and key != item.id:
                raise OSError("Interrupted write")
            write(store, key, fields, body)

        for route in ("sequence-add", "sequence-unlink", "late-close", "locked-close",
                      "linked-close", "linked-queue", "linked-open"):
            with self.subTest(route=route):
                prompt = answer_sources.Exchange(list_exchange.Source.STAFF_QUESTION, f"question/{KEEPER}/{uuid4().hex}.md",
                    "initial", list_exchange.Direction.QUESTION_TO_NATE, "Use this runner?", START, RUNNER.id,
                    list_exchange.Nate.USER, list_exchange.QuestionWithoutAnswer.OPEN, ())
                if route.startswith("linked-"):
                    with the_list.lock_exchange_source(prompt.source_key) as source:
                        destination = the_list.file_exchanges(source, (prompt,), prompt.question,
                            linked=the_list.NextNumber.AVAILABLE, owner=RUNNER.id, members=staff.snapshot())
                    item = r.load(KEEPER, f"L{destination.number}")
                else:
                    item = self.fixture.add()
                key = KEEPER, item.id
                peer = self.fixture.add("Peer") if route.startswith("sequence-") else None
                if peer is not None and route == "sequence-unlink":
                    words = json.dumps([peer.number, "related", [item.number]])
                    _ = the_list.save_sequence_add(*key, r.PageRequest("link", "sequence-add", words))
                q = the_list.found_work(*key, RUNNER, WORK, request="ask")
                before = set(self.store.folder().glob("L*.md"))
                choice = (r.FoundWorkAnswer.QUEUE if route in ("sequence-unlink", "locked-close", "linked-queue")
                          else r.FoundWorkAnswer.START)
                with (patch.object(record_store.NumberedRecords, "write", interrupt),
                      self.assertRaisesRegex(OSError, "Interrupted write")):
                    _ = the_list.answer_question(*key, q.question_id, choice, "Use Studio.", "original")
                claim = self.store.folder() / f".found-work-{item.id}-{q.question_id}"
                pending = claim.read_bytes()
                if peer is not None:
                    if route == "sequence-add":
                        words = json.dumps([peer.number, "related", [item.number]])
                        _ = the_list.save_sequence_add(*key, r.PageRequest("add", route, words))
                    else:
                        links, _ = the_list.folder_sequence_links(KEEPER)
                        words = json.dumps([peer.number, [link.fields() for link in links.group(item.number)]])
                        _ = the_list.save_sequence_unlink(*key, r.PageRequest("unlink", "sequence-unlink", words))
                    self.assertEqual(claim.read_bytes(), pending)
                    the_list.recover_found_answers()
                    self.assertEqual(r.load(*key).related_to, (peer.number,) if route == "sequence-add" else ())
                elif route in ("late-close", "locked-close"):
                    staged = claim.rename(claim.with_suffix(".pending"))
                    read = Path.read_text

                    def publish(path: Path, encoding: str | None = None, errors: str | None = None,
                                newline: str | None = None) -> str:
                        try:
                            if path == claim and not staged.exists():
                                self.assertFalse(after_locks.scope_open())
                            return read(path, encoding, errors, newline=newline)
                        finally:
                            if path == claim and staged.exists():
                                _ = staged.rename(claim)

                    if route == "locked-close":
                        original = self.store.path(item.id).read_bytes()
                        outstanding = update_registration.outstanding_path_for_owner(KEEPER)
                        with (update_registration.outstanding_lock(outstanding), patch.object(Path, "read_text", publish),
                              self.assertRaises(the_list.FoundClaimConflict)):
                            _ = the_list.close(*key, "Done.", source="nate")
                        self.assertEqual(self.store.path(item.id).read_bytes(), original)
                        self.assertEqual(claim.read_bytes(), pending)
                        self.assertEqual(set(self.store.folder().glob("L*.md")), before)
                    with patch.object(Path, "read_text", publish):
                        self.assertIs(the_list.close(*key, "Done.", source="nate").state, r.ItemState.CLOSED)
                else:
                    target = r.ScannedListRow(KEEPER, item).destination
                    if route == "linked-open":
                        followup = replace(prompt, exchange_id="followup:1", question="Which runner?",
                                           direction=list_exchange.Direction.ANSWER_TO_NATE,
                                           asker=list_exchange.Nate.USER, answerer=RUNNER.id)
                        plan = answer_sources.FilingPlan((prompt, followup), (target,), True)
                        with patch.object(record_store.NumberedRecords, "write", interrupt):
                            _ = answer_sources.file_source(plan, staff.snapshot(), lambda: plan.exchanges)
                        saved = r.load(*key)
                        self.assertIn(list_exchange.FiledExchange.from_exchange(followup), saved.filed_exchanges)
                        self.assertEqual(claim.read_bytes(), pending)
                        the_list.recover_found_answers()
                    else:
                        closed = replace(prompt, answer=list_exchange.QuestionWithoutAnswer.CLOSED)
                        plan = answer_sources.FilingPlan((closed,), (target,), True)
                        recover = the_list.recover_item_answers
                        before_locks = file_lock.held_fds_value()
                        reservation = the_list.exchange_reservation(prompt.source_key)
                        expected = (list_exchange.FiledExchange.from_exchange(closed),)

                        recovered: list[str] = []

                        def check_locks(row: r.ScannedListRow) -> None:
                            recovered.append(row.item.id)
                            self.assertFalse(after_locks.scope_open())
                            self.assertEqual(file_lock.held_fds_value(), before_locks)
                            self.assertFalse(record_store.holds_list_lock())
                            self.assertEqual(the_list.pending_exchanges(prompt.source_key), expected)
                            recover(row)

                        with patch.object(the_list, "recover_item_answers", check_locks):
                            filed = answer_sources.file_source(plan, staff.snapshot(), lambda: plan.exchanges)
                        self.assertIs(r.load(*key).state, r.ItemState.CLOSED)
                        self.assertEqual(recovered, [item.id])
                        self.assertEqual(filed, target)
                        self.assertEqual(the_list.exchange_reservation(prompt.source_key), reservation)
                        self.assertEqual(r.load(*key).filed_exchanges, expected)
                        self.assertEqual(the_list.confirmed_exchanges(prompt.source_key, target, expected), frozenset(expected))
                        self.assertEqual(the_list.pending_exchanges(prompt.source_key), ())
                child, = set(self.store.folder().glob("L*.md")) - before
                answer = r.load(*key).agent_questions[0].status
                assert isinstance(answer, r.AgentQuestionAnswer)
                number = cast(dict[str, int], json.loads(pending))["number"]
                self.assertEqual((answer.answer, answer.words, answer.number), (choice, "Use Studio.", number))
                self.assertEqual(child.stem, f"L{number}")
                self.assertEqual(r.load(KEEPER, child.stem).related_to, (item.number,))

    def test_interrupted_answer(self) -> None:
        from scripts.production import update_registration
        from scripts.review_links import answer_sources, list_page

        write = record_store.NumberedRecords.write
        choices = (r.FoundWorkAnswer.START, r.FoundWorkAnswer.QUEUE)
        registrations = ("registered-answer", "registered-close")
        routes = ("closing-reply", *registrations, "owner", "withdraw", "close", "same", "different", "restart", "locked-message")
        for choice, child_saved, route in product(choices, (False, True), routes):
            with self.subTest(choice=choice, child_saved=child_saved, route=route):
                if route in registrations or route == "closing-reply":
                    members = staff.snapshot()
                    path = the_list.allocate_question(RUNNER.id, members)
                    fields = update_registration.OutstandingItem(
                        since=START.strftime("%Y-%m-%dT%H:%M"), text="Choose a switch",
                        asked_by=RUNNER.id, question="Which switch?")
                    record = update_registration.QuestionRecord(path, KEEPER, RUNNER.id, fields, "open")
                    answer_sources.create_question(record, members)
                    identity = path.stem
                    self.assertIs(r.load(KEEPER, identity).state, r.ItemState.WORKING)
                    if route == "closing-reply":
                        the_list.save_question_registration(replace(
                            record, status="closed", closing_action="answer", answer_words="Use the blue switch."))
                        _ = the_list.reopen(KEEPER, identity, source="nate")
                        _ = the_list.save_message(
                            KEEPER, identity, sender=list_exchange.Nate.USER, action=list_exchange.ConversationAction.ASK,
                            words="Did it work?", request="followup", recipient=RUNNER.id)
                else:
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
                if route in registrations:
                    registered = update_registration.read_question_record(self.store.path(identity))
                    outstanding = update_registration.outstanding_path_for_owner(registered.owner)
                    closing = replace(registered, status="closed", closing_action="answer",
                                      answer_words="Use the blue switch." if route == "registered-answer" else "")
                    original = registered.path.read_bytes()
                    pending = claim.read_bytes()
                    with (file_lock.wait_limit(1), update_registration.outstanding_lock(outstanding),
                          self.assertRaisesRegex(r.ListError, "Retry the change after the saved answer")):
                        the_list.save_question_registration(closing)
                    self.assertEqual(registered.path.read_bytes(), original)
                    self.assertEqual(claim.read_bytes(), pending)
                    the_list.recover_found_answers()
                    with file_lock.wait_limit(1), update_registration.outstanding_lock(outstanding):
                        the_list.save_question_registration(closing)
                    self.assertIs(r.load(*key).state, r.ItemState.CLOSED)
                elif route == "closing-reply":
                    original = self.store.path(identity).read_bytes()
                    pending = claim.read_bytes()
                    question, = the_list.ListQuestionStore(KEEPER).questions(identity)
                    reply = ("answer", identity, "--question", question.question_id, "--text", "It worked.")
                    with file_lock.wait_limit(1):
                        code, _, error = self.fixture.command(*reply)
                    self.assertEqual(code, 1)
                    self.assertIn("Retry the change after the saved answer", error)
                    self.assertEqual(self.store.path(identity).read_bytes(), original)
                    self.assertEqual(claim.read_bytes(), pending)
                    the_list.recover_found_answers()
                    with file_lock.wait_limit(1):
                        self.assertEqual(self.fixture.command(*reply), (0, f"answered {identity}\n", ""))
                    self.assertIs(r.load(*key).state, r.ItemState.CLOSED)
                elif route == "owner":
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
                elif route == "locked-message":
                    pending = claim.read_bytes()
                    with file_lock.wait_limit(1), the_list.locked_store(KEEPER) as locked:
                        saved_message = the_list.save_message(
                            *key, sender=list_exchange.Nate.USER, action=list_exchange.ConversationAction.ASK,
                            words="Which link?", request="link", recipient=RUNNER.id, locked_store=locked)
                    assert saved_message is not None
                    current = r.load(*key)
                    assert current.conversation is not None
                    self.assertIn(saved_message.message, current.conversation.messages)
                    self.assertEqual(current.agent_questions, (q,))
                    self.assertEqual(claim.read_bytes(), pending)
                    the_list.recover_found_answers()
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
                        self.assertEqual(refusal_text, f"This question on {identity} is no longer open. See {child.id}.")
                    else:
                        self.assertEqual(refusal_text, f"This question already has an answer. See {child.id}.")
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

    def test_turn_into_reads_the_answer_of_an_old_closed_question(self) -> None:
        """List 6340: an old question has a filed answer but no native question record."""
        for source, key in ((list_exchange.Source.SCOPED_REPLY, "submission/question/old"),
                            (list_exchange.Source.PICTURE, "image/old")):
            with self.subTest(source=source):
                exchange = list_exchange.FiledExchange.from_exchange(list_exchange.Exchange(source, key, "followup:1",
                    list_exchange.Direction.ANSWER_TO_NATE, "When does the button change?", START,
                    list_exchange.Nate.USER, RUNNER.id,
                    list_exchange.ExchangeAnswer("It changes today.", START, list_exchange.AnswerRead.READ)))
                old = replace(self.fixture.add(), item_type=r.ItemType.QUESTION, state=r.ItemState.CLOSED, closed=START,
                              closing_words="Same request as item 156.", filed_exchanges=(exchange,))
                with self.store.locked():
                    the_list.save_item(self.store, old)
                saved = r.load(KEEPER, old.id)
                self.assertIs(saved.native_question, r.NoQuestionItem.ORDINARY)
                self.assertIsNone(saved.conversation)
                self.assertEqual(the_list.turn_targets(saved), (r.ItemType.BUG, r.ItemType.ENHANCEMENT,
                    r.ItemType.INVESTIGATION, r.ItemType.PROPOSAL, r.ItemType.TASK, r.ItemType.PLAN))
                waiting = replace(exchange, answer=list_exchange.QuestionWithoutAnswer.OPEN)
                self.assertEqual(the_list.turn_targets(replace(saved, filed_exchanges=(waiting,))), ())
                request = uuid4().hex
                task = the_list.turn_into(KEEPER, old.id, r.ItemType.TASK, request,
                                          assignment=the_list.TaskAssignment(BOB.id, request))
                self.assertEqual((task.number, task.item_type, task.state, task.owner),
                                 (old.number, r.ItemType.TASK, r.ItemState.WORKING, BOB.id))
                notice = the_list.feedback_requests(task)[request]
                self.assertIn("Nate's words:\nWhen does the button change?", notice.words)
                self.assertIn(f"{RUNNER.name}'s words:\nIt changes today.", notice.words)
