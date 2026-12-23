"""Check the names, report, comparison and clock of a List validation run."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Generator
from contextlib import contextmanager, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from unittest.mock import Mock, patch

from scripts.lib import conf
from scripts.lib.showrunner_state import STATE_ROOT_ENV
from scripts.list_copy import inside, list_copy, validation
from scripts.list_copy.box import INSTALLED, REAL_CODE, SealedCopy
from scripts.list_copy.inside import ScriptedRole
from scripts.list_copy.proof import Item, Page
from scripts.list_copy.validation_list import AnswerQuestion, FileQuestion, MoveUp, OPERATIONS, Operation, Press, Refusal, Tool
from scripts.list_copy.validation_result import Names, NotBuilt, OperationResult, write_report
from scripts.list_copy.wait import Failed
from scripts.production import list_records, record_store, staff
from scripts.production.staff_rows_test_support import OTHER, RUNNER
from scripts.review_links import item_links
from scripts.review_links.browser_test_support import shared_firefox


def expected_rows() -> set[str]:
    """Use the row numbers from sections 2 and 4 of the work queue plan."""
    tables = {
        "rules": "1 2 3 4 5 6 7 8",
        "readiness": "owner marks after missing cycle not_before",
        "result": "1 2 3 4 5 5a 6 7 8 9 10 11",
        "take": "1 2 3 4 5",
        "wake": "1 2 3 4 5 6 7 8 9 10",
        "design": "1 1a 1b 2 3 4 5 6 7 8 9",
        "rule12": "1 2 3 4 5 6 7 8 9 10 11",
        "approval": "1 2 3 4 5",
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
    def test_each_row_has_one_action_or_a_build_step(self) -> None:
        rows = expected_rows()
        # Section 5 assigns whole tables to these build steps.
        tables = {"readiness": "23", "result": "23", "wake": "23", "rule12": "22", "approval": "22",
                  "counted": "22", "steps": "21", "found_work": "19"}
        missing = {row: tables[table] for row in rows if (table := row.partition(".")[0]) in tables}
        missing.update({
            "marks.waiting_on_question.set": "19", "marks.waiting_on_question.remove": "19",
            "workflow.scheduled": "20", "workflow.plan": "22",
            "rules.4": "23", "rules.5": "18", "rules.6": "26", "rules.8": "24",
            "take.1": "23", "take.2": "18", "take.3": "23", "take.5": "18",
            "design.1": "18", "design.1a": "22", "design.2": "18", "design.3": "18", "design.4": "18",
            "design.5": "18", "design.6": "18", "design.7": "18", "design.8": "19", "design.9": "18",
            "buttons.work_on_now": "18", "buttons.add_to_queue": "18", "buttons.ask_question_back": "19",
            "buttons.turn_into": "19", "buttons.turn_into_enhancement": "20", "buttons.turn_into_bug": "20",
        })
        self.assertEqual({entry.name: entry.action.step for entry in OPERATIONS
                          if isinstance(entry.action, NotBuilt)}, missing)
        # These are the action values of the List page forms.
        buttons = {"buttons.works": "works", "buttons.not_fixed": "not works",
                   "buttons.close": "remove", "buttons.mark_read": "read"}
        names = [entry.name for entry in OPERATIONS]
        self.assertCountEqual((name for name in names if name in rows), rows)
        self.assertEqual(len(names), len(set(names)), "Each setup and follow-up action needs its own name.")
        for entry in OPERATIONS:
            with self.subTest(operation=entry.name):
                action = entry.action
                if isinstance(action, NotBuilt):
                    self.assertIn(entry.name, rows)
                    self.assertFalse([name for name in names if name.startswith(entry.name + ".")])
                elif entry.name in buttons:
                    self.assertEqual(action, Press(f'button[name="action"][value="{buttons[entry.name]}"]'))
                elif entry.name == "rules.2":
                    self.assertIsInstance(action, MoveUp)
                elif entry.name == "workflow.question":
                    self.assertIsInstance(action, FileQuestion)
                elif entry.name == "states.answered":
                    self.assertIsInstance(action, AnswerQuestion)
                    if isinstance(action, AnswerQuestion):
                        self.assertEqual(action.arguments[0], "answer-question")
                elif isinstance(action, Press):
                    self.assertTrue(action.selector.strip())
                elif isinstance(action, Tool):
                    self.assertFalse(entry.name.startswith("buttons."), "A button needs a browser press.")
                    self.assertTrue(action.arguments)
                    if entry.name in ("workflow.investigation", "workflow.proposal.deliver"):
                        self.assertTrue(item_links.report_link(action.arguments[action.arguments.index("--proof") + 1]))
                    if isinstance(action, Refusal):
                        self.assertTrue(action.reason.strip())

    def test_each_action_uses_items_from_earlier_additions(self) -> None:
        made: set[str] = set()
        waiting: dict[str, str] = {}
        started: set[str] = set()
        delivered: set[str] = set()
        answered: set[str] = set()
        for entry in OPERATIONS:
            action = entry.action
            if isinstance(action, NotBuilt):
                continue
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
        ])
        report = cast(dict[str, object], json.loads((folder / "report.json").read_text(encoding="utf-8")))
        self.assertEqual((report["revision"], report["count"], report["not_built_count"]), ("abc", 2, 2))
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
                write_report(approved, "first", baseline)
                write_report(new, "second", results)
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
          patch.object(inside, "OUTBOX", outbox)):
        pages = Mock(spec=validation.Pages, read=Mock(return_value={"state": "new"}))
        yield validation.Validation({OTHER.name: ScriptedRole(OTHER)}, pages)


class RunTests(unittest.TestCase):
    def test_work_read_distinguishes_hidden_and_shown_items_without_a_place(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        empty = list_records.NoTimestamp.UNSET

        def new_item(number: int, kind: list_records.ItemType) -> list_records.ListItem:
            return list_records.ListItem(
                number, kind.value, OTHER.id, OTHER.id, "", list_records.ItemState.NEW,
                empty, list_records.EtaStatus.NOT_ASKED, empty, empty, (), (), list_records.RequestedBy.NATE,
                validation.START, validation.START, empty, "", "", "", "", "", (), item_type=kind)

        records = [new_item(41, list_records.ItemType.TASK), new_item(42, list_records.ItemType.QUESTION)]
        items = {record.title: Item(RUNNER.id, record.id) for record in records}
        with (temporary_run(root) as run, patch.object(list_records, "load", side_effect=records),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((OTHER,)))):
            work = validation.work_read(items, run.roles)
        rows = cast(list[dict[str, object]], work[OTHER.name])
        self.assertEqual([(row["item"], row["place"], row["in_queue"]) for row in rows],
                         [("L41", None, True), ("L42", None, False)])

    def test_page_delivery_notices_and_failed_press_results(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        browser = shared_firefox()
        pending = "Saved. Delivery is pending."
        unavailable = "Saved. Delivery status is unavailable."
        unconfirmed = "Saved. The sender has not confirmed delivery."
        document = root / "item.html"
        _ = document.write_text('<!doctype html><section id="item"><form data-feedback-form>'
                                + '<span data-send-status></span></form></section>', encoding="utf-8")
        address = document.as_uri()
        with browser.page(address, 1024, 768), temporary_run(root) as run:
            # Firefox opens the page after the call returns. The elements exist when its load ends.
            browser.wait_for_load(address)
            server = Mock(spec=inside.PageServer)
            page = Page(browser, server)

            def notice(words: str) -> None:
                _ = page.script("document.querySelector('span').textContent = arguments[0];", words)

            for words, expected in (("Saved.", "applied"), (pending, "waits"),
                                    (unavailable, "error: " + unavailable), (unconfirmed, "error: " + unconfirmed)):
                with self.subTest(words=words):
                    notice(words)
                    self.assertEqual(page.script(validation.ACTION_RESULT, "#item"), expected)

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

    def test_report_counts_a_missing_row_once_and_keeps_only_the_expected_refusal_as_a_result(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cause = "the_list: dependencies must not form a cycle"
        reason = f"the_list.py update ended with 1: stderr: {cause}"
        outcomes = iter((reason, "store unavailable", "", reason + " and the save failed", reason))

        def refuse(*arguments: str) -> subprocess.CompletedProcess[str]:
            message = next(outcomes)
            if not message:
                return subprocess.CompletedProcess(arguments, 0, stdout="ok")
            if arguments[-1] == "changed":
                _ = (root / "state/queue.json").write_text('{"items":["L41"]}', encoding="utf-8")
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
            )
            results = [run.run(entry, validation.START + timedelta(hours=index))
                       for index, entry in enumerate(operations)]
            write_report(root, "revision", results)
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

    def test_early_exit_discards_the_previous_report_only(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder = root / "results"
        write_report(folder, "old", [OperationResult("add", {}, [], {}, {})])
        _ = (folder / "notes").write_text("keep", encoding="utf-8")
        with (patch.object(subprocess, "check_output", return_value="revision"),
              patch.object(SealedCopy, "validation_command", return_value=[sys.executable, "-c", "raise SystemExit(9)"])):
            status = validation.validate(SealedCopy(root), folder)
        self.assertEqual((status, [path.name for path in folder.iterdir()]), (9, ["notes"]))

    def test_saved_add_survives_tool_and_work_read_errors_and_the_next_operation_runs(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        keeper = RUNNER.id
        store = list_records.item_store(keeper)

        def save(number: int, title: str) -> None:
            identity = f"L{number}"
            fields = {"id": identity, "number": str(number), "title": title, "owner": OTHER.id if number == 42 else keeper,
                      "state": "New", "next_step_length": "0", "latest_status_length": "0",
                      "evidence_length": "0", "done_when_length": "0"}
            body = list_records.NEXT_STEP_SECTION + "".join(
                record_store.section(heading) for heading in ("Latest status", "Evidence", "Done when", "Log"))
            store.write(identity, fields, body)

        def tool(role: ScriptedRole, command: str, *arguments: str) -> subprocess.CompletedProcess[str]:
            if command == "add":
                save(42, "Repair")
                raise RuntimeError("send failed")
            save(41, "Changed outside the test")
            return subprocess.CompletedProcess([role.row.name, command, *arguments], 0, stdout="ok")

        with (temporary_run(root) as run, patch.object(ScriptedRole, "tool", tool),
              patch.object(validation, "work_read", side_effect=[OSError("work unavailable"), {}])):
            store.folder().mkdir(parents=True)
            save(41, "Original")
            add = Operation("add repair", ("repair",), Tool(OTHER.name, ("add", "--title", "Repair")))
            queue = Operation("queue repair", ("repair",), Tool(OTHER.name, ("queue", "repair")))
            first = run.run(add, validation.START)
            second = run.run(queue, validation.START + timedelta(hours=1))
            write_report(root, "revision", [first, second])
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
from scripts.list_copy.box import CLOCK_OFFSET, set_clock
from scripts.production import the_list

first = the_list.now()
timer = time.monotonic()
set_clock(CLOCK_OFFSET, first + timedelta(days=1))
print(first.timestamp(), time.time(), the_list.now().timestamp(), time.monotonic() - timer)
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
