"""Check save fault alerts with a private store and a fake sender."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast, override
from unittest.mock import ANY, Mock, patch
from zoneinfo import ZoneInfo

from scripts.alerts import switch
from scripts.lib import conf, file_lock, showrunner_state
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import session_send
from scripts.production import duty_alert, record_store, staff, unrouted_alert
from scripts.production.staff_test_support import duty_holder_fixture
from scripts.review_links import review_items, review_save_bug as faults


REAL_SEND = unrouted_alert.send_message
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
        _ = self.enterContext(patch.object(record_store, "state_root", return_value=root))
        _ = write_config_fixture(conf.path("review_links"), "unrouted_alert_retry_seconds=60\nsave_fault.repeat_minutes=10\n")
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
        self.sender.assert_called_once_with(f"staff:{self.holder.id}", "review_save_bug", self.alert(0), timeout=ANY,
                                            key=ANY)
        self.assertIn("Jun 03, 2026, 08:00 EDT", self.alert(0))
        self.assertIn("First look for an open List item", self.alert(0))
        self.assertNotIn("first.md", self.alert(0))

    def test_save_repeat_ignores_changes_to_the_accounts_interval(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "fault_bug.repeat_minutes=1\n")
        _ = self.report_failure("Could not save.", "first")
        _ = self.report_failure("Could not save.", "second", 1)
        self.sender.assert_called_once()
        _ = write_config_fixture(conf.path("accounts"), "fault_bug.repeat_minutes=20\n")
        _ = self.report_failure("Could not save.", "third", 10)
        self.assertEqual(self.sender.call_count, 2)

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

    def test_clear_applies_to_one_page_and_keeps_the_repeat_limit(self) -> None:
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
        faults.save_succeeded(faults.SavePage.STUDIO, now=NOW + timedelta(minutes=4))
        self.assertEqual(self.sender.call_count, 4)
        self.assertIn("fails again. Do not make a second List item.", self.alert(3))
        notice = self.report_failure("Another failure.", "third-studio", 5, faults.SavePage.STUDIO)
        assert notice is not None
        self.assertIn("sent to receiver", notice["save_fault"])
        faults.save_succeeded(faults.SavePage.STUDIO, now=NOW + timedelta(minutes=6))
        self.assertEqual(self.sender.call_count, 4)
        _ = self.report_failure("Another failure.", "fourth-studio", 10, faults.SavePage.STUDIO)
        self.assertEqual(self.sender.call_count, 5)
        self.assertIn("First look for an open List item", self.alert(4))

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
        self.sender.assert_called_once()
        faults.source_loaded("/tmp/second.md", now=NOW)
        self.assertEqual(self.sender.call_count, 2)
        self.assertIn("Review loads work again", self.alert(1))
        self.assertEqual(faults.failed_sources(), set())

    def test_secret_scan_alert_limits_the_finding_to_file_line_and_rule(self) -> None:
        fake = "made-up-secret-value"
        finding = {"File": "folder/settings.toml", "StartLine": 19, "RuleID": "test-token",
                   "Secret": fake, "Match": f"token={fake}", "Line": f"private_key={fake}"}
        _ = self.report_failure("Gitleaks secret scan report: " + json.dumps([finding]), "scan")
        self.assertIn("folder/settings.toml:19: test-token", self.alert(0))
        self.assertNotIn(fake, self.alert(0))
        self.assertNotIn("private_key", self.alert(0))

    def test_report_names_the_recipient_after_a_duty_move(self) -> None:
        first = self.report_failure("The save failed.", "same")
        replacement = duty_holder_fixture(staff.Duty.SAVE_FAULTS, "replacement")
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((replacement,))):
            again = self.report_failure("The save failed.", "same", 1)
        self.assertEqual(first, {"save_fault": "Save failed at Jun 03, 2026, 08:00 EDT; sent to receiver",
                                 "alert_pending": False})
        self.assertEqual(again, {"save_fault": "Save failed at Jun 03, 2026, 08:00 EDT; sent to receiver",
                                 "alert_pending": False})
        self.sender.assert_called_once()

    def test_missing_duty_holder_shows_the_absence(self) -> None:
        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(())),
              self.assertLogs(faults.__name__, level="WARNING") as log):
            notice = self.report_failure("The save failed.", "first", page=faults.SavePage.STUDIO)
        self.assertEqual(notice, {"save_fault": "Save failed at Jun 03, 2026, 08:00 EDT. "
                                               + "No one holds the save-faults duty.",
                                  "alert_pending": True})
        self.sender.assert_not_called()
        self.assertIn("agents duty move save-faults", log.output[0])

    def test_switch_stops_first_alerts_and_clears(self) -> None:
        _ = self.report_failure("The save failed.", "review")
        with patch.object(switch, "allowed", return_value=False) as allowed:
            _ = self.report_failure("The Studio save failed.", "studio", page=faults.SavePage.STUDIO)
            faults.save_succeeded(faults.SavePage.REVIEW, now=NOW)
        self.assertIsInstance(allowed, Mock)
        allowed.assert_called_with(faults.SAVE_FAULT_ALERT)
        faults.recover_pending_alerts(now=NOW + timedelta(days=1))
        self.sender.assert_called_once()

    def test_disabled_alert_does_not_return_when_the_switch_opens(self) -> None:
        with patch.object(switch, "allowed", return_value=False):
            result = self.report_failure("offline", "a")
        self.assertEqual(result, {"save_fault": "Save failed at Jun 03, 2026, 08:00 EDT. " + faults.DISABLED,
                                  "alert_pending": False})
        faults.recover_pending_alerts(now=NOW + timedelta(minutes=1))
        self.assertEqual(self.report_failure("offline", "a", 1), result)
        self.sender.assert_not_called()
        _ = self.report_failure("offline", "b", 2)
        self.sender.assert_called_once()

    def test_retries_use_the_same_interval_after_each_failure(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "unrouted_alert_retry_seconds=45\n")
        self.sender.side_effect = OSError("offline")
        with self.assertLogs(faults.__name__):
            _ = self.report_failure("offline", "a")
            for count, seconds in enumerate((45, 90, 135, 180, 225, 270), 1):
                faults.recover_pending_alerts(now=NOW + timedelta(seconds=seconds - 1))
                self.assertEqual(self.sender.call_count, count)
                faults.recover_pending_alerts(now=NOW + timedelta(seconds=seconds))
                self.assertEqual(self.sender.call_count, count + 1)

    def test_timed_out_send_stays_pending_and_retries_with_the_same_key(self) -> None:
        self.sender.side_effect = subprocess.TimeoutExpired(["send"], 15)
        with self.assertLogs(faults.__name__):
            first = self.report_failure("offline", "a")
        self.assertEqual(first, {"save_fault": "Save failed at Jun 03, 2026, 08:00 EDT. " + faults.PENDING,
                                 "alert_pending": True})
        self.sender.side_effect = None
        faults.recover_pending_alerts(now=NOW + timedelta(minutes=1))
        keys = [cast(str, call.kwargs["key"]) for call in self.sender.call_args_list]
        self.assertEqual(len(keys), 2)
        self.assertEqual(keys[0], keys[1])
        self.assertTrue(keys[0].startswith("review-save-fault:Review:"))
        self.assertEqual(self.alert(0), self.alert(1))
        faults.recover_pending_alerts(now=NOW + timedelta(minutes=2))
        self.assertEqual(self.sender.call_count, 2)

    def test_fault_that_works_again_before_its_first_alert_sends_one_line(self) -> None:
        self.sender.side_effect = OSError("offline")
        with self.assertLogs(faults.__name__):
            _ = self.report_failure("offline", "a")
        faults.save_succeeded(faults.SavePage.REVIEW, now=NOW + timedelta(minutes=3))
        self.sender.side_effect = None
        faults.recover_pending_alerts(now=NOW + timedelta(minutes=4))
        faults.recover_pending_alerts(now=NOW + timedelta(minutes=5))
        self.assertEqual(self.sender.call_count, 2)
        self.assertEqual(self.alert(1),
                         "Review save failed at Jun 03, 2026, 08:00 EDT. It works again since Jun 03, 2026, 08:03 EDT.")
        self.assertTrue(cast(str, self.sender.call_args_list[1].kwargs["key"]).endswith(":cleared"))
        _ = self.report_failure("offline", "b", 6)
        self.assertEqual(self.sender.call_count, 3)
        self.assertIn("First look for an open List item", self.alert(2))

    def test_a_keyed_send_takes_a_skip_as_an_earlier_accepted_copy(self) -> None:
        skipped = subprocess.CompletedProcess(["send"], 0, "SKIPPED: key already sent\n", "")
        run = Mock(return_value=skipped)
        with patch.object(session_send, "subprocess", Mock(run=run)):
            REAL_SEND("staff:x", "review_save_bug", "text", key="review-save-fault:Review:g:0")
            with self.assertRaises(RuntimeError):
                REAL_SEND("staff:x", "review_save_bug", "text")
        command = cast(list[str], run.call_args_list[0].args[0])
        self.assertEqual(command[command.index("--key") + 1], "review-save-fault:Review:g:0")
        self.assertIn("--once-per-key", command)
        self.assertNotIn("--key", cast(list[str], run.call_args_list[1].args[0]))

    def report_to_real_sender(self, state: dict[str, str]) -> tuple[Mock, faults.SaveNotice | None, str]:
        """Report a load fault, a save fault and one message outside a test run with a fake transport."""
        run = Mock(return_value=subprocess.CompletedProcess(["send"], 0, "SENT: delivered\n", ""))
        environment = {name: value for name, value in os.environ.items() if name != showrunner_state.STATE_ROOT_ENV}
        with (patch.dict(os.environ, {**environment, **state}, clear=True),
              patch.object(showrunner_state, "active_test_run_folder", return_value=None),
              patch.object(unrouted_alert, "send_message", REAL_SEND),
              patch.object(session_send, "subprocess", Mock(run=run, CompletedProcess=subprocess.CompletedProcess))):
            faults.file_source_failure("/tmp/first.md", "Bad frontmatter.", now=NOW)
            notice = self.report_failure("The save failed.", "first")
            faults.recover_pending_alerts(now=NOW + timedelta(days=1))
            _, error = unrouted_alert.message_outcome("session:fixture", "nate", "A message to an agent.", "--key", "k")
        return run, notice, error

    def test_the_live_console_sends_each_alert_and_message(self) -> None:
        run, notice, _ = self.report_to_real_sender({})
        words = [cast(str, call.kwargs["input"]) for call in run.call_args_list]
        self.assertEqual(len(words), 3)
        self.assertTrue(words[0].startswith(faults.LOAD_TITLE))
        self.assertTrue(words[1].startswith("Review save failed"))
        self.assertEqual(words[2], "A message to an agent.")
        assert notice is not None
        self.assertFalse(notice["alert_pending"])

    def test_a_server_on_a_list_copy_keeps_the_fault_and_sends_nothing(self) -> None:
        session_send.report_record_copy.cache_clear()
        with tempfile.TemporaryDirectory() as copy, self.assertLogs(level="WARNING") as log:
            run, notice, error = self.report_to_real_sender({showrunner_state.STATE_ROOT_ENV: copy})
        run.assert_not_called()
        self.assertEqual(log.output, [f"WARNING:{session_send.__name__}:{session_send.RECORD_COPY_REFUSAL}"])
        self.assertEqual(error, f"REFUSED: {session_send.RECORD_COPY_REFUSAL}")
        self.assertEqual(faults.failed_sources(), {"/tmp/first.md"})
        assert notice is not None
        self.assertIn(faults.DISABLED, notice["save_fault"])
        self.assertFalse(notice["alert_pending"])

    def test_success_cancels_the_pending_return_of_a_fault(self) -> None:
        _ = self.report_failure("offline", "a")
        faults.save_succeeded(faults.SavePage.REVIEW, now=NOW)
        self.sender.side_effect = OSError("offline")
        with self.assertLogs(faults.__name__):
            _ = self.report_failure("offline", "b", 1)
        self.assertIn("fails again", self.alert(2))
        self.sender.side_effect = None
        faults.save_succeeded(faults.SavePage.REVIEW, now=NOW + timedelta(seconds=90))
        faults.recover_pending_alerts(now=NOW + timedelta(minutes=3))
        self.assertEqual(self.sender.call_count, 3)

    def test_failed_send_retries_outside_the_lock_and_delivery_starts_the_interval(self) -> None:
        def unavailable(*_args: object, **_kwargs: object) -> None:
            lock = record_store.state_root() / ".review-save-faults" / "state.lock"
            self.assertIs(file_lock.probe_existing_exclusive(lock), file_lock.LockAvailability.AVAILABLE)
            raise OSError("offline")

        self.sender.side_effect = unavailable
        with self.assertLogs(faults.__name__):
            first = self.report_failure("offline", "a")
            faults.recover_pending_alerts(now=NOW + timedelta(minutes=1))
        self.assertEqual(first, {"save_fault": "Save failed at Jun 03, 2026, 08:00 EDT. " + faults.UNSENT,
                                 "alert_pending": True})
        self.sender.side_effect = None
        faults.recover_pending_alerts(now=NOW + timedelta(seconds=119))
        self.assertEqual(self.sender.call_count, 2)
        faults.recover_pending_alerts(now=NOW + timedelta(minutes=2))
        self.assertEqual(self.sender.call_count, 3)
        self.assertEqual(self.alert(0), self.alert(2))
        _ = self.report_failure("offline", "b", 10)
        self.assertEqual(self.sender.call_count, 3)
        _ = self.report_failure("offline", "c", 12)
        self.assertIn("2 more since Jun 03, 2026, 08:02 EDT", self.alert(3))

    def test_failed_clear_retries_once_after_delivery_returns(self) -> None:
        _ = self.report_failure("offline", "a")
        self.sender.side_effect = OSError("offline")
        with self.assertLogs(faults.__name__):
            faults.save_succeeded(faults.SavePage.REVIEW, now=NOW)
        self.sender.side_effect = None
        faults.recover_pending_alerts(now=NOW + timedelta(minutes=1))
        faults.recover_pending_alerts(now=NOW + timedelta(minutes=2))
        self.assertEqual(self.sender.call_count, 3)
        self.assertEqual(self.alert(1), self.alert(2))

    def test_new_failure_during_clear_after_repeat_interval_keeps_its_own_interval(self) -> None:
        def fail_again(*_args: object, **_kwargs: object) -> None:
            self.sender.side_effect = None
            _ = self.report_failure("offline", "b", 11)

        _ = self.report_failure("offline", "a")
        self.sender.side_effect = fail_again
        faults.save_succeeded(faults.SavePage.REVIEW, now=NOW + timedelta(minutes=11))
        self.assertEqual(self.sender.call_count, 3)
        self.assertIn("Review saves work again", self.alert(1))
        self.assertIn("First look for an open List item", self.alert(2))
        _ = self.report_failure("offline", "c", 21)
        self.assertEqual(self.sender.call_count, 4)
        self.assertIn("still failing, 1 more since Jun 03, 2026, 08:11 EDT", self.alert(3))

    def test_clear_during_send_uses_the_success_time(self) -> None:
        def succeed(*_args: object, **_kwargs: object) -> None:
            self.sender.side_effect = None
            faults.save_succeeded(faults.SavePage.REVIEW, now=NOW + timedelta(minutes=3))

        self.sender.side_effect = succeed
        self.assertIsNone(self.report_failure("offline", "a"))
        self.assertEqual(self.alert(1), "Review saves work again since Jun 03, 2026, 08:03 EDT.")

    def test_studio_alert_names_the_list_card(self) -> None:
        _ = faults.save_failed(faults.SavePage.STUDIO, "keeper/L2878", "offline", "a", now=NOW)
        self.assertIn("Card: keeper/L2878.", self.alert(0))

    def test_a_console_page_alert_names_the_page_and_no_card(self) -> None:
        notice = faults.save_failed(faults.SavePage.ACCOUNTS, "", "Not saved: HTTP 503", "a", now=NOW)
        self.assertEqual(notice, {"save_fault": "Save failed at Jun 03, 2026, 08:00 EDT; sent to receiver",
                                  "alert_pending": False})
        self.assertIn("Page: Accounts.", self.alert(0))
        self.assertNotIn("Card:", self.alert(0))

    def test_load_names_the_stage_source_and_error_class_only(self) -> None:
        error = PermissionError(13, "private value")
        sources = review_items.ReviewSourceStamps(faults.file_source_failure)
        with patch.object(review_items, "state_root", return_value=record_store.state_root()):
            sources.skipped(Path("/tmp/item.md"), "C1", error, stage="details")
        self.assertIn("The source could not be read.", self.alert(0))
        self.assertIn("Source: /tmp/item.md (C1). Stage: details. Error: PermissionError.", self.alert(0))
        self.assertNotIn("private value", self.alert(0))
        self.assertNotIn("report is unreadable", self.alert(0))

    def test_load_names_the_machine_that_staff_did_not_reach(self) -> None:
        sources = review_items.ReviewSourceStamps(faults.file_source_failure)
        with patch.object(review_items, "state_root", return_value=record_store.state_root()):
            sources.skipped(Path("/tmp/hana.md"), "C144", staff.StaffUnreachable("natedev"), stage="change assignment")
        self.assertIn("Stage: change assignment. Error: StaffUnreachable.", self.alert(0))
        self.assertIn("natedev not reached.", self.alert(0))
        self.assertNotIn("Check the failed operation on the page.", self.alert(0))

    def test_damaged_state_does_not_stop_a_save_or_a_new_alert(self) -> None:
        root = record_store.state_root() / ".review-save-faults"
        root.mkdir()
        for raw in ("{", "{}", '{"faults":{"Review":{"generation":[]}},"attempts":{"bad":null}}'):
            _ = (root / "state.json").write_text(raw)
            faults.save_succeeded(faults.SavePage.REVIEW, now=NOW)
            _ = self.report_failure("failed", "first")
        self.assertEqual(self.sender.call_count, 3)

    def test_unavailable_staff_and_console_fallback(self) -> None:
        with patch.object(staff, "snapshot", side_effect=OSError("offline")), self.assertLogs(faults.__name__):
            result = self.report_failure("failed", "first")
        self.assertEqual(result, {"save_fault": "Save failed at Jun 03, 2026, 08:00 EDT. " + faults.UNSENT,
                                  "alert_pending": True})
        fallback = duty_alert.Recipient(self.holder.id, staff.Duty.SAVE_FAULTS)
        with patch.object(duty_alert, "recipient", return_value=fallback), self.assertLogs(faults.__name__):
            faults.recover_pending_alerts(now=NOW + timedelta(minutes=1))
            notice = self.report_failure("failed", "second", 10)
        self.assertIn("agents duty move save-faults --to STAFF", self.alert(0))
        self.assertEqual(notice, {"save_fault": "Save failed at Jun 03, 2026, 08:10 EDT. " + faults.MISSING_SENT,
                                  "alert_pending": False})

    def test_absent_snapshot_source_stays_open_until_review_stops_reading_it(self) -> None:
        source = record_store.state_root() / "missing.md"
        source.touch()
        prepared = ((source, self.holder.id),)
        source.unlink()

        def read(minutes: int) -> None:
            when = NOW + timedelta(minutes=minutes)
            def report(label: str, reason: str, error: Exception, path: Path) -> None:
                faults.file_source_failure(label, reason, error, path, now=when, snapshot=True)

            sources = review_items.ReviewSourceStamps(report)
            with patch.object(review_items, "state_root", return_value=record_store.state_root()):
                _ = review_items.efficiency_items(staff.snapshot(), (), zone=ZoneInfo("UTC"), sources=sources,
                                                  prepared_ledgers=prepared)
            faults.finish_snapshot(sources.failed_reads, when.timestamp())
            faults.recover_pending_alerts(now=when + timedelta(seconds=60))
            self.assertEqual(faults.failed_sources(), {str(source)})

        read(0)
        read(2)
        self.sender.assert_called_once()
        read(10)
        self.assertEqual(self.sender.call_count, 2)
        self.assertEqual(self.alert(1), f"Review could not load a file\nPage: Review. Source: {source}. "
                         + "Stage: read. Error: FileNotFoundError.\nTime: Jun 03, 2026, 08:10 EDT\n"
                         + "The source could not be read.\n\nThe load is still failing, 1 more since "
                         + "Jun 03, 2026, 08:00 EDT. Do not make a second List item.")
        faults.finish_snapshot(set(), (NOW + timedelta(minutes=12)).timestamp())
        self.assertEqual(faults.failed_sources(), set())
        self.assertEqual(self.sender.call_count, 3)

    def test_disabled_switch_drops_a_saved_retry(self) -> None:
        self.sender.side_effect = OSError("offline")
        with self.assertLogs(faults.__name__):
            _ = self.report_failure("offline", "a")
        self.sender.side_effect = None
        with patch.object(switch, "allowed", return_value=False):
            faults.recover_pending_alerts(now=NOW + timedelta(seconds=5))
        faults.recover_pending_alerts(now=NOW + timedelta(minutes=2))
        self.assertEqual(self.report_failure("offline", "a", 2), {
            "save_fault": "Save failed at Jun 03, 2026, 08:00 EDT. The alert is off.", "alert_pending": False})
        self.sender.assert_called_once()

    def test_load_reports_the_next_failure_after_the_switch_returns(self) -> None:
        path = record_store.state_root() / "source.md"
        path.touch()
        faults.file_source_failure(str(path), "offline", path=path, now=NOW)
        faults.source_loaded(str(path), now=NOW)
        with patch.object(switch, "allowed", return_value=False):
            faults.file_source_failure(str(path), "offline", path=path, now=NOW)
            with patch.object(file_lock, "exclusive", side_effect=AssertionError("duplicate write")):
                faults.file_source_failure(str(path), "offline", path=path, now=NOW)
        faults.recover_pending_alerts(now=NOW + timedelta(minutes=1))
        self.assertEqual(self.sender.call_count, 2)
        faults.file_source_failure(str(path), "offline", path=path, now=NOW + timedelta(minutes=2))
        self.assertEqual(self.sender.call_count, 3)
        self.assertEqual(self.alert(2), f"Review could not load a file\nPage: Review. Source: {path}. "
                         + "Stage: read. Error: Read error.\nTime: Jun 03, 2026, 08:02 EDT\n"
                         + "Check the failed operation on the page.\n\nThe load fails again. Do not make a second List item.")

    def test_the_alert_names_the_question_and_the_action(self) -> None:
        key = "question/01a18dbb-7e8f-7641-b3dd-bb2071ab9d7a/L936.md"
        _ = faults.save_failed(faults.SavePage.REVIEW, key, "offline", "a", action="answer", now=NOW)
        self.assertIn(f"Page: Review. Card: {key}. Action: answer.", self.alert(0))
        _ = faults.save_failed(faults.SavePage.STUDIO, "question/a b/L1.md", "gone", "b", action="Answer <b>", now=NOW)
        self.assertIn("Card: unavailable.", self.alert(1))
        self.assertNotIn("Action:", self.alert(1))

    def test_save_succeeds_during_the_return_alert(self) -> None:
        _ = self.report_failure("offline", "a")
        faults.save_succeeded(faults.SavePage.REVIEW, now=NOW)

        def succeed(*_args: object, **_kwargs: object) -> None:
            self.sender.side_effect = None
            faults.save_succeeded(faults.SavePage.REVIEW, now=NOW + timedelta(minutes=2))

        self.sender.side_effect = succeed
        self.assertIsNone(self.report_failure("offline", "b", 1))
        self.assertEqual(self.alert(2), "Review save failed\nPage: Review. Card: unavailable.\n"
                         + "Time: Jun 03, 2026, 08:01 EDT\nCheck the failed operation on the page.\n\n"
                         + "The save fails again. Do not make a second List item.")
        self.assertEqual(self.alert(3), "Review saves work again since Jun 03, 2026, 08:02 EDT.")
        _ = self.report_failure("offline", "c", 3)
        self.assertEqual(self.sender.call_count, 4)

    def test_unreadable_folder_keeps_the_failure_of_its_file(self) -> None:
        folder = record_store.state_root() / "records"
        folder.mkdir()
        path = folder / "item.md"
        path.touch()

        def report(label: str, reason: str, error: Exception, source: Path) -> None:
            faults.file_source_failure(label, reason, error, source, snapshot=True, now=NOW)

        with patch.object(review_items, "state_root", return_value=record_store.state_root()):
            sources = review_items.ReviewSourceStamps(report, recover_failures=True)
            sources.skipped(path, "", PermissionError("unreadable"))
            blocked = review_items.ReviewSourceStamps(report, recover_failures=True)
            with patch.object(Path, "iterdir", side_effect=PermissionError("unreadable")):
                self.assertEqual(list(blocked.record_files(folder)), [])
            faults.finish_snapshot(blocked.failed_reads, NOW.timestamp() + 1)
            self.assertEqual(faults.failed_sources(), {str(folder), str(path)})
            fresh = review_items.ReviewSourceStamps(report, recover_failures=True)
            self.assertEqual(list(fresh.record_files(folder)), [path])
            self.assertEqual(faults.failed_sources(), {str(path)})
            self.sender.assert_called_once()

    def test_old_sources_clear_only_after_a_read_or_removal(self) -> None:
        source = record_store.state_root() / "broken.md"
        source.touch()
        label = f"details: {source}"
        faults.file_source_failure(label, "unreadable", path=source, now=NOW)
        with patch.object(file_lock, "exclusive", side_effect=AssertionError("duplicate read")):
            faults.file_source_failure(label, "unreadable", path=source, now=NOW)
        faults.file_source_failure("other", "unreadable", now=NOW)
        later = NOW + timedelta(days=30)
        faults.source_loaded("other", now=later)
        faults.recover_pending_alerts(now=later)
        self.assertEqual(faults.failed_sources(), {label})
        self.sender.assert_called_once()
        source.unlink()
        faults.recover_pending_alerts(now=later)
        self.assertEqual(faults.failed_sources(), set())
        self.assertIn("Review loads work again", self.alert(1))

    def test_secret_values_never_reach_the_send_argument(self) -> None:
        fake = "made-up-secret-value"
        report = json.dumps([{"File": "settings.toml", "StartLine": 19, "RuleID": "test-token",
                              "Secret": fake, "Match": fake, "Line": fake}])
        completed = subprocess.CompletedProcess(["send"], 0, "SENT: fixture\n", "")
        run = Mock(return_value=completed)
        with (patch.object(unrouted_alert, "send_message", REAL_SEND),
              patch.object(session_send, "subprocess", Mock(run=run))):
            _ = self.report_failure(report, "scan")
            _ = self.report_failure("Delivery failed: " + fake, "delivery", 10)
            faults.file_source_failure("https://user:" + fake + "@host", "Git stderr " + fake, now=NOW)
            _ = self.report_failure("browser " + fake, "browser", 20)
        self.assertEqual(run.call_count, 4)
        for call in run.call_args_list:
            command = cast(list[str], call.args[0])
            message = cast(str, call.kwargs["input"])
            self.assertNotIn(fake, message)
            self.assertNotIn(fake, " ".join(command))
        self.assertIn("settings.toml:19: test-token", str(run.call_args_list[0]))
