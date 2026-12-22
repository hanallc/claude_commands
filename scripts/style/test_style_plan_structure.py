"""Structure-first selection, pilot scope and blocked-cell priority."""

from __future__ import annotations

from scripts.style.ledger_test_support import ticket_owner_id

import io
import unittest
from contextlib import redirect_stdout
from typing import final
from unittest import mock


from scripts.style import rules, style_ledger, style_plan, unit_plans

from scripts.lib import berth_board
from scripts.style.style_config import StyleUnitAssignment

from scripts.style.style_plan_test_support import StylePlanFixture
from scripts.production.staff_test_support import fixture_unit_location, recorded_showrunner


@final
class StylePlanTests(StylePlanFixture):
    def test_names_read_refill_takes_only_files_without_pending_structure_cells(self) -> None:
        structure = self.rule("structure", "tier: D\nfamily: modules\ninput_scope: file\n")
        read = self.rule("read")
        self.sync()
        self.record(structure, self.sources[1], self.tip)
        _ = self.plan.write_text(self.plan_header().replace("## Phases", "**Pilot scope:** alpha\n\n## Phases"))

        self.assertEqual(self.run_next(), (0, "phase written: 1\n", ""))
        ticket = self.ledger().ticket_open(ticket_owner_id("names"))[0]
        self.assertEqual((ticket["kind"], ticket["rules"], ticket["files"]),
                         ("read", [read], [self.sources[1]]))
        self.assertIn(f"- `{self.sources[1]}` — lines 1-1\n", self.plan.read_text())
        self.assertNotIn(f"- `{self.sources[0]}`", self.plan.read_text())

    def test_names_listed_refill_packs_only_sites_on_files_without_pending_structure_cells(self) -> None:
        structure = self.rule("structure", "tier: D\nfamily: modules\ninput_scope: file\n")
        listed = self.rule("listed", "tier: B\nfamily: names\npre_filter: value\n")
        self.sync()
        self.record(structure, self.sources[1], self.tip)
        _ = self.plan.write_text(self.plan_header().replace("## Phases", "**Pilot scope:** alpha\n\n## Phases"))

        self.assertEqual(self.run_next(), (0, "phase written: 1\n", ""))
        ticket = self.ledger().ticket_open(ticket_owner_id("names"))[0]
        self.assertEqual((ticket["kind"], ticket["rules"], ticket["files"]),
                         ("listed", [listed], [self.sources[1]]))
        self.assertEqual([(site["path"], site["line"]) for site in ticket["sites"]], [(self.sources[1], 1)])

    def test_names_file_whose_structure_cells_are_judged_refills_while_its_crate_and_other_files_wait(self) -> None:
        structure = self.rule("structure", "tier: D\nfamily: modules\ninput_scope: file\n")
        manifest = self.rule("manifest", "tier: D\nfamily: modules\ninput_scope: manifest\n")
        read = self.rule("read")
        self.sync()
        self.record(structure, self.sources[0], self.tip)
        _ = self.plan.write_text(self.plan_header().replace("## Phases", "**Pilot scope:** alpha\n\n## Phases"))
        pending = {(cell.rule, cell.path) for cell in self.ledger().cells(crate="crates/alpha") if cell.state == "open"}
        self.assertLessEqual({(manifest, "crates/alpha"), (structure, self.sources[1])}, pending)

        self.assertEqual(self.run_next(), (0, "phase written: 1\n", ""))
        ticket = self.ledger().ticket_open(ticket_owner_id("names"))[0]
        self.assertEqual((ticket["kind"], ticket["rules"], ticket["files"]), ("read", [read], [self.sources[0]]))

    def test_combined_unit_reads_blocking_structure_when_its_only_unblocked_file_is_busy(self) -> None:
        self.style_units((StyleUnitAssignment("names", ("modules", "names")),
                          StyleUnitAssignment("types", ("types",)), StyleUnitAssignment("values", ("values",))))
        structure = self.rule("structure", "tier: D\nfamily: modules\ninput_scope: file\n")
        _ = self.rule("manifest", "tier: D\nfamily: modules\ninput_scope: manifest\n")
        _ = self.rule("read")
        self.sync()
        self.record(structure, self.sources[0], self.tip)
        _ = self.plan.write_text(self.plan_header().replace("## Phases", "**Pilot scope:** alpha\n\n## Phases"))

        with mock.patch.object(berth_board, "read_board", return_value=self.board(self.sources[0])):
            self.assertEqual(self.run_next(), (0, "phase written: 1\n", ""))
        ticket, = self.ledger().ticket_open(ticket_owner_id("names"))
        self.assertEqual((ticket["kind"], ticket["files"]),
                         ("structure", ["crates/alpha/Cargo.toml", self.sources[1]]))

    def test_combined_unit_reads_structure_when_every_pending_names_file_is_closed(self) -> None:
        self.style_units((StyleUnitAssignment("names", ("modules", "names")),
                          StyleUnitAssignment("types", ("types",)), StyleUnitAssignment("values", ("values",))))
        structure = self.rule("structure", "tier: D\nfamily: modules\ninput_scope: file\n")
        read = self.rule("read")
        self.sync()
        self.record(structure, self.sources[1], self.tip)
        self.record(read, self.sources[1], self.tip)
        _ = self.plan.write_text(self.plan_header().replace("## Phases", "**Pilot scope:** alpha\n\n## Phases"))
        self.assertEqual(self.run_next(), (0, "phase written: 1\n", ""))
        ticket, = self.ledger().ticket_open(ticket_owner_id("names"))
        self.assertEqual((ticket["kind"], ticket["family"], ticket["files"]),
                         ("structure", "modules", [self.sources[0]]))
        self.assertEqual(self.sync_wait_rows(), [])

    def test_combined_unit_reads_structure_when_its_unblocked_names_file_is_busy(self) -> None:
        self.style_units((StyleUnitAssignment("names", ("modules", "names")),
                          StyleUnitAssignment("types", ("types",)), StyleUnitAssignment("values", ("values",))))
        structure = self.rule("structure", "tier: D\nfamily: modules\ninput_scope: file\n")
        _ = self.rule("read")
        self.sync()
        self.record(structure, self.sources[1], self.tip)
        _ = self.plan.write_text(self.plan_header().replace("## Phases", "**Pilot scope:** alpha\n\n## Phases"))

        with mock.patch.object(berth_board, "read_board", return_value=self.board(self.sources[1])):
            self.assertEqual(self.run_next(), (0, "phase written: 1\n", ""))
        ticket, = self.ledger().ticket_open(ticket_owner_id("names"))
        self.assertEqual((ticket["kind"], ticket["files"]), ("structure", [self.sources[0]]))

    def test_family_pilot_scopes_reads_unit_copies_and_missing_plans_allow_all_crates(self) -> None:
        _ = self.plan.write_text(self.plan_header().replace("## Phases", "**Pilot scope:** alpha\n\n## Phases"))
        template = self.style / "docs/style-production/units/names-unit.md"
        _ = template.write_text(self.plan_header().replace("## Phases", "**Pilot scope:** beta\n\n## Phases"))
        _ = fixture_unit_location(recorded_showrunner("sample-style", self.doc), "product", self.root / "product")
        _ = self.modules_unit()

        self.assertEqual(unit_plans.family_pilot_scopes(self.doc, self.repo), {
            "names": unit_plans.PilotCrates(frozenset({"crates/alpha"})), "modules": unit_plans.AllCrates(),
        })
        self.plan.unlink()
        self.assertEqual(unit_plans.family_pilot_scopes(self.doc, self.repo), {
            "names": unit_plans.AllCrates(), "modules": unit_plans.AllCrates(),
        })

    def test_modules_refill_and_queue_prioritize_the_crate_blocking_a_pilot_unit(self) -> None:
        _ = self.rule("read")
        _ = self.rule("structure", "tier: D\nfamily: modules\n")
        self.write("crates/beta/src/extra.rs", "pub fn value() {}\n")
        self.tip = self.commit()
        self.sync()
        _ = self.plan.write_text(self.plan_header().replace("## Phases", "**Pilot scope:** alpha\n\n## Phases"))
        plan = self.modules_unit()
        preview = io.StringIO()
        with redirect_stdout(preview):
            self.assertEqual(style_plan.main(["queue", "--repo", str(self.repo), "--unit", "modules"]), 0)
        self.assertTrue(preview.getvalue().startswith("modules: structure crates/alpha "), preview.getvalue())

        output = io.StringIO()
        with redirect_stdout(output):
            code = style_plan.main(["next-phase", "--unit", "modules", "--plan", str(plan), "--repo", str(self.root / "modules")])

        self.assertEqual((code, output.getvalue()), (0, "phase written: 1\n"))
        ticket = self.ledger().ticket_open(ticket_owner_id("modules"))[0]
        self.assertEqual((ticket["kind"], ticket["crate"], ticket["files"]),
                         ("structure", "crates/alpha", list(self.sources[:2])))

    def test_a_crate_cell_waits_for_every_structure_cell_in_its_crate_and_a_file_cell_for_its_own(self) -> None:
        def cell(path: str, tier: rules.Tier, crate: str = "crates/alpha") -> style_ledger.Cell:
            return style_ledger.Cell("rule", path, crate, tier, "names" if tier == "C" else "modules", "open")

        crate_cell, file_cell = cell("crates/alpha", "C"), cell(self.sources[0], "C")
        other_file, own_file, crate_structure = cell(self.sources[1], "D"), cell(self.sources[0], "D"), cell("crates/alpha", "D")
        other_crate = cell(self.sources[2], "D", "crates/beta")
        self.assertTrue(style_plan.blocked_by_structure(crate_cell, (other_file,)))
        self.assertFalse(style_plan.blocked_by_structure(crate_cell, (other_crate,)))
        self.assertTrue(style_plan.blocked_by_structure(file_cell, (other_file, own_file)))
        self.assertFalse(style_plan.blocked_by_structure(file_cell, (other_file, crate_structure, other_crate)))


if __name__ == "__main__":
    _ = unittest.main()
