"""Decision completion, removed findings and queued-ticket recovery."""

from __future__ import annotations

from scripts.style.ledger_test_support import remove_ledger_guards, ticket_owner_id

import io
import sqlite3
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from typing import final
from unittest import mock


from scripts.style import approved_renames
from scripts.style import style_proposals
from scripts.production.issues import frontmatter

from scripts.style import style_ledger, style_next_adapter

from scripts.style.style_plan_test_support import StylePlanFixture


@final
class StylePlanTests(StylePlanFixture):
    def test_decision_refill_closes_a_decision_whose_only_finding_the_declaration_step_built(self) -> None:
        site = self.sources[0]
        parent = "pub struct Parent {\n    old: u32,\n}\n"
        self.commit_files({site: parent})
        issue, (finding,) = self.judged_findings(self.rule("read"), ((site, 1, "pub struct Parent {"),),
                                                 kind="rename", before="Parent", after="Renamed")
        self.commit_files({site: parent.replace("Parent", "Renamed")})
        code, output, errors, _ = self.refill_closing()
        self.assertEqual(code, 0, errors)
        reason = f"built in synced commit {self.tip}"
        self.assertIn(f"built {finding.finding_id} {finding.rule} {site}:1: struct Parent renamed to Renamed in {site}:1\n", output)
        self.assertIn(f"closed {issue}: {reason}\n", output)
        self.assertEqual((frontmatter(issue)["status"], frontmatter(issue)["reason"]), (["closed"], [reason]))
        self.assertEqual(self.ledger().proposal_findings(issue)[0].state, style_ledger.Built(issue))

    def test_decision_refill_waits_on_a_decision_whose_answer_changes_before_its_rename_is_built(self) -> None:
        site = self.sources[0]
        parent = "pub struct Parent {\n    old: u32,\n}\n"
        self.commit_files({site: parent})
        issue, (finding,) = self.judged_findings(self.rule("read"), ((site, 1, "pub struct Parent {"),),
                                                 kind="rename", before="Parent", after="Renamed")
        self.commit_files({site: parent.replace("Parent", "Renamed")})
        select = style_next_adapter.run_cargo_style

        def withdraw_after_read(command: str, repo: Path, database: Path, unit: str,
                                state: style_next_adapter.SelectionState) -> dict[str, object]:
            reply = select(command, repo, database, unit, state)
            _ = issue.write_text(issue.read_text().replace("plan: approved", "style_answer: declined"))
            return reply

        before = self.plan.read_bytes()
        with mock.patch.object(style_next_adapter, "run_cargo_style", side_effect=withdraw_after_read):
            code, output, errors = self.run_next()
        self.assertEqual(code, 2, output)
        self.assertFalse(style_proposals.approved_decision(issue))
        self.assertIn("stale selection: cargo style decision reads differ from the current inputs", errors)
        self.assertEqual(self.plan.read_bytes(), before)
        self.assertFalse(self.ledger().ticket_open(ticket_owner_id("names")))
        self.assertEqual(self.ledger().proposal_findings(issue)[0].state, style_ledger.Filed(issue))
        self.assertEqual(frontmatter(issue)["status"], ["open"])

        _ = self.refill_decisions()
        self.assertEqual([(held.finding_id, held.state) for held in self.ledger().proposal_findings(issue)],
                         [(finding.finding_id, style_ledger.Filed(issue))])
        self.assertNotEqual(self.ledger().ticket_open(ticket_owner_id("names"))[0]["kind"], "proposal")
        self.assertEqual(frontmatter(issue)["status"], ["open"])

    def test_decision_refill_after_a_merge_builds_only_the_unbuilt_findings(self) -> None:
        rule = self.rule("read")
        self.sync()
        issue = self.approved_decision(rule, self.sources[:2], "rename")
        self.write(self.sources[0], "pub enum Outcome { New }\n")
        self.write(self.sources[1], "pub enum Outcome { Old }\n")
        self.commit_to_every_checkout()
        ledger = self.ledger()
        applied, unapplied = (next(finding for finding in ledger.proposal_findings(issue) if finding.path == path)
                              for path in self.sources[:2])
        with mock.patch.object(style_proposals, "proposal_command"):
            self.assertEqual(self.run_next()[0], 0)
            first = ledger.ticket_open(ticket_owner_id("names"))[0]
            self.assertEqual(sorted(first["finding_ids"]), sorted((applied.finding_id, unapplied.finding_id)))
            ledger.ticket_checkpoint(first["id"], self.tip)
            _ = ledger.ticket_merge(first["id"])
            code, _, errors = self.run_next()
        self.assertEqual(code, 0, errors)
        second = ledger.ticket_open(ticket_owner_id("names"))[0]
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual((second["kind"], second["files"], second["finding_ids"]),
                         ("proposal", [unapplied.path], [unapplied.finding_id]))

    def test_decision_refill_skips_a_merged_type_finding_until_a_person_marks_it_built(self) -> None:
        rule = self.rule("read")
        self.sync()
        issue = self.approved_decision(rule, (self.sources[0],), "type")
        ledger = self.ledger()
        finding, = ledger.proposal_findings(issue)
        with mock.patch.object(style_proposals, "proposal_command"):
            self.assertEqual(self.run_next()[0], 0)
        ticket = ledger.ticket_open(ticket_owner_id("names"))[0]
        self.assertEqual((ticket["kind"], ticket["finding_ids"]), ("proposal", [finding.finding_id]))
        ledger.ticket_checkpoint(ticket["id"], self.tip)
        self.assertEqual(ledger.ticket_merge(ticket["id"]),
                         (style_ledger.FindingNotBuilt(finding.finding_id, approved_renames.NoAppliedCheck("type")),))
        held, = ledger.proposal_findings(issue)
        self.assertEqual((held.state, held.build_ticket), (style_ledger.Filed(issue), style_ledger.BuildTicket(ticket["id"])))
        code, _, errors, _ = self.refill_closing()
        self.assertEqual(code, 0, errors)
        self.assertEqual([item["id"] for item in ledger.proposal_tickets()], [ticket["id"]])
        self.assertEqual(frontmatter(issue)["status"], ["open"])
        ledger.mark_built(finding.finding_id)
        with mock.patch.object(style_proposals, "renumber"), redirect_stdout(io.StringIO()):
            style_proposals.complete(ledger)
        self.assertEqual((frontmatter(issue)["status"], frontmatter(issue)["reason"]), (["closed"], [f"built in {ticket['id']}"]))

    def test_decision_refill_closes_a_decision_whose_only_finding_is_in_a_removed_file(self) -> None:
        rule = self.rule("read")
        self.sync()
        issue = self.approved_decision(rule, (self.sources[1],), "rename")
        _ = self.git("rm", "-q", self.sources[1])
        self.commit_to_every_checkout()
        code, output, errors, renumbers = self.refill_closing()
        self.assertEqual(code, 0, errors)
        reason = f"nothing left to build: {self.sources[1]} not in synced commit {self.tip}"
        self.assertIn(f"closed {issue}: {reason}\n", output)
        self.assertEqual((frontmatter(issue)["status"], frontmatter(issue)["reason"]), (["closed"], [reason]))
        self.assertEqual(style_proposals.approved_decisions(issue.parent, "names"), ())
        # No build merged, so complete does not renumber; the refill that closed the decision does, once.
        self.assertEqual(renumbers, 1)

    def test_decision_refill_closes_a_built_decision_whose_last_finding_is_in_a_removed_file(self) -> None:
        rule = self.rule("read")
        self.sync()
        issue = self.approved_decision(rule, self.sources[:2], "rename")
        ledger = self.ledger()
        built, gone = (next(finding for finding in ledger.proposal_findings(issue) if finding.path == path)
                       for path in self.sources[:2])
        self.write(built.path, "pub enum Outcome { New }\n")
        self.commit_to_every_checkout()
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [built.path], [rule],
                          proposal=str(issue), finding_ids=(built.finding_id,))
        ledger.ticket_assign("1", "main")
        ledger.ticket_checkpoint("1", self.tip)
        _ = ledger.ticket_merge("1")
        _ = self.git("rm", "-q", gone.path)
        self.commit_to_every_checkout()
        code, output, errors, renumbers = self.refill_closing()
        self.assertEqual(code, 0, errors)
        self.assertIn(f"closed {issue}: built in 1\n", output)
        self.assertEqual((frontmatter(issue)["status"], frontmatter(issue)["reason"]), (["closed"], ["built in 1"]))
        self.assertEqual(style_proposals.approved_decisions(issue.parent, "names"), ())
        # Complete renumbers for the merged build, and the refill that closed the decision renumbers once.
        self.assertEqual(renumbers, 2)

    def test_decision_refill_skips_a_queued_ticket_made_before_decisions(self) -> None:
        rule = self.rule("read")
        self.sync()
        issue = self.approved_decision(rule, (self.sources[0],), "rename")
        ledger = self.ledger()
        finding = ledger.proposal_findings(issue)[0]
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [finding.path], [rule],
                          proposal=str(issue), finding_ids=(finding.finding_id,))
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            put_back = remove_ledger_guards(connection, "guard_ticket_decision")
            _ = connection.execute("UPDATE tickets SET finding_ids='[]'")
            put_back()
            _ = connection.execute("UPDATE held_findings SET build_ticket=''")
        with mock.patch.object(style_proposals, "proposal_command"):
            code, output, errors = self.run_next()
        self.assertEqual(code, 0, errors)
        self.assertEqual(output.count("waiting 1: made before decisions; "
                                      + "drop it with style_ledger.py ticket drop, then run migrate\n"), 1)
        self.assertEqual([ticket["id"] for ticket in ledger.queued_tickets(ticket_owner_id("names"))], ["1"])
        opened = ledger.ticket_open(ticket_owner_id("names"))[0]
        self.assertNotEqual(opened["id"], "1")
        self.assertEqual(opened["finding_ids"], [finding.finding_id])

if __name__ == "__main__":
    _ = unittest.main()
