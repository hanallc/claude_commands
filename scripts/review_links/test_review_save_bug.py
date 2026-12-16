"""Check save fault alerts with a private store and a fake sender."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast, override
from unittest.mock import Mock, patch

from scripts.alerts import registry, switch
from scripts.lib import conf
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import record_store, staff, unrouted_alert
from scripts.production.staff_test_support import duty_holder_fixture
from scripts.review_links import review_save_bug as faults


NOW = datetime(2026, 6, 3, 12, tzinfo=UTC)


class SaveFaultTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.holder: staff.StaffRow = duty_holder_fixture(staff.Duty.SAVE_FAULTS, "receiver")
        self.sender: Mock = Mock()

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(root), "USER_ZONE": "America/New_York"})))
        _ = write_config_fixture(conf.path("accounts"), "fault_bug.repeat_minutes=10\n")
        _ = self.enterContext(patch.object(record_store, "state_root", return_value=root))
        _ = write_config_fixture(conf.path("review_links"))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((self.holder,))))
        _ = self.enterContext(patch.object(unrouted_alert, "send_message", self.sender))

    def alert(self, at: int) -> str:
        return cast(str, self.sender.call_args_list[at].args[2])

    def report_failure(self, reason: str, attempt: str, minutes: int = 0,
             page: faults.SavePage = faults.SavePage.REVIEW) -> faults.SaveNotice | None:
        return faults.save_failed(page, "C1", reason, attempt, now=NOW + timedelta(minutes=minutes))

    def test_first_alert_uses_one_key_for_different_files_ids_and_times(self) -> None:
        first = self.report_failure("Could not save /tmp/first.md at 08:00, request 100.", "a")
        _ = self.report_failure("Could not save /tmp/second.md at 08:01, request 200.", "b", 1)
        self.assertEqual(first, {"save_fault": "Save failed at Jun 03, 2026, 08:00 EDT; sent to receiver",
                                 "alert_pending": False})
        self.sender.assert_called_once_with(f"staff:{self.holder.id}", "review_save_bug", self.alert(0))
        self.assertIn("Jun 03, 2026, 08:00 EDT", self.alert(0))
        self.assertIn("First look for an open List item", self.alert(0))
        self.assertIn("first.md", self.alert(0))

    def test_repeat_counts_distinct_failures_only_when_another_failure_arrives(self) -> None:
        _ = self.report_failure("Could not save the file.", "first")
        _ = self.report_failure("Could not save the file.", "second", 1)
        _ = self.report_failure("Could not save the file.", "first", 10)
        self.sender.assert_called_once()
        _ = self.report_failure("Could not save the file.", "third", 10)
        self.assertEqual(self.sender.call_count, 2)
        self.assertIn("still failing, 2 more since Jun 03, 2026, 08:00 EDT", self.alert(1))
        self.assertIn("Do not make a second List item.", self.alert(1))
        _ = self.report_failure("Could not save the file.", "fourth", 20)
        self.assertIn("still failing, 1 more since Jun 03, 2026, 08:10 EDT", self.alert(2))

    def test_clear_applies_to_the_successful_page_and_ends_the_key(self) -> None:
        _ = self.report_failure("The review save failed.", "review")
        _ = self.report_failure("The Studio save failed.", "studio", page=faults.SavePage.STUDIO)
        later = NOW + timedelta(minutes=2)
        faults.save_succeeded(faults.SavePage.STUDIO, now=later)
        faults.save_succeeded(faults.SavePage.STUDIO, now=later)
        self.assertEqual(self.sender.call_count, 3)
        self.assertEqual(self.alert(2), "Studio saves work again since Jun 03, 2026, 08:02 EDT.")
        self.assertIsNone(self.report_failure("The Studio save failed.", "studio", 3, faults.SavePage.STUDIO))
        _ = self.report_failure("The review save failed.", "second-review", 3)
        _ = self.report_failure("The Studio save failed again.", "second-studio", 3, faults.SavePage.STUDIO)
        self.assertEqual(self.sender.call_count, 4)
        self.assertIn("First look for an open List item", self.alert(3))

    def test_load_alert_clears_only_when_that_source_loads(self) -> None:
        faults.file_source_failure("/tmp/first.md", "Bad frontmatter.", now=NOW)
        faults.file_source_failure("/tmp/second.md", "Unreadable file.", now=NOW)
        faults.source_loaded("/tmp/another.md", now=NOW)
        faults.save_succeeded(faults.SavePage.REVIEW, now=NOW)
        self.sender.assert_called_once()
        self.assertEqual(faults.failed_sources(), {"/tmp/first.md", "/tmp/second.md"})
        faults.source_loaded("/tmp/first.md", now=NOW)
        faults.source_loaded("/tmp/first.md", now=NOW)
        self.assertEqual(faults.failed_sources(), {"/tmp/second.md"})
        self.assertTrue(self.alert(0).startswith(faults.LOAD_TITLE))
        self.assertIn("Review loads /tmp/first.md again", self.alert(1))
        faults.source_loaded("/tmp/second.md", now=NOW)
        self.assertEqual(self.sender.call_count, 3)
        self.assertEqual(faults.failed_sources(), set())

    def test_secret_scan_alert_limits_the_finding_to_file_line_and_rule(self) -> None:
        fake = "made-up-secret-value"
        finding = {"File": "folder/settings.toml", "StartLine": 19, "RuleID": "test-token",
                   "Secret": fake, "Match": f"token={fake}", "Line": f"private_key={fake}"}
        _ = self.report_failure("Gitleaks secret scan report: " + json.dumps([finding]), "scan")
        self.assertIn("folder/settings.toml:19: test-token", self.alert(0))
        self.assertNotIn(fake, self.alert(0))
        self.assertNotIn("private_key", self.alert(0))

    def test_report_names_the_holder_at_display_time(self) -> None:
        first = self.report_failure("The save failed.", "same")
        replacement = duty_holder_fixture(staff.Duty.SAVE_FAULTS, "replacement")
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((replacement,))):
            again = self.report_failure("The save failed.", "same", 1)
        self.assertEqual(first, {"save_fault": "Save failed at Jun 03, 2026, 08:00 EDT; sent to receiver",
                                 "alert_pending": False})
        self.assertEqual(again, {"save_fault": "Save failed at Jun 03, 2026, 08:00 EDT; sent to replacement",
                                 "alert_pending": False})
        self.sender.assert_called_once()

    def test_missing_duty_holder_shows_the_absence(self) -> None:
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(())):
            notice = self.report_failure("The save failed.", "first", page=faults.SavePage.STUDIO)
        self.assertEqual(notice, {"save_fault": "Save failed at Jun 03, 2026, 08:00 EDT. "
                                               + "No one holds the save-faults duty.",
                                  "alert_pending": False})
        self.sender.assert_not_called()

    def test_switch_stops_first_alerts_and_clears(self) -> None:
        _ = self.report_failure("The save failed.", "review")
        with patch.object(switch, "allowed", return_value=False) as allowed:
            _ = self.report_failure("The Studio save failed.", "studio", page=faults.SavePage.STUDIO)
            faults.save_succeeded(faults.SavePage.REVIEW, now=NOW)
        self.assertIsInstance(allowed, Mock)
        allowed.assert_called_with(registry.SAVE_FAILED)
        self.sender.assert_called_once()
