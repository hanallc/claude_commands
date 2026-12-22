"""Family ranks, pilot scopes and concurrent refill ownership."""

from __future__ import annotations

from scripts.style.ledger_test_support import DEFAULT_STYLE_ASSIGNMENTS, add_saved_reservation_path, ticket_owner_id, write_style_units
from scripts.style.style_config import StyleUnitAssignment

import fcntl
import io
import os
import socket
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import IO
from typing import cast, final, override
from unittest import mock


from scripts.build_queue import admission_protocol as wire
from scripts.style import bulk_rename, fake_fmt, style_plan
from scripts.style.style_child_test_support import StyleQueueFake, unqueued_style_children
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.style import style_next_adapter
from scripts.style import unit_plans
from scripts.style import style_proposals

from scripts.lib.socket_test_support import STYLE_SOCKET_LEAF, STYLE_SOCKET_PREFIX, short_socket_directory, socket_address
from scripts.style import rules
from scripts.style import style_ledger

from scripts.style.style_plan_test_support import StylePlanFixture, unit_staff_id
from scripts.production import staff, unit_names
from scripts.production.staff_test_support import fixture_unit_location, recorded_showrunner, recorded_unit


@final
class StyleCargoAdmissionTests(unittest.TestCase):
    repo: Path = Path()
    state: Path = Path()
    queue: StyleQueueFake = StyleQueueFake()

    @override
    def setUp(self) -> None:
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="style-admission-test-")))
        self.state = self.repo / "fmt"
        fake_fmt.install(self.repo / "bin", self.state)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "PATH": str(self.repo / "bin") + os.pathsep + os.environ.get("PATH", ""),
            fake_fmt.STATE: str(self.state),
        })))
        self.queue = self.enterContext(unqueued_style_children())

    def test_plan_cargo_format_starts_at_the_shared_place(self) -> None:
        _ = (self.state / "cargo/stdout").write_text("Formatting src/lib.rs\n")
        result = style_plan.cargo_format(self.repo)
        self.assertEqual(result.visited, frozenset({self.repo / "src/lib.rs"}))
        self.assertEqual(self.queue.calls, [("cargo", self.repo)])
        place, = self.queue.places
        self.assertEqual(place.arguments, [style_plan.CARGO_FMT_CHECK])
        self.assertTrue(place.closed)

    def test_cargo_output_returns_the_queue_child_result(self) -> None:
        for name, content in (("stdout", "out"), ("stderr", "err"), ("exit", "7")):
            _ = (self.state / "cargo" / name).write_text(content)
        result = bulk_rename.cargo_output(self.repo, ("cargo", "check"))
        self.assertEqual((result.returncode, result.stdout, result.stderr), (7, "out", "err"))
        self.assertEqual(self.queue.calls, [("cargo", self.repo)])
        place, = self.queue.places
        self.assertEqual(place.arguments, [("cargo", "check")])
        self.assertTrue(place.closed)

    def test_cargo_format_reports_the_queue_refusal(self) -> None:
        key = "program_first_peak_gib.cargo"
        reason = f"{self.repo / 'lint.conf'}: {key} is missing or invalid"
        self.queue.refusals["cargo"] = reason
        errors = io.StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit) as stopped:
            _ = style_plan.cargo_format(self.repo)
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn(reason, errors.getvalue())
        self.assertEqual(self.queue.calls, [("cargo", self.repo)])
        self.assertEqual(self.queue.places, [])


@final
class StyleQueueIsolationTests(unittest.TestCase):
    def test_the_style_fixture_replaces_an_inherited_admission_socket(self) -> None:
        directory = Path(self.enterContext(short_socket_directory(STYLE_SOCKET_PREFIX)))
        with socket.socket(socket.AF_UNIX) as outside:
            inherited = socket_address(directory, STYLE_SOCKET_LEAF)
            outside.bind(str(inherited))
            outside.listen(1)
            with mock.patch.dict(os.environ, {"ADMISSION_SOCKET": str(inherited)}):
                with unqueued_style_children():
                    private = wire.admission_socket_path()
                    self.assertNotEqual(private, inherited)
                    self.assertTrue(private.parent.is_dir())
                    with socket.socket(socket.AF_UNIX) as connection, self.assertRaises(FileNotFoundError):
                        connection.connect(str(private))
                self.assertEqual(wire.admission_socket_path(), inherited)


@final
class StylePlanTests(StylePlanFixture):
    def test_concurrent_units_select_disjoint_files_after_the_first_commit(self) -> None:
        _ = self.rule("read")
        _ = self.rule("types-read", "tier: C\nfamily: types\ninput_scope: file\n")
        types_plan = self.types_unit()
        self.sync()
        names_id, types_id = ticket_owner_id("names"), ticket_owner_id("types")
        first_selects = Event()
        second_contends = Event()
        run = style_next_adapter.run_cargo_style
        flock = fcntl.flock
        saw_committed: list[bool] = []
        lock = str(self.ledger().database.parent / "refill.lock")

        def observe_lock(file: IO[str] | int, operation: int) -> None:
            if isinstance(file, int) or file.name != lock:
                flock(file, operation)
                return
            try:
                flock(file, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                second_contends.set()
                flock(file, operation)

        def select(command: str, repo: Path, database: Path, unit: str,
                   state: style_next_adapter.SelectionState) -> dict[str, object]:
            # Give both units the same read candidates before the ledger reserves one ticket.
            state = replace(state, family_pilot_scopes={family: unit_plans.AllCrates() for family in state.families})
            if unit == names_id:
                first_selects.set()
                self.assertTrue(second_contends.wait(TEST_HANG_GUARD_SECS))
            else:
                self.assertEqual(unit, types_id)
                with style_ledger.Ledger(repo, database) as ledger:
                    saw_committed.append(bool(ledger.ticket_open(names_id)))
            return run(command, repo, database, unit, state)

        with (mock.patch.object(fcntl, "flock", side_effect=observe_lock),
              mock.patch.object(style_next_adapter, "run_cargo_style", side_effect=select),
              ThreadPoolExecutor(max_workers=2) as pool):
            first = pool.submit(style_plan.next_phase, "names", self.plan, self.repo)
            self.assertTrue(first_selects.wait(TEST_HANG_GUARD_SECS))
            second = pool.submit(style_plan.next_phase, "types", types_plan, self.repo)
            self.assertIsInstance(first.result(timeout=TEST_HANG_GUARD_SECS), style_plan.PhaseWritten)
            self.assertIsInstance(second.result(timeout=TEST_HANG_GUARD_SECS), style_plan.PhaseWritten)

        ledger = self.ledger()
        names_ticket, = ledger.ticket_open(names_id)
        types_ticket, = ledger.ticket_open(types_id)
        self.assertEqual(saw_committed, [True])
        self.assertEqual(names_ticket["files"], list(self.sources[:2]))
        self.assertEqual(types_ticket["files"], list(self.sources[2:]))

    def test_judge_notes_define_after_as_the_whole_before_span_replacement(self) -> None:
        _ = self.rule("read")
        self.sync()
        self.assertEqual(self.run_next()[0], 0)
        text = self.plan.read_text()
        sentence = "The After text replaces the whole Before span."
        self.assertIn(sentence, text.split("Note each window's findings", 1)[1].split("A site that breaks", 1)[0])
        self.assertIn(sentence, text.split("style_ledger.py held add --ticket 1", 1)[1])
        self.assertEqual(text.count(sentence), 2)
        self.assertEqual(text.count("never the old wording with a new line added"), 2)
        self.assertEqual(text.count("Rewrite a comment to name the constructs and keep every reason."), 2)

    def test_style_family_accepts_exact_suffixes_and_returns_a_typed_nonstyle_result(self) -> None:
        families: tuple[rules.Family, ...] = ("names", "types", "values", "modules")
        for family in families:
            for unit in (family, f"sample-style-{family}", f"types-style-{family}"):
                with self.subTest(unit=unit):
                    self.assertEqual(rules.style_family(unit), family)
        for unit in ("", "names-unit", "feature", "nonnames", "names-units", "names-unit-extra"):
            with self.subTest(unit=unit):
                self.assertIsInstance(rules.style_family(unit), rules.NotStyleUnit)

    def test_family_plans_use_each_units_config_plan_for_old_and_full_ids(self) -> None:
        expected: dict[rules.Family, str] = {}
        assignments: list[StyleUnitAssignment] = []
        owner = recorded_showrunner("sample-style", self.doc)
        families: tuple[rules.Family, ...] = ("names", "types", "values", "modules")
        for index, family in enumerate(families):
            unit = f"sample-style-{family}" if index % 2 else family
            assignments.append(StyleUnitAssignment(unit, (family,)))
            worktree = self.root / f"plan-{family}"
            relative = f"docs/style-production/units/retained-{family}.md"
            plan = worktree / relative
            plan.parent.mkdir(parents=True)
            expected[family] = f"# {family} unit settings\n"
            _ = plan.write_text(expected[family])
            _ = (plan.parent / f"{unit}.md").write_text("Do not read this path.\n")
            _ = recorded_unit("sample-style", unit, worktree, self.doc, plan=relative)
        _ = fixture_unit_location(owner, "feature", self.root / "feature")

        write_style_units(self.doc, tuple(assignments))
        self.assertEqual(dict(unit_plans.family_plan_texts(self.doc)), expected)

    def test_combined_unit_reads_its_standing_plan_once(self) -> None:
        families: tuple[rules.Family, ...] = ("names", "types", "values", "modules")
        self.style_units((StyleUnitAssignment("names", families),))
        read_text = Path.read_text
        reads: list[Path] = []

        def read(path: Path, **_kwargs: object) -> str:
            reads.append(path)
            return read_text(path)

        with mock.patch.object(Path, "read_text", side_effect=read, autospec=True):
            texts = unit_plans.family_plan_texts(self.doc)

        self.assertEqual(set(texts), set(families))
        self.assertEqual(reads.count(self.plan), 1)
        self.assertTrue(all(text == self.plan.read_text() for text in texts.values()))

    def test_arbitrary_unit_name_selects_configured_work_on_both_routes(self) -> None:
        _ = self.rule("configured-names")
        member = fixture_unit_location(recorded_showrunner("sample-style", self.doc), "names", self.unit)
        _ = staff.rename(member.id, "maintenance")
        self.style_units((StyleUnitAssignment("maintenance", ("names", "types", "values", "modules")),))
        self.sync()
        for direct in (False, True):
            with self.subTest(direct=direct):
                if direct:
                    direct_doc = self.repo / "docs" / self.doc.name
                    _ = direct_doc.write_text(self.doc.read_text().replace("**Kind:** style", "**Kind:** product")
                                              .replace("- **Merge branch:** style/main\n", ""))
                    self.doc = direct_doc
                    _ = recorded_showrunner("sample-style", self.doc)
                    self.ledger().set_tip(self.tip, "main")
                result = style_plan.next_phase("maintenance", self.plan, self.repo)
                self.assertIsInstance(result, style_plan.PhaseWritten)
                ticket, = self.ledger().ticket_open(ticket_owner_id("maintenance"))
                self.assertEqual(ticket["family"], "names")
                self.assertEqual(style_plan.style_document(self.repo, "maintenance"), self.doc)
                self.ledger().ticket_drop(ticket["id"])

    def test_next_phase_keeps_the_declared_plan_path_for_old_and_full_ids(self) -> None:
        _ = self.rule("read")
        self.sync()
        retained = self.plan.with_name("retained-names-plan.md")
        _ = self.plan.rename(retained)
        self.unit_plan_config(self.unit, retained.name)
        member = fixture_unit_location(recorded_showrunner("sample-style", self.doc), "names", self.unit)
        for number, unit in enumerate(("names", "sample-style-names"), 1):
            with self.subTest(unit=unit):
                member = staff.rename(member.id, unit_names.name(unit))
                write_style_units(self.doc, tuple(StyleUnitAssignment(unit, row.families) if row.families == ("names",)
                                                 else row for row in DEFAULT_STYLE_ASSIGNMENTS))
                _ = retained.write_text(self.plan_header().replace("`names`", f"`{unit}`"))
                result = style_plan.next_phase(unit, retained, self.repo)
                self.assertEqual(result, style_plan.PhaseWritten(str(number)))
                ticket = self.ledger().ticket_open(ticket_owner_id(unit))[0]
                self.assertEqual(ticket["family"], "names")
                self.assertEqual(ticket["files"], list(self.sources[:2]))
                self.assertIn(str(number), retained.read_text())
                self.assertFalse(self.plan.exists())
                self.assertEqual(style_plan.next_phase(unit, retained, self.repo),
                                 style_plan.Resumed(str(number)))
                self.ledger().ticket_drop(str(number))

    def test_a_lower_rank_cell_waits_while_a_higher_rank_cell_on_its_file_is_open(self) -> None:
        _ = self.types_unit()
        _ = self.rule("read")
        types = self.rule("types-read", "tier: C\nfamily: types\ninput_scope: file\n")
        self.sync()
        first = self.sources[0]
        for path in self.sources[1:]:
            self.record(types, path, self.tip)
        code, output, errors = self.run_next()
        self.assertEqual(code, 0, errors)
        self.assertEqual(output.splitlines().count(f"waiting names: {first} has open types work"), 1)
        self.assertNotIn(first, self.ledger().ticket_open(ticket_owner_id("names"))[0]["files"])

    def test_a_queued_lower_rank_ticket_is_dropped_while_a_higher_rank_cell_on_its_file_is_open(self) -> None:
        _ = self.types_unit()
        rule = self.rule("read")
        types = self.rule("types-read", "tier: C\nfamily: types\ninput_scope: file\n")
        self.sync()
        first = self.sources[0]
        for path in self.sources[1:]:
            self.record(types, path, self.tip)
        self.ledger().ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [first], [rule])
        code, output, errors = self.run_next()
        self.assertEqual(code, 0, errors)
        self.assertIn(f"dropped 1: {first} has open types work", output)
        self.assertNotIn(first, self.ledger().ticket_open(ticket_owner_id("names"))[0]["files"])

    def test_a_filed_higher_rank_finding_holds_its_file_when_its_rule_has_no_cell(self) -> None:
        types = self.rule("types-read", "tier: C\nfamily: types\ninput_scope: file\n")
        self.sync()
        ledger = self.ledger()
        blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == types)
        finding = ledger.hold(types, self.sources[0], 1, "change", "type", "before", "after", blob, "outside")
        ledger.file_held(finding.finding_id, self.root / "types-decision.md")
        scopes: dict[rules.Family, unit_plans.PilotScope] = {"types": unit_plans.AllCrates(), "names": unit_plans.AllCrates()}
        self.assertEqual(set(style_proposals.ranked_work(ledger, (), scopes).waits("names")), {self.sources[0]})

    def test_full_id_queue_reads_retained_plan_settings_and_only_declared_units(self) -> None:
        _ = self.rule("read")
        _ = self.rule("types-read", "tier: C\nfamily: types\ninput_scope: file\n")
        self.sync()
        unit = "sample-style-names"
        member = fixture_unit_location(recorded_showrunner("sample-style", self.doc), "names", self.unit)
        _ = staff.rename(member.id, unit_names.name(unit))
        write_style_units(self.doc, tuple(StyleUnitAssignment(unit, row.families) if row.families == ("names",)
                                         else row for row in DEFAULT_STYLE_ASSIGNMENTS))
        retained = self.plan.with_name("retained-names-plan.md")
        _ = self.plan.rename(retained)
        first = self.sources[-1]
        _ = retained.write_text(self.plan_header().replace("`names`", f"`{unit}`").replace(
            "## Phases", f"- **First files:** {first}\n\n## Phases"))
        self.unit_plan_config(self.unit, retained.name)
        for selected in ([], ["--unit", unit]):
            with self.subTest(selected=selected):
                output = io.StringIO()
                with redirect_stdout(output):
                    code = style_plan.main(["queue", "--repo", str(self.repo), *selected])
                self.assertEqual(code, 0)
                lines = output.getvalue().splitlines()
                self.assertTrue(lines)
                self.assertTrue(all(line.startswith(f"{unit}: read ") for line in lines), lines)
                self.assertEqual(lines[0].split(" files: ")[1], first)
        self.assertEqual(self.count_tickets(), 0)

    def test_structure_work_order_shows_existing_holds_on_the_batch_files_only(self) -> None:
        rule = self.rule("structure", "tier: D\nfamily: modules\n")
        self.sync()
        ledger = self.ledger()
        blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == rule)
        held = ledger.hold(rule, self.sources[0], 1, "Split this module", "restructure", "before", "after", blob, "outside")
        approved_findings: list[style_ledger.HeldFinding] = []
        issues: list[Path] = []
        for line, name in ((4, "approved"), (5, "other-approved")):
            issue = self.root / f"{name}.md"
            _ = issue.write_text('---\nstatus: open\ntags: [proposal, style]\n'
                                 + f'unit: {unit_staff_id("modules")}\nplan: approved\nstyle_rule: {rule}\n'
                                 + f'style_crate: crates/alpha\nstyle_rule_blob: {blob}\n---\n')
            finding = ledger.hold(rule, self.sources[0], line, name, "restructure", "before", "after", blob, "outside")
            ledger.file_held(finding.finding_id, issue)
            approved_findings.append(finding)
            issues.append(issue)
        waived = ledger.hold(rule, self.sources[0], 2, "Already waived", "restructure", "before", "after", blob, "outside")
        _ = ledger.decline_findings((waived.finding_id,), "declined", style_ledger.WaiveByPerson("user"))[waived.finding_id]
        outside = ledger.hold(rule, self.sources[2], 1, "Different batch", "restructure", "before", "after", blob, "outside")
        ledger.waive_held(outside.finding_id, style_ledger.WaiveByPerson("nate"))
        other_rule = self.rule("other-family")
        other_blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == other_rule)
        other = ledger.hold(other_rule, self.sources[0], 3, "Other rule", "rename", "before", "after", other_blob, "outside")
        ledger.waive_held(other.finding_id, style_ledger.WaiveByPerson("nate"))
        plan = self.modules_unit()
        self.assertIsInstance(style_plan.next_phase("modules", plan, self.repo), style_plan.PhaseWritten)
        text = plan.read_text()
        self.assertIn(f"{held.finding_id} · {rule} · {self.sources[0]}:1 · Split this module", text)
        self.assertIn("do not hold these again", text)
        heading = "Waived by the user: do not hold these again. Record waived for a cell whose only findings are these."
        self.assertIn(heading, text)
        held_section, _, waived_section = text.partition(heading)
        for finding in approved_findings:
            self.assertIn(f"{finding.finding_id} · {rule} · {finding.path}:{finding.line} · {finding.text}", held_section)
            self.assertEqual(text.count(finding.finding_id), 1)
        self.assertNotIn(waived.finding_id, held_section)
        self.assertIn(waived.finding_id, waived_section)
        self.assertNotIn(other.finding_id, text)
        self.assertIn(f"{waived.finding_id} · {rule} · {self.sources[0]}:2 · Already waived", text)
        self.assertNotIn(outside.finding_id, text)
        self.assertIn("Judge these 2 files of `crates/alpha`", text)

        ledger.ticket_drop(ledger.ticket_open(ticket_owner_id("modules"))[0]["id"])
        ledger.ticket_add("7001", ticket_owner_id("modules"), "proposal", "modules", "crates/alpha",
                          [self.sources[0]], [rule], proposal=str(issues[0]), proposals=(issues[1],),
                          finding_ids=tuple(finding.finding_id for finding in approved_findings))
        ledger.ticket_assign("7001", "demo-style-modules")
        style_plan.write_phase(ledger, ledger.ticket_get("7001"), plan, self.plan_header())
        for kind, work_order, build_line in (
            ("structure", text, ""),
            ("proposal", plan.read_text(), f"Also build the approved findings selected from: `{issues[1]}`"),
        ):
            with self.subTest(kind=kind):
                if build_line:
                    self.assertIn(build_line, work_order)
                    self.assertNotIn("Already-held findings:", work_order)
                else:
                    self.assertNotIn("Also build", work_order)

    def test_refill_skips_structure_work_that_overlaps_a_saved_proposal_reservation(self) -> None:
        self.style_units((StyleUnitAssignment("names", ("names", "modules")),
                          *(row for row in DEFAULT_STYLE_ASSIGNMENTS if row.unit not in ("names", "modules"))))
        proposal_rule = self.rule("read")
        structure_rule = self.rule("structure", "tier: D\nfamily: modules\ninput_scope: file\n")
        self.sync()
        edited, reserved = self.sources[:2]
        issue = self.approved_decision(proposal_rule, (edited,), "type")
        owner = ticket_owner_id("names")
        ledger = self.ledger()
        finding, = ledger.proposal_findings(issue)
        ledger.ticket_add("1", owner, "proposal", "names", "crates/alpha", [edited], [proposal_rule],
                          proposal=str(issue), finding_ids=(finding.finding_id,))
        ledger.ticket_assign("1", "demo-style-names")
        _ = ledger.ticket_base("1")
        _ = (self.unit / edited).write_text("pub fn checkpoint_work() {}\n")
        _ = self.git("commit", "-qm", "Waiting proposal", "--", edited, cwd=self.unit)
        checkpoint = self.git("rev-parse", "HEAD", cwd=self.unit)
        ledger.ticket_checkpoint("1", checkpoint)
        add_saved_reservation_path(ledger, "1", reserved, style_ledger.ReservationRole.REFERENCE_UPDATE)
        for commit in (self.tip, checkpoint):
            self.record(structure_rule, edited, commit)

        code, output, errors = self.run_next()

        self.assertEqual((code, errors), (0, ""), output)
        tickets = {ticket["state"]: ticket for ticket in ledger.ticket_open(owner)}
        self.assertEqual(tickets["checkpointed"]["id"], "1")
        self.assertEqual(tickets["assigned"]["kind"], "structure")
        self.assertEqual(tickets["assigned"]["files"], list(self.sources[2:]))
        self.assertEqual(ledger.queued_tickets(owner), ())

    def test_refill_selects_structure_work_after_another_ticket_releases_a_blocked_need(self) -> None:
        self.style_units((StyleUnitAssignment("names", ("names", "modules")),
                          *(row for row in DEFAULT_STYLE_ASSIGNMENTS if row.unit not in ("names", "modules"))))
        proposal_rule = self.rule("read")
        structure_rule = self.rule("structure", "tier: D\nfamily: modules\ninput_scope: file\n")
        self.sync()
        edited, released = self.sources[:2]
        issue = self.approved_decision(proposal_rule, (edited,), "type")
        owner = ticket_owner_id("names")
        ledger = self.ledger()
        finding, = ledger.proposal_findings(issue)
        ledger.ticket_add("1", owner, "proposal", "names", "crates/alpha", [edited], [proposal_rule],
                          proposal=str(issue), finding_ids=(finding.finding_id,))
        ledger.ticket_assign("1", "demo-style-names")
        _ = ledger.ticket_base("1")
        _ = (self.unit / edited).write_text("pub fn checkpoint_work() {}\n")
        _ = self.git("commit", "-qm", "Waiting proposal", "--", edited, cwd=self.unit)
        checkpoint = self.git("rev-parse", "HEAD", cwd=self.unit)
        ledger.ticket_checkpoint("1", checkpoint)

        holder = ledger.next_ticket_id()
        ledger.ticket_add(holder, ticket_owner_id("judging"), "read", "names", "crates/alpha", [released], [proposal_rule])
        ledger.ticket_assign(holder, "main")
        ledger.finding_need(finding.finding_id, released)
        self.assertEqual(ledger.finding_needs(finding.finding_id), (released,))
        self.assertEqual(ledger.finding_needs(finding.finding_id, acquired_only=True), ())
        ledger.ticket_drop(holder)
        for commit in (self.tip, checkpoint):
            for path in self.sources:
                self.record(proposal_rule, path, commit)
                if path != released:
                    self.record(structure_rule, path, commit)

        code, output, errors = self.run_next()

        self.assertEqual((code, errors), (0, ""), output)
        tickets = {ticket["state"]: ticket for ticket in ledger.ticket_open(owner)}
        self.assertEqual(tickets["checkpointed"]["id"], "1")
        self.assertIn("assigned", tickets, output)
        self.assertEqual(tickets["assigned"]["kind"], "structure")
        self.assertEqual(tickets["assigned"]["files"], [released])

    def test_structure_resume_keeps_waived_findings_after_the_pinned_rule_leaves_the_catalog(self) -> None:
        rule = self.rule("structure", "tier: D\nfamily: modules\ninput_scope: manifest\n")
        self.sync()
        ledger = self.ledger()
        blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == rule)
        finding = ledger.hold(rule, self.sources[0], 1, "Keep this module", "restructure",
                              "before", "after", blob, "outside")
        ledger.waive_held(finding.finding_id, style_ledger.WaiveByPerson("nate"))
        plan = self.modules_unit()
        self.assertIsInstance(style_plan.next_phase("modules", plan, self.repo), style_plan.PhaseWritten)
        expected = plan.read_bytes()
        self.assertIn(f"{finding.finding_id} · {rule} · {self.sources[0]}:1 · Keep this module", expected.decode())
        (self.rule_dir / "structure.md").unlink()
        _ = plan.write_text(self.plan_header())
        self.assertIsInstance(style_plan.next_phase("modules", plan, self.repo), style_plan.Resumed)
        self.assertEqual(plan.read_bytes(), expected)

    def test_first_files_get_a_separate_read_ticket_before_paths_that_sort_earlier(self) -> None:
        _ = self.rule("read")
        self.sync()
        first = self.sources[1]
        _ = self.plan.write_text(self.plan_header().replace(
            "## Phases", f"- **First files:**  {first}  \n\n## Phases"))

        result = self.run_next()

        self.assertEqual(result[0], 0, result)
        self.assertEqual(self.ledger().ticket_open(ticket_owner_id("names"))[0]["files"], [first])

    def test_first_files_invalid_lines_refuse_before_assigning_or_editing_a_plan(self) -> None:
        _ = self.rule("read")
        self.sync()
        for line, message in (
            ("- **First files:** a.rs\n- **First files:** b.rs", "first files has more than one line"),
            ("- **First files:** /tmp/a.rs", "first files has absolute path /tmp/a.rs"),
            ("- **First files:** a.rs, a.rs", "first files has duplicate path a.rs"),
            ("- **First files:** a.rs, ", "first files has empty entry"),
        ):
            with self.subTest(line=line):
                _ = self.plan.write_text(self.plan_header().replace("## Phases", line + "\n\n## Phases"))
                before = self.plan.read_bytes()
                code, output, errors = self.run_next()
                self.assertEqual(code, 2, output)
                self.assertEqual(errors, f"style_plan: {message}\n")
                self.assertEqual(self.count_tickets(), 0)
                self.assertEqual(self.plan.read_bytes(), before)

    def test_first_files_queue_uses_the_unit_copy_and_matches_next_phase(self) -> None:
        _ = self.rule("read")
        self.sync()
        first = self.sources[-1]
        _ = self.plan.write_text(self.plan_header().replace(
            "## Phases", f"- **First files:** {first}\n\n## Phases"))
        template = self.style / "docs/style-production/units/names-unit.md"
        _ = template.write_text(self.plan_header().replace(
            "## Phases", f"- **First files:** {self.sources[0]}\n\n## Phases"))
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(style_plan.main(["queue", "--repo", str(self.repo), "--unit", "names"]), 0)
        self.assertEqual(output.getvalue().splitlines()[0].split(" files: ")[1], first)
        self.assertEqual(set(path for line in output.getvalue().splitlines()
                             for path in line.split(" files: ")[1].split(", ")), set(self.sources))
        result = self.run_next()
        self.assertEqual(result[0], 0, result)
        self.assertEqual(self.ledger().ticket_open(ticket_owner_id("names"))[0]["files"], [first])

    def test_first_files_in_another_unit_are_checked_only_when_that_unit_is_selected(self) -> None:
        _ = self.rule("read")
        self.sync()
        types = self.root / "types"
        types_plan = types / "docs/style-production/units/types-unit.md"
        types_plan.parent.mkdir(parents=True)
        _ = types_plan.write_text(self.plan_header().replace(
            "## Phases", "- **First files:** a.rs, a.rs\n\n## Phases"))
        _ = recorded_unit("sample-style", "types", types, self.doc, plan="docs/style-production/units/types-unit.md")

        with self.subTest(selection="names queue"):
            output = io.StringIO()
            with redirect_stdout(output):
                code = style_plan.main(["queue", "--repo", str(self.repo), "--unit", "names"])
            self.assertEqual(code, 0)
            self.assertIn("names: read crates/alpha", output.getvalue())

        with self.subTest(selection="all queues"):
            errors = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(errors):
                code = style_plan.main(["queue", "--repo", str(self.repo)])
            self.assertEqual(code, 2)
            self.assertEqual(errors.getvalue(), "style_plan: first files has duplicate path a.rs\n")

        with self.subTest(selection="names next phase"):
            result = self.run_next()
            self.assertEqual(result[0], 0, result)
            self.assertEqual(self.ledger().ticket_open(ticket_owner_id("names"))[0]["files"], list(self.sources[:2]))

    def test_unit_plan_scope_resolves_package_names_and_exhausts_only_that_crate(self) -> None:
        rule = self.rule("read")
        self.write("crates/beta/Cargo.toml", '[package]\nname = "cargo-handler"\nversion = "0.1.0"\n')
        self.tip = self.commit()
        self.sync()
        self.unit_takes_tip()
        _ = self.plan.write_text(self.plan_header().replace("## Phases", "**Pilot scope:** cargo-handler\n\n## Phases"))
        result = self.run_next()
        self.assertEqual(result[0], 0, result)
        ledger = self.ledger()
        ticket = ledger.ticket_open(ticket_owner_id("names"))[0]
        self.assertEqual(ticket["crate"], "crates/beta")
        self.assertEqual(set(ticket["files"]), set(self.sources[2:]))
        for path in ticket["files"]:
            self.record(rule, path, self.tip)
        ledger.ticket_drop(ticket["id"])
        result = self.run_next()
        self.assertEqual(result[0], 3, result)
        self.assertEqual(ledger.ticket_open(ticket_owner_id("names")), ())
        self.assertTrue(any(cell.crate == "crates/alpha" and cell.state == "open" for cell in ledger.cells()))

    def test_scope_is_read_from_the_unit_copy_even_when_showrunner_copy_differs(self) -> None:
        _ = self.rule("read")
        self.sync()
        showrunner_plan = self.style / "docs/style-production/units/names-unit.md"
        for showrunner_scope in ("", "**Pilot scope:** alpha\n\n"):
            with self.subTest(showrunner_scope=showrunner_scope):
                _ = showrunner_plan.write_text(self.plan_header().replace("## Phases", showrunner_scope + "## Phases"))
                _ = self.plan.write_text(self.plan_header().replace("## Phases", "**Pilot scope:** beta\n\n## Phases"))
                result = self.run_next()
                self.assertEqual(result[0], 0, result)
                ledger = self.ledger()
                ticket = ledger.ticket_open(ticket_owner_id("names"))[0]
                self.assertEqual(ticket["crate"], "crates/beta")
                ledger.ticket_drop(ticket["id"])

    def test_no_scope_selects_work_in_every_crate(self) -> None:
        rule = self.rule("read")
        self.sync()
        selected: set[str] = set()
        for expected in ("crates/alpha", "crates/beta"):
            result = self.run_next()
            self.assertEqual(result[0], 0, result)
            ledger = self.ledger()
            ticket = ledger.ticket_open(ticket_owner_id("names"))[0]
            self.assertEqual(ticket["crate"], expected)
            selected.add(ticket["crate"])
            for path in ticket["files"]:
                self.record(rule, path, self.tip)
            ledger.ticket_drop(ticket["id"])
        self.assertEqual(selected, {"crates/alpha", "crates/beta"})

    def test_unknown_or_repeated_scope_is_refused_before_ticket_assignment(self) -> None:
        _ = self.rule("read")
        self.sync()
        for line, message in (
            ("**Pilot scope:** missing", "pilot scope names unknown crate missing"),
            ("**Pilot scope:** alpha\n**Pilot scope:** beta", "pilot scope has more than one scope line"),
        ):
            with self.subTest(line=line):
                _ = self.plan.write_text(self.plan_header().replace("## Phases", line + "\n\n## Phases"))
                before = self.plan.read_bytes()
                code, output, errors = self.run_next()
                self.assertEqual(code, 2, output)
                self.assertEqual(errors, f"style_plan: {message}\n")
                self.assertEqual(self.count_tickets(), 0)
                self.assertEqual(self.plan.read_bytes(), before)

    def test_queued_ticket_outside_pilot_scope_is_replaced_by_scoped_coverage(self) -> None:
        rule = self.rule("read")
        self.sync()
        ledger = self.ledger()
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [self.sources[0]], [rule])
        _ = self.plan.write_text(self.plan_header().replace("## Phases", "**Pilot scope:** beta\n\n## Phases"))
        result = self.run_next()
        self.assertEqual(result[0], 0, result)
        self.assertIn("dropped 1: outside pilot scope", result[1])
        ticket = ledger.ticket_open(ticket_owner_id("names"))[0]
        self.assertEqual(ticket["crate"], "crates/beta")
        self.assertNotEqual(ticket["id"], "1")

    def test_outside_scope_approved_proposal_stays_approved_while_coverage_proceeds(self) -> None:
        rule = self.rule("read")
        self.sync()
        _ = self.plan.write_text(self.plan_header().replace("## Phases", "**Pilot scope:** beta\n\n## Phases"))
        folder = self.root / "issues"
        folder.mkdir()
        issue = folder / "approved.md"
        ledger = self.ledger()
        blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == rule)
        finding = ledger.hold(rule, self.sources[0], 1, "value", "rename", "old", "new", blob, "outside")
        ledger.file_held(finding.finding_id, issue)
        _ = issue.write_text('---\nstatus: open\nstage: backlog\ntags: [issue, proposal, style]\n'
                             + f'unit: {unit_staff_id("names")}\nplan: "{self.plan} Phase 1"\nstyle_rule: {rule}\nstyle_crate: crates/alpha\nstyle_rule_blob: {blob}\n---\n')
        self.proposals_field(folder)
        before = issue.read_bytes()
        with mock.patch.object(style_proposals, "proposal_command") as start:
            result = self.run_next()
        self.assertEqual(result[0], 0, result)
        self.assertIn(f"waiting {issue}: outside pilot scope", result[1])
        start.assert_not_called()
        ticket = ledger.ticket_open(ticket_owner_id("names"))[0]
        self.assertEqual((ticket["kind"], ticket["crate"]), ("read", "crates/beta"))
        self.assertEqual(self.count_tickets(), 1)
        self.assertEqual(issue.read_bytes(), before)
        approved = style_proposals.approved_decisions(folder, "names")
        self.assertEqual(tuple(item.path for item in approved), (issue,))
        self.assertEqual(ledger.held_findings(style_ledger.HeldFindingsInState("filed"))[0].finding_id, finding.finding_id)


if __name__ == "__main__":
    _ = unittest.main()
