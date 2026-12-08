"""Quota alerts: recovery."""

from __future__ import annotations

import json
import unittest
from contextlib import ExitStack
from datetime import timedelta
from typing import Literal, cast

from scripts.accounts import next_moves
from scripts.lib import conf
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lib.test_models_registry import write_registry
from scripts.whoami import agent_accounts, quota_alert
from scripts.whoami import quota_alert_test_support as support

setUpModule = support.setUpModule


class QuotaAlertTests(support.SeededQuotaReminderFixture):
    def test_a_pending_claude_switch_restores_before_the_workers_back_notice(self) -> None:
        _ = self.block([self.note("codex1.md", "active", "0", credit_balance="0")], self.now)
        with quota_alert.state_file() as state:
            fallback = state["fallback"]
            assert isinstance(fallback, quota_alert.AccountCodexQuotaFallback)
            state["pending_switch"] = quota_alert.PendingClaudeSwitch(
                fallback.owner, fallback.at, fallback.moved, fallback.hold, fallback.claude_account,
                "refusal", "Codex refused work for quota", "Codex refused work for quota")
            state["fallback"] = quota_alert.NoCodexQuotaFallback()
        self.broadcasts.clear()
        _ = self.alert([self.note("codex1.md", "active", "100")], self.now + timedelta(hours=1))
        self.assertEqual(self.assignments()["direct"], "codex")
        self.assertEqual(len(self.broadcasts), 1)
        self.assertIn("Use workers again.", self.broadcasts[0][3])
        with quota_alert.state_file() as state:
            self.assertNotIn("pending_switch", state)
            self.assertFalse(state.get("no_worker_mode", False))

    def test_recovery_moves_back_only_what_is_still_on_claude(self) -> None:
        _ = self.alert([self.note("codex1.md", "active", "0")], self.now)
        _ = self.refuse()
        self.assertIsNone(quota_alert.edit_registry("agents_set_assignment", "design_roles", "codex"))
        self.sent.clear()
        log = self.alert([self.note("codex1.md", "active", "100")], self.now + timedelta(hours=1))
        self.assertIn("switch to claude undone: moved back from Claude to Codex: direct; left alone, "
                      + "re-assigned since the switch: design_roles", log)
        self.assertEqual(self.assignments(),
                         {"direct": "codex", "cli": "claude", "design_roles": "codex"})
        self.assertEqual(self.sent, [])
        self.assertEqual(self.routing_entries()[-1]["kind"], "routed back")

    def test_fallback_recovery_after_state_reload_keeps_its_pairing_time_and_journals_once(self) -> None:
        notes = [self.note("codex1.md", "active", "0", credit_balance="0")]
        _ = self.block(notes, self.now)
        _ = self.block(notes, self.now)
        opened = self.routing_entries()
        self.assertEqual(len(opened), 1)
        self.assertEqual((opened[0]["kind"], opened[0]["owner"], opened[0]["cause"]),
                         ("routed to claude", "codex1", "refusal"))
        self.assertEqual(set(cast(list[str], opened[0]["moved"])), {"direct", "design_roles"})
        # Reload through the persisted updater state, then recover in another pass.
        with quota_alert.state_file() as state:
            self.assertTrue(state.get("no_worker_mode", False))
            fallback = state["fallback"]
            self.assertIsInstance(fallback, quota_alert.AccountCodexQuotaFallback)
            assert isinstance(fallback, quota_alert.AccountCodexQuotaFallback)
            self.assertEqual(fallback.at, opened[0]["fallback_at"])
        _ = quota_alert.edit_registry("agents_set_assignment", "design_roles", "codex")
        later = self.now + timedelta(hours=1)
        _ = self.alert([self.note("codex1.md", "active", "100")], later)
        _ = self.alert([self.note("codex1.md", "active", "100")], later)
        entries = self.routing_entries()
        self.assertEqual([entry["kind"] for entry in entries], ["routed to claude", "routed back"])
        self.assertEqual(entries[0]["fallback_at"], entries[1]["fallback_at"])
        self.assertEqual(entries[1]["restored"], ["direct"])
        self.assertEqual(entries[1]["kept"], ["design_roles"])
        self.assertNotIn("move_id", entries[1])
        self.assertEqual(len(self.broadcasts), 2)
        self.assertIn("Use workers again.", self.broadcasts[1][3])
        with quota_alert.state_file() as state:
            self.assertFalse(state.get("no_worker_mode", False))


class ManualFamilyQuotaTests(unittest.TestCase):
    def check_saved_family(self, family: Literal["claude", "codex"]) -> None:
        model = "opus" if family == "claude" else "gpt-6-sol"
        for host in ("natedev", "mac"):
            for format_name in ("installed", "roles"):
                for legacy_change in ("switch", "restoration"):
                    with self.subTest(host=host, format=format_name, legacy_change=legacy_change), ExitStack() as scope:
                        case = set_up_fixture(scope.callback, support.CodexZeroEpisodeFixture())
                        role_name = support.manual_role_name("fixture")
                        _ = scope.enter_context(support.manual_quota_role(role_name))
                        path = conf.path("models")
                        readings = case.readings(case.now)
                        owner = readings.selected_account
                        assert isinstance(owner, agent_accounts.KnownCodexAccount)
                        receipts = support.seed_legacy_family_change(owner, case.now - timedelta(minutes=1), legacy_change)
                        if format_name == "roles":
                            _ = write_registry(path, {"roles": {"worker.implement.model": f"{family}:{model}:high"}},
                                               replace_sections=("assignments",), base_text=support.REGISTRY)
                        else:
                            _ = write_registry(path, {"assignments": {"direct": family}}, base_text=support.REGISTRY)
                        before = (path.read_bytes(), path.stat().st_mtime_ns)
                        scheduled = next_moves.add_next_move("workers", 1, "claude")
                        _ = case.note(1, "off")
                        if legacy_change == "restoration":
                            refreshed = support.run_quota_entry(case, host, "refresh")
                            self.assertEqual(refreshed.returncode, 0, refreshed.stdout + refreshed.stderr)
                            self.assertIn("codex1: 0% left", refreshed.stdout)
                            self.assertIn("notes refreshed; nobody was told", refreshed.stdout)
                            self.assertNotIn("phone ", refreshed.stdout)
                            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
                        refused = support.run_quota_entry(case, host, "blocked")
                        self.assertEqual(refused.returncode, 0, refused.stdout + refused.stderr)
                        self.assertIn("phone quota.codex_refused: Codex work stopped for lack of usage", refused.stdout)
                        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

                        exhausted = support.run_quota_entry(case, host, "alert")
                        self.assertEqual(exhausted.returncode, 0, exhausted.stdout + exhausted.stderr)
                        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
                        saved = cast(quota_alert.StoredState, json.loads(quota_alert.STATE.read_text()))
                        assert "closed_family_changes" in saved
                        closed = saved["closed_family_changes"]
                        for identity, receipt in receipts.items():
                            self.assertEqual(closed[identity], receipt)
                        if host == "natedev":
                            self.assertEqual(closed[f"scheduled:{scheduled.id}"]["identity"], scheduled.id)
                            self.assertEqual(next_moves.read_next_moves(), ())
                        else:
                            self.assertNotIn(f"scheduled:{scheduled.id}", closed)
                            self.assertEqual(next_moves.read_next_moves(), (scheduled,))
                        self.assertNotIn("pending_switch", saved)
                        self.assertNotIn("restoration_owed", saved)
                        self.assertNotIn("switch", saved)

                        _ = case.note(1, "off", left=80)
                        recovered = support.run_quota_entry(case, host, "timer", left=80)
                        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
                        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
                        after = cast(quota_alert.StoredState, json.loads(quota_alert.STATE.read_text()))
                        self.assertEqual(after.get("closed_family_changes"), closed)

                        started = support.fresh_worker_launch(path, role_name + "-impl", host)
                        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
                        native, *arguments = started.stdout.splitlines()
                        self.assertEqual(native, family)
                        self.assertIn(model, arguments)

    def test_saved_codex_survives_quota_in_both_registry_formats_and_host_fixtures(self) -> None:
        self.check_saved_family("codex")

    def test_saved_claude_survives_quota_in_both_registry_formats_and_host_fixtures(self) -> None:
        self.check_saved_family("claude")


if __name__ == "__main__":
    _ = unittest.main()
