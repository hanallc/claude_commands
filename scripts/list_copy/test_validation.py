"""Check the names, report, comparison and clock of a List validation run."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import cast, override
from unittest.mock import Mock, PropertyMock, patch

from scripts.lib import cancellation, conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.showrunner_state import STATE_ROOT_ENV
from scripts.list_copy import inside, list_copy, manifest, validation
from scripts.list_copy.box import INSTALLED, REAL_CODE, SealedCopy, same_start
from scripts.list_copy.inside import ScriptedRole
from scripts.list_copy.proof import Item, Page
from scripts.list_copy.validation_actions import (
    KEEPER, PRODUCER, AnswerQuestion, BrokenWrite, FailedSend, FileQuestion, MoveUp, OldStep, Operation, Part, Press,
    Refusal, RestartPages, RestoreFile, Together, Tool, WriteFile,
)
from scripts.list_copy.validation_list import BASE, PARTS
from scripts.list_copy.validation_plans import Line, approve, stopped
from scripts.list_copy.validation_result import (
    JoinedReport, Names, NotBuilt, OperationResult, PartResult, Report, read_report, write_joined_report,
    write_report,
)
from scripts.list_copy.wait import Failed, wait_for
from scripts.production import (
    list_exchange, list_records, list_settings, plan_approval, plan_press, queue_order, record_store, staff, test_the_list, the_list,
)
from scripts.production.staff_rows_test_support import OTHER, RUNNER
from scripts.review_links import change_page, image_store, item_links, list_page, review_link, review_submissions, staff_names
from scripts.review_links.browser_test_support import MarionetteFirefox, shared_firefox


def expected_rows() -> set[str]:
    """Use the row numbers from sections 2 and 4 of the work queue plan."""
    tables = {
        "rules": "1 2 3 4 5 6 7 8",
        "readiness": "owner marks.question marks.needs_me marks.paused marks.blocked after missing cycle not_before",
        "result": "1 2 3 4 5 5a 6 7 8 9 10 11",
        "take": "1 2 3 4 5",
        "wake": "1 2 3 4 5 6 7 8 9 10",
        "design": "1 1a 1b 2 3 4 5 6 7 8 9",
        "rule12": "1 2 3 4 5 6 7 8 9 10 11",
        "approval": "1.now 1.queue 2.now 2.queue 3.now 3.queue 4.now 4.queue 5.now 5.queue",
        "counted": "1 2 3 4 5 6 7",
        "after": "add cycle remove delivered closed",
    }
    rows = {f"{table}.{row}" for table, names in tables.items() for row in names.split()}
    for key in conf.read(conf.repository_root() / "config/workflow.conf").keys():
        match key.split("."):
            case ["types", name, "workflow"]:
                rows.add(f"workflow.{name}")
            case ["marks", name, "shown"]:
                rows.update((f"marks.{name}.set", f"marks.{name}.remove"))
            case ["states" | "steps" | "buttons" | "found_work", _, "shown"]:
                rows.add(key.removesuffix(".shown"))
            case _:
                continue
    return rows


class OperationTests(unittest.TestCase):
    def test_each_row_has_one_action(self) -> None:
        rows = expected_rows()
        operations = [entry for part in PARTS for entry in part.operations]
        self.assertEqual([entry.name for entry in operations if isinstance(entry.action, NotBuilt)], [])
        # These are the action values of the List page forms.
        buttons = {"buttons.works": "works", "buttons.not_fixed": "not works",
                   "buttons.close": "remove", "buttons.mark_read": "read"}
        names = [entry.name for entry in operations]
        self.assertCountEqual((name for name in names if name in rows), rows)
        self.assertEqual(len(names), len(set(names)), "Each setup and follow-up action needs its own name.")
        for entry in operations:
            with self.subTest(operation=entry.name):
                action = entry.action
                if entry.name in buttons:
                    self.assertEqual(action, Press(f'button[name="action"][value="{buttons[entry.name]}"]'))
                elif entry.name == "rules.2":
                    self.assertIsInstance(action, MoveUp)
                elif entry.name == "workflow.question":
                    self.assertIsInstance(action, FileQuestion)
                elif entry.name == "states.answered":
                    self.assertIsInstance(action, AnswerQuestion)
                    if isinstance(action, AnswerQuestion):
                        self.assertEqual(action.arguments[0], "--text")
                elif isinstance(action, Press):
                    self.assertTrue(action.selector.strip())
                elif isinstance(action, Tool):
                    self.assertFalse(entry.name.startswith("buttons.") and entry.name in rows, "A button needs a browser press.")
                    self.assertTrue(action.arguments)
                    if entry.name in ("workflow.investigation", "workflow.proposal.deliver"):
                        self.assertTrue(item_links.report_link(action.arguments[action.arguments.index("--proof") + 1]))
                    if isinstance(action, Refusal):
                        self.assertTrue(action.reason.strip())

    def test_each_part_uses_its_own_items_and_roles(self) -> None:
        owners: dict[str, str] = {}
        for part in PARTS:
            made: set[str] = set()
            for entry in part.operations:
                with self.subTest(part=part.name, operation=entry.name):
                    action = entry.action.action if isinstance(entry.action, (FailedSend, BrokenWrite)) else entry.action
                    if isinstance(action, Together):
                        action = action.tool
                    if isinstance(action, Tool):
                        self.assertIn(action.role, (PRODUCER, KEEPER, *part.roles))
                    new = list(entry.makes)
                    if isinstance(action, FileQuestion) or (
                        isinstance(action, Tool) and action.arguments[0] == "add" and not isinstance(action, Refusal)
                    ):
                        new.append(entry.items[0])
                    self.assertFalse(made.intersection(new))
                    made.update(new)
                    self.assertFalse(set(entry.items) - made)
            for name in (*made, *part.roles):
                self.assertEqual(owners.setdefault(name, part.name), part.name)

    def test_each_action_uses_items_from_earlier_additions(self) -> None:
        made: set[str] = set()
        waiting: dict[str, str] = {}
        started: set[str] = set()
        delivered: set[str] = set()
        answered: set[str] = set()
        for entry in BASE.operations:
            action = entry.action
            with self.subTest(operation=entry.name):
                self.assertTrue(entry.items)
                self.assertTrue(all(item.strip() for item in entry.items))
                if isinstance(action, AnswerQuestion):
                    answered.add(entry.items[0])
                if entry.name == "buttons.mark_read":
                    self.assertIn(entry.items[0], answered)
                if isinstance(action, Tool):
                    arguments = action.arguments
                    if arguments[0] == "start":
                        started.add(arguments[1])
                    if arguments[0] == "deliver":
                        delivered.add(entry.items[0])
                    if entry.name in ("take.4", "after.delivered", "after.closed"):
                        predecessor = entry.items[0]
                        if entry.name == "after.closed":
                            self.assertEqual(arguments[0], "close")
                            self.assertNotIn(predecessor, delivered)
                        else:
                            self.assertEqual(arguments[0], "deliver")
                        self.assertIn(predecessor, waiting.values())
                        for follower, source in waiting.items():
                            if source == predecessor:
                                self.assertNotIn(follower, started)
                                if entry.name == "take.4":
                                    self.assertEqual(follower, "task")
                    if arguments[0] in ("queue", "move", "start"):
                        self.assertIn(arguments[1], entry.items)
                    for index, flag in enumerate(arguments):
                        if flag in ("--id", "--before"):
                            self.assertIn(arguments[index + 1], entry.items)
                        if flag == "--blocked-by":
                            if not isinstance(action, Refusal):
                                _ = waiting.pop(entry.items[0], None)
                            for link in arguments[index + 1:]:
                                if link.startswith("--"):
                                    break
                                self.assertIn(link.partition(":")[0], entry.items)
                                if "Blocked" in arguments and link.endswith(":Delivered"):
                                    waiting[entry.items[0]] = link.partition(":")[0]
                if isinstance(action, FileQuestion) or (
                    isinstance(action, Tool) and action.arguments[0] == "add" and not isinstance(action, Refusal)
                ):
                    created, *used = entry.items
                    self.assertNotIn(created, made)
                    self.assertFalse(set(used) - made)
                    made.add(created)
                else:
                    self.assertFalse(set(entry.items) - made)


class ResultTests(unittest.TestCase):
    def test_changes_keep_only_changed_fields_and_name_the_counter_and_queue(self) -> None:
        names = Names({41: "task", 42: "repair"}, {}, validation.START)
        before: validation.Records = {
            "task": {"state": "New", "marks": ["Blocked"], "title": "First"},
            ".next-number": {"next": 42},
        }
        after: validation.Records = {
            "task": {"state": "Queued", "title": "First"},
            "repair": {"state": "New"},
            "north/queue": {"items": ("L42", "L41")},
            ".next-number": {"next": 43},
        }
        self.assertEqual(names.normalize(validation.changes(before, after, names)), {
            "task": {"state": "Queued", "marks": None},
            "repair": {"state": "New"},
            "north/queue": {"items": ["repair", "task"]},
            ".next-number": {"next": "after repair"},
        })

    def test_each_copy_uses_the_same_names_and_keeps_the_planned_delay(self) -> None:
        start = datetime(2030, 1, 1, tzinfo=UTC)
        for delay in (0, 62):
            with self.subTest(press_delay=delay):
                names = Names({}, {}, start)
                names.operation("deliver", datetime(2030, 1, 2, 18, tzinfo=UTC))
                names.operation("works", datetime(2030, 1, 2, 19, tzinfo=UTC))
                pressed = datetime(2030, 1, 3, 2) + timedelta(seconds=delay)
                words = f"Live since Jan 03, 2030, 01:00 +07. nate pressed Works on {pressed:%b %d, %Y, %H:%M} +07."
                self.assertEqual(names.normalize({"log": [words], "text": words}),
                                 {"log": ["Live since deliver. nate pressed Works on works."],
                                  "text": "Live since deliver. nate pressed Works on works."})
        for number, owner, delay, day, offset in (
            (31, "staff-a", 1, "2030-01-02", "+86400s"),
            (310, "staff-b", 8, "2030-01-03", "+172800s"),
        ):
            with self.subTest(number=number), patch.dict(os.environ, {"USER_ZONE": "America/New_York"}):
                names = Names({number: "repair"}, {owner: "north"}, start)
                names.operation("add", start)
                names.operation("queue", start + timedelta(minutes=1))
                opened = start + timedelta(seconds=delay)
                queued = opened + timedelta(minutes=1)
                schedule = {"start": day + "T00:00:00Z", "repeat": "FREQ=DAILY;UNTIL=20300105T000000Z",
                            "exceptions": [{"number": number, "start": "2030-01-04T00:00:00Z"}]}
                planned = {"start": offset, "repeat": "FREQ=DAILY;UNTIL=+345600s",
                           "exceptions": [{"number": number, "start": "+259200s"}]}
                actual = names.normalize({
                    "schedule": json.dumps(schedule),
                    "log": [{"time": opened.isoformat(), "schedule": schedule}],
                    "eta": {"after": "2030-01-01/2030-01-01T06:00Z"},
                    "blocked_by": json.dumps([[number, "after"]]),
                    f"L{number}.md": {"number": str(number), "owner": owner, "opened": opened.isoformat(),
                                     "not_before": "2030-01-01T01:00:00+00:00", "place": number},
                    "outbox": [{"time": queued.timestamp(), "text": f"{owner} queued L{number} at {queued}"}],
                    "work": {owner: [{"item": number, "reason": f"after L{number}0"}]},
                })
                self.assertEqual(actual, {
                    "schedule": json.dumps(planned),
                    "log": [{"time": "add", "schedule": planned}],
                    "eta": {"after": "+18000s/+21600s"},
                    "blocked_by": '[["repair", "after"]]',
                    "repair.md": {"number": "repair", "owner": "north", "opened": "add",
                                  "not_before": "+3600s", "place": number},
                    "outbox": [{"time": "queue", "text": "north queued repair at queue"}],
                    "work": {"north": [{"item": "repair", "reason": f"after L{number}0"}]},
                })

    def test_random_labels_and_run_ids_get_names_from_their_operation(self) -> None:
        for number, mark, won, lost in ((41, "a", "first", "second"), (57, "b", "second", "first")):
            with self.subTest(number=number):
                names = Names({number: "task", number + 1: "bug"}, {}, validation.START)
                names.operation("take", validation.START)
                names.runs.update({f"run-take-{won}": "run-take", f"run-take-{lost}": "run-take-lost"})
                later = validation.START + timedelta(hours=1, seconds=int(won == "second"))
                actual = names.normalize({
                    "runs": f"run-take-{won} run-take-{lost}",
                    "event": mark * 24,
                    "error": f"/list/.L{number}.md.{number}.{mark}x_9.tmp",
                    "words": f"items {number} and {number + 1}",
                    "wake": f"not-before:{number}:2030-01-01T13:00:00+00:00",
                    "at": later.isoformat(),
                    # The labels come in the order of their hashes. Only the item number is different.
                    "exchanges": {label * 64: {"item": f"L{item}", "number": str(item)}
                                  for label, item in zip("ab", (number, number + 1) if won == "first" else (number + 1, number))},
                })
                self.assertEqual(actual, {"runs": "run-take run-take-lost", "event": "id:take", "error": "/list/.task.md.tmp",
                                          "words": "items task and bug", "wake": "not-before:task:+3600s", "at": "take+1h",
                                          "exchanges": {"id:take.2": {"item": "bug", "number": "bug"},
                                                        "id:take.3": {"item": "task", "number": "task"}}})

    def test_a_question_without_a_review_submission_gets_stable_names(self) -> None:
        names = Names({}, {}, validation.START)
        names.operation("scan", validation.START)
        names.questions["Q12"] = "scan"
        fields = {"review_id": "Q12", "draft": "r6-" + "a" * 32, "sha256": "b" * 64}
        actual = names.normalize({"question_registration": json.dumps(["north", "open", fields])})
        expected = {"review_id": "review:scan", "draft": "draft:scan", "sha256": "proof:scan"}
        self.assertEqual(actual, {"question_registration": json.dumps(["north", "open", expected])})

    def test_the_evidence_of_a_question_tells_only_if_each_table_has_rows(self) -> None:
        names = Names({}, {}, validation.START)
        names.questions["Q12"] = "scan"
        details: dict[str, object] = {"review_submission": {"evidence": {"rows": [1], "sections": [{"rows": []}]}}}
        actual = names.normalize({"question_registration": json.dumps(["north", "open", details])})
        expected = {"review_submission": {"evidence": {"sections": [{"has_rows": False}], "has_rows": True}}}
        self.assertEqual(actual, {"question_registration": json.dumps(["north", "open", expected])})

    def test_outbox_preserves_the_request_without_the_session_or_style_text(self) -> None:
        names = Names({}, {}, validation.START)
        names.operation("add", validation.START)
        names.operation("move", validation.START + timedelta(hours=1))
        for stamp, session, guide in ((1, "first", "old style"), (2100000000, "second", "new style")):
            with self.subTest(session=session):
                line = {"program": "claude", "time": stamp, "text": "draft text", "answer": "accepted",
                        "arguments": ["--session-id", session, "--model", "model", "--system-prompt", guide,
                                      "--effort", "high", "-p", "draft"]}
                self.assertEqual(names.normalize([line]), [
                    {"program": "claude", "time": "move", "text": "draft text", "answer": "accepted",
                     "arguments": ["--session-id", "--model", "model", "--system-prompt", "--effort", "high",
                                   "-p", "draft"]},
                ])

    def test_report_names_each_failure_and_missing_part(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        names = Names({41: "repair"}, {}, validation.START)
        names.operation("add", validation.START)
        generation = "a" * 32
        names.copied_faults.add(generation)

        def alert(source: str, message: str) -> dict[str, object]:
            return {"program": "send", "time": 0, "text": "", "answer": "sent",
                    "arguments": ["--from", "review_save_bug", "--text", message, "--key",
                                  f"review-save-fault:load:{source}:0", "--once-per-key"]}

        alerts = names.normalize([
            alert(generation, "Studio works again."),
            alert(generation, "FileNotFoundError: /list/L41.md"),
            alert(generation, "FileNotFoundError: Item 41"),
            alert("b" * 32, "FileNotFoundError: draft.md"),
        ])
        write_report(folder, "abc", [
            OperationResult("add", {}, alerts, NotBuilt("23"), {"repair": {"step": NotBuilt("21")}}),
            OperationResult("move", {}, [], {}, {}, ("missing row", "page error")),
        ], expected=3)
        report = cast(dict[str, object], json.loads((folder / "report.json").read_text(encoding="utf-8")))
        self.assertEqual((report["revision"], report["count"], report["not_built_count"]), ("abc", 2, 2))
        self.assertEqual(report["expected_count"], 3)
        self.assertEqual(report["not_built"], [
            {"operation": "add", "part": "work", "step": "23"},
            {"operation": "add", "part": "pages.repair.step", "step": "21"},
        ])
        self.assertEqual(report["failures"], [{"operation": "move", "detail": "missing row"},
                                             {"operation": "move", "detail": "page error"}])
        operations = cast(list[dict[str, object]], report["operations"])
        self.assertEqual(operations[0]["pages"], {"repair": {"step": {"value": "not built", "step": "21"}}})
        def messages(lines: object) -> list[str]:
            return [line["arguments"][3] for line in cast(list[dict[str, list[str]]], lines)]

        self.assertEqual(messages(report["background"]), ["Studio works again."])
        self.assertEqual(messages(operations[0]["outbox"]), [
            "FileNotFoundError: /list/repair.md", "FileNotFoundError: repair", "FileNotFoundError: draft.md"])

    def test_compare_names_only_the_operations_and_parts_that_change(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        approved, new = root / "approved", root / "new"
        add = OperationResult("add", {"repair": {"state": "open"}}, [], {}, {})
        queue = OperationResult("queue", {}, [], {"north": ["repair"]}, {"repair": {"later": "applied"}})
        move = OperationResult("move", {}, [], {}, {})
        original = [add, queue]
        changed_add = OperationResult("add", {}, ["request"], {}, {})
        changed_queue = OperationResult("queue", {}, [], {}, {"repair": {"later": "error"}}, ("no row",))
        missing = OperationResult("design.4", NotBuilt("18"), [], {}, {})
        built = OperationResult("design.4", {"repair": {"design": "started"}}, [], {}, {})
        refused = OperationResult("after.cycle", {}, [], {}, {}, refusal="cannot make a circle")
        other_reason = OperationResult("after.cycle", {}, [], {}, {}, refusal="missing item")

        def requests(first: str, second: str, repeated: str) -> OperationResult:
            names = Names({}, {}, validation.START)
            names.operation("press", validation.START)
            records = names.normalize([{"request": identity} for identity in (first, second, repeated)])
            outbox = names.normalize([{"program": "send", "time": 0, "arguments": ["--key", "review:" + identity * 64]}
                                      for identity in (first, second, repeated)])
            return OperationResult("press", records, outbox, {}, {})

        pair = requests("a", "b", "a")
        for baseline, results, expected in (
            (original, [add, queue], ""),
            (original, [changed_add, changed_queue], "add: records\nadd: outbox\nqueue: work\nqueue: pages\nqueue: failures\n"),
            (original, [queue, move], "add: removed\nmove: added\n"),
            (original, [queue, add], "add: order\nqueue: order\n"),
            ([add, add], [changed_add, add], "add: records\nadd: outbox\n"),
            ([missing], [built], "design.4: records\n"),
            ([refused], [other_reason], "after.cycle: refusal\n"),
            ([pair], [requests("c", "d", "c")], ""),
            ([pair], [requests("c", "d", "d")], "press: records\npress: outbox\n"),
        ):
            with self.subTest(results=results):
                write_report(approved, "first", baseline, expected=len(baseline))
                write_report(new, "second", results, expected=len(results))
                for folder, seconds in ((approved, 10.0), (new, 20.0)):
                    report = read_report(folder)
                    write_joined_report(folder, report["revision"], [
                        PartResult("base", 0, report["expected_count"], seconds, report)])
                with redirect_stdout(io.StringIO()) as output:
                    status = list_copy.main(["compare", str(approved), str(new)])
                self.assertEqual((status, output.getvalue()), (1 if expected else 0, expected))


@contextmanager
def temporary_run(root: Path) -> Generator[validation.Validation]:
    work = root / "work"
    work.mkdir()
    outbox = work / "outbox.jsonl"
    outbox.touch()
    state = root / "state"
    state.mkdir()
    with (patch.dict(os.environ, {STATE_ROOT_ENV: str(state)}),
          patch.object(staff, "list_keeper_id", return_value=RUNNER.id),
          patch.object(validation, "SEALED", root),
          patch.object(validation, "REPORT", work / "report"),
          patch.object(validation, "CLOCK_OFFSET", work / "clock-offset"),
          patch.object(inside, "OUTBOX", outbox),
          patch.object(inside, "SEND_OUTCOME", work / "send-outcome")):
        pages = Mock(spec=validation.Pages, read=Mock(return_value={"state": "new"}),
                     workflow=Mock(return_value={"lane": ["In progress"]}))
        yield validation.Validation({OTHER.name: ScriptedRole(OTHER)}, pages)


def save_item(number: int, title: str, owner: str) -> None:
    identity = f"L{number}"
    fields = {"id": identity, "number": str(number), "title": title, "owner": owner,
              "state": "New", "next_step_length": "0", "latest_status_length": "0",
              "evidence_length": "0", "done_when_length": "0"}
    body = list_records.NEXT_STEP_SECTION + "".join(
        record_store.section(heading) for heading in ("Latest status", "Evidence", "Done when", "Log"))
    list_records.item_store(RUNNER.id).write(identity, fields, body)


def add_outbox_line(root: Path, arguments: Sequence[str], answer: str, *, text: str = "") -> None:
    """Add one send to the outbox of `temporary_run`."""
    line: inside.OutboxLine = {"time": 0.0, "program": "send", "arguments": list(arguments), "text": text, "answer": answer}
    with (root / "work/outbox.jsonl").open("a", encoding="utf-8") as stream:
        _ = stream.write(json.dumps(line) + "\n")


class WorkReadTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.fixture: test_the_list.TheListTests = test_the_list.TheListTests()

    @override
    def setUp(self) -> None:
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def test_work_read_distinguishes_hidden_and_shown_items_without_a_place(self) -> None:
        keeper = test_the_list.MORTY.id
        list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
        new = self.fixture.add("New", changes={"item_type": list_records.ItemType.BUG})
        queued = self.fixture.add("Queued", changes={"item_type": list_records.ItemType.BUG})
        _ = the_list.queue_item(keeper, queued.id, top=False, source=RUNNER.name)
        question = self.fixture.add("Question", changes={"item_type": list_records.ItemType.QUESTION, "owner": OTHER.id})
        # The copied List holds items that no operation made.
        _ = self.fixture.add("Copied", changes={"item_type": list_records.ItemType.BUG})
        items = {record.title: Item(keeper, record.id) for record in (new, queued, question)}
        items["Reserved"] = Item(keeper, "L999")
        roles = {row.name: ScriptedRole(row) for row in (RUNNER, OTHER)}

        def read() -> dict[str, list[tuple[object, ...]]]:
            work = cast(dict[str, list[dict[str, object]]], validation.work_read(items, roles, tuple(roles)))
            return {owner: [(row["item"], row["state"], row["visible"], row["place"]) for row in rows]
                    for owner, rows in work.items()}

        shown = read()
        self.assertCountEqual(shown[RUNNER.name], [(queued.id, "queued", True, 1), (new.id, "new", True, "no place")])
        self.assertEqual(shown[OTHER.name], [(question.id, "new", False, "no place")])
        _ = queue_order.path(RUNNER.id).write_text("{}", encoding="utf-8")
        self.assertIn((queued.id, "queued", True, "no place"), read()[RUNNER.name])


def operation_named(name: str) -> Operation:
    return next(row for part in PARTS for row in part.operations if row.name == name)


@contextmanager
def item_page(root: Path, body: str) -> Generator[validation.Pages]:
    browser = shared_firefox()
    document = root / "item.html"
    _ = document.write_text(f'<!doctype html><section id="item">{body}</section>', encoding="utf-8")
    with browser.page(document.as_uri(), 1024, 768):
        browser.wait_for_load(document.as_uri())
        with patch.dict(os.environ, {"CONF_DIR": str(conf.repository_root() / "config")}):
            pages = validation.Pages(Mock(spec=inside.PageServer))
        pages.tab_page = Page(browser, pages.server)
        with patch.object(pages, "open_item", return_value="#item"):
            yield pages


class RunTests(unittest.TestCase):
    def test_the_page_shows_when_the_wait_ends(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        body = '<div class="list-row"><small data-list-readiness></small></div>'
        with (temporary_run(root) as run, item_page(root, body) as pages,
              patch.object(run, "act", return_value=("", {})), patch.object(validation, "work_read", return_value={})):
            run.pages = pages
            list_records.item_store(RUNNER.id).folder().mkdir(parents=True)
            save_item(41, "Waiting", OTHER.id)
            for name, ready in (("readiness.not_before.passed", "Ready"), ("wake.3", "No owner"),
                                ("wake.10.failed", "Ready")):
                with self.subTest(name=name):
                    operation = operation_named(name)
                    key, = operation.items
                    run.items = {key: Item(RUNNER.id, "L41")}
                    waiting = ("No owner, " if ready == "No owner" else "") + "Not before 12:00 EST"
                    results: list[object] = []
                    for line in (waiting, ready):
                        _ = pages.page.script("document.querySelector('small').textContent = arguments[0];", line)
                        result = run.run(operation, validation.START)
                        self.assertEqual(result.failures, ())
                        results.append(result.pages)
                    self.assertNotEqual(*results)
                    self.assertIn("Not before", str(results[0]))
                    self.assertNotIn("Not before", str(results[1]))
                    self.assertIn(ready, str(results[1]))

    def test_the_staff_record_shows_a_pause_and_a_resume(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "staff.json"
        done = subprocess.CompletedProcess[str]([], 0, stdout="ok", stderr="")
        with (temporary_run(root) as run, patch.dict(os.environ, {"STAFF_FILE": str(path)}),
              patch.object(ScriptedRole, "tool", return_value=done), patch.object(validation, "work_read", return_value={})):
            run.roles.update({PRODUCER: ScriptedRole(OTHER), "flow-west": ScriptedRole(RUNNER)})
            pause = staff.Paused(validation.START.isoformat(), OTHER.name, "Check the pause.")
            for name in ("rules.6", "rules.6.resume"):
                with self.subTest(name=name):
                    results: list[object] = []
                    for hold in (staff.Active(), pause):
                        row = replace(RUNNER, paused=hold)
                        _ = path.write_text(json.dumps({"schema": 1, "rows": [row.to_json(), OTHER.to_json()]}))
                        result = run.run(operation_named(name), validation.START)
                        self.assertEqual(result.failures, ())
                        results.append(result.records)
                    self.assertNotEqual(*results)
                    self.assertIn("active", str(results[0]))
                    self.assertIn("paused", str(results[1]))

    def test_a_reply_command_does_not_prove_question_delivery(self) -> None:
        for delivered in (False, True):
            root = Path(self.enterContext(tempfile.TemporaryDirectory()))
            with (self.subTest(delivered=delivered), temporary_run(root) as run,
                  patch.object(review_link, "review_root", return_value=root),
                  patch.object(manifest, "wait_seconds", return_value=0),
                  patch.object(validation, "work_read", return_value={})):
                run.roles[PRODUCER] = ScriptedRole(OTHER)
                store = list_records.item_store(RUNNER.id)
                store.folder().mkdir(parents=True)
                request = "a" * 32

                def file_question(recipient: staff.StaffId, words: str) -> dict[str, object]:
                    save_item(41, words, recipient)
                    fields, body = store.read("L41")
                    submission: dict[str, object] = {"request_id": request, "evidence": {}}
                    fields["question_registration"] = json.dumps([recipient, "open", {
                        "since": validation.START.isoformat(), "review_id": "Q1", "review_submission": submission}])
                    store.write("L41", fields, body)
                    path = store.path("L41")
                    page = change_page.ReviewMessagePage(path, path.parent, (request,), "", {
                        "source": str(path), "owner": recipient, "message": words, "saved": True,
                        "submission_request": request, "submission_delivered": delivered})
                    status = change_page.DeliveryStatus(root)
                    status.write_slots(page, request, status.slots(page, request))
                    command = "~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py answer L41"
                    add_outbox_line(root, ("--to", recipient, f"Answer with this command: {command} --text 'blue'"), "SENT")
                    return {"later": "applied"}

                with patch.object(run.pages, "file_question", file_question):
                    result = run.run(operation_named("workflow.question"), validation.START)
                if delivered:
                    self.assertEqual(result.failures, ())
                    self.assertIn("delivered", str(result.pages))
                else:
                    self.assertIn("delivery", str(result.failures))

    def test_the_description_changes_in_the_record_and_on_the_page(self) -> None:
        operation = operation_named("workflow.description")
        fixture = test_the_list.TheListTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        keeper = test_the_list.MORTY.id
        key, = operation.items
        body = '<div data-description-text>Old description</div>'
        with (temporary_run(root) as run, patch.object(staff, "list_keeper_id", return_value=keeper),
              item_page(root, body) as pages, patch.object(validation, "work_read", return_value={})):
            run.roles[PRODUCER] = ScriptedRole(OTHER)
            run.pages = pages
            task = fixture.add(changes={"item_type": list_records.ItemType.TASK})
            run.items[key] = Item(keeper, task.id)
            run.names.items[task.number] = key

            def tool(role: ScriptedRole, *arguments: str, program: Path) -> subprocess.CompletedProcess[str]:
                description = arguments[arguments.index("--description") + 1]
                _ = the_list.update(keeper, arguments[arguments.index("--id") + 1], {"description": description},
                                    source=role.row.name)
                return subprocess.CompletedProcess([str(program), *arguments], 0, stdout="ok", stderr="")

            with patch.object(ScriptedRole, "tool", tool):
                result = run.run(operation, validation.START)
            self.assertEqual(result.failures, ())
            saved = cast(validation.Records, result.records)[key]["description"]
            self.assertEqual(cast(validation.Records, result.pages)[key]["description"], "Old description")
            _ = pages.page.script("document.querySelector('[data-description-text]').textContent = arguments[0];", saved)
            self.assertEqual(pages.read(run.items[key], operation=operation.name)["description"], saved)

    def test_tell_saves_the_words_and_sends_one_message(self) -> None:
        operation = operation_named("buttons.tell")
        fixture = test_the_list.TheListTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        keeper = test_the_list.MORTY.id
        key, = operation.items
        body = ('<form data-feedback-form><textarea name="words"></textarea>'
                '<button type="button" name="action" value="tell" onclick="window.told=this.form.words.value">Tell</button></form>')
        with (temporary_run(root) as run, patch.object(staff, "list_keeper_id", return_value=keeper),
              item_page(root, body) as pages, patch.object(validation, "work_read", return_value={}),
              patch.object(manifest, "wait_seconds", return_value=0)):
            run.pages = pages
            press = pages.press_controls

            def submit(selector: str, action: Press) -> None:
                press(selector, action)
                words = str(pages.page.script("return window.told;"))
                notice = list_records.PageFeedback("b" * 32, words, recipient=list_page.feedback_recipient(item))
                _ = the_list.save_feedback(keeper, item.id, notice)
                if sent:
                    add_outbox_line(root, ("--to", notice.recipient_id(keeper), "--text", words), "SENT")
                    the_list.deliver_feedback(keeper, item.id, notice.request, lambda record, note: replace(note, state="sent"))

            for sent in (True, False):
                with self.subTest(sent=sent), patch.object(pages, "press_controls", submit):
                    item = the_list.add(keeper, "Open item", owner=OTHER.id, source="nate",
                                        changes={"item_type": list_records.ItemType.TASK, "producer": OTHER.id})
                    run.items[key] = Item(keeper, item.id)
                    run.names.items[item.number] = key
                    result = run.run(operation, validation.START)
                    words = pages.page.script("return window.told;")
                    self.assertTrue(words)
                    self.assertIn(str(words), str(cast(validation.Records, result.records)[key]["log"]))
                    if sent:
                        self.assertEqual(result.failures, ())
                        line, = cast(list[inside.OutboxLine], result.outbox)
                        self.assertEqual(line["arguments"], ["--to", OTHER.name, "--text", words])
                    else:
                        self.assertTrue(result.failures)
                        self.assertEqual(result.outbox, [])

    def test_placeholders_give_the_values_of_the_operation(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with temporary_run(root) as run:
            item = Item(RUNNER.id, "L41")
            run.items["task"] = item
            run.runs["take.1"] = "run-take.1-second"
            values = run.placeholders(Operation("take.2", (), NotBuilt("")), validation.START)
            words = ("task", "task", "task:Delivered", OTHER.name, "Do the task", "{number:task}", "{record:task}",
                     "{role:" + OTHER.name + "}", '{{"at": "{at:-1h}"}}', "{at:+2d}", "{run} {run:take.1}", "{file:plan}.md")
            self.assertEqual(values.arguments(Tool(OTHER.name, words)), (
                "task", "L41", "L41:Delivered", OTHER.id, "Do the task", "41", str(item.path), OTHER.id,
                '{"at": "2030-01-01T11:00:00+00:00"}', "2030-01-03T12:00:00+00:00", "run-take.2 run-take.1-second",
                str(root / "work/files/plan.md")))
            self.assertEqual(values.arguments(Tool(OTHER.name, ("{item:task}", "Writing"))), ("L41", "Writing"))
            self.assertEqual(values.press(Press("#L{number:task}", page="#show/{item:task}")),
                             Press("#L41", page="#show/L41"))
            for text in ("{item:other}", "{other:task}", "{run:take.9}", "{at:3h}", "{file:}", "{", '{"a": 1}'):
                with self.subTest(text=text), self.assertRaises(Failed):
                    _ = values.text(text)

    def test_a_reserved_number_keeps_its_name_until_its_file_comes(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def tool(role: ScriptedRole, command: str, *arguments: str, program: Path) -> subprocess.CompletedProcess[str]:
            if command == "save":
                _ = counter.write_text("44", encoding="utf-8")
                save_item(42, "Plan", OTHER.id)
                save_item(43, "An item of the copied List", RUNNER.id)
            else:
                save_item(41, "Member", OTHER.id)
            return subprocess.CompletedProcess([role.row.name, str(program), command, *arguments], 0, stdout="ok", stderr="")

        with (temporary_run(root) as run, patch.object(ScriptedRole, "tool", tool),
              patch.object(validation, "work_read", return_value={})):
            folder = list_records.item_store(RUNNER.id).folder()
            folder.mkdir(parents=True)
            counter = folder / ".next-number"
            _ = counter.write_text("41", encoding="utf-8")
            saved = run.run(Operation("save", (), Tool(OTHER.name, ("save",)), ("member", "plan")), validation.START)
            started = run.run(Operation("start", ("member",), Tool(OTHER.name, ("start", "member"))),
                              validation.START + timedelta(hours=1))
            extra = run.run(Operation("extra", ("plan",), Tool(OTHER.name, ("save",)), ("other",)),
                            validation.START + timedelta(hours=2))
        self.assertEqual((saved.failures, started.failures), ((), ()))
        self.assertEqual({name: item.identity for name, item in run.items.items()}, {"member": "L41", "plan": "L42"})
        self.assertIn("plan", cast(validation.Records, saved.records))
        self.assertNotIn("member", cast(validation.Records, saved.records))
        self.assertEqual(cast(validation.Records, started.records)["member"]["title"], "Member")
        self.assertIn("The operation made 0 items. Its row names 1.", str(extra.failures))

    def test_exactly_one_of_two_starts_does_the_work(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        started = "{item:task} is started {run}"
        lost = "L41 is started run-take-second"
        for first, second, reason, failure in (
            ("not taken: " + lost, "L41 Working", "not taken: " + started, ""),
            ("", "L41 Working", started, ""),
            ("", "L41 Working", "not taken: " + started, "Expected refusal"),
            ("not taken: L41 Working", "L41 Working", "not taken: " + started, "Expected refusal"),
            ("L41 Working", "L41 Working", started, "2 starts did the work."),
            ("not taken: Working", "unchanged: Working", started, "0 starts did the work."),
        ):
            def tool(role: ScriptedRole, *arguments: str, program: Path) -> subprocess.CompletedProcess[str]:
                words = first if arguments[-1].endswith("-first") else second
                if not words:
                    raise RuntimeError(f"the_list.py take ended with 1: stderr: {lost}")
                return subprocess.CompletedProcess([role.row.name, str(program), *arguments], 0, stdout=words, stderr="")

            folder = Path(tempfile.mkdtemp(dir=root))
            with (self.subTest(first=first, second=second, reason=reason), temporary_run(folder) as run,
                  patch.object(ScriptedRole, "tool", tool), patch.object(validation, "work_read", return_value={})):
                run.items["task"] = Item(RUNNER.id, "L41")
                run.names.items[41] = "task"
                action = Together(Refusal(OTHER.name, ("take", "--run", "{run}"), reason))
                result = run.run(Operation("take", (), action), validation.START)
                if failure:
                    self.assertIn(failure, str(result.failures))
                else:
                    self.assertEqual(result.failures, ())
                    self.assertTrue(result.refusal.endswith("task is started run-take"), result.refusal)
                    self.assertEqual(run.runs, {"take": "run-take-second"})

    def test_a_fault_ends_with_its_operation(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        record = root / "records/record.md"
        outcome = root / "work/send-outcome"

        def tool(role: ScriptedRole, *arguments: str, program: Path) -> subprocess.CompletedProcess[str]:
            del role, program
            if arguments[0] == "quiet":
                return subprocess.CompletedProcess(arguments, 0, stdout="saved", stderr="")
            if arguments[0] == "send":
                add_outbox_line(root, arguments, "FAILED: outbox of the sealed copy")
                raise RuntimeError(outcome.read_text(encoding="utf-8"))
            before = record.read_text(encoding="utf-8") if record.is_file() else "no file"
            try:
                write_text_atomic(record, "changed")
            except OSError as error:
                raise RuntimeError(f"cannot write, read {before}") from error
            raise AssertionError("The write must fail.")

        send, save = Tool(OTHER.name, ("send",)), Tool(OTHER.name, ("save",))
        with (temporary_run(root) as run, patch.object(ScriptedRole, "tool", tool),
              patch.object(validation, "work_read", return_value={})):
            for name, action, refusal in (("send", FailedSend(send), "failed 3"),
                                          ("absent record", BrokenWrite(save, str(record)), "cannot write, read no file"),
                                          ("saved record", BrokenWrite(save, str(record)),
                                           "cannot write, read original")):
                with self.subTest(name=name):
                    if name == "saved record":
                        _ = record.write_text("original", encoding="utf-8")
                    result = run.run(Operation(name, (), action), validation.START)
                    self.assertEqual((result.failures, result.refusal), ((), refusal))
                    self.assertFalse(outcome.exists())
                    self.assertEqual(record.read_text(encoding="utf-8") if record.exists() else "",
                                     "original" if name == "saved record" else "")
            quiet = Tool(OTHER.name, ("quiet",))
            for name, action in (("no send", FailedSend(quiet)), ("no write", BrokenWrite(quiet, str(record)))):
                with self.subTest(name=name):
                    result = run.run(Operation(name, (), action), validation.START)
                    self.assertEqual(result.failures, ("action: The fault had no effect on the action.",))
            write_text_atomic(record, "after the fault")

            run.items["task"] = Item(RUNNER.id, "L41")
            run.names.items[41] = "task"
            # The scheduled job prints the error of an item and ends with 0.
            words = "the_list: L41: FAILED: outbox of the sealed copy"

            def fire(*arguments: str, program: Path) -> subprocess.CompletedProcess[str]:
                del program
                add_outbox_line(root, arguments, "FAILED: outbox of the sealed copy")
                return subprocess.CompletedProcess(arguments, 0, stdout="", stderr=f"the_list: L7: old fault\n{words}\n")

            for error, refusal in (("the_list: {item:task}: FAILED: outbox of the sealed copy", words.replace("L41", "task")),
                                   ("the_list: {item:task}: no staff row", ""), ("", "")):
                with self.subTest(error=error), patch.object(ScriptedRole, "tool", side_effect=fire):
                    result = run.run(Operation("wake", (), FailedSend(send, error=error)), validation.START)
                    self.assertEqual((bool(result.failures), result.refusal), (not refusal, refusal))

    def test_a_tool_that_does_nothing_needs_the_exact_expected_words(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        waits = "not taken: Queued nothing"
        with temporary_run(root) as run, patch.object(validation, "work_read", return_value={}):
            run.names.items[41] = "task"
            run.names.questions["Q12"] = "question"
            # The tool can end with 0 after an error. A copied item, such as item 7, can have an old fault.
            fault, old, answer = "the_list: L41: no staff row", "the_list: L7: no staff row", "review-links question Q12: no row"
            for output, errors, reason, failed in (
                (waits, "", "", True), ("unchanged: ready", "", "", True), ("L41 Working", "", "", False),
                (waits, "", waits, False), ("not taken: Working continue", "", waits, True),
                ("", old, "", False), ("", f"{old}\n{fault}", "", True), ("", answer, "", True), (waits, fault, waits, True),
            ):
                action = Refusal(OTHER.name, ("take",), reason) if reason else Tool(OTHER.name, ("take",))
                done = subprocess.CompletedProcess[str]([], 0, stdout=output + "\n", stderr=errors + "\n")
                with self.subTest(output=output, errors=errors, reason=reason), patch.object(ScriptedRole, "tool", return_value=done):
                    result = run.run(Operation("take", (), action), validation.START)
                    self.assertEqual(bool(result.failures), failed, result.failures)
                    self.assertEqual(result.refusal, reason if not failed else "")

    def test_the_run_checks_each_copied_late_notice(self) -> None:
        fixture = test_the_list.TheListTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        keeper, first, second = test_the_list.MORTY.id, test_the_list.BOB.id, OTHER.id
        with (temporary_run(root) as run, patch.object(staff, "list_keeper_id", return_value=keeper),
              patch.object(validation, "work_read", return_value={})):
            run.roles = {KEEPER: ScriptedRole(test_the_list.MORTY)}
            run.names = Names({4: "timer"}, {keeper: KEEPER}, validation.START)
            for title, producer in (("One", first), ("Two", first), ("Three", second), ("Check the timer", keeper)):
                _ = fixture.add(title, changes={"state": list_records.ItemState.WORKING, "producer": producer,
                                                "item_type": list_records.ItemType.BUG})
            one, two, three = ("L1 One — Late: no ETA", "L2 Two — Late: no ETA", "L3 Three — Late: no ETA")
            timer = "L4 Check the timer — Late: no ETA"
            complete = list_records.folder(keeper) / ".late-working/complete"
            complete.parent.mkdir(exist_ok=True)
            list_settings.write_model(list_records.folder(keeper), list_settings.Model.OLD)
            due = validation.START + timedelta(days=8)
            _ = fixture.add("Clock", changes={"state": list_records.ItemState.WORKING, "producer": first, "eta": due,
                                              "item_type": list_records.ItemType.BUG})
            clock = "L5 Clock — Late: the ETA passed"
            question = "L6 Question — Late: no ETA"
            early = "L7 Early — Late: the ETA passed"
            late = "L8 Late — Late: the ETA passed"

            def fire(role: ScriptedRole, *arguments: str, program: Path) -> subprocess.CompletedProcess[str]:
                day = at.date().isoformat()
                for recipient, lines in ((role.row.id, () if case == "retry" else (timer,)), (first, north), (second, south)):
                    if lines:
                        words = f"Late Working items for {day} ({len(lines)})\n" + "\n".join(lines)
                        answer = "FAILED" if case in ("failed", "unfinished") and recipient == first else "SENT"
                        add_outbox_line(root, ("--to", recipient, "--key", f"list-late:{day}:{recipient}"), answer, text=words)
                if case not in ("failed", "unfinished"):
                    _ = complete.write_text(day)
                if case == "scan":
                    item = fixture.add("Question", changes={"state": list_records.ItemState.WORKING, "producer": first,
                                                            "item_type": list_records.ItemType.BUG})
                    exchange = list_exchange.FiledExchange(
                        list_exchange.Source.STAFF_QUESTION, f"question/{first}/Q1.md", "initial",
                        list_exchange.Direction.QUESTION_TO_NATE, "Which page?", at, first, list_exchange.Nate.USER,
                        list_exchange.QuestionWithoutAnswer.OPEN)
                    store = list_records.item_store(keeper)
                    with store.locked():
                        the_list.save_item(store, replace(item, item_type=list_records.NoItemType.ABSENT,
                                                          native_question=list_records.NativeQuestionItem(
                                                              list_records.QuestionItemKind.TO_NATE, exchange.source_key),
                                                          filed_exchanges=(exchange,)))
                    for title, days in (("Early", 2), ("Late", 4)):
                        _ = fixture.add(title, changes={"state": list_records.ItemState.WORKING, "producer": first,
                                                        "eta": at + timedelta(days=days, minutes=30),
                                                        "item_type": list_records.ItemType.BUG})
                return subprocess.CompletedProcess([str(program), *arguments], 0, stdout="ok", stderr="")

            cases = (("correct", (two, one), (three,), ""),
                     ("one notice lost", (one, two), (), "L3"),
                     ("all real notices lost", (), (), "L3"),
                     ("one line lost", (one,), (three,), "L2"),
                     ("extra line", (one, two, two), (three,), "L2"),
                     ("wrong reason", (one, two.replace("no ETA", "the ETA passed")), (three,), "L2"),
                     ("failed", (one, two), (), ""),
                     ("retry", (one, two), (three,), ""),
                     ("scan", (one, two, clock), (three,), ""),
                     ("old model", (one, two, clock, question), (three,), ""),
                     ("failed", (one, two, clock, question), (), ""),
                     ("retry", (one, two, clock, question, early), (three,), ""),
                     ("failed", (one, two, clock, question, early), (), ""),
                     ("retry", (one, two, clock, question, early), (three,), "L8"),
                     ("unfinished", (one, two, clock, question, early, late), (three,), "L2"))
            for day_offset, (case, north, south, problem) in enumerate(cases):
                with self.subTest(case=case), patch.object(ScriptedRole, "tool", fire):
                    at = validation.START + (timedelta(days=day_offset - 1, hours=1) if case == "retry"
                                             else timedelta(days=day_offset))
                    wake = run.run_last if case == "unfinished" else run.run
                    with patch.object(the_list, "now", return_value=at + timedelta(seconds=2)):
                        result = wake(Operation("wake", (), Tool(KEEPER, ("fire-scheduled",))), at)
                    if problem:
                        self.assertIn(problem, str(result.failures))
                        self.assertIn(second if problem == "L3" else first, str(result.failures))
                    else:
                        self.assertEqual(result.failures, ())
                        if case != "retry":
                            self.assertIn("timer Check the timer", str(result.outbox))
                        self.assertIn("Copied L1 One", str(result.outbox))

    def test_a_waiting_notice_of_a_copied_item_is_not_in_the_first_operation(self) -> None:
        fixture = test_the_list.TheListTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        keeper = test_the_list.MORTY.id
        self.addCleanup(signal.signal, signal.SIGALRM, signal.getsignal(signal.SIGALRM))
        _ = shutil.copyfile(conf.repository_root() / "config/list_copy.conf", conf.path(manifest.CONFIG))

        def add(title: str) -> list_records.ListItem:
            notice = list_records.PageFeedback("a" * 32, title, recipient=RUNNER.id, action="owner-assignment")
            return the_list.add(keeper, title, owner=RUNNER.id, source="nate", assignment_notices=lambda item: (notice,),
                                changes={"item_type": list_records.ItemType.ENHANCEMENT, "producer": OTHER.id})

        def send(recipient: staff.StaffRow, text: str) -> the_list.AssignmentDelivery:
            add_outbox_line(root, ("--to", recipient.id, "--text", text), "SENT")
            return the_list.AssignmentDelivery.ACCEPTED

        class RecoveryServer(inside.PageServer):
            @override
            def start(self) -> None:
                list_page.recover_pending(root / "ledger")
                if lost:
                    added.append(add("Test item"))

        @contextmanager
        def server() -> Generator[RecoveryServer]:
            # Defer startup recovery until the operation restarts the server.
            yield RecoveryServer()

        for lost in (False, True):
            root = Path(self.enterContext(tempfile.TemporaryDirectory()))
            added: list[list_records.ListItem] = []
            operation = Operation("restart", (), RestartPages(), makes=("task",) if lost else ())
            with (self.subTest(lost=lost), temporary_run(root) as run,
                  patch.object(staff, "list_keeper_id", return_value=keeper),
                  patch.object(review_link, "review_root", return_value=root / "reviews"),
                  patch.object(validation, "make_roles", return_value=run.roles),
                  patch.object(validation, "PageServer", server),
                  patch.object(validation.Pages, "read", return_value={}),
                  patch.object(validation, "work_read", return_value={}),
                  patch.object(the_list, "_send_assignment_notice", send)):
                if not lost:
                    copied = add("Copied item")
                    settle = staff.settle_priority_request

                    def lost_reply(key: staff.PriorityRequestKey, command: staff.ApplyPriorityRequest) -> None:
                        _ = settle(key, command)
                        raise OSError("Lost priority reply")

                    with patch.object(staff, "settle_priority_request", lost_reply), self.assertRaisesRegex(OSError, "Lost priority"):
                        _ = the_list.save_priority_words(keeper, copied.id, "b" * 32, "Check the page.")
                request = f"r6-{'c' * 32}-bug-{keeper}"
                marker = review_submissions.first_message_marker(request)
                marker.parent.mkdir(parents=True)
                receipt = marker.with_name("receipt.json")
                _ = receipt.write_text("saved")
                _ = marker.write_text("{" if lost else json.dumps({"kind": "bug", "request_id": request, "evidence_origin": ""}))
                status = validation.main("revision", Part("notice", (), (operation,)), 1)
                self.assertEqual(list(marker.parent.iterdir()), [receipt])
                self.assertEqual(receipt.read_text(), "saved")
                report = read_report(root / "work/report")
                self.assertEqual(status, 0, report["failures"])
                result, = report["operations"]
                if lost:
                    item, = added
                    notices = the_list.feedback_requests(list_records.load(keeper, item.id))
                    self.assertEqual([(note.action, note.state) for note in notices.values()], [("owner-assignment", "pending")])
                    self.assertEqual(result["outbox"], [])
                else:
                    self.assertEqual((result["records"], result["outbox"]), ({}, []))
                self.assertEqual(validation.outbox_path().read_text(), "")

    def test_a_change_between_two_operations_is_a_failure_of_the_next_one(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        done = subprocess.CompletedProcess[str]([], 0, stdout="ok", stderr="")
        with (temporary_run(root) as run, patch.object(ScriptedRole, "tool", return_value=done),
              patch.object(validation, "work_read", return_value={})):
            list_records.item_store(RUNNER.id).folder().mkdir(parents=True)
            save_item(41, "Original", OTHER.id)
            run.names.items[41] = "task"
            copied, new = "a" * 32, "b" * 32
            run.names.copied_faults.add(copied)

            def tool(*_arguments: object, **_options: object) -> subprocess.CompletedProcess[str]:
                add_outbox_line(root, ("--key", new), "SENT")
                return done

            # These lines are older than the first operation.
            add_outbox_line(root, ("--to", "nate"), "SENT")
            first, second, third = (Operation(name, (), Tool(OTHER.name, ("read",))) for name in ("first", "second", "third"))
            self.assertEqual(run.runs_of((first, second, third)), [run.run, run.run, run.run_last])
            self.assertEqual(run.run(first, validation.START).failures, ())
            save_item(41, "Late title", OTHER.id)
            add_outbox_line(root, ("--to", "nate"), "SENT")
            late = run.run(second, validation.START)
            self.assertEqual(late.failures, ("Before this operation: task changed: title.",
                                             "Before this operation: send --to nate"))
            self.assertEqual((late.records, late.outbox), ({}, []))
            # A start of the page server writes this file. It is no change of the List.
            _ = (root / "state/review-reply-proofs-moved.json").write_text('{"checked_ns": 1}', encoding="utf-8")
            # A fault message of the copied List is no change, and it takes no name from the next operation.
            add_outbox_line(root, ("--from", "review_save_bug", "--text", "Studio works again.",
                                   "--key", f"review-save-fault:load:{copied}:0"), "SENT")
            with patch.object(ScriptedRole, "tool", side_effect=tool):
                last = run.run_last(third, validation.START)
            self.assertEqual(last.failures, ())
            self.assertEqual([line["arguments"] for line in cast(list[inside.OutboxLine], last.outbox)], [["--key", "id:third"]])
            save_item(41, "Last title", OTHER.id)
            add_outbox_line(root, ("--to", "nate"), "SENT")
            self.assertEqual(run.with_late_changes(last).failures, ("After this operation: task changed: title.",
                                                                   "After this operation: send --to nate"))

    def test_the_time_of_a_page_view_does_not_change_the_result_of_a_plan_press(self) -> None:
        done = subprocess.CompletedProcess[str]([], 0, stdout="ok", stderr="")
        save, approve = (Operation(name, (), Tool(OTHER.name, (name,))) for name in ("save", "approve"))
        for view, revision in (("save", "a" * 64), ("between", "b" * 64), ("approve", "c" * 64), ("after", "d" * 64)):
            root = Path(self.enterContext(tempfile.TemporaryDirectory()))
            with (self.subTest(view=view), temporary_run(root) as run, patch.object(ScriptedRole, "tool") as tool,
                  patch.object(validation, "work_read", return_value={})):
                run.names.items[41] = "task"

                def show_page(moment: str, view: str = view, revision: str = revision) -> None:
                    if moment == view:
                        write_text_atomic(plan_press.approved_text(RUNNER.id, revision), "The document of the Plan.\n")

                def act(command: str, revision: str = revision, **_options: object) -> subprocess.CompletedProcess[str]:
                    show_page(command)
                    if command == "approve":
                        write_text_atomic(plan_press.path(RUNNER.id, "L41"), json.dumps({"revision": revision}))
                    return done

                tool.side_effect = act
                saved = run.run(save, validation.START)
                show_page("between")
                approved = run.run(approve, validation.START)
                show_page("after")
                last = run.with_late_changes(approved)
                self.assertEqual((saved.records, saved.failures, last.failures), ({}, (), ()))
                self.assertEqual(last.records, {"keeper/approved-plans/task.json": {"revision": "id:approve"}})

    def test_the_producer_runs_the_reply_command_of_its_message(self) -> None:
        done = subprocess.CompletedProcess[str]([], 0, stdout="answered L41", stderr="")
        for program, words, shown in (
            ("scripts/production/the_list.py", ("answer", "L41", "--keeper", RUNNER.id, "--question", "Q1"),
             "answer question --keeper keeper --question Q1"),
            ("scripts/review_links/change_page.py", ("answer-question", "--item", "L41", "--question", "c" * 32),
             "answer-question --item question --question reply:ask"),
        ):
            root = Path(self.enterContext(tempfile.TemporaryDirectory()))
            command = f"~/.claude/scripts/lib/py ~/.claude/{program} {' '.join(words)}"

            def file_question(*_arguments: str, root: Path = root, command: str = command) -> dict[str, object]:
                message = f"Which color?\nAnswer with this command: {command} --text '<your answer>'"
                add_outbox_line(root, ("--to", OTHER.id, message), "SENT")
                return {"immediate": "applied"}

            with (self.subTest(program=program), temporary_run(root) as run,
                  patch.object(ScriptedRole, "tool", return_value=done) as tool,
                  patch.object(manifest, "wait_seconds", return_value=0),
                  patch.object(validation, "work_read", return_value={})):
                run.names.items[41] = "question"
                run.pages = Mock(spec=validation.Pages, file_question=file_question)
                asked = run.run(Operation("ask", (), FileQuestion(OTHER.name, "Which color?")), validation.START)
                answered = run.run(Operation("answer", (), AnswerQuestion(OTHER.name, ("--text", "It uses blue."))),
                                   validation.START)
                self.assertEqual((asked.failures, answered.failures), ((), ()))
                tool.assert_called_once_with(*words, "--text", "It uses blue.", program=INSTALLED / program)
                self.assertIn(f"{Path(program).name} {shown} --text", json.dumps(asked.outbox))

    def test_a_failed_notice_goes_out_before_the_operation_ends(self) -> None:
        fixture = test_the_list.TheListTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        pending = list_records.PageFeedback("start", "Start the item.", action="follower-start")
        sent = replace(pending, state="sent")
        folder = root

        def fail_send(*arguments: str, program: Path) -> subprocess.CompletedProcess[str]:
            del program
            add_outbox_line(folder, arguments, "FAILED: outbox of the sealed copy")
            return subprocess.CompletedProcess(arguments, 0, stdout="ok", stderr="")

        late = "The page server did not send the saved notice again."
        for name, saved, failures in (("server repeats", [pending, pending, sent], ()),
                                      ("no notice", [sent], ()),
                                      ("only a start of the server repeats", [replace(pending, action="owner-assignment")], ()),
                                      ("server stays silent", [pending], (f"action: {late}",))):
            folder = Path(tempfile.mkdtemp(dir=root))
            with (self.subTest(name=name), temporary_run(folder) as run,
                  patch.object(staff, "list_keeper_id", return_value=test_the_list.MORTY.id),
                  patch.object(ScriptedRole, "tool", side_effect=fail_send),
                  patch.object(validation, "wait_for", side_effect=Failed(late) if failures else wait_for),
                  patch.object(validation, "work_read", return_value={})):
                item = fixture.add("Task", changes={"item_type": list_records.ItemType.TASK})
                run.items["task"] = Item(test_the_list.MORTY.id, item.id)
                run.names.items[item.number] = "task"
                with patch.object(the_list, "feedback_requests", side_effect=[{"start": notice} for notice in saved]):
                    result = run.run(Operation("fire", ("task",), FailedSend(Tool(OTHER.name, ("fire",)))), validation.START)
                self.assertEqual(result.failures, failures)
                self.assertEqual(cast(dict[str, object], result.pages).get("action", {}), {})

    def test_a_late_page_message_goes_out_before_the_operation_ends(self) -> None:
        fixture = test_the_list.TheListTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        pending = list_records.PageFeedback("press", "Make it blue.", action="action-words")
        picture, attempt = "0123456789ab", "answer"
        command = "~/.claude/scripts/review_links/change_page.py answer-question --item L41 --question Q1 --text 'Write the answer.'"
        applied = {"immediate": "applied", "later": "applied"}
        not_sent = "action: The page server did not send its message."
        copied = "a" * 32
        # In the row with `fault`, a fault message of the copied List goes out first. It does not end the wait.
        for action, sends, fault, failure in (
            (Press("button"), 1, False, not_sent),
            (MoveUp(OTHER.name), 1, False, not_sent),
            (Press("button", sends=True), 1, False, not_sent),
            (Press("button", sends=True), 1, True, not_sent),
            (Press("button", page="/console/images.html", sends=True), 2, False, not_sent),
            (FileQuestion(OTHER.name, "Which color?"), 1, False, "action: Studio sent no reply command for the Question."),
        ):
            for late in (True, False):
                folder = Path(tempfile.mkdtemp(dir=root))
                review = folder / "review"
                notices: dict[str, list_records.PageFeedback] = {}

                def answer(confirmed: Sequence[str]) -> None:
                    """Save the picture answer. It goes to the owner and to the producer."""
                    pictures = image_store.images_root(review)
                    pictures.mkdir(parents=True, exist_ok=True)
                    image_store.write_answers(pictures, {
                        "id": picture, "owner": OTHER.id, "registered_at": "2030-01-01T12:00:00+00:00",
                        "attempts": {attempt: {"message": "Make it blue.", "answered": [], "confirmed": list(confirmed),
                                               "recipients": [OTHER.id, RUNNER.id]}}})

                def saved_notices(_item: list_records.ListItem) -> dict[str, list_records.PageFeedback]:
                    return dict(notices)

                def page_action(*_arguments: object) -> dict[str, object]:
                    """Reply before the message goes out, as the page server does."""
                    if isinstance(action, Press) and action.page:
                        answer([])
                    elif isinstance(action, MoveUp) or isinstance(action, Press) and not action.sends:
                        notices["press"] = pending
                    if fault:
                        add_outbox_line(folder, ("--from", "review_save_bug", "--text", "Studio works again.",
                                                 "--key", f"review-save-fault:load:{copied}:0"), "SENT")
                    return dict(applied)

                def send(_seconds: float) -> None:
                    """Send one message each time that the driver waits."""
                    add_outbox_line(folder, ("--to", OTHER.id, command), "SENT")
                    if notices:
                        notices["press"] = replace(pending, state="sent")
                    if isinstance(action, Press) and action.page:
                        answer([OTHER.id, RUNNER.id][:len(validation.read_outbox(0, validation.outbox_end()))])

                with (self.subTest(action=action, fault=fault, late=late), temporary_run(folder) as run,
                      patch.object(staff, "list_keeper_id", return_value=test_the_list.MORTY.id),
                      patch.object(review_link, "review_root", return_value=review),
                      patch.object(the_list, "feedback_requests", side_effect=saved_notices),
                      patch.object(time, "sleep", send),
                      patch.object(manifest, "wait_seconds", return_value=60 if late else 0),
                      patch.object(validation, "work_read", return_value={})):
                    item = fixture.add("Task", changes={"item_type": list_records.ItemType.TASK})
                    run.items["task"] = Item(test_the_list.MORTY.id, item.id)
                    run.names.items[item.number] = "task"
                    run.names.copied_faults.add(copied)
                    run.pages = Mock(spec=validation.Pages, press=page_action, move_up=page_action,
                                     file_question=page_action, read=Mock(return_value={}))
                    items = () if isinstance(action, FileQuestion) else ("task",)
                    result = run.run(Operation("press", items, action), validation.START)
                    self.assertEqual(result.failures, () if late else (failure,))
                    self.assertEqual(len(cast(list[object], result.outbox)), (sends if late else 0) + fault)

    def test_an_item_page_is_current_when_its_last_log_entry_has_no_row(self) -> None:
        fixture = test_the_list.TheListTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        keeper = test_the_list.MORTY.id
        list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
        saved = fixture.add("Working", changes={"item_type": list_records.ItemType.BUG, "state": list_records.ItemState.WORKING})
        item = Item(keeper, saved.id)
        log = list_page.item_log(list_page.ListRecord(keeper, saved), validation.START, staff_names.read(), frozenset())
        document = Path(self.enterContext(tempfile.TemporaryDirectory())) / "item.html"
        _ = document.write_text(f'<!doctype html><section data-list-item data-key="{item.key}" data-list-card-version="first">'
                                + f'<div data-list-item-content>{log.markup}</div></section>', encoding="utf-8")
        address = document.as_uri()
        browser = shared_firefox()
        with browser.page(address, 1024, 768):
            browser.wait_for_load(address)
            page = Page(browser, Mock(spec=inside.PageServer))
            pages = validation.Pages(page.server)
            pages.tab_page = page
            with patch.object(pages, "navigate"), patch.object(manifest, "wait_seconds", return_value=0):
                _ = pages.open_item(item)
                step = list_records.StepStarted("test", saved.working_count, "checkpoint", "director",
                                                list_records.WorkStep.TESTING, validation.START)
                changed = the_list.record_step(keeper, saved.id, step, source="checkpoint")
                self.assertEqual(changed.log[-1].what, step)
                with self.assertRaisesRegex(Failed, "saved item revision"):
                    _ = pages.open_item(item)
                _ = page.script("document.querySelector('[data-list-item]').dataset.listCardVersion = 'second';")
                _ = pages.open_item(item)
                # The record did not change, so the same card is current.
                _ = pages.open_item(item)

    def test_the_driver_reads_an_item_after_studio_replaced_the_kept_copy(self) -> None:
        item = Item(RUNNER.id, "L41")
        document = Path(self.enterContext(tempfile.TemporaryDirectory())) / "item.html"
        _ = document.write_text(f'<!doctype html><section data-list-item data-key="{item.key}"><div data-old-detail="copy">'
                                + '<div data-list-item-content>The item</div><p data-log-index="0">'
                                + f'<time datetime="{validation.START.isoformat()}"></time></p></div></section>', encoding="utf-8")
        address = document.as_uri()
        browser = shared_firefox()
        with browser.page(address, 1024, 768):
            browser.wait_for_load(address)
            page = Page(browser, Mock(spec=inside.PageServer))
            pages = validation.Pages(page.server)
            pages.tab_page = page

            def show_current(_seconds: float) -> None:
                """Replace the copy when the driver waits, as Studio does. Only the current item has the button."""
                _ = page.script("""const copy = document.querySelector('[data-old-detail]');
                    copy.querySelector('[data-list-item-content]').innerHTML = '<button name="action">Add to queue</button>';
                    delete copy.dataset.oldDetail;""")

            record = PropertyMock(return_value=Mock(log=[Mock(time=validation.START)]))
            with (patch.object(Item, "record", record), patch.object(validation, "last_shown_entry", return_value=0),
                  patch.object(pages, "navigate"), patch.object(time, "sleep", show_current)):
                self.assertEqual(pages.read(item)["buttons"], ["add_to_queue"])

    def test_an_approval_presses_only_the_button_of_its_document(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        document = root / "item.html"
        _ = document.write_text('<!doctype html><section id="item"><button name="action" value="approve-plan" '
                                + 'data-choice="Add to queue" data-revision="old" '
                                + 'onclick="document.title=this.dataset.revision">Add to queue</button></section>', encoding="utf-8")
        address = document.as_uri()
        approval = approve("approval", "plan", "Add to queue", Line("line"))
        fault = stopped(approval, "{record:line}")
        text = ("# The document of plan\n\n### Item 42 — Validate the line item\n\n"
                + "**Owner:** plans-east\n**After:** none\n\nThe check passes.\n")
        new = hashlib.sha256(text.encode()).hexdigest()
        details = {"plan": {"document": str(root / "work/files/plan.md")}}
        log = root / "server.log"
        log.touch()
        # Each read of the record gives a changed record.
        records = PropertyMock(side_effect=lambda: Mock(record_details=details))
        with temporary_run(root) as run, patch.object(Item, "record", records):
            run.items.update(plan=Item(RUNNER.id, "L41"), line=Item(RUNNER.id, "L42"))
            for name, operation, limit, saved, pressed, failure in (
                ("press", approval, 60, new, new, ""),
                ("press in a fault", fault, 60, new, new, ""),
                ("wrong save", approval, 60, "old", new, "approved the wrong Plan document: old"),
                ("wrong save in a fault", fault, 60, "old", new, "approved the wrong Plan document: old"),
                ("no button", approval, 0, new, "", f"no button to press.*{new}"),
            ):
                browser = shared_firefox()
                with self.subTest(name=name):
                    with browser.page(address, 1024, 768):
                        browser.wait_for_load(address)
                        page = Page(browser, Mock(spec=inside.PageServer, log=log))
                        run.pages = validation.Pages(page.server)
                        run.pages.tab_page = page

                        def show_document(_seconds: float, page: Page = page) -> None:
                            """Show the new document when the driver waits. The page first shows the old one."""
                            _ = page.script("document.querySelector('button').dataset.revision = arguments[0];", new)

                        press = plan_press.CompletePress("c" * 32, "Add to queue", saved, (), (), (), {}, validation.START)
                        with (patch.object(run.pages, "open_item", return_value="#item"),
                              patch.object(run.pages, "fault_shown", return_value=True),
                              patch.object(plan_press, "read", return_value=press), patch.object(time, "sleep", show_document),
                              patch.object(manifest, "wait_seconds", return_value=limit)):
                            try:
                                problem = str(run.act(operation, validation.START, 0)[1].get("failure", ""))
                            except Failed as error:
                                problem = str(error)
                        title = page.script("return document.title;")
                    self.assertEqual(title, pressed)
                    self.assertRegex(problem, failure or "^$")

    def test_an_approval_ends_after_its_message_to_the_producer(self) -> None:
        fixture = test_the_list.TheListTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        keeper = test_the_list.MORTY.id
        list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
        item = Item(keeper, fixture.add("Plan", changes={"item_type": list_records.ItemType.PLAN}).id)
        run = validation.Validation({RUNNER.name: ScriptedRole(RUNNER)}, Mock(spec=validation.Pages))
        run.items["plan"] = item
        revision = "f" * 64
        correction = plan_press.ProducerLine("Study", "The study is part of a different Plan.")
        plan_press.path(keeper, item.identity).parent.mkdir(parents=True, exist_ok=True)

        def approval() -> dict[str, object]:
            validation.await_approval(item, revision)
            return {}

        def sent(_item: list_records.ListItem, notice: list_records.PageFeedback) -> list_records.PageFeedback:
            return replace(notice, state="sent")

        for name, request, lines in (("message", "a" * 32, (correction,)), ("no message", "b" * 32, ())):
            # The page ends the press first. It then saves the message, and sends it after that.
            plan_press.write(keeper, item.identity, plan_press.CompletePress(
                request, "Add to queue", revision, (), (), lines, {}, validation.START))
            steps: list[Callable[[], object]] = [
                partial(plan_approval.save_producer_notice, keeper, item.identity, lines, request),
                partial(the_list.deliver_feedback, keeper, item.identity, request + "-words", sent),
            ] if lines else []

            def page_step(_seconds: float, steps: list[Callable[[], object]] = steps) -> None:
                """Do the next step of the page when the driver waits. Without a step, the driver must not wait."""
                _ = steps.pop(0)()

            with self.subTest(name=name):
                if lines:
                    with (patch.object(manifest, "wait_seconds", return_value=0),
                          self.assertRaisesRegex(Failed, "did not save its message to the producer")):
                        _ = approval()
                with patch.object(time, "sleep", page_step):
                    self.assertEqual(run.sent_after(Press("button"), 0, approval), {})
                self.assertEqual(steps, [])

    def test_a_late_step_names_an_old_working_count(self) -> None:
        fixture = test_the_list.TheListTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        keeper = test_the_list.MORTY.id
        list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
        item = fixture.add("Working", changes={"item_type": list_records.ItemType.BUG, "state": list_records.ItemState.WORKING})
        run = validation.Validation({RUNNER.name: ScriptedRole(RUNNER)}, Mock(spec=validation.Pages))
        run.items["task"] = Item(keeper, item.id)
        for count, saved in ((item.working_count - 1, False), (item.working_count, True)):
            with self.subTest(count=count):
                late = OldStep("task", list_records.WorkStep.WRITING, "{at:-1h}", count)
                _ = run.act(Operation(f"late.{count}", ("task",), late), validation.START, 0)
                steps = [entry.what.event_id for entry in list_records.load(keeper, item.id).log
                         if isinstance(entry.what, list_records.StepStarted)]
                self.assertEqual(f"run-late.{count}" in steps, saved)

    def test_restore_gives_back_the_first_replaced_content(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        saved, new = root / "saved.json", root / "folder/new.md"
        _ = saved.write_text("{}", encoding="utf-8")
        with temporary_run(root) as run, patch.object(validation, "work_read", return_value={}):
            for path in (saved, new):
                actions = (WriteFile(str(path), "one"), WriteFile(str(path), "{{two}}"))
                failures = [run.run(Operation("write", (), action), validation.START).failures for action in actions]
                self.assertEqual((failures, path.read_text(encoding="utf-8")), ([(), ()], "{two}"))
                self.assertEqual(run.run(Operation("restore", (), RestoreFile(str(path))), validation.START).failures, ())
            self.assertEqual((saved.read_text(encoding="utf-8"), new.exists()), ("{}", False))
            again = run.run(Operation("restore", (), RestoreFile(str(saved))), validation.START)
            picture, plan = root / "picture.png", root / "plan.md"

            def tool(role: ScriptedRole, *arguments: str, program: Path) -> subprocess.CompletedProcess[str]:
                del role, program
                return subprocess.CompletedProcess(arguments, 0, stdout=f"unchanged {plan.read_text(encoding='utf-8')}", stderr="")

            with patch.object(ScriptedRole, "tool", tool):
                result = run.run(Operation("save", (), Refusal(OTHER.name, ("save",), "unchanged {run}"), files=(
                    WriteFile(str(picture), b"{{\x00}}"), WriteFile(str(plan), "{run}"))), validation.START)
        self.assertIn("No operation replaced", str(again.failures))
        self.assertEqual((picture.read_bytes(), result.refusal), (b"{{\x00}}", "unchanged run-save"))

    def test_each_item_of_the_operation_and_each_changed_page_gets_a_read(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def tool(role: ScriptedRole, *arguments: str, program: Path) -> subprocess.CompletedProcess[str]:
            save_item(42, "Changed", OTHER.id)
            return subprocess.CompletedProcess([role.row.name, str(program), *arguments], 0, stdout="ok", stderr="")

        with (temporary_run(root) as run, patch.object(ScriptedRole, "tool", tool),
              patch.object(validation, "work_read", return_value={}), patch.dict(
                  os.environ, {"CONF_DIR": str(root), conf.RECOVERY_REPOSITORY_FALLBACK_ENV: "1"})):
            list_records.item_store(RUNNER.id).folder().mkdir(parents=True)
            for number, name in ((41, "named"), (42, "changed"), (43, "other")):
                run.items[name] = Item(RUNNER.id, f"L{number}")
                run.names.items[number] = name
                save_item(number, name, OTHER.id)
            pages = [run.run(Operation(name, ("named",), action), validation.START).pages for name, action in (
                ("update", Tool(OTHER.name, ("update",))),
                ("rename", WriteFile(str(root / "workflow.conf"), "states.working.shown=In progress\n")),
                ("restore", RestoreFile(str(root / "workflow.conf"))))]
        self.assertEqual([list(cast(dict[str, object], page)) for page in pages],
                         [["named", "changed"], ["named", "workflow"], ["named", "workflow"]])

    def test_page_read_gives_the_step_that_the_page_shows(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        browser = shared_firefox()
        document = root / "item.html"
        _ = document.write_text('<!doctype html><section id="item"><div class="list-row"><div data-label="State">'
                                + '<span class="list-state">Working</span><span data-item-step>Testing</span>'
                                + '</div></div></section>', encoding="utf-8")
        address = document.as_uri()
        with browser.page(address, 1024, 768):
            browser.wait_for_load(address)
            page = Page(browser, Mock(spec=inside.PageServer))
            pages = validation.Pages(page.server)
            pages.tab_page = page
            with patch.object(pages, "open_item", return_value="#item"):
                self.assertEqual(pages.read(Item(RUNNER.id, "L41")),
                                 {"state": "working", "marks": [], "step": "testing", "buttons": []})
                folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
                _ = (folder / "workflow.conf").write_text("states.working.shown=In progress\n", encoding="utf-8")
                with patch.dict(os.environ, {"CONF_DIR": str(folder)}):
                    pages.read_words()
                _ = page.script("document.querySelector('.list-state').textContent = 'In progress';")
                self.assertEqual((pages.read(Item(RUNNER.id, "L41"))["state"], pages.words["states"]["Closed"]),
                                 ("working", "closed"))
                for change in ("hidden = true", "remove()"):
                    with self.subTest(change=change):
                        _ = page.script(f"document.querySelector('[data-item-step]').{change};")
                        self.assertEqual(pages.read(Item(RUNNER.id, "L41"))["step"], "no step")

    def test_a_question_goes_out_only_with_its_screenshot(self) -> None:
        document = Path(self.enterContext(tempfile.TemporaryDirectory())) / "studio.html"
        _ = document.write_text("""<!doctype html><div data-page-owner><button data-owner-new>New</button></div>
            <form id="review-new-item"><label data-kind="question">Question</label>
            <label><input type="radio" name="recipient_id" value="producer">Producer</label><textarea name="words"></textarea>
            <div data-capture-slot><a data-shot hidden>Screenshot</a></div><p data-fallback hidden>Screenshot unavailable.</p>
            <button type="submit">Send</button></form><script>
            window.sends = '';
            document.querySelector('form').addEventListener('submit', event => {
                event.preventDefault();
                window.sends += document.querySelector('[data-shot]').hidden ? 'words' : 'words and screenshot';
                document.dispatchEvent(new Event('review-item-created'));
            });</script>""", encoding="utf-8")
        address = document.as_uri()
        no_screenshot = "The dialog made no screenshot."
        for name, shown, limit, expected in (("late", "[data-shot]", 60, ("applied", "words and screenshot")),
                                             ("failed", "[data-fallback]", 60, (no_screenshot, "")),
                                             ("time limit", "[data-owner-new]", 0, (no_screenshot, ""))):
            browser = shared_firefox()
            with self.subTest(name=name):
                with browser.page(address, 1024, 768):
                    browser.wait_for_load(address)
                    page = Page(browser, Mock(spec=inside.PageServer))
                    pages = validation.Pages(page.server)
                    pages.tab_page = page

                    def end_capture(_seconds: float, page: Page = page, shown: str = shown) -> None:
                        """Show the result of the capture when the driver waits."""
                        _ = page.script("document.querySelector(arguments[0]).hidden = false;", shown)

                    with (patch.object(pages, "open_tab"), patch.object(time, "sleep", end_capture),
                          patch.object(manifest, "wait_seconds", return_value=limit)):
                        try:
                            outcome = pages.file_question(staff.StaffId("producer"), "Which color?")["later"]
                        except Failed as error:
                            outcome = str(error)
                    sends = page.script("return window.sends;")
                self.assertEqual((outcome, sends), expected)

    def test_a_silent_browser_keeps_its_first_error_and_the_next_page_has_a_new_browser(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        document = root / "item.html"
        _ = document.write_text("<!doctype html><p>Item</p>", encoding="utf-8")

        @contextmanager
        def box_browser(_folder: Path) -> Generator[MarionetteFirefox]:
            yield shared_firefox()

        with (patch.object(validation, "box_browser", box_browser), patch.object(manifest, "wait_seconds", return_value=90)):
            pages = validation.Pages(Mock(spec=inside.PageServer))
            limit = shared_firefox().connection.gettimeout()
            self.addCleanup(lambda: shared_firefox().connection.settimeout(limit))
            self.addCleanup(pages.close)
            for name, error in (("time-out", TimeoutError), ("operation limit", validation.OperationTimeout)):
                with self.subTest(name=name):
                    browser = pages.page.browser
                    self.assertEqual(browser.connection.gettimeout(), 90)
                    pages.tab.enter_context(pages.page.tab(document.as_uri(), 1440))

                    def read_page(_item: Item, *, timed: bool = False, name: str = name,
                                  browser: MarionetteFirefox = browser) -> str:
                        del timed
                        if name == "operation limit":
                            with patch.object(browser, "read", side_effect=validation.OperationTimeout):
                                return str(pages.page.script("return 'late';"))
                        browser.connection.settimeout(0.5)
                        return str(pages.page.script("const end = Date.now() + 5000; while (Date.now() < end);"))

                    with patch.object(pages, "open_item", read_page), self.assertRaises(error) as caught:
                        _ = pages.read(Item(RUNNER.id, "L41"))
                    if name == "time-out":
                        self.assertIn("Firefox did not answer (last command WebDriver:ExecuteScript", str(caught.exception))
                    # The driver closes the pages after the operation limit.
                    pages.close()
                    self.assertTrue(browser.closed)
                    self.assertIsNot(pages.page.browser, browser)

    def test_page_delivery_notices_and_failed_press_results(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        browser = shared_firefox()
        pending = "Saved. Delivery is pending."
        unavailable = "Saved. Delivery status is unavailable."
        unconfirmed = "Saved. The sender has not confirmed delivery."
        document = root / "item.html"
        _ = document.write_text('<!doctype html><section id="item"><form data-feedback-form>'
                                + '<span data-send-status></span></form><p data-image-status></p></section>', encoding="utf-8")
        address = document.as_uri()
        with browser.page(address, 1024, 768), temporary_run(root) as run:
            # Firefox opens the page after the call returns. The elements exist when its load ends.
            browser.wait_for_load(address)
            server = Mock(spec=inside.PageServer, log=root / "server.log")
            _ = (root / "server.log").write_text("", encoding="utf-8")
            page = Page(browser, server)

            def notice(words: str) -> None:
                _ = page.script("document.querySelector('span').textContent = arguments[0];", words)

            for words, expected in (("Saved.", "applied"), (pending, "waits"),
                                    (unavailable, "error: " + unavailable), (unconfirmed, "error: " + unconfirmed)):
                with self.subTest(words=words):
                    notice(words)
                    self.assertEqual(page.script(validation.ACTION_RESULT, "#item"), expected)

            notice("Saved.")
            for words, expected in (("", "applied"), ("The owner is unavailable.", "error: The owner is unavailable.")):
                with self.subTest(picture_words=words):
                    _ = page.script("document.querySelector('[data-image-status]').textContent = arguments[0];", words)
                    self.assertEqual(page.script(validation.ACTION_RESULT, "#item"), expected)
            _ = page.script("document.querySelector('[data-image-status]').textContent = '';")

            pages = validation.Pages(server)
            run.pages = pages
            run.items["bug"] = Item(RUNNER.id, "L41")
            operation = Operation("buttons.not_fixed", ("bug",), Press("button"))
            with (patch.object(pages, "open_item", return_value="#item"),
                  patch.object(page, "press"), patch.object(list_records, "load"),
                  patch.object(validation, "work_read", return_value={})):
                for later in ("error: " + unconfirmed, "waits", "applied"):
                    with self.subTest(later=later):
                        pages.tab_page = page
                        notice(pending)

                        def finish_delivery(*args: object) -> None:
                            if later == "waits":
                                raise Failed(str(args[0]))
                            notice("Saved." if later == "applied" else unconfirmed)

                        with (patch.object(page, "wait", side_effect=finish_delivery),
                              patch.object(validation, "wait_for", side_effect=Failed("The page did not save the action."))):
                            result = run.run(operation, validation.START)
                        action = cast(dict[str, dict[str, str]], result.pages)["action"]
                        self.assertEqual((action["immediate"], action["later"]), ("waits", later))
                        self.assertTrue(result.failures)

                        notice(pending)
                        broken = replace(operation, action=BrokenWrite(Press("button"), str(root / "obstacle")))
                        with patch.object(page, "wait", side_effect=finish_delivery), patch.object(validation, "wait_for"):
                            result = run.run(broken, validation.START)
                        self.assertEqual(bool(result.failures), later != "applied", result.failures)

    def test_report_counts_a_missing_row_once_and_keeps_only_the_expected_refusal_as_a_result(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cause = "the_list: dependencies must not form a cycle"
        reason = f"the_list.py update ended with 1: stderr: {cause}"
        outcomes = iter((reason, "store unavailable", "", reason + " and the save failed", reason, reason))

        def refuse(*arguments: str, program: Path) -> subprocess.CompletedProcess[str]:
            del program
            message = next(outcomes)
            if not message:
                return subprocess.CompletedProcess(arguments, 0, stdout="ok", stderr="")
            if arguments[-1] == "changed":
                _ = (root / "state/queue.json").write_text('{"items":["L41"]}', encoding="utf-8")
            if arguments[-1] == "projection":
                (root / "state/.list-projection").mkdir()
                _ = (root / "state/.list-projection/L41.json.z").write_bytes(b"new")
            raise RuntimeError(message)

        with (temporary_run(root) as run, patch.object(ScriptedRole, "tool", side_effect=refuse),
              patch.object(validation, "work_read", return_value={})):
            run.items.update(first=Item(RUNNER.id, "L41"), second=Item(RUNNER.id, "L42"))
            run.names.items.update({41: "first", 42: "second"})
            action = Refusal(OTHER.name, ("update", "--id", "first", "--blocked-by", "second:Delivered"), cause)
            operations = (
                Operation("design.4", (), NotBuilt("18")),
                Operation("after.cycle", ("first", "second"), action),
                Operation("different error", ("first", "second"), action),
                Operation("unexpected success", ("first", "second"), action),
                Operation("longer error", ("first", "second"), action),
                Operation("changed record", ("first",), Refusal(OTHER.name, ("update", "--title", "changed"), cause)),
                # The page server can write a projection at any time.
                Operation("changed projection", (), Refusal(OTHER.name, ("update", "--title", "projection"), cause)),
            )
            results = [run.run(entry, validation.START + timedelta(hours=index))
                       for index, entry in enumerate(operations)]
            write_report(root, "revision", results, expected=len(operations))
        report = cast(dict[str, object], json.loads((root / "report.json").read_text(encoding="utf-8")))
        self.assertEqual(report["not_built_count"], 1)
        self.assertEqual(report["not_built"], [{"operation": "design.4", "part": "row", "step": "18"}])
        rows = cast(list[dict[str, object]], report["operations"])
        self.assertEqual(rows[0]["records"], {"value": "not built", "step": "18"})
        self.assertEqual(rows[1]["refusal"], reason)
        failures = cast(list[dict[str, str]], report["failures"])
        self.assertEqual([failure["operation"] for failure in failures],
                         ["different error", "unexpected success", "longer error", "changed record"])
        self.assertIn("store unavailable", failures[0]["detail"])

    def unused_copy(self) -> SealedCopy:
        copy = SealedCopy(Path(self.enterContext(tempfile.TemporaryDirectory())) / "copy")
        for folder in (copy.root, copy.work, copy.folder / "tmp"):
            folder.mkdir(parents=True)
        _ = (copy.folder / "outside-home").write_text("", encoding="utf-8")
        return copy

    def test_early_exit_discards_the_previous_report_only(self) -> None:
        copy = self.unused_copy()
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())) / "results"
        write_report(folder, "old", [OperationResult("add", {}, [], {}, {})], expected=1)
        _ = (folder / "notes").write_text("keep", encoding="utf-8")
        with (patch.object(subprocess, "check_output", return_value="revision"),
              patch.object(SealedCopy, "validation_command", return_value=[sys.executable, "-c", "raise SystemExit(9)"])):
            status = validation.validate(copy, folder)
        self.assertEqual((status, [path.name for path in folder.iterdir()]), (9, ["notes"]))

    def test_the_parts_run_in_sequence_and_give_one_report_in_a_fixed_order(self) -> None:
        copy = self.unused_copy()
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        meeting = folder / "meeting"
        meeting.mkdir()
        parts = tuple(Part(name, (), tuple(Operation(f"{name}.{index}", (), NotBuilt("")) for index in (1, 2)))
                      for name in ("slow", "fast"))
        script = """
import os, signal, sys, time
from pathlib import Path
work, meeting, name, status = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], int(sys.argv[4])
observation = f"{os.getpid()} {work.parent}"
if name == "fast" and (meeting / "slow").is_file():
    pid, folder = (meeting / "slow").read_text().split(" ", 1)
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        if not Path(folder).exists():
            observation = "first process and copy gone"
if (work / f"prepared-{name}/report.json").exists():
    (work / f"prepared-{name}").rename(work / "report")
marker = meeting / f"{name}.tmp"
marker.write_text(observation)
marker.rename(meeting / name)
if status == 99:
    os.kill(os.getppid(), signal.SIGUSR1)
    time.sleep(50)
raise SystemExit(status)
"""
        def stop(number: int, frame: object) -> None:
            del number, frame
            cancellation.stop(SystemExit(15))

        self.addCleanup(signal.signal, signal.SIGUSR1, signal.signal(signal.SIGUSR1, stop))

        for name, count, status, expected_status, detail in (
            ("complete", 2, 0, 0, ""),
            ("failed operation", 2, 1, 1, "wrong"),
            ("early end", 1, 3, 3, "The part ended with exit code 3 after 1 of 2 operations."),
            ("missing operation", 1, 0, 1, "The part ended with exit code 0 after 1 of 2 operations."),
            ("no operation", 0, 4, 4, "The part ended with exit code 4 after 0 of 2 operations."),
            ("stop", 1, 99, 15, "The part ended with exit code -9 after 1 of 2 operations."),
        ):
            counts = {"slow": 2, "fast": count}
            for path in meeting.iterdir():
                path.unlink()
            for part in parts:
                prepared = copy.work / f"prepared-{part.name}"
                shutil.rmtree(prepared, ignore_errors=True)
                failures = ("wrong",) if (part.name, name) == ("fast", "failed operation") else ()
                results = [OperationResult(entry.name, {}, [], {}, {}, failures)
                           for entry in part.operations[:counts[part.name]]]
                if results:
                    write_report(prepared, "revision", results, expected=2)

            def command(own: SealedCopy, arguments: Sequence[str], start: datetime) -> list[str]:
                self.assertEqual(start, validation.START)
                part_name = arguments[arguments.index("--part") + 1]
                return [sys.executable, "-c", script, str(own.work), str(meeting), part_name,
                        str(status) if part_name == "fast" else "0"]

            with (self.subTest(name=name), patch.object(subprocess, "check_output", return_value="revision"),
                  patch.object(validation, "PARTS", parts), patch.object(SealedCopy, "validation_command", command),
                  redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
                try:
                    result = validation.validate(copy, folder)
                except SystemExit as error:
                    result = error.code
                report = read_report(folder)
                self.assertEqual((meeting / "fast").read_text(), "first process and copy gone")
                self.assertEqual(result, expected_status)
                self.assertEqual([row["name"] for row in report["operations"]],
                                 ["slow.1", "slow.2", "fast.1", "fast.2"][:2 + count])
                rows = cast(JoinedReport, report)["parts"]
                self.assertEqual([(row["name"], row["count"], row["expected_count"]) for row in rows],
                                 [("slow", 2, 2), ("fast", count, 2)])
                self.assertEqual((report["count"], report["expected_count"]), (2 + count, 4))
                if name != "stop":
                    self.assertEqual({row["detail"] for row in report["failures"]}, {detail} - {""})
                    self.assertEqual("RED fast" in errors.getvalue(), name != "complete")
                else:
                    self.assertIn(detail, [row["detail"] for row in report["failures"]])
                self.assertEqual(list(copy.folder.parent.iterdir()), [copy.folder])

    def test_a_stop_saves_the_complete_operations_and_removes_each_copy(self) -> None:
        parts = tuple(Part(name, (), (Operation(f"{name}.1", (), NotBuilt("")),)) for name in ("first", "second"))
        for moment, second_count in (("copy", 0), ("save", 1), ("read", 0)):
            copy = self.unused_copy()
            folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
            write_report(copy.work / "report", "revision", [OperationResult("done", {}, [], {}, {})], expected=1)
            copies: list[SealedCopy] = []
            events: list[str] = []

            def stop(events: list[str] = events) -> None:
                cancellation.stop(SystemExit(15))
                events.append("continued")

            @contextmanager
            def start(source: SealedCopy, moment: str = moment, copies: list[SealedCopy] = copies,
                      stop: Callable[[], None] = stop, folder: Path = folder) -> Generator[SealedCopy]:
                with same_start(source) as own:
                    copies.append(own)
                    if moment == "copy" and len(copies) == 2:
                        stop()
                    yield own
                    if moment == "save":
                        saved = cast(JoinedReport, read_report(folder))
                        self.assertEqual([row["name"] for row in saved["operations"]], ["done"] * len(copies))
                        self.assertEqual([(row["name"], row["count"]) for row in saved["parts"]],
                                         [("first", 1), ("second", len(copies) - 1)])

            def read(path: Path, moment: str = moment, events: list[str] = events,
                     stop: Callable[[], None] = stop) -> Report:
                if moment == "read" and len(copies) == 2:
                    raise OSError("Cannot read the second report.")
                if moment == "save" and len(copies) == 2 and not events:
                    stop()
                return read_report(path)

            second = "raise SystemExit(7)" if moment == "read" else "pass"
            with (self.subTest(moment=moment), patch.object(subprocess, "check_output", return_value="revision"),
                  patch.object(validation, "PARTS", parts), patch.object(validation, "same_start", start),
                  patch.object(validation, "read_report", read),
                  patch.object(SealedCopy, "validation_command",
                               side_effect=[[sys.executable, "-c", "pass"], [sys.executable, "-c", second]]),
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                if moment == "read":
                    with self.assertRaisesRegex(OSError, "Cannot read the second report"):
                        _ = validation.validate(copy, folder)
                else:
                    with self.assertRaises(SystemExit):
                        _ = validation.validate(copy, folder)
                self.assertEqual(events, ["continued"] if moment == "save" else [])
                report = cast(JoinedReport, read_report(folder))
                rows = report["parts"]
                if moment == "read":
                    self.assertEqual([row["name"] for row in report["operations"]], ["done"])
                    self.assertEqual(rows[1]["exit_code"], 7)
                    detail = "The part ended with exit code 7 after 0 of 1 operations."
                    self.assertEqual(report["failures"], [{"operation": "second", "detail": detail}])
                self.assertEqual([(row["name"], row["count"]) for row in rows], [("first", 1), ("second", second_count)])
                self.assertIn("first: 1 of 1 operations", output.getvalue())
                self.assertIn(f"second: {second_count} of 1 operations", output.getvalue() + errors.getvalue())
                self.assertNotIn("time limit", errors.getvalue())
                self.assertEqual([own.folder.exists() for own in copies], [False, False])

    def test_the_limit_keeps_complete_operations_and_names_the_part_that_did_not_start(self) -> None:
        parts = tuple(Part(name, (), (Operation(name, (), NotBuilt("")),)) for name in ("first", "second"))
        copy = self.unused_copy()
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_report(copy.work / "report", "revision", [OperationResult("done", {}, [], {}, {})], expected=1)

        limit = 7200

        class Clock:
            now: float = 0.0
            expire_on_start: bool = False

            def monotonic(self) -> float:
                return self.now

            def read(self, path: Path) -> Report:
                self.now = limit
                return read_report(path)

        for moment, script, expected in (("during", "import signal; signal.pause()", -9), ("between", "pass", 1)):
            clock = Clock()

            def command(own: SealedCopy, arguments: Sequence[str], start: datetime, clock: Clock = clock,
                        moment: str = moment, script: str = script) -> list[str]:
                del own, arguments, start
                clock.expire_on_start = moment == "during"
                return [sys.executable, "-c", script]

            def enter(process: subprocess.Popen[bytes], clock: Clock = clock) -> subprocess.Popen[bytes]:
                if clock.expire_on_start:
                    clock.now = limit
                return process

            with (self.subTest(moment=moment), patch.object(subprocess, "check_output", return_value="revision"),
                  patch.object(validation, "PARTS", parts), patch.object(conf.ConfigRead, "number", return_value=limit),
                  patch.object(validation, "time", clock), patch.object(validation, "read_report", clock.read),
                  patch.object(SealedCopy, "validation_command", command), patch.object(subprocess.Popen, "__enter__", enter),
                  redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
                result = validation.validate(copy, folder)
                report = cast(JoinedReport, read_report(folder))
                self.assertNotEqual(result, 0)
                self.assertEqual(result, expected)
                self.assertEqual([row["name"] for row in report["operations"]], ["done"])
                self.assertEqual(list(copy.folder.parent.iterdir()), [copy.folder])
                self.assertEqual((report["count"], report["expected_count"]), (1, 2))
                self.assertEqual(report["parts"][1], {"name": "second", "count": 0, "expected_count": 1,
                                                      "seconds": 0, "exit_code": 1})
                self.assertIn({"operation": "second", "detail": "The part did not start."}, report["failures"])
                self.assertIn("RED second: 0 of 1 operations in 0s, exit code 1", errors.getvalue())
                self.assertIn("The time limit", errors.getvalue())

    def test_saved_add_survives_tool_and_work_read_errors_and_the_next_operation_runs(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        keeper = RUNNER.id
        store = list_records.item_store(keeper)

        def tool(role: ScriptedRole, command: str, *arguments: str, program: Path) -> subprocess.CompletedProcess[str]:
            del program
            if command == "add":
                save_item(42, "Repair", OTHER.id)
                raise RuntimeError("send failed")
            save_item(41, "Changed outside the test", keeper)
            return subprocess.CompletedProcess([role.row.name, command, *arguments], 0, stdout="ok", stderr="")

        with (temporary_run(root) as run, patch.object(ScriptedRole, "tool", tool),
              patch.object(validation, "work_read", side_effect=[OSError("work unavailable"), {}])):
            store.folder().mkdir(parents=True)
            save_item(41, "Original", keeper)
            add = Operation("add repair", ("repair",), Tool(OTHER.name, ("add", "--title", "Repair")))
            queue = Operation("queue repair", ("repair",), Tool(OTHER.name, ("queue", "repair")))
            first = run.run(add, validation.START)
            second = run.run(queue, validation.START + timedelta(hours=1))
            write_report(root, "revision", [first, second], expected=2)
        report = cast(dict[str, object], json.loads((root / "report.json").read_text(encoding="utf-8")))
        operations = cast(list[dict[str, object]], report["operations"])
        self.assertEqual([row["name"] for row in operations], ["add repair", "queue repair"])
        self.assertEqual(cast(validation.Records, operations[0]["records"])["repair"]["title"], "Repair")
        self.assertEqual(run.items["repair"].identity, "L42")
        self.assertIn("send failed", str(operations[0]["failures"]))
        self.assertIn("work unavailable", str(operations[0]["failures"]))
        self.assertEqual(cast(validation.Records, operations[1]["records"])["L41"], {"title": "Changed outside the test"})
        self.assertEqual(operations[1]["failures"], [])


@unittest.skipUnless(shutil.which("bwrap"), "this machine has no bwrap")
class ClockTests(unittest.TestCase):
    def test_validation_moves_the_list_clock_and_leaves_time_limits_on_real_time(self) -> None:
        copy = SealedCopy(Path(self.enterContext(tempfile.TemporaryDirectory())))
        for folder in (copy.path(INSTALLED / "docs"), copy.work, copy.folder / "tmp"):
            folder.mkdir(parents=True)
        _ = (copy.folder / "outside-home").write_text("", encoding="utf-8")
        start = datetime(2030, 1, 1, tzinfo=UTC)
        script = """
import time
from datetime import timedelta
from scripts.lib import conf
from scripts.list_copy.box import CLOCK_OFFSET, set_clock
from scripts.production import the_list

first = the_list.now()
timer = time.monotonic()
set_clock(CLOCK_OFFSET, first + timedelta(days=1))
print(first.timestamp(), time.time(), the_list.now().timestamp(), time.monotonic() - timer)
closed = conf.read("workflow").text("states.closed.shown")
_ = conf.path("workflow").write_text("states.working.shown=In progress\\n", encoding="utf-8")
words = conf.read("workflow")
assert (words.text("states.working.shown"), words.text("states.closed.shown")) == ("In progress", closed)
"""
        command = copy.validation_command([str(REAL_CODE / "scripts/lib/py"), "-c", script], start)
        result = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        first, wall, current, elapsed = map(float, result.stdout.split())
        self.assertAlmostEqual(first, start.timestamp(), delta=60)
        self.assertAlmostEqual(wall, first + 86400, delta=60)
        self.assertAlmostEqual(current, wall, delta=60)
        self.assertLess(elapsed, 60)
        ordinary = copy.run([str(REAL_CODE / "scripts/lib/py"), "-c", "import time; print(time.time())"], timeout=60)
        self.assertEqual(ordinary.returncode, 0, ordinary.stderr)
        self.assertAlmostEqual(float(ordinary.stdout), time.time(), delta=60)


if __name__ == "__main__":
    _ = unittest.main()
