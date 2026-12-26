"""Large decision batches retain every finding and release dropped slices."""

from __future__ import annotations

from scripts.style import approved_renames
from scripts.style.ledger_test_support import ticket_owner_id

import json
import subprocess
import unittest
from dataclasses import replace
from pathlib import Path
from typing import final
from unittest import mock


from scripts.style import style_footprint
from scripts.style import style_plan
from scripts.style import style_proposals

from scripts.lib import berth_board
from scripts.style import rules
from scripts.style import style_ledger
from scripts.production import staff
from scripts.production.issues import Issue, frontmatter

from scripts.style.style_plan_test_support import StylePlanFixture, unit_staff_id


@final
class StylePlanTests(StylePlanFixture):
    def test_refill_releases_a_dropped_slice_and_builds_each_structure_file_once(self) -> None:
        rule = self.rule("decision", "tier: C\nfamily: names\ninput_scope: file\nmode: propose\n")
        files = tuple(f"crates/alpha/src/piece_{index:02}.rs" for index in range(40))
        for path in files:
            self.write(path, "fn work() {}\n")
        self.tip = self.commit()
        _ = self.git("merge", "--ff-only", "main", cwd=self.unit)
        _ = self.git("merge", "--ff-only", "main", cwd=self.style)
        self.sync()
        folder = self.root / "issues"
        folder.mkdir()
        issue = folder / "decision.md"
        ledger = self.ledger()
        blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == rule)
        for path in files:
            finding = ledger.hold(rule, path, 1, "split", "restructure", "before", "after", blob, "outside")
            ledger.file_held(finding.finding_id, issue)
        _ = issue.write_text(f"---\nstatus: open\ntags: [proposal, style]\nunit: {unit_staff_id('names')}\nplan: approved\nstyle_rule: {rule}\nstyle_crate: crates/alpha\nstyle_rule_blob: {blob}\n---\n")
        self.proposals_field(folder)
        first_slice = files[:6]
        with (mock.patch.object(berth_board, "read_board", return_value=self.board(*first_slice)),
              mock.patch.object(style_proposals, "proposal_command")):
            code, _, errors = self.run_next()
        self.assertEqual(code, 0, errors)
        first_ticket = ledger.ticket_open(ticket_owner_id("names"))[0]
        self.assertLessEqual(len(first_ticket["files"]), 6)
        self.assertFalse(set(first_ticket["files"]) & set(first_slice))
        ledger.ticket_drop(first_ticket["id"])
        self.assertTrue(all(isinstance(finding.build_ticket, style_ledger.NoBuildTicket)
                            for finding in ledger.proposal_findings(issue)))
        built: set[str] = set()
        with mock.patch.object(style_proposals, "proposal_command"):
            for _ in range(len(files)):
                code, _, errors = self.run_next()
                self.assertEqual(code, 0, errors)
                ticket = ledger.ticket_open(ticket_owner_id("names"))[0]
                self.assertEqual(ticket["kind"], "proposal")
                self.assertLessEqual(len(ticket["files"]), 6)
                self.assertFalse(built & set(ticket["files"]))
                built.update(ticket["files"])
                ledger.ticket_checkpoint(ticket["id"], self.tip)
                not_built = ledger.ticket_merge(ticket["id"])
                self.assertEqual(not_built, tuple(style_ledger.FindingNotBuilt(identity, approved_renames.NoAppliedCheck("restructure"))
                                                  for identity in sorted(ticket["finding_ids"])))
                for identity in ticket["finding_ids"]:
                    ledger.mark_built(identity)
                if len(built) == 40:
                    break
        self.assertEqual(built, set(files))
        self.assertTrue(all(isinstance(finding.state, style_ledger.Built) for finding in ledger.proposal_findings(issue)))

    def test_proposal_phase_checks_cells_without_preparing_all_blob_facts(self) -> None:
        rule = self.rule("proposal-phase", "tier: C\nfamily: names\ninput_scope: file\n")
        self.sync()
        issue = self.approved_decision(rule, self.sources[:1], "restructure")
        with self.ledger() as ledger:
            finding, = ledger.proposal_findings(issue)
            ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha",
                              [finding.path], [rule], proposal=str(issue), finding_ids=(finding.finding_id,))
            ledger.ticket_assign("1", "main")
        read_tip = style_ledger._tip  # pyright: ignore[reportPrivateUsage]

        with (self.ledger() as ledger,
              mock.patch.object(style_ledger, "_tip", wraps=read_tip),
              mock.patch.object(ledger, "prepare_blob_facts", side_effect=AssertionError("cells need the tree only"))):
            self.assertEqual(ledger.proposal_cells("1"), (style_ledger.ProposalCell(rule, finding.path),))

    def test_structure_phase_reads_its_findings_and_keeps_waived_manifest_sites(self) -> None:
        manifest = self.rule("manifest-structure", "tier: D\nfamily: modules\ninput_scope: manifest\n")
        file_rule = self.rule("file-structure", "tier: D\nfamily: modules\ninput_scope: file\n")
        plan = self.modules_unit()
        self.sync()
        blobs = {definition.rule_id: definition.blob for definition in rules.load_rules(self.repo)}
        with self.ledger() as ledger:
            held = ledger.hold(file_rule, self.sources[0], 1, "Hold the file site", "restructure",
                               "before", "after", blobs[file_rule], "outside")
            waived = ledger.hold(manifest, self.sources[1], 1, "Waive the crate site", "restructure",
                                 "before", "after", blobs[manifest], "outside")
            excluded = ledger.hold(manifest, self.sources[2], 1, "Waive another crate site", "restructure",
                                   "before", "after", blobs[manifest], "outside")
            for finding in (waived, excluded):
                ledger.waive_held(finding.finding_id, style_ledger.WaiveByPerson("user"))
            ledger.ticket_add("1", ticket_owner_id("modules"), "structure", "modules", "crates/alpha",
                              [self.sources[0]], [file_rule, manifest],
                              cells=((file_rule, self.sources[0]), (manifest, "crates/alpha")))
            ledger.ticket_assign("1", "main")
            with mock.patch.object(ledger, "held_findings", side_effect=AssertionError("Read only phase findings")):
                style_plan.write_phase(ledger, ledger.ticket_get("1"), plan, plan.read_text())
        text = plan.read_text()
        held_section, marker, waived_section = text.partition("Waived by the user:")
        self.assertEqual(marker, "Waived by the user:")
        self.assertIn(held.finding_id, held_section)
        self.assertIn(waived.finding_id, waived_section)
        self.assertNotIn(excluded.finding_id, text)

    def test_capped_ticket_excludes_a_later_decision_without_selected_findings(self) -> None:
        rule = self.rule("types")
        files = tuple(f"crates/alpha/src/piece_{index:02}.rs" for index in range(26))
        self.commit_files({path: "fn work() {}\n" for path in files})
        first = self.approved_decision(rule, files[:25], "type", name="a-first")
        second = self.approved_decision(rule, files[25:], "type", name="b-second")
        _ = self.refill_decisions()
        with self.ledger() as ledger:
            ticket, = ledger.ticket_open(ticket_owner_id("names"))
            self.assertEqual(ticket["files"], list(files[:25]))
            self.assertEqual(ticket["proposal"], str(first))
            self.assertEqual(ledger.ticket_proposals(ticket["id"]), (first,))
            self.assertTrue(all(isinstance(finding.build_ticket, style_ledger.NoBuildTicket)
                                for finding in ledger.proposal_findings(second)))

    def test_capped_ticket_chooses_a_primary_that_contributes_selected_findings(self) -> None:
        rule = self.rule("types")
        files = tuple(f"crates/alpha/src/piece_{index:02}.rs" for index in range(26))
        self.commit_files({path: "fn work() {}\n" for path in files})
        first = self.approved_decision(rule, files[25:], "type", name="a-first")
        second = self.approved_decision(rule, files[:25], "type", name="b-second")
        _ = self.refill_decisions()
        with self.ledger() as ledger:
            ticket, = ledger.ticket_open(ticket_owner_id("names"))
            self.assertEqual(ticket["files"], list(files[:25]))
            self.assertEqual(ticket["proposal"], str(second))
            self.assertEqual(ledger.ticket_proposals(ticket["id"]), (second,))
            self.assertTrue(all(isinstance(finding.build_ticket, style_ledger.NoBuildTicket)
                                for finding in ledger.proposal_findings(first)))

    def test_each_verification_invocation_runs_each_stage_even_when_inputs_change(self) -> None:
        ticket_id = self.verification_ticket()
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0))
        with mock.patch.object(style_plan, "run_verification_step", runner):
            for profile in ("default", "default", "changed-policy"):
                with mock.patch.dict("os.environ", {"NEXTEST_PROFILE": profile, "CONF_DIR": str(Path(profile).parent)}):
                    self.assertEqual(style_plan.verify_ticket(self.unit, ticket_id), 0)
            self.assertEqual(runner.call_args_list, [mock.call(self.unit, stage, "alpha")
                             for _ in range(3) for stage in ("check", "lint", "test")])

    def test_combined_ticket_closes_each_decision_with_the_same_build_credit(self) -> None:
        issues, ticket_id = self.combined_decision_ticket()
        with self.ledger() as ledger:
            ticket, = ledger.ticket_open(ticket_owner_id("names"))
            ledger.ticket_checkpoint(ticket_id, self.tip)
            _ = ledger.ticket_merge(ticket_id)
            for identity in ticket["finding_ids"]:
                ledger.mark_built(identity)
            with mock.patch.object(style_proposals, "proposal_command") as command:
                for issue in issues:
                    with self.subTest(decision=issue.name):
                        self.assertTrue(style_proposals.close_finished_decision(ledger, issue))
                        command.assert_any_call("close", str(issue), "--reason", f"built in {ticket_id}")

    def test_refill_reads_ticket_ids_and_files_by_state(self) -> None:
        _, ticket_id = self.combined_decision_ticket()
        owner = ticket_owner_id("names")
        with self.ledger() as ledger:
            files = frozenset(ledger.ticket_get(ticket_id)["files"])
            self.assertTrue(files)
            self.assertEqual(ledger.assigned_ticket_ids(owner), (ticket_id,))
            self.assertEqual(ledger.open_ticket_files(owner), files)
            ledger.ticket_checkpoint(ticket_id, self.tip)
            self.assertEqual(ledger.assigned_ticket_ids(owner), ())
            self.assertEqual(ledger.open_ticket_files(owner), files)
            _ = ledger.ticket_merge(ticket_id)
            self.assertEqual(ledger.open_ticket_files(owner), frozenset())

    def test_combined_ticket_holds_each_decision_during_migration(self) -> None:
        issues, ticket_id = self.combined_decision_ticket()
        with self.ledger() as ledger:
            plan = style_proposals.plan_moves(ledger, issues[0].parent,
                                             [Issue(issue, frontmatter(issue)) for issue in issues],
                                             style_proposals.ResumeMigration())
            self.assertEqual(plan.refusals, tuple(f"{issue}: live build ticket {ticket_id} (assigned)" for issue in issues))
            self.assertEqual(plan.sources, ())

    def test_combined_ticket_guards_each_decision_from_reopening(self) -> None:
        issues, ticket_id = self.combined_decision_ticket()
        with self.ledger() as ledger:
            for issue in issues:
                with self.subTest(decision=issue.name), self.assertRaisesRegex(
                        style_ledger.LedgerError, f"open ticket {ticket_id} builds it"):
                    _ = style_proposals.file_unapplied_again(ledger, issue, "parent", style_proposals.CHECK_ONLY,
                                                            dry_run=True)

    def test_mechanical_decision_fills_the_read_cap_instead_of_balancing_structure_slices(self) -> None:
        rule = self.rule("prefer-type-named-fields-and-bindings")
        files = tuple(f"crates/alpha/src/piece_{index:02}.rs" for index in range(30))
        self.commit_files({path: "fn work() { let old = 1; consume(old); }\n" for path in files})
        issue = self.approved_decision(rule, files, "rename")
        _ = self.refill_decisions()
        with self.ledger() as ledger:
            ticket, = ledger.ticket_open(ticket_owner_id("names"))
            self.assertEqual(ticket["files"], list(files[:25]))
            self.assertEqual(len(ticket["finding_ids"]), 25)
            self.assertEqual(sum(isinstance(f.build_ticket, style_ledger.NoBuildTicket)
                                 for f in ledger.proposal_findings(issue)), 5)

    def test_refill_combines_approved_rules_on_selected_files_and_rechecks_each_approval(self) -> None:
        primary = self.rule("a-first")
        secondary = self.rule("b-second")
        self.sync()
        first = self.approved_decision(primary, self.sources[:2], "type", name="a-first")
        second = self.approved_decision(secondary, (self.sources[0], self.sources[2]), "type", name="b-second")
        _ = self.refill_decisions()
        with self.ledger() as ledger:
            ticket, = ledger.ticket_open(ticket_owner_id("names"))
            self.assertEqual(ticket["files"], list(self.sources[:2]))
            self.assertEqual(ticket["rules"], [primary, secondary])
            self.assertEqual(set(ticket["finding_ids"]), {f.finding_id for issue in (first, second)
                              for f in ledger.proposal_findings(issue) if f.path in self.sources[:2]})
            origin = ledger.ticket_origin(ticket["id"])
            assert isinstance(origin, style_ledger.ApprovedProposal)
            self.assertEqual(len(style_plan.approved_ticket(ledger, ticket["id"], origin).findings), 3)
            decisions = {staff.owner_path(path): frontmatter(path) for path in (first, second)}
            requests: list[set[str]] = []

            def natedev(_script: str, arguments: list[str]) -> subprocess.CompletedProcess[str]:
                requests.append(set(arguments[1:]))
                fields = {path: decisions[path] for path in arguments[1:]}
                return subprocess.CompletedProcess(arguments, 0, json.dumps(fields), "")

            _ = second.write_text(second.read_text().replace("plan: approved", "style_answer: declined\nstyle_answer_words: rejected"))
            with self.assertRaisesRegex(style_ledger.LedgerError, "approval"):
                _ = style_plan.approved_ticket(ledger, ticket["id"], origin)
            # The local file says declined. The owner still approves both decisions.
            with (mock.patch.object(staff, "is_owner", return_value=False),
                  mock.patch.object(staff, "owner_read", new=natedev)):
                approved = style_plan.approved_ticket(ledger, ticket["id"], origin)
                self.assertEqual(tuple(item.finding_id for item in approved.findings), origin.finding_ids)
                self.assertEqual(requests, [set(decisions)])

    def test_mechanical_restructure_uses_the_read_cap_and_respects_busy_and_declined_sites(self) -> None:
        rule = self.rule("module-structure")
        files = tuple(f"crates/alpha/src/piece_{index:02}.rs" for index in range(10))
        self.commit_files({path: "fn work() {}\n" for path in files})
        issue = self.approved_decision(rule, files, "restructure")
        with self.ledger() as ledger:
            declined = next(f for f in ledger.proposal_findings(issue) if f.path == files[0])
            _ = ledger.decline_findings((declined.finding_id,), "declined", style_ledger.WaiveByLedger())
        with mock.patch.object(berth_board, "read_board", return_value=self.board(files[1])):
            _ = self.refill_decisions()
        with self.ledger() as ledger:
            ticket, = ledger.ticket_open(ticket_owner_id("names"))
            self.assertEqual(ticket["files"], list(files[2:]))
            self.assertEqual(len(ticket["finding_ids"]), 8)
            self.assertNotIn(declined.finding_id, ticket["finding_ids"])

    def test_rename_only_ticket_has_one_writer_and_no_tester(self) -> None:
        rule = self.rule("prefer-type-named-fields-and-bindings")
        self.sync()
        _ = self.approved_decision(rule, self.sources[:2], "rename")
        _ = self.refill_decisions()
        workers = self.plan.read_text().split("**Workers:**\n", 1)[1].split("\n\n", 1)[0]
        self.assertEqual(workers, "1 writer; no tester.")

    def test_cfg_test_only_ticket_has_one_writer_but_production_or_escaping_edits_need_a_tester(self) -> None:
        path = self.sources[0]
        self.commit_files({path: "pub fn production() {} // production comment\n#[cfg(test)]\nmod tests {\n    fn check() { consume(42); }\n}\n"})
        rule = self.rule("values")
        issue = self.approved_decision(rule, (), "restructure")
        with self.ledger() as ledger:
            blob = next(r.blob for r in rules.load_rules(self.repo) if r.rule_id == rule)
            finding = ledger.hold(rule, path, 4, "    fn check() { consume(42); }", "restructure", "42", "43", blob, "outside")
            ledger.file_held(finding.finding_id, issue)
        _ = self.refill_decisions()
        self.assertIn("**Workers:**\n1 writer; no tester.\n", self.plan.read_text())
        with self.ledger() as ledger:
            ticket, = ledger.ticket_open(ticket_owner_id("names"))
            for changed in (replace(finding, line=1, before="production", after="changed"),
                            replace(finding, line=1, before="production comment", after="changed comment"),
                            replace(finding, after="42); } } pub fn escaped() {} #[cfg(test)] mod more { fn check() { consume(43")):
                with self.subTest(change=changed.after):
                    self.assertEqual(style_plan.ticket_review_scope(self.repo, ticket, (changed,)),
                                     style_plan.ReviewScope.PRODUCTION)

    def test_verification_runs_each_package_the_changes_touch(self) -> None:
        ticket_id = self.verification_ticket()
        _ = (self.unit / self.sources[2]).write_text("pub fn another_crate() {}\n")
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0))
        with mock.patch.object(style_plan, "run_verification_step", runner):
            self.assertEqual(style_plan.verify_ticket(self.unit, ticket_id), 0)
        self.assertEqual(runner.call_args_list, [mock.call(self.unit, stage, package)
                                               for stage in ("check", "lint", "test") for package in ("alpha", "beta")])

    def test_verification_of_a_root_cargo_change_runs_the_workspace(self) -> None:
        ticket_id = self.verification_ticket()
        _ = (self.unit / self.sources[2]).write_text("pub fn another_crate() {}\n")
        _ = (self.unit / "Cargo.lock").write_text("version = 4\n")
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0))
        with mock.patch.object(style_plan, "run_verification_step", runner):
            self.assertEqual(style_plan.verify_ticket(self.unit, ticket_id), 0)
        self.assertEqual(runner.call_args_list, [mock.call(self.unit, stage, "") for stage in ("check", "lint", "test")])

    def test_verification_after_fast_forward_counts_only_the_tickets_own_paths(self) -> None:
        ticket_id = self.verification_ticket()
        own, imported = self.sources[0], self.sources[2]
        _ = (self.style / imported).write_text("pub fn another_units_merged_work() {}\n")
        _ = self.git("commit", "-qam", "Another unit's merged crate", cwd=self.style)
        _ = self.git("merge", "--ff-only", "style/main", cwd=self.unit)
        _ = (self.unit / own).write_text("pub fn own_committed_work() {}\n")
        _ = self.git("commit", "-qam", "Ticket's own work", cwd=self.unit)
        # The same query must also include pending work in the verification snapshot.
        pending = self.sources[1]
        _ = (self.unit / pending).write_text("pub fn own_pending_work() {}\n")
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0))
        with mock.patch.object(style_plan, "run_verification_step", runner):
            self.assertEqual(style_plan.verify_ticket(self.unit, ticket_id), 0)
        self.assertEqual(runner.call_args_list, [mock.call(self.unit, stage, "alpha")
                                               for stage in ("check", "lint", "test")])
        with self.ledger() as ledger:
            ticket, = ledger.ticket_open(ticket_owner_id("names"))
            snapshot = style_footprint.worktree_commit(self.unit)
            self.assertEqual(ledger.ticket_changed_paths(ticket, snapshot), frozenset((own, pending)))

    def test_verification_stops_on_a_failed_stage_or_a_changed_tree(self) -> None:
        ticket_id = self.verification_ticket()
        with mock.patch.object(style_plan, "run_verification_step",
                               side_effect=[subprocess.CompletedProcess([], 0), subprocess.CompletedProcess([], 1)]) as runner:
            self.assertEqual(style_plan.verify_ticket(self.unit, ticket_id), 1)
            self.assertEqual(runner.call_args_list, [mock.call(self.unit, stage, "alpha") for stage in ("check", "lint")])

        def edit_during_check(_repo: Path, _stage: str, _package: str) -> subprocess.CompletedProcess[bytes]:
            _ = (self.unit / self.sources[0]).write_text("pub fn changed_during_check() {}\n")
            return subprocess.CompletedProcess([], 0)

        with mock.patch.object(style_plan, "run_verification_step", side_effect=edit_during_check) as runner:
            with self.assertRaisesRegex(style_ledger.LedgerError, "changed during check"):
                _ = style_plan.verify_ticket(self.unit, ticket_id)
            runner.assert_called_once_with(self.unit, "check", "alpha")

if __name__ == "__main__":
    _ = unittest.main()
