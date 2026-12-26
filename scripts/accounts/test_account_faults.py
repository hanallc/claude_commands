"""Tests for the Accounts fault watch, with a fixture sender."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import AbstractContextManager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast, override
from unittest.mock import patch
from zoneinfo import ZoneInfo

from scripts.accounts import account_faults, status_note
from scripts.accounts.account_faults import Fault
from scripts.alerts import active

AT = datetime(2026, 11, 30, 14, 0, tzinfo=timezone.utc)
ZONE = ZoneInfo("America/New_York")
HOLD = timedelta(minutes=10)
REPEAT = timedelta(minutes=1440)
CLEAN_READS = 3
LOGIN_FAULT = "* claude3: usage unavailable; login token expired; a probe session at 00:50 failed; log in on it by hand"
LOGIN_STEP = ("* claude3: usage unavailable; login token expired; a probe session at 01:50 failed; "
              + "Run claude3 login in a terminal.")
WARNING = "* accounts: read warning; worker pane evidence incomplete at 13:58"


class AccountFaultsTest(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.path: Path = Path()
        self.messages: list[str] = []

    @override
    def setUp(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="account-faults-")))
        self.path = folder / "account_faults.json"
        self.messages = []
        _ = self.enterContext(cast(AbstractContextManager[object], patch.dict(os.environ, {"XDG_STATE_HOME": str(folder)})))

    def watch(self, notes: tuple[str, ...], minutes: float, hand_steps: tuple[str, ...] = ()) -> list[str]:
        found = account_faults.faults(notes, hand_steps, mac_off=False)
        return account_faults.watch(found, AT + timedelta(minutes=minutes), self.messages.append, zone=ZONE,
                                    hold=HOLD, repeat=REPEAT, close_after=CLEAN_READS,
                                    hand_steps=hand_steps, path=self.path)

    def test_the_key_keeps_the_words_and_account_names_and_drops_numbers_and_times(self) -> None:
        self.assertEqual(account_faults.fault_key(WARNING),
                         "accounts: read warning; worker pane evidence incomplete at #:#")
        self.assertEqual(account_faults.fault_key(WARNING.replace("13:58", "14:06")), account_faults.fault_key(WARNING))
        self.assertNotEqual(account_faults.fault_key(LOGIN_FAULT), account_faults.fault_key(LOGIN_FAULT.replace("claude3", "claude5")))

    def test_a_fault_clears_after_three_clean_reads_and_starts_a_new_hold_if_it_returns(self) -> None:
        for minutes in (0, 10):
            _ = self.watch((WARNING,), minutes)
        for minutes in (13, 16):
            self.assertEqual(self.watch((), minutes), [])
            self.assertIn(75, active.active())
        self.assertEqual(self.watch((), 19), ["account faults: sent alert 75"])
        self.assertEqual(self.messages[-1],
                         "Accounts fault on natedev is gone since Nov 30, 2026, 09:13 EST (3 clean reads): "
                         + WARNING.removeprefix("* ") + "\nAlert 75 (Accounts fault).")
        self.assertNotIn(75, active.active())
        self.assertEqual(self.watch((), 22), [])
        self.assertEqual(self.watch((WARNING,), 25), [])
        self.assertEqual(self.watch((WARNING,), 34), [])
        self.assertEqual(self.watch((WARNING,), 35), ["account faults: sent alert 75"])
        self.assertEqual(len(self.messages), 3)

    def test_a_matching_hand_step_interrupts_the_clean_reads(self) -> None:
        for minutes in (0, 10):
            _ = self.watch((LOGIN_FAULT,), minutes)
        _ = self.watch((), 13)
        _ = self.watch((LOGIN_STEP,), 16, (LOGIN_STEP,))
        for minutes in (19, 22):
            self.assertEqual(self.watch((), minutes), [])
        self.assertIn(75, active.active())
        _ = self.watch((), 25)
        self.assertIn("is gone since Nov 30, 2026, 09:19 EST (3 clean reads)", self.messages[-1])
        self.assertNotIn(75, active.active())

    def test_an_old_state_file_preserves_the_hold_and_read_count(self) -> None:
        _ = self.path.write_text(json.dumps({
            "checked": AT.isoformat(), "faults": {account_faults.fault_key(WARNING): {
                "first": (AT - HOLD).isoformat(), "last": AT.isoformat(), "count": 5,
                "note": WARNING.removeprefix("* "), "filed": True, "bug": 966,
            }},
        }), encoding="utf-8")
        row, = account_faults.active(HOLD, self.path)
        self.assertEqual((row.count, row.last_alert), (5, None))
        _ = self.watch((WARNING,), 3)
        self.assertIn("6 reads", self.messages[0])
        self.assertIn("First look for an open List item", self.messages[0])
        self.assertNotIn('"bug"', self.path.read_text(encoding="utf-8"))

    def test_hand_steps_are_not_faults_and_a_mac_turned_off_makes_none(self) -> None:
        login = "claude3: not logged in; log in on it"
        mac = "mac counts from 13:40, 20 min old"
        found = account_faults.faults((WARNING, login, mac), (login,), mac_off=True)
        self.assertEqual([fault.note for fault in found], [WARNING.removeprefix("* ")])
        self.assertEqual(len(account_faults.faults((mac,), (), mac_off=False)), 1)

    def test_an_old_note_without_a_login_state_mark_still_reads(self) -> None:
        note = "* claude3: usage unavailable; a probe session at 01:50 failed; login state unknown"
        for minutes in (0, 10):
            _ = self.watch((WARNING, note), minutes)
        active = account_faults.active(HOLD, self.path)
        self.assertEqual([fault.note for fault in active], [WARNING.removeprefix("* ")])
        self.assertEqual(len(self.messages), 1)

    def test_the_login_state_mark_controls_faults_independently_of_the_note_text(self) -> None:
        unknown = status_note.StatusNote("* claude3: the probe did not answer", login_state_unknown=True)
        known = status_note.StatusNote(
            "* claude5: usage unavailable; a probe session at 01:50 failed; login state unknown", login_state_unknown=False)
        for minutes in (0, 10):
            _ = self.watch((unknown, known), minutes)
        self.assertEqual([fault.note for fault in account_faults.active(HOLD, self.path)], [known.removeprefix("* ")])
        self.assertEqual(len(self.messages), 1)

    def test_a_fault_that_goes_away_before_the_hold_sends_no_alert(self) -> None:
        self.assertEqual(self.watch((WARNING,), 0), [])
        self.assertEqual(self.watch((WARNING,), 4), [])
        self.assertEqual(self.watch((), 6), [])
        self.assertEqual(self.watch((WARNING,), 12), [])
        self.assertEqual(self.messages, [])
        self.assertNotIn(75, active.active())

    def test_a_fault_alerts_after_the_hold_and_at_the_repeat_interval(self) -> None:
        first = status_note.StatusNote("claude2: usage unavailable", login_state_unknown=False, usage_failure=AT)
        pending = status_note.StatusNote(str(first), login_state_unknown=False,
                                         usage_failure=status_note.UsageAlertRule.READ_IN_PROGRESS)
        for retry, due in ((0, 0), (5, 10), (12, 13)):
            with self.subTest(retry=retry):
                self.messages.clear()
                self.path = self.path.with_name(f"retry-{retry}.json")
                self.assertEqual(self.watch((first,), 0), [])
                if not retry:
                    self.assertEqual(self.watch((first,), 11), [])
                    self.assertEqual(self.watch((), 12), [])
                    self.assertEqual(self.messages, [])
                    self.assertEqual(account_faults.active(HOLD, self.path), [])
                    continue
                self.assertEqual(self.watch((pending,), retry), [])
                second = status_note.StatusNote(str(first), login_state_unknown=False,
                                                usage_failure=AT + timedelta(minutes=retry))
                if retry < 10:
                    self.assertEqual(self.watch((second,), retry + 1), [])
                self.assertEqual(self.watch((second,), due), ["account faults: sent alert 75"])
                self.assertEqual(self.watch((second,), due + 1), [])
                self.assertEqual(len(self.messages), 1)
                self.assertIn("since Nov 30, 2026, 09:00 EST", self.messages[0])
        self.path = self.path.with_name("account_faults.json")
        self.messages.clear()
        for minutes in (0, 2, 4, 6, 8):
            self.assertEqual(self.watch((WARNING,), minutes), [])
        self.assertEqual(self.messages, [])
        changed = WARNING.replace("13:58", "14:09")
        self.assertEqual(self.watch((changed,), 10), ["account faults: sent alert 75"])
        self.assertEqual(self.messages, ["\n".join((
            f"Accounts fault on natedev since Nov 30, 2026, 09:00 EST, 6 reads: {changed.removeprefix('* ')}",
            'First look for an open List item for this fault (title "Accounts page: accounts read warning on natedev"). '
            + "If one is open, add this read to it.",
            "If none is open, make one List item to fix the bug, and assign it.",
            "Alert 75 (Accounts fault). It repeats every 24 h while the fault stays.",
        ))])
        self.assertIn(f"since {active.time_mark(AT.timestamp())}, 6 reads", active.active()[75].notice)
        for minutes in (13, 30, 1449):
            self.assertEqual(self.watch((WARNING,), minutes), [])
        self.assertEqual(self.watch((WARNING,), 1450), ["account faults: sent alert 75"])
        self.assertIn("Nov 30, 2026, 09:00 EST", self.messages[-1])
        self.assertIn("The fault is still there. Do not make a second List item.", self.messages[-1])
        self.assertNotIn("make one List item", self.messages[-1])
        self.assertEqual(self.watch((WARNING,), 1451), [])
        self.assertEqual(len(self.messages), 2)
        row, = account_faults.active(HOLD, self.path)
        self.assertEqual(row.last_alert, AT + timedelta(minutes=1450))

    def test_a_failed_send_preserves_the_hold_and_retries(self) -> None:
        self.assertEqual(self.watch((WARNING,), 0), [])

        def fail(_message: str) -> None:
            raise RuntimeError("fixture send failure")

        found = account_faults.faults((WARNING,), (), mac_off=False)
        result = account_faults.watch(found, AT + HOLD, fail, zone=ZONE, hold=HOLD, repeat=REPEAT,
                                      close_after=CLEAN_READS, path=self.path)
        self.assertEqual(result, ["account faults: alert failed: fixture send failure"])
        self.assertNotIn(75, active.active())
        self.assertEqual(self.watch((WARNING,), 11), ["account faults: sent alert 75"])
        self.assertIn(75, active.active())

    def test_run_sends_to_the_current_duty_holder(self) -> None:
        from scripts.lint.memory_test_support import write_config_fixture
        from scripts.production import staff, unrouted_alert
        from scripts.production.staff_test_support import duty_holder_fixture

        holder = duty_holder_fixture(staff.Duty.ACCOUNT_FAULTS, "fixture-alert-owner")
        record = staff.StaffSnapshot((staff.StaffRow.from_json(holder.to_json()),))
        config = self.path.parent
        deliveries: list[tuple[str, str, str]] = []

        def send(recipient: str, sender: str, message: str) -> None:
            deliveries.append((recipient, sender, message))

        _ = write_config_fixture(config / "accounts.conf",
                                 "fault_bug.after_minutes=10\nfault_bug.repeat_minutes=45\nfault_bug.clean_reads_to_close=3\n")
        with (patch.dict(os.environ, {"CONF_DIR": str(config)}),
              patch.object(account_faults, "mac_off", return_value=False),
              patch.object(account_faults, "state_path", return_value=self.path),
              patch.object(staff, "snapshot", return_value=record),
              patch.object(unrouted_alert, "send_message", side_effect=send)):
            self.assertEqual(account_faults.run((WARNING,), (), AT, timezone.utc), [])
            self.assertEqual(deliveries, [])
            self.assertEqual(account_faults.run((WARNING,), (), AT + HOLD, timezone.utc), ["account faults: sent alert 75"])
            self.assertEqual(account_faults.run((WARNING,), (), AT + timedelta(minutes=54), timezone.utc), [])
            self.assertEqual(account_faults.run((WARNING,), (), AT + timedelta(minutes=55), timezone.utc),
                             ["account faults: sent alert 75"])
        (recipient, sender, message), (_, _, repeat) = deliveries
        self.assertEqual((recipient, sender), (f"staff:{holder.id}", "account_faults"))
        self.assertIn("Nov 30, 2026, 14:00 UTC", message)
        self.assertIn("Alert 75 (Accounts fault). It repeats every 45 min while the fault stays.", message)
        self.assertIn("It repeats every 45 min while the fault stays.", repeat)

    def test_the_title_is_what_is_wrong_and_where(self) -> None:
        def title(note: str) -> str:
            return account_faults.title(Fault(account_faults.fault_key(note), note))

        self.assertEqual(title("claude3: usage unavailable; login token expired; start a session on it"),
                         "Accounts page: claude3 usage unavailable on natedev")
        self.assertEqual(title("mac status read timed out"), "Accounts page: mac status read timed out on Mac")

    def test_an_unreadable_state_file_starts_a_new_hold(self) -> None:
        _ = self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.watch((WARNING,), 0), [])
        self.assertEqual(self.watch((WARNING,), 10), ["account faults: sent alert 75"])

    def test_the_view_shows_the_faults_of_the_last_read_and_keeps_the_remaining_alert(self) -> None:
        other = "* Mac status read timed out"
        for minutes in (0, 10):
            _ = self.watch((WARNING, other), minutes)
        for minutes in (12, 14, 16):
            _ = self.watch((other,), minutes)
        row, = account_faults.active(HOLD, self.path)
        self.assertEqual((row.machine, row.count, row.last_alert), ("Mac", 5, AT + HOLD))
        self.assertIn("1 Accounts fault", active.active()[75].happened)
        _ = self.watch((), 18)
        self.assertEqual(account_faults.active(HOLD, self.path), [])
        self.assertIn(75, active.active())


class HandStepTest(unittest.TestCase):
    def test_only_login_sign_in_home_and_note_problems_are_hand_steps(self) -> None:
        from scripts.accounts import accounts

        def problem(kind: accounts.ProblemKind) -> accounts.StatusProblem:
            return accounts.StatusProblem("claude3", "fixture", accounts.ProblemCause(kind, "fixture cause"),
                                          accounts.NoUserStep())

        hand = [kind for kind in ("signed out", "wrong login", "identity", "access", "note", "unnoted",
                                  "unreadable note", "warning", "usage", "startup", "role", "check")
                if accounts.is_hand_step(problem(kind))]
        self.assertEqual(hand, ["signed out", "wrong login", "identity", "access", "note", "unnoted", "unreadable note"])
        self.assertFalse(accounts.is_hand_step(accounts.StatusProblem("claude3", "fixture", accounts.NoSeparateCause(),
                                                                      accounts.NoUserStep())))


if __name__ == "__main__":
    _ = unittest.main()
