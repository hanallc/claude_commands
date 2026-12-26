"""Proposal batches preserve findings and approved changes follow their ticket to completion."""

from __future__ import annotations

from scripts.style.style_reader_test_support import candidates, same_judgment
from scripts.production import list_records, list_settings, style_units
from scripts.agents import remote

from scripts.lib.fsync_test_support import disk_syncs_skipped
from scripts.lib.git_test_support import make_fixture_repository, pack_fixture_repository
from scripts.style.ledger_test_support import legacy_overlapping_tickets, run_import_check
from scripts.style.ledger_test_support import merged_not_built, remove_ledger_guards, ticket_owner_id

import errno
import io
import json
import os
import re
import resource
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import cast, final, override
from unittest import mock


from scripts.lib.python_startup.sitecustomize import STARTUP_FILES
from scripts.prioritize import renumber as ranking
from scripts.style import rules
from scripts.style import coverage_report
from scripts.style import style_finding, style_ledger, style_next_adapter
from scripts.style import live_proposals, style_proposals
from scripts.style import unit_plans
from scripts.style import add_style, style_config
from scripts.style.ledger_test_support import private_ticket_reader, write_style_units
from scripts.style import approved_renames
from scripts.style import style_rules
from scripts.production import footer_counts
from scripts.production import proposal_issue
from scripts.production import proposals_table
from scripts.production.issues import Issue, frontmatter, open_issues
from scripts.style.ledger_test_support import style_staff_fixture, style_unit_id
from scripts.style.style_proposals import FilingResult, proposal_command, renumber as renumber_issues
from scripts.production.staff_test_support import isolated_staff_file, recorded_unit, fixture_member, fixture_runtime_id
from scripts.lint.memory_test_support import config_environment
from scripts.production import record_store, staff, the_list, unit_names
from scripts.review_links import decision_items, review_items
from scripts.review_links.decision_items import file_proposal

from scripts.style.moved_proposals_test_support import configured_keeper, move_to_list, use_moved_route, write_old_decision

# Each crate declares the new name of the fixture rename, so a merge finds it applied, and still declares
# Size and Rate, so the renames of those variants are not applied.
APPLIED = "pub enum Kind { Count, Size, Rate }\n"

# A struct whose field a qualified rename names; the declaration step follows it when it moves.
PARENT = "pub struct Parent {\n    old: u32,\n}\n"

TEMPLATE = '''---
area: "[[{{AREA}}]]"
project: "[[{{PROJECT}}]]"
return:
  - "[[issues - {{SHORT}}.base]]"
  - "[[issues.base]]"
proposed_by: "{{PROPOSED_BY}}"
backlog_goal: "{{BACKLOG_GOAL}}"
backlog_alignment: "{{BACKLOG_ALIGNMENT}}"
backlog_impact: "{{BACKLOG_IMPACT}}"
backlog_urgency: "{{BACKLOG_URGENCY}}"
backlog_effort: "{{BACKLOG_EFFORT}}"
date_created: "[[{{DATE}}]]"
plan: "{{PLAN}}"
unit: "{{UNIT}}"
stage: backlog
status: open
tags: [issue]
---
'''


def prepare_stored_filing(root: Path, count: int) -> None:
    """Add filed findings whose source changed after the judgment."""
    fixture = StyleProposalsTests(methodName="runTest")
    fixture.root = root
    try:
        fixture.use_fixture()
        files = {f"alpha/src/batch_{index}.rs": "\n".join(
            f"pub fn item_{index}_{line}() -> u32 {{ 0 }}" for line in range(384)) + "\n"
            for index in range(count) if not (fixture.repo / f"alpha/src/batch_{index}.rs").is_file()}
        with fixture.ledger() as ledger:
            # Only the first declaration anchors a finding. The measured follow reads all 384 declarations.
            sites = tuple((path, 1, source.partition("\n")[0]) for path, source in files.items())
            _ = fixture.commit_tip(ledger, {path: text + "\n" for path, _, text in sites})
            _ = fixture.judge(ledger, sites, kind="restructure", before="return a constant", after="return the input")
            if len(fixture.file(ledger)) != 1:
                raise AssertionError("The fixture must file one batch")
            changes = {path: source.replace("{ 0 }", "{ 1 }", 1) for path, source in files.items()}
            _ = fixture.commit_tip(ledger, changes)
            ids = tuple(finding.finding_id for finding in style_proposals.unfiled_and_filed(ledger))
            if len(ids) != count:
                raise AssertionError(f"Expected {count} filed findings. Found {len(ids)}.")
            outcomes = ledger.declaration_reading(ids, style_proposals.approved_decision).outcomes
            if tuple(outcome.finding.finding_id for outcome in outcomes) != ids:
                raise AssertionError("The follow must read each filed finding")
    finally:
        _ = fixture.doCleanups()


def measure_stored_filing(root: Path) -> int:
    """Measure peak RSS in a fresh process that follows the filed findings."""
    with (mock.patch.object(style_rules, "NATE_STYLE_DIR", root / "nate_style"),
          style_ledger.open_ledger(root / "sample") as ledger, redirect_stdout(io.StringIO())):
        result = style_proposals.file_proposals(ledger, root / "vault/issues", "parent")
    if result != FilingResult((), ()):
        raise AssertionError(result)
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024


@final
class StyleProposalsTests(unittest.TestCase):
    def _preview_and_follow(self, database: Path, issues: tuple[Path, ...], *, interrupt: bool = False) -> str:
        """Return the preview. A full run prints the same text, and a run after an interrupted one finds no work."""
        initial = {path: path.read_bytes() for path in (database, *issues)}
        # The fixture shifts numeric settings. The installed reader uses protocol 1.
        with mock.patch.object(style_config, "reader_protocol", return_value=1):
            code, preview = self.follow("--dry-run")
            self.assertEqual(code, 0, preview)
            self.assertEqual({path: path.read_bytes() for path in initial}, initial, "a preview writes nothing")
            if interrupt:
                refresh = style_proposals.DecisionWriter.refresh

                def stop(writer: style_proposals.DecisionWriter, issue: Issue) -> None:
                    refresh(writer, issue)
                    raise KeyboardInterrupt

                with mock.patch.object(style_proposals.DecisionWriter, "refresh", stop), self.assertRaises(KeyboardInterrupt):
                    _ = self.follow()
                self.assertEqual(sum(path.read_bytes() != initial[path] for path in issues), 1)
            self.assertEqual(self.follow(), (0, "totals: follow 0, built 0, withdraw 0, left 0, kept 0, close 0\n"
                                             if interrupt else preview))
        return preview

    def test_ticket_migration_refusals_match(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            old = self.legacy_issue(ledger, "old", finding)
            other = self.legacy_issue(ledger, "other", self.hold(ledger, line=2))
            decision = self.proposals / style_proposals.batch_name(
                style_proposals.decision_key(finding, style_proposals.workspace_directories(ledger)))
            closed = f"close {old}: merged into {decision.name}"
            original = other.read_text()
            for case, identity, expected in (
                    ("unknown findings", "ffffffffffffffff", [
                        f"refused {other}: unknown findings", f"create {decision}", f"move 1 findings to {decision}", closed,
                        "totals: create 1, move 1, close 1, off-rule 0"]),
                    ("kept", finding.finding_id, [
                        f"kept {finding.finding_id}: filed, not filed to {other}", f"create {decision}",
                        f"move 2 findings to {decision}", closed, f"close {other}: merged into {decision.name}",
                        "totals: create 1, move 2, close 2, off-rule 0"]),
                    ("live build ticket", finding.finding_id, [
                        f"refused {old}: live build ticket 1 (queued)", f"refused {other}: live build ticket",
                        "totals: create 0, move 0, close 0, off-rule 0"])):
                if case == "live build ticket":
                    ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "alpha", [finding.path],
                                      [self.rename], proposal=str(old), finding_ids=(finding.finding_id,))
                _ = other.write_text(original.replace("style_findings: [", f"style_findings: [{identity}, "))
                with self.subTest(case=case):
                    self.assertEqual(self.migration_lines(ledger, dry_run=True), expected)

    def test_ticket_duplicate_tie_matches(self) -> None:
        with self.ledger() as ledger:
            issue, _, _ = self.bare_duplicate_decision(ledger)
            rows = ledger.proposal_findings(issue)
            qualified, = (row for row in rows if "::" in row.before)
            bare, = (row for row in rows if "::" not in row.before)
            lower = replace(qualified, line=3, finding_id="0000000000000000", rule=qualified.rule + "#uncovered")
            ledger.waive_held(bare.finding_id, style_ledger.WaiveByPerson("nate"))
            waived = replace(next(row for row in ledger.held_findings(style_ledger.AllHeldFindings()) if row.finding_id == bare.finding_id), finding_id="ffffffffffffffff")
            self.assertEqual(style_proposals.bare_duplicates((bare, waived), (qualified, lower)),
                             {bare.finding_id: lower.finding_id})

    def test_ticket_migration_resume_matches(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            old = self.legacy_issue(ledger, "old", finding)
            decision = self.proposals / style_proposals.batch_name(
                style_proposals.decision_key(finding, style_proposals.workspace_directories(ledger)))
            original = style_proposals.proposal_command

            def interrupt(*args: str) -> None:
                if args[0] == "close":
                    raise OSError("before close")
                original(*args)

            with (mock.patch.object(style_proposals, "proposal_command", side_effect=interrupt),
                  self.assertRaisesRegex(OSError, "before close")):
                _ = self.migration_lines(ledger, dry_run=False)
            expected = [f"move 0 findings to {decision}", f"close {old}: merged into {decision.name}",
                        "totals: create 0, move 0, close 1, off-rule 0"]
            self.assertEqual(self.migration_lines(ledger, dry_run=True), expected)
            self.assertEqual(self.migration_lines(ledger, dry_run=False), expected)
            self.assertEqual(frontmatter(old)["status"], ["closed"])

    def test_ticket_legacy_refile_matches(self) -> None:
        with self.ledger() as ledger:
            old, _, missing = self.closed_old_issue(ledger)
            with redirect_stdout(io.StringIO()) as output:
                _ = style_proposals.reopen(ledger, old, "parent", dry_run=True)
            decision = self.proposals / style_proposals.batch_name(
                style_proposals.decision_key(missing, style_proposals.workspace_directories(ledger)))
            expected = self.filed_again_line(decision, missing) + "\n"
            self.assertEqual(output.getvalue(), expected)
            self.assertEqual(self.reopen_output(ledger, old), expected)

    def test_ticket_migration_and_duplicates_match(self) -> None:
        with self.ledger() as ledger:
            decision, qualified, bare = self.bare_duplicate_decision(ledger)
            duplicate = self.hold(ledger, line=3, before="Value", after="Count")
            moved = self.hold(ledger, line=4, before="Kind::Size", after="Kind::Length")
            old = self.legacy_issue(ledger, "old", duplicate, moved)
            before = self.written(ledger)
            with redirect_stdout(io.StringIO()) as preview:
                style_proposals.migrate(ledger, self.proposals, "parent", dry_run=True)
                self.assertEqual(style_proposals.drop_duplicates(ledger, dry_run=True), ())
            self.assertEqual(preview.getvalue(),
                             f"move 1 findings to {decision}\n"
                             + f"drop {duplicate.finding_id} in {decision}: duplicate of {qualified.finding_id}\n"
                             + f"close {old}: merged into {decision.name}\ntotals: create 0, move 1, close 1, off-rule 0\n"
                             + f"drop {bare.finding_id} in {decision}: duplicate of {qualified.finding_id}\n"
                             + "totals: drop 1, skipped 0\n")
            self.assertEqual(self.written(ledger), before, "a preview writes nothing")
            with redirect_stdout(io.StringIO()):
                style_proposals.migrate(ledger, self.proposals, "parent")
                self.assertEqual(style_proposals.drop_duplicates(ledger, dry_run=False), ())
            self.assertEqual(frontmatter(old)["status"], ["closed"])
            self.assertEqual({row.finding_id for row in style_proposals.issue_findings(ledger, decision)},
                             {qualified.finding_id, moved.finding_id})

    def test_ticket_renamed_declaration_matches(self) -> None:
        with self.ledger() as ledger:
            finding, issue = self.renamed_parent(ledger)
            self.approve(issue)
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT.replace("Parent", "Renamed")})
        self.assertEqual(self._preview_and_follow(ledger.database, (issue,)),
                         f"built {finding.finding_id} {self.rename} alpha/src/a.rs:1: struct Parent renamed to Renamed "
                         + "in alpha/src/a.rs:1\ntotals: follow 0, built 1, withdraw 0, left 0, kept 0, close 0\n")
        with self.ledger() as current:
            self.assertEqual(current.proposal_findings(issue)[0].state, style_ledger.Built(issue))

    def test_ticket_removed_declaration_matches(self) -> None:
        path = "alpha/src/rate_limit/quotas.rs"
        parent = "alpha/src/rate_limit.rs"
        with self.ledger() as ledger:
            _ = self.commit_tip(ledger, {path: PARENT, parent: "mod quotas;\n"})
            finding, = self.judge(ledger, ((path, 1, "pub struct Parent {"),), before="quotas.rs",
                                   after="Rename quotas.rs to github.rs. Update the module declaration and re-exports in rate_limit/mod.rs.")
            issue = self.approved_decision(ledger, finding)
            tip = self.commit_tip(ledger, {path: None, parent: PARENT})
        with mock.patch.object(style_proposals, "_withdrawal_plan", wraps=cast(object, getattr(style_proposals, "_withdrawal_plan"))) as plan:
            output = self._preview_and_follow(ledger.database, (issue,))
            pending = {finding.finding_id: {"issue": str(issue), "reason": {"kind": "declaration_gone", "value": tip}}}
            self.assertEqual(plan.call_args_list, [mock.call(mock.ANY, pending)] * 2, "one plan for the preview and one for the run")
        identity, gone = finding.finding_id, f"declaration gone at {tip[:7]}"
        self.assertEqual(output, f"withdraw {identity} {self.rename} {path}:1: {path} {gone}\n"
                         + f"close {issue}: nothing left to build: withdrawn: {identity} ({gone})\n"
                         + "totals: follow 0, built 0, withdraw 1, left 0, kept 0, close 1\n")
        self.assertEqual(frontmatter(issue)["status"], ["closed"])

    def test_ticket_interrupted_refresh_matches(self) -> None:
        other = PARENT.replace("Parent", "Other")
        with self.ledger() as ledger:
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT, "beta/src/a.rs": other})
            first, second = self.judge(ledger, (("alpha/src/a.rs", 2, "old: u32,"), ("beta/src/a.rs", 2, "old: u32,")))
            issues = self.file(ledger)
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": "pub fn other() {}\n", "alpha/src/b.rs": PARENT,
                                          "beta/src/a.rs": "pub fn other() {}\n", "beta/src/b.rs": other})
        self.assertEqual(len(issues), 2)
        *moves, totals = self._preview_and_follow(ledger.database, issues, interrupt=True).splitlines()
        self.assertCountEqual(moves, [
            f"follow {first.finding_id} {self.rename} alpha/src/a.rs:2 -> alpha/src/b.rs:2: struct Parent",
            f"follow {second.finding_id} {self.rename} beta/src/a.rs:2 -> beta/src/b.rs:2: struct Other"])
        self.assertEqual(totals, "totals: follow 2, built 0, withdraw 0, left 0, kept 0, close 0")
        for issue in issues:
            self.assertIn("/src/b.rs:2", issue.read_text())

    def test_ticket_unresolved_completion_matches(self) -> None:
        with self.ledger() as ledger:
            first, second = self.hold(ledger), self.hold(ledger, line=2)
            issue = self.approved_decision(ledger, first, second)
            self.built_before_the_check(ledger, first)
            for reading in ("the first check", "a repeat, which reads the saved result"):
                with mock.patch.object(style_proposals, "close_finished_decision") as close:
                    style_proposals.complete(ledger)
                    self.assertEqual((close.call_count, frontmatter(issue)["status"]), (0, ["open"]),
                                     f"{reading} keeps the decision open")

    def test_ticket_person_verdicts_match(self) -> None:
        with self.ledger() as ledger:
            issue, applied, missing = self.built_decision(ledger, "alpha")
            checked = self.filed_again_line(issue, missing) + "\n"
            read = "in alpha/src/lib.rs by reviewer: a person read the code\n"
            for reading, expected in (
                    (style_proposals.PersonRead("reviewer", (), (applied.finding_id,)),
                     checked + f"applied {applied.finding_id} in {issue}: Kind::Value -> Kind::Count {read}"),
                    (style_proposals.PersonRead("reviewer", (missing.finding_id,), ()),
                     f"filed again {missing.finding_id} in {issue}: Kind::Size -> Kind::Length {read}"),
                    (style_proposals.CHECK_ONLY, checked), (style_proposals.PersonRead("reviewer", (), ()), checked)):
                with self.subTest(reading=reading), redirect_stdout(io.StringIO()) as output:
                    _ = style_proposals.reopen(ledger, issue, "parent", reading=reading, dry_run=True)
                    self.assertEqual(output.getvalue(), expected)

    def test_ticket_owned_decisions_match_in_date_order(self) -> None:
        with self.ledger() as ledger:
            issue = self.approved_decision(ledger, self.hold(ledger))
            fields = frontmatter(issue)
            items = [Issue(self.proposals / name, dict(fields, style_rule=[rule], date_created=[day]))
                     for name, rule, day in (("a.md", self.rename, "2026-02-01"), ("b.md", self.structure, "2026-01-01"),
                                             ("c.md", self.rename, "2026-01-02"))]
            with (mock.patch.object(style_proposals, "_open_store_issues", return_value=items),
                  mock.patch.object(style_proposals, "owned_decision_rules", return_value=frozenset({self.rename}))):
                self.assertEqual(style_proposals.approved_decisions(self.proposals, "names"), (items[2], items[0]))

    def test_ticket_missing_candidate_staff_matches(self) -> None:
        with self.ledger() as ledger:
            ticket = self.assign_ticket(ledger, "candidate")
            for line in (1, 2):
                ledger.record_candidate(ticket, "alpha/src/lib.rs", line, "Consider a new rule")
            with (redirect_stdout(io.StringIO()) as output,
                  mock.patch.object(ledger, "unit_name", side_effect=style_ledger.LedgerError("missing staff record"))):
                style_proposals.candidates(ledger)
            self.assertEqual(output.getvalue(), f"Consider a new rule\nanomaly: ticket {ticket}: missing staff record\n")

    def test_ticket_candidate_groups_and_approved_decisions_match(self) -> None:
        with self.ledger() as ledger:
            issue = self.approved_decision(ledger, self.hold(ledger))
            _ = self.hold(ledger, crate="beta")
            _ = self.file(ledger)
            ticket = self.assign_ticket(ledger, "candidate")
            ledger.record_candidate(ticket, "alpha/src/lib.rs", 2, "Consider a new rule")
            ledger.record_candidate(ticket, "beta/src/lib.rs", 3, "Consider a new rule")
            ledger.record_candidate(ticket, "beta/src/lib.rs", 4, "Another rule")
            with redirect_stdout(io.StringIO()) as output:
                style_proposals.candidates(ledger)
            self.assertEqual(output.getvalue(), f"Another rule\n  beta/src/lib.rs:4 — {ticket} (candidate)\n"
                             + f"Consider a new rule\n  alpha/src/lib.rs:2 — {ticket} (candidate)\n"
                             + f"  beta/src/lib.rs:3 — {ticket} (candidate)\n")
            self.assertEqual([item.path for item in style_proposals.approved_decisions(self.proposals, "names")], [issue])

    def test_ticket_reopen_and_completion_match_for_a_missing_rename(self) -> None:
        with self.ledger() as ledger:
            issue, _, missing = self.built_decision(ledger, "alpha")
            before = self.written(ledger)
            with (mock.patch.object(style_proposals, "close_finished_decision", return_value=False) as close,
                  redirect_stdout(io.StringIO()) as output):
                _ = style_proposals.reopen(ledger, issue, "parent", dry_run=True)
                style_proposals.complete(ledger)
            close.assert_called_once_with(ledger, issue)
            self.assertEqual(output.getvalue(), self.filed_again_line(issue, missing) + "\n")
            self.assertEqual(self.written(ledger), before, "a dry run writes nothing")

    def test_ticket_follow_matches_preview_and_refreshes_the_moved_issue(self) -> None:
        with self.ledger() as ledger:
            moved, issue, _ = self.moved_parent(ledger)
            before = issue.read_bytes()
            writer = style_proposals.decision_writer(ledger, self.proposals, "parent")

            def run(*, dry_run: bool) -> tuple[str, str]:
                with redirect_stdout(io.StringIO()) as output:
                    result = style_proposals.run_follow(writer, (moved,), dry_run=dry_run)
                    return output.getvalue(), style_proposals.follow_totals(result)

            expected = (f"follow {moved.finding_id} {self.rename} alpha/src/a.rs:2 -> alpha/src/b.rs:4: struct Parent\n",
                        "totals: follow 1, built 0, withdraw 0, left 0, kept 0, close 0")
            self.assertEqual(run(dry_run=True), expected)
            self.assertEqual(issue.read_bytes(), before, "a preview writes nothing")
            self.assertEqual(run(dry_run=False), expected)
            self.assertNotEqual(issue.read_bytes(), before)

    def test_withdrawal_previews_match_and_rust_closes_the_same_decision(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            issue, = self.file(ledger)
            blob = self.newer_rule_text()
            _ = self.newer_verdict(ledger, blob, "exception")
            writer = style_proposals.decision_writer(ledger, self.proposals, "parent")

            def run(*, dry_run: bool) -> str:
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(style_proposals.run_withdrawal(writer, dry_run=dry_run), ())
                    return output.getvalue()

            before = self.written(ledger)
            identity, changed = finding.finding_id, f"rule body changed to {blob[:8]}"
            expected = (f"withdraw {identity} {self.rename} alpha/src/lib.rs:1: {changed}\n"
                        + f"close {issue}: nothing left to build: withdrawn: {identity} ({changed})\n"
                        + "totals: withdraw 1, kept 0, close 1\n")
            self.assertEqual(run(dry_run=True), expected)
            self.assertEqual(self.written(ledger), before, "a preview writes nothing")
            self.assertEqual(run(dry_run=False), expected)
            self.assertEqual(frontmatter(issue)["status"], ["closed"])

    def test_proposal_ranks_and_sites_match_for_filed_and_unfiled_work(self) -> None:
        with self.ledger() as ledger:
            filed = self.hold(ledger, record=False)
            issue, = self.file(ledger)
            pending = self.hold(ledger, crate="beta", record=False)
            scopes: dict[rules.Family, unit_plans.PilotScope] = {
                "names": unit_plans.AllCrates(), "types": unit_plans.PilotCrates(frozenset({"alpha"}))}
            cells = tuple(style_ledger.Cell("types", item.path, item.path.split("/")[0], "C", "types", "stale")
                          for item in (filed, pending))
            work = style_proposals.ranked_work(ledger, cells, scopes)
            self.assertEqual(work.waits("names"), {filed.path: style_proposals.RankWait("names", filed.path, "types")},
                             "the stale types cell counts only in the pilot crate of its unit")
            with redirect_stdout(io.StringIO()) as output:
                style_proposals.sites(ledger, issue)
                print(style_proposals.proposed_ranking("rename", 4, "2"))
            self.assertEqual(output.getvalue(), f"{filed.finding_id} filed alpha/src/lib.rs:1\nBefore: Kind::Value\n"
                             + "After: Kind::Count\ngoal 2 · alignment ⭐⭐ · impact ⭐ · urgency ⭐ · effort ⭐⭐\n")

    def test_destinations_and_filing_match_on_the_same_tip(self) -> None:
        with self.ledger() as ledger:
            moved, _, tip = self.moved_parent(ledger)
            ready = self.hold(ledger, record=False)
            follow = style_proposals.FollowRun(style_ledger.DeclarationReading(tip, ()), (), ())
            decision = self.proposals / style_proposals.batch_name(
                style_proposals.decision_key(ready, style_proposals.workspace_directories(ledger)))

            def record(writer: style_proposals.DecisionWriter, key: style_proposals.DecisionKey,
                       items: tuple[style_ledger.HeldFinding, ...]) -> style_proposals.DecisionFiling:
                self.assertEqual(items, (ready,))
                return style_proposals.DecisionFiling(writer.proposals / style_proposals.batch_name(key),
                                                      style_proposals.JoinOpenDecision())

            with (mock.patch.object(style_proposals, "run_follow", return_value=follow),
                  mock.patch.object(style_proposals, "run_withdrawal", return_value=()),
                  mock.patch.object(style_proposals, "file_decision", side_effect=record)):
                self.assertEqual(style_proposals.MovedSites(ledger, tip).destinations((moved,)),
                                 {moved.finding_id: "alpha/src/b.rs"})
                self.assertEqual(self.file(ledger), (decision,))

    def test_filing_sites_match_on_one_snapshot(self) -> None:
        with self.ledger() as ledger:
            moved, _, _ = self.moved_parent(ledger)
            path = "alpha/src/gone.rs"
            _ = self.commit_tip(ledger, {path: "pub fn omitted() {}\n"})
            gone, = self.judge(ledger, ((path, 1, "pub fn omitted() {}"),),
                               kind="restructure", before="old layout", after="new layout")
            tip = self.commit_tip(ledger, {path: None})
            legacy = self.hold(ledger, record=False)
            ids = (moved.finding_id, gone.finding_id, legacy.finding_id)
            findings = ledger.named_held(ids)
            revision = ledger.selection_revision()

        with self.ledger() as reader:
            sites = reader.finding_sites(findings, tip)
            for finding in findings:
                self.assertEqual(reader.finding_site(finding, tip), sites[finding.finding_id],
                                 "one finding and a batch give the same site")
            self.assertEqual(reader.named_held(ids), findings)
            self.assertEqual(reader.selection_revision(), revision)
        site = sites[moved.finding_id]
        assert isinstance(site, style_ledger.UnchangedSite)
        self.assertEqual((site.path, site.line), ("alpha/src/b.rs", 4))
        self.assertEqual(sites[gone.finding_id],
                         style_ledger.NeedsJudgment("existing declaration proof refused this transition"))
        self.assertEqual(sites[legacy.finding_id], style_ledger.FilingEligibleWithoutHistory("alpha/src/lib.rs", 1))

    def test_filing_sites_check_the_rust_snapshot_before_reuse(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger, record=False)
            revision = ledger.selection_revision()
            row: dict[str, object] = {
                "id": finding.finding_id, "status": "needs_judgment", "reason": "no judging ticket for source anchor",
                "declaration": {"status": "declaration_not_read"},
                "site_evidence": {"status": "filing_eligible_without_history", "path": finding.path, "line": finding.line},
            }
            reply = style_finding.FindingReplies(self.tip, {"revision": revision}, (row,))
            with mock.patch.object(style_finding, "follow_proofs", return_value=reply) as proofs:
                self.assertEqual(ledger.finding_sites((), self.tip), {})
                self.assertTrue(style_proposals.judged_at_current_file(ledger, finding, self.tip))
                self.assertTrue(style_proposals.judged_at_current_file(ledger, finding, self.tip))
                proofs.assert_called_once()
                _ = self.hold(ledger, line=2, record=False)
                with self.assertRaises(style_ledger.ChangedBeforeLock):
                    _ = ledger.finding_site(finding, self.tip)
                proofs.return_value = replace(reply, tip="different", revision={"revision": ledger.selection_revision()})
                with self.assertRaises(style_ledger.ChangedBeforeLock):
                    _ = ledger.finding_site(finding, self.tip)

    def test_follow_and_withdraw_proofs_match_on_one_snapshot(self) -> None:
        with self.ledger() as ledger:
            moved, _, _ = self.moved_parent(ledger)
            disappearing = "alpha/src/gone.rs"
            source = "pub fn omitted() {}\n"
            _ = self.commit_tip(ledger, {disappearing: source, "alpha/src/unchanged.rs": source})
            gone, = self.judge(ledger, ((disappearing, 1, source.strip()),),
                               kind="restructure", before="old layout", after="new layout")
            tip = self.commit_tip(ledger, {disappearing: None})
            before = self.written(ledger)
        def follow(*options: str) -> tuple[int, str]:
            with (redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                code = style_proposals.main(["follow", "--repo", str(self.repo), "--proposals", str(self.proposals), *options])
            self.assertEqual(code, 0, errors.getvalue())
            return code, output.getvalue()

        expected = follow("--dry-run")
        *moves, totals = expected[1].splitlines()
        followed, withdrawn = sorted(moves)
        self.assertEqual(followed, f"follow {moved.finding_id} {self.rename} alpha/src/a.rs:2 -> alpha/src/b.rs:4: struct Parent")
        self.assertTrue(withdrawn.startswith(f"withdraw {gone.finding_id} {self.rename} {disappearing}:1: "
                                             + f"fn omitted declaration gone at {tip[:7]}"), withdrawn)
        self.assertEqual(totals, "totals: follow 1, built 0, withdraw 1, left 0, kept 0, close 0")
        with self.ledger() as ledger:
            self.assertEqual(self.written(ledger), before, "a preview writes nothing")
        self.assertEqual(follow(), expected)
        with self.ledger() as ledger:
            rows = {finding.finding_id: finding for finding in ledger.named_held((moved.finding_id, gone.finding_id))}
            self.assertEqual(rows[moved.finding_id].path, "alpha/src/b.rs")
            self.assertIsInstance(rows[gone.finding_id].state, style_ledger.Withdrawn)

    root: Path = Path()
    repo: Path = Path()
    catalog: Path = Path()
    proposals: Path = Path()
    template: Path = Path()
    tip: str = ""
    rename: str = "global:rust/names.md"
    structure: str = "global:rust/modules.md"
    propose: str = "global:rust/propose.md"
    calls: list[tuple[str, ...]] = []

    template_repo: Path = Path()
    template_tip: str = ""
    fixture_seed: Path = Path()
    seed_root: Path = Path()

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        _ = cls.enterClassContext(disk_syncs_skipped())
        cls.template_repo = Path(cls.enterClassContext(tempfile.TemporaryDirectory())) / "sample"
        fixture = cls(methodName="runTest")
        fixture.repo = cls.template_repo
        # Match setUp's isolated Git configuration while building the class template.
        with mock.patch.dict(os.environ, {"HOME": str(cls.template_repo.parent)}):
            make_fixture_repository(cls.template_repo, "Proposal tests", "proposals@example.invalid")
            fixture.write("Cargo.toml", '[workspace]\nmembers = ["alpha", "beta"]\n')
            for crate in ("alpha", "beta"):
                fixture.write(f"{crate}/Cargo.toml", f'[package]\nname = "{crate}"\nversion = "0.1.0"\n')
                fixture.write(f"{crate}/src/lib.rs", APPLIED + "fn value() -> u32 { 1 }\n")
            _ = fixture.git("add", "--all")
            _ = fixture.git("commit", "-qm", "Workspace")
            cls.template_tip = fixture.git("rev-parse", "HEAD")

        cls.fixture_seed = Path(cls.enterClassContext(tempfile.TemporaryDirectory())) / "seed"
        try:
            fixture.prepare_fixture()
            cls.seed_root = fixture.root
            _ = shutil.copytree(fixture.root, cls.fixture_seed, symlinks=True)
        finally:
            fixture.doCleanups()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = shutil.copytree(self.fixture_seed, self.root, symlinks=True, dirs_exist_ok=True)
        staff_file = self.root / "staff.json"
        _ = staff_file.write_text(staff_file.read_text().replace(str(self.seed_root), str(self.root)))
        self.use_fixture()

    def use_fixture(self) -> None:
        """Bind the independent fixture copy to this test."""
        _ = self.enterContext(mock.patch.object(Path, "home", return_value=self.root))
        self.repo = self.root / "sample"
        self.catalog = self.root / "nate_style/rust"
        self.proposals = self.root / "vault/issues"
        self.template = self.root / "issue.yaml"
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.root),
            "SHOWRUNNER_STATE_DIR": str(self.root / "showrunner-state"),
            "STYLE_LEDGER_STATE_DIR": str(self.root / "state"),
            "STYLE_HISTORY_NATE_STYLE_DIR": str(self.catalog.parent),
        })))
        _ = self.enterContext(mock.patch.object(style_rules, "NATE_STYLE_DIR", self.catalog.parent))
        _ = self.enterContext(private_ticket_reader())
        self.tip = self.template_tip
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        _ = self.enterContext(mock.patch("scripts.review_links.decision_items.file_proposal"))
        self.calls = []
        _ = self.enterContext(mock.patch.object(style_proposals, "proposal_command", side_effect=self.issue_command))
        _ = self.enterContext(mock.patch.object(style_proposals, "renumber"))

    def prepare_fixture(self) -> None:
        """Build the complete initial state once through the real writers."""
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.use_fixture()
        _ = shutil.copytree(self.template_repo, self.repo, symlinks=True)
        self.catalog.mkdir(parents=True)
        _ = self.enterContext(style_staff_fixture(self.root, self.repo))
        _ = self.template.write_text(TEMPLATE)
        _ = self.git("branch", "style/main")
        for name, metadata in (("names", "tier: C\nfamily: names\ninput_scope: file\n"),
                               ("modules", "tier: D\nfamily: modules\ninput_scope: crate\n"),
                               ("propose", "tier: C\nfamily: names\ninput_scope: file\nmode: propose\n")):
            _ = (self.catalog / (name + ".md")).write_text("---\n" + metadata + "---\n# Rule\n")
        with self.ledger() as ledger:
            ledger.set_tip(self.tip, "style/main")
        for root, origin in ((self.repo, "git@github.com:example/sample.git"),
                             (self.catalog.parent, "https://github.com/example/nate_style.git")):
            if root != self.repo:
                _ = self.git_at(root, "init", "-q", "--initial-branch=main", "--template=")
            _ = self.git_at(root, "remote", "add", "origin", origin)
            if root != self.repo:
                _ = self.git_at(root, "config", "user.name", "Rule tests")
                _ = self.git_at(root, "config", "user.email", "rules@example.invalid")
                _ = self.git_at(root, "add", "--all")
                _ = self.git_at(root, "commit", "-qm", "Rules")
            _ = self.git_at(root, "update-ref", "refs/remotes/origin/main", self.git_at(root, "rev-parse", "HEAD"))
            # All refs are local; no test contacts the fake origin.
            _ = self.git_at(root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
            pack_fixture_repository(root)
        for name in ("parent", "sample-style"):
            owner = fixture_member("showrunner", name=name)
            if name == "sample-style":
                for unit in ("names", "types", "modules"):
                    _ = fixture_member("unit", name=unit_names.name(unit), parent=owner.id)

    def ledger(self) -> style_ledger.Ledger:
        return style_ledger.open_ledger(self.repo)

    def test_rank_source_git_failures_are_not_cached_as_absence(self) -> None:
        with self.ledger() as ledger:
            reader = style_proposals.RankExemptions(ledger, self.tip)
            for code in (errno.EMFILE, errno.ENOENT):
                with self.subTest(errno=code):
                    failure = OSError(code, "PRIVATE launch failure")
                    with mock.patch.object(subprocess, "run", side_effect=failure):
                        with self.assertRaises(style_ledger.GitReadFailed) as refused:
                            _ = reader.source("src/missing.rs")
                    self.assertIs(refused.exception.__cause__, failure)
                    self.assertEqual(reader.sources, {})
            self.assertEqual(reader.source("src/missing.rs"), "")
            self.assertEqual(reader.sources, {"src/missing.rs": ""})

    def test_start_uses_the_issue_writer_without_a_subprocess(self) -> None:
        issue = self.root / "started.md"
        _ = issue.write_text("---\nstatus: open\nstage: backlog\nreview_state: waiting\n---\n# Decision\n")
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("start launched a subprocess")):
            proposal_command("start", str(issue))
            before = record_store.file_stamp(issue)
            proposal_command("start", str(issue))
            self.assertEqual(record_store.file_stamp(issue), before)
        fields = frontmatter(issue)
        self.assertEqual(fields["stage"], ["active"])
        self.assertNotIn("review_state", fields)

    def test_mac_decision_writes_go_through_the_issue_command(self) -> None:
        issue = Path.home() / "sample/issues/decision.md"
        done = subprocess.CompletedProcess([], 0, "list-report decision.md: unchanged\n", "")
        failed = subprocess.CompletedProcess([], 1, "", "natedev: timed out")
        with (mock.patch.object(staff, "is_owner", return_value=False),
              mock.patch.object(style_proposals, "proposal_command", proposal_command),
              mock.patch.object(subprocess, "run", side_effect=[done, done, failed]) as run):
            proposal_command("start", str(issue))
            style_proposals.confirm_list_report(issue, issue.parent, owner=None)
            with self.assertRaisesRegex(style_ledger.LedgerError, "timed out"):
                style_proposals.confirm_list_report(issue, issue.parent, owner=None)
        report = ["list-report", "~/sample/issues/decision.md", "--folder", "~/sample/issues"]
        self.assertEqual([found.args[0][2:] for found in run.call_args_list],
                         [["start", "~/sample/issues/decision.md"], report, report])

    def test_proposal_blob_git_failures_are_not_absence(self) -> None:
        with self.ledger() as ledger:
            reader = style_proposals.GitProposalReader(ledger)
            for code in (errno.EMFILE, errno.ENOENT):
                with self.subTest(errno=code):
                    failure = OSError(code, "PRIVATE launch failure")
                    with mock.patch.object(subprocess, "run", side_effect=failure):
                        with self.assertRaises(style_ledger.GitReadFailed) as refused:
                            _ = reader.blob(self.tip, "src/missing.rs")
                    self.assertIs(refused.exception.__cause__, failure)
            self.assertEqual(reader.blob(self.tip, "src/missing.rs"), "")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True, check=True).stdout.strip()

    def git_at(self, root: Path, *args: str) -> str:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout.strip()

    def write(self, path: str, text: str) -> None:
        destination = self.repo / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        _ = destination.write_text(text)

    def issue_command(self, *args: str) -> None:
        self.calls.append(args)
        arguments = list(args)
        for flag in ("--showrunner", "--plan"):
            if flag in arguments:
                index = arguments.index(flag)
                del arguments[index:index + 2]
        args = tuple(arguments)
        command = [*args, "--template", str(self.template)] if args[0] == "create" else list(args)
        with redirect_stdout(io.StringIO()), mock.patch.object(proposal_issue, "calling_showrunner", return_value="parent"):
            result = proposal_issue.main(command)
        if result:
            raise style_ledger.LedgerError("stubbed issue command failed")

    def hold(self, ledger: style_ledger.Ledger, *, rule: str = "global:rust/names.md", crate: str = "alpha",
             line: int = 1, kind: style_ledger.FindingKind = "rename", record: bool = True,
             ticket: str = "outside", before: str = "Kind::Value", after: str = "Kind::Count",
             file: str = "lib.rs") -> style_ledger.HeldFinding:
        blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == rule)
        finding = ledger.hold(rule, f"{crate}/src/{file}", line, f"site {line}", kind, before, after, blob, ticket)
        if record:
            ledger.record(rule, finding.path, self.tip, blob, "held", ticket=ticket, worker="test",
                          input_scope=style_ledger.DeclaredInputScope.RULE)
        return finding

    def file(self, ledger: style_ledger.Ledger) -> tuple[Path, ...]:
        with redirect_stdout(io.StringIO()):
            return style_proposals.file_proposals(ledger, self.proposals, "parent").filed

    def assign_ticket(self, ledger: style_ledger.Ledger, unit: str) -> str:
        ticket = ledger.next_ticket_id()
        ledger.ticket_add(ticket, ticket_owner_id(unit), "read", "names", "alpha", ["alpha/src/lib.rs"], [self.rename])
        ledger.ticket_assign(ticket, "main")
        return ticket

    def hold_root_structure(self, ledger: style_ledger.Ledger, count: int) -> None:
        self.write("Cargo.toml", (self.repo / "Cargo.toml").read_text()
                   + '[package]\nname = "root-package"\nversion = "0.1.0"\n')
        self.write("src/lib.rs", "fn root() {}\n")
        _ = self.git("add", "--all")
        _ = self.git("commit", "-qm", "Root package")
        self.tip = self.git("rev-parse", "HEAD")
        ledger.set_tip(self.tip, "style/main")
        blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == self.structure)
        for line in range(1, count + 1):
            _ = ledger.hold(self.structure, "src/lib.rs", line, f"root site {line}", "rename",
                            "before", "after", blob, "outside")

    def ranked_issue(self, name: str, goal: str, *, project: str = "sample",
                     status: str = "open", tags: str = "issue") -> None:
        self.proposals.mkdir(parents=True, exist_ok=True)
        _ = (self.proposals / (name + ".md")).write_text(
            f'---\nproject: "[[{project}]]"\nbacklog_goal: "{goal}"\nstatus: {status}\ntags: [{tags}]\n---\n')

    def test_decision_reuses_its_key_and_keeps_an_approval_for_later_findings(self) -> None:
        with self.ledger() as ledger:
            first = self.hold(ledger)
            issue = self.file(ledger)[0]
            self.assertNotIn("style_findings", frontmatter(issue))
            self.assertEqual(frontmatter(issue)["style_rule"], [self.rename])
            self.assertEqual(self.file(ledger), ())
            self.issue_command("approve", str(issue), "--by", "user", "--showrunner", "parent", "--unit", "names",
                               "--plan", "docs/units/names-unit.md")
            later = self.hold(ledger, line=2)
            self.assertEqual(self.file(ledger), (issue,))
            self.assertEqual(len(tuple(self.proposals.glob("*.md"))), 1)
            self.assertEqual(frontmatter(issue)["style_count"], ["2"])
            self.assertNotIn("plan", frontmatter(issue))
            self.assertEqual({finding.finding_id for finding in ledger.proposal_findings(issue)},
                             {first.finding_id, later.finding_id})
            self.assertEqual(tuple(item.path for item in style_proposals.approved_decisions(self.proposals, "names")), (issue,))

    def test_f066_style_readers_keep_decisions_in_the_former_folder(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            issue, = self.file(ledger)
            owner = next(row for row in staff.snapshot().find(kind="showrunner") if row.name == "sample-style")
            assert isinstance(owner.doc, staff.LiveDoc)
            current = self.proposals.with_name("new-issues")
            current.mkdir()
            _ = owner.doc.path.write_text(owner.doc.path.read_text() + f"\n- **Proposals:** {current}\n")
            registry = record_store.state_root() / "review-folders" / owner.id / "proposal.json"
            registry.parent.mkdir(parents=True, exist_ok=True)
            _ = registry.write_text(json.dumps([str(self.proposals)]))
            _ = issue.write_text(re.sub(r"Proposed ranking: .*", "Proposed ranking: ", issue.read_text()))
            with redirect_stdout(io.StringIO()):
                style_proposals.rank_proposals(ledger, current)
            self.assertRegex(issue.read_text(), r"Proposed ranking: goal ")
            _ = proposal_issue.approve(issue, {"unit": "names"}, "user", owner.name, date(2026, 11, 17))
            with mock.patch.object(style_proposals, "owned_decision_rules", return_value=frozenset({self.rename})):
                self.assertEqual([decision.path for decision in style_proposals.approved_decisions(current, "names")], [issue])
            late = self.hold(ledger, line=2)
            ledger.file_held(late.finding_id, issue)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(style_proposals.file_proposals(ledger, current, "parent").filed, ())
            self.assertEqual(frontmatter(issue)["style_count"], ["2"])

    def configure_list_keeper(self) -> staff.StaffRow:
        configuration = self.root / "list-config"
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, config_environment(configuration))))
        return configured_keeper()

    def test_long_actions_load_modules_before_the_ledger(self) -> None:
        _ = self.configure_list_keeper()
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            ledger.waive_held(finding.finding_id, style_ledger.WaiveByUnit(finding.ticket))
        folder = ("--proposals", str(self.proposals))
        for action in (
            ("held", "replace", "--id", finding.finding_id, "--after", "Kind::Count"),
            ("follow", *folder), ("withdraw", *folder), ("file", *folder, "--parent", "parent"),
            ("held", "built", "--id", finding.finding_id, "--commit", self.tip),
            ("complete",), ("reopen", "--all"),
            ("held", "add", "--rule", finding.rule, "--rule-blob", finding.rule_blob, "--ticket", "outside",
             "--path", "beta/src/lib.rs", "--line", "1", "--text", "site", "--kind", "rename",
             "--before", "Kind::Value", "--after", "Kind::Count"),
        ):
            if action[:2] == ("held", "built"):
                issue, = self.proposals.glob("*.md")
                self.approve(issue)
            with self.subTest(action=action[:2]):
                run = run_import_check(self.repo, *action)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def moved_decision(self, ledger: style_ledger.Ledger, finding: style_ledger.HeldFinding, keeper: staff.StaffId,
                       owner: staff.StaffId) -> tuple[Path, Path]:
        """Move the decision file of a finding to its List item. The ledger keeps the path of the file."""
        path = self.root / "rust/hanadocs/issues/names.md"
        write_old_decision(path, owner, f"style_rule: {finding.rule}", f"style_rule_blob: {finding.rule_blob}", "style_crate: alpha")
        ledger.file_held(finding.finding_id, path)
        item, = move_to_list((path,), owner, keeper)
        return path, item

    def test_a_style_command_on_the_mac_reads_the_proposals_of_natedev(self) -> None:
        keeper = self.configure_list_keeper().id
        owner = proposal_issue.staff_reference("sample-style", "showrunner").id
        unit = proposal_issue.staff_reference("names", "unit").id
        fake, answer = self.root / "ssh", self.root / "answer.json"
        _ = fake.write_text("""#!/bin/sh
if [ "$OFFLINE" = yes ]; then echo "natedev unavailable" >&2; exit 255; fi
cat "$ANSWER"
""")
        fake.chmod(0o700)
        supplied: list[dict[str, live_proposals.SuppliedProposal]] = []

        def plan(_pending: object, *arguments: str) -> dict[str, object]:
            text = Path(arguments[arguments.index("--proposals") + 1]).read_text()
            supplied.append(cast(dict[str, live_proposals.SuppliedProposal], json.loads(text)))
            return {"schema": 1, "closes": [], "refreshes": []}

        with self.ledger() as ledger:
            with redirect_stdout(io.StringIO()):
                path, _ = self.moved_decision(ledger, self.hold(ledger), keeper, owner)
                _ = proposal_issue.approve(path, {"unit": "names"}, "user", owner, date(2026, 12, 24))
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(live_proposals.main(["all"]), 0)
            self.assertEqual(list(cast(dict[str, object], json.loads(output.getvalue()))), ["~/rust/hanadocs/issues/names.md"])
            _ = answer.write_text(output.getvalue())
            # The Mac has a closed note and no route file.
            _ = path.write_text(path.read_text().replace("status: open", "status: closed"))
            list_settings.write_routes(list_records.folder(keeper), {list_settings.Family.PROPOSALS: list_settings.Route.SOURCE})
            writer = style_proposals.decision_writer(ledger, self.proposals, "parent")
            with (redirect_stdout(io.StringIO()), mock.patch.object(staff, "snapshot", return_value=staff.snapshot()),
                  mock.patch.object(staff, "is_owner", return_value=False),
                  # The ledger policy is not under test, and its tip read needs the Rust program.
                  mock.patch.object(ledger, "withdraw_superseded", return_value=style_ledger.Withdrawal((), ())),
                  mock.patch.object(style_proposals, "_proposal_request", new=plan),
                  mock.patch.dict(os.environ, {"ZONE_SSH": str(fake), "ANSWER": str(answer), "OFFLINE": "no"})):
                self.assertEqual(style_proposals.run_withdrawal(writer, dry_run=False), ())
                fields = supplied[0][str(path)]["fields"]
                self.assertEqual((fields["status"], fields["unit"]), (["open"], [unit]))
                os.environ["OFFLINE"] = "yes"
                with self.assertRaisesRegex(OSError, "natedev does not answer .natedev unavailable."):
                    _ = style_proposals.run_withdrawal(writer, dry_run=False)

    def test_each_proposal_read_on_the_mac_asks_natedev_one_time(self) -> None:
        keeper = self.configure_list_keeper().id
        owner = proposal_issue.staff_reference("sample-style", "showrunner").id
        source = {list_settings.Family.PROPOSALS: list_settings.Route.SOURCE}
        asked: list[str] = []

        def natedev(_script: str, arguments: list[str]) -> subprocess.CompletedProcess[str]:
            with closing(sqlite3.connect(ledger.database, timeout=0)) as other:
                try:
                    _ = other.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as error:
                    self.fail(f"proposal request blocked a second writer: {error}")
            asked.append(arguments[0])
            use_moved_route(keeper)
            try:
                with redirect_stdout(io.StringIO()) as output, mock.patch.object(staff, "is_owner", return_value=True):
                    code = live_proposals.main(arguments)
            finally:
                list_settings.write_routes(list_records.folder(keeper), source)
            return subprocess.CompletedProcess(arguments, code, output.getvalue(), "")

        with self.ledger() as ledger:
            finding = self.hold(ledger)
            with redirect_stdout(io.StringIO()):
                path, item = self.moved_decision(ledger, finding, keeper, owner)
                _ = proposal_issue.approve(path, {"unit": "names"}, "user", owner, date(2026, 12, 24))
            # The Mac has a closed note and no route file.
            _ = path.write_text(path.read_text().replace("status: open", "status: closed"))
            list_settings.write_routes(list_records.folder(keeper), source)
            key = style_proposals.DecisionKey(finding.rule, "alpha", finding.rule_blob)
            absent = path.with_name("absent.md")
            ledger.file_held(self.hold(ledger, line=2).finding_id, absent)
            with mock.patch.object(staff, "is_owner", return_value=False), mock.patch.object(staff, "owner_read", new=natedev):
                decisions: dict[Path, style_units.DecisionFamily | style_units.DecisionFileMissing] = {}
                _ = style_units.read_snapshot(ledger.database, datetime.now(), path.parent, decisions)
                self.assertEqual(asked, ["records"])
                family = decisions[path]
                assert isinstance(family, style_units.DecisionFamily)
                self.assertTrue(family.approved)
                self.assertIsInstance(decisions[absent], style_units.DecisionFileMissing)
                asked.clear()
                self.assertEqual(live_proposals.read_proposal(path).value("status"), "open")
                reader = live_proposals.ProposalReader((path, item, absent))
                self.assertEqual([reader.exists(issue) for issue in (path, item, absent)], [True, True, False])
                self.assertEqual(style_proposals.ledger_path(reader.read(item)), path)
                with self.assertRaises(FileNotFoundError):
                    _ = reader.read(absent)
                self.assertEqual(asked, ["records"] * 2)
                listed, = live_proposals.proposal_store_issues(path.parent, owner=owner)
                self.assertEqual((listed.path, listed.value("status"), "body" in listed.fields), (path, "open", False))
                missing = replace(key, crate="beta")
                found = style_proposals.find_decisions(path.parent, (key, missing), owner=owner)
                self.assertEqual(found[key], path)
                self.assertIsInstance(found[missing], proposal_issue.DecisionNotFiled)
                self.assertEqual(asked, ["records"] * 2 + ["store", "find"])
                approved = style_proposals.approval_check(lambda: (path, absent))
                self.assertEqual([approved(path), approved(absent), approved(path)], [True, False, True])
                self.assertEqual(asked, ["records"] * 2 + ["store", "find", "records"])
                self.assertFalse(live_proposals.ProposalReader(()).exists(path))
                self.assertEqual(len(asked), 5)

    def test_long_actions_load_the_modules_of_the_moved_route_before_the_ledger(self) -> None:
        keeper = self.configure_list_keeper().id
        owner = proposal_issue.staff_reference("sample-style", "showrunner").id
        with self.ledger() as ledger, redirect_stdout(io.StringIO()):
            finding = self.hold(ledger)
            path, _ = self.moved_decision(ledger, finding, keeper, owner)
            _ = self.hold(ledger, line=2)
        folder = ("--proposals", str(path.parent))
        for action in (
            ("follow", *folder), ("withdraw", *folder), ("file", *folder, "--parent", owner), ("reopen", "--all"),
            ("held", "built", "--id", finding.finding_id, "--commit", self.tip), ("complete",),
        ):
            if action[:2] == ("held", "built"):
                _ = proposal_issue.approve(path, {"unit": "names"}, "user", owner, date(2026, 11, 17))
            with self.subTest(action=action[:2]):
                run = run_import_check(self.repo, *action)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_style_retry_files_the_missing_list_report_before_the_finding(self) -> None:
        keeper = self.configure_list_keeper()
        with (self.ledger() as ledger,
              mock.patch.object(decision_items, "file_proposal", new=file_proposal),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            finding = self.hold(ledger)
            with mock.patch.object(the_list, "file_report", side_effect=OSError("The List save failed.")):
                first = style_proposals.file_proposals(ledger, self.proposals, "parent")
            self.assertFalse(first.filed)
            self.assertEqual(len(first.skipped), 1)
            issue, = self.proposals.glob("*.md")
            self.assertFalse(the_list.records(keeper.id))
            self.assertFalse(ledger.proposal_findings(issue))

            self.assertEqual(self.file(ledger), (issue,))
            self.assertEqual(self.file(ledger), ())
            self.assertEqual(list(self.proposals.glob("*.md")), [issue])
            filed, = ledger.proposal_findings(issue)
            self.assertEqual(filed.finding_id, finding.finding_id)
            item, = the_list.records(keeper.id)
            assert isinstance(item.report, list_records.ListReport)
            self.assertEqual((item.report.kind, item.report.evidence_key),
                             (list_records.ReportKind.PROPOSAL, review_items.proposal_record_key(issue)))

    def test_style_filing_reopens_the_proposal_and_keeps_the_list_row_open(self) -> None:
        keeper = self.configure_list_keeper()
        with (self.ledger() as ledger,
              mock.patch.object(decision_items, "file_proposal", new=file_proposal)):
            first = self.hold(ledger)
            issue = self.approved_decision(ledger, first)
            self.built_before_the_check(ledger, first)
            self.issue_command("close", str(issue), "--reason", "built in 1")
            self.assertEqual(frontmatter(issue)["status"], ["closed"])
            item, = the_list.records(keeper.id)
            self.assertIs(item.state, list_records.ItemState.NEW)

            later = self.hold(ledger, line=2)
            self.assertEqual(self.file(ledger), (issue,))
            self.assertEqual(frontmatter(issue)["status"], ["open"])
            filed = next(finding for finding in ledger.proposal_findings(issue) if finding.finding_id == later.finding_id)
            self.assertEqual(filed.state, style_ledger.Filed(issue))
            saved, = the_list.records(keeper.id, include_closed=True)
            self.assertEqual(saved.id, item.id)
            self.assertIs(saved.state, list_records.ItemState.NEW)

    def test_f080_style_create_files_for_the_standing_production(self) -> None:
        with self.ledger() as ledger:
            members = staff.snapshot()
            owner = next(row for row in members.find(kind="showrunner") if row.name == "sample-style")
            other = next(row for row in members.find(kind="showrunner") if row.id != owner.id)
            caller = fixture_member("unit", name="caller", parent=other.id)
            finding = self.hold(ledger)
            writer = style_proposals.decision_writer(ledger, self.proposals, "parent")
            key = style_proposals.DecisionKey(finding.rule, "alpha", finding.rule_blob)
            with mock.patch.object(staff, "caller_identity", return_value=caller.current_session):
                path = writer.create(key, (finding,), {})
            self.assertEqual(frontmatter(path)["production_id"], [owner.id])
            self.assertEqual(frontmatter(path)["proposed_by"], [caller.id])
            self.assertEqual(style_proposals.find_decision(self.proposals, key, owner=owner.id), path)
            self.assertEqual(writer.create(key, (finding,), {}), path)
            self.assertEqual(list(self.proposals.glob("*.md")), [path])

    def test_f088_moved_unit_keeps_its_legacy_decision_in_the_registered_store(self) -> None:
        self.check_moved_unit_legacy_decision(registered=True)

    def test_f091_moved_unit_keeps_its_legacy_decision_in_the_documents_store(self) -> None:
        self.check_moved_unit_legacy_decision(registered=False)

    def check_moved_unit_legacy_decision(self, *, registered: bool) -> None:
        with self.ledger() as ledger:
            members = staff.snapshot()
            owner = next(row for row in members.find(kind="showrunner") if row.name == "sample-style")
            former = next(row for row in members.find(kind="showrunner") if row.id != owner.id)
            unit = next(row for row in members.find(kind="unit", parent=owner.id))
            former_store = self.root / "former" / "issues"
            archive = former_store / "archive"
            archive.mkdir(parents=True)
            registry = record_store.state_root() / "review-folders" / former.id / "proposal.json"
            if registered:
                registry.parent.mkdir(parents=True)
                _ = registry.write_text(json.dumps([str(former_store)]))
            else:
                former_doc = self.root / "former.md"
                _ = former_doc.write_text(f"- **Proposals:** {former_store}\n")
                _ = staff.set_doc(former.id, staff.LiveDoc(remote.local_machine(), former_doc))
                self.assertFalse(registry.exists())
            finding = self.hold(ledger)
            key = style_proposals.DecisionKey(finding.rule, "alpha", finding.rule_blob)
            legacy = archive / style_proposals.batch_name(key)
            original = (f"---\ntags: [issue, proposal, style]\nstatus: open\nproposed_by: {unit.id}\n"
                        f'proposal_id: P7\nstyle_rule: "{key.rule}"\nstyle_crate: {key.crate}\n'
                        f"style_rule_blob: {key.blob}\n---\nKeep this legacy decision.\n")
            _ = legacy.write_text(original)
            ordinary = former_store / "ordinary proposal.md"
            _ = ordinary.write_text(f"---\nstatus: open\ntags: [proposal]\nproposed_by: {unit.id}\n---\n")
            self.assertEqual(style_proposals.find_decision(self.proposals, key, owner=owner.id), legacy)
            self.assertEqual([issue.path for issue in proposal_issue.proposal_store_issues(
                self.proposals, owner=owner.id)], [legacy])
            writer = style_proposals.decision_writer(ledger, self.proposals, "parent")
            self.assertEqual(writer.create(key, (finding,), {}), legacy)
            self.assertEqual(style_proposals.find_decision(former_store, key, owner=former.id), legacy)
            self.assertEqual(legacy.read_text(), original)
            self.assertEqual(list(self.proposals.glob("*.md")), [])

    def test_f094_create_refuses_an_unreadable_former_production_document(self) -> None:
        members = staff.snapshot()
        owner = next(row for row in members.find(kind="showrunner") if row.name == "sample-style")
        former = next(row for row in members.find(kind="showrunner") if row.id != owner.id)
        unit = next(row for row in members.find(kind="unit", parent=owner.id))
        former_store = self.root / "former" / "issues"
        archive = former_store / "archive"
        archive.mkdir(parents=True)
        doc = self.root / "former.md"
        _ = doc.write_text(f"- **Proposals:** {former_store}\n")
        _ = staff.set_doc(former.id, staff.LiveDoc(remote.local_machine(), doc))
        legacy = archive / "legacy.md"
        original = (f"---\ntags: [issue, proposal, style]\nstatus: open\nproposed_by: {unit.id}\n"
                    "proposal_id: P7\nstyle_rule: names\nstyle_crate: alpha\n"
                    "style_rule_blob: blob\n---\nKeep this decision.\n")
        _ = legacy.write_text(original)
        requested = self.proposals / "decision.md"
        result = self.root / "filed-path"
        read = Path.read_text
        for failure in (PermissionError, FileNotFoundError):
            with self.subTest(failure=failure):
                attempted = False

                def fail_first_read(path: Path, *args: str, **kwargs: str) -> str:
                    nonlocal attempted
                    if path == doc and not attempted:
                        attempted = True
                        raise failure("Cannot read the former production document.")
                    return read(path, *args, **kwargs)

                with mock.patch.object(Path, "read_text", autospec=True, side_effect=fail_first_read):
                    with self.assertRaisesRegex(failure, "Cannot read the former production document"):
                        _ = proposal_issue.create(requested, "sample", "sample", unit.id, ["style"], "names",
                                                  "alpha", "blob", 1, "Details", self.template, date(2026, 11, 18),
                                                  initial_fields={}, owner=owner.id, result_file=result)
                self.assertFalse(result.exists())
                self.assertEqual(list(self.proposals.glob("*.md")), [])
                self.assertEqual(legacy.read_text(), original)

    def test_f097_create_refuses_the_first_failed_read_of_the_current_document(self) -> None:
        owner = next(row for row in staff.snapshot().find(kind="showrunner") if row.name == "sample-style")
        doc = self.root / "current.md"
        configured = self.root / "configured" / "proposals"
        archive = configured / "archive"
        archive.mkdir(parents=True)
        _ = doc.write_text(f"- **Proposals:** {configured}\n")
        _ = staff.set_doc(owner.id, staff.LiveDoc(remote.local_machine(), doc))
        legacy = archive / "legacy.md"
        original = (f"---\ntags: [issue, proposal, style]\nstatus: open\nproduction_id: {owner.id}\n"
                    "proposal_id: P7\nstyle_rule: names\nstyle_crate: alpha\n"
                    "style_rule_blob: blob\n---\nKeep this decision.\n")
        _ = legacy.write_text(original)
        result = self.root / "filed-path"
        read = Path.read_text
        attempted = False

        def fail_first_read(path: Path, *args: str, **kwargs: str) -> str:
            nonlocal attempted
            if path == doc and not attempted:
                attempted = True
                raise FileNotFoundError("Cannot read the current production document.")
            return read(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", autospec=True, side_effect=fail_first_read):
            with self.assertRaisesRegex(FileNotFoundError, "Cannot read the current production document"):
                _ = proposal_issue.create(self.proposals / "decision.md", "sample", "sample", owner.id,
                                          ["style"], "names", "alpha", "blob", 1, "Details", self.template,
                                          date(2026, 11, 18), initial_fields={}, owner=owner.id, result_file=result)
        self.assertFalse(result.exists())
        self.assertEqual(list(self.proposals.glob("*.md")), [])
        self.assertEqual(legacy.read_text(), original)

    def test_f084_style_reader_and_create_skip_another_proposers_archive(self) -> None:
        with self.ledger() as ledger:
            members = staff.snapshot()
            owner = next(row for row in members.find(kind="showrunner") if row.name == "sample-style")
            other = next(row for row in members.find(kind="showrunner") if row.id != owner.id)
            assert isinstance(owner.doc, staff.LiveDoc)
            archive = self.proposals.parent / proposal_issue.ARCHIVE
            archive.mkdir(parents=True)
            finding = self.hold(ledger)
            key = style_proposals.DecisionKey(finding.rule, "alpha", finding.rule_blob)
            legacy = archive / style_proposals.batch_name(key)
            original = (f"---\ntags: [issue, proposal, style]\nstatus: open\nproposed_by: {other.name}\n"
                        f'proposal_id: P7\nstyle_rule: "{key.rule}"\nstyle_crate: {key.crate}\n'
                        f"style_rule_blob: {key.blob}\n---\nThe other production decided.\n")
            _ = legacy.write_text(original)
            self.assertNotIn(legacy, [issue.path for issue in proposal_issue.proposal_store_issues(
                self.proposals, owner=owner.id)])
            self.assertIsInstance(style_proposals.find_decision(self.proposals, key, owner=owner.id),
                                  proposal_issue.DecisionNotFiled)
            filed, = self.file(ledger)
            self.assertEqual(filed.parent, self.proposals)
            self.assertEqual(frontmatter(filed)["production_id"], [owner.id])
            self.assertEqual(legacy.read_text(), original)

    def test_f077_shared_folder_selects_the_style_productions_decision(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            issue, = self.file(ledger)
            members = staff.snapshot()
            owner = next(row for row in members.find(kind="showrunner") if row.name == "sample-style"
                         and isinstance(row.doc, staff.LiveDoc))
            other = next(row for row in members.find(kind="showrunner") if row.id != owner.id)
            assert isinstance(owner.doc, staff.LiveDoc)
            current = self.proposals.with_name("shared")
            current.mkdir()
            _ = owner.doc.path.write_text(owner.doc.path.read_text() + f"\n- **Proposals:** {current}\n")
            other_doc = self.root / "docs" / "plans" / "another.md"
            other_doc.parent.mkdir(parents=True, exist_ok=True)
            _ = other_doc.write_text(f"- **Proposals:** {current}\n")
            other = replace(other, doc=staff.LiveDoc(remote.local_machine(), other_doc))
            shared = staff.StaffSnapshot((other, *(row for row in members.rows if row.id != other.id)))
            _ = proposal_issue.approve(issue, {"unit": "names"}, "user", owner.name, date(2026, 11, 17))
            fields = Issue(issue, frontmatter(issue))
            occupied = current / issue.name
            content, _ = proposal_issue.set_fields(issue.read_text(), {"production_id": other.id, "proposal_id": "P2"}, occupied)
            _ = occupied.write_text(content)
            with (mock.patch.object(staff, "snapshot", return_value=shared),
                  mock.patch.object(style_proposals, "owned_decision_rules", return_value=frozenset({self.rename}))):
                self.assertEqual([decision.path for decision in style_proposals.approved_decisions(current, "names")], [issue])
                filed: list[Path] = []
                created = proposal_issue.create(
                    occupied, "sample", "s", owner.name, ["style"], fields.value("style_rule"),
                    fields.value("style_crate"), fields.value("style_rule_blob"), 1, "Examples", self.template,
                    date(2026, 11, 17), initial_fields={}, filed_at=filed.append)
            self.assertFalse(created)
            self.assertEqual(filed, [issue])
            self.assertEqual(frontmatter(issue)["production_id"], [owner.id])
            self.assertEqual(occupied.read_text(), content)

    def test_refiling_writes_no_unchanged_decision_and_repairs_a_stale_count(self) -> None:
        with self.ledger() as ledger:
            _, _ = self.hold(ledger), self.hold(ledger, crate="beta")
            alpha, beta = self.file(ledger)
            before = {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in (alpha, beta)}
            calls = len(self.calls)
            self.assertEqual(self.file(ledger), ())
            self.assertEqual(len(self.calls), calls)
            self.assertEqual({path: (path.stat().st_mtime_ns, path.read_bytes()) for path in (alpha, beta)}, before)
            # A crash after the ledger move and before the refresh leaves the count stale.
            late = self.hold(ledger, line=2)
            ledger.file_held(late.finding_id, alpha)
            self.assertEqual(frontmatter(alpha)["style_count"], ["1"])
            self.assertEqual(self.file(ledger), ())
            self.assertEqual(len(self.calls), calls)
            self.assertEqual(frontmatter(alpha)["style_count"], ["2"])
            self.assertEqual((beta.stat().st_mtime_ns, beta.read_bytes()), before[beta])
            # A no-change run reads the rule list for the decisions and for the withdrawal check.
            # Its git work does not grow with the decisions.
            runs: list[int] = []
            for added in (False, True):
                if added:
                    _ = self.hold(ledger, rule=self.structure, kind="type", line=3)
                    _ = self.file(ledger)
                with (mock.patch.object(rules, "load_rules", wraps=rules.load_rules) as load,
                      mock.patch.object(subprocess, "run", wraps=subprocess.run) as run):
                    self.assertEqual(self.file(ledger), ())
                self.assertLessEqual(load.call_count, 2)
                commands = [cast(tuple[Sequence[str], ...], call.args)[0] for call in run.call_args_list]
                runs.append(sum(command[0] == "git" for command in commands))
            self.assertEqual(len(open_issues(self.proposals, "style")), 3)
            self.assertEqual(runs[1], runs[0])

    def test_declined_decision_waives_later_findings_with_the_stored_answer(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            issue = self.file(ledger)[0]
            style_proposals.decline(ledger, issue, "Keep these names")
            _ = self.hold(ledger, line=2)
            self.assertEqual(self.file(ledger), ())
            self.assertEqual(frontmatter(issue)["style_answer_words"], ["Keep these names"])
            self.assertEqual(len(ledger.held_findings(style_ledger.HeldFindingsInState("waived"))), 2)
            self.assertEqual(len(tuple(self.proposals.glob("*.md"))), 1)
            with closing(sqlite3.connect(ledger.database)) as connection:
                self.assertEqual(connection.execute("SELECT verdict_detail FROM judgments").fetchall(), [("Keep these names",)])

    def test_moved_decision_uses_the_item_for_completion_and_the_old_path_for_findings(self) -> None:
        keeper = self.configure_list_keeper().id
        owner = proposal_issue.staff_reference("sample-style", "showrunner").id
        with self.ledger() as ledger, redirect_stdout(io.StringIO()):
            finding = self.hold(ledger)
            path, item = self.moved_decision(ledger, finding, keeper, owner)
            original = path.read_bytes()
            self.assertEqual(style_proposals.decision_parent(proposal_issue.read_proposal(item)), "original")
            saved, = style_proposals.issue_findings(ledger, item)
            self.assertEqual(saved.finding_id, finding.finding_id)
            ledger.waive_held(finding.finding_id, style_ledger.WaiveByPerson("nate"))
            style_proposals.complete(ledger)
            self.assertNotEqual(list_records.load(keeper, item.stem).state, list_records.ItemState.CLOSED)
            _ = proposal_issue.approve(path, {"unit": "names"}, "user", owner, date(2026, 11, 17))
            decision = style_units.decision_family(path, {})
            assert isinstance(decision, style_units.DecisionFamily)
            self.assertTrue(decision.approved)
            style_proposals.complete(ledger)
            self.assertEqual(list_records.load(keeper, item.stem).state, list_records.ItemState.CLOSED)
            _ = proposal_issue.reopen(path, date(2026, 11, 18))
            self.assertNotEqual(list_records.load(keeper, item.stem).state, list_records.ItemState.CLOSED)
            read = proposal_issue.read_proposal

            def close_during_read(issue: Path, *, sources: list[Path] | None = None) -> Issue:
                decision = read(issue, sources=sources)
                if decision.value("status") == "open":
                    _ = the_list.close(keeper, item.stem, "Completed during the read", source="nate")
                return decision

            calls = len(self.calls)
            with mock.patch.object(proposal_issue, "read_proposal", close_during_read):
                style_proposals.complete(ledger)
            self.assertEqual(list_records.load(keeper, item.stem).state, list_records.ItemState.CLOSED)
            self.assertNotIn("close", [call[0] for call in self.calls[calls:]])
            self.assertEqual(path.read_bytes(), original)

    def test_ticket_refusal_keeps_a_finding_of_the_list_decision(self) -> None:
        self.standing_units("names")
        keeper = self.configure_list_keeper()
        use_moved_route(keeper.id)
        with self.ledger() as ledger, redirect_stdout(io.StringIO()):
            first, second = self.hold(ledger), self.hold(ledger, line=2)
            writer = style_proposals.decision_writer(ledger, self.proposals, "parent")
            key = style_proposals.DecisionKey(first.rule, "alpha", first.rule_blob)
            path = style_proposals.file_decision(writer, key, (first, second)).issue
            ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "alpha", [first.path], [self.rename],
                              proposal=str(path), finding_ids=(first.finding_id, second.finding_id))
            ledger.ticket_assign("1", "main")
            _ = ledger.ticket_refuse("1", (first.finding_id,), "nate", "Keep the first name")
            self.assertEqual(ledger.ticket_get("1")["finding_ids"], [second.finding_id])

    def test_withdrawal_closes_a_decision_that_only_the_list_holds(self) -> None:
        self.standing_units("names")
        keeper = self.configure_list_keeper()
        use_moved_route(keeper.id)
        with self.ledger() as ledger:
            first, second = self.hold(ledger), self.hold(ledger, line=2)
            writer = style_proposals.decision_writer(ledger, self.proposals, "parent")
            key = style_proposals.DecisionKey(first.rule, "alpha", first.rule_blob)
            with redirect_stdout(io.StringIO()):
                path = style_proposals.file_decision(writer, key, (first, second)).issue
            self.assertEqual(list(self.proposals.glob("*.md")), [])
            blob = self.newer_rule_text()
            _ = self.newer_verdict(ledger, blob, "exception")
            self.assertIn("totals: withdraw 2, kept 0, close 1", self.withdraw(ledger))
            self.assertEqual({finding.state for finding in ledger.proposal_findings(path)},
                             {style_ledger.Withdrawn(path, style_ledger.RuleBodyChanged(blob))})
            self.assertEqual(list_records.load(keeper.id, path.stem).state, list_records.ItemState.CLOSED)
            self.assertIn("totals: withdraw 0, kept 0, close 0", self.withdraw(ledger))

    def test_closed_list_decision_waives_a_new_finding_for_the_same_rule_text(self) -> None:
        self.standing_units("names")
        keeper = self.configure_list_keeper()
        use_moved_route(keeper.id)
        with self.ledger() as ledger, redirect_stdout(io.StringIO()):
            first = self.hold(ledger)
            writer = style_proposals.decision_writer(ledger, self.proposals, "parent")
            key = style_proposals.DecisionKey(first.rule, "alpha", first.rule_blob)
            path = style_proposals.file_decision(writer, key, (first,)).issue
            style_proposals.decline(ledger, path, "Keep the names")
            closed = list_records.load(keeper.id, path.stem)
            self.assertEqual(closed.state, list_records.ItemState.CLOSED)
            later = self.hold(ledger, line=2)
            result = style_proposals.file_decision(writer, key, (later,))
            self.assertEqual(result.issue, path)
            self.assertEqual(result.action, style_proposals.WaiveWithAnswer("Keep the names"))
            self.assertEqual(ledger.named_held((later.finding_id,))[0].waive_actor, style_ledger.WaiveByPerson("user"))
            self.assertEqual(list(the_list.records(keeper.id, include_closed=True)), [closed])
            self.assertEqual(list(self.proposals.glob("*.md")), [])

    def test_decline_and_its_stored_answer_record_the_user_actor(self) -> None:
        with self.ledger() as ledger:
            first = self.hold(ledger)
            issue = self.file(ledger)[0]
            style_proposals.decline(ledger, issue, "Keep these names")
            self.assertEqual(ledger.named_held((first.finding_id,))[0].waive_actor, style_ledger.WaiveByPerson("user"))
            later = self.hold(ledger, line=2)
            self.assertEqual(self.file(ledger), ())
            self.assertEqual(ledger.named_held((later.finding_id,))[0].waive_actor, style_ledger.WaiveByPerson("user"))
            with closing(sqlite3.connect(ledger.database)) as connection:
                self.assertEqual(connection.execute("SELECT waive_provenance,waived_by FROM held_findings").fetchall(),
                                 [("person", "user"), ("person", "user")])

    def test_file_prints_the_findings_that_a_declined_decision_waives(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            issue = self.file(ledger)[0]
            style_proposals.decline(ledger, issue, "Keep these names")
            _, _ = self.hold(ledger, line=2), self.hold(ledger, line=3)
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(style_proposals.file_proposals(ledger, self.proposals, "parent").filed, ())
            self.assertIn(f"waived 2 findings in {issue}: declined: Keep these names", output.getvalue().splitlines())

    def test_unwaive_files_a_waived_finding_into_its_decision_again(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            issue = self.file(ledger)[0]
            ledger.waive_held(finding.finding_id, style_ledger.WaiveByPerson("nate"))
        with redirect_stdout(io.StringIO()) as output:
            code = style_proposals.main(["unwaive", "--repo", str(self.repo), "--proposals", str(self.proposals),
                                         "--id", finding.finding_id[:8], "--by", " nate "])
        self.assertEqual((code, output.getvalue()), (0, f"unwaived {finding.finding_id} by nate\n"))
        with self.ledger() as ledger:
            self.assertEqual(self.file(ledger), (issue,))
            filed, = ledger.proposal_findings(issue)
            self.assertEqual((filed.finding_id, filed.state, filed.waive_undo),
                             (finding.finding_id, style_ledger.Filed(issue), style_ledger.WaiveUndoneBy("nate")))

    def test_unwaive_refuses_every_finding_when_a_declined_decision_would_waive_one_again(self) -> None:
        with self.ledger() as ledger:
            declined = self.hold(ledger)
            issue = self.file(ledger)[0]
            style_proposals.decline(ledger, issue, "Keep these names")
            waived = self.hold(ledger, crate="beta")
            _ = self.file(ledger)
            ledger.waive_held(waived.finding_id, style_ledger.WaiveByPerson("nate"))
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            code = style_proposals.main(["unwaive", "--repo", str(self.repo), "--proposals", str(self.proposals),
                                         "--id", waived.finding_id, "--id", declined.finding_id, "--by", "nate"])
        self.assertEqual((code, output.getvalue()), (1, ""))
        self.assertEqual(errors.getvalue(), f"style_proposals: {declined.finding_id}: declined decision {issue} waives it again "
                         + "at the next file; answer the decline again first\n")
        with self.ledger() as ledger:
            self.assertEqual({(finding.finding_id, finding.waive_undo) for finding in ledger.held_findings(style_ledger.HeldFindingsInState("waived"))},
                             {(declined.finding_id, style_ledger.NoWaiveUndo()), (waived.finding_id, style_ledger.NoWaiveUndo())})


    def test_unwaive_refuses_a_blank_name_or_id_and_a_missing_name(self) -> None:
        for arguments, error in ((["--id", "abc", "--by", "  "], "unwaive --by requires a name"),
                                 (["--id", " ", "--by", "nate"], "unwaive --id requires a finding id"),
                                 (["--id", "abc"], "the following arguments are required: --by")):
            with (self.subTest(arguments=arguments), redirect_stderr(io.StringIO()) as errors,
                  self.assertRaises(SystemExit) as stop):
                _ = style_proposals.main(["unwaive", "--repo", str(self.repo), "--proposals", str(self.proposals), *arguments])
            self.assertEqual(stop.exception.code, 2)
            self.assertIn(error, errors.getvalue())


    def test_a_new_rule_text_gets_a_separate_decision(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            old = self.file(ledger)[0]
            rule = self.catalog / "names.md"
            _ = rule.write_text(rule.read_text() + "New rule text.\n")
            _ = self.hold(ledger, line=2)
            new = self.file(ledger)[0]
            self.assertNotEqual(new, old)
            self.assertNotEqual(frontmatter(new)["style_rule_blob"], frontmatter(old)["style_rule_blob"])

    def reserve_archived_decision_name(self, key: style_proposals.DecisionKey) -> Path:
        archive = self.proposals / "archive"
        archive.mkdir(parents=True)
        occupied = archive / style_proposals.batch_name(key)
        _ = occupied.write_text("An archived document uses this name.\n")
        return occupied

    def test_filing_uses_the_alternate_decision_path(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            key = style_proposals.decision_key(finding, style_proposals.workspace_directories(ledger))
            self.proposals.mkdir(parents=True)
            occupied = self.proposals / style_proposals.batch_name(key)
            _ = occupied.write_text("---\nproposal_id: P1\ntags: [proposal]\n---\nAn active proposal uses this name.\n")
            before = occupied.read_bytes()
            with redirect_stdout(io.StringIO()) as output:
                result = style_proposals.file_proposals(ledger, self.proposals, "parent")
            actual, = self.proposals.glob(f"{occupied.stem} p*.md")
            self.assertEqual(result.filed, (actual,))
            self.assertEqual(style_proposals.find_decision(self.proposals, key), actual)
            self.assertEqual([item.finding_id for item in ledger.proposal_findings(actual)], [finding.finding_id])
            self.assertIn(f"filed {actual}", output.getvalue())
            self.assertEqual(occupied.read_bytes(), before)

    def test_decision_body_limits_examples_and_chooses_short_pairs_from_distinct_files(self) -> None:
        with self.ledger() as ledger:
            first = self.hold(ledger)
            for index in range(1, 5):
                path = f"alpha/src/example{index}.rs"
                self.write(path, "fn f() {}\n")
                _ = ledger.hold(self.rename, path, index, "example", "rename", "x" * index,
                                "y" * index, first.rule_blob, "outside")
            _ = self.hold(ledger, line=2)
            issue = self.file(ledger)[0]
            body = issue.read_text()
            self.assertIn("Findings: 6; files: 5", body)
            sites = re.findall(r"^Site: (.*)$", body, re.MULTILINE)
            self.assertEqual(sites, [f"alpha/src/example{i}.rs:{i}" for i in (1, 2, 3)])
            self.assertNotIn("example4.rs", body)

    def legacy_issue(self, ledger: style_ledger.Ledger, name: str, *findings: style_ledger.HeldFinding) -> Path:
        self.proposals.mkdir(parents=True, exist_ok=True)
        issue = self.proposals / (name + ".md")
        identities = ", ".join(finding.finding_id for finding in findings)
        _ = issue.write_text(f'---\nstatus: open\nstage: backlog\ntags: [issue, proposal, style]\n'
                             + f'style_findings: [{identities}]\nunit: {proposal_issue.staff_reference("names", "unit").id}\n---\n# Old\n\nParent: parent\n')
        for finding in findings:
            ledger.file_held(finding.finding_id, issue)
        return issue

    def test_migration_uses_the_alternate_decision_path(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            key = style_proposals.decision_key(finding, style_proposals.workspace_directories(ledger))
            occupied = self.reserve_archived_decision_name(key)
            original = self.legacy_issue(ledger, "old", finding)
            with redirect_stdout(io.StringIO()) as output:
                style_proposals.migrate(ledger, self.proposals, "parent")
            actual, = self.proposals.glob(f"{occupied.stem} p*.md")
            self.assertEqual([item.finding_id for item in ledger.proposal_findings(actual)], [finding.finding_id])
            self.assertIn(f"move 1 findings to {actual}", output.getvalue())
            self.assertEqual(frontmatter(original)["status"], ["closed"])
            self.assertIn(actual.name, original.read_text())
            self.assertFalse((self.proposals / occupied.name).exists())
            self.assertEqual(occupied.read_text(), "An archived document uses this name.\n")

    def test_migration_dry_run_moves_nothing_and_merges_three_issues_idempotently(self) -> None:
        with self.ledger() as ledger:
            findings = tuple(self.hold(ledger, line=i) for i in (1, 2, 3))
            old = tuple(self.legacy_issue(ledger, f"old{i}", finding) for i, finding in enumerate(findings))
            before = {path: path.read_bytes() for path in old}
            with redirect_stdout(io.StringIO()) as output:
                style_proposals.migrate(ledger, self.proposals, "parent", dry_run=True)
            self.assertIn("create", output.getvalue())
            self.assertIn("move 3", output.getvalue())
            self.assertEqual({path: path.read_bytes() for path in self.proposals.glob("*.md")}, before)
            self.assertEqual(tuple(item.state.proposal for item in ledger.held_findings(style_ledger.AllHeldFindings())
                                   if isinstance(item.state, style_ledger.Filed)), old)
            with redirect_stdout(io.StringIO()):
                style_proposals.migrate(ledger, self.proposals, "parent")
            decisions = tuple(path for path in self.proposals.glob("*.md") if "style_rule" in frontmatter(path))
            self.assertEqual(len(decisions), 1)
            decision = decisions[0]
            self.assertEqual(len(ledger.proposal_findings(decision)), 3)
            self.assertEqual(proposal_issue.staff_name(frontmatter(decision)["unit"][0]), "names")
            self.assertTrue(all(frontmatter(path)["status"] == ["closed"] for path in old))
            snapshot = {path: path.read_bytes() for path in self.proposals.glob("*.md")}
            with redirect_stdout(io.StringIO()):
                style_proposals.migrate(ledger, self.proposals, "parent")
            self.assertEqual({path: path.read_bytes() for path in snapshot}, snapshot)

    def test_migration_cli_dry_run_leaves_the_ledger_and_issue_bytes_unchanged(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            old = self.legacy_issue(ledger, "old", finding)
            database = ledger.database
        state = database.parent.parent
        before = {path: path.read_bytes() for path in state.rglob("*") if path.is_file()}
        issue_bytes = old.read_bytes()
        with redirect_stdout(io.StringIO()) as output:
            result = style_proposals.main(["migrate", "--repo", str(self.repo), "--proposals", str(self.proposals), "--parent", "parent", "--dry-run"])
        self.assertEqual(result, 0)
        self.assertIn("move 1", output.getvalue())
        self.assertEqual({path: path.read_bytes() for path in state.rglob("*") if path.is_file()}, before)
        self.assertEqual({path: path.read_bytes() for path in self.proposals.glob("*.md")}, {old: issue_bytes})

    def test_migration_resumes_after_moves_before_closes(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            old = self.legacy_issue(ledger, "old", finding)
            original = style_proposals.proposal_command
            def interrupt(*args: str) -> None:
                if args[0] == "close":
                    raise OSError("before close")
                original(*args)
            with mock.patch.object(style_proposals, "proposal_command", side_effect=interrupt):
                with self.assertRaisesRegex(OSError, "before close"):
                    style_proposals.migrate(ledger, self.proposals, "parent")
            self.assertEqual(frontmatter(old)["status"], ["open"])
            with redirect_stdout(io.StringIO()):
                style_proposals.migrate(ledger, self.proposals, "parent")
            self.assertEqual(frontmatter(old)["status"], ["closed"])
            decision = next(path for path in self.proposals.glob("*.md") if "style_rule" in frontmatter(path))
            self.assertEqual(len(ledger.proposal_findings(decision)), 1)

    def migration_lines(self, ledger: style_ledger.Ledger, *, dry_run: bool) -> list[str]:
        with redirect_stdout(io.StringIO()) as output:
            style_proposals.migrate(ledger, self.proposals, "parent", dry_run=dry_run)
        return [line for line in output.getvalue().splitlines()
                if line.split(" ", 1)[0] in {"kept", "refused", "create", "move", "waive", "reopen", "close", "totals:"}]

    def off_rule_folder(self, ledger: style_ledger.Ledger) -> tuple[Path, Path]:
        """A decision, an old style issue, an off-rule issue and an issue from another proposer."""
        decision, = self.file(ledger)
        legacy = self.legacy_issue(ledger, "old", self.hold(ledger, line=2))
        off_rule = self.proposals / "tidy names.md"
        _ = off_rule.write_text(f'---\nproposed_by: "{proposal_issue.staff_reference("types", "unit").id}"\nstatus: open\ntags: [issue]\n---\n# Tidy names\n')
        _ = (self.proposals / "other.md").write_text(off_rule.read_text().replace(
            frontmatter(off_rule)["proposed_by"][0], fixture_member("showrunner", name="other-style").id))
        self.assertEqual(frontmatter(decision)["proposed_by"], [proposal_issue.staff_reference("sample-style", "showrunner").id])
        return legacy, off_rule

    def skipped_lines(self, ledger: style_ledger.Ledger, *, dry_run: bool) -> list[str]:
        with redirect_stdout(io.StringIO()) as output:
            style_proposals.migrate(ledger, self.proposals, "parent", dry_run=dry_run)
        lines = output.getvalue().splitlines()
        return [line for line in lines if line.startswith("skipped:")] + [lines[-1].rsplit(", ", 1)[1]]

    def test_migration_moves_an_old_issue_and_lists_an_off_rule_issue_without_writing_it(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            legacy, off_rule = self.off_rule_folder(ledger)
            before = off_rule.read_bytes()
            self.assertEqual(self.skipped_lines(ledger, dry_run=False), [f"skipped: off-rule {off_rule}", "off-rule 1"])
            self.assertEqual(frontmatter(legacy)["status"], ["closed"])
            self.assertEqual(off_rule.read_bytes(), before)
            self.assertEqual([call for call in self.calls if str(off_rule) in call], [])

    def test_migration_dry_run_lists_the_same_off_rule_issues(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            _, off_rule = self.off_rule_folder(ledger)
            before = {path: path.read_bytes() for path in self.proposals.glob("*.md")}
            self.assertEqual(self.skipped_lines(ledger, dry_run=True), [f"skipped: off-rule {off_rule}", "off-rule 1"])
            self.assertEqual({path: path.read_bytes() for path in self.proposals.glob("*.md")}, before)

    def test_migration_takes_only_findings_filed_to_the_issue(self) -> None:
        with self.ledger() as ledger:
            owned, elsewhere, waived = self.hold(ledger), self.hold(ledger, line=2), self.hold(ledger, line=3)
            old = self.legacy_issue(ledger, "old", owned)
            _ = old.write_text(old.read_text().replace(f"style_findings: [{owned.finding_id}]",
                                                       f"style_findings: [{owned.finding_id}, {elsewhere.finding_id}, {waived.finding_id}]"))
            other = self.proposals / "other.md"
            ledger.file_held(elsewhere.finding_id, other)
            ledger.waive_held(waived.finding_id, style_ledger.WaiveByPerson("nate"))
            empty = self.legacy_issue(ledger, "empty", self.hold(ledger, crate="beta"))
            beta = ledger.proposal_findings(empty)[0]
            ledger.waive_held(beta.finding_id, style_ledger.WaiveByPerson("nate"))
            decision = self.proposals / style_proposals.batch_name(style_proposals.decision_key(owned, ("alpha", "beta")))
            expected = [
                f"kept {beta.finding_id}: waived, not filed to {empty}",
                f"kept {elsewhere.finding_id}: filed, not filed to {old}",
                f"kept {waived.finding_id}: waived, not filed to {old}",
                f"create {decision}", f"move 1 findings to {decision}",
                f"close {empty}: no filed findings", f"close {old}: merged into {decision.name}",
                "totals: create 1, move 1, close 2, off-rule 0",
            ]
            before = {path: path.read_bytes() for path in self.proposals.glob("*.md")}
            self.assertEqual(self.migration_lines(ledger, dry_run=True), expected)
            self.assertEqual({path: path.read_bytes() for path in self.proposals.glob("*.md")}, before)
            self.assertEqual(self.migration_lines(ledger, dry_run=False), expected)
            self.assertEqual([item.finding_id for item in ledger.proposal_findings(decision)], [owned.finding_id])
            self.assertEqual([item.finding_id for item in ledger.proposal_findings(other)], [elsewhere.finding_id])
            self.assertIsInstance(ledger.held_findings(style_ledger.HeldFindingsInState("waived"))[0].state, style_ledger.Waived)
            self.assertEqual(frontmatter(old)["reason"], [f"merged into {decision.name}"])
            self.assertEqual(frontmatter(empty)["reason"], ["no filed findings"])
            self.assertEqual(len(tuple(path for path in self.proposals.glob("*.md") if "style_rule" in frontmatter(path))), 1)

    def test_migration_refuses_an_issue_with_a_queued_ticket_made_before_decisions(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            old = self.legacy_issue(ledger, "old", finding)
            ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "alpha", [finding.path], [self.rename],
                              proposal=str(old), finding_ids=(finding.finding_id,))
            with closing(sqlite3.connect(ledger.database)) as connection, connection:
                put_back = remove_ledger_guards(connection, "guard_ticket_decision")
                _ = connection.execute("UPDATE tickets SET finding_ids='[]'")
                put_back()
                _ = connection.execute("UPDATE held_findings SET build_ticket=''")
            before = old.read_bytes()
            self.assertEqual(self.migration_lines(ledger, dry_run=False),
                             [f"refused {old}: live build ticket 1 (queued)", "totals: create 0, move 0, close 0, off-rule 0"])
            self.assertEqual(old.read_bytes(), before)
            self.assertEqual(ledger.proposal_findings(old)[0].finding_id, finding.finding_id)

    def test_migration_stopped_before_its_moves_ends_like_one_clean_run(self) -> None:
        results: list[tuple[dict[str, bytes], dict[str, tuple[str, str]]]] = []
        for name, stopped in (("clean", False), ("stopped", True)):
            with mock.patch.dict(os.environ, {
                "STYLE_LEDGER_STATE_DIR": str(self.root / name / "state"),
                "SHOWRUNNER_STATE_DIR": str(self.root / name / "showrunner-state"),
            }):
                self.proposals = self.root / name / "vault/issues"
                with self.ledger() as ledger:
                    ledger.set_tip(self.tip, "style/main")
                    findings = (self.hold(ledger), self.hold(ledger, line=2), self.hold(ledger, crate="beta"))
                    for index, finding in enumerate(findings):
                        _ = self.legacy_issue(ledger, f"old{index}", finding)
                    if stopped:
                        with (mock.patch.object(ledger, "move_issue_findings", side_effect=style_ledger.LedgerError("stopped")),
                              redirect_stdout(io.StringIO()), self.assertRaisesRegex(style_ledger.LedgerError, "stopped")):
                            style_proposals.migrate(ledger, self.proposals, "parent")
                        self.assertEqual(len(tuple(self.proposals.glob("style *.md"))), 2)
                    with redirect_stdout(io.StringIO()):
                        style_proposals.migrate(ledger, self.proposals, "parent")
                    states = {item.finding_id: (style_ledger.held_state_name(item.state),
                                                item.state.proposal.name if isinstance(item.state, style_ledger.Filed) else "")
                              for item in ledger.held_findings(style_ledger.AllHeldFindings())}
                results.append(({path.name: path.read_bytes() for path in self.proposals.glob("*.md")}, states))
        self.assertEqual(len(tuple(name for name in results[0][0] if name.startswith("style "))), 2)
        self.assertEqual(results[1], results[0])

    def test_migration_repairs_a_missing_list_report_before_moving_findings(self) -> None:
        keeper = self.configure_list_keeper()
        with (self.ledger() as ledger,
              mock.patch.object(decision_items, "file_proposal", new=file_proposal),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            finding = self.hold(ledger)
            old = self.legacy_issue(ledger, "old", finding)
            with mock.patch.object(the_list, "file_report", side_effect=OSError("The List save failed.")):
                with self.assertRaises(style_ledger.LedgerError):
                    style_proposals.migrate(ledger, self.proposals, "parent")
            decision, = self.proposals.glob("style *.md")
            self.assertEqual(frontmatter(old)["status"], ["open"])
            self.assertEqual(ledger.proposal_findings(old)[0].state, style_ledger.Filed(old))
            self.assertFalse(the_list.records(keeper.id, include_closed=True))

            style_proposals.migrate(ledger, self.proposals, "parent")
            style_proposals.migrate(ledger, self.proposals, "parent")
            self.assertEqual(list(self.proposals.glob("style *.md")), [decision])
            self.assertEqual(frontmatter(old)["status"], ["closed"])
            moved, = ledger.proposal_findings(decision)
            self.assertEqual((moved.finding_id, moved.state), (finding.finding_id, style_ledger.Filed(decision)))
            items = the_list.records(keeper.id, include_closed=True)
            self.assertEqual(len(items), 1)
            item, = items
            assert isinstance(item.report, list_records.ListReport)
            self.assertEqual((item.report.kind, item.report.evidence_key),
                             (list_records.ReportKind.PROPOSAL, review_items.proposal_record_key(decision)))

    def test_migration_waives_moved_findings_with_the_words_of_a_declined_decision(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            decision = self.file(ledger)[0]
            style_proposals.decline(ledger, decision, "No")
            later = self.hold(ledger, line=2)
            old = self.legacy_issue(ledger, "old", later)
            expected = [f"move 1 findings to {decision}", f"waive 1 findings in {decision}: declined: No",
                        f"close {old}: merged into {decision.name}", "totals: create 0, move 1, close 1, off-rule 0"]
            self.assertEqual(self.migration_lines(ledger, dry_run=True), expected)
            self.assertEqual(self.migration_lines(ledger, dry_run=False), expected)
            moved = next(item for item in ledger.proposal_findings(decision) if item.finding_id == later.finding_id)
            self.assertIsInstance(moved.state, style_ledger.Waived)
            self.assertEqual(frontmatter(decision)["status"], ["closed"])
            with closing(sqlite3.connect(ledger.database)) as connection:
                self.assertEqual(connection.execute("SELECT verdict,verdict_detail FROM judgments").fetchall(), [("waived", "No")])

    def test_migration_reopens_a_built_decision_with_its_approval_for_moved_findings(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            decision = self.file(ledger)[0]
            self.issue_command("approve", str(decision), "--by", "user", "--showrunner", "parent", "--unit", "names", "--plan", "unit.md")
            ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "alpha", [finding.path], [self.rename],
                              proposal=str(decision), finding_ids=(finding.finding_id,))
            ledger.ticket_assign("1", "main")
            ledger.ticket_checkpoint("1", self.tip)
            _ = ledger.ticket_merge("1")
            style_proposals.complete(ledger)
            self.assertEqual(style_proposals.approved_decisions(self.proposals, "names"), ())
            later = self.hold(ledger, line=2)
            old = self.legacy_issue(ledger, "old", later)
            self.assertIn(f"reopen {decision}", self.migration_lines(ledger, dry_run=False))
            self.assertEqual(frontmatter(decision)["status"], ["open"])
            self.assertEqual(frontmatter(old)["status"], ["closed"])
            self.assertEqual(tuple(item.path for item in style_proposals.approved_decisions(self.proposals, "names")),
                             (decision,))
            moved = next(item for item in ledger.proposal_findings(decision) if item.finding_id == later.finding_id)
            self.assertEqual(moved.state, style_ledger.Filed(decision))

    def test_migration_rerun_leaves_a_decision_built_after_the_stop_closed(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            old = self.legacy_issue(ledger, "old", finding)
            original = style_proposals.proposal_command

            def interrupt(*args: str) -> None:
                if args[0] == "close":
                    raise OSError("before close")
                original(*args)
            with (mock.patch.object(style_proposals, "proposal_command", side_effect=interrupt),
                  redirect_stdout(io.StringIO()), self.assertRaisesRegex(OSError, "before close")):
                style_proposals.migrate(ledger, self.proposals, "parent")
            decision = next(self.proposals.glob("style *.md"))
            self.assertEqual(ledger.proposal_findings(decision)[0].state, style_ledger.Filed(decision))
            self.assertEqual(frontmatter(old)["status"], ["open"])
            ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "alpha", [finding.path], [self.rename],
                              proposal=str(decision), finding_ids=(finding.finding_id,))
            ledger.ticket_assign("1", "main")
            ledger.ticket_checkpoint("1", self.tip)
            _ = ledger.ticket_merge("1")
            with redirect_stdout(io.StringIO()):
                style_proposals.complete(ledger)
            self.assertEqual(frontmatter(decision)["status"], ["closed"])
            lines = self.migration_lines(ledger, dry_run=False)
            self.assertNotIn(f"reopen {decision}", lines)
            self.assertEqual(frontmatter(decision)["status"], ["closed"])
            self.assertEqual(frontmatter(decision)["reason"], ["built in 1"])
            self.assertEqual(frontmatter(old)["status"], ["closed"])
            self.assertNotIn("reopen", [call[0] for call in self.calls])

    def test_migration_rerun_after_a_stop_credits_each_moved_finding_to_its_old_issue(self) -> None:
        results: list[tuple[dict[str, list[str]], list[str]]] = []
        for name, stopped in (("clean", False), ("stopped", True)):
            with mock.patch.dict(os.environ, {"STYLE_LEDGER_STATE_DIR": str(self.root / name / "state")}):
                self.proposals = self.root / name / "vault/issues"
                with self.ledger() as ledger:
                    ledger.set_tip(self.tip, "style/main")
                    first, second = self.hold(ledger), self.hold(ledger, line=2)
                    # The first old issue also lists a finding that the second old issue owns.
                    early = self.legacy_issue(ledger, "a-old", first)
                    _ = early.write_text(early.read_text().replace(
                        f"style_findings: [{first.finding_id}]", f"style_findings: [{first.finding_id}, {second.finding_id}]"))
                    late = self.legacy_issue(ledger, "b-old", second)
                    if stopped:
                        original = style_proposals.proposal_command
                        def interrupt(*args: str) -> None:
                            if args[0] == "close":
                                raise OSError("before close")
                            original(*args)
                        with (mock.patch.object(style_proposals, "proposal_command", side_effect=interrupt),
                              redirect_stdout(io.StringIO()), self.assertRaisesRegex(OSError, "before close")):
                            style_proposals.migrate(ledger, self.proposals, "parent")
                    lines = self.migration_lines(ledger, dry_run=False)
                results.append(({path.name: frontmatter(path)["reason"] for path in (early, late)},
                                [line.replace(str(self.proposals), "") for line in lines if line.startswith(("kept", "close"))]))
        self.assertEqual(results[1], results[0])
        reasons = results[0][0]
        self.assertEqual(reasons["a-old.md"], reasons["b-old.md"])
        self.assertTrue(reasons["b-old.md"][0].startswith("merged into style names alpha "))

    def test_migration_leaves_an_issue_with_an_assigned_build_ticket_unchanged(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            old = self.legacy_issue(ledger, "old", finding)
            ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "alpha", [finding.path], [self.rename], proposal=str(old), finding_ids=(finding.finding_id,))
            ledger.ticket_assign("1", "main")
            before = old.read_bytes()
            with redirect_stdout(io.StringIO()) as output:
                style_proposals.migrate(ledger, self.proposals, "parent")
            self.assertIn("live", output.getvalue())
            self.assertEqual(old.read_bytes(), before)
            self.assertEqual(ledger.proposal_findings(old)[0].finding_id, finding.finding_id)

    def test_complete_keeps_a_decision_open_until_every_finding_is_resolved(self) -> None:
        with self.ledger() as ledger:
            first, second = self.hold(ledger), self.hold(ledger, line=2)
            issue = self.file(ledger)[0]
            self.issue_command("approve", str(issue), "--by", "user", "--showrunner", "parent", "--unit", "names", "--plan", "unit.md")
            ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "alpha", [first.path], [self.rename],
                              proposal=str(issue), finding_ids=(first.finding_id,))
            ledger.ticket_assign("1", "main")
            ledger.ticket_checkpoint("1", self.tip)
            _ = ledger.ticket_merge("1")
            style_proposals.complete(ledger)
            self.assertEqual(frontmatter(issue)["status"], ["open"])
            with self.subTest(proposal="unchanged"), mock.patch.object(
                    style_proposals, "close_finished_decision", wraps=style_proposals.close_finished_decision) as close:
                style_proposals.complete(ledger)
                close.assert_not_called()
            _ = ledger.decline_findings((second.finding_id,), "Keep the second", style_ledger.WaiveByPerson("user"))
            style_proposals.complete(ledger)
            self.assertEqual(frontmatter(issue)["status"], ["closed"])
            self.assertIn("1", frontmatter(issue)["reason"][0])

    def test_declining_a_partly_built_decision_keeps_built_findings_and_waives_filed_ones(self) -> None:
        with self.ledger() as ledger:
            first, second = self.hold(ledger), self.hold(ledger, line=2)
            issue = self.file(ledger)[0]
            ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "alpha", [first.path], [self.rename],
                              proposal=str(issue), finding_ids=(first.finding_id,))
            ledger.ticket_assign("1", "main")
            ledger.ticket_checkpoint("1", self.tip)
            _ = ledger.ticket_merge("1")
            style_proposals.decline(ledger, issue, "Keep the current code")
            states = {finding.finding_id: type(finding.state) for finding in ledger.proposal_findings(issue)}
            self.assertEqual(states, {first.finding_id: style_ledger.Built, second.finding_id: style_ledger.Waived})
            with closing(sqlite3.connect(ledger.database)) as connection:
                verdict = cast(tuple[str, str], connection.execute(
                    "SELECT verdict,verdict_detail FROM judgments WHERE rule=?", (self.rename,),
                ).fetchone())
            self.assertEqual(verdict, ("waived", "Keep the current code"))
            self.assertEqual(frontmatter(issue)["style_answer_words"], ["Keep the current code"])
            self.assertEqual(frontmatter(issue)["status"], ["closed"])

    def test_built_decision_reopens_with_its_approval_for_a_later_finding(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            issue = self.file(ledger)[0]
            self.issue_command("approve", str(issue), "--by", "user", "--showrunner", "parent", "--unit", "names", "--plan", "unit.md")
            ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "alpha", [finding.path], [self.rename],
                              proposal=str(issue), finding_ids=(finding.finding_id,))
            ledger.ticket_assign("1", "main")
            ledger.ticket_checkpoint("1", self.tip)
            _ = ledger.ticket_merge("1")
            style_proposals.complete(ledger)
            self.assertEqual(frontmatter(issue)["status"], ["closed"])
            _ = self.hold(ledger, line=2)
            self.assertEqual(self.file(ledger), (issue,))
            self.assertEqual(frontmatter(issue)["status"], ["open"])
            self.assertEqual(proposal_issue.staff_name(frontmatter(issue)["unit"][0]), "names")
            self.assertEqual(frontmatter(issue)["style_count"], ["2"])
            style_proposals.complete(ledger)
            self.assertEqual(frontmatter(issue)["status"], ["open"])

    def test_a_decision_closed_with_nothing_left_to_build_reopens_with_its_approval_for_a_later_finding(self) -> None:
        self.write("alpha/src/gone.rs", "fn gone() {}\n")
        _ = self.git("add", "--all")
        _ = self.git("commit", "-qm", "Add a file")
        self.tip = self.git("rev-parse", "HEAD")
        with self.ledger() as ledger:
            ledger.set_tip(self.tip, "style/main")
            blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == self.rename)
            finding = ledger.hold(self.rename, "alpha/src/gone.rs", 1, "site 1", "rename", "value", "count", blob, "outside")
            ledger.record(self.rename, finding.path, self.tip, blob, "held", ticket="outside", worker="test",
                          input_scope=style_ledger.DeclaredInputScope.RULE)
            issue = self.file(ledger)[0]
            self.issue_command("approve", str(issue), "--by", "user", "--showrunner", "parent", "--unit", "names", "--plan", "unit.md")
            _ = ledger.decline_findings((finding.finding_id,), f"{finding.path} is not in synced commit", style_ledger.WaiveByLedger())
            _ = self.git("rm", "-q", finding.path)
            _ = self.git("commit", "-qm", "Remove the file")
            self.tip = self.git("rev-parse", "HEAD")
            ledger.set_tip(self.tip, "style/main")
            with redirect_stdout(io.StringIO()):
                style_proposals.complete(ledger)
            self.assertEqual(frontmatter(issue)["reason"], [f"nothing left to build: {finding.path} not in synced commit {self.tip}"])
            self.assertEqual(style_proposals.approved_decisions(self.proposals, "names"), ())
            later = self.hold(ledger, line=2)
            self.assertEqual(self.file(ledger), (issue,))
            self.assertEqual((frontmatter(issue)["status"], frontmatter(issue)["unit"]), (["open"], [proposal_issue.staff_reference("names", "unit").id]))
            self.assertEqual(ledger.proposal_findings(issue)[-1].state, style_ledger.Filed(issue))
            self.assertEqual(ledger.proposal_findings(issue)[-1].finding_id, later.finding_id)

    def progress(self, issue: Path) -> tuple[list[str], proposal_issue.ProposalProgress]:
        """The issue's stage, and the progress the footer and the table read from it."""
        return frontmatter(issue)["stage"], proposal_issue.proposal_progress(Issue(issue, frontmatter(issue)))

    def test_approving_a_style_decision_moves_it_to_in_progress(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            issue, = self.file(ledger)
            self.assertEqual(self.progress(issue), (["backlog"], proposal_issue.AwaitingApproval()))
            self.issue_command("approve", str(issue), "--by", "user", "--showrunner", "parent", "--unit", "names", "--plan", "unit.md")
            self.assertEqual(self.progress(issue), (["active"], proposal_issue.InProgress()))

    def test_an_approved_style_decision_leaves_the_footer_count(self) -> None:
        # The staff row owns the document.
        doc = self.repo / ".fixture-decision-review.md"
        _ = doc.write_text(f"# Style\n- **Kind:** style\n- **Branch point:** main\n- **Proposals:** {self.proposals}\n"
                           + "- **Merge branch:** style/main\n", encoding="utf-8")
        write_style_units(doc)
        owner = proposal_issue.staff_reference("sample-style", "showrunner")
        _ = staff.set_doc(owner.id, staff.LiveDoc(remote.local_machine(), doc))
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            issue, = self.file(ledger)
            self.assertEqual(footer_counts.proposals(doc), 1)
            self.issue_command("approve", str(issue), "--by", "user", "--showrunner", "parent", "--unit", "names", "--plan", "unit.md")
            self.assertEqual(footer_counts.proposals(doc), 0)

    def test_a_decision_migrate_creates_from_an_approved_old_issue_starts_in_progress(self) -> None:
        with self.ledger() as ledger:
            old = self.legacy_issue(ledger, "old", self.hold(ledger))
            self.assertEqual(frontmatter(old)["stage"], ["backlog"])
            with redirect_stdout(io.StringIO()):
                style_proposals.migrate(ledger, self.proposals, "parent")
            decision = next(path for path in self.proposals.glob("*.md") if "style_rule" in frontmatter(path))
            self.assertEqual(self.progress(decision), (["active"], proposal_issue.InProgress()))

    def test_a_built_decision_a_later_finding_reopens_is_in_progress(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            issue = self.approved_decision(ledger, finding)
            _ = self.merge_ticket(ledger, "1", issue, finding)
            with redirect_stdout(io.StringIO()):
                style_proposals.complete(ledger)
            # Before approve set the stage, a built decision closed at stage backlog.
            _ = proposal_issue.edit(issue, {"stage": "backlog"}, date(2026, 10, 19))
            self.assertEqual(frontmatter(issue)["status"], ["closed"])
            _ = self.hold(ledger, line=2)
            self.assertEqual(self.file(ledger), (issue,))
            self.assertEqual(frontmatter(issue)["status"], ["open"])
            self.assertEqual(self.progress(issue), (["active"], proposal_issue.InProgress()))

    def test_complete_closes_an_in_progress_decision(self) -> None:
        with self.ledger() as ledger:
            first, second = self.hold(ledger), self.hold(ledger, line=2)
            issue = self.approved_decision(ledger, first, second)
            self.assertEqual(self.progress(issue), (["active"], proposal_issue.InProgress()))
            _ = self.merge_ticket(ledger, "1", issue, first, second)
            with redirect_stdout(io.StringIO()):
                style_proposals.complete(ledger)
            self.assertEqual((frontmatter(issue)["status"], frontmatter(issue)["stage"]), (["closed"], ["active"]))

    always: str = "global:rust/always.md"

    def standing_units(self, *families: str, unit_name: str = "", kind: str = "style") -> None:
        """A standing style production with a live unit of each family in staff, and the always approved rule."""
        _ = (self.catalog / "always.md").write_text("---\ntier: C\nfamily: names\ninput_scope: file\napproval: always\n---\n# Rule\n")
        actor = "sample-style" if kind == "style" else "cargo-liner"
        doc = self.repo / f"docs/{actor}-production.md"
        doc.parent.mkdir(parents=True, exist_ok=True)
        _ = doc.write_text(f"# Style\n- **Kind:** {kind}\n- **Merge branch:** style/main\n"
                           + "- **Branch point:** main\n")
        assignments = (style_config.StyleUnitAssignment(unit_name, add_style.FAMILIES),) if unit_name else tuple(
            style_config.StyleUnitAssignment(f"sample-style-{family}", (family,)) for family in add_style.FAMILIES)
        write_style_units(doc, assignments)
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        for family in families:
            _ = recorded_unit(actor, unit_name or f"sample-style-{family}", self.root / actor / family, doc,
                              plan=f"docs/style-production/units/{family}-unit.md")
        standing = add_style.StandingStyleProduction(self.repo, actor, doc.parent.parent, doc, "main")
        _ = self.enterContext(mock.patch.object(add_style, "configured_style_production", return_value=standing))
        _ = self.enterContext(mock.patch.object(style_proposals, "unit_file_holders", return_value={}))
        scopes: dict[str, unit_plans.PilotScope] = {family: unit_plans.AllCrates() for family in families}
        _ = self.enterContext(mock.patch.object(style_proposals, "family_pilot_scopes", return_value=scopes))

    types: str = "global:rust/types.md"

    def ranked_hold(self, ledger: style_ledger.Ledger) -> style_ledger.HeldFinding:
        """A types unit and a names unit run, and a names ticket judges a finding in alpha/src/lib.rs at the tip."""
        _ = (self.catalog / "types.md").write_text("---\ntier: C\nfamily: types\ninput_scope: file\n---\n# Types\n")
        self.standing_units("types", "names")
        ticket = self.assign_ticket(ledger, "names")
        _ = ledger.ticket_base(ticket)
        finding = self.hold(ledger, ticket=ticket, kind="restructure")
        ledger.ticket_drop(ticket)
        return finding

    def test_always_approved_rule_refiles_after_body_change_without_new_answer(self) -> None:
        self.standing_units("names")
        rule = "global:rust/always.md"
        with self.ledger() as ledger:
            old_blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == rule)
            old = ledger.hold(rule, "alpha/src/lib.rs", 1, "old finding", "rename", "Kind::Count", "Kind::Total", old_blob, "outside")
            old_issue, = self.file(ledger)
            self.assertEqual(frontmatter(old_issue)["approved_by"], [f"rule {rule}"])
            rule_file = self.catalog / "always.md"
            _ = rule_file.write_text(rule_file.read_text() + "Changed requirement.\n")
            # The planner can withdraw first; filing must recover the decision close from persisted reasons.
            definitions = {item.rule_id: item for item in rules.load_rules(self.repo)}
            _ = ledger.withdraw_superseded(definitions)
            new = ledger.hold(rule, "alpha/src/lib.rs", 1, "new finding", "rename", "Kind::Count", "Kind::Total",
                              definitions[rule].blob, "outside")
            new_issue, = self.file(ledger)
            self.assertNotEqual(old_issue, new_issue)
            self.assertEqual(frontmatter(old_issue)["status"], ["closed"])
            self.assertEqual(frontmatter(new_issue)["approved_by"], [f"rule {rule}"])
            self.assertEqual(frontmatter(new_issue)["style_rule_blob"], [definitions[rule].blob])
            self.assertIsInstance(ledger.named_held((old.finding_id,))[0].state, style_ledger.Withdrawn)
            self.assertEqual(ledger.named_held((new.finding_id,))[0].state, style_ledger.Filed(new_issue))

    def current_rule(self, finding: style_ledger.HeldFinding) -> rules.Rule:
        return next(rule for rule in rules.load_rules(self.repo) if rule.rule_id == finding.rule)

    def test_metadata_only_rule_edit_keeps_ticket_filing_current_but_body_edit_waits(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            path = self.catalog / "names.md"
            _ = path.write_text(path.read_text().replace("input_scope: file", "input_scope: file\ntags:\n  - metadata-only"))
            self.assertTrue(same_judgment(finding.rule_blob, self.current_rule(finding)))
            self.assertEqual(len(self.file(ledger)), 1)
            _ = path.write_text(path.read_text() + "Changed requirement\n")
            self.assertFalse(same_judgment(finding.rule_blob, self.current_rule(finding)))

    def test_current_file_gate_uses_shared_site_proof_without_certifying_changed_rule(self) -> None:
        source = "fn work() {\n    consume(791);\n}\n"
        with self.ledger() as ledger:
            _ = self.commit_tip(ledger, {"alpha/src/lib.rs": source})
            ticket = self.assign_ticket(ledger, "names")
            _ = ledger.ticket_base(ticket)
            blob = next(rule.blob for rule in rules.load_rules(self.repo) if rule.rule_id == self.rename)
            finding = ledger.hold(self.rename, "alpha/src/lib.rs", 2, source.splitlines()[1], "restructure",
                                  "791", "LIMIT", blob, ticket)
            ledger.ticket_drop(ticket)
            _ = (self.catalog / "names.md").write_text((self.catalog / "names.md").read_text() + "A changed requirement\n")
            tip = self.commit_tip(ledger, {finding.path: "fn sibling() {}\n" + source})
            self.assertTrue(style_proposals.judged_at_current_file(ledger, finding, tip))
            self.assertFalse(same_judgment(finding.rule_blob, self.current_rule(finding)))
            changed = self.commit_tip(ledger, {finding.path: source.replace("791", "792")})
            self.assertFalse(style_proposals.judged_at_current_file(ledger, finding, changed))

    def test_decision_b_files_only_local_bindings_while_types_work_is_open(self) -> None:
        with self.ledger() as ledger:
            _ = (self.catalog / "types.md").write_text("---\ntier: C\nfamily: types\ninput_scope: file\n---\n# Types\n")
            self.standing_units("types", "names")
            source = "pub struct Parent { field: u32 }\npub fn public_item() {}\nfn f() {\n    let old = 1;\n    consume(old);\n}\n"
            _ = self.commit_tip(ledger, {"alpha/src/lib.rs": source})
            blob = next(rule.blob for rule in rules.load_rules(self.repo) if rule.rule_id == self.rename)
            targets = {1: "field", 2: "public_item", 4: "old", 5: "old"}
            findings = tuple(ledger.hold(self.rename, "alpha/src/lib.rs", line, source.splitlines()[line - 1],
                                         "rename", old, "fresh", blob, "outside") for line, old in targets.items())
            decisions = self.file(ledger)
            self.assertEqual(len(decisions), 1)
            filed, = decisions
            self.assertEqual([f.line for f in ledger.proposal_findings(filed)], [4])
            self.assertTrue(all(isinstance(f.state, style_ledger.Unfiled) for f in ledger.named_held(
                [finding.finding_id for finding in findings if finding.line != 4])))

    def test_decision_b_magic_exemption_tracks_test_modules_and_open_types_sites(self) -> None:
        magic = "global:rust/no-magic-values.md"
        _ = (self.catalog / "no-magic-values.md").write_text("---\ntier: C\nfamily: values\ninput_scope: file\n---\n# Values\n")
        _ = (self.catalog / "types.md").write_text("---\ntier: C\nfamily: types\ninput_scope: file\n---\n# Types\n")
        self.standing_units("types", "values")
        source = ("fn production() { consume(11); }\n#[cfg(test)]\nmod first {\n    fn one() { consume(22); }\n}\n"
                  "#[cfg(test)]\nmod second {\n    fn two() { consume(33); }\n}\n")
        with self.ledger() as ledger:
            _ = self.commit_tip(ledger, {"alpha/src/lib.rs": source, "alpha/src/tests.rs": "fn check() { consume(44); }\n",
                                         "alpha/tests/example.rs": "fn integration() { consume(55); }\n"})
            blobs = {rule.rule_id: rule.blob for rule in rules.load_rules(self.repo)}
            held = [ledger.hold(magic, "alpha/src/lib.rs", line, source.splitlines()[line - 1], "restructure", "value", "constant",
                                blobs[magic], "outside") for line in (1, 4, 8)]
            for path in ("alpha/src/tests.rs", "alpha/tests/example.rs"):
                held.append(ledger.hold(magic, path, 1, (self.repo / path).read_text().strip(), "restructure", "value", "constant",
                                        blobs[magic], "outside"))
            blocker = ledger.hold(self.types, "alpha/src/lib.rs", 8, source.splitlines()[7], "type", "u32", "Count",
                                  blobs[self.types], "outside")
            # Both unfiled and filed types work block just the containing test module.
            for filed in (False, True):
                if filed:
                    ledger.file_held(blocker.finding_id, self.proposals / "types.md")
                exemptions = style_proposals.RankExemptions(ledger, self.tip)
                self.assertEqual([exemptions.allows(finding, "values") for finding in held], [False, True, False, True, True])
            issue, = self.file(ledger)
            self.assertEqual({finding.finding_id for finding in ledger.proposal_findings(issue)},
                             {finding.finding_id for finding in (held[1], held[3], held[4])})

    def judge_types(self, ledger: style_ledger.Ledger, path: str) -> None:
        """The types work on path is done: its cell is judged at the tip."""
        blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == self.types)
        ledger.record(self.types, path, self.tip, blob, "clean", ticket="2001", worker="test",
                      input_scope=style_ledger.DeclaredInputScope.RULE)

    def ranked_hold_at_changed_file(self, ledger: style_ledger.Ledger) -> style_ledger.HeldFinding:
        """The names finding's file changes after it was judged, and the types work on the new file is done."""
        finding = self.ranked_hold(ledger)
        _ = self.commit_tip(ledger, {finding.path: "pub fn changed() {}\n"})
        self.judge_types(ledger, finding.path)
        result, lines = self.file_lines(ledger)
        self.assertEqual(result.filed, ())
        self.assertIn(f"waiting {finding.finding_id}: {finding.path} changed since it was judged", lines)
        return finding

    def test_a_lower_rank_finding_reaches_no_decision_while_higher_rank_work_on_its_file_is_open(self) -> None:
        with self.ledger() as ledger:
            finding = self.ranked_hold(ledger)
            result, lines = self.file_lines(ledger)
            self.assertEqual((result.filed, lines.count(f"waiting names: {finding.path} has open types work")), ((), 1))
            self.judge_types(ledger, finding.path)
            result, _ = self.file_lines(ledger)
            issue, = result.filed
            self.assertEqual([row.finding_id for row in ledger.proposal_findings(issue)], [finding.finding_id])

    def test_a_lower_rank_finding_at_a_changed_file_is_filed_once_the_judgment_of_that_file_holds_it_again(self) -> None:
        with self.ledger() as ledger:
            finding = self.ranked_hold_at_changed_file(ledger)
            ledger.ticket_add("2", ticket_owner_id("names"), "read", "names", "alpha", [finding.path], [self.rename])
            ledger.ticket_assign("2", "main")
            _ = ledger.ticket_base("2")
            _ = self.hold(ledger, ticket="2", kind="restructure")
            ledger.ticket_drop("2")
            issue, = self.file(ledger)
            self.assertEqual([row.finding_id for row in ledger.proposal_findings(issue)], [finding.finding_id])

    def test_a_lower_rank_finding_at_a_changed_file_is_withdrawn_by_the_judgment_of_that_file_that_does_not_hold_it(self) -> None:
        with self.ledger() as ledger:
            finding = self.ranked_hold_at_changed_file(ledger)
            blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == self.rename)
            ledger.record(self.rename, finding.path, self.tip, blob, "clean", ticket="2", worker="test",
                          input_scope=style_ledger.DeclaredInputScope.RULE)
            result, lines = self.file_lines(ledger)
            self.assertEqual(result.filed, ())
            self.assertTrue(any(line.startswith(f"withdraw {finding.finding_id} ") for line in lines), lines)
            row, = ledger.named_held([finding.finding_id])
            self.assertIsInstance(row.state, style_ledger.Withdrawn)
            self.assertIsInstance(cast(style_ledger.Withdrawn, row.state).by, style_ledger.JudgedAgain)

    def file_lines(self, ledger: style_ledger.Ledger) -> tuple[FilingResult, list[str]]:
        with redirect_stdout(io.StringIO()) as output:
            result = style_proposals.file_proposals(ledger, self.proposals, "parent")
        return result, output.getvalue().splitlines()

    def waiting(self) -> list[str]:
        """The proposals /next shows: the ones waiting for the user's review."""
        return [entry.key for entry in proposals_table.issue_entries(open_issues(self.proposals, "proposal"))[0]]

    def test_a_decision_under_an_always_approved_rule_files_approved_by_the_rule_and_never_waits_for_the_user(self) -> None:
        self.standing_units("names")
        with self.ledger() as ledger:
            _ = self.hold(ledger, rule=self.always)
            result, lines = self.file_lines(ledger)
            issue, = result.filed
            fields = frontmatter(issue)
            self.assertNotIn("showrunner", fields)
            self.assertNotIn("plan", fields)
            self.assertEqual({name: fields[name] for name in ("unit", "approved_by", "approved_in", "stage")},
                             {"unit": [proposal_issue.staff_reference("sample-style/sample-style-names", "unit").id],
                              "approved_by": [f"rule {self.always}"],
                              "approved_in": [proposal_issue.staff_reference("sample-style", "showrunner").id], "stage": ["active"]})
            self.assertIn(f"approved {issue}: rule {self.always} is always approved", lines)
            self.assertEqual(self.progress(issue), (["active"], proposal_issue.InProgress()))
            self.assertEqual(self.waiting(), [])

    def test_combined_owner_uses_the_route_actor_for_approval_and_proposer(self) -> None:
        for kind, actor in (("style", "sample-style"), ("product", "cargo-liner")):
            with self.subTest(kind=kind):
                self.standing_units("names", unit_name="cargo-liner-style", kind=kind)
                with self.ledger() as ledger:
                    _ = self.hold(ledger, rule=self.always, line=1 if kind == "style" else 2)
                    result, _ = self.file_lines(ledger)
                    issue, = result.filed
                    fields = frontmatter(issue)
                    owner = proposal_issue.staff_reference(f"{actor}/cargo-liner-style", "unit").id
                    self.assertEqual(fields["unit"], [owner])
                    self.assertEqual(fields["approved_in"], [proposal_issue.staff_reference(actor, "showrunner").id])
                    self.assertEqual(fields["proposed_by"], [proposal_issue.staff_reference(actor, "showrunner").id])
                    doc = self.repo / f"docs/{actor}-production.md"
                    self.assertEqual(set(style_proposals.family_units(doc).values()), {owner})
                    self.assertEqual(set(style_proposals.family_units(doc)), set(add_style.FAMILIES))
                    issue.unlink()

    def test_a_rule_without_approval_files_a_decision_that_waits_for_the_user(self) -> None:
        self.standing_units("names")
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            result, lines = self.file_lines(ledger)
            issue, = result.filed
            self.assertEqual(frontmatter(issue)["unit"], [])
            self.assertNotIn("approved_by", frontmatter(issue))
            self.assertFalse(any(line.startswith("approved ") for line in lines))
            self.assertEqual(self.waiting(), [str(issue)])

    def test_an_always_approved_rule_with_no_unit_of_its_family_skips_its_decision(self) -> None:
        self.standing_units("types")
        with self.ledger() as ledger:
            finding = self.hold(ledger, rule=self.always)
            result, lines = self.file_lines(ledger)
            issue = self.proposals / style_proposals.batch_name(style_proposals.decision_key(finding, ("alpha", "beta")))
            self.assertEqual((result.filed, result.skipped), ((), (issue,)))
            self.assertIn(f"skipped {issue}: rule {self.always} is always approved, but no names unit builds it", lines)
            self.assertFalse(issue.exists())

    def test_planning_takes_a_rule_approved_decision_as_it_takes_a_user_approved_one(self) -> None:
        self.standing_units("names")
        with self.ledger() as ledger:
            _ = self.hold(ledger, rule=self.always)
            _ = self.hold(ledger, crate="beta")
            result, _ = self.file_lines(ledger)
            by_rule, by_user = sorted(result.filed, key=lambda path: frontmatter(path)["style_rule"] != [self.always])
            self.issue_command("approve", str(by_user), "--by", "user", "--showrunner", "sample-style",
                               "--unit", proposal_issue.staff_reference("sample-style/sample-style-names", "unit").id, "--plan", "docs/style-production/units/names-unit.md")
            owner = proposal_issue.staff_reference("sample-style/sample-style-names", "unit")
            retired = fixture_member("unit", name=unit_names.name("retired-names"), parent=owner.parent)
            for approved_unit in (owner.id, retired.id):
                with self.subTest(approved_unit=approved_unit):
                    for issue in (by_rule, by_user):
                        text, _ = proposal_issue.set_fields(issue.read_text(), {"unit": approved_unit}, issue)
                        _ = issue.write_text(text)
                    self.assertEqual({item.path for item in style_proposals.approved_decisions(self.proposals, owner.id)},
                                     {by_rule, by_user})

    def filed_before_always(self, ledger: style_ledger.Ledger, *answer: str) -> Path:
        """A decision filed under the rule before it said `approval: always`, given the answer, then the field added."""
        self.standing_units("names")
        text = (self.catalog / "always.md").read_text()
        _ = (self.catalog / "always.md").write_text(text.replace("approval: always\n", ""))
        _ = self.hold(ledger, rule=self.always)
        issue, = self.file_lines(ledger)[0].filed
        if answer:
            self.issue_command(answer[0], str(issue), *answer[1:])
        _ = (self.catalog / "always.md").write_text(text)
        return issue

    def test_an_open_decision_filed_before_its_rule_was_always_approved_is_approved_at_the_next_file(self) -> None:
        with self.ledger() as ledger:
            issue = self.filed_before_always(ledger)
            self.assertEqual(self.waiting(), [str(issue)])
            _, lines = self.file_lines(ledger)
            self.assertIn(f"approved {issue}: rule {self.always} is always approved", lines)
            self.assertEqual((frontmatter(issue)["unit"], frontmatter(issue)["approved_by"], frontmatter(issue)["approved_in"]),
                             ([proposal_issue.staff_reference("sample-style/sample-style-names", "unit").id], [f"rule {self.always}"], [proposal_issue.staff_reference("sample-style", "showrunner").id]))
            self.assertEqual(self.waiting(), [])

    def test_a_declined_decision_stays_declined_when_its_rule_becomes_always_approved(self) -> None:
        with self.ledger() as ledger:
            issue = self.filed_before_always(ledger, "decline-answer", "--words", "no")
            _, lines = self.file_lines(ledger)
            self.assertFalse(any(line.startswith("approved ") for line in lines))
            self.assertNotIn("approved_by", frontmatter(issue))
            self.assertEqual(frontmatter(issue)["style_answer"], ["declined"])

    def test_a_user_approved_decision_keeps_its_bytes_when_its_rule_becomes_always_approved(self) -> None:
        with self.ledger() as ledger:
            issue = self.filed_before_always(ledger, "approve", "--by", "user", "--showrunner", "parent",
                                             "--unit", "names", "--plan", "unit.md")
            before = issue.read_bytes()
            _, lines = self.file_lines(ledger)
            self.assertFalse(any(line.startswith("approved ") for line in lines))
            self.assertEqual(issue.read_bytes(), before)

    def test_a_decision_of_another_production_in_the_shared_folder_stays_unanswered(self) -> None:
        with self.ledger() as ledger:
            issue = self.filed_before_always(ledger)
            foreign = self.proposals / "style always other 00000000.md"
            _ = foreign.write_bytes(issue.read_bytes().replace(b"style_crate: \"alpha\"", b"style_crate: \"other\""))
            before = foreign.read_bytes()
            _ = self.file_lines(ledger)
            self.assertEqual(foreign.read_bytes(), before)
            self.assertEqual(frontmatter(issue)["approved_by"], [f"rule {self.always}"])

    def test_an_approval_written_after_the_first_read_is_kept_byte_for_byte(self) -> None:
        with self.ledger() as ledger:
            issue = self.filed_before_always(ledger, "approve", "--by", "user", "--showrunner", "parent",
                                             "--unit", "names", "--plan", "unit.md")
            before = issue.read_bytes()
            # The first read sees no answer, as it would before the user's approval reached the file.
            with mock.patch.object(style_proposals, "decision_answer", return_value=proposal_issue.UnansweredDecision()):
                _, lines = self.file_lines(ledger)
            self.assertEqual(issue.read_bytes(), before)
            self.assertFalse(any(line.startswith("approved ") for line in lines))

    def test_an_open_decision_under_a_rule_without_approval_still_waits_at_the_next_file(self) -> None:
        self.standing_units("names")
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            issue, = self.file_lines(ledger)[0].filed
            _, lines = self.file_lines(ledger)
            self.assertFalse(any(line.startswith("approved ") for line in lines))
            self.assertEqual(self.waiting(), [str(issue)])

    def test_reopen_files_a_rule_approved_decision_again_still_approved_by_the_rule(self) -> None:
        self.standing_units("names")
        with self.ledger() as ledger:
            finding = self.hold(ledger, rule=self.always, before="Kind::Size", after="Kind::Length")
            result, _ = self.file_lines(ledger)
            issue, = result.filed
            self.built_before_the_check(ledger, finding)
            self.issue_command("close", str(issue), "--reason", "built in test")
            self.assertEqual(self.reopen_output(ledger, issue),
                             f"filed again {finding.finding_id} in {issue}: Kind::Size -> Kind::Length not applied in {finding.path}\n")
            self.assertEqual((frontmatter(issue)["status"], frontmatter(issue)["approved_by"]), (["open"], [f"rule {self.always}"]))
            self.assertEqual(self.progress(issue), (["active"], proposal_issue.InProgress()))
            self.assertEqual(self.waiting(), [])

    def approved_decision(self, ledger: style_ledger.Ledger, *findings: style_ledger.HeldFinding) -> Path:
        issue, = self.file(ledger)
        self.assertEqual({item.finding_id for item in ledger.proposal_findings(issue)},
                         {finding.finding_id for finding in findings})
        self.issue_command("approve", str(issue), "--by", "user", "--showrunner", "parent", "--unit", "names", "--plan", "unit.md")
        return issue

    def merge_ticket(self, ledger: style_ledger.Ledger, ticket: str, issue: Path,
                     *findings: style_ledger.HeldFinding) -> tuple[style_ledger.FindingNotBuilt, ...]:
        ledger.ticket_add(ticket, ticket_owner_id("names"), "proposal", "names", "alpha", ["alpha/src/lib.rs"], [self.rename],
                          proposal=str(issue), finding_ids=tuple(finding.finding_id for finding in findings))
        ledger.ticket_assign(ticket, "main")
        ledger.ticket_checkpoint(ticket, self.tip)
        return merged_not_built(ledger.ticket_merge(ticket))

    def decision_closed_as_built(self, ledger: style_ledger.Ledger) -> tuple[Path, tuple[style_ledger.HeldFinding, ...]]:
        """An approved decision closed as built with only the first of its 3 renames in the code."""
        findings = (self.hold(ledger), self.hold(ledger, line=2, before="Kind::Size", after="Kind::Length"),
                    self.hold(ledger, line=3, before="Kind::Rate", after="Kind::Speed"))
        issue = self.approved_decision(ledger, *findings)
        _ = self.merge_ticket(ledger, "1", issue, *findings)
        self.built_before_the_check(ledger, *findings[1:])
        with redirect_stdout(io.StringIO()):
            style_proposals.complete(ledger)
        self.assertEqual(frontmatter(issue)["status"], ["closed"])
        return issue, findings

    def closed_old_issue(self, ledger: style_ledger.Ledger,
                         crate: str = "alpha") -> tuple[Path, style_ledger.HeldFinding, style_ledger.HeldFinding]:
        """An old issue closed as built with only the first of its 2 renames in the code."""
        applied = self.hold(ledger, crate=crate)
        missing = self.hold(ledger, crate=crate, line=2, before="Kind::Size", after="Kind::Length")
        old = self.legacy_issue(ledger, "old", applied, missing)
        self.built_before_the_check(ledger, applied, missing)
        self.issue_command("close", str(old), "--reason", "built in 1")
        return old, applied, missing

    def built_before_the_check(self, ledger: style_ledger.Ledger, *findings: style_ledger.HeldFinding) -> None:
        """Mark the findings built as a merge did before the applied check, whether or not their change is in the code."""
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.executemany("UPDATE held_findings SET state='built' WHERE finding_id=?",
                                       [(finding.finding_id,) for finding in findings])

    def written(self, ledger: style_ledger.Ledger) -> tuple[tuple[style_ledger.HeldFinding, ...], dict[Path, bytes]]:
        """The ledger's findings and the bytes of each issue, to show that a run wrote nothing."""
        return (tuple(ledger.held_findings(style_ledger.AllHeldFindings())),
                {path: path.read_bytes() for path in self.proposals.glob("*.md")})

    def reopen_output(self, ledger: style_ledger.Ledger, issue: Path) -> str:
        with redirect_stdout(io.StringIO()) as output:
            _ = style_proposals.reopen(ledger, issue, "parent")
        return output.getvalue()

    def assert_file_times(self, errors: str, *, findings: int, decisions: int, skipped: int = 0) -> None:
        diagnostic = f"style_proposals: skipped {skipped} decisions\n" if skipped else ""
        seconds = r"\d+\.\d s"
        pattern = (rf"\A{diagnostic}style_proposals: file times open {seconds}, follow {seconds}, "
                   rf"withdrawal {seconds}, read {seconds}, write {seconds} "
                   rf"\({findings} findings in {decisions} decisions\), refresh {seconds}, total {seconds}\n\Z")
        self.assertRegex(errors, pattern)

    def test_a_later_finding_reopens_an_approved_decision_closed_by_hand_with_every_finding_built(self) -> None:
        with self.ledger() as ledger:
            first = self.hold(ledger)
            issue = self.approved_decision(ledger, first)
            self.built_before_the_check(ledger, first)
            self.issue_command("close", str(issue), "--reason", "built by names phases 99 and 100")
            later = self.hold(ledger, line=2)
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = style_proposals.main(["file", "--repo", str(self.repo), "--proposals", str(self.proposals), "--parent", "parent"])
        self.assertEqual(code, 0)
        self.assert_file_times(errors.getvalue(), findings=1, decisions=1)
        self.assertIn(f"filed {issue}", output.getvalue().splitlines())
        fields = frontmatter(issue)
        self.assertEqual((fields["status"], fields["stage"], fields["unit"], fields["style_count"]),
                         (["open"], ["active"], [proposal_issue.staff_reference("names", "unit").id], ["2"]))
        self.assertNotIn("reason", fields)
        with self.ledger() as ledger:
            self.assertEqual(next(item.state for item in ledger.proposal_findings(issue)
                                  if item.finding_id == later.finding_id), style_ledger.Filed(issue))

    def test_a_later_finding_reopens_an_approved_decision_closed_by_hand_with_its_findings_built_or_waived(self) -> None:
        with self.ledger() as ledger:
            first, second = self.hold(ledger), self.hold(ledger, line=2)
            issue = self.approved_decision(ledger, first, second)
            self.built_before_the_check(ledger, first)
            _ = ledger.decline_findings((second.finding_id,), "No", style_ledger.WaiveByPerson("user"))
            self.issue_command("close", str(issue), "--reason", "done by hand")
            later = self.hold(ledger, line=3)
            self.assertEqual(self.file(ledger), (issue,))
            self.assertEqual((frontmatter(issue)["status"], frontmatter(issue)["unit"]), (["open"], [proposal_issue.staff_reference("names", "unit").id]))
            self.assertEqual(next(item.state for item in ledger.proposal_findings(issue)
                                  if item.finding_id == later.finding_id), style_ledger.Filed(issue))

    def test_migration_moves_findings_into_an_approved_decision_closed_by_hand_and_reopens_it(self) -> None:
        with self.ledger() as ledger:
            first = self.hold(ledger)
            issue = self.approved_decision(ledger, first)
            self.built_before_the_check(ledger, first)
            self.issue_command("close", str(issue), "--reason", "built by names phases 99 and 100")
            later = self.hold(ledger, line=2)
            old = self.legacy_issue(ledger, "old", later)
            self.assertIn(f"reopen {issue}", self.migration_lines(ledger, dry_run=False))
            self.assertEqual((frontmatter(issue)["status"], frontmatter(issue)["stage"]), (["open"], ["active"]))
            self.assertEqual(next(item.state for item in ledger.proposal_findings(issue)
                                  if item.finding_id == later.finding_id), style_ledger.Filed(issue))
            self.assertEqual(frontmatter(old)["status"], ["closed"])

    def test_a_closed_approved_decision_with_a_filed_finding_refuses_a_later_finding(self) -> None:
        with self.ledger() as ledger:
            first, second = self.hold(ledger), self.hold(ledger, line=2)
            issue = self.approved_decision(ledger, first, second)
            self.built_before_the_check(ledger, first)
            self.issue_command("close", str(issue), "--reason", "built in 1")
            later = self.hold(ledger, line=3)
            before = issue.read_bytes()
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = style_proposals.main(["file", "--repo", str(self.repo), "--proposals", str(self.proposals), "--parent", "parent"])
        self.assertEqual(code, 1)
        self.assert_file_times(errors.getvalue(), findings=0, decisions=0, skipped=1)
        self.assertIn(f"skipped {issue}: closed decision has unbuilt findings", output.getvalue().splitlines())
        self.assertEqual(issue.read_bytes(), before)
        with self.ledger() as ledger:
            self.assertEqual(next(item.state for item in ledger.held_findings(style_ledger.AllHeldFindings())
                                  if item.finding_id == later.finding_id), style_ledger.Unfiled())

    def test_a_closed_unanswered_decision_with_a_hand_reason_refuses_a_later_finding(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            issue, = self.file(ledger)
            self.issue_command("close", str(issue), "--reason", "closed by hand")
            _ = self.hold(ledger, line=2)
            before = issue.read_bytes()
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = style_proposals.main(["file", "--repo", str(self.repo), "--proposals", str(self.proposals), "--parent", "parent"])
        self.assertEqual(code, 1)
        self.assert_file_times(errors.getvalue(), findings=0, decisions=0, skipped=1)
        self.assertIn(f"skipped {issue}: closed decision has no approval", output.getvalue().splitlines())
        self.assertEqual(issue.read_bytes(), before)

    def test_a_closed_unanswered_decision_whose_findings_were_withdrawn_reopens_with_no_answer_for_a_later_finding(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            issue, = self.file(ledger)
            rule = self.catalog / "names.md"
            kept = rule.read_text()
            _ = self.newer_verdict(ledger, self.newer_rule_text(), "exception")
            _ = self.withdraw(ledger)
            self.assertEqual(frontmatter(issue)["status"], ["closed"])
            self.assertTrue(frontmatter(issue)["reason"][0].startswith("nothing left to build: withdrawn: "))
            _ = rule.write_text(kept)
            later = self.hold(ledger, line=2)
            self.assertEqual(self.file(ledger), (issue,))
            fields = frontmatter(issue)
            self.assertEqual((fields["status"], fields["stage"]), (["open"], ["backlog"]))
            self.assertFalse(fields.get("unit"))
            self.assertEqual(next(item.state for item in ledger.proposal_findings(issue)
                                  if item.finding_id == later.finding_id), style_ledger.Filed(issue))

    def test_migration_refuses_a_closed_approved_decision_with_a_filed_finding_before_any_write(self) -> None:
        with self.ledger() as ledger:
            first, second = self.hold(ledger), self.hold(ledger, line=2)
            issue = self.approved_decision(ledger, first, second)
            self.built_before_the_check(ledger, first)
            self.issue_command("close", str(issue), "--reason", "built in 1")
            later = self.hold(ledger, line=3)
            _ = self.legacy_issue(ledger, "old", later)
            before = self.written(ledger)
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = style_proposals.main(["migrate", "--repo", str(self.repo), "--proposals", str(self.proposals), "--parent", "parent"])
        self.assertEqual(code, 1)
        self.assertEqual(errors.getvalue(), f"style_proposals: {issue}: closed decision has unbuilt findings\n")
        with self.ledger() as ledger:
            self.assertEqual(self.written(ledger), before)

    def test_complete_keeps_a_decision_open_until_its_unapplied_rename_is_built(self) -> None:
        with self.ledger() as ledger:
            applied = self.hold(ledger)
            missing = self.hold(ledger, line=2, before="Kind::Size", after="Kind::Length")
            issue = self.approved_decision(ledger, applied, missing)
            self.assertEqual(self.merge_ticket(ledger, "1", issue, applied, missing),
                             (style_ledger.FindingNotBuilt(missing.finding_id, approved_renames.RenameNotApplied(missing.path)),))
            with redirect_stdout(io.StringIO()):
                style_proposals.complete(ledger)
            self.assertEqual(frontmatter(issue)["status"], ["open"])
            self.write("alpha/src/lib.rs", "pub enum Kind { Count, Length }\n")
            _ = self.git("commit", "-qam", "Rename Size to Length")
            self.tip = self.git("rev-parse", "HEAD")
            _ = self.git("update-ref", "refs/heads/style/main", self.tip)
            ledger.set_tip(self.tip, "style/main")
            self.assertEqual(self.merge_ticket(ledger, "2", issue, missing), ())
            with redirect_stdout(io.StringIO()):
                style_proposals.complete(ledger)
            self.assertEqual(frontmatter(issue)["status"], ["closed"])
            self.assertIn("2", frontmatter(issue)["reason"][0])

    def test_reopen_files_again_the_renames_a_built_decision_lacks_and_opens_it_approved(self) -> None:
        with self.ledger() as ledger:
            issue, findings = self.decision_closed_as_built(ledger)
            self.assertEqual(self.reopen_output(ledger, issue), "".join(
                f"filed again {finding.finding_id} in {issue}: {finding.before} -> {finding.after} "
                + f"not applied in {finding.path}\n" for finding in findings[1:]))
            held = {finding.finding_id: finding for finding in ledger.proposal_findings(issue)}
            self.assertIsInstance(held[findings[0].finding_id].state, style_ledger.Built)
            for finding in findings[1:]:
                self.assertEqual(held[finding.finding_id].state, style_ledger.Filed(issue))
                self.assertIsInstance(held[finding.finding_id].build_ticket, style_ledger.NoBuildTicket)
            self.assertEqual(frontmatter(issue)["status"], ["open"])
            self.assertEqual([item.path for item in style_proposals.approved_decisions(self.proposals, "names")], [issue])

    def test_reopen_moves_the_unapplied_renames_of_a_closed_old_issue_to_an_approved_decision(self) -> None:
        with self.ledger() as ledger:
            old, applied, missing = self.closed_old_issue(ledger)
            output = self.reopen_output(ledger, old)
            decision, = (path for path in self.proposals.glob("*.md") if "style_rule" in frontmatter(path))
            # Reopen prints only its own lines: not the lines of migrate's move, and not the notices of a new decision.
            self.assertEqual(output, f"filed again {missing.finding_id} in {decision}: Kind::Size -> Kind::Length "
                             + f"not applied in {missing.path}\n")
            self.assertEqual([(item.finding_id, item.state) for item in ledger.proposal_findings(decision)],
                             [(missing.finding_id, style_ledger.Filed(decision))])
            self.assertEqual([(item.finding_id, isinstance(item.state, style_ledger.Built))
                              for item in ledger.proposal_findings(old)], [(applied.finding_id, True)])
            self.assertEqual([item.path for item in style_proposals.approved_decisions(self.proposals, "names")], [decision])
            self.assertEqual(frontmatter(old)["status"], ["closed"])

    def test_reopen_dry_run_prints_the_lines_and_writes_nothing(self) -> None:
        with self.ledger() as ledger:
            issue, _ = self.decision_closed_as_built(ledger)
            database = ledger.database
        state = database.parent.parent
        before = {path: path.read_bytes() for path in state.rglob("*") if path.is_file()}
        issues = {path: path.read_bytes() for path in self.proposals.glob("*.md")}
        with redirect_stdout(io.StringIO()) as output:
            result = style_proposals.main(["reopen", "--repo", str(self.repo), "--issue", str(issue),
                                           "--parent", "parent", "--dry-run"])
        self.assertEqual(result, 0)
        self.assertEqual(output.getvalue().count("filed again "), 2)
        self.assertEqual({path: path.read_bytes() for path in state.rglob("*") if path.is_file()}, before)
        self.assertEqual({path: path.read_bytes() for path in self.proposals.glob("*.md")}, issues)

    def test_reopen_called_with_dry_run_writes_no_ledger_row_and_no_issue_byte(self) -> None:
        with self.ledger() as ledger:
            issue, _ = self.decision_closed_as_built(ledger)
            old, _, _ = self.closed_old_issue(ledger, "beta")
            before = self.written(ledger)
            with redirect_stdout(io.StringIO()) as output:
                for target in (issue, old):
                    _ = style_proposals.reopen(ledger, target, "parent", dry_run=True)
            self.assertEqual(output.getvalue().count("filed again "), 3)
            self.assertEqual(self.written(ledger), before)

    def test_reopen_refuses_an_old_issue_it_cannot_move_before_any_write(self) -> None:
        with self.ledger() as ledger:
            old, _, missing = self.closed_old_issue(ledger)
            _ = old.write_text(re.sub(r"style_findings: \[[^\]]*\]", f"style_findings: [{missing.finding_id}, unknown]",
                                      old.read_text()))
            before = self.written(ledger)
            with self.assertRaisesRegex(style_ledger.LedgerError, re.escape(f"{old}: unknown findings")):
                _ = style_proposals.reopen(ledger, old, "parent")
            self.assertEqual(self.written(ledger), before)

    def test_reopen_moves_only_what_it_files_again_past_the_decision_of_a_finding_migrate_moved(self) -> None:
        with self.ledger() as ledger:
            applied = self.hold(ledger)
            missing = self.hold(ledger, line=2, before="Kind::Size", after="Kind::Length")
            other = self.hold(ledger, crate="beta", line=3, before="Kind::Rate", after="Kind::Speed")
            old = self.legacy_issue(ledger, "old", applied, missing, other)
            self.built_before_the_check(ledger, applied, missing)
            with redirect_stdout(io.StringIO()):
                style_proposals.migrate(ledger, self.proposals, "parent")
            moved_to, = (path for path in self.proposals.glob("style *.md"))
            self.assertEqual([item.finding_id for item in ledger.proposal_findings(moved_to)], [other.finding_id])
            ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "beta", [other.path], [self.rename],
                              proposal=str(moved_to), finding_ids=(other.finding_id,))
            with redirect_stdout(io.StringIO()) as output:
                _ = style_proposals.reopen(ledger, old, "parent", dry_run=True)
            self.assertEqual(output.getvalue().count(f"filed again {missing.finding_id} in "), 1)
            ledger.ticket_drop("1")
            style_proposals.decline(ledger, moved_to, "not now")
            output = self.reopen_output(ledger, old)
            decision, = (path for path in self.proposals.glob("style *.md") if path != moved_to)
            self.assertEqual(output, f"filed again {missing.finding_id} in {decision}: Kind::Size -> Kind::Length "
                             + f"not applied in {missing.path}\n")
            self.assertEqual([(item.finding_id, item.state) for item in ledger.proposal_findings(decision)],
                             [(missing.finding_id, style_ledger.Filed(decision))])
            self.assertIsInstance(ledger.proposal_findings(moved_to)[0].state, style_ledger.Waived)

    def test_reopen_opens_a_built_decision_before_it_moves_findings_into_it(self) -> None:
        with self.ledger() as ledger:
            decision, _ = self.decision_closed_as_built(ledger)
            applied = self.hold(ledger, line=4)
            missing = self.hold(ledger, line=5, before="Kind::Rate", after="Kind::Speed")
            old = self.legacy_issue(ledger, "old", applied, missing)
            self.built_before_the_check(ledger, applied, missing)
            self.issue_command("close", str(old), "--reason", "built in 1")

            def stop_at_reopen(*arguments: str) -> None:
                if arguments[0] == "reopen":
                    raise style_ledger.LedgerError("stopped")
                self.issue_command(*arguments)

            with mock.patch.object(style_proposals, "proposal_command", side_effect=stop_at_reopen), \
                    self.assertRaisesRegex(style_ledger.LedgerError, "stopped"):
                _ = style_proposals.reopen(ledger, old, "parent")
            self.assertEqual([(item.finding_id, type(item.state)) for item in ledger.proposal_findings(old)],
                             [(applied.finding_id, style_ledger.Built), (missing.finding_id, style_ledger.Built)])
            self.assertEqual(frontmatter(decision)["status"], ["closed"])
            _ = self.reopen_output(ledger, old)
            self.assertEqual(ledger.proposal_findings(decision)[-1].finding_id, missing.finding_id)
            self.assertEqual(ledger.proposal_findings(decision)[-1].state, style_ledger.Filed(decision))
            self.assertEqual(frontmatter(decision)["status"], ["open"])

    def test_reopen_refuses_until_a_sync_takes_in_a_merged_ticket(self) -> None:
        with self.ledger() as ledger:
            missing = self.hold(ledger, before="Kind::Size", after="Kind::Length")
            issue = self.approved_decision(ledger, missing)
            synced = self.tip
            self.write("alpha/src/lib.rs", "pub enum Kind { Count, Length }\n")
            _ = self.git("commit", "-qam", "Rename Size to Length")
            self.tip = self.git("rev-parse", "HEAD")
            _ = self.git("update-ref", "refs/heads/style/main", self.tip)
            self.assertEqual(self.merge_ticket(ledger, "1", issue, missing), ())
            with redirect_stdout(io.StringIO()):
                style_proposals.complete(ledger)
            before = self.written(ledger)
            with self.assertRaisesRegex(style_ledger.LedgerError, re.escape(
                    f"{issue}: merged ticket 1 is not in synced commit {synced[:7]}; sync first")):
                _ = style_proposals.reopen(ledger, issue, "parent")
            self.assertEqual(self.written(ledger), before)
            ledger.set_tip(self.tip, "style/main")
            self.assertEqual(self.reopen_output(ledger, issue), "nothing to reopen: every built finding is applied\n")


    def test_reopen_refuses_an_old_issue_whose_decision_has_no_answer_or_is_declined(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger, line=3, before="Kind::Rate", after="Kind::Speed")
            decision, = self.file(ledger)
            old, _, _ = self.closed_old_issue(ledger)
            for answer in ("has no answer", "is declined"):
                if answer == "is declined":
                    style_proposals.decline(ledger, decision, "not now")
                before = self.written(ledger)
                with self.subTest(answer=answer), self.assertRaisesRegex(
                        style_ledger.LedgerError, re.escape(f"{old}: decision {decision} {answer}")):
                    _ = style_proposals.reopen(ledger, old, "parent")
                self.assertEqual(self.written(ledger), before)

    def test_reopen_refuses_while_a_ticket_builds_the_issue(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger, before="Kind::Size", after="Kind::Length")
            issue = self.approved_decision(ledger, finding)
            ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "alpha", [finding.path], [self.rename],
                              proposal=str(issue), finding_ids=(finding.finding_id,))
            with self.assertRaisesRegex(style_ledger.LedgerError, "open ticket 1 builds it"):
                _ = style_proposals.reopen(ledger, issue, "parent")
            self.assertEqual(ledger.proposal_findings(issue)[0].build_ticket, style_ledger.BuildTicket("1"))

    def test_reopen_prints_the_nothing_line_when_every_built_rename_is_applied(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            issue = self.approved_decision(ledger, finding)
            self.assertEqual(self.merge_ticket(ledger, "1", issue, finding), ())
            with redirect_stdout(io.StringIO()):
                style_proposals.complete(ledger)
            self.assertEqual(self.reopen_output(ledger, issue), "nothing to reopen: every built finding is applied\n")
            self.assertEqual(frontmatter(issue)["status"], ["closed"])

    def built_decision(self, ledger: style_ledger.Ledger,
                       crate: str) -> tuple[Path, style_ledger.HeldFinding, style_ledger.HeldFinding]:
        """An approved decision in crate whose 2 renames a merge marked built before the check; only the first is in the code."""
        applied = self.hold(ledger, crate=crate)
        missing = self.hold(ledger, crate=crate, line=2, before="Kind::Size", after="Kind::Length")
        issue = self.approved_decision(ledger, applied, missing)
        self.built_before_the_check(ledger, applied, missing)
        return issue, applied, missing

    def reopen_all(self, *arguments: str) -> tuple[int, list[str], str]:
        """The exit code, stdout lines and stderr of reopen --all."""
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            result = style_proposals.main(["reopen", "--repo", str(self.repo), "--all", *arguments])
        return result, output.getvalue().splitlines(), errors.getvalue()

    def filed_again_line(self, issue: Path, finding: style_ledger.HeldFinding) -> str:
        return f"filed again {finding.finding_id} in {issue}: Kind::Size -> Kind::Length not applied in {finding.path}"

    def test_reopen_all_files_again_the_unapplied_renames_of_every_approved_decision(self) -> None:
        with self.ledger() as ledger:
            # Decisions run in path order, and the alpha decision's name sorts first.
            decisions = (self.built_decision(ledger, "alpha"), self.built_decision(ledger, "beta"))
        self.assertEqual(self.reopen_all(), (0, [*(self.filed_again_line(issue, missing) for issue, _, missing in decisions),
                                                 "totals: reopen 2, filed again 2, cannot check 0, restructure not checked 0, skipped 0"], ""))
        with self.ledger() as ledger:
            for issue, applied, missing in decisions:
                self.assertEqual({finding.finding_id: finding.state for finding in ledger.proposal_findings(issue)},
                                 {applied.finding_id: style_ledger.Built(issue), missing.finding_id: style_ledger.Filed(issue)})

    def test_reopen_all_skips_a_refused_decision_and_reopens_the_others(self) -> None:
        with self.ledger() as ledger:
            reopened, _, missing = self.built_decision(ledger, "alpha")
            refused, _, kept = self.built_decision(ledger, "beta")
            later = self.hold(ledger, crate="beta", line=3, before="Kind::Rate", after="Kind::Speed")
            self.assertEqual(self.file(ledger), (refused,))
            ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "beta", [later.path], [self.rename],
                              proposal=str(refused), finding_ids=(later.finding_id,))
        # Decisions run in path order, and the alpha decision's name sorts first.
        self.assertEqual(self.reopen_all(), (1, [self.filed_again_line(reopened, missing),
                                                 f"skipped {refused}: open ticket 1 builds it",
                                                 "totals: reopen 1, filed again 1, cannot check 0, restructure not checked 0, skipped 1"],
                                             "style_proposals: skipped 1 issues\n"))
        with self.ledger() as ledger:
            states = {finding.finding_id: finding.state for finding in ledger.held_findings(style_ledger.AllHeldFindings())}
        self.assertEqual((states[missing.finding_id], states[kept.finding_id]),
                         (style_ledger.Filed(reopened), style_ledger.Built(refused)))

    def test_reopen_all_dry_run_prints_the_lines_of_the_run_and_writes_nothing(self) -> None:
        with self.ledger() as ledger:
            for crate in ("alpha", "beta"):
                _ = self.built_decision(ledger, crate)
            before = self.written(ledger)
        preview = self.reopen_all("--dry-run")
        with self.ledger() as ledger:
            self.assertEqual(self.written(ledger), before)
        self.assertEqual(self.reopen_all(), preview)

    def test_reopen_all_moves_a_closed_old_issue_under_the_parent_that_its_parent_line_names(self) -> None:
        with self.ledger() as ledger:
            old, _, missing = self.closed_old_issue(ledger)
            _ = old.write_text(old.read_text().replace("Parent: parent\n", "Parent: remove-running-section\n"))
            before = self.written(ledger)
        decision = self.proposals / style_proposals.batch_name(
            style_proposals.DecisionKey(self.rename, "alpha", missing.rule_blob))
        moved = (0, [self.filed_again_line(decision, missing), "totals: reopen 1, filed again 1, cannot check 0, restructure not checked 0, skipped 0"])
        # The issue's own Parent line comes before --parent.
        self.assertEqual(self.reopen_all("--dry-run", "--parent", "given")[:2], moved)
        with self.ledger() as ledger:
            self.assertEqual(self.written(ledger), before)
        self.assertEqual(self.reopen_all("--parent", "given")[:2], moved)
        self.assertIn("Parent: remove-running-section\n", decision.read_text())
        with self.ledger() as ledger:
            self.assertEqual(ledger.proposal_findings(decision)[0].state, style_ledger.Filed(decision))

    def test_reopen_all_prints_a_skip_line_for_each_issue_with_built_findings_that_it_leaves_out(self) -> None:
        with self.ledger() as ledger:
            reopened, _, filed = self.built_decision(ledger, "alpha")
            declined = self.approved_decision(ledger, refused := self.hold(ledger, rule=self.propose, crate="beta", line=5))
            self.built_before_the_check(ledger, refused)
            style_proposals.decline(ledger, declined, "not now")
            old, _, missing = self.closed_old_issue(ledger, "beta")
            _ = old.write_text(old.read_text().replace("Parent: parent\n", ""))
            gone = self.legacy_issue(ledger, "gone", lost := self.hold(ledger, crate="beta", line=6))
            unanswered = self.legacy_issue(ledger, "unanswered", unasked := self.hold(ledger, crate="beta", line=7))
            _ = unanswered.write_text(unanswered.read_text().replace(f'unit: {proposal_issue.staff_reference("names", "unit").id}\n', ""))
            self.issue_command("close", str(unanswered), "--reason", "closed by hand")
            self.built_before_the_check(ledger, lost, unasked)
            gone.unlink()
        self.assertEqual(self.reopen_all("--dry-run"), (1, [
            f"skipped {gone}: missing file", f"skipped {old}: no Parent line; pass --parent",
            self.filed_again_line(reopened, filed), f"skipped {declined}: not approved",
            f"skipped {unanswered}: closed without answer", "totals: reopen 1, filed again 1, cannot check 0, restructure not checked 0, skipped 4"],
            "style_proposals: skipped 4 issues\n"))
        moved_to = self.proposals / style_proposals.batch_name(
            style_proposals.DecisionKey(self.rename, "beta", missing.rule_blob))
        code, lines, _ = self.reopen_all("--parent", "given")
        self.assertEqual((code, lines[1], lines[-1]), (1, self.filed_again_line(moved_to, missing),
                                                        "totals: reopen 2, filed again 2, cannot check 0, restructure not checked 0, skipped 3"))
        self.assertIn("Parent: given\n", moved_to.read_text())

    def test_reopen_all_skips_an_old_issue_whose_decision_has_no_generated_body_and_writes_nothing(self) -> None:
        with self.ledger() as ledger:
            decision = self.approved_decision(ledger, self.hold(ledger, line=4))
            old, _, _ = self.closed_old_issue(ledger)
            _ = decision.write_text(decision.read_text().replace(proposal_issue.GENERATED_START, ""))
            before = self.written(ledger)
        skipped = (1, [f"skipped {old}: {decision}: missing generated decision body",
                       "totals: reopen 0, filed again 0, cannot check 0, restructure not checked 0, skipped 1"], "style_proposals: skipped 1 issues\n")
        self.assertEqual(self.reopen_all("--dry-run"), skipped)
        self.assertEqual(self.reopen_all(), skipped)
        with self.ledger() as ledger:
            self.assertEqual(self.written(ledger), before)

    def test_reopen_all_keeps_the_parent_of_an_existing_decision_that_an_old_issue_moves_into(self) -> None:
        with self.ledger() as ledger:
            decision = self.approved_decision(ledger, self.hold(ledger, line=4))
            _, _, missing = self.closed_old_issue(ledger)
            _ = decision.write_text(decision.read_text().replace("Parent: parent\n", "Parent: other\n"))
        self.assertEqual(self.reopen_all()[:2], (0, [self.filed_again_line(decision, missing),
                                                     "totals: reopen 1, filed again 1, cannot check 0, restructure not checked 0, skipped 0"]))
        self.assertIn("Parent: other\n", decision.read_text())
        self.assertNotIn("Parent: parent\n", decision.read_text())

    def serde_decision(self, ledger: style_ledger.Ledger) -> tuple[Path, style_ledger.HeldFinding, style_ledger.HeldFinding]:
        """An approved beta decision whose 2 renames a merge marked built; neither is in the code.

        The check finds the first not applied. The second is in a file where a serde derive can make names, so it has no check.
        """
        self.write("beta/src/wire.rs", "#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]\n" + APPLIED)
        _ = self.git("add", "--all")
        _ = self.git("commit", "-qm", "Wire kinds")
        self.tip = self.git("rev-parse", "HEAD")
        _ = self.git("update-ref", "refs/heads/style/main", self.tip)
        ledger.set_tip(self.tip, "style/main")
        missing = self.hold(ledger, crate="beta", line=2, before="Kind::Size", after="Kind::Length")
        unchecked = self.hold(ledger, crate="beta", file="wire.rs", line=2, before="Kind::Size", after="Kind::Length")
        issue = self.approved_decision(ledger, missing, unchecked)
        self.built_before_the_check(ledger, missing, unchecked)
        return issue, missing, unchecked

    def reopen_issue(self, issue: Path, *arguments: str) -> tuple[int, list[str], str]:
        """The exit code, stdout lines and stderr of reopen --issue."""
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            result = style_proposals.main(["reopen", "--repo", str(self.repo), "--issue", str(issue),
                                           "--parent", "parent", *arguments])
        return result, output.getvalue().splitlines(), errors.getvalue()

    def cannot_check_line(self, finding: style_ledger.HeldFinding) -> str:
        return (f"cannot check {finding.finding_id} in {finding.path}: Kind::Size -> Kind::Length; "
                + f"pass --finding {finding.finding_id} or --applied {finding.finding_id}")

    def test_reopen_names_each_built_finding_that_the_check_cannot_judge_and_exits_1(self) -> None:
        with self.ledger() as ledger:
            issue, missing, unchecked = self.serde_decision(ledger)
            before = self.written(ledger)
        self.assertEqual(self.reopen_issue(issue, "--dry-run"), (1, [
            self.filed_again_line(issue, missing), self.cannot_check_line(unchecked)],
            "style_proposals: cannot check 1 built findings\n"))
        self.assertEqual(self.reopen_all("--dry-run"), (1, [
            self.filed_again_line(issue, missing), self.cannot_check_line(unchecked),
            "totals: reopen 1, filed again 1, cannot check 1, restructure not checked 0, skipped 0"], "style_proposals: cannot check 1 built findings\n"))
        with self.ledger() as ledger:
            self.assertEqual(self.written(ledger), before)
        # With nothing left to file again, the line stays and the nothing line is left out.
        self.assertEqual(self.reopen_issue(issue)[:2], (1, [self.filed_again_line(issue, missing),
                                                            self.cannot_check_line(unchecked)]))
        self.assertEqual(self.reopen_issue(issue)[:2], (1, [self.cannot_check_line(unchecked)]))

    def test_reopen_finding_files_again_a_built_finding_that_a_person_read_and_records_the_person(self) -> None:
        with self.ledger() as ledger:
            issue, missing, unchecked = self.serde_decision(ledger)
            before = self.written(ledger)
        read = (f"filed again {unchecked.finding_id} in {issue}: Kind::Size -> Kind::Length "
                    + f"in {unchecked.path} by nate: a person read the code")
        # A unique prefix names the finding, and the check still files again the finding it finds not applied.
        filed = (0, [self.filed_again_line(issue, missing), read], "")
        self.assertEqual(self.reopen_issue(issue, "--finding", unchecked.finding_id[:8], "--by", "nate", "--dry-run"), filed)
        with self.ledger() as ledger:
            self.assertEqual(self.written(ledger), before)
        # Reopen strips --by before it stores it.
        self.assertEqual(self.reopen_issue(issue, "--finding", unchecked.finding_id[:8], "--by", " nate "), filed)
        with self.ledger() as ledger:
            held = {finding.finding_id: finding for finding in ledger.proposal_findings(issue)}
        self.assertEqual([(held[finding.finding_id].state, held[finding.finding_id].reading) for finding in (missing, unchecked)],
                         [(style_ledger.Filed(issue), style_ledger.NotReadByPerson()),
                          (style_ledger.Filed(issue), style_ledger.ReadByPerson("nate"))])
        self.assertEqual(frontmatter(issue)["status"], ["open"])

    def test_reopen_finding_refuses_a_name_that_is_not_one_built_finding_of_the_issue_before_any_write(self) -> None:
        with self.ledger() as ledger:
            issue, _, unchecked = self.serde_decision(ledger)
            other, _, _ = self.built_decision(ledger, "alpha")
            outside, = (finding for finding in ledger.proposal_findings(other) if finding.line == 2)
            later = self.hold(ledger, crate="beta", line=4)
            self.assertEqual(self.file(ledger), (issue,))
            before = self.written(ledger)
            for name, refusal in (("zz", "no finding zz in this issue"),
                                  (outside.finding_id, f"no finding {outside.finding_id} in this issue"),
                                  (later.finding_id[:8], f"finding {later.finding_id} is filed, not built")):
                with self.subTest(name=name), self.assertRaisesRegex(style_ledger.LedgerError, re.escape(f"{issue}: {refusal}")):
                    _ = style_proposals.reopen(ledger, issue, "parent",
                                               reading=style_proposals.PersonRead("nate", (unchecked.finding_id,), (name,)))
                self.assertEqual(self.written(ledger), before)
        # A prefix that 2 findings share names neither.
        prefix = unchecked.finding_id[:8]
        twins = tuple(replace(unchecked, finding_id=prefix + suffix) for suffix in ("a", "b"))
        with self.assertRaisesRegex(style_ledger.LedgerError, re.escape(f"{issue}: --applied {prefix} matches 2 findings")):
            _ = style_proposals.named_built_finding(issue, twins, "--applied", prefix)

    def test_reopen_applied_keeps_a_built_finding_that_a_person_read_and_the_check_skips_it_later(self) -> None:
        with self.ledger() as ledger:
            issue, missing, unchecked = self.serde_decision(ledger)
            before = self.written(ledger)
        applied = (0, [self.filed_again_line(issue, missing),
                       f"applied {unchecked.finding_id} in {issue}: Kind::Size -> Kind::Length in {unchecked.path} "
                       + "by nate: a person read the code"], "")
        self.assertEqual(self.reopen_issue(issue, "--applied", unchecked.finding_id[:8], "--by", "nate", "--dry-run"), applied)
        with self.ledger() as ledger:
            self.assertEqual(self.written(ledger), before)
        self.assertEqual(self.reopen_issue(issue, "--applied", unchecked.finding_id[:8], "--by", "nate"), applied)
        with self.ledger() as ledger:
            held = {finding.finding_id: finding for finding in ledger.proposal_findings(issue)}
        self.assertEqual((held[unchecked.finding_id].state, held[unchecked.finding_id].reading),
                         (style_ledger.Built(issue), style_ledger.ReadByPerson("nate")))
        # The person's reading wins over the check: no cannot check line, and no new filing.
        self.assertEqual(self.reopen_all("--dry-run"), (0, [
            "totals: reopen 0, filed again 0, cannot check 0, restructure not checked 0, skipped 0"], ""))

    def test_a_new_build_clears_a_person_reading_so_reopen_judges_the_finding_again(self) -> None:
        with self.ledger() as ledger:
            issue, _, unchecked = self.serde_decision(ledger)
        self.assertEqual(self.reopen_issue(issue, "--finding", unchecked.finding_id, "--by", "nate")[0], 0)
        with self.ledger() as ledger:
            self.assertEqual(ledger.proposal_findings(issue)[1].reading, style_ledger.ReadByPerson("nate"))
            ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "beta", [unchecked.path], [self.rename],
                              proposal=str(issue), finding_ids=(unchecked.finding_id,))
            ledger.ticket_assign("1", "main")
            ledger.ticket_checkpoint("1", self.tip)
            self.assertEqual(ledger.ticket_merge("1"),
                             (style_ledger.FindingNotBuilt(unchecked.finding_id, approved_renames.NoAppliedCheck("rename")),))
            ledger.mark_built(unchecked.finding_id)
            rebuilt = ledger.proposal_findings(issue)[1]
        self.assertEqual((rebuilt.finding_id, rebuilt.state, rebuilt.reading),
                         (unchecked.finding_id, style_ledger.Built(issue), style_ledger.NotReadByPerson()))
        self.assertEqual(self.reopen_issue(issue, "--dry-run"), (1, [self.cannot_check_line(unchecked)],
                                                                 "style_proposals: cannot check 1 built findings\n"))

    def test_reopen_refuses_one_finding_named_by_both_finding_and_applied_before_any_write(self) -> None:
        with self.ledger() as ledger:
            issue, _, unchecked = self.serde_decision(ledger)
            before = self.written(ledger)
        code, lines, errors = self.reopen_issue(issue, "--finding", unchecked.finding_id, "--applied",
                                                unchecked.finding_id[:8], "--by", "nate")
        self.assertEqual((code, lines, errors), (1, [], f"style_proposals: {issue}: finding {unchecked.finding_id} "
                                                    + "is both --finding and --applied\n"))
        with self.ledger() as ledger:
            self.assertEqual(self.written(ledger), before)

    def test_reopen_applied_refuses_a_rename_the_check_finds_not_applied_before_any_write(self) -> None:
        with self.ledger() as ledger:
            issue, missing, _ = self.serde_decision(ledger)
            before = self.written(ledger)
        refusal: tuple[int, list[str], str] = (
            1, [], f"style_proposals: {issue}: finding {missing.finding_id}: the check finds the rename not applied; use --finding\n")
        for dry_run in (("--dry-run",), ()):
            with self.subTest(dry_run=dry_run):
                self.assertEqual(self.reopen_issue(issue, "--applied", missing.finding_id, "--by", "nate", *dry_run), refusal)
                with self.ledger() as ledger:
                    self.assertEqual(self.written(ledger), before)

    def test_reopen_finding_moves_the_built_renames_a_person_read_from_an_old_issue_into_the_open_decision(self) -> None:
        with self.ledger() as ledger:
            self.write("beta/src/wire.rs", "#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]\n" + APPLIED)
            _ = self.git("add", "--all")
            _ = self.git("commit", "-qm", "Wire kinds")
            self.tip = self.git("rev-parse", "HEAD")
            _ = self.git("update-ref", "refs/heads/style/main", self.tip)
            ledger.set_tip(self.tip, "style/main")
            decision = self.approved_decision(ledger, waiting := self.hold(ledger, crate="beta", line=4))
            read = tuple(self.hold(ledger, crate="beta", file="wire.rs", line=line, before="Kind::Size", after="Kind::Length")
                         for line in (2, 3))
            old = self.legacy_issue(ledger, "old", *read)
            self.built_before_the_check(ledger, *read)
            self.issue_command("close", str(old), "--reason", "built in 1")
            before = self.written(ledger)
        arguments = ("--finding", read[0].finding_id, "--finding", read[1].finding_id, "--by", "nate")
        code, lines, _ = self.reopen_issue(old, *arguments, "--dry-run")
        self.assertEqual((code, sorted(lines)), (0, sorted(
            f"filed again {finding.finding_id} in {decision}: Kind::Size -> Kind::Length in {finding.path} "
            + "by nate: a person read the code" for finding in read)))
        with self.ledger() as ledger:
            self.assertEqual(self.written(ledger), before)
        self.assertEqual(self.reopen_issue(old, *arguments)[:2], (code, lines))
        with self.ledger() as ledger:
            held = {finding.finding_id: (finding.state, finding.reading) for finding in ledger.proposal_findings(decision)}
            self.assertEqual(ledger.proposal_findings(old), ())
        self.assertEqual(held, {waiting.finding_id: (style_ledger.Filed(decision), style_ledger.NotReadByPerson()),
                                **{finding.finding_id: (style_ledger.Filed(decision), style_ledger.ReadByPerson("nate"))
                                   for finding in read}})
        self.assertEqual(frontmatter(decision)["status"], ["open"])
        self.assertEqual(frontmatter(old)["status"], ["closed"])

    def test_reopen_counts_a_built_restructure_in_the_totals_with_no_line_and_exit_0(self) -> None:
        with self.ledger() as ledger:
            issue = self.approved_decision(ledger, restructure := self.hold(ledger, crate="beta", kind="restructure",
                                                                            before="Kind", after="Split Kind"))
            self.built_before_the_check(ledger, restructure)
        self.assertEqual(self.reopen_all("--dry-run"), (0, [
            "totals: reopen 0, filed again 0, cannot check 0, restructure not checked 1, skipped 0"], ""))
        self.assertEqual(self.reopen_issue(issue, "--dry-run"), (0, [
            "nothing to reopen: every checked finding is applied; restructure not checked 1"], ""))


    def test_reopen_finding_needs_by_and_issue(self) -> None:
        with self.ledger() as ledger:
            issue, _, unchecked = self.serde_decision(ledger)
        for arguments in (["--issue", str(issue), "--parent", "parent", "--finding", unchecked.finding_id],
                          ["--issue", str(issue), "--parent", "parent", "--by", "nate"],
                          ["--issue", str(issue), "--parent", "parent", "--applied", unchecked.finding_id],
                          ["--all", "--finding", unchecked.finding_id, "--by", "nate"],
                          ["--all", "--applied", unchecked.finding_id, "--by", "nate"],
                          ["--issue", str(issue), "--parent", "parent", "--finding", "", "--by", "nate"],
                          ["--issue", str(issue), "--parent", "parent", "--applied", "  ", "--by", "nate"]):
            with self.subTest(arguments=arguments), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stop:
                _ = style_proposals.main(["reopen", "--repo", str(self.repo), *arguments])
            self.assertEqual(stop.exception.code, 2)


    def test_sites_and_candidates_list_the_ledger_records_without_filing_candidates(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            issue = self.file(ledger)[0]
            ticket = self.assign_ticket(ledger, "candidate")
            ledger.record_candidate(ticket, "alpha/src/lib.rs", 2, "Consider a new rule")
            ledger.record_candidate(ticket, "beta/src/lib.rs", 3, "Consider a new rule")
            with redirect_stdout(io.StringIO()) as output:
                style_proposals.sites(ledger, issue)
                style_proposals.candidates(ledger)
            self.assertIn(f"{finding.finding_id} filed alpha/src/lib.rs:1", output.getvalue())
            self.assertIn("Before: Kind::Value\nAfter: Kind::Count", output.getvalue())
            self.assertEqual(output.getvalue().count("Consider a new rule"), 1)
            self.assertIn("beta/src/lib.rs:3 — 1 (candidate)", output.getvalue())
            self.assertEqual(len(tuple(self.proposals.glob("*.md"))), 1)

    def test_drop_candidate_removes_each_candidate_with_the_idea_and_refuses_an_unknown_idea(self) -> None:
        with self.ledger() as ledger:
            ticket = self.assign_ticket(ledger, "candidate")
            for path, line, idea in (("alpha/src/lib.rs", 2, "Consider a new rule"), ("beta/src/lib.rs", 3, "Consider a new rule"),
                                     ("beta/src/lib.rs", 4, "Keep this idea")):
                ledger.record_candidate(ticket, path, line, idea)
        arguments = ["drop-candidate", "--repo", str(self.repo), "--idea", "Consider a new rule"]
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(style_proposals.main(arguments), 0)
            self.assertEqual(style_proposals.main(arguments), 1)
        self.assertEqual(output.getvalue(), "dropped 2 candidates\n")
        self.assertIn("no rule candidate has the idea 'Consider a new rule'", errors.getvalue())
        with self.ledger() as ledger:
            self.assertEqual([item.idea for item in candidates(ledger)], ["Keep this idea"])

    def test_one_bad_decision_is_skipped_while_other_decisions_file(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            alpha = self.file(ledger)[0]
            _ = alpha.write_text(alpha.read_text().replace(proposal_issue.GENERATED_START, ""))
            late, beta = self.hold(ledger, line=2), self.hold(ledger, crate="beta")
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = style_proposals.main(["file", "--repo", str(self.repo), "--proposals", str(self.proposals), "--parent", "parent"])
        self.assertEqual(code, 1)
        self.assert_file_times(errors.getvalue(), findings=1, decisions=1, skipped=1)
        self.assertEqual([line for line in output.getvalue().splitlines() if line.startswith("skipped")],
                         [f"skipped {alpha}: missing generated decision body"])
        with self.ledger() as ledger:
            self.assertEqual([item.finding_id for item in ledger.held_findings(style_ledger.HeldFindingsInState("unfiled"))],
                             [late.finding_id])
            filed = ledger.held_findings(style_ledger.HeldFindingsInState("filed"))
            self.assertIn(beta.finding_id, {item.finding_id for item in filed})
            self.assertNotEqual(next(item for item in filed if item.finding_id == beta.finding_id).state, style_ledger.Filed(alpha))

    def test_crates_whose_safe_names_match_and_a_crate_named_root_get_separate_decisions(self) -> None:
        crates = ("a/util", "a-util", "a+util", "b/util", "crates/foo", "root")
        self.write("Cargo.toml", '[workspace]\nmembers = ["alpha", "beta", ' + ", ".join(f'"{crate}"' for crate in crates) + ']\n'
                   + '[package]\nname = "root-package"\nversion = "0.1.0"\n')
        for crate, package in (*((crate, re.sub(r"[/+]", "-", crate) + "-package") for crate in crates), (".", "root-package")):
            if crate != ".":
                self.write(f"{crate}/Cargo.toml", f'[package]\nname = "{package}"\nversion = "0.1.0"\n')
            self.write(f"{crate}/src/lib.rs", "fn value() {}\n")
        _ = self.git("add", "--all")
        _ = self.git("commit", "-qm", "More crates")
        self.tip = self.git("rev-parse", "HEAD")
        with self.ledger() as ledger:
            ledger.set_tip(self.tip, "style/main")
            findings = {crate: self.hold(ledger, crate=crate) for crate in (*crates, ".")}
            paths = self.file(ledger)
            self.assertEqual(len(set(paths)), 7)
            blob = findings["."].rule_blob[:8]
            names = {frontmatter(path)["style_crate"][0]: path.name for path in paths}
            # A plain crate path shows "/" as "+" with no hash; a raw "+" adds a hash of its path.
            self.assertEqual({crate: names[crate] for crate in (*crates, ".") if crate != "a+util"},
                             {"a/util": f"style names a+util {blob}.md", "a-util": f"style names a-util {blob}.md",
                              "b/util": f"style names b+util {blob}.md", "crates/foo": f"style names crates+foo {blob}.md",
                              "root": f"style names root {blob}.md", ".": f"style names {blob}.md"})
            self.assertRegex(names["a+util"], rf"^style names a\+util \([0-9a-f]{{8}}\) {blob}\.md$")
            for crate, finding in findings.items():
                decision = next(path for path in paths if frontmatter(path)["style_crate"] == [crate])
                self.assertEqual([item.finding_id for item in ledger.proposal_findings(decision)], [finding.finding_id])
                if crate != ".":
                    self.assertIn(f"# Style decision: names in {crate}\n", decision.read_text())

    def test_an_unanswered_ranking_follows_the_count_and_an_approved_one_stays(self) -> None:
        def ranking(issue: Path) -> str:
            return next(line for line in issue.read_text().splitlines() if line.startswith("Proposed ranking:"))
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            issue = self.file(ledger)[0]
            self.assertTrue(ranking(issue).endswith("effort ⭐"))
            for line in range(2, 5):
                _ = self.hold(ledger, line=line)
            _ = self.file(ledger)
            self.assertTrue(ranking(issue).endswith("effort ⭐⭐"))
            self.issue_command("approve", str(issue), "--by", "user", "--showrunner", "parent", "--unit", "names", "--plan", "unit.md")
            approved = ranking(issue)
            for line in range(5, 17):
                _ = self.hold(ledger, line=line)
            _ = self.file(ledger)
            self.assertEqual(frontmatter(issue)["style_count"], ["16"])
            self.assertEqual(ranking(issue), approved)

    def test_a_created_decision_is_written_once_with_live_holders(self) -> None:
        standing = add_style.StandingStyleProduction(self.repo, "sample-style", self.root / "sample-style",
                                                      self.root / "sample-style/docs/production.md", "main")
        with self.ledger() as ledger:
            first = self.hold(ledger)
            legacy = self.legacy_issue(ledger, "old", self.hold(ledger, crate="beta"))
            holders = {"product": frozenset({first.path, "beta/src/lib.rs"})}
            written: list[Path] = []
            original = proposal_issue.write_issue
            def record(path: Path, text: str) -> None:
                written.append(path)
                original(path, text)
            with (mock.patch.object(add_style, "configured_style_production", return_value=standing),
                  mock.patch.object(style_proposals, "unit_file_holders", return_value=holders),
                  mock.patch.object(style_proposals, "family_pilot_scopes", return_value={}),
                  mock.patch.object(style_proposals, "family_units", return_value={}),
                  mock.patch.object(proposal_issue, "write_issue", side_effect=record)):
                with redirect_stdout(io.StringIO()):
                    style_proposals.migrate(ledger, self.proposals, "parent")
                created = self.file(ledger)
                decisions = tuple(sorted(self.proposals.glob("style *.md")))
                self.assertEqual(len(decisions), 2)
                self.assertEqual([path for path in written if path in decisions], [])
                self.assertTrue(all("Live units holding file: product" in path.read_text() for path in decisions))
                stamps = {path: path.stat().st_mtime_ns for path in decisions}
                self.assertEqual(self.file(ledger), ())
                self.assertEqual([path for path in written if path in decisions], [])
                self.assertEqual({path: path.stat().st_mtime_ns for path in decisions}, stamps)
            self.assertEqual(len(created), 1)
            self.assertEqual(frontmatter(legacy)["status"], ["closed"])

    def test_migration_copies_only_agreed_fields_and_preserves_other_proposals(self) -> None:
        with self.ledger() as ledger:
            first, second = self.hold(ledger), self.hold(ledger, line=2)
            left = self.legacy_issue(ledger, "left", first)
            right = self.legacy_issue(ledger, "right", second)
            _ = proposal_issue.edit(left, {"showrunner": "parent", "backlog_impact": "⭐⭐"}, date(2026, 10, 19))
            _ = proposal_issue.edit(right, {"showrunner": "parent", "backlog_impact": "⭐"}, date(2026, 10, 19))
            other = self.proposals / "not-style.md"
            _ = other.write_text(left.read_text().replace("proposal, style", "proposal"))
            original = other.read_bytes()
            with redirect_stdout(io.StringIO()):
                style_proposals.migrate(ledger, self.proposals, "parent")
            decision = next(path for path in self.proposals.glob("*.md") if "style_rule" in frontmatter(path))
            self.assertNotIn("showrunner", frontmatter(decision))
            self.assertEqual(frontmatter(decision)["backlog_impact"], [])
            self.assertEqual(other.read_bytes(), original)

    def test_goal_counts_only_open_non_style_project_issues_and_breaks_ties(self) -> None:
        self.ranked_issue("one", "2 - Find Collaborators")
        for name, options in (("style", {"tags": "issue, style"}), ("closed", {"status": "closed"}),
                              ("other", {"project": "other"})):
            self.ranked_issue(name, "1 - Ship Hana", **options)
        self.ranked_issue("invalid", "not a goal")
        self.assertEqual(style_proposals.project_goal(self.proposals, "sample"), "2 - Find Collaborators")
        self.ranked_issue("tie", "1 - Ship Hana")
        self.assertEqual(style_proposals.project_goal(self.proposals, "sample"), "1 - Ship Hana")


    def test_file_and_rank_use_project_goal_two(self) -> None:
        self.ranked_issue("ranked", "2 - Find Collaborators")
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            issue = self.file(ledger)[0]
            expected = issue.read_bytes()
            self.assertIn(b"Proposed ranking: goal 2 - Find Collaborators", expected)
            _ = issue.write_bytes(re.sub(rb"Proposed ranking: [^\n]*", b"Proposed ranking: ", expected))
            with redirect_stdout(io.StringIO()):
                style_proposals.rank_proposals(ledger, self.proposals)
            self.assertEqual(issue.read_bytes(), expected)

    def test_publication_refresh_restores_issue_bytes_with_batched_reads(self) -> None:
        bases = self.proposals.parent / "home-base"
        bases.mkdir(parents=True)
        self.ranked_issue("alpha ranked", "2 - Find Collaborators", project="alpha")
        self.ranked_issue("beta ranked", "1 - Ship Hana", project="beta")
        with self.ledger() as ledger:
            for crate in ("alpha", "beta"):
                _ = (bases / f"issues - {crate}.base").write_text(f'project.contains(link("{crate}"))\n')
                for line in (1, 2):
                    _ = self.hold(ledger, crate=crate, line=line)
            alpha, beta = self.file(ledger)
            now = datetime(2026, 12, 8)
            today = now.date()
            expected = {path: proposal_issue.set_fields(path.read_text(), {"date_modified": f"[[{today}]]"}, path)[0].encode()
                        for path in (alpha, beta)}
            self.assertIn(b"Proposed ranking: goal 2 - Find Collaborators", expected[alpha])
            self.assertIn(b"Proposed ranking: goal 1 - Ship Hana", expected[beta])

            effects: list[dict[str, object]] = []
            for path, original in expected.items():
                stale = original.replace(b"Findings: 2; files: 1", b"Findings: 0; files: 0")
                self.assertNotEqual(stale, original)
                _ = path.write_bytes(stale)
                effects.append({"kind": "refresh", "issue": str(path), "parent": "parent"})

            context = style_next_adapter.EffectContext(ledger, self.repo)
            queries: list[str] = []
            connection = ledger._connection  # pyright: ignore[reportPrivateUsage]
            connection.set_trace_callback(queries.append)
            try:
                with (mock.patch.object(style_proposals, "datetime", mock.Mock(now=mock.Mock(return_value=now))),
                      mock.patch.object(style_proposals, "proposal_store_issues",
                                        wraps=proposal_issue.proposal_store_issues) as headers,
                      style_next_adapter.effects_write(context)):
                    style_next_adapter.apply_effects(context, effects)
                self.assertEqual(headers.call_count, 1)
            finally:
                connection.set_trace_callback(None)

            finding_reads = [query for query in queries if query.startswith("SELECT style_ticket_write('decide-finding-")]
            self.assertEqual(len(finding_reads), len(effects))
            for query, path in zip(finding_reads, expected):
                self.assertIn("'decide-finding-proposal'", query)
                self.assertIn(json.dumps([str(path)]), query)
            self.assertEqual({path: path.read_bytes() for path in expected}, expected)

    def test_rule_urls_use_both_github_remotes_and_cache_each_root(self) -> None:
        _ = self.git("update-ref", "refs/remotes/origin/release", self.tip)
        _ = self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/release")
        linker = style_proposals.RuleLinker(self.repo)
        with mock.patch.object(style_proposals, "github_rule_root", wraps=style_proposals.github_rule_root) as roots:
            self.assertEqual(linker.rule_url("local:docs/style/names.md#uncovered"),
                             "https://github.com/example/sample/blob/release/docs/style/names.md")
            self.assertEqual(linker.rule_url("global:rust/names.md#uncovered"),
                             "https://github.com/example/nate_style/blob/main/rust/names.md")
            self.assertEqual(linker.rule_url("global:rust/modules.md"),
                             "https://github.com/example/nate_style/blob/main/rust/modules.md")
            self.assertEqual(roots.call_count, 2)

    def test_rule_urls_report_main_fallback_and_refuse_non_github_remote(self) -> None:
        _ = self.git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        output = io.StringIO()
        linker = style_proposals.RuleLinker(self.repo)
        with redirect_stdout(output):
            url = linker.rule_url("local:docs/style/names.md")
            _ = linker.rule_url("local:docs/style/other.md")
        self.assertEqual(url, "https://github.com/example/sample/blob/main/docs/style/names.md")
        self.assertEqual(output.getvalue(), f"rules: {self.repo}: no origin/HEAD; default main\n")
        _ = self.git("remote", "set-url", "origin", "https://gitlab.com/example/sample.git")
        with self.assertRaisesRegex(style_ledger.LedgerError, "non-GitHub origin https://gitlab.com/example/sample.git"):
            _ = style_proposals.RuleLinker(self.repo).rule_url("local:docs/style/names.md")

    def test_file_writes_sorted_distinct_rule_links_and_keeps_body_rule_lines(self) -> None:
        local_rule = "local:docs/style/modules.md"
        self.write("docs/style/modules.md", "---\ntier: D\nfamily: modules\ninput_scope: crate\n---\n# Modules\n")
        _ = (self.catalog / "propose.md").write_text(
            "---\ntier: B\nfamily: names\ninput_scope: file\nmode: propose\ncandidates:\n"
            + "  kind: regex\n  pattern: value\n  surface: partial\n  uncovered: other names\n---\n# Rule\n")
        with self.ledger() as ledger:
            first = self.hold(ledger, rule=self.propose)
            _ = self.hold(ledger, rule=local_rule, line=2)
            _ = ledger.hold(self.propose + "#uncovered", first.path, 3, "uncovered site", "rename",
                            "before", "after", first.rule_blob, "outside")
            _ = self.file(ledger)
        decisions = tuple(self.proposals.glob("*.md"))
        self.assertEqual(len(decisions), 2)
        links = {url for path in decisions for url in frontmatter(path)["style_rules"]}
        self.assertEqual(links, {"https://github.com/example/nate_style/blob/main/rust/propose.md",
                                 "https://github.com/example/sample/blob/main/docs/style/modules.md"})
        with self.ledger() as ledger:
            self.assertEqual(sum(len(ledger.proposal_findings(path)) for path in decisions), 3)
        self.assertTrue(any(f"Rule: {local_rule}\n" in path.read_text() for path in decisions))
        self.assertTrue(any(f"Rule: {self.propose}\n" in path.read_text() for path in decisions))

    def test_link_rules_backfills_open_and_closed_issues_and_is_idempotent(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            opened = self.file(ledger)[0]
            _ = self.hold(ledger, rule=self.structure, kind="type", line=2)
            closed = self.file(ledger)[0]
            _ = self.hold(ledger, crate="beta")
            linked = self.file(ledger)[0]
        for issue in (opened, closed):
            text = re.sub(r"^style_rules:.*\n", "", issue.read_text(), flags=re.MULTILINE)
            if issue == closed:
                text = text.replace("status: open", "status: closed")
            _ = issue.write_text(text)
        unknown = self.proposals / "unknown.md"
        _ = unknown.write_text("---\nstatus: open\ntags: [style]\nstyle_findings: [missing]\n---\n# Keep\n")
        untagged = self.proposals / "untagged.md"
        _ = untagged.write_text(unknown.read_text().replace("tags: [style]", "tags: [issue]"))
        untouched = {path: path.read_bytes() for path in (linked, unknown, untagged)}
        args = ["link-rules", "--repo", str(self.repo), "--proposals", str(self.proposals)]
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(style_proposals.main(args), 0)
        self.assertNotIn(str(unknown), output.getvalue())
        self.assertTrue(output.getvalue().endswith("linked 2, already linked 1, skipped 0\n"))
        for issue in (opened, closed):
            expected_rule = "modules" if issue == closed else "names"
            self.assertEqual(frontmatter(issue)["style_rules"],
                             [f"https://github.com/example/nate_style/blob/main/rust/{expected_rule}.md"])
        self.assertEqual(frontmatter(closed)["status"], ["closed"])
        self.assertEqual({path: path.read_bytes() for path in untouched}, untouched)
        stamps = {path: path.stat().st_mtime_ns for path in self.proposals.glob("*.md")}
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(style_proposals.main(args), 0)
        self.assertTrue(output.getvalue().endswith("linked 0, already linked 3, skipped 0\n"))
        self.assertEqual({path: path.stat().st_mtime_ns for path in stamps}, stamps)

    def test_proposed_ranking_sets_all_values_for_each_kind_and_effort_boundary(self) -> None:
        for kind, impact in (("rename", "⭐"), ("type", "⭐⭐"), ("restructure", "⭐⭐")):
            for count, effort in ((1, "⭐"), (3, "⭐"), (4, "⭐⭐"), (15, "⭐⭐"), (16, "⭐⭐⭐")):
                with self.subTest(kind=kind, findings=count):
                    self.assertEqual(style_proposals.proposed_ranking(cast(style_ledger.FindingKind, kind), count, "2 - Find Collaborators"),
                                     f"goal 2 - Find Collaborators · alignment ⭐⭐ · impact {impact} · urgency ⭐ · effort {effort}")

    def test_root_crate_restructure_uses_repository_name_in_title_and_filename_with_ranking(self) -> None:
        with self.ledger() as ledger:
            self.hold_root_structure(ledger, 4)
            issue = self.file(ledger)[0]
        self.assertRegex(issue.name, r"^style modules [0-9a-f]{8}\.md$")
        self.assertIn("# Style decision: modules in sample\n", issue.read_text())
        self.assertIn("Proposed ranking: goal 1 - Ship Hana · alignment ⭐⭐ · impact ⭐⭐ · urgency ⭐ · effort ⭐⭐\n",
                      issue.read_text())
        self.assertIn("--proposed-ranking", self.calls[0])

    def test_root_crate_rename_keeps_rule_stem_in_title_and_filename(self) -> None:
        self.write("Cargo.toml", (self.repo / "Cargo.toml").read_text()
                   + '[package]\nname = "root-package"\nversion = "0.1.0"\n')
        self.write("src/lib.rs", "fn value() {}\n")
        _ = self.git("add", "--all")
        _ = self.git("commit", "-qm", "Root package")
        with self.ledger() as ledger:
            ledger.set_tip(self.git("rev-parse", "HEAD"), "style/main")
            blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == self.rename)
            _ = ledger.hold(self.rename, "src/lib.rs", 1, "root name", "rename",
                            "value", "count", blob, "outside")
            issue = self.file(ledger)[0]
        self.assertRegex(issue.name, r"^style names [0-9a-f]{8}\.md$")
        self.assertIn("# Style decision: names in sample\n", issue.read_text())

    def test_rank_fills_only_empty_ranking_preserving_other_bytes_and_is_idempotent(self) -> None:
        with self.ledger() as ledger:
            self.hold_root_structure(ledger, 4)
            root_issue = self.file(ledger)[0]
            _ = self.hold(ledger)
            filled = self.file(ledger)[0]
            _ = self.hold(ledger, crate="beta")
            closed = self.file(ledger)[0]
            _ = self.hold(ledger, rule=self.propose, line=5, kind="type")
            propose_issue = self.file(ledger)[0]
        # CRLF, frontmatter dates, trailing whitespace and file names must all survive.
        expected = root_issue.read_text().replace("\n", "\r\n").encode()
        ranking = b"Proposed ranking: " + "goal 1 - Ship Hana · alignment ⭐⭐ · impact ⭐⭐ · urgency ⭐ · effort ⭐⭐".encode()
        _ = root_issue.write_bytes(expected.replace(ranking, b"Proposed ranking: "))
        filled_text = filled.read_text()
        _ = filled.write_text(re.sub(r"Proposed ranking: .*", "Proposed ranking: confirmed by user", filled_text))
        _ = closed.write_text(re.sub(r"Proposed ranking: .*", "Proposed ranking: ", closed.read_text())
                              .replace("status: open\n", "status: closed\n"))
        propose_expected = propose_issue.read_bytes()
        _ = propose_issue.write_bytes(re.sub(rb"Proposed ranking: [^\n]*", b"Proposed ranking: ", propose_expected))
        untagged = self.proposals / "not-style.md"
        _ = untagged.write_bytes(root_issue.read_bytes().replace(b'"style"', b'"other"'))
        unknown = self.proposals / "unknown.md"
        _ = unknown.write_text('---\nstatus: open\ntags: [style]\nstyle_findings: [missing]\n---\nProposed ranking: \n')
        untouched = {path: path.read_bytes() for path in (filled, closed, untagged, unknown)}
        names = sorted(path.name for path in self.proposals.iterdir())
        output, errors = io.StringIO(), io.StringIO()
        arguments = ["rank", "--repo", str(self.repo), "--proposals", str(self.proposals)]
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(style_proposals.main(arguments), 0)
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(root_issue.read_bytes(), expected)
        self.assertEqual(propose_issue.read_bytes(), propose_expected)
        self.assertEqual({path: path.read_bytes() for path in untouched}, untouched)
        self.assertEqual(sorted(path.name for path in self.proposals.iterdir()), names)
        self.assertIn(f"ranked {root_issue}\n", output.getvalue())
        self.assertIn(f"ranked {propose_issue}\n", output.getvalue())
        self.assertNotIn(str(unknown), output.getvalue())
        self.assertTrue(output.getvalue().endswith("ranked 2 issues\n"))
        stamps = {path: path.stat().st_mtime_ns for path in self.proposals.iterdir()}
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(style_proposals.main(arguments), 0)
        self.assertTrue(output.getvalue().endswith("ranked 0 issues\n"))
        self.assertEqual({path: path.stat().st_mtime_ns for path in stamps}, stamps)

    def test_assigned_ticket_findings_wait_while_closed_ticket_findings_are_filed(self) -> None:
        with self.ledger() as ledger:
            assigned = self.assign_ticket(ledger, "assigned")
            waiting = (self.hold(ledger, ticket=assigned), self.hold(ledger, ticket=assigned, line=2))
            with legacy_overlapping_tickets():
                merged = self.assign_ticket(ledger, "merged")
            ready = self.hold(ledger, ticket=merged, line=3)
            ledger.ticket_checkpoint(merged, self.tip)
            _ = ledger.ticket_merge(merged)
            with legacy_overlapping_tickets():
                dropped = self.assign_ticket(ledger, "dropped")
            dropped_finding = self.hold(ledger, ticket=dropped, line=4)
            ledger.ticket_drop(dropped)
            output = io.StringIO()
            with redirect_stdout(output):
                paths = style_proposals.file_proposals(ledger, self.proposals, "parent").filed
            self.assertEqual(len(paths), 1)
            self.assertEqual({finding.finding_id for finding in ledger.proposal_findings(paths[0])}, {ready.finding_id, dropped_finding.finding_id})
            self.assertEqual({item.finding_id for item in ledger.held_findings(style_ledger.HeldFindingsInState("unfiled"))},
                             {item.finding_id for item in waiting})
            self.assertEqual([line for line in output.getvalue().splitlines() if line.startswith("held for open ticket")],
                             [f"held for open ticket {assigned}: 2 findings"])

    def test_filing_retries_held_findings_after_the_holding_ticket_merges(self) -> None:
        with self.ledger() as ledger:
            ticket = self.assign_ticket(ledger, "names")
            finding = self.hold(ledger, ticket=ticket)
            self.assertEqual(self.file(ledger), ())
            self.assertEqual(self.calls, [])
            ledger.ticket_checkpoint(ticket, self.tip)
            _ = ledger.ticket_merge(ticket)
            paths = self.file(ledger)
            self.assertEqual(len(paths), 1)
            self.assertEqual([item.finding_id for item in ledger.proposal_findings(paths[0])], [finding.finding_id])
            self.assertIsInstance(ledger.held_findings(style_ledger.AllHeldFindings())[0].state, style_ledger.Filed)

    def test_checkpointed_ticket_findings_remain_unfiled_with_a_wait_notice(self) -> None:
        with self.ledger() as ledger:
            ticket = self.assign_ticket(ledger, "names")
            finding = self.hold(ledger, ticket=ticket)
            ledger.ticket_checkpoint(ticket, self.tip)
            output = io.StringIO()
            with redirect_stdout(output):
                paths = style_proposals.file_proposals(ledger, self.proposals, "parent").filed
            self.assertEqual(paths, ())
            self.assertEqual(output.getvalue(), "totals: follow 0, built 0, withdraw 0, left 0, kept 0, close 0\n"
                             + "totals: withdraw 0, kept 0, close 0\n" + f"held for open ticket {ticket}: 1 findings\n")
            self.assertEqual(self.calls, [])
            self.assertEqual(ledger.held_findings(style_ledger.HeldFindingsInState("unfiled")), (finding,))

    def test_decisions_group_by_rule_and_crate_with_ledger_sites_and_issue_fields(self) -> None:
        with self.ledger() as ledger:
            first = self.hold(ledger)
            second = self.hold(ledger, line=2)
            _ = self.hold(ledger, kind="type", line=3)
            _ = self.hold(ledger, crate="beta")
            _ = self.hold(ledger, rule=self.structure)
            _ = self.hold(ledger, rule=self.propose, line=4)
            marker = self.proposals.parent / "home-base/issues - alpha.base"
            marker.parent.mkdir(parents=True)
            _ = marker.write_text('filters:\n  and:\n    - project.contains(link("alpha"))\n')
            paths = self.file(ledger)
            self.assertEqual(len(paths), 4)
            findings = ledger.held_findings(style_ledger.HeldFindingsInState("filed"))
            self.assertEqual(len(findings), 6)
            shared = next(path for path in paths if {first.finding_id, second.finding_id} <= {finding.finding_id for finding in ledger.proposal_findings(path)})
            body = shared.read_text()
            self.assertIn("alpha/src/lib.rs:1", body)
            self.assertEqual(len(ledger.proposal_findings(shared)), 3)
            self.assertIn("Before:\n```\nKind::Value", body)
            self.assertIn("After:\n```\nKind::Count", body)
            self.assertIn("Live units holding file: none", body)
            self.assertIn("Recommended answer:", body)
            self.assertTrue(body.split("---", 2)[2].lstrip().startswith("Proposed ranking:"))
            fields = frontmatter(shared)
            self.assertEqual(fields["area"], ["style"])
            self.assertEqual(fields["project"], ["alpha"])
            self.assertEqual(fields["proposed_by"], [proposal_issue.staff_reference("sample-style", "showrunner").id])
            self.assertEqual(set(fields["tags"]), {"issue", "proposal", "style"})
            self.assertEqual(fields["backlog_goal"], [])
            self.assertTrue(all(path.name.startswith("style ") for path in paths))
            self.assertEqual(len(open_issues(self.proposals, "proposal")), ledger.summary().proposals)
            self.assertEqual(len(proposals_table.issue_rows(open_issues(self.proposals, "proposal"))), ledger.summary().proposals)
            before = {path: path.read_bytes() for path in paths}
            self.assertEqual(self.file(ledger), ())
            self.assertEqual({path: path.read_bytes() for path in paths}, before)
            self.assertEqual(sum(call[0] == "create" for call in self.calls), 4)

    def test_a_unit_caller_records_its_fixed_id_on_a_style_proposal(self) -> None:
        unit = proposal_issue.staff_reference("names", "unit")
        unit = staff.update_current_session(unit.current_session, staff.native_id(fixture_runtime_id("style-restarted")))
        with self.ledger() as ledger, mock.patch.object(staff, "caller_identity", return_value=unit.current_session):
            finding = self.hold(ledger)
            issue, = self.file(ledger)
            self.assertEqual(frontmatter(issue)["proposed_by"], [unit.id])
            self.assertEqual([item.finding_id for item in ledger.proposal_findings(issue)], [finding.finding_id])

    def test_file_reads_workspace_once_for_many_findings_in_multiple_crates(self) -> None:
        with self.ledger() as ledger:
            findings = tuple(self.hold(ledger, crate=crate, line=line)
                             for crate in ("alpha", "beta") for line in range(1, 5))
            with mock.patch.object(coverage_report, "workspace", wraps=coverage_report.workspace) as workspace:
                paths = self.file(ledger)
                workspace.assert_called_once_with(ledger, self.tip)
            self.assertEqual(len(paths), 2)
            for path in paths:
                crate = next(finding.path.split("/")[0] for finding in findings
                             if finding.finding_id == ledger.proposal_findings(path)[0].finding_id)
                self.assertEqual({finding.finding_id for finding in ledger.proposal_findings(path)},
                                 {finding.finding_id for finding in findings if finding.path.startswith(crate + "/")})
                self.assertIn(f"# Style decision: names in {crate}\n", path.read_text())
                self.assertIn("Proposed ranking: goal 1 - Ship Hana · alignment ⭐⭐ · impact ⭐ · urgency ⭐ · effort ⭐⭐\n",
                              path.read_text())

    def test_a_normal_file_step_with_stored_results_stays_below_300_mb(self) -> None:
        checkout = Path(__file__).resolve().parents[2]
        script = ("from pathlib import Path\n"
                  + "import sys\n"
                  + "from scripts.lib.fsync_test_support import disk_syncs_skipped\n"
                  + "from scripts.style.test_style_proposals import measure_stored_filing, prepare_stored_filing\n"
                  + "root = Path(sys.argv[1])\n"
                  + "with disk_syncs_skipped():\n"
                  + "    if len(sys.argv) == 3:\n"
                  + "        prepare_stored_filing(root, int(sys.argv[2]))\n"
                  + "    else:\n"
                  + "        print(measure_stored_filing(root))")

        def probe(*arguments: str) -> str:
            run = subprocess.run([sys.executable, "-c", script, str(self.root), *arguments], cwd=checkout,
                                 capture_output=True, text=True, check=False)
            self.assertEqual(run.returncode, 0, run.stderr)
            return run.stdout

        small_count, large_count = 8, 120
        _ = probe(str(small_count))
        small = int(probe())
        _ = probe(str(large_count))
        large = int(probe())
        peak = f"Peak RSS was {small:,} bytes for {small_count} findings and {large:,} bytes for {large_count}."
        print(peak)
        self.assertLess(large - small, (large_count - small_count) * 64 * 1024, peak)
        self.assertLess(large, 300_000_000, peak)

    def test_rank_reads_workspace_once_and_uses_decision_membership(self) -> None:
        with self.ledger() as ledger:
            for crate in ("alpha", "beta"):
                for line in range(1, 5):
                    _ = self.hold(ledger, crate=crate, line=line)
            paths = self.file(ledger)
            self.assertEqual(len(paths), 2)
            expected = {path: path.read_bytes() for path in paths}
            for path in paths:
                _ = path.write_bytes(re.sub(rb"Proposed ranking: [^\n]*", b"Proposed ranking: ", expected[path]))
            output = io.StringIO()
            with (mock.patch.object(coverage_report, "workspace", wraps=coverage_report.workspace) as workspace,
                  mock.patch.object(ledger, "held_findings", wraps=ledger.held_findings) as held_findings,
                  redirect_stdout(output)):
                style_proposals.rank_proposals(ledger, self.proposals)
                workspace.assert_called_once_with(ledger, self.tip)
                held_findings.assert_not_called()
            self.assertEqual({path: path.read_bytes() for path in paths}, expected)
            self.assertTrue(output.getvalue().endswith("ranked 2 issues\n"))


    def test_package_project_uses_its_base_shorthand_and_return_link(self) -> None:
        self.write("alpha/Cargo.toml", '[package]\nname = "hana_diegetic"\nversion = "0.1.0"\n')
        bases = self.proposals.parent / "home-base"
        bases.mkdir(parents=True)
        _ = (bases / "issues - diegetic.base").write_text(
            'filters:\n  and:\n    - project.contains(link("hana_diegetic"))\n'
            + '    - project.contains(link("ignored_second_filter"))\n')
        _ = (bases / "issues - fallback.base").write_text('project.contains(link("sample"))\n')
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            issue = self.file(ledger)[0]
        self.assertEqual(frontmatter(issue)["project"], ["hana_diegetic"])
        self.assertIn('"[[issues - diegetic.base]]"', issue.read_text())

    def test_repository_project_base_is_used_when_package_has_no_base(self) -> None:
        bases = self.proposals.parent / "home-base"
        bases.mkdir(parents=True)
        _ = (bases / "issues - repository.base").write_text('project.contains(link("sample"))\n')
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            issue = self.file(ledger)[0]
        self.assertEqual(frontmatter(issue)["project"], ["sample"])
        self.assertIn('"[[issues - repository.base]]"', issue.read_text())

    def test_missing_project_base_files_under_repository_and_prints_setup_command(self) -> None:
        output = io.StringIO()
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            with redirect_stdout(output):
                issue = style_proposals.file_proposals(ledger, self.proposals, "parent").filed[0]
        self.assertEqual(frontmatter(issue)["project"], ["sample"])
        self.assertIn('"[[issues - sample.base]]"', issue.read_text())
        self.assertIn("no issue base for sample: run /new_issue_base sample in hanadocs", output.getvalue().splitlines())

    def test_filed_body_names_live_holders_from_the_shared_lookup(self) -> None:
        standing = add_style.StandingStyleProduction(self.repo, "sample-style", self.root / "sample-style",
                                                      self.root / "sample-style/docs/production.md", "main")
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            with (mock.patch.object(add_style, "configured_style_production", return_value=standing),
                  mock.patch.object(style_proposals, "family_pilot_scopes", return_value={}),
                  mock.patch.object(style_proposals, "family_units", return_value={}),
                  mock.patch.object(style_proposals, "unit_file_holders", return_value={"product": frozenset({finding.path})}) as holders):
                issue = self.file(ledger)[0]
                holders.assert_called_once_with(self.repo, standing.doc, ledger)
        self.assertIn("Live units holding file: product", issue.read_text())


    def test_complete_retries_renumber_after_the_issue_was_closed(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            issue = self.file(ledger)[0]
            self.issue_command("approve", str(issue), "--by", "user", "--showrunner", "parent", "--unit", "names", "--plan", "unit.md")
            ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "alpha", [finding.path], [self.rename], proposal=str(issue), finding_ids=(finding.finding_id,))
            ledger.ticket_assign("1", "main")
            ledger.ticket_checkpoint("1", self.tip)
            _ = ledger.ticket_merge("1")
            with mock.patch.object(style_proposals, "renumber", side_effect=[style_ledger.LedgerError("renumber failed"), None]) as renumber:
                with self.assertRaisesRegex(style_ledger.LedgerError, "renumber failed"):
                    style_proposals.complete(ledger)
                self.assertEqual(frontmatter(issue)["status"], ["closed"])
                calls = len(self.calls)
                style_proposals.complete(ledger)
                self.assertEqual(renumber.call_count, 2)
                self.assertEqual(len(self.calls), calls)
            with self.subTest(renumber="current"):
                vault = self.root / "rust/hanadocs"
                (vault / "issues").mkdir(parents=True, exist_ok=True)
                _ = (vault / "prioritization goals.md").write_text("## Current goals\n\n1. `1 - Ship Hana`\n")
                export = vault / "backlog-rankings.jsonl"
                _ = export.write_bytes(b"")
                before = record_store.file_stamp(export)
                with mock.patch.object(subprocess, "run", wraps=subprocess.run) as run:
                    renumber_issues()
                self.assertEqual([call.args[0][-1] for call in run.call_args_list], ["--check"])
                self.assertEqual(record_store.file_stamp(export), before)
                self.assertEqual(export.read_bytes(), b"")

    def test_each_startup_file_changes_the_ranking_stamp(self) -> None:
        vault = self.proposals.parent
        self.proposals.mkdir(parents=True, exist_ok=True)
        goals = vault / "prioritization goals.md"
        _ = goals.write_text("## Current goals\n")
        with (mock.patch.object(ranking, "VAULT_PATH", vault),
              mock.patch.object(ranking, "ISSUES_PATH", self.proposals),
              mock.patch.object(ranking, "GOALS_PATH", goals),
              mock.patch.object(style_proposals, "SCRIPTS", self.root / "scripts"),
              mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", ""))):
            previous = renumber_issues(remember=True)
            self.assertIsInstance(previous, str)
            for path in STARTUP_FILES:
                with self.subTest(path=path):
                    startup_file = self.root / path
                    startup_file.parent.mkdir(parents=True, exist_ok=True)
                    _ = startup_file.write_text("startup change\n")
                    current = renumber_issues(remember=True)
                    self.assertIsInstance(current, str)
                    self.assertNotEqual(current, previous)
                    previous = current

            guard = self.root / "scripts/lib/python_startup/message_guard_test_support.py"
            _ = guard.write_text("test guard change\n")
            self.assertEqual(renumber_issues(remember=True), previous)

    def test_complete_reuses_unchanged_issue_and_ranking_checks(self) -> None:
        vault = self.root / "rust/hanadocs"
        (vault / "issues").mkdir(parents=True, exist_ok=True)
        goals = vault / "prioritization goals.md"
        _ = goals.write_text("## Current goals\n\n1. `1 - Ship Hana`\n")
        _ = self.enterContext(mock.patch.object(ranking, "VAULT_PATH", vault))
        _ = self.enterContext(mock.patch.object(ranking, "ISSUES_PATH", vault / "issues"))
        _ = self.enterContext(mock.patch.object(ranking, "GOALS_PATH", goals))
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            issue = self.approved_decision(ledger, finding)
            _ = self.merge_ticket(ledger, "1", issue, finding)
            with mock.patch.object(style_proposals, "renumber", wraps=renumber_issues):
                style_proposals.complete(ledger)
            self.assertEqual(frontmatter(issue)["status"], ["closed"])

        with (self.ledger() as ledger,
              mock.patch.object(style_proposals, "renumber", wraps=renumber_issues) as rank,
              mock.patch.object(style_proposals, "frontmatter", wraps=frontmatter) as read):
            style_proposals.complete(ledger)
            read.assert_not_called()
            rank.assert_not_called()

            _ = goals.write_text(goals.read_text() + "\n")
            style_proposals.complete(ledger)
            rank.assert_called_once()
            read.assert_not_called()

            rank.reset_mock()
            _ = issue.write_text(issue.read_text().replace("status: closed", "status: open"))
            style_proposals.complete(ledger)
            self.assertEqual(frontmatter(issue)["status"], ["closed"])
            read.assert_called()
            rank.assert_called_once()

    def test_decline_retries_renumber_after_the_issue_was_closed(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            issue = self.file(ledger)[0]
            with mock.patch.object(style_proposals, "renumber", side_effect=[style_ledger.LedgerError("renumber failed"), None]) as renumber:
                with self.assertRaisesRegex(style_ledger.LedgerError, "renumber failed"):
                    style_proposals.decline(ledger, issue, "Keep names")
                self.assertEqual(frontmatter(issue)["status"], ["closed"])
                calls = len(self.calls)
                style_proposals.decline(ledger, issue, "Keep names")
                self.assertEqual(renumber.call_count, 2)
                self.assertEqual(len(self.calls), calls)

    def test_create_recovery_marks_the_whole_batch_after_partial_file_failure(self) -> None:
        with self.ledger() as ledger:
            first, second = self.hold(ledger), self.hold(ledger, line=2)
            original = ledger.file_held
            count = 0
            def partial(finding_id: str, proposal: Path) -> None:
                nonlocal count
                count += 1
                if count == 2:
                    raise OSError("interrupted after create")
                original(finding_id, proposal)
            with mock.patch.object(ledger, "file_held", side_effect=partial):
                with self.assertRaisesRegex(OSError, "interrupted"):
                    _ = self.file(ledger)
            self.assertEqual(len(self.file(ledger)), 1)
            findings = ledger.held_findings(style_ledger.HeldFindingsInState("filed"))
            self.assertEqual({finding.finding_id for finding in findings}, {first.finding_id, second.finding_id})
            self.assertEqual(sum(call[0] == "create" for call in self.calls), 1)
            self.assertEqual(len(tuple(self.proposals.glob("*.md"))), 1)

    def test_recovery_after_create_reports_failure_before_any_finding_is_marked(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            def create_then_interrupt(*args: str) -> None:
                self.issue_command(*args)
                raise OSError("interrupted before file_held")
            with mock.patch.object(style_proposals, "proposal_command", side_effect=create_then_interrupt):
                with self.assertRaisesRegex(OSError, "before file_held"):
                    _ = self.file(ledger)
            self.assertEqual(len(ledger.held_findings(style_ledger.HeldFindingsInState("unfiled"))), 1)
            self.assertEqual(len(self.file(ledger)), 1)
            self.assertEqual([item.finding_id for item in ledger.held_findings(style_ledger.HeldFindingsInState("filed"))], [finding.finding_id])
            self.assertEqual(sum(call[0] == "create" for call in self.calls), 1)

    def test_changed_rule_is_withdrawn_while_other_batches_file(self) -> None:
        with self.ledger() as ledger:
            old = self.hold(ledger)
            _ = self.hold(ledger, rule=self.propose)
            rule_file = self.catalog / "names.md"
            _ = rule_file.write_text(rule_file.read_text() + "Changed text.\n")
            output = io.StringIO()
            with redirect_stdout(output):
                paths = style_proposals.file_proposals(ledger, self.proposals, "parent").filed
            self.assertIn(f"withdraw {old.finding_id}", output.getvalue())
            self.assertEqual(len(paths), 1)
            self.assertEqual([finding.finding_id for finding in ledger.held_findings(style_ledger.HeldFindingsInState("withdrawn"))], [old.finding_id])
            self.assertEqual(next(cell.state for cell in ledger.cells(self.rename)), "stale")

    def test_decline_waits_for_both_findings_then_waives_the_same_cell_with_words(self) -> None:
        with self.ledger() as ledger:
            first, second = self.hold(ledger), self.hold(ledger, line=2)
            self.assertIsInstance(ledger.decline_findings((first.finding_id,), "Keep names", style_ledger.WaiveByPerson("user"))[first.finding_id], style_ledger.CellStillHeld)
            result = ledger.decline_findings((second.finding_id,), "Keep names", style_ledger.WaiveByPerson("user"))[second.finding_id]
            self.assertIsInstance(result, style_ledger.CellWaived)
            with closing(sqlite3.connect(ledger.database)) as connection:
                row = cast(tuple[str, str, str, str], connection.execute(
                    "SELECT verdict,verdict_detail,ticket,worker FROM judgments WHERE rule=?", (self.rename,),
                ).fetchone())
            self.assertEqual(row, ("waived", "Keep names", "outside", "test"))
            self.assertEqual(len(ledger.held_findings(style_ledger.HeldFindingsInState("waived"))), 2)
            self.assertEqual(next(cell.state for cell in ledger.cells(self.rename)), "current")

    def test_one_decline_call_waives_many_findings_with_one_catalog_load(self) -> None:
        with self.ledger() as ledger:
            alpha = tuple(self.hold(ledger, line=line) for line in range(1, 6))
            beta = self.hold(ledger, crate="beta")
            kept = self.hold(ledger, crate="beta", line=2)
            declined = (*alpha, beta)
            with (mock.patch.object(rules, "load_rules", wraps=rules.load_rules) as load,
                  mock.patch.object(ledger, "held_findings", wraps=ledger.held_findings) as scans):
                outcomes = ledger.decline_findings(tuple(item.finding_id for item in declined), "Keep names", style_ledger.WaiveByPerson("user"))
            self.assertEqual(load.call_count, 1)
            self.assertEqual(scans.call_count, 0)
            self.assertEqual(list(outcomes), [item.finding_id for item in declined])
            self.assertTrue(all(isinstance(outcomes[item.finding_id], style_ledger.CellWaived) for item in alpha))
            # The other beta finding still holds the beta cell.
            self.assertIsInstance(outcomes[beta.finding_id], style_ledger.CellStillHeld)
            self.assertEqual({item.finding_id for item in ledger.held_findings(style_ledger.HeldFindingsInState("waived"))},
                             {item.finding_id for item in declined})
            self.assertNotIn(kept.finding_id, {item.finding_id for item in ledger.held_findings(style_ledger.HeldFindingsInState("waived"))})
            with closing(sqlite3.connect(ledger.database)) as connection:
                self.assertEqual(sorted(connection.execute("SELECT path,verdict,verdict_detail FROM judgments").fetchall()),
                                 [("alpha/src/lib.rs", "waived", "Keep names"), ("beta/src/lib.rs", "held", "")])

    def test_decline_structure_resolves_the_file_cell(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger, rule=self.structure)
            result = ledger.decline_findings((finding.finding_id,), "Keep structure", style_ledger.WaiveByPerson("user"))[finding.finding_id]
            self.assertIsInstance(result, style_ledger.CellWaived)
            if isinstance(result, style_ledger.CellWaived):
                self.assertEqual(result.judgment.path, "alpha/src/lib.rs")
            with closing(sqlite3.connect(ledger.database)) as connection:
                self.assertEqual(connection.execute("SELECT path,verdict FROM judgments").fetchall(), [("alpha/src/lib.rs", "waived")])

    def test_decline_changed_input_and_missing_judgment_do_not_record_waived_cells(self) -> None:
        with self.ledger() as ledger:
            missing = self.hold(ledger, line=2, record=False)
            self.assertIsInstance(ledger.decline_findings((missing.finding_id,), "No", style_ledger.WaiveByPerson("user"))[missing.finding_id], style_ledger.NoHeldJudgment)
            held = self.hold(ledger)
            self.write("alpha/src/lib.rs", "fn value() -> u32 { 2 }\n")
            _ = self.git("add", "--all")
            _ = self.git("commit", "-qm", "Input changed")
            ledger.set_tip(self.git("rev-parse", "HEAD"))
            self.assertIsInstance(ledger.decline_findings((held.finding_id,), "No", style_ledger.WaiveByPerson("user"))[held.finding_id], style_ledger.InputChangedSinceJudged)
            with closing(sqlite3.connect(ledger.database)) as connection:
                self.assertEqual(connection.execute("SELECT verdict FROM judgments").fetchall(), [("held",)])

    def test_decline_recovers_after_interruption_before_close_and_rerun_is_noop(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            issue = self.file(ledger)[0]
            with mock.patch.object(style_proposals, "proposal_command", side_effect=OSError("before close")):
                with self.assertRaisesRegex(OSError, "before close"):
                    style_proposals.decline(ledger, issue, "Keep the API")
            self.assertEqual(frontmatter(issue)["status"], ["open"])
            style_proposals.decline(ledger, issue, "Keep the API")
            self.assertEqual(frontmatter(issue)["reason"], ["declined: Keep the API"])
            self.assertEqual(ledger.summary().proposals, 0)
            self.assertEqual(open_issues(self.proposals, "proposal"), [])
            self.assertEqual(proposals_table.issue_rows(open_issues(self.proposals, "proposal")), [])
            calls = len(self.calls)
            style_proposals.decline(ledger, issue, "Keep the API")
            self.assertEqual(len(self.calls), calls)

    def test_a_decline_stopped_after_its_waive_is_not_closed_as_approved_and_its_rerun_closes_it(self) -> None:
        with self.ledger() as ledger:
            first, second = self.hold(ledger), self.hold(ledger, line=2)
            issue = self.file(ledger)[0]
            self.issue_command("approve", str(issue), "--by", "user", "--showrunner", "parent", "--unit", "names", "--plan", "unit.md")
            waive = ledger.decline_findings

            def stop_after_waive(finding_ids: tuple[str, ...], words: str, actor: style_ledger.DeclineActor) -> dict[str, style_ledger.DeclineOutcome]:
                _ = waive(finding_ids, words, actor)
                raise OSError("after waive")
            with (mock.patch.object(ledger, "decline_findings", side_effect=stop_after_waive),
                  self.assertRaisesRegex(OSError, "after waive")):
                style_proposals.decline(ledger, issue, "Keep names")
            with redirect_stdout(io.StringIO()):
                style_proposals.complete(ledger)
            self.assertEqual(frontmatter(issue)["status"], ["open"])
            self.assertNotIn("close", [call[0] for call in self.calls])
            style_proposals.decline(ledger, issue, "Keep names")
            self.assertEqual((frontmatter(issue)["status"], frontmatter(issue)["reason"]), (["closed"], ["declined: Keep names"]))
            self.assertEqual({finding.finding_id: type(finding.state) for finding in ledger.proposal_findings(issue)},
                             {first.finding_id: style_ledger.Waived, second.finding_id: style_ledger.Waived})

    def test_complete_leaves_a_legacy_approved_issue_with_every_finding_waived_open_for_migrate(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            old = self.legacy_issue(ledger, "old", finding)
            _ = ledger.decline_findings((finding.finding_id,), "Keep names", style_ledger.WaiveByPerson("user"))
            self.assertFalse(style_proposals.close_finished_decision(ledger, old))
            with redirect_stdout(io.StringIO()):
                style_proposals.complete(ledger)
            self.assertEqual(frontmatter(old)["status"], ["open"])
            self.assertEqual(self.calls, [])

    def test_proposal_ticket_requires_filed_findings_and_builds_only_after_a_valid_merge(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            issue = self.proposals / "approved.md"
            with self.assertRaisesRegex(style_ledger.LedgerError, "filed findings"):
                ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "alpha", [finding.path], [self.rename], proposal=str(issue), finding_ids=(finding.finding_id,))
            issue = self.file(ledger)[0]
            self.issue_command("approve", str(issue), "--by", "user", "--showrunner", "parent", "--unit", "names", "--plan", "unit.md")
            ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "alpha", [finding.path], [self.rename], proposal=str(issue), finding_ids=(finding.finding_id,))
            origin = ledger.ticket_origin("1")
            self.assertEqual(origin, style_ledger.ApprovedProposal(issue, style_unit_id("names"), (finding.finding_id,)))
            ledger.ticket_assign("1", "main")
            self.write(finding.path, APPLIED + "fn value() -> u32 { 2 }\n")
            _ = self.git("add", "--all")
            _ = self.git("commit", "-qm", "Approved behavior change")
            checkpoint = self.git("rev-parse", "HEAD")
            ledger.ticket_checkpoint("1", checkpoint)
            with self.assertRaisesRegex(style_ledger.LedgerError, "not on"):
                _ = ledger.ticket_merge("1")
            self.assertEqual(len(ledger.held_findings(style_ledger.HeldFindingsInState("filed"))), 1)
            _ = self.git("branch", "-f", "style/main", checkpoint)
            _ = ledger.ticket_merge("1")
            self.assertEqual(len(ledger.held_findings(style_ledger.HeldFindingsInState("built"))), 1)
            self.assertEqual(ledger.summary().proposals, 0)
            style_proposals.complete(ledger)
            self.assertEqual(frontmatter(issue)["reason"], ["built in 1"])
            self.assertEqual(frontmatter(issue)["status"], ["closed"])
            calls = len(self.calls)
            _ = ledger.ticket_merge("1")
            style_proposals.complete(ledger)
            self.assertEqual(len(self.calls), calls)

    def newer_rule_text(self) -> str:
        rule = self.catalog / "names.md"
        _ = rule.write_text(rule.read_text() + "Newer rule text.\n")
        return next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == self.rename)

    def newer_verdict(self, ledger: style_ledger.Ledger, blob: str, verdict: style_ledger.Verdict,
                      path: str = "alpha/src/lib.rs") -> int:
        ledger.record(self.rename, path, self.tip, blob, verdict, ticket="newer", worker="test",
                      input_scope=style_ledger.DeclaredInputScope.RULE)
        with closing(sqlite3.connect(ledger.database)) as connection:
            return cast(tuple[int], connection.execute("SELECT MAX(id) FROM judgments").fetchone())[0]

    def withdraw(self, ledger: style_ledger.Ledger) -> str:
        with redirect_stdout(io.StringIO()) as output:
            skipped = style_proposals.run_withdrawal(style_proposals.decision_writer(ledger, self.proposals, "parent"), dry_run=False)
        self.assertEqual(skipped, ())
        return output.getvalue()

    def test_an_unfiled_finding_that_a_newer_rule_text_judged_again_is_withdrawn_not_skipped(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            blob = self.newer_rule_text()
            _ = self.newer_verdict(ledger, blob, "held")
            with redirect_stdout(io.StringIO()) as output:
                _ = style_proposals.file_proposals(ledger, self.proposals, "parent")
            self.assertIn(f"withdraw {finding.finding_id} {self.rename} alpha/src/lib.rs:1: "
                          + f"rule body changed to {blob[:8]}", output.getvalue())
            self.assertIn("totals: withdraw 1, kept 0, close 0", output.getvalue())
            self.assertNotIn(f"skipped {finding.finding_id}: rule changed since judged", output.getvalue())
            withdrawn, = ledger.held_findings(style_ledger.AllHeldFindings())
            self.assertEqual(withdrawn.state, style_ledger.Withdrawn(style_ledger.NoDecision(), style_ledger.RuleBodyChanged(blob)))
            self.assertEqual(self.calls, [])
            with redirect_stdout(io.StringIO()) as repeated:
                _ = style_proposals.file_proposals(ledger, self.proposals, "parent")
            self.assertIn("totals: withdraw 0, kept 0, close 0", repeated.getvalue())
            self.assertNotIn(finding.finding_id, repeated.getvalue())

    def test_any_newer_verdict_under_the_current_text_withdraws_an_unfiled_finding(self) -> None:
        verdicts: tuple[style_ledger.Verdict, ...] = ("clean", "exception", "fixed", "waived")
        with self.ledger() as ledger:
            _ = self.commit_tip(ledger, {f"alpha/src/{verdict}.rs": APPLIED for verdict in verdicts})
            findings = [self.hold(ledger, file=f"{verdict}.rs") for verdict in verdicts]
            blob = self.newer_rule_text()
            for verdict, finding in zip(verdicts, findings):
                _ = self.newer_verdict(ledger, blob, verdict, finding.path)
            output = self.withdraw(ledger)
            for finding in findings:
                self.assertIn(f"withdraw {finding.finding_id} {self.rename} {finding.path}:1: "
                              + f"rule body changed to {blob[:8]}", output)
            self.assertIn("totals: withdraw 4, kept 0, close 0", output)
            self.assertEqual({finding.finding_id: finding.state for finding in ledger.held_findings(style_ledger.AllHeldFindings())},
                             {finding.finding_id: style_ledger.Withdrawn(style_ledger.NoDecision(), style_ledger.RuleBodyChanged(blob))
                              for finding in findings})

    def test_withdraw_dry_run_lists_an_unfiled_finding_judged_again_and_writes_nothing(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            blob = self.newer_rule_text()
            _ = self.newer_verdict(ledger, blob, "held")
            before = ledger.held_findings(style_ledger.AllHeldFindings())
            with redirect_stdout(io.StringIO()) as output:
                skipped = style_proposals.run_withdrawal(
                    style_proposals.decision_writer(ledger, self.proposals, "parent"), dry_run=True)
            self.assertEqual(skipped, ())
            self.assertIn(f"withdraw {finding.finding_id} {self.rename} alpha/src/lib.rs:1: "
                          + f"rule body changed to {blob[:8]}", output.getvalue())
            self.assertIn("totals: withdraw 1, kept 0, close 0", output.getvalue())
            self.assertEqual(ledger.held_findings(style_ledger.AllHeldFindings()), before)
            unchanged, = ledger.held_findings(style_ledger.AllHeldFindings())
            self.assertEqual(unchanged.state, style_ledger.Unfiled())
            self.assertEqual(self.calls, [])

    def test_an_unfiled_finding_with_no_newer_judgment_at_its_site_withdraws_without_a_newer_judgment(self) -> None:
        with self.ledger() as ledger:
            _ = self.commit_tip(ledger, {"alpha/src/other.rs": APPLIED})
            finding = self.hold(ledger)
            newer = self.newer_rule_text()
            support = self.hold(ledger, file="other.rs", before="Kind::Size", after="Kind::Length", record=False)
            _ = self.newer_verdict(ledger, newer, "held", "alpha/src/other.rs")
            with redirect_stdout(io.StringIO()) as output:
                _ = style_proposals.file_proposals(ledger, self.proposals, "parent")
            self.assertIn(f"withdraw {finding.finding_id}", output.getvalue())
            self.assertIn("totals: withdraw 1, kept 0, close 0", output.getvalue())
            unchanged, = ledger.named_held((finding.finding_id,))
            self.assertEqual(unchanged.state, style_ledger.Withdrawn(style_ledger.NoDecision(), style_ledger.RuleBodyChanged(newer)))
            self.assertIsInstance(ledger.named_held((support.finding_id,))[0].state, style_ledger.Filed)

    def test_an_unfiled_finding_judged_after_a_judgment_under_a_restored_rule_text_withdraws_on_another_body_change(self) -> None:
        with self.ledger() as ledger:
            names = self.catalog / "names.md"
            original = names.read_text()
            newer = self.newer_rule_text()
            support = self.hold(ledger, line=2, before="Kind::Size", after="Kind::Length", record=False)
            _ = self.newer_verdict(ledger, newer, "held")
            _ = names.write_text(original)
            finding = self.hold(ledger)
            self.assertEqual(self.newer_rule_text(), newer)
            with redirect_stdout(io.StringIO()) as output:
                _ = style_proposals.file_proposals(ledger, self.proposals, "parent")
            self.assertIn(f"withdraw {finding.finding_id}", output.getvalue())
            self.assertIn("totals: withdraw 1, kept 0, close 0", output.getvalue())
            unchanged, = ledger.named_held((finding.finding_id,))
            self.assertEqual(unchanged.state, style_ledger.Withdrawn(style_ledger.NoDecision(), style_ledger.RuleBodyChanged(newer)))
            self.assertIsInstance(ledger.named_held((support.finding_id,))[0].state, style_ledger.Filed)

    def test_an_unfiled_finding_of_an_open_ticket_withdraws_and_cancels_the_ticket(self) -> None:
        with self.ledger() as ledger:
            ticket = self.assign_ticket(ledger, "names")
            _ = self.hold(ledger, ticket=ticket)
            _ = self.newer_verdict(ledger, self.newer_rule_text(), "held")
            with redirect_stdout(io.StringIO()) as output:
                _ = style_proposals.file_proposals(ledger, self.proposals, "parent")
            self.assertNotIn(f"held for open ticket {ticket}", output.getvalue())
            self.assertEqual(ledger.ticket_open(ticket_owner_id("names")), ())
            self.assertIn("totals: withdraw 1, kept 0, close 0", output.getvalue())
            unchanged, = ledger.held_findings(style_ledger.AllHeldFindings())
            self.assertIsInstance(unchanged.state, style_ledger.Withdrawn)

    def test_an_original_text_judgment_of_another_cell_does_not_block_withdrawal(self) -> None:
        with self.ledger() as ledger:
            _ = self.commit_tip(ledger, {"alpha/src/other.rs": APPLIED, "alpha/src/filed.rs": APPLIED})
            names = self.catalog / "names.md"
            original = names.read_text()
            for verdict in ("clean", "exception"):
                with self.subTest(verdict=verdict):
                    _ = names.write_text(original)
                    finding = self.hold(ledger, file="lib.rs" if verdict == "clean" else "filed.rs")
                    proposal = self.file(ledger)[0] if verdict == "exception" else style_ledger.NoDecision()
                    newer = self.newer_rule_text()
                    _ = self.newer_verdict(ledger, newer, verdict, finding.path)
                    _ = names.write_text(original)
                    ledger.record(self.rename, "alpha/src/other.rs", self.tip, finding.rule_blob, "clean",
                                  ticket=finding.ticket, worker="test", input_scope=style_ledger.DeclaredInputScope.RULE)
                    self.assertEqual(self.newer_rule_text(), newer)
                    output = self.withdraw(ledger)
                    self.assertIn(f"withdraw {finding.finding_id}", output)
                    withdrawn = next(item for item in ledger.held_findings(style_ledger.AllHeldFindings())
                                     if item.finding_id == finding.finding_id)
                    reason = style_ledger.RuleBodyChanged(newer)
                    self.assertEqual(withdrawn.state, style_ledger.Withdrawn(proposal, reason))

    def test_an_unfiled_finding_withdraws_without_a_newer_judgment_when_its_declaration_moves(self) -> None:
        with self.ledger() as ledger:
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT, "alpha/src/b.rs": "fn other() {}\n"})
            finding, = self.judge(ledger, (("alpha/src/a.rs", 2, "old: u32,"),))
            issue = style_ledger.NoDecision()
            newer = self.newer_rule_text()
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": "fn other() {}\n", "alpha/src/b.rs": PARENT})
            with redirect_stdout(io.StringIO()) as output:
                _ = style_proposals.file_proposals(ledger, self.proposals, "parent")
            moved, = ledger.named_held((finding.finding_id,))
            self.assertEqual(moved.path, "alpha/src/b.rs")
            self.assertEqual(moved.state, style_ledger.Withdrawn(issue, style_ledger.RuleBodyChanged(newer)))
            self.assertIn(f"withdraw {finding.finding_id}", output.getvalue())


    def test_a_filed_finding_withdraws_without_a_newer_judgment_when_its_declaration_moves(self) -> None:
        with self.ledger() as ledger:
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT, "alpha/src/b.rs": "fn other() {}\n"})
            finding, = self.judge(ledger, (("alpha/src/a.rs", 2, "old: u32,"),))
            issue = self.file(ledger)[0]
            newer = self.newer_rule_text()
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": "fn other() {}\n", "alpha/src/b.rs": PARENT})
            with redirect_stdout(io.StringIO()) as output:
                _ = style_proposals.file_proposals(ledger, self.proposals, "parent")
            moved, = ledger.named_held((finding.finding_id,))
            self.assertEqual(moved.path, "alpha/src/b.rs")
            self.assertEqual(moved.state, style_ledger.Withdrawn(issue, style_ledger.RuleBodyChanged(newer)))
            self.assertIn(f"withdraw {finding.finding_id}", output.getvalue())
            self.assertEqual(frontmatter(issue)["status"], ["closed"])


    def test_a_moved_finding_withdraws_despite_an_older_destination_judgment(self) -> None:
        for verdict in ("clean", "exception"):
            with self.subTest(verdict=verdict), self.ledger() as ledger:
                names = self.catalog / "names.md"
                original = names.read_text()
                source = f"alpha/src/{verdict}_a.rs"
                destination = f"alpha/src/{verdict}_b.rs"
                parent = f"{verdict.title()}Parent"
                declaration = PARENT.replace("Parent", parent)
                _ = self.commit_tip(ledger, {source: declaration, destination: "fn other() {}\n"})
                finding, = self.judge(ledger, ((source, 2, "old: u32,"),),
                                      before=f"{parent}::old", after=f"{parent}::new")
                issue = self.file(ledger)[0] if verdict == "exception" else style_ledger.NoDecision()
                newer = self.newer_rule_text()
                _ = self.newer_verdict(ledger, newer, verdict, destination)
                _ = names.write_text(original)
                self.assertEqual(self.newer_rule_text(), newer)
                _ = self.commit_tip(ledger, {source: "fn other() {}\n", destination: declaration})
                with redirect_stdout(io.StringIO()) as output:
                    _ = style_proposals.file_proposals(ledger, self.proposals, "parent")
                moved = next(item for item in ledger.held_findings(style_ledger.AllHeldFindings())
                             if item.finding_id == finding.finding_id)
                expected = style_ledger.Withdrawn(issue, style_ledger.RuleBodyChanged(newer))
                self.assertEqual((moved.path, moved.state), (destination, expected))
                self.assertIn(f"withdraw {finding.finding_id}", output.getvalue())
                if isinstance(issue, Path):
                    self.assertEqual(frontmatter(issue)["status"], ["closed"])
                _ = names.write_text(original)

    def test_a_moved_finding_withdraws_before_a_judgment_at_its_new_cell(self) -> None:
        for verdict in ("clean", "exception"):
            with self.subTest(verdict=verdict), self.ledger() as ledger:
                source = f"alpha/src/{verdict}_later_a.rs"
                destination = f"alpha/src/{verdict}_later_b.rs"
                parent = f"{verdict.title()}Parent"
                declaration = PARENT.replace("Parent", parent)
                _ = self.commit_tip(ledger, {source: declaration, destination: "fn other() {}\n"})
                finding, = self.judge(ledger, ((source, 2, "old: u32,"),),
                                      before=f"{parent}::old", after=f"{parent}::new")
                issue = self.file(ledger)[0] if verdict == "exception" else style_ledger.NoDecision()
                newer = self.newer_rule_text()
                _ = self.commit_tip(ledger, {source: "fn other() {}\n", destination: declaration})
                _ = self.file(ledger)
                moved = next(item for item in ledger.held_findings(style_ledger.AllHeldFindings())
                             if item.finding_id == finding.finding_id)
                self.assertEqual(moved.path, destination)
                self.assertIsInstance(moved.follow, style_ledger.FollowedDeclaration)
                _ = self.newer_verdict(ledger, newer, verdict, destination)
                self.assertIn("totals: withdraw 0, kept 0, close 0", self.withdraw(ledger))
                withdrawn = next(item for item in ledger.held_findings(style_ledger.AllHeldFindings())
                                 if item.finding_id == finding.finding_id)
                reason = style_ledger.RuleBodyChanged(newer)
                self.assertEqual(withdrawn.state, style_ledger.Withdrawn(issue, reason))
                if isinstance(issue, Path):
                    self.assertEqual(frontmatter(issue)["status"], ["closed"])

    def test_an_exception_under_a_newer_rule_text_withdraws_its_filed_findings_and_closes_their_decision(self) -> None:
        with self.ledger() as ledger:
            first, second = self.hold(ledger), self.hold(ledger, line=2)
            issue = self.file(ledger)[0]
            blob = self.newer_rule_text()
            _ = self.newer_verdict(ledger, blob, "exception")
            output = self.withdraw(ledger)
            for finding in (first, second):
                self.assertIn(f"withdraw {finding.finding_id} {self.rename} alpha/src/lib.rs:{finding.line}: "
                              + f"rule body changed to {blob[:8]}", output)
            self.assertEqual({finding.state for finding in ledger.proposal_findings(issue)}, {style_ledger.Withdrawn(issue, style_ledger.RuleBodyChanged(blob))})
            self.assertEqual(frontmatter(issue)["status"], ["closed"])
            reason = frontmatter(issue)["reason"][0]
            self.assertTrue(reason.startswith(style_proposals.NOTHING_LEFT_REASON))
            for finding in (first, second):
                self.assertIn(f"{finding.finding_id} (rule body changed to {blob[:8]})", reason)
            self.assertIn(f"close {issue}: {reason}", output)
            self.assertIn("totals: withdraw 2, kept 0, close 1", output)
            closed = issue.read_bytes()
            self.assertIn("totals: withdraw 0, kept 0, close 0", self.withdraw(ledger))
            self.assertEqual(issue.read_bytes(), closed)

    def test_a_newer_clean_or_held_verdict_or_an_exception_at_another_site_withdraws_nothing(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            issue = self.file(ledger)[0]
            before = issue.read_bytes()
            blob = finding.rule_blob
            _ = self.commit_tip(ledger, {finding.path: (self.repo / finding.path).read_text() + "\npub struct JudgedAgain;\n"})
            verdicts: tuple[tuple[style_ledger.Verdict, str], ...] = (
                ("clean", finding.path), ("held", finding.path), ("exception", "beta/src/lib.rs"))
            for verdict, path in verdicts:
                _ = self.newer_verdict(ledger, blob, verdict, path)
                self.assertIn("totals: withdraw 0, kept 0, close 0", self.withdraw(ledger))
                self.assertEqual(ledger.proposal_findings(issue)[0].state, style_ledger.Filed(issue))
            self.assertEqual(issue.read_bytes(), before)

    def test_rule_body_change_cancels_an_open_build_before_withdrawing(self) -> None:
        with self.ledger() as ledger:
            finding = self.hold(ledger)
            issue = self.file(ledger)[0]
            self.issue_command("approve", str(issue), "--by", "user", "--showrunner", "parent", "--unit", "names", "--plan", "unit.md")
            ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "alpha", [finding.path], [self.rename],
                              proposal=str(issue), finding_ids=(finding.finding_id,))
            blob = self.newer_rule_text()
            _ = self.newer_verdict(ledger, blob, "exception")
            output = self.withdraw(ledger)
            self.assertIn(f"withdraw {finding.finding_id}", output)
            self.assertIn("totals: withdraw 1, kept 0, close 1", output)
            self.assertEqual(ledger.proposal_findings(issue)[0].state, style_ledger.Withdrawn(issue, style_ledger.RuleBodyChanged(blob)))
            with self.assertRaises(style_ledger.LedgerError):
                ledger.ticket_assign("1", "main")
            self.assertEqual(frontmatter(issue)["status"], ["closed"])

    def test_rule_body_change_withdraws_every_cell_of_a_decision(self) -> None:
        with self.ledger() as ledger:
            first = self.hold(ledger)
            second = ledger.hold(self.rename, "alpha/src/other.rs", 3, "other site", "rename", "Kind::Other", "Kind::Size",
                                 first.rule_blob, "outside")
            issue = self.file(ledger)[0]
            blob = self.newer_rule_text()
            self.assertIn("totals: withdraw 2, kept 0, close 1", self.withdraw(ledger))
            self.assertEqual({finding.finding_id: finding.state for finding in ledger.proposal_findings(issue)},
                             {finding.finding_id: style_ledger.Withdrawn(issue, style_ledger.RuleBodyChanged(blob))
                              for finding in (first, second)})
            self.assertEqual(frontmatter(issue)["status"], ["closed"])


    def test_withdraw_dry_run_prints_the_same_lines_and_writes_nothing(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            issue = self.file(ledger)[0]
            _ = self.newer_verdict(ledger, self.newer_rule_text(), "exception")
            state = ledger.database.parent.parent
        before = {path: path.read_bytes() for path in state.rglob("*") if path.is_file()}
        issue_bytes = issue.read_bytes()
        arguments = ["withdraw", "--repo", str(self.repo), "--proposals", str(self.proposals)]
        with redirect_stdout(io.StringIO()) as dry:
            self.assertEqual(style_proposals.main([*arguments, "--dry-run"]), 0)
        self.assertEqual({path: path.read_bytes() for path in state.rglob("*") if path.is_file()}, before)
        self.assertEqual(issue.read_bytes(), issue_bytes)
        with redirect_stdout(io.StringIO()) as written:
            self.assertEqual(style_proposals.main(arguments), 0)
        self.assertEqual(dry.getvalue(), written.getvalue())
        self.assertIn("totals: withdraw 1, kept 0, close 1", written.getvalue())
        self.assertEqual(frontmatter(issue)["status"], ["closed"])

    def bare_duplicate_decision(self, ledger: style_ledger.Ledger) -> tuple[Path, style_ledger.HeldFinding, style_ledger.HeldFinding]:
        """A decision that holds a qualified rename and its bare duplicate at another line of the same file."""
        qualified = self.hold(ledger)
        bare = self.hold(ledger, line=2, before="Value", after="Count")
        issue, = self.file(ledger)
        self.assertEqual(frontmatter(issue)["style_count"], ["2"])
        return issue, qualified, bare

    def test_drop_duplicates_dry_run_writes_nothing_and_the_run_withdraws_the_bare_row_from_the_body(self) -> None:
        with self.ledger() as ledger:
            issue, qualified, bare = self.bare_duplicate_decision(ledger)
            state = ledger.database.parent.parent
        before = {path: path.read_bytes() for path in state.rglob("*") if path.is_file()}
        issue_bytes = issue.read_bytes()
        arguments = ["drop-duplicates", "--repo", str(self.repo)]
        with redirect_stdout(io.StringIO()) as dry:
            self.assertEqual(style_proposals.main([*arguments, "--dry-run"]), 0)
        self.assertEqual(dry.getvalue().splitlines(),
                         [f"drop {bare.finding_id} in {issue}: duplicate of {qualified.finding_id}", "totals: drop 1, skipped 0"])
        self.assertEqual({path: path.read_bytes() for path in state.rglob("*") if path.is_file()}, before)
        self.assertEqual(issue.read_bytes(), issue_bytes)
        with redirect_stdout(io.StringIO()) as written:
            self.assertEqual(style_proposals.main(arguments), 0)
        self.assertEqual(written.getvalue(), dry.getvalue())
        with self.ledger() as ledger:
            self.assertEqual({finding.finding_id: finding.state for finding in ledger.proposal_findings(issue)},
                             {qualified.finding_id: style_ledger.Filed(issue),
                              bare.finding_id: style_ledger.Withdrawn(issue, style_ledger.DuplicateOf(qualified.finding_id))})
        self.assertEqual(frontmatter(issue)["style_count"], ["1"])
        body = issue.read_text()
        self.assertIn("Parent: parent", body)
        self.assertEqual(re.findall(r"^Site: (.*)$", body, re.MULTILINE), ["alpha/src/lib.rs:1"])
        with redirect_stdout(io.StringIO()) as rerun:
            self.assertEqual(style_proposals.main(arguments), 0)
        self.assertEqual(rerun.getvalue(), "totals: drop 0, skipped 0\n")

    def test_drop_duplicates_leaves_a_waived_bare_row_alone_in_the_dry_run_and_the_run(self) -> None:
        with self.ledger() as ledger:
            issue, _, bare = self.bare_duplicate_decision(ledger)
            ledger.waive_held(bare.finding_id, style_ledger.WaiveByPerson("nate"))
            before = self.written(ledger)
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(style_proposals.main(["drop-duplicates", "--repo", str(self.repo), *(["--dry-run"] if dry_run else [])]), 0)
            self.assertEqual(output.getvalue(), "totals: drop 0, skipped 0\n")
            with self.ledger() as ledger:
                self.assertEqual(self.written(ledger), before)
        self.assertEqual(frontmatter(issue)["style_count"], ["2"])

    def test_drop_duplicates_refreshes_a_decision_whose_body_still_lists_a_row_withdrawn_as_a_duplicate(self) -> None:
        with self.ledger() as ledger:
            issue, qualified, bare = self.bare_duplicate_decision(ledger)
            # A run that stopped after the ledger write and before the refresh.
            ledger.withdraw_duplicates((style_ledger.BareDuplicate(bare.finding_id, qualified.finding_id, issue),))
        stale = issue.read_bytes()
        arguments = ["drop-duplicates", "--repo", str(self.repo)]
        with redirect_stdout(io.StringIO()) as dry:
            self.assertEqual(style_proposals.main([*arguments, "--dry-run"]), 0)
        self.assertEqual(dry.getvalue(), "totals: drop 0, skipped 0\n")
        self.assertEqual(issue.read_bytes(), stale)
        with redirect_stdout(io.StringIO()) as written:
            self.assertEqual(style_proposals.main(arguments), 0)
        self.assertEqual(written.getvalue(), "totals: drop 0, skipped 0\n")
        self.assertEqual(frontmatter(issue)["style_count"], ["1"])
        body = issue.read_text()
        self.assertIn("Parent: parent", body)
        self.assertEqual(re.findall(r"^Site: (.*)$", body, re.MULTILINE), ["alpha/src/lib.rs:1"])

    def test_a_decision_emptied_by_a_rule_body_change_after_a_dropped_duplicate_names_each_reason_in_its_close(self) -> None:
        with self.ledger() as ledger:
            issue, qualified, bare = self.bare_duplicate_decision(ledger)
            with redirect_stdout(io.StringIO()):
                _ = style_proposals.drop_duplicates(ledger, dry_run=False)
            blob = self.newer_rule_text()
            _ = self.withdraw(ledger)
        self.assertEqual(frontmatter(issue)["status"], ["closed"])
        self.assertEqual(frontmatter(issue)["reason"][0],
                         f"{style_proposals.NOTHING_LEFT_REASON}withdrawn: "
                         + ", ".join(sorted((f"{qualified.finding_id} (rule body changed to {blob[:8]})",
                                             f"{bare.finding_id} (duplicate of {qualified.finding_id})"))))

    def test_drop_duplicates_skips_a_decision_whose_duplicate_an_open_ticket_holds_and_exits_1(self) -> None:
        with self.ledger() as ledger:
            issue, _, bare = self.bare_duplicate_decision(ledger)
            self.issue_command("approve", str(issue), "--by", "user", "--showrunner", "parent", "--unit", "names", "--plan", "unit.md")
            ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "alpha", [bare.path], [self.rename],
                              proposal=str(issue), finding_ids=(bare.finding_id,))
            before = self.written(ledger)
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(style_proposals.main(["drop-duplicates", "--repo", str(self.repo)]), 1)
        self.assertEqual(output.getvalue().splitlines(),
                         [f"skipped {issue}: open ticket 1 holds {bare.finding_id}", "totals: drop 0, skipped 1"])
        self.assertEqual(errors.getvalue(), "style_proposals: skipped 1 decisions\n")
        with self.ledger() as ledger:
            self.assertEqual(self.written(ledger), before)

    def test_migrate_drops_a_bare_duplicate_of_a_qualified_finding_in_its_decision_instead_of_moving_it(self) -> None:
        with self.ledger() as ledger:
            qualified = self.hold(ledger)
            decision, = self.file(ledger)
            bare = self.hold(ledger, line=2, before="Value", after="Count")
            old = self.legacy_issue(ledger, "old", bare)
            before = self.written(ledger)
            lines = [f"drop {bare.finding_id} in {decision}: duplicate of {qualified.finding_id}",
                     f"close {old}: merged into {decision.name}", "totals: create 0, move 0, close 1, off-rule 0"]
            for dry_run in (True, False):
                with self.subTest(dry_run=dry_run), redirect_stdout(io.StringIO()) as output:
                    style_proposals.migrate(ledger, self.proposals, "parent", dry_run=dry_run)
                self.assertEqual(output.getvalue().splitlines(), lines)
                if dry_run:
                    self.assertEqual(self.written(ledger), before)
            self.assertEqual({finding.finding_id: finding.state for finding in ledger.held_findings(style_ledger.AllHeldFindings())},
                             {qualified.finding_id: style_ledger.Filed(decision),
                              bare.finding_id: style_ledger.Withdrawn(decision, style_ledger.DuplicateOf(qualified.finding_id))})
            self.assertEqual(ledger.moved_findings(old), {bare.finding_id: decision})
            self.assertEqual(frontmatter(decision)["style_count"], ["1"])
            self.assertEqual(frontmatter(old)["status"], ["closed"])
            snapshot = self.written(ledger)
            with redirect_stdout(io.StringIO()) as rerun:
                style_proposals.migrate(ledger, self.proposals, "parent")
            self.assertEqual(rerun.getvalue(), "totals: create 0, move 0, close 0, off-rule 0\n")
            self.assertEqual(self.written(ledger), snapshot)

    def test_the_filing_run_withdraws_before_it_files(self) -> None:
        with self.ledger() as ledger:
            old = self.hold(ledger)
            old_issue = self.file(ledger)[0]
            _ = self.newer_verdict(ledger, self.newer_rule_text(), "exception")
            _ = self.hold(ledger, crate="beta")
            with redirect_stdout(io.StringIO()) as output:
                filed = style_proposals.file_proposals(ledger, self.proposals, "parent").filed
            text = output.getvalue()
            self.assertEqual(len(filed), 1)
            self.assertLess(text.index(f"withdraw {old.finding_id}"), text.index(f"filed {filed[0]}"))
            self.assertEqual(frontmatter(old_issue)["status"], ["closed"])

    def test_restoring_an_older_body_withdraws_findings_judged_under_the_intermediate_body(self) -> None:
        with self.ledger() as ledger:
            names = self.catalog / "names.md"
            original = names.read_text()
            old_blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == self.rename)
            _ = self.newer_verdict(ledger, old_blob, "exception")
            _ = self.newer_rule_text()
            finding = self.hold(ledger)
            issue = self.file(ledger)[0]
            _ = names.write_text(original)
            self.assertIn("totals: withdraw 1, kept 0, close 1", self.withdraw(ledger))
            self.assertEqual([(item.finding_id, item.state) for item in ledger.proposal_findings(issue)],
                             [(finding.finding_id, style_ledger.Withdrawn(issue, style_ledger.RuleBodyChanged(old_blob)))])

    def test_withdrawal_leaves_a_decision_with_a_built_finding_to_complete(self) -> None:
        self.write("alpha/src/other.rs", APPLIED)
        _ = self.git("add", "--all")
        _ = self.git("commit", "-qm", "Other file")
        self.tip = self.git("rev-parse", "HEAD")
        _ = self.git("branch", "-f", "style/main", self.tip)
        with self.ledger() as ledger:
            ledger.set_tip(self.tip, "style/main")
            built = self.hold(ledger)
            withdrawn = ledger.hold(self.rename, "alpha/src/other.rs", 1, "other site", "rename", "Kind::Value", "Kind::Count",
                                    built.rule_blob, "outside")
            ledger.record(self.rename, withdrawn.path, self.tip, built.rule_blob, "held", ticket="outside", worker="test",
                          input_scope=style_ledger.DeclaredInputScope.RULE)
            issue = self.approved_decision(ledger, withdrawn, built)
            self.assertEqual(self.merge_ticket(ledger, "1", issue, built), ())
            blob = self.newer_rule_text()
            self.assertIn("totals: withdraw 1, kept 0, close 0", self.withdraw(ledger))
            self.assertEqual({finding.finding_id: finding.state for finding in ledger.proposal_findings(issue)},
                             {withdrawn.finding_id: style_ledger.Withdrawn(issue, style_ledger.RuleBodyChanged(blob)), built.finding_id: style_ledger.Built(issue)})
            self.assertEqual(frontmatter(issue)["status"], ["open"])
            with redirect_stdout(io.StringIO()):
                style_proposals.complete(ledger)
            self.assertEqual((frontmatter(issue)["status"], frontmatter(issue)["reason"]), (["closed"], ["built in 1"]))

    def test_a_decision_that_withdrawal_cannot_close_is_skipped_and_the_others_still_file(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            _ = self.hold(ledger, crate="beta")
            blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == self.rename)
            _ = ledger.hold(self.rename, "alpha/Cargo.toml", 1, "manifest site", "rename", "Kind::Value", "Kind::Count",
                            blob, "outside")
            refreshed, closed = sorted(self.file(ledger), key=lambda issue: frontmatter(issue)["style_crate"])
            _ = refreshed.write_text(refreshed.read_text().replace("Parent: parent\n", ""))
            refreshed_bytes = refreshed.read_bytes()
            newer = self.newer_rule_text()
            for path in ("alpha/src/lib.rs", "beta/src/lib.rs"):
                _ = self.newer_verdict(ledger, newer, "exception", path)
            later = self.hold(ledger, line=5, record=False)

            def refuse_close(*args: str) -> None:
                if args[:2] == ("close", str(closed)):
                    raise style_ledger.LedgerError(f"{closed}: close refused")
                self.issue_command(*args)

            with (mock.patch.object(style_proposals, "proposal_command", side_effect=refuse_close),
                  redirect_stdout(io.StringIO()) as output):
                result = style_proposals.file_proposals(ledger, self.proposals, "parent")
            self.assertIn(f"skipped {closed}: close refused", output.getvalue().splitlines())
            self.assertEqual(set(result.skipped), {closed})
            filed, = result.filed
            self.assertEqual(ledger.proposal_findings(filed)[0].finding_id, later.finding_id)
            self.assertEqual(frontmatter(closed)["status"], ["open"])
            self.assertNotEqual(refreshed.read_bytes(), refreshed_bytes)
            self.assertEqual(frontmatter(refreshed)["status"], ["closed"])

    def test_withdrawal_renumbers_once_when_it_closes_decisions_and_never_on_a_dry_run(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            _ = self.hold(ledger, crate="beta")
            issues = self.file(ledger)
            self.assertEqual(len(issues), 2)
            blob = self.newer_rule_text()
            for path in ("alpha/src/lib.rs", "beta/src/lib.rs"):
                _ = self.newer_verdict(ledger, blob, "exception", path)
            with mock.patch.object(style_proposals, "renumber") as renumber:
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(style_proposals.run_withdrawal(
                        style_proposals.decision_writer(ledger, self.proposals, "parent"), dry_run=True), ())
                self.assertEqual(renumber.call_count, 0)
                self.assertIn("totals: withdraw 2, kept 0, close 2", self.withdraw(ledger))
                self.assertEqual(renumber.call_count, 1)
                self.assertIn("totals: withdraw 0, kept 0, close 0", self.withdraw(ledger))
                self.assertEqual(renumber.call_count, 1)
            self.assertEqual({frontmatter(issue)["status"][0] for issue in issues}, {"closed"})

    def commit_tip(self, ledger: style_ledger.Ledger, files: Mapping[str, str | None]) -> str:
        """Write each file, or remove it for None, commit on main and sync the ledger there."""
        for path, text in files.items():
            if text is None:
                (self.repo / path).unlink()
            else:
                self.write(path, text)
        _ = self.git("add", "--all")
        _ = self.git("commit", "-qm", "Move declarations")
        self.tip = self.git("rev-parse", "HEAD")
        ledger.set_tip(self.tip, "style/main")
        return self.tip

    def judge(self, ledger: style_ledger.Ledger, sites: tuple[tuple[str, int, str], ...], *, branch: str = "main",
              kind: style_ledger.FindingKind = "rename", before: str = "Parent::old",
              after: str = "Parent::new") -> tuple[style_ledger.HeldFinding, ...]:
        """Findings at sites that a read ticket judged at the head of branch; the ticket is then dropped."""
        ticket = f"{4000 + len(ledger.held_findings(style_ledger.AllHeldFindings()))}"
        blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == self.rename)
        ledger.ticket_add(ticket, ticket_owner_id("judge"), "read", "names", "alpha", sorted({path for path, _, _ in sites}), [self.rename])
        ledger.ticket_assign(ticket, branch)
        _ = ledger.ticket_base(ticket)
        findings = tuple(ledger.hold(self.rename, path, line, text, kind, before, after, blob, ticket) for path, line, text in sites)
        ledger.ticket_drop(ticket)
        return findings

    def follow(self, *arguments: str) -> tuple[int, str]:
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()):
            code = style_proposals.main(["follow", "--repo", str(self.repo), "--proposals", str(self.proposals), *arguments])
        return code, output.getvalue()

    def test_filing_reads_a_filed_markdown_finding_after_source_history_changes(self) -> None:
        document, source, destination = "docs/commands.md", "alpha/src/a.rs", "alpha/src/b.rs"
        text = "Use the old command."
        with self.ledger() as ledger:
            _ = self.commit_tip(ledger, {document: text + "\n"})
            legacy, = self.judge(ledger, ((document, 1, text),), kind="restructure",
                                 before=text, after="Use the new command.")
            issue, = self.file(ledger)
            with closing(sqlite3.connect(ledger.database)) as writer, writer:
                _ = writer.execute("UPDATE held_findings SET anchor_commit='' WHERE finding_id=?", (legacy.finding_id,))
            filed, = ledger.proposal_findings(issue)
            _ = self.commit_tip(ledger, {source: PARENT})
            moved, = self.judge(ledger, ((source, 1, PARENT.splitlines()[0]),), kind="restructure",
                                 before="the old layout", after="the new layout")
            _ = self.commit_tip(ledger, {source: None, destination: PARENT})
            outcome_of = cast(Callable[..., style_ledger.DeclarationOutcome], getattr(style_ledger, "_rust_declaration_outcome"))
            follow = ledger.follow_declarations
            history_changed = False

            def follow_with_history_change(ids: Iterable[str], at: str, approved: Callable[[Path], bool], *,
                                           reading: style_ledger.DeclarationReading,
                                           validate: Callable[[style_ledger.DeclarationReading], None]) -> style_ledger.DeclarationReading:
                nonlocal history_changed
                with closing(sqlite3.connect(ledger.database)) as writer, writer:
                    _ = writer.execute("UPDATE tickets SET updated_at='concurrent update' WHERE id=?", (moved.ticket,))
                history_changed = True
                return follow(ids, at, approved, reading=reading, validate=validate)

            with mock.patch.object(ledger, "follow_declarations", side_effect=follow_with_history_change):
                _ = self.file(ledger)
            self.assertTrue(history_changed)
            self.assertIn(filed, ledger.proposal_findings(issue))
            followed, = ledger.named_held((moved.finding_id,))
            self.assertEqual(followed.path, destination)

            ticket = "4002"
            ledger.ticket_add(ticket, ticket_owner_id("judge"), "read", "names", "alpha", [destination], [self.rename])
            ledger.ticket_assign(ticket, "main")
            _ = ledger.ticket_base(ticket)
            yielded = self.hold(ledger, ticket=ticket, file="b.rs", record=False)
            after_yield: list[tuple[tuple[style_ledger.HeldFinding, ...], dict[Path, bytes]]] = []

            def outcome_after_yield(finding: style_ledger.HeldFinding, *args: object) -> style_ledger.DeclarationOutcome:
                outcome = outcome_of(finding, *args)
                if finding.finding_id == yielded.finding_id:
                    with self.ledger() as writer:
                        _ = writer.ticket_yield(ticket, destination)
                    _ = ledger.finding_anchor(filed)
                    after_yield.append(self.written(ledger))
                return outcome

            # The follow changes neither finding, so it writes nothing after the yield.
            with mock.patch.object(style_ledger, "_rust_declaration_outcome", side_effect=outcome_after_yield):
                _ = follow((yielded.finding_id, filed.finding_id), self.tip, lambda _: False)
            self.assertEqual(after_yield, [self.written(ledger)])
            self.assertIn(yielded, after_yield[0][0])

            # A finding that the follow must move goes away before the write lock. The read under the lock refuses.
            _ = self.commit_tip(ledger, {destination: None, source: PARENT})
            before, _ = self.written(ledger)

            def outcome_after_delete(finding: style_ledger.HeldFinding, *args: object) -> style_ledger.DeclarationOutcome:
                outcome = outcome_of(finding, *args)
                self.assertIsInstance(outcome, style_ledger.DeclarationMoved)
                with closing(sqlite3.connect(ledger.database)) as writer, writer:
                    put_back = remove_ledger_guards(writer, "guard_finding_delete")
                    _ = writer.execute("DELETE FROM held_findings WHERE finding_id=?", (finding.finding_id,))
                    put_back()
                return outcome

            with (mock.patch.object(style_ledger, "_rust_declaration_outcome", side_effect=outcome_after_delete),
                  self.assertRaisesRegex(style_ledger.LedgerError, f"unknown held finding {moved.finding_id}")):
                _ = follow((moved.finding_id,), self.tip, lambda _: False)
            self.assertEqual(self.written(ledger)[0], tuple(item for item in before if item.finding_id != moved.finding_id))

    def held_list(self, *arguments: str) -> str:
        with (mock.patch.object(sys, "argv", ["style_ledger.py", "held", "list", "--repo", str(self.repo), *arguments]),
              redirect_stdout(io.StringIO()) as output):
            style_ledger.main()
        return output.getvalue()

    def test_follow_and_file_keep_the_decision_after_an_outside_rename(self) -> None:
        path, destination = "alpha/src/a.rs", "alpha/src/b.rs"
        source = "fn original() {\n    first();\n    second();\n    third();\n    fourth();\n}\n"
        with self.ledger() as ledger:
            _ = self.commit_tip(ledger, {path: source})
            finding, = self.judge(ledger, ((path, 2, "first();"),), kind="restructure", before="retain this request", after="use a type")
            issue, = self.file(ledger)
            self.approve(issue)
            target = "// relocated\n" + source.replace("original", "renamed").replace("third();", "changed();").replace("fourth();", "other();")
            tip = self.commit_tip(ledger, {path: "// removed\n", destination: target})
            expected = (0, f"follow {finding.finding_id} {self.rename} {path}:2 -> {destination}:3: fn renamed\n"
                        + "totals: follow 1, built 0, withdraw 0, left 0, kept 0, close 0\n")
            before = self.written(ledger)
            self.assertEqual(self.follow("--dry-run"), expected)
            self.assertEqual(self.written(ledger), before)
            self.assertEqual(self.follow(), expected)
            row, = ledger.proposal_findings(issue)
            self.assertEqual((row.finding_id, row.path, row.line, row.state, row.before, row.after, row.follow),
                             (finding.finding_id, destination, 3, style_ledger.Filed(issue), finding.before, finding.after,
                              style_ledger.FollowedDeclaration(path, 2, tip)))
            self.assertIn(f"Site: {destination}:3", issue.read_text())
            self.assertIn(f"followed from {path}:2 at {tip[:7]}", self.held_list())
            self.assertEqual(self.follow(), (0, "totals: follow 0, built 0, withdraw 0, left 0, kept 0, close 0\n"))
            # Filing also runs follow before it considers withdrawal or a new batch.
            _ = self.commit_tip(ledger, {destination: target.replace("renamed", "renamed_again")})
            with redirect_stdout(io.StringIO()) as output:
                result = style_proposals.file_proposals(ledger, self.proposals, "parent")
            self.assertEqual(result.filed, ())
            self.assertIn(f"follow {finding.finding_id}", output.getvalue())
            self.assertEqual(ledger.proposal_findings(issue)[0].state, style_ledger.Filed(issue))
            self.assertEqual(frontmatter(issue)["status"], ["open"])
            self.assertEqual(self.file(ledger), ())

        for index, two_files in enumerate((False, True)):
            with self.subTest(two_files=two_files):
                with self.ledger() as ledger:
                    other_source = source.replace("original", f"original_{index}")
                    _ = self.commit_tip(ledger, {path: other_source, destination: "// empty\n", "alpha/src/c.rs": "// empty\n"})
                    finding, = self.judge(ledger, ((path, 1, other_source.splitlines()[0]),), kind="restructure")
                    issue, = self.file(ledger)
                    target = other_source.replace(f"original_{index}", f"candidate_{index}")
                    if not two_files:
                        target = target.replace("second();", "different();").replace("third();", "changed();").replace("fourth();", "other();")
                    changes: dict[str, str | None] = {path: target, destination: target}
                    if two_files:
                        changes["alpha/src/c.rs"] = target
                    _ = self.commit_tip(ledger, changes)
                    before = self.written(ledger)
                    dry_code, dry_output = self.follow("--dry-run")
                    self.assertEqual(dry_code, 1)
                    self.assertIn(f"left {finding.finding_id}", dry_output)
                    self.assertIn("outside rename not proved", dry_output)
                    self.assertIn(f"mapped site {path}:1 declares fn candidate_{index}", dry_output)
                    candidates = "candidates: 3 (passed: 3);" if two_files else "candidates: 2 (body check failed: 2);"
                    self.assertIn(candidates, dry_output)
                    self.assertIn("follow 0, built 0, withdraw 0, left", dry_output)
                    self.assertEqual(self.written(ledger), before)
                    self.assertEqual(self.follow(), (dry_code, dry_output))
                    self.assertEqual(self.written(ledger), before)
                    self.assertEqual(frontmatter(issue)["status"], ["open"])

    def test_follow_of_a_trait_method_prints_the_same_action_in_dry_run_and_keeps_its_decision(self) -> None:
        with self.ledger() as ledger:
            source = "pub trait Trait {\n    fn old(&self) -> u32;\n}\npub struct Type;\nimpl Trait for Type {\n    fn old(&self) -> u32 {\n        7\n    }\n}\n"
            path = "alpha/src/a.rs"
            _ = self.commit_tip(ledger, {path: source})
            finding, = self.judge(ledger, ((path, 7, "7"),), kind="restructure")
            issue, = self.file(ledger)
            built, = self.judge(ledger, ((path, 2, "fn old(&self) -> u32;"),), before="Trait::old", after="Trait::new")
            self.assertEqual(self.file(ledger), (issue,))
            self.approve(issue)
            with closing(sqlite3.connect(ledger.database)) as connection, connection:
                _ = connection.execute("UPDATE held_findings SET state='built' WHERE finding_id=?", (built.finding_id,))
            tip = self.commit_tip(ledger, {path: "// relocated\n" + source.replace("fn old", "fn new")})
            before = self.written(ledger)
            expected = (0, f"follow {finding.finding_id} {self.rename} {path}:7 -> {path}:8: fn Type::new\n"
                        + "totals: follow 1, built 0, withdraw 0, left 0, kept 0, close 0\n")
            self.assertEqual(self.follow("--dry-run"), expected)
            self.assertEqual(self.written(ledger), before)
            self.assertEqual(self.follow(), expected)
            followed = next(row for row in ledger.proposal_findings(issue) if row.finding_id == finding.finding_id)
            self.assertEqual((followed.line, followed.state, followed.follow),
                             (8, style_ledger.Filed(issue), style_ledger.FollowedDeclaration(path, 7, tip)))
            self.assertIn(f"followed from {path}:7 at {tip[:7]}", self.held_list())
            self.assertEqual(self.follow(), (0, "totals: follow 0, built 0, withdraw 0, left 0, kept 0, close 0\n"))

    def test_follow_moves_a_statement_with_its_function_only_to_the_one_body_line_that_holds_its_text(self) -> None:
        with self.ledger() as ledger:
            path, destination = "alpha/src/a.rs", "alpha/src/b.rs"
            _ = self.commit_tip(ledger, {path: "pub fn keep() {}\n\nfn check() {\n    let rgba = convert(2, 16);\n}\n"})
            finding, = self.judge(ledger, ((path, 4, "let rgba = convert(2, 16);"),), kind="restructure")
            issue, = self.file(ledger)
            self.approve(issue)
            _ = self.commit_tip(ledger, {path: "pub fn keep() {}\n",
                                         destination: "fn check() {\n    let rgba = convert(2, 16);\n    let rgba = convert(2, 16);\n}\n"})
            self.assertEqual(self.follow("--dry-run"), (
                1, f"left {finding.finding_id} {self.rename} {path}:4: fn check moved to {destination}; "
                + "text on more than one line of the moved function's body\n"
                + "totals: follow 0, built 0, withdraw 0, left 1, kept 0, close 0\n"))
            _ = self.commit_tip(ledger, {destination: "fn check() {\n    let bytes = [0];\n    let rgba = convert(2, 16);\n}\n"})
            self.assertEqual(self.follow(), (
                0, f"follow {finding.finding_id} {self.rename} {path}:4 -> {destination}:3: fn check\n"
                + "totals: follow 1, built 0, withdraw 0, left 0, kept 0, close 0\n"))

    def follow_after_a_built_trait_rename(self, *, built_in_request: bool) -> None:
        with self.ledger() as ledger:
            path = "alpha/src/a.rs"
            source = ("pub trait Trait {\n    fn old(&self);\n}\n"
                      "pub struct Type;\nimpl Trait for Type {\n    fn old(&self) { 7 }\n}\n")
            _ = self.commit_tip(ledger, {path: source, "alpha/src/b.rs": PARENT})
            built, = self.judge(ledger, ((path, 2, "fn old(&self);"),), before="Trait::old", after="Trait::new")
            issue, = self.file(ledger)
            unanswered = proposal_issue.read_proposal(issue).fields
            self.approve(issue)
            finding, = self.judge(ledger, ((path, 6, "7"),), kind="restructure")
            earlier = self.hold(ledger, before="Other", after="Earlier")
            ledger.file_held(earlier.finding_id, self.proposals / "earlier.md")

            def mark_built(identity: str) -> None:
                with closing(sqlite3.connect(ledger.database, timeout=0)) as connection, connection:
                    _ = connection.execute("UPDATE held_findings SET state='built' WHERE finding_id=?", (identity,))

            mark_built(earlier.finding_id)
            moved, = self.judge(ledger, (("alpha/src/b.rs", 2, "old: u32,"),))
            tip = self.commit_tip(ledger, {path: source.replace("fn old", "fn new"),
                                           "alpha/src/b.rs": None, "alpha/src/c.rs": PARENT})
            writer = style_proposals.decision_writer(ledger, self.proposals, "parent")
            approved = proposal_issue.read_proposal(issue)
            key = staff.owner_path(issue)
            answer_fields = approved.fields

            def natedev(_script: str, arguments: list[str]) -> subprocess.CompletedProcess[str]:
                nonlocal answer_fields
                if arguments[0] == "all":
                    answer = {key: live_proposals.supplied(approved)}
                elif key in arguments:
                    answer = {key: answer_fields}
                    if built_in_request:
                        # Another writer approves and builds the rename after natedev read the old answer.
                        answer_fields = approved.fields
                        mark_built(built.finding_id)
                else:
                    # Another writer builds the trait rename after the Mac selects its first paths.
                    mark_built(built.finding_id)
                    answer = {}
                return subprocess.CompletedProcess(arguments, 0, json.dumps(answer), "")

            read = ledger.declaration_reading

            def build_after_read(ids: Iterable[str], check: Callable[[Path], bool]) -> style_ledger.DeclarationReading:
                nonlocal answer_fields
                plan = read(ids, check)
                _ = ledger.follow_declarations((moved.finding_id,), tip, lambda _: False)
                answer_fields = approved.fields
                mark_built(built.finding_id)
                return plan

            with (redirect_stdout(io.StringIO()), mock.patch.object(staff, "is_owner", return_value=False),
                  mock.patch.object(staff, "owner_read", new=natedev)):
                preview = style_proposals.run_follow(writer, (finding,), dry_run=True)
                self.assertIsInstance(preview.reading.outcomes[0], style_ledger.DeclarationMoved)
                # Repeat the race during the write. This time the Mac already has an unanswered decision.
                with closing(sqlite3.connect(ledger.database)) as connection, connection:
                    _ = connection.execute("UPDATE held_findings SET state='filed' WHERE finding_id=?", (built.finding_id,))
                answer_fields = unanswered
                with mock.patch.object(ledger, "declaration_reading", new=read if built_in_request else build_after_read):
                    _ = style_proposals.run_follow(writer, style_proposals.unfiled_and_filed(ledger), dry_run=False)
            row, = ledger.named_held((finding.finding_id,))
            self.assertEqual((row.state, row.follow), (style_ledger.Unfiled(), style_ledger.FollowedDeclaration(path, 6, tip)))

    def test_mac_follows_an_unfiled_method_after_a_built_trait_rename(self) -> None:
        self.follow_after_a_built_trait_rename(built_in_request=False)

    def test_mac_follows_an_unfiled_method_after_a_trait_rename_built_during_the_request(self) -> None:
        self.follow_after_a_built_trait_rename(built_in_request=True)

    def test_mac_moves_no_finding_whose_trait_rename_loses_its_approval_after_the_plan(self) -> None:
        with self.ledger() as ledger:
            path = "alpha/src/a.rs"
            source = ("pub trait Trait {\n    fn old(&self);\n}\n"
                      "pub struct Type;\nimpl Trait for Type {\n    fn old(&self) { 7 }\n}\n")
            _ = self.commit_tip(ledger, {path: source})
            built, = self.judge(ledger, ((path, 2, "fn old(&self);"),), before="Trait::old", after="Trait::new")
            issue, = self.file(ledger)
            unanswered = proposal_issue.read_proposal(issue).fields
            self.approve(issue)
            approved = proposal_issue.read_proposal(issue)
            answer = approved.fields
            finding, = self.judge(ledger, ((path, 6, "7"),), kind="restructure")
            with closing(sqlite3.connect(ledger.database)) as connection, connection:
                _ = connection.execute("UPDATE held_findings SET state='built' WHERE finding_id=?", (built.finding_id,))
            _ = self.commit_tip(ledger, {path: source.replace("fn old", "fn new")})
            writer = style_proposals.decision_writer(ledger, self.proposals, "parent")
            follow = ledger.follow_declarations
            plans: list[style_ledger.DeclarationReading] = []

            def natedev(_script: str, arguments: list[str]) -> subprocess.CompletedProcess[str]:
                record = live_proposals.supplied(approved) if arguments[0] == "all" else answer
                return subprocess.CompletedProcess(arguments, 0, json.dumps({staff.owner_path(issue): record}), "")

            def follow_after_the_approval_ends(ids: Iterable[str], at: str, approved: Callable[[Path], bool], *,
                                               reading: style_ledger.DeclarationReading,
                                               validate: Callable[[style_ledger.DeclarationReading], None]) -> style_ledger.DeclarationReading:
                nonlocal answer
                answer = unanswered
                plans.append(reading)
                return follow(ids, at, approved, reading=reading, validate=validate)

            with (redirect_stdout(io.StringIO()), mock.patch.object(staff, "is_owner", return_value=False),
                  mock.patch.object(staff, "owner_read", new=natedev),
                  mock.patch.object(ledger, "follow_declarations", new=follow_after_the_approval_ends)):
                _ = style_proposals.run_follow(writer, (finding,), dry_run=False)
            self.assertIsInstance(plans[0].outcomes[0], style_ledger.DeclarationMoved)
            self.assertNotIsInstance(ledger.named_held((finding.finding_id,))[0].follow, style_ledger.FollowedDeclaration)

    def test_follow_refuses_a_decision_that_another_writer_adds_after_the_plan(self) -> None:
        with self.ledger() as ledger:
            _ = self.hold(ledger)
            issue, = self.file(ledger)
            _ = issue.write_text(issue.read_text().replace("Parent: parent\n", ""))
            path = "alpha/src/a.rs"
            _ = self.commit_tip(ledger, {path: PARENT})
            finding, = self.judge(ledger, ((path, 2, "old: u32,"),))
            _ = self.commit_tip(ledger, {path: None, "alpha/src/b.rs": PARENT})
            read = ledger.declaration_reading
            filed: list[style_ledger.HeldFinding] = []

            def file_after_read(ids: Iterable[str], check: Callable[[Path], bool]) -> style_ledger.DeclarationReading:
                plan = read(ids, check)
                ledger.file_held(finding.finding_id, issue)
                filed.extend(ledger.named_held((finding.finding_id,)))
                return plan

            writer = style_proposals.decision_writer(ledger, self.proposals, "parent")
            with mock.patch.object(ledger, "declaration_reading", new=file_after_read), redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(style_ledger.LedgerError, "the decision of a followed finding changed.*rerun"):
                    _ = style_proposals.run_follow(writer, (finding,), dry_run=False)
            self.assertEqual(ledger.named_held((finding.finding_id,)), tuple(filed))

    def test_a_built_trait_member_site_without_qualified_tokens_follows_from_its_header(self) -> None:
        with self.ledger() as ledger:
            path = "alpha/src/a.rs"
            source = ("pub trait Trait {\n    fn old(&self);\n}\n"
                      "pub struct Type;\nimpl Trait for Type {\n    fn old(&self) { 7 }\n}\n")
            _ = self.commit_tip(ledger, {path: source})
            finding, = self.judge(ledger, ((path, 6, "7"),), kind="restructure")
            issue, = self.file(ledger)
            built, = self.judge(ledger, ((path, 2, "fn old(&self);"),), before="Trait::old", after="Trait::new")
            self.assertEqual(self.file(ledger), (issue,))
            self.approve(issue)
            with closing(sqlite3.connect(ledger.database)) as connection, connection:
                _ = connection.execute("UPDATE held_findings SET state='built' WHERE finding_id=?", (built.finding_id,))
            _ = self.commit_tip(ledger, {path: source.replace("fn old", "fn new")})
            expected = (0, f"follow {finding.finding_id} {self.rename} {path}:6 -> {path}:6: fn Type::new\n"
                        + "totals: follow 1, built 0, withdraw 0, left 0, kept 0, close 0\n")
            before = self.written(ledger)
            self.assertEqual(self.follow("--dry-run"), expected)
            self.assertEqual(self.written(ledger), before)
            self.assertEqual(self.follow(), expected)
            followed = next(row for row in ledger.proposal_findings(issue) if row.finding_id == finding.finding_id)
            self.assertEqual((followed.path, followed.line, followed.state), (path, 6, style_ledger.Filed(issue)))

    def test_a_built_trait_member_site_keeps_its_inline_module_alias_uncertain(self) -> None:
        with self.ledger() as ledger:
            path = "alpha/src/a.rs"
            site = "alpha/src/b.rs"
            source = "impl crate::b::Trait for Type {\n    fn old(&self) { 7 }\n}\n"
            imported = ("pub trait Trait {}\nmod imports {\n    use crate::other::Other as Trait;\n"
                        "    pub trait Local {\n        fn old(&self);\n    }\n}\n")
            _ = self.commit_tip(ledger, {path: source, site: imported})
            finding, = self.judge(ledger, ((path, 2, "7"),), kind="restructure")
            issue, = self.file(ledger)
            built, = self.judge(ledger, ((site, 5, "fn old(&self);"),), before="Trait::old", after="Trait::new")
            _ = self.file(ledger)
            self.approve(issue)
            built_issue = next(row.state.proposal for row in ledger.held_findings(style_ledger.AllHeldFindings())
                               if row.finding_id == built.finding_id and isinstance(row.state, style_ledger.Filed))
            self.approve(built_issue)
            with closing(sqlite3.connect(ledger.database)) as connection, connection:
                _ = connection.execute("UPDATE held_findings SET state='built' WHERE finding_id=?", (built.finding_id,))
            _ = self.commit_tip(ledger, {path: source.replace("fn old", "fn new")})
            before = self.written(ledger)
            expected = (1, f"left {finding.finding_id} {self.rename} {path}:2: fn Type::old trait identity uncertain\n"
                        + "totals: follow 0, built 0, withdraw 0, left 1, kept 0, close 0\n")
            self.assertEqual(self.follow("--dry-run"), expected)
            self.assertEqual(self.written(ledger), before)
            self.assertEqual(self.follow(), expected)
            self.assertEqual(self.written(ledger), before)

    def test_a_built_site_on_a_line_with_several_items_keeps_trait_identity_uncertain(self) -> None:
        with self.ledger() as ledger:
            path = "alpha/src/a.rs"
            site = "alpha/src/b.rs"
            source = "impl crate::b::Trait for Type {\n    fn old(&self) { 7 }\n}\n"
            imported = ("pub trait Trait {}\n"
                        "fn outer() { use crate::other::Other as Trait; struct Inner; "
                        "impl Trait for Inner { fn old(&self) {} fn new(&self) {} } } pub fn unrelated() {}\n")
            _ = self.commit_tip(ledger, {path: source, site: imported,
                                        "alpha/src/lib.rs": APPLIED + "mod a; mod b; mod other;\n",
                                        "alpha/src/other.rs": "pub trait Other {}\n"})
            finding, = self.judge(ledger, ((path, 2, "7"),), kind="restructure")
            issue, = self.file(ledger)
            built, = self.judge(ledger, ((site, 2, "fn old(&self) {}"),), before="Trait::old", after="Trait::new")
            _ = self.file(ledger)
            self.approve(issue)
            built_issue = next(row.state.proposal for row in ledger.held_findings(style_ledger.AllHeldFindings())
                               if row.finding_id == built.finding_id and isinstance(row.state, style_ledger.Filed))
            self.approve(built_issue)
            with closing(sqlite3.connect(ledger.database)) as connection, connection:
                _ = connection.execute("UPDATE held_findings SET state='built' WHERE finding_id=?", (built.finding_id,))
            _ = self.commit_tip(ledger, {path: source.replace("fn old", "fn new")})
            before = self.written(ledger)
            expected = (1, f"left {finding.finding_id} {self.rename} {path}:2: fn Type::old trait identity uncertain\n"
                        + "totals: follow 0, built 0, withdraw 0, left 1, kept 0, close 0\n")
            self.assertEqual(self.follow("--dry-run"), expected)
            self.assertEqual(self.written(ledger), before)
            self.assertEqual(self.follow(), expected)
            self.assertEqual(self.written(ledger), before)

    def test_uncertain_trait_identity_prints_a_kept_line_without_withdrawing_or_closing(self) -> None:
        with self.ledger() as ledger:
            path = "alpha/src/a.rs"
            source = "impl Trait for Type {\n    fn method() { 7 }\n}\n"
            _ = self.commit_tip(ledger, {path: source})
            finding, = self.judge(ledger, ((path, 2, "7"),), kind="restructure")
            issue, = self.file(ledger)
            _ = self.commit_tip(ledger, {path: source.replace("impl Trait", "impl external::Trait")})
            before = self.written(ledger)
            expected = (1, f"left {finding.finding_id} {self.rename} {path}:2: fn Type::method trait identity uncertain\n"
                        + "totals: follow 0, built 0, withdraw 0, left 1, kept 0, close 0\n")
            self.assertEqual(self.follow("--dry-run"), expected)
            self.assertEqual(self.written(ledger), before)
            self.assertEqual(self.follow(), expected)
            self.assertEqual(self.written(ledger), before)
            self.assertEqual(ledger.proposal_findings(issue)[0].state, style_ledger.Filed(issue))

    def moved_parent(self, ledger: style_ledger.Ledger) -> tuple[style_ledger.HeldFinding, Path, str]:
        """A filed rename of the field Parent::old in a.rs, then a commit that moves struct Parent to b.rs."""
        _ = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT})
        finding, = self.judge(ledger, (("alpha/src/a.rs", 2, "old: u32,"),))
        issue, = self.file(ledger)
        tip = self.commit_tip(ledger, {"alpha/src/a.rs": "pub fn other() {}\n", "alpha/src/b.rs": "use std::fmt;\n\n" + PARENT})
        return finding, issue, tip

    def test_follow_moves_a_filed_rename_to_the_one_file_that_declares_its_parent_and_follows_it_again_from_there(self) -> None:
        with self.ledger() as ledger:
            finding, issue, tip = self.moved_parent(ledger)
            code, output = self.follow()
            self.assertEqual((code, output), (0, f"follow {finding.finding_id} {self.rename} alpha/src/a.rs:2 -> alpha/src/b.rs:4: "
                                                 + "struct Parent\ntotals: follow 1, built 0, withdraw 0, left 0, kept 0, close 0\n"))
            followed, = ledger.proposal_findings(issue)
            self.assertEqual((followed.finding_id, followed.path, followed.line, followed.state, followed.follow),
                             (finding.finding_id, "alpha/src/b.rs", 4, style_ledger.Filed(issue),
                              style_ledger.FollowedDeclaration("alpha/src/a.rs", 2, tip)))
            self.assertEqual(re.findall(r"^Site: (.*)$", issue.read_text(), re.MULTILINE), ["alpha/src/b.rs:4"])
            self.assertEqual(ledger.applied_check(followed, tip), approved_renames.RenameNotApplied("alpha/src/b.rs"))
            self.assertEqual(self.held_list().splitlines(),
                             ["\t".join((finding.finding_id, self.rename, "alpha/src/b.rs:4", "filed", f"followed from alpha/src/a.rs:2 at {tip[:7]}"))])
            listed, = cast(list[dict[str, object]], json.loads(self.held_list("--json")))
            self.assertEqual((listed["followed_from"], listed["followed_at"], listed["declaration_gone_at"]), ("alpha/src/a.rs:2", tip, ""))
            # The next run reads the declaration at the follow's commit, where it is in place.
            self.assertEqual(self.follow(), (0, "totals: follow 0, built 0, withdraw 0, left 0, kept 0, close 0\n"))
            self.assertEqual(ledger.proposal_findings(issue), (followed,))
            # A later move follows again from the followed site, and the record names that last move.
            moved = self.commit_tip(ledger, {"alpha/src/b.rs": "use std::fmt;\n", "alpha/src/c.rs": PARENT})
            self.assertEqual(self.follow(), (0, f"follow {finding.finding_id} {self.rename} alpha/src/b.rs:4 -> alpha/src/c.rs:2: "
                                                + "struct Parent\ntotals: follow 1, built 0, withdraw 0, left 0, kept 0, close 0\n"))
            again, = ledger.proposal_findings(issue)
            self.assertEqual((again.path, again.line, again.follow),
                             ("alpha/src/c.rs", 2, style_ledger.FollowedDeclaration("alpha/src/b.rs", 4, moved)))
            self.assertEqual(re.findall(r"^Site: (.*)$", issue.read_text(), re.MULTILINE), ["alpha/src/c.rs:2"])

    def test_a_follow_that_stopped_before_its_refresh_refreshes_the_decision_on_a_rerun(self) -> None:
        with self.ledger() as ledger:
            finding, issue, _ = self.moved_parent(ledger)
            with (mock.patch.object(style_proposals.DecisionWriter, "refresh", side_effect=KeyboardInterrupt),
                  self.assertRaises(KeyboardInterrupt)):
                _ = self.follow()
            followed, = ledger.proposal_findings(issue)
            self.assertEqual((followed.path, re.findall(r"^Site: (.*)$", issue.read_text(), re.MULTILINE)),
                             ("alpha/src/b.rs", ["alpha/src/a.rs:2"]))
            self.assertEqual(self.follow(), (0, "totals: follow 0, built 0, withdraw 0, left 0, kept 0, close 0\n"))
            self.assertEqual(re.findall(r"^Site: (.*)$", issue.read_text(), re.MULTILINE), ["alpha/src/b.rs:4"])
            self.assertEqual(ledger.proposal_findings(issue), (followed,))
            self.assertEqual(followed.finding_id, finding.finding_id)

    def test_follow_keeps_a_deleted_files_decision_when_a_gained_struct_preserves_half_its_body(self) -> None:
        info = "pub struct CratesIoInfo {\n    pub version: String,\n    pub downloads: u64,\n}\n"
        with self.ledger() as ledger:
            _ = self.commit_tip(ledger, {"alpha/src/ci_cache.rs": info})
            findings = self.judge(ledger, (("alpha/src/ci_cache.rs", 1, "pub struct CratesIoInfo {"),
                                           ("alpha/src/ci_cache.rs", 3, "pub downloads: u64,")),
                                  kind="restructure", before="one struct", after="two structs")
            issue = self.approved_decision(ledger, *findings)
            original_rows = {row.finding_id: row for row in ledger.proposal_findings(issue)}
            tip = self.commit_tip(ledger, {"alpha/src/ci_cache.rs": None,
                                           "alpha/src/release.rs": "pub struct CratesIoRelease {\n    pub version: String,\n}\n"})
            code, output = self.follow()
            self.assertEqual(code, 1)
            header, removed_field = findings
            self.assertIn(f"follow {header.finding_id} {self.rename} alpha/src/ci_cache.rs:1 -> "
                          + "alpha/src/release.rs:1: struct CratesIoRelease\n", output)
            self.assertIn(f"left {removed_field.finding_id}", output)
            self.assertIn("child binding or scope not proved", output)
            rows = {row.finding_id: row for row in ledger.proposal_findings(issue)}
            self.assertEqual(rows[removed_field.finding_id], original_rows[removed_field.finding_id])
            self.assertEqual((rows[header.finding_id].path, rows[header.finding_id].state, rows[header.finding_id].follow),
                             ("alpha/src/release.rs", style_ledger.Filed(issue),
                              style_ledger.FollowedDeclaration("alpha/src/ci_cache.rs", 1, tip)))
            self.assertEqual(frontmatter(issue)["status"], ["open"])
            self.assertIn("totals: follow 1, built 0, withdraw 0, left 1, kept 0, close 0\n", output)

    def test_an_unfiled_finding_with_no_proved_outside_rename_is_retained_and_can_be_filed(self) -> None:
        with self.ledger() as ledger:
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT})
            finding, = self.judge(ledger, (("alpha/src/a.rs", 2, "old: u32,"),))
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": "pub fn other() {}\n"})
            before = self.written(ledger)
            code, output = self.follow()
            self.assertEqual(code, 1)
            self.assertIn(f"left {finding.finding_id} {self.rename} alpha/src/a.rs:2: outside rename not proved:", output)
            self.assertIn("mapped site alpha/src/a.rs:1 declares fn other", output)
            self.assertIn("totals: follow 0, built 0, withdraw 0, left 1, kept 0, close 0\n", output)
            self.assertEqual(self.written(ledger), before)
            retained, = ledger.held_findings(style_ledger.AllHeldFindings())
            self.assertEqual(retained.state, style_ledger.Unfiled())
            issue, = self.file(ledger)
            filed, = ledger.proposal_findings(issue)
            self.assertEqual((filed.finding_id, filed.state), (finding.finding_id, style_ledger.Filed(issue)))
            listed, = cast(list[dict[str, object]], json.loads(self.held_list("--json")))
            self.assertEqual((listed["state"], listed["proposal"], listed["declaration_gone_at"]), ("filed", str(issue), ""))

    def renamed_parent(self, ledger: style_ledger.Ledger) -> tuple[style_ledger.HeldFinding, Path]:
        """A filed rename of struct Parent to Renamed in a.rs, judged at its keyword line, and its decision."""
        _ = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT})
        finding, = self.judge(ledger, (("alpha/src/a.rs", 1, "pub struct Parent {"),), before="Parent", after="Renamed")
        issue, = self.file(ledger)
        return finding, issue

    def approve(self, issue: Path) -> None:
        self.issue_command("approve", str(issue), "--by", "user", "--showrunner", "parent", "--unit", "names", "--plan", "unit.md")

    def test_follow_builds_a_filed_rename_of_an_approved_decision_whose_new_name_is_declared(self) -> None:
        with self.ledger() as ledger:
            finding, issue = self.renamed_parent(ledger)
            self.approve(issue)
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT.replace("Parent", "Renamed")})
            self.assertEqual(self.follow(), (0, f"built {finding.finding_id} {self.rename} alpha/src/a.rs:1: struct Parent renamed "
                                                + "to Renamed in alpha/src/a.rs:1\n"
                                                + "totals: follow 0, built 1, withdraw 0, left 0, kept 0, close 0\n"))
            built, = ledger.proposal_findings(issue)
            self.assertEqual((built.finding_id, built.state), (finding.finding_id, style_ledger.Built(issue)))
            self.assertEqual(self.follow(), (0, "totals: follow 0, built 0, withdraw 0, left 0, kept 0, close 0\n"))
            self.assertEqual(ledger.proposal_findings(issue), (built,))

    def test_follow_leaves_a_renamed_finding_of_an_unanswered_decision_filed_with_no_line(self) -> None:
        with self.ledger() as ledger:
            finding, issue = self.renamed_parent(ledger)
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT.replace("Parent", "Renamed")})
            before = self.written(ledger)
            self.assertEqual(self.follow(), (0, "totals: follow 0, built 0, withdraw 0, left 0, kept 0, close 0\n"))
            self.assertEqual(self.written(ledger), before)
            self.assertEqual(ledger.proposal_findings(issue)[0].state, style_ledger.Filed(issue))
            # The first step after the approval builds it.
            self.approve(issue)
            self.assertEqual(self.follow()[1].splitlines()[-1], "totals: follow 0, built 1, withdraw 0, left 0, kept 0, close 0")
            self.assertEqual(ledger.proposal_findings(issue)[0].state, style_ledger.Built(issue))
            self.assertEqual(ledger.proposal_findings(issue)[0].finding_id, finding.finding_id)

    def test_follow_on_the_mac_builds_no_rename_whose_approval_ends_after_its_plan(self) -> None:
        with self.ledger() as ledger:
            _, issue = self.renamed_parent(ledger)
            unanswered = proposal_issue.read_proposal(issue).fields
            self.approve(issue)
            approved = proposal_issue.read_proposal(issue)
            answer = approved.fields
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT.replace("Parent", "Renamed")})
            writer = style_proposals.decision_writer(ledger, self.proposals, "parent")
            follow = ledger.follow_declarations
            asked: list[str] = []

            def natedev(_script: str, arguments: list[str]) -> subprocess.CompletedProcess[str]:
                asked.append(arguments[0])
                # Another writer can take the ledger lock while the Mac waits for natedev.
                with closing(sqlite3.connect(ledger.database, timeout=0)) as other:
                    _ = other.execute("BEGIN IMMEDIATE")
                record = live_proposals.supplied(approved) if arguments[0] == "all" else answer
                return subprocess.CompletedProcess(arguments, 0, json.dumps({staff.owner_path(issue): record}), "")

            def follow_after_the_approval_ends(ids: Iterable[str], at: str, approved: Callable[[Path], bool], *,
                                               reading: style_ledger.DeclarationReading,
                                               validate: Callable[[style_ledger.DeclarationReading], None]) -> style_ledger.DeclarationReading:
                nonlocal answer
                answer = unanswered
                return follow(ids, at, approved, reading=reading, validate=validate)

            with (redirect_stdout(io.StringIO()), mock.patch.object(staff, "is_owner", return_value=False),
                  mock.patch.object(staff, "owner_read", new=natedev),
                  mock.patch.object(ledger, "follow_declarations", side_effect=follow_after_the_approval_ends) as writes):
                _ = style_proposals.run_follow(writer, style_proposals.unfiled_and_filed(ledger), dry_run=False)
            writes.assert_called_once()
            self.assertEqual(ledger.proposal_findings(issue)[0].state, style_ledger.Filed(issue))
            # The retry asks for fresh approvals. The withdrawal plan reads all proposals.
            self.assertEqual(asked, ["records", "records", "records", "all"])

    def test_follow_refuses_and_builds_nothing_when_a_sync_renames_the_item_after_its_reading(self) -> None:
        with self.ledger() as ledger:
            finding, issue = self.renamed_parent(ledger)
            self.approve(issue)
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT.replace("Parent", "Renamed")})
            reading = style_ledger.Ledger.declaration_reading
            moved = ""

            def reading_then_a_sync(self_: style_ledger.Ledger, finding_ids: Iterable[str],
                                    approved: Callable[[Path], bool]) -> style_ledger.DeclarationReading:
                nonlocal moved
                result = reading(self_, finding_ids, approved)
                # The plan builds the approved rename. The sync renames the item again before the write.
                moved = self.commit_tip(self_, {"alpha/src/a.rs": PARENT.replace("Parent", "RenamedAgain")})
                return result

            before = self.written(ledger)
            with (mock.patch.object(style_ledger.Ledger, "declaration_reading", reading_then_a_sync),
                  redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
                code = style_proposals.main(["follow", "--repo", str(self.repo), "--proposals", str(self.proposals)])
            self.assertEqual(code, 1)
            self.assertIn("synced tip moved", errors.getvalue())
            self.assertNotEqual(moved, "")
            self.assertEqual(self.written(ledger), before)
            self.assertEqual(ledger.proposal_findings(issue)[0].state, style_ledger.Filed(issue))
            self.assertEqual(ledger.proposal_findings(issue)[0].finding_id, finding.finding_id)

    def test_follow_leaves_a_filed_finding_whose_declaration_is_gone_from_its_kept_file_and_exits_one(self) -> None:
        for files, candidates in (({}, "candidates: none;"),
                                  ({"alpha/src/b.rs": "pub struct Renamed {\n    different: u64,\n}\n"},
                                   "candidates: 1 (body check failed: 1);")):
            with self.subTest(files=files):
                with mock.patch.object(style_ledger.Ledger, "follow_declarations",
                                       wraps=style_ledger.Ledger.follow_declarations) as writes:
                    finding, code, line = self.left_lines(files)
                writes.assert_not_called()
                self.assertEqual(code, 1)
                self.assertTrue(line.startswith(f"left {finding.finding_id} {self.rename} alpha/src/a.rs:2: outside rename not proved:"))
                self.assertIn(candidates, line)
                self.assertIn("mapped site alpha/src/a.rs:1 declares fn other", line)

    def test_an_unfiled_finding_follows_a_proved_outside_rename_with_no_decision(self) -> None:
        with self.ledger() as ledger:
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT})
            finding, = self.judge(ledger, (("alpha/src/a.rs", 1, "pub struct Parent {"),), before="Parent", after="Renamed")
            tip = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT.replace("Parent", "Renamed")})
            self.assertEqual(self.follow(), (0, f"follow {finding.finding_id} {self.rename} alpha/src/a.rs:1 -> alpha/src/a.rs:1: "
                                                + "struct Renamed\ntotals: follow 1, built 0, withdraw 0, left 0, kept 0, close 0\n"))
            followed, = ledger.held_findings(style_ledger.AllHeldFindings())
            self.assertEqual((followed.state, followed.follow),
                             (style_ledger.Unfiled(), style_ledger.FollowedDeclaration("alpha/src/a.rs", 1, tip)))

    def test_follow_dry_run_prints_the_same_built_and_left_lines_and_writes_nothing(self) -> None:
        gone = "pub struct Gone {\n    different: u64,\n}\n"
        with self.ledger() as ledger:
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT, "alpha/src/b.rs": gone})
            renamed, = self.judge(ledger, (("alpha/src/a.rs", 1, "pub struct Parent {"),), before="Parent", after="Renamed")
            left, = self.judge(ledger, (("alpha/src/b.rs", 2, "different: u64,"),), before="Gone::different", after="Gone::new")
            issue = self.approved_decision(ledger, renamed, left)
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT.replace("Parent", "Renamed"), "alpha/src/b.rs": "pub fn other() {}\n"})
            before = self.written(ledger)
            read = style_ledger.Ledger.declaration_reading
            observed_reads = 0

            def read_and_check(active: style_ledger.Ledger, ids: Iterable[str],
                               approved: Callable[[Path], bool]) -> style_ledger.DeclarationReading:
                nonlocal observed_reads
                result = read(active, ids, approved)
                observed_reads += 1
                for cache in ("_site_sources", "_source_tokens_by_blob", "_tips"):
                    self.assertFalse(getattr(active, cache))
                return result

            with mock.patch.object(style_ledger.Ledger, "declaration_reading", read_and_check):
                dry = self.follow("--dry-run")
                self.assertEqual(self.written(ledger), before)
                self.assertEqual(self.follow("--dry-run"), dry)
            self.assertEqual(observed_reads, 2)
            self.assertEqual(dry[0], 1)
            lines = dry[1].splitlines()
            self.assertIn(f"built {renamed.finding_id} {self.rename} alpha/src/a.rs:1: struct Parent renamed to Renamed in alpha/src/a.rs:1", lines)
            left_line, = [line for line in lines if line.startswith(f"left {left.finding_id} ")]
            self.assertIn("outside rename not proved:", left_line)
            self.assertIn("body check failed", left_line)
            self.assertIn("mapped site alpha/src/b.rs:1 declares fn other", left_line)
            self.assertIn("totals: follow 0, built 1, withdraw 0, left 1, kept 0, close 0", lines)
            self.assertEqual(len(lines), 3)
            self.assertEqual(self.follow(), dry)
            self.assertEqual({finding.finding_id: finding.state for finding in ledger.proposal_findings(issue)},
                             {renamed.finding_id: style_ledger.Built(issue), left.finding_id: style_ledger.Filed(issue)})

    def test_complete_closes_a_decision_the_declaration_step_built_with_the_synced_commit_reason(self) -> None:
        with self.ledger() as ledger:
            _, issue = self.renamed_parent(ledger)
            self.approve(issue)
            tip = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT.replace("Parent", "Renamed")})
            self.assertEqual(self.follow()[0], 0)
            self.assertEqual(frontmatter(issue)["status"], ["open"])
            with redirect_stdout(io.StringIO()) as output:
                style_proposals.complete(ledger)
            reason = f"built in synced commit {tip}"
            self.assertEqual((frontmatter(issue)["status"], frontmatter(issue)["reason"]), (["closed"], [reason]))
            self.assertEqual(output.getvalue(), f"closed {issue}: {reason}\n")

    def left_lines(self, files: dict[str, str]) -> tuple[style_ledger.HeldFinding, int, str]:
        """Files a rename of Parent's field in a.rs, commits files with a.rs emptied and runs follow.

        Returns the finding, the exit code and the first line, and checks that nothing was written.
        """
        with self.ledger() as ledger:
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT})
            finding, = self.judge(ledger, (("alpha/src/a.rs", 2, "old: u32,"),))
            _ = self.file(ledger)
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": "pub fn other() {}\n", **files})
            before = self.written(ledger)
            code, output = self.follow()
            self.assertEqual(self.written(ledger), before)
        return finding, code, output.splitlines()[0]

    def test_a_declaration_in_two_other_files_is_left_for_a_person_and_follow_exits_one(self) -> None:
        finding, code, line = self.left_lines({"alpha/src/b.rs": PARENT, "alpha/src/c.rs": PARENT})
        self.assertEqual((code, line), (1, f"left {finding.finding_id} {self.rename} alpha/src/a.rs:2: struct Parent "
                                           + "declared in alpha/src/b.rs, alpha/src/c.rs; mapped site alpha/src/a.rs:1 declares fn other; "
                                           + "outside rename not proved: old name still declared in crate"))

    def test_a_filed_finding_whose_declaration_moved_to_another_crate_is_left(self) -> None:
        finding, code, line = self.left_lines({"beta/src/b.rs": PARENT})
        self.assertEqual((code, line), (1, f"left {finding.finding_id} {self.rename} alpha/src/a.rs:2: struct Parent "
                                           + "declared in another crate: beta/src/b.rs; mapped site alpha/src/a.rs:1 declares fn other; "
                                           + "outside rename not proved: zero passing files"))

    def test_follow_withdraws_a_file_rename_after_its_file_merges_into_the_parent(self) -> None:
        path = "alpha/src/rate_limit/quotas.rs"
        parent = "alpha/src/rate_limit.rs"
        after = "Rename quotas.rs to github.rs. Update the module declaration and re-exports in rate_limit/mod.rs."
        with self.ledger() as ledger:
            _ = self.commit_tip(ledger, {path: PARENT, parent: "mod quotas;\n"})
            finding, = self.judge(ledger, ((path, 1, "pub struct Parent {"),), before="quotas.rs", after=after)
            issue = self.approved_decision(ledger, finding)
            before = self.written(ledger)
            self.assertEqual(self.follow()[0], 0)
            self.assertEqual(self.written(ledger), before)
            tip = self.commit_tip(ledger, {path: None, parent: PARENT})
            # A file in the working tree gives no evidence that the synced tip holds it.
            self.write(path, PARENT)
            code, output = self.follow()
            self.assertEqual(code, 0)
            self.assertIn(f"withdraw {finding.finding_id} {self.rename} {path}:1: {path} declaration gone at {tip[:7]}", output)
            self.assertIn("totals: follow 0, built 0, withdraw 1, left 0, kept 0, close 1", output)
            withdrawn, = ledger.proposal_findings(issue)
            self.assertEqual((withdrawn.path, withdrawn.follow, withdrawn.state),
                             (path, style_ledger.NotFollowed(), style_ledger.Withdrawn(issue, style_ledger.DeclarationGone(tip))))
            self.assertEqual(frontmatter(issue)["status"], ["closed"])

    def test_a_finding_that_an_assigned_build_ticket_holds_is_kept(self) -> None:
        with self.ledger() as ledger:
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT})
            finding, = self.judge(ledger, (("alpha/src/a.rs", 2, "old: u32,"),))
            issue = self.approved_decision(ledger, finding)
            ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "alpha", [finding.path], [self.rename],
                              proposal=str(issue), finding_ids=(finding.finding_id,))
            ledger.ticket_assign("1", "main")
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": "pub fn other() {}\n", "alpha/src/b.rs": PARENT})
            before = self.written(ledger)
            self.assertEqual(self.follow(), (0, f"kept {finding.finding_id} {self.rename} alpha/src/a.rs:2: open ticket 1 "
                                                + "builds it\ntotals: follow 0, built 0, withdraw 0, left 0, kept 1, close 0\n"))
            self.assertEqual(self.written(ledger), before)

    def test_a_finding_judged_at_a_commit_outside_the_synced_tip_is_not_read(self) -> None:
        with self.ledger() as ledger:
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT})
            _ = self.git("checkout", "-q", "-b", "side")
            self.write("alpha/src/a.rs", "pub fn other() {}\n")
            self.write("alpha/src/b.rs", PARENT)
            _ = self.git("add", "--all")
            _ = self.git("commit", "-qm", "Split on a side branch")
            _ = self.git("checkout", "-q", "main")
            _ = self.judge(ledger, (("alpha/src/b.rs", 2, "old: u32,"),), branch="side")
            before = self.written(ledger)
            self.assertEqual(self.follow(), (0, "totals: follow 0, built 0, withdraw 0, left 0, kept 0, close 0\n"))
            self.assertEqual(self.written(ledger), before)

    def test_follow_dry_run_prints_the_same_lines_and_writes_nothing(self) -> None:
        with self.ledger() as ledger:
            _, issue, _ = self.moved_parent(ledger)
            state = ledger.database.parent.parent
        before = {path: path.read_bytes() for path in state.rglob("*") if path.is_file()}
        issue_bytes = issue.read_bytes()
        dry = self.follow("--dry-run")
        self.assertEqual({path: path.read_bytes() for path in state.rglob("*") if path.is_file()}, before)
        self.assertEqual(issue.read_bytes(), issue_bytes)
        self.assertEqual(self.follow(), dry)
        self.assertIn("totals: follow 1,", dry[1])
        self.assertNotEqual(issue.read_bytes(), issue_bytes)

    def test_follow_skips_a_decision_with_no_generated_body_and_follows_the_others(self) -> None:
        with self.ledger() as ledger:
            other = PARENT.replace("Parent", "Other")
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": PARENT, "beta/src/a.rs": other})
            alpha, beta = self.judge(ledger, (("alpha/src/a.rs", 2, "old: u32,"), ("beta/src/a.rs", 2, "old: u32,")))
            issues = {ledger.proposal_findings(issue)[0].finding_id: issue for issue in self.file(ledger)}
            broken = issues[alpha.finding_id]
            _ = broken.write_text(broken.read_text().replace(proposal_issue.GENERATED_START, ""))
            _ = self.commit_tip(ledger, {"alpha/src/a.rs": "pub fn other() {}\n", "alpha/src/b.rs": PARENT,
                                     "beta/src/a.rs": "pub fn other() {}\n", "beta/src/b.rs": other})
            broken_bytes, broken_findings = broken.read_bytes(), ledger.proposal_findings(broken)
            code, output = self.follow()
            self.assertEqual(code, 1)
            self.assertEqual(output.splitlines(), [
                f"skipped {broken}: missing generated decision body",
                f"follow {beta.finding_id} {self.rename} beta/src/a.rs:2 -> beta/src/b.rs:2: struct Other",
                "totals: follow 1, built 0, withdraw 0, left 0, kept 0, close 0"])
            self.assertEqual(ledger.proposal_findings(broken), broken_findings)
            self.assertEqual(broken.read_bytes(), broken_bytes)
            self.assertEqual(ledger.proposal_findings(issues[beta.finding_id])[0].path, "beta/src/b.rs")


if __name__ == "__main__":
    _ = unittest.main()
