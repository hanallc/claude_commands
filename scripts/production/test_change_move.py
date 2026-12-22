"""Check the move of change rows into a temporary List."""
from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.message import session_send
from scripts.production import change_move as move, change_routing, list_exchange as exchange
from scripts.production import list_records as r, new_records, staff, the_list
from scripts.production.list_records import ItemState, ItemType, ListItem, ListReport, ReportKind
from scripts.review_links import console, list_page, review_events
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
        assert isinstance(saved.report, ListReport)
        for fault, changed in (
            ("report", replace(saved, report=replace(saved.report, words="Other words"))),
            ("check", replace(saved, record_details={KEY: {**details, "check": "Other steps"}})),
            ("event", replace(saved, log=saved.log[:-1])),
            ("message", replace(saved, conversation=replace(conversation, messages=(prompt, replace(reply, words="No."))))),
            ("verdict", replace(saved, record_details={KEY: {**details, "verdict": {"words": "failed", "date": "2026-11-14"}}})),
            ("picture", replace(saved, record_details={KEY: {**details, "image": "ffeeddccbbaa"}})),
            ("original", replace(saved, proofs=())),
        ):
            with self.subTest(fault=fault), self.assertRaises(r.ListError):
                move.verify(KEY, self.path, changed, item, members)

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
        with patch.object(the_list, "_publish_item", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            move.save(MORTY.id, item.id, both, MOMENT)
        partial = r.load(MORTY.id, item.id)
        saved = self.save(partial, both)
        self.assertEqual(saved, expected)
        self.assertEqual(saved.record_details[KEY].get("verdict"), {"words": "works", "date": "2026-11-15"})
        self.assertEqual(r.item_reports(saved), (validation, ListReport(ReportKind.CHANGE, KEY, "First switch"),
                                                 ListReport(ReportKind.CHANGE, "sdlc/C2", "Second switch")))
        entries = saved.log[len(original.log):]
        self.assertEqual([(dict(entry.extra_keys)["change"], entry.what) for entry in entries],
                         [(KEY, event.words), ("sdlc/C2", event.words)])
        for key, words in ((KEY, "Check blue."), ("sdlc/C2", "Check red.")):
            self.assertEqual(saved.record_details[key].get("check"), words)
            move.verify(key, self.path, saved, original, staff.snapshot())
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
                move.verify(KEY, self.path, saved, item, staff.snapshot())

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
