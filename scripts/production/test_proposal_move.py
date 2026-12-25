"""Test the move of proposals and the writers that use the saved map."""
from __future__ import annotations

import base64
import io
import json
import os
import re
from collections.abc import Sequence
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import cast, override
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from scripts.agents.remote import local_machine
from scripts.console_text.test_support import accepting_console_text
from scripts.lib import urgency
from scripts.lint.memory_test_support import write_config_fixture
from scripts.list_stop import admission, list_stop
from scripts.prioritize import renumber
from scripts.prioritize.tests.test_renumber import GOALS, issue_text
from scripts.production import obsolete_records, proposal_move, proposals_folder, proposals_table
from scripts.production import family_move, investigation, issues, list_exchange, list_records, list_settings, new_records, proposal_issue
from scripts.production import record_store, staff, the_list, unit_names
from scripts.production.list_records import ItemState, ListItem, ListReport, ReportKind
from scripts.production.list_settings import Family, Route
from scripts.review_links import change_page, decision_items, moved_saves, new_item_dialog, question_record, reply_proofs, reply_tokens, review_events
from scripts.review_links import review_actions, review_items, review_link, review_page, review_submissions, send_hold
from scripts.review_links.test_review_submissions import PNG
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture
from scripts.review_links.list_page_test_support import MORTY, NOW, OTHER, OWNER, ListPageFixture
from scripts.style import style_config, style_proposals

FAMILY = Family.PROPOSALS
UNIT = staff.StaffId("df641d78-71ed-410e-9647-a66393b405dd")
TODAY = NOW.date()
CURRENT = "Proposed ranking:\n\n<!-- style-decision:start -->\nTwo examples\n<!-- style-decision:end -->"
EARLIER = CURRENT.replace("Two examples", "One example")


class ProposalMoveTests(ListPageFixture):
    folder: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "REVIEW_LINKS_HOST": "127.0.0.1"}))
        self.enterContext(accepting_console_text())
        self.folder = self.root / "rust/hanadocs/issues"
        self.folder.mkdir(parents=True)
        document = self.root / "production.md"
        _ = document.write_text(f"- **Proposals:** {self.folder}\n- **Improvement queue:** {self.root / 'queue.md'}\n")
        owner = replace(OWNER, doc=staff.LiveDoc(local_machine(), document))
        unit = staff.StaffRow(UNIT, "unit", unit_names.name("names"), staff.ReportsTo(owner.id), current_session=UNIT,
                              unit_type=staff.UnitDetails("direct"))
        _ = staff.record_path().write_text(staff.StaffSnapshot((MORTY, owner, OTHER, unit)).encode())
        _ = (self.root / "config/producer_map.conf").write_text("")

    def source(self, name: str, *, held: str = "", closed: bool = False, extra: str = "",
               history: tuple[str, ...] = (), undated: str = "") -> tuple[Path, ListItem]:
        path = self.folder / f"{name}.md"
        key = f"proposal/{path}"
        item = self.add(name, ItemState.NEW, item_type=list_records.ItemType.PROPOSAL)
        _ = the_list.link(MORTY.id, item.id, (key,), source="nate")
        if closed:
            _ = the_list.close(MORTY.id, item.id, "No change", source="nate")
        if held:
            store = list_records.item_store(MORTY.id)
            fields, body = store.read(item.id)
            fields["report"] = json.dumps([ReportKind.PROPOSAL, key, held])
            store.write(item.id, fields, body)
        events = tuple(review_events.ReviewLog(NOW, "nate", words) for words in history)
        rows = [json.dumps(row) for row in review_events.rows(events)]
        if undated:
            rows.append(json.dumps({"who": "nate", "words": undated}))
        log = "review_log:\n" + "".join(f"  - {row}\n" for row in rows) if rows else ""
        _ = path.write_text(
            f"---\nproposal_id: P{item.number}\nproduction_id: {OWNER.id}\nproposed_by: {OWNER.id}\n"
            + "tags: [issue, proposal]\nstatus: open\nstage: backlog\nproject: hana\nbacklog_impact: 3\n"
            + f"style_rule: {name}\nstyle_crate: alpha\nstyle_rule_blob: original\nstyle_count: 2\n"
            + f"{extra}{log}---\n\n{CURRENT}\n")
        return path, list_records.load(MORTY.id, item.id)

    def move_records(self) -> family_move.Plan:
        plan = family_move.make_plan(FAMILY)
        family_move.write_plan(plan)
        _ = family_move.inventory_path(FAMILY).write_text(json.dumps(family_move.inventory(plan)))
        for write in family_move.missing_words(family_move.read_plan(FAMILY)).values():
            write.save()
        self.assertFalse(list_settings.is_moved(FAMILY))
        list_settings.write_routes(list_records.folder(MORTY.id), {FAMILY: Route.MOVED})
        return plan

    def test_text_groups_keep_the_item_and_old_links(self) -> None:
        missing = f"proposal/{self.folder / 'removed.md'}"
        old = the_list.link(MORTY.id, self.add("Removed").id, (missing,), source="nate")
        cases = (
            (self.source("Current", held=CURRENT, extra="category: idea\nstyle_rules: [names, cases]\nstyle_findings: [a, b]\n"), CURRENT),
            (self.source("Title", closed=True, extra=f"unit: {UNIT}\napproved_by: user\napproved_in: {OWNER.id}\n"), CURRENT),
            (self.source("Closed", held=EARLIER, closed=True, extra="style_answer: declined\nstyle_answer_words: Keep this\n"), EARLIER),
            (self.source("New", held=EARLIER), CURRENT),
        )
        originals = {path: path.read_bytes() for (path, _), _ in cases}
        plan = self.move_records()
        self.assertEqual({row["key"] for row in plan.records}, {f"proposal/{path}" for path in originals})
        self.assertEqual({Path(row["path"]).stem: row["group"] for row in plan.records},
                         {"Current": "current", "Title": "title only", "Closed": "earlier closed", "New": "earlier open"})
        self.assertEqual(moved_saves.destination(missing), list_records.ScannedListRow(MORTY.id, old))
        for (path, before), words in cases:
            with self.subTest(path=path):
                key = f"proposal/{path}"
                saved = list_records.load(MORTY.id, before.id)
                self.assertEqual(moved_saves.destination(key), list_records.ScannedListRow(MORTY.id, saved))
                self.assertEqual(saved.report, ListReport(ReportKind.PROPOSAL, key, words))
                fields = {"proposed_by": [OWNER.id], "project": ["hana"], "backlog_impact": ["3"],
                          "style_rule": [path.stem], "style_crate": ["alpha"], "style_rule_blob": ["original"],
                          "style_count": ["2"]}
                if path.stem == "Current":
                    fields.update(category=["idea"], style_rules=["names", "cases"], style_findings=["a", "b"])
                if path.stem == "Title":
                    fields.update(unit=[UNIT], approved_by=["user"], approved_in=[OWNER.id])
                if path.stem == "Closed":
                    fields.update(style_answer=["declined"], style_answer_words=["Keep this"])
                self.assertEqual(saved.record_details, {key: {"fields": fields}})
                self.assertEqual(saved, replace(before, report=saved.report, record_details=saved.record_details))
                self.assertEqual(path.read_bytes(), originals[path])
        for check in family_move.check(FAMILY):
            self.assertTrue(check.passed, check)
        for before in (item for (_, item), _ in cases if item.state is not ItemState.CLOSED):
            _ = the_list.update(MORTY.id, before.id, {"title": f"{before.title} later"}, source="nate")
        for check in family_move.check(FAMILY):
            self.assertTrue(check.passed, check)
        members = staff.snapshot()
        cards = review_items.proposal_items(members, (), include_registered=True)
        opened = [(f"proposal/{path}", before) for (path, before), _ in cases if before.state is not ItemState.CLOSED]
        self.assertCountEqual([(card.key, card.title) for card in cards],
                              [(key, f"{before.title} later") for key, before in opened])
        for key, before in opened:
            with self.subTest(key=key):
                card, = review_items.records_by_key(self.root, key, members)
                self.assertEqual((card.key, card.title), (key, f"{before.title} later"))
                saved = list_records.load(MORTY.id, before.id)
                self.assertEqual(moved_saves.link(key, Mock(spec=review_page.ReviewSnapshot)),
                                 moved_saves.studio_url(list_records.ScannedListRow(MORTY.id, saved)))

    def test_proposal_move_leaves_found_answer_for_recovery(self) -> None:
        from scripts.production.test_list_questions import WORK

        path, item = self.source("Interrupted")
        folder = list_records.folder(MORTY.id)
        list_settings.write_model(folder, list_settings.Model.NEW)
        parent = MORTY.id, item.id
        question = the_list.found_work(*parent, OWNER, WORK, request="ask")
        write, = family_move.missing_words(family_move.make_plan(FAMILY)).values()
        choice = list_records.FoundWorkAnswer.START
        with (patch.object(record_store.NumberedRecords, "write", side_effect=OSError("Interrupted write")),
              self.assertRaisesRegex(OSError, "Interrupted write")):
            _ = the_list.answer_question(*parent, question.question_id, choice, "Use Studio.", "answer")
        claim = folder / f".found-work-{item.id}-{question.question_id}"
        original = claim.read_bytes()
        write.save()
        self.assertEqual(claim.read_bytes(), original)
        saved = list_records.load(*parent)
        self.assertEqual(saved.agent_questions, (question,))
        key = f"proposal/{path}"
        self.assertEqual(saved.record_details[key], proposal_issue.proposal_details(path.read_text()))
        self.assertEqual(list_records.report_with_key(saved, key), ListReport(ReportKind.PROPOSAL, key, CURRENT))

        the_list.recover_found_answers()
        self.assertFalse(claim.exists())
        recovered = list_records.load(*parent)
        answer = recovered.agent_questions[0].status
        assert isinstance(answer, list_records.AgentQuestionAnswer)
        child, = [row for row in the_list.records(MORTY.id, include_closed=True) if row.id != item.id]
        self.assertEqual((answer.answer, answer.words, answer.number), (choice, "Use Studio.", child.number))
        self.assertEqual(recovered.record_details, saved.record_details)
        self.assertEqual(list_records.report_with_key(recovered, key), list_records.report_with_key(saved, key))

    def test_history_keeps_the_item_reply_and_excludes_the_move(self) -> None:
        history = ("feedback sent: Keep the names", "Decline: No change")
        path, before = self.source("History", history=("moved to List item 1", history[0]), undated=history[1])
        additional = "Decline: Other names"
        entry = json.dumps({"who": "nate", "words": additional})
        _ = path.write_text(path.read_text().replace("\n---\n", f"\n  - {entry}\n---\n"))
        reply = list_exchange.FiledExchange(list_exchange.Source.LIST, f"proposal/{path}", "earlier",
            list_exchange.Direction.QUESTION_TO_NATE, "Which names?", list_exchange.TimeNotRecorded.ABSENT,
            OWNER.id, list_exchange.Nate.USER, list_exchange.ExchangeAnswer("Both", NOW, list_exchange.AnswerRead.READ))
        store = list_records.item_store(MORTY.id)
        fields, body = store.read(before.id)
        prior = replace(reply, exchange_id="prior", question=history[0], asked_at=NOW, asker=list_exchange.Nate.USER,
                        answer=list_exchange.QuestionWithoutAnswer.CLOSED, answerer=OWNER.id)
        store.write(before.id, {**fields, "filed_exchanges": list_exchange.encode((reply, prior))}, body)
        same_time = ("feedback sent: First", "feedback sent: Second")
        other_path, other = self.source("Same time", history=same_time)
        second = replace(prior, source_key=f"proposal/{other_path}", question=same_time[1])
        other_fields, other_body = store.read(other.id)
        store.write(other.id, {**other_fields, "filed_exchanges": list_exchange.encode((second,))}, other_body)
        _ = self.move_records()
        combined = list_records.load(MORTY.id, other.id).filed_exchanges
        self.assertIn(second, combined)
        self.assertCountEqual([entry.question for entry in combined], same_time)
        saved = list_records.load(MORTY.id, before.id)
        self.assertIn(reply, saved.filed_exchanges)
        self.assertCountEqual([(row.question, row.asker, row.asked_at) for row in saved.filed_exchanges if row != reply],
                              [(history[0], list_exchange.Nate.USER, NOW),
                               (additional, list_exchange.Nate.USER, list_exchange.TimeNotRecorded.ABSENT),
                               (history[1], list_exchange.Nate.USER, list_exchange.TimeNotRecorded.ABSENT)])

        next_words = "feedback sent: Keep both"
        self.assertTrue(proposal_issue.record_review(path, next_words, review_events.NoMark(), TODAY))
        updated = list_records.load(MORTY.id, before.id).filed_exchanges
        self.assertEqual(updated[:-1], saved.filed_exchanges)
        self.assertEqual(updated[-1].question, next_words)
        self.assertNotIn(updated[-1].exchange_id, {row.exchange_id for row in saved.filed_exchanges})

    def test_changed_source_and_unknown_history_stop_before_the_first_write(self) -> None:
        self.prepare_stop()
        first_path, first = self.source("First", held=EARLIER)
        path, last = self.source("Last", history=("feedback sent: Keep this",))
        approved = self.root / "approved.json"
        family_move.write_map(family_move.make_plan(FAMILY), approved)
        original = path.read_text()
        first_bytes = first_path.read_bytes()
        store = list_records.item_store(MORTY.id)
        first_fields, first_body = store.read(first.id)
        changed_report = json.dumps([ReportKind.PROPOSAL, f"proposal/{first_path}", "Keep these words."])
        changed_fields = {**first_fields, "report": changed_report}
        store.write(first.id, changed_fields, first_body)
        files = (first_path, path, store.path(first.id), store.path(last.id), approved)
        snapshots = {file: file.read_bytes() for file in files}
        with self.assertRaisesRegex(family_move.MoveFault, first.id):
            _ = family_move.move(FAMILY, approved)
        self.assertFalse(admission.is_stopped())
        self.assertIsNone(admission.read())
        self.assertFalse((self.root / "backups").exists())
        self.assertEqual({file: file.read_bytes() for file in files}, snapshots)
        store.write(first.id, first_fields, first_body)
        write_stop = admission.write

        def edit_at_stop(record: admission.StopRecord) -> None:
            write_stop(record)
            if record.state is admission.StopState.STOPPED:
                store.write(first.id, changed_fields, first_body)

        with patch.object(admission, "write", edit_at_stop), self.assertRaisesRegex(family_move.MoveFault, first.id):
            _ = family_move.move(FAMILY, approved)
        self.assertFalse(admission.is_stopped())
        self.assertEqual({file: file.read_bytes() for file in files}, snapshots)
        store.write(first.id, first_fields, first_body)

        for change, reason in (("Unknown: Keep this", "Unknown"), ("feedback sent: Change this", "digest")):
            with self.subTest(change=change):
                _ = path.write_text(original.replace("feedback sent: Keep this", change))
                with self.assertRaisesRegex(ValueError, reason):
                    _ = family_move.move(FAMILY, approved)
                self.assertEqual(list_records.load(MORTY.id, first.id), first)
                self.assertEqual(list_records.load(MORTY.id, last.id), last)
                self.assertEqual(first_path.read_bytes(), first_bytes)
                self.assertFalse(list_settings.is_moved(FAMILY))

        _ = path.write_text(original)
        fields, body = store.read(last.id)
        read_records = obsolete_records.old_records

        def change_after_scan() -> obsolete_records.OldRecords:
            records = read_records()
            if records.rows[first.id].item.title == first.title:
                store.write(first.id, {**first_fields, "title": "Changed during the scan"}, first_body)
            return records

        with patch.object(obsolete_records, "old_records", change_after_scan), self.assertRaises(family_move.MoveFault):
            _ = family_move.move(FAMILY, approved)
        self.assertFalse(admission.is_stopped())
        self.assertEqual(list_records.load(MORTY.id, first.id), replace(first, title="Changed during the scan"))
        self.assertEqual(list_records.load(MORTY.id, last.id), last)
        store.write(first.id, first_fields, first_body)
        backup = list_stop.ListStop.back_up

        def change_during_backup(stop: list_stop.ListStop, files: Sequence[Path] = ()) -> None:
            store.write(last.id, {**fields, "title": "Changed before backup"}, body)
            backup(stop, files)

        with (patch.object(list_stop.ListStop, "back_up", change_during_backup),
              self.assertRaisesRegex(family_move.MoveFault, last.id)):
            _ = family_move.move(FAMILY, approved)
        self.assertFalse(admission.is_stopped())
        self.assertEqual(list_records.load(MORTY.id, first.id), first)
        self.assertEqual(list_records.load(MORTY.id, last.id), replace(last, title="Changed before backup"))
        conflict = list_exchange.FiledExchange(list_exchange.Source.LIST, f"proposal/{path}", "proposal-1",
            list_exchange.Direction.ANSWER_TO_NATE, "feedback sent: Remove this", NOW, list_exchange.Nate.USER,
            list_exchange.UNRECORDED_ANSWERER, list_exchange.QuestionWithoutAnswer.CLOSED)
        store.write(last.id, {**fields, "filed_exchanges": list_exchange.encode((conflict,))}, body)
        with self.assertRaisesRegex(ValueError, "disagree"):
            _ = family_move.move(FAMILY, approved)
        self.assertEqual(list_records.load(MORTY.id, first.id), first)
        self.assertEqual(list_records.load(MORTY.id, last.id).filed_exchanges, (conflict,))

        store.write(first.id, {**first_fields, "title": "New title only"}, first_body)
        store.write(last.id, {**fields, "title": "Changed before the stop"}, body)
        self.assertTrue(family_move.move(FAMILY, approved))
        self.assertTrue(family_move.release(FAMILY))
        replaced = list_records.load(MORTY.id, first.id)
        self.assertEqual(replaced.title, "New title only")
        self.assertEqual(replaced.report, ListReport(ReportKind.PROPOSAL, f"proposal/{first_path}", CURRENT))
        moved = list_records.load(MORTY.id, last.id)
        self.assertEqual(moved.title, "Changed before the stop")
        self.assertEqual(moved.filed_exchanges[0].question, "feedback sent: Keep this")

    def test_map_stops_on_an_earlier_edition_outside_new_and_closed(self) -> None:
        path, item = self.source("Unexpected", held=EARLIER)
        store = list_records.item_store(MORTY.id)
        fields, body = store.read(item.id)
        for state in (ItemState.QUEUED, ItemState.WORKING, ItemState.DELIVERED, ItemState.ANSWERED, ItemState.SCHEDULED):
            with self.subTest(state=state):
                with self.assertRaises(ValueError) as fault:
                    if state is ItemState.SCHEDULED:
                        _ = proposal_move.group(replace(item, state=state), f"proposal/{path}", path)
                    else:
                        store.write(item.id, {**fields, "state": state}, body)
                        _ = family_move.make_plan(FAMILY)
                self.assertIn(f"proposal/{path}", str(fault.exception))
                self.assertIn(state.value, str(fault.exception))

    def prepare_stop(self) -> None:
        _ = write_config_fixture(self.root / "config/list_stop.conf", (
            f"drain_limit_seconds=1\nwait_poll_seconds=0.02\nbackup_folder={self.root / 'backups'}\n"
            f"store.list={self.root / 'state'}\nleave_out.list=*.lock list-stop.json\n"))
        admission.prepare()

    def test_map_counts_each_state_and_names_small_groups(self) -> None:
        self.prepare_stop()
        current, _ = self.source("Current", held=CURRENT)
        for number in range(5):
            _ = self.source(f"Title {number}", closed=number < 3)
        target = self.root / "map.json"
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(family_move.main(["map", FAMILY, "--out", str(target)]), 0)
        self.assertEqual(output.getvalue().splitlines()[0], "6 lines, 6 destinations, 0 new items")
        self.assertIn(f"proposal/{current}", output.getvalue())
        self.assertIn("title only", output.getvalue())
        self.assertTrue(family_move.move(FAMILY, target))
        self.assertTrue(family_move.release(FAMILY))
        for document in (target, family_move.report_path(FAMILY)):
            with self.subTest(document=document):
                groups = cast(dict[str, dict[str, object]], json.loads(document.read_text())["groups"])
                self.assertEqual(groups["current"]["keys"], [f"proposal/{current}"])
                self.assertEqual(groups["title only"]["count"], 5)
                self.assertEqual(groups["title only"]["states"], {"Closed": 3, "New": 2})
                self.assertFalse(groups["title only"].get("keys"))

    def test_check_reads_pending_delivery_and_undo_without_sending(self) -> None:
        details = new_item_dialog.ReviewSubmission("saved-request", "a" * 64, new_item_dialog.NoEvidence(), ())
        submission = json.dumps(new_item_dialog.stored_submission(details))
        path, item = self.source("Saved", extra=f"review_submission: {submission}\n")
        scoped = new_item_dialog.submission_key(new_item_dialog.SubmissionKind.PROPOSAL, OWNER.id,
                                                f"P{item.number}", details.request_id)
        self.prepare_stop()
        approved = self.root / "approved.json"
        family_move.write_map(family_move.make_plan(FAMILY), approved)
        store = list_records.item_store(MORTY.id)
        fields, body = store.read(item.id)
        other = new_item_dialog.submission_key(new_item_dialog.SubmissionKind.PROPOSAL, OWNER.id,
                                               f"P{item.number}", "other-request")
        report = json.dumps([ReportKind.PROPOSAL, f"proposal/{path}", CURRENT, other])
        store.write(item.id, {**fields, "report": report}, body)
        original_files = {file: file.read_bytes() for file in (path, store.path(item.id), approved)}
        with self.assertRaises(ValueError) as fault:
            _ = family_move.move(FAMILY, approved)
        self.assertIn(scoped, str(fault.exception))
        self.assertIn(other, str(fault.exception))
        self.assertEqual({file: file.read_bytes() for file in original_files}, original_files)
        store.write(item.id, fields, body)
        with redirect_stdout(io.StringIO()):
            self.assertTrue(family_move.move(FAMILY, approved))
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        holds = send_hold.Holds(root / send_hold.HOLD_FOLDER, send_hold.replay_to("127.0.0.1", 1))
        self.addCleanup(holds.stop_when_idle, 1.0)
        missing = self.folder / "No delivery.md"
        absent = f"submission/proposal/{OWNER.id}/P901/no-delivery"
        no_hold = f"submission/proposal/{OWNER.id}/P902/no-hold"
        request = details.request_id
        for reply_key, valid in ((other, False), (scoped, True)):
            with self.subTest(reply_key=reply_key):
                record = change_page.StoredReviewMessage(
                    saved=True, source=str(path), owner=OWNER.id, message="Keep these", row=request,
                    submission_request=request, scoped_reply={"key": reply_key, "exchange": "a" * 64})
                page = change_page.ReviewMessagePage(path, self.folder, (request,), "", record)
                _ = status.begin(page, request, "verdict", "Keep these", recipients=(OWNER.id,))
                delivery_path = status.path(page, request)
                saved = delivery_path.read_bytes()
                with redirect_stdout(io.StringIO()):
                    results = family_move.check(FAMILY, before_route=True)
                line, = [result for result in results if result.name == "saved sends"]
                self.assertEqual(line.expected, 2)
                self.assertEqual(line.passed, valid, line)
                if not valid:
                    self.assertIn(reply_key, str(line.faults))
                self.assertEqual(delivery_path.read_bytes(), saved)
                status.discard_studio_delivery(page, request)
        cases = (
            (path, f"proposal/{path}", f"proposal/{path}", True),
            (path, scoped, scoped, True),
            (missing, f"proposal/{missing}", f"proposal/{self.folder / 'No hold.md'}", False),
            (self.folder / "Missing request.md", absent, no_hold, False),
        )
        for count, (delivery, key, held, valid) in enumerate(cases, 1):
            record = change_page.StoredReviewMessage(saved=True, source=str(delivery), owner=OWNER.id, message="Keep these", row=key)
            if key == scoped:
                record["scoped_reply"] = {"key": scoped, "exchange": "a" * 64}
            page = change_page.ReviewMessagePage(delivery, self.folder, (key,), "", record)
            _ = status.begin(page, key, "verdict", "Keep these", recipients=(OWNER.id,))
            body = urlencode({"row": held, "outcome": "feedback", "feedback": "Keep both"})
            _ = holds.hold(review_page.PAGE_PATH, {}, body.encode(), 600)
            original = {file: file.read_bytes() for file in root.rglob("*") if file.is_file()}
            with redirect_stdout(io.StringIO()):
                results = family_move.check(FAMILY, before_route=not list_settings.is_moved(FAMILY))
            line, = [result for result in results if result.name == "saved sends"]
            self.assertEqual(line.passed, valid, line)
            self.assertEqual(line.expected, 2 * count)
            if valid:
                self.assertEqual(line.found, 2 * count)
                if key == scoped:
                    with redirect_stdout(io.StringIO()):
                        self.assertTrue(family_move.release(FAMILY))
                    self.assertEqual(moved_saves.destination(scoped),
                                     list_records.ScannedListRow(MORTY.id, list_records.load(MORTY.id, item.id)))
                    released, = [row for row in family_move.check(FAMILY) if row.name == "saved sends"]
                    self.assertEqual(released, line)
            else:
                self.assertEqual(line.found, 4)
                self.assertIn(key, str(line.faults))
                self.assertIn(held, str(line.faults))
            self.assertEqual({file: file.read_bytes() for file in root.rglob("*") if file.is_file()}, original)

    def test_ordinary_issue_start_and_close_use_the_file_on_both_routes(self) -> None:
        for route in (Route.SOURCE, Route.MOVED):
            with self.subTest(route=route):
                list_settings.write_routes(list_records.folder(MORTY.id), {FAMILY: route})
                path = self.folder / "Ordinary.md"
                _ = path.write_text("---\ntags: [issue]\nstatus: open\nstage: backlog\n---\nKeep the body.\n")
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(proposal_issue.main(["start", str(path)]), 0)
                    self.assertIn("stage: active", path.read_text())
                    self.assertEqual(proposal_issue.main(["close", str(path), "--reason", "Finished"]), 0)
                self.assertIn("stage", output.getvalue())
                self.assertIn("status: closed", path.read_text())
                self.assertTrue(path.read_text().endswith("Keep the body.\n"))

    def test_unrelated_edit_preserves_the_proposal_values(self) -> None:
        list_settings.write_routes(list_records.folder(MORTY.id), {FAMILY: Route.MOVED})
        values = ["[a, b]", '"names"', "label: value", "# heading", "", "first\nsecond"]
        for index, value in enumerate(values):
            with self.subTest(value=value):
                facts = new_records.ProposalDetails(fields={"proposed_by": [OWNER.id], "style_rules": [value],
                                                          "style_answer_words": [value]}, waiting_why=value)
                issue = proposal_issue.NewProposal(OWNER.id, f"Names {index}", "Body", facts,
                                                   list_records.ItemType.ENHANCEMENT).file()
                _ = proposal_issue.edit(issue.path, {"project": "changed"}, TODAY)
                item = list_records.load(MORTY.id, issue.path.stem)
                expected = {**facts, "fields": {**facts["fields"], "project": ["changed"]}}
                self.assertEqual(item.record_details[f"proposal/{OWNER.id}/{item.id}"], expected)

    def test_open_proposals_and_ranking_use_the_active_store(self) -> None:
        path, first = self.source("Old")
        removed, closing = self.source("Closing")
        for file, item, proposer in ((path, first, UNIT), (removed, closing, "names")):
            _ = file.write_text(file.read_text().replace(f"production_id: {OWNER.id}\n", "")
                                .replace(f"proposed_by: {OWNER.id}", f"proposed_by: {proposer}"))
            _ = the_list.update(MORTY.id, item.id, {"owner": OTHER.id}, source="nate")
        document = self.root / "production.md"
        sources: list[Path] = []
        self.assertCountEqual([row.path for row in proposals_folder.open_proposals(document, sources=sources)], [path, removed])
        self.assertIn(path, sources)
        _ = self.move_records()
        self.assertCountEqual([row.value("proposal_id") for row in proposals_folder.open_proposals(document)],
                              [first.id, closing.id])
        _ = proposal_issue.edit(removed, {"status": "closed"}, TODAY)
        added = proposal_issue.NewProposal(OWNER.id, "Added", "New body", {"fields": {"proposed_by": [OWNER.id]}},
                                           list_records.ItemType.PROPOSAL).file()
        _ = proposal_issue.NewProposal(OTHER.id, "Other", "Other body", {"fields": {"proposed_by": [OTHER.id]}},
                                       list_records.ItemType.PROPOSAL).file()
        ranking = "goal 1 - Ship Hana · alignment ⭐⭐ · impact ⭐⭐⭐ · urgency ⭐ · effort ⭐"
        self.assertTrue(proposal_issue.fill_ranking(path, ranking))
        sources.clear()
        rows = proposals_folder.open_proposals(document, sources=sources)
        self.assertCountEqual([row.value("proposal_id") for row in rows], [first.id, added.path.stem])
        self.assertIn(list_records.item_store(MORTY.id).path(first.id), sources)
        self.assertIn(added.path, sources)
        self.assertNotIn(path, sources)
        selected, = proposals_folder.proposal_issues(document, select=lambda issue: issue.value("style_rule") == "Old")
        self.assertNotEqual(proposals_table.proposal_score(selected), proposals_table.UNSCORED)

    def test_next_and_the_counts_stay_the_same_after_the_move(self) -> None:
        document = self.root / "production.md"

        def shown() -> tuple[int, int, list[str]]:
            members = staff.snapshot()
            return (len(review_items.next_queue("proposal", document, False, members)[1]),
                    review_items.proposals(document, record=members),
                    [item.key for item in review_items.read_open(self.root / "reviews")])

        _, item = self.source("Style", held=CURRENT, history=("moved to List item 1",))
        self.assertEqual(item.number, 1)
        self.assertEqual(shown(), (0, 0, []))
        _ = self.move_records()
        self.assertEqual(shown(), (0, 0, []))
        moved, = [card for card in review_items.read(self.root / "reviews") if card.type is review_items.ReviewType.PROPOSAL]
        self.assertTrue(review_items.on_list(moved))

    def test_full_reads_decode_only_the_rows_of_their_family(self) -> None:
        others = {self.add(f"Other work {number}").id for number in range(3)}
        old, moved = self.source("Old", held=CURRENT)
        closed, _ = self.source("Closed", closed=True)
        _ = self.move_records()
        family_move.write_plan(family_move.Plan(Family.INVESTIGATIONS, MORTY.id, ()))
        list_settings.write_routes(list_records.folder(MORTY.id), {Family.INVESTIGATIONS: Route.MOVED})
        added = proposal_issue.NewProposal(OWNER.id, "Added", "New body", {"fields": {"proposed_by": [OWNER.id]}},
                                           list_records.ItemType.PROPOSAL).file()
        report = investigation.write_record(OWNER.id, "Check the build", "Why did the check fail?",
                                            waiting_why="The owner checks the result.")
        scan = list_records.scan_list_records

        def full_scan(*, only_items: frozenset[str] | list_records.AllItems = list_records.AllItems.INCLUDED,
                      naming: tuple[str, ...] = ()) -> tuple[list_records.ScannedListRow, ...]:
            """Ignore the keys, so the scan decodes each row."""
            self.assertTrue(naming)
            return scan(only_items=only_items)

        def read() -> tuple[list[tuple[issues.Issue, new_records.ProposalDetails, Path]], dict[staff.StaffId, list[Path]]]:
            return list(proposal_issue.proposal_sources()), investigation.list_paths_by_owner()

        with patch.object(list_records, "load", wraps=list_records.load) as load:
            proposals, reports = read()
        decoded = {cast(str, call.args[1]) for call in load.call_args_list}
        self.assertTrue(decoded.isdisjoint(others), decoded)
        self.assertIn(moved.id, decoded)
        self.assertCountEqual([issue.path for issue, _, _ in proposals], [old, closed, added.path])
        self.assertEqual({owner: [path.stem for path in paths] for owner, paths in reports.items()}, {OWNER.id: [report.id]})
        with patch.object(list_records, "scan_list_records", full_scan):
            self.assertEqual(read(), (proposals, reports))
        path = list_records.item_store(MORTY.id).path(min(others))
        _ = path.write_text(path.read_text().replace("\n---\n", "\n", 1))
        for function in (lambda: list(proposal_issue.proposal_sources()), investigation.list_paths_by_owner):
            with self.assertRaises(list_records.IncompleteListScan):
                _ = function()
            with patch.object(list_records, "scan_list_records", full_scan), self.assertRaises(list_records.IncompleteListScan):
                _ = function()

    def test_renumber_writes_only_active_files(self) -> None:
        scope = renumber.Scope(self.folder.parent, self.folder, self.root / "goals.md")
        _ = scope.goals.write_text(GOALS)
        proposal = self.folder / "Proposal.md"
        closed = self.folder / "Closed.md"
        ordinary = self.folder / "Task.md"
        for route in (Route.SOURCE, Route.MOVED):
            with self.subTest(route=route):
                list_settings.write_routes(list_records.folder(MORTY.id), {FAMILY: route})
                _ = ordinary.write_text(issue_text())
                _ = proposal.write_text(issue_text(extra_frontmatter="tags: [issue, proposal]\nproposal_id: P1"))
                _ = closed.write_text(issue_text(status="closed", generated=(1, 2), extra_frontmatter="proposal_id: P2"))
                before = [proposal.read_bytes(), closed.read_bytes()]
                plan = renumber.build_plan(scope)
                renumber.apply_plan(plan)
                self.assertIn("backlog_rank:", ordinary.read_text())
                if route is Route.MOVED:
                    self.assertEqual([issue.source.path for issue in plan.issues], [ordinary])
                    self.assertEqual([proposal.read_bytes(), closed.read_bytes()], before)
                else:
                    self.assertIn("backlog_rank:", proposal.read_text())
                    self.assertNotIn("backlog_rank:", closed.read_text())

    def moved_forms(self) -> list[tuple[Path, ListItem, str, reply_tokens.ReplyTokenProof, bytes]]:
        """Move one open and one Closed proposal that each wait for a reply to an old form."""
        store = list_records.item_store(MORTY.id)
        cases: list[tuple[Path, ListItem, str, reply_tokens.ReplyTokenProof, bytes]] = []
        for number, closed in (("P814", False), ("P808", True)):
            request = f"r1-{int(number[1:]):032x}-proposal-{OWNER.id}"
            details = new_item_dialog.ReviewSubmission(request, "a" * 64, new_item_dialog.NoEvidence(), ())
            proof = reply_tokens.mint()
            with reply_proofs.publishing(details.proof_identity(number), reply_proofs.NoteProof(reply=proof)):
                form = json.dumps(new_item_dialog.stored_submission(details))
                path, item = self.source(number, closed=closed, extra=(
                    f"review_submission: {form}\nreview_state: waiting\nwaiting_why: Choose the names\n"))
                _ = path.write_text(path.read_text().replace(f"proposal_id: P{item.number}", f"proposal_id: {number}"))
            if not closed:
                fields, body = store.read(item.id)
                store.write(item.id, {**fields, "state": ItemState.QUEUED}, body)
                item = list_records.load(MORTY.id, item.id)
            review_submissions.image_folder(details).parent.mkdir(parents=True, exist_ok=True)
            key = new_item_dialog.submission_key(new_item_dialog.SubmissionKind.PROPOSAL, OWNER.id, number, details.request_id)
            cases.append((path, item, key, proof, path.read_bytes()))
            self.assertIs(review_submissions.attach_submission_screenshot(new_item_dialog.read_submission_key(key), base64.b64decode(PNG)),
                          review_submissions.ScreenshotAttachment.UNAVAILABLE)
        _ = self.move_records()
        return cases

    def test_an_approved_style_decision_stays_open_until_its_work_ends(self) -> None:
        approved = f"unit: {UNIT}\napproved_by: user\napproved_in: {OWNER.id}\n"
        sources: dict[str, tuple[Path, ListItem]] = {}
        for name, day, extra in (("Second", "2026-02-02", approved), ("First", "2026-02-03", approved),
                                 ("Third", "2026-02-01", approved),
                                 ("Declined", "2026-02-01", "style_answer: declined\n"), ("Plain", "2026-02-01", approved)):
            path, item = self.source(name, closed=True, extra=f"date_created: {day}\n{extra}")
            if name != "Plain":
                _ = path.write_text(path.read_text().replace("tags: [issue, proposal]", "tags: [issue, proposal, style]"))
            sources[name] = path, item

        def decisions() -> list[tuple[str, str]]:
            with (patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.PYTHON),
                  patch.object(style_proposals, "owned_decision_rules", return_value=frozenset(sources))):
                return [(issue.path.stem, issue.value("date_created"))
                        for issue in style_proposals.approved_decisions(self.folder, "names")]

        def saved(name: str) -> ListItem:
            return list_records.load(MORTY.id, sources[name][1].id)

        def status(name: str) -> str:
            return proposal_issue.read_proposal(sources[name][0]).value("status")

        before = decisions()
        self.assertEqual(before, [("Third", "2026-02-01"), ("Second", "2026-02-02"), ("First", "2026-02-03")])
        _ = self.move_records()
        self.assertEqual(decisions(), before)
        for name, (_, item) in sources.items():
            self.assertEqual(saved(name), replace(item, report=saved(name).report, record_details=saved(name).record_details))
        self.assertEqual((status("Declined"), status("Plain")), ("closed", "closed"))

        first = sources["First"][0]
        _ = proposal_issue.refresh_decision(first, 3, "Three examples", "Low", TODAY)
        self.assertEqual((saved("First").state, decisions()), (ItemState.CLOSED, before))
        self.assertEqual(proposal_issue.edit(first, {"status": "closed", "as_built": "docs/names.md"}, TODAY), ["status"])
        self.assertEqual((saved("First").state, status("First")), (ItemState.CLOSED, "closed"))
        self.assertEqual(proposal_issue.edit(first, {"status": "closed", "as_built": "docs/names.md"}, TODAY), [])

        # A later close from the List page also ends the decision.
        _ = the_list.reopen(MORTY.id, saved("Second").id, source="nate")
        self.assertEqual(decisions(), before[:2])
        with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=1)):
            _ = the_list.close(MORTY.id, saved("Second").id, "Not needed", source="nate")
        self.assertEqual(decisions(), before[:1])

    def test_old_forms_deliver_the_item_words_until_an_answer(self) -> None:
        for path, item, key, _, original in self.moved_forms():
            with self.subTest(state=item.state):
                scoped = new_item_dialog.read_submission_key(key)
                status = change_page.DeliveryStatus(review_link.review_root())
                marker = review_submissions.image_folder(
                    new_item_dialog.ReviewSubmission(scoped.request_id, "", new_item_dialog.NoEvidence(), ())).parent / "first-message.json"

                def edit(words: str, number: str = item.id) -> None:
                    _ = the_list.save_proposal(MORTY.id, number, lambda current: replace(
                        current, report=replace(cast(list_records.ListReport, current.report), words=words)))

                def recover() -> list[str]:
                    _ = marker.write_text(json.dumps({"kind": "proposal", "request_id": scoped.request_id, "evidence_origin": ""}))
                    with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send:
                        review_actions.recover_submission_deliveries(status, review_page.PAGE_PATH)
                    self.assertFalse(marker.exists())
                    return [call.args[2] for call in send.call_args_list]

                edit("The words of the item")
                message, = recover()
                self.assertIn("The words of the item", message)
                self.assertNotIn(CURRENT, message)
                edit("Later words")
                self.assertEqual(recover(), [])
                saved = status.metadata_page(change_page.ReviewPage(path, path.parent, (scoped.request_id,), ""))
                assert isinstance(saved, change_page.ReviewMessagePage)
                self.assertIn("The words of the item", saved.saved["message"])
                self.assertFalse(change_page.answered_submission_notice(saved))
                assert "scoped_reply" in saved.saved
                question = change_page.OpenQuestion(change_page.scoped_reply_exchange(saved.saved["scoped_reply"]), "", change_page.NoDelivery())
                change_page.check_review_question_source(saved, scoped.request_id, question)
                with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send:
                    self.assertEqual(change_page.resend_submission_reply(key), item.id)
                send.assert_called_once()
                token = re.search(r"--question (\S+)", cast(str, send.call_args.args[2]))
                assert token is not None
                self.assertTrue(review_submissions.answer(key, "Both names", token[1]))
                self.assertTrue(change_page.answered_submission_notice(saved))
                with self.assertRaises(change_page.ClosedQuestionSource):
                    change_page.check_review_question_source(saved, scoped.request_id, question)
                self.assertEqual(recover(), [])
                with self.assertRaisesRegex(question_record.AnswerRefused, "not waiting"):
                    _ = change_page.resend_submission_reply(key)
                self.assertEqual(list_records.load(MORTY.id, item.id).state, item.state)
                self.assertEqual(path.read_bytes(), original)

    def test_old_submission_delivery_screenshot_and_reply(self) -> None:
        for path, item, key, proof, original in self.moved_forms():
            with self.subTest(state=item.state):
                scoped = new_item_dialog.read_submission_key(key)
                row = scoped.request_id
                message = "Choose the names\n" + change_page.reply_command(key)
                record = change_page.StoredReviewMessage(saved=True, source=str(path), owner=OWNER.id, row=row,
                    message=message, submission_request=row, scoped_reply={"key": key, "exchange": reply_tokens.exchange_id(proof.sha256)})
                page = change_page.ReviewMessagePage(path, self.folder, (row,), "", record)
                delivery = change_page.MessageDelivery(page, row, (OWNER.id,), message, "saved-attempt")
                outbound = change_page.outbound_review_message(delivery)
                self.assertEqual(outbound.text, "Choose the names\n" + change_page.reply_command(key, reply_tokens.derive(proof)))
                with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send:
                    self.assertEqual(change_page.resend_submission_reply(item.id), item.id)
                self.assertEqual(send.call_args.args[2], f"Reply command for {item.id}.\n\n"
                                 + change_page.reply_command(key, outbound.token))
                self.assertTrue(review_submissions.attach_page_screenshot(key, base64.b64decode(PNG)))
                self.assertIs(review_submissions.attach_submission_screenshot(scoped, base64.b64decode(PNG)),
                              review_submissions.ScreenshotAttachment.ALREADY_ATTACHED)
                with review_submissions.scoped_submission(scoped) as located:
                    self.assertIn(review_submissions.PAGE_SCREENSHOT, located.details.images)
                    self.assertEqual(located.saved().key, key)
                self.assertTrue(review_submissions.answer(key, "Both names", outbound.token))
                saved = list_records.load(MORTY.id, item.id)
                reply, = saved.filed_exchanges
                self.assertEqual((reply.asker, reply.question), (OWNER.id, "Answer: Both names"))
                self.assertEqual((saved.state, saved.closed, saved.closing_words), (item.state, item.closed, item.closing_words))
                self.assertFalse(review_submissions.answer(key, "Both names", outbound.token))
                self.assertEqual(list_records.load(MORTY.id, item.id), saved)
                self.assertEqual(path.read_bytes(), original)

    def test_writers_use_the_item_and_keep_the_files(self) -> None:
        token = reply_tokens.RawReplyToken("r" + "b" * 42)
        submission: dict[str, object] = {"request_id": "request-1", "request_digest": "a" * 64, "evidence": {"kind": "none"},
                                        "images": [], "reply_token": token}
        form = f"review_submission: {json.dumps(submission)}\nreview_state: waiting\nwaiting_why: Choose the names\n"
        approved = f"unit: {UNIT}\napproved_by: showrunner\napproved_in: {OWNER.id}\n"
        sources = {
            "Style": self.source("Style", held=CURRENT),
            "Approved": self.source("Approved", extra=approved),
            "Unanswered": self.source("Unanswered"),
            "Review": self.source("Review"),
            "Form": self.source("Form", extra=form),
            "Closed": self.source("Closed", closed=True, extra="style_answer: declined\nstyle_answer_words: Keep this\n"),
            "Owner": self.source("Owner"),
        }
        originals = {path: path.read_bytes() for path, _ in sources.values()}
        _ = self.move_records()
        cases = (
            ("edit", "Style"), ("set_urgency", "Style"), ("edit_rules", "Style"), ("fill_ranking", "Style"),
            ("refresh_decision", "Style"), ("decision_file", "Closed"), ("decision_file", "Approved"),
            ("ensure_decision_list_report", "Style"),
            ("start", "Style"), ("start", "Closed"), ("reopen", "Closed"), ("approve", "Style"), ("approve_unanswered", "Unanswered"),
            ("move_approved", "Approved"), ("unapprove", "Approved"), ("area_style", "Style"), ("number", "Style"),
            ("record_review", "Review"), ("approve_from_review", "Review"), ("move_reply_proof", "Form"),
            ("prepare_submission_reply", "Form"), ("record_proposal_decision", "Owner"), ("move proposal", "Owner"),
            ("combined close", "Style"), ("owner change", "Owner"), ("close", "Owner"), ("create", "Closed"), ("publish_numbered_draft", "Style"),
            ("file_review_proposal", "Form"), ("add_improvement", "Style"),
        )
        for writer, name in cases:
            with self.subTest(writer=writer, proposal=name):
                path, item = sources[name]
                before = list_records.load(MORTY.id, item.id)
                try:
                    self.check_writer(writer, path, before, token)
                finally:
                    self.assertEqual({p: p.read_bytes() for p in self.folder.glob("*.md")}, originals)

    def check_writer(self, writer: str, path: Path, before: ListItem, token: reply_tokens.RawReplyToken) -> None:
        key = f"proposal/{path}"

        def saved() -> ListItem:
            return list_records.load(MORTY.id, before.id)

        def fields() -> dict[str, list[str]]:
            return cast(new_records.ProposalDetails, saved().record_details[key])["fields"]

        def words() -> str:
            report = saved().report
            assert isinstance(report, ListReport)
            self.assertEqual(report.evidence_key, key)
            return report.words

        def approval(by: str) -> None:
            facts = fields()
            self.assertEqual((facts["unit"], facts["approved_by"], facts["approved_in"]), ([UNIT], [by], [OWNER.id]))
            self.assertEqual(saved().state, before.state)
            self.assertNotIn("stage", facts)

        match writer:
            case "edit":
                self.assertEqual(proposal_issue.edit(path, {"waiting_why": ""}, TODAY), [])
                self.assertEqual(saved(), before)

                def change_title() -> None:
                    _ = the_list.update(MORTY.id, before.id, {"title": "A separate edit"}, source="nate")

                _ = proposal_issue.edit(path, {"backlog_impact": "5"}, TODAY, check=change_title)
                self.assertEqual((fields()["backlog_impact"], saved().title), (["5"], "A separate edit"))
            case "start":
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(proposal_issue.main(["start", str(path)]), 0)
                line, = output.getvalue().splitlines()
                self.assertIn(before.state.value, line)
                self.assertNotIn("date_modified", line)
                self.assertEqual(saved(), before)
            case "approve" | "approve_unanswered":
                approve = proposal_issue.approve if writer == "approve" else proposal_issue.approve_unanswered
                _ = approve(path, {"unit": UNIT}, "showrunner", OWNER.id, TODAY)
                approval("showrunner")
            case "unapprove":
                _ = proposal_issue.unapprove(path, OWNER.id, TODAY, dry_run=False)
                self.assertFalse(any(fields().get(name) for name in ("unit", "approved_in", "approved_by")))
                self.assertEqual(saved().state, before.state)
            case "set_urgency":
                _ = proposal_issue.set_urgency(path, urgency.Urgency(urgency.BLOCKS), TODAY)
                self.assertEqual(fields()["review_urgency"], ["blocks"])
            case "fill_ranking":
                self.assertTrue(proposal_issue.fill_ranking(path, "High"))
                self.assertIn("Proposed ranking: High", words())
            case "edit_rules":
                urls = ["https://example.invalid/rule"]
                _ = proposal_issue.edit_rules(path, urls, TODAY)
                self.assertEqual(fields()["style_rules"], urls)
            case "refresh_decision":
                _ = proposal_issue.refresh_decision(path, 3, "Three examples", "Low", TODAY)
                self.assertEqual(fields()["style_count"], ["3"])
                self.assertIn("Three examples", words())
                self.assertNotIn("Two examples", words())
                self.assertIn("Proposed ranking: Low", words())
            case "decision_file":
                requested = self.folder / "other.md"
                for owner, blob in ((OTHER.id, "original"), (OWNER.id, "changed")):
                    with self.subTest(owner=owner, blob=blob):
                        missing = proposal_issue.decision_file(requested, rule=path.stem, crate="alpha",
                                                               rule_blob=blob, owner=owner)
                        self.assertIsInstance(missing, proposal_issue.DecisionNotFiled)
                found = proposal_issue.decision_file(requested, rule=path.stem, crate="alpha",
                                                     rule_blob="original", owner=OWNER.id)
                assert isinstance(found, Path)
                self.assertEqual(proposal_issue.proposal_item(found), before)
            case "ensure_decision_list_report":
                proposal_issue.ensure_decision_list_report(path, self.folder, owner=OWNER.id)
                self.assertEqual(saved(), before)
            case "record_review":
                self.assertTrue(proposal_issue.record_review(path, "feedback sent: Keep these", review_events.NoMark(), TODAY))
                event, = saved().filed_exchanges
                self.assertEqual((event.asker, event.question), (list_exchange.Nate.USER, "feedback sent: Keep these"))
            case "approve_from_review":
                proposal_issue.approve_from_review(path, UNIT, TODAY, ("Approve: Use both",))
                approval("user")
                self.assertEqual(saved().filed_exchanges[-1].question, "Approve: Use both")
            case "move_reply_proof":
                run = reply_proofs.ProofMoveRun(False, record_store.configured_review_vaults)
                self.assertEqual(proposal_issue.move_reply_proof(path, run=run), 1)
                details = cast(new_records.ProposalDetails, saved().record_details[key])
                assert "review_submission" in details and "waiting_why" in details
                self.assertNotIn("reply_token", details["review_submission"])
                self.assertEqual(details["waiting_why"], "Choose the names")
                origin = proposal_issue.review_submission(proposal_issue.read_proposal(path))
                assert isinstance(origin, new_item_dialog.ReviewSubmission)
                self.assertTrue(new_item_dialog.matches_reply_token(origin, token))
                old_id = f"P{before.number}"
                self.assertEqual(reply_proofs.read(origin.proof_identity(old_id)).reply, origin.reply_proof)
                found = proposal_issue.find_review_proposal(self.folder, OWNER.id, new_item_dialog.ByItemId(old_id))
                assert found is not None
                self.assertEqual(found.value("proposal_id"), before.id)
            case "prepare_submission_reply":
                scope = new_item_dialog.ScopedSubmissionKey(new_item_dialog.SubmissionKind.PROPOSAL, OWNER.id,
                                                            f"P{before.number}", "request-1")
                save = proposal_issue.prepare_submission_reply(path, scope, "Both names", token, owner=OWNER.id)
                self.assertTrue(save())
                reply = saved().filed_exchanges[-1]
                self.assertEqual((reply.asker, reply.question), (OWNER.id, "Answer: Both names"))
            case "move_approved":
                self.assertEqual(list(proposal_issue.move_approved(self.folder, TODAY, dry_run=False)), [])
                self.assertEqual(saved(), before)
            case "area_style":
                self.assertEqual(list(proposal_issue.area_style(self.folder, TODAY, dry_run=False)), [])
                self.assertEqual(saved(), before)
            case "number":
                _ = proposal_issue.number([path], TODAY)
                self.assertEqual(saved(), before)
            case "reopen":
                _ = proposal_issue.reopen(path, TODAY)
                self.assertEqual(saved().state, ItemState.NEW)
                self.assertEqual(fields()["style_answer_words"], ["Keep this"])
            case "record_proposal_decision":
                decision_items.record_proposal_decision(before, path, the_list.ListDecision.APPROVED)
                self.assertEqual(saved(), before)
            case "move proposal":
                _ = decision_items.main(["move", "proposal", "--write"])
                self.assertEqual(saved(), before)
            case "owner change":
                _ = the_list.update(MORTY.id, before.id, {"owner": OTHER.id}, source="nate")
                self.assertEqual(saved().owner, OTHER.id)
                found = proposal_issue.decision_file(self.folder / "other.md", rule="Owner", crate="alpha",
                                                     rule_blob="original", owner=OWNER.id)
                assert isinstance(found, Path)
                self.assertEqual(proposal_issue.proposal_item(found), saved())
                self.assertEqual(saved().record_details, before.record_details)
            case "combined close":
                changes = {"status": "closed", "reason": "Use both", "as_built": "docs/names.md", "project": "next"}
                _ = proposal_issue.edit(path, changes, TODAY)
                self.assertEqual(saved().state, ItemState.CLOSED)
                self.assertIn("Use both", saved().closing_words)
                self.assertIn("docs/names.md", saved().closing_words)
                self.assertEqual(fields()["project"], ["next"])
                self.assertFalse({"status", "reason", "as_built"} & fields().keys())
            case "close":
                _ = proposal_issue.edit(path, {"status": "closed", "reason": "Use both"}, TODAY)
                self.assertEqual((saved().state, saved().closing_words), (ItemState.CLOSED, "Use both"))
                self.assertEqual(saved().record_details, before.record_details)
            case _:
                self.check_creation(writer)
                self.assertEqual(saved(), before)

    def check_creation(self, writer: str) -> None:
        existing = {item.id for item in the_list.records(MORTY.id, include_closed=True)}
        draft = self.root / "draft.md"
        _ = draft.write_text(f"---\ntags: [issue, proposal]\nproposed_by: {OWNER.id}\n---\nUse separate names.")
        match writer:
            case "create":
                self.assertTrue(proposal_issue.create(self.folder / "Check names.md", "hana", "Names", OWNER.id, [],
                    "Names", "alpha", "blob", 1, "Use separate names.", draft, TODAY, initial_fields={}, owner=OWNER.id))
            case "publish_numbered_draft":
                _ = proposal_issue.publish_numbered_draft(self.folder / "Draft.md", draft, TODAY)
            case "file_review_proposal":
                details = new_item_dialog.ReviewSubmission("request-2", "b" * 64, new_item_dialog.NoEvidence(), (),
                    reply_proof=reply_tokens.LegacyReplyProof(reply_tokens.digest(reply_tokens.RawReplyToken("t" * 43))))
                _ = proposal_issue.file_review_proposal(self.folder, OWNER.id, "Names", "Use separate names.",
                                                       "Choose the names", details)
            case "add_improvement":
                ledger = self.root / "queue.md"
                _ = ledger.write_text("# Improvements\n")
                _ = decision_items.add_improvement(OWNER.id, "Use separate names.", staff.snapshot())
                self.assertEqual(ledger.read_text(), "# Improvements\n")
            case _:
                self.fail(writer)
        added, = [item for item in the_list.records(MORTY.id, include_closed=True) if item.id not in existing]
        report = added.report
        assert isinstance(report, ListReport)
        self.assertEqual((report.kind, report.evidence_key), (ReportKind.PROPOSAL, f"proposal/{OWNER.id}/{added.id}"))
        self.assertIn("Use separate names.", report.words)
        self.assertIn(report.evidence_key, added.record_details)


class ProposalFormTests(ReviewLinksServerFixture):
    def test_old_proposal_forms_save_the_action_and_words_on_the_item(self) -> None:
        case = self.review_fixture()
        key, _ = case.decisions()
        path = Path(key.removeprefix("proposal/"))
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        snapshot = cache.get()
        actions = (("approve", "Approve"), ("decline", "Decline"), ("feedback", "Send feedback"), ("question", "Ask question"))
        forms = [(label, case.card_body(snapshot, key, action, "Keep both")) for action, label in actions]
        target = decision_items.file_proposal(path, staff.snapshot(), snapshot.records[key].owner)

        sibling = path.with_name("P2.md")
        _ = sibling.write_text("---\nproposal_id: P2\ntags: [proposal]\nstatus: closed\n---\nKeep this file.\n")

        def folder_bytes() -> dict[Path, bytes]:
            return {file: file.read_bytes() for file in path.parent.rglob("*") if file.is_file()}

        original = folder_bytes()
        identity = f"L{target.number}"
        before = list_records.load(target.keeper, identity)
        list_settings.write_routes(list_records.folder(target.keeper), {FAMILY: Route.MOVED})
        with (patch.object(self.server, "review_cache", cache), patch.object(self.server, "delivery_status", case.status),
              patch.object(self.server, "deliver_list_notice")):
            for label, form in forms:
                with self.subTest(button=label):
                    request = send_hold.new_hold_id()
                    status, body = self.post(review_page.PAGE_PATH, form, headers={send_hold.REQUEST_HEADER: request})
                    self.assertEqual(status, 200, body)
                    saved = list_records.load(target.keeper, identity)
                    notice, = [entry.what for entry in saved.log if isinstance(entry.what, list_records.PageFeedback)
                               and entry.what.request == request]
                    self.assertIn(f"nate: {label}\n", notice.words)
                    self.assertTrue(notice.words.endswith("\nKeep both"))
                    self.assertEqual(saved.record_details, before.record_details)
                    self.assertEqual(saved.state, before.state)
                    self.assertEqual(folder_bytes(), original)
