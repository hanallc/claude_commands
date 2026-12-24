#!/usr/bin/env python3
"""Tests for candidates.py: the nightly review's open candidates and the ledger lines a report adds."""
from __future__ import annotations

from scripts.production import list_records
from scripts.lint.memory_test_support import write_config_fixture

import contextlib
import io
import os
import socket
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import cast, final, override
from unittest import mock
from zoneinfo import ZoneInfo

from scripts.console_text.test_support import accepting_console_text
from scripts.notify import review
from scripts.nightly_review import candidates
from scripts.nightly_review.candidates import Candidate, TimeGain, TokenGain, Unmeasured
from scripts.production import staff, the_list
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id, isolated_staff_file

# Importable once candidates has put scripts/lib on the path.
from scripts.lib import file_lock, urgency
from scripts.lib.atomic_file import write_text_atomic
from scripts.review_links import efficiency_reviews
from scripts.lib import conf


def setUpModule() -> None:
    """The times these tests expect are Eastern; the user's zone setting must not change them."""
    unittest.enterModuleContext(mock.patch.dict(os.environ, {"USER_ZONE": "America/New_York"}))


LEDGER: str = """\
- 2026-09-28 config: Put cargo on the job PATH — accepted, applied; from Also found: merge two hooks — accepted 2026-10-01
- 2026-10-01 config: Say the handoff instruction once — proposed
- 2026-10-05 rust/nateroids: Build CI tests without debug info [gain/week: 2.5 h red CI] — deferred
- 2026-10-11 config, also found: Duplicate CLAUDE.md in worktrees [gain/week: 0.4% of tokens] — proposed
- 2026-10-12 config: Turn off the Artifact tool: 10.5k tokens, never called [gain/week: 3.1% of tokens] — proposed
- 2026-10-12 rust/hana: Run the GPU tests 8 at a time [gain/week: 38 min waiting] — proposed
- 2026-10-12 rust/hana, noted: The reload tests share one port — declined
- 2026-09-29-evening config: Allow read-only Bash [gain/week: about a third of calls] — proposed
"""

REPORT: str = """\
# Run the GPU tests 8 at a time
**Target:** rust/hana
**Innovation:** Raise the test thread count.
**Measurable improvement:** suite time: 412 s → 180 s, measured by `cargo nextest run`
**Gain per week:** 38 min waiting.
**Evidence:** 14 days of runs.
**Cost:** one config line.
**Also found:**
- **The reload tests share one port.** Two of them fail when run together [gain/week: 12 min red CI]
- **Stale style rule.** `use-kana.md` names a crate that is gone.
  Its detail runs on, indented.
3. A plain item: it has no bold lead.

Denied tonight:
- A `sed` read was blocked by a deny rule.
**Noted:**
- **Target choice was close.** hana scored 0.60.
"""


@final
class CandidatesTests(unittest.TestCase):
    root: Path = Path()
    note: Path = Path()
    keeper: staff.StaffId = staff.StaffId("")

    @override
    def setUp(self) -> None:
        self.enterContext(accepting_console_text())
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        _ = fixture_member("showrunner", name="review")
        self.keeper = fixture_member("producer", name="morty").id
        _ = self.enterContext(mock.patch.object(staff, "caller_identity", return_value=""))
        configuration = self.root / "config"
        configuration.mkdir()
        _ = write_config_fixture(configuration / "nightly_review.conf",
                                 "title_characters=90\nstate_folder=nightly-review\n")
        _ = write_config_fixture(configuration / "console.conf", f"page.list.owner={self.keeper}\n")
        _ = write_config_fixture(configuration / "the_list.conf")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(configuration)})))
        self.note = self.root / "nightly improvement list.md"
        with contextlib.ExitStack() as environment:
            _ = cast(object, environment.enter_context(mock.patch.dict(
                os.environ, {"NIGHTLY_REVIEW_NOTE": str(self.note), "NEXT_STATE_DIR": str(self.root / "next")})))
            self.addCleanup(environment.pop_all().close)
        patch = mock.patch.object(candidates, "state_root", return_value=self.root)
        _ = patch.start()
        self.addCleanup(patch.stop)

    def run_main(self, arguments: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = candidates.main(arguments)
        return code, out.getvalue(), err.getvalue()

    def test_record_refuses_a_draft_before_writing_any_candidate(self) -> None:
        report = self.root / "2026-10-12" / "report.md"
        report.parent.mkdir()
        revision = "# Check the display sooner\n**Target:** Display\n**Also found:**\n"
        _ = report.write_text(revision + "- **Read /tmp/proof.txt.**\n")
        code, _, errors = self.run_main(["record", str(report)])
        self.assertEqual(code, 1)
        self.assertIn("Revise the efficiency candidate draft. omit-file-path: /tmp/proof.txt", errors)
        ledger = self.root / "ledger.md"
        self.assertFalse(ledger.exists())
        self.assertFalse(self.note.exists())

        _ = report.write_text(revision + "- **Keep the display visible.**\n")
        code, _, errors = self.run_main(["record", str(report)])
        self.assertEqual(code, 0, errors)
        self.assertIn("Check the display sooner", ledger.read_text())
        self.assertIn("Keep the display visible", ledger.read_text())

    def test_record_saves_an_edited_candidate_after_one_model_refusal(self) -> None:
        report = self.root / "2026-10-12" / "report.md"
        report.parent.mkdir()
        ledger = self.root / "ledger.md"
        _ = report.write_text("# Check sooner\n**Target:** Display\n")
        with mock.patch.object(review, "review_question",
                               return_value=review.QuestionReviewFailed("", ("Name the check.",))) as reader:
            code, _, errors = self.run_main(["record", str(report)])
            self.assertEqual(code, 1)
            self.assertIn("Name the check.", errors)
            self.assertFalse(ledger.exists())
            _ = report.write_text("# Check the display sooner\n**Target:** Display\n")
            code, _, errors = self.run_main(["record", str(report)])
            self.assertEqual(code, 0, errors)
            reader.assert_called_once()
        self.assertIn("Check the display sooner", ledger.read_text())

    def test_record_gives_the_fixed_rules_and_the_review_in_one_refusal(self) -> None:
        report = self.root / "2026-10-12" / "report.md"
        report.parent.mkdir()
        _ = report.write_text("# Check /tmp/proof.txt sooner\n**Target:** Display\n")
        with mock.patch.object(review, "review_question",
                               return_value=review.QuestionReviewFailed("", ("Name the check.",))) as reader:
            code, _, errors = self.run_main(["record", str(report)])
            self.assertEqual(code, 1)
            self.assertIn("omit-file-path: /tmp/proof.txt", errors)
            self.assertIn("Name the check.", errors)
            _ = report.write_text("# Check the display sooner\n**Target:** Display\n")
            code, _, errors = self.run_main(["record", str(report)])
            self.assertEqual(code, 0, errors)
            reader.assert_called_once()

    def test_record_repairs_an_interrupted_last_heading_before_queueing_it(self) -> None:
        report = self.root / "2026-10-12/report.md"
        report.parent.mkdir()
        _ = report.write_text(REPORT)
        ledger = self.root / "ledger.md"
        expected = self.run_main(["record", str(report)])
        self.assertEqual(expected[0], 0, expected[2])
        expected_ledger = ledger.read_bytes()
        first = expected[1].splitlines()[0]
        for tail in (first.split(" — ")[0], first.removesuffix("posed")):
            with self.subTest(tail=tail):
                _ = ledger.write_text(tail)
                with mock.patch("scripts.lib.atomic_file.os.replace", side_effect=OSError("publish stopped")):
                    stopped = self.run_main(["record", str(report)])
                self.assertEqual(stopped[0], 1)
                retried = self.run_main(["record", str(report)])
                self.assertEqual(retried, expected)
                self.assertEqual(ledger.read_bytes(), expected_ledger)
                self.assertEqual(len(candidates.ordered(ledger.read_text().splitlines())), 5)

    def test_a_gain_reads_as_time_tokens_or_unmeasured(self) -> None:
        self.assertEqual(candidates.read_gain("38 min waiting"), TimeGain(38.0))
        self.assertEqual(candidates.read_gain("2.5 h red CI"), TimeGain(150.0))
        self.assertEqual(candidates.read_gain("1,200 minutes of failed runs"), TimeGain(1200.0))
        self.assertEqual(candidates.read_gain("3.1% of tokens"), TokenGain(3.1))
        for text in ("", "about a third of calls", "40 hits a day"):
            self.assertEqual(candidates.read_gain(text), Unmeasured())

    def test_record_keeps_every_outcome_written_by_next(self) -> None:
        report = self.root / "2026-10-12/report.md"
        report.parent.mkdir()
        _ = report.write_text("# Finished candidate\n**Target:** config\n**Gain per week:** 12 min waiting\n")
        ledger = self.root / "ledger.md"
        for outcome in ("proposed", "deferred", "accepted 2026-10-13, applied (config abc123)",
                        "declined", "done 2026-10-13", "relayed 2026-10-13"):
            with self.subTest(outcome=outcome):
                decided = f"- 2026-10-12 config: Finished candidate [gain/week: 12 min waiting] — {outcome}\n"
                _ = ledger.write_text(decided)
                self.assertEqual(self.run_main(["record", str(report)]), (0, "nothing new to record\n", ""))
                self.assertEqual(ledger.read_text(), decided)
                if outcome.startswith(("done ", "relayed ")):
                    self.assertEqual(self.run_main([]), (0, "no open candidates\n", ""))

    def test_record_finishes_partial_records_with_outcome_words_in_the_title(self) -> None:
        report = self.root / "2026-10-12/report.md"
        report.parent.mkdir()
        ledger = self.root / "ledger.md"
        for title in ("Mark — done before publishing", "Notice — relayed to another session"):
            for gain in ("", "**Gain per week:** 12 min waiting\n"):
                with self.subTest(title=title, gain=gain):
                    _ = report.write_text(f"# {title}\n**Target:** config\n{gain}")
                    ledger.unlink(missing_ok=True)
                    expected = self.run_main(["record", str(report)])
                    self.assertEqual(expected[0], 0, expected[2])
                    expected_ledger = ledger.read_bytes()
                    for tail in (expected[1].rsplit(" — ", 1)[0], expected[1].rstrip().removesuffix("posed")):
                        with self.subTest(tail=tail):
                            _ = ledger.write_text(tail)
                            self.assertEqual(self.run_main(["record", str(report)]), expected)
                            self.assertEqual(ledger.read_bytes(), expected_ledger)
                            self.assertEqual([item.title for item in candidates.ordered(ledger.read_text().splitlines())], [title])

    def test_record_retries_output_when_printing_stops_before_publication(self) -> None:
        report = self.root / "2026-10-12/report.md"
        report.parent.mkdir()
        _ = report.write_text(REPORT)
        ledger = self.root / "ledger.md"
        expected = self.run_main(["record", str(report)])
        self.assertEqual(expected[0], 0, expected[2])
        expected_ledger = ledger.read_bytes()
        ledger.unlink()

        with mock.patch("builtins.print", side_effect=RuntimeError("output stopped")):
            with self.assertRaisesRegex(RuntimeError, "output stopped"):
                _ = self.run_main(["record", str(report)])

        self.assertFalse(ledger.exists())
        self.assertEqual(self.run_main(["record", str(report)]), expected)
        self.assertEqual(ledger.read_bytes(), expected_ledger)

    def test_only_lines_that_end_proposed_or_deferred_are_open(self) -> None:
        found = candidates.ranked(LEDGER.splitlines())
        self.assertEqual(len(found), 6)
        self.assertNotIn("Put cargo on the job PATH", [each.title for each in found])
        self.assertNotIn("The reload tests share one port", [each.title for each in found])

    def test_time_ranks_before_tokens_and_unmeasured_comes_last_oldest_night_first(self) -> None:
        self.assertEqual([each.title for each in candidates.ranked(LEDGER.splitlines())], [
            "Build CI tests without debug info",
            "Run the GPU tests 8 at a time",
            "Turn off the Artifact tool: 10.5k tokens, never called",
            "Duplicate CLAUDE.md in worktrees",
            "Allow read-only Bash",
            "Say the handoff instruction once",
        ])

    def test_next_shows_one_candidate_until_its_outcome_and_a_moved_one_goes_last(self) -> None:
        _ = (self.root / "ledger.md").write_text(LEDGER, encoding="utf-8")
        first = "- 2026-10-05 rust/nateroids: Build CI tests without debug info [gain/week: 2.5 h red CI] — deferred"
        self.assertEqual(self.run_main(["next"]), (0, first + "\n", ""))
        urgency.move_to_end(candidates.QUEUE, "- 2026-10-05 rust/nateroids: Build CI tests without debug info",
                                       datetime(2026, 10, 22, 10, 0))
        second = "- 2026-10-12 rust/hana: Run the GPU tests 8 at a time [gain/week: 38 min waiting] — proposed"
        self.assertEqual(self.run_main(["next"]), (0, second + "\n", ""))
        titles = [each.title for each in candidates.ordered(LEDGER.splitlines())]
        self.assertEqual((titles[0], titles[-1]), ("Run the GPU tests 8 at a time", "Build CI tests without debug info"))
        code, out, _ = self.run_main([])
        self.assertEqual((code, out.splitlines()[2].split(" | ")[0]), (0, "| recommended"))

    def test_outcome_writes_each_state_on_its_own_line_and_a_rerun_changes_nothing(self) -> None:
        self.enterContext(mock.patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.root / "list-state")}))
        ledger = self.root / "ledger.md"
        head = "- 2026-10-12 rust/hana: Run the GPU tests 8 at a time [gain/week: 38 min waiting] [by: unit-1]"
        other = "- 2026-10-05 config: Other [gain/week: 2 min waiting] — proposed"
        moment = datetime(2026, 10, 13, 9, 0, tzinfo=ZoneInfo("America/New_York"))
        cases: tuple[tuple[str, list[str], str], ...] = (("accepted", ["--applied", "claude abc123"], "accepted 2026-10-13, applied (claude abc123)"),
                 ("declined", [], "declined"), ("deferred", ["--waiting-why", "The owner must finish the earlier check."], "deferred"),
                 ("done", [], "done 2026-10-13"), ("relayed", [], "relayed 2026-10-13"))
        with mock.patch.object(candidates, "now", return_value=moment):
            for state, options, words in cases:
                with self.subTest(state=state):
                    _ = ledger.write_text(f"{other}\n{head} — proposed\n")
                    code, out, err = self.run_main(["outcome", "sdlc/E2", state, *options])
                    self.assertEqual((code, err), (0, ""))
                    self.assertEqual(ledger.read_text(), f"{other}\n{head} — {words}\n")
                    self.assertEqual(out, f"{head} — {words}\n")
                    self.assertEqual(self.run_main(["outcome", "E2", state, *options]),
                                     (0, f"unchanged: {head} — {words}\n", ""))
            self.assertIn("Other", self.note.read_text())
            self.note.unlink()
            elsewhere = self.root / "elsewhere.md"
            _ = elsewhere.write_text(f"{head} — proposed\n")
            self.assertEqual(self.run_main(["outcome", "E1", "declined", "--ledger", str(elsewhere)])[0], 0)
            self.assertEqual((elsewhere.read_text(), self.note.exists()), (f"{head} — declined\n", False))
            _ = ledger.write_text(f"{other}\n{head} — declined\n")
            code, _, err = self.run_main(["outcome", "E2", "done"])
            self.assertEqual((code, err), (1, f"candidates: This candidate is no longer open: {head} — declined\n"))
            self.assertEqual(ledger.read_text(), f"{other}\n{head} — declined\n")
            for arguments in (["outcome", "E2", "accepted"], ["outcome", "E2", "declined", "--applied", "x"],
                              ["outcome", "P2", "declined"], ["outcome", "E0", "declined"], ["outcome", "E2", "kept"]):
                with self.subTest(arguments=arguments):
                    self.assertEqual(self.run_main(arguments)[0], 2)

        with self.subTest(state="declined", operation="ledger only"):
            keeper = fixture_member("producer", name="morty")
            _ = write_config_fixture(self.root / "config/console.conf", f"page.list.owner={keeper.id}\n")
            _ = ledger.write_text(f"{head} — proposed\n")
            title = "Run the GPU tests 8 at a time"
            report = list_records.ListReport(list_records.ReportKind.EFFICIENCY, f"efficiency/{ledger}/0", title)
            destination = the_list.file_report(keeper.id, report, title, owner=keeper.id, producer=keeper.id,
                                               unit="", source="efficiency ledger")
            identity = f"L{destination.number}"
            before = list_records.load(keeper.id, identity)
            self.assertIs(before.state, list_records.ItemState.NEW)
            declined = f"{head} — declined"
            self.assertEqual(candidates.record_ledger_outcome("E1", "declined", "", ledger), (True, declined))
            self.assertEqual(ledger.read_text(), declined + "\n")
            self.assertEqual(list_records.load(keeper.id, identity), before)
            self.assertEqual(self.run_main(["outcome", "E1", "declined"]), (0, f"unchanged: {declined}\n", ""))
            after = list_records.load(keeper.id, identity)
            self.assertEqual((after.state, after.closing_words),
                             (list_records.ItemState.CLOSED, "The efficiency ledger records: declined."))

    def test_outcome_refuses_a_damaged_list_report_before_writing_the_ledger(self) -> None:
        self.enterContext(mock.patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.root / "list-state")}))
        ledger = self.root / "ledger.md"
        proposal = "- 2026-10-12 rust/hana: Run the GPU tests 8 at a time — proposed\n"
        _ = ledger.write_text(proposal)
        title = "Run the GPU tests 8 at a time"
        report = list_records.ListReport(list_records.ReportKind.EFFICIENCY, f"efficiency/{ledger}/0", title)
        destination = the_list.file_report(self.keeper, report, title, owner=self.keeper, producer=self.keeper,
                                           unit="", source="efficiency ledger")
        identity = f"L{destination.number}"
        path = list_records.folder(self.keeper) / f"{identity}.md"
        original = path.read_bytes()
        damaged = original.replace(b'state: "New"', b'state: "invalid"')
        self.assertNotEqual(original, damaged)
        _ = path.write_bytes(damaged)

        status, output, error = self.run_main(["outcome", "E1", "declined"])

        self.assertEqual(ledger.read_text(), proposal)
        self.assertEqual(path.read_bytes(), damaged)
        self.assertFalse(self.note.exists())
        self.assertEqual((status, output), (1, ""))
        self.assertIn(identity, error)
        _ = path.write_bytes(original)
        self.assertEqual(self.run_main(["outcome", "E1", "declined"])[0], 0)
        self.assertIs(list_records.load(self.keeper, identity).state, list_records.ItemState.CLOSED)

    def test_cli_ledger_writes_exclude_a_review_writer_from_the_read_through_the_write(self) -> None:
        ledger = self.root / "ledger.md"
        report = self.root / "2026-10-12/report.md"
        report.parent.mkdir()
        _ = report.write_text(REPORT)
        _ = ledger.write_text(LEDGER)
        lock = efficiency_reviews.path(ledger).with_suffix(".lock")
        read = candidates.read_lines
        collisions: list[str] = []

        def contend(step: str) -> None:
            with file_lock.exclusive(lock, wait=False) as result:
                if result == file_lock.LockResult.BUSY:
                    collisions.append(step)

        def read_ledger(path: Path) -> list[str]:
            if path == ledger:
                contend("read")
            return read(path)

        def write_ledger(path: Path, content: str) -> None:
            if path == ledger:
                contend("write")
            write_text_atomic(path, content)

        for args in (["record", str(report)], ["outcome", "E2", "done"]):
            with self.subTest(command=args[0]), mock.patch.multiple(
                    candidates, read_lines=read_ledger, write_text_atomic=write_ledger):
                collisions.clear()
                code, _, error = self.run_main(args)
                self.assertEqual((code, error), (0, ""))
                self.assertEqual(collisions[:2], ["read", "write"])

    def test_a_line_gives_its_night_area_gain_and_state(self) -> None:
        self.assertEqual(
            candidates.open_candidate("- 2026-10-11 config, also found: Duplicate CLAUDE.md [gain/week: 0.4% of tokens] — proposed"),
            Candidate("2026-10-11", "config", "also found", "Duplicate CLAUDE.md", "0.4% of tokens", "proposed"),
        )
        evening = candidates.open_candidate("- 2026-09-29-evening rust/hana: One feature set — deferred")
        self.assertEqual(evening, Candidate("2026-09-29-evening", "rust/hana", "", "One feature set", "", "deferred"))
        self.assertIsNone(candidates.open_candidate("One line per night."))
        source = "4b2b7c73-5bed-4df0-a688-f72da64b598c"
        for gain in ("", "38 min waiting"):
            for by in ("", source):
                with self.subTest(gain=gain, by=by):
                    gain_tag = f" [gain/week: {gain}]" if gain else ""
                    source_tag = f" [by: {by}]" if by else ""
                    line = f"- 2026-10-12 rust/hana: Faster tests{gain_tag}{source_tag} — proposed"
                    candidate = Candidate("2026-10-12", "rust/hana", "", "Faster tests", gain, "proposed", by=by)
                    self.assertEqual(candidate.line, line)
                    self.assertEqual(candidates.open_candidate(line), candidate)

    def test_the_table_marks_the_first_measured_row_recommended(self) -> None:
        _ = (self.root / "ledger.md").write_text(LEDGER, encoding="utf-8")
        code, out, err = self.run_main([])
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertEqual(lines[0], "| Pick | Night | Area | Candidate | Gain per week | State |")
        self.assertEqual(lines[2], "| recommended | 2026-10-05 | rust/nateroids | Build CI tests without debug info | 2.5 h red CI | deferred |")
        self.assertEqual(lines[5], "|  | 2026-10-11 | config, also found | Duplicate CLAUDE.md in worktrees | 0.4% of tokens | proposed |")
        self.assertEqual(sum("recommended" in line for line in lines), 1)

    def test_no_row_is_marked_when_nothing_is_measured(self) -> None:
        _ = (self.root / "ledger.md").write_text("- 2026-10-01 config: Say it once — proposed\n", encoding="utf-8")
        _, out, _ = self.run_main([])
        self.assertEqual(out.splitlines()[2], "|  | 2026-10-01 | config | Say it once |  | proposed |")

    def test_no_ledger_or_nothing_open_says_so(self) -> None:
        self.assertEqual(self.run_main([]), (0, "no open candidates\n", ""))

    def test_printing_writes_the_table_with_read_time_and_host(self) -> None:
        _ = (self.root / "ledger.md").write_text(LEDGER, encoding="utf-8")
        moment = datetime(2026, 10, 12, 19, 30, 45, tzinfo=ZoneInfo("America/New_York"))
        with (
            mock.patch.object(candidates, "now", return_value=moment),
            mock.patch.object(socket, "gethostname", return_value="natedev.example.org"),
        ):
            code, out, err = self.run_main([])

        self.assertEqual((code, err), (0, ""))
        read_line = (
            "Read 2026-10-12 19:30 EDT from the nightly review's ledger on natedev. "
            "The nightly review rewrites this note; edits made here are lost."
        )
        text = self.note.read_text(encoding="utf-8")
        self.assertEqual(text, f"{read_line}\n\n{out}")
        self.assertEqual(text.split("\n\n", 1)[1], out)
        self.assertEqual(self.note.stat().st_mode & 0o777, 0o644)
        self.assertEqual(list(self.root.glob(".*")), [])

    def test_january_read_time_uses_est(self) -> None:
        _ = (self.root / "ledger.md").write_text(LEDGER, encoding="utf-8")
        moment = datetime(2026, 1, 12, 19, 30, tzinfo=ZoneInfo("America/New_York"))
        with (
            mock.patch.object(candidates, "now", return_value=moment),
            mock.patch.object(socket, "gethostname", return_value="macbook"),
        ):
            code, out, err = self.run_main([])

        self.assertEqual((code, err), (0, ""))
        self.assertEqual(
            self.note.read_text(encoding="utf-8"),
            "Read 2026-01-12 19:30 EST from the nightly review's ledger on macbook. "
            + "The nightly review rewrites this note; edits made here are lost.\n\n" + out,
        )

    def test_ledger_with_no_open_candidates_writes_the_empty_list(self) -> None:
        _ = (self.root / "ledger.md").write_text(
            "- 2026-10-12 config: Earlier — accepted 2026-10-13\n", encoding="utf-8"
        )
        moment = datetime(2026, 10, 12, 19, 30, tzinfo=ZoneInfo("America/New_York"))
        with (
            mock.patch.object(candidates, "now", return_value=moment),
            mock.patch.object(socket, "gethostname", return_value="natedev"),
        ):
            self.assertEqual(self.run_main([]), (0, "no open candidates\n", ""))

        self.assertEqual(
            self.note.read_text(encoding="utf-8"),
            "Read 2026-10-12 19:30 EDT from the nightly review's ledger on natedev. "
            + "The nightly review rewrites this note; edits made here are lost.\n\n"
            + "no open candidates\n",
        )

    def test_record_writes_current_ledger_and_rewrites_when_nothing_is_new(self) -> None:
        night = self.root / "2026-10-12"
        night.mkdir()
        report = night / "rust.md"
        _ = report.write_text(REPORT, encoding="utf-8")
        ledger = self.root / "ledger.md"
        _ = ledger.write_text("- 2026-10-11 config: Earlier — proposed\n", encoding="utf-8")
        moment = datetime(2026, 10, 12, 19, 30, tzinfo=ZoneInfo("America/New_York"))
        with (
            mock.patch.object(candidates, "now", return_value=moment),
            mock.patch.object(socket, "gethostname", return_value="natedev"),
        ):
            code, out, err = self.run_main(["record", str(report)])
            self.assertEqual((code, err), (0, ""))
            self.assertIn("8 at a time", out)
            body = candidates.table(candidates.ranked(ledger.read_text(encoding="utf-8").splitlines()))
            expected = (
                "Read 2026-10-12 19:30 EDT from the nightly review's ledger on natedev. "
                + "The nightly review rewrites this note; edits made here are lost.\n\n"
                + body + "\n"
            )
            self.assertEqual(self.note.read_text(encoding="utf-8"), expected)
            _ = self.note.write_text("old copy\n", encoding="utf-8")
            self.assertEqual(self.run_main(["record", str(report)]), (0, "nothing new to record\n", ""))
            self.assertEqual(self.note.read_text(encoding="utf-8"), expected)

    def test_record_with_no_new_or_open_candidates_writes_the_empty_list(self) -> None:
        night = self.root / "2026-10-12"
        night.mkdir()
        report = night / "config.md"
        _ = report.write_text("# Earlier\n**Target:** config\n", encoding="utf-8")
        _ = (self.root / "ledger.md").write_text(
            "- 2026-10-12 config: Earlier — accepted 2026-10-13\n", encoding="utf-8"
        )

        self.assertEqual(self.run_main(["record", str(report)]), (0, "nothing new to record\n", ""))
        self.assertEqual(self.note.read_text(encoding="utf-8").split("\n\n", 1)[1], "no open candidates\n")

    def test_missing_note_folder_is_not_created(self) -> None:
        _ = (self.root / "ledger.md").write_text(LEDGER, encoding="utf-8")
        note = self.root / "missing" / "nightly.md"
        with mock.patch.dict(os.environ, {"NIGHTLY_REVIEW_NOTE": str(note)}):
            code, out, err = self.run_main([])

        self.assertEqual((code, err), (0, ""))
        self.assertTrue(out.startswith("| Pick |"))
        self.assertFalse(note.parent.exists())

    def test_missing_ledger_keeps_an_existing_note(self) -> None:
        _ = self.note.write_text("table from another machine\n", encoding="utf-8")

        self.assertEqual(self.run_main([]), (0, "no open candidates\n", ""))
        self.assertEqual(self.note.read_text(encoding="utf-8"), "table from another machine\n")

    def test_note_path_reads_current_environment_and_expands_home(self) -> None:
        _ = (self.root / "ledger.md").write_text(LEDGER, encoding="utf-8")
        alternate = self.root / "alternate.md"
        with (
            mock.patch.dict(os.environ, {"NIGHTLY_REVIEW_NOTE": "~/alternate.md"}),
            mock.patch.object(conf, "directory", return_value=self.root / "config"),
            mock.patch.object(Path, "expanduser", autospec=True, return_value=alternate) as expand_home,
        ):
            code, out, err = self.run_main([])

        self.assertEqual((code, err), (0, ""))
        expand_home.assert_called_once_with(Path("~/alternate.md"))
        self.assertEqual(alternate.read_text(encoding="utf-8").split("\n\n", 1)[1], out)
        self.assertFalse(self.note.exists())

    def test_empty_or_unset_note_path_uses_the_default_under_a_temporary_home(self) -> None:
        _ = (self.root / "ledger.md").write_text(LEDGER, encoding="utf-8")
        _ = write_config_fixture(self.root / "config/nightly_review.conf",
            "note_path=~/rust/hanadocs/nightly improvement list.md\n")
        default = self.root / "rust" / "hanadocs" / "nightly improvement list.md"
        default.parent.mkdir(parents=True)
        for value in ("", None):
            with (self.subTest(value=value),
                  mock.patch.dict(os.environ, {"HOME": str(self.root)}),
                  mock.patch.object(Path, "home", return_value=self.root)):
                if value is None:
                    del os.environ["NIGHTLY_REVIEW_NOTE"]
                else:
                    os.environ["NIGHTLY_REVIEW_NOTE"] = value
                code, out, err = self.run_main([])
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(default.read_text(encoding="utf-8").split("\n\n", 1)[1], out)
                default.unlink()
        self.assertFalse(self.note.exists())

    def test_record_creates_ledger_and_note_when_neither_exists(self) -> None:
        night = self.root / "2026-10-12"
        night.mkdir()
        report = night / "config.md"
        _ = report.write_text("# New item\n**Target:** config\n", encoding="utf-8")

        self.assertEqual(
            self.run_main(["record", str(report)]),
            (0, "- 2026-10-12 config: New item — proposed\n", ""),
        )
        body = self.note.read_text(encoding="utf-8").split("\n\n", 1)[1]
        self.assertEqual(
            body,
            "| Pick | Night | Area | Candidate | Gain per week | State |\n"
            + "| --- | --- | --- | --- | --- | --- |\n"
            + "|  | 2026-10-12 | config | New item |  | proposed |\n",
        )

    def test_record_skips_missing_note_folder_after_updating_ledger(self) -> None:
        night = self.root / "2026-10-12"
        night.mkdir()
        report = night / "config.md"
        _ = report.write_text("# New item\n**Target:** config\n", encoding="utf-8")
        note = self.root / "missing" / "nightly.md"
        with mock.patch.dict(os.environ, {"NIGHTLY_REVIEW_NOTE": str(note)}):
            code, out, err = self.run_main(["record", str(report)])

        self.assertEqual((code, err), (0, ""))
        self.assertEqual((self.root / "ledger.md").read_text(encoding="utf-8"), out)
        self.assertFalse(note.parent.exists())

    def test_folder_check_failure_keeps_printed_table_and_success(self) -> None:
        _ = (self.root / "ledger.md").write_text(LEDGER, encoding="utf-8")
        error = PermissionError("folder unavailable")
        with mock.patch.object(Path, "is_dir", autospec=True, side_effect=error) as folder_check:
            code, out, err = self.run_main([])

        folder_check.assert_called_once_with(self.note.parent)
        self.assertEqual((code, out), (0, candidates.table(candidates.ranked(LEDGER.splitlines())) + "\n"))
        self.assertEqual(err, f"candidates: cannot write {self.note}: {error}\n")
        self.assertFalse(self.note.exists())
        self.assertEqual(list(self.root.glob(".*")), [])

    def test_ledger_check_failure_keeps_printed_table_and_success(self) -> None:
        ledger = self.root / "ledger.md"
        _ = ledger.write_text(LEDGER, encoding="utf-8")
        error = OSError("ledger check unavailable")
        with mock.patch.object(Path, "is_file", autospec=True, side_effect=error) as ledger_check:
            code, out, err = self.run_main([])

        ledger_check.assert_called_once_with(ledger)
        self.assertEqual((code, out), (0, candidates.table(candidates.ranked(LEDGER.splitlines())) + "\n"))
        self.assertEqual(err, f"candidates: cannot write {self.note}: {error}\n")
        self.assertFalse(self.note.exists())
        self.assertEqual(list(self.root.glob(".*")), [])

    def test_hostname_failure_keeps_printed_table_and_success(self) -> None:
        _ = (self.root / "ledger.md").write_text(LEDGER, encoding="utf-8")
        error = OSError("hostname unavailable")
        hostname = mock.Mock(side_effect=error)
        with mock.patch.object(candidates, "socket", mock.Mock(gethostname=hostname)):
            code, out, err = self.run_main([])

        hostname.assert_called_once_with()
        self.assertEqual((code, out), (0, candidates.table(candidates.ranked(LEDGER.splitlines())) + "\n"))
        self.assertEqual(err, f"candidates: cannot write {self.note}: {error}\n")
        self.assertFalse(self.note.exists())
        self.assertEqual(list(self.root.glob(".*")), [])

    def test_hostname_failure_keeps_record_lines_and_success(self) -> None:
        night = self.root / "2026-10-12"
        night.mkdir()
        report = night / "config.md"
        _ = report.write_text("# New item\n**Target:** config\n", encoding="utf-8")
        line = "- 2026-10-12 config: New item — proposed\n"
        error = OSError("hostname unavailable")
        for expected in (line, "nothing new to record\n"):
            with self.subTest(expected=expected):
                hostname = mock.Mock(side_effect=error)
                with mock.patch.object(candidates, "socket", mock.Mock(gethostname=hostname)):
                    code, out, err = self.run_main(["record", str(report)])

                hostname.assert_called_once_with()
                self.assertEqual((code, out), (0, expected))
                self.assertEqual(err, f"candidates: cannot write {self.note}: {error}\n")
                self.assertEqual((self.root / "ledger.md").read_text(encoding="utf-8"), line)
                self.assertFalse(self.note.exists())
                self.assertEqual(list(self.root.glob(".*")), [])

    def test_failed_note_write_keeps_success_and_removes_temporary_file(self) -> None:
        _ = (self.root / "ledger.md").write_text(LEDGER, encoding="utf-8")
        self.note.mkdir()

        code, out, err = self.run_main([])

        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("| Pick |"))
        self.assertTrue(err.startswith(f"candidates: cannot write {self.note}: "))
        self.assertEqual(len(err.splitlines()), 1)
        self.assertTrue(self.note.is_dir())
        self.assertEqual(list(self.root.glob(".*")), [])

    def test_failed_note_write_keeps_record_success_with_and_without_new_lines(self) -> None:
        night = self.root / "2026-10-12"
        night.mkdir()
        report = night / "config.md"
        _ = report.write_text("# New item\n**Target:** config\n", encoding="utf-8")
        self.note.mkdir()
        for expected in ("- 2026-10-12 config: New item — proposed\n", "nothing new to record\n"):
            with self.subTest(expected=expected):
                code, out, err = self.run_main(["record", str(report)])
                self.assertEqual((code, out), (0, expected))
                self.assertTrue(err.startswith(f"candidates: cannot write {self.note}: "))
                self.assertEqual(len(err.splitlines()), 1)
                self.assertEqual(list(self.root.glob(".*")), [])
        self.assertEqual(
            (self.root / "ledger.md").read_text(encoding="utf-8"),
            "- 2026-10-12 config: New item — proposed\n",
        )

    def test_refused_report_and_usage_error_keep_an_existing_note(self) -> None:
        _ = (self.root / "ledger.md").write_text(LEDGER, encoding="utf-8")
        _ = self.note.write_text("previous copy\n", encoding="utf-8")
        report = self.root / "config.md"
        _ = report.write_text("No report title or target.\n", encoding="utf-8")
        for arguments, expected_code in ((["record", str(report)], 1), (["rank"], 2)):
            with self.subTest(arguments=arguments):
                code, out, err = self.run_main(arguments)
                self.assertEqual((code, out), (expected_code, ""))
                self.assertTrue(err)
                self.assertEqual(self.note.read_text(encoding="utf-8"), "previous copy\n")

    def test_record_adds_the_proposal_and_each_smaller_item_once(self) -> None:
        night = self.root / "2026-10-12"
        night.mkdir()
        report = night / "rust.md"
        _ = report.write_text(REPORT, encoding="utf-8")
        untagged = [
            "- 2026-10-12 rust/hana: Run the GPU tests 8 at a time [gain/week: 38 min waiting] — proposed",
            "- 2026-10-12 rust/hana, also found: The reload tests share one port [gain/week: 12 min red CI] — proposed",
            "- 2026-10-12 rust/hana, also found: Stale style rule — proposed",
            "- 2026-10-12 rust/hana, also found: A plain item — proposed",
            "- 2026-10-12 rust/hana, noted: Target choice was close — proposed",
        ]
        owner = fixture_member("showrunner", name="review")
        unit = fixture_member("unit", name="tests", parent=owner.id)
        unit = staff.update_current_session(unit.current_session, staff.native_id(fixture_runtime_id("review-restarted")))
        worker = fixture_member("worker", name="writer", parent=unit.id)
        for caller, source in (("", ""), (owner.current_session, ""),
                               (unit.current_session, unit.id), (worker.current_session, "")):
            with (self.subTest(caller=caller),
                  mock.patch.object(staff, "caller_identity", return_value=caller)):
                _ = (self.root / "ledger.md").write_text("- 2026-10-11 config: Earlier — proposed\n", encoding="utf-8")
                expected = [line.replace(" — proposed", f" [by: {source}] — proposed")
                            if source else line for line in untagged]
                code, out, err = self.run_main(["record", str(report)])
                self.assertEqual((code, err, out.splitlines()), (0, "", expected))
                ledger = (self.root / "ledger.md").read_text(encoding="utf-8").splitlines()
                self.assertEqual(ledger, ["- 2026-10-11 config: Earlier — proposed", *expected])
                self.assertEqual([each.title for each in candidates.ranked(ledger)][:2],
                                 ["Run the GPU tests 8 at a time", "The reload tests share one port"])
                self.assertEqual(self.run_main(["record", str(report)]), (0, "nothing new to record\n", ""))

        rows = the_list.records(self.keeper)
        self.assertEqual(len(rows), len(untagged))
        for row in rows:
            assert isinstance(row.report, list_records.ListReport)
            self.assertIs(row.report.kind, list_records.ReportKind.EFFICIENCY)
            self.assertIn(list_records.Tag("efficiency"), row.tags)

    def test_record_keeps_a_line_whose_outcome_was_already_written(self) -> None:
        night = self.root / "2026-10-12"
        night.mkdir()
        _ = (night / "rust.md").write_text(REPORT, encoding="utf-8")
        decided = "- 2026-10-12 rust/hana: Run the GPU tests 8 at a time [gain/week: 38 min waiting] — accepted 2026-10-13\n"
        _ = (self.root / "ledger.md").write_text(decided, encoding="utf-8")
        _, out, _ = self.run_main(["record", str(night / "rust.md")])
        self.assertEqual(len(out.splitlines()), 4)
        self.assertNotIn("8 at a time", out)

    def test_a_list_below_a_paragraph_is_no_candidate(self) -> None:
        found = candidates.report_candidates("2026-10-12", REPORT.splitlines())
        self.assertNotIn("A `sed` read was blocked by a deny rule", [each.title for each in found])
        self.assertEqual([each.kind for each in found], ["", "also found", "also found", "also found", "noted"])

    def test_an_unmeasured_report_gets_no_tag(self) -> None:
        lines = ["# Tidy the docs", "**Target:** config", "**Gain per week:** unmeasured: no counter exists."]
        self.assertEqual([each.line for each in candidates.report_candidates("2026-10-12", lines)],
                         ["- 2026-10-12 config: Tidy the docs — proposed"])

    def test_record_refuses_a_report_with_no_title_or_target(self) -> None:
        report = self.root / "config.md"
        _ = report.write_text("The mode could not finish: the Mac did not answer.\n", encoding="utf-8")
        code, out, err = self.run_main(["record", str(report)])
        self.assertEqual((code, out), (1, ""))
        self.assertIn("to record", err)
        self.assertFalse((self.root / "ledger.md").exists())
        self.assertFalse(self.note.exists())

    def test_main_rejects_other_arguments(self) -> None:
        code, _, err = self.run_main(["rank", "everything"])
        self.assertEqual(code, 2)
        self.assertIn("usage: candidates.py", err)
        self.assertFalse(self.note.exists())


class NightlyReviewConfigTests(unittest.TestCase):
    def test_each_table_reads_one_width_and_the_next_table_reads_it_again(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = root / "nightly_review.conf"
            rows = [Candidate("2026-10-01", "config", "", "ABCDEFGHIJKLMN", "", "proposed")] * 3
            with (mock.patch.dict(os.environ, {"CONF_DIR": str(root)}),
                  mock.patch.object(conf, "read", wraps=conf.read) as read):
                _ = settings.write_text("# whole: 1..\ntitle_characters=10\n")
                self.assertEqual(candidates.table(rows).count("ABCDEFGHI…"), 3)
                read.assert_called_once_with("nightly_review")
                _ = settings.write_text("# whole: 1..\ntitle_characters=5\n")
                self.assertEqual(candidates.table(rows).count("ABCD…"), 3)
                self.assertEqual(read.call_count, 2)

    def test_candidates_resolve_the_state_folder_without_loading_the_nightly_library(self) -> None:
        import sys

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _ = (root / "nightly_review.conf").write_text("state_directory=/unused\nstate_folder=nightly-review\n")
            with (mock.patch.dict(os.environ, {"CONF_DIR": str(root), "XDG_STATE_HOME": str(root / "state")}),
                  mock.patch.dict(sys.modules, {"scripts.nightly_review.nightly_review": None})):
                self.assertEqual(candidates.state_root(), root / "state/nightly-review")

    def test_candidate_cells_read_the_width_setting_at_use(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = root / "nightly_review.conf"
            with mock.patch.dict(os.environ, {"CONF_DIR": str(root)}):
                _ = settings.write_text("# whole: 1..\ntitle_characters=10\n")
                self.assertEqual(candidates.escaped("A longer title", conf.read("nightly_review").whole("title_characters")), "A longer…")
                _ = settings.write_text("# whole: 1..\ntitle_characters=5\n")
                self.assertEqual(candidates.escaped("A longer title", conf.read("nightly_review").whole("title_characters")), "A lo…")

    def test_shipped_config_supplies_the_settings_used_by_the_candidate_list(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = folder / "nightly_review.conf"
        _ = write_config_fixture(path)
        settings = conf.read(path)
        values = settings.values()
        for key in ("state_directory", "state_folder", "note_path"):
            with self.subTest(key=key):
                self.assertEqual(settings.text(key), values[key])
        self.assertEqual(settings.whole("title_characters"), int(values["title_characters"]))
        self.assertEqual(sorted(values), ["note_path", "state_directory", "state_folder", "title_characters"])

if __name__ == "__main__":
    _ = unittest.main()
