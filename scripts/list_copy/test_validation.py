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
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from unittest.mock import Mock, patch

from scripts.lib.showrunner_state import STATE_ROOT_ENV
from scripts.list_copy import inside, list_copy, validation
from scripts.list_copy.box import INSTALLED, REAL_CODE, SealedCopy
from scripts.list_copy.inside import ScriptedRole
from scripts.list_copy.validation_list import Operation, Tool
from scripts.list_copy.validation_result import Names, NotBuilt, OperationResult, write_report
from scripts.production import list_records, record_store, staff
from scripts.production.staff_rows_test_support import OTHER, RUNNER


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
        write_report(folder, "abc", [
            OperationResult("add", {}, [], NotBuilt("23"), {"repair": {"step": NotBuilt("21")}}),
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

    def test_compare_names_only_the_operations_and_parts_that_change(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        approved, new = root / "approved", root / "new"
        add = OperationResult("add", {"repair": {"state": "open"}}, [], {}, {})
        queue = OperationResult("queue", {}, [], {"north": ["repair"]}, {"repair": {"later": "applied"}})
        move = OperationResult("move", {}, [], {}, {})
        original = [add, queue]
        changed_add = OperationResult("add", {}, ["request"], {}, {})
        changed_queue = OperationResult("queue", {}, [], {}, {"repair": {"later": "error"}}, ("no row",))
        for baseline, results, expected in (
            (original, [add, queue], ""),
            (original, [changed_add, changed_queue], "add: records\nadd: outbox\nqueue: work\nqueue: pages\nqueue: failures\n"),
            (original, [queue, move], "add: removed\nmove: added\n"),
            (original, [queue, add], "add: order\nqueue: order\n"),
            ([add, add], [changed_add, add], "add: records\nadd: outbox\n"),
        ):
            with self.subTest(results=results):
                write_report(approved, "first", baseline)
                write_report(new, "second", results)
                with redirect_stdout(io.StringIO()) as output:
                    status = list_copy.main(["compare", str(approved), str(new)])
                self.assertEqual((status, output.getvalue()), (1 if expected else 0, expected))


class RunTests(unittest.TestCase):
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
        work = root / "work"
        work.mkdir()
        outbox = work / "outbox.jsonl"
        outbox.touch()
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

        with (patch.dict(os.environ, {STATE_ROOT_ENV: str(root / "state")}),
              patch.object(staff, "list_keeper_id", return_value=keeper),
              patch.object(validation, "SEALED", root),
              patch.object(validation, "REPORT", work / "report"),
              patch.object(validation, "CLOCK_OFFSET", work / "clock-offset"),
              patch.object(inside, "OUTBOX", outbox),
              patch.object(ScriptedRole, "tool", tool),
              patch.object(validation, "work_read", side_effect=[OSError("work unavailable"), {}])):
            store.folder().mkdir(parents=True)
            save(41, "Original")
            pages = Mock(spec=validation.Pages, read=Mock(return_value={"state": "new"}))
            run = validation.Validation({OTHER.name: ScriptedRole(OTHER)}, pages)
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
