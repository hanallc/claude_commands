"""Quota alerts: routing."""

from __future__ import annotations

from scripts.lib import live_settings, models_registry

from pathlib import Path
import tempfile
import unittest
from datetime import timedelta
from unittest import mock
from scripts.whoami import quota_alert_test_support as support
from scripts.whoami import quota_alert
from scripts.whoami import agent_accounts
from scripts.whoami.credit_accounts_test_support import set_credits
from scripts.accounts import accounts, refusals

setUpModule = support.setUpModule


class QuotaAlertTests(support.SeededQuotaReminderFixture):
    def test_registry_publication_reports_only_a_publish_or_a_wait(self) -> None:
        journal = Path(self.enterContext(tempfile.TemporaryDirectory())) / "waiting.json"
        with mock.patch.object(live_settings, "journal_path", return_value=journal):
            with mock.patch.object(models_registry, "publish_pending", return_value=False):
                self.assertEqual(live_settings.publish_waiting(), [])
            with mock.patch.object(models_registry, "publish_pending", return_value=True):
                self.assertEqual(live_settings.publish_waiting(), ["registry rows published"])
            with mock.patch.object(models_registry, "publish_pending", side_effect=OSError("git fetch:\n offline")):
                self.assertEqual(live_settings.publish_waiting(), ["registry rows not on main yet: git fetch: offline"])

    def test_workers_refusals_keep_codex_when_current_allowance_or_credits_can_pay(self) -> None:
        for left, balance, setting in (("96", "2544", "on"), ("0", "2544", "on"), ("96", "0", "off")):
            with self.subTest(left=left, balance=balance, setting=setting):
                set_credits(self.credits, "codex1", setting)
                notes = [self.note("codex1.md", "active", left, credit_balance=balance)]
                before = self.assignments()
                self.pushed.clear()
                self.assertIsInstance(accounts.pick("codex", self.now, exclude=frozenset({"codex1"})),
                                      accounts.NoAccountWithRoom)
                log: list[str] = []
                with mock.patch.object(quota_alert, "edit_registry") as editor:
                    for seconds in (0, 8):
                        checked = self.now + timedelta(seconds=seconds)
                        readings = self.alert_readings(notes, checked)
                        identity = readings.selected_account
                        assert isinstance(identity, agent_accounts.KnownCodexAccount)
                        log = quota_alert.blocked(notes, identity, checked, selection=readings,
                                                  window=refusals.KnownWindow("weekly")).lines
                        self.assertEqual(self.pushed, [])
                        _ = self.alert(notes, self.now + timedelta(seconds=seconds + 1))
                        self.pushed.clear()
                editor.assert_not_called()
                self.assertTrue(any("can still serve workers" in line for line in log), log)
                self.assertEqual(self.assignments(), before)
                self.assertEqual((self.broadcasts, self.broadcasts.stops, self.broadcasts.fyi), ([], [], []))
                self.assertEqual(self.sent, [])
                self.assertEqual(self.routing_entries(), [])
                with quota_alert.state_file() as state:
                    self.assertFalse(state.get("no_worker_mode", False))


if __name__ == "__main__":
    _ = unittest.main()
