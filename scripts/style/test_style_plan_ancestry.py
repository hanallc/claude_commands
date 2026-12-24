"""Judgment tips, branch ancestry and synchronization."""

from __future__ import annotations

from scripts.style.ledger_test_support import ticket_owner_id

import unittest
from typing import final


from scripts.style import style_plan


from scripts.style.style_plan_test_support import StylePlanFixture


@final
class StylePlanTests(StylePlanFixture):
    def test_refill_issues_no_ticket_when_the_unit_tip_is_one_commit_behind_the_synced_tip(self) -> None:
        _ = self.rule("read")
        unit_tip = self.git("rev-parse", "HEAD", cwd=self.unit)
        path = "crates/alpha/src/new_at_synced_tip.rs"
        self.write(path, "pub fn new_at_synced_tip() {}\n")
        self.tip = self.commit()
        self.sync()
        self.assertEqual(self.git("rev-parse", self.tip + "^"), unit_tip)
        self.assertFalse((self.unit / path).exists())
        _ = self.git("merge", "-q", "--ff-only", self.tip, cwd=self.style)

        self.assertEqual(self.run_next(),
                         (6, f"merge the style branch first: unit tip {unit_tip[:7]} is behind the synced tip {self.tip[:7]}\n", ""))
        self.assertEqual(self.count_tickets(), 0)
        self.assertEqual(self.sync_wait_rows(), [])

    def test_refill_waits_for_sync_when_the_style_branch_lacks_the_synced_tip(self) -> None:
        _ = self.rule("read")
        unit_tip = self.git("rev-parse", "HEAD", cwd=self.unit)
        self.write("crates/alpha/src/new_at_synced_tip.rs", "pub fn new_at_synced_tip() {}\n")
        self.tip = self.commit()
        self.sync()
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.style), unit_tip)

        self.assertEqual(self.run_next(), (3, "waiting for sync\n", ""))
        self.assertEqual(self.count_tickets(), 0)
        self.assertEqual([row[0] for row in self.sync_wait_rows()], [ticket_owner_id("names")])

    def test_refill_names_a_style_branch_missing_on_origin(self) -> None:
        _ = self.judged_at_unit_tip_then_style_moves()
        origin = self.root / "origin.git"
        _ = self.git("init", "-q", "--bare", str(origin))
        _ = self.git("remote", "add", "origin", str(origin))
        _ = self.git("push", "-q", "origin", "main")

        code, output, errors = self.run_next()
        self.assertEqual((code, output), (2, ""))
        self.assertIn("cannot be resolved; fetch origin first", errors)
        self.assertEqual(self.count_tickets(), 0)

    def test_modules_refill_gives_no_cell_on_a_file_deleted_after_the_synced_tip(self) -> None:
        structure = self.rule("structure", "tier: D\nfamily: modules\ninput_scope: file\n")
        self.sync()
        plan = self.modules_unit()
        (self.repo / self.sources[1]).unlink()
        deleted = self.commit()
        for checkout in (self.style, self.unit, self.root / "modules"):
            _ = self.git("merge", "-q", "--ff-only", deleted, cwd=checkout)
        # The ledger reads cells at the synced tip, where the file is still in the tree.
        self.assertEqual(self.cell_state(structure, self.sources[1]), "open")

        self.assertEqual(style_plan.next_phase("modules", plan, self.repo), style_plan.PhaseWritten("1"))
        ticket = self.ledger().ticket_open(ticket_owner_id("modules"))[0]
        self.assertEqual(ticket["base"], deleted)
        self.assertNotIn(self.sources[1], ticket["files"])
        self.assertNotIn(self.sources[1], [path for _, path in ticket["cells"]])
        self.assertIn(self.sources[0], ticket["files"])

if __name__ == "__main__":
    _ = unittest.main()
