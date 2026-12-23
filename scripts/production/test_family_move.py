"""Test the move plan and the history that the List keeps."""
from __future__ import annotations

import io
import json
import os
from collections.abc import Mapping
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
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
from scripts.production import change_move, change_routing, family_move, family_move_proof, investigation, list_exchange, list_records, list_settings
from scripts.production import change_review, delivery_store, item_changes, record_store, staff, the_list, update_registration
from scripts.production.item_refs import Visible
from scripts.production.list_destination import ListDestination
from scripts.production.list_settings import Family, Route
from scripts.production.test_change_move import ANSWER, ASK, PICTURE, QUESTION, SLOT, row, table
from scripts.for_you.action import ActionListItem
from scripts.review_links import change_page, for_you, image_store, list_page, moved_saves, new_item_dialog, reply_tokens
from scripts.review_links import review_events, review_items, review_submissions, send_hold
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

    def test_investigations_keep_bug_destinations_history_and_writers(self) -> None:
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}))
        family = Family.INVESTIGATIONS
        owner = MORTY.id
        bug = investigation.InvestigationKind.BUG
        opened = investigation.write_record(owner, "Check the menu", "Which menu?", waiting_why="Check it.", kind=bug)
        read = investigation.write_record(owner, "Read the report", "Which report?\n\n" + new_item_dialog.MOCKUP_FIRST,
                                          waiting_why="Read it.", kind=bug)
        stored = investigation.write_record(owner, "Check the folder", "Which folder?", waiting_why="Check it.")
        for record in (read, stored):
            _ = investigation.review_action(owner, record.id, "read", "Keep the first one.",
                path=investigation.InvestigationReviewCopy(investigation.review_record_path(owner, record.id), record))
        keys = tuple(map(investigation.investigation_record_key, (opened, read, stored)))
        read_path = investigation.review_record_path(owner, read.id)
        archive = read_path.parent.parent / "archive"
        archive.mkdir(exist_ok=True)
        _ = read_path.rename(archive / read_path.name)
        original = {path: path.read_bytes() for path in investigation.review_record_paths(owner)}
        active = self.add("Check the menu")
        closed = the_list.close(owner, self.add("Previous report").id, "Finished.", source="nate")
        store = list_records.item_store(owner)
        with store.locked():
            the_list.save_item(store, replace(closed, reviews=(keys[0],)))
            the_list.save_item(store, replace(active, reviews=(keys[0],)))
        before = store.path(active.id).read_bytes()
        with self.assertRaisesRegex(family_move.MoveFault, f"{keys[1]}: no destination"):
            _ = family_move.make_plan(family)
        self.assertEqual(store.path(active.id).read_bytes(), before)
        before_item = the_list.link(owner, active.id, (keys[1],), source="nate")
        history = investigation.history_fields

        def without_reason(record: investigation.Investigation, report: list_records.ListReport) -> dict[str, object]:
            return {k: v for k, v in history(record, report).items() if k != "waiting_why"}

        with patch.object(investigation, "history_fields", without_reason), self.assertRaisesRegex(
                family_move.MoveFault, "missing waiting_why"):
            _ = family_move.make_plan(family)
        self.assertEqual(list_records.load(owner, active.id), before_item)
        plan = family_move.make_plan(family)
        self.assertEqual({r["key"]: r["item"] for r in plan.records},
                         {keys[0]: active.id, keys[1]: active.id, keys[2]: family_move.STORED})
        family_move.write_plan(plan)
        _ = family_move.inventory_path(family).write_text(json.dumps(family_move.inventory(plan)))
        pending = family_move.missing_words(plan)
        self.assertEqual(list(pending), [active.id])
        pending[active.id].save()
        self.assertFalse(family_move.missing_words(plan))
        after = list_records.load(owner, active.id)
        self.assertEqual([r.words for r in list_records.item_reports(after)], [opened.question, read.question])
        self.assertEqual(replace(after, report=before_item.report, later_reports=(), record_details={}), before_item)
        list_settings.write_routes(store.folder(), {family: Route.MOVED})
        for line in family_move.check(family):
            self.assertTrue(line.passed, line.faults)
        for path in original:
            self.assertEqual(investigation.read_review_record(path).state, investigation.InvestigationState.READ)
        self.assertEqual(investigation.records(owner), [])
        self.assertIn("Keep the first one.", investigation.load(owner, read.id).log[-1].words)
        self.assertEqual(investigation.mark_read(owner, read.id).state, investigation.InvestigationState.READ)
        self.assertEqual(investigation.mark_read(owner, stored.id).state, investigation.InvestigationState.READ)
        def duplicate(_: investigation.Investigation) -> ListDestination:
            raise AssertionError("The record already has an item.")

        filed = investigation.file_on_list(investigation.review_record_path(owner, opened.id), duplicate)
        self.assertEqual(filed.list_destination, ListDestination(owner, active.number))
        destination = ListDestination(owner, active.number)
        self.assertTrue(investigation.repair_list_source_mockup(owner, read.id, destination, write=True))
        self.assertEqual(investigation.list_evidence_record(keys[1]).question, "Which report?")
        investigation.set_waiting_why(owner, opened.id, "Check the size.")
        waiting = investigation.load(owner, opened.id)
        self.assertEqual(waiting.waiting_why, "Check the size.")
        investigation.change_waiting(waiting, "question", "Check the left menu.")
        investigation.record_review_log(owner, opened.id, "Compare the labels.")
        answered = investigation.answer(owner, opened.id, "Use the left menu.")
        self.assertEqual(answered.answer, "Use the left menu.")
        self.assertEqual([entry.words for entry in answered.log[:2]], ["question: Check the left menu.", "Compare the labels."])
        _ = investigation.review_action(owner, opened.id, "question", "Which label?")
        source = investigation.review_record_path(owner, opened.id)
        self.assertEqual(investigation.read_review_record(source).state, investigation.InvestigationState.OPEN)
        _ = investigation.answer(owner, opened.id, "Use File.")
        self.assertEqual(investigation.read_review_record(source).state, investigation.InvestigationState.ANSWER_READY)
        _ = investigation.mark_read(owner, opened.id, "Keep File.")
        _ = investigation.remove(owner, opened.id, caller=MORTY, members=staff.snapshot())
        final = investigation.load(owner, opened.id)
        self.assertEqual(final.review_presence, investigation.InvestigationReviewPresence.REMOVED)
        self.assertEqual(final.state, investigation.InvestigationState.READ)
        self.assertIn("Keep File.", final.log[-1].words)
        self.assertEqual(list_records.load(owner, active.id).state, active.state)
        for line in family_move.check(family):
            self.assertTrue(line.passed, line.faults)
        self.assertEqual({path: path.read_bytes() for path in original}, original)
        current = list_records.load(owner, active.id)
        details = current.record_details[keys[0]]
        damaged = replace(current, record_details={**current.record_details, keys[0]: {"at_move": details.get("at_move")}})
        with store.locked():
            the_list.save_item(store, damaged)
        self.assertIn("history check", [line.name for line in family_move.check(family) if not line.passed])
        list_settings.write_routes(store.folder(), {family: Route.SOURCE})
        self.assertEqual(investigation.load(owner, opened.id), opened)

    def test_investigation_answers_keep_the_source_signals_after_release(self) -> None:
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}))
        keeper = MORTY.id
        root = self.root / "reviews"
        family = Family.INVESTIGATIONS
        folder = list_records.folder(keeper)
        list_settings.write_model(folder, list_settings.Model.NEW)
        cases: list[tuple[Route, investigation.Investigation, str]] = []
        for route in (Route.SOURCE, Route.MOVED):
            for index, kind in enumerate((investigation.InvestigationKind.INVESTIGATION,
                                          investigation.InvestigationKind.BUG, investigation.InvestigationKind.BUG)):
                origin: new_item_dialog.SubmissionOrigin = new_item_dialog.NoReviewSubmission()
                if index == 2:
                    request = f"r6-{len(cases):032x}-bug-{keeper}"
                    origin = new_item_dialog.ReviewSubmission(request, "b" * 64, new_item_dialog.NoEvidence(), (),
                                                             reply_proof=reply_tokens.mint())
                record = investigation.write_record(keeper, f"Check menu {index}", "Which menu?", kind=kind,
                                                     waiting_why="Choose a menu.", submission=origin)
                item = self.add(record.title, item_type=list_records.ItemType(kind.value.capitalize()))
                _ = the_list.link(keeper, item.id, (investigation.investigation_record_key(record),), source="nate")
                cases.append((route, record, item.id))

        signals: list[tuple[str, str, tuple[str, ...], int, int, int]] = []
        for route in (Route.SOURCE, Route.MOVED):
            if route is Route.MOVED:
                plan = family_move.make_plan(family)
                family_move.write_plan(plan)
                for change in family_move.missing_words(plan).values():
                    change.save()
                list_settings.write_routes(folder, {family: route})
            for target, record, identity in cases:
                if target is not route:
                    continue
                with self.subTest(route=route, identity=identity):
                    answer = "Use the File menu."
                    before = list_records.load(keeper, identity)
                    for first in (True, False):
                        if isinstance(record.submission, new_item_dialog.ReviewSubmission):
                            self.assertEqual(review_submissions.answer(record.submission_scope, answer,
                                             record.submission.reply_token), first)
                        else:
                            _ = investigation.answer(keeper, record.id, answer)
                        current = list_records.load(keeper, identity)
                        if not first:
                            self.assertEqual(current, before)
                        before = current
                    exchange, = before.filed_exchanges
                    self.assertIsInstance(exchange.answer, list_exchange.ExchangeAnswer)
                    state = list_page.action_state(keeper, before)
                    tabs = tuple(row.tab for row in for_you.read(read_only=True, include_running_revision=False).open_rows
                                 if row.item == ActionListItem(before.number))
                    self.assertEqual(state["reply_chip"], "answered")
                    self.assertEqual(state["unread_answer"], "true")
                    detail = list_page.render_item_detail(root, list_page.ListRecord(keeper, before),
                        status=change_page.DeliveryStatus(root), review_records={}).decode()
                    visible, log = detail.split('<div class="list-log-fold"', 1)
                    replies = visible.split('<div data-unread-replies>', 1)[1].split('</section>', 1)[0]
                    self.assertIn(answer, replies)
                    self.assertIn(answer, log)
                    signals.append((state["reply_chip"], state["unread_answer"], tabs,
                                    detail.count(answer), replies.count(answer), log.count(answer)))
        self.assertEqual(signals[:3], signals[3:])

    def test_investigation_move_keeps_each_unread_answer_on_its_item(self) -> None:
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}))
        owner = MORTY.id
        family = Family.INVESTIGATIONS
        store = list_records.item_store(owner)
        members = staff.snapshot()
        visible: set[str] = set()
        cases: dict[str, tuple[list_records.ListItem, set[list_records.UnreadAnswerId]]] = {}
        for case in ("queued", "closed", "later read", "later closed reply", "two answers", "read", "hidden"):
            item = self.add(case, state=list_records.ItemState.QUEUED, item_type=list_records.ItemType.BUG)
            if case in ("closed", "later closed reply"):
                item = the_list.close(owner, item.id, "Finished.", source="nate")
            expected: set[list_records.UnreadAnswerId] = set()
            for index in range(2 if case == "two answers" else 1):
                request = f"r6-{item.number * 2 + index:032x}-bug-{owner}"
                submission = new_item_dialog.ReviewSubmission(request, "b" * 64, new_item_dialog.NoEvidence(), (),
                                                              reply_proof=reply_tokens.mint())
                record = investigation.write_record(owner, case, f"Which menu {index}?", waiting_why="Check it.",
                                                     kind=investigation.InvestigationKind.BUG, submission=submission)
                path = investigation.review_record_path(owner, record.id)
                scoped = new_item_dialog.read_submission_key(record.submission_scope)
                _ = investigation.answer_submission(path, scoped, f"Use menu {index}.", submission.reply_token, owner=owner)
                record = investigation.load(owner, record.id)
                key = investigation.investigation_record_key(record)
                item = replace(item, reviews=(*item.reviews, key))
                if case == "read":
                    _ = investigation.mark_read(owner, record.id)
                elif case == "hidden":
                    destination = ListDestination(owner, item.number)
                    _ = investigation.file_on_list(path, lambda _: destination)
                    item = replace(item, report=the_list.report_from_investigation(record, list_records.ReportKind.BUG, key))
                else:
                    visible.add(key)
                    expected.add(list_records.ReturnedAnswerId(f"submission/bug/{request}", "initial"))
                later = datetime.fromisoformat(record.answered) + timedelta(seconds=1)
                if case == "later read":
                    read = list_records.ItemChange(later, list_records.MarkedRead(), "nate")
                    item = replace(item, log=(*item.log, read), updated=later)
                if case == "later closed reply":
                    earlier = list_records.ReturnedAnswerId("question/other/Q2", "initial")
                    reply = list_records.ItemChange(later, list_records.ReturnedAnswer(earlier, "Another reply."), owner)
                    item = replace(item, log=(*item.log, reply), unread_since=later, updated=later)
                    expected.add(earlier)
            with store.locked():
                the_list.save_item(store, item)
            cases[case] = list_records.load(owner, item.id), expected
        sources = {path: path.read_bytes() for path in investigation.review_record_paths(owner)}
        queue, entries = review_items.next_queue("investigation", MORTY, False, members)
        self.assertCountEqual([entry.key for entry in entries], visible)
        stamps = the_list.handoff_index_path().with_suffix(".stamps")
        _ = stamps.write_text("{}")
        plan = family_move.make_plan(family)
        self.assertEqual(stamps.read_text(), "{}")
        family_move.write_plan(plan)
        before = family_move.inventory(plan)
        _ = family_move.inventory_path(family).write_text(json.dumps(before))
        self.assertEqual([row["item"] for row in plan.records if row.get("unread")],
                         [item.id for item, expected in cases.values() for answer in expected
                          if isinstance(answer, list_records.ReturnedAnswerId) and answer.source_key.startswith("submission/")])
        for write in family_move.missing_words(plan).values():
            write.save()
        after = family_move.inventory(plan)
        self.assertFalse(family_move.missing_words(plan))
        self.assertEqual(family_move.inventory(plan), after)
        list_settings.write_routes(store.folder(), {family: Route.MOVED})
        moved_queue, moved = review_items.next_queue("investigation", MORTY, False, members)
        self.assertEqual(queue, moved_queue)
        self.assertCountEqual(entries, moved)
        for case, (old, expected) in cases.items():
            with self.subTest(case=case):
                saved = list_records.load(owner, old.id)
                self.assertEqual((saved.state, saved.owner, saved.closed, saved.marks),
                                 (old.state, old.owner, old.closed, old.marks))
                self.assertEqual(list_records.unread_answer_ids(saved), expected, saved.filed_exchanges)
                self.assertEqual(saved.log[:len(old.log)], old.log)
                self.assertEqual(len(saved.log) - len(old.log), len(expected - list_records.unread_answer_ids(old)))
                if expected:
                    read = the_list.mark_read(owner, saved.id, source="nate")
                    self.assertFalse(list_records.unread_answer_ids(read))
                else:
                    self.assertEqual(saved.unread_since, old.unread_since)
        self.assertEqual({path: path.read_bytes() for path in sources}, sources)

        self.assertFalse(review_items.next_queue("investigation", MORTY, False, members)[1])

    def test_read_command_keeps_a_newer_answer_on_the_same_closed_item(self) -> None:
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "CODEX_THREAD_ID": MORTY.current_session}))
        owner = MORTY.id
        family = Family.INVESTIGATIONS
        store = list_records.item_store(owner)
        item = the_list.close(owner, self.add("Menu", item_type=list_records.ItemType.BUG).id, "Done.", source="nate")
        keys: list[str] = []
        for index in range(2):
            request = f"r6-{index:032x}-bug-{owner}"
            submission = new_item_dialog.ReviewSubmission(request, "b" * 64, new_item_dialog.NoEvidence(), (),
                                                          reply_proof=reply_tokens.mint())
            record = investigation.write_record(owner, "Menu", f"Which menu {index}?", waiting_why="Check it.",
                                                 kind=investigation.InvestigationKind.BUG, submission=submission)
            path = investigation.review_record_path(owner, record.id)
            scoped = new_item_dialog.read_submission_key(record.submission_scope)
            _ = investigation.answer_submission(path, scoped, f"Menu {index}.", submission.reply_token, owner=owner)
            keys.append(investigation.investigation_record_key(record))
        with store.locked():
            the_list.save_item(store, replace(item, reviews=tuple(keys)))
        plan = family_move.make_plan(family)
        family_move.write_plan(plan)
        for write in family_move.missing_words(plan).values():
            write.save()
        list_settings.write_routes(store.folder(), {family: Route.MOVED})
        for key, remaining in ((keys[0], keys[1:]), (keys[0], keys[1:]), (keys[1], [])):
            with self.subTest(key=key):
                self.assertEqual(investigation.main(["read", "--owner", owner, "--id", key.split("/")[-1]]), 0)
                saved = list_records.load(owner, item.id)
                self.assertEqual((saved.state, saved.owner, saved.closed), (item.state, item.owner, item.closed))
                queue = review_items.next_queue("investigation", MORTY, False, staff.snapshot())[1]
                self.assertEqual([entry.key for entry in queue], remaining)
                self.assertEqual(len(list_records.unread_answer_ids(saved)), len(remaining))

    def test_interrupted_filings_resume_on_the_original_items(self) -> None:
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}))
        owner = MORTY.id
        family = Family.INVESTIGATIONS
        folder = list_records.folder(owner)
        list_settings.write_model(folder, list_settings.Model.NEW)
        members = staff.snapshot()
        command = (owner, "Study the menu", "Check the menu size.", "Choose a size.", members)
        number = ""
        with self.assertRaises(InterruptedError), the_list.file_cli_investigation(*command) as number:
            raise InterruptedError(number)
        report = investigation.load(owner, number)
        destination = report.list_destination
        assert isinstance(destination, ListDestination)
        study = f"L{destination.number}"
        request = f"r6-{'a' * 32}-bug-{owner}"
        submission = new_item_dialog.ReviewSubmission(request, "b" * 64, new_item_dialog.NoEvidence(), (),
                                                      reply_proof=reply_tokens.mint())
        bug = investigation.write_record(owner, "Fix the menu", "Fix the width.", waiting_why="Check it.",
                                         kind=investigation.InvestigationKind.BUG, submission=submission)
        path = investigation.review_record_path(owner, bug.id)
        item = self.add(bug.title, state=list_records.ItemState.NEW, item_type=list_records.ItemType.BUG)
        _ = the_list.link(owner, item.id, (investigation.investigation_record_key(bug),), source="nate")
        plan = family_move.make_plan(family)
        proof = Proof()
        trial = family_move_proof.InvestigationRequests.before_move(owner, item.id)
        family_move.write_plan(plan)
        for change in family_move.missing_words(plan).values():
            change.save()
        list_settings.write_routes(folder, {family: Route.MOVED})
        trial.replay(proof, "release")
        family_move_proof.investigation_links(plan, proof)
        self.assertTrue(proof.passed)
        before = {row.item.id for row in list_records.scan_list_records()}
        with the_list.file_cli_investigation(*command) as repeated:
            self.assertEqual(repeated, study)
        self.assertEqual({row.item.id for row in list_records.scan_list_records()}, before)
        self.assertIs(investigation.load(owner, number).cli_output, investigation.CliFilingOutput.NONE)
        current = investigation.read_review_record(path)
        self.assertIs(current.state, investigation.InvestigationState.OPEN)
        changed = replace(submission, assignment=new_item_dialog.ChosenAssignee(DWIGHT.id))
        investigation.write_review_submission(path, current, changed)
        self.assertEqual(investigation.find_review_submission(owner, bug.kind, request),
                         (path, investigation.load(owner, bug.id)))
        self.assertEqual(investigation.load(owner, bug.id).submission, changed)
        family_move_proof.start_workflows(plan, proof)
        self.assertTrue(proof.passed)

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
            moved_fields=frozenset({"description"}), records=lambda _: ((key, source, False) for key in keys),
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
