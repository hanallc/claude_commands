"""Busy rename references and declaring owners protect other work."""

from __future__ import annotations

from scripts.style.ledger_test_support import remove_ledger_guards, ticket_owner_id

import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from typing import cast, final
from unittest import mock


from scripts.style import style_plan, style_proposals

from scripts.lib import berth_board
from scripts.style import style_ledger, style_reader

from scripts.style.style_plan_test_support import StylePlanFixture


@final
class StylePlanTests(StylePlanFixture):
    def test_decision_refill_prints_each_wait_once_and_builds_the_available_files(self) -> None:
        rule = self.rule("read")
        files = tuple(f"crates/alpha/src/piece_{index:02}.rs" for index in range(3))
        for path in files:
            self.write(path, "fn work() {}\n")
        self.commit_to_every_checkout()
        issue = self.approved_decision(rule, files, "rename")
        with (mock.patch.object(berth_board, "read_board", return_value=self.board(files[0], files[1])),
              mock.patch.object(style_proposals, "proposal_command")):
            code, output, errors = self.run_next()
        self.assertEqual(code, 0, errors)
        self.assertEqual(output.count(f"waiting {issue}: {files[0]} busy\nwaiting {issue}: {files[1]} busy\n"), 1)
        self.assertEqual(self.ledger().ticket_open(ticket_owner_id("names"))[0]["files"], [files[2]])

    def test_decision_refill_names_its_busy_file_and_builds_its_free_file(self) -> None:
        rule = self.rule("read")
        files = ("crates/alpha/src/piece_00.rs", "crates/alpha/src/piece_01.rs")
        for path in files:
            self.write(path, "fn work() {}\n")
        self.commit_to_every_checkout()
        issue = self.approved_decision(rule, files, "rename")
        with (mock.patch.object(berth_board, "read_board", return_value=self.board(files[1])),
              mock.patch.object(style_proposals, "proposal_command")):
            code, output, errors = self.run_next()
        self.assertEqual(code, 0, errors)
        self.assertEqual(output.count(f"waiting {issue}: {files[1]} busy\n"), 1)
        self.assertNotIn(files[0], output)
        self.assertEqual(self.ledger().ticket_open(ticket_owner_id("names"))[0]["files"], [files[0]])

    def test_decision_refill_holds_a_file_rename_whose_reference_file_is_busy_and_builds_the_next(self) -> None:
        rule = self.rule("read")
        issue = self.file_rename_decision(rule, (("crates/alpha/src/probe.rs", "Rename probe.rs to frame_log.rs"),
                                                 ("crates/alpha/src/gauge.rs", "Rename gauge.rs to meter.rs")))
        probe, gauge = (next(finding for finding in self.ledger().proposal_findings(issue) if finding.path == path)
                        for path in ("crates/alpha/src/probe.rs", "crates/alpha/src/gauge.rs"))
        with (mock.patch.object(berth_board, "read_board", return_value=self.board("crates/alpha/src/render.rs")),
              mock.patch.object(style_proposals, "proposal_command")):
            code, output, errors = self.run_next()
        self.assertEqual(code, 0, errors)
        # Check the Python footprint cache separately. Rust selects the ticket.
        edits = style_plan.EditedFiles(self.repo, self.ledger(), style_plan.NoUnitBranch())
        with mock.patch.object(style_reader, "read_module_sites", wraps=style_reader.read_module_sites) as reads:
            edits.prepare((probe, gauge))
            self.assertIn("crates/alpha/src/lib.rs", edits.of(probe))
            self.assertIn("crates/alpha/src/lib.rs", edits.of(gauge))
        # One request reads the shared parent file once, for the two moves.
        reads.assert_called_once()
        queries = cast(tuple[Path, list[style_reader.ModuleQuery]], reads.call_args.args)[1]
        parent, = (query for query in queries if query.path == "crates/alpha/src/lib.rs")
        self.assertCountEqual([move.old for move in parent.moves], [probe.path, gauge.path])
        self.assertEqual(output.count(f"waiting {issue}: {probe.path} edits crates/alpha/src/render.rs, busy (1 finding)\n"), 1)
        self.assertNotIn(f"waiting {issue}: crates/alpha/src/probe.rs busy", output)
        ticket = self.ledger().ticket_open(ticket_owner_id("names"))[0]
        self.assertEqual((ticket["files"], ticket["finding_ids"]), (["crates/alpha/src/gauge.rs"], [gauge.finding_id]))

    def test_decision_refill_builds_a_file_rename_whose_busy_file_names_no_renamed_module(self) -> None:
        rule = self.rule("read")
        issue = self.file_rename_decision(rule, (("crates/alpha/src/probe.rs", "Rename probe.rs to frame_log.rs"),))
        # The busy file holds the word probe, as a function name, not as the renamed module.
        with (mock.patch.object(berth_board, "read_board", return_value=self.board(self.sources[1])),
              mock.patch.object(style_proposals, "proposal_command"),
              mock.patch.object(style_plan, "renamed_text", wraps=style_plan.renamed_text) as renamed):
            code, output, errors = self.run_next()
        self.assertEqual(code, 0, errors)
        # The footprint reads only whether each file names the module; it does not build renamed code.
        renamed.assert_not_called()
        self.assertNotIn("waiting", output)
        ticket = self.ledger().ticket_open(ticket_owner_id("names"))[0]
        self.assertEqual((ticket["files"], ticket["finding_ids"]),
                         (["crates/alpha/src/probe.rs"], [self.ledger().proposal_findings(issue)[0].finding_id]))

    def test_decision_refill_holds_a_file_rename_whose_busy_file_outside_the_crate_root_mounts_it(self) -> None:
        rule = self.rule("read")
        self.write("crates/alpha/tests/probe_tests.rs", '#[path = "../src/probe.rs"]\nmod probe;\n')
        issue = self.file_rename_decision(rule, (("crates/alpha/src/probe.rs", "Rename probe.rs to frame_log.rs"),))
        finding = self.ledger().proposal_findings(issue)[0]
        with (mock.patch.object(berth_board, "read_board", return_value=self.board("crates/alpha/tests/probe_tests.rs")),
              mock.patch.object(style_proposals, "proposal_command")):
            _, output, _ = self.run_next()
        self.assertIn(f"waiting {issue}: {finding.path} edits crates/alpha/tests/probe_tests.rs, busy (1 finding)\n", output)

    def test_decision_refill_holds_a_qualified_rename_whose_markdown_reference_is_busy(self) -> None:
        rule = self.rule("read")
        self.write("docs/notes.md", "Use Outcome::Old.\n")
        self.commit_to_every_checkout()
        issue = self.approved_decision(rule, (self.sources[0],), "rename")
        finding = self.ledger().proposal_findings(issue)[0]
        with (mock.patch.object(berth_board, "read_board", return_value=self.board("docs/notes.md")),
              mock.patch.object(style_proposals, "proposal_command")):
            _, output, _ = self.run_next()
        self.assertIn(f"waiting {issue}: {finding.path} edits docs/notes.md, busy (1 finding)\n", output)
        # The decision has no free finding, so refill plans coverage work instead.
        self.assertEqual(self.ledger().ticket_open(ticket_owner_id("names"))[0]["kind"], "read")
        self.assertIsInstance(self.ledger().proposal_findings(issue)[0].build_ticket, style_ledger.NoBuildTicket)

    def test_refill_drops_a_queued_file_rename_ticket_whose_reference_file_is_busy(self) -> None:
        rule = self.rule("read")
        issue = self.file_rename_decision(rule, (("crates/alpha/src/probe.rs", "Rename probe.rs to frame_log.rs"),))
        ledger = self.ledger()
        finding = ledger.proposal_findings(issue)[0]
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [finding.path], [rule],
                          proposal=str(issue), finding_ids=(finding.finding_id,))
        with (mock.patch.object(berth_board, "read_board", return_value=self.board("crates/alpha/src/render.rs")),
              mock.patch.object(style_proposals, "proposal_command")):
            _, output, _ = self.run_next()
        self.assertIn("dropped 1: files busy\n", output)
        self.assertIn(f"waiting {issue}: {finding.path} edits crates/alpha/src/render.rs, busy (1 finding)\n", output)
        self.assertEqual(ledger.ticket_open(ticket_owner_id("names"))[0]["kind"], "read")
        self.assertIsInstance(ledger.proposal_findings(issue)[0].build_ticket, style_ledger.NoBuildTicket)

    def test_refill_skips_a_refused_ticket_and_builds_the_other_finding(self) -> None:
        rule = self.rule("read")
        probe, gauge = "crates/alpha/src/probe.rs", "crates/alpha/src/gauge.rs"
        issue = self.file_rename_decision(rule, ((probe, "Rename probe.rs to frame_log.rs and rename its tests too."),
                                                 (gauge, "Rename gauge.rs to meter.rs.")))
        with self.ledger() as ledger:
            findings = {finding.path: finding for finding in ledger.proposal_findings(issue)}
            unit = ticket_owner_id("names")
            ledger.ticket_add("1", unit, "proposal", "names", "crates/alpha", [probe, gauge], [rule],
                              proposal=str(issue), finding_ids=(findings[probe].finding_id, findings[gauge].finding_id))
            output = self.refill_with_busy()
            reason = f"{findings[probe].finding_id}: cannot parse all file renames in {probe}"
            self.assertIn(f"dropped 1: {reason}\n", output)
            self.assertIn(f"waiting {issue}: {probe} {reason} (1 finding)\n", output)
            self.assertIn("phase written: 2\n", output)
            self.assertEqual(ledger.ticket_get("1")["state"], "dropped")
            ticket, = ledger.ticket_open(unit)
            self.assertEqual(ticket["finding_ids"], [findings[gauge].finding_id])
            parked = next(finding for finding in ledger.proposal_findings(issue) if finding.path == probe)
            self.assertIsInstance(parked.state, style_ledger.Filed)
            self.assertIsInstance(parked.build_ticket, style_ledger.NoBuildTicket)

    def test_refill_skips_a_refused_rename_before_it_can_block_on_a_checkpoint(self) -> None:
        rule = self.rule("read")
        probe, gauge = "crates/alpha/src/probe.rs", "crates/alpha/src/gauge.rs"
        issue = self.file_rename_decision(rule, ((probe, "Rename probe.rs to frame_log.rs and rename its tests too."),))
        with self.ledger() as ledger:
            unit = ticket_owner_id("names")
            finding, = ledger.proposal_findings(issue)
            ledger.ticket_add("1", unit, "read", "names", "crates/alpha", [probe], [rule])
            ledger.ticket_assign("1", "demo-style-names")
            _ = ledger.ticket_base("1")
            _ = (self.unit / probe).write_text("pub fn checkpoint_work() {}\n")
            _ = self.git("commit", "-qam", "Waiting ticket", cwd=self.unit)
            checkpoint = self.git("rev-parse", "HEAD", cwd=self.unit)
            self.record(rule, probe, checkpoint, "1")
            ledger.ticket_checkpoint("1", checkpoint)
            ledger.ticket_add("2", unit, "proposal", "names", "crates/alpha", [probe], [rule],
                              proposal=str(issue), finding_ids=(finding.finding_id,))
            ledger.ticket_add("3", unit, "read", "names", "crates/alpha", [gauge], [rule])
            with mock.patch.object(style_proposals, "proposal_command"):
                code, output, errors = self.run_next()
            self.assertEqual(code, 0, output + errors)
            self.assertIn(f"dropped 2: {finding.finding_id}: cannot parse all file renames in {probe}\n", output)
            self.assertIn("phase written: 3\n", output)
            self.assertEqual(ledger.ticket_get("1")["state"], "checkpointed")
            self.assertEqual(ledger.ticket_get("2")["state"], "dropped")
            self.assertEqual(ledger.ticket_get("3")["state"], "assigned")
            self.assertEqual(ledger.ticket_get("3")["base"], checkpoint)

    def test_refill_skips_a_refused_rename_before_it_can_block_on_sync(self) -> None:
        rule = self.rule("read")
        probe, gauge = "crates/alpha/src/probe.rs", "crates/alpha/src/gauge.rs"
        issue = self.file_rename_decision(rule, ((probe, "Rename probe.rs to frame_log.rs and rename its tests too."),))
        self.write(probe, "pub fn changed_on_main() {}\n")
        _ = self.commit()
        with self.ledger() as ledger:
            unit = ticket_owner_id("names")
            finding, = ledger.proposal_findings(issue)
            ledger.ticket_add("1", unit, "proposal", "names", "crates/alpha", [probe], [rule],
                              proposal=str(issue), finding_ids=(finding.finding_id,))
            ledger.ticket_add("2", unit, "read", "names", "crates/alpha", [gauge], [rule])
            with mock.patch.object(style_proposals, "proposal_command"):
                code, output, errors = self.run_next()
            self.assertEqual(code, 0, output + errors)
            self.assertIn(f"dropped 1: {finding.finding_id}: cannot parse all file renames in {probe}\n", output)
            self.assertIn("phase written: 2\n", output)
            self.assertNotIn("waiting for sync", output)
            self.assertEqual(self.sync_wait_rows(), [])
            self.assertEqual(ledger.ticket_get("1")["state"], "dropped")
            self.assertEqual(ledger.ticket_get("2")["state"], "assigned")
            self.assertEqual(ledger.ticket_get("2")["base"], self.tip)

    def test_decision_refill_holds_a_file_rename_whose_busy_file_names_it_only_at_the_unit_base(self) -> None:
        rule = self.rule("read")
        issue = self.file_rename_decision(rule, (("crates/alpha/src/probe.rs", "Rename probe.rs to frame_log.rs"),))
        finding = self.ledger().proposal_findings(issue)[0]
        # The unit's branch adds a caller of the renamed module after the synced tip.
        _ = self.unit_commit("crates/alpha/src/gauge.rs", "pub fn level() { crate::probe::sample(); }\n")
        with (mock.patch.object(berth_board, "read_board", return_value=self.board("crates/alpha/src/gauge.rs")),
              mock.patch.object(style_proposals, "proposal_command")):
            _, output, _ = self.run_next()
        self.assertIn(f"waiting {issue}: {finding.path} edits crates/alpha/src/gauge.rs, busy (1 finding)\n", output)
        self.assertIsInstance(self.ledger().proposal_findings(issue)[0].build_ticket, style_ledger.NoBuildTicket)

    def test_decision_refill_holds_a_file_rename_whose_busy_file_declares_it_by_a_raw_name(self) -> None:
        # Refill considers the declaring file before it validates the full rename instruction.
        rule = self.rule("read")
        gauge_after = "After the moves, rename crates/alpha/src/gauge.rs to crates/alpha/src/meter.rs. Sweep the mod line."
        issue = self.file_rename_decision(rule, (("crates/alpha/src/probe.rs", "Rename probe.rs to frame_log.rs"),
                                                 ("crates/alpha/src/gauge.rs", gauge_after)),
                                          (("crates/alpha/src/lib.rs", "mod gauge;\nmod r#probe;\nmod render;\n"),))
        findings = self.ledger().proposal_findings(issue)
        output = self.refill_with_busy("crates/alpha/src/lib.rs")
        for finding in findings:
            with self.subTest(path=finding.path):
                self.assertIn(f"waiting {issue}: {finding.path} edits crates/alpha/src/lib.rs, busy (1 finding)\n", output)
        ledger = self.ledger()
        gauge = next(finding for finding in findings if finding.path == "crates/alpha/src/gauge.rs")
        ticket = ledger.next_ticket_id()
        ledger.ticket_add(ticket, ticket_owner_id("names"), "proposal", "names", "crates/alpha", [gauge.path], [rule],
                          proposal=str(issue), finding_ids=(gauge.finding_id,))
        with self.assertRaisesRegex(style_ledger.LedgerError, "cannot parse all file renames"):
            _ = ledger.pipeline_footprint(ledger.ticket_get(ticket), frozenset({ledger.synced_commit()}))

    def test_decision_refill_holds_a_file_rename_declared_by_a_path_attribute_in_an_inline_module(self) -> None:
        self.assert_rename_waits_for_an_uncertain_path(
            "crates/alpha/src/lib.rs", 'mod gauge;\nmod render;\nmod shell {\n    #[path = "probe.rs"]\n    mod probe;\n}\n')

    def test_decision_refill_holds_a_file_rename_declared_by_a_cfg_attr_path(self) -> None:
        self.assert_rename_waits_for_an_uncertain_path(
            "crates/alpha/src/lib.rs", 'mod gauge;\n#[cfg_attr(test, path = "probe.rs")]\nmod probe;\nmod render;\n')

    def test_decision_refill_holds_a_file_rename_declared_in_a_folder_an_inline_module_mounts(self) -> None:
        self.assert_rename_waits_for_an_uncertain_path(
            "crates/alpha/src/lib.rs", 'mod gauge;\nmod render;\n#[path = "."]\nmod shell {\n    mod probe;\n}\n')

    def test_decision_refill_holds_a_file_rename_declared_by_an_escaped_path_string(self) -> None:
        # The string names probe.rs, but the file does not hold the word probe.
        self.assert_rename_waits_for_an_uncertain_path(
            "crates/alpha/src/lib.rs", 'mod gauge;\n#[path = "pro\\u{62}e.rs"]\nmod alias;\nmod render;\n')

    def test_decision_refill_holds_a_file_rename_declared_by_an_escaped_path_string_outside_the_crate(self) -> None:
        self.assert_rename_waits_for_an_uncertain_path(
            "crates/alpha/tests/probe_tests.rs", '#[path = "../src/pro\\u{62}e.rs"]\nmod alias;\n')

    def test_refill_drops_a_queued_file_rename_ticket_whose_owner_has_an_uncertain_path(self) -> None:
        lib = "crates/alpha/src/lib.rs"
        issue = self.file_rename_decision(self.rule("read"), (("crates/alpha/src/probe.rs", "Rename probe.rs to frame_log.rs"),),
                                          ((lib, 'mod gauge;\n#[cfg_attr(test, path = "probe.rs")]\nmod probe;\nmod render;\n'),))
        ledger = self.ledger()
        finding = ledger.proposal_findings(issue)[0]
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [finding.path], [self.rule("read")],
                          proposal=str(issue), finding_ids=(finding.finding_id,))
        output = self.refill_with_busy()
        self.assertIn(f"dropped 1: {lib} has a path attribute the rename gate cannot read\n", output)
        self.assertIn(f"waiting {issue}: {finding.path} {lib} has a path attribute the rename gate cannot read (1 finding)\n", output)
        self.assertIsInstance(ledger.proposal_findings(issue)[0].build_ticket, style_ledger.NoBuildTicket)

    def test_decision_refill_holds_a_file_rename_whose_own_file_has_an_uncertain_path(self) -> None:
        # Moving the file moves the folder that the inline module's `path` attribute reads from.
        self.assert_rename_waits_for_an_uncertain_path(
            "crates/alpha/src/probe.rs", 'pub fn sample() {}\nmod inner {\n    #[path = "probe/helper.rs"]\n    mod helper;\n}\n')

    def test_decision_refill_builds_a_type_finding_whose_declaring_owner_is_busy(self) -> None:
        issue, finding = self.owned_module_decision("crates/alpha/src/terminal/startup_tests.rs", "crates/alpha/src/terminal.rs",
                                                    "#[cfg(test)]\nmod startup_tests;\n", "type")
        output = self.refill_with_busy("crates/alpha/src/terminal.rs")
        self.assertNotIn(f"waiting {issue}", output)
        ticket = self.ledger().ticket_open(ticket_owner_id("names"))[0]
        self.assertEqual((ticket["files"], ticket["finding_ids"]), (["crates/alpha/src/terminal/startup_tests.rs"], [finding]))

    def test_decision_gate_names_the_cause_for_a_ticket_made_before_decisions(self) -> None:
        ticket = self.approved_reference_ticket()
        ledger = self.ledger()
        ledger.ticket_assign(ticket, "main")
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            put_back = remove_ledger_guards(connection, "guard_ticket_decision")
            _ = connection.execute("UPDATE tickets SET finding_ids='[]' WHERE id=?", (ticket,))
            put_back()
            _ = connection.execute("UPDATE held_findings SET build_ticket=''")
        self.write(self.sources[0], "pub fn approved_change() {}\n")
        code, message = self.reference_gate(ticket)
        self.assertEqual(code, 1)
        self.assertEqual(message, f"review: proposal ticket {ticket}: made before decisions; "
                         + "drop it with style_ledger.py ticket drop, then run migrate\n")

if __name__ == "__main__":
    _ = unittest.main()
