"""Quota alerts: recovery."""

from __future__ import annotations

import json
import unittest
from contextlib import ExitStack
from datetime import timedelta
from typing import Literal, cast

from scripts.lib import conf
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lib.test_models_registry import write_registry
from scripts.whoami import agent_accounts, quota_alert
from scripts.whoami import quota_alert_test_support as support

setUpModule = support.setUpModule


class SavedFamilyQuotaTests(unittest.TestCase):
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
                        support.seed_legacy_family_change(owner, case.now - timedelta(minutes=1), legacy_change)
                        if format_name == "roles":
                            _ = write_registry(path, {"roles": {"worker.implement.model": f"{family}:{model}:high"}},
                                               replace_sections=("assignments",), base_text=support.REGISTRY)
                        else:
                            _ = write_registry(path, {"assignments": {"direct": family}}, base_text=support.REGISTRY)
                        before = (path.read_bytes(), path.stat().st_mtime_ns)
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
                        self.assertNotIn("closed_family_changes", saved)
                        self.assertNotIn("pending_switch", saved)
                        self.assertNotIn("restoration_owed", saved)
                        self.assertNotIn("switch", saved)

                        _ = case.note(1, "off", left=80)
                        recovered = support.run_quota_entry(case, host, "timer", left=80)
                        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
                        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
                        after = cast(quota_alert.StoredState, json.loads(quota_alert.STATE.read_text()))
                        self.assertNotIn("closed_family_changes", after)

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
