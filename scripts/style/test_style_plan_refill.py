"""Unmerged product changes hold only the affected selected work."""

from __future__ import annotations

from scripts.style.ledger_test_support import run_import_check, ticket_owner_id

import io
import os
import shutil
import sqlite3
import subprocess
import traceback
import unittest
from contextlib import closing, redirect_stdout
from datetime import date
from pathlib import Path
from typing import cast, final
from unittest import mock


from scripts.direct import phase_reservation
from scripts.style import style_plan, style_config
from scripts.style import style_proposals

from scripts.lib import berth_board
from scripts.style import rules
from scripts.style.unit_plans import AllCrates
from scripts.style import style_ledger

from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import list_records, proposal_issue, staff
from scripts.production.staff_test_support import fixture_member

from scripts.style.moved_proposals_test_support import move_to_list, write_old_decision
from scripts.style.style_plan_test_support import StylePlanFixture, require_installed_selector


@final
class StylePlanTests(StylePlanFixture):
    def test_plan_actions_load_modules_before_work(self) -> None:
        rule = self.rule("read")
        self.sync()
        refill = ("next-phase", "--unit", "names", "--plan", str(self.plan))
        # The planner refuses Python selection before it opens the ledger.
        with self.subTest(selection="python"), mock.patch.dict(os.environ, {"STYLE_TEST_SELECTION_SOURCE": "python"}):
            refused = run_import_check(self.repo, *refill)
            self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
            self.assertIn("selection=python is no longer supported", refused.stderr)

        require_installed_selector()
        for source in ("python", "rust"):
            with self.subTest(selection="rust", writer=source):
                if source == "rust" and not os.environ.get("STYLE_READER_BINARY"):
                    self.skipTest("The Rust writer needs STYLE_READER_BINARY")
                with mock.patch.dict(os.environ, {"STYLE_TEST_SELECTION_SOURCE": "rust",
                                                  "STYLE_TEST_READER_SOURCE": source, "STYLE_TEST_TICKET_SOURCE": source}):
                    run = run_import_check(self.repo, *refill)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                ledger = self.ledger()
                ticket, = ledger.ticket_open(ticket_owner_id("names"))
                self.assertEqual(ticket["state"], "assigned")
                self.assertIn(f"phase written: {ticket['id']}", run.stdout)
                if source == "python":
                    for path in ticket["files"]:
                        self.record(rule, path, self.tip, ticket["id"])
                    with self.subTest(action="gate"):
                        gate = run_import_check(self.unit, "gate", "--ticket", ticket["id"])
                        self.assertEqual(gate.returncode, 0, gate.stdout + gate.stderr)
                        self.assertEqual(gate.stdout, "mechanical\n")
                    ledger.ticket_drop(ticket["id"])

    def test_plan_actions_load_the_modules_of_the_moved_route_before_work(self) -> None:
        require_installed_selector()
        rule = self.rule("read")
        self.sync()
        owner = proposal_issue.staff_reference("sample-style", "showrunner").id
        keeper = fixture_member("producer", name="morty").id
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "console.conf", f"page.list.owner={keeper}\n")
        decision = self.root / "rust/hanadocs/issues/names.md"
        blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == rule)
        write_old_decision(decision, owner, f"style_rule: {rule}", f"style_rule_blob: {blob}", "style_crate: alpha")
        with style_ledger.open_ledger(self.repo) as ledger:
            finding = ledger.hold(rule, self.sources[0], 1, "held defect", "restructure", "before", "after", blob, "outside")
            ledger.file_held(finding.finding_id, decision)
        item, = move_to_list((decision,), owner, keeper)
        _ = proposal_issue.approve(decision, {"unit": "names"}, "user", owner, date(2026, 11, 17))
        with style_ledger.open_ledger(self.repo) as ledger:
            ledger.waive_held(finding.finding_id, style_ledger.WaiveByPerson("nate"))
        with mock.patch.dict(os.environ, {"STYLE_TEST_SELECTION_SOURCE": "rust", "STYLE_TEST_READER_SOURCE": "python",
                                          "STYLE_TEST_TICKET_SOURCE": "python"}):
            with self.subTest(action="next-phase"):
                run = run_import_check(self.repo, "next-phase", "--unit", "names", "--plan", str(self.plan))
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIs(list_records.load(keeper, item.stem).state, list_records.ItemState.CLOSED)
            ledger = self.ledger()
            ticket, = ledger.ticket_open(ticket_owner_id("names"))
            for path in ticket["files"]:
                self.record(rule, path, self.tip, ticket["id"])
            finding = ledger.hold(rule, self.sources[1], 1, "held defect", "restructure", "before", "after", blob, "outside")
            ledger.file_held(finding.finding_id, decision)
            with self.subTest(action="gate"):
                gate = run_import_check(self.unit, "gate", "--ticket", ticket["id"])
                self.assertEqual(gate.returncode, 0, gate.stdout + gate.stderr)

    def test_ticket_worker_starts_with_enrollment_and_phase_files(self) -> None:
        run = self.root / "run"
        phase = phase_reservation.phase_directory(run, "7")
        _ = self.plan.write_text("## Phases\n\n### Phase 7 — 7 · status: todo\nEdit the assigned source.\n")
        authorized = tuple(self.sources[:2])

        def command(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if args[0] == "bash":
                self.assertEqual(phase_reservation.read_state(phase).get("kind"),
                                 phase_reservation.AWAITING_FIRST_TOUCH)
                self.assertEqual((phase / phase_reservation.FILES_FILE).read_text().splitlines(), list(authorized))
                self.assertEqual(Path(args[args.index("--paths") + 1]).read_text().splitlines(), list(authorized))
            return subprocess.CompletedProcess(args, 0, f"{phase}\n" if "work-folder" in args else "", "")

        with (mock.patch.object(subprocess, "run", side_effect=command) as run_command,
              mock.patch.object(shutil, "which", return_value="/fixture/bin/cargo-berth"),
              mock.patch.object(berth_board, "read_board", return_value=self.board()),
              mock.patch("scripts.whoami.quota_state.no_worker_mode", return_value=False)):
            style_plan.restore_ticket_worker(run, self.unit, self.plan, "7", authorized)
        self.assertEqual(run_command.call_args.args[0][:2], ["bash", str(style_plan.SCRIPTS / "direct/assign.sh")])

    def test_ticket_phase_requires_berth_if_the_main_worktree_configures_it(self) -> None:
        with mock.patch.object(shutil, "which", return_value=None):
            self.assertEqual(style_plan.ticket_phase_board(self.unit, "7"), "unconfigured")
            self.write(".claude/config/berth.toml", 'trunk = "main"\n')
            with self.assertRaisesRegex(style_ledger.LedgerError, "cargo-berth is required"):
                _ = style_plan.ticket_phase_board(self.unit, "7")

    def test_rule_change_replaces_a_held_file_ticket_before_resume(self) -> None:
        read = self.rule("read")
        self.sync()
        _ = self.held_proposal(read, self.sources[0])
        ledger = self.ledger()
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [self.sources[0]], [read])
        ledger.ticket_assign("1", "demo-style-names")
        rule_file = self.rule_dir / "read.md"
        _ = rule_file.write_text(rule_file.read_text() + "Changed body.\n")
        # No source edit: the old open-proposal shortcut must not hide this cell.
        for path in self.sources[1:]:
            self.record(read, path, self.tip)
        result, output, errors = self.run_next()
        self.assertEqual(result, 0, output + errors)
        self.assertNotIn("resumed 1", output)
        with closing(sqlite3.connect(ledger.database)) as connection:
            self.assertEqual(connection.execute("SELECT state FROM tickets WHERE id='1'").fetchone(), ("dropped",))
        self.assertIsInstance(ledger.held_findings(style_ledger.AllHeldFindings())[0].state, style_ledger.Withdrawn)
        self.assertEqual(ledger.ticket_open(ticket_owner_id("names"))[0]["files"], [self.sources[0]])

    def test_planner_reuses_its_catalog_snapshot_and_refreshes_after_writes(self) -> None:
        _ = self.rule("read")
        self.sync()
        with self.ledger() as ledger, ledger.finding_reads():
            context = style_plan.RefillContext(ledger)
            definitions = {rule.rule_id: rule for rule in rules.load_rules(self.repo)}
            cells = tuple(ledger.cells())
            # The coverage read commits its cells when it ends; the selection does not hold them.
            self.assertEqual(ledger._refill_write_batches[-1].operations, [])  # pyright: ignore[reportPrivateUsage]
            with closing(sqlite3.connect(ledger.database)) as connection:
                self.assertGreater(cast(tuple[int], connection.execute("SELECT COUNT(*) FROM refill_cells").fetchone())[0], 0)
            busy = style_plan.BusyFiles(self.board(), frozenset())
            scopes: dict[rules.Family, AllCrates] = {"names": AllCrates()}
            base = self.base()
            with (mock.patch.object(ledger, "_held_rows", wraps=ledger._held_rows) as rows,  # pyright: ignore[reportPrivateUsage]
                  mock.patch.object(style_plan, "source_line_counts", wraps=style_plan.source_line_counts) as lengths):
                first = style_plan.ranked_candidates(
                    self.repo, ledger, busy, ("names",), AllCrates(), scopes, base, frozenset(),
                    definitions, cells, context=context)
                self.assertTrue(first)
                self.assertEqual(rows.call_count, 1)
                reads = lengths.call_count
                self.assertGreater(reads, 0)
                second = style_plan.ranked_candidates(
                    self.repo, ledger, busy, ("names",), AllCrates(), scopes, base, frozenset(),
                    definitions, cells, context=context)
                self.assertEqual(second, first)
                self.assertEqual((rows.call_count, lengths.call_count), (1, reads))
                definition = next(iter(definitions.values()))
                finding = ledger.hold(definition.rule_id, self.sources[0], 1, "pub fn alpha() {}", "rename",
                                      "alpha", "better_alpha", definition.blob, "outside")
                before = sum(not call.args for call in rows.call_args_list)
                _ = style_plan.ranked_candidates(
                    self.repo, ledger, busy, ("names",), AllCrates(), scopes, base, frozenset(),
                    definitions, cells, context=context)
                self.assertEqual(sum(not call.args for call in rows.call_args_list), before + 1)
                self.assertGreater(lengths.call_count, reads)
                self.assertIn(finding, context.held[(definition.rule_id, self.sources[0])])
                # An external commit also starts a new observation.
                with closing(sqlite3.connect(ledger.database)) as connection, connection:
                    _ = connection.execute("UPDATE held_findings SET state='waived' WHERE finding_id=?",
                                           (finding.finding_id,))
                before = sum(not call.args for call in rows.call_args_list)
                _ = style_plan.ranked_candidates(
                    self.repo, ledger, busy, ("names",), AllCrates(), scopes, base, frozenset(),
                    definitions, cells, context=context)
                self.assertEqual(sum(not call.args for call in rows.call_args_list), before + 1)
                self.assertNotIn((definition.rule_id, self.sources[0]), context.held)
            counts = ledger.line_counts(self.tip, self.sources)
            with mock.patch.object(subprocess, "run", side_effect=AssertionError("unexpected Git process")):
                self.assertEqual(ledger.line_counts(self.tip, self.sources), counts)
            with closing(sqlite3.connect(ledger.database)) as connection:
                self.assertGreater(cast(tuple[int], connection.execute("SELECT COUNT(*) FROM refill_objects").fetchone())[0], 0)
        load = rules.load_rules

        def shared_catalog(repo: Path | None) -> tuple[rules.Rule, ...]:
            self.assertNotIn("_refill_cells", [frame.name for frame in traceback.extract_stack()])
            return load(repo)

        with mock.patch.object(rules, "load_rules", side_effect=shared_catalog):
            result, output, errors = self.run_next()
        self.assertEqual(result, 0, output + errors)

    def test_repair_first_does_not_read_the_board_or_change_the_plan(self) -> None:
        text = self.plan.read_text() + "\n### Phase 3 — repair round 1 · status: todo\nFix a review finding.\n"
        _ = self.plan.write_text(text)
        with mock.patch.object(berth_board, "read_board", side_effect=AssertionError("board read")):
            self.assertEqual(self.run_next(), (0, "repair first\n", ""))
            binary = os.environ.get("STYLE_READER_BINARY")
            if binary and any(Path(binary).resolve().parent.glob("libcargo_style_ticket.*")):
                with (mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST),
                      mock.patch.object(style_config, "reader_protocol", return_value=1)):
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
        with closing(sqlite3.connect(self.ledger().database)) as connection, connection:
            _ = connection.execute("UPDATE sync SET tip=? WHERE id=1", ("0" * 40,))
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
            binary = os.environ.get("STYLE_READER_BINARY")
            if binary and any(Path(binary).resolve().parent.glob("libcargo_style_ticket.*")):
                with (mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST),
                      mock.patch.object(style_config, "reader_protocol", return_value=1)):
                    self.assertEqual(self.run_next(), (0, "resume 1\n", ""))
        self.assertEqual(self.plan.read_bytes(), before)
        self.assertEqual(self.ledger().ticket_open(ticket_owner_id("names"))[0], ticket)
        self.assertEqual(self.count_tickets(), 1)
        self.assertEqual(self.sync_wait_rows(), [])

if __name__ == "__main__":
    _ = unittest.main()
