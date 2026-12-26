"""Check the move of change rows into a temporary List."""
from __future__ import annotations

import io
import json
import os
from contextlib import redirect_stderr
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.agents.remote import local_machine
from scripts.message import session_send
from scripts.production import change_move as move, change_review, change_routing, item_changes, list_exchange as exchange
from scripts.production import list_records as r, list_settings, new_item_answer, new_records, record_store, staff, the_list
from scripts.production.list_records import ItemState, ItemType, ListItem, ListReport, ReportKind
from scripts.review_links import change_page, console, list_page, review_events, staff_names
from scripts.review_links.list_page_test_support import MORTY, NOW, OWNER, ListPageFixture
from scripts.review_links.validation_log import ValidationLogStart


KEY = "sdlc/C1"
MERGED = "2026-11-12 · abcdef12"
PICTURE = "0123456789abcdef01234567"
REQUEST = "3456789abcdef0123456789a"
SLOT = "abcdef0123456789abcdef01"
ASKED = datetime.fromisoformat("2026-11-13T12:01:00+07:00")
ANSWERED = ASKED + timedelta(minutes=8)
MOMENT = NOW + timedelta(days=1)
QUESTION = "Which switch?"
ANSWER = "Use the blue switch."
ASK = review_events.ReviewLog(ASKED, "nate", "question: " + QUESTION, SLOT)
REPLY = review_events.ReviewLog(ANSWERED, OWNER.name, "Answer: " + ANSWER, "answer:" + SLOT)
FIELDS = ("#", "Change", "Merged", "On the Mac build", "How to check", "Production", "Urgency",
          "Producer", "Image", "Review log", "Item", "Add request", "Kind")
REVIEWED = (*FIELDS, "Verdict", "Date", "Saved blank fields")


def row(identity: str, item: ListItem, *, words: str = "The switch works.", check: str = "Press the switch.",
        verdict: str = "", events: tuple[review_events.ReviewLog, ...] = ()) -> dict[str, str]:
    values = {"#": identity, "Change": words, "How to check": check, "Item": item.id, "Merged": MERGED}
    if verdict:
        values.update({"Verdict": verdict, "Date": "2026-11-14"})
    if events:
        values["Review log"] = review_events.encode(events)
    return values


def table(*rows: dict[str, str]) -> str:
    lines: list[str] = []
    for section, columns in (("To review", FIELDS), ("Reviewed", REVIEWED)):
        lines.extend([f"## {section}", "", "| " + " | ".join(columns) + " |", "| --- " * len(columns) + "|"])
        for values in rows:
            if ("Verdict" in values) == (section == "Reviewed"):
                lines.append("| " + " | ".join(values.get(name, "") for name in columns) + " |")
        lines.append("")
    return "\n".join(lines)


def unchanged_headers(path: Path) -> list[bytes]:
    header = path.read_bytes().split(b"---\n", 2)[1]
    moved = {b"report", b"reviews", b"record_details", b"filed_exchanges", b"conversation"}
    return [line for line in header.splitlines(keepends=True) if line.partition(b":")[0] not in moved]


class ChangeMoveTests(ListPageFixture):
    path: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}))
        self.path = self.root / "change-reviews/change-review - sdlc.md"
        self.path.parent.mkdir(exist_ok=True)

    def delivery(self, **slots: object) -> Path:
        path = change_routing.delivery_path(self.root / "reviews", self.path, "C1")
        _ = path.write_text(json.dumps(slots))
        return path

    def history(self, item: ListItem, key: str = KEY) -> move.ChangeHistory:
        return move.read(key, self.path, item, staff.snapshot())

    def save(self, item: ListItem, history: move.ChangeHistory) -> ListItem:
        pending = move.missing(item, history)
        assert isinstance(pending, move.ChangeHistory)
        move.save(MORTY.id, item.id, pending, MOMENT)
        return r.load(MORTY.id, item.id)

    def test_row_identity_and_digest(self) -> None:
        item = self.add("Check the switch")
        path = self.path.with_name("change-review - hana.md")
        text = table(row("A1", item), row("D4", item, verdict="works"), row("C7", item, verdict="withdrawn"))
        _ = path.write_bytes(text.replace("\n", "\r\n").encode())
        _ = path.with_suffix(".md.backup-1").write_text(text)
        self.assertCountEqual(move.records(), [("hana/A1", path, True), ("hana/D4", path, False),
                                               ("hana/C7", path, False)])
        line = next(line for line in text.splitlines() if line.startswith("| A1 |"))
        digest = sha256(line.encode()).hexdigest()
        self.assertEqual(move.digest("hana/A1", path), digest)
        _ = path.write_text(text.replace("works | 2026-11-14", "failed | 2026-11-14"))
        self.assertEqual(move.digest("hana/A1", path), digest)
        _ = path.write_text(text.replace("The switch works.", "The switch works twice.", 1))
        self.assertNotEqual(move.digest("hana/A1", path), digest)

    def test_full_row_and_independent_check(self) -> None:
        item = self.add("Check the switch", marks=frozenset({r.ItemMark.PAUSED}))
        store = r.item_store(MORTY.id)
        fields, body = store.read(item.id)
        # Keep an older header and the original spacing of the first log entry.
        fields["old_field"] = "old value"
        fields["proofs"] = json.dumps([{"id": "proof-1", "time": ASKED.isoformat(), "source": OWNER.name,
                                       "words": "Both settings work.", "link": "https://example.org/proof"}])
        body = body.replace('- {"time":', '- { "time":', 1)
        store.write(item.id, fields, body)
        headers = unchanged_headers(store.path(item.id))
        item = r.load(MORTY.id, item.id)
        values = row("C1", item, verdict="works", events=(ASK, REPLY))
        values.update({"On the Mac build": "not yet", "Production": "Studio", "Urgency": "first",
                       "Producer": MORTY.name, "Image": PICTURE, "Add request": REQUEST,
                       "Kind": "Read only", "Saved blank fields": "Urgency"})
        _ = self.path.write_text(table(values))
        attempt = {"attempt": "check-1", "feedback": "Try both settings.", "state": "sent",
                   "recipients": [OWNER.id]}
        delivery = self.delivery(validation=attempt, waiting_why="Check the settings.", handed_at=ASKED.isoformat(),
                                 completed_validation="check-0", answered_at=ANSWERED.isoformat(), answered_by=OWNER.id,
                                 question={"question_id": SLOT, "text": QUESTION, "answer": ANSWER})
        sources = [self.path, delivery]
        before = [path.read_bytes() for path in sources]
        history = self.history(item)
        saved = self.save(item, history)
        self.assertEqual([path.read_bytes() for path in sources], before)
        self.assertEqual(saved.proofs, item.proofs)
        self.assertEqual(saved.report, ListReport(ReportKind.CHANGE, KEY, values["Change"], REQUEST))
        self.assertIn(KEY, saved.reviews)
        details = cast(new_records.ChangeDetails, saved.record_details[KEY])
        for name, value in (("merge", "abcdef12"), ("merged", MERGED), ("mac_build", "not yet"),
                            ("check", values["How to check"]), ("production", "Studio"), ("urgency", "first"),
                            ("producer", MORTY.name), ("image", PICTURE), ("request", REQUEST),
                            ("listing", self.path.name), ("kind", "Read only")):
            self.assertEqual(details.get(name), value, name)
        self.assertEqual(details.get("verdict"), {"words": "works", "date": "2026-11-14"})
        self.assertEqual(details.get("saved_blank_fields"), "Urgency")
        self.assertEqual(details["live"], "2026-11-12")
        self.assertNotIn("live_at", details)
        self.assertTrue(details["from_record"])
        validation = details.get("validation")
        assert validation is not None
        for name, value in {**attempt, "waiting_why": "Check the settings.", "handed_at": ASKED.isoformat(),
                            "completed_validation": "check-0"}.items():
            self.assertEqual(validation.get(name), value, name)
        self.assertEqual(unchanged_headers(store.path(item.id)), headers)
        _, new_body = store.read(item.id)
        self.assertTrue(new_body.startswith(body.rstrip("\n") + "\n"))
        self.assertEqual(saved.log[:len(item.log)], item.log)
        for event, entry in zip((ASK, REPLY), saved.log[len(item.log):], strict=True):
            self.assertEqual((entry.time.isoformat(), entry.source, entry.what),
                             (event.time.isoformat(), event.who, event.words))
            self.assertEqual(dict(entry.extra_keys), {"change": KEY, "request": event.feedback_request_id})
        conversation = saved.conversation
        assert conversation is not None
        prompt, reply = conversation.messages
        self.assertEqual((prompt.sender, prompt.words, prompt.time), (exchange.Nate.USER, QUESTION, ASKED))
        self.assertEqual((reply.sender, reply.words, reply.time, reply.reply_to), (OWNER.id, ANSWER, ANSWERED, prompt.id))
        pair, = saved.filed_exchanges
        self.assertEqual((pair.source_key, pair.exchange_id, pair.direction),
                         (KEY, "question:" + SLOT, exchange.Direction.ANSWER_TO_NATE))
        assert isinstance(pair.binding, exchange.ExchangeBinding)
        self.assertEqual(pair.binding.slot_id, SLOT)
        self.assertIs(move.missing(saved, history), move.HistoryPresent.MATCH)
        members = staff.snapshot()
        move.verify(KEY, self.path, saved, item, members)
        move.verify_item(saved, item, {KEY}, False)
        assert isinstance(saved.report, ListReport)
        other = "sdlc/C9"
        for name, value in (("earlier_verdicts", [{"words": "Failed", "date": "2026-11-12"}]),
                            ("earlier_validations", [{"attempt": "prior"}]), ("routing_producer", OWNER.id)):
            with self.subTest(field=name):
                changed = replace(saved, record_details={KEY: {**details, name: value}})
                with self.assertRaisesRegex(r.ListError, "unexpected detail fields"):
                    move.verify(KEY, self.path, changed, item, members)
                move.verify(KEY, self.path, changed, replace(item, record_details={KEY: {name: value}}), members)
        for fault, changed in (
            ("link", replace(saved, reviews=(*saved.reviews, other))),
            ("report", replace(saved, later_reports=(replace(saved.report, evidence_key=other),))),
            ("details", replace(saved, record_details={**saved.record_details, other: details})),
            ("exchange", replace(saved, filed_exchanges=(pair, replace(pair, source_key=other)))),
            ("message", replace(saved, conversation=replace(conversation, messages=(prompt, reply, replace(prompt, id=other))))),
        ):
            with self.subTest(fault=fault), self.assertRaises(r.ListError):
                move.verify_item(changed, item, {KEY}, False)
        for fault, changed in (
            ("report", replace(saved, report=replace(saved.report, words="Other words"))),
            ("check", replace(saved, record_details={KEY: {**details, "check": "Other steps"}})),
            ("event", replace(saved, log=saved.log[:-1])),
            ("message", replace(saved, conversation=replace(conversation, messages=(prompt, replace(reply, words="No."))))),
            ("verdict", replace(saved, record_details={KEY: {**details, "verdict": {"words": "failed", "date": "2026-11-14"}}})),
            ("picture", replace(saved, record_details={KEY: {**details, "image": "ffeeddccbbaa"}})),
            ("lost prompt", replace(saved, filed_exchanges=(), conversation=None)),
            ("original", replace(saved, proofs=())),
        ):
            with self.subTest(fault=fault), self.assertRaises(r.ListError):
                move.verify(KEY, self.path, changed, item, members)

    def test_validation_evidence_on_the_item(self) -> None:
        for case, slot in (("item only", {}), ("more evidence", {"attempt": "one"}), ("conflict", {"state": "pending"})):
            with self.subTest(case=case):
                item = self.add("Check saved validation")
                item = replace(item, record_details={KEY: {"validation": {"state": "sent"}}})
                _ = self.path.write_text(table(row("C1", item)))
                _ = self.delivery(validation=slot)
                history = self.history(item)
                if case == "conflict":
                    with self.assertRaises(r.ListError):
                        _ = move.missing(item, history)
                    continue
                saved = move.apply(item, history, MOMENT)
                self.assertEqual(saved.record_details[KEY].get("validation"), {"state": "sent", **slot})
                move.verify(KEY, self.path, saved, item, staff.snapshot())
                with self.assertRaises(r.ListError):
                    move.verify(KEY, self.path, replace(saved, record_details={
                        KEY: {**saved.record_details[KEY], "validation": slot}}), item, staff.snapshot())

        words = "works (validated by the showrunner: on main, a cloud row stays in Queued)"
        completed = "5373d860ff3a990f544e584e212d37ca5fcd7f626508f0add8e6c3660aea1b01"
        for case, later in (("completed", ()), ("withdrawn", (review_events.ReviewLog(ANSWERED, "nate", "Withdrawn: old"),)),
                            ("replaced", (review_events.ReviewLog(ANSWERED, "nate", "works", "list-verdict:later"),))):
            with self.subTest(case=case):
                item = self.add("Check the cloud row")
                values = row("C1", item, verdict=words, events=later)
                values["Date"] = "2026-12-03"
                _ = self.path.write_text(table(values))
                prior = {"completed_validation": completed, "waiting_why": "Check the queue.", "handed_at": ASKED.isoformat()}
                _ = self.delivery(validation=None, **prior)
                saved = self.save(item, self.history(item))
                expected = {**prior, "attempt": completed, "result": words} if not later else prior
                self.assertEqual(saved.record_details[KEY].get("validation"), expected)
                move.verify(KEY, self.path, saved, item, staff.snapshot())
                if not later:
                    with self.assertRaisesRegex(r.ListError, "wrong validation"):
                        move.verify(KEY, self.path, replace(saved, record_details={
                            KEY: {**saved.record_details[KEY], "validation": prior}}), item, staff.snapshot())

    def test_shared_item_resumes_after_the_first_change(self) -> None:
        item = self.add("Check two switches", number=2014)
        validation = ListReport(ReportKind.VALIDATION, KEY, "Check both settings.", validation_log=ValidationLogStart(3))
        store = r.item_store(MORTY.id)
        with store.locked():
            the_list.save_item(store, replace(item, report=validation,
                                             record_details={KEY: {"verdict": {"words": "works", "date": "2026-11-15"}}}))
        original = r.load(MORTY.id, item.id)
        event = review_events.ReviewLog(ASKED, "nate", "Read the page.")
        first = row("C1", item, words="First switch", check="Check blue.", events=(event,))
        second = row("C2", item, words="Second switch", check="Check red.", events=(event,))
        _ = self.path.write_text(table(first, second))
        one = self.history(original)
        both = move.join(one, self.history(original, "sdlc/C2"))
        expected = move.apply(original, both, MOMENT)
        _ = self.save(original, one)
        with patch.object(record_store.NumberedRecords, "write", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            move.save(MORTY.id, item.id, both, MOMENT)
        partial = r.load(MORTY.id, item.id)
        saved = self.save(partial, both)
        self.assertEqual(saved, expected)
        move.verify_item(saved, original, {KEY, "sdlc/C2"}, False)
        self.assertEqual(saved.record_details[KEY].get("verdict"), {"words": "works", "date": "2026-11-15"})
        self.assertEqual(r.item_reports(saved), (validation, ListReport(ReportKind.CHANGE, KEY, "First switch"),
                                                 ListReport(ReportKind.CHANGE, "sdlc/C2", "Second switch")))
        entries = saved.log[len(original.log):]
        self.assertEqual([(dict(entry.extra_keys)["change"], entry.what) for entry in entries],
                         [(KEY, event.words), ("sdlc/C2", event.words)])
        for key, words in ((KEY, "Check blue."), ("sdlc/C2", "Check red.")):
            self.assertEqual(saved.record_details[key].get("check"), words)
            move.verify(key, self.path, saved, original, staff.snapshot(), grouped=True)
        self.assertIs(move.missing(saved, both), move.HistoryPresent.MATCH)

    def test_filed_reply_and_conflicting_words(self) -> None:
        binding = exchange.ExchangeBinding(exchange.QuestionSlot(SLOT), exchange.ReplyWithoutEvent.SLOT)
        answer = exchange.ExchangeAnswer(ANSWER, ANSWERED, exchange.AnswerRead.READ)
        filed = exchange.FiledExchange(exchange.Source.SCOPED_REPLY, KEY, "question:" + SLOT,
                                       exchange.Direction.ANSWER_TO_NATE, QUESTION, ASKED, exchange.Nate.USER,
                                       OWNER.id, answer, binding=binding)
        for case, words in (("item only", ""), ("both", ANSWER), ("conflict", "Use the red switch.")):
            with self.subTest(case=case):
                item = self.add("Check a reply")
                the_list.save_moved_history(MORTY.id, item.id, the_list.MovedQuestion((filed,)))
                original = r.load(MORTY.id, item.id)
                _ = self.path.write_text(table(row("C1", item, events=(ASK,))))
                slot = {"question_id": SLOT, "text": QUESTION}
                if words:
                    _ = self.delivery(question={**slot, "answer": words}, answered_at=ANSWERED.isoformat(),
                                      answered_by=OWNER.id)
                else:
                    _ = self.delivery(question={**slot, "delivery": None})
                if case == "conflict":
                    path = r.item_store(MORTY.id).path(item.id)
                    before = path.read_bytes()
                    with self.assertRaises(r.ListError):
                        _ = move.missing(original, self.history(original))
                    self.assertEqual(path.read_bytes(), before)
                    continue
                saved = self.save(original, self.history(original))
                self.assertEqual(saved.filed_exchanges, (filed,))
                conversation = saved.conversation
                assert conversation is not None
                self.assertEqual([message.words for message in conversation.messages], [QUESTION, ANSWER])
                move.verify(KEY, self.path, saved, original, staff.snapshot())

    def test_open_feedback_keeps_the_previous_question(self) -> None:
        item = self.add("Check the feedback")
        event = review_events.ReviewLog(ASKED, "nate", "feedback: Show the labels.", SLOT)
        values = row("C1", item, events=(event,))
        values["Merged"] = "2026-11-12 10:05+07:00"
        _ = self.path.write_text(table(values))
        _ = self.delivery(earlier_questions={"earlier": "Which labels?"},
                          question={"kind": "feedback", "question_id": SLOT, "text": "Show the labels.", "delivery": None})
        saved = self.save(item, self.history(item))
        self.assertEqual(saved.record_details[KEY].get("live_at"), values["Merged"])
        self.assertEqual(saved.record_details[KEY].get("merge"), "")
        pairs = {pair.exchange_id: pair for pair in saved.filed_exchanges}
        earlier = pairs["question:earlier"]
        self.assertEqual((earlier.question, earlier.asked_at), ("Which labels?", exchange.TimeNotRecorded.ABSENT))
        active = pairs["question:" + SLOT]
        self.assertEqual((active.question, active.answer), ("Show the labels.", exchange.QuestionWithoutAnswer.OPEN))
        self.assertEqual(dict(saved.log[-1].extra_keys)["request"], SLOT)
        move.verify(KEY, self.path, saved, item, staff.snapshot())
        self.assertEqual(saved.record_details[KEY].get("feedback_ids"), [SLOT])
        self.assertIs(move.missing(saved, self.history(saved)), move.HistoryPresent.MATCH)

        question = {"question_id": SLOT, "text": "Show the labels.", "delivery": None}
        _ = self.delivery(question=question)
        ordinary = move.apply(item, self.history(item), MOMENT)
        self.assertNotIn("feedback_ids", ordinary.record_details[KEY])
        move.verify(KEY, self.path, ordinary, item, staff.snapshot())

        _ = self.path.write_text(table(row("C1", item)))
        _ = self.delivery(question={**question, "kind": "feedback"})
        original = replace(item, record_details={KEY: {"feedback_ids": ["earlier"]}})
        merged = move.apply(original, self.history(original), MOMENT)
        details = merged.record_details[KEY]
        self.assertEqual(details.get("feedback_ids"), ["earlier", SLOT])
        move.verify(KEY, self.path, merged, original, staff.snapshot())
        self.assertIs(move.missing(merged, self.history(merged)), move.HistoryPresent.MATCH)
        for ids in (["earlier"], [SLOT], ["earlier", SLOT, "extra"], ["earlier", SLOT, SLOT]):
            with self.subTest(ids=ids), self.assertRaises(r.ListError):
                changed = replace(merged, record_details={KEY: {**details, "feedback_ids": ids}})
                move.verify(KEY, self.path, changed, original, staff.snapshot())

    def test_change_question_turns(self) -> None:
        closed = exchange.ConversationTurn.CLOSED
        for case, state in (("waiting", ItemState.NEW), ("closed", ItemState.CLOSED),
                            ("answered", ItemState.WORKING), ("existing", ItemState.WORKING)):
            with self.subTest(case=case):
                item = self.add("Check the question", ItemState.WORKING if case == "closed" else state)
                if case == "closed":
                    item = the_list.close(MORTY.id, item.id, "Finished.", source="nate")
                _ = self.path.write_text(table(row("C1", item, events=(ASK,))))
                question = {"question_id": SLOT, "text": QUESTION}
                if case == "answered":
                    question["answer"] = ANSWER
                _ = self.delivery(question=question)
                if case == "existing":
                    prompt = exchange.Message(KEY + "/question:" + SLOT, exchange.Nate.USER, QUESTION, ASKED, source_slot=SLOT)
                    thread = exchange.Conversation(exchange.ConversationOrigin.FROM_NATE, prompt.id, closed, (prompt,))
                    item = replace(item, conversation=thread)
                    self.assertEqual(move.conversation(item, ()), item)
                    store = r.item_store(MORTY.id)
                    with store.locked():
                        the_list.save_item(store, item)
                saved = self.save(item, self.history(item))
                thread = saved.conversation
                assert thread is not None
                prompt = thread.messages[0]
                self.assertIs(saved.state, ItemState.DELIVERED if case == "waiting" else state)
                self.assertEqual(prompt.recipient, None if case == "answered" else item.producer)
                self.assertNotIn(prompt.id, thread.cancelled)
                self.assertEqual(thread.turn, closed if case in ("closed", "answered") else item.producer)
                move.verify(KEY, self.path, saved, item, staff.snapshot())
                if case == "waiting":
                    for wrong in (replace(thread, turn=closed), replace(thread, turn=exchange.ConversationTurn.NATE,
                                  messages=(replace(prompt, recipient=None),))):
                        with self.assertRaises(r.ListError):
                            move.verify(KEY, self.path, replace(saved, conversation=wrong), item, staff.snapshot())
                    pair, = saved.filed_exchanges
                    ended = replace(pair, answer=exchange.QuestionWithoutAnswer.CLOSED)
                    cleared = move.conversation(replace(saved, filed_exchanges=(ended,)), ())
                    assert cleared.conversation is not None
                    self.assertIn(prompt.id, cleared.conversation.cancelled)
                    self.assertIs(cleared.conversation.turn, exchange.ConversationTurn.NATE)
                    replacement = replace(pair, exchange_id="question:next")
                    changed = move.conversation(replace(saved, filed_exchanges=(ended,)), (replacement,))
                    assert changed.conversation is not None
                    self.assertEqual(changed.conversation.cancelled, frozenset({prompt.id}))
                    self.assertEqual(changed.conversation.turn, item.producer)
        self.assertEqual(the_list.due_question_reminders(r.item_store(MORTY.id), MOMENT), [])
        with patch.object(change_page, "deliver") as send, patch.object(change_page, "send_to_staff") as staff_send:
            list_page.recover_pending(self.root / "reviews", send_notice=self.fail)
            send.assert_not_called()
            staff_send.assert_not_called()

    def test_the_answer_command_answers_a_question_on_a_change(self) -> None:
        """List 5816: the List command takes the ID of each waiting question of the item."""
        item = self.add("Check the question", ItemState.WORKING)
        _ = self.path.write_text(table(row("C1", item, events=(ASK,))))
        _ = self.delivery(question={"question_id": SLOT, "text": QUESTION})
        saved = self.save(item, self.history(item))
        arguments = ["answer", saved.id, "--text", ANSWER, "--question"]
        with (patch.dict(os.environ, {"CODEX_THREAD_ID": MORTY.current_session}),
              patch.object(change_page, "main", return_value=0) as answer,
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(the_list.main([*arguments, SLOT]), 0)
            answer.assert_called_once_with(["answer-question", "--item", KEY, "--question", SLOT, "--text", ANSWER])
            self.assertEqual(the_list.main([*arguments, "Q9"]), 1)
            answer.assert_called_once()
        self.assertIn(f"Unknown question. Use --question {SLOT}.", errors.getvalue())
        with (patch.dict(os.environ, {"CODEX_THREAD_ID": MORTY.current_session}),
              patch.object(change_page, "main", return_value=1), redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(the_list.main([*arguments, SLOT]), 1)
        self.assertEqual(errors.getvalue(), new_item_answer.refused_answer(
            ANSWER, (the_list.question_answer_command(MORTY.id, saved.id, SLOT),)) + "\n")

    def test_reopened_question_keeps_the_turn(self) -> None:
        """A question to nate that is open again still waits for him after the move of a change with an old question."""
        item = self.add("Check the question")
        ask = exchange.Message("question:first", item.producer, "Which color?", ASKED)
        reply = exchange.Message("question:first/reply", exchange.Nate.USER, "Blue.", ANSWERED, ask.id,
                                 action=exchange.ConversationAction.REPLY)
        thread = exchange.Conversation(exchange.ConversationOrigin.TO_NATE, ask.id, exchange.ConversationTurn.NATE, (ask, reply))
        store = r.item_store(MORTY.id)
        for turn in (exchange.ConversationTurn.NATE, exchange.ConversationTurn.CLOSED):
            with self.subTest(turn=turn):
                item = replace(item, conversation=replace(thread, turn=turn))
                with store.locked():
                    the_list.save_item(store, item)
                _ = self.path.write_text(table(row("C1", item, events=(ASK, REPLY))))
                _ = self.delivery(question={"question_id": SLOT, "text": QUESTION, "answer": ANSWER})
                saved = self.save(item, self.history(item))
                assert saved.conversation is not None
                self.assertEqual(saved.conversation.turn, turn)
                self.assertEqual(len(saved.conversation.messages), 4)
                move.verify(KEY, self.path, saved, item, staff.snapshot())

    def test_history_keeps_the_marks_of_the_item(self) -> None:
        """The log lines of a change read no update and end no notice of the item. The page shows them by time."""
        read = review_events.ReviewLog(ANSWERED + timedelta(minutes=1), "nate", "Marked read")
        for case in ("waiting words", "sent words", "update"):
            with self.subTest(case=case):
                item = self.add("Check the switch")
                if case == "update":
                    _ = the_list.update(MORTY.id, item.id, {"latest_status": "The switch is blue."}, source=OWNER.id)
                else:
                    _ = the_list.save_feedback(MORTY.id, item.id, r.PageFeedback("tell-1", "Start the work.", recipient=OWNER.id))
                if case == "sent words":
                    the_list.deliver_feedback(MORTY.id, item.id, "tell-1", lambda _, feedback: replace(feedback, state="sent"))
                item = r.load(MORTY.id, item.id)

                def marks(record: ListItem) -> tuple[object, ...]:
                    return (the_list.feedback_notice_time(record), the_list.delivered_tell(record), the_list.unread_update(record),
                            tuple(r.unread_changes(record)), the_list.question_read_updates(record), the_list.unread_delivery(record))

                before = marks(item)
                shown = {"waiting words": before[0] is not r.NoTimestamp.UNSET, "sent words": before[1] is not None,
                         "update": bool(before[3])}
                self.assertTrue(shown[case])
                _ = self.path.write_text(table(row("C1", item, events=(ASK, REPLY, read))))
                saved = self.save(item, self.history(item))
                self.assertGreater(len(saved.log), len(item.log) + 2)
                self.assertEqual(marks(saved), before)
                log = list_page.item_log(list_page.ListRecord(MORTY.id, saved), NOW,
                                         staff_names.StaffNames(staff.snapshot()), frozenset()).markup
                self.assertLess(log.index("Added"), log.index(QUESTION))

    def test_moved_question_keeps_its_orders(self) -> None:
        self.follow_questions("open")

    def test_moved_question_of_a_closed_item_keeps_its_orders(self) -> None:
        self.follow_questions("closed before the move")

    def test_close_of_the_item_keeps_the_orders_of_a_waiting_question(self) -> None:
        self.follow_questions("closed while a question waits")

    def test_close_of_the_item_ends_a_question_with_the_verdict_on_both_routes(self) -> None:
        doc = self.root / "sdlc-production.md"
        _ = doc.write_text(f"# sdlc\n\n{change_review.LIST_HEADER} `{self.path}`\n")
        members = staff.StaffSnapshot((MORTY, replace(OWNER, doc=staff.LiveDoc(local_machine(), doc))))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=members))
        store = r.item_store(MORTY.id)
        later = ASKED + timedelta(days=1)
        shown: list[str] = []
        with patch.dict(os.environ, {"CHANGE_REVIEW_DIR": str(self.path.parent), "REVIEW_LINKS_ROOT": str(self.root / "reviews")}):
            for route in (list_settings.Route.SOURCE, list_settings.Route.MOVED):
                with self.subTest(route=route):
                    list_settings.write_routes(store.folder(), {list_settings.Family.CHANGES: list_settings.Route.SOURCE})
                    item = replace(self.add("Check the close", ItemState.WORKING), reviews=(KEY,))
                    with store.locked():
                        the_list.save_item(store, item)
                    cells = row("C1", item, events=(ASK,)) | {"Producer": str(OWNER.id), "Production": str(OWNER.id)}
                    _ = self.path.write_text(table(cells))
                    _ = self.delivery(question={"question_id": SLOT, "text": QUESTION}, handed_at=ASKED.isoformat())
                    if route is list_settings.Route.MOVED:
                        _ = self.save(item, self.history(item))
                        list_settings.write_routes(store.folder(), {list_settings.Family.CHANGES: route})
                    self.assertEqual(len(the_list.due_change_question_orders(store, members, later)), 1)
                    _ = the_list.close(MORTY.id, item.id, "Finished.", source="nate")
                    self.assertEqual(the_list.due_change_question_orders(store, members, later), [])
                    opened = the_list.reopen(MORTY.id, item.id, source="nate")
                    shown.append(list_page.action_state(MORTY.id, opened)["reply_chip"])
                    self.assertEqual(the_list.due_change_question_orders(store, members, later), [])
        self.assertEqual(shown[0], shown[1])

    def test_close_cancels_the_question_of_an_investigation(self) -> None:
        store = r.item_store(MORTY.id)
        key = f"investigation/{OWNER.id}/261222-1"
        prompt = exchange.Message(key + "/" + SLOT, exchange.Nate.USER, QUESTION, ASKED, recipient=OWNER.id, source_slot=SLOT)
        item = replace(self.add("Find the cause", ItemState.WORKING), report=r.ListReport(r.ReportKind.INVESTIGATION, key, "Find the cause"),
                       record_details={key: {"waiting_why": ""}},
                       conversation=exchange.Conversation(exchange.ConversationOrigin.FROM_NATE, prompt.id, OWNER.id, (prompt,)))
        with store.locked():
            the_list.save_item(store, item)
        self.assertEqual(list(item_changes.open_questions(r.load(MORTY.id, item.id))), [])
        closed = the_list.close(MORTY.id, item.id, "Finished.", source="nate")
        assert closed.conversation is not None
        self.assertEqual(closed.conversation.cancelled, frozenset({prompt.id}))

    def test_moved_question_with_no_time_goes_first_to_the_agent_on_the_page(self) -> None:
        store = r.item_store(MORTY.id)
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((MORTY, OWNER))):
            item = self.add("Check the orders", ItemState.WORKING)
            cells = row("C1", item, events=(ASK,)) | {"Producer": str(OWNER.id), "Production": str(OWNER.id)}
            _ = self.path.write_text(table(cells))
            _ = self.delivery(question={"question_id": SLOT, "text": QUESTION})
            saved = self.save(item, self.history(item))
        list_settings.write_routes(store.folder(), {list_settings.Family.CHANGES: list_settings.Route.MOVED})
        thread = saved.conversation
        assert thread is not None
        prompt = replace(thread.messages[-1], time=exchange.TimeNotRecorded.ABSENT)
        everyone, morty = staff.StaffSnapshot((MORTY, OWNER)), staff.StaffSnapshot((MORTY,))
        # The producer of the item is MORTY. The page names the saved recipient of the question.
        for name, members, recipient, agents in (
                ("producer", everyone, MORTY.id, (MORTY.id, OWNER.id)),
                ("no unit", morty, MORTY.id, (MORTY.id, the_list.NoSecondAgent.RECEIPT_ONLY)),
                ("saved recipient", everyone, OWNER.id, (OWNER.id, the_list.NoSecondAgent.RECEIPT_ONLY)),
                ("recipient not at work", morty, OWNER.id, (MORTY.id, the_list.NoSecondAgent.RECEIPT_ONLY))):
            with self.subTest(name=name):
                asked = replace(prompt, recipient=recipient)
                with store.locked():
                    the_list.save_item(store, replace(r.load(MORTY.id, item.id), conversation=replace(
                        thread, turn=recipient, messages=(*thread.messages[:-1], asked))))
                order, = the_list.due_change_question_orders(store, members, ASKED)
                self.assertEqual((order.first, order.second, order.reminder, order.question.question_id, order.question.asked_at),
                                 (*agents, the_list.QuestionReminder.FIRST, SLOT, ""))

    def follow_questions(self, case: str) -> None:
        """Follow three questions on one change: before the move, until an answer, and until a verdict."""
        doc = self.root / "sdlc-production.md"
        _ = doc.write_text("# sdlc\n")
        members = staff.StaffSnapshot((MORTY, replace(OWNER, doc=staff.LiveDoc(local_machine(), doc))))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=members))
        item = self.add("Check the orders", ItemState.WORKING)
        if case == "closed before the move":
            item = the_list.close(MORTY.id, item.id, "Finished.", source="nate")
        cells = row("C1", item, events=(ASK,)) | {"Producer": str(OWNER.id), "Production": str(OWNER.id)}
        _ = self.path.write_text(table(cells))
        _ = self.delivery(question={"question_id": SLOT, "text": QUESTION}, handed_at=ASKED.isoformat())
        store = r.item_store(MORTY.id)
        sent: list[tuple[staff.StaffId, str]] = []

        def orders(moment: datetime) -> list[tuple[staff.StaffId, str]]:
            sent.clear()
            for minutes in (0, 20, 60):
                with patch.object(the_list, "now", return_value=moment + timedelta(minutes=minutes)):
                    the_list.remind_unanswered_questions(store, members)
            return list(sent)

        def record(target: staff.StaffRow, text: str, *, urgent: bool, once_key: str) -> None:
            self.assertTrue(urgent)
            self.assertIn(f"on change {KEY} (List item {item.number})", text)
            tag = once_key.removeprefix(f"list-question-late:{item.id}-").partition(":")[0].rpartition("-")[0]
            self.assertIn(f"change_page.py answer-question --item {KEY} --question {tag} ", text)
            sent.append((target.id, tag))

        def without_a_verdict(closing: r.ListItem, _: str) -> r.ListItem:
            return closing

        page = change_page.ReviewPage(self.path, doc, ("C1",), "")
        status = change_page.DeliveryStatus(self.root / "reviews")
        with (patch.dict(os.environ, {"CHANGE_REVIEW_DIR": str(self.path.parent), "REVIEW_LINKS_ROOT": str(status.root)}),
              patch.object(the_list, "_send_assignment_notice", side_effect=record)):
            before = orders(ASKED + timedelta(hours=1))
            self.assertEqual(before, [(item.producer or MORTY.id, SLOT), (OWNER.id, SLOT)])
            saved = self.save(item, self.history(item))
            list_settings.write_routes(store.folder(), {list_settings.Family.CHANGES: list_settings.Route.MOVED})
            self.assertEqual([question.question_id for _, question in item_changes.open_questions(saved)], [SLOT])
            _ = the_list.refresh_list_projections()
            rows = the_list.display_projected_list_records(lambda row: row.studio.display, lambda _keeper, full, _row: full)
            shown, = (row for row in rows if row.number == item.number)
            self.assertTrue(shown.display_only)
            for found in (shown, r.load(MORTY.id, item.id)):
                self.assertEqual(the_list.question_late(found, MORTY.id), case != "closed before the move")
            self.assertEqual(orders(ASKED + timedelta(days=1)), [])
            # A change with no item in its table has receipts with the change key.
            receipts = store.folder() / ".question-reminders"
            earlier = [path.rename(path.with_name(path.name.replace(item.id, "sdlc-C1"))) for path in receipts.iterdir()]
            self.assertEqual(orders(ASKED + timedelta(days=1)), [])
            self.assertEqual((len(earlier), len(list(receipts.iterdir()))), (2, 4))
            for end in ("answer", "verdict"):
                with self.subTest(end=end):
                    if end == "answer":
                        _ = status.save_question_answer(page, "C1", SLOT, ANSWER)
                    asked = status.ask(page, "C1", f"Which {end} is next?")
                    assert isinstance(asked, change_page.QuestionDelivery)
                    if case == "closed while a question waits" and end == "answer":
                        # The close gives the change its verdict. Here the change has none, as after a link to a Closed item.
                        with patch.object(change_review, "with_close_verdicts", side_effect=without_a_verdict):
                            _ = the_list.close(MORTY.id, item.id, "Finished.", source="nate")
                    current = r.load(MORTY.id, item.id)
                    assert current.conversation is not None
                    closed = case != "open"
                    self.assertEqual((current.state is ItemState.CLOSED,
                                      current.conversation.turn is exchange.ConversationTurn.CLOSED), (closed, closed))
                    later = datetime.now(ASKED.tzinfo) + timedelta(hours=1)
                    due = the_list.due_change_question_orders(store, members, later)
                    self.assertEqual([order.question.question_id for order in due], [asked.question_id])
                    if end == "answer":
                        self.assertEqual(orders(later), [(target, asked.question_id) for target, _ in before])
                        _ = status.save_question_answer(page, "C1", asked.question_id, ANSWER)
                    else:
                        _ = change_review.record_verdict(self.path, "C1", "works", MOMENT.date(), page.production)
                    self.assertEqual(the_list.due_change_question_orders(store, members, later), [])

    def test_question_of_a_change_with_a_verdict_does_not_wait(self) -> None:
        def marks(item: r.ListItem) -> tuple[str, str]:
            state = list_page.action_state(MORTY.id, item)
            return state["reply_chip"], state["reply_pill"]

        for case, verdict, kind in (("verdict", "works", ""), ("feedback", "not works: " + QUESTION, "feedback"),
                                    ("withdrawn", change_review.WITHDRAWN, "")):
            with self.subTest(case=case):
                item = self.add("Check a finished change", ItemState.NEW)
                ask = replace(ASK, words=(kind or "question") + ": " + QUESTION)
                _ = self.path.write_text(table(row("C1", item, verdict=verdict, events=(ask,))))
                question = {"question_id": SLOT, "text": QUESTION}
                _ = self.delivery(question={**question, "kind": kind} if kind else question)
                saved = self.save(item, self.history(item))
                pair, = saved.filed_exchanges
                self.assertEqual((pair.question, pair.answer), (QUESTION, exchange.QuestionWithoutAnswer.CLOSED))
                thread = saved.conversation
                assert thread is not None
                prompt, = thread.messages
                self.assertEqual((prompt.words, prompt.recipient, thread.turn),
                                 (QUESTION, None, exchange.ConversationTurn.CLOSED))
                self.assertEqual(marks(saved), marks(item))
                move.verify(KEY, self.path, saved, item, staff.snapshot())
                self.assertIs(move.missing(saved, self.history(saved)), move.HistoryPresent.MATCH)
                opened = replace(saved, filed_exchanges=(replace(pair, answer=exchange.QuestionWithoutAnswer.OPEN),))
                with self.assertRaises(r.ListError):
                    move.verify(KEY, self.path, opened, item, staff.snapshot())

    def test_answer_of_a_change_with_a_verdict_keeps_its_mark(self) -> None:
        # The table names the item only for some changes. The page shows an unread answer only for those changes.
        def chip(item: r.ListItem) -> str:
            return list_page.action_state(MORTY.id, item)["reply_chip"]

        folder = r.item_store(MORTY.id).folder()
        environment = {"CHANGE_REVIEW_DIR": str(self.path.parent), "REVIEW_LINKS_ROOT": str(self.root / "reviews")}
        self.enterContext(patch.dict(os.environ, environment))
        for named in (True, False):
            with self.subTest(named=named):
                list_settings.write_routes(folder, {list_settings.Family.CHANGES: list_settings.Route.SOURCE})
                item = replace(self.add("Check a finished change", ItemState.NEW), reviews=(KEY,))
                the_list.save_item(r.item_store(MORTY.id), item)
                values = row("C1", item, verdict="works", events=(ASK, REPLY))
                if not named:
                    values["Item"] = ""
                _ = self.path.write_text(table(values))
                _ = self.delivery(question={"question_id": SLOT, "text": QUESTION, "answer": ANSWER})
                before = chip(item)
                self.assertEqual(before == "answered", named)
                saved = self.save(item, self.history(item))
                move.verify(KEY, self.path, saved, item, staff.snapshot())
                self.assertIs(move.missing(saved, self.history(saved)), move.HistoryPresent.MATCH)
                list_settings.write_routes(folder, {list_settings.Family.CHANGES: list_settings.Route.MOVED})
                moved = r.load(MORTY.id, item.id)
                self.assertEqual(chip(moved), before)
                # A later answer with equal words is a new answer.
                later = [replace(entry, time=entry.time + timedelta(hours=1), feedback_request_id=identity)
                         for entry, identity in ((ASK, "later-ask"), (REPLY, "answer:later-ask"))]
                the_list.save_item(r.item_store(MORTY.id), replace(moved, log=(
                    *moved.log, *(move.event(KEY, entry) for entry in later))))
                self.assertEqual(chip(r.load(MORTY.id, item.id)), "answered")

    def test_slot_answer_takes_its_author_and_time_from_the_log(self) -> None:
        feedback = review_events.ReviewLog(ASKED, "nate", "feedback: " + QUESTION)
        reply = replace(REPLY, feedback_request_id="")
        earlier = review_events.ReviewLog(ASKED - timedelta(minutes=2), "nate", "feedback: Show the labels.")
        known, unknown = (OWNER.id, ANSWERED), (exchange.UNRECORDED_ANSWERER, exchange.TimeNotRecorded.ABSENT)
        for case, events, expected in (
                ("feedback", (feedback, reply), known),
                ("question after feedback", (earlier, replace(ASK, feedback_request_id=""), reply), known),
                ("no reply event", (feedback,), unknown),
                ("other words", (feedback, replace(reply, words="Answer: Use red.")), unknown),
                ("two equal replies", (feedback, reply, replace(reply, time=ANSWERED + timedelta(minutes=1))), unknown),
                ("reply before the prompt", (replace(reply, time=ASKED - timedelta(minutes=1)), feedback), unknown)):
            with self.subTest(case=case):
                item = self.add("Keep the author of the answer")
                _ = self.path.write_text(table(row("C1", item, events=events)))
                _ = self.delivery(question={"kind": "feedback", "question_id": SLOT, "text": QUESTION, "answer": ANSWER})
                saved = self.save(item, self.history(item))
                pair = next(pair for pair in saved.filed_exchanges if pair.exchange_id == "question:" + SLOT)
                assert isinstance(pair.answer, exchange.ExchangeAnswer)
                self.assertEqual((pair.answerer, pair.answer.time), expected)
                assert saved.conversation is not None
                message, = (message for message in saved.conversation.messages if message.reply_to == KEY + "/question:" + SLOT)
                self.assertEqual((message.sender, message.time), expected)
                move.verify(KEY, self.path, saved, item, staff.snapshot())
                self.assertIs(move.missing(saved, self.history(saved)), move.HistoryPresent.MATCH)
                if expected == known:
                    lost = replace(pair, answerer=exchange.UNRECORDED_ANSWERER,
                                   answer=replace(pair.answer, time=exchange.TimeNotRecorded.ABSENT))
                    changed = replace(saved, filed_exchanges=tuple(lost if entry == pair else entry for entry in saved.filed_exchanges))
                    with self.assertRaises(r.ListError):
                        move.verify(KEY, self.path, changed, item, staff.snapshot())

    def test_slot_answer_with_other_words_in_the_log(self) -> None:
        reply = replace(REPLY, words="Answer: Use the red switch.", feedback_request_id="answer:" + SLOT)
        binding = exchange.ExchangeBinding(exchange.QuestionSlot(SLOT), exchange.ReplyWithoutEvent.SLOT)
        filed = exchange.FiledExchange(exchange.Source.SCOPED_REPLY, KEY, "question:" + SLOT,
                                       exchange.Direction.ANSWER_TO_NATE, QUESTION, ASKED, exchange.Nate.USER,
                                       OWNER.id, exchange.ExchangeAnswer(ANSWER, ANSWERED, exchange.AnswerRead.UNREAD),
                                       binding=binding)
        for case, kind in (("question", ""), ("feedback", "feedback"), ("filed on the item", "")):
            with self.subTest(case=case):
                item = self.add("Keep both forms of an answer")
                if case == "filed on the item":
                    the_list.save_moved_history(MORTY.id, item.id, the_list.MovedQuestion((filed,)))
                    item = r.load(MORTY.id, item.id)
                ask = replace(ASK, words=(kind or "question") + ": " + QUESTION)
                _ = self.path.write_text(table(row("C1", item, events=(ask, reply))))
                question = {"question_id": SLOT, "text": QUESTION, "answer": ANSWER}
                _ = self.delivery(question={**question, "kind": kind} if kind else question,
                                  answered_at=ANSWERED.isoformat(), answered_by=OWNER.id)
                saved = self.save(item, self.history(item))
                self.assertEqual(saved.filed_exchanges, (filed,))
                self.assertIn(reply.words, [entry.what for entry in saved.log])
                move.verify(KEY, self.path, saved, item, staff.snapshot())
                self.assertIs(move.missing(saved, self.history(saved)), move.HistoryPresent.MATCH)

    def test_answers_with_other_words_keep_their_unread_marks(self) -> None:
        """Main files the answer to a question on the item, but not the answer to feedback."""
        reply = replace(REPLY, words="Answer: Use the red switch.")
        later = ANSWERED + timedelta(minutes=1)
        binding = exchange.ExchangeBinding(exchange.QuestionSlot(SLOT), exchange.ReplyWithoutEvent.SLOT)
        marks = exchange.AnswerRead
        read = review_events.ReviewLog(later, "nate", "Marked read: " + SLOT)
        early = replace(read, time=ANSWERED - timedelta(minutes=1))
        for case, verdict, added, expected in (
                ("not read", "", (), marks.UNREAD), ("read before the answer", "", (early,), marks.UNREAD),
                ("read", "", (read,), marks.READ), ("later", "", (replace(read, words="Later until tomorrow"),), marks.READ),
                ("read mark of another author", "", (replace(read, who=OWNER.name),), marks.UNKNOWN),
                ("verdict", "works", (), marks.UNKNOWN), ("read before the verdict", "works", (read,), marks.READ)):
            with self.subTest(case=case):
                question, feedback = self.add("Answer a question"), self.add("Answer feedback")
                filed = exchange.FiledExchange(
                    exchange.Source.SCOPED_REPLY, "sdlc/C413", "question:" + SLOT, exchange.Direction.ANSWER_TO_NATE,
                    QUESTION, ASKED, exchange.Nate.USER, OWNER.id, exchange.ExchangeAnswer(ANSWER, ANSWERED, marks.UNREAD),
                    binding=binding)
                the_list.save_moved_history(MORTY.id, question.id, the_list.MovedQuestion((filed,)))
                question = r.load(MORTY.id, question.id)
                log = tuple(sorted((reply, *added), key=lambda event: event.time))
                _ = self.path.write_text(table(
                    row("C413", question, verdict=verdict, events=(ASK, *log)),
                    row("C414", feedback, verdict=verdict, events=(replace(ASK, words="feedback: " + QUESTION), *log))))
                slot = {"question_id": SLOT, "text": QUESTION, "answer": ANSWER}
                for number, values in (("C413", slot), ("C414", {**slot, "kind": "feedback"})):
                    _ = change_routing.delivery_path(self.root / "reviews", self.path, number).write_text(json.dumps(
                        {"question": values, "answered_at": ANSWERED.isoformat(), "answered_by": OWNER.id}))
                for key, item, state in (("sdlc/C413", question, marks.UNREAD), ("sdlc/C414", feedback, expected)):
                    saved = self.save(item, self.history(item, key))
                    pair, = saved.filed_exchanges
                    self.assertEqual(pair.answer, exchange.ExchangeAnswer(ANSWER, ANSWERED, state))
                    move.verify(key, self.path, saved, item, staff.snapshot())
                    self.assertIs(move.missing(saved, self.history(saved, key)), move.HistoryPresent.MATCH)

    def test_prompt_without_a_verified_reply(self) -> None:
        for label in ("feedback", "question", "followup"):
            with self.subTest(label=label):
                item = self.add("Keep old prompts")
                first = review_events.ReviewLog(ASKED, "nate", f"{label}: Check both.")
                second = replace(first, time=ASKED + timedelta(minutes=2))
                events: tuple[review_events.ReviewLog, ...] = (first, second)
                if label == "feedback":
                    answer = review_events.ReviewLog(ASKED + timedelta(minutes=1), OWNER.name, "Answer: Both work.")
                    events = (first, answer, second, replace(answer, time=ASKED + timedelta(minutes=3)))
                last = replace(ASK, time=ASKED + timedelta(minutes=4), feedback_request_id="")
                events = (*events, last, replace(REPLY, feedback_request_id=""))
                _ = self.path.write_text(table(row("C1", item, events=events)))
                _ = self.delivery(question={"question_id": SLOT, "text": QUESTION, "answer": ANSWER})
                saved = self.save(item, self.history(item))
                conversation = saved.conversation
                assert conversation is not None
                self.assertCountEqual([(m.words, m.time) for m in conversation.messages if m.sender == exchange.Nate.USER],
                                      [("Check both.", first.time), ("Check both.", second.time), (QUESTION, last.time)])
                replied = label == "feedback"
                self.assertCountEqual([m.words for m in conversation.messages if m.reply_to],
                                      [ANSWER, *["Both work."] * (2 if replied else 0)])
                closed = [p for p in saved.filed_exchanges if p.question == "Check both."]
                self.assertEqual([p.answer for p in closed], [
                    exchange.ExchangeAnswer("Both work.", entry.time + timedelta(minutes=1), exchange.AnswerRead.UNREAD)
                    if replied else exchange.QuestionWithoutAnswer.CLOSED for entry in (first, second)])
                self.assertEqual([(dict(e.extra_keys)["change"], e.what) for e in saved.log[len(item.log):]],
                                 [(KEY, e.words) for e in events])
                move.verify(KEY, self.path, saved, item, staff.snapshot())
                self.assertIs(move.missing(saved, self.history(saved)), move.HistoryPresent.MATCH)
                lost = replace(saved, filed_exchanges=tuple(p for p in saved.filed_exchanges if p != closed[0]))
                with self.assertRaises(r.ListError):
                    move.verify(KEY, self.path, lost, item, staff.snapshot())
                bad = replace(closed[0], question="Use red.")
                with self.assertRaises(r.ListError):
                    _ = move.missing(replace(item, filed_exchanges=(bad,)), self.history(item))

    def test_feedback_takes_the_only_reply_before_the_next_entry(self) -> None:
        def log(minutes: int, who: str, words: str, tag: str = "") -> review_events.ReviewLog:
            return review_events.ReviewLog(ASKED + timedelta(minutes=minutes), who, words, tag)

        feedback, reply = log(0, "nate", "feedback: Show the labels."), log(2, OWNER.name, "Answer: The labels show.")
        answered = (OWNER.id, exchange.ExchangeAnswer("The labels show.", reply.time, exchange.AnswerRead.UNREAD))
        closed = (exchange.UNRECORDED_ANSWERER, exchange.QuestionWithoutAnswer.CLOSED)
        slot = {"question_id": SLOT, "text": QUESTION, "answer": "The labels show."}
        cases: tuple[tuple[str, tuple[review_events.ReviewLog, ...], dict[str, str], object], ...] = (
            ("one reply", (feedback, reply), {}, answered),
            ("sent feedback", (replace(feedback, words="feedback sent: Show the labels."), reply), {}, answered),
            ("sent feedback without a reply", (replace(feedback, words="feedback sent: Show the labels."),), {}, closed),
            ("staff note before the reply", (feedback, log(1, OWNER.name, "Checked."), reply), {}, answered),
            ("two replies", (feedback, log(1, OWNER.name, "Answer: Wait."), reply), {}, closed),
            ("next entry of nate", (feedback, log(1, "nate", "works"), reply), {}, closed),
            ("next entry recorded for nate",
             (feedback, log(1, review_events.RECORDED_ANSWER_PREFIX + OWNER.name, "works"), reply), {}, closed),
            ("reply with a request", (feedback, replace(reply, feedback_request_id="answer:other")), {}, closed),
            ("reply of the slot", (log(-1, "nate", "question: " + QUESTION), feedback, reply), slot, closed))
        for case, events, question, expected in cases:
            with self.subTest(case=case):
                item = self.add("Keep the direct reply")
                _ = self.path.write_text(table(row("C1", item, events=events)))
                _ = self.delivery(question=question) if question else self.delivery()
                saved = self.save(item, self.history(item))
                pair, = (pair for pair in saved.filed_exchanges if pair.question == "Show the labels.")
                self.assertEqual((pair.answerer, pair.answer), expected)
                move.verify(KEY, self.path, saved, item, staff.snapshot())
                self.assertIs(move.missing(saved, self.history(saved)), move.HistoryPresent.MATCH)
                other = answered if expected == closed else closed
                changed = replace(pair, answerer=other[0], answer=other[1])
                pairs = tuple(changed if entry == pair else entry for entry in saved.filed_exchanges)
                with self.assertRaises(r.ListError):
                    move.verify(KEY, self.path, replace(saved, filed_exchanges=pairs), item, staff.snapshot())

    def test_moves_leave_the_saved_answer_for_release(self) -> None:
        item = self.add("Keep the saved answer")
        folder = r.folder(MORTY.id)
        list_settings.write_model(folder, list_settings.Model.NEW)
        work = r.FoundWork("Fix the switch", "It fails.", "Both settings work.", ItemType.BUG,
                           r.FoundWorkAnswer.START, "Check the switch.")
        question = the_list.found_work(MORTY.id, item.id, OWNER, work, request="ask")
        claim = folder / f".found-work-{item.id}-{question.question_id}"
        data = json.dumps({"number": 999, "choice": "start", "words": "Fix it.", "request": "answer"})
        _ = claim.write_text(data)
        original = r.load(MORTY.id, item.id)
        _ = self.path.write_text(table(row("C1", original)))
        saved = self.save(original, self.history(original))
        self.assertEqual(saved.agent_questions, original.agent_questions)
        the_list.save_moved_history(MORTY.id, item.id, the_list.MovedQuestion(()))
        self.assertEqual(r.load(MORTY.id, item.id).agent_questions, original.agent_questions)
        self.assertEqual(claim.read_text(), data)
        self.assertFalse((folder / "L999.md").exists())

    def test_undated_change_precedes_a_dated_change(self) -> None:
        for merged in ("whole item", "abcdef12", "", "2026-11-12", "2026-11-12 10:04"):
            with self.subTest(merged=merged):
                item = self.add("Check the newest change", ItemState.NEW)
                latest = {**row("C1", item, check="Use blue."), "Merged": "2026-11-12 10:05"}
                older = {**row("C2", item, check="Use red."), "Merged": merged}
                _ = self.path.write_text(table(latest, older))
                saved = self.save(item, move.join(self.history(item), self.history(item, "sdlc/C2")))
                self.assertEqual(saved.next_step, "Use blue.")
                move.verify_item(saved, item, {KEY, "sdlc/C2"}, True)
                for key in (KEY, "sdlc/C2"):
                    move.verify(key, self.path, saved, item, staff.snapshot(), grouped=True)

    def test_only_new_tasks_with_pending_changes_are_delivered(self) -> None:
        root = self.root / "reviews"
        previous = frozenset({"earlier-delivery"})
        console.update_seen_items(root, list_page.DELIVERED_NEWS_SCOPE, lambda current: current | previous)
        for kind, state, verdict, delivers in (
            (ItemType.TASK, ItemState.NEW, "", True),
            (ItemType.TASK, ItemState.NEW, "works", False),
            (ItemType.TASK, ItemState.NEW, "withdrawn", False),
            (ItemType.BUG, ItemState.NEW, "", False),
            (ItemType.TASK, ItemState.WORKING, "", False),
        ):
            with self.subTest(kind=kind, state=state, verdict=verdict):
                item = self.add("Check the settings", state, item_type=kind)
                first = row("C1", item, verdict=verdict)
                rows = [first]
                if delivers:
                    newer = row("C2", item, check="Read the page.<br>Check both settings.")
                    newer["Merged"] = "2026-11-13 · fedcba98"
                    rows.append(newer)
                _ = self.path.write_text(table(*rows))
                history = self.history(item)
                if delivers:
                    history = move.join(history, self.history(item, "sdlc/C2"))
                self.assertEqual(move.delivers(item, history), delivers)
                with (patch.object(the_list, "_send_assignment_notice") as notice,
                      patch.object(session_send, "send_argv") as send):
                    saved = self.save(item, history)
                    notice.assert_not_called()
                    send.assert_not_called()
                self.assertEqual(saved.updated, item.updated)
                self.assertEqual((saved.owner, saved.item_type, saved.marks), (item.owner, kind, item.marks))
                if delivers:
                    self.assertEqual((saved.state, saved.eta), (ItemState.DELIVERED, r.EtaStatus.DELIVERED))
                    self.assertEqual(saved.next_step, "Read the page. Check both settings.")
                    entry, = saved.log[len(item.log):]
                    self.assertEqual(entry.time, MOMENT)
                    self.assertEqual(saved.state_entered, MOMENT)
                    assert isinstance(entry.what, r.FieldChange)
                    self.assertEqual(entry.what.fields.get("state"), ItemState.DELIVERED)
                    for key in (KEY, "sdlc/C2"):
                        self.assertFalse(saved.record_details[key].get("verdict"))
                        self.assertIn(key, saved.reviews)
                    self.assertEqual(list_page.delivered_seen(root), previous)
                    move.mark_seen(MORTY.id, (saved.id,))
                    delivery = list_page.ListRecord(MORTY.id, saved).delivery_key
                    self.assertEqual(list_page.delivered_seen(root), previous | {delivery})
                else:
                    self.assertEqual((saved.state, saved.eta, saved.next_step, saved.log),
                                     (state, item.eta, item.next_step, item.log))
                if verdict == "withdrawn":
                    self.assertTrue(saved.record_details[KEY].get("withdrawn"))
                keys = {KEY, "sdlc/C2"} if delivers else {KEY}
                move.verify_item(saved, item, keys, delivers)
                for key in keys:
                    move.verify(key, self.path, saved, item, staff.snapshot(), grouped=True)

        fault = review_events.ReviewLog(ASKED, "nate", "Check found a problem: No light.")
        for case in ("event only", "item only", "older pending change"):
            with self.subTest(case=case):
                item = self.add("Check the light", ItemState.NEW, item_type=ItemType.TASK)
                if case == "item only":
                    entry = r.ItemChange(ASKED, r.ChangeVerdict(KEY, "No light."), "nate")
                    item = replace(item, log=(*item.log, entry))
                mixed = case == "older pending change"
                rows = [row("C1", item, events=() if case == "item only" or mixed else (fault,))]
                if mixed:
                    rows.append(row("C2", item, events=(fault,), check="Read the meter."))
                _ = self.path.write_text(table(*rows))
                history = self.history(item)
                if mixed:
                    history = move.join(history, self.history(item, "sdlc/C2"))
                self.assertEqual(move.delivers(item, history), mixed)
                saved = move.apply(item, history, MOMENT)
                self.assertEqual(saved.state, ItemState.DELIVERED if mixed else ItemState.NEW)
                self.assertEqual(saved.next_step, "Press the switch." if mixed else item.next_step)
                keys = {KEY, "sdlc/C2"} if mixed else {KEY}
                move.verify_item(saved, item, keys, mixed)
                for key in keys:
                    move.verify(key, self.path, saved, item, staff.snapshot(), grouped=True)

    def test_first_report_preserves_a_question_without_a_saved_type(self) -> None:
        item = self.add("Which setting?", item_type=r.NoItemType.ABSENT)
        origin = r.NativeQuestionItem(r.QuestionItemKind.TO_NATE, f"question/{OWNER.id}/Q1.md")
        prompt = exchange.FiledExchange(exchange.Source.STAFF_QUESTION, origin.source_key, "initial",
                                        exchange.Direction.QUESTION_TO_NATE, item.title, ASKED, OWNER.id,
                                        exchange.Nate.USER, exchange.QuestionWithoutAnswer.OPEN)
        store = r.item_store(MORTY.id)
        with store.locked():
            the_list.save_item(store, replace(item, native_question=origin, filed_exchanges=(prompt,)))
        question = r.load(MORTY.id, item.id)
        _ = self.path.write_text(table(row("C1", item)))
        changed = self.save(question, self.history(question))
        self.assertEqual(changed.item_type, ItemType.QUESTION)
        self.assertEqual(r.item_type(changed), r.item_type(question))
        self.assertEqual(changed.native_question, origin)
        self.assertEqual(changed.filed_exchanges, (prompt,))
