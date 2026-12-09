"""Test the stored role addresses."""
from __future__ import annotations

import unittest

from scripts.lib import registry_rows


class RoleAddressTests(unittest.TestCase):
    def test_approved_keys_round_trip(self) -> None:
        cases: tuple[tuple[str, str, registry_rows.RoleSettingName, tuple[str, ...]], ...] = (
            ("roles", "producer", "model", ()),
            ("roles", "showrunner.ops%231", "model", ("ops#1",)),
            ("roles", "unit.east%2F1/duplicate", "model", ("east/1", "duplicate")),
            ("roles", "worker.i1716-test-staff", "model", ("i1716-test-staff",)),
            ("roles", "worker.test", "model", ("test",)),
            ("roles", "design_reviewer", "model", ()),
            ("service_tiers", "worker.review", "service_tier", ("review",)),
            ("compact_windows", "unit.east/duplicate", "compact_window", ("east", "duplicate")),
            ("compact_windows", "designer", "compact_window", ()),
            ("compact_windows", "design_reviewer", "compact_window", ()),
        )
        for section, key, setting, components in cases:
            with self.subTest(section=section, key=key):
                parsed = registry_rows.parse_role_address(key, setting)
                self.assertEqual(parsed.components, components)
                self.assertEqual(registry_rows.role_write_address(parsed, role_first=True, approved=True), (section, key))

    def test_moving_a_named_role_moves_each_approved_row(self) -> None:
        source = """\
[roles]
unit=claude:opus:medium
unit.parent/old=codex:sol:high, claude:opus:high

[service_tiers]
unit.parent/old=fast

[compact_windows]
unit.parent/old=300000
"""
        old = registry_rows.parse_role_address("unit.parent/old")
        new = registry_rows.parse_role_address("unit.parent/new")
        changes = registry_rows.move_role_rows(source, old, new, role_first=True)
        moved = registry_rows.replay_role_edits(source, changes)
        self.assertEqual(registry_rows.values(moved), {
            ("roles", "unit"): "claude:opus:medium",
            ("roles", "unit.parent/new"): "codex:sol:high, claude:opus:high",
            ("service_tiers", "unit.parent/new"): "fast",
            ("compact_windows", "unit.parent/new"): "300000",
        })
