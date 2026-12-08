"""Quota alerts: restore."""

from __future__ import annotations

import os
import pwd
import unittest
from unittest import mock
import json
import shutil
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import cast

from scripts.accounts import refusals
from scripts.lib import conf
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member
from scripts.whoami import agent_accounts
from scripts.whoami import quota_alert_test_support as support
from scripts.whoami import quota_alert, quota_state

setUpModule = support.setUpModule


class ManualQuotaAcceptanceTests(support.CodexZeroEpisodeFixture):
    def test_receipt_from_previous_account_keeps_wait_on_first_delivery_and_retry(self) -> None:
        name = support.manual_role_name("unit")
        runner = fixture_member("showrunner", name=support.manual_role_name("runner"))
        unit = fixture_member("unit", name=name, parent=runner.id)
        codex2 = self.root / ".codex"
        codex3 = self.root / ".codex3"
        self.assertEqual(agent_accounts.codex_home_role_label(codex2), "codex2")
        self.assertEqual(agent_accounts.codex_home_role_label(codex3), "codex3")
        snapshot = staff.authority_snapshot()
        accepted = replace(unit, home=staff.SessionHome(codex2), delivery_receipts={f"{name}-assignment": self.now})
        rows = tuple(accepted if row.id == unit.id else row for row in snapshot.rows)
        _ = (self.root / "staff.json").write_text(replace(snapshot, rows=rows).encode())
        moved = staff.set_home(unit.id, staff.SessionHome(codex3))
        self.assertEqual(moved, replace(accepted, home=staff.SessionHome(codex3)))

        self.select_units("claude3")
        _ = self.note(1, "off")
        self.phone.return_value = quota_alert.PushFailed("fixture phone offline")
        reset = quota_alert.reset_display(refusals.KnownReset(self.now + timedelta(days=2)))
        title = f"codex1 is empty; workers wait for Codex capacity until {reset}"

        with support.manual_quota_role(name), mock.patch("socket.gethostname", return_value="mac"):
            log = self.alert()
            push, = self.zero_pushes()
            self.assertEqual(push.id, "quota.codex_workers_stay")
            self.assertEqual(push.title, title)
            self.assertIn(f"quota zero codex1: {title}", log)
            retry = support.run_quota_entry(self, "mac", "timer")

        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertIn(f"quota zero codex1: {title}", retry.stdout)
        self.assertIn(f"phone quota.codex_workers_stay: {title}", retry.stdout)
        self.assertIn("quota phone codex1 -> user: sent", retry.stdout)


class QuotaAlertTests(support.SeededQuotaReminderFixture):
    def test_marker_on_default_quota_state_path_preserves_live_refresh(self) -> None:
        live_layout = self.root / ".local/state/quota_alert.json"
        login = SimpleNamespace(pw_dir=str(self.root))
        with (mock.patch.dict(os.environ, {"QUOTA_TEST_ROLE": support.manual_role_name("unit")}),
              mock.patch.dict(os.environ, {"XDG_STATE_HOME": ""}),
              mock.patch.object(pwd, "getpwuid", return_value=login),
              mock.patch.object(quota_alert, "STATE", live_layout)):
            self.assertEqual(quota_state.state_path(), live_layout)
            _ = self.alert([self.note("codex1.md", "active", "0")], self.now)
            self.assertIn("switched to claude", self.refuse())
            self.assertEqual(self.assignments()["direct"], "claude")
            self.sent.clear()
            lines = self.refresh([self.note("codex1.md", "active", "100")], "natedev",
                                 self.now + timedelta(minutes=3))
            self.assertIn("switch to claude undone: moved back from Claude to Codex: direct, design_roles", lines)
            self.assertEqual(self.assignments()["direct"], "codex")
            self.assertEqual([row["kind"] for row in self.routing_entries()], ["routed to claude", "routed back"])
            self.assertEqual(self.sent, [])
            saved = cast(quota_alert.StoredState, json.loads(live_layout.read_text()))
            self.assertNotIn("closed_family_changes", saved)

    def test_marker_with_private_quota_state_and_login_home_preserves_live_refresh(self) -> None:
        state_dir = self.root / "private-state"
        state_path = state_dir / "quota_alert.json"
        login = SimpleNamespace(pw_dir=str(self.root))
        with (mock.patch.dict(os.environ, {"QUOTA_TEST_ROLE": support.manual_role_name("unit")}),
              mock.patch.dict(os.environ, {"HOME": str(self.root), "XDG_STATE_HOME": str(state_dir)}),
              mock.patch.object(pwd, "getpwuid", return_value=login),
              mock.patch.object(quota_alert, "STATE", state_path)):
            self.assertEqual(quota_state.state_path(), state_path)
            _ = self.alert([self.note("codex1.md", "active", "0")], self.now)
            lines = self.block([self.note("codex1.md", "active", "0")], self.now)
            self.assertTrue(any(line.startswith("switched to claude") for line in lines), lines)
            self.assertEqual(self.assignments()["direct"], "claude")
            _ = self.refresh([self.note("codex1.md", "active", "100")], "natedev",
                             self.now + timedelta(minutes=3))
            self.assertEqual(self.assignments()["direct"], "codex")
            self.assertEqual([row["kind"] for row in self.routing_entries()], ["routed to claude", "routed back"])
            saved = cast(quota_alert.StoredState, json.loads(state_path.read_text()))
            self.assertNotIn("closed_family_changes", saved)

    def test_manual_refresh_reports_allowance_and_closes_legacy_state_silently(self) -> None:
        note = self.note("codex1.md", "active", "80")
        owner = self.alert_readings([note], self.now).selected_account
        assert isinstance(owner, agent_accounts.KnownCodexAccount)
        expected = support.seed_legacy_family_change(owner, self.now - timedelta(minutes=1), "restoration")
        registry = conf.path("models")
        before = (registry.read_bytes(), registry.stat().st_mtime_ns)
        with support.manual_quota_role(support.manual_role_name("unit")):
            lines = self.refresh([note], "fixture", self.now)
        self.assertIn(f"codex1: 80% left, resets {note.get('resets')}", lines)
        self.assertIn("notes refreshed; nobody was told", lines)
        self.assertEqual((self.sent, self.pushed, self.noted, list(self.broadcasts)), ([], [], [], []))
        self.assertEqual((registry.read_bytes(), registry.stat().st_mtime_ns), before)
        saved = cast(quota_alert.StoredState, json.loads(quota_alert.STATE.read_text()))
        self.assertEqual(saved.get("closed_family_changes"), expected)

    def test_selected_allowance_restores_assignments_despite_low_weekly_episode(self) -> None:
        for enabled in (True, False):
            with self.subTest(no_worker_mode=enabled):
                shutil.rmtree(self.root)
                _ = shutil.copytree(self.seed, self.root)
                _ = self.alert([self.note("codex1.md", "active", "0")], self.now)
                _ = self.refuse()
                saved = cast(quota_alert.StoredState, json.loads(quota_alert.STATE.read_text()))
                saved["no_worker_mode"] = enabled
                _ = quota_alert.STATE.write_text(json.dumps(saved))
                self.broadcasts.clear()
                self.sent.clear()
                log = self.alert([self.note("codex1.md", "inactive", "0"), self.note("codex2.md", "active", "1")],
                                        self.now + timedelta(minutes=2))
                self.assertIn("switch to claude undone: moved back from Claude to Codex: direct, design_roles", log)
                self.assertEqual(self.assignments()["direct"], "codex")
                self.assertFalse(any(text.startswith("Quota alert:") for _, text in self.sent))
                self.assertEqual(self.sent, [])
                self.assertEqual(self.routing_entries()[-1]["kind"], "routed back")
                _ = self.alert([self.note("codex1.md", "inactive", "0"), self.note("codex2.md", "active", "90")],
                                      self.now + timedelta(minutes=4))
                self.assertEqual(self.assignments()["direct"], "codex")
                self.assertEqual(len(self.broadcasts), int(enabled))
                if enabled:
                    self.assertIn("Use workers again.", self.broadcasts[0][3])
                with quota_alert.state_file() as state:
                    self.assertFalse(state.get("no_worker_mode", False))

    def test_refresh_restores_assignments_and_records_recovery_without_session_delivery(self) -> None:
        for enabled in (False, True):
            with self.subTest(no_worker_mode=enabled):
                shutil.rmtree(self.root)
                _ = shutil.copytree(self.seed, self.root)
                _ = self.alert([self.note("codex1.md", "active", "0")], self.now)
                _ = self.refuse()
                saved = cast(quota_alert.StoredState, json.loads(quota_alert.STATE.read_text()))
                saved["no_worker_mode"] = enabled
                _ = quota_alert.STATE.write_text(json.dumps(saved))
                self.broadcasts.clear()
                self.sent.clear()
                lines = self.refresh([self.note("codex1.md", "active", "100")], "natedev",
                                     self.now + timedelta(minutes=3))
                self.assertIn("switch to claude undone: moved back from Claude to Codex: direct, design_roles", lines)
                self.assertEqual(self.assignments()["design_roles"], "codex")
                self.assertEqual(self.sent, [])
                self.assertEqual([row["kind"] for row in self.routing_entries()], ["routed to claude", "routed back"])
                self.assertEqual(len(self.broadcasts), int(enabled))
                if enabled:
                    self.assertIn("notes refreshed; workers-back notice sent", lines)
                    self.assertIn("Use workers again.", self.broadcasts[0][3])
                else:
                    self.assertIn("notes refreshed; nobody was told", lines)

    def test_notice_shows_each_switch_once_and_only_in_the_owner_session(self) -> None:
        self.assertIsNone(quota_alert.notice(lambda: "natedev"))
        _ = self.alert([self.note("codex1.md", "active", "0")], self.now)
        _ = self.refuse()
        self.assertIsNone(quota_alert.notice(lambda: "boss of bosses"))
        text = quota_alert.notice(lambda: "natedev")
        assert text is not None
        self.assertTrue(text.startswith(f"Codex refused work for quota (codex1 at 0%, resets {self.resets}): direct, "
                                        + "design_roles moved to Claude at "))
        self.assertIsNone(quota_alert.notice(lambda: "natedev"))
        _ = self.alert([self.note("codex1.md", "active", "100")], self.now + timedelta(hours=1))
        text = quota_alert.notice(lambda: "natedev")
        assert text is not None
        self.assertTrue(text.startswith("Codex recovered at "))
        self.assertTrue(text.endswith(": moved back from Claude to Codex: direct, design_roles."))


if __name__ == "__main__":
    _ = unittest.main()
