"""Refill shares immutable source evidence and invalidates mutable ledger evidence."""

from __future__ import annotations


import io
import unittest
from contextlib import redirect_stdout
from typing import final
from unittest import mock


from scripts.style import declarations
from scripts.style import approved_renames
from scripts.style import style_footprint
from scripts.style import style_ledger
from scripts.style import style_plan
from scripts.style import style_proposals
from scripts.style.style_plan_test_support import StylePlanFixture
from scripts.style.ledger_test_support import LedgerTestCase, PARENT_FILE, ticket_owner_id


@final
class RefillSpeedTests(LedgerTestCase):
    def test_distinct_item_bodies_share_source_tokens(self) -> None:
        source = "fn first() { one(); }\nfn second() { two(); }\n"
        items = declarations.read_declarations(source).declared_items
        expected = [declarations.read_declarations(source).item_body(item) for item in items]
        with mock.patch.object(style_footprint, "token_spans", wraps=style_footprint.token_spans) as reads:
            file = declarations.read_declarations(source)
            actual = [file.item_body(item) for item in file.declared_items]
            self.assertEqual(actual, expected)
            self.assertEqual(reads.call_count, 1)

    def test_rank_exemptions_share_binding_scan(self) -> None:
        ledger, findings = self.sites()
        reader = style_proposals.RankExemptions(ledger, ledger.synced_commit())
        expected = [True, True, True]
        with mock.patch.object(approved_renames, "_BindingScan", wraps=getattr(approved_renames, "_BindingScan")) as scans:
            self.assertEqual([reader.allows(finding, "names") for finding in findings], expected)
            self.assertEqual(scans.call_count, 1)

    def sites(self) -> tuple[style_ledger.Ledger, tuple[style_ledger.HeldFinding, ...]]:
        source = "fn work() {\n    let old = 791;\n    let second = 792;\n    let third = 793;\n}\n"
        ledger, rule, first = self.site_fixture(source=source, keep_ticket_open=True)
        others = tuple(ledger.hold(rule, PARENT_FILE, line, source.splitlines()[line - 1], "rename", name,
                                   "fresh", first.rule_blob, first.ticket)
                       for line, name in ((3, "second"), (4, "third")))
        ledger.ticket_drop(first.ticket)
        return ledger, (first, *others)

    def test_single_site_reads_load_built_findings_once(self) -> None:
        ledger, findings = self.sites()
        _ = self.built_finding(ledger, self.sources[1], "value", "renamed")
        tip = ledger.synced_commit()
        with mock.patch.object(ledger, "_rust_follow_rows", wraps=getattr(ledger, "_rust_follow_rows")) as reads:
            _ = ledger.finding_sites(findings, tip)
            for finding in findings:
                self.assertIsInstance(ledger.finding_site(finding, tip), style_ledger.UnchangedSite)
            self.assertEqual(reads.call_count, 1)

    def test_batched_sites_match_independent_single_reads(self) -> None:
        ledger, findings = self.sites()
        source = (self.repo / PARENT_FILE).read_text()
        tip = self.commit_tip(ledger, {PARENT_FILE: "// header\n" + source.replace("second = 792", "second = 999")})
        with style_ledger.Ledger(self.repo, ledger.database) as singles:
            expected = {finding.finding_id: singles.finding_site(finding, tip) for finding in findings}
        with mock.patch.object(ledger, "_rust_follow_rows", wraps=getattr(ledger, "_rust_follow_rows")) as reads:
            actual = ledger.finding_sites(findings, tip)
            self.assertEqual(actual, expected)
            self.assertEqual(reads.call_count, 1)
            self.assertEqual(ledger.finding_sites(findings, tip), expected)
            self.assertEqual(reads.call_count, 1)
        self.assertTrue(any(isinstance(site, style_ledger.UnchangedSite) for site in actual.values()))
        self.assertTrue(any(isinstance(site, style_ledger.NeedsJudgment) for site in actual.values()))
        with self.subTest("two judged commits"):
            _, (later_id,) = self.hold_parent(ledger, ((2, "fn work() {"),), before="work", after="task")
            first_anchor = ledger.finding_anchor(findings[0])
            later_anchor = ledger.finding_anchor(ledger.named_held((later_id,))[0])
            assert isinstance(first_anchor, style_ledger.FindingAnchor)
            assert isinstance(later_anchor, style_ledger.FindingAnchor)
            self.assertNotEqual(first_anchor.commit, later_anchor.commit)
            tip = self.commit_tip(ledger, {PARENT_FILE: "// latest header\n" + (self.repo / PARENT_FILE).read_text()})
            identities = (findings[0].finding_id, later_id, findings[1].finding_id)
            expected_outcomes: list[style_ledger.DeclarationOutcome] = []
            for identity in identities:
                with style_ledger.Ledger(self.repo, ledger.database) as single:
                    expected_outcomes.extend(single.declaration_reading((identity,), lambda _: True).outcomes)
            reading = ledger.declaration_reading(identities, lambda _: True)
            self.assertEqual(reading, style_ledger.DeclarationReading(tip, tuple(expected_outcomes)))
            self.assertEqual(ledger.declaration_reading(identities, lambda _: True), reading)

    def test_built_cache_observes_local_and_external_writes(self) -> None:
        ledger, findings = self.sites()
        tip = ledger.synced_commit()
        with mock.patch.object(ledger, "_rust_follow_rows", wraps=getattr(ledger, "_rust_follow_rows")) as reads:
            _ = ledger.finding_sites(findings, tip)
            _ = ledger.decline_findings([findings[0].finding_id], "no longer needed", style_ledger.WaiveByLedger())
            _ = ledger.finding_sites(findings[1:], tip)
            with style_ledger.Ledger(self.repo, ledger.database) as other:
                _ = other.decline_findings([findings[1].finding_id], "no longer needed", style_ledger.WaiveByLedger())
            _ = ledger.finding_sites(findings[2:], tip)
            self.assertEqual(reads.call_count, 3)
        current = ledger.named_held([finding.finding_id for finding in findings])
        evidence = ledger.finding_sites(current, tip)
        for finding in current[:2]:
            self.assertIsInstance(evidence[finding.finding_id], style_ledger.NeedsJudgment)


@final
class RefillWaitTests(StylePlanFixture):
    def test_changed_findings_share_one_file_wait(self) -> None:
        rule = self.rule("waiting-sites")
        _ = self.types_unit()
        source = self.sources[0]
        before = "unknown!(one);\nunknown!(two);\n"
        self.commit_files({source: before})
        issue, _ = self.judged_findings(rule, ((source, 1, "unknown!(one);"), (source, 2, "unknown!(two);")))
        self.commit_files({source: "unknown!(three);\nunknown!(four);\n"})
        output = self.refill_decisions()
        expected = f"waiting {issue}: {source} changed since it was judged (2 findings)"
        self.assertEqual(output.count(expected), 1)
        self.assertEqual(len(self.ledger().proposal_findings(issue)), 2)

    def test_build_turn_ignores_queued_rows_and_a_late_predecessor_merge(self) -> None:
        plan = self.modules_unit()
        structure = self.rule("structure", "tier: D\nfamily: modules\ninput_scope: file\n")
        build_rule = self.rule("build", "tier: C\nfamily: modules\ninput_scope: file\n")
        self.sync()
        read_path, structure_path, build_path, queued_path = self.sources
        _ = self.borrowing_decision(build_rule, "modules", build_path)
        self.finish_judging()
        self.record(structure, build_path, self.tip)
        ledger = self.ledger()
        owner = ticket_owner_id("modules")
        predecessor = ledger.next_ticket_id()
        ledger.ticket_add(predecessor, owner, "read", "modules", "crates/alpha", [read_path], [build_rule])
        ledger.ticket_assign(predecessor, "demo-style-modules")
        _ = ledger.ticket_base(predecessor)
        self.record(build_rule, read_path, self.tip, predecessor)
        ledger.ticket_checkpoint(predecessor, self.tip)
        last = ledger.next_ticket_id()
        ledger.ticket_add(last, owner, "structure", "modules", "crates/alpha", [structure_path], [structure],
                          cells=((structure, structure_path),))
        ledger.ticket_assign(last, "demo-style-modules")
        _ = ledger.ticket_base(last)
        self.record(structure, structure_path, self.tip, last)
        ledger.ticket_checkpoint(last, self.tip)
        _ = ledger.ticket_merge(predecessor)
        queued = ledger.next_ticket_id()
        ledger.ticket_add(queued, owner, "read", "modules", "crates/beta", [queued_path], [build_rule])

        output = io.StringIO()
        with mock.patch.object(style_proposals, "proposal_command"), redirect_stdout(output):
            code = style_plan.main(["next-phase", "--unit", "modules", "--plan", str(plan), "--repo", str(self.repo)])

        self.assertEqual(code, 0, output.getvalue())
        # Structure work is pending, so only a build turn can take the proposal.
        taken, = (ticket for ticket in ledger.ticket_open(owner) if ticket["state"] == "assigned")
        self.assertEqual((taken["kind"], taken["files"]), ("proposal", [build_path]))
        self.assertEqual(ledger.ticket_get(queued)["state"], "queued")


if __name__ == "__main__":
    _ = unittest.main()
