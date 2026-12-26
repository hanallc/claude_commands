"""Check the parts of the full run that need no box."""
from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from collections.abc import Generator, Sequence
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import cast, override
from unittest.mock import Mock, patch

from scripts.lib import cancellation
from scripts.lib.user_zone import shown_time
from scripts.list_copy import box, full_run, list_copy, manifest, proof, validation
from scripts.list_copy.box import OUTBOX, REPORT, SealedCopy
from scripts.list_copy.full_run import PlanEntry
from scripts.list_copy.inside import ScriptedRole
from scripts.list_copy.proof import Page
from scripts.list_copy.wait import Failed
from scripts.list_copy.validation_actions import PRODUCER
from scripts.list_copy.validation_list import FIRST
from scripts.list_copy.validation_report import EMPTY_FULL_RUN, EMPTY_LIST_REPORT, FullRun, ListReport
from scripts.list_copy.validation_result import OperationResult, compare, write_report
from scripts.production import cutover, owner_mapping, owner_transfer, staff, test_the_list, unit_queue_map
from scripts.production.cutover_proof import IndependentServer
from scripts.production.followers import FOLLOW_SOURCE
from scripts.production.list_records import FieldChange, ItemChange, ItemState
from scripts.production.staff_rows_test_support import OTHER, RUNNER
from scripts.production.test_cutover_plan import BLOCKED, MOMENT
from scripts.production.test_step_events import START, WORKING
from scripts.review_links.browser_test_support import shared_firefox

CUTOVER_REPORT = """# List cutover

## Faults
- box has a different revision.
- L4 has no step.

## Time
- Drain | 1.250 s
- Backup | 2.000 s
- Change | Did not start
- Switch and restart | 3.000 s
- Read checks | 0.500 s
- Total stop so far | 9.000 s
"""


def failed_reviews(_copy: SealedCopy) -> list[str]:
    """Copy no file of the real owners."""
    return ["The marks are missing."]


def operation(name: str, title: str = "Read the page.") -> OperationResult:
    return OperationResult(name, {"task": {"title": title}}, [], {}, {})


def list_failures(folder: Path) -> list[str]:
    report = cast(ListReport, json.loads((folder / "report.json").read_text(encoding="utf-8")))
    return [row["detail"] for row in report["failures"]]


class FullRunTests(unittest.TestCase):
    def test_the_report_text_gives_the_times_and_faults(self) -> None:
        steps = {row["step"]: row for row in full_run.stop_steps(CUTOVER_REPORT, 60)}
        self.assertEqual(list(steps), [2, 3, 4, 5, 6, 7])
        self.assertEqual((steps[2]["limit_seconds"], steps[2]["measured_seconds"]), (60, 1.25))
        self.assertEqual((steps[6]["limit_seconds"], steps[6]["measured_seconds"]), (None, 3.5))
        self.assertIsNone(steps[4]["measured_seconds"])
        self.assertIsNone(steps[7]["measured_seconds"])
        self.assertEqual(full_run.cutover_faults(CUTOVER_REPORT), ["box has a different revision.", "L4 has no step."])
        self.assertEqual(full_run.cutover_faults("## Faults\nNone.\n\n## Programs\n"), [])

    def test_the_plan_gives_the_items_that_lose_blocked(self) -> None:
        blocked = replace(BLOCKED, next_step="Read the page.")
        before = {8: blocked, 17: replace(WORKING, number=17)}
        plan: list[PlanEntry] = [{"number": 8, "title": blocked.title, "reasons": ["LINK_MARK"]},
                                 {"number": 17, "title": WORKING.title, "reasons": ["FIRST_STEP"]}]
        self.assertEqual(full_run.lost_blocked(plan, before), [
            {"number": 8, "title": blocked.title, "after": [17], "next_step": "Read the page."}])

    def test_a_watched_item_gives_its_cause_in_plain_words(self) -> None:
        done = ItemChange(START, FieldChange("Updated", {"state": ItemState.DELIVERED}), "happy")
        started = ItemChange(MOMENT, "Scheduled run due 2026-12-23. Confirmed.", FOLLOW_SOURCE)
        item = replace(BLOCKED, state=ItemState.WORKING, marks=frozenset(), log=(started,))
        before = {8: item, 17: replace(WORKING, number=17, state=ItemState.DELIVERED, log=(done,))}
        plan: list[PlanEntry] = [{"number": 8, "title": item.title, "reasons": ["FIRST_STEP"]}]
        watched = full_run.watched_item(8, plan, before, before)
        self.assertEqual(watched["result"], "The List shows its first work step. It was Working before the move to the new "
                         + "work queue. It is Working after it.")
        self.assertEqual(watched["cause"], f"It waited for item 17, which is done since {shown_time(START, labeled=True)}. "
                         + f"The List started it at {shown_time(MOMENT, labeled=True)}.")
        open_link = {8: item, 17: replace(WORKING, number=17)}
        self.assertIn("It waits for item 17, which is Working.", full_run.watched_item(8, [], open_link, {})["cause"])
        self.assertEqual(full_run.watched_item(9, plan, before, before)["result"], "The copy does not hold this item.")

    def test_a_fault_that_stays_gives_its_title_and_time(self) -> None:
        items = {1: replace(WORKING, eta=MOMENT), 2: replace(WORKING, number=2)}
        self.assertEqual(full_run.staying_faults([1, 2, 3], items), [
            {"number": 1, "title": WORKING.title, "time": shown_time(MOMENT, labeled=True)},
            {"number": 2, "title": WORKING.title, "time": ""}, {"number": 3, "title": "", "time": ""}])

    def test_the_producer_of_an_item_gives_its_name(self) -> None:
        members = staff.StaffSnapshot((OTHER,))
        self.assertEqual(full_run.producer_name(replace(WORKING, producer=OTHER.id), members), OTHER.name)
        self.assertEqual(full_run.producer_name(replace(WORKING, producer=RUNNER.id), members), "")
        self.assertEqual(full_run.producer_name(None, members), "")

    def test_a_test_role_item_or_clock_is_found(self) -> None:
        clock = Path(self.enterContext(tempfile.TemporaryDirectory())) / "clock-offset"
        self.assertEqual(full_run.find_test_records([WORKING], ["happy"], clock), [])
        clock.touch()
        found = full_run.find_test_records([replace(WORKING, title=full_run.ITEM_TITLE)], ["happy", FIRST], clock)
        self.assertEqual(len(found), 3)
        filed = replace(WORKING, log=(ItemChange(START, "Added", PRODUCER),))
        found = full_run.find_test_records([filed], [], clock.with_name("absent"))
        self.assertEqual(found, ["The copy holds the test item 1."])

    def test_the_owner_move_checks_the_original_words(self) -> None:
        fixture = test_the_list.TheListTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        title = "Read the page"
        words = title + " - " + "Check the Description. " * 10 + "Finish."
        entry = owner_mapping.Entry("next-1", owner_mapping.Source.NEXT, fixture.root / "next.md", 1, words)
        mapping = owner_mapping.OwnerMapping(RUNNER.id, (owner_mapping.Reviewed(entry, owner_mapping.Keep()),),
                                             {entry.key: owner_mapping.NewProposal()}, (), ())
        report = fixture.root / "move.json"

        def tool(role: ScriptedRole, command: str, *arguments: str, program: Path) -> subprocess.CompletedProcess[str]:
            if command == "run":
                item = fixture.add(made_title, changes={"description": description, "producer": OTHER.id})
                _ = report.write_text(json.dumps({"entries": [{"entry": {"key": entry.key, "words": made_title},
                                                               "items": [item.number], "made": True}]}))
            return subprocess.CompletedProcess([str(program), command, *arguments], 0, stdout=role.row.name)

        with (patch.object(staff, "list_keeper_id", return_value=test_the_list.MORTY.id),
              patch.object(unit_queue_map, "moved", return_value=False), patch.object(owner_mapping, "load", return_value=mapping),
              patch.object(owner_transfer, "report_path", return_value=report), patch.object(ScriptedRole, "tool", tool),
              redirect_stdout(io.StringIO())):
            run = full_run.BoxRun("revision", (), ())
            for made_title, description, error in ((title, words, ""), ("Wrong title", words, "L2"),
                                                   (title, "Wrong Description", "L3")):
                with self.subTest(item=error):
                    if error:
                        with self.assertRaises(Failed) as failure:
                            _ = run.move(RUNNER)
                        self.assertIn(error, str(failure.exception))
                        self.assertIn("Wrong", str(failure.exception))
                        self.assertIn(title, str(failure.exception))
                    else:
                        self.assertEqual(run.move(RUNNER), 1)

    def test_the_box_gets_a_file_outside_the_home(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        copy = SealedCopy(folder / "copy")
        copy.folder.mkdir()
        (copy.folder / "outside-home").touch()
        document = folder / "next_items_pending.md"
        _ = document.write_text("- Read the page.", encoding="utf-8")
        full_run.copy_documents(copy, [document, folder / "absent.md"])
        self.assertEqual(copy.path(document).read_text(encoding="utf-8"), "- Read the page.")
        self.assertEqual((copy.folder / "outside-home").read_text(encoding="utf-8"), str(document))

    def test_the_picture_shows_the_queue_below_the_header(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        document = folder / "console/studio.html"
        document.parent.mkdir()
        markup = f"""<!doctype html>
<style>
html {{scroll-padding-top:60px}}
body {{margin:0; height:3500px}}
.page-top {{position:sticky; top:0; height:60px; background:white}}
</style>
<div class="page-top"><button data-studio-view-button="org-chart">Org</button>
<button data-org-person="{RUNNER.id}">Owner</button></div>
<div id="space" style="height:1200px"></div>
<section style="border-top:1px solid" data-org-owner="{RUNNER.id}"><div data-org-row>Work</div></section>"""

        class DocumentServer(IndependentServer):
            @override
            def page(self, path: str, remaining: float = 0) -> bytes:
                return (folder / path.lstrip("/")).read_bytes()

        server = DocumentServer()
        server.address = folder.as_uri()
        camera = full_run.Camera(server, deepcopy(EMPTY_FULL_RUN))
        self.addCleanup(camera.close)
        for case in ("queue", "border", "header", "empty", "fraction", "moves twice"):
            with self.subTest(case=case):
                browser = shared_firefox()
                screenshot = browser.screenshot
                page = Page(browser, server)
                html = markup
                if case == "empty":
                    html = markup.replace("data-org-row>Work", 'class="org-empty">Empty')
                if case == "fraction":
                    html = markup.replace("margin:0", "margin:0; padding-top:24.25px")
                _ = document.write_text(html, encoding="utf-8")
                shots: list[object] = []

                def capture(path: Path) -> None:
                    if case == "border" and not shots:
                        _ = page.script("""
                            const queue = document.querySelector('[data-org-owner]');
                            scrollBy(0, queue.getBoundingClientRect().top - innerHeight + 1);
                        """)
                    if case == "header" and not shots:
                        _ = page.script("""
                            document.body.prepend(document.querySelector('#space'));
                            scrollTo(0, 800);
                        """)
                    if case == "moves twice":
                        _ = page.script("document.body.style.paddingTop = '400px'; scrollTo(0, 0);")
                    screenshot(path)
                    shots.append(page.script("""
                        const header = document.querySelector('.page-top').getBoundingClientRect();
                        return [header.top, document.elementFromPoint(10, header.bottom + 10)?.textContent];
                    """))

                camera.page = page
                with patch.object(proof, "REPORT", folder), patch.object(browser, "screenshot", capture):
                    if case == "fraction":
                        camera.take(case, "Studio.", full_run.studio_view)
                    else:
                        camera.take(case, "The queue.", full_run.queue_view(RUNNER.id))
                picture = camera.data["pictures"][-1]
                if case == "moves twice":
                    self.assertIn("The picture failed:", picture["caption"])
                    self.assertEqual(len(shots), 2)
                    self.assertNotIn(folder / picture["file"], folder.glob("*.png"))
                elif case == "fraction":
                    self.assertEqual(picture["caption"], "Studio.")
                    self.assertEqual(shots[-1], [0, ""])
                else:
                    self.assertEqual(picture["caption"], "The queue.")
                    if case == "empty":
                        self.assertEqual(shots[-1], [0, "Empty"])
                    else:
                        self.assertEqual(shots[-1], [0, "Work"])

    def test_a_picture_gives_the_studio_page_the_wait_limit(self) -> None:
        limits: list[float] = []

        def read_page(_address: tuple[str, int], _path: str, remaining: float) -> bytes:
            limits.append(remaining)
            return b"page"

        data = deepcopy(EMPTY_FULL_RUN)
        camera = full_run.Camera(IndependentServer(), data)
        camera.page = Mock(spec=Page)
        with patch.object(cutover, "read_page", read_page), patch.object(manifest, "wait_seconds", return_value=77):
            camera.take("full-studio", "The Studio page.", lambda _page: nullcontext("body"))
        self.assertEqual(limits, [77])
        self.assertEqual(data["pictures"], [{"file": "full-studio.png", "caption": "The Studio page."}])

    def test_a_failed_second_copy_does_not_stop_the_other_parts(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        started: list[str] = []

        def parts(_copy: SealedCopy, _folder: Path, revision: str, owner_failures: Sequence[str],
                  stays: Sequence[int]) -> bool:
            started.extend((revision, *owner_failures, *map(str, stays)))
            return True

        with (patch.object(subprocess, "check_output", return_value="abc\n"),
              patch.object(full_run, "copy_owner_reviews", failed_reviews),
              patch.object(box, "same_start", side_effect=RuntimeError("Git failed.")),
              patch.object(full_run, "cutover_parts", parts)):
            self.assertEqual(full_run.full(SealedCopy(folder / "copy"), folder / "report", approved=None,
                                           cutover_only=False, stays=[7]), 1)
        self.assertEqual(started, ["abc", "The marks are missing.", "7"])
        self.assertEqual(list_failures(folder / "report"), ["The List operations did not end correctly: Git failed."])
        page = (folder / "report/report.html").read_text(encoding="utf-8")
        self.assertIn("Git failed.", page)
        self.assertNotIn("Some List operations have no result.", page)

    def test_a_failed_removal_of_the_second_copy_adds_to_the_complete_report(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        report = deepcopy(EMPTY_LIST_REPORT)
        report["count"] = 5

        @contextmanager
        def failed_removal(copy: SealedCopy) -> Generator[SealedCopy]:
            yield copy
            raise OSError("The folder is not empty.")

        def validate(_copy: SealedCopy, target: Path) -> int:
            _ = (target / "report.json").write_text(json.dumps(report), encoding="utf-8")
            return 0

        with patch.object(box, "same_start", failed_removal), patch.object(validation, "validate", validate):
            self.assertFalse(full_run.list_operations(SealedCopy(folder / "copy"), folder, None))
        self.assertEqual(list_failures(folder), ["The List operations did not end correctly: The folder is not empty."])
        saved = cast(ListReport, json.loads((folder / "report.json").read_text(encoding="utf-8")))
        self.assertEqual(saved["count"], 5)

    def test_an_absent_or_damaged_report_gives_a_new_report_with_the_error(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = folder / "report.json"
        damaged = "The file report.json of the List operations is damaged."
        self.assertFalse(full_run.add_list_failures(folder, []))
        self.assertEqual(list_failures(folder), ["The List operations ended before the first result."])
        for text in ('{"count": ', '{"count": 5}', "[]"):
            with self.subTest(text=text):
                _ = path.write_text(text, encoding="utf-8")
                self.assertFalse(full_run.add_list_failures(folder, ["Git failed."]))
                self.assertEqual(list_failures(folder), ["Git failed.", damaged])

    def compared_run(self, folder: Path, *options: str) -> tuple[int, str]:
        """Run the command `full` with two List operations. Give the exit code and the errors."""
        copy = SealedCopy(folder / "copy")

        @contextmanager
        def same_start(copy: SealedCopy) -> Generator[SealedCopy]:
            yield copy

        def validate(_copy: SealedCopy, target: Path) -> int:
            write_report(target, "abc", [operation("rules.1"), operation("rules.2")], expected=2)
            return 0

        errors = io.StringIO()
        with (patch.object(manifest, "read"), patch.object(cancellation, "exit_on_signal", nullcontext),
              patch.object(list_copy, "fresh_copy", return_value=nullcontext(copy)),
              patch.object(subprocess, "check_output", return_value="abc\n"),
              patch.object(full_run, "copy_owner_reviews", failed_reviews),
              patch.object(box, "same_start", same_start), patch.object(validation, "validate", validate),
              patch.object(full_run, "cutover_parts", return_value=True), redirect_stderr(errors)):
            code = list_copy.main(["full", "--report", str(folder), *options])
        return code, errors.getvalue()

    def test_a_run_without_a_compare_has_a_missing_result(self) -> None:
        approved = Path(self.enterContext(tempfile.TemporaryDirectory()))
        damaged = approved / "damaged"
        damaged.mkdir()
        _ = (damaged / "report.json").write_text('{"operations": ', encoding="utf-8")
        write_report(approved, "old", [operation("rules.1"), operation("rules.2")], expected=2)
        for name, options, error in (
                ("no approved report", [], False), ("damaged", ["--approved", str(damaged)], True),
                ("cutover only", ["--approved", str(approved), "--cutover-only"], False)):
            with self.subTest(name=name):
                folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
                code, errors = self.compared_run(folder, *options)
                self.assertEqual(code, 0)
                self.assertEqual("The run did not compare the List operations" in errors, error)
                page = (folder / "report.html").read_text(encoding="utf-8")
                self.assertIn("<li>The compare of the List operations with the approved report</li>", page)
                if "--cutover-only" not in options:
                    self.assertNotIn('"differences"', (folder / "report.json").read_text(encoding="utf-8"))

    def test_an_absent_approved_report_stops_the_command_at_the_start(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_report(folder, "old", [operation("rules.1")], expected=1)
        old = (folder / "report.json").read_text(encoding="utf-8")
        with self.assertRaises(FileNotFoundError):
            _ = self.compared_run(folder, "--approved", str(folder / "absent"))
        self.assertEqual((folder / "report.json").read_text(encoding="utf-8"), old)
        self.assertFalse((folder / "report.html").exists())

    def test_the_same_folder_gives_the_differences_from_the_old_report(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_report(folder, "old", [operation("rules.1", "Old title"), operation("rules.2")], expected=2)
        code, errors = self.compared_run(folder, "--approved", str(folder))
        self.assertEqual((code, errors), (1, ""))
        report = full_run.read_list_report(folder / "report.json") or EMPTY_LIST_REPORT
        self.assertEqual((report["revision"], report.get("differences")), ("abc", ["rules.1: records"]))
        self.assertIn("1 List operation is different from the approved report.",
                      (folder / "report.html").read_text(encoding="utf-8"))

    def test_the_check_of_the_changes_goes_to_the_page(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = folder / "changes.json"
        text = json.dumps({"time": "2026-12-24T01:40:00+00:00", "total": 7024, "total_before": 7024, "different": 0,
                           "permitted": 0, "after_move": 0, "classes": []})
        _ = path.write_text(text, encoding="utf-8")
        # The run removes the file of the report folder, so this passes only if the command reads the file first.
        self.assertEqual(self.compared_run(folder, "--changes", str(path)), (0, ""))
        self.assertEqual(path.read_text(encoding="utf-8"), text)
        self.assertIn("the shown state of 7024 changes", (folder / "report.html").read_text(encoding="utf-8"))
        with self.assertRaises(FileNotFoundError):
            _ = self.compared_run(folder, "--changes", str(folder / "absent"))
        self.assertTrue((folder / "report.html").exists())
        self.assertEqual(self.compared_run(folder), (0, ""))
        self.assertFalse(path.exists())
        self.assertIn("<li>The check of the state of each change.</li>", (folder / "report.html").read_text(encoding="utf-8"))

    def test_a_failure_before_the_copy_keeps_the_check_of_the_changes(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = folder / "changes.json"
        _ = path.write_text("The result", encoding="utf-8")
        with (patch.object(manifest, "read"), patch.object(cancellation, "exit_on_signal", nullcontext),
              patch.object(list_copy, "fresh_copy", side_effect=RuntimeError("The disk is full.")),
              self.assertRaisesRegex(RuntimeError, "The disk is full.")):
            _ = list_copy.main(["full", "--report", str(folder), "--changes", str(path)])
        self.assertEqual(path.read_text(encoding="utf-8"), "The result")

    def test_a_compare_saves_the_differences(self) -> None:
        same = [operation("rules.1"), operation("rules.2")]
        changed = [operation("rules.1", "Old title"), operation("rules.3")]
        for name, results, differences in (
                ("equal", same, []), ("different", changed, ["rules.1: records", "rules.3: removed", "rules.2: added"])):
            with self.subTest(name=name):
                approved = Path(self.enterContext(tempfile.TemporaryDirectory()))
                write_report(approved, "old", results, expected=2)
                folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
                code, errors = self.compared_run(folder, "--approved", str(approved))
                self.assertEqual((code, errors), (int(bool(differences)), ""))
                report = full_run.read_list_report(folder / "report.json") or EMPTY_LIST_REPORT
                self.assertEqual(report.get("differences"), differences)
                page = (folder / "report.html").read_text(encoding="utf-8")
                self.assertNotIn("The compare of the List operations", page)
                self.assertEqual("3 List operations are different from the approved report." in page, bool(differences))
                self.assertEqual(compare(folder, folder), 0)

    def test_the_notes_of_a_compare_are_not_differences(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_report(folder, "abc", [operation("rules.1")], expected=1)
        approved = (folder / "report.json").read_text(encoding="utf-8")
        with redirect_stdout(io.StringIO()) as output:
            self.assertTrue(full_run.compare_operations(approved, folder))
        self.assertIn("Late notices: no such producer.\n", output.getvalue())
        report = full_run.read_list_report(folder / "report.json") or EMPTY_LIST_REPORT
        self.assertEqual(report.get("differences"), [])

    def test_a_time_limit_keeps_the_files_and_the_page(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        copy = SealedCopy(folder / "copy")
        (copy.work / REPORT.name).mkdir(parents=True)
        _ = (copy.work / REPORT.name / "full.json").write_text(json.dumps(EMPTY_FULL_RUN), encoding="utf-8")
        (copy.work / OUTBOX.name).touch()
        with (patch.object(subprocess, "check_output", return_value="abc\n"),
              patch.object(full_run, "copy_owner_reviews", failed_reviews),
              patch.object(SealedCopy, "command", return_value=["box"]),
              patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("box", 1))):
            self.assertEqual(full_run.full(copy, folder / "report", approved=None, cutover_only=True, stays=[]), 1)
        for name in ("full.json", OUTBOX.name, "report.html"):
            self.assertTrue((folder / "report" / name).is_file(), name)

    def test_a_bad_end_of_the_box_after_the_last_part_is_one_failure(self) -> None:
        words = "All parts passed, but the program that ran them did not end correctly."
        ended: subprocess.CompletedProcess[bytes] = subprocess.CompletedProcess(["box"], 1)
        late = subprocess.TimeoutExpired("box", 1)
        for name, end, moment, failures, expected in (
                ("code", ended, MOMENT.isoformat(), [], [words]),
                ("time limit", late, MOMENT.isoformat(), [], [words]),
                ("failed part", ended, MOMENT.isoformat(), ["The scan failed."], ["The scan failed."]),
                ("early end", ended, "", [], [])):
            with self.subTest(name=name):
                folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
                copy = SealedCopy(folder / "copy")
                data = deepcopy(EMPTY_FULL_RUN)
                data["ended"] = moment
                for part in data["parts"]:
                    part["state"] = "passed"
                if failures:
                    data["parts"][0].update(state="failed", failures=failures)
                (copy.work / REPORT.name).mkdir(parents=True)
                _ = (copy.work / REPORT.name / "full.json").write_text(json.dumps(data), encoding="utf-8")
                (copy.work / OUTBOX.name).touch()
                with (patch.object(subprocess, "check_output", return_value="abc\n"),
                      patch.object(full_run, "copy_owner_reviews", failed_reviews),
                      patch.object(SealedCopy, "command", return_value=["box"]),
                      patch.object(subprocess, "run", side_effect=[end])):
                    self.assertEqual(full_run.full(copy, folder / "report", approved=None, cutover_only=True, stays=[]), 1)
                saved = cast(FullRun, json.loads((folder / "report/full.json").read_text(encoding="utf-8")))
                self.assertEqual([row for part in saved["parts"] for row in part["failures"]], expected)
                page = (folder / "report/report.html").read_text(encoding="utf-8")
                self.assertEqual(words in page, expected == [words])


if __name__ == "__main__":
    _ = unittest.main()
