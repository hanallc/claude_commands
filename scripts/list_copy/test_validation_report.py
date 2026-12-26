"""Check the page that shows a full run on a sealed copy."""
from __future__ import annotations

import html
import io
import json
import re
import tempfile
import unittest
from collections.abc import Sequence
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from typing import cast, override

from scripts.lib.user_zone import shown_time
from scripts.list_copy.validation_report import (
    EMPTY_FULL_RUN, PARTS, ChangeCheck, ChangeClass, FullRun, LostBlocked, OwnerMove, PartResult, Picture, StayingFault,
    StopStep, WatchedItem, write_page,
)
from scripts.list_copy.validation_result import NotBuilt, OperationResult, compare, write_report
from scripts.list_copy.validation_words import NAMED, operation_sentence, readable_name

REVISION = "0123456789abcdef0123456789abcdef01234567"
READY = '<p class="verdict good">Ready for your Go.</p>'
NO_COMPARE = "The compare of the List operations with the approved report"
BUILT = [operation.name for operation in NAMED.values() if not isinstance(operation.action, NotBuilt)]
REFUSED = "after.cycle"
OTHERS = [name for name in BUILT if name != REFUSED]


def change_check(different: int = 0, permitted: int = 0, after_move: int = 0, before: int = 7024,
                 wrong: str = "open to closed") -> ChangeCheck:
    """Give a check with one class for the differences and one for the permitted differences."""
    classes: list[ChangeClass] = [
        {"class": name, "count": count, "permitted": name == "closed to open", "examples": ["sdlc/C291 on L1009"]}
        for name, count in ((wrong, different), ("closed to open", permitted)) if count]
    return {"time": "2026-12-24T01:40:00+00:00", "total": 7024, "total_before": before, "different": different,
            "permitted": permitted, "after_move": after_move, "classes": classes}


def full_run() -> FullRun:
    """Give a run in which each part passed."""
    return {
        **EMPTY_FULL_RUN,
        "revision": REVISION, "started": "2026-12-24T03:00:00+00:00", "ended": "2026-12-24T03:50:00+00:00",
        "parts": [PartResult(key=key, state="passed", seconds=61, failures=[]) for key in PARTS],
        "stop": [StopStep(step=step, name=f"Stage {step}", limit_seconds=40 if step == 2 else None, measured_seconds=4)
                 for step in range(2, 8)],
        "change_counts": {"LINK_MARK": 0},
        "watched": [WatchedItem(number=2592, title="Watched title", result="The List started it.", cause="Item 2591 was done.")],
        "owner_moves": [OwnerMove(owner="unit-a", entries=5, kept=3, dropped=["Old words: the work is done"],
                                  marked_by_run=1, made=[6301, 6302])],
        "pictures": [Picture(file="studio.png", caption="The Studio page")],
        "stays": [StayingFault(number=6316, title="A fault", time="Dec 28 18:00 +07")],
        "producer": "simone", "restore_seconds": 95, "recording": "recording.mp4", "outbox": "outbox.jsonl",
    }


def passed(name: str) -> OperationResult:
    return OperationResult(name, {"task": {"title": "Changed"}}, [], {}, {})


class ReportPageTests(unittest.TestCase):
    folder: Path = Path()

    @override
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("recording.mp4", "outbox.jsonl", "studio.png"):
            (self.folder / name).touch()
        _ = (self.folder / "changes.json").write_text(json.dumps(change_check()), encoding="utf-8")

    def page(self, full: FullRun, results: list[OperationResult] | None = None,
             differences: Sequence[str] | None = ()) -> str:
        """Write the page. None gives a run with no compare."""
        write_report(self.folder, REVISION, [passed(name) for name in BUILT] if results is None else results,
                     expected=len(BUILT))
        if differences is not None:
            path = self.folder / "report.json"
            report = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
            _ = path.write_text(json.dumps({**report, "differences": differences}), encoding="utf-8")
        _ = (self.folder / "full.json").write_text(json.dumps(full), encoding="utf-8")
        return write_page(self.folder).read_text(encoding="utf-8")

    def section(self, page: str, title: str) -> str:
        """Give the content of a part of the first screen or of a group of the details."""
        level = "h2" if f"<h2>{title}</h2>" in page else "h3"
        return page.partition(f"<{level}>{title}</{level}>")[2].partition("</section>")[0]

    def test_page_needs_only_the_report_folder(self) -> None:
        page = self.page(full_run())
        self.assertIn(READY, page)
        self.assertIn(f"Revision {REVISION[:10]}<", page)
        self.assertNotIn(REVISION, page)
        self.assertIn(f"Completed operations: {len(BUILT)} of {len(BUILT)}.", page)
        self.assertNotIn("<script", page)
        self.assertEqual(re.findall(r'(?:src|href)="([^"]*)"', page), ["studio.png", "studio.png", "recording.mp4"])

    def test_run_without_a_compare_is_not_ready(self) -> None:
        page = self.page(full_run(), differences=None)
        self.assertIn("Not ready for Go: 0 failures, 1 missing result.", page)
        self.assertNotIn("Ready for your Go", page)
        self.assertIn(f"<li>{NO_COMPARE}</li>", self.section(page, "Missing results"))
        page = self.page(full_run())
        self.assertIn(READY, page)
        self.assertNotIn(NO_COMPARE, page)

    def test_differences_from_the_approved_report_are_one_failure(self) -> None:
        for lines, words, small in (
                (["rules.1: records", "rules.1: work", "take.1: order"], "2 List operations are", "rules.1: records, work; take.1: order"),
                (["rules.1: removed"], "1 List operation is", "rules.1: removed")):
            with self.subTest(lines=lines):
                page = self.page(full_run(), differences=lines)
                self.assertIn("Not ready for Go: 1 failure, 0 missing results.", page)
                failures = self.section(page, "Failures")
                self.assertIn(f'<h3 class="bad">{words} different from the approved report.</h3><p class="step">{small}</p>', failures)
                row = self.section(page, "The six parts").partition("The List operations")[2].partition("</tr>")[0]
                self.assertIn("Failed", row)

    def test_failures_come_before_refusals(self) -> None:
        full = full_run()
        full["parts"][2] = PartResult(key="owner_move", state="failed", seconds=3, failures=["The queue has no owner."])
        results = [OperationResult(REFUSED, {}, [], {}, {}, refusal="the exact refusal"),
                   OperationResult(OTHERS[0], {}, [], {}, {}, ("the page failed",)), *map(passed, OTHERS[1:])]
        page = self.page(full, results)
        self.assertIn("Not ready for Go: 2 failures, 0 missing results.", page)
        self.assertLess(page.index("<h2>Failures</h2>"), page.index("<h2>If you say Go</h2>"))
        self.assertLess(page.index("the page failed"), page.index("The queue has no owner."))
        self.assertLess(page.index("The queue has no owner."), page.index("the exact refusal"))
        self.assertIn(REFUSED, self.section(page, "Expected refusals"))
        self.assertIn("refused as expected", self.section(page, "The List operations"))

    def test_one_of_two_starts_is_an_expected_refusal(self) -> None:
        page = self.page(full_run(), [OperationResult("take.1", {}, [], {}, {}, refusal="not taken"),
                                      *(passed(name) for name in BUILT if name != "take.1")])
        self.assertIn(READY, page)
        self.assertIn("refused as expected", self.section(page, "The List operations"))
        refusals = self.section(page, "Expected refusals")
        self.assertIn("Do this two times at the same moment. The List must refuse one of them.", refusals)
        self.assertIn("<td>not taken</td>", refusals)

    def test_error_of_a_planned_fault_is_not_an_expected_refusal(self) -> None:
        error = "the_plan.py save ended with 1: stderr: the_plan: The file cannot be written."
        page = self.page(full_run(), [OperationResult("rule12.11", {}, [], {}, {}, refusal=error),
                                      *(passed(name) for name in BUILT if name != "rule12.11")])
        self.assertIn(READY, page)
        self.assertIn("<p>Answer: The file cannot be written.</p>", self.section(page, "The List operations"))
        self.assertNotIn("refused as expected", page)
        self.assertIn("There are no expected refusals.", self.section(page, "Expected refusals"))

    def test_early_end_shows_the_completed_operations(self) -> None:
        full = full_run()
        full["ended"] = ""
        page = self.page(full, [passed(name) for name in BUILT[:3]])
        self.assertIn("missing results. The run ended early.", page.partition("<h2>")[0])
        self.assertIn("The run ended early.", self.section(page, "The six parts"))
        self.assertIn(f"Completed operations: 3 of {len(BUILT)}.", page)
        self.assertIn(BUILT[3], self.section(page, "Failures"))

    def test_expected_count_gives_the_size_of_the_list(self) -> None:
        for count, state in ((2, "Failed"), (3, "Passed")):
            with self.subTest(count=count):
                write_report(self.folder, REVISION, [passed(name) for name in BUILT[:count]], expected=3)
                _ = (self.folder / "full.json").write_text(json.dumps(full_run()), encoding="utf-8")
                page = write_page(self.folder).read_text(encoding="utf-8")
                self.assertIn(f"Completed operations: {count} of 3.", page)
                row = self.section(page, "The six parts").partition("The List operations")[2].partition("</tr>")[0]
                self.assertIn(state, row)
                self.assertEqual("2 of 3 operations completed." in self.section(page, "Failures"), count == 2)

    def test_operation_that_passed_its_time_limit_is_one_failure_and_not_completed(self) -> None:
        late = OperationResult(BUILT[0], {}, [], {}, {}, ("Operation exceeded 420 seconds.",))
        page = self.page(full_run(), [late, *map(passed, BUILT[1:])])
        self.assertIn("Not ready for Go: 1 failure, 0 missing results.", page)
        self.assertIn(f"Completed operations: {len(BUILT) - 1} of {len(BUILT)}.", page)

    def test_each_missing_result_prevents_all_is_good(self) -> None:
        no_limit, no_time = full_run(), full_run()
        no_limit["stop"][0]["limit_seconds"] = None
        no_time["stop"][0]["measured_seconds"] = None
        absent = [Picture(file="absent.png", caption="The Studio page")]
        no_cause = [WatchedItem(number=2592, title="", result="The copy does not hold this item.", cause="")]
        no_title = [StayingFault(number=6316, title="", time="Dec 28")]
        no_day = [StayingFault(number=6316, title="A fault", time="")]
        fault = "The title or the planned repair of item 6316. The list of the faults that stay needs it."
        cases: tuple[tuple[str, FullRun], ...] = (
            ("The faults that stay after Go. The run got no list of these faults.", {**full_run(), "stays": []}),
            (fault, {**full_run(), "stays": no_title}),
            (fault, {**full_run(), "stays": no_day}),
            ("The limit of step 1, Stage 2. The time of the stop needs it.", no_limit),
            ("The time in this run of step 1, Stage 2. It shows how long the step took.", no_time),
            ("The time to put the old List back. You need it if the new List fails after Go.", {**full_run(), "restore_seconds": None}),
            ("The recording. It shows the pages after the move.", {**full_run(), "recording": ""}),
            ("The recording. It shows the pages after the move. The cause: The program that makes the video failed: No frame.",
             {**full_run(), "recording": "", "recording_failure": "ffmpeg failed: No frame.\nConversion failed!"}),
            ("The recording. It shows the pages after the move. The cause: The program that makes the video did not end after 60 seconds.",
             {**full_run(), "recording": "", "recording_failure": "Command '['ffmpeg', '-y']' timed out after 60 seconds"}),
            ("A part of the recording. It shows the pages after the move. The cause: A frame is missing: The page is closed.",
             {**full_run(), "recording_failure": "A frame is missing: The page is closed."}),
            ("The picture absent.png: The Studio page", {**full_run(), "pictures": absent}),
            ("The pictures. They show the pages after the move.", {**full_run(), "pictures": []}),
            ("The outbox of parts 2 to 6. It shows the messages that these parts would send.", {**full_run(), "outbox": "absent.jsonl"}),
            ("The counts of the changes. They show how many items the move changes.", {**full_run(), "change_counts": {}}),
            ("The watched items. They show what the move does with these items.", {**full_run(), "watched": []}),
            ("The cause of the result of item 2592. It shows why the move gives this result.", {**full_run(), "watched": no_cause}),
            ("The owner moves. They show which queue entries part 4 keeps and drops.", {**full_run(), "owner_moves": []}),
            ("The name of the producer that gets the Go. The run could not read it.", {**full_run(), "producer": ""}),
        )
        for missing, full in cases:
            with self.subTest(missing=missing):
                page = self.page(full)
                self.assertNotIn(READY, page)
                self.assertIn("Not ready for Go: 0 failures, 1 missing result.", page)
                self.assertIn(f"<li>{missing}</li>", self.section(page, "Missing results"))

    def test_part_that_is_not_built_prevents_all_is_good(self) -> None:
        results = [OperationResult(BUILT[0], {}, [], {}, {"task": {"step": NotBuilt("21")}}), *map(passed, BUILT[1:])]
        page = self.page(full_run(), results)
        self.assertNotIn(READY, page)
        self.assertIn("1 result of the List operations.", self.section(page, "Missing results"))
        row = self.section(page, "The six parts").partition("The List operations")[2].partition("</tr>")[0]
        self.assertIn("Not complete", row)

    def test_incomplete_outbox_line_keeps_the_other_messages(self) -> None:
        line = json.dumps({"program": "send", "arguments": [], "text": "Agent words", "answer": ""})
        _ = (self.folder / "outbox.jsonl").write_text(line + '\n{"time": 1, "progr', encoding="utf-8")
        page = self.page(full_run())
        self.assertIn("A part of the outbox of parts 2 to 6.", self.section(page, "Missing results"))
        self.assertIn("Agent words", self.section(page, "The outbox"))

    def test_watched_items_and_owner_moves_show_each_value(self) -> None:
        page = self.page(full_run())
        for title, values in (
            ("Watched items", ("2592", "Watched title", "The List started it.", "Item 2591 was done.")),
            ("Owner moves", ("unit-a", "5", "3", "1", "<ul><li>Old words: the work is done</li></ul>", "6301, 6302")),
        ):
            with self.subTest(title=title):
                self.assertIn("".join(f"<td>{value}</td>" for value in values), self.section(page, title))

    def test_move_without_a_result_does_not_say_that_no_item_loses_blocked(self) -> None:
        page = self.page({**full_run(), "change_counts": {}})
        self.assertNotIn("No item loses Blocked", page)
        self.assertIn("There is no result for this list.", self.section(page, "Items that lose Blocked"))

    def test_change_counts_use_plain_words(self) -> None:
        full = full_run()
        full["change_counts"] = {"FIRST_STEP": 12, "NEW_REASON": 4}
        page = self.page(full)
        changes = self.section(page, "What the move to the new work queue changes")
        self.assertIn("<td>Items that get their first step</td><td>12</td>", changes)
        self.assertIn("<td>NEW_REASON</td><td>4</td>", changes)
        self.assertLess(page.index("<h3>What the move to the new work queue changes</h3>"),
                        page.index("<h3>Items that lose Blocked</h3>"))

    def test_parts_of_the_list_run_give_the_time_and_their_failures(self) -> None:
        def show(results: list[OperationResult], *failures: dict[str, str], count: int = 69) -> str:
            _ = self.page(full_run(), results)
            path = self.folder / "report.json"
            report = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
            report["failures"] = [*cast(list[object], report["failures"]), *failures]
            report["parts"] = [{"name": "flow", "count": count, "expected_count": 69, "seconds": 61},
                               {"name": "work", "count": 70, "expected_count": 70, "seconds": 95}]
            _ = path.write_text(json.dumps(report), encoding="utf-8")
            return write_page(self.folder).read_text(encoding="utf-8")

        complete = [passed(name) for name in BUILT]
        page = show(complete)
        self.assertIn(READY, page)
        self.assertIn("<td>2 min 36 s</td>", self.section(page, "The six parts"))
        for results, count, end in ((complete, 69, "with a fault"), (complete[1:], 68, "early"), ([], 0, "early")):
            with self.subTest(results=len(results)):
                detail = f"The part ended with exit code -9 after {count} of 69 operations."
                page = show(results, {"operation": "flow", "detail": detail}, count=count)
                self.assertIn("Not ready for Go: 1 failure, 0 missing results.", page)
                self.assertIn(detail, self.section(page, "Failures"))
                self.assertIn(f"The List operations, part flow, ended {end}.", self.section(page, "Failures"))
                parts = self.section(page, "The six parts")
                self.assertIn("Failed", parts.partition("The List operations")[2].partition("</tr>")[0])
                self.assertEqual(f"No result: {BUILT[0]}" in parts, count < 69)

    def test_error_of_the_list_run_itself_is_one_failure(self) -> None:
        write_report(self.folder, REVISION, [], expected=0)
        path = self.folder / "report.json"
        report = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
        report["failures"] = [{"operation": "list_operations", "detail": "The copy did not start."}]
        _ = path.write_text(json.dumps(report), encoding="utf-8")
        _ = (self.folder / "full.json").write_text(json.dumps(full_run()), encoding="utf-8")
        page = write_page(self.folder).read_text(encoding="utf-8")
        self.assertIn("Not ready for Go: 1 failure, 1 missing result.", page)
        self.assertIn(f"<li>{NO_COMPARE}</li>", self.section(page, "Missing results"))
        self.assertIn("Run the List operations. This failed.", self.section(page, "Failures"))
        row = self.section(page, "The six parts").partition("The List operations")[2].partition("</tr>")[0]
        self.assertIn("Failed", row)

    def test_report_that_expects_no_operations_gives_no_count(self) -> None:
        write_report(self.folder, REVISION, [], expected=0)
        page = write_page(self.folder).read_text(encoding="utf-8")
        self.assertIn("The List operations", self.section(page, "The six parts"))
        self.assertNotIn("Completed operations:", page)

    def test_work_rows_and_steps_of_both_forms_show(self) -> None:
        old = {"item": "task", "state": "queued", "in_queue": True, "place": 1, "row": NotBuilt("23"), "reason": NotBuilt("23")}
        new = {"item": "task", "state": "queued", "case": "waits", "visible": False, "place": "no place",
               "reasons": ["The item waits for another item."], "may": "nothing"}
        for row, step, words in ((old, NotBuilt("21"), ("in_queue", "not built, plan step 23", "not built, plan step 21")),
                                 (new, "no step", ("waits", "<dt>visible</dt><dd>False</dd>", "no place",
                                                   "The item waits for another item.", "no step"))):
            with self.subTest(step=step):
                results = [OperationResult(BUILT[0], {}, [], {"owner": [row]}, {"task": {"step": step}})]
                operations = self.section(self.page(full_run(), results), "The List operations")
                for word in words:
                    self.assertIn(word, operations)

    def test_failed_recording_and_missing_picture_show_the_cause(self) -> None:
        full = full_run()
        full.update(recording="", recording_failure="ffmpeg ended with 1.",
                    pictures=[Picture(file="absent.png", caption="The Studio page")])
        pictures = self.section(self.page(full), "Pictures and recording")
        self.assertIn("ffmpeg ended with 1.", pictures)
        self.assertIn("absent.png is missing", pictures)
        self.assertNotIn("<img", pictures)
        self.assertNotIn("<video", pictures)
        pictures = self.section(self.page({**full_run(), "recording_failure": "A frame is missing."}), "Pictures and recording")
        self.assertIn("The recording is not complete. A frame is missing.", pictures)
        self.assertIn("<video", pictures)

    def test_missing_files_give_a_page(self) -> None:
        with self.subTest("no full.json"):
            write_report(self.folder, REVISION, [passed(name) for name in BUILT], expected=len(BUILT))
            page = write_page(self.folder).read_text(encoding="utf-8")
            self.assertIn("The file full.json", page)
            self.assertIn("This part did not run.", page)
            self.assertNotIn(READY, page)
        with self.subTest("no report.json"):
            (self.folder / "report.json").unlink()
            page = write_page(self.folder).read_text(encoding="utf-8")
            self.assertIn("The file report.json", page)
            self.assertIn(f"Completed operations: 0 of {len(BUILT)}.", page)

    def test_damaged_files_give_a_page_that_is_not_ready(self) -> None:
        for name, words in (("report.json", "It has the results of part 1."), ("full.json", "It has the results of parts 2 to 6."),
                            ("changes.json", "It has the check of the state of each change.")):
            for content in ("{", "[]", "{}", '{"revision": ""}'):
                with self.subTest(name=name, content=content):
                    _ = self.page(full_run())
                    _ = (self.folder / name).write_text(content, encoding="utf-8")
                    page = write_page(self.folder).read_text(encoding="utf-8")
                    self.assertIn("Not ready for Go", page)
                    self.assertIn(f"<li>The file {name} is damaged. {words}</li>", self.section(page, "Missing results"))

    def test_items_that_lose_blocked_show_number_and_next_step(self) -> None:
        full = full_run()
        self.assertIn("No item loses Blocked", self.page(full))
        full["lost_blocked"] = [LostBlocked(number=4101, title="Repair the queue", after=[4090, 4095], next_step="Read the log."),
                                LostBlocked(number=4102, title="Check the page", after=[4090], next_step="Open the page.")]
        items = self.section(self.page(full), "Items that lose Blocked")
        self.assertIn("2 items lose Blocked", items)
        for words in ("4101", "Repair the queue", "4090, 4095", "Read the log.", "4102", "Open the page."):
            self.assertIn(words, items)

    def test_go_numbers_are_separate_and_a_missing_time_gives_no_part_sum(self) -> None:
        full = full_run()
        numbers = '<p class="number">(.*?)</p>'
        self.assertEqual(re.findall(numbers, self.page(full)), ["1 min", "1 min 35 s"])
        missing = '<span class="warn">Missing</span>'
        full["stop"][3]["measured_seconds"] = None
        page = self.page(full)
        self.assertEqual(re.findall(numbers, page), ["1 min 35 s"])
        self.assertIn('<p class="warn">The List stops. The page cannot give the time, because a measurement is missing.</p>'
                      + "<p>Then it starts again with the new work queue.</p>", self.section(page, "If you say Go"))
        self.assertIn("The time in this run of step 4, Stage 5", self.section(page, "Missing results"))
        self.assertNotIn("56 s", self.section(page, "If you say Go"))
        full["stop"][3]["measured_seconds"] = 4
        full["restore_seconds"] = None
        page = self.page(full)
        self.assertEqual(re.findall(numbers, page), ["1 min", missing])
        self.assertIn("The time to put the old List back", self.section(page, "Missing results"))

    def test_step_without_a_fixed_limit_uses_its_time(self) -> None:
        steps = self.section(self.page(full_run()), "The steps of the stop")
        self.assertIn("<td>Stage 2</td><td>40 s</td><td>4 s</td>", steps)
        self.assertIn("<td>Stage 3</td><td></td><td>4 s</td>", steps)

    def test_faults_that_stay_show_the_title_and_the_planned_repair(self) -> None:
        empty = self.section(self.page({**full_run(), "stays": []}), "Faults that stay after Go")
        self.assertIn("The run got no list of these faults.", empty)
        faults = self.section(self.page(full_run()), "Faults that stay after Go")
        self.assertIn("<th>Planned repair</th>", faults)
        self.assertIn("<td>6316</td><td>A fault</td><td>Dec 28 18:00 +07</td>", faults)

    def test_first_screen_has_only_the_decision(self) -> None:
        heading = "<h2>Details of the run</h2>"
        first, found, _ = self.page(full_run()).partition("<main>")[2].partition(heading)
        self.assertEqual(found, heading)
        self.assertEqual([words for words in re.sub("<[^>]*>", "\n", first).splitlines() if words], [
            "Move the List to the new work queue?",
            "With the new work queue, each item shows the step of its work, "
            + "and you start work with the buttons Work on now and Add to queue.",
            "Ready for your Go.",
            f"The test of the move passed: {len(BUILT)} of {len(BUILT)} operations. The details are below.",
            "If you say Go", "The List stops for about", "1 min", "Then it starts again with the new work queue.",
            "Faults that stay after Go", "Item", "Title", "Planned repair", "6316", "A fault", "Dec 28 18:00 +07",
            "Your answer", "Tell simone Go or No in the simone tab.",
            "If you say No, nothing changes. The List continues as it is now.",
        ])
        full = full_run()
        full["parts"][0] = PartResult(key="cutover", state="failed", seconds=3, failures=["The scan failed."])
        first = self.page(full, differences=None).partition("<main>")[2].partition(heading)[0]
        self.assertEqual(re.findall("<h2>(.*?)</h2>", first), [
            "Failures", "Missing results", "If you say Go", "Faults that stay after Go", "Your answer"])
        self.assertIn("The scan failed.", first)
        self.assertIn(NO_COMPARE, first)
        self.assertNotIn("<details", first)

    def test_the_answer_names_the_producer_of_the_run(self) -> None:
        for name, words in (("a<b", "Tell a&lt;b Go or No in the a&lt;b tab."), ("", "Tell the producer Go or No.")):
            with self.subTest(name=name):
                page = self.page({**full_run(), "producer": name})
                self.assertIn(f"<p>{words}</p>", self.section(page, "Your answer"))
                self.assertEqual(READY in page, bool(name))

    def test_line_below_the_verdict_gives_the_counts_only_if_the_run_is_ready(self) -> None:
        write_report(self.folder, REVISION, [passed(name) for name in BUILT[:3]], expected=3)
        path = self.folder / "report.json"
        report = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
        _ = path.write_text(json.dumps({**report, "differences": []}), encoding="utf-8")
        _ = (self.folder / "full.json").write_text(json.dumps(full_run()), encoding="utf-8")
        page = write_page(self.folder).read_text(encoding="utf-8")
        self.assertIn(f'{READY}<p class="note">The test of the move passed: 3 of 3 operations. The details are below.</p>', page)
        failed = [OperationResult(BUILT[0], {}, [], {}, {}, ("The page failed.",)), *map(passed, BUILT[1:])]
        for name, page in (("failure", self.page(full_run(), failed)), ("missing result", self.page(full_run(), differences=None)),
                           ("early end", self.page({**full_run(), "ended": ""}))):
            with self.subTest(name=name):
                self.assertIn("Not ready for Go: ", page)
                self.assertNotIn("The test of the move passed", page)

    def test_only_a_group_with_a_failure_is_open(self) -> None:
        def groups(page: str) -> list[tuple[str, str]]:
            details = page.partition("<h2>Details of the run</h2>")[2]
            return cast(list[tuple[str, str]], re.findall(
                '<section class="group"><details( open)?><summary><h3>(.*?)</h3></summary>', details))

        cutover = {"The steps of the stop", "What the move to the new work queue changes", "Items that lose Blocked", "Watched items"}
        titles = ["The steps of the stop", "The time to put the old List back", "The six parts", "Expected refusals",
                  "What the move to the new work queue changes", "Items that lose Blocked", "Watched items",
                  "The state of each change", "Owner moves", "The List operations", "Pictures and recording", "The outbox", "Old Review fault alerts", "The test run"]
        self.assertEqual(groups(self.page(full_run())), [("", title) for title in titles])
        for key, opened in (("cutover", cutover), ("recovery", {"The time to put the old List back"}),
                            ("owner_move", {"Owner moves"}), ("role", set[str]())):
            with self.subTest(key=key):
                full = full_run()
                full["parts"][list(PARTS).index(key)] = PartResult(key=key, state="failed", seconds=3, failures=["It failed."])
                self.assertEqual({title for state, title in groups(self.page(full)) if state}, opened | {"The six parts"})
        with self.subTest("a part that did not run"):
            full = full_run()
            full["parts"][list(PARTS).index("owner_move")] = PartResult(key="owner_move", state="not run", seconds=None, failures=[])
            self.assertEqual({title for state, title in groups(self.page(full)) if state}, {"Owner moves", "The six parts"})
        with self.subTest("an early end with no other fault"):
            page = self.page({**full_run(), "ended": ""})
            self.assertIn("Not ready for Go: 0 failures, 0 missing results. The run ended early.", page)
            self.assertEqual({title for state, title in groups(page) if state}, {"The six parts"})
        with self.subTest("a List operation"):
            results = [OperationResult(BUILT[0], {}, [], {}, {}, ("The page failed.",)), *map(passed, BUILT[1:])]
            self.assertEqual({title for state, title in groups(self.page(full_run(), results)) if state},
                             {"The six parts", "The List operations"})

    def test_a_change_with_a_different_state_is_a_failure(self) -> None:
        title = "The state of each change"
        path = self.folder / "changes.json"
        row = "<td>{}</td><td>{}</td><td>{}</td><td><ul><li>sdlc/C291 on L1009</li></ul></td>"
        for check, failure, words in (
                (change_check(), "", ("The check found no failure.",)),
                (change_check(different=1), "The state of the changes has 1 difference from the view before the move.",
                 (row.format("open to closed", 1, "Different"),)),
                (change_check(different=926), "The state of the changes has 926 differences from the view before the move.", ()),
                (change_check(different=1, before=7025, wrong="not read now | no verdict"),
                 "The state of the changes has 1 difference from the view before the move.",
                 (row.format("not read now | no verdict", 1, "Different"),)),
                (change_check(before=7023), "", ()),
                (change_check(permitted=3, after_move=2), "",
                 ("Permitted differences: 3. They are not a failure.", row.format("closed to open", 3, "Permitted"),
                  "Differences on items that changed after the move, or on changes filed after the move: 2. They are not a failure."))):
            with self.subTest(check=check):
                _ = path.write_text(json.dumps(check), encoding="utf-8")
                page = self.page(full_run())
                self.assertEqual(READY in page, not failure)
                self.assertEqual("Not ready for Go: 1 failure, 0 missing results." in page, bool(failure))
                self.assertIn(failure, self.section(page, "Failures"))
                self.assertEqual(f"<details open><summary><h3>{title}</h3>" in page, bool(failure))
                group = self.section(page, title)
                self.assertEqual("The check found no failure." in group, not failure)
                time = shown_time(datetime.fromisoformat(check["time"]), labeled=True)
                for text in (f"the shown state of 7024 changes with the view before the move. That view has {check['total_before']} changes.",
                             f"Time of the check: {time}.", failure, *words):
                    self.assertIn(text, group)
        path.unlink()
        page = self.page(full_run())
        self.assertIn("Not ready for Go: 0 failures, 1 missing result.", page)
        self.assertIn("<li>The check of the state of each change.</li>", self.section(page, "Missing results"))
        self.assertIn("There is no result of this check.", self.section(page, title))

    def test_a_bad_check_of_the_changes_is_a_missing_result(self) -> None:
        good: dict[str, object] = {**change_check(different=5, permitted=3)}
        wrong, permitted = change_check(different=5, permitted=3)["classes"]
        bad: list[dict[str, object]] = [
            {name: value for name, value in good.items() if name != absent} for absent in good]
        changed: list[dict[str, object]] = [
            {"total": 0, "total_before": 0}, {"total": 0}, {"total_before": 0}, {"total": None, "total_before": None},
            {"total": "7024", "total_before": "7024"}, {"after_move": -1}, {"after_move": True}, {"after_move": 1.5},
            {"different": float("nan")}, {"different": 0}, {"permitted": 0}, {"different": 0, "permitted": 0, "classes": None},
            {"different": 0, "permitted": 0, "classes": {}}, {"classes": [{**wrong, "count": "5"}, permitted]},
            {"classes": [wrong, {**permitted, "permitted": "true"}]}, {"classes": [{**wrong, "class": chr(0xD800)}, permitted]},
            {"time": ""}, {"time": None}, {"time": "yesterday"}, {"time": "2026-12-24T01:40:00"},
            {"time": "0001-01-01T00:00:00+14:00"}]
        bad.extend({**good, **values} for values in changed)
        for check in bad:
            with self.subTest(check=check):
                _ = (self.folder / "changes.json").write_text(json.dumps(check), encoding="utf-8")
                page = self.page(full_run())
                self.assertIn("Not ready for Go: 0 failures, 1 missing result.", page)
                self.assertIn("The file changes.json is damaged. It has the check of the state of each change.",
                              self.section(page, "Missing results"))

    def test_tool_part_is_not_in_the_main_line(self) -> None:
        tool = "the_list.py update ended with 1: stderr: the_list: "
        move, backup = "unit-b: owner_transfer.py run ended with 1: ", "stderr: The backup of the last stop stays."
        crash = ('the_list.py take ended with 1: stderr: Traceback (most recent call last):\n  File "a.py", line 1, in run\n'
                 + "    read()\nValueError: No item.")
        for text, plain in ((crash, "ValueError: No item."), (f"{crash}\nstdout: The item waits.", "ValueError: No item."),
                            (f"{tool}The items form a cycle.", "The items form a cycle."),
                            (f"action: {tool}The items form a cycle.", "The items form a cycle."),
                            ("unit-a: owner_transfer.py run ended with 1: stderr: The queue changed.", "The queue changed."),
                            (f"{move}{backup}\nowner_transfer: The queue changed.", "The queue changed."),
                            (f"{move}{backup}\nstdout: key-1 Old words", "key-1 Old words"),
                            (f"{move}stdout: key-1 Old words", "key-1 Old words"),
                            ("the_list: work.wake: FAILED: No answer.", "work.wake: FAILED: No answer."),
                            ("pages.work.ready: The page is old.", "The page is old."),
                            ("pages.bug: The page is old.", "The page is old."),
                            ("Before this operation: task changed: step.", "Before this operation: task changed: step."),
                            ("Item 5: the page is old.", "Item 5: the page is old.")):
            with self.subTest(text=text):
                results = [OperationResult(OTHERS[0], {}, [], {}, {}, (text,)),
                           OperationResult(REFUSED, {}, [], {}, {}, refusal=text), *map(passed, OTHERS[1:])]
                page = self.page(full_run(), results)
                failures = self.section(page, "Failures")
                self.assertIn(f'<h3 class="bad">{plain}</h3>', failures)
                small = html.escape(f"{OTHERS[0]}: {text}") if text != plain else OTHERS[0]
                self.assertIn(f'<p class="step">{small}</p>', failures)
                self.assertIn(f"<td>{plain}</td>", self.section(page, "Expected refusals"))

    def test_background_alerts_are_not_failures(self) -> None:
        alert = {"program": "send", "arguments": ["review_save_bug"], "text": "An old fault", "answer": "", "copied_fault": True}
        results = [OperationResult(BUILT[0], {}, [alert], {}, {}), *map(passed, BUILT[1:])]
        page = self.page(full_run(), results)
        self.assertIn(READY, page)
        self.assertNotIn("<h2>Failures</h2>", page)
        self.assertNotIn("An old fault", self.section(page, "The outbox"))
        self.assertIn("An old fault", self.section(page, "Old Review fault alerts"))

    def test_outbox_counts_messages_of_all_parts(self) -> None:
        def line(program: str, text: str) -> dict[str, object]:
            return {"program": program, "arguments": [], "text": text, "answer": ""}

        _ = (self.folder / "outbox.jsonl").write_text(
            json.dumps(line("pushover", "Phone words")) + "\n" + json.dumps(line("claude", "Check words")) + "\n",
            encoding="utf-8")
        results = [OperationResult(BUILT[0], {}, [line("send", "Agent words")], {}, {}), *map(passed, BUILT[1:])]
        outbox = self.section(self.page(full_run(), results), "The outbox")
        self.assertIn("2 messages", outbox)
        for words in ("Messages to agents: 1", "Phone alerts: 1", "Requests to claude: 1", "Agent words", "Phone words"):
            self.assertIn(words, outbox)

    def test_operations_keep_unrelated_records_and_name_the_step_of_a_missing_part(self) -> None:
        results = [OperationResult("rules.1", {"L41": {"title": "Not a test item"}}, [], {}, {"task": {"step": NotBuilt("21")}}),
                   OperationResult("rules.4", (), [], {}, {}), OperationResult("rules.5", NotBuilt("18"), [], {}, {})]
        operations = self.section(self.page(full_run(), results), "The List operations")
        self.assertIn("Rules: 2 operations, 1 not built", operations)
        self.assertLess(operations.index("rules.1"), operations.index("L41"))
        self.assertLess(operations.index("L41"), operations.index("rules.4"))
        self.assertIn("not built, plan step 21", operations)
        self.assertIn("Part 1 cannot do these operations before plan step 18: rules.5", operations)

    def test_each_operation_has_a_sentence(self) -> None:
        for name in BUILT:
            with self.subTest(name=name):
                self.assertNotEqual(operation_sentence(name), readable_name(name))
        self.assertEqual(operation_sentence("marks.paused.set"), "Put the mark Paused on the item “task”.")
        self.assertEqual(operation_sentence("buttons.not_fixed"), "Press the button “Not fixed” for the item “bug”.")
        self.assertEqual(operation_sentence("steps.writing.repeated"),
                         "Record the step Writing for the item “code”. This sends the same event again.")
        page = self.page(full_run(), [OperationResult("new_table.a_row", {}, [], {}, {}, ("The page failed.",)), *map(passed, BUILT)])
        self.assertIn('New table a row. <span class="step">new_table.a_row</span>', self.section(page, "The List operations"))
        self.assertIn("New table a row. This failed.", self.section(page, "Failures"))

    def test_groups_with_a_failure_are_open_and_come_first(self) -> None:
        failed = OperationResult("rules.2", {}, [], {}, {}, ("The page failed.",))
        results = [passed("marks.1"), passed("rules.1"), OperationResult("rules.4", NotBuilt("18"), [], {}, {}), failed,
                   passed("rules.3"), passed("after.1")]
        operations = self.section(self.page(full_run(), results), "The List operations")
        self.assertEqual(re.findall(r"<details( open)?><summary><b>(.*?)</b>", operations), [
            (" open", "Rules: 3 operations, 1 failed, 1 not built"), ("", "Marks: 1 operation"), ("", "After: 1 operation")])
        self.assertEqual(re.findall(r'<summary>[^<]*<span class="step">(.*?)</span>', operations),
                         ["rules.2", "rules.1", "rules.3", "marks.1", "after.1"])

    def test_many_refusals_are_in_a_closed_fold(self) -> None:
        for count in (10, 11):
            with self.subTest(count=count):
                results = [OperationResult(REFUSED, {}, [], {}, {}, refusal="The item is closed.")] * count
                refusals = self.section(self.page(full_run(), results), "Expected refusals")
                self.assertEqual("<details><summary>11 refusals</summary>" in refusals, count == 11)

    def test_text_is_escaped(self) -> None:
        words = "<img src=x onerror=alert(1)>"
        full = full_run()
        full["watched"] = [WatchedItem(number=2592, title=words, result=words, cause=words)]
        full["parts"][0]["failures"] = [words]
        results = [OperationResult(BUILT[0], {words: {words: words}}, [], {}, {}, (words,), words)]
        page = self.page(full, results)
        self.assertNotIn(words, page)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", page)

    def test_refusals_change_the_comparison_and_background_alerts_do_not(self) -> None:
        alert = {"program": "send", "arguments": ["review_save_bug"], "text": "An old fault", "copied_fault": True}
        reports = {"approved": ("The items form a cycle.", ()), "refusal": ("The item is closed.", ()),
                   "background": ("The items form a cycle.", (alert,))}
        for name, (refusal, sent) in reports.items():
            write_report(self.folder / name, REVISION, [OperationResult("after.cycle", {}, sent, {}, {}, refusal=refusal)],
                         expected=1)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(compare(self.folder / "approved", self.folder / "background"), 0)
            self.assertEqual(compare(self.folder / "approved", self.folder / "refusal"), 1)
        self.assertEqual(output.getvalue(), "after.cycle: refusal\n")
        saved = cast(dict[str, object], json.loads((self.folder / "background/report.json").read_text(encoding="utf-8")))
        self.assertTrue(saved["background"])


if __name__ == "__main__":
    _ = unittest.main()
