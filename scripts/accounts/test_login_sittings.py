"""Exercise login sittings with scratch state and injected transports."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.accounts import login_sittings as sittings
from scripts.agents import remote
from scripts.lib import conf
from scripts.maintenance.schedule import ScheduleBusy, locked_history
from scripts.notify import push_texts, review
from scripts.message import send_budget
from scripts.whoami import agent_accounts, usage_store
from scripts.whoami.quota_alert import PushFailed, PushSent


class LoginSittingsTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root: Path = Path()
        self.config: Path = Path()
        self.now: datetime = datetime(2026, 11, 17, 15, tzinfo=timezone.utc)
        self.local: tuple[sittings.LoginEnd, ...] = ()
        self.sent: list[tuple[push_texts.RenderedPush, sittings.PushKind]] = []
        self.retire_calls: list[str] = []
        self.outcome: PushSent | PushFailed = PushSent()
        self.retire_outcome: sittings.ReminderRetired | sittings.ReminderRetirementFailed = sittings.ReminderRetired()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.root), "USER_ZONE": "America/New_York"})))
        _ = self.enterContext(mock.patch.object(remote, "this_machine", return_value="natedev"))
        self.config = self.root / "accounts.conf"
        _ = self.config.write_text(
            "login_sitting_machine=natedev\nlogin_sitting_first=2026-11-17T10:00:00-05:00\n"
            + "# whole: 1..\nlogin_sitting_interval_days=5\n"
            + "# whole: 1..\nlogin_safety_margin_days=3\n", encoding="utf-8")

    def end(self, label: str, days: int, machine: str = "natedev") -> sittings.LoginEnd:
        return sittings.LoginEnd(machine, label, self.now + timedelta(days=days))

    def send(self, batch: sittings.ReminderBatch) -> PushSent | PushFailed:
        self.sent.append((sittings.reminder_push(batch.ends), batch.kind))
        return self.outcome

    def retire(self, key: str) -> sittings.ReminderRetired | sittings.ReminderRetirementFailed:
        self.retire_calls.append(key)
        return self.retire_outcome

    def read_local(self, _machine: str) -> tuple[sittings.LoginEnd, ...]:
        return self.local

    def run_pass(self, at: datetime, machine: str = "natedev") -> list[str]:
        return sittings.run(at, configuration=conf.read(self.config), machine=lambda: machine,
            read_local=self.read_local, send=self.send, retire=self.retire)

    def state(self) -> sittings.ReminderState:
        return sittings.load_state(self.root / ".local/state/accounts/login_sittings.json", "natedev")

    def claude_directory(self, label: str, login: str) -> Path:
        directory = self.root / f".{label}"
        directory.mkdir()
        _ = (directory / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": login}}))
        return directory

    def test_overlapping_pass_skips_state_reads_and_delivery_while_the_lock_is_busy(self) -> None:
        self.local = (self.end("claude1", 5),)
        nested: list[list[str]] = []
        read_local = self.read_local
        send = self.send

        def overlap(machine: str) -> tuple[sittings.LoginEnd, ...]:
            nested.append(self.run_pass(self.now))
            return read_local(machine)

        def send_claimed(batch: sittings.ReminderBatch) -> PushSent | PushFailed:
            with locked_history(self.root / ".local/state/accounts/login_sittings") as held:
                self.assertIsInstance(held, ScheduleBusy)
            return send(batch)

        with (mock.patch.object(self, "read_local", side_effect=overlap) as local,
              mock.patch.object(self, "send", side_effect=send_claimed),
              mock.patch.object(sittings, "load_state", wraps=sittings.load_state) as load):
            _ = self.run_pass(self.now)
        self.assertEqual(nested, [[]])
        self.assertEqual(load.call_count, 2)
        local.assert_called_once_with("natedev")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.state().sitting, self.now)

    def read_now(self, at: datetime, machine: str = "natedev"
                 ) -> sittings.LoginDatesRead | ScheduleBusy | sittings.LoginReadOnOtherMachine:
        return sittings.read_now(at, configuration=conf.read(self.config), machine=lambda: machine,
                                 read_local=self.read_local)

    def test_read_now_replaces_local_dates_under_the_timer_lock(self) -> None:
        old_end = self.end("claude1", 2)
        sittings.save_state(sittings.reminder_state_path(), sittings.ReminderState(
            sitting=self.now, named={old_end}, local=(old_end,)))
        self.local = (self.end("claude1", 30),)
        at = self.now + timedelta(minutes=1)
        read_local = self.read_local

        def overlap(machine: str) -> tuple[sittings.LoginEnd, ...]:
            self.assertIsInstance(self.read_now(at), ScheduleBusy)
            self.assertEqual(self.run_pass(at), [])
            return read_local(machine)

        with mock.patch.object(self, "read_local", side_effect=overlap) as local:
            self.assertEqual(self.read_now(at), sittings.LoginDatesRead())
        local.assert_called_once_with("natedev")
        self.assertEqual(self.sent, [])
        self.assertEqual(self.state().named, set())
        self.assertEqual(self.state().local, self.local)

    def test_saves_drop_named_dates_only_when_the_same_account_has_a_different_date(self) -> None:
        at = self.now - timedelta(days=2)
        self.local = (self.end("claude1", -1), self.end("claude2", 0), self.end("claude3", 1))
        _ = self.run_pass(at)
        self.assertEqual(self.state().named, set(self.local))
        missing, retained = self.local[1:]
        self.local = (self.end("claude1", 29), retained)
        _ = self.run_pass(at + timedelta(minutes=30))
        self.assertEqual(self.state().named, {missing, retained})
        self.assertEqual(len(self.sent), 1)

    def test_sittings_name_one_account_each_in_end_date_order(self) -> None:
        self.local = (self.end("claude1", 22), self.end("claude2", 12), self.end("claude3", 17))
        for days in (0, 5, 10, 15):
            _ = self.run_pass(self.now + timedelta(days=days))
        self.assertEqual([kind for _, kind in self.sent], ["sitting", "sitting", "sitting"])
        for (push, _), expected in zip(self.sent, ("claude2", "claude3", "claude1"), strict=True):
            labels = [label for label in ("claude1", "claude2", "claude3") if label in push.body]
            self.assertEqual(labels, [expected])

    def test_next_login_request_selects_the_next_sitting_and_account(self) -> None:
        self.local = (self.end("claude1", 12), self.end("claude2", 18))
        _ = self.run_pass(self.now)
        policy = sittings.SittingPolicy.read(conf.read(self.config))
        state = self.state()
        at = self.now + timedelta(hours=1)
        request = sittings.next_login_request(at, policy, state, self.local)
        self.assertEqual(request, sittings.ScheduledLoginRequest(
            self.now + timedelta(days=5), sittings.ReminderBatch("sitting", (self.local[1],))))

    def test_next_request_matches_safety_and_sitting_delivery(self) -> None:
        policy = sittings.SittingPolicy.read(conf.read(self.config))
        cases: tuple[tuple[int, int, sittings.PushKind], ...] = (
            (2, 0, "safety"), (5, 2, "safety"), (8, 5, "sitting"))
        for ends_in, request_in, kind in cases:
            with self.subTest(ends_in=ends_in):
                self.sent.clear()
                early = self.end("claude2", ends_in)
                simultaneous = self.end("claude3", ends_in)
                self.local = (early, simultaneous)
                state = sittings.ReminderState(sitting=self.now)
                sittings.save_state(sittings.reminder_state_path(), state)
                request = sittings.next_login_request(self.now, policy, state, self.local)
                expected = (early, simultaneous) if kind == "safety" else (early,)
                self.assertEqual(request, sittings.ScheduledLoginRequest(
                    self.now + timedelta(days=request_in), sittings.ReminderBatch(kind, expected)))
                _ = self.run_pass(self.now + timedelta(days=request_in))
                self.assertEqual(self.sent[0], (sittings.reminder_push(expected), kind))

    def test_sitting_without_any_stored_date_records_the_sitting_without_a_push(self) -> None:
        _ = self.run_pass(self.now)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.state().sitting, self.now)
        self.local = (self.end("claude1", 5),)
        _ = self.run_pass(self.now + timedelta(minutes=1))
        self.assertEqual(self.sent, [])

    def test_missed_sittings_send_only_for_the_latest_sitting(self) -> None:
        self.local = (self.end("claude1", 30),)
        later = self.now + timedelta(days=23)
        _ = self.run_pass(later)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.state().sitting, self.now + timedelta(days=20))
        _ = self.run_pass(later)
        self.assertEqual(len(self.sent), 1)

    def test_safety_names_multiple_unnamed_accounts_at_the_margin_only_once(self) -> None:
        at = self.now - timedelta(days=1)
        self.local = (self.end("claude1", 2), self.end("claude2", 1), self.end("claude3", 8))
        _ = self.run_pass(at)
        self.assertEqual([kind for _, kind in self.sent], ["safety"])
        self.assertIn("claude1: Thu 11-19", self.sent[0][0].body)
        self.assertIn("claude2: Wed 11-18", self.sent[0][0].body)
        self.assertIn("On natedev, run /login", self.sent[0][0].body)
        self.assertNotIn("claude3", self.sent[0][0].body)
        self.assertNotIn("Mac", self.sent[0][0].body)
        _ = self.run_pass(at + timedelta(minutes=1))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.state().named, set(self.local[:2]))

    def test_missing_dates_keep_named_records_and_do_not_repeat_the_safety_push_when_dates_return(self) -> None:
        at = self.now - timedelta(days=1)
        local = self.end("claude1", 1)
        second = self.end("claude2", 1)
        self.local = (local, second)
        _ = self.run_pass(at)
        self.assertEqual([kind for _, kind in self.sent], ["safety"])
        self.local = ()
        _ = self.run_pass(at + timedelta(hours=1))
        self.assertEqual(self.state().named, {local, second})
        self.local = (local, second)
        _ = self.run_pass(at + timedelta(hours=2))
        self.assertEqual([kind for _, kind in self.sent], ["safety"])
        self.assertEqual(self.state().named, {local, second})
        self.assertEqual(self.retire_calls, [])

    def test_a_sitting_push_prevents_a_safety_push_for_the_same_end_date(self) -> None:
        self.local = (self.end("claude1", 2),)
        _ = self.run_pass(self.now)
        _ = self.run_pass(self.now + timedelta(days=1))
        self.assertEqual([kind for _, kind in self.sent], ["sitting"])

    def test_a_small_change_to_a_stored_end_does_not_repeat_the_reminder(self) -> None:
        original = sittings.LoginEnd("natedev", "claude1", self.now + timedelta(days=9, milliseconds=5))
        self.local = (original,)
        _ = self.run_pass(self.now)
        self.assertEqual([kind for _, kind in self.sent], ["sitting"])
        (original_key,) = self.state().accepted_batches

        shifted = sittings.LoginEnd(original.machine, original.account, original.at - timedelta(milliseconds=10))
        self.local = (shifted,)
        _ = self.run_pass(self.now + timedelta(days=5))
        self.assertEqual([kind for _, kind in self.sent], ["sitting"])
        self.assertEqual(self.state().named, {original})
        self.assertEqual(self.retire_calls, [])

        renewed = self.end("claude1", 30)
        self.local = (renewed,)
        _ = self.run_pass(self.now + timedelta(days=10))
        self.assertEqual([kind for _, kind in self.sent], ["sitting", "sitting"])
        self.assertEqual(self.state().named, {renewed})
        self.assertEqual(self.retire_calls, [original_key])

    def test_renewed_login_leaves_the_next_request_and_its_new_end_can_get_a_safety_push(self) -> None:
        self.local = (self.end("claude1", 1), self.end("claude2", 8))
        _ = self.run_pass(self.now)
        self.local = (self.end("claude1", 9), self.end("claude2", 8))
        _ = self.run_pass(self.now + timedelta(days=5))
        self.assertEqual(len(self.sent), 2)
        self.assertNotIn("claude1", self.sent[1][0].body)
        self.assertIn("claude2", self.sent[1][0].body)
        # Before the next sitting, a new end inside the safety margin is eligible.
        _ = self.run_pass(self.now + timedelta(days=6))
        self.assertEqual(self.sent[-1][1], "safety")
        self.assertIn(self.local[0], self.state().named)

    def test_renewal_records_when_a_local_end_moves_later(self) -> None:
        key = ("natedev", "claude1")
        self.local = (self.end("claude1", 14),)
        _ = self.run_pass(self.now)
        self.assertIsInstance(self.state().observed[key].renewal, sittings.NoRecordedTime)
        self.local = (self.end("claude1", 36),)
        at = self.now + timedelta(minutes=30)
        _ = self.run_pass(at)
        _ = self.run_pass(at + timedelta(minutes=1))
        self.assertEqual(self.state().observed[key].renewal, sittings.LoginRenewal(at, self.local[0].at))

    def test_renewal_uses_dates_saved_before_observation_records_existed(self) -> None:
        path = self.root / ".local/state/accounts/login_sittings.json"
        path.parent.mkdir(parents=True)
        old = self.end("claude1", 7)
        row = {"machine": old.machine, "label": old.account, "login_ends_at": old.at.isoformat()}
        _ = path.write_text(json.dumps({"named": [row]}), encoding="utf-8")
        self.local = (self.end("claude1", 30),)
        _ = self.run_pass(self.now)
        self.assertEqual(self.state().observed[(old.machine, old.account)].renewal,
                         sittings.LoginRenewal(self.now, self.local[0].at))

    def test_local_read_failure_retires_all_superseded_batches(self) -> None:
        dates = self.end("claude1", 12), self.end("claude2", 18)
        later = self.end("claude1", 39), self.end("claude2", 41)
        batches = {sittings.ReminderBatch("sitting", (end,)).key: (end,) for end in dates}
        sittings.save_state(sittings.reminder_state_path(), sittings.ReminderState(
            observed={(end.machine, end.account): sittings.ObservedLogin(end) for end in later},
            accepted_batches=batches))
        with (mock.patch.object(self, "read_local", side_effect=RuntimeError("fixture local read failed")),
              self.assertRaisesRegex(RuntimeError, "fixture local read failed")):
            _ = self.run_pass(self.now)

        self.assertEqual(self.retire_calls, list(batches))
        self.assertEqual(self.state().accepted_batches, {})
        self.assertEqual(self.sent, [])

    def test_legacy_dates_do_not_affect_local_reminders_or_retirement(self) -> None:
        local = self.end("claude1", 2)
        mac = self.end("claude1", 1, "mac")
        local_row = {"machine": local.machine, "label": local.account, "login_ends_at": local.at.isoformat()}
        mac_row = {"machine": mac.machine, "label": mac.account, "login_ends_at": mac.at.isoformat()}
        mixed = sittings.ReminderBatch("safety", (local, mac))
        path = sittings.reminder_state_path()
        path.parent.mkdir(parents=True)
        _ = path.write_text(json.dumps({
            "sitting": self.now.isoformat(), "named": [local_row, mac_row],
            "local": [local_row], "peer": [mac_row], "observed": [local_row, mac_row],
            "accepted_batches": {mixed.key: [local_row, mac_row]},
        }), encoding="utf-8")
        self.local = (local,)
        _ = self.run_pass(self.now)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.state().named, {local})
        self.assertEqual(self.state().accepted_batches, {mixed.key: (local,)})
        self.local = (self.end("claude1", 30),)
        _ = self.run_pass(self.now + timedelta(minutes=1))
        self.assertEqual(self.retire_calls, [mixed.key])
        self.assertEqual(self.state().accepted_batches, {})
        self.assertEqual(self.sent, [])

    def test_mac_only_batch_retries_retirement_without_sending_a_reminder(self) -> None:
        mac = self.end("claude3", 1, "mac")
        batch = sittings.ReminderBatch("safety", (mac,))
        sittings.save_state(sittings.reminder_state_path(), sittings.ReminderState(
            sitting=self.now, named={mac}, accepted_batches={batch.key: batch.ends}))

        self.retire_outcome = sittings.ReminderRetirementFailed("fixture error")
        lines = self.run_pass(self.now + timedelta(hours=1))
        self.assertIn("login sittings: retirement failed: fixture error", lines)
        self.assertEqual(self.state().accepted_batches, {batch.key: batch.ends})

        self.retire_outcome = sittings.ReminderRetired()
        _ = self.run_pass(self.now + timedelta(hours=2))
        _ = self.run_pass(self.now + timedelta(hours=3))
        self.assertEqual(self.retire_calls, [batch.key, batch.key])
        self.assertEqual(self.state().accepted_batches, {})
        self.assertEqual(self.state().named, set())
        self.assertEqual(self.sent, [])

    def test_retirement_keeps_a_batch_with_an_unknown_date(self) -> None:
        first = self.end("claude1", 12)
        second = self.end("claude2", 15)
        renewed = self.end("claude1", 40)
        batch = sittings.ReminderBatch("safety", (first, second))
        state = sittings.ReminderState(
            sitting=self.now,
            observed={(first.machine, first.account): sittings.ObservedLogin(renewed)},
            accepted_batches={batch.key: batch.ends},
        )
        sittings.save_state(self.root / ".local/state/accounts/login_sittings.json", state)

        _ = self.run_pass(self.now + timedelta(hours=1))

        self.assertEqual(self.retire_calls, [])
        self.assertEqual(self.state().accepted_batches, state.accepted_batches)

    def test_failed_retirement_save_still_tries_every_obsolete_batch(self) -> None:
        first, second = self.end("claude1", 12), self.end("claude2", 18)
        batches = {batch.key: batch.ends for batch in (
            sittings.ReminderBatch("sitting", (first,)), sittings.ReminderBatch("sitting", (second,)))}
        self.local = (self.end("claude1", 40), self.end("claude2", 41))
        path = self.root / ".local/state/accounts/login_sittings.json"
        save_state = sittings.save_state
        save_state(path, sittings.ReminderState(
            sitting=self.now, accepted_batches=batches.copy()))
        removal_writes: list[set[str]] = []

        def fail_removal(path: Path, state: sittings.ReminderState) -> None:
            if state.accepted_batches != batches:
                removal_writes.append(set(state.accepted_batches))
                raise OSError("fixture retirement save failed")
            save_state(path, state)

        with (mock.patch.object(sittings, "save_state", side_effect=fail_removal),
              self.assertRaisesRegex(OSError, "fixture retirement save failed")):
            _ = self.run_pass(self.now)

        self.assertEqual(self.retire_calls, list(batches))
        self.assertEqual(removal_writes, [set()])
        self.assertEqual(self.state().accepted_batches, batches)

        _ = self.run_pass(self.now + timedelta(minutes=1))
        self.assertEqual(self.retire_calls, list(batches) * 2)
        self.assertEqual(self.state().accepted_batches, {})
        self.assertEqual(self.sent, [])

    def test_failed_send_records_no_sitting_or_named_login_and_retries(self) -> None:
        self.local = (self.end("claude1", 1),)
        self.outcome = PushFailed("fixture send failed")
        _ = self.run_pass(self.now)
        self.assertIsInstance(self.state().sitting, sittings.NoRecordedTime)
        self.assertEqual(self.state().named, set())
        self.outcome = PushSent()
        _ = self.run_pass(self.now + timedelta(minutes=1))
        self.assertEqual([kind for _, kind in self.sent], ["sitting", "sitting"])
        self.assertEqual(self.state().sitting, self.now)

    def test_failed_safety_send_records_no_login_and_retries(self) -> None:
        self.local = (self.end("claude1", 1),)
        self.outcome = PushFailed("fixture send failed")
        _ = self.run_pass(self.now - timedelta(days=1))
        self.assertEqual(self.state().named, set())
        self.outcome = PushSent()
        _ = self.run_pass(self.now - timedelta(hours=12))
        self.assertEqual([kind for _, kind in self.sent], ["safety", "safety"])

    def test_other_machine_timer_skips_state_reads_and_transport(self) -> None:
        with (mock.patch.object(subprocess, "run", side_effect=AssertionError("unexpected process")),
              mock.patch.object(sittings, "load_state") as load,
              mock.patch.object(self, "read_local") as read):
            self.assertEqual(self.run_pass(self.now, "mac"), [])
            self.assertEqual(self.read_now(self.now, "mac"), sittings.LoginReadOnOtherMachine("natedev"))
        load.assert_not_called()
        read.assert_not_called()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.retire_calls, [])
        self.assertFalse(sittings.reminder_state_path().parent.exists())

    def test_local_dates_use_the_current_numbered_claude_login(self) -> None:
        current = self.claude_directory("claude1", "FIXTURE-ONE")
        _ = self.claude_directory("claude3", "fixture-unknown")
        reports = [agent_accounts.Report("Claude", email="fixture-one",
            source=agent_accounts.ClaudeDirectorySource(self.root / ".claude4"),
            login_ends_at=agent_accounts.LoginEndKnown(self.end("claude1", 5).at)),
            agent_accounts.Report("Claude", email="fixture-shared",
            source=agent_accounts.ClaudeDirectorySource(self.root / ".claude"),
            login_ends_at=agent_accounts.LoginEndKnown(self.end("claude2", 6).at)),
            agent_accounts.Report("Claude", email="fixture-previous",
            source=agent_accounts.ClaudeDirectorySource(current),
            login_ends_at=agent_accounts.LoginEndKnown(self.end("claude1", 7).at)),
            agent_accounts.Report("Claude", email="fixture-unknown",
            source=agent_accounts.ClaudeDirectorySource(self.root / ".claude3")),
            agent_accounts.Report("Codex", email="fixture-codex",
            source=agent_accounts.CodexHomeSource(self.root / ".codex1"))]
        usage_store.save(reports, self.now)
        self.assertEqual(sittings.local_dates("natedev"), (self.end("claude1", 5),))

    def test_deleted_account_has_no_date_even_when_its_stored_directory_link_remains(self) -> None:
        current = self.claude_directory("claude1", "fixture-1")
        removed = self.root / ".claude2"
        removed.mkdir()
        usage_store.save([agent_accounts.Report("Claude", email=f"fixture-{index}",
            source=agent_accounts.ClaudeDirectorySource(directory),
            login_ends_at=agent_accounts.LoginEndKnown(self.end(f"claude{index}", index).at))
            for index, directory in enumerate((current, removed), start=1)], self.now)
        removed.rmdir()
        self.assertIn(usage_store.directory_key("Claude", str(removed)), usage_store.load().directory_logins)
        self.assertEqual(sittings.local_dates("natedev"), (self.end("claude1", 1),))

    def test_sender_uses_the_batch_key_and_keeps_silence_enabled(self) -> None:
        ends = (self.end("claude1", 3), self.end("claude2", 4))
        kinds: tuple[sittings.PushKind, ...] = ("sitting", "safety")
        for kind in kinds:
            batch = sittings.ReminderBatch(kind, ends)
            self.assertEqual(batch.key, sittings.ReminderBatch(kind, ends[::-1]).key)
            for status in ("SENT", "KEPT", "REPLACED"):
                with (self.subTest(kind=kind, status=status),
                      mock.patch.object(review, "user_send_seconds", return_value=15),
                      mock.patch.object(send_budget, "user_seconds", return_value=25),
                      mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                          [], 0, f"{status}: fixture\n", "")) as send):
                    self.assertIsInstance(sittings.send_push(batch), PushSent)
                argv = cast(list[str], send.call_args.args[0])
                self.assertEqual(argv[argv.index("--key") + 1], batch.key)
                self.assertTrue(batch.key.startswith(f"login-{kind}-"))
                self.assertEqual(argv[argv.index("--text-id") + 1], sittings.TEXT_ID)
                self.assertEqual(argv[argv.index("--from") + 1], "accounts")
                self.assertEqual(argv[argv.index("--need") + 1], "note")
                self.assertNotIn("--through-silence", argv)
        with (mock.patch.object(review, "user_send_seconds", return_value=15),
              mock.patch.object(send_budget, "user_seconds", return_value=25),
              mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", ""))):
            self.assertIsInstance(sittings.send_push(sittings.ReminderBatch("safety", ends)), PushFailed)

    def test_silence_keeps_two_sittings_and_retry_reuses_its_key(self) -> None:
        self.local = (self.end("claude1", 12), self.end("claude2", 18))
        attempts: list[str] = []
        retained: dict[str, str] = {}

        def submit(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            key = argv[argv.index("--key") + 1]
            attempts.append(key)
            if len(attempts) == 1:
                return subprocess.CompletedProcess(argv, 3, "FAILED: fixture\n", "")
            retained[key] = argv[argv.index("--value") + 1]
            return subprocess.CompletedProcess(argv, 0, "KEPT: fixture\n", "")

        with (mock.patch.object(self, "send", side_effect=sittings.send_push),
              mock.patch.object(review, "user_send_seconds", return_value=15),
              mock.patch.object(send_budget, "user_seconds", return_value=25),
              mock.patch.object(subprocess, "run", side_effect=submit)):
            _ = self.run_pass(self.now)
            _ = self.run_pass(self.now + timedelta(minutes=1))
            _ = self.run_pass(self.now + timedelta(days=5))

        first, retry, second = attempts
        self.assertEqual(first, retry)
        self.assertNotEqual(first, second)
        self.assertEqual(retained, {first: "accounts=claude1: Sun 11-29",
                                    second: "accounts=claude2: Sat 12-05"})
        self.assertEqual(self.state().named, set(self.local))

    def test_renewal_retires_a_held_batch_and_keeps_a_current_batch(self) -> None:
        first = self.end("claude1", 12)
        second = self.end("claude2", 18)
        self.local = (first, second)
        first_key = sittings.ReminderBatch("sitting", (first,)).key
        second_key = sittings.ReminderBatch("sitting", (second,)).key
        retained: set[str] = set()

        def transport(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            key = argv[argv.index("--key") + 1]
            if "retire" in argv:
                retained.remove(key)
                return subprocess.CompletedProcess(argv, 0, "dropped 1 kept push\n", "")
            retained.add(key)
            return subprocess.CompletedProcess(argv, 0, "KEPT: fixture\n", "")

        with (mock.patch.object(self, "send", side_effect=sittings.send_push) as send,
              mock.patch.object(self, "retire", side_effect=sittings.retire_push),
              mock.patch.object(review, "user_send_seconds", return_value=15),
              mock.patch.object(send_budget, "user_seconds", return_value=45),
              mock.patch.object(subprocess, "run", side_effect=transport) as submit):
            _ = self.run_pass(self.now)
            _ = self.run_pass(self.now + timedelta(days=5))
            self.assertEqual(retained, {first_key, second_key})
            self.assertEqual(self.state().accepted_batches, {first_key: (first,), second_key: (second,)})

            self.local = (self.end("claude1", 40), second)
            _ = self.run_pass(self.now + timedelta(days=6))
            _ = self.run_pass(self.now + timedelta(days=7))

        self.assertEqual(send.call_count, 2)
        self.assertEqual(submit.call_count, 3)
        argv = cast(list[str], submit.call_args.args[0])
        self.assertEqual(argv[-7:], ["retire", "--to", "user", "--from", "accounts", "--key", first_key])
        self.assertEqual(submit.call_args.kwargs["timeout"], 45)
        self.assertEqual(retained, {second_key})
        self.assertEqual(self.state().accepted_batches, {second_key: (second,)})

    def test_failed_retirement_retains_the_batch_and_retries(self) -> None:
        original = self.end("claude1", 12)
        self.local = (original,)
        _ = self.run_pass(self.now)
        key = sittings.ReminderBatch("sitting", (original,)).key
        self.local = (self.end("claude1", 40),)
        self.retire_outcome = sittings.ReminderRetirementFailed("fixture error")
        lines = self.run_pass(self.now + timedelta(hours=1))
        self.assertIn("login sittings: retirement failed: fixture error", lines)
        self.assertEqual(self.state().accepted_batches, {key: (original,)})

        self.retire_outcome = sittings.ReminderRetired()
        _ = self.run_pass(self.now + timedelta(hours=2))
        _ = self.run_pass(self.now + timedelta(hours=3))

        self.assertEqual(self.retire_calls, [key, key])
        self.assertEqual(self.state().accepted_batches, {})
        self.assertEqual(len(self.sent), 1)


if __name__ == "__main__":
    _ = unittest.main()
