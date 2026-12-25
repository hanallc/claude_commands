"""Forecast reminders from saved weekly readings."""

from __future__ import annotations

import json
import os
import socket
import subprocess
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import StringIO
from threading import Event
from typing import Never, cast, final, override
from unittest import mock

from scripts.accounts import accounts, moves, next_moves, refusals, role_map
from scripts.accounts.move_test_support import write_claude_move_credentials
from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import write_registry
from scripts.lint.memory_test_support import write_config_fixture
from scripts.notify import push_texts, pushover, review, silence
from scripts.notify.user_action import ActionRequired
from scripts.review_links import accounts_page
from scripts.whoami import agent_notes
from scripts.whoami import agent_accounts, note_file, quota_alert, quota_alert_test_support as support, run_out, usage_store
from scripts.whoami.account_test_support import store_usage

setUpModule = support.setUpModule


@contextmanager
def weekly_sender(
    outcome: subprocess.CompletedProcess[str] | subprocess.TimeoutExpired | OSError,
) -> Generator[None]:
    communicate = mock.Mock()
    kill = mock.Mock()
    process = mock.MagicMock(spec=subprocess.Popen, communicate=communicate, kill=kill)
    process.__enter__ = mock.Mock(return_value=process)
    if isinstance(outcome, subprocess.CompletedProcess):
        process.returncode = outcome.returncode
        communicate.return_value = outcome.stdout, outcome.stderr
    else:
        communicate.side_effect = outcome
    with mock.patch.object(subprocess, "Popen", return_value=process):
        yield
    communicate.assert_called_once()
    if not isinstance(outcome, subprocess.CompletedProcess):
        kill.assert_called_once()


@final
class ClaudeExpiryTests(support.SeededQuotaReminderFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.now = datetime(2026, 11, 21, 22, tzinfo=timezone.utc)
        self.resets = (self.now + timedelta(days=2)).isoformat()
        _ = self.enterContext(mock.patch.object(run_out, "READINGS_LOG", self.root / "readings.jsonl"))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "USER_ZONE": "America/New_York", "NOTIFY_STATE_DIR": str(self.root / "notify"),
        })))
        with conf.path("showrunners").open("a", encoding="utf-8") as config:
            # Give the old lead and repeat rules valid settings for the regression checks.
            _ = config.write("\n# whole: 1..100\nclaude_expiry.alert_percent=10\n"
                             + "\n# whole: 1..168\nclaude_expiry.alert_hours=12\n"
                             + "\n# whole: 1..168\nclaude_expiry.repeat_hours=2\n")

    def check(self, at: datetime, *, left: float = 10, reset: str = "", rate: float = 1) -> None:
        self.save_rates(at, {"claude2": rate}, left=left)
        _ = self.alert([self.note("claude2.md", "active", str(left), reset, login="claude2@example.invalid")], at)

    def save_rates(self, at: datetime, rates: dict[str, float], *, left: float = 10) -> None:
        rows = [json.dumps({"account": label, "at": (at - timedelta(minutes=step * 10)).isoformat(),
                            "remaining": left + step * rate / 6})
                for label, rate in rates.items() for step in range(12, -1, -1)]
        _ = run_out.READINGS_LOG.write_text("\n".join(rows) + "\n", encoding="utf-8")

    def recorded_note(self, at: datetime, left: float, reset: str | None = None) -> note_file.Note:
        path = self.note("claude2.md", "active", f"{left:g}", reset).path
        text = path.read_text(encoding="utf-8")
        updated = text.replace("weekly_remaining_usage:",
                               f"weekly_usage_checked_at: {at.isoformat()}\nweekly_remaining_usage:")
        _ = path.write_text(updated, encoding="utf-8")
        note = note_file.read_note(path)
        assert isinstance(note, note_file.Note)
        return note

    def expiry_accounts(self) -> list[str]:
        return [push.values["account"] for push in self.noted if push.id == "quota.claude_expiry"]

    def test_imminent_expiry_push_names_the_account_time_and_action(self) -> None:
        self.check(self.now)

        self.assertEqual(self.expiry_accounts(), ["claude2"])
        self.assertEqual((self.noted[0].title, self.noted[0].body), ("claude2 (units) runs out Sun 03:00", ""))
        self.assertIsInstance(self.noted[0].action, ActionRequired)
        assert isinstance(self.noted[0].action, ActionRequired)
        self.assertEqual(self.noted[0].action.text, "Move it on the Accounts page.")
        self.assertEqual((self.sent, self.pushed), ([], []))

    def test_push_names_the_roles_as_the_accounts_page_does(self) -> None:
        self.assertEqual(quota_alert.push_roles(("producer", "unit", "unit directors")), "units, producers")
        self.assertEqual(quota_alert.push_roles(()), "")
        self.assertEqual(push_texts.render("quota.claude_expiry", account="claude4", roles="units, producers",
                                           empty_at="18:59").title, "claude4 (units, producers) runs out 18:59")
        self.assertEqual(push_texts.render("quota.claude_expiry", account="claude4", roles="",
                                           empty_at="18:59").title, "claude4 runs out 18:59")

    def test_expiry_push_starts_at_ten_percent_weekly_remaining(self) -> None:
        self.check(self.now, left=10.01)
        self.assertEqual(self.expiry_accounts(), [])

        self.check(self.now + timedelta(minutes=2))
        self.assertEqual(self.expiry_accounts(), ["claude2"])

    def test_expiry_push_does_not_repeat_during_the_weekly_period(self) -> None:
        clock = mock.Mock(return_value=self.now)
        with mock.patch.object(quota_alert, "datetime", wraps=datetime, now=clock):
            self.check(self.now)
            self.assertEqual(self.expiry_accounts(), ["claude2"])
            for elapsed in (timedelta(hours=2, seconds=-1), timedelta(hours=2), timedelta(days=1)):
                with self.subTest(elapsed=elapsed):
                    at = self.now + elapsed
                    clock.return_value = at
                    self.check(at, left=8)
                    self.assertEqual(self.expiry_accounts(), ["claude2"])

    def test_reset_correction_does_not_start_a_weekly_period(self) -> None:
        self.check(self.now)
        self.assertEqual(self.expiry_accounts(), ["claude2"])
        reset = datetime.fromisoformat(self.resets)

        self.check(self.now + timedelta(minutes=2), reset=(reset + timedelta(seconds=1)).isoformat())
        self.assertEqual(self.expiry_accounts(), ["claude2"])

        self.check(reset, reset=(reset + run_out.WEEK).isoformat())
        self.assertEqual(self.expiry_accounts(), ["claude2", "claude2"])

    def test_later_reset_correction_does_not_allow_a_second_push(self) -> None:
        saved_reset = datetime.fromisoformat(self.resets).replace(hour=12)
        self.check(self.now, reset=saved_reset.isoformat())
        self.assertEqual(self.expiry_accounts(), ["claude2"])

        corrected_reset = saved_reset + timedelta(hours=1)
        self.check(saved_reset + timedelta(minutes=5), reset=corrected_reset.isoformat(), rate=20)

        self.assertEqual(self.expiry_accounts(), ["claude2"])

    def test_early_refill_allows_a_push_before_the_saved_reset(self) -> None:
        saved_reset = datetime.fromisoformat(self.resets).replace(hour=12)
        self.check(self.now, reset=saved_reset.isoformat())
        self.assertEqual(self.expiry_accounts(), ["claude2"])

        refill = saved_reset - timedelta(hours=2)
        check_at = refill + timedelta(hours=1, minutes=45)
        readings = [json.dumps({"account": "claude2", "at": (refill + timedelta(minutes=15 * step)).isoformat(),
                                "remaining": left})
                    for step, left in enumerate((100, 85, 70, 55, 40, 30, 20, 10))]
        _ = run_out.READINGS_LOG.write_text("\n".join(readings) + "\n", encoding="utf-8")
        _ = self.alert([self.note("claude2.md", "active", "10", (refill + run_out.WEEK).isoformat())], check_at)

        self.assertEqual(self.expiry_accounts(), ["claude2", "claude2"])

    def test_failed_push_after_early_refill_keeps_the_old_period_record(self) -> None:
        saved_reset = datetime.fromisoformat(self.resets).replace(hour=12)
        self.check(self.now, reset=saved_reset.isoformat())
        with quota_alert.state_file() as state:
            previous = state.get("claude_expiry", {})["claude2"]

        refill = saved_reset - timedelta(hours=2)
        check_at = refill + timedelta(hours=1, minutes=45)
        with mock.patch.object(quota_alert, "tell_user", return_value=quota_alert.PushFailed("sender unavailable")) as sender:
            self.check(check_at, reset=(refill + run_out.WEEK).isoformat(), rate=20)
        sender.assert_called_once()

        self.check(check_at + timedelta(minutes=2), left=1, reset=saved_reset.isoformat(), rate=20)
        self.assertEqual(self.expiry_accounts(), ["claude2"])
        with quota_alert.state_file() as state:
            self.assertEqual(state.get("claude_expiry", {})["claude2"], previous)

    def test_overlapping_expiry_checks_skip_only_the_account_sending(self) -> None:
        reset = datetime.fromisoformat(self.resets)
        check_at = reset - timedelta(minutes=15)
        next_reset = reset - timedelta(hours=2) + run_out.WEEK
        self.save_rates(check_at, {"claude2": 30, "claude3": 30}, left=5)
        _ = self.enterContext(mock.patch.object(quota_alert, "token_alerts", return_value=[]))
        older = self.note("claude2.md", "active", "5", reset.isoformat())
        newer = self.note("claude2.md", "active", "5", next_reset.isoformat())
        other = self.note("claude3.md", "active", "5", reset.isoformat())

        def check_during_delivery(push: push_texts.RenderedPush) -> quota_alert.PushDelivery:
            with mock.patch.object(quota_alert, "tell_user", new=self.tell_user):
                self.assertEqual(self.alert([newer], check_at), [])
                self.assertEqual(self.alert([other], check_at), ["quota Claude expiry claude3 -> user: sent"])
            return self.tell_user(push)

        with mock.patch.object(quota_alert, "tell_user", side_effect=check_during_delivery):
            self.assertEqual(self.alert([older], check_at), ["quota Claude expiry claude2 -> user: sent"])

        self.assertEqual(self.alert([newer], check_at + timedelta(minutes=1)),
                         ["quota Claude expiry claude2 -> user: sent"])

    def test_two_sender_launch_failures_leave_the_older_reset_available(self) -> None:
        reset = datetime.fromisoformat(self.resets)
        check_at = reset - timedelta(minutes=15)
        next_reset = reset - timedelta(hours=2) + run_out.WEEK
        self.save_rates(check_at, {"claude2": 30}, left=5)
        _ = self.enterContext(mock.patch.object(quota_alert, "token_alerts", return_value=[]))
        older = self.note("claude2.md", "active", "5", reset.isoformat())
        newer = self.note("claude2.md", "active", "5", next_reset.isoformat())
        older_launch_started, fail_older_launch = Event(), Event()
        failure = ["quota Claude expiry claude2 -> user: not delivered: fixture sender unavailable"]

        def fail_launch(*arguments: object, **options: object) -> Never:
            del arguments, options
            if older_launch_started.is_set():
                fail_older_launch.set()
                self.assertEqual(older_check.result(timeout=TEST_HANG_GUARD_SECS), failure)
            else:
                older_launch_started.set()
                self.assertTrue(fail_older_launch.wait(timeout=TEST_HANG_GUARD_SECS))
            raise FileNotFoundError("fixture sender unavailable")

        with (mock.patch.object(quota_alert, "tell_user", new=support.REAL_TELL_USER),
              mock.patch.object(subprocess, "Popen", side_effect=fail_launch) as launch,
              ThreadPoolExecutor(max_workers=1) as pool):
            older_check = pool.submit(self.alert, [older], check_at)
            try:
                self.assertTrue(older_launch_started.wait(timeout=TEST_HANG_GUARD_SECS))
                newer_log = self.alert([newer], check_at)
            finally:
                fail_older_launch.set()
            self.assertEqual(older_check.result(timeout=TEST_HANG_GUARD_SECS), failure)
            if not newer_log:
                newer_log = self.alert([newer], check_at)
            self.assertEqual(newer_log, failure)
        self.assertEqual(launch.call_count, 2)

        self.assertEqual(self.alert([older], check_at + timedelta(minutes=1)),
                         ["quota Claude expiry claude2 -> user: sent"])

    def test_expiry_push_can_forecast_more_than_twelve_hours_ahead(self) -> None:
        self.check(self.now, left=10, rate=0.5)

        self.assertEqual(self.expiry_accounts(), ["claude2"])
        self.assertEqual(self.noted[0].values["empty_at"], "Sun 13:00")

    def test_expiry_push_can_send_again_after_the_weekly_reset(self) -> None:
        self.check(self.now)
        self.assertEqual(self.expiry_accounts(), ["claude2"])

        reset = datetime.fromisoformat(self.resets)
        self.check(reset + timedelta(hours=2), left=8, reset=(reset + run_out.WEEK).isoformat())

        self.assertEqual(self.expiry_accounts(), ["claude2", "claude2"])

    def test_existing_delivery_counts_for_its_weekly_period(self) -> None:
        _ = quota_alert.STATE.write_text(json.dumps({"claude_expiry": {"claude2": {
            "weekly_reset": self.resets,
            "delivered_at": (self.now - timedelta(hours=3)).isoformat(),
        }}}), encoding="utf-8")

        self.check(self.now)

        self.assertEqual(self.expiry_accounts(), [])

    def test_scheduled_move_does_not_clear_the_weekly_attempt(self) -> None:
        self.check(self.now)
        _ = next_moves.add_next_move("units", 1, "claude3")
        self.check(self.now + timedelta(hours=1), left=9)
        self.assertEqual(self.expiry_accounts(), ["claude2"])

        next_moves.remove_next_move("units", next_moves.GroupPosition(1))
        self.check(self.now + timedelta(hours=1, minutes=2), left=9)
        self.assertEqual(self.expiry_accounts(), ["claude2"])
        self.check(self.now + timedelta(hours=2), left=8)
        self.assertEqual(self.expiry_accounts(), ["claude2"])

    def test_only_the_account_with_scheduled_coverage_stays_silent(self) -> None:
        self.configure_reminder_models()
        self.save_reminder_target("claude2", 10, self.now)
        self.save_reminder_target("claude3", 80, self.now)
        _ = next_moves.add_next_move("units", 1, "claude3")
        self.save_rates(self.now, {"claude2": 2, "claude3": 2})
        _ = self.alert([self.note("claude2.md", "active", "10", login="claude2@example.invalid"),
                        self.note("claude3.md", "active", "10", login="claude3@example.invalid")])

        self.assertEqual(self.expiry_accounts(), ["claude3"])

    def producer_move_at_0603_pst(self) -> note_file.Note:
        self.now = datetime.fromisoformat("2026-12-08T06:03:00-08:00")
        self.resets = (self.now + timedelta(days=2)).isoformat()
        self.configure_reminder_models(producer="fable")
        self.save_reminder_target("claude3", 1, self.now)
        _ = next_moves.add_next_move("producers", 1, "claude6")
        note = self.note("claude3.md", "active", "1", login="claude3@example.invalid")
        _ = note.path.write_text(note.path.read_text().replace("role: unit", "role: producer"))
        producer = note_file.read_note(note.path)
        assert isinstance(producer, note_file.Note)
        self.save_rates(self.now, {"claude3": 2}, left=1)
        return producer

    def test_at_0603_pst_a_producer_move_with_fable_quota_silences_the_expiry_reminder(self) -> None:
        producer = self.producer_move_at_0603_pst()
        self.save_reminder_target("claude6", 80, self.now, fable=40)

        _ = self.alert([producer])

        self.assertEqual(self.noted, [])

    def test_a_blocked_producer_move_sends_one_move_fault_with_the_missing_fable_quota(self) -> None:
        producer = self.producer_move_at_0603_pst()
        self.save_reminder_target("claude6", 80, self.now, fable=0)
        self.move_fault.side_effect = (False, True)

        for minute in (0, 2, 4):
            _ = self.alert([producer], self.now + timedelta(minutes=minute))

        self.assertEqual(self.noted, [])
        # The low quota pass and the expiry pass share one message. A failed send is due in the next pass.
        failed, sent = self.move_fault_sends()
        self.assertEqual(failed, sent)
        fault, _key = sent
        self.assertEqual((fault.group, fault.accounts_to_leave, fault.next_account), ("producers", ("claude3",), "claude6"))
        self.assertIn("claude6: no Fable weekly quota left", fault.cause)

    def test_a_blocked_move_at_ten_percent_goes_to_the_duty_holder_and_not_to_the_phone(self) -> None:
        self.configure_reminder_models()
        self.save_reminder_target("claude6", 0, self.now)
        _ = next_moves.add_next_move("units", 1, "claude6")
        for minute in (0, 2):
            self.check(self.now + timedelta(minutes=minute))
        self.assertEqual(self.noted, [])
        (fault, _key), = self.move_fault_sends()
        self.assertIn("units → claude6: 0% left", fault.cause)

    def test_a_blocked_move_with_the_present_account_next_goes_to_the_duty_holder_and_not_to_the_phone(self) -> None:
        self.configure_reminder_models()
        _ = next_moves.add_next_move("units", 1, "claude6", fallback_targets=("claude2",))
        for minute, left in ((0, 1), (2, 0)):
            now = self.now + timedelta(minutes=minute)
            self.save_reminder_target("claude6", left, now)
            self.check(now)
        self.assertEqual(self.noted, [])
        (fault, _key), = self.move_fault_sends()
        self.assertIn("units → claude6: 1% left", fault.cause)
        self.assertIn("units → claude2: already the current account", fault.cause)

    def test_a_move_to_the_present_account_keeps_the_expiry_push_when_the_refusals_are_unreadable(self) -> None:
        self.configure_reminder_models()
        _ = next_moves.add_next_move("units", 1, "claude2")
        refusals.store_file().parent.mkdir(parents=True, exist_ok=True)
        _ = refusals.store_file().write_text("unreadable")
        self.check(self.now)
        push, = self.noted
        self.assertEqual((push.id, push.values["roles"]), ("quota.claude_expiry", "units"))

    def test_the_phone_names_only_the_groups_with_no_queued_move(self) -> None:
        self.configure_reminder_models()
        self.save_reminder_target("claude6", 0, self.now)
        _ = next_moves.add_next_move("units", 1, "claude6")
        note = self.note("claude2.md", "active", "10", login="claude2@example.invalid")
        _ = note.path.write_text(note.path.read_text().replace("role: unit", "role: [units, showrunners]"))
        note = note_file.read_note(note.path)
        assert isinstance(note, note_file.Note)
        self.save_rates(self.now, {"claude2": 1})
        _ = self.alert([note])
        push, = self.noted
        self.assertEqual((push.id, push.values["roles"]), ("quota.claude_expiry", "showrunners"))
        (fault, _key), = self.move_fault_sends()
        self.assertEqual(fault.group, "units")

    def test_saved_valid_login_covers_a_move_without_a_local_token(self) -> None:
        producer = self.producer_move_at_0603_pst()
        self.save_reminder_target("claude6", 80, self.now, fable=40)
        self.assertFalse((accounts.account_dir("claude6") / ".credentials.json").exists())

        with mock.patch.object(agent_accounts, "claude_credentials", side_effect=AssertionError("Unexpected credential read.")):
            _ = self.alert([producer])

        self.assertEqual(self.noted, [])

    def test_a_blocked_producer_move_names_the_expired_saved_login(self) -> None:
        producer = self.producer_move_at_0603_pst()
        self.save_reminder_target("claude6", 80, self.now, fable=40, login_ends_at=self.now)

        _ = self.alert([producer])

        self.assertEqual(self.noted, [])
        (fault, _key), = self.move_fault_sends()
        self.assertIn("claude6: the login expired", fault.cause)

    def test_a_passed_target_reset_covers_the_move_without_a_live_quota_read(self) -> None:
        producer = self.producer_move_at_0603_pst()
        self.save_reminder_target("claude6", 0, self.now - timedelta(minutes=20), fable=0,
                                  reset=self.now - timedelta(minutes=1))
        queue = next_moves.read_next_moves()
        saved = usage_store.store_file().read_bytes()

        with mock.patch.object(agent_accounts, "claude_live", side_effect=AssertionError("Unexpected quota read.")):
            _ = self.alert([producer])

        self.assertEqual(self.noted, [])
        self.assertEqual(next_moves.read_next_moves(), queue)
        self.assertEqual(usage_store.store_file().read_bytes(), saved)

    def test_an_unresolved_fable_refusal_blocks_the_move_of_a_mixed_family_group(self) -> None:
        self.configure_reminder_models()
        _ = write_registry(conf.path("models"), {
            "claude.families": {"sonnet": "sonnet"},
            "roles": {"unit.fixture": "claude:sonnet:high"},
        }, update=True)
        self.assertEqual(accounts.group_model_families("units"),
                         frozenset({refusals.ModelFamily("opus"), refusals.ModelFamily("sonnet")}))
        self.save_reminder_target("claude2", 1, self.now)
        self.save_reminder_target("claude6", 80, self.now)
        _ = next_moves.add_next_move("units", 1, "claude6")
        refusals.write_refusal(refusals.AccountRefusal(
            "claude", "claude6@example.invalid", refusals.FableWeeklyWindow(),
            refusals.KnownReset(self.now + timedelta(days=1)), self.now, refusals.FABLE_FAMILY))

        self.check(self.now, left=1)

        self.assertEqual(self.noted, [])
        (fault, _key), = self.move_fault_sends()
        self.assertIn("claude6: an unresolved quota refusal", fault.cause)

    def test_a_move_at_zero_percent_silences_the_run_out_reminder(self) -> None:
        self.configure_reminder_models()
        self.save_reminder_target("claude2", 1, self.now)
        self.save_reminder_target("claude6", 80, self.now)
        _ = next_moves.add_next_move("units", 0, "claude6")

        self.check(self.now, left=1, rate=2)

        self.assertEqual(self.noted, [])

    def test_an_unreadable_move_history_before_the_run_out_goes_to_the_duty_holder_and_not_to_the_phone(self) -> None:
        self.configure_reminder_models()
        entry = next_moves.add_next_move("units", 1, "claude3")
        journal = role_map.groups_file().with_name("roles.jsonl")
        _ = journal.write_text(json.dumps({"cause": "auto", "group": "units", "why": f"auto: {entry.id}"}) + "\n")
        recovery = journal.with_name(".roles.jsonl.workers")
        _ = recovery.write_bytes(b"")
        for minute in (0, 2):
            self.check(self.now + timedelta(minutes=minute))
        self.assertEqual(self.noted, [])
        (fault, _key), = self.move_fault_sends()
        self.assertEqual((fault.group, fault.accounts_to_leave), ("units", ("claude2",)))
        self.assertIn("the move history is unavailable", fault.cause)
        self.assertIn("claude2 has 10% left", fault.cause)

        recovery.unlink()
        self.check(self.now + timedelta(minutes=4))
        self.assertEqual(self.expiry_accounts(), ["claude2"])

    def test_an_unreadable_move_history_keeps_the_expiry_push_for_a_group_with_no_entry(self) -> None:
        self.configure_reminder_models()
        _ = next_moves.add_next_move("units", 1, "claude3")
        _ = role_map.groups_file().with_name("roles.jsonl").write_text("unreadable\n")
        note = self.note("claude2.md", "active", "10", login="claude2@example.invalid")
        _ = note.path.write_text(note.path.read_text().replace("role: unit", "role: [units, showrunners]"))
        note = note_file.read_note(note.path)
        assert isinstance(note, note_file.Note)
        self.save_rates(self.now, {"claude2": 1})
        _ = self.alert([note])
        push, = self.noted
        self.assertEqual((push.id, push.values["roles"]), ("quota.claude_expiry", "showrunners"))
        (fault, _key), = self.move_fault_sends()
        self.assertEqual(fault.group, "units")

    def test_an_unreadable_move_history_with_no_entry_keeps_both_pushes_and_sends_no_move_fault(self) -> None:
        self.configure_reminder_models()
        _ = role_map.groups_file().with_name("roles.jsonl").write_text("unreadable\n")

        self.check(self.now, left=1)

        self.assertCountEqual([(push.id, push.values["roles"]) for push in self.noted],
                              [("quota.claude_expiry", "units"), ("quota.claude_next_move", "units")])
        self.assertEqual(self.move_fault_sends(), [])

    def test_pending_role_history_recovery_sends_no_push_and_leaves_files_untouched(self) -> None:
        self.configure_reminder_models()
        self.save_reminder_target("claude6", 80, self.now)
        _ = next_moves.add_next_move("units", 1, "claude6")
        journal = role_map.groups_file().with_name("roles.jsonl")
        recovery = journal.with_name(".roles.jsonl.workers")
        journal_bytes = b'{"role":"workers","label":"codex1"}\n'
        recovery_bytes = b'{"role":"workers","label":"codex2"}\n'
        _ = journal.write_bytes(journal_bytes)
        _ = recovery.write_bytes(recovery_bytes)

        self.check(self.now, left=1)

        self.assertEqual(journal.read_bytes(), journal_bytes)
        self.assertEqual(recovery.read_bytes(), recovery_bytes)
        self.assertEqual(self.noted, [])
        # The low quota pass and the expiry pass share one message.
        self.assertEqual(len(self.move_fault_sends()), 1)

    def stale_reminder_target(self) -> None:
        self.configure_reminder_models()
        self.save_reminder_target("claude2", 1, self.now)
        self.save_reminder_target("claude6", 80, self.now)
        _ = next_moves.add_next_move("units", 1, "claude6")
        login = "claude6@example.invalid"
        usage = usage_store.load()[login]
        self.assertNotIn("read_outcome", usage)
        usage["weekly_read_skip"] = "stale_token"
        store_usage("Claude", login, usage)

    def test_renewal_after_the_pass_starts_prevents_both_reminders(self) -> None:
        self.stale_reminder_target()
        self.save_rates(self.now, {"claude2": 1}, left=1)
        notes = [self.note("claude2.md", "active", "1", login="claude2@example.invalid")]
        at = self.now

        def renew(label: str, **_options: object) -> accounts.LoginRenewed:
            nonlocal at
            at += timedelta(seconds=2)
            self.save_reminder_target(label, 80, at)
            return accounts.LoginRenewed()

        with (mock.patch.object(accounts, "renew_login", side_effect=renew) as probe,
              mock.patch.object(quota_alert, "_utc_now", side_effect=lambda: at)):
            _ = quota_alert.alert(notes, codex_readings=self.alert_readings(notes, self.now))

        probe.assert_called_once_with("claude6", account_config=mock.ANY)
        usage = usage_store.load()["claude6@example.invalid"]
        self.assertEqual(usage_store.latest_read_outcome(usage), agent_accounts.UsageReadOutcome.OK)
        assert "weekly" in usage
        self.assertEqual(usage["weekly"]["at"], (self.now + timedelta(seconds=2)).isoformat())
        self.assertEqual(self.noted, [])

    def test_failed_renewal_sends_a_move_fault_that_names_the_expired_login(self) -> None:
        self.stale_reminder_target()
        with mock.patch.object(accounts, "renew_login", return_value=accounts.LoginRenewalFailed("fixture")) as probe:
            self.check(self.now, left=1)
        probe.assert_called_once_with("claude6", account_config=mock.ANY)

        self.assertEqual(self.noted, [])
        (fault, _key), = self.move_fault_sends()
        self.assertIn("claude6: the last quota read found an expired login", fault.cause)

    def test_an_unreadable_move_queue_silences_both_reminders(self) -> None:
        _ = next_moves.add_next_move("units", 1, "claude6")
        _ = next_moves.next_moves_file().write_text("[", encoding="utf-8")

        self.check(self.now, left=1)

        self.assertEqual(self.noted, [])

    def test_codex_never_sends_an_expiry_push(self) -> None:
        self.save_rates(self.now, {"claude2": 2, "codex1": 2})
        _ = self.alert([self.note("claude2.md", "active", "10"), self.note("codex1.md", "active", "10")])

        self.assertEqual(self.expiry_accounts(), ["claude2"])

    def test_no_usable_rate_sends_no_expiry_push(self) -> None:
        self.save_rates(self.now, {"claude2": 2, "claude3": 0})
        _ = self.alert([self.note("claude1.md", "active", "10"), self.note("claude2.md", "active", "10"),
                        self.note("claude3.md", "active", "10")])

        self.assertEqual(self.expiry_accounts(), ["claude2"])

    def test_a_short_rise_after_refill_can_send_an_expiry_push(self) -> None:
        lookback = conf.read("accounts").whole("rate.lookback_minutes")
        readings = [run_out.Reading(self.now - timedelta(minutes=lookback), 100),
                    run_out.Reading(self.now - timedelta(minutes=10), 98),
                    run_out.Reading(self.now - timedelta(minutes=5), 89),
                    run_out.Reading(self.now, 90)]
        with mock.patch.object(run_out, "read_readings", return_value={"claude2": readings}):
            _ = self.alert([self.recorded_note(self.now, 10)])
        self.assertEqual(self.expiry_accounts(), ["claude2"])

    def test_forecast_at_or_after_reset_leaves_the_weekly_push_available(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\n")
        reset = (self.now + timedelta(minutes=90)).isoformat()
        self.check(self.now, left=9, reset=reset, rate=6)
        self.assertEqual(self.expiry_accounts(), [])
        self.check(self.now + timedelta(minutes=2), left=9, reset=reset, rate=6)
        self.assertEqual(self.expiry_accounts(), [])

        self.check(self.now + timedelta(minutes=4), left=9, reset=reset, rate=12)
        self.assertEqual(self.expiry_accounts(), ["claude2"])

    def test_forecast_after_reset_or_above_threshold_stays_silent(self) -> None:
        self.check(self.now)
        checks = ((30, 10.5, self.resets), (60, 10, (self.now + timedelta(hours=5)).isoformat()))
        for elapsed, left, reset in checks:
            with self.subTest(minutes=elapsed):
                self.check(self.now + timedelta(minutes=elapsed), left=left, reset=reset)
                self.assertEqual(len(self.expiry_accounts()), 1)
                self.check(self.now + timedelta(minutes=elapsed + 2))
                self.assertEqual(len(self.expiry_accounts()), 1)

    def test_expiry_does_not_send_at_the_168_hour_boundary(self) -> None:
        reset = (self.now + timedelta(hours=168)).isoformat()
        self.check(self.now, left=5.25, reset=reset, rate=0.03125)

        self.assertEqual(self.expiry_accounts(), [])

    def test_expiry_keeps_weekday_and_time_just_inside_168_hours(self) -> None:
        reset = (self.now + timedelta(hours=168)).isoformat()
        self.check(self.now, left=5.234375, reset=reset, rate=0.03125)

        self.assertEqual(self.expiry_accounts(), ["claude2"])
        self.assertEqual(self.noted[0].title, "claude2 (units) runs out Sat 16:30")

    def test_page_and_expiry_push_use_the_same_rate_across_a_weekly_reset(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\n")
        config = conf.path("showrunners")
        with config.open("a", encoding="utf-8") as settings:
            _ = settings.write("\n# whole: 1..100\nclaude_expiry.alert_percent.natedev=100\n")
        reset = self.now - timedelta(minutes=2) + run_out.WEEK
        history: list[agent_notes.StoredReading] = [
            {"account": "claude2", "at": (self.now - timedelta(minutes=age)).isoformat(), "remaining": left}
            for age, left in ((60, 25), (48, 23), (36, 21), (24, 19), (12, 17), (2, 100))
        ]
        with mock.patch.object(agent_notes, "READINGS_LOG", self.root / "readings.jsonl"):
            agent_notes.append_readings(history, self.now)
        note = self.recorded_note(self.now, 98, reset.isoformat())
        row = accounts.StatusRow(
            label="claude2", tool="claude", folder="~/.claude2", login="", roles=(),
            weekly_left_percent=98, resets_at=reset, credits=0, on_credits="no", use_credits=False,
            read_at=self.now, read_outcome=agent_accounts.UsageReadOutcome.OK, attempted_at=self.now,
            has_running_claude_session=True, running_since=self.now - timedelta(days=2))
        status = accounts.StatusReading((row,), (), (), timezone.utc, self.now)

        page = accounts_page.board(status)
        line = page.split('data-account-row="claude2"', 1)[1].split("</tr>", 1)[0]
        empty_at = self.now + timedelta(hours=8, minutes=10)
        self.assertIn(">12.0%</td>", line)
        self.assertIn(f'<time datetime="{empty_at.isoformat()}"', line)
        _ = self.alert([note])
        self.assertEqual(self.expiry_accounts(), ["claude2"])
        self.assertEqual(self.noted[0].values["empty_at"], "Sun 01:10")
        self.assertEqual(self.noted[0].title, "claude2 (units) runs out Sun 01:10")

    def test_weekly_forecast_requires_a_current_weekly_window(self) -> None:
        self.save_rates(self.now - timedelta(minutes=1), {"claude2": 6}, left=25)
        readings = run_out.read_readings(run_out.READINGS_LOG)["claude2"]
        current = readings[-1]
        self.assertIsInstance(quota_alert.weekly_forecast(readings, self.now, self.now + timedelta(days=1),
                                                        current=current), quota_alert.WeeklyForecast)
        for reset in (current.at, self.now, self.now + run_out.WEEK):
            with self.subTest(reset=reset):
                self.assertIsNone(quota_alert.weekly_forecast(readings, self.now, reset, current=current))

    def test_sender_result_that_proves_no_post_retries_at_the_next_check(self) -> None:
        outcomes = (
            (2, "REFUSED: pushover: refused before sending: silence is active"),
            (4, "HELD: not sent, failed review: needs changes"),
            (0, "SKIPPED: existing key"),
        )
        for code, output in outcomes:
            with self.subTest(output=output):
                quota_alert.STATE.unlink(missing_ok=True)
                self.noted.clear()
                with (mock.patch.object(quota_alert, "tell_user", new=support.REAL_TELL_USER),
                      weekly_sender(subprocess.CompletedProcess([], code, output, ""))):
                    self.check(self.now)
                with quota_alert.state_file() as state:
                    self.assertNotIn("claude2", state.get("claude_expiry", {}))

                self.check(self.now + timedelta(minutes=2), left=9)
                self.check(self.now + timedelta(minutes=4), left=9)
                self.assertEqual(self.expiry_accounts(), ["claude2"])

    def test_expiry_percent_comes_from_the_host_config(self) -> None:
        config = conf.path("showrunners")
        with config.open("a", encoding="utf-8") as settings:
            _ = settings.write("\n# whole: 1..100\nclaude_expiry.alert_percent.natedev=8\n")
        self.check(self.now, left=9)
        self.assertEqual(self.expiry_accounts(), [])
        self.check(self.now + timedelta(hours=1), left=8)
        self.check(self.now + timedelta(hours=2), left=7)

        self.assertEqual(self.expiry_accounts(), ["claude2"])

    def test_legacy_hour_settings_do_not_change_the_weekly_trigger(self) -> None:
        config = conf.path("showrunners")
        settings = config.read_text(encoding="utf-8")
        _ = config.write_text(settings.replace("alert_hours=12", "alert_hours=8").replace("repeat_hours=2", "repeat_hours=1"),
                              encoding="utf-8")
        self.check(self.now, left=12)
        self.assertEqual(self.expiry_accounts(), [])
        self.check(self.now + timedelta(hours=1))
        self.check(self.now + timedelta(hours=2), left=8)

        self.assertEqual(self.expiry_accounts(), ["claude2"])

    def test_only_natedev_sends_claude_expiry_pushes(self) -> None:
        with mock.patch.object(socket, "gethostname", return_value="mac"):
            self.check(self.now)
        self.assertEqual(self.expiry_accounts(), [])
        self.check(self.now)
        self.assertEqual(self.expiry_accounts(), ["claude2"])

    def test_consumed_move_does_not_cover_either_claude_quota_reminder(self) -> None:
        move = next_moves.add_next_move("units", 1, "claude3")
        journal = role_map.groups_file().with_name("roles.jsonl")
        self.assertTrue(journal.is_relative_to(self.root))
        record = {"group": "units", "cause": "auto", "why": f"auto: {move.id}"}
        _ = journal.write_text(json.dumps(record) + "\n", encoding="utf-8")

        self.check(self.now, left=1)

        self.assertCountEqual([push.id for push in self.noted], ["quota.claude_expiry", "quota.claude_next_move"])

    def test_a_running_queued_move_sends_no_quota_push_from_a_note_saved_before_the_move(self) -> None:
        from scripts.accounts import refusal_watch

        # The move compares the saved readings with the system clock.
        self.now = datetime.now(timezone.utc)
        self.resets = (self.now + timedelta(days=2)).isoformat()
        self.configure_reminder_models()
        self.save_reminder_target("claude2", 1, self.now)
        self.save_reminder_target("claude6", 80, self.now)
        write_claude_move_credentials(accounts.account_dir("claude6"))
        _ = accounts.set_group_account("units", "claude2", why="fixture", now=self.now)
        _ = next_moves.add_next_move("units", 1, "claude6")
        member = accounts.LiveGroupMember("fixture-session", "unit", "units", accounts.account_dir("claude2"))

        def start(ids: tuple[str, ...], target: str, *, intent: moves.SelectedGroupMove,
                  **_options: object) -> tuple[accounts.SessionMoveOutcome, ...]:
            # The detached mover keeps this record open after the watcher releases its locks.
            record = moves.read_tracked_move(intent.initial_batch)
            row = moves.MoveMemberProgress(moves.MoveMember(member.session_id, member.name),
                                           moves.MemberMoving(self.now, target), moves.MoveMemberKind.NATIVE)
            moves.write_move_progress(replace(record, progress=replace(record.progress, members=(row,))))
            return tuple(accounts.SessionMoveRefused(session, "fixture refusal") for session in ids)

        with (mock.patch.object(accounts, "live_group_members", return_value={"units": [member]}),
              mock.patch.object(accounts, "move_sessions", side_effect=start) as requested):
            _ = refusal_watch.run_auto_moves(self.now)
        requested.assert_called_once()
        self.assertEqual(next_moves.read_next_moves(), ())
        self.assertEqual(accounts.group_note_labels()["units"], "claude6")
        self.assertIsNotNone(moves.running_group_batch("units", moves.AnyGroupSelection()))

        # The saved note of claude2 keeps the unit role until the next notes pass.
        self.check(self.now, left=1)

        self.assertEqual([push.id for push in self.noted], [])

    def test_the_expiry_push_names_only_the_groups_that_select_the_account(self) -> None:
        self.configure_reminder_models()
        self.save_reminder_target("claude2", 10, self.now)
        self.save_reminder_target("claude3", 80, self.now)
        _ = accounts.set_group_account("units", "claude3", why="fixture", now=self.now)
        _ = accounts.set_group_account("showrunners", "claude2", why="fixture", now=self.now)
        note = self.note("claude2.md", "active", "10", login="claude2@example.invalid")
        _ = note.path.write_text(note.path.read_text().replace("role: unit", "role: [units, showrunners]"))
        note = note_file.read_note(note.path)
        assert isinstance(note, note_file.Note)
        self.save_rates(self.now, {"claude2": 1})

        _ = self.alert([note])

        push, = self.noted
        self.assertEqual((push.id, push.values["roles"]), ("quota.claude_expiry", "showrunners"))

    def test_an_unreadable_role_map_is_logged_and_sends_no_expiry_push(self) -> None:
        role_map.groups_file().parent.mkdir(parents=True, exist_ok=True)
        _ = role_map.groups_file().write_text("unreadable\n")
        self.save_rates(self.now, {"claude2": 1})

        lines = self.alert([self.note("claude2.md", "active", "10", login="claude2@example.invalid")])

        self.assertEqual(len([line for line in lines
                              if line.startswith("quota Claude expiry claude2: accounts: cannot verify the role map")]), 1)
        self.assertEqual(self.noted, [])

    def test_silence_records_nothing_and_the_next_pass_uses_a_fresh_forecast(self) -> None:
        with redirect_stdout(StringIO()):
            self.assertEqual(silence.on(None, lambda _argv: 0), 0)
            self.check(self.now)
            self.assertEqual(self.expiry_accounts(), [])
            self.assertEqual(silence.read_kept(), [])
            with quota_alert.state_file() as state:
                self.assertEqual(state.get("claude_expiry", {}), {})
            self.assertEqual(silence.off(lambda _argv: 0), 0)
        self.assertEqual(self.expiry_accounts(), [])

        self.check(self.now + timedelta(minutes=2), left=9)

        self.assertEqual(self.expiry_accounts(), ["claude2"])
        self.assertEqual((self.noted[0].title, self.noted[0].body), ("claude2 (units) runs out Sun 02:02", ""))

    def test_disabled_expiry_push_stays_available_in_the_same_period(self) -> None:
        alerts = conf.path("alerts")
        _ = alerts.write_text(f"off={quota_alert.CLAUDE_WEEKLY_QUOTA_ALERT}\n", encoding="utf-8")

        with (mock.patch.object(quota_alert, "tell_user", wraps=support.REAL_TELL_USER) as deliver,
              mock.patch.object(subprocess, "Popen") as start):
            self.check(self.now)
        deliver.assert_not_called()
        start.assert_not_called()
        with quota_alert.state_file() as state:
            self.assertEqual(state.get("claude_expiry", {}), {})

        _ = alerts.write_text("off=none\n", encoding="utf-8")
        self.check(self.now + timedelta(minutes=2))
        self.assertEqual(self.expiry_accounts(), ["claude2"])

    def test_switch_off_after_recording_releases_the_attempt(self) -> None:
        alerts = conf.path("alerts")

        def close_switch(push: push_texts.RenderedPush) -> quota_alert.PushDelivery:
            _ = alerts.write_text(f"off={quota_alert.CLAUDE_WEEKLY_QUOTA_ALERT}\n", encoding="utf-8")
            return support.REAL_TELL_USER(push)

        self.save_rates(self.now, {"claude2": 1})
        note = self.note("claude2.md", "active", "10")
        with (mock.patch.object(quota_alert, "tell_user", side_effect=close_switch),
              mock.patch.object(subprocess, "Popen") as start):
            log = self.alert([note])
        start.assert_not_called()
        self.assertIn("quota Claude expiry claude2 -> user: not delivered: the Alerts switch is off", log)
        with quota_alert.state_file() as state:
            self.assertEqual(state.get("claude_expiry", {}), {})

        _ = alerts.write_text("off=none\n", encoding="utf-8")
        self.check(self.now + timedelta(minutes=2))
        self.assertEqual(self.expiry_accounts(), ["claude2"])

    def test_phone_sender_never_keeps_an_expiry_push_if_silence_starts(self) -> None:
        rendered = push_texts.render("quota.claude_expiry", account="claude2", roles="units", empty_at="Sun 07:00")
        draft = review.Draft(rendered.sender, "0", rendered.title, rendered.action, rendered.body, False)
        with (redirect_stdout(StringIO()), redirect_stderr(StringIO()), mock.patch.object(pushover, "log"),
              mock.patch.object(pushover, "post_message", side_effect=AssertionError("unexpected phone send"))):
            self.assertEqual(silence.on(None, lambda _argv: 0), 0)
            self.assertEqual(pushover.deliver(draft, text_id=rendered.id), 2)
            self.assertEqual(silence.read_kept(), [])

    def test_forecast_changes_keep_the_first_weekly_attempt(self) -> None:
        self.check(self.now)
        with quota_alert.state_file() as state:
            first = state.get("claude_expiry", {})["claude2"]
        self.check(self.now + timedelta(hours=1), left=11)
        self.check(self.now + timedelta(hours=1, minutes=2), left=9, rate=0)
        self.check(self.now + timedelta(hours=2, seconds=-1), left=8)
        self.assertEqual(self.expiry_accounts(), ["claude2"])
        self.check(self.now + timedelta(hours=2), left=8)
        self.assertEqual(self.expiry_accounts(), ["claude2"])
        with quota_alert.state_file() as state:
            self.assertEqual(state.get("claude_expiry", {})["claude2"], first)

    def test_forecast_changes_keep_the_time_the_attempt_started(self) -> None:
        started = self.now + timedelta(seconds=20)
        clock = mock.Mock(return_value=started)

        def send(push: push_texts.RenderedPush) -> quota_alert.PushDelivery:
            clock.return_value = started + timedelta(seconds=30)
            return self.tell_user(push)

        with (mock.patch.object(quota_alert, "datetime", wraps=datetime, now=clock),
              mock.patch.object(quota_alert, "tell_user", side_effect=send)):
            self.check(self.now)
        self.check(self.now + timedelta(hours=1), left=12)
        self.check(self.now + timedelta(hours=1, minutes=2), left=9)
        self.check(started + timedelta(hours=2, seconds=-1), left=8)
        self.assertEqual(self.expiry_accounts(), ["claude2"])
        self.check(started + timedelta(hours=2), left=8)
        self.assertEqual(self.expiry_accounts(), ["claude2"])
        with quota_alert.state_file() as state:
            self.assertEqual(state.get("claude_expiry", {})["claude2"]["attempted_at"], started.isoformat())

    def test_attempt_survives_an_interruption_before_the_sender_reports_a_result(self) -> None:
        with mock.patch.object(quota_alert, "tell_user", side_effect=InterruptedError("fixture interrupted")):
            with self.assertRaises(InterruptedError):
                self.check(self.now)

        self.check(self.now + timedelta(minutes=2))
        self.assertEqual(self.expiry_accounts(), [])
        self.check(self.now + timedelta(hours=2), left=8)
        self.assertEqual(self.expiry_accounts(), [])
        reset = datetime.fromisoformat(self.resets)
        self.check(reset + timedelta(hours=2), reset=(reset + run_out.WEEK).isoformat())
        self.assertEqual(self.expiry_accounts(), ["claude2"])

    def test_missing_sender_result_preserves_the_attempt(self) -> None:
        outcomes = (
            subprocess.CompletedProcess([], -9, "", ""),
            subprocess.CompletedProcess([], 3, "FAILED: the user was not reached: timed out", ""),
            subprocess.CompletedProcess([], 3, "FAILED: the user was not reached: exit -9", ""),
            subprocess.CompletedProcess([], 3, "FAILED: the user was not reached: pushover: could not reach Pushover:", ""),
            subprocess.TimeoutExpired([], 1),
        )
        for outcome in outcomes:
            with self.subTest(outcome=outcome):
                quota_alert.STATE.unlink(missing_ok=True)
                self.noted.clear()
                with (mock.patch.object(quota_alert, "tell_user", new=support.REAL_TELL_USER),
                      weekly_sender(outcome)):
                    self.check(self.now)

                self.check(self.now + timedelta(minutes=2))
                self.assertEqual(self.expiry_accounts(), [])
                self.check(self.now + timedelta(hours=2), left=8)
                self.assertEqual(self.expiry_accounts(), [])

    def test_sender_output_error_after_launch_keeps_the_attempt(self) -> None:
        self.save_rates(self.now, {"claude2": 1})
        note = self.note("claude2.md", "active", "10")
        with (mock.patch.object(quota_alert, "tell_user", new=support.REAL_TELL_USER),
              weekly_sender(OSError("fixture output read failed"))):
            log = self.alert([note])
        self.assertIn("quota Claude expiry claude2 -> user: delivery unconfirmed: fixture output read failed", log)
        self.check(self.now + timedelta(minutes=2), left=9)
        self.assertEqual(self.expiry_accounts(), [])

    def test_missing_sender_executable_releases_the_attempt(self) -> None:
        missing_sender = self.root / "missing-sender"
        with (mock.patch.object(quota_alert, "tell_user", new=support.REAL_TELL_USER),
              mock.patch.object(push_texts, "user_send_argv", return_value=[str(missing_sender)])):
            self.check(self.now)

        with quota_alert.state_file() as state:
            self.assertEqual(state.get("claude_expiry", {}), {})

        self.check(self.now + timedelta(minutes=2))
        self.assertEqual(self.expiry_accounts(), ["claude2"])

    def test_truncated_phone_response_keeps_the_attempt(self) -> None:
        failed = subprocess.CompletedProcess([], 3,
            "FAILED: the user was not reached: Traceback (most recent call last): "
            + "http.client.IncompleteRead: IncompleteRead(14 bytes read, 20 more expected)", "")
        with (mock.patch.object(quota_alert, "tell_user", new=support.REAL_TELL_USER),
              weekly_sender(failed)):
            self.check(self.now)

        self.check(self.now + timedelta(minutes=2), left=9)
        self.assertEqual(self.expiry_accounts(), [])
        self.check(self.now + timedelta(hours=2), left=8)
        self.assertEqual(self.expiry_accounts(), [])

    def test_expiry_requires_current_approval_without_starting_live_review(self) -> None:
        argv = ["--source", "quota_alert", "--text-id", "quota.claude_expiry", "--value", "account=claude2",
                "--value", "roles=units", "--value", "empty_at=Sun 07:00"]
        with (mock.patch.object(push_texts, "approval_date", return_value="") as approval,
              mock.patch.object(review, "review", side_effect=AssertionError("live review started")),
              mock.patch.object(review, "switched_off", return_value=False),
              mock.patch.object(review, "log_review"),
              mock.patch.object(pushover, "log"), mock.patch.object(pushover, "deliver", return_value=0) as deliver,
              redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            self.assertEqual(pushover.send(argv), 2)
            deliver.assert_not_called()
            approval.return_value = "2026-11-21"
            self.assertEqual(pushover.send(argv), 0)
            deliver.assert_called_once()

    def test_forecast_uses_the_latest_balance_and_starts_at_now(self) -> None:
        observed = self.now - timedelta(minutes=10)
        left = 24 + 1 / 6
        self.save_rates(observed, {"claude2": 2}, left=left)
        note = self.recorded_note(observed, left)
        _ = self.alert([note])
        self.assertEqual(self.expiry_accounts(), [])

        config = conf.path("showrunners")
        with config.open("a", encoding="utf-8") as settings:
            _ = settings.write("\n# whole: 1..100\nclaude_expiry.alert_percent.natedev=25\n")
        _ = self.alert([note])

        self.assertEqual(self.expiry_accounts(), ["claude2"])
        self.assertEqual((self.noted[0].title, self.noted[0].body), ("claude2 (units) runs out Sun 05:05", ""))

    def test_host_threshold_must_be_a_whole_percent_in_range(self) -> None:
        config = conf.path("showrunners")
        valid = config.read_text(encoding="utf-8")
        for percent in ("-1", "0", "10.5", "101"):
            with self.subTest(percent=percent), redirect_stderr(StringIO()) as errors:
                override = f"\n# whole: 0..100\nclaude_expiry.alert_percent.natedev={percent}\n"
                _ = config.write_text(valid + override, encoding="utf-8")
                self.check(self.now)
                self.assertIn("Claude expiry threshold unavailable", errors.getvalue())
                self.assertEqual(self.expiry_accounts(), [])

    def test_legacy_hour_host_overrides_leave_the_weekly_threshold_available(self) -> None:
        config = conf.path("showrunners")
        valid = config.read_text(encoding="utf-8")
        for key in ("claude_expiry.alert_hours", "claude_expiry.repeat_hours"):
            with self.subTest(key=key):
                quota_alert.STATE.unlink(missing_ok=True)
                self.noted.clear()
                _ = config.write_text(valid + f"{key}.natedev=169\n", encoding="utf-8")
                self.check(self.now, left=10.01)
                self.assertEqual(self.expiry_accounts(), [])
                self.check(self.now)
                self.assertEqual(self.expiry_accounts(), ["claude2"])
