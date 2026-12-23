"""Test the move plan and the history that the List keeps."""
from __future__ import annotations

import io
import json
import os
from collections.abc import Mapping
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import override
from unittest.mock import patch

from scripts.agents import remote
from scripts.lint.memory_test_support import write_config_fixture
from scripts.list_stop import admission, backup, list_stop
from scripts.list_stop.proof import Proof
from scripts.production import change_move, change_routing, family_move, family_move_proof, list_exchange, list_records, list_settings
from scripts.production import change_review, delivery_store, item_changes, record_store, staff, the_list, update_registration
from scripts.production.item_refs import Visible
from scripts.production.list_destination import ListDestination
from scripts.production.list_settings import Family, Route
from scripts.production.test_change_move import ANSWER, ASK, PICTURE, QUESTION, SLOT, row, table
from scripts.review_links import change_page, image_store, list_page, moved_saves, review_events, send_hold
from scripts.review_links.list_page_test_support import DWIGHT, MORTY, NOW, OWNER, ListPageFixture


class FamilyMoveTests(ListPageFixture):
    def test_change_plan_protects_history_and_releases_deliveries_once(self) -> None:
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "REVIEW_LINKS_HOST": "127.0.0.1"}))
        _ = write_config_fixture(self.root / "config/list_stop.conf", (
            f"drain_limit_seconds=1\nwait_poll_seconds=0.02\nbackup_folder={self.root / 'backups'}\n"
            f"store.list={self.root / 'state'}\nleave_out.list=*.lock list-stop.json\n"))
        admission.prepare()
        shared = self.add("Keep both changes")
        withdrawn = self.add("Keep the original withdrawn change")
        task = self.add("Check the switch", list_records.ItemState.NEW, marks=frozenset({list_records.ItemMark.PAUSED}))
        keys = ("sdlc/C1", "sdlc/C2")
        _ = the_list.link(MORTY.id, shared.id, keys, source="nate")
        the_list.apply_linked_change_fault(MORTY.id, shared.id, keys[0], "list-" + SLOT, "No light.")
        _ = the_list.link(MORTY.id, task.id, ("sdlc/C3",), source="nate")
        source = self.root / "change-reviews/change-review - sdlc.md"
        source.parent.mkdir(exist_ok=True)
        event = review_events.ReviewLog(NOW, "nate", "The first check passed.")
        _ = source.write_text(table({**row("C1", shared, events=(event,), check=delivery_store.ENTRY_CHECK),
                                     "Producer": MORTY.id}, row("C2", shared, verdict="works"),
                                    {**row("C3", task, events=(ASK,)), "Image": PICTURE},
                                    {"#": "C4", "Change": "Old layout", "Verdict": "withdrawn", "Date": "2026-11-14"},
                                    row("C5", withdrawn, verdict="withdrawn")))
        root = self.root / "reviews"
        folder = root / image_store.CHANGE_FOLDER / PICTURE
        folder.mkdir(parents=True)
        manifest = folder / image_store.RECORD
        image = folder / "switch.png"
        open_slot = change_routing.delivery_path(root, source, "C1")
        _ = open_slot.write_text(json.dumps({"question": {"question_id": SLOT, "text": QUESTION, "delivery": None}}))
        slot = change_routing.delivery_path(root, source, "C3")
        question = {"question_id": SLOT, "text": QUESTION, "answer": ANSWER}
        slots = {"question": question, "validation": {"attempt": "one"}}
        _ = slot.write_text(json.dumps(slots))
        _ = manifest.write_text(json.dumps({"file": image.name}))
        _ = image.write_bytes(b"blue")
        changes = (
            (slot, json.dumps({**slots, "question": {**question, "answer": "Use red."}}).encode(), "sdlc/C3: delivery slots"),
            (slot, json.dumps({**slots, "validation": {"attempt": "two"}}).encode(), "sdlc/C3: delivery slots"),
            (image, b"glue", f"{PICTURE}: picture files"),
            (manifest, b"", f"{PICTURE}: picture files"),
        )
        self.assertEqual(list_page.delivered_seen(root), frozenset())
        family = Family.CHANGES
        text = source.read_text()
        ambiguous = table(row("C1", task, verdict="withdrawn"))
        _ = source.write_text(ambiguous)
        with self.assertRaisesRegex(family_move.MoveFault, "sdlc/C1: ambiguous link"):
            _ = family_move.make_plan(family)
        _ = source.write_text(text)
        plan = family_move.make_plan(family)
        self.assertEqual(plan.delivered, (task.id,))
        self.assertEqual(plan.logs[shared.id]["count"], 1)
        self.assertEqual({entry["key"]: entry["item"] for entry in plan.records},
                         {keys[0]: shared.id, keys[1]: shared.id, "sdlc/C3": task.id, "sdlc/C4": family_move.STORED,
                          "sdlc/C5": withdrawn.id})
        approved = self.root / "approved.json"
        store = list_records.item_store(MORTY.id)
        originals = {identity: store.path(identity).read_bytes() for identity in (shared.id, task.id, withdrawn.id)}
        for field, wrong in (("delivered", replace(plan, delivered=())), ("logs", replace(plan, logs={}))):
            with self.subTest(field=field):
                family_move.write_map(wrong, approved)
                with patch.object(list_stop.ListStop, "start_change", side_effect=AssertionError("Unexpected write")):
                    with self.assertRaises(family_move.MoveFault):
                        _ = family_move.move(family, approved)
                for identity, content in originals.items():
                    self.assertEqual(store.path(identity).read_bytes(), content)
        family_move.write_map(plan, approved)
        for moved in (False, True):
            if moved:
                self.assertTrue(family_move.move(family, approved))
                self.assertEqual(family_move.make_plan(family).writes, ())
            for path, data, reason in changes:
                with self.subTest(moved=moved, path=path, data=data):
                    original = path.read_bytes()
                    try:
                        if data:
                            _ = path.write_bytes(data)
                        else:
                            path.unlink()
                        if moved:
                            checks = {line.name: line for line in family_move.check(family)}
                            self.assertIn(reason, "\n".join(checks["source count"].faults))
                        else:
                            with self.assertRaisesRegex(family_move.MoveFault, reason) as fault:
                                _ = family_move.move(family, approved)
                            if path == slot:
                                self.assertIn(f"{task.id}: planned history", str(fault.exception))
                    finally:
                        _ = path.write_bytes(original)
        self.assertEqual(list_page.delivered_seen(root), frozenset())
        delivered = list_records.load(MORTY.id, task.id)
        self.assertIs(delivered.state, list_records.ItemState.DELIVERED)
        self.assertEqual(delivered.marks, frozenset())
        self.assertTrue(task.marks)
        _ = source.write_text(ambiguous)
        checks = {line.name: line for line in family_move.check(family)}
        self.assertIn("ambiguous link", "\n".join(checks["route check"].faults))
        _ = source.write_text(text)
        expected = frozenset({list_page.ListRecord(MORTY.id, delivered).delivery_key})
        reports = list_records.item_reports(list_records.load(MORTY.id, shared.id))
        self.assertCountEqual([report.evidence_key for report in reports], keys)
        fields, body = store.read(shared.id)
        extra = the_list.moved_log_lines((list_records.ItemChange(NOW, "Unexpected note", "nate"),))
        for fault, header, text in (
            ("old log", fields, body.replace(shared.title, "Other title", 1)),
            ("extra log", fields, body + "\n" + extra),
            ("new log", fields, body.replace(event.words, "Other result")),
            ("state", {**fields, "state": list_records.ItemState.NEW}, body),
        ):
            with self.subTest(fault=fault):
                store.write(shared.id, header, text)
                checks = {line.name: line for line in family_move.check(family)}
                self.assertFalse(checks["inventory check"].passed)
        store.write(shared.id, fields, body)
        for line in family_move.check(family):
            self.assertTrue(line.passed, line)
        with patch.object(list_stop.ListStop, "release", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            _ = family_move.release(family)
        self.assertTrue(admission.is_stopped())
        self.assertTrue(list_settings.is_moved(family))
        self.assertEqual(list_page.delivered_seen(root), expected)

        def verdict() -> None:
            result = change_review.record_verdict(source, "C1", "works", NOW.date(), self.root)
            self.assertIsInstance(result, change_review.VerdictRecorded)

        verdict()
        checks = {line.name: line for line in family_move.check(family)}
        self.assertIn(keys[0], "\n".join(checks["history check"].faults))
        store.write(shared.id, fields, body)
        self.assertTrue(family_move.release(family))
        self.assertFalse(admission.is_stopped())
        self.assertEqual(list_page.delivered_seen(root), expected)

        def passes(case: str) -> None:
            with self.subTest(case=case):
                for line in family_move.check(family):
                    self.assertTrue(line.passed, line.faults)

        _ = change_review.edit_row(source, "C1", Visible("New switch", "Press it", "Green."), NOW.date(), self.root)
        passes("changed text")
        change_page.save_change_slots(source, "C1", {"question": {
            "question_id": SLOT, "text": QUESTION, "answer": ANSWER}, "answered_by": OWNER.id, "answered_at": NOW.isoformat()})
        passes("reply")
        change_page.save_change_slots(source, "C1", {"question": {
            "question_id": "abcdef0123456789abcdef02", "text": "Which page?",
            "delivery": {"attempt": "ask", "state": "pending", "recipients": [OWNER.id]}}})
        passes("new question")
        change_page.save_change_slots(source, "C3", {"validation": {
            "attempt": "two", "state": "sent", "feedback": "Try again.", "recipients": [OWNER.id]}})
        passes("second validation")
        _ = change_review.move_producer(MORTY.id, OWNER.id, write=True)
        passes("producer")
        verdict()
        passes("verdict")
        self.assertTrue(change_review.withdraw_row(source, "C2", "Old switch.", NOW, self.root))
        passes("withdrawal")
        item_changes.transfer(source, "C3", shared.id)
        passes("transfer")
        _ = item_changes.save(source, shared.id, "Another switch.", {
            "check": "Press it.", "producer": OWNER.id, "merge": "", "listing": source.name, "live": "2026-12-21",
            "image": "", "production": "Studio", "from_record": True, "urgency": "", "request": "another"}, False)
        passes("new change")
        _ = the_list.update(MORTY.id, task.id, {"state": list_records.ItemState.WORKING}, source="nate")
        passes("state")

        current = list_records.load(MORTY.id, shared.id)
        fields, body = store.read(shared.id)
        details = current.record_details
        for case, key, header, content in (
            ("event", keys[0], fields, body.replace(the_list.moved_log_lines((change_move.event(keys[0], event),)) + "\n", "", 1)),
            ("reply", "sdlc/C3", {**fields, "conversation": fields["conversation"].replace(ANSWER, "Other.")}, body),
            ("verdict", keys[1], {**fields, "record_details": json.dumps({
                **details, keys[1]: {**details[keys[1]], "earlier_verdicts": []}})}, body),
            ("validation", "sdlc/C3", {**fields, "record_details": json.dumps({
                **details, "sdlc/C3": {**details["sdlc/C3"], "earlier_validations": []}})}, body),
        ):
            with self.subTest(lost=case):
                try:
                    store.write(shared.id, header, content)
                    checks = {line.name: line for line in family_move.check(family)}
                    self.assertRegex("\n".join(checks["history check"].faults), f"{key}:.*{case}")
                finally:
                    store.write(shared.id, fields, body)

        item_changes.transfer(source, "C1", task.id)
        passes("transfer with the original verdict receipt")
        archived = change_move.read("sdlc/C4", source, list_records.load(MORTY.id, task.id), staff.snapshot())
        change_move.save(MORTY.id, task.id, archived, NOW)
        passes("a stored change now has an item")
        original_table = source.read_bytes()
        fields, body = store.read(shared.id)
        item_changes.transfer(source, "C5", shared.id)
        passes("transfer of a withdrawn change with the original Item cell")
        self.assertEqual(source.read_bytes(), original_table)
        target = moved_saves.destination("sdlc/C5")
        assert isinstance(target, list_records.ScannedListRow)
        self.assertEqual(target.item.id, shared.id)
        store.write(shared.id, fields, body)
        checks = {line.name: line for line in family_move.check(family)}
        self.assertIn("sdlc/C5:", "\n".join(checks["route check"].faults))

    def test_partial_publication_after_item_save(self) -> None:
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}))
        _ = self.add("Keep this item unchanged")
        list_settings.write_routes(list_records.folder(MORTY.id), {Family.CHANGES: Route.MOVED})
        source = self.root / "change-reviews/change-review - sdlc.md"
        source.parent.mkdir(exist_ok=True)
        _ = source.write_text(table())
        production = self.root / "sdlc.md"
        owner = replace(OWNER, doc=staff.LiveDoc(remote.local_machine(), production))
        proof = Proof()
        family_move_proof.retry_saved_publication(MORTY.id, source, production, staff.StaffSnapshot((owner, MORTY)), proof)
        self.assertTrue(proof.passed)

    def test_picture_evidence_and_item_verdict(self) -> None:
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}))
        item = self.add("Check the picture")
        keys = ("sdlc/C1", "sdlc/C2", "sdlc/C3")
        _ = the_list.link(MORTY.id, item.id, keys, source="nate")
        source = self.root / "change-reviews/change-review - sdlc.md"
        source.parent.mkdir(exist_ok=True)
        missing = "abcdefabcdef"
        _ = source.write_text(table({**row("C1", item), "Image": PICTURE},
                                    {**row("C2", item, verdict="works"), "Image": PICTURE},
                                    {**row("C3", item), "Image": missing}))
        folder = self.root / "reviews" / image_store.CHANGE_FOLDER / PICTURE
        folder.mkdir(parents=True)
        _ = (folder / image_store.RECORD).write_text(json.dumps({"file": "switch.png"}))
        image = folder / "switch.png"
        _ = image.write_bytes(b"blue")
        self.assertIn(f"2 picture IDs, 1 without a manifest: {missing}", change_move.picture_summary())
        before = change_move.picture_files()
        _ = image.write_bytes(b"red")
        self.assertNotEqual(change_move.picture_files(), before)
        plan = family_move.make_plan(Family.CHANGES)
        inventory = family_move.inventory(plan)
        inventory[item.id]["record_details"] = json.dumps({keys[0]: {"verdict": {"words": "failed"}}})
        self.assertEqual(family_move_proof.original_verdicts(plan, inventory, change_move.source_verdicts()),
                         {keys[0]: "failed", keys[1]: "works", keys[2]: ""})

    def test_plan_keeps_unnumbered_files_and_saves_only_missing_history(self) -> None:
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}))
        folder = record_store.default_question_folder(MORTY.id)
        folder.mkdir(parents=True, exist_ok=True)
        fields = update_registration.OutstandingItem(
            since="2026-11-09T10:05+07:00", text="Choose a layout", question="Which layout?", asked_by=DWIGHT.id)
        record = update_registration.QuestionRecord(folder / "question-layout.md", MORTY.id, DWIGHT.id, fields, "closed")
        update_registration.write_question_record(record)
        stored = replace(record, path=folder / "question-stored.md")
        update_registration.write_question_record(stored)
        key = update_registration.staff_question_source_key(record)
        item = self.add("Choose a layout")
        before = the_list.link(MORTY.id, item.id, (key,), source="nate")
        # Older items such as L660 have no marks field.
        store = list_records.item_store(MORTY.id)
        original, body = store.read(item.id)
        del original["marks"]
        store.write(item.id, original, body)
        family = Family.QUESTIONS
        plan = family_move.make_plan(family)
        self.assertEqual({row["key"]: row["item"] for row in plan.records},
                         {key: item.id, update_registration.staff_question_source_key(stored): family_move.STORED})
        family_move.write_plan(plan)
        baseline = family_move.inventory(plan)
        pending = family_move.missing_words(family_move.read_plan(family))
        self.assertEqual(list(pending), [item.id])
        pending[item.id].save()
        after = list_records.load(plan.keeper, item.id)
        exchange, = after.filed_exchanges
        self.assertEqual((exchange.source_key, exchange.question), (key, "Which layout?"))
        self.assertEqual(after, replace(before, filed_exchanges=(exchange,)))
        closed = replace(exchange, answer=list_exchange.QuestionWithoutAnswer.CLOSED)
        answered = replace(exchange, answerer=MORTY.id,
                           answer=list_exchange.ExchangeAnswer("Use columns.", NOW, list_exchange.AnswerRead.READ))
        for reason, source, held in (
                ("open instead of closed", closed, replace(closed, answer=list_exchange.QuestionWithoutAnswer.OPEN)),
                ("wrong direction", closed, replace(closed, direction=list_exchange.Direction.ANSWER_TO_NATE)),
                ("missing binding", closed, replace(closed, binding=list_exchange.UnboundExchange.LEGACY))):
            with self.subTest(reason=reason):
                stale = replace(after, filed_exchanges=(held,))
                self.assertEqual(family_move.missing_history(stale, the_list.MovedQuestion((source,))), (source,))
        held_reply = replace(after, filed_exchanges=(answered,))
        weak = replace(answered, answerer=list_exchange.UNRECORDED_ANSWERER, asked_at=list_exchange.TimeNotRecorded.ABSENT,
                       binding=list_exchange.UnboundExchange.LEGACY,
                       answer=list_exchange.ExchangeAnswer("Use columns.", list_exchange.TimeNotRecorded.ABSENT,
                                                           list_exchange.AnswerRead.UNREAD))
        self.assertEqual(the_list.MovedQuestion((weak,)).merged(held_reply), (answered,))
        for conflict in (replace(closed, question="Another layout?"), replace(answered, answerer=DWIGHT.id),
                         replace(answered, answer=list_exchange.ExchangeAnswer("Use columns.", NOW + timedelta(hours=1),
                                                                               list_exchange.AnswerRead.READ)),
                         replace(answered, answer=list_exchange.ExchangeAnswer("Use rows.", NOW, list_exchange.AnswerRead.READ))):
            with self.assertRaisesRegex(list_records.ListError, f"{item.id}.*{exchange.exchange_id}"):
                _ = family_move.missing_history(held_reply, the_list.MovedQuestion((conflict,)))
        corrected = replace(closed, asker=MORTY.id, asked_at=NOW)
        self.assertEqual(the_list.MovedQuestion((corrected,)).merged(held_reply),
                         (replace(answered, asker=MORTY.id, asked_at=NOW),))
        fields_after, body_after = store.read(item.id)
        del fields_after["filed_exchanges"]
        self.assertEqual((fields_after, body_after), (original, body))
        self.assertEqual(family_move.missing_words(plan), {})
        list_settings.write_routes(list_records.folder(plan.keeper), {family: Route.MOVED})
        self.assertFalse(all(line.passed for line in family_move.check(family)))
        _ = family_move.inventory_path(family).write_text(json.dumps(baseline))
        current, body = store.read(item.id)
        extra = replace(exchange, exchange_id="unexpected")
        store.write(item.id, {**current, "filed_exchanges": list_exchange.encode((exchange, extra))}, body)
        self.assertIn("history check", [line.name for line in family_move.check(family) if not line.passed])
        store.write(item.id, current, body)
        link = self.root / "state/list-question-links" / MORTY.id / "Q42"
        link.parent.mkdir(parents=True, exist_ok=True)
        _ = link.write_text(f"{plan.keeper}/{item.id}.md\n")
        self.assertIn("number link check", [line.name for line in family_move.check(family) if not line.passed])
        link.unlink()
        for line in family_move.check(family):
            self.assertTrue(line.passed, line)
        stored.path.unlink()
        self.assertEqual([line.name for line in family_move.check(family) if not line.passed], ["source count"])

    def test_changed_item_gives_the_fault_and_starts_no_stop(self) -> None:
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}))
        folder = record_store.default_question_folder(MORTY.id)
        folder.mkdir(parents=True, exist_ok=True)
        fields = update_registration.OutstandingItem(since="2026-11-09T10:05+07:00", text="Layout",
                                                      question="Which layout?", asked_by=DWIGHT.id)
        record = update_registration.QuestionRecord(folder / "question-layout.md", MORTY.id, DWIGHT.id, fields, "closed")
        update_registration.write_question_record(record)
        item = self.add("Choose a layout")
        _ = the_list.link(MORTY.id, item.id, (update_registration.staff_question_source_key(record),), source="nate")
        family = Family.QUESTIONS
        family_move.write_plan(family_move.make_plan(family))
        family_move.missing_words(family_move.read_plan(family))[item.id].save()
        saved = list_records.item_store(MORTY.id).path(item.id).read_bytes()
        with (patch.object(list_stop, "list_stop") as stop,
              self.assertRaisesRegex(family_move.MoveFault, f"The approved map differs:\n{item.id}: removed from the writes")):
            _ = family_move.move(family, family_move.plan_path(family))
        stop.assert_not_called()
        self.assertEqual(list_records.item_store(MORTY.id).path(item.id).read_bytes(), saved)

    def test_two_questions_keep_their_receipts_when_the_same_item_changes(self) -> None:
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}))
        folder = record_store.default_question_folder(MORTY.id)
        folder.mkdir(parents=True, exist_ok=True)
        item = self.add("Choose layouts")
        keys: list[str] = []
        for number in range(2):
            fields = update_registration.OutstandingItem(since="2026-11-09T10:05+07:00", text="Layout",
                                                          question=f"Use layout {number}?", asked_by=DWIGHT.id)
            record = update_registration.QuestionRecord(folder / f"question-{number}.md", MORTY.id, DWIGHT.id, fields, "closed")
            update_registration.write_question_record(record)
            keys.append(update_registration.staff_question_source_key(record))
        _ = the_list.link(MORTY.id, item.id, tuple(keys), source="nate")
        family = Family.QUESTIONS
        plan = family_move.make_plan(family)
        family_move.missing_words(plan)[item.id].save()
        saved = list_records.load(plan.keeper, item.id)
        opened = tuple(replace(row, answer=list_exchange.QuestionWithoutAnswer.OPEN) for row in saved.filed_exchanges)
        self.assertEqual(len(opened), 2)
        store = list_records.item_store(plan.keeper)
        stored, body = store.read(item.id)
        store.write(item.id, {**stored, "filed_exchanges": list_exchange.encode(opened)}, body)
        receipts: set[Path] = set()
        for row in opened:
            with the_list.lock_exchange_source(row.source_key) as source:
                digest = sha256(list_exchange.encode((row,)).encode()).hexdigest()
                receipt = source.reservation.with_suffix(".saved")
                receipts.add(receipt)
                _ = receipt.write_text(f"{plan.keeper}/{item.id} {digest}\n")
        plan = family_move.make_plan(family)
        family_move.write_plan(plan)
        _ = family_move.inventory_path(family).write_text(json.dumps(family_move.inventory(plan)))
        writes = family_move.missing_words(plan)
        allowed = family_move_proof.permitted(plan, writes, "first")
        self.assertEqual({path for path in allowed.files if path.suffix == ".saved"}, receipts)
        writes[item.id].save()
        list_settings.write_routes(store.folder(), {family: Route.MOVED})
        for line in family_move.check(family):
            self.assertTrue(line.passed, line)
        for row in saved.filed_exchanges:
            self.assertEqual(the_list.confirmed_exchanges(row.source_key, ListDestination(plan.keeper, item.number), (row,)),
                             frozenset({row}))

    def test_review_rebuilds_handoffs_after_question_restore_and_release(self) -> None:
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "REVIEW_LINKS_HOST": "127.0.0.1"}))
        _ = write_config_fixture(self.root / "config/list_stop.conf", (
            f"drain_limit_seconds=1\nwait_poll_seconds=0.02\nbackup_folder={self.root / 'backups'}\n"
            f"store.list={self.root / 'state'}\nleave_out.list=*.lock list-stop.json .list-handoffs.json .list-handoffs.stamps\n"))
        admission.prepare()
        folder = record_store.default_question_folder(MORTY.id)
        folder.mkdir(parents=True, exist_ok=True)
        moved: dict[str, list[str]] = {}
        for layout in ("wide", "narrow"):
            fields = update_registration.OutstandingItem(since="2026-11-09T10:05+07:00", text="Layout",
                                                          question=f"Use the {layout} layout?", asked_by=DWIGHT.id)
            record = update_registration.QuestionRecord(folder / f"question-{layout}.md", MORTY.id, DWIGHT.id, fields, "closed")
            update_registration.write_question_record(record)
            key = update_registration.staff_question_source_key(record)
            item = self.add(f"Check the {layout} layout")
            _ = the_list.link(MORTY.id, item.id, (key,), source="nate")
            moved[item.id] = [key]

        index = the_list.handoff_index_path()
        stamps = index.with_suffix(".stamps")
        items = list_records.folder(MORTY.id)

        def read(expected: dict[str, list[str]]) -> None:
            saved = the_list.ReviewHandoffIndex().read(lambda path, error, match: self.fail(f"{path} {match}: {error}"))
            self.assertEqual({row["id"]: row["exchange_keys"] for row in saved["rows"].values()}, expected)
            self.assertEqual(json.loads(index.read_bytes()), saved)
            status = items.stat()
            self.assertEqual(json.loads(stamps.read_bytes()), {str(items): f"{status.st_dev}:{status.st_ino}:{status.st_mtime_ns}"})

        family = Family.QUESTIONS
        approved = self.root / "approved.json"
        family_move.write_map(family_move.make_plan(family), approved)
        for step in ("restore", "restore after a read", "release"):
            with self.subTest(step=step):
                read({})
                original = index.read_bytes(), stamps.read_bytes()
                self.assertTrue(family_move.move(family, approved))
                self.assertEqual((index.read_bytes(), stamps.read_bytes()), original)
                if step == "restore after a read":
                    read(moved)
                cached = index.read_bytes(), stamps.read_bytes()
                if step == "release":
                    self.assertTrue(family_move.release(family))
                else:
                    self.assertEqual(list_stop.main(["recover"]), 0)
                self.assertEqual((index.read_bytes(), stamps.read_bytes()), cached)
                expected = moved if step == "release" else {}
                read(expected)
                revisions = record_store.file_stamp(index), record_store.file_stamp(stamps)
                read(expected)
                self.assertEqual((record_store.file_stamp(index), record_store.file_stamp(stamps)), revisions)

    def test_release_checks_again_and_can_resume_after_the_route_write(self) -> None:
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "REVIEW_LINKS_HOST": "127.0.0.1"}))
        _ = write_config_fixture(self.root / "config/list_stop.conf", (
            f"drain_limit_seconds=1\nwait_poll_seconds=0.02\nbackup_folder={self.root / 'backups'}\n"
            f"store.list={self.root / 'state'}\nleave_out.list=*.lock list-stop.json\n"))
        admission.prepare()
        item = self.add("Release the move")
        family = Family.QUESTIONS
        approved = self.root / "approved.json"
        family_move.write_map(family_move.make_plan(family), approved)
        self.assertTrue(family_move.move(family, approved))
        self.assertFalse(list_settings.is_moved(family))
        self.assertEqual(list_stop.main(["release"]), 0)
        self.assertFalse(list_settings.is_moved(family))
        self.assertTrue(family_move.move(family, approved))
        store = list_records.item_store(MORTY.id)
        fields, body = store.read(item.id)
        store.write(item.id, {**fields, "description": "Changed"}, body)
        self.assertFalse(family_move.release(family))
        self.assertFalse(list_settings.is_moved(family))
        store.write(item.id, fields, body + "Changed")
        self.assertFalse(family_move.release(family))
        self.assertTrue(admission.is_stopped())
        self.assertFalse(list_settings.is_moved(family))
        self.assertEqual(list_stop.main(["recover"]), 0)
        self.assertEqual(store.read(item.id).body, body)
        self.assertTrue(family_move.move(family, approved))
        with patch.object(list_stop.ListStop, "release", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            _ = family_move.release(family)
        self.assertTrue(admission.is_stopped())
        self.assertTrue(list_settings.is_moved(family))
        self.assertEqual(family_move.main(["release", family]), 0)
        self.assertFalse(admission.is_stopped())
        self.assertTrue(list_settings.is_moved(family))

    def test_move_proof_rejects_a_goal_write_even_when_recovery_restores_it(self) -> None:
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "REVIEW_LINKS_HOST": "127.0.0.1"}))
        _ = write_config_fixture(self.root / "config/list_stop.conf", (
            f"drain_limit_seconds=1\nwait_poll_seconds=0.02\nbackup_folder={self.root / 'backups'}\n"
            f"store.list={self.root / 'state'}\nleave_out.list=*.lock list-stop.json\n"))
        admission.prepare()
        _ = self.add("Keep the goal")
        goal = self.root / "state" / MORTY.id / "main-goal.json"
        _ = goal.write_text("old")
        family = Family.QUESTIONS
        plan = family_move.make_plan(family)
        approved = self.root / "approved.json"
        family_move.write_map(plan, approved)
        allowed = family_move_proof.permitted(plan, family_move.missing_words(plan), "switch")
        before = {goal: backup.entry(goal)}
        switch = list_stop.ListStop.switch

        def wrong_write(stop: list_stop.ListStop) -> None:
            _ = goal.write_text("wrong")
            switch(stop)

        with patch.object(list_stop.ListStop, "switch", wrong_write):
            self.assertTrue(family_move.move(family, approved))
        changed = {goal: backup.entry(goal)}
        self.assertEqual(list_stop.main(["recover"]), 0)
        restored = {goal: backup.entry(goal)}
        self.assertEqual(restored, before)
        proof = Proof()
        output = io.StringIO()
        with redirect_stdout(output):
            family_move_proof.compare(proof, family, "move", before, changed, restored, {goal}, allowed)
        self.assertFalse(proof.passed, output.getvalue())
        self.assertIn("FAIL move changes only permitted paths", output.getvalue())
        self.assertIn("PASS move preserves all files outside the backup", output.getvalue())

    def test_shared_file_move_restores_then_keeps_both_rows_on_one_item(self) -> None:
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "REVIEW_LINKS_HOST": "127.0.0.1"}))
        _ = write_config_fixture(self.root / "config/list_stop.conf", (
            f"drain_limit_seconds=1\nwait_poll_seconds=0.02\nbackup_folder={self.root / 'backups'}\n"
            f"store.list={self.root / 'state'}\nleave_out.list=*.lock list-stop.json\n"))
        admission.prepare()
        source = self.root / ".local/state/nightly-review/ledger.md"
        source.parent.mkdir(parents=True, exist_ok=True)
        _ = source.write_text("- Alpha\n- Beta\n")
        keys = (f"efficiency/{source}/0", f"efficiency/{source}/1")
        item = self.add("Keep both notes")
        before = the_list.link(MORTY.id, item.id, keys, source="nate")

        def line(key: str, path: Path) -> str:
            return path.read_text().splitlines()[int(key.rsplit("/", 1)[1])]

        def read(context: family_move.MoveContext) -> tuple[str, ...]:
            row = context.planned
            return (line(row["key"], Path(row["path"])),)

        def compare(context: family_move.MoveContext, notes: tuple[str, ...]) -> family_move.Comparison[tuple[str, ...]]:
            if notes[0] in context.item.description.splitlines():
                return family_move.Comparison(family_move.HistoryComplete.MATCH)
            return family_move.Comparison(notes)

        def save(keeper: staff.StaffId, identity: str, notes: tuple[str, ...]) -> None:
            store = list_records.item_store(keeper)
            fields, body = store.read(identity)
            store.write(identity, {**fields, "description": "\n".join(notes)}, body)

        def change_source(row: family_move.PlannedRecord) -> None:
            old = line(row["key"], source)
            _ = source.write_text(source.read_text().replace(old, "- Gamma"))

        family = Family.EFFICIENCY
        steps = family_move.FamilyMove(
            moved_fields=frozenset({"description"}), records=lambda: ((key, source, False) for key in keys),
            digest=lambda key, path: sha256(line(key, path).encode()).hexdigest(),
            read=read, compare=compare, join=lambda first, second: first + second, save=save,
            describe=lambda notes: f"{len(notes)} notes", change_source=change_source,
            change_history=lambda keeper, identity: save(keeper, identity, ("Changed",)))
        self.enterContext(patch.dict(family_move.FAMILY_MOVES, {family: steps}))
        approved = self.root / "approved.json"
        self.assertEqual(family_move.main(["map", family, "--out", str(approved)]), 0)
        plan = family_move.make_plan(family)
        self.assertEqual(plan.writes, (item.id,))
        changed = plan.records[0].copy()
        changed.update(group="registered", item="L22", open=True, path="other", digest="changed")
        wrong = replace(plan, keeper=DWIGHT.id, records=(changed,), writes=("L22",))
        other = self.root / "other.json"
        family_move.write_map(wrong, other)
        with self.assertRaises(family_move.MoveFault) as refused:
            _ = family_move.move(family, other)
        for field in ("keeper", "group", "item", "open", "path", "digest", keys[1], "writes"):
            self.assertIn(field, str(refused.exception))
        self.assertEqual(list_records.load(MORTY.id, item.id), before)
        with patch.object(os, "kill", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            family_move_proof.die(family, approved, "first")
        self.assertEqual(list_records.load(MORTY.id, item.id), before)
        self.assertFalse(list_settings.is_moved(family))
        queue = self.root / "state" / MORTY.id / "queue.json"
        _ = queue.write_text('{"items":[]}')
        pending = steps.pending

        def break_queue(plan: family_move.Plan) -> dict[str, family_move.ItemWrite]:
            writes = pending(plan)
            original = writes[item.id]

            def change_order() -> None:
                original.save()
                _ = queue.write_text('{"items":["L1"]}')

            writes[item.id] = replace(original, save=change_order)
            return writes

        with patch.object(steps, "pending", break_queue), patch.object(list_settings, "write_routes",
                side_effect=AssertionError("The inventory must pass before the route changes.")):
            self.assertFalse(family_move.move(family, approved))
        self.assertEqual(queue.read_text(), '{"items":[]}')
        self.assertEqual(list_records.load(MORTY.id, item.id), before)
        self.assertTrue(family_move.move(family, approved))
        report = family_move.report_path(family)
        self.assertEqual(report.stat().st_mode & 0o777, 0o600)
        self.assertIn("- Beta", report.read_text())
        self.assertTrue(all(check.passed for check in family_move.check(family)))
        self.assertTrue(family_move.release(family))
        self.assertEqual(list_records.load(MORTY.id, item.id).description, "- Alpha\n- Beta")
        _ = queue.write_text(json.dumps({"items": [item.id]}))
        self.assertTrue(all(check.passed for check in family_move.check(family)))
        proof = Proof()
        family_move_proof.faults(family, proof)
        self.assertTrue(proof.passed)
        change_source(family_move.read_plan(family).records[1])
        checks = {line.name: line for line in family_move.check(family)}
        self.assertEqual(str(checks["number link check"]), "number link check: 0, expected 0: PASS")
        for name in ("source count", "history check"):
            self.assertEqual(checks[name].found, 1)
            fault, = checks[name].faults
            self.assertTrue(fault.startswith(keys[1]), fault)

    def test_proof_reads_a_held_reply_from_its_page_address(self) -> None:
        replies: list[tuple[int, str, Mapping[str, object]]] = []
        reads: list[tuple[str, str]] = []

        class Page(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                _ = self.rfile.read(int(self.headers["Content-Length"]))
                self.do_GET()

            def do_GET(self) -> None:
                reads.append((self.command, self.path))
                status, marker, fields = replies.pop(0) if len(replies) > 1 else replies[0]
                body = json.dumps(fields).encode()
                self.send_response(status)
                if marker:
                    self.send_header("X-Send-Hold", marker)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                _ = self.wfile.write(body)

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        _ = self.enterContext(patch.object(family_move_proof, "BOX_ADDRESS", "127.0.0.1"))
        server = self.enterContext(HTTPServer(("127.0.0.1", 0), Page))
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        hold = "a" * 24
        held = (202, "held", {"hold": hold})
        pending = (202, "pending", {"pending": True})

        def send() -> dict[str, object]:
            return family_move_proof.request(server, "/save", {"words": "Keep the layout."}, {})

        replies[:] = [held, pending, pending, (200, "", {"outcome": "saved"})]
        self.assertEqual(send(), {"outcome": "saved"})
        self.assertEqual(reads, [("POST", "/save"), *[("GET", f"{send_hold.HOLD_PATH}/{hold}")] * 3])
        replies[:] = [held, (404, "", {"reason": "This send was undone."})]
        with self.assertRaisesRegex(RuntimeError, "returned 404, expected 200"):
            _ = send()
        replies[:] = [(202, "", {"hold": hold})]
        with self.assertRaisesRegex(RuntimeError, "without the hold header"):
            _ = send()
        replies[:] = [pending]
        with self.assertRaisesRegex(RuntimeError, "has no reply after 0.2 seconds"):
            _ = family_move_proof.held_result(server, hold, limit=0.2)
