"""Unmerged product changes hold only the affected selected work."""

from __future__ import annotations

from scripts.style.ledger_test_support import ticket_owner_id

import io
import unittest
from contextlib import redirect_stdout
from typing import final
from unittest import mock


from scripts.style import style_plan
from scripts.style import style_proposals

from scripts.lib import berth_board
from scripts.style import style_ledger

from scripts.production import staff

from scripts.style.style_plan_test_support import StylePlanFixture


@final
class StylePlanTests(StylePlanFixture):
    def test_repair_first_does_not_read_the_board_or_change_the_plan(self) -> None:
        text = self.plan.read_text() + "\n### Phase 3 — repair round 1 · status: todo\nFix a review finding.\n"
        _ = self.plan.write_text(text)
        with mock.patch.object(berth_board, "read_board", side_effect=AssertionError("board read")):
            self.assertEqual(self.run_next(), (0, "repair first\n", ""))
        self.assertEqual(self.plan.read_text(), text)
        self.assertFalse((self.root / "state").exists())

    def test_unknown_board_stops_next_phase_and_queue_without_writing_or_recording(self) -> None:
        _ = self.rule("read")
        self.sync()
        before = self.plan.read_bytes()
        with mock.patch.object(berth_board, "read_board", return_value=berth_board.BoardUnavailable("unreadable")):
            self.assertEqual(self.run_next(), (4, "board unavailable: unreadable\n", ""))
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(style_plan.main(["queue", "--repo", str(self.repo)]), 4)
            self.assertEqual(output.getvalue(), "board unavailable: unreadable\n")
        self.assertEqual(self.plan.read_bytes(), before)
        self.assertEqual(self.count_tickets(), 0)
        self.assertFalse((self.plan.parent.parent / "rules").exists())

    def test_refill_holds_the_selected_ticket_when_main_touches_its_file(self) -> None:
        _ = self.rule("read")
        self.sync()
        before = self.plan.read_bytes()
        self.write(self.sources[0], "pub fn changed_on_main() {}\n")
        _ = self.commit()
        self.assertEqual(self.run_next(), (
            3, f"waiting for sync: read crates/alpha: main touched {self.sources[0]}\n", ""))
        self.assertEqual(self.plan.read_bytes(), before)
        self.assertEqual(self.count_tickets(), 0)
        self.assertEqual([row[0] for row in self.sync_wait_rows()],
                         [str(next(row.id for row in staff.initial_snapshot().find(kind="unit") if row.name == "names"))])

    def test_refill_starts_on_the_old_synced_tip_when_main_touches_only_another_crate(self) -> None:
        _ = self.rule("read")
        self.sync()
        self.write(self.sources[2], "pub fn other_crate_on_main() {}\n")
        _ = self.commit()
        self.assertEqual(self.run_next(), (0, "phase written: 1\n", ""))
        ticket = self.ledger().ticket_open(ticket_owner_id("names"))[0]
        self.assertEqual((ticket["crate"], ticket["base"]), ("crates/alpha", self.tip))
        self.assertEqual(ticket["files"], list(self.sources[:2]))
        self.assertEqual(self.sync_wait_rows(), [])

    def test_refill_starts_when_only_crate_and_workspace_build_inputs_change(self) -> None:
        _ = self.rule("read")
        self.sync()
        for path in ("crates/alpha/Cargo.toml", "crates/alpha/build.rs", "Cargo.toml", "Cargo.lock"):
            content = (self.repo / path).read_text() if (self.repo / path).exists() else ""
            self.write(path, content + "# incoming build input\n")
        _ = self.commit()
        self.assertEqual(self.run_next(), (0, "phase written: 1\n", ""))
        ticket = self.ledger().ticket_open(ticket_owner_id("names"))[0]
        self.assertEqual((ticket["files"], ticket["base"]), (list(self.sources[:2]), self.tip))
        self.assertEqual(self.sync_wait_rows(), [])

    def test_refill_starts_after_a_rename_in_another_crate(self) -> None:
        _ = self.rule("read")
        self.sync()
        _ = self.git("mv", self.sources[2], "crates/beta/src/moved.rs")
        _ = self.commit()
        self.assertEqual(self.run_next(), (0, "phase written: 1\n", ""))
        self.assertEqual(self.ledger().ticket_open(ticket_owner_id("names"))[0]["base"], self.tip)
        self.assertEqual(self.sync_wait_rows(), [])

    def test_refill_starts_after_a_copy_in_another_crate(self) -> None:
        _ = self.rule("read")
        self.sync()
        self.write("crates/beta/src/copied.rs", (self.repo / self.sources[2]).read_text())
        _ = self.commit()
        self.assertEqual(self.run_next(), (0, "phase written: 1\n", ""))
        self.assertEqual(self.ledger().ticket_open(ticket_owner_id("names"))[0]["base"], self.tip)
        self.assertEqual(self.sync_wait_rows(), [])

    def test_refill_holds_when_the_synced_tip_is_missing(self) -> None:
        _ = self.rule("read")
        self.sync()
        with mock.patch.object(style_plan, "synced_tip", return_value="0" * 40):
            code, output, errors = self.run_next()
        self.assertEqual(code, 3, errors)
        self.assertIn("waiting for sync: touched set unknown:", output)
        self.assertEqual(self.count_tickets(), 0)

    def test_refill_holds_when_the_synced_tip_and_main_diverge(self) -> None:
        _ = self.rule("read")
        self.sync()
        _ = (self.style / "style.txt").write_text("style tip\n")
        _ = self.git("add", "style.txt", cwd=self.style)
        _ = self.git("commit", "-qm", "Style tip", cwd=self.style)
        self.tip = self.git("rev-parse", "HEAD", cwd=self.style)
        self.sync()
        self.write("README.md", "main tip\n")
        _ = self.commit()
        self.assertEqual(self.run_next(), (
            3, "waiting for sync: touched set unknown: synced tip is not an ancestor of main\n", ""))

    def test_refill_checks_every_main_commit_even_when_the_edit_was_reverted(self) -> None:
        _ = self.rule("read")
        self.sync()
        self.write(self.sources[0], "pub fn temporary() {}\n")
        _ = self.commit()
        self.write(self.sources[0], "pub fn value() {}\n")
        _ = self.commit()
        self.assertEqual(self.run_next(), (
            3, f"waiting for sync: read crates/alpha: main touched {self.sources[0]}\n", ""))

    def test_refill_preserves_a_queued_ticket_when_main_touches_its_file(self) -> None:
        rule = self.rule("read")
        self.sync()
        ledger = self.ledger()
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [self.sources[0]], [rule])
        self.write(self.sources[0], "pub fn changed_on_main() {}\n")
        _ = self.commit()
        self.assertEqual(self.run_next(), (
            3, f"waiting for sync: read crates/alpha: main touched {self.sources[0]}\n", ""))
        self.assertEqual([ticket["id"] for ticket in ledger.queued_tickets(ticket_owner_id("names"))], ["1"])
        self.assertEqual(ledger.ticket_open(ticket_owner_id("names")), ())

    def test_refill_holds_the_selected_decision_before_starting_it(self) -> None:
        rule = self.rule("read")
        self.sync()
        issue = self.approved_decision(rule, self.sources[:1], "rename")
        self.write(self.sources[0], "pub fn changed_on_main() {}\n")
        _ = self.commit()
        with mock.patch.object(style_proposals, "proposal_command") as start:
            self.assertEqual(self.run_next(), (
                3, f"waiting for sync: proposal crates/alpha {rule}: main touched {self.sources[0]}\n", ""))
        start.assert_not_called()
        self.assertEqual(self.count_tickets(), 0)
        self.assertEqual(self.ledger().proposal_findings(issue)[0].build_ticket, style_ledger.NoBuildTicket())

    def test_refill_starts_the_selected_decision_when_only_the_lockfile_changes(self) -> None:
        _ = self.doCleanups()
        for change in ("lockfile", "recorded need"):
            with self.subTest(change=change):
                case = StylePlanTests()
                case.setUp()
                try:
                    rule = case.rule("read")
                    case.sync()
                    issue = case.approved_decision(rule, case.sources[:1],
                                                   "restructure" if change == "recorded need" else "rename")
                    ledger = case.ledger()
                    finding, = ledger.proposal_findings(issue)
                    need = case.sources[2]
                    busy: tuple[str, ...] = ()
                    if change == "recorded need":
                        ledger.ticket_add("7001", ticket_owner_id("names"), "proposal", "names", "crates/alpha",
                                          [finding.path], [rule], proposal=str(issue), finding_ids=(finding.finding_id,))
                        ledger.finding_need(finding.finding_id, need)
                        ledger.finding_need(finding.finding_id, finding.path)
                        edits = style_plan.EditedFiles(case.repo, ledger, style_plan.NoUnitBranch())
                        footprint = edits.of(finding)
                        self.assertEqual((footprint[0], footprint[-1], footprint.count(finding.path)), (finding.path, need, 1))
                        ledger.ticket_drop("7001")
                        self.assertEqual(ledger.finding_needs(finding.finding_id), tuple(sorted((finding.path, need))))
                        ledger.record(rule=rule, path=finding.path, commit=case.tip, verdict="held", detail="",
                                      ticket="outside", worker="test", rule_blob=finding.rule_blob,
                                      input_scope=style_ledger.DeclaredInputScope.RULE)
                        for path in case.sources[1:]:
                            case.record(rule, path, case.tip)
                        busy = (need,)
                    else:
                        case.write("Cargo.lock", "# incoming lockfile update\n")
                        _ = case.commit()
                    with (mock.patch.object(berth_board, "read_board", return_value=case.board(*busy)),
                          mock.patch.object(style_proposals, "proposal_command") as start):
                        code, output, errors = case.run_next()
                    if change == "recorded need":
                        start.assert_not_called()
                        self.assertEqual(code, 3, output + errors)
                        self.assertEqual(errors, "")
                        self.assertIn(f"waiting {issue}: {finding.path} edits {need}, busy (1 finding)\n", output)
                        self.assertEqual(case.count_tickets(), 1)
                        self.assertEqual(ledger.ticket_open(ticket_owner_id("names")), ())
                        self.assertEqual(ledger.named_held((finding.finding_id,))[0].build_ticket, style_ledger.NoBuildTicket())
                    else:
                        self.assertEqual(code, 0, errors + output)
                        start.assert_called_once()
                        ticket = ledger.ticket_open(ticket_owner_id("names"))[0]
                        self.assertEqual((ticket["kind"], ticket["proposal"], ticket["files"], ticket["base"]),
                                         ("proposal", str(issue), list(case.sources[:1]), case.tip))
                        self.assertEqual(case.sync_wait_rows(), [])
                finally:
                    case.doCleanups()

    def test_refill_holds_a_rename_when_main_adds_a_reference(self) -> None:
        rule = self.rule("read")
        issue = self.file_rename_decision(rule, (("crates/alpha/src/probe.rs", "Rename probe.rs to frame_log.rs"),))
        path = "crates/alpha/src/gauge.rs"
        self.write(path, "pub fn level() { crate::probe::sample(); }\n")
        _ = self.commit()
        before = self.plan.read_bytes()
        with mock.patch.object(style_proposals, "proposal_command") as start:
            self.assertEqual(self.run_next(), (
                3, f"waiting for sync: proposal crates/alpha {rule}: main touched {path}\n", ""))
        start.assert_not_called()
        self.assertEqual(self.count_tickets(), 0)
        self.assertEqual(self.plan.read_bytes(), before)
        self.assertEqual(self.ledger().proposal_findings(issue)[0].build_ticket, style_ledger.NoBuildTicket())

    def test_refill_preserves_a_queued_rename_when_main_adds_a_reference(self) -> None:
        rule = self.rule("read")
        issue = self.file_rename_decision(rule, (("crates/alpha/src/probe.rs", "Rename probe.rs to frame_log.rs"),))
        ledger = self.ledger()
        finding = ledger.proposal_findings(issue)[0]
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [finding.path], [rule],
                          proposal=str(issue), finding_ids=(finding.finding_id,))
        path = "crates/alpha/src/gauge.rs"
        self.write(path, "pub fn level() { crate::probe::sample(); }\n")
        _ = self.commit()
        with mock.patch.object(style_proposals, "proposal_command") as start:
            self.assertEqual(self.run_next(), (
                3, f"waiting for sync: proposal crates/alpha: main touched {path}\n", ""))
        start.assert_not_called()
        self.assertEqual([ticket["id"] for ticket in ledger.queued_tickets(ticket_owner_id("names"))], ["1"])
        self.assertEqual(ledger.ticket_open(ticket_owner_id("names")), ())

    def test_refill_holds_when_main_touches_a_filename_with_a_carriage_return(self) -> None:
        rule = self.rule("read")
        path = "crates/alpha/src/line\rbreak.rs"
        self.write(path, "pub fn before() {}\n")
        self.commit_to_every_checkout()
        ledger = self.ledger()
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [rule])
        self.write(path, "pub fn after() {}\n")
        _ = self.commit()
        self.assertEqual(self.run_next(), (
            3, f"waiting for sync: read crates/alpha: main touched {path}\n", ""))
        self.assertEqual([ticket["id"] for ticket in ledger.queued_tickets(ticket_owner_id("names"))], ["1"])
        self.assertEqual(ledger.ticket_open(ticket_owner_id("names")), ())

    def test_refill_selects_work_despite_an_unpushed_local_branch_point_merge(self) -> None:
        _ = self.rule("read")
        self.sync()
        origin = self.root / "origin.git"
        _ = self.git("init", "-q", "--bare", str(origin))
        _ = self.git("remote", "add", "origin", str(origin))
        _ = self.git("push", "-q", "origin", "main")
        _ = (self.style / "README.md").write_text("Style checkpoint.\n")
        _ = self.git("add", "README.md", cwd=self.style)
        _ = self.git("commit", "-qm", "Style checkpoint", cwd=self.style)
        _ = self.git("merge", "--no-ff", "-qm", "Unpushed integration", "style/main")

        self.assertEqual(self.run_next(), (0, "phase written: 1\n", ""))

        self.assertEqual(self.count_tickets(), 1)
        self.assertEqual(self.sync_wait_rows(), [])

    def test_refill_selects_work_after_an_unrelated_local_branch_point_merge_is_pushed(self) -> None:
        _ = self.rule("read")
        self.sync()
        origin = self.root / "origin.git"
        _ = self.git("init", "-q", "--bare", str(origin))
        _ = self.git("remote", "add", "origin", str(origin))
        _ = self.git("push", "-q", "origin", "main")
        _ = (self.style / "README.md").write_text("Style checkpoint.\n")
        _ = self.git("add", "README.md", cwd=self.style)
        _ = self.git("commit", "-qm", "Style checkpoint", cwd=self.style)
        _ = self.git("merge", "--no-ff", "-qm", "Integration", "style/main")
        _ = self.git("push", "-q", "origin", "main")
        self.assertEqual(self.run_next(), (0, "phase written: 1\n", ""))
        self.assertEqual(self.ledger().ticket_open(ticket_owner_id("names"))[0]["base"], self.tip)
        self.assertEqual(self.sync_wait_rows(), [])

    def test_refill_selects_work_after_sync_merges_the_branch_point_into_a_distinct_style_tip(self) -> None:
        _ = self.rule("read")
        self.sync()
        self.write(self.sources[0], "pub fn incoming_branch_point_work() {}\n")
        branch_tip = self.commit()
        self.assertEqual(self.run_next(), (
            3, f"waiting for sync: read crates/alpha: main touched {self.sources[0]}\n", ""))
        _ = self.git("merge", "--no-ff", "-qm", "Sync branch point", "main", cwd=self.style)
        self.tip = self.git("rev-parse", "HEAD", cwd=self.style)
        self.assertNotEqual(self.tip, branch_tip)
        self.sync()
        _ = self.git("merge", "-q", "--ff-only", "style/main", cwd=self.unit)
        self.assertEqual(self.run_next(), (0, "phase written: 1\n", ""))
        self.assertEqual(self.count_tickets(), 1)
        self.assertEqual(self.sync_wait_rows(), [])

    def test_assigned_ticket_resumes_unchanged_while_the_branch_point_is_unsynced(self) -> None:
        _ = self.rule("read")
        self.sync()
        self.assertEqual(self.run_next(), (0, "phase written: 1\n", ""))
        before = self.plan.read_bytes()
        ticket = self.ledger().ticket_open(ticket_owner_id("names"))[0]
        self.write("README.md", "Branch point moved during an assigned ticket.\n")
        _ = self.commit()
        with mock.patch.object(berth_board, "read_board", side_effect=AssertionError("board read on resume")):
            self.assertEqual(self.run_next(), (0, "resume 1\n", ""))
        self.assertEqual(self.plan.read_bytes(), before)
        self.assertEqual(self.ledger().ticket_open(ticket_owner_id("names"))[0], ticket)
        self.assertEqual(self.count_tickets(), 1)
        self.assertEqual(self.sync_wait_rows(), [])

if __name__ == "__main__":
    _ = unittest.main()
