"""Tests for the Accounts fault watch, with a fixture List."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import override

from scripts.accounts import account_faults, status_note
from scripts.accounts.account_faults import ClosedBug, Fault, NoBug, OpenBug

AT = datetime(2026, 11, 30, 14, 0, tzinfo=timezone.utc)
HOLD = timedelta(minutes=10)
CLEAN_READS = 3
LOGIN_FAULT = "* claude3: usage unavailable; login token expired; a probe session at 00:50 failed; log in on it by hand"
LOGIN_STEP = ("* claude3: usage unavailable; login token expired; a probe session at 01:50 failed; "
              + "Run claude3 login in a terminal.")
WARNING = "* accounts: read warning; worker pane evidence incomplete at 13:58"


@dataclass
class FixtureList:
    bugs: dict[int, OpenBug | ClosedBug] = field(default_factory=dict)
    added: list[tuple[str, str, ClosedBug | NoBug]] = field(default_factory=list)
    updated: list[tuple[int, str]] = field(default_factory=list)
    ended: list[tuple[int, str]] = field(default_factory=list)
    closed: list[tuple[int, str]] = field(default_factory=list)

    def find(self, number: int) -> OpenBug | ClosedBug | NoBug:
        return self.bugs.get(number, NoBug())

    def add(self, title: str, evidence: str, related: ClosedBug | NoBug) -> int:
        number = 900 + len(self.added)
        self.added.append((title, evidence, related))
        self.bugs[number] = OpenBug(number)
        return number

    def update(self, bug: OpenBug, evidence: str) -> None:
        self.updated.append((bug.number, evidence))

    def end(self, bug: OpenBug, evidence: str) -> None:
        self.ended.append((bug.number, evidence))

    def close(self, bug: OpenBug, words: str) -> None:
        self.closed.append((bug.number, words))
        self.bugs[bug.number] = ClosedBug(bug.number)


class AccountFaultsTest(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.path: Path = Path()
        self.bugs: FixtureList = FixtureList()

    @override
    def setUp(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="account-faults-")))
        self.path = folder / "account_faults.json"
        self.bugs = FixtureList()

    def watch(self, notes: tuple[str, ...], minutes: float, hand_steps: tuple[str, ...] = ()) -> list[str]:
        found = account_faults.faults(notes, hand_steps, mac_off=False)
        return account_faults.watch(found, AT + timedelta(minutes=minutes), timezone.utc, self.bugs,
                                    hold=HOLD, close_after=CLEAN_READS, hand_steps=hand_steps, path=self.path)

    def test_the_key_keeps_the_words_and_account_names_and_drops_numbers_and_times(self) -> None:
        self.assertEqual(account_faults.fault_key(WARNING),
                         "accounts: read warning; worker pane evidence incomplete at #:#")
        self.assertEqual(account_faults.fault_key(WARNING.replace("13:58", "14:06")), account_faults.fault_key(WARNING))
        self.assertNotEqual(account_faults.fault_key(LOGIN_FAULT), account_faults.fault_key(LOGIN_FAULT.replace("claude3", "claude5")))

    def test_an_ended_fault_writes_its_end_once_and_its_bug_stays_open(self) -> None:
        for minutes in (0, 10):
            _ = self.watch((WARNING,), minutes)
        for minutes in (13, 16, 19, 22, 25):
            self.assertEqual(self.watch((), minutes), [])
        self.assertEqual(self.bugs.ended, [(900, "Ended 11-30 14:13. 2 reads, first 11-30 14:00, last 11-30 14:10: "
                                                  + WARNING.removeprefix("* "))])
        self.assertEqual((self.bugs.closed, self.bugs.bugs[900]), ([], OpenBug(900)))
        self.assertEqual(self.watch((WARNING,), 28), [])
        self.assertEqual(self.bugs.updated[-1], (900, "3 reads, first 11-30 14:00, last 11-30 14:28: "
                                                      + WARNING.removeprefix("* ")))
        _ = self.watch((), 31)
        self.assertEqual([number for number, _ in self.bugs.ended], [900, 900])

    def test_a_fault_that_became_a_hand_step_closes_its_bug_after_three_clean_reads(self) -> None:
        for minutes in (0, 10):
            _ = self.watch((LOGIN_FAULT,), minutes)
        for minutes in (13, 16):
            _ = self.watch((LOGIN_STEP,), minutes, (LOGIN_STEP,))
        self.assertEqual((self.bugs.ended, self.bugs.closed), ([], []))
        for minutes in (19, 22):
            _ = self.watch((), minutes)
        self.assertEqual(len(self.bugs.ended), 1)
        self.assertTrue(self.bugs.ended[0][1].startswith("Ended 11-30 14:19. "))
        self.assertEqual(self.bugs.closed, [])
        _ = self.watch((), 25)
        self.assertEqual(self.bugs.closed, [(900, "Ended 11-30 14:19: nate did the step, and 3 reads since then are clean.")])
        _ = self.watch((), 28)
        self.assertEqual(len(self.bugs.closed), 1)

    def test_an_old_state_file_without_end_fields_still_reads(self) -> None:
        _ = self.path.write_text('{"checked": "2026-11-30T14:00:00+00:00", "faults": {"k": {"first": '
                                 + '"2026-11-30T13:00:00+00:00", "last": "2026-11-30T14:00:00+00:00", "count": 5, '
                                 + '"note": "k", "filed": true, "bug": 966}}}', encoding="utf-8")
        self.bugs.bugs[966] = OpenBug(966)
        _ = self.watch((), 3)
        self.assertEqual([number for number, _ in self.bugs.ended], [966])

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
        self.assertEqual(len(self.bugs.added), 1)

    def test_the_login_state_mark_controls_faults_independently_of_the_note_text(self) -> None:
        unknown = status_note.StatusNote("* claude3: the probe did not answer", login_state_unknown=True)
        known = status_note.StatusNote(
            "* claude5: usage unavailable; a probe session at 01:50 failed; login state unknown", login_state_unknown=False)
        for minutes in (0, 10):
            _ = self.watch((unknown, known), minutes)
        self.assertEqual([fault.note for fault in account_faults.active(HOLD, self.path)], [known.removeprefix("* ")])
        self.assertEqual(len(self.bugs.added), 1)

    def test_a_fault_that_goes_away_before_the_hold_makes_no_bug(self) -> None:
        self.assertEqual(self.watch((WARNING,), 0), [])
        self.assertEqual(self.watch((WARNING,), 4), [])
        self.assertEqual(self.watch((), 6), [])
        self.assertEqual(self.watch((WARNING,), 12), [])
        self.assertEqual((self.bugs.added, self.bugs.updated), ([], []))

    def test_a_fault_that_stays_files_one_bug_and_a_repeat_rewrites_its_evidence(self) -> None:
        for minutes in (0, 2, 4, 6, 8):
            _ = self.watch((WARNING,), minutes)
        self.assertEqual(self.bugs.added, [])
        lines = self.watch((WARNING.replace("13:58", "14:09"),), 10)
        self.assertEqual(lines, ["account faults: filed List 900"])
        title, evidence, related = self.bugs.added[0]
        self.assertEqual(title, "Accounts page: accounts read warning on natedev")
        self.assertEqual(evidence, "6 reads, first 11-30 14:00, last 11-30 14:10: "
                                   + "accounts: read warning; worker pane evidence incomplete at 14:09")
        self.assertEqual(related, NoBug())
        self.assertEqual(self.watch((), 11), [])
        self.assertEqual(self.watch((WARNING,), 30), [])
        self.assertEqual(len(self.bugs.added), 1)
        self.assertEqual(self.bugs.updated, [(900, "7 reads, first 11-30 14:00, last 11-30 14:30: "
                                                     + WARNING.removeprefix("* "))])

    def test_a_closed_bug_and_the_fault_again_make_a_new_related_bug_after_the_hold(self) -> None:
        for minutes in (0, 10):
            _ = self.watch((WARNING,), minutes)
        self.bugs.bugs[900] = ClosedBug(900)
        self.assertEqual(self.watch((WARNING,), 20), [])
        self.assertEqual(self.watch((WARNING,), 25), [])
        self.assertEqual(len(self.bugs.added), 1)
        self.assertEqual(self.watch((WARNING,), 30), ["account faults: filed List 901"])
        self.assertEqual(self.bugs.added[1][2], ClosedBug(900))
        self.assertTrue(self.bugs.added[1][1].startswith("3 reads, first 11-30 14:20, last 11-30 14:30: "))

    def test_a_bug_that_cannot_be_read_files_a_new_unrelated_bug_after_the_hold(self) -> None:
        for minutes in (0, 10):
            _ = self.watch((WARNING,), minutes)
        del self.bugs.bugs[900]
        self.assertEqual(self.watch((WARNING,), 12), [])
        self.assertEqual(self.watch((WARNING,), 22), ["account faults: filed List 901"])
        self.assertEqual(self.bugs.added[1][2], NoBug())

    def test_the_title_is_what_is_wrong_and_where(self) -> None:
        def title(note: str) -> str:
            return account_faults.title(Fault(account_faults.fault_key(note), note))

        self.assertEqual(title("claude3: usage unavailable; login token expired; start a session on it"),
                         "Accounts page: claude3 usage unavailable on natedev")
        self.assertEqual(title("mac status read timed out"), "Accounts page: mac status read timed out on Mac")

    def test_an_unreadable_state_file_starts_a_new_hold(self) -> None:
        _ = self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.watch((WARNING,), 0), [])
        self.assertEqual(self.watch((WARNING,), 10), ["account faults: filed List 900"])

    def test_the_view_shows_only_the_faults_of_the_last_pass_with_their_bug_numbers(self) -> None:
        other = "* codex launch identity unread"
        for minutes in (0, 10):
            _ = self.watch((WARNING, other), minutes)
        _ = self.watch((other,), 12)
        rows = account_faults.active(HOLD, self.path)
        self.assertEqual([(row.note, row.count, row.bug) for row in rows], [("codex launch identity unread", 3, 901)])
        _ = self.watch((WARNING, "* mac status read timed out"), 14)
        rows = account_faults.active(HOLD, self.path)
        self.assertEqual([(row.machine, row.count, row.bug) for row in rows], [("natedev", 3, 900), ("Mac", 1, 0)])
        self.assertEqual(rows[1].bug_at, AT + timedelta(minutes=24))
        _ = self.watch((), 16)
        self.assertEqual(account_faults.active(HOLD, self.path), [])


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
