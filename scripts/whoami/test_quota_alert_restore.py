"""Quota alerts: restore."""

from __future__ import annotations

import os
import unittest
from unittest import mock
import json
from dataclasses import replace
from datetime import timedelta
from typing import cast

from scripts.accounts import refusals
from scripts.lib import conf
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member
from scripts.whoami import agent_accounts
from scripts.whoami import quota_alert_test_support as support
from scripts.whoami import quota_alert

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
    def test_refresh_reports_allowance_and_discards_legacy_routing(self) -> None:
        note = self.note("codex1.md", "active", "80")
        owner = self.alert_readings([note], self.now).selected_account
        assert isinstance(owner, agent_accounts.KnownCodexAccount)
        support.seed_legacy_family_change(owner, self.now - timedelta(minutes=1), "restoration")
        registry = conf.path("models")
        before = (registry.read_bytes(), registry.stat().st_mtime_ns)
        with support.manual_quota_role(support.manual_role_name("unit")):
            lines = self.refresh([note], "fixture", self.now)
        self.assertIn(f"codex1: 80% left, resets {note.get('resets')}", lines)
        self.assertIn("notes refreshed; nobody was told", lines)
        self.assertEqual((self.sent, self.pushed, self.noted, list(self.broadcasts)), ([], [], [], []))
        self.assertEqual((registry.read_bytes(), registry.stat().st_mtime_ns), before)
        saved = cast(quota_alert.StoredState, json.loads(quota_alert.STATE.read_text()))
        self.assertTrue(saved.keys().isdisjoint({"unseen", "switch", "restoration_owed", "closed_family_changes"}))

    def test_refresh_ends_no_worker_mode(self) -> None:
        with mock.patch.dict(os.environ, {"QUOTA_TEST_ROLE": ""}):
            with quota_alert.state_file() as state:
                state["no_worker_mode"] = True
            self.broadcasts.clear()
            registry = conf.path("models").read_bytes()
            note = self.note("codex1.md", "active", "100")

            lines = self.refresh([note], "natedev", self.now)

            self.assertIn("notes refreshed; workers-back notice sent", lines)
            self.assertEqual([call[3] for call in self.broadcasts], [conf.read("accounts").text("no_worker_mode_off")])
            saved = cast(quota_alert.StoredState, json.loads(quota_alert.STATE.read_text()))
            self.assertFalse(saved.get("no_worker_mode", False))
            self.assertEqual(conf.path("models").read_bytes(), registry)
            _ = self.refresh([note], "natedev", self.now + timedelta(minutes=1))
            self.assertEqual(len(self.broadcasts), 1)

    def test_private_quota_notice_stays_private_without_its_staff_row(self) -> None:
        recipient = fixture_member("producer", name="live-notice-recipient")
        _ = staff.move_duty(staff.Duty.NO_WORKER_MODE_NOTICES, recipient.id)
        note = self.note("codex1.md", "active", "100")
        for error in (None, staff.StaffUnreadable("fixture staff is unreadable")):
            with self.subTest(error=error), mock.patch.dict(os.environ, {"QUOTA_TEST_ROLE": "missing-test-unit"}):
                with quota_alert.state_file() as state:
                    state["no_worker_mode"] = True
                self.broadcasts.commands.clear()
                with mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(()), side_effect=error):
                    _ = self.refresh([note], "natedev", self.now)
                command, = self.broadcasts.commands
                self.assertIn("--here", command)
                self.assertTrue(any(arg.startswith("--setenv=BROADCAST_DELIVERY_ID=") for arg in command))
                self.assertEqual(self.broadcasts.fyi, [])

    def test_refresh_reports_a_failed_workers_back_notice_start(self) -> None:
        with quota_alert.state_file() as state:
            state["no_worker_mode"] = True
        note = self.note("codex1.md", "active", "100")
        with mock.patch.object(quota_alert, "_start_detached", return_value=False) as start:
            lines = self.refresh([note], "natedev", self.now)
        self.assertTrue(any(call.args[1] == "production/broadcast.py" for call in start.call_args_list))
        self.assertIn("notes refreshed; workers-back notice could not start", lines)
        self.assertNotIn("notes refreshed; workers-back notice sent", lines)


if __name__ == "__main__":
    _ = unittest.main()
