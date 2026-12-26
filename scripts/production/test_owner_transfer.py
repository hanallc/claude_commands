"""Check an owner transfer and recovery with private stores and a real List stop."""
from __future__ import annotations

import io
import json
import os
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import cast, override
from unittest.mock import patch

from scripts.agents import remote
from scripts.direct import plan_sequence
from scripts.lib import atomic_file, conf, file_lock
from scripts.lib.fork_test_support import ForkChild, ForkChildren
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.list_stop import admission, list_stop
from scripts.production import (
    list_records, list_settings, owner_mapping, owner_transfer, owner_work, plan_document, plan_state, queue_order, staff,
    the_list, unit_queue, unit_queue_map,
)
from scripts.production.list_records import ItemMark, ItemState, ItemType, ListItem, NoListReport, PlanApproved, ReportKind
from scripts.production.owner_mapping import Action, AddOnKeep, Answer, Drop, Keep, NateApproval, Review, Source
from scripts.production.staff_test_support import fixture_list_producer, fixture_member, isolated_staff_file
from scripts.production.unit_queue_map import MadeItem, NamedItem, NotMoved, QueueRow
from scripts.style import style_item


class WriteFailed(Exception):
    """A write finished before the tool failed."""


def fail_after[**P, R](write: Callable[P, R], when: Callable[[R], bool] = lambda _: True) -> Callable[P, R]:
    def fail(*args: P.args, **kwargs: P.kwargs) -> R:
        result = write(*args, **kwargs)
        if when(result):
            raise WriteFailed
        return result
    return fail


class OwnerTransferTests(unittest.TestCase):
    root: Path = Path()
    plans: Path = Path()
    keeper: staff.StaffId = staff.StaffId("")
    queue: Path = Path()

    @cached_property
    def parent(self) -> staff.StaffRow:
        return fixture_member("showrunner", name="owner")

    @cached_property
    def unit(self) -> staff.StaffRow:
        return fixture_member("unit", name="messaging", parent=self.parent.id)

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.plans = self.root / "plans"
        self.plans.mkdir()
        config = self.root / "config"
        env = config_environment(config)
        env.update(OWNER_MOVE_STATE_DIR=str(self.root / "maps"), UNIT_QUEUE_STATE_DIR=str(self.root / "queues"),
                   UNIT_HISTORY_DIR=str(self.root / "history"), STYLE_LEDGER_STATE_DIR=str(self.root / "style"))
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", env))
        self.enterContext(patch.dict(os.environ, env))
        rules = (Path(__file__).resolve().parents[2] / "config/list_stop.conf").read_text().splitlines()
        filters = "".join(line + "\n" for line in rules if line.startswith(("only.", "leave_out.")))
        _ = write_config_fixture(config / "list_stop.conf", (
            f"drain_limit_seconds=2\nwait_poll_seconds=0.02\nbackup_folder={self.root / 'backups'}\n"
            + filters
            + f"store.list={env['SHOWRUNNER_STATE_DIR']}\nstore.unit_queue={env['UNIT_QUEUE_STATE_DIR']}\n"))
        self.keeper = fixture_list_producer().id
        self.enterContext(patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": self.unit.current_session}))
        admission.prepare()
        list_settings.write_model(list_records.folder(self.keeper), list_settings.Model.NEW)
        self.queue = unit_queue.state_path(self.unit.id)
        self.queue.parent.mkdir()
        _ = self.queue.write_text("[]\n")

    def item(self, number: int) -> ListItem:
        return list_records.load(self.keeper, f"L{number}")

    def snapshot(self) -> dict[Path, bytes]:
        files = {path: path.read_bytes() for path in self.plans.rglob("*") if path.is_file()}
        for store in list_stop.read_settings().stores:
            if store.path.is_file():
                files[store.path] = store.path.read_bytes()
            else:
                files.update({path: path.read_bytes() for path in store.path.rglob("*")
                              if path.is_file() and store.holds(PurePosixPath(path.relative_to(store.path)))})
        return files

    def review(self, *, plans: tuple[Path, ...] = (), add_ons: tuple[Path, ...] = (),
               marks: dict[str, Review] | None = None) -> owner_mapping.OwnerMapping:
        mapping = owner_mapping.make(self.unit, plans=plans, add_ons=add_ons)
        for row in mapping.reviewed:
            if marks and row.entry.words in marks:
                review = marks[row.entry.words]
            elif row.entry.source in (Source.QUEUE, Source.PLAN, Source.NEXT):
                review = Keep()
            else:
                continue
            mapping = owner_mapping.mark(self.unit.id, row.entry.key, review)
        return mapping

    def move(self) -> owner_transfer.MoveReport:
        with redirect_stdout(io.StringIO()) as printed:
            result = owner_transfer.run(self.unit)
        assert isinstance(result, owner_transfer.MoveReport), result
        self.assertEqual(printed.getvalue(), owner_transfer.report_path(self.unit.id).read_text())
        record = admission.read()
        assert record is not None
        self.assertIs(record.state, admission.StopState.SWITCHED)
        return result

    def end(self, action: str) -> None:
        errors = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(errors), file_lock.wait_limit(3):
            self.assertEqual(owner_transfer.main([action, self.unit.id]), 0, errors.getvalue())
        self.assertFalse(admission.is_stopped())

    def test_a_move_gives_each_entry_its_item(self) -> None:
        phase = the_list.add(self.keeper, "Prepare mail", owner=self.unit.id, source="nate",
                             changes={"item_type": ItemType.ENHANCEMENT})
        _ = the_list.queue_item(self.keeper, phase.id, top=False, source="nate")
        proof = the_list.add(self.keeper, "Check delivery", owner=self.unit.id, source="nate",
                             changes={"item_type": ItemType.ENHANCEMENT, "state": ItemState.WORKING,
                                      "eta": list_records.EtaStatus.NO_ETA_YET})
        task = the_list.add(self.keeper, "Run checks", owner=self.unit.id, source="nate",
                            changes={"item_type": ItemType.TASK})
        unplaced = the_list.add(self.keeper, "Earlier work", owner=self.unit.id, source="nate",
                                changes={"item_type": ItemType.ENHANCEMENT, "state": ItemState.QUEUED})
        named = f"{proof.id} Check delivery"
        after = f"{self.unit.name}/3"
        _ = self.queue.write_text(json.dumps([{"text": named, "after": "old/release"},
                                              {"text": "Notify readers", "after": after}, "Old task",
                                              {"text": task.id, "after": phase.id}, "Should we publish?",
                                              "Design the page"]))
        plan = self.plans / "mail.md"
        _ = plan.write_text("# Mail\n\nSend the report.\n\n### Phase 1 — Draft  · status: done\nOld text.\n\n"
                            + "### Phase 2 — Prepare mail  · status: todo\n**Goal:** Check the address.\n\n"
                            + "### Phase 3 — Send mail  · status: todo\n**Depends on:** 2\n**Goal:** Send the message.\n"
                            + "Keep the receipt.\n**Details:** Use mail.\n~~~md\n**Status:** sample\n~~~\n")
        later = self.plans / "mail-next.md"
        suggestion = ("Show receipts - Include the date and time of each delivery. Show the sender and recipient. "
                      "Keep a copy of the message with each receipt. Let the sender save the receipt as a file "
                      "and print a copy for the archive.")
        _ = later.write_text(f"- [ ] {suggestion}\n")
        additions = self.plans / "requests.md"
        _ = additions.write_text("- Save a copy\n- Add a date\n- Remove the check\n")
        approval = "May we notify the readers?"
        mapping = self.review(plans=(plan,), add_ons=(additions,), marks={
            named: Keep(proof=True), "Notify readers": Keep(approval=approval), "Old task": Drop("No longer needed."),
            "Prepare mail": Keep(item=phase.number),
            "Save a copy": AddOnKeep(recommend="queue: Keep the message.", done_when="The copy is available."),
            "Remove the check": AddOnKeep(action=Action.REMOVE, answer=Answer.REMOVE, target=proof.id)})
        keys = {row.entry.words: row.entry.key for row in mapping.reviewed}
        mapping = owner_mapping.mark(self.unit.id, keys["Add a date"], AddOnKeep(answer=Answer.CURRENT, target=keys["Send mail"]))
        old = {path: path.read_bytes() for path in (self.queue, plan, later, additions)}
        report = self.move()
        self.end("release")
        self.assertEqual({path: path.read_bytes() for path in old}, old)
        self.assertCountEqual([row.entry.key for row in report.entries], mapping.results.keys())
        rows = {row.entry.words: row for row in report.entries}
        self.assertEqual(rows["Old task"].items, ())
        self.assertEqual(rows["Prepare mail"].items, (phase.number,))
        self.assertEqual(rows[named].items, (proof.number,))
        made: list[int] = []
        for row in report.entries:
            if row.made:
                made.extend(row.items)
                for number in row.items:
                    self.assertEqual(self.item(number).requested_by, self.unit.id)
        for saved in (phase, proof, task, unplaced):
            self.assertEqual(self.item(saved.number).requested_by, saved.requested_by)
        self.assertCountEqual(made, [item.number for item in the_list.records(self.keeper)
                                     if item.number not in (phase.number, proof.number, task.number, unplaced.number)])
        container = self.item(rows["Mail"].items[0])
        line = self.item(rows["Send mail"].items[0])
        queued = self.item(rows["Notify readers"].items[0])
        proposal = self.item(rows[suggestion].items[0])
        self.assertEqual((proposal.title, proposal.description), ("Show receipts", suggestion))
        self.assertEqual((container.item_type, container.state, container.owner),
                         (ItemType.PLAN, ItemState.QUEUED, container.producer))
        self.assertEqual((line.part_of, self.item(phase.number).part_of), (container.number, container.number))
        self.assertEqual((line.owner, line.title, line.state), (self.unit.id, "Send mail", ItemState.QUEUED))
        self.assertEqual(the_list.after_numbers(line), (phase.number,))
        self.assertIn("Send the message.", line.description)
        self.assertIn("Keep the receipt.", line.description)
        self.assertNotIn("Details", line.description)
        self.assertIn("Add a date", line.description)
        self.assertEqual(rows["Add a date"].items, (line.number,))
        self.assertEqual((proposal.item_type, proposal.state, proposal.owner), (ItemType.PROPOSAL, ItemState.NEW, self.unit.id))
        titled = self.item(rows["Design the page"].items[0])
        self.assertEqual((titled.item_type, titled.state), (ItemType.PROPOSAL, ItemState.QUEUED))
        self.assertEqual(the_list.after_numbers(queued), (line.number,))
        self.assertIn(ItemMark.NEEDS_ME, queued.marks)
        self.assertEqual(queued.needs_me_sentence, approval)
        original = self.item(proof.number)
        self.assertEqual((original.owner, original.state), (proof.owner, proof.state))
        self.assertIn(ItemMark.BLOCKED, original.marks)
        self.assertIn("After old/release", original.next_step)
        self.assertIn(list_records.WorkStep.PROVING, [change.what.step for change in original.log
                                                      if isinstance(change.what, list_records.StepStarted)])
        found, = self.item(phase.number).agent_questions
        removal, = original.agent_questions
        for words, question in (("Save a copy", found), ("Remove the check", removal)):
            self.assertEqual(question.request, f"owner-move-{keys[words]}")
            self.assertEqual(rows[words].question, question.question_id)
            self.assertIsInstance(question.status, list_records.AgentQuestionOpen)
        assert isinstance(found.subject, list_records.FoundWork)
        self.assertEqual(found.subject.recommended, list_records.FoundWorkAnswer.QUEUE)
        self.assertEqual(found.subject.done_when, "The copy is available.")
        self.assertIsInstance(removal.subject, list_records.ContinuingWork)
        waiting = self.item(task.number)
        self.assertIs(waiting.state, ItemState.WORKING)
        self.assertIn(ItemMark.BLOCKED, waiting.marks)
        self.assertIn(f"After item {phase.number}", waiting.next_step)
        self.assertEqual(the_list.after_numbers(waiting), ())
        publish = self.item(rows["Should we publish?"].items[0])
        self.assertIs(publish.item_type, ItemType.ENHANCEMENT)
        order = (phase.id, unplaced.id, line.id, queued.id, publish.id, titled.id)
        self.assertEqual(queue_order.read(self.unit.id), order)
        self.assertEqual(tuple(row.item.id for row in owner_work.read(self.unit.id) if isinstance(row.place, int)), order)
        self.assertEqual(unit_queue_map.read(self.unit.id), (
            QueueRow(1, named, "old/release", NamedItem(proof.number)),
            QueueRow(2, "Notify readers", after, MadeItem(queued.number)),
            QueueRow(3, "Old task", "", NotMoved.DROPPED),
            QueueRow(4, task.id, phase.id, NamedItem(task.number)),
            QueueRow(5, publish.title, "", MadeItem(publish.number)),
            QueueRow(6, titled.title, "", MadeItem(titled.number))))
        document = self.plans / "mail-list.md"
        self.assertEqual(report.documents, (document,))
        self.assertEqual(plan_document.document(container), document)
        sequence = plan_sequence.read(document.read_text())
        self.assertEqual(sequence.unread_lines, ())
        self.assertEqual(plan_sequence.order_problems(sequence), ())
        self.assertEqual(sequence.numbers, (phase.number, line.number))
        first, second = sequence.lines
        self.assertEqual((first.after, second.after), ((), (phase.number,)))
        self.assertIn("Send the report.", sequence.text)
        self.assertIn("Add a date", second.body)
        self.assertIn("~~~md\n**Status:** sample\n~~~", second.body)
        for text in ("Depends on", "Old text.", "status:", "### Phase"):
            self.assertNotIn(text, sequence.text)
        for result in sequence.lines:
            self.assertIn(result.owner, (self.unit.name, self.unit.id))
        self.assertIn("No longer needed.", owner_transfer.report_path(self.unit.id).read_text())

        self.check_plan_containers()

    def check_plan_containers(self) -> None:
        self.unit = fixture_member("unit", name="printing", parent=self.parent.id)
        first = the_list.add(self.keeper, "Letters", owner=self.unit.id, source="nate",
                             changes={"item_type": ItemType.ENHANCEMENT})
        _ = the_list.queue_item(self.keeper, first.id, top=False, source="nate")
        second = the_list.add(self.keeper, "Labels", owner=self.unit.id, source="nate",
                              changes={"item_type": ItemType.PLAN, "state": ItemState.WORKING})
        plan = self.plans / "letters.txt"
        labels = self.plans / "labels.md"
        _ = plan.write_text("# Letters\n\n### Phase 1 — Old draft  · status: todo\n")
        _ = labels.write_text("# Labels\n\n### Phase 1 — Design labels  · status: todo\n")
        notes = self.plans / "letters-extra.md"
        words = "Design the letter " + "with a date " * 20 + "and a signature."
        _ = notes.write_text(f"- {words}\n- Add a logo\n- Remove the draft\n")
        _ = self.review(plans=(plan, labels), add_ons=(notes,), marks={
            "Letters": Keep(item=first.number), "Labels": Keep(item=second.number),
            "Old draft": Drop("The new letter replaces it."), "Design labels": Keep(working=True),
            words: AddOnKeep(answer=Answer.CURRENT),
            "Add a logo": AddOnKeep(recommend="queue: Identify the sender.", done_when="The logo appears."),
            "Remove the draft": AddOnKeep(action=Action.REMOVE)})
        report = self.move()
        self.end("release")
        rows = {row.entry.words: row for row in report.entries}
        converted = self.item(first.number)
        self.assertEqual((converted.item_type, converted.state), (ItemType.PLAN, ItemState.QUEUED))
        self.assertIs(self.item(second.number).state, ItemState.WORKING)
        working = self.item(rows["Design labels"].items[0])
        self.assertEqual((working.item_type, working.part_of, working.state, working.eta),
                         (ItemType.ENHANCEMENT, second.number, ItemState.WORKING, list_records.EtaStatus.NO_ETA_YET))
        added = self.item(rows[words].items[0])
        self.assertEqual((added.item_type, added.part_of), (ItemType.ENHANCEMENT, first.number))
        line, = plan_sequence.read((self.plans / "letters-list.md").read_text()).lines
        self.assertEqual(line.title, added.title)
        self.assertIn(words, line.body)
        found, = added.agent_questions
        self.assertEqual(found.question_id, rows["Add a logo"].question)
        removal, = converted.agent_questions
        self.assertEqual(removal.question_id, rows["Remove the draft"].question)
        self.assertIsInstance(removal.subject, list_records.ContinuingWork)

    def join(self, name: str, container: int, approved: NateApproval | None) -> owner_transfer.MoveReport:
        """Move a unit with one plan to the container. The caller ends the stop."""
        self.unit = fixture_member("unit", name=name, parent=self.parent.id)
        plan = self.plans / f"{name}.md"
        _ = plan.write_text(f"# {name}\n\n### Phase 1 — Write {name}  · status: todo\n**Goal:** Write {name}.\n")
        _ = self.review(plans=(plan,), marks={name: Keep(item=container, approved=approved)})
        return self.move()

    def test_owner_move_turns_a_working_feature_into_a_plan(self) -> None:
        self.check_working_plan(ItemType.FEATURE, "Question: Mail")

    def test_owner_move_turns_a_working_task_into_a_plan(self) -> None:
        self.check_working_plan(ItemType.TASK, "Mail project")

    def test_owner_move_turns_a_reported_feature_into_a_plan(self) -> None:
        self.check_working_plan(ItemType.FEATURE, "Mail project", report=ReportKind.FEATURE)

    def test_owner_move_turns_a_reported_task_into_a_plan(self) -> None:
        self.check_working_plan(ItemType.TASK, "Mail project", report=ReportKind.TASK)

    def check_working_plan(self, kind: ItemType, title: str, *,
                           report: ReportKind | NoListReport = NoListReport.ABSENT) -> None:
        if isinstance(report, ReportKind):
            filing = list_records.ListReport(report, "sdlc/C1", "Send a message.")
            destination = the_list.file_report(self.keeper, filing, "Mail", owner=self.parent.id, producer=self.keeper,
                                               unit="", source="nate", state=ItemState.WORKING)
            item = self.item(destination.number)
        else:
            item = the_list.add(self.keeper, "Mail", owner=self.parent.id, source="nate",
                                changes={"item_type": kind, "state": ItemState.WORKING,
                                         "eta": list_records.EtaStatus.NO_ETA_YET})
        _ = the_list.update(self.keeper, item.id, {"title": title}, source="nate")
        before = self.item(item.number)
        self.assertIs(before.item_type, list_records.NoItemType.ABSENT if isinstance(report, ReportKind) else kind)
        self.assertIs(list_records.item_type(before), kind)
        self.assertEqual(before.title, title)
        self.assertIs(before.state, ItemState.WORKING)
        self.assertNotIn(ItemType.PLAN, the_list.turn_targets(before))
        with self.assertRaises(the_list.ActionChanged):
            _ = the_list.turn_into(self.keeper, before.id, ItemType.PLAN, "page-plan")
        self.assertEqual(self.item(before.number), before)

        path = self.plans / "mail.md"
        _ = path.write_text("# Mail\n\n### Phase 1 — Send mail  · status: todo\n**Goal:** Send a message.\n")
        _ = self.review(plans=(path,), marks={"Mail": Keep(item=before.number), "Send mail": Keep(working=True)})
        _ = self.move()
        self.end("release")
        plan = self.item(before.number)
        self.assertEqual((plan.number, plan.title), (before.number, before.title))
        self.assertEqual((plan.owner, plan.unit), (plan.producer, ""))
        self.assertIs(plan.item_type, ItemType.PLAN)
        self.assertIs(plan.state, ItemState.QUEUED)
        self.assertIs(plan_state.counted(plan, the_list.records(self.keeper)).state, before.state)
        self.assertEqual(plan.log[:len(before.log)], before.log)
        self.assertEqual(plan_document.document(plan), self.plans / "mail-list.md")

    def test_units_share_one_plan(self) -> None:
        self.enterContext(patch.dict(os.environ, USER_ZONE="Asia/Bangkok"))
        project = the_list.add(self.keeper, "Mail project", owner=self.parent.id, source="nate",
                               changes={"item_type": ItemType.ENHANCEMENT, "state": ItemState.WORKING,
                                        "eta": list_records.EtaStatus.NO_ETA_YET})
        yes = NateApproval('Yes.\n"Go" — both', datetime(2026, 12, 25, 10, 12, tzinfo=UTC))

        def answers() -> list[tuple[str, str]]:
            """Read the answers of nate. The move records no press of a button."""
            log = self.item(project.number).log
            self.assertFalse(any(isinstance(change.what, PlanApproved) for change in log))
            return [(change.source, change.what) for change in log
                    if isinstance(change.what, str) and change.what.startswith("nate answered")]

        def waits() -> bool:
            return plan_document.awaits_press(self.item(project.number), plan_sequence.read(document.read_text()).revision)

        def lines() -> tuple[int, ...]:
            sequence = plan_sequence.read(document.read_text())
            self.assertEqual((sequence.unread_lines, plan_sequence.order_problems(sequence)), ((), ()))
            parts = {item.number for item in the_list.records(self.keeper) if item.part_of == project.number}
            self.assertEqual(set(sequence.numbers), parts)
            return sequence.numbers

        document = self.plans / "letters-list.md"
        first = self.join("letters", project.number, yes)
        self.end("release")
        plan = self.item(project.number)
        self.assertEqual((first.documents, plan_document.document(plan), len(lines())), ((document,), document, 1))
        said = "nate answered the check of the plan of {} on Dec 25 17:12 +07: " + json.dumps(yes.words, ensure_ascii=False)
        self.assertEqual((answers(), waits()), ([(owner_transfer.SOURCE, said.format("letters"))], False))
        # The move is not an action of nate.
        moved = plan.log[len(project.log):]
        notice, = the_list.feedback_requests(plan).values()
        self.assertEqual(notice.recipient, self.parent.id)
        self.assertEqual(notice.words, f"The owner move changed List {plan.id[1:]} to a Plan. You no longer own this item.")
        self.assertFalse(any(list_records.is_page_source(change.source) or change.source.startswith("nate")
                             for change in moved))
        self.assertEqual([change.source for change in moved if change.what == notice], ["Owner move"])
        self.assertIs(notice.origin, list_records.PageNoticeOrigin.OWNER_MOVE)
        self.assertFalse(notice.has_user_words)
        self.assertFalse(notice.goes_to_producer)
        self.assertEqual(notice.form_words, "")

        before = self.snapshot()
        second = self.join("labels", project.number, yes)
        self.assertEqual((second.documents, len(lines())), ((document,), 2))
        self.assertFalse((self.plans / "labels-list.md").exists())
        self.end("restore")
        after = self.snapshot()
        self.assertEqual(after, before | {path: after[path] for path in after.keys() - before.keys()})
        self.assertEqual(plan_document.document(self.item(project.number)), document)

        _ = self.join("stamps", project.number, yes)
        self.end("release")
        self.assertEqual((len(answers()), waits()), (2, False))
        _ = self.join("covers", project.number, None)
        self.end("release")
        self.assertEqual((len(answers()), waits()), (2, False))
        # A move must not hide a change that nate did not see.
        _ = document.write_text(document.read_text() + "\nSend each letter two times.\n")
        self.assertTrue(waits())
        _ = self.join("cards", project.number, yes)
        self.end("release")
        self.assertEqual((len(answers()), waits(), len(lines())), (3, True, 4))
        self.assertEqual(plan_document.document(self.item(project.number)), document)

        _ = document.write_text("# Letters\n\n### Phase 1 — Old draft  · status: todo\n")
        self.unit = fixture_member("unit", name="maps", parent=self.parent.id)
        plan_file = self.plans / "maps.md"
        _ = plan_file.write_text("# maps\n\n### Phase 1 — Draw maps  · status: todo\n")
        _ = self.review(plans=(plan_file,), marks={"maps": Keep(item=project.number)})
        refused = owner_transfer.run(self.unit)
        assert isinstance(refused, owner_transfer.NeedsReview)
        self.assertIn(f"Correct the document of {plan.id}.", refused.entries[0][1])
        self.assertFalse(admission.is_stopped())

    def add_work(self, title: str, kind: ItemType = ItemType.ENHANCEMENT) -> ListItem:
        return the_list.add(self.keeper, title, owner=self.parent.id, source="nate",
                            changes={"item_type": kind, "state": ItemState.QUEUED})

    def test_a_document_that_cannot_take_a_line_needs_review(self) -> None:
        project = self.add_work("Mail project", ItemType.PLAN)
        stamps, covers = self.add_work("Buy stamps"), self.add_work("Print covers")
        _ = self.join("letters", project.number, None)
        self.end("release")
        document = self.plans / "letters-list.md"
        text = document.read_text()
        line, = plan_sequence.read(text).lines
        assert line.number is not None

        self.unit = fixture_member("unit", name="labels", parent=self.parent.id)
        first, second = self.plans / "labels.md", self.plans / "boxes.md"
        _ = first.write_text("# Labels\n\n### Phase 1 — Draw labels  · status: todo\n")
        _ = second.write_text("# Boxes\n\n### Phase 1 — Fold boxes  · status: todo\n")

        def refusals(labels: Keep, boxes: Keep) -> dict[str, str]:
            _ = self.review(plans=(first, second), marks={
                "Labels": Keep(item=project.number), "Boxes": Keep(item=project.number),
                "Draw labels": labels, "Fold boxes": boxes})
            before = self.snapshot()
            with patch.object(list_stop.ListStop, "back_up", side_effect=AssertionError("The backup started.")):
                result = owner_transfer.run(self.unit)
            assert isinstance(result, owner_transfer.NeedsReview), result
            self.assertFalse(admission.is_stopped())
            self.assertEqual(self.snapshot(), before)
            return {entry.words: reason for entry, reason in result.entries}

        repeated = refusals(Keep(item=line.number), Keep())
        self.assertEqual(repeated.keys(), {"Draw labels"})
        self.assertIn(f"L{line.number} is already a line of {document}.", repeated["Draw labels"])
        self.assertEqual(refusals(Keep(item=stamps.number), Keep(item=stamps.number)).keys(), {"Fold boxes"})

        _ = document.write_text(text.replace("**After:** none", f"**After:** item {stamps.number}"))
        early = refusals(Keep(), Keep(item=stamps.number))
        self.assertEqual(early.keys(), {"Fold boxes"})
        self.assertIn(f'The line "{line.title}" waits for this work', early["Fold boxes"])
        _ = document.write_text(text)

        _ = the_list.wait_after(self.keeper, covers.id, (stamps.number,), "", source="nate")
        self.assertEqual(refusals(Keep(item=covers.number), Keep(item=stamps.number)).keys(), {"Fold boxes"})
        _ = self.review(marks={"Labels": Keep(item=project.number), "Boxes": Keep(item=project.number),
                               "Draw labels": Keep(item=stamps.number), "Fold boxes": Keep(item=covers.number)})
        _ = self.move()
        self.end("release")
        self.assertEqual(plan_sequence.read(document.read_text()).numbers, (line.number, stamps.number, covers.number))

    def test_a_restore_keeps_a_later_edit(self) -> None:
        project = self.add_work("Mail project", ItemType.PLAN)
        _ = self.join("letters", project.number, None)
        self.end("release")
        document = self.plans / "letters-list.md"
        before = document.read_bytes()
        _ = self.join("labels", project.number, None)
        edited = document.read_bytes() + b"\nSend each letter two times.\n"
        _ = document.write_bytes(edited)

        with (patch.object(atomic_file, "write_bytes_atomic", side_effect=OSError("The disk is full.")),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(owner_transfer.main(["restore", self.unit.id]), 1)
        self.assertIn("The disk is full.", errors.getvalue())
        self.assertEqual(document.read_bytes(), edited)
        record = admission.read()
        assert record is not None
        self.assertIs(record.state, admission.StopState.SWITCHED)

        with redirect_stdout(io.StringIO()) as printed:
            self.assertEqual(owner_transfer.main(["restore", self.unit.id]), 0)
        self.assertEqual(document.read_bytes(), before)
        copy, = self.kept_documents()
        self.assertEqual(copy.read_bytes(), edited)
        self.assertIn(str(copy), printed.getvalue())

        _ = self.join("stamps", project.number, None)
        self.end("restore")
        self.assertEqual(self.kept_documents(), (copy,))

    def kept_documents(self) -> tuple[Path, ...]:
        """Find the copies that a restore made beside the move reports."""
        return tuple((self.root / "maps").glob("*-list-*.md"))

    def test_a_replaced_document_keeps_its_wait(self) -> None:
        other = "a" * 64

        def press(plan: ListItem, revision: str) -> None:
            _ = the_list.record_plan_approval(self.keeper, plan.id, PlanApproved(revision, "Add to queue"))

        def moved(plan: ListItem, revision: str) -> None:
            _ = the_list.record_plan_move(self.keeper, plan.id, revision, the_list.NotRecorded.NO_ANSWER,
                                          source=owner_transfer.SOURCE)

        cases = (("letters", None, False, False), ("labels", press, False, False), ("stamps", press, True, True),
                 ("covers", moved, False, False), ("cards", moved, True, True))
        for name, settle, changed, waits in cases:
            with self.subTest(settled=settle and settle.__name__, changed=changed):
                plan = self.add_work(f"Plan {name}", ItemType.PLAN)
                source = self.plans / f"{name}.md"
                _ = plan_document.save_document(self.keeper, plan.id, source, "")
                if settle is not None:
                    text = f"# {name}\n\n### Phase 1 — Write {name}  · status: todo\n**Goal:** Write {name}.\n"
                    settle(plan, other if changed else plan_sequence.read(text).revision)
                _ = self.join(name, plan.number, None)
                self.end("release")
                item = self.item(plan.number)
                document = self.plans / f"{name}-list.md"
                self.assertEqual(plan_document.document(item), document)
                revision = plan_sequence.read(document.read_text()).revision
                self.assertEqual(plan_document.awaits_press(item, revision), waits)

    def transfer_sources(self, phase: Keep | None = None) -> None:
        plan = self.plans / "mail.md"
        _ = plan.write_text("# Mail\n\n## Phase 1 — Send mail  · status: todo\n**Goal:** Send a message.\n")
        additions = self.plans / "notes.md"
        _ = additions.write_text("- Save a copy\n")
        _ = self.queue.write_text('["Check delivery"]\n')
        _ = self.review(plans=(plan,), add_ons=(additions,), marks={
            "Send mail": phase or Keep(),
            "Save a copy": AddOnKeep(recommend="queue: Keep the message.", done_when="The copy is available.")})

    def test_a_failure_gives_back_the_old_data(self) -> None:
        existing = the_list.add(self.keeper, "Send mail", owner=self.unit.id, source="nate",
                                changes={"item_type": ItemType.ENHANCEMENT})
        _ = the_list.queue_item(self.keeper, existing.id, top=False, source="nate")
        self.transfer_sources(Keep(item=existing.number))
        _ = self.queue.write_text('["Check delivery", "Design the page"]\n')
        _ = self.review()
        before = self.snapshot()
        write = queue_order.write

        def interrupt_order(owner: staff.StaffId, items: tuple[str, ...]) -> None:
            write(owner, items)
            if owner == self.unit.id and len(items) == 3:
                raise WriteFailed

        failures = (
            ("item", the_list, "add", fail_after(the_list.add, lambda item: item.item_type != ItemType.PLAN)),
            ("Plan", the_list, "add", fail_after(the_list.add, lambda item: item.item_type == ItemType.PLAN)),
            ("document", plan_document, "save_document", fail_after(plan_document.save_document)),
            ("question", the_list, "found_work", fail_after(the_list.found_work)),
            ("order", queue_order, "write", interrupt_order),
            ("map", unit_queue_map, "save", fail_after(unit_queue_map.save)),
            ("check", owner_work, "queue_output", fail_after(owner_work.queue_output)),
        )
        for step, module, name, interrupted in failures:
            with self.subTest(step=step):
                with patch.object(module, name, interrupted), self.assertRaises(WriteFailed):
                    _ = owner_transfer.run(self.unit)
                self.assertFalse(admission.is_stopped())
                self.assertEqual(self.snapshot(), before)

    def test_a_dead_tool_recovers(self) -> None:
        self.transfer_sources()
        before = self.snapshot()
        code = """
import os, signal, sys
from scripts.list_stop import list_stop
from scripts.production import owner_transfer

def stop(self: list_stop.ListStop) -> None:
    os.kill(os.getpid(), signal.SIGKILL)

list_stop.ListStop.start_check = stop
sys.exit(owner_transfer.main(["run", sys.argv[1]]))
"""
        result = subprocess.run([sys.executable, "-c", code, self.unit.id], capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
        record = admission.read()
        assert record is not None
        self.assertIs(record.state, admission.StopState.CHANGING)
        self.assertNotEqual(self.snapshot(), before)
        written = (self.plans / "mail-list.md").read_bytes()
        self.end("restore")
        self.assertEqual(self.snapshot(), before)
        # The dead tool saved no report, so the restore cannot tell if a person changed the text.
        self.assertEqual([path.read_bytes() for path in self.kept_documents()], [written])

    def test_an_entry_without_review_writes_nothing(self) -> None:
        _ = self.queue.write_text('["Send mail", "Write draft"]\n')
        additions = self.plans / "requests.md"
        _ = additions.write_text("- Save a copy\n")
        _ = self.review(add_ons=(additions,), marks={"Save a copy": AddOnKeep(done_when="The copy is available.")})
        _ = self.queue.write_text('["Send mail", "Revise draft", "Check delivery"]\n')
        before = self.snapshot()
        result = owner_transfer.run(self.unit)
        assert isinstance(result, owner_transfer.NeedsReview), result
        self.assertCountEqual([entry.words for entry, reason in result.entries if reason],
                              ["Revise draft", "Check delivery", "Save a copy"])
        self.assertFalse(admission.is_stopped())
        self.assertEqual(self.snapshot(), before)

        plan = self.plans / "work.md"
        other = self.plans / "work-list.md"
        _ = plan.write_text("# Work\n\n### Phase 1 — Send mail  · status: todo\n")
        _ = other.write_text("# Other work\n\n### Phase 1 — Check mail  · status: todo\n")
        _ = self.review(plans=(plan, other), marks={"Save a copy": Drop("No copy required.")})
        before = self.snapshot()
        collision = owner_transfer.run(self.unit)
        assert isinstance(collision, owner_transfer.NeedsReview), collision
        entry, reason = next(pair for pair in collision.entries if pair[0].path == plan)
        self.assertIs(entry.source, Source.PLAN)
        self.assertIn(str(other), reason)
        self.assertFalse(admission.is_stopped())
        self.assertEqual(self.snapshot(), before)

        other.unlink()
        closed = the_list.add(self.keeper, "Old work", owner=self.unit.id, source="nate",
                              changes={"item_type": ItemType.ENHANCEMENT})
        _ = the_list.close(self.keeper, closed.id, "Finished.", source="nate")
        vacant = the_list.add(self.keeper, "Find owner", owner=list_records.UnassignedOwner.NATE, source="nate",
                              changes={"item_type": ItemType.ENHANCEMENT})
        _ = self.queue.write_text('["Unmarked"]\n')
        _ = additions.write_text("- Remove work\n- Ask about work\n")
        mapping = owner_mapping.make(self.unit)
        keys = {row.entry.words: row.entry.key for row in mapping.reviewed}
        _ = owner_mapping.mark(self.unit.id, keys["Remove work"],
                               AddOnKeep(action=Action.REMOVE, answer=Answer.REMOVE, target=keys["Unmarked"]))
        _ = owner_mapping.mark(self.unit.id, keys["Work"], Keep(item=closed.number))
        _ = owner_mapping.mark(self.unit.id, keys["Ask about work"],
                               AddOnKeep(ask_on=vacant.number, recommend="queue: Keep it.", done_when="It works."))
        before = self.snapshot()
        missing = owner_transfer.run(self.unit)
        assert isinstance(missing, owner_transfer.NeedsReview), missing
        reasons = {entry.words: reason for entry, reason in missing.entries}
        self.assertEqual(reasons["Work"], "Choose an open item for this plan.")
        self.assertIn("Unmarked", reasons)
        self.assertIn("Ask about work", reasons)
        self.assertFalse(admission.is_stopped())
        self.assertEqual(self.snapshot(), before)

    def test_a_second_run_changes_nothing(self) -> None:
        _ = self.queue.write_text('["Send mail", "Check delivery"]\n')
        _ = self.review()
        _ = self.queue.write_text('["Check delivery", "Send mail"]\n')
        report = self.move()
        with redirect_stdout(io.StringIO()) as stopped:
            self.assertEqual(owner_transfer.main(["run", self.unit.id]), 0)
        self.assertIn("The List is stopped. Run release or restore.", stopped.getvalue())
        self.end("release")
        self.assertEqual(report.differences, (f"The order of {self.queue} changed.",))
        self.assertIn("new item", owner_transfer.report_path(self.unit.id).read_text())
        path = owner_transfer.report_path(self.unit.id)
        for difference in report.differences:
            self.assertIn(difference, path.read_text())
        before = self.snapshot()
        saved = {file: file.read_bytes() for file in path.parent.iterdir() if file.is_file()}
        stop = admission.read()
        self.assertEqual(owner_transfer.run(self.unit), owner_transfer.AlreadyMoved(path))
        self.assertEqual(admission.read(), stop)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual({file: file.read_bytes() for file in path.parent.iterdir() if file.is_file()}, saved)

    def test_a_late_answer(self) -> None:
        self.transfer_sources()
        original = owner_mapping.load(self.unit.id)
        queue_key = next(row.entry.key for row in original.reviewed if row.entry.source is Source.QUEUE)
        notes = self.plans / "notes.md"
        with notes.open("a") as stream:
            _ = stream.write("- Repeat delivery\n- Repeat phase\n")
        _ = self.review(marks={"Repeat delivery": AddOnKeep(same_as=queue_key),
                               "Repeat phase": AddOnKeep(same_as="L1")})
        with (self.plans / "mail.md").open("a") as stream:
            _ = stream.write("\n## Phase 2 — Archive\n    ### Item example\n\n**Goal:** Store the receipt.\n\n"
                             + "### Item format\nInclude the date.\n\n```\n### Example\n```\n\n"
                             + "#### Work Order\nSave the receipt.\n")
        report = self.move()
        self.end("release")
        rows = {row.entry.words: row for row in report.entries}
        document = plan_sequence.read((self.plans / "mail-list.md").read_text())
        with self.subTest(source="items"):
            self.assertEqual([self.item(number).title for number in document.numbers], ["Send mail", "Archive"])
        with self.subTest(source="plan"):
            self.assertIn("\n    ### Item example\n", document.lines[-1].body)
            self.assertIn("\n#### Work Order\n", document.lines[-1].body)
            self.assertIn("Store the receipt.", document.lines[-1].body)
            self.assertIn("#### Item format\nInclude the date.", document.lines[-1].body)
            self.assertIn("```\n### Example\n```", document.lines[-1].body)
        with self.subTest(source="move report"):
            text = owner_transfer.report_path(self.unit.id).read_text()
            section = text.partition("## Phases with no status")[2].split("## ")[0]
            self.assertIn(f"- L{document.numbers[-1]} Archive", section)
        question = rows["Save a copy"]
        plain = rows["Check delivery"]
        before = {item.id: item.state for item in the_list.records(self.keeper, include_closed=True)}
        first = "Keep a copy for the sender."
        second = "Send a receipt.\nInclude the date."
        for row, answer in ((question, first), (plain, second)):
            with self.subTest(words=row.entry.words):
                number, = row.items
                old = self.item(number)
                with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": self.parent.current_session}):
                    _ = owner_transfer.answer(self.unit, row.entry.key, answer)
                    _ = owner_transfer.answer(self.unit, row.entry.key, answer)
                changed = self.item(number)
                self.assertEqual(changed.agent_questions, old.agent_questions)
                note, = changed.log[len(old.log):]
                self.assertIn(answer.replace("\n", " "), str(note.what))
                self.assertIn(self.parent.name, str(note.what))
                if row == question:
                    self.assertIn(question.question, str(note.what))
                    asked, = changed.agent_questions
                    self.assertEqual(asked.question_id, question.question)
                    self.assertIsInstance(asked.status, list_records.AgentQuestionOpen)
        answers = owner_mapping.mapping_path(self.unit.id).with_name(f"{self.unit.id}-answers.json").read_text()
        self.assertIn(plain.entry.key, answers)
        records = cast(list[dict[str, str]], json.loads(answers))
        self.assertCountEqual([record["text"] for record in records], [first, second])
        self.assertEqual({item.id: item.state for item in the_list.records(self.keeper, include_closed=True)}, before)

        for words, holder in (("Repeat delivery", plain.items[0]), ("Repeat phase", 1),
                              ("Archive", rows["Archive"].items[0])):
            row = rows[words]
            if words != "Archive":
                self.assertEqual((row.items, row.holder), ((), holder))
                self.assertIn(f"L{holder}", row.note)
            _ = owner_transfer.answer(self.unit, row.entry.key, "Keep " + words)
            self.assertIn("Keep " + words, str(self.item(holder).log[-1].what))

        answered = the_list.answer_question(self.keeper, f"L{question.items[0]}", question.question,
                                             list_records.FoundWorkAnswer.QUEUE, "Save it.", "save-copy")
        status = answered.agent_questions[0].status
        assert isinstance(status, list_records.AgentQuestionAnswer) and isinstance(status.number, int)
        _ = owner_transfer.answer(self.unit, question.entry.key, "Use the archive.")
        self.assertIn("Use the archive.", str(self.item(status.number).log[-1].what))

    def child_action(self, operation: Callable[[], object]) -> Callable[[], int]:
        folder = list_records.folder(self.keeper)

        def run() -> int:
            self.assertEqual(list_records.folder(self.keeper), folder)
            _ = operation()
            return 0

        return run

    def finish_child(self, child: ForkChild) -> None:
        result = child.result(timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def run_child(self, operation: Callable[[], object]) -> None:
        with ForkChildren() as children:
            self.finish_child(children.start(self.child_action(operation)))

    def waiting_command(self, command: str, action: str, existing: str, extra: str) -> None:
        with ForkChildren() as children:
            read, write = children.pipe()

            def operate() -> None:
                os.environ["CLAUDE_CODE_SESSION_ID"] = self.unit.current_session
                with os.fdopen(write, "w", buffering=1) as stream, redirect_stderr(stream), redirect_stdout(io.StringIO()):
                    if command == "rename":
                        _ = unit_queue.rename_dependencies(self.unit.id, "old", "new")
                    elif command == "reorder":
                        with admission.operation():
                            the_list.move_before(self.keeper, extra, existing)
                    elif command == "title":
                        with admission.operation():
                            _ = the_list.save_title(self.keeper, existing, action, "Keep me", "Changed " + action)
                    else:
                        args = ["add", "--text", "Extra work"] if command == "add" else [command]
                        self.assertEqual(unit_queue.main(args), 0)

            child = children.start(self.child_action(operate), pass_fds=(write,))
            with os.fdopen(read, closefd=False) as errors:
                ready, _, _ = select.select([errors], [], [], 10)
                self.assertTrue(ready, "The queue command did not report the stop.")
                self.assertIn("The List is stopped.", errors.readline())
                # Recovery and the waiting command must have separate admission.
                self.run_child(lambda: self.end(action))
                self.assertFalse(admission.is_stopped())
            self.finish_child(child)

    def test_waiting_queue_commands(self) -> None:
        self.enterContext(conf.one_read_per_file())
        existing = the_list.add(self.keeper, "Keep me", owner=self.unit.id, source="nate",
                                changes={"item_type": ItemType.ENHANCEMENT})
        _ = the_list.queue_item(self.keeper, existing.id, top=False, source="nate")
        first = unit_queue.QueuedItem("Prepare", "old/page")
        second = unit_queue.QueuedItem(f"{existing.id} Keep me")
        original = json.dumps([unit_queue.stored(first), second.text]).encode()
        _ = self.queue.write_bytes(original)
        _ = self.review()
        stores = (Path(os.environ["SHOWRUNNER_STATE_DIR"]), self.queue.parent)
        for commands in (("add", "done", "clear", "rename", "title"), ("reorder",)):
            extra = ""
            if "reorder" in commands:
                last = the_list.add(self.keeper, "Move me", owner=self.unit.id, source="nate",
                                    changes={"item_type": ItemType.ENHANCEMENT})
                extra = last.id
                _ = the_list.queue_item(self.keeper, extra, top=False, source="nate")
            self.run_child(self.move)
            data = owner_transfer.report_path(self.unit.id).with_suffix(".json")
            report = cast(owner_transfer.ReportData, json.loads(data.read_text()))
            number, = next(row["items"] for row in report["entries"] if row["entry"]["words"] == first.text)
            self.assertEqual(self.item(number).owner, self.unit.id)
            # Each case gets the same private stores at the switch. The backup stays read-only.
            fixture = self.root / commands[0]
            for store in stores:
                _ = shutil.copytree(store, fixture / store.name)
            for command in commands:
                for action in ("release", "restore"):
                    with self.subTest(command=command, action=action):
                        for store in stores:
                            shutil.rmtree(store)
                            _ = shutil.copytree(fixture / store.name, store)
                        self.waiting_command(command, action, existing.id, extra)
                        self.check_waiting_command(command, action, existing, extra, number, first, second, original)

    def check_waiting_command(self, command: str, action: str, existing: ListItem, extra: str, number: int,
                              first: unit_queue.QueuedItem, second: unit_queue.QueuedItem, original: bytes) -> None:
        more = unit_queue.QueuedItem("Extra work")
        restored = {"add": [first, second, more], "done": [second], "clear": [],
                    "rename": [unit_queue.QueuedItem(first.text, "new/page"), second]}
        if command == "title":
            self.assertEqual(self.item(existing.number).title, "Changed " + action)
        if command == "reorder":
            tail = () if action == "restore" else (f"L{number}",)
            self.assertEqual(queue_order.read(self.unit.id), (extra, existing.id, *tail))
        rows = unit_queue_map.read(self.unit.id)
        if action == "restore":
            self.assertIs(rows, unit_queue_map.WorkSource.OLD)
            self.assertEqual(unit_queue.read_items(self.unit.id), restored.get(command, [first, second]))
            if command != "reorder":
                self.assertEqual(queue_order.read(self.unit.id), (existing.id,))
            return
        self.assertEqual(self.queue.read_bytes(), original)
        assert isinstance(rows, tuple)
        self.assertEqual(rows[:2], (QueueRow(1, first.text, first.after, MadeItem(number)),
                                    QueueRow(2, second.text, "", NamedItem(existing.number))))
        item = self.item(number)
        kept = self.item(existing.number)
        self.assertIs(kept.state, ItemState.QUEUED)
        self.assertEqual(the_list.queue_row_ended(kept, unit_queue_map.row_key(self.unit.id, rows[1])),
                         command == "clear")
        self.assertEqual(the_list.queue_row_ended(item, unit_queue_map.row_key(self.unit.id, rows[0])),
                         command in ("done", "clear"))
        if command == "add":
            added, = rows[2:]
            assert isinstance(added.item, MadeItem)
            new = self.item(added.item.number)
            self.assertEqual((new.title, new.state), (more.text, ItemState.QUEUED))
            self.assertEqual(queue_order.read(self.unit.id), (existing.id, item.id, new.id))
        elif command == "done":
            self.assertIs(item.state, ItemState.WORKING)
        elif command == "clear":
            self.assertEqual((item.state, item.closing_words), (ItemState.CLOSED, "Removed with /unit:queue clear"))
        else:
            self.assertIn(ItemMark.BLOCKED, item.marks)
            self.assertIn("After old/page", item.next_step)

    def add_style_ledger(self) -> None:
        """Give the unit a checkout with a ticket ledger."""
        checkout = self.root / "style-checkout"
        _ = subprocess.run(["git", "init", "-q", str(checkout)], check=True, capture_output=True, timeout=20)
        self.unit = staff.set_worktree(self.unit.id, staff.PresentWorktree(remote.local_machine(), checkout),
                                       expected=self.unit.worktree)
        database = self.root / "style" / checkout.name / "ledger.sqlite"
        database.parent.mkdir(parents=True)
        with closing(sqlite3.connect(database)) as connection, connection:
            _ = connection.execute("CREATE TABLE tickets (unit TEXT, state TEXT)")
            _ = connection.executemany("INSERT INTO tickets VALUES (?, ?)", [
                (self.unit.id, "assigned"), (self.unit.id, "checkpointed"), (self.unit.id, "merged"), ("other", "assigned")])

    def test_a_style_team_gets_one_item(self) -> None:
        plan = self.plans / "style.md"
        _ = plan.write_text("# Style\n\n> **Standing:** style_plan.py\n\n### Phase 1 — Ticket 7  · status: todo\n")
        for prior, ledger in ((False, False), (False, True), (True, True)):
            with self.subTest(existing=prior, ledger=ledger):
                if ledger and not prior:
                    self.add_style_ledger()
                if prior:
                    previous = the_list.add(self.keeper, "Style tickets", owner=self.unit.id, source="style",
                        changes={"item_type": ItemType.TASK, "tags": (list_records.Tag("style team"),),
                                 "state": ItemState.WORKING, "eta": list_records.EtaStatus.NO_ETA_YET,
                                 "latest_status": "1 open, 0 merged, 0 dropped"})
                else:
                    previous = None
                _ = self.review(plans=(plan,))
                report = self.move()
                self.assertEqual(report.documents, ())
                item, = the_list.records(self.keeper, include_closed=True)
                self.assertEqual(style_item.style_item_numbers((item,)), {self.unit.id: frozenset({item.number})})
                counts = "2 open, 1 merged, 0 dropped" if ledger else "0 open, 0 merged, 0 dropped"
                self.assertEqual((item.title, item.latest_status), ("Style tickets", counts))
                row, = (entry for entry in report.entries if entry.entry.source == Source.PLAN)
                self.assertEqual((row.items, row.made), ((item.number,), not prior))
                self.assertEqual(item.requested_by, previous.requested_by if previous is not None else self.unit.id)
                if previous is not None:
                    self.assertEqual(item.number, previous.number)
                self.end("release" if prior else "restore")


if __name__ == "__main__":
    _ = unittest.main()
