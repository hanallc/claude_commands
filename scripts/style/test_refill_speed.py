"""Refill shares immutable source evidence and invalidates mutable ledger evidence."""

from __future__ import annotations


import unittest
from typing import final
from unittest import mock


from scripts.style import declarations
from scripts.style import approved_renames
from scripts.style import style_footprint
from scripts.style import style_ledger
from scripts.style import style_proposals
from scripts.style.style_plan_test_support import StylePlanFixture
from scripts.style.ledger_test_support import LedgerTestCase, PARENT_FILE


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


if __name__ == "__main__":
    _ = unittest.main()
