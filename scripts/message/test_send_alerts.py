"""Test message alerts."""

from __future__ import annotations

from scripts.production import list_records
from scripts.lint.memory_test_support import commit_config_fixture, write_config_fixture
import io
import builtins
import errno
import fcntl
import hashlib
import json
import os
import socket
import subprocess
import shlex
import shutil
import sys
import tempfile
import time
import unittest
from collections.abc import Callable
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import final, TextIO, cast
from unittest import mock
from uuid import uuid4
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.stop_injection_test_support import InjectedStop, stop_once, stop_in_child
from scripts.mac_test.mac_ssh_test_support import hidden_exit_codes, printed
from scripts.notify.push_reference import PushIdentity
from scripts.message import review_hold, send, send_budget
from scripts.message import failed_lookup
from scripts.message.send_result import SEND_CLOSED_EXIT
from scripts.lib import conf, process_start, peer_reach
from scripts.production import fake_unit_host, staff
from scripts.message import send_result
from scripts.message import rca
from scripts.notify import pushover, review
from scripts.notify import push_texts
from scripts.notify import push_reference
from scripts.message import postmaster
from scripts.notify import silence
from scripts.message import codex_daemon
from scripts.message.codex_test_support import FakeDaemon, daemon_session_row, receive_frame, reply, send_frame
from scripts.message import roster
from scripts.message import sessions, session_records
from scripts.lib.user_zone import user_zone
from scripts.notify.user_action import REFUSED_BEFORE_SENDING, ActionRequired, NoActionRequired
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production.staff_test_support import duty_holder_fixture, fixture_runtime_id, isolated_staff_file
from scripts.message.send_test_support import (
    REAL_OPEN_CASE, SendFixture, local_options, registered_arguments, registered_main,
    without_sent_header, write_send_config, setUpModule as setUpModule,
)


@final
class SendTests(SendFixture):
    def test_relay_acceptance_survives_a_stop_and_a_replacement_conversation(self) -> None:
        self.session("before", "Recipient")
        self.session("after", "Replacement")
        options = local_options(["--to", "session:before", "--key", "notice", "--repeat-minutes", "30",
                                 "--recipient-key", "logical-recipient", "--from", "fixture", "--text", "Notice"])
        write_keys = review_hold.write_message_keys

        def stop_after_first_acceptance_write(directory: Path, records: object) -> None:
            write_keys(directory, records)
            if directory == self.root and self.relayed:
                raise KeyboardInterrupt

        with (mock.patch.object(review_hold, "write_message_keys", side_effect=stop_after_first_acceptance_write),
              self.assertRaises(KeyboardInterrupt)):
            _ = send.send(options)
        accepted = self.claims("notice")
        replacement = options._replace(selection=send.RosterLookup("session:after"))
        self.assertEqual(send.send(replacement).outcome, "skipped")
        self.assertEqual(accepted, {"session:before": accepted["session:before"],
                                    "logical-recipient": accepted["session:before"]})
        self.assertEqual([message.to for message in self.relayed], [f"uds:{self.root / 'before.sock'}"])

    def test_keyed_staff_recipient_restart_preserves_repeat_window(self) -> None:
        self.session("before", "resources")
        member = staff.StaffRow(staff.StaffId("fixed"), "unit", "resources", staff.StaffRoot(),
                                current_session=staff.StaffId("before"), unit_type=staff.UnitDetails("direct"))
        self.staff_rows = {"fixed": member}
        options = local_options(["--to", "fixed", "--key", "settings-result", "--repeat-minutes", "120",
                                 "--text", "The local key needs attention."])
        started = send.now()
        with (mock.patch.object(send, "now", return_value=started),
              mock.patch.object(session_records, "read_registry", wraps=session_records.read_registry) as discovery,
              mock.patch.object(sessions, "read_registry", new=discovery)):
            self.assertEqual(send.send(options).outcome, "sent")
        discovery.assert_called_once_with()
        caller_record = self.root / "caller-completion.json"
        self.assertFalse(caller_record.exists())
        self.session("after", "resources")
        self.staff_rows = {"fixed": replace(member, current_session=staff.StaffId("after"))}
        (self.root / "sessions/before.json").unlink()
        (self.root / "before.sock").unlink()
        with (mock.patch.object(send, "now", return_value=started + timedelta(minutes=1)),
              mock.patch.object(session_records, "read_registry", wraps=session_records.read_registry) as discovery,
              mock.patch.object(sessions, "read_registry", new=discovery)):
            self.assertEqual(send.send(options).outcome, "skipped")
        discovery.assert_called_once_with()
        self.assertEqual(len(self.relayed), 1)
        self.assertEqual(self.relayed[0].to, f"uds:{self.root / 'before.sock'}")
        self.assertEqual(self.claims("settings-result"), {"staff:fixed": started.isoformat()})
        self.assertFalse(caller_record.exists())
        self.assertEqual([row["to"] for row in self.log()], ["session:before", "session:after"])

    def test_staff_name_restart_preserves_repeat_window(self) -> None:
        options = local_options(["--to", "morty", "--key", "notice", "--repeat-minutes", "30", "--text", "Notice"])
        started = send.now()
        for index, identity in enumerate(("before", "after")):
            entry = self.claude_row(identity, "morty")
            self.staff_rows = {"fixed": staff.StaffRow(staff.StaffId("fixed"), "unit", "morty", staff.StaffRoot(),
                                                       current_session=staff.StaffId(identity))}
            with (mock.patch.object(roster, "roster", return_value=roster.Roster([entry], [])),
                  mock.patch.object(send, "now", return_value=started + timedelta(minutes=index))):
                self.assertEqual(send.send(options).outcome, "sent" if index == 0 else "skipped")
            (self.root / "sessions" / f"{identity}.json").unlink()
        self.assertEqual(len(self.relayed), 1)
        self.assertEqual(self.claims("notice"), {"staff:fixed": started.isoformat()})

    def test_staff_aliases_share_one_repeat_window(self) -> None:
        self.session("current", "transport label")
        runner = staff.StaffRow(staff.StaffId("runner"), "showrunner", "builds", staff.StaffRoot(),
                               current_session=staff.StaffId("runner"))
        member = staff.StaffRow(staff.StaffId("fixed"), "unit", "resources", staff.ReportsTo(runner.id),
                               current_session=staff.StaffId("current"), unit_type=staff.UnitDetails("direct"))
        self.staff_rows = {row.id: row for row in (runner, member)}
        started = send.now()
        targets = ("resources", "fixed", "resources", "builds/resources", "staff:fixed",
                   "session:current", "codex:current", f"uds:{self.root / 'current.sock'}")
        with mock.patch.object(send, "now", return_value=started):
            for index, target in enumerate(targets):
                with self.subTest(target=target):
                    result = send.send(local_options(["--to", target, "--key", "notice",
                                                      "--repeat-minutes", "30", "--text", "Notice"]))
                    self.assertEqual(result.outcome, "sent" if index in (0, 5) else "skipped")
        self.assertEqual(len(self.relayed), 2)
        self.assertEqual(self.claims("notice"), {"staff:fixed": started.isoformat(), "session:current": started.isoformat()})

    def test_nonstaff_explicit_addresses_keep_separate_repeat_windows(self) -> None:
        self.session("one", "one")
        self.session("two", "two")
        entries = [self.daemon_row(identity) for identity in ("thread-one", "thread-two")]
        self.staff_rows.clear()
        targets = ("session:one", "session:two", f"uds:{self.root / 'one.sock'}",
                   f"uds:{self.root / 'two.sock'}", "codex:thread-one", "codex:thread-two")
        started = send.now()
        with (mock.patch.object(roster, "roster", return_value=roster.Roster(entries, [])),
              mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.Queued()) as queue,
              mock.patch.object(send, "now", return_value=started)):
            for target in targets:
                key = target.split(":", 1)[0]
                options = local_options(["--to", target, "--key", key, "--repeat-minutes", "30", "--text", target])
                with self.subTest(target=target):
                    self.assertEqual(send.send(options).outcome, "sent")
                    self.assertEqual(send.send(options).outcome, "skipped")
                    recipient = f"session:{Path(target.removeprefix('uds:')).stem}" if target.startswith("uds:") else target
                    self.assertEqual(self.claims(key)[recipient], started.isoformat())
            for prefix in ("session", "uds", "codex"):
                expected = ({f"session:{identity}": started.isoformat() for identity in ("one", "two")}
                            if prefix == "uds" else {target: started.isoformat() for target in targets if target.startswith(prefix + ":")})
                self.assertEqual(self.claims(prefix), expected)
        self.assertEqual(len(self.relayed), 4)
        self.assertEqual(queue.call_count, 2)

    def test_staff_repeat_finds_deliveries_to_current_and_former_sessions(self) -> None:
        started = send.now()
        identity = staff.StaffId("fixed")
        former = staff.OwnerReceipt(identity, staff.StaffId("middle"), "claude", send.machine(), started)
        self.session("fixed", "original")
        self.session("current", "resources")
        for current, previous in (("fixed", "fixed"), ("current", "current"), ("current", "fixed"), ("current", "middle")):
            with self.subTest(current=current, previous=previous):
                self.staff_rows = {"fixed": staff.StaffRow(identity, "unit", "resources", staff.StaffRoot(),
                    current_session=staff.StaffId(current), unit_type=staff.UnitDetails("direct"), owner_receipts=(former,))}
                key = f"review:{current}-{previous}"
                claims = {f"session:{previous}": started.isoformat()}
                _ = (self.root / "keys.json").write_text(json.dumps({key: {"last": claims}}))
                for flags in ([], ["--recipient-key", "fixed", "--review-delivery"]):
                    result = self.send("--to", "staff:fixed", "--key", key, "--repeat-minutes", "30",
                                       "--text", "Notice", *flags)
                    self.assertEqual(result.outcome, "skipped", result.detail)
                    self.assertEqual(self.claims(key), claims)
        self.assertEqual(self.relayed, [])

    def test_staff_repeat_checks_do_not_use_unrelated_sessions_or_raw_claims(self) -> None:
        self.session("current", "resources")
        self.staff_rows = {"fixed": staff.StaffRow(staff.StaffId("fixed"), "unit", "resources", staff.StaffRoot(),
                                                  current_session=staff.StaffId("current"), unit_type=staff.UnitDetails("direct"))}
        started = send.now()
        socket_address = f"uds:{self.root / 'current.sock'}"
        native_claims = {address: started.isoformat() for address in ("session:unrelated", socket_address)}
        path = self.root / "keys.json"
        _ = path.write_text(json.dumps({"notice": {"last": native_claims}}))
        options = local_options(["--to", "fixed", "--key", "notice", "--repeat-minutes", "30", "--text", "Notice"])
        with mock.patch.object(send, "now", return_value=started + timedelta(minutes=1)):
            self.assertEqual(send.send(options).outcome, "sent")
        with mock.patch.object(send, "now", return_value=started + timedelta(minutes=2)):
            self.assertEqual(send.send(options).outcome, "skipped")
        self.assertEqual(self.claims("notice"), {**native_claims,
                                               "staff:fixed": (started + timedelta(minutes=1)).isoformat()})
        self.assertEqual(len(self.relayed), 1)
    def test_pending_repeat_retains_a_settings_notice_until_the_reader_accepts_it(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        from scripts.settings import local_key_notices as notices

        self.session("recipient", "recipient")
        identity = staff.StaffId("recipient")
        self.staff_rows[identity] = staff.StaffRow(identity, "producer", "recipient", staff.StaffRoot(),
            current_session=identity, duties=(staff.Duty.SETTINGS_KEY_NOTICES,))
        _ = (self.root / "config/settings.conf").write_text("local_key_notice_to=settings-key-notices\n")
        notices.record(self.root, "fixture", ["firstKey"])
        outcomes: list[str] = []
        ledger = self.root / notices.LEDGER
        started = send.now()

        def invoke(arguments: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            result = send.send(local_options(arguments[2:]))
            outcomes.append(result.outcome)
            return subprocess.CompletedProcess(arguments, send_result.EXIT[result.outcome],
                                               result.outcome.upper() + ": " + result.detail, "")

        def overlap(message: send.Message, timeout: float) -> send.Result:
            del message, timeout
            with mock.patch.object(send, "now", return_value=started + timedelta(seconds=1)):
                notices.deliver(self.root, "fixture")
            self.assertEqual(outcomes, ["pending"])
            self.assertEqual(notices.read_history(ledger)["fixture"]["firstKey"], "pending")
            self.assertEqual(self.relayed, [])
            return send.Result("failed", "The first delivery failed.")

        with (mock.patch.object(subprocess, "run", side_effect=invoke),
              mock.patch.object(review_hold, "batch_wait", return_value=review_hold.NoBatchWait.DIRECT),
              mock.patch.object(send, "now", return_value=started), redirect_stderr(io.StringIO())):
            with mock.patch.object(send, "relay", overlap):
                notices.deliver(self.root, "fixture")
            self.assertEqual(outcomes, ["pending", "kept"])
            self.assertEqual(notices.read_history(ledger)["fixture"]["firstKey"], "accepted")
            with mock.patch.object(send, "now", return_value=started + timedelta(seconds=2)):
                notices.deliver(self.root, "fixture")
            self.assertEqual(outcomes, ["pending", "kept"])
        self.assertEqual(self.relayed, [])
        original, = send.read_queue(send.queue_path(send.staff_queue_key(identity)))
        self.assertIn("Settings key firstKey is local on fixture.", original["text"])
        notice = send.queue_path(send.staff_queue_key(send.PENDING_READER))
        entry, = send.read_queue(notice)
        self.assertIn("Settings key firstKey is local on fixture.", entry["text"])
        key = entry["key"]
        assert key is not None
        with mock.patch.object(send, "now", return_value=started + timedelta(seconds=3)):
            repeat = self.send("--to", entry["to"], "--key", key, "--once-per-key", "--text", entry["text"])
        self.assertEqual(repeat.outcome, "skipped", repeat.detail)
        self.assertEqual(send.read_queue(notice), [entry])
        self.assertEqual(self.relayed, [])

    def test_pending_remote_result_releases_the_originating_claim(self) -> None:
        options = send.parse(["--machine", "mac", "--to", "session:recipient", "--from", "test",
                              "--key", "pending-remote", "--repeat-minutes", "30", "--text", "Notice"])
        with mock.patch.object(send, "run", return_value=(5, "PENDING: remote delivery is active", "")):
            self.assertEqual(send.send(options).outcome, "pending")
        self.assertEqual(self.claims("pending-remote"), {})

    def test_interrupted_relay_claim_does_not_expire_without_a_definite_result(self) -> None:
        self.session("recipient", "Recipient")
        started = send.now()
        for key in ("notice", "github.keys_cold:fixture"):
            with self.subTest(key=key):
                options = local_options(["--to", "recipient", "--key", key,
                                         "--repeat-minutes", str(timedelta.max.days * 1440),
                                         "--text", f"Notice for {key}"])
                with (mock.patch.object(send, "now", return_value=started),
                      mock.patch.object(send, "relay", side_effect=KeyboardInterrupt)):
                    with self.assertRaises(KeyboardInterrupt):
                        _ = send.send(options)
                before = (self.root / "keys.json").read_bytes()
                for seconds in (send.delivery_timeout() - 1, send.delivery_timeout() + 1, send.delivery_timeout() * 2 + 2):
                    with mock.patch.object(send, "now", return_value=started + timedelta(seconds=seconds)):
                        self.assertEqual(send.send(options).outcome, "pending")
                    self.assertEqual((self.root / "keys.json").read_bytes(), before)
                    self.assertEqual(self.relayed, [])
                self.assertEqual(self.claims(key), {"staff:recipient": started.isoformat()})
        self.assertEqual(len(self.relayed), 0)

    def test_pending_claim_uses_the_first_senders_effective_delivery_limit(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        self.session("recipient", "Recipient")
        started = send.now()
        for target, transport, limit in (("recipient", "relay", 120), ("user", "user", 205)):
            with self.subTest(target=target):
                options = local_options(["--to", target, "--key", f"limit-{target}", "--timeout", "120",
                                         "--repeat-minutes", "30", "--text", f"Notice for {target}",
                                         *(["--summary", "Delivery limit", "--no-action"] if target == "user" else [])])
                retry = options._replace(timeout=1)

                def overlap(*arguments: object, **keywords: object) -> send.Result:
                    del arguments, keywords
                    before = (self.root / "keys.json").read_bytes()
                    with mock.patch.object(send, "now", return_value=started + timedelta(seconds=41)):
                        self.assertEqual(send.send(retry).outcome, "pending")
                    self.assertEqual((self.root / "keys.json").read_bytes(), before)
                    with (mock.patch.object(send, "now", return_value=started + timedelta(seconds=limit - 1)),
                          mock.patch.object(send, transport) as blocked):
                        self.assertEqual(send.send(retry).outcome, "pending")
                        blocked.assert_not_called()
                    with (mock.patch.object(send, "now", return_value=started + timedelta(seconds=limit + 1)),
                          mock.patch.object(send, transport, return_value=send.Result("sent", "fixture accepted")) as delivered):
                        self.assertEqual(send.send(retry).outcome, "pending" if target == "recipient" else "sent")
                        if target == "recipient":
                            delivered.assert_not_called()
                        else:
                            delivered.assert_called_once()
                    return send.Result("failed", "The first delivery failed.")

                with (mock.patch.object(review, "user_send_seconds", return_value=205),
                      mock.patch.object(send, "now", return_value=started),
                      mock.patch.object(send, transport, side_effect=overlap) as first):
                    self.assertEqual(send.send(options).outcome, "kept" if target == "recipient" else "failed")
                    first.assert_called_once()
                with mock.patch.object(send, "now", return_value=started + timedelta(seconds=limit + 2)):
                    self.assertEqual(send.send(options).outcome, "sent" if target == "recipient" else "skipped")

    def test_legacy_pending_timestamp_uses_the_default_delivery_limit(self) -> None:
        self.session("recipient", "Recipient")
        started = send.now()
        path = self.root / "keys.json"
        state = {"last": {"staff:recipient": started.isoformat()},
                 "pending": {"staff:recipient": started.isoformat()}}
        _ = path.write_text(json.dumps({"notice": state}))
        before = path.read_bytes()
        options = local_options(["--to", "recipient", "--key", "notice", "--repeat-minutes", "30", "--text", "Notice"])
        with mock.patch.object(send, "now", return_value=started + timedelta(seconds=send.delivery_timeout() - 1)):
            self.assertEqual(send.send(options).outcome, "pending")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.relayed, [])
        with mock.patch.object(send, "now", return_value=started + timedelta(seconds=send.delivery_timeout() + 1)):
            self.assertEqual(send.send(options).outcome, "sent")
        self.assertEqual(len(self.relayed), 1)

    def test_staff_claim_blocks_its_successor_until_the_first_attempt_fails(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        self.session("before", "resources")
        member = staff.StaffRow(staff.StaffId("fixed"), "unit", "resources", staff.StaffRoot(),
                               current_session=staff.StaffId("before"), unit_type=staff.UnitDetails("direct"))
        self.staff_rows = {"fixed": member}
        started = send.now()
        options = local_options(["--to", "fixed", "--key", "notice", "--repeat-minutes", "30", "--text", "Notice"])
        def overlap(message: send.Message, timeout: float) -> send.Result:
            del message, timeout
            self.session("after", "resources")
            self.staff_rows = {"fixed": replace(member, current_session=staff.StaffId("after"))}
            with (mock.patch.object(send, "now", return_value=started + timedelta(minutes=31)),
                  mock.patch.object(send, "relay") as successor):
                self.assertEqual(send.send(options).outcome, "pending")
                successor.assert_not_called()
            return send.Result("failed", "earlier delivery failed")
        with mock.patch.object(send, "now", return_value=started), mock.patch.object(send, "relay", overlap):
            self.assertEqual(send.send(options).outcome, "kept")
        with mock.patch.object(send, "now", return_value=started + timedelta(minutes=31)):
            self.assertEqual(send.send(options).outcome, "sent")
        with mock.patch.object(send, "now", return_value=started + timedelta(minutes=32)):
            self.assertEqual(send.send(options).outcome, "skipped")
        self.assertEqual(self.claims("notice"), {"staff:fixed": (started + timedelta(minutes=31)).isoformat()})

    def test_failed_send_can_retry_after_a_socket_retry_skips_its_claim(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        self.session("recipient", "Recipient")
        self.staff_rows.clear()
        started = send.now()
        address = f"uds:{self.root / 'recipient.sock'}"
        options = local_options(["--to", "session:recipient", "--key", "notice",
                                 "--repeat-minutes", "30", "--text", "Notice"])

        def overlap(message: send.Message, timeout: float) -> send.Result:
            del message, timeout
            with mock.patch.object(send, "now", return_value=started + timedelta(seconds=1)):
                self.assertEqual(send.send(options._replace(selection=send.RosterLookup(address))).outcome, "pending")
            self.assertEqual(self.claims("notice"), {"session:recipient": started.isoformat()})
            return send.Result("failed", "The first delivery failed.")

        with mock.patch.object(send, "now", return_value=started), mock.patch.object(send, "relay", overlap):
            self.assertEqual(send.send(options).outcome, "kept")
        self.assertEqual(self.claims("notice"), {})
        self.assertEqual(self.relayed, [])
        with mock.patch.object(send, "now", return_value=started + timedelta(seconds=2)):
            self.assertEqual(send.send(options._replace(selection=send.RosterLookup(address))).outcome, "sent")
        self.assertEqual(len(self.relayed), 1)
        self.assertEqual(self.claims("notice"), {"session:recipient": (started + timedelta(seconds=2)).isoformat()})

    def test_failed_claim_keeps_another_recipients_claim_at_the_same_timestamp(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        self.session("first", "First")
        self.session("second", "Second")
        started = send.now()
        options = local_options(["--to", "first", "--key", "notice", "--repeat-minutes", "30", "--text", "Notice"])

        def overlap(message: send.Message, timeout: float) -> send.Result:
            del message, timeout
            with mock.patch.object(send, "relay", self.relay):
                self.assertEqual(send.send(options._replace(selection=send.RosterLookup("second"))).outcome, "sent")
            return send.Result("failed", "The first recipient is unavailable.")

        with mock.patch.object(send, "now", return_value=started), mock.patch.object(send, "relay", overlap):
            self.assertEqual(send.send(options).outcome, "kept")
        self.assertEqual(self.claims("notice"), {"staff:second": started.isoformat()})
        self.assertEqual(send.send(options._replace(selection=send.RosterLookup("second"))).outcome, "skipped")
        self.assertEqual(len(self.relayed), 1)

    def test_name_retry_does_not_remove_an_explicit_recipients_window(self) -> None:
        entry = self.claude_row("recipient", "morty")
        started = send.now()
        options = local_options(["--to", "session:recipient", "--key", "notice", "--repeat-minutes", "30", "--text", "Notice"])
        named = options._replace(selection=send.RosterLookup("morty"))
        expires = started + timedelta(minutes=30)
        with (mock.patch.object(send, "now", return_value=started) as clock,
              mock.patch.object(roster, "roster", return_value=roster.Roster([entry], []))):
            self.assertEqual(send.send(options).outcome, "sent")
            clock.return_value = expires - timedelta(seconds=1)
            self.assertEqual(send.send(named).outcome, "skipped")
            self.assertEqual(send.send(options).outcome, "skipped")
            self.assertEqual(self.claims("notice"), {"session:recipient": started.isoformat()})
            self.assertEqual(len(self.relayed), 1)
            clock.return_value = expires
            self.assertEqual(send.send(named).outcome, "sent")
        self.assertEqual(self.claims("notice"), {"staff:recipient": expires.isoformat(), "session:recipient": started.isoformat()})
        self.assertEqual(len(self.relayed), 2)

    def test_failed_alias_claim_keeps_an_older_successful_logical_claim(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        entry = self.claude_row("recipient", "morty")
        self.staff_rows.clear()
        started = send.now()
        options = local_options(["--to", "session:recipient", "--key", "notice", "--repeat-minutes", "30", "--text", "Notice"])
        options = options._replace(recipient_identity=send.LogicalRecipientIdentity("morty"))

        def overlap(message: send.Message, timeout: float) -> send.Result:
            del message, timeout
            before = (self.root / "keys.json").read_bytes()
            self.assertEqual(send.send(options._replace(recipient_identity=send.TransportRecipientIdentity())).outcome, "pending")
            self.assertEqual((self.root / "keys.json").read_bytes(), before)
            return send.Result("failed", "The alias delivery failed.")

        with mock.patch.object(roster, "roster", return_value=roster.Roster([entry], [])):
            with mock.patch.object(send, "now", return_value=started):
                self.assertEqual(send.send(options).outcome, "sent")
            with (mock.patch.object(send, "now", return_value=started + timedelta(seconds=1)),
                  mock.patch.object(send, "relay", overlap)):
                self.assertEqual(send.send(options._replace(selection=send.RosterLookup("session:recipient"), repeat_minutes=0)).outcome, "kept")
            self.assertEqual(send.send(options).outcome, "skipped")
        self.assertEqual(self.claims("notice"), {"morty": started.isoformat(), "session:recipient": started.isoformat()})
        self.assertEqual(len(self.relayed), 1)

    def test_queued_staff_message_reaches_its_new_session_once(self) -> None:
        self.session("before", "resources")
        member = staff.StaffRow(staff.StaffId("fixed"), "unit", "resources", staff.StaffRoot(),
                               current_session=staff.StaffId("before"), unit_type=staff.UnitDetails("direct"))
        self.staff_rows = {"fixed": member}
        started = send.now()
        options = local_options(["--to", "fixed", "--key", "notice", "--repeat-minutes", "120", "--text", "Queued notice"])
        self.outcome = send.Result("queued", "relay unavailable")
        with mock.patch.object(send, "now", return_value=started):
            self.assertEqual(send.send(options).outcome, "queued")
            self.session("other", "Other")
            self.assertEqual(send.send(options._replace(selection=send.RosterLookup("other"), text="Other notice")).outcome, "queued")
        self.session("after", "resources")
        other = self.staff_rows["other"]
        self.staff_rows = {"fixed": replace(member, current_session=staff.StaffId("after")), "other": other}
        (self.root / "sessions/before.json").unlink()
        (self.root / "before.sock").unlink()
        self.outcome = send.Result("sent", "delivered")
        with mock.patch.object(send, "now", return_value=started + timedelta(minutes=1)):
            self.assertEqual(send.send(options).outcome, "skipped")
        damaged = send.queue_path("session-damaged")
        _ = damaged.write_bytes(b"\xff\xfe\n")
        delivered = send.pending("session:after")
        self.assertEqual(delivered.count("Queued notice"), 1)
        self.assertNotIn("Other notice", delivered)
        self.assertEqual(send.pending("session:after"), "")
        self.assertEqual(send.pending("session:other").count("Other notice"), 1)
        self.assertEqual(send.pending("session:before"), "")
        self.assertEqual(send.read_queue(send.queue_path("session-before")), [])
        self.assertEqual(damaged.read_bytes(), b"\xff\xfe\n")
        self.assertEqual(len(self.relayed), 2)
        self.assertEqual(self.claims("notice"), {"staff:fixed": started.isoformat(), "staff:other": started.isoformat()})

    def test_expired_staff_retry_replaces_the_previous_sessions_queued_body(self) -> None:
        self.session("before", "resources")
        member = staff.StaffRow(staff.StaffId("fixed"), "unit", "resources", staff.StaffRoot(),
                               current_session=staff.StaffId("before"), unit_type=staff.UnitDetails("direct"))
        self.staff_rows = {"fixed": member}
        started = send.now()
        options = local_options(["--to", "fixed", "--key", "notice", "--repeat-minutes", "30", "--text", "Older body"])
        self.outcome = send.Result("queued", "relay unavailable")
        with mock.patch.object(send, "now", return_value=started):
            self.assertEqual(send.send(options).outcome, "queued")
        self.session("after", "resources")
        self.staff_rows = {"fixed": replace(member, current_session=staff.StaffId("after"))}
        (self.root / "sessions/before.json").unlink()
        (self.root / "before.sock").unlink()
        other = send.StableRecipient("staff:other")
        for target in ("session:before", "session:after"):
            for key, body in (("notice", "Other recipient"), ("unrelated", "Unrelated key"), (None, "Unkeyed body")):
                send.enqueue(send.Message(target, "Sender", "", body, key), "unavailable", started, recipient=other)
        paths = [send.queue_path("session-before"), send.queue_path("session-after"),
                 send.queue_path(send.staff_queue_key(member.id))]
        preserved = {path: [entry for entry in send.read_queue(path) if entry.get("stable_recipient") == other.value]
                     for path in paths}
        with mock.patch.object(send, "now", return_value=started + timedelta(minutes=31)):
            self.assertEqual(send.send(options._replace(text="Newer body")).outcome, "queued")
        queued = [entry for path in paths for entry in send.read_queue(path)
                  if entry.get("stable_recipient") == "staff:fixed"]
        self.assertEqual([entry["text"] for entry in queued], ["Newer body"])
        for path in paths:
            self.assertEqual([entry for entry in send.read_queue(path) if entry.get("stable_recipient") == other.value],
                             preserved[path])
        delivered = send.pending("session:after")
        self.assertEqual(delivered.count("Queued message "), 1)
        self.assertIn("Newer body", delivered)
        self.assertNotIn("Older body", delivered)
        self.assertEqual(send.pending("session:after"), "")
        for path in paths:
            self.assertEqual(send.read_queue(path), preserved[path])

    def test_older_delivery_keeps_the_newer_sends_queued_body(self) -> None:
        self.assert_older_send_preserves_newer_queue(send.Result("sent", "Older delivery finished."), restart=False)

    def test_older_enqueue_keeps_the_newer_sends_queued_body_after_a_restart(self) -> None:
        self.assert_older_send_preserves_newer_queue(send.Result("queued", "Older delivery failed."), restart=True)

    def test_queue_order_keeps_the_second_send_when_the_clock_moves_back(self) -> None:
        self.session("recipient", "Recipient")
        self.outcome = send.Result("queued", "Delivery unavailable.")
        started = send.now()
        options = local_options(["--to", "recipient", "--from", "Sender", "--key", "notice",
                                 "--text", "Older body"])
        with (mock.patch.object(send, "now", return_value=started),
              mock.patch.object(time, "time_ns", return_value=200)):
            self.assertEqual(send.send(options).outcome, "queued")
        first = send.read_queue(send.queue_for("recipient"))[0]
        with (mock.patch.object(send, "now", return_value=started - timedelta(days=1)),
              mock.patch.object(time, "time_ns", return_value=100)):
            self.assertEqual(send.send(options._replace(text="Newer body")).outcome, "queued")
        queued = send.read_queue(send.queue_for("recipient"))
        self.assertEqual([entry["text"] for entry in queued], ["Newer body"])
        self.assertGreater(queued[0].get("send_order", 0), first.get("send_order", 0))
        self.assertEqual(send.pending("session:recipient").count("Newer body"), 1)

    def test_queue_order_recovers_from_queued_entries_without_a_readable_counter(self) -> None:
        message = send.Message("session:recipient", "Sender", "", "Queued body", "notice")
        send.enqueue(message, "unavailable", send.now(), order=send.QueueOrder(90))
        counter = self.root / "queue-order"
        for content in (None, b"invalid", b"\xff", b"-1"):
            with self.subTest(content=content):
                counter.unlink(missing_ok=True)
                if content is not None:
                    _ = counter.write_bytes(content)
                self.assertEqual(send.new_queue_order().value, 91)
                self.assertEqual(send.new_queue_order().value, 92)
                self.assertEqual(counter.read_text(), "92\n")

    def test_queue_order_recovers_past_an_unrelated_queue_with_invalid_utf8(self) -> None:
        message = send.Message("session:recipient", "Sender", "", "Queued body", "notice")
        send.enqueue(message, "unavailable", send.now(), order=send.QueueOrder(7))
        damaged = send.queue_path("session-unrelated")
        _ = damaged.write_bytes(b"\xff")
        self.assertEqual(send.new_queue_order().value, 8)
        self.assertEqual((self.root / "queue-order").read_text(), "8\n")
        self.assertEqual(damaged.read_bytes(), b"\xff")

    def test_pending_prefers_an_ordered_copy_over_a_legacy_copy_in_both_file_orders(self) -> None:
        self.session("recipient", "Recipient")
        stable = send.StableRecipient("staff:recipient")
        message = send.Message("session:recipient", "Sender", "", "Ordered body", "notice")
        path = send.queue_path("session-recipient")
        name_path = send.queue_path("Recipient")
        for ordered_first in (True, False):
            with self.subTest(ordered_first=ordered_first):
                send.enqueue(message, "unavailable", send.now(), recipient=stable, order=send.QueueOrder(10))
                ordered = send.read_queue(path)[0]
                legacy = dict(ordered)
                del legacy["send_order"]
                legacy["text"] = "Legacy body"
                first, second = (ordered, legacy) if ordered_first else (legacy, ordered)
                write_text_atomic(path, json.dumps(first) + "\n")
                write_text_atomic(name_path, json.dumps(second) + "\n")
                delivered = send.pending("session:recipient")
                self.assertEqual(delivered.count("Ordered body"), 1)
                self.assertNotIn("Legacy body", delivered)
                self.assertEqual(send.pending("session:recipient"), "")

    def test_queue_order_resolves_tied_timestamps_and_interrupted_replacement(self) -> None:
        self.session("recipient", "Recipient")
        stable = send.StableRecipient("staff:recipient")
        started = send.now()
        older = send.new_queue_order()
        newer = send.new_queue_order()
        old_message = send.Message("session:previous", "Sender", "", "Older body", "notice")
        new_message = replace(old_message, to="session:recipient", text="Newer body")
        send.enqueue(old_message, "unavailable", started, recipient=stable, order=older)
        with mock.patch.object(send, "_rewrite_queue", side_effect=OSError("Interrupted removal")):
            with self.assertRaisesRegex(OSError, "Interrupted removal"):
                send.enqueue(new_message, "unavailable", started, recipient=stable, order=newer)
        before = {path: path.read_bytes() for path in (self.root / "queue").glob("*.jsonl")}
        send.enqueue(old_message, "unavailable", started, recipient=stable, order=older)
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        delivered = send.pending("session:recipient")
        self.assertEqual(delivered.count("Newer body"), 1)
        self.assertNotIn("Older body", delivered)
        self.assertEqual(send.pending("session:recipient"), "")
        send.enqueue(new_message, "unavailable", started, recipient=stable, order=newer)
        self.assertEqual(send.remove_queued_key(old_message.to, "notice", recipient=stable, order=older), 0)
        self.assertEqual(send.queue_path("session-recipient").read_bytes(), before[send.queue_path("session-recipient")])

    def test_pending_keeps_each_question_opening_with_the_same_mailbox_key(self) -> None:
        self.session("recipient", "Recipient")
        path = send.queue_path("session-recipient")
        path.parent.mkdir(exist_ok=True)
        reference = push_reference.QuestionReference(kind="question", path=str(self.root / "question"), since="old")
        common = {"time": send.now().isoformat(), "from": "hana", "to": "session:recipient",
                  "stable_recipient": "session:recipient", "key": "choice", "summary": "", "reason": "fixture"}
        rows = [
            {**common, "text": "Stale old copy", "reference": reference, "send_order": 1},
            {**common, "text": "Latest old copy", "reference": reference, "send_order": 2},
            {**common, "text": "New opening", "reference": {**reference, "since": "new"}, "send_order": 3},
            {**common, "text": "Unbound copy", "send_order": 4},
        ]
        _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        delivered = send.pending("session:recipient")
        self.assertIn("Unbound copy", delivered)
        self.assertIn("Latest old copy", delivered)
        self.assertIn("New opening", delivered)
        self.assertNotIn("Stale old copy", delivered)
        self.assertEqual(send.pending("session:recipient"), "")

    def test_pending_returns_the_newest_copy_after_interrupted_queue_replacement(self) -> None:
        self.session("before", "resources")
        member = staff.StaffRow(staff.StaffId("fixed"), "unit", "resources", staff.StaffRoot(),
                               current_session=staff.StaffId("before"), unit_type=staff.UnitDetails("direct"))
        self.staff_rows = {"fixed": member}
        started = send.now()
        stable = send.StableRecipient("staff:fixed")
        send.enqueue(send.Message("session:before", "Sender", "", "Older body", "notice"),
                     "unavailable", started, recipient=stable, kept_after_busy=True)
        self.session("after", "resources")
        self.staff_rows = {"fixed": replace(member, current_session=staff.StaffId("after"))}
        (self.root / "sessions/before.json").unlink()
        (self.root / "before.sock").unlink()
        with mock.patch.object(send, "_rewrite_queue", side_effect=OSError("Interrupted removal")):
            with self.assertRaisesRegex(OSError, "Interrupted removal"):
                send.enqueue(send.Message("session:after", "Sender", "", "Newer body", "notice"),
                             "unavailable", started + timedelta(minutes=31), recipient=stable, kept_after_busy=True)
        self.assertEqual([entry["text"] for entry in send.read_queue(send.queue_path("session-before"))], ["Older body"])
        self.assertEqual([entry["text"] for entry in send.read_queue(send.queue_path("session-after"))], ["Newer body"])
        delivered = send.pending("session:after")
        self.assertEqual(delivered.count("Queued message "), 1)
        self.assertIn("Newer body", delivered)
        self.assertNotIn("Older body", delivered)
        self.assertEqual(send.pending("session:after"), "")
        self.assertEqual(send.read_queue(send.queue_path("session-before")), [])
        self.assertCountEqual([(row["text"], row["kept_event"]) for row in self.log()],
                              [("Older body", "removed"), ("Newer body", "delivered")])

    def test_pending_keeps_every_queue_when_the_staff_queue_has_invalid_utf8(self) -> None:
        self.session("recipient", "Recipient")
        send.enqueue(send.Message("session:recipient", "Sender", "", "Kept body", "notice"),
                     "unavailable", send.now())
        session_queue = send.queue_path("session-recipient")
        name_queue = send.queue_path(send.staff_queue_key(staff.StaffId("recipient")))
        _ = name_queue.write_bytes(b"\xff")
        before = {path: path.read_bytes() for path in (session_queue, name_queue)}
        with self.assertRaises(UnicodeDecodeError):
            _ = send.pending("session:recipient")
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        self.assertEqual([entry["text"] for entry in send.read_queue(session_queue)], ["Kept body"])

    def test_queue_cleanup_preserves_other_owners_and_legacy_entries_in_other_files(self) -> None:
        self.session("recipient", "Recipient")
        started = send.now()
        target = "session:recipient"
        stable = send.StableRecipient("staff:recipient")
        send.enqueue(send.Message(target, "Sender", "", "Other body", "notice"),
                     "unavailable", started, recipient=send.StableRecipient("staff:other"))
        for address in (target, "session:previous"):
            send.enqueue(send.Message(address, "Sender", "", "Legacy body", "notice"), "unavailable", started)
        previous = send.queue_path("session-previous")
        before = send.read_queue(previous)
        send.enqueue(send.Message(target, "Sender", "", "Current body", "notice"),
                     "unavailable", started, recipient=stable)
        self.assertEqual(send.read_queue(previous), before)
        self.assertEqual([entry["text"] for entry in send.read_queue(send.queue_path("session-recipient"))],
                         ["Other body", "Legacy body", "Current body"])
        self.assertEqual(send.remove_queued_key(target, "notice", recipient=stable), 1)
        self.assertEqual(send.read_queue(previous), before)
        self.assertEqual([entry["text"] for entry in send.read_queue(send.queue_path("session-recipient"))],
                         ["Other body", "Legacy body"])

    def test_staff_retry_sends_only_after_the_new_session_collects_the_queue(self) -> None:
        self.session("before", "resources")
        member = staff.StaffRow(staff.StaffId("fixed"), "unit", "resources", staff.StaffRoot(),
                               current_session=staff.StaffId("before"), unit_type=staff.UnitDetails("direct"))
        self.staff_rows = {"fixed": member}
        started = send.now()
        options = local_options(["--to", "fixed", "--key", "notice", "--repeat-minutes", "30", "--text", "Queued notice"])
        self.outcome = send.Result("queued", "relay unavailable")
        with mock.patch.object(send, "now", return_value=started):
            self.assertEqual(send.send(options).outcome, "queued")
        self.session("after", "resources")
        self.staff_rows = {"fixed": replace(member, current_session=staff.StaffId("after"))}
        (self.root / "sessions/before.json").unlink()
        (self.root / "before.sock").unlink()
        self.outcome = send.Result("sent", "delivered")
        with mock.patch.object(send, "now", return_value=started + timedelta(minutes=31)):
            self.assertEqual(send.send(options), send.QueuedHandoff("skipped", "one copy waits"))
            self.assertEqual(send.pending("session:after").count("Queued notice"), 1)
            self.assertEqual(send.send(options).outcome, "sent")
        self.assertEqual(self.relayed[-1].to, f"uds:{self.root / 'after.sock'}")
        self.assertEqual(send.pending("session:after"), "")
        self.assertEqual(send.pending("session:before"), "")
        self.assertEqual(len(self.relayed), 2)

    def test_flood_guard_counts_a_staff_recipient_across_session_restarts(self) -> None:
        _ = write_config_fixture(self.root / "config/send_repeat_guard.conf", "repeat_count=3\n")
        outcomes: list[str] = []
        for identity in ("first", "second", "third"):
            self.session(identity, "resources")
            self.staff_rows = {"fixed": staff.StaffRow(staff.StaffId("fixed"), "unit", "resources", staff.StaffRoot(),
                                                      current_session=staff.StaffId(identity), unit_type=staff.UnitDetails("direct"))}
            outcomes.append(send.send(local_options(["--to", "fixed", "--from", "sender", "--text", "Notice"])).outcome)
        self.assertEqual(outcomes, ["sent", "sent", "held"])
        self.assertEqual(len(self.relayed), 2)
        self.assertEqual([row["to"] for row in self.log()], ["session:first", "session:second", "session:third"])

    def test_key_claim_blocks_only_the_active_recipient_until_expiry(self) -> None:
        started = send.now()
        message = send.Message("session:one", "Sender", "", "Notice", "claim-test")
        recipient = send.StableRecipient(message.to)
        self.assertIsInstance(send.claim(message, recipient, None, started, delivery_limit=30), send.ClaimGranted)
        retry = started + timedelta(seconds=1)
        for repeat in (None, timedelta(0)):
            result = send.claim(message, recipient, repeat, retry, delivery_limit=30)
            assert isinstance(result, send.RepeatPending)
            self.assertIn("not yet accepted", result.reason)
        other = send.StableRecipient("session:two")
        self.assertIsInstance(send.claim(message, other, None, retry, delivery_limit=30), send.ClaimGranted)
        retry = started + timedelta(seconds=30)
        self.assertIsInstance(send.claim(message, recipient, None, retry, delivery_limit=30), send.ClaimGranted)

    def test_a_failed_keyed_session_send_retries_but_a_delivered_send_keeps_its_window(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        self.session("recipient", "Recipient")
        options = local_options(["--to", "Recipient", "--from", "Sender", "--key", "result",
                                 "--repeat-minutes", "30", "--text", "The unit is back."])
        started = send.now()
        self.outcome = send.Result("failed", "transport refused the message")
        with mock.patch.object(send, "now", return_value=started):
            self.assertEqual(send.send(options).outcome, "kept")
        self.outcome = send.Result("sent", "delivered")
        with mock.patch.object(send, "now", return_value=started + timedelta(seconds=1)):
            self.assertEqual(send.send(options).outcome, "sent")
        with mock.patch.object(send, "now", return_value=started + timedelta(seconds=2)):
            self.assertEqual(send.send(options).outcome, "skipped")
        self.assertEqual(send.deliver_kept(staff.StaffId("recipient")), 0)
        self.assertFalse(send.read_queue(send.queue_path("staff:recipient")))
        self.assertEqual([message.text for message in self.relayed], [options.text, options.text])
        self.assertEqual([entry["outcome"] for entry in self.log() if "kept_event" not in entry], ["kept", "sent", "skipped"])
        self.assertEqual(self.claims("result"), {"staff:recipient": (started + timedelta(seconds=1)).isoformat()})

    def test_a_queued_keyed_session_send_keeps_one_copy_and_its_window(self) -> None:
        self.session("recipient", "Recipient")
        options = local_options(["--to", "session:recipient", "--from", "Sender", "--key", "result",
                                 "--repeat-minutes", "30", "--text", "The unit is back."])
        started = send.now()
        self.outcome = send.Result("queued", "relay unavailable")
        with mock.patch.object(send, "now", return_value=started):
            self.assertEqual(send.send(options).outcome, "queued")
        self.outcome = send.Result("sent", "delivered")
        with mock.patch.object(send, "now", return_value=started + timedelta(seconds=1)):
            self.assertEqual(send.send(options).outcome, "skipped")
        self.assertEqual(len(self.relayed), 1)
        self.assertEqual(send.pending("session:recipient").count("The unit is back."), 1)
        self.assertEqual(send.pending("session:recipient"), "")
        self.assertEqual(self.claims("result"), {"session:recipient": started.isoformat()})

    def test_new_text_replaces_a_waiting_copy_only_after_the_repeat_window(self) -> None:
        self.session("recipient", "Recipient")
        options = local_options(["--to", "session:recipient", "--from", "Sender", "--key", "result",
                                 "--repeat-minutes", "30", "--text", "First result."])
        self.outcome = send.Result("queued", "relay unavailable")
        started = send.now()
        latest = options._replace(text="Latest result.")
        with mock.patch.object(send, "now", return_value=started):
            self.assertEqual(send.send(options).outcome, "queued")
        with mock.patch.object(send, "now", return_value=started + timedelta(minutes=29)):
            self.assertEqual(send.send(latest).outcome, "skipped")
        queued, = send.read_queue(send.queue_for("session:recipient"))
        self.assertEqual(queued["text"], "First result.")
        with mock.patch.object(send, "now", return_value=started + timedelta(minutes=31)):
            self.assertEqual(send.send(latest).outcome, "queued")
            self.assertEqual(send.send(latest), send.QueuedHandoff("skipped", "one copy waits"))
        body = send.pending("session:recipient")
        self.assertNotIn("First result.", body)
        self.assertEqual(body.count("Latest result."), 1)

    def test_review_send_replays_the_saved_queue_wait(self) -> None:
        self.session("recipient", "Recipient")
        args = ["--here", "--to", "session:recipient", "--from", "images",
                "--key", "review:picture", "--recipient-key", "fixture-owner",
                "--repeat-minutes", "30", "--review-delivery", "--text", "Use a darker border."]
        self.outcome = send.Result("queued", "Relay unavailable.")
        for expected in ("queued", "skipped"):
            with redirect_stdout(io.StringIO()) as output:
                code = send.main(args)
            reply = send_result.send_outcome(code, output.getvalue())
            assert isinstance(reply, send_result.ConfirmedSendOutcome)
            self.assertEqual(reply.header.outcome, expected)
            self.assertIs(send_result.handoff_wait(reply.header), send_result.HandoffWait.QUEUED)
        self.assertEqual(len(self.relayed), 1)
        self.assertIn("Use a darker border.", send.pending("session:recipient"))
        with redirect_stdout(io.StringIO()) as output:
            code = send.main(args)
        reply = send_result.send_outcome(code, output.getvalue())
        assert isinstance(reply, send_result.ConfirmedSendOutcome)
        self.assertEqual(reply.header.outcome, "skipped")
        self.assertIsNone(send_result.handoff_wait(reply.header))
        self.assertEqual(len(self.relayed), 1)

    def test_managed_review_retry_reads_the_peer_handoff_after_a_lost_reply(self) -> None:
        _ = write_config_fixture(self.root / "config/staff.conf", "# range: 1..\ndelivery_receipt_days=7\n")
        _ = write_config_fixture(self.root / "config/machines.conf",
                                 "aliases=natedev mac\nnatedev.platform=linux\nmac.platform=darwin\n")
        staff_path = self.root / "staff.json"
        peer_state = self.root / "peer"
        peer_state.mkdir()
        name = "i1716-8874be62-1-producer"
        native = staff.native_id(fixture_runtime_id(name))
        identity = staff.StaffId(fixture_runtime_id(f"{name}-staff"))
        self.session(native, name)
        row = staff.StaffRow(identity, "test_producer", name, staff.StaffRoot(), current_session=native)
        write_text_atomic(staff_path, json.dumps({"schema": 2, "rows": [row.to_json()]}))
        key = "review:peer-picture"
        args = ["--to", f"staff:{identity}", "--from", "images", "--text", "Keep the border.",
                "--key", key, "--delivery-id", key, "--recipient-key", identity, "--review-delivery",
                "--repeat-minutes", "52560000"]
        requests: list[str] = []
        original_run = send.run

        def ssh(command: list[str], stdin: str, timeout: float, env: dict[str, str] | None = None,
                cwd: Path | None = None) -> tuple[int | None, str, str]:
            if command[0] != "ssh":
                return original_run(command, stdin, timeout, env, cwd)
            forwarded = shlex.split(command[-1])[2:]
            requests.append(forwarded[0])
            output, errors = io.StringIO(), io.StringIO()
            with (mock.patch.object(send, "machine", return_value="mac"),
                  mock.patch.object(send, "STATE", peer_state), mock.patch.object(sys, "stdin", io.StringIO(stdin)),
                  mock.patch.dict(os.environ, {"SSH_CONNECTION": "192.0.2.1 12345 192.0.2.2 22"}),
                  redirect_stdout(output), redirect_stderr(errors)):
                code = send.main(forwarded)
            if forwarded[0] != "review-handoff":
                outcome = send_result.send_outcome(code, output.getvalue())
                assert isinstance(outcome, send_result.ConfirmedSendOutcome), errors.getvalue()
                self.assertEqual(outcome.header.outcome, "kept", outcome.header.detail)
                return None, "", "The fixture lost the reply."
            return code, output.getvalue(), errors.getvalue()

        with (isolated_staff_file(staff_path, {"NOTIFIER_SESSIONS_DIR": str(self.root / "sessions")}),
              mock.patch.object(staff, "snapshot", staff.mirror_authority_snapshot),
              mock.patch.object(staff, "authority_snapshot", staff.mirror_authority_snapshot),
              mock.patch.object(send, "machine", return_value="natedev"),
              mock.patch.object(send, "run", side_effect=ssh)):
            _ = staff.publish_owner(row, native, "claude", "mac", started_at=datetime.now(timezone.utc))
            self.assertEqual(send.send(send.parse(args)).outcome, "failed")
            self.assertTrue(staff.delivery_recorded(identity, key))
            self.assertNotIn(key, send.read_key_states())
            with redirect_stdout(io.StringIO()) as output:
                code = send.main(args)
            with mock.patch.object(send, "run", return_value=(None, "", "The peer did not answer.")):
                no_peer = send.send(send.parse(args))
            local_only = send.send(send.parse([*args, "--here"]))
            self.assertEqual(requests, ["--no-accounting", "review-handoff"])
            # The peer moves the saved batch to a pause before it delivers the words.
            pause = staff.Paused(send.now().isoformat(), "operator", "maintenance")
            resume = pause.resume_key(identity)
            hold = review_hold.DirectorPauseHold(identity, resume, review_hold.PausedDirector())
            with mock.patch.object(send, "STATE", peer_state):
                message = send.Message(identity, "images", "", "Keep the border.", key, sent_header="")
                saved = review_hold.ReviewMessage("images", send.now().timestamp(), message.text, "", key=key)
                hold.keep((review_hold.PauseHeldMessage.incoming(saved),), saved.sent)
                send.record_acceptance(message, send.now(), wait=send_result.HandoffWait.RESUME, resume_key=resume)
            paused = send.send(send.parse(args))
            self.assertEqual(paused.outcome, "skipped")
            self.assertIs(send.result_wait(paused), send_result.HandoffWait.RESUME)
            pending = replace(row, resume_pending=staff.ResumePending(resume, pause))
            snapshot = staff.StaffSnapshot((pending,))
            with (mock.patch.object(self, "relayed", []), mock.patch.object(send, "STATE", peer_state),
                  mock.patch.object(send, "machine", return_value="mac"),
                  mock.patch.object(staff, "snapshot", return_value=snapshot),
                  mock.patch.object(staff, "authority_snapshot", return_value=snapshot)):
                continuation = local_options(["--to", f"session:{native}", "--from", "shutdown",
                                              "--summary", "agents lifecycle", "--key", resume,
                                              "--once-per-key", "--text", "Continue where you stopped."])
                result = send.send(continuation)
                self.assertEqual(result.outcome, "sent", result.detail)
                self.assertEqual(self.continuation_file().read_text().count("Keep the border."), 1)
                self.assertNotIn("handoffs", send.read_key_states()[key])
                self.assertEqual(len(self.relayed), 1)
            delivered = send.send(send.parse(args))
            self.assertEqual(delivered.outcome, "skipped")
            self.assertIsNone(send.result_wait(delivered))
        reply = send_result.send_outcome(code, output.getvalue())
        assert isinstance(reply, send_result.ConfirmedSendOutcome)
        self.assertEqual(reply.header.outcome, "skipped")
        self.assertIs(send_result.handoff_wait(reply.header), send_result.HandoffWait.BATCH)
        self.assertEqual(no_peer.outcome, "skipped")
        self.assertEqual(local_only.outcome, "skipped")
        self.assertEqual(no_peer.detail, send_result.HANDOFF_UNREAD)
        self.assertEqual(local_only.detail, send_result.HANDOFF_UNREAD)
        self.assertIsNone(send.result_wait(no_peer))
        self.assertIsNone(send.result_wait(local_only))
        self.assertEqual(requests[2:], ["review-handoff", "review-handoff"])
        self.assertEqual(self.relayed, [])

    def test_staff_successor_can_retry_after_a_definite_failure(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        self.session("bogus", "bogus")
        started = send.now()
        options = local_options(["--to", "bogus", "--from", "Sender", "--key", "result",
                                 "--repeat-minutes", "30", "--text", "The unit is back."])
        def overlap(message: send.Message, timeout: float) -> send.Result:
            del message, timeout
            member = self.staff_rows["bogus"]
            self.session("later-run", "later run")
            _ = self.staff_rows.pop("later-run", None)
            self.staff_rows["bogus"] = replace(member, current_session=staff.StaffId("later-run"))
            with (mock.patch.object(send, "now", return_value=started + timedelta(minutes=31)),
                  mock.patch.object(send, "relay") as successor):
                self.assertEqual(send.send(options).outcome, "pending")
                successor.assert_not_called()
            return send.Result("failed", "earlier delivery failed")
        with mock.patch.object(send, "now", return_value=started), mock.patch.object(send, "relay", overlap):
            self.assertEqual(send.send(options).outcome, "kept")
        with mock.patch.object(send, "now", return_value=started + timedelta(minutes=31)):
            self.assertEqual(send.send(options).outcome, "sent")
        with mock.patch.object(send, "now", return_value=started + timedelta(minutes=32)):
            self.assertEqual(send.send(options).outcome, "skipped")
        self.assertEqual([entry.get("kept_event", entry["outcome"]) for entry in self.log()],
                         ["pending", "kept", "removed", "sent", "skipped"])
        self.assertFalse(send.read_queue(send.queue_path("staff:bogus")))
        self.assertEqual([message.text for message in self.relayed], [options.text])
        self.assertEqual(self.claims("result"), {"staff:bogus": (started + timedelta(minutes=31)).isoformat()})

    def test_github_cold_keys_share_one_claim_until_warm_even_after_phone_expiry(self) -> None:
        def options(sender: str, machine: str = "natedev") -> send.Options:
            return send.parse(["--here", "--to", "user", "--text-id", "github.keys_cold",
                               "--value", f"sender={sender}", "--value", f"machine={machine}"])
        first = send.now()
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as channel:
            self.assertEqual(send.send(options("hana")).outcome, "sent")
            self.assertEqual(send.send(options("builds")).outcome, "skipped")
            self.assertEqual(channel.call_count, 1)
            with mock.patch.object(send, "now", return_value=first + send.emergency_lifetime() * 2):
                with mock.patch.object(send, "check_exit", return_value=1):
                    self.assertEqual(send.clear_check()[0], 0)
                self.assertEqual(send.send(options("third")).outcome, "skipped")
                with mock.patch.object(send, "check_exit", return_value=0):
                    self.assertEqual(send.clear_check()[0], 0)
                self.assertEqual(send.send(options("builds")).outcome, "sent")
            self.assertEqual(send.send(options("hana", "mac")).outcome, "sent")

    def test_cold_key_claim_survives_sender_death_with_a_warm_check(self) -> None:
        options = send.parse(["--here", "--to", "user", "--text-id", "github.keys_cold",
                              "--value", "sender=hana", "--value", "machine=natedev"])
        with mock.patch.object(send, "run", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                _ = send.send(options)
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as channel:
            self.assertEqual(send.send(options).outcome, "pending")
            channel.assert_not_called()
            with mock.patch.object(send, "check_exit", return_value=0):
                self.assertEqual(send.clear_check()[0], 0)
            self.assertEqual(send.send(options).outcome, "sent")

    def test_forwarded_cold_key_push_leaves_the_warm_check_on_its_origin_machine(self) -> None:
        options = send.parse(["--here", "--to", "user", "--self-clearing", "--text-id", "github.keys_cold",
                              "--value", "sender=hana", "--value", "machine=mac"])
        self.assertEqual(options.key, "github.keys_cold:mac")
        self.assertEqual(options.clears_when, "")

    def test_failed_github_cold_key_push_releases_the_shared_claim(self) -> None:
        options = send.parse(["--here", "--to", "user", "--text-id", "github.keys_cold",
                              "--value", "sender=hana", "--value", "machine=natedev"])
        with mock.patch.object(send, "run", return_value=(1, "", "offline")):
            self.assertEqual(send.send(options).outcome, "failed")
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")):
            self.assertEqual(send.send(options).outcome, "sent")

    def test_a_repeat_of_an_emergency_push_is_skipped_while_the_first_is_live(self) -> None:
        sent = datetime(2026, 10, 27, 15, 26, 37, tzinfo=timezone.utc)
        zone = user_zone()
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as channel:
            self.assertEqual(self.emergency_at(sent, "--key", "github-cold").outcome, "sent")
            with mock.patch.object(send, "now", return_value=sent + timedelta(seconds=23)), \
                 redirect_stdout(io.StringIO()) as output:
                code = registered_main(self.emergency("--key", "github-cold"))
        self.assertEqual(code, 0)
        self.assertEqual(channel.call_count, 1)
        self.assertEqual(output.getvalue(), (
            f"SKIPPED: an emergency push with key github-cold went to the user at {sent.astimezone(zone):%H:%M:%S %Z}"
            + f" and is still live until {(sent + timedelta(hours=3)).astimezone(zone):%H:%M:%S %Z}; to send a new one,"
            + " retire it first: send.py retire --to user --from hana --key github-cold\n"))

    def test_unbound_emergency_senders_share_the_keys_repeat_window(self) -> None:
        key = "shared-fixture"
        alpha = send.parse(self.emergency("--key", key))._replace(sender="alpha")
        beta = alpha._replace(sender="beta")
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as channel:
            self.assertEqual(send.send(alpha).outcome, "sent")
            self.assertEqual(send.send(beta).outcome, "skipped")
        channel.assert_called_once()

        with (mock.patch.object(send, "run", return_value=(0, "pushover: cancelled 1\n", "")),
              mock.patch.object(silence, "drop", return_value=0), redirect_stdout(io.StringIO())):
            self.assertEqual(send.main(["retire", "--to", "user", "--from", "alpha", "--key", key]), 0)

        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as channel:
            self.assertEqual(send.send(beta).outcome, "sent")
        channel.assert_called_once()

    def test_replaced_emergency_retries_until_delivered_then_keeps_its_live_window(self) -> None:
        started = send.now()
        key = "replaced-emergency"
        with mock.patch.object(send, "run", side_effect=[
                (5, "pushover: replaced: a newer version replaced this push\n", ""),
                (0, "pushover: sent\n", "")]) as delivery:
            replaced = self.emergency_at(started, "--key", key)
            retried = self.emergency_at(started + timedelta(seconds=1), "--key", key)
            repeated = self.emergency_at(started + timedelta(seconds=2), "--key", key)
        self.assertEqual(replaced.outcome, "replaced", replaced.detail)
        self.assertEqual(retried.outcome, "sent", retried.detail)
        self.assertEqual(repeated.outcome, "skipped", repeated.detail)
        self.assertIn("still live until", repeated.detail)
        self.assertEqual(delivery.call_count, 2)

    def test_emergency_rerun_after_claim_before_delivery_never_reports_a_live_push(self) -> None:
        started = send.now()
        options = send.parse(self.emergency("--key", "stopped-emergency"))
        with stop_once(send, "user", when="before"), self.assertRaises(InjectedStop):
            _ = send.send(options)
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as delivery:
            result = self.emergency_at(started + timedelta(seconds=1), "--key", "stopped-emergency")
        self.assertNotIn("still live until", result.detail)
        self.assertIn(result.outcome, ("sent", "pending"))
        if result.outcome == "pending":
            self.assertIn("not yet accepted", result.detail)
        else:
            delivery.assert_called_once()

    def test_emergency_rerun_after_the_owner_stops_reclaims_the_unaccepted_push(self) -> None:
        started = send.now()
        options = send.parse(self.emergency("--key", "dead-emergency-owner"))
        stop_in_child(lambda: send.send(options), send, "user", when="before")
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as delivery:
            result = self.emergency_at(started + timedelta(seconds=1), "--key", "dead-emergency-owner")
        self.assertEqual(result.outcome, "sent", result.detail)
        delivery.assert_called_once()

    def test_emergency_rerun_past_the_budget_keeps_live_and_unknown_owners(self) -> None:
        for state in ("live", "unknown"):
            with self.subTest(state=state):
                key = "emergency-owner-" + state
                started = send.now()
                options = send.parse(self.emergency("--key", key))
                with stop_once(send, "user", when="before"), self.assertRaises(InjectedStop):
                    _ = send.send(options)
                observed = process_start.process_start(os.getpid()) if state == "live" else process_start.Unreadable("fixture")
                with (mock.patch.object(send, "OWN_PROCESS_START", dict[int, process_start.Started]()),
                      mock.patch.object(process_start, "process_start", return_value=observed),
                      mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as delivery):
                    result = self.emergency_at(started + timedelta(days=1), "--key", key)
                self.assertEqual(result.outcome, "pending", result.detail)
                self.assertIn("not yet accepted", result.detail)
                delivery.assert_not_called()

    def test_emergency_rerun_after_acceptance_repairs_its_clearing_record_without_another_push(self) -> None:
        started = send.now()
        key = "accepted-emergency-clearing"
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as delivery:
            with stop_once(send, "write_emergencies", when="before"), self.assertRaises(InjectedStop):
                _ = self.emergency_at(started, "--key", key)
            retried = self.emergency_at(started + timedelta(seconds=1), "--key", key)
        self.assertEqual(retried.outcome, "skipped", retried.detail)
        delivery.assert_called_once()
        records = [record for record in send.read_emergencies() if record["key"] == key]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["check"], "true")

    def test_pending_rerun_after_output_failure_keeps_the_accepted_text(self) -> None:
        self.outcome = send.Result("queued", "recipient unavailable")
        self.assertEqual(self.send("--text", "Keep this accepted message.").outcome, "queued")
        with stop_once(builtins, "print", when="before",
                       matches=lambda value: "Queued message" in str(value)), self.assertRaises(InjectedStop):
            _ = send.main(["pending", "bogus"])
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(send.main(["pending", "bogus"]), 0)
        self.assertIn("Keep this accepted message.", output.getvalue())
        self.assertEqual(send.pending("bogus"), "")

    def test_template_notice_rerun_after_stamp_before_spawn_launches_the_notice(self) -> None:
        record: dict[str, object] = {"text_id": "quota", "body": "The work stopped."}
        stop_in_child(lambda: send.template_fix_notice(record), subprocess, "Popen", when="before")
        with mock.patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=4321)) as launch:
            send.template_fix_notice(record)
        launch.assert_called_once()
        command = cast(list[str], launch.call_args.args[0])
        self.assertEqual(command[2:4], ["template-fix-deliver", "quota"])

    def test_an_emergency_push_with_no_key_takes_one_from_its_sender_and_title(self) -> None:
        sent = send.now()
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as channel:
            self.assertEqual(self.emergency_at(sent).outcome, "sent")
            self.assertEqual(self.emergency_at(sent + timedelta(seconds=23)).outcome, "skipped")
        self.assertEqual(channel.call_count, 1)
        key = send.user_emergency_key("hana", "GitHub credentials are cold")
        self.assertRegex(key, r"^user-emergency:hana:[0-9a-f]{12}$")
        self.assertEqual([entry["key"] for entry in self.log()], [key, key])
        command = cast(list[str], channel.call_args.args[0])
        self.assertEqual(command[command.index("--key") + 1], key)

    def test_after_a_retire_or_the_push_lifetime_an_emergency_push_with_the_key_goes_out(self) -> None:
        sent = send.now()
        with (mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as channel,
              mock.patch.object(silence, "drop", return_value=0), redirect_stdout(io.StringIO())):
            self.assertEqual(self.emergency_at(sent, "--key", "github-cold").outcome, "sent")
            self.assertEqual(send.main(["retire", "--to", "user", "--from", "hana", "--key", "github-cold"]), 0)
            self.assertEqual(self.emergency_at(sent + timedelta(seconds=30), "--key", "github-cold").outcome, "sent")
            lifetime = send.emergency_lifetime()
            self.assertEqual(self.emergency_at(sent + lifetime, "--key", "github-cold").outcome, "skipped")
            self.assertEqual(self.emergency_at(sent + timedelta(seconds=30) + lifetime, "--key", "github-cold").outcome,
                             "sent")
        # Two pushes, the retire's cancel, and the push after the lifetime.
        self.assertEqual(channel.call_count, 4)

    def test_an_emergency_push_that_did_not_go_out_does_not_skip_its_resend(self) -> None:
        sent = send.now()
        with mock.patch.object(send, "run", return_value=(1, "", "pushover: could not reach Pushover\n")):
            self.assertEqual(self.emergency_at(sent, "--key", "github-cold").outcome, "failed")
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")):
            self.assertEqual(self.emergency_at(sent + timedelta(seconds=23), "--key", "github-cold").outcome, "sent")

    def test_an_explicit_repeat_window_wins_over_the_emergency_lifetime(self) -> None:
        sent = send.now()
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as delivery:
            self.assertEqual(self.emergency_at(sent, "--key", "k", "--repeat-minutes", "1").outcome, "sent")
            inside = self.emergency_at(sent + timedelta(seconds=30), "--key", "k", "--repeat-minutes", "1")
            self.assertEqual(self.emergency_at(sent + timedelta(minutes=2), "--key", "k", "--repeat-minutes", "1").outcome,
                             "sent")
        self.assertEqual(delivery.call_count, 2)
        self.assertEqual(inside, send.Result("skipped", f"key 'k' last sent to user at {sent.isoformat()}, inside its 1-minute window"))

    def test_a_note_to_the_user_with_one_key_has_no_window_without_repeat_minutes(self) -> None:
        note = ["--here", "--to", "user", "--from", "hana", "--summary", "Build done", "--key", "build", "--no-action",
                "--text", "The build passed."]
        for extra in ([], ["--through-silence"], ["--user-asked"]):
            with self.subTest(extra=extra), mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as channel:
                options = send.parse(registered_arguments([*note, *extra]))
                self.assertEqual([send.send(options).outcome for _ in range(2)], ["sent", "sent"])
            self.assertEqual(channel.call_count, 2)
            command = cast(list[str], channel.call_args.args[0])
            self.assertEqual("--through-silence" in command, "--through-silence" in extra)
            self.assertEqual("--user-asked" in command, "--user-asked" in extra)
            self.assertEqual(command[command.index("--priority") + 1], "0")
            self.assertNotIn("--repeat-minutes", command)

    def test_reopen_lets_a_user_push_send_again_inside_its_repeat_window(self) -> None:
        options = local_options(["--to", "user", "--from", "hana", "--summary", "Build done", "--no-action",
                                 "--text", "The build passed.", "--key", "build", "--repeat-minutes", "30"])
        at = send.now()
        with (mock.patch.object(send, "now", return_value=at),
              mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as channel):
            self.assertEqual(send.send(options).outcome, "sent")
            self.assertEqual(send.send(options).outcome, "skipped")
            _ = send.reopen("build")
            self.assertEqual(send.send(options).outcome, "sent")
        self.assertEqual(channel.call_count, 2)

    def test_a_remote_emergency_push_holds_its_window_on_this_host_only(self) -> None:
        with mock.patch.object(send, "run", return_value=(0, "SENT: to the user\n", "")) as run:
            self.assertEqual(send.send(send.parse(registered_arguments(self.emergency()[1:] + ["--machine", "mac"]))).outcome, "sent")
        forwarded = shlex.split(cast(list[str], run.call_args.args[0])[-1])
        self.assertEqual(forwarded[forwarded.index("--repeat-minutes") + 1], "0")
        self.assertEqual(forwarded[forwarded.index("--key") + 1], send.user_emergency_key("hana", "GitHub credentials are cold"))
        # This host keeps the --clears-when record; the far side is told the push clears.
        self.assertIn("--self-clearing", forwarded)
        self.assertNotIn("--clears-when", forwarded)
        self.assertEqual([record["machine"] for record in self.emergencies()], ["mac"])

    def test_an_emergency_push_with_no_clear_step_is_refused(self) -> None:
        bare = [argument for argument in self.emergency("--key", "github-cold") if argument not in ("--clears-when", "true")]
        with (mock.patch.object(send, "run") as channel, redirect_stdout(io.StringIO()) as output):
            self.assertEqual(registered_main(bare), 2)
            self.assertEqual(registered_main([*bare[:-2], "--priority", "2", *bare[-2:]]), 2)
        channel.assert_not_called()
        self.assertEqual(output.getvalue(), f"REFUSED: {send.NO_CLEAR_STEP}\n" * 2)
        self.assertIn('--clears-when "<command that exits 0 when fixed>"', send.NO_CLEAR_STEP)
        self.assertEqual(self.emergencies(), [])
        # A refusal claims nothing: the resend with a clear step goes out at once.
        self.assertFalse(self.keyed("github-cold"))
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")):
            self.assertEqual(send.send(send.parse(registered_arguments(self.emergency("--key", "github-cold")))).outcome, "sent")

    def test_clears_when_goes_only_with_a_blocked_push_to_the_user(self) -> None:
        note = ["--to", "user", "--from", "hana", "--summary", "Build done", "--no-action", "--text", "Done."]
        for arguments in ([*note, "--clears-when", "true"], [*note, "--self-clearing"],
                          [*self.emergency(), "--self-clearing"], [*self.emergency()[:-2], "--clears-when", " ", "--text", "x"]):
            with self.subTest(arguments=arguments), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                _ = send.parse(arguments)
            self.assertEqual(raised.exception.code, 2)

    def test_a_sent_push_with_clears_when_is_recorded(self) -> None:
        sent = datetime(2026, 10, 27, 15, 26, 37, tzinfo=timezone.utc)
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")):
            self.assertEqual(self.emergency_at(sent, "--key", "github-cold").outcome, "sent")
        self.assertEqual(self.emergencies(), [send.Emergency(
            key="github-cold", sender="hana", check="true", machine=send.machine(), sent=sent.isoformat(),
            expires=(sent + send.emergency_lifetime()).isoformat())])
        # A push that does not go out is not recorded.
        with mock.patch.object(send, "run", return_value=(1, "", "pushover: could not reach Pushover\n")):
            self.assertEqual(self.emergency_at(sent, "--key", "other").outcome, "failed")
        self.assertEqual([record["key"] for record in self.emergencies()], ["github-cold"])

    def test_clear_check_retires_a_push_whose_check_passes(self) -> None:
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")):
            self.assertEqual(send.send(send.parse(registered_arguments(self.emergency("--key", "github-cold")))).outcome, "sent")
        self.assertTrue(self.keyed("github-cold"))
        with (mock.patch.object(send, "run", return_value=(0, "pushover: cancelled 1\n", "")) as channel,
              mock.patch.object(silence, "drop", return_value=0)):
            code, lines = self.clear_check()
        self.assertEqual(code, 0)
        self.assertEqual(cast(list[str], channel.call_args.args[0]),
                         [sys.executable, str(send.USER_CHANNEL), "cancel", "--exact-tag-key", "--source", "hana", "github-cold"])
        self.assertEqual(lines, ["retired: github-cold from hana: its check passed;"
                                 + " cancelled: the emergency push for github-cold stopped"])
        self.assertEqual(self.emergencies(), [])
        self.assertFalse((self.root / send.EMERGENCIES).exists())
        self.assertFalse(self.keyed("github-cold"))

    def test_saved_emergencies_and_repeat_windows_keep_question_openings_separate(self) -> None:
        key = "shared"
        options = send.parse(registered_arguments(self.emergency("--key", key)))
        reference = push_reference.QuestionReference(kind="question", path=str(self.root / "question"), since="old")
        old = options._replace(reference=reference, clears_when="false")
        new = options._replace(reference={**reference, "since": "new"}, clears_when="false")
        at = send.now()
        with (mock.patch.object(send, "now", return_value=at),
              mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", ""))):
            for request in (old, new, options):
                self.assertEqual(send.send(request).outcome, "sent")
            for request in (old, new, options):
                self.assertEqual(send.send(request).outcome, "skipped")
        self.assertEqual([record.get("question") for record in self.emergencies()],
                         [old.reference, new.reference, None])
        with (mock.patch.object(send, "run", return_value=(0, "pushover: cancelled\n", "")),
              mock.patch.object(silence, "drop", return_value=0)):
            self.assertEqual(self.clear_check(at)[0], 0)
        self.assertEqual([record.get("question") for record in self.emergencies()], [old.reference, new.reference])
        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=1)),
              mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", ""))):
            for request in (old, new):
                self.assertEqual(send.send(request).outcome, "skipped")
            self.assertEqual(send.send(options).outcome, "sent")

    def test_clear_check_keeps_a_push_whose_check_fails(self) -> None:
        self.record("false")
        with mock.patch.object(send, "run") as channel:
            self.assertEqual(self.clear_check(), (0, ["kept: github-cold from hana: its check exits 1"]))
        channel.assert_not_called()
        self.assertEqual([record["check"] for record in self.emergencies()], ["false"])

    def test_clear_check_drops_an_expired_record_without_running_its_check(self) -> None:
        sent = datetime(2026, 10, 27, 15, 26, 37, tzinfo=timezone.utc)
        marker = self.root / "ran"
        self.record(f"touch {shlex.quote(str(marker))}", sent=sent)
        expires = sent + send.emergency_lifetime()
        with mock.patch.object(send, "run") as channel:
            code, lines = self.clear_check(expires)
        self.assertEqual((code, lines), (0, [f"dropped: github-cold from hana: its push expired at"
                                             + f" {expires.astimezone(user_zone()):%H:%M:%S %Z}"]))
        channel.assert_not_called()
        self.assertFalse(marker.exists())
        self.assertEqual(self.emergencies(), [])

    def test_clear_check_stops_a_check_that_hangs_and_keeps_its_push(self) -> None:
        self.record("sleep 30")
        started = time.monotonic()
        with mock.patch.object(send, "run") as channel:
            self.assertEqual(self.clear_check(timeout=0.2),
                             (0, ["kept: github-cold from hana: its check ran past 0.2 s and was stopped"]))
        self.assertLess(time.monotonic() - started, 10)
        channel.assert_not_called()
        self.assertEqual(len(self.emergencies()), 1)

    def test_clear_check_with_no_records_does_nothing(self) -> None:
        with mock.patch.object(send, "run") as channel, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(send.main(["clear-check"]), 0)
            _ = (self.root / send.EMERGENCIES).write_text("[]\n", encoding="utf-8")
            self.assertEqual(send.main(["clear-check"]), 0)
        channel.assert_not_called()
        self.assertEqual(output.getvalue(), "")
        # The empty file goes, so the notifier tick stops calling clear-check.
        self.assertFalse((self.root / send.EMERGENCIES).exists())

    def test_clear_check_retires_a_push_posted_on_another_host_there(self) -> None:
        with mock.patch.object(send, "run", return_value=(0, "SENT: to the user\n", "")):
            self.assertEqual(send.send(send.parse(registered_arguments(self.emergency("--key", "github-cold")[1:] + ["--machine", "natedev"])))
                             .outcome, "sent")
        far = "retired 0 queued messages\ndropped 0 kept pushes\ncancelled: the emergency push for github-cold stopped\n"
        with mock.patch.object(send, "run", return_value=(0, far, "")) as channel, \
             mock.patch.object(send, "machine", return_value="macbook"):
            code, lines = self.clear_check()
        command = cast(list[str], channel.call_args.args[0])
        self.assertEqual(command[:-1], ["ssh", *peer_reach.ssh_options(), "natedev"])
        self.assertEqual(command[-1], f"{send.REMOTE} retire --to user --from hana --key github-cold --exact-tag-key")
        self.assertEqual((code, lines), (0, ["retired: github-cold from hana: its check passed; on natedev:"
                                             + " cancelled: the emergency push for github-cold stopped"]))
        self.assertEqual(self.emergencies(), [])
        self.assertFalse(self.keyed("github-cold"))

    def test_a_failed_retire_keeps_the_record_and_exits_3(self) -> None:
        self.record("true")
        with (mock.patch.object(send, "run", return_value=(1, "", "pushover: could not reach Pushover\n")),
              mock.patch.object(silence, "drop", return_value=0), redirect_stdout(io.StringIO()) as output):
            self.assertEqual(send.main(["clear-check"]), 3)
        self.assertEqual(output.getvalue(), "FAILED: github-cold from hana: its check passed, but the emergency push for"
                         + " github-cold may still repeat: pushover: could not reach Pushover\n")
        self.assertEqual(len(self.emergencies()), 1)

    def test_log_keeps_full_text_for_every_outcome(self) -> None:
        _ = self.enterContext(mock.patch.object(staff, "require_duty_holder", return_value=self.staff_rows["id-1"]))
        _ = self.enterContext(mock.patch.object(review_hold, "start_kept_delivery"))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        sent = "sent heading\nsent detail"
        skipped = "skipped heading\nskipped detail"
        queued = "queued heading\nqueued detail"
        failed = "failed heading\nfailed detail"
        self.assertEqual(self.send("--key", "k", "--repeat-minutes", "30", "--text", sent).outcome, "sent")
        self.assertEqual(self.send("--key", "k", "--repeat-minutes", "30", "--text", skipped).outcome, "skipped")
        self.outcome = send.Result("queued", "relay unavailable")
        self.assertEqual(self.send("--text", queued).outcome, "queued")
        self.outcome = send.Result("failed", "relay failed")
        self.assertEqual(self.send("--text", failed).outcome, "kept")
        for entry, text, outcome in zip(self.log(), (sent, skipped, queued, failed),
                                        ("sent", "skipped", "queued", "kept"), strict=True):
            self.assertEqual((entry["from"], entry["to"], entry["outcome"], entry["text"]),
                             ("test", "session:bogus", outcome, text))

    def test_log_keeps_the_summary_of_a_one_line_push(self) -> None:
        line = "codex2 has 2% left; codex1 next"
        send.log(send.Message("user", "quota_alert", line, "", None), send.Result("sent", "to the user"), send.now())
        entry = self.log()[-1]
        self.assertEqual((entry["to"], entry["summary"], entry["text"]), ("user", line, ""))

    def test_ack_cli_persists_acknowledgement_without_loading_session_discovery(self) -> None:
        program = r'''import importlib.abc, runpy, sys
class NoDiscovery(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "scripts.message.roster":
            raise AssertionError("ack must not start session discovery")
sys.meta_path.insert(0, NoDiscovery())
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
'''
        state = self.root / "cli-state"
        result = subprocess.run([sys.executable, "-c", program, str(Path(send.__file__)), "ack", "notice"],
                                env={**os.environ, "XDG_STATE_HOME": str(state)},
                                capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("notice", result.stdout)
        with mock.patch.object(send, "STATE", state / "message"):
            with send.key_states() as saved:
                self.assertIn("acknowledged", saved["notice"])

    def test_ack_skips_until_reopen(self) -> None:
        _ = send.acknowledge("k")
        self.assertIn("already acknowledged", send.acknowledge("k"))
        self.assertEqual(self.send("--key", "k", "--text", "hello").outcome, "skipped")
        self.assertEqual(self.relayed, [])
        _ = send.reopen("k")
        self.assertEqual(self.send("--key", "k", "--text", "hello").outcome, "sent")
        self.assertIn("nothing to reopen", send.reopen("never"))

    def test_codex_pending_uses_an_explicit_native_thread_without_a_claude_record(self) -> None:
        thread = "codex-recipient"
        self.staff_member(thread, "Agent")
        send.enqueue(send.Message(f"session:{thread}", "reviewer", "Review", "Read the review.", "review"),
                     "session unavailable", send.now(), recipient=send.StableRecipient(f"staff:{thread}"))
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": thread}), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(send.main(["pending", f"codex:{thread}"]), 0)
        self.assertIn("Read the review.", output.getvalue())
        self.assertIn("from reviewer", output.getvalue())
        self.assertEqual(send.pending(send.CodexQueueOwner(thread)), "")

    def test_codex_pending_follows_the_stable_owner_after_a_thread_change(self) -> None:
        member = staff.StaffRow(staff.StaffId("fixed"), "producer", "Agent", staff.StaffRoot(),
                               current_session=staff.StaffId("next-thread"))
        self.staff_rows = {"fixed": member}
        for thread, owner, text in (("old-thread", "fixed", "Keep this review."),
                                    ("other-thread", "other", "Another review.")):
            send.enqueue(send.Message(f"session:{thread}", "reviewer", "Review", text, "review"),
                         "session unavailable", send.now(), recipient=send.StableRecipient(f"staff:{owner}"))
        delivered = send.pending("codex:next-thread")
        self.assertIn("Keep this review.", delivered)
        self.assertNotIn("Another review.", delivered)
        self.assertEqual(send.pending("codex:next-thread"), "")
        self.assertIn("Another review.", send.queue_path("session-other-thread").read_text())

    def test_undelivered_is_queued_latest_per_key_and_pending_clears(self) -> None:
        self.outcome = send.Result("queued", "no agent named bogus")
        _ = self.send("--key", "k", "--text", "first\nbody")
        _ = self.send("--key", "k", "--text", "second")
        _ = self.send("--text", "unkeyed")
        with mock.patch("sys.stdout"):
            self.assertEqual(send.main(["--to", "bogus", "--text", "again"]), 1)
        text = send.pending("bogus")
        self.assertNotIn("first", text)
        self.assertIn("Queued message 1 of 3, from test", text)
        self.assertIn("second", text)
        self.assertIn("again", text)
        self.assertEqual(send.pending("bogus"), "")
        entry = self.log()[0]
        self.assertEqual((entry["to"], entry["key"], entry["summary"], entry["outcome"]),
                         ("session:bogus", "k", "first", "queued"))

    def test_what_did_not_arrive_is_kept_by_session_id_so_a_rename_loses_nothing(self) -> None:
        _ = self.enterContext(mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")))
        self.session("id-1", "old")
        self.outcome = send.Result("queued", "relay timed out after 40 s")
        result = send.send(local_options(["--to", "old", "--from", "test", "--text", "by name"]))
        self.assertEqual(result, send.Result("queued", "relay timed out after 40 s"))
        _ = send.send(local_options(["--to", f"uds:{self.root / 'id-1.sock'}", "--from", "test", "--text", "by socket"]))
        self.assertEqual({path.name for path in (self.root / "queue").iterdir()},
                         {"session-id-1.jsonl", send.queue_path(send.staff_queue_key(staff.StaffId("id-1"))).name})
        self.session("id-1", "new", "old")
        self.staff_member("id-1", "old")
        # A send to the staff name after the session label changes is still kept for that session.
        _ = send.send(local_options(["--to", "old", "--from", "test", "--text", "by the old name"]))
        self.assertEqual(send.pending("someone-else"), "")
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "id-1", "CODEX_THREAD_ID": "inherited-parent"}):
            text = send.pending(None)
        for sent in ("Queued message 1 of 3", "by name", "by socket", "by the old name"):
            self.assertIn(sent, text)
        self.assertEqual(send.pending("new"), "")

    def test_staff_queue_ignores_registry_names_and_leaves_old_name_files(self) -> None:
        entry = {"time": "2026-10-07T10:00:00+00:00", "from": "a", "to": "old", "key": None, "summary": "s",
                 "text": "kept before the change", "reason": "offline"}
        path = send.queue_path("old")
        path.parent.mkdir()
        _ = path.write_text(json.dumps(entry) + "\n")
        self.session("id-1", "new", "old")
        self.session("id-2", "old")
        original = path.read_bytes()
        fixed = send.queue_path(send.staff_queue_key(staff.StaffId("id-1")))
        _ = fixed.write_text(json.dumps(entry) + "\n")
        self.assertIn("kept before the change", send.pending("new"))
        self.assertEqual(send.pending("new"), "")
        self.assertEqual(send.pending("old"), "")
        self.assertEqual(path.read_bytes(), original)
        _ = fixed.write_text(json.dumps(entry) + "\n")
        (self.root / "sessions/id-2.json").unlink()
        self.assertIn("kept before the change", send.pending("new"))
        self.assertEqual(path.read_bytes(), original)

    def test_a_send_without_a_staff_row_uses_only_a_live_registry_name_without_a_named_queue(self) -> None:
        _ = self.enterContext(mock.patch.object(staff, "require_duty_holder", return_value=self.staff_rows["id-1"]))
        _ = self.enterContext(mock.patch.object(review_hold, "start_kept_delivery"))
        _ = self.enterContext(mock.patch.object(failed_lookup, "report"))
        self.session("unowned", "registry-only", "former-only")
        self.staff_rows.clear()
        entry = roster.RosterEntry("machine", "claude", "freestanding", "", "running",
            roster.Messageable("session:unowned"), "/work", roster.NoShowrunner(), roster.NoDirector(),
            roster.NotAWorker(), session=roster.ClaudeSession("unowned"),
            registry_name=roster.RegistryName("registry-only"))
        _ = self.enterContext(mock.patch.object(roster, "roster", return_value=roster.Roster([entry], [])))
        for target in ("unknown-claude", "registry-only", "former-only"):
            with self.subTest(target=target):
                before = {path: path.read_bytes() for path in (self.root / "queue").glob("*.jsonl")}
                errors = io.StringIO()
                if target == "registry-only":
                    with redirect_stderr(errors):
                        result = send.send(local_options(["--to", target, "--from", "session:test", "--text", "anyone there"]))
                    self.assertEqual(result.outcome, "sent")
                    self.assertEqual(errors.getvalue(), "")
                    self.assertEqual(self.relayed[-1].to, f"uds:{self.root / 'unowned.sock'}")
                    self.assertEqual({path: path.read_bytes() for path in (self.root / "queue").glob("*.jsonl")}, before)
                    continue
                with redirect_stderr(errors):
                    result = send.send(local_options(["--to", target, "--from", "session:test", "--text", "anyone there"]))
                self.assertEqual(result.outcome, "refused", result.detail)
                self.assertEqual(errors.getvalue(), f"send.py: no staff row or live session for {target!r}\n")
                self.assertFalse(send.queue_path(target).exists())
        self.assertEqual([message.to for message in self.relayed], [f"uds:{self.root / 'unowned.sock'}"])
        self.assertFalse(send.queue_path("unknown-claude").exists())

    def test_a_send_to_a_former_name_names_the_new_name(self) -> None:
        _ = self.enterContext(mock.patch.object(staff, "require_duty_holder", return_value=self.staff_rows["id-1"]))
        _ = self.enterContext(mock.patch.object(review_hold, "start_kept_delivery"))
        _ = self.enterContext(mock.patch.object(failed_lookup, "report"))
        self.staff_rows = {"renamed": staff.StaffRow(
            staff.StaffId("renamed"), "producer", "newname", staff.StaffRoot(),
            current_session=staff.StaffId("renamed-session"), former_names=("oldname",))}
        _ = self.enterContext(mock.patch.object(roster, "roster", return_value=roster.Roster([], [])))
        errors = io.StringIO()
        with redirect_stderr(errors):
            result = send.send(local_options(["--to", "oldname", "--from", "session:test", "--text", "anyone there"]))
        self.assertEqual(result.outcome, "refused", result.detail)
        self.assertEqual(errors.getvalue(), "send.py: oldname is now newname; send to newname\n")
        self.assertEqual(self.relayed, [])

    def renamed_rows(self, *names: str) -> staff.StaffSnapshot:
        """Give each former name one staff row; the current names are newname0, newname1 and so on."""
        self.staff_rows = {f"row-{index}": staff.StaffRow(
            staff.StaffId(f"row-{index}"), "producer", f"newname{index}", staff.StaffRoot(),
            current_session=staff.StaffId(f"session-{index}"), former_names=(name,)) for index, name in enumerate(names)}
        return staff.snapshot()

    def test_a_former_name_gives_the_new_name_without_a_roster(self) -> None:
        _ = self.enterContext(mock.patch.object(staff, "require_duty_holder", return_value=self.staff_rows["id-1"]))
        start = self.enterContext(mock.patch.object(review_hold, "start_kept_delivery"))
        report = self.enterContext(mock.patch.object(failed_lookup, "report"))
        membership = self.renamed_rows("oldname")
        here = self.enterContext(mock.patch.object(roster, "roster"))
        peer = self.enterContext(mock.patch.object(roster, "peer_roster"))
        for once in ([], ["--key", "notice", "--once"]):
            errors = io.StringIO()
            with self.subTest(once=once), redirect_stderr(errors):
                result = send.send(send.parse(["--to", "oldname", "--from", "session:test", "--text", "Report.", *once]))
                self.assertEqual((result.outcome, result.detail.removeprefix(send.BEFORE_ACCEPTANCE)),
                                 ("refused", "oldname is now newname0; send to newname0"))
                self.assertIn("send.py: oldname is now newname0; send to newname0\n", errors.getvalue())
            self.assertEqual(self.relayed, [])
            self.assertFalse((self.root / "undelivered-messages").exists())
            self.assertEqual(list((self.root / "queue").glob("*.jsonl")), [])
        here.assert_not_called()
        for problems in ([], ["cannot read the worker root"]):
            with self.subTest(problems=problems), redirect_stderr(io.StringIO()):
                with self.assertRaises(send.RecipientNameMissing) as missing:
                    _ = send.resolve_recipient("oldname", send.LocalThenPeer(), roster.Roster([], problems), membership=membership)
                self.assertEqual(missing.exception.reason, "oldname is now newname0; send to newname0")
        peer.assert_not_called()
        start.assert_not_called()
        report.assert_not_called()

    def test_a_live_session_here_wins_over_a_former_name(self) -> None:
        _ = self.enterContext(mock.patch.object(staff, "require_duty_holder", return_value=self.staff_rows["id-1"]))
        _ = self.enterContext(mock.patch.object(review_hold, "start_kept_delivery"))
        self.session("unowned", "oldname")
        _ = self.renamed_rows("oldname")
        entry = roster.RosterEntry("machine", "claude", "freestanding", "", "running",
            roster.Messageable("session:unowned"), "/work", roster.NoShowrunner(), roster.NoDirector(),
            roster.NotAWorker(), session=roster.ClaudeSession("unowned"),
            registry_name=roster.RegistryName("oldname"))
        with mock.patch.object(roster, "roster", return_value=roster.Roster([entry], [])):
            result = send.send(send.parse(["--to", "oldname", "--from", "session:test", "--text", "Report."]))
        self.assertEqual(result.outcome, "sent", result.detail)
        self.assertEqual([message.to for message in self.relayed], [f"uds:{self.root / 'unowned.sock'}"])

    def test_other_missing_names_keep_their_result_when_the_peer_is_down(self) -> None:
        membership = self.renamed_rows("twice", "twice", "oldname")
        down = roster.Roster([], [roster.PeerNotReachedProblem("mac: not reached: fixture")])
        for target in ("twice", "never-a-name"):
            with (self.subTest(target=target), redirect_stderr(io.StringIO()) as errors,
                  mock.patch.object(roster, "peer_roster", return_value=down)):
                route = send.resolve_recipient(target, send.LocalThenPeer(), roster.Roster([], []), membership=membership)
                self.assertEqual(route, send.RecipientLookupFailed(f"recipient lookup failed for {target!r}"))
                with self.assertRaises(SystemExit) as stopped:
                    _ = send.resolve_recipient(target, send.LocalThenPeer(), roster.Roster([], ["cannot read"]),
                                               membership=membership)
                self.assertNotIsInstance(stopped.exception, send.RecipientNameMissing)
                self.assertNotIn("is now", errors.getvalue())
        self.assertEqual(send.resolve_recipient("oldname", send.NamedMachine("mac"), roster.Roster([], []), membership=membership),
                         send.RemoteDelivery("mac", "oldname"))

    def test_a_kept_message_for_a_former_name_stays_for_a_retry(self) -> None:
        membership = self.renamed_rows("oldname")
        before = replace(membership, rows=(replace(membership.rows[0], name="oldname", former_names=()),))
        down = roster.Roster([], [roster.PeerNotReachedProblem("mac: not reached: fixture")])
        kept = send.Message("oldname", "session:test", "Report.", "Report.", "kept-key")
        with self.assertRaises(ValueError):
            send.enqueue(kept, "busy", send.now(), recipient=send.StableRecipient("oldname"), membership=membership)
        # A save before the rename uses the staff ID, so the rename does not change its recipient.
        send.enqueue(kept, "busy", send.now(), recipient=send.StableRecipient("staff:row-0"), kept_after_busy=True,
                     membership=before)
        queue = send.queue_path("staff:row-0")
        entry, = send.read_queue(queue)
        for label, peer in (("complete", roster.Roster([], [])), ("peer down", down)):
            options = send.parse(["--to", "oldname", "--from", "session:test", "--text", "Report."])._replace(kept_entry=entry)
            with (self.subTest(label=label), redirect_stderr(io.StringIO()),
                  mock.patch.object(roster, "roster", return_value=roster.Roster([], [])),
                  mock.patch.object(roster, "peer_roster", return_value=peer)):
                result = send.send(options)
            self.assertIsInstance(result, send.KeptLookupMiss)
            self.assertEqual((result.outcome, result.detail), ("retry", "oldname is now newname0; send to newname0"))
            self.assertEqual([row["text"] for row in send.read_queue(queue)], ["Report."])
        self.assertEqual(self.relayed, [])

    def test_skip_closed_returns_exit_code_without_delivery_or_failure_notice(self) -> None:
        for status in ("closed", "stopped; pane w1:p1"):
            output = io.StringIO()
            observed = roster.Roster([self.closed_codex_row(status)], ["Claude session records: cannot read old.json"])
            with (self.subTest(status=status), redirect_stdout(output),
                  mock.patch.object(roster, "roster", return_value=observed),
                  mock.patch.object(codex_daemon, "read_daemons") as read_daemons,
                  mock.patch.object(send, "deliver_codex") as deliver,
                  mock.patch.object(send, "deliver_worker_text") as deliver_worker,
                  mock.patch.object(failed_lookup, "report") as report):
                code = send.main(["--here", "--skip-closed", "--to", "codex:thread-one", "--text", "hello"])
            self.assertEqual(code, SEND_CLOSED_EXIT)
            self.assertEqual(output.getvalue(), "CLOSED: codex:thread-one has a closed or stopped worker pane\n")
            read_daemons.assert_not_called()
            deliver.assert_not_called()
            deliver_worker.assert_not_called()
            report.assert_not_called()

    def test_closed_worker_without_option_keeps_missing_route_failure(self) -> None:
        _ = self.enterContext(mock.patch.object(staff, "require_duty_holder", return_value=self.staff_rows["id-1"]))
        _ = self.enterContext(mock.patch.object(review_hold, "start_kept_delivery"))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        output = io.StringIO()
        observed = roster.Roster([self.closed_codex_row()], [])
        with (redirect_stdout(output), mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(codex_daemon, "daemons", return_value=[]),
              mock.patch.object(failed_lookup, "report") as report):
            code = send.main(["--here", "--to", "codex:thread-one", "--from", "test", "--text", "hello"])
        self.assertEqual(code, 0)
        self.assertIn("no live Codex daemon has thread thread-one loaded", output.getvalue())
        report.assert_not_called()

    def test_skip_closed_reports_unreadable_codex_route(self) -> None:
        _ = self.enterContext(mock.patch.object(staff, "require_duty_holder", return_value=self.staff_rows["id-1"]))
        _ = self.enterContext(mock.patch.object(review_hold, "start_kept_delivery"))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        output = io.StringIO()
        observed = roster.Roster([self.closed_codex_row()], ["Codex daemon fixture: socket unreadable"])
        with (redirect_stdout(output), redirect_stderr(io.StringIO()),
              mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(failed_lookup, "report") as report):
            code = send.main(["--here", "--skip-closed", "--to", "codex:thread-one", "--text", "hello"])
        self.assertEqual(code, 0)
        self.assertTrue(output.getvalue().startswith("KEPT:"))
        report.assert_not_called()

    def test_skip_closed_delivers_through_a_daemon_route_in_the_roster(self) -> None:
        daemon = self.daemon_row("thread-one")
        observed = self.recipient_roster([self.closed_codex_row(), daemon], [])
        with (mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.Queued()) as queue):
            result = send.send(local_options(["--skip-closed", "--to", "codex:thread-one", "--text", "hello"]))
        self.assertEqual(result.outcome, "sent")
        queue.assert_called_once_with(self.daemon_owner(), "thread-one", mock.ANY, timeout=send.delivery_timeout(), message_id=mock.ANY)

    def test_codex_thread_address_queues_after_one_local_roster_read(self) -> None:
        thread = fixture_runtime_id("thread-one")
        fake_unit_host.process(os.environ, 1234, 1, ["codex", "resume", thread],
                               {"CODEX_HOME": str(self.daemon_owner().home)})
        output = io.StringIO()
        with (
            mock.patch.object(roster, "roster", return_value=self.recipient_roster([self.daemon_row(thread, "thread-one")], [])) as read_roster,
            mock.patch.object(
                codex_daemon, "queue", return_value=codex_daemon.Queued(),
            ) as queue,
            redirect_stdout(output),
        ):
            code = send.main(["--here",
                "--to", f"codex:{thread}", "--from", "test", "--text", "hello",
            ])

        self.assertEqual(code, 0)
        self.assertEqual(output.getvalue(), "SENT: queued on Codex session thread-one\n")
        queue.assert_called_once_with(self.daemon_owner(), thread, mock.ANY, timeout=send.delivery_timeout(), message_id=mock.ANY)
        self.assertEqual(without_sent_header(cast(str, queue.call_args.args[2])), "hello\nSender native id: unavailable")
        read_roster.assert_called_once()

    def test_named_codex_session_uses_its_display_name_in_the_outcome(self) -> None:
        thread = fixture_runtime_id("thread-window")
        fake_unit_host.process(os.environ, 1234, 1, ["codex", "resume", thread],
                               {"CODEX_HOME": str(self.daemon_owner().home)})
        session = self.daemon_row(thread, "Codex window")
        with (
            mock.patch.object(
                roster, "roster", return_value=self.recipient_roster([session], []),
            ),
            mock.patch.object(
                codex_daemon, "queue", return_value=codex_daemon.Queued(),
            ) as queue,
        ):
            result = send.send(local_options([
                "--to", "Codex window", "--from", "test", "--text", "hello",
            ]))

        self.assertEqual(result, send.Result("sent", "queued on Codex session Codex window",
                                                  arrival=codex_daemon.ClientPresence.ATTACHED))
        queue.assert_called_once_with(self.daemon_owner(), thread, mock.ANY, timeout=send.delivery_timeout(), message_id=mock.ANY)
        self.assertEqual(without_sent_header(cast(str, queue.call_args.args[2])), "hello\nSender native id: unavailable")

    def test_submitted_account_move_timeout_logs_unconfirmed(self) -> None:
        options = local_options(["--to", "codex:thread-one", "--from", "shutdown", "--text", "Resume."])
        with (mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.QueueTimedOut(0.5, submitted=True)),
              mock.patch.object(roster, "roster", return_value=self.recipient_roster([self.daemon_row("thread-one")], []))):
            result = send.send(options._replace(acceptance=send.MovePromptAcceptance()))
        self.assertIsInstance(result, send.UncertainRelayDelivery)
        self.assertEqual(self.log()[-1]["outcome"], "unconfirmed")

    def test_codex_keeps_a_timeout_but_preserves_refusals_and_move_ownership(self) -> None:
        _ = self.enterContext(mock.patch.object(staff, "require_duty_holder", return_value=self.staff_rows["id-1"]))
        _ = self.enterContext(mock.patch.object(review_hold, "start_kept_delivery"))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        failures = (
            (codex_daemon.QueueFailed("thread is closed"), "thread is closed"),
            (codex_daemon.QueueTimedOut(0.5), "timed out after 0.5 s"),
        )
        for queue_result, detail in failures:
            output = io.StringIO()
            with self.subTest(queue_result=queue_result), mock.patch.object(
                codex_daemon, "queue", return_value=queue_result,
            ), mock.patch.object(roster, "roster", return_value=self.recipient_roster([self.daemon_row("thread-one")], [])), redirect_stdout(output):
                code = send.main(["--here",
                    "--to", "codex:thread-one", "--from", "test", "--text", "hello",
                ])
                acceptance = send.MovePromptAcceptance()
                options = local_options(["--to", "codex:thread-one", "--from", "shutdown", "--text", "Resume."])
                result = send.send(options._replace(acceptance=acceptance))
                self.assertEqual(type(result), send.Result)
                self.assertTrue(acceptance.may_have_started)
            if isinstance(queue_result, codex_daemon.QueueTimedOut):
                self.assertEqual(code, 0)
                self.assertEqual(output.getvalue(), f"KEPT: {detail}\n")
            else:
                self.assertEqual(code, 0)
                self.assertEqual(output.getvalue(), f"KEPT: Saved the message for staff:id-1. {detail}\n")
            self.assertIn("hello", send.pending("codex:thread-one"))
            self.assertEqual(send.pending("codex:thread-one"), "")

    def test_account_move_does_not_queue_a_second_copy_after_codex_rejects_the_request(self) -> None:
        from scripts.agents import stop_resume

        for test_role in (False, True):
            with self.subTest(test_role=test_role):
                daemon_owner = self.daemon_owner()
                daemon_owner = replace(daemon_owner, socket=self.root / f"move-{test_role}.sock")
                prefix = f"i1716-{uuid4().hex[:8]}-1"
                name = f"{prefix}-director" if test_role else f"legacy-{prefix}"
                thread = staff.native_id(fixture_runtime_id(name))
                self.staff_member(thread, name)
                entry = daemon_session_row(daemon_owner, thread, name)
                if test_role:
                    row = self.staff_rows[thread]
                    self.staff_rows[thread] = replace(row, ownership=staff.RecordedOwnership(1, "codex", send.machine()))
                requests: list[str] = []

                def reject(connection: socket.socket) -> None:
                    reply(connection, receive_frame(connection), {})
                    self.assertEqual(receive_frame(connection)["method"], "initialized")
                    request = receive_frame(connection)
                    self.assertEqual(request["method"], "thread/queue/add")
                    fields = cast(dict[str, object], request["params"])
                    requests.append(cast(str, fields["threadId"]))
                    send_frame(connection, {"id": request["id"], "error": {"message": "fixture queue rejection"}})

                error = io.StringIO()
                with (FakeDaemon(daemon_owner.socket, reject),
                      mock.patch.object(roster, "roster", return_value=roster.Roster([entry], [])), redirect_stderr(error)):
                    _ = stop_resume._deliver_move_prompt(thread, "Resume the interrupted work.")  # pyright: ignore[reportPrivateUsage]
                self.assertEqual(requests, [thread])
                self.assertIn("resume message relay failed: thread/queue/add: fixture queue rejection", error.getvalue())
                self.assertEqual([row for path in (self.root / "queue").glob("*.jsonl") for row in send.read_queue(path)], [])

    def test_busy_codex_socket_keeps_one_copy_for_the_receiver_hook(self) -> None:
        for number in (errno.EAGAIN, errno.EBUSY):
            thread = f"busy-{number}"
            address = f"codex:{thread}"
            row = self.daemon_row(thread)
            with (self.subTest(number=number),
                  mock.patch.object(roster, "roster", return_value=roster.Roster([row], [])),
                  mock.patch.object(codex_daemon, "_DaemonClient", side_effect=OSError(number, "fixture"))):
                result = send.send(local_options(["--to", address, "--from", "fixture", "--text", "Report ready."]))
                self.assertEqual(result.outcome, "kept", result.detail)
                entry, = send.read_queue(send.queue_for(address))
                self.assertEqual(entry["text"], "Report ready.")
                self.assertIn("Report ready.", send.pending(address))
                self.assertEqual(send.pending(address), "")

    def test_codex_disconnect_keeps_one_copy_for_the_receiver_hook(self) -> None:
        for close_frame in (False, True):
            with self.subTest(close_frame=close_frame):
                owner = replace(self.daemon_owner(), socket=self.root / f"disconnect-{close_frame}.sock")
                thread = f"thread-{close_frame}"
                row = daemon_session_row(owner, thread, thread)

                def disconnect(connection: socket.socket) -> None:
                    reply(connection, receive_frame(connection), {})
                    self.assertEqual(receive_frame(connection)["method"], "initialized")
                    self.assertEqual(receive_frame(connection)["method"], "thread/queue/add")
                    if close_frame:
                        connection.sendall(bytes((0x88, 0)))

                address = f"codex:{thread}"
                with (FakeDaemon(owner.socket, disconnect),
                      mock.patch.object(roster, "roster", return_value=roster.Roster([row], []))):
                    result = send.send(local_options(["--to", address, "--from", "fixture", "--text", "Report ready."]))
                self.assertEqual(result.outcome, "kept", result.detail)
                self.assertEqual(len(send.read_queue(send.queue_for(address))), 1)
                self.assertIn("Report ready.", send.pending(address))
                self.assertEqual(send.pending(address), "")

    def test_staff_daemon_rejection_and_timeout_have_distinct_receipts(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        _ = write_config_fixture(self.root / "config/staff.conf", "# range: 1..\ndelivery_receipt_days=7\n")
        staff_path = self.root / "staff.json"
        with (isolated_staff_file(staff_path, {"NOTIFIER_SESSIONS_DIR": str(self.root / "sessions")}),
              mock.patch.object(staff, "snapshot", staff.mirror_authority_snapshot),
              mock.patch.object(staff, "local_snapshot", staff.mirror_authority_snapshot),
              mock.patch.object(staff, "authority_snapshot", staff.mirror_authority_snapshot)):
            for reject in (True, False):
                prefix = f"i1716-{uuid4().hex[:8]}-1"
                owner = replace(self.daemon_owner(), socket=self.root / f"staff-{reject}.sock")
                name = f"{prefix}-showrunner"
                identity = staff.StaffId(fixture_runtime_id(f"{prefix}-staff"))
                thread = staff.native_id(fixture_runtime_id(f"{prefix}-thread"))
                member = staff.StaffRow(identity, "test_showrunner", name, staff.StaffRoot(), current_session=thread)
                write_text_atomic(staff_path, json.dumps({"schema": 2, "rows": [member.to_json()]}))
                _ = staff.publish_owner(member, thread, "codex", send.machine(), started_at=datetime.now(timezone.utc))
                entry = daemon_session_row(owner, thread, name)
                key = f"{prefix}-notice"
                options = local_options(["--to", f"staff:{identity}", "--from", "fixture", "--text", "Staff notice.",
                                         "--timeout", "1", "--delivery-id", key])

                def respond(connection: socket.socket) -> None:
                    reply(connection, receive_frame(connection), {})
                    self.assertEqual(receive_frame(connection)["method"], "initialized")
                    if not reject:
                        self.assertEqual(connection.recv(1), b"")
                        return
                    request = receive_frame(connection)
                    self.assertEqual(request["method"], "thread/queue/add")
                    send_frame(connection, {"id": request["id"], "error": {"code": -32000, "message": "thread is closed"}})

                call = codex_daemon._DaemonClient.call  # pyright: ignore[reportPrivateUsage]

                def submit(client: codex_daemon._DaemonClient, method: str, params: dict[str, object], *,  # pyright: ignore[reportPrivateUsage]
                           before_write: Callable[[], None] | None = None) -> dict[str, object]:
                    if not reject and method == "thread/queue/add":
                        assert before_write is not None
                        before_write()
                        raise TimeoutError
                    return call(client, method, params, before_write=before_write)

                address = f"codex:{thread}"
                with (self.subTest(reject=reject), FakeDaemon(owner.socket, respond),
                      mock.patch("scripts.message.codex_daemon._DaemonClient.call", autospec=True, side_effect=submit),
                      mock.patch.object(roster, "roster", return_value=roster.Roster([entry], []))):
                    result = send.send(options)
                    if reject:
                        self.assertEqual(result.outcome, "kept", result.detail)
                        self.assertIn("thread is closed", result.detail)
                        self.assertFalse(staff.delivery_recorded(identity, key))
                        self.assertEqual(send.read_queue(send.queue_for(address)), [])
                    else:
                        self.assertEqual(result.outcome, "kept", result.detail)
                        self.assertFalse(staff.delivery_recorded(identity, key))
                        queued, = send.read_queue(send.queue_for(address))
                        self.assertEqual((queued["key"], queued["text"]), (key, "Staff notice."))
                        retry = send.send(options)
                        self.assertEqual(retry, send.QueuedHandoff("skipped", "one copy waits"))
                        self.assertFalse(staff.delivery_recorded(identity, key))
                        saved, = send.read_queue(send.queue_for(address))
                        self.assertEqual((saved["key"], saved["text"]), (key, "Staff notice."))
                        self.assertEqual(send.pending(address).count("Staff notice."), 1)
                        self.assertEqual(send.pending(address), "")

    def test_staff_once_key_retries_expired_receipts_and_keeps_the_legacy_skip(self) -> None:
        _ = write_config_fixture(self.root / "config/staff.conf", "# range: 1..\ndelivery_receipt_days=7\n")
        staff_path = self.root / "staff.json"
        at = datetime.now(timezone.utc)
        with (isolated_staff_file(staff_path, {"NOTIFIER_SESSIONS_DIR": str(self.root / "sessions")}),
              mock.patch.object(staff, "snapshot", staff.mirror_authority_snapshot),
              mock.patch.object(staff, "local_snapshot", staff.mirror_authority_snapshot),
              mock.patch.object(staff, "authority_snapshot", staff.mirror_authority_snapshot)):
            for receipt_kind in ("dated", "undated", "legacy"):
                with self.subTest(receipt_kind=receipt_kind):
                    daemon_owner = self.daemon_owner()
                    daemon_owner = replace(daemon_owner, socket=self.root / f"{receipt_kind}.sock")
                    prefix = f"i1716-{uuid4().hex[:8]}-1"
                    test_role = receipt_kind != "legacy"
                    name = f"{prefix}-showrunner" if test_role else f"legacy-{prefix}"
                    thread = staff.native_id(fixture_runtime_id(f"{prefix}-thread"))
                    identity = staff.StaffId(fixture_runtime_id(f"{prefix}-staff"))
                    row = staff.StaffRow(identity, "test_showrunner", name, staff.StaffRoot(), current_session=thread)
                    write_text_atomic(staff_path, json.dumps({"schema": 2, "rows": [row.to_json()]}))
                    if test_role:
                        _ = staff.publish_owner(row, thread, "codex", send.machine(), started_at=at)
                    entry = daemon_session_row(daemon_owner, thread, name)
                    key = f"{prefix}-notice"
                    target = f"staff:{identity}" if test_role else f"codex:{thread}"
                    # A test-role sender names its staff delivery; a live target decides without a staff read.
                    delivery = ["--delivery-id", key] if test_role else []
                    options = local_options(["--to", target, "--from", "fixture", "--text", "Deliver this notice.",
                                             "--key", key, "--once-per-key", *delivery])
                    requests: list[str] = []

                    def accept(connection: socket.socket) -> None:
                        reply(connection, receive_frame(connection), {})
                        self.assertEqual(receive_frame(connection)["method"], "initialized")
                        request = receive_frame(connection)
                        self.assertEqual(request["method"], "thread/queue/add")
                        fields = cast(dict[str, object], request["params"])
                        requests.append(cast(str, fields["clientUserMessageId"]))
                        reply(connection, request, {})

                    with (FakeDaemon(daemon_owner.socket, accept, repeat=True),
                          mock.patch.object(roster, "roster", return_value=roster.Roster([entry], []))):
                        first = send.send(options)
                        self.assertEqual(first.outcome, "sent", first.detail)
                        if test_role:
                            saved = staff.snapshot().by_id(identity)
                            assert saved is not None
                            previous = at - timedelta(days=8) if receipt_kind == "dated" else staff.UndatedDeliveryReceipt()
                            expired = replace(saved, delivery_receipts={key: previous}, delivery_settlements={})
                            write_text_atomic(staff_path, json.dumps({"schema": 2, "rows": [expired.to_json()]}))
                            retry = send.send(options)
                            self.assertEqual(retry.outcome, "sent", retry.detail)
                            self.assertTrue(staff.delivery_recorded(identity, key))
                        self.assertEqual(send.send(options), send.Result("skipped", send.ONCE_ACCEPTED))
                    self.assertEqual(len(requests), 2 if test_role else 1)
                    self.assertEqual(len(set(requests)), len(requests))

    def test_live_once_relay_acceptance_skips_with_an_explicit_delivery_id(self) -> None:
        identity = staff.native_id(fixture_runtime_id("live-once-staff"))
        row = staff.StaffRow(identity, "showrunner", "live-showrunner", staff.StaffRoot(), current_session=identity)
        key = "fixture-live-notice"
        options = local_options(["--to", f"staff:{identity}", "--from", "fixture", "--text", "A job stopped.",
                                 "--key", key, "--once-per-key", "--delivery-id", key])
        with (mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((row,))),
              mock.patch.object(send, "recover_once", return_value=False),
              mock.patch.object(send, "once_relay_status", return_value=send.RepeatAccepted(send.ONCE_ACCEPTED)),
              mock.patch.object(send, "_send_once_attempt") as delivery):
            self.assertEqual(send.send_once(options, key), send.Result("skipped", send.ONCE_ACCEPTED))
            with mock.patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("fixture unavailable")):
                self.assertEqual(send.send_once(options, key), send.Result("skipped", send.ONCE_ACCEPTED))
        delivery.assert_not_called()

    def test_claude_once_relay_acceptance_waits_for_the_matching_staff_receipt(self) -> None:
        _ = write_config_fixture(self.root / "config/staff.conf", "# range: 1..\ndelivery_receipt_days=7\n")
        prefix = f"i1716-{uuid4().hex[:8]}-5a"
        staff_path = self.root / "staff.json"
        identity = staff.native_id(fixture_runtime_id(f"{prefix}-staff"))
        first = staff.native_id(fixture_runtime_id(f"{prefix}-first"))
        second = staff.native_id(fixture_runtime_id(f"{prefix}-second"))
        row = staff.StaffRow(identity, "test_showrunner", f"{prefix}-showrunner", staff.StaffRoot(), current_session=first)
        key = f"{prefix}-notice"
        options = local_options(["--to", f"staff:{identity}", "--from", "fixture", "--text", "A job stopped.",
                                 "--key", key, "--once-per-key", "--delivery-id", key])
        delivered: list[str] = []
        at = datetime.now(timezone.utc)

        def relay(delivery: send.Options, _membership: staff.StaffSnapshot, _access: ExitStack,
                  _notices: ExitStack, *, owner: staff.StaffOwner) -> send.Result:
            acceptance = delivery.acceptance
            assert isinstance(acceptance, send.StaffTransportAcceptance)
            acceptance.start()
            delivered.append(owner.native_session)
            acceptance.save_proof("accepted")
            send.record_once(key)
            return send.Result("sent", "fixture Claude relay")

        with (isolated_staff_file(staff_path, {"NOTIFIER_SESSIONS_DIR": str(self.root / "sessions")}),
              mock.patch.object(staff, "snapshot", staff.mirror_authority_snapshot),
              mock.patch.object(staff, "local_snapshot", staff.mirror_authority_snapshot),
              mock.patch.object(staff, "authority_snapshot", staff.mirror_authority_snapshot),
              mock.patch.object(send, "_send_with_review", side_effect=relay)):
            write_text_atomic(staff_path, json.dumps({"schema": 2, "rows": [row.to_json()]}))
            started = staff.publish_owner(row, first, "claude", send.machine(), started_at=at)
            with mock.patch.object(staff, "confirm_delivery", return_value=False):
                self.assertEqual(send.send(options).outcome, "pending")
                self.assertTrue(send.once_accepted(key))
                _ = staff.publish_owner(started, second, "claude", send.machine(), started_at=at)
                with (mock.patch.object(send, "recover_once", return_value=False),
                      mock.patch.object(send, "once_relay_status", return_value=send.RepeatAccepted(send.ONCE_ACCEPTED))):
                    retry = send.send(options)
                self.assertEqual(retry.outcome, "pending", retry.detail)
                self.assertFalse(staff.delivery_recorded(identity, key))
            self.assertEqual(send.send(options), send.Result("skipped", send.ONCE_ACCEPTED))
            self.assertTrue(staff.delivery_recorded(identity, key))
        self.assertEqual(delivered, [first])

    def test_forwarded_completion_uses_the_native_session_without_a_director_row(self) -> None:
        thread = "native-completion"
        entry = self.daemon_row(thread)
        self.staff_rows.clear()
        identity = fixture_runtime_id("absent-director")
        options = local_options([
            "--to", f"codex:{thread}", "--from", "fixture", "--key", "worker-completion:fixture:done",
            "--recipient-key", f"staff:{identity}", "--text", "The result is ready.",
        ])._replace(sender_origin=send.ForwardedSender(send.CodexSender("fixture-worker")))
        with (mock.patch.object(roster, "roster", return_value=roster.Roster([entry], [])),
              mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.Queued()) as queue):
            result = send.send(options)
        self.assertEqual(result.outcome, "sent", result.detail)
        self.assertEqual(queue.call_args.args[:2], (self.daemon_owner(), thread))

    def test_keyed_review_waits_in_the_queue_when_the_deadline_precedes_the_write(self) -> None:
        written: list[dict[str, object]] = []

        def daemon(connection: socket.socket) -> None:
            initialize = receive_frame(connection)
            reply(connection, initialize, {})
            self.assertEqual(receive_frame(connection)["method"], "initialized")
            try:
                request = receive_frame(connection)
            except EOFError:
                return
            self.assertEqual(request["method"], "thread/queue/add")
            written.append(request)
            reply(connection, request, {})

        recipient = self.daemon_owner()
        recipient.socket.parent.mkdir(parents=True, exist_ok=True)
        row = self.daemon_row("thread-one")
        args = ["--here", "--to", "codex:thread-one", "--from", "test", "--text", "hello",
                "--key", "review:before-write", "--recipient-key", "stable-staff",
                "--review-delivery"]
        call = codex_daemon._DaemonClient.call  # pyright: ignore[reportPrivateUsage]

        def expire(client: codex_daemon._DaemonClient, method: str, params: dict[str, object], *,  # pyright: ignore[reportPrivateUsage]
                   before_write: Callable[[], None] | None = None) -> dict[str, object]:
            if method == "thread/queue/add":
                with mock.patch("scripts.message.codex_daemon._WebSocket._prepare_operation", side_effect=TimeoutError):
                    return call(client, method, params, before_write=before_write)
            return call(client, method, params)

        with (FakeDaemon(recipient.socket, daemon, repeat=True),
              mock.patch.object(roster, "roster", return_value=self.recipient_roster([row], []))):
            first = io.StringIO()
            with (mock.patch("scripts.message.codex_daemon._DaemonClient.call", autospec=True, side_effect=expire),
                  redirect_stdout(first)):
                self.assertEqual(send.main(args), 0)
            self.assertTrue(first.getvalue().startswith("KEPT: timed out after "))
            self.assertEqual(written, [])
            for _ in range(2):
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(send.main(args), 0)
                self.assertEqual(output.getvalue().splitlines(), ["SKIPPED: one copy waits", "SEND_HANDOFF: queued"])
        self.assertEqual(written, [])
        self.assertEqual(send.pending("codex:thread-one").count("hello"), 1)
        self.assertEqual(send.pending("codex:thread-one"), "")

    def test_keyed_review_keeps_the_message_after_a_lost_daemon_reply(self) -> None:
        requests: list[dict[str, object]] = []
        accepted: set[str] = set()

        def daemon(connection: socket.socket) -> None:
            initialize = receive_frame(connection)
            reply(connection, initialize, {})
            self.assertEqual(receive_frame(connection)["method"], "initialized")
            request = receive_frame(connection)
            self.assertEqual(request["method"], "thread/queue/add")
            params = cast(dict[str, object], request["params"])
            requests.append(params)
            identity = cast(str, params["clientUserMessageId"])
            if identity in accepted:
                reply(connection, request, {})
            else:
                accepted.add(identity)
                self.assertEqual(connection.recv(1), b"")

        recipient = self.daemon_owner()
        row = self.daemon_row("thread-one")
        args = ["--here", "--to", "codex:thread-one", "--from", "test", "--text", "hello",
                "--timeout", "0.5", "--key", "review:codex", "--recipient-key", "stable-staff",
                "--review-delivery", "--repeat-minutes", "60"]
        recipient.socket.parent.mkdir(parents=True, exist_ok=True)
        # The Sent line names the minute. Both sends use one minute, so a minute boundary cannot change the request.
        with (FakeDaemon(recipient.socket, daemon, repeat=True),
              mock.patch.object(send, "now", return_value=send.now()),
              mock.patch.object(roster, "roster", return_value=self.recipient_roster([row], []))):
            first = io.StringIO()
            with redirect_stdout(first):
                self.assertEqual(send.main(args), 0)
            self.assertIn("KEPT: Codex queue acceptance is unconfirmed", first.getvalue())
            for _ in range(2):
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(send.main(args), 0)
                self.assertEqual(output.getvalue().splitlines(), ["SKIPPED: one copy waits", "SEND_HANDOFF: queued"])
        self.assertEqual(len(requests), 1)
        self.assertEqual(len(accepted), 1)
        self.assertEqual(send.pending("codex:thread-one").count("hello"), 1)
        self.assertEqual(send.pending("codex:thread-one"), "")

    def test_local_roster_is_read_once_for_every_roster_address_and_bare_name(self) -> None:
        self.staff_member("thread-one", "thread-one")
        self.session("claude-one", "claude")
        for recipient, expected_reads in (
            ("codex:thread-one", 1),
            ("session:claude-one", 1),
            (f"uds:{self.root / 'claude.sock'}", 1),
            ("user", 0),
        ):
            with self.subTest(recipient=recipient):
                read_roster = mock.Mock(return_value=self.recipient_roster([self.daemon_row("thread-one")], []))
                options = ["--to", recipient, "--from", "test", "--text", "hello"]
                if recipient == "user":
                    options[4:4] = ["--summary", "note", "--no-action"]
                with (
                    mock.patch.object(roster, "roster", read_roster),
                    mock.patch.object(
                        codex_daemon, "queue", return_value=codex_daemon.Queued(),
                    ),
                    mock.patch.object(
                        send, "relay", return_value=send.Result("sent", "claude"),
                    ),
                    mock.patch.object(
                        send, "user", return_value=send.Result("sent", "user"),
                    ),
                ):
                    _ = send.send(local_options(options))
                self.assertEqual(read_roster.call_count, expected_reads)

    def test_worker_address_with_action_is_a_usage_error(self) -> None:
        errors = io.StringIO()
        with self.assertRaises(SystemExit) as raised, redirect_stderr(errors):
            _ = local_options([
                "--to", "worker:run/worker", "--action", "reply", "--text", "hello",
            ])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("go with --to user", errors.getvalue())

    def test_help_description_and_to_option_name_every_recipient_form(self) -> None:
        output = io.StringIO()
        with self.assertRaises(SystemExit) as raised, redirect_stdout(output):
            _ = local_options(["--help"])
        self.assertEqual(raised.exception.code, 0)
        help_text = " ".join(output.getvalue().split())
        for recipient_form in (
            "a roster name", "uds:<path>", "session:<id>",
            "worker:<unit>/<worker> for a pane worker",
            "codex:<thread id>", "user",
        ):
            self.assertGreaterEqual(help_text.count(recipient_form), 2)

    def test_remote_delivery_and_retirement_follow_the_configured_transport_allowance(self) -> None:
        directory = self.root / "remote-budget-config"
        directory.mkdir()
        config = directory / "send.conf"
        _ = write_send_config(config, "")
        with mock.patch.dict(os.environ, {"CONF_DIR": str(directory)}):
            options = send.parse(["--to", "session:recipient", "--from", "Sender", "--text", "body"])
            message = send.Message("session:recipient", "Sender", "Summary", "body", None)
            record = send.Emergency(key="remote", sender="Sender", check="true", machine="fixture-peer",
                                    sent=send.now().isoformat(), expires=send.now().isoformat())
            budgets: list[tuple[float, float]] = []
            for allowance in (30, 90):
                _ = write_config_fixture(config, f"remote_transport_seconds={allowance}\n")
                with mock.patch.object(send, "run", return_value=(0, "SENT: fixture\n", "")) as run:
                    self.assertEqual(send.remote(message, "fixture-peer", options).outcome, "sent")
                    delivery = cast(float, run.call_args.args[2])
                    self.assertEqual(send.retire_record(send.emergency_identity(record), record["machine"])[0], 0)
                    retirement = cast(float, run.call_args.args[2])
                budgets.append((delivery, retirement))
            self.assertEqual(budgets[1][0] - budgets[0][0], 60)
            self.assertEqual(budgets[1][1] - budgets[0][1], 60)

    def test_a_failed_retirement_on_the_mac_says_that_the_push_can_repeat(self) -> None:
        identity = PushIdentity("Sender", "mac-push")
        for output, expected in ((printed(0, "RETIRED: mac-push\n"), 0), (printed(1, "FAILED: no network\n"), send.EXIT["failed"]),
                                 ("RETIRED: mac-push\n", send.EXIT["failed"])):
            with (self.subTest(output=output), hidden_exit_codes(),
                  mock.patch.object(send, "run", return_value=(0, output, ""))):
                code, line = send.retire_record(identity, "fixture-peer")
            self.assertEqual(code, expected, line)
            self.assertEqual("may still repeat" in line, expected != 0)

    def test_unconfirmed_ssh_without_a_key_logs_unconfirmed(self) -> None:
        message = send.Message("codex:remote", "session:origin", "Report", "Report.", None)
        options = send.parse(["--machine", "mac", "--to", message.to, "--from", message.sender,
                              "--skip-closed", "--text", message.text])
        with mock.patch.object(send, "run", return_value=(255, "", "lost receipt")):
            result = send.remote(message, "mac", options)
        send.log(message, result, send.now())
        self.assertEqual(self.log()[-1]["outcome"], "unconfirmed")

    def test_remote_reports_its_outcome_and_keeps_the_message_on_ssh_failure(self) -> None:
        commands: list[list[str]] = []

        def remote_run(command: list[str], stdin: str, timeout: float) -> tuple[int | None, str, str]:
            del stdin, timeout
            commands.append(command)
            return 1, "QUEUED: no agent named bogus\n", ""

        with mock.patch.object(send, "run", remote_run):
            result = self.send("--machine", "mac", "--key", "k", "--text", "hi")
        self.assertEqual(result, send.Result("queued", "on mac: no agent named bogus"))
        self.assertEqual(commands[0][-2], "mac")
        self.assertIn("--key k", commands[0][-1])
        self.assertIn("--here", commands[0][-1])
        self.assertEqual(send.pending("bogus"), "")
        with (mock.patch.object(send, "run", return_value=(255, "", "ssh: connect to host mac: timed out")),
              mock.patch.object(review_hold, "start_kept_delivery")):
            self.assertEqual(self.send("--machine", "mac", "--text", "hi").outcome, "kept")

    def test_user_without_a_template_is_refused_before_any_delivery_work(self) -> None:
        for need, action in (("note", ["--no-action"]), ("decision", ["--action", "Choose retry"]),
                             ("blocked", ["--action", "Repair now", "--self-clearing"])):
            with (self.subTest(need=need), mock.patch.object(send, "run") as run,
                  mock.patch.object(send, "claim") as claim,
                  mock.patch.object(review, "user_send_seconds") as reviewed,
                  redirect_stdout(output := io.StringIO())):
                code = send.main(["--to", "user", "--summary", "Title", "--text", "Body", "--need", need, *action])
            self.assertEqual(code, 2)
            self.assertEqual(output.getvalue(), "REFUSED: " + push_texts.TEMPLATE_REQUIRED + "\n")
            run.assert_not_called()
            claim.assert_not_called()
            reviewed.assert_not_called()

    def test_the_user_is_reached_with_a_title_and_a_need_and_never_queued(self) -> None:
        commands: list[list[str]] = []

        def channel(command: list[str], stdin: str, timeout: float) -> tuple[int | None, str, str]:
            del stdin, timeout
            commands.append(command)
            return (0, "", "") if len(commands) == 1 else (1, "", "refused")

        told = ["--to", "user", "--from", "test", "--summary", "natedev: disk", "--need", "blocked", "--self-clearing",
                "--action", "free disk space", "--text", "full"]
        with mock.patch.object(send, "run", channel):
            self.assertEqual(send.send(local_options(told)), send.Result("sent", "to the user"))
            # Another title is another event: the first emergency push does not skip it.
            told[told.index("natedev: disk")] = "natedev: memory"
            self.assertEqual(send.send(local_options(told)).outcome, "failed")
        self.assertIn("--text-id", commands[0])
        self.assertEqual(commands[0][commands[0].index("--text-id") + 1], "alert.blocked")
        self.assertEqual(commands[0][commands[0].index("--priority") + 1], "2")
        self.assertEqual(commands[0][commands[0].index("--source") + 1], "test")
        self.assertEqual(commands[0][commands[0].index("--key") + 1], send.user_emergency_key("test", "natedev: disk"))
        self.assertIn("title=natedev: disk", commands[0])
        self.assertIn("body=full", commands[0])
        self.assertIn("action=free disk space", commands[0])
        self.assertEqual(self.relayed, [])
        self.assertEqual(send.pending("user"), "")
        self.assertEqual([entry["to"] for entry in self.log()], ["user", "user"])

    def test_decision_due_survives_registry_remote_and_channel_arguments(self) -> None:
        due = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        rendered = push_texts.RenderedPush("test", "script", "decision", "Choose retry",
            ActionRequired("Reply yes or no."), "The build stopped.", {})
        with mock.patch.object(push_texts, "render", return_value=rendered):
            options = send.parse(push_texts.user_send_argv(rendered, due=due)[2:])
        self.assertEqual(options.due, due)
        message = send.Message("user", "script", rendered.title, rendered.body, None)
        with mock.patch.object(send, "run", return_value=(0, "SENT: to the user", "")) as run:
            self.assertEqual(send.remote(message, "mac", options).outcome, "sent")
            command = cast(list[str], run.call_args.args[0])[-1]
            forwarded = shlex.split(command)[3:]
            self.assertEqual(forwarded[forwarded.index("--due") + 1], due)
        with mock.patch.object(send, "run", return_value=(0, "", "")) as run:
            self.assertEqual(send.user(message, "decision", rendered.action, 40, due=due).outcome, "sent")
            command = cast(list[str], run.call_args.args[0])
            self.assertEqual(command[command.index("--priority") + 1], "1")
            self.assertEqual(command[command.index("--due") + 1], due)

    def test_gpu_template_follows_the_alert_switch(self) -> None:
        config = self.root / "config/alerts.conf"
        gpu = ["--from", "gpu", "--need", "decision", "--text-id", "nixos.gpu_stopped",
               "--value", "xid=79", "--value", "meaning=GPU has fallen off the bus", "--value", "time=02:17 EDT"]
        nightly = ["--text-id", "nightly.not_run", "--value", "branch=main", "--value", "time=02:17 EDT",
                   "--value", "reason=GitHub credentials are cold", "--value", "action="]
        for state, arguments, delivered in (("off", gpu, False), ("off", nightly, True),
                                            ("on", gpu, True), ("unreadable", gpu, True)):
            if state == "unreadable":
                config.unlink()
                config.mkdir()
            else:
                _ = write_config_fixture(config, "off=6 7\n" if state == "off" else "off=6\n")
            commands: list[list[str]] = []

            def channel(command: list[str], _stdin: str, _timeout: float) -> tuple[int, str, str]:
                commands.append(command)
                return 0, "pushover: sent\n", ""

            with (self.subTest(state=state, arguments=arguments), mock.patch.object(send, "run", new=channel),
                  redirect_stdout(io.StringIO()) as output):
                self.assertEqual(send.main(["--here", "--to", "user", *arguments]), 0)
                line, = output.getvalue().splitlines()
                if delivered:
                    command, = commands
                    self.assertEqual(command[command.index("--text-id") + 1], arguments[arguments.index("--text-id") + 1])
                    self.assertTrue(line.startswith("SENT: "))
                else:
                    self.assertEqual(commands, [])
                    self.assertRegex(line, r"(?i)\b(?:GPU stopped|alert 7)\b")

    def test_decision_priority_one_without_a_due_time_reaches_the_channel_as_normal(self) -> None:
        options = local_options(["--to", "user", "--from", "test", "--summary", "Choose retry",
            "--priority", "1", "--action", "Reply yes or no.", "--text", "The build stopped."])
        with mock.patch.object(send, "run", return_value=(0, "", "")) as run:
            self.assertEqual(send.send(options).outcome, "sent")
        command = cast(list[str], run.call_args.args[0])
        self.assertEqual(command[command.index("--priority") + 1], "0")

    def test_due_requires_an_offset_and_a_user_decision(self) -> None:
        base = ["--to", "user", "--from", "test", "--summary", "Choose retry", "--need", "decision",
                "--action", "Reply yes or no.", "--text", "The build stopped."]
        for due in ("tomorrow", "2026-11-03T12:15:00"):
            with self.subTest(due=due), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                _ = local_options([*base, "--due", due])
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            _ = local_options(["--to", "bogus", "--from", "test", "--text", "Body",
                               "--due", "2026-11-03T12:15:00+00:00"])

    def test_registry_argv_preserves_values_and_blocked_need_across_remote_rendering(self) -> None:
        rendered = push_texts.RenderedPush("test", "script", "note", "Build stopped", ActionRequired("Choose retry."), "The build stopped.", {"name": "builder=one two"})
        with mock.patch.object(push_texts, "render", return_value=rendered):
            options = send.parse(push_texts.user_send_argv(rendered, machine="mac", priority="2")[2:])
            self.assertEqual(options.need, "blocked")
            message = send.Message("user", "script", rendered.title, rendered.body, None)
            with mock.patch.object(send, "run", return_value=(0, "SENT: to the user", "")) as run:
                self.assertEqual(send.remote(message, "mac", options).outcome, "sent")
            command = cast(list[str], run.call_args.args[0])[-1]
            forwarded = shlex.split(command)[3:]
            with mock.patch.dict(os.environ, {"SSH_CONNECTION": "fixture SSH connection"}):
                remote_options = send.parse(forwarded)
        self.assertEqual(remote_options.need, "blocked")
        self.assertEqual(remote_options.text_id, "test")
        self.assertEqual(remote_options.values, ("name=builder=one two",))
        self.assertEqual(remote_options.text, rendered.body)

    def test_review_rejection_keeps_held_provenance_locally_and_after_remote_stdout_loss(self) -> None:
        record = {"title": "Build choice", "action": "Choose retry.", "body": "The build stopped.", "held": True, "reviewed": True, "need": "decision"}
        for remote in (False, True):
            _ = (self.root / "sessions/900.json").write_text(json.dumps({"sessionId": "held-test"}))
            arguments = ["--to", "user", "--from", "test", "--summary", "Build choice", "--need", "decision", "--action", "Choose retry.", "--text", "The build stopped."]
            if remote:
                arguments.extend(["--machine", "natedev"])
            response = (6, "", "send.py: failed push JSON: " + json.dumps(record)) if remote else (6, "pushover: reviewed JSON: " + json.dumps(record), "pushover: not sent: reader-starts-cold")
            with (mock.patch.dict(os.environ, {"CLAUDE_PID": "900"}), mock.patch.object(send, "run", return_value=response)):
                result = send.send(local_options(arguments))
            self.assertEqual(result.outcome, "held")
            marker = cast(dict[str, object], json.loads((self.root / "notify/failed/held-test.json").read_text()))
            self.assertIs(marker["held"], True)
            self.assertIs(marker["reviewed"], True)
            self.assertNotIn("fallback text:", result.detail)

    def test_template_fix_notice_runs_once_per_id_per_day_without_delaying_the_push(self) -> None:
        record: dict[str, object] = {"text_id": "quota", "title": "Choose an account", "action": "Choose retry.", "body": "The work stopped.", "failed_rules": ["reader-starts-cold"], "findings": [{"rule": "reader-starts-cold", "quote": "an account"}], "sent_despite_failed_review": True}
        with mock.patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=4321)) as launch:
            send.template_fix_notice(record)
            send.template_fix_notice(record)
            send.template_fix_notice(dict(record, text_id="disk"))
            self.assertEqual(launch.call_count, 2)
            command = cast(list[str], launch.call_args.args[0])
            self.assertEqual(command[2:4], ["template-fix-deliver", "disk"])
            self.assertIn("reader-starts-cold", command[-1])
            self.assertIn("The work stopped.", command[-1])
        tomorrow = send.now() + timedelta(days=1)
        with mock.patch.object(send, "now", return_value=tomorrow), mock.patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=4321)) as launch:
            send.template_fix_notice(record)
            launch.assert_called_once()

    def test_a_user_specified_template_gets_no_fix_notice(self) -> None:
        record: dict[str, object] = {"text_id": "nate.adhoc", "title": "natedev it is ready", "body": "It is ready.\n\nadhoc",
                                     "failed_rules": ["reader-starts-cold"], "sent_despite_failed_review": True}
        with mock.patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=4321)) as launch:
            send.template_fix_notice(record)
            launch.assert_not_called()

    def test_template_fix_launch_failure_does_not_change_a_successful_registry_delivery(self) -> None:
        record: dict[str, object] = {"text_id": "quota", "title": "Choose an account", "action": "Choose retry.", "body": "The work stopped.", "failed_rules": ["reader-starts-cold"], "sent_despite_failed_review": True}
        message = send.Message("user", "script", "Choose an account", "The work stopped.", None)
        with (mock.patch.object(send, "run", return_value=(0, "pushover: reviewed JSON: " + json.dumps(record), "")),
              mock.patch.object(subprocess, "Popen", side_effect=OSError("session unavailable")), redirect_stderr(io.StringIO())):
            result = send.user(message, "decision", ActionRequired("Choose retry."), 145, text_id="quota")
        self.assertEqual(result.outcome, "sent")
        self.assertIn("session unavailable", (self.root / "notify/template-fix-errors.jsonl").read_text())

    def test_user_passes_the_key_to_the_channel_in_both_forms(self) -> None:
        for key, text_id in ((None, ""), ("subject", ""), ("subject", "quota")):
            message = send.Message("user", "hana", "Build done", "The build passed.", key)
            with mock.patch.object(send, "run", return_value=(0, "", "")) as run:
                _ = send.user(message, "note", NoActionRequired(), 145, text_id=text_id)
            command = cast(list[str], run.call_args.args[0])
            if key is None:
                self.assertNotIn("--key", command)
            else:
                self.assertEqual(command[command.index("--key") + 1], key)
                self.assertLess(command.index("--key"), command.index("--text-id" if text_id else "--no-action"))

    def test_busy_notice_claim_does_not_wait_or_change_successful_push_delivery(self) -> None:
        record: dict[str, object] = {"text_id": "quota", "sent_despite_failed_review": True}
        directory = review.state_path() / "template-fixes"
        directory.mkdir(parents=True)
        message = send.Message("user", "script", "Choose an account", "The work stopped.", None)
        lock_name = hashlib.sha256(b"quota").hexdigest() + ".lock"
        with (directory / lock_name).open("a") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            real_flock = fcntl.flock
            def require_nonblocking(fd: TextIO, operation: int) -> None:
                self.assertTrue(operation & fcntl.LOCK_NB, "notice claim could block the delivered push")
                real_flock(fd, operation)
            with (mock.patch.object(fcntl, "flock", side_effect=require_nonblocking),
                  mock.patch.object(send, "run", return_value=(0, "pushover: reviewed JSON: " + json.dumps(record), "")),
                  mock.patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=4321)) as launch):
                result = send.user(message, "decision", ActionRequired("Choose retry."), 145, text_id="quota")
            launch.assert_not_called()
        self.assertEqual(result.outcome, "sent")
        self.assertEqual([path.name for path in directory.iterdir()], [lock_name])

    def test_busy_template_claim_does_not_drop_a_different_templates_notice(self) -> None:
        directory = review.state_path() / "template-fixes"
        real_flock = fcntl.flock
        contended = False
        def compete_during_claim(fd: TextIO, operation: int) -> None:
            nonlocal contended
            self.assertTrue(operation & fcntl.LOCK_NB)
            real_flock(fd, operation)
            if not contended:
                contended = True
                send.template_fix_notice({"text_id": "disk"})
                send.template_fix_notice({"text_id": "quota"})
        with (mock.patch.object(fcntl, "flock", side_effect=compete_during_claim),
              mock.patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=4321)) as launch):
            send.template_fix_notice({"text_id": "quota"})
            send.template_fix_notice({"text_id": "disk"})
            send.template_fix_notice({"text_id": "quota"})
            commands = [cast(list[str], call.args[0]) for call in launch.call_args_list]
            self.assertEqual([command[2:4] for command in commands], [
                ["template-fix-deliver", "disk"],
                ["template-fix-deliver", "quota"],
            ])
        stamps = [path.read_text() for path in directory.iterdir() if path.suffix != ".lock"]
        self.assertCountEqual(stamps, ["disk", "quota"])

    def test_template_notice_holder_and_console_fallback(self) -> None:
        holder = self.template_notice_holder()
        fallback = replace(duty_holder_fixture(staff.Duty.TEMPLATE_FIX_NOTICES, "console owner"), duties=())
        configuration = self.root / "template notice config"
        _ = write_config_fixture(configuration / "console.conf", f"owner.default={fallback.id}\n")
        with (mock.patch.dict(os.environ, {"CONF_DIR": str(configuration)}),
              mock.patch.object(send_budget, "seconds", return_value=5)):
            with mock.patch.object(send, "run", return_value=(0, "SENT: fixture\n", "")) as transport:
                send.deliver_template_fix("quota", "Fix the quota push today.")
            argv = cast(list[str], transport.call_args.args[0])
            self.assertEqual(argv[argv.index("--to") + 1], f"staff:{holder.id}")
            self.assertEqual(argv[-1], "Fix the quota push today.")
            record = staff.StaffSnapshot((replace(holder, duties=()), fallback))
            with (mock.patch.object(staff, "snapshot", return_value=record),
                  mock.patch.object(send, "run", return_value=(0, "SENT: fixture\n", "")) as transport):
                send.deliver_template_fix("quota", "Fix the quota push today.")
            argv = cast(list[str], transport.call_args.args[0])
            self.assertEqual(argv[argv.index("--to") + 1], f"staff:{fallback.id}")
            self.assertIn("No staff row holds template-fix-notices;", argv[-1])

    def test_notice_recipient_refusals_are_recorded_with_the_template_id_once(self) -> None:
        _ = self.template_notice_holder()
        for reason in ("send.py: no roster session has address session:old", "send.py: natedev matches 2 sessions:"):
            with self.subTest(reason=reason), mock.patch.object(send, "run", return_value=(2, "", reason)) as deliver:
                self.assertEqual(send.main(["template-fix-deliver", "quota", "Fix the quota push today."]), 0)
                deliver.assert_called_once()
        entries = [cast(send.TemplateFixErrorRecord, json.loads(line)) for line in (self.root / "notify/template-fix-errors.jsonl").read_text().splitlines()]
        self.assertEqual([entry["text_id"] for entry in entries], ["quota", "quota"])
        self.assertIn("no roster session", entries[0]["error"])
        self.assertIn("matches 2 sessions", entries[1]["error"])

    def test_notice_worker_records_transport_timeout_without_a_retry(self) -> None:
        _ = self.template_notice_holder()
        with mock.patch.object(send, "run", return_value=(None, "", "")) as deliver:
            send.deliver_template_fix("quota", "Fix the quota push today.")
            deliver.assert_called_once()
        entry = cast(send.TemplateFixErrorRecord, json.loads((self.root / "notify/template-fix-errors.jsonl").read_text()))
        self.assertEqual((entry["text_id"], entry["error"]), ("quota", "timed out"))

    def test_probe_user_send_exits_successfully_before_review_delivery_or_logging(self) -> None:
        arguments = ["--to", "user", "--from", "probe", "--summary", "Throwaway",
                     "--no-action", "--text", "A probe must never reach the phone."]
        with (mock.patch.dict(os.environ, {"CLAUDE_PROBE_SESSION": "1"}),
              mock.patch.object(send, "run", side_effect=AssertionError("probe invoked a transport")) as transport,
              mock.patch.object(send, "log", side_effect=AssertionError("probe wrote a message log")) as log,
              mock.patch.object(review, "review_timeout_seconds", side_effect=AssertionError("probe began review")) as reviewed,
              redirect_stdout(output := io.StringIO()), redirect_stderr(error := io.StringIO())):
            self.assertEqual(registered_main(arguments), 0)
        self.assertIn("not sent: probe sessions never push to the phone", output.getvalue())
        self.assertEqual(error.getvalue(), "")
        transport.assert_not_called()
        log.assert_not_called()
        reviewed.assert_not_called()
        self.assertFalse((self.root / "log.jsonl").exists())
        self.assertEqual(self.relayed, [])

    def test_mac_locked_push_waits_only_for_the_mac_switch(self) -> None:
        _, _, build_targets_conf = self.mac_in_use()
        _ = write_config_fixture(build_targets_conf, "enabled.mac=off\n")
        self.assert_mac_locked_not_sent()
        state, _, _ = self.mac_in_use()
        self.assert_mac_locked_sent()
        # A block stops work, not messages: the push still goes (List 2531).
        self.write_mac_block(state, "nate")
        self.assert_mac_locked_sent()

    def test_mac_locked_push_goes_when_a_record_or_setting_is_unusable(self) -> None:
        def corrupt_block(state: Path, _mac_test_conf: Path, _build_targets_conf: Path) -> None:
            _ = (state / "block.json").write_text("{not json")

        def unusable_enabled(_state: Path, _mac_test_conf: Path, build_targets_conf: Path) -> None:
            _ = write_config_fixture(build_targets_conf, "enabled.mac=maybe\n")

        def missing_settings_with_no_committed_copy(_state: Path, _mac_test_conf: Path,
                                                    build_targets_conf: Path) -> None:
            build_targets_conf.unlink()

        for fault in (corrupt_block, unusable_enabled, missing_settings_with_no_committed_copy):
            fault(*self.mac_in_use())
            with self.subTest(fault=fault.__name__):
                self.assert_mac_locked_sent()

    def test_mac_locked_push_reads_the_committed_switch_when_the_live_value_is_missing(self) -> None:
        _, _, build_targets_conf = self.mac_in_use()
        _ = write_config_fixture(build_targets_conf, "enabled.mac=off\n")
        # CONF_DIR is a Git checkout here, so conf reads the committed copy.
        for arguments in (("init", "-q"), ("add", build_targets_conf.name), ("commit", "-qm", "committed settings")):
            _ = subprocess.run(["git", "-C", str(build_targets_conf.parent), "-c", "user.name=Send test",
                                "-c", "user.email=send@example.invalid", "-c", "commit.gpgsign=false", *arguments],
                               check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS,
                               env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})

        def missing_key() -> None:
            _ = build_targets_conf.write_text("# The live file has no switch.\n")

        for fault in (missing_key, build_targets_conf.unlink):
            fault()
            with self.subTest(fault=fault.__name__):
                code, output, sent = self.mac_locked_main()
                self.assertEqual(code, 0)
                self.assertIn("SKIPPED: the Mac is off on purpose (enabled.mac=off)", output)
                sent.assert_not_called()

    def test_mac_locked_push_uses_live_history_in_a_separate_checkout(self) -> None:
        _, _, build_targets_conf = self.mac_in_use()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        live_config = root / "live"
        _ = shutil.copytree(build_targets_conf.parent, live_config)
        live_registry = live_config / build_targets_conf.name
        _ = write_config_fixture(live_registry, "enabled.mac=off\n")
        commit_config_fixture(live_registry)
        scripts_checkout = root / "scripts-checkout"
        _ = write_config_fixture(scripts_checkout / "config" / build_targets_conf.name, "enabled.mac=on\n")

        with (mock.patch.dict(os.environ), mock.patch.object(conf, "directory", return_value=live_config),
              mock.patch.object(conf, "repository_root", return_value=scripts_checkout)):
            del os.environ["CONF_DIR"]
            for missing in ("key", "file"):
                with self.subTest(missing=missing):
                    if missing == "key":
                        _ = live_registry.write_text("# The live file has no switch.\n")
                    else:
                        live_registry.unlink()
                    code, output, sent = self.mac_locked_main()
                    self.assertEqual(code, 0)
                    self.assertIn("SKIPPED: the Mac is off on purpose (enabled.mac=off)", output)
                    sent.assert_not_called()

    def test_mac_locked_forward_to_natedev_asks_only_on_the_delivering_host(self) -> None:
        _, _, build_targets_conf = self.mac_in_use()
        _ = write_config_fixture(build_targets_conf, "enabled.mac=off\n")
        code, output, sent = self.mac_locked_main("hana", "--machine", "natedev")
        self.assertEqual(code, 0)
        self.assertIn("SENT: to the user", output)
        sent.assert_called_once()
        # The forward sends --self-clearing, so no host adds the off-check; the sender keeps its own check.
        self.assertEqual(cast(send.Options, sent.call_args.args[0]).clears_when, "true")
        self.assert_mac_locked_not_sent()

    def test_mac_locked_skip_on_natedev_is_a_confirmed_skip_on_the_mac(self) -> None:
        _, _, build_targets_conf = self.mac_in_use()
        _ = write_config_fixture(build_targets_conf, "enabled.mac=off\n")
        code, output, _ = self.mac_locked_main()
        options = send.parse(["--machine", "natedev", "--to", "user", "--text-id", "mac.locked",
                              "--value", "sender=hana", "--value", "waiting=One unit's phase waits for 2 shots",
                              "--clears-when", "true"])
        message = send.Message("user", "hana", "Mac locked", "Details", options.key)
        with mock.patch.object(send, "run", return_value=(code, output, "")):
            result = send.remote(message, "natedev", options)
        self.assertEqual(result.outcome, "skipped")
        self.assertIsInstance(result.failure, send.NoFailedPush)
        self.assertIn("the Mac is off on purpose (enabled.mac=off)", result.detail)

    def test_a_sent_mac_locked_push_stops_when_the_user_turns_the_mac_off(self) -> None:
        _, _, build_targets_conf = self.mac_in_use()
        code, _, sent = self.mac_locked_main(clears_when="exit 1")
        self.assertEqual(code, 0)
        options = cast(send.Options, sent.call_args.args[0])
        scripts = Path(send.__file__).resolve().parents[1]
        off_check = shlex.join([str(scripts / "lib/py"), str(scripts / "mac_test/mac_test.py"), "off-on-purpose"])
        self.assertEqual(options.clears_when, f"{off_check} || /bin/sh -c 'exit 1'")
        sent_at = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)
        with (mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")),
              mock.patch.object(send, "now", return_value=sent_at)):
            self.assertEqual(send.send(options).outcome, "sent")
        [record] = self.emergencies()
        self.assertEqual(record["check"], options.clears_when)
        key = record["key"]
        name = f"{key} from hana"
        with mock.patch.object(send, "run") as channel:
            self.assertEqual(self.clear_check(sent_at + timedelta(minutes=1)), (0, [f"kept: {name}: its check exits 1"]))
        channel.assert_not_called()
        _ = write_config_fixture(build_targets_conf, "enabled.mac=off\n")
        with (mock.patch.object(send, "run", return_value=(0, "pushover: cancelled 1\n", "")),
              mock.patch.object(silence, "drop", return_value=0)):
            code, lines = self.clear_check(sent_at + timedelta(minutes=2))
        self.assertEqual(code, 0)
        self.assertEqual(lines, [f"retired: {name}: its check passed;"
                                 + f" cancelled: the emergency push for {key} stopped"])
        self.assertEqual(self.emergencies(), [])

    def test_user_delivery_wait_uses_the_review_limit_locally_and_across_machines(self) -> None:
        arguments = ["--to", "user", "--from", "script", "--summary", "Build choice",
                     "--action", "Choose retry.", "--text", "The build stopped."]
        with mock.patch.object(review, "review_timeout_seconds", return_value=90):
            for extra, expected in (([], 205), (["--timeout", "5"], 205),
                                    (["--timeout", "250"], 250), (["--machine", "natedev"], 298)):
                with self.subTest(extra=extra), mock.patch.object(send, "run", return_value=(0, "SENT: to the user\n", "")) as run:
                    self.assertEqual(send.send(local_options([*arguments, *extra])).outcome, "sent")
                self.assertEqual(run.call_args.args[2], expected)
                if "--machine" in extra:
                    self.assertIn("--timeout 205", cast(list[str], run.call_args.args[0])[-1])
            with mock.patch.object(send, "relay", return_value=send.Result("sent", "fake")) as relay, \
                    mock.patch.object(postmaster, "attempt", return_value=postmaster.RelayRequired("absent", 0.0)):
                _ = self.send("--text", "body")
            self.assertEqual(relay.call_args.args[1], 40)

    def test_a_remote_send_to_the_user_carries_its_need(self) -> None:
        commands: list[list[str]] = []

        def remote_run(command: list[str], stdin: str, timeout: float) -> tuple[int | None, str, str]:
            del stdin, timeout
            commands.append(command)
            return 0, "SENT: to the user\n", ""

        with mock.patch.object(send, "run", remote_run):
            result = send.send(local_options(["--to", "user", "--summary", "mac: login", "--need", "decision",
                                           "--action", "log in", "--machine", "natedev", "--text", "hi"]))
        self.assertEqual(result, send.Result("sent", "on natedev: to the user"))
        self.assertIn("--need decision", commands[0][-1])
        self.assertIn("--here", commands[0][-1])
        self.assertIn("action=log in", commands[0][-1])

    def test_pushover_refusal_exits_2_and_keeps_nothing(self) -> None:
        cases = (
            (["--to", "user", "--from", "test", "--summary", "natedev: disk", "--no-action", "--text", "full"],
             "priority 2 requires --action"),
            (["--to", "user", "--user-asked", "--text-id", "nixos.ups_replace_battery"],
             "--user-asked requires --text-id nate.adhoc"),
        )
        for index, (arguments, reason) in enumerate(cases):
            refused = f"pushover: {REFUSED_BEFORE_SENDING}: {reason}"
            output = io.StringIO()
            with (self.subTest(reason=reason), mock.patch.object(send, "run", return_value=(2, "", refused)),
                  redirect_stdout(output)):
                code = registered_main(arguments)
            self.assertEqual(code, 2)
            self.assertEqual(output.getvalue(), f"REFUSED: {refused}\n")
            self.assertEqual(send.pending("user"), "")
            self.assertEqual(self.log()[index]["outcome"], "refused")

    def test_pushover_exit_2_for_missing_keys_is_failed(self) -> None:
        keys_missing = "pushover: PUSHOVER_USER and PUSHOVER_TOKEN must both be set in /missing/env"
        output = io.StringIO()
        arguments = ["--to", "user", "--from", "test", "--summary", "news", "--no-action", "--text", "done"]
        with mock.patch.object(send, "run", return_value=(2, "", keys_missing)), redirect_stdout(output):
            code = registered_main(arguments)
        self.assertEqual(code, 3)
        self.assertEqual(output.getvalue(), f"FAILED: the user was not reached: {keys_missing} {send.UNREVIEWED_FALLBACK}\n")
        self.assertEqual(send.pending("user"), "")
        self.assertEqual(self.log()[0]["outcome"], "failed")

    def test_auto_mode_refusal_opens_its_case_and_sends_no_push(self) -> None:
        # List 659: a refused command sends no phone notice. List 5663: a stopped session tells its showrunner, not nate.
        _ = (self.root / "sessions/123.json").write_text(json.dumps({"sessionId": "writer-id", "name": "cargo-liner-style"}))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CLAUDE_PID": "123"})))
        options = local_options(self.auto_mode_arguments(waits="its build waits", rule="Bash(git push:*)"))
        self.assertEqual(options.summary, "modules: 2 commands refused")
        self.assertEqual(options.sender, "cargo-liner-style")
        self.assertEqual(options.need, "note")
        self.assertIsInstance(options.action, NoActionRequired)
        self.assertEqual(send.template_values(options)["rule"], "Bash(git push:*)")
        with (mock.patch.object(send, "run", side_effect=AssertionError("pushed")),
              mock.patch.object(send, "user", side_effect=AssertionError("pushed"))):
            result = send.send(options)
        self.assertEqual(result, send.Result("skipped", send.AUTO_MODE_RECORDED))
        self.assertIn("send the block to your showrunner with send.py --urgent", result.detail)
        self.assertNotIn(send.NEEDS_GO_CALL, result.detail)
        # The case names the stopped session, not the sender, and each command in full. No alert went out, so it has no key.
        self.assertEqual(self.cases, [rca.Report("modules", "natedev", "auto_mode", ("assign.sh --role implement --to modules-impl", "review.sh --to modules-test"),
                                                 waits="Its build waits", source="cargo-liner-style")])
        for arguments in (self.auto_mode_arguments("--value", "sender=someone"), self.auto_mode_arguments("--from", "someone"),
                          self.auto_mode_arguments("--machine", "mac"), self.auto_mode_arguments(commands=()),
                          self.auto_mode_arguments(commands=("assign.sh", " ")), self.auto_mode_arguments(count="2"),
                          self.auto_mode_arguments(does="dispatch the writer"), self.auto_mode_arguments(colour="red"),
                          self.auto_mode_arguments("--value", "waits=twice"), self.auto_mode_arguments("--need", "blocked"),
                          self.auto_mode_arguments("--need", "decision"),
                          self.auto_mode_arguments("--clears-when", "true", "--need", "blocked")):
            with self.subTest(arguments=arguments), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                _ = send.parse(arguments)
        with mock.patch.dict(os.environ, {"CLAUDE_PID": ""}), redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit):
            _ = send.parse(["--here", *self.auto_mode_arguments()])
        self.assertIn("no session record", errors.getvalue())

    def test_a_refusal_finishes_with_its_case_retained_when_owner_delivery_is_unavailable(self) -> None:
        self.writer_session()
        options = local_options(self.auto_mode_arguments())
        with (mock.patch.object(send, "run", side_effect=AssertionError("pushed")),
              mock.patch.object(rca, "open_case", wraps=REAL_OPEN_CASE),
              mock.patch.object(rca, "STATE", self.root / "rca"),
              mock.patch.object(rca, "tell_owner", side_effect=AssertionError("owner unavailable")) as owner):
            result = send.send(options)
            self.assertEqual(result.outcome, "skipped")
            owner.assert_not_called()
            cases = rca.cases()
            self.assertEqual(len(cases), 1)
            self.assertFalse(cases[0].get("owner_told", True))
            self.assertEqual(cases[0]["alert_key"], "")

    def test_auto_mode_gives_rca_the_full_text_of_long_commands(self) -> None:
        self.writer_session()
        exact, long = "a" * 90, "cargo test --workspace --all-features " + "b" * 60
        options = local_options(self.auto_mode_arguments(commands=(exact, long)))
        self.assertEqual(options.summary, "modules: 2 commands refused")
        self.assertEqual(send.send(options).outcome, "skipped")
        self.assertEqual(self.cases[0].commands, (exact, long))

    def test_auto_mode_waits_says_what_waits_and_gives_no_instruction(self) -> None:
        self.writer_session()
        # The tile push gave a second action in a second session.
        tile = "Type ! kill -TERM -3137969 -3138422 in the cargo-liner session."
        for waits in (tile, "The build waits; type: /resume", "The merge waits in the cargo-liner pane"):
            with self.subTest(waits=waits), redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit):
                _ = send.parse(self.auto_mode_arguments(session="tile", commands=("cargo test -p tile",), waits=waits))
            self.assertIn("waits says only what waits", errors.getvalue())
        for waits, normalized in (
            ("The merge waits for them..", "The merge waits for them"),
            ("Type\nchecking for the modules build waits for the refused commands.",
             "Type checking for the modules build waits for the refused commands"),
        ):
            with self.subTest(waits=waits):
                options = local_options(self.auto_mode_arguments(waits=waits))
                self.assertEqual(send.template_values(options)["waits"], normalized)
                self.assertEqual(options.summary, "modules: 2 commands refused")
                self.assertEqual(options.text, normalized)

    def test_a_registered_value_that_gives_a_second_action_is_refused(self) -> None:
        self.writer_session()
        arguments = ["--to", "user", "--text-id", "alert.decision", "--value", "sender=writer",
                     "--value", "title=Trunk waits", "--value", "action=Choose the next step in the trunk pane",
                     "--value", "body=Then type /resume in the cargo-liner session"]
        with redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit):
            _ = send.parse(arguments)
        self.assertIn('alert.decision gives a second action: the body says to type "/resume"', errors.getvalue())
        self.assertIn("the body names the cargo-liner pane or session", errors.getvalue())
        item = self.needs_go_item()
        _ = self.add_needs_go_ask(item, what="Check the files. Then type /resume in the cargo-liner session")
        with (mock.patch.object(pushover, "http_post", side_effect=AssertionError("posted")) as post,
              mock.patch.object(send, "run", side_effect=self.go_channel(post)), redirect_stdout(io.StringIO()) as output):
            self.assertEqual(registered_main(["--here", *self.needs_go_arguments()]), 2)
        self.assertIn('session.needs_go gives a second action: the Go ask says to type "/resume"', output.getvalue())
        post.assert_not_called()

    def test_only_auto_mode_takes_a_repeated_command_value(self) -> None:
        for arguments in (["--to", "user", "--text-id", "nate.adhoc", "--value", "command=a", "--value", "command=b"],
                          self.needs_go_arguments("--value", "command=a", "--value", "command=b")):
            with self.subTest(arguments=arguments), redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit):
                _ = send.parse(arguments)
            self.assertIn("--value needs distinct key=value pairs", errors.getvalue())

    def test_sender_and_session_values_lose_the_unit_suffix_but_free_text_keeps_per_unit(self) -> None:
        _ = (self.root / "sessions/123.json").write_text(json.dumps({"sessionId": "writer-id", "name": "cargo-liner"}))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CLAUDE_PID": "123"})))
        options = local_options(self.auto_mode_arguments(session="types", commands=("save_counts.py --per-unit",),
                                                         waits="The trunk plan waits for it"))
        self.assertEqual(options.summary, "types: 1 command refused")
        self.assertEqual(options.sender, "cargo-liner")
        self.assertEqual(send.refusal_report(options).commands, ("save_counts.py --per-unit",))

    def test_a_free_text_auto_mode_refusal_is_held_with_the_record_call_and_the_showrunner_step(self) -> None:
        self.writer_session()
        for title, text in (("types: auto mode stopped", "It waits."), ("Build stopped", "Auto-mode DENIED two commands in types.")):
            with (self.subTest(title=title), mock.patch.object(send, "run", side_effect=AssertionError("pushed")),
                  redirect_stdout(io.StringIO()) as output):
                code = registered_main(["--here", "--to", "user", "--summary", title, "--need", "decision",
                                  "--action", "Approve in the types pane", "--key", "auto", "--repeat-minutes", "30",
                                  "--text", text])
            self.assertEqual(code, 4)
            self.assertTrue(output.getvalue().startswith("HELD: not sent: an auto-mode refusal sends no push."))
            self.assertIn("--text-id auto_mode.refused --value session=<session>", output.getvalue())
            self.assertIn("send the block to your showrunner with send.py --urgent", output.getvalue())
            self.assertNotIn("Then send the template with the item number.", output.getvalue())
            self.assertFalse(self.failure_marker().exists())
            self.assertEqual(self.log()[-1]["outcome"], "held")
        # The hold claims no repeat window: the record of the refusal and a later plain push both go on.
        _ = (self.root / "sessions/123.json").write_text(json.dumps({"sessionId": "writer-id", "name": "types"}))
        self.assertEqual(send.send(local_options([*self.auto_mode_arguments(), "--key", "auto", "--repeat-minutes", "30"])).outcome,
                         "skipped")
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")):
            self.assertEqual(send.send(local_options(self.user_arguments("--key", "plain"))).outcome, "sent")

    def test_free_text_auto_mode_refusal_is_held_without_an_action(self) -> None:
        for title, body in (("Build status", "Auto mode refused a command."),
                            ("Auto mode", "The session refused a command.")):
            with self.subTest(title=title):
                options = send.parse(["--here", "--to", "user", "--no-action", "--summary", title, "--text", body])
                self.assertEqual(options.text_id, "")
                self.assertIsInstance(options.action, NoActionRequired)
                self.assertEqual(send.wrong_template(options, f"{title}\n{body}"), send.AUTO_MODE_HELD)

    def test_help_lists_the_auto_mode_record_and_the_showrunner_step(self) -> None:
        with redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
            _ = send.parse(["--help"])
        self.assertIn("auto_mode.refused: auto mode refused a command. send.py opens its root cause case and sends no push: "
                      + "a session that continues its work sends the user nothing.", output.getvalue())
        self.assertIn("If the refused step stops work, send the block to your showrunner with send.py --urgent. "
                      + "A refusal sends no push, and no session.needs_go.", output.getvalue())
        self.assertIn("quota.paid_credits: an account now spends paid credits; a script with no Claude session names itself with --from.", output.getvalue())
        self.assertIn("quota.paid_credits_queued: an account now spends paid credits and the user queued a workers move;", output.getvalue())
        self.assertIn("session.needs_go: a session waits for a Go on a List item.", output.getvalue())
        self.assertIn('the_list.py ask "L<item number>" --kind go', output.getvalue())
        self.assertIn('--text-id session.needs_go --value "session=<session>" --value "item=<item number>"', output.getvalue())
        self.assertIn("Then send session.needs_go with the List item number.", output.getvalue())
        self.assertNotIn("permission.rca_started:", output.getvalue())
        self.assertNotIn("permission.rca_fixed:", output.getvalue())
        self.assertNotIn("session.needs_go: a session is stopped until the user types a go in its pane.", output.getvalue())

    def test_needs_go_template_takes_its_sender_from_this_session(self) -> None:
        _ = (self.root / "sessions/123.json").write_text(json.dumps({"sessionId": "writer-id", "name": "natedev"}))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CLAUDE_PID": "123"})))
        options = local_options(self.needs_go_arguments())
        self.assertEqual(options.summary, "trunk waits for your go")
        self.assertEqual(options.sender, "natedev")
        self.assertEqual(options.need, "decision")
        self.assertEqual(options.action, ActionRequired("Press Go on List item 412:"))
        self.assertEqual(options.text, "Session: trunk\n")
        item = self.needs_go_item()
        post = mock.Mock(side_effect=AssertionError("posted"))
        item_path = list_records.folder(item.producer) / f"{item.id}.md"
        for case, expected, recovery in (
            ("no ask", "List item 412 has no open Go ask that shows a box", True),
            ("approval", "List item 412 has no open Go ask that shows a box", True),
            ("target missing", "List item 412 has no open Go ask that shows a box", True),
            ("read failed", f"Cannot read List record {item_path}: access denied", False),
        ):
            if case == "approval":
                _ = self.add_needs_go_ask(item, kind=list_records.AskKind.APPROVAL)
            elif case == "target missing":
                _ = self.add_needs_go_ask(item, target="removed-target")
            with (self.subTest(case=case), mock.patch.object(send, "run", side_effect=self.go_channel(post)),
                  mock.patch.object(list_records, "load", wraps=list_records.load) as read,
                  redirect_stdout(io.StringIO()) as output):
                if case == "read failed":
                    read.side_effect = PermissionError("access denied")
                self.assertEqual(registered_main(["--here", *self.needs_go_arguments()]), 2)
                self.assertTrue(output.getvalue().startswith("REFUSED: "))
                self.assertIn(expected, output.getvalue())
                self.assertEqual('the_list.py ask "L412" --kind go' in output.getvalue(), recovery)
                post.assert_not_called()
        _ = self.add_needs_go_ask(item)
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as run:
            self.assertEqual(send.send(options).outcome, "sent")
        command = cast(list[str], run.call_args.args[0])
        self.assertEqual(command[command.index("--text-id") + 1], "session.needs_go")
        self.assertIn("sender=natedev", command)
        self.assertIn("item=412", command)
        self.assertFalse(any(value.startswith("what=") for value in command))
        for arguments in (self.needs_go_arguments("--value", "sender=someone"), self.needs_go_arguments("--from", "someone"),
                          self.needs_go_arguments("--machine", "mac"), self.needs_go_arguments(colour="red"),
                          self.needs_go_arguments(item="L412"), self.needs_go_arguments(what="Archive the logs")):
            with self.subTest(arguments=arguments), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                _ = send.parse(arguments)
        with mock.patch.dict(os.environ, {"CLAUDE_PID": ""}), redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit):
            _ = send.parse(["--here", *self.needs_go_arguments()])
        self.assertIn("no session record", errors.getvalue())

    def test_a_free_text_push_that_asks_for_a_go_is_held_with_the_template_call(self) -> None:
        self.writer_session()
        for title, text, action in (("trunk waits", "Steps 130 and 140 clash.", "In the trunk pane, type: Go: remove arrange_jacks/"),
                                    ("trunk stopped", "It does no work until you type the go.", "Answer in the trunk pane"),
                                    ("trunk waits for your go", "Steps 130 and 140 clash.", "Answer in the trunk pane"),
                                    ("trunk waits", "Steps 130 and 140 clash.", "Press Go on List item 412"),
                                    ("trunk waits", "Steps 130 and 140 clash.", "Tap Go on List item 412"),
                                    ("trunk waits", "Steps 130 and 140 clash.", "Click Go on List item 412"),
                                    ("trunk waits", "Steps 130 and 140 clash.", "Press the Go button on List item 412")):
            with (self.subTest(title=title, text=text), mock.patch.object(send, "run", side_effect=AssertionError("pushed")),
                  redirect_stdout(io.StringIO()) as output):
                code = registered_main(["--here", "--to", "user", "--summary", title, "--need", "decision",
                                  "--action", action, "--key", "go", "--repeat-minutes", "30", "--text", text])
            self.assertEqual(code, 4)
            self.assertTrue(output.getvalue().startswith("HELD: not sent: this push asks for a Go."))
            self.assertIn('Open the ask first with ', output.getvalue())
            self.assertIn('the_list.py ask "L<item number>" --kind go', output.getvalue())
            self.assertIn('--text-id session.needs_go --value "session=<session>" --value "item=<item number>"', output.getvalue())
            self.assertFalse(self.failure_marker().exists())
            self.assertEqual(self.log()[-1]["outcome"], "held")
        # The hold claims no repeat window: the resend with the template goes out.
        item = self.needs_go_item()
        _ = self.add_needs_go_ask(item)
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")):
            self.assertEqual(send.send(local_options([*self.needs_go_arguments(), "--key", "go", "--repeat-minutes", "30"])).outcome,
                             "sent")

    def test_nate_adhoc_uses_free_text_template_holds(self) -> None:
        for description, expected in (("Codex workers now spend paid credits.", send.PAID_CREDITS_HELD),
                                      ("The trunk session waits for your go.", send.NEEDS_GO_HELD)):
            with self.subTest(description=description):
                options = local_options(["--to", "user", "--text-id", "nate.adhoc", "--value", "sender=writer",
                                         "--value", "title=work stopped", "--value", f"description={description}"])
                self.assertEqual(send.wrong_template(options, description), expected)
                self.assertIsNone(send.wrong_template(options._replace(text_id="quota.paid_credits"), description))
                self.assertIsNone(send.wrong_template(options._replace(user_asked=True), description))

    def test_paid_credits_template_takes_its_sender_from_this_session_else_the_script_name(self) -> None:
        _ = (self.root / "sessions/123.json").write_text(json.dumps({"sessionId": "writer-id", "name": "natedev"}))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CLAUDE_PID": "123"})))
        _ = self.enterContext(mock.patch("scripts.whoami.agent_accounts.codex_credit_accounts",
                                         return_value=frozenset({"codex2"})))
        # The session record wins over a name the caller gives.
        options = local_options(self.paid_credits_arguments("--value", "sender=quota_alert"))
        self.assertEqual(options.summary, "codex2 now spends paid credits: 25,345 left")
        self.assertEqual(options.need, "decision")
        self.assertIn("sender=natedev", options.values)
        self.assertEqual(options.action, ActionRequired(
            "To stop it, run in a natedev Claude session: /tune accounts codex_credit_accounts none"))
        self.assertEqual(options.text, "")
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as run:
            self.assertEqual(send.send(options).outcome, "sent")
        command = cast(list[str], run.call_args.args[0])
        self.assertEqual(command[command.index("--text-id") + 1], "quota.paid_credits")
        self.assertIn("sender=natedev", command)
        with mock.patch.dict(os.environ, {"CLAUDE_PID": ""}):
            script = local_options(self.paid_credits_arguments("--from", "quota_alert"))
            self.assertEqual(script.summary, "codex2 now spends paid credits: 25,345 left")
            self.assertEqual(local_options(self.paid_credits_arguments("--value", "sender=quota_alert")).summary,
                             "codex2 now spends paid credits: 25,345 left")
            with redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit):
                _ = local_options(self.paid_credits_arguments())
            self.assertIn("needs a sender", errors.getvalue())

    def test_paid_credits_queued_template_fills_its_sender_as_the_paid_credits_one_does(self) -> None:
        values = {"account": "codex2", "machine": "natedev", "credits": "25,345", "refill": "Tue 10-27 02:33 AST"}
        arguments = ["--to", "user", "--text-id", "quota.paid_credits_queued",
                     *(item for key, value in values.items() for item in ("--value", f"{key}={value}"))]
        _ = (self.root / "sessions/123.json").write_text(json.dumps({"sessionId": "writer-id", "name": "natedev"}))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CLAUDE_PID": "123"})))
        _ = self.enterContext(mock.patch("scripts.whoami.agent_accounts.codex_credit_accounts",
                                         return_value=frozenset({"codex2"})))
        options = local_options([*arguments, "--value", "sender=quota_alert"])
        self.assertEqual(options.summary, "codex2 uses credits until move: 25,345 left")
        self.assertEqual(options.need, "decision")
        self.assertEqual(options.action, ActionRequired(
            "To stop it, run in a natedev Claude session: /tune accounts codex_credit_accounts none"))
        self.assertEqual(options.text, "")
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as run:
            self.assertEqual(send.send(options).outcome, "sent")
        command = cast(list[str], run.call_args.args[0])
        self.assertEqual(command[command.index("--text-id") + 1], "quota.paid_credits_queued")
        self.assertIn("sender=natedev", command)
        with mock.patch.dict(os.environ, {"CLAUDE_PID": ""}):
            self.assertEqual(local_options([*arguments, "--from", "quota_alert"]).summary,
                             "codex2 uses credits until move: 25,345 left")
            with redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit):
                _ = local_options(arguments)
            self.assertIn("quota.paid_credits_queued needs a sender", errors.getvalue())

    def test_a_free_text_paid_credit_push_is_held_with_the_template_call(self) -> None:
        self.writer_session()
        _ = self.enterContext(mock.patch("scripts.whoami.agent_accounts.codex_credit_accounts",
                                         return_value=frozenset({"codex2"})))
        for title, text, action in (("codex2 now spends paid credits", "It refills Tue.", "Choose in natedev terminal."),
                                    ("Codex workers", "They spend credits now.", "Remove codex2 from codex_credit_accounts"),
                                    ("Codex workers", "They now use Paid-Credit time.", "Choose in natedev terminal.")):
            with (self.subTest(title=title, text=text), mock.patch.object(send, "run", side_effect=AssertionError("pushed")),
                  redirect_stdout(io.StringIO()) as output):
                code = registered_main(["--here", "--to", "user", "--summary", title, "--need", "decision",
                                  "--action", action, "--key", "credits", "--repeat-minutes", "30", "--text", text])
            self.assertEqual(code, 4)
            self.assertTrue(output.getvalue().startswith("HELD: not sent: this push reports paid credit use."))
            self.assertIn("--text-id quota.paid_credits --value account=<account>", output.getvalue())
            self.assertIn("When a workers move is queued, send quota.paid_credits_queued:", output.getvalue())
            self.assertIn("--text-id quota.paid_credits_queued --value account=<account>", output.getvalue())
            self.assertFalse(self.failure_marker().exists())
            self.assertEqual(self.log()[-1]["outcome"], "held")
        # The hold claims no repeat window, and registered pushes about credits are not held.
        with mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")):
            self.assertEqual(send.send(local_options(
                [*self.paid_credits_arguments(), "--key", "credits", "--repeat-minutes", "30"])).outcome, "sent")
            self.assertEqual(send.send(local_options(
                ["--to", "user", "--text-id", "quota.codex_credits_forecast", "--value", "account=codex1",
                 "--value", "forecast=Workers used 120 paid credits.", "--value", "destination=", "--value", "horizon=x"])).outcome,
                "sent")

    def test_cancelled_user_revision_reports_replaced_locally_and_remotely_without_a_fallback(self) -> None:
        self.writer_session()
        reason = "a newer version replaced this push; nothing was sent"
        for extra, code, reply, detail in (([], 5, "pushover: replaced: " + reason + "\n", reason),
                                          (["--machine", "natedev"], 0, "REPLACED: " + reason + "\n",
                                           "on natedev: " + reason)):
            with (self.subTest(extra=extra), mock.patch.object(send, "run", return_value=(code, reply, "")),
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(registered_main([*([] if extra else ["--here"]), *self.user_arguments(*extra)]), 0)
            self.assertEqual(output.getvalue(), "REPLACED: " + detail + "\n")
            self.assertEqual(errors.getvalue(), "")
            self.assertFalse(self.failure_marker().exists())
            self.assertEqual(self.log()[-1]["outcome"], "replaced")
        self.assertEqual(send.pending("user"), "")

    def test_a_push_kept_during_silence_reports_kept_locally_and_remotely_without_a_fallback(self) -> None:
        self.writer_session()
        detail = "for the user: silence until 07:00 EDT; it goes out when silence ends"
        for extra, reply, printed in (([], 'pushover: reviewed JSON: {}\npushover: kept: silence until 07:00 EDT\n', "KEPT: " + detail),
                                      (["--machine", "natedev"], "KEPT: " + detail + "\n", "KEPT: on natedev: " + detail)):
            with (self.subTest(extra=extra), mock.patch.object(send, "run", return_value=(0, reply, "")),
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(registered_main([*([] if extra else ["--here"]), *self.user_arguments(*extra)]), 0)
            self.assertEqual(output.getvalue(), printed + "\n")
            self.assertEqual(errors.getvalue(), "")
            self.assertFalse(self.failure_marker().exists())
            self.assertEqual(self.log()[-1]["outcome"], "kept")

    def test_only_a_named_session_without_from_is_answerable(self) -> None:
        self.writer_session()
        for extra, expected in (([], True), (["--from", "script"], False), (["--from", "script", "--answerable"], True)):
            with self.subTest(extra=extra), mock.patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as run:
                self.assertEqual(send.send(local_options(self.user_arguments(*extra))).outcome, "sent")
            self.assertEqual("--answerable" in run.call_args.args[0], expected)
        self.writer_session(named=False)
        with mock.patch.object(send, "run", return_value=(0, "", "")) as run:
            _ = send.send(local_options(self.user_arguments()))
        self.assertNotIn("--answerable", cast(list[str], run.call_args.args[0]))
        with mock.patch.dict(os.environ, {"CLAUDE_PID": ""}), mock.patch.object(send, "run", return_value=(0, "", "")) as run:
            _ = send.send(local_options(self.user_arguments()))
        self.assertNotIn("--answerable", cast(list[str], run.call_args.args[0]))
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            _ = send.parse(["--to", "agent", "--answerable", "--text", "body"])

    def test_held_questions_and_rewritten_text_are_printed_without_truncation(self) -> None:
        questions = "pushover: held for review: answer these within 5 minutes:\n1. " + "Which build? " * 40 + "\n2. Which terminal?"
        rewritten = "Build decision\nAction: Choose in natedev terminal.\n" + "Details. " * 80 + "\nLast line.\n\n"
        for code, out, err, expected in (
            (4, "", questions + "\n", "HELD: " + questions + "\n"),
            (0, "pushover: sent\npushover: sent as rewritten:\n" + rewritten + "\n", "",
             "SENT: to the user, rewritten:\n" + rewritten + "\n"),
        ):
            with self.subTest(code=code), mock.patch.object(send, "run", return_value=(code, out, err)), redirect_stdout(io.StringIO()) as printed:
                self.assertEqual(registered_main(["--here", *self.user_arguments("--from", "script")]), code)
            self.assertEqual(printed.getvalue(), expected)
            self.assertFalse(self.failure_marker().exists())

    def test_reviewed_failure_keeps_session_before_action_locally_and_remotely(self) -> None:
        original = send.FailedPush("Owner is blocked", ActionRequired("stop Owner"), "Reason: waiting.")
        record = {"title": original.title, "action": "stop Owner", "body": original.body, "session": "Owner", "reviewed": True}
        for prefix, remote_record in (("pushover: reviewed JSON: ", False), ("send.py: failed push JSON: ", True)):
            with self.subTest(remote=remote_record):
                failed = send.reviewed_failure(prefix + json.dumps(record), original, prefix=prefix, remote_record=remote_record)
                self.assertEqual(failed.message, "Session: Owner\nAction: stop Owner\nReason: waiting.")

    def test_catalog_session_is_kept_when_delivery_fails_before_review(self) -> None:
        from scripts.notify import push_texts
        entry = push_texts.PushText("test", "shutdown", "decision", "Owner is blocked",
            push_texts.ActionTemplate("stop Owner"), "Reason: waiting.",
            (push_texts.PushExample("typical", {}),), purpose="Test.", session=push_texts.SessionTemplate("Owner"))
        with mock.patch.object(push_texts, "catalog", return_value=(entry,)), mock.patch.object(send, "run", return_value=(1, "", "offline")):
            result = send.send(local_options(["--to", "user", "--text-id", "test"]))
        self.assertIsInstance(result.failure, send.FailedPush)
        assert isinstance(result.failure, send.FailedPush)
        self.assertEqual(result.failure.message, "Session: Owner\nAction: stop Owner\nReason: waiting.")

    def test_every_user_failure_keeps_the_reviewed_text_for_this_session(self) -> None:
        self.writer_session()
        reviewed = {"title": "Retry needs your choice", "action": "Choose retry.\nUse natedev.", "body": "The build stopped.\nChoose retry or stop."}
        stdout = "pushover: reviewed JSON: " + json.dumps(reviewed) + "\n"
        expected_message = "Action: Choose retry.\nUse natedev.\nThe build stopped.\nChoose retry or stop."
        for code in (1, 2, None):
            with self.subTest(code=code), mock.patch.object(send, "run", return_value=(code, stdout, "post unavailable")), mock.patch.object(time, "time", return_value=1234567890.0):
                result = send.send(local_options(self.user_arguments()))
            self.assertEqual(result.outcome, "failed")
            self.assertTrue(result.detail.endswith(send.UNREVIEWED_FALLBACK))
            self.assertEqual(send.as_dict(send.loads(self.failure_marker().read_text()))["fallback"],
                             "Title: Retry needs your choice\n" + expected_message + "\n\nSent by: Build writer · Template: alert.decision")
            marker = send.as_dict(send.loads(self.failure_marker().read_text()))
            self.assertIs(marker["reviewed"], True)
            self.assertEqual(marker["need"], "note")
            self.assertEqual((marker["title"], marker["action"], marker["body"], marker["message"]),
                             (reviewed["title"], reviewed["action"], reviewed["body"], expected_message))
            self.assertEqual(marker["time"], 1234567890.0)
            self.failure_marker().unlink()
        with mock.patch.object(send, "run", return_value=(None, "", "")):
            result = send.send(local_options(self.user_arguments()))
        self.assertTrue(result.detail.endswith(send.UNREVIEWED_FALLBACK))
        self.assertIs(send.as_dict(send.loads(self.failure_marker().read_text()))["reviewed"], False)

    def test_refusals_and_non_session_failures_write_no_marker(self) -> None:
        self.writer_session()
        with mock.patch.object(send, "run", return_value=(2, "", "pushover: refused before sending: invalid action")):
            self.assertEqual(send.send(local_options(self.user_arguments())).outcome, "refused")
        self.assertFalse(self.failure_marker().exists())
        with mock.patch.dict(os.environ, {"CLAUDE_PID": ""}), mock.patch.object(send, "run", return_value=(1, "", "failed")):
            self.assertEqual(send.send(local_options(self.user_arguments())).outcome, "failed")
        self.assertFalse(self.failure_marker().exists())

    def test_unreviewed_failures_never_offer_fallback_locally_or_remotely(self) -> None:
        self.writer_session()
        for remote in (False, True):
            for need in ("note", "decision", "blocked"):
                for code in (1, None):
                    extra = ["--need", need, *(["--self-clearing"] if need == "blocked" else []),
                             *(["--machine", "natedev"] if remote else ["--here"])]
                    with (self.subTest(remote=remote, need=need, code=code),
                          mock.patch.object(send, "run", return_value=(code, "", "delivery unavailable")),
                          redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                        self.assertEqual(registered_main(self.user_arguments(*extra)), 3)
                    if remote and code is None:
                        self.assertEqual(self.log()[-1]["outcome"], "unconfirmed")
                    marker = send.as_dict(send.loads(self.failure_marker().read_text()))
                    self.assertIs(marker["reviewed"], False)
                    self.assertEqual(marker["need"], need)
                    self.assertNotIn("fallback text:", output.getvalue())
                    self.assertIn(send.UNREVIEWED_FALLBACK, output.getvalue())
                    transport = send.as_dict(send.loads(errors.getvalue().split("send.py: failed push JSON: ")[1]))
                    self.assertIs(transport["reviewed"], False)
                    self.assertEqual(transport["need"], need)

    def test_remote_failure_preserves_review_status_instead_of_assuming_json_means_reviewed(self) -> None:
        self.writer_session()
        for reviewed in (False, True):
            record: send.FailedPushTransportRecord = {"title": "Reviewed choice", "action": "Choose retry.",
                "body": "The build stopped.", "reviewed": reviewed, "need": "decision"}
            with (self.subTest(reviewed=reviewed),
                  mock.patch.object(send, "run", return_value=(3, "FAILED: post failed\n",
                    "send.py: failed push JSON: " + json.dumps(record))),
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(registered_main(self.user_arguments("--machine", "natedev", "--need", "decision")), 3)
            marker = send.as_dict(send.loads(self.failure_marker().read_text()))
            self.assertIs(marker["reviewed"], reviewed)
            self.assertEqual(marker["need"], "decision")
            self.assertNotIn("fallback text:", output.getvalue())
            transport = send.as_dict(send.loads(errors.getvalue().split("send.py: failed push JSON: ")[1]))
            self.assertIs(transport["reviewed"], reviewed)

    def test_remote_reviewed_failure_retains_metadata_when_stdout_header_is_lost(self) -> None:
        self.writer_session()
        for need in ("note", "decision", "blocked"):
            record: send.FailedPushTransportRecord = {"title": "Reviewed choice", "action": "Choose retry.",
                "body": "The reviewed build stopped.", "reviewed": True, "need": need,
                "held_source": "writer source", "held_identity": "original-hold-hash"}
            with (self.subTest(need=need), mock.patch.object(send, "run", return_value=(255, "",
                  "send.py: failed push JSON: " + json.dumps(record))),
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(registered_main(self.user_arguments("--machine", "natedev", "--need", "decision")), 3)
            marker = send.as_dict(send.loads(self.failure_marker().read_text()))
            self.assertIs(marker["reviewed"], True)
            self.assertEqual(marker["need"], need)
            self.assertEqual((marker["title"], marker["action"], marker["body"]),
                             (record["title"], record["action"], record["body"]))
            self.assertEqual((marker["held_source"], marker["held_identity"], marker["held_machine"]),
                             ("writer source", "original-hold-hash", "natedev"))
            self.assertEqual("fallback text:" in output.getvalue(), need == "blocked")
            if need == "blocked":
                self.assertIn("Title: Reviewed choice\nAction: Choose retry.\nThe reviewed build stopped.", output.getvalue())
                self.assertIn("Sent by: Build writer · Template: alert.decision", output.getvalue())
                self.assertNotIn(send.UNREVIEWED_FALLBACK, output.getvalue())
            else:
                self.assertIn(send.UNREVIEWED_FALLBACK, output.getvalue())
            transport = send.as_dict(send.loads(errors.getvalue().split("send.py: failed push JSON: ")[1]))
            self.assertIs(transport["reviewed"], True)
            self.assertEqual(transport["need"], need)

    def test_invalid_review_record_does_not_authorize_original_text_as_reviewed(self) -> None:
        self.writer_session()
        for record in ("invalid JSON", '{"title":3,"body":"text"}'):
            with (self.subTest(record=record), mock.patch.object(send, "run", return_value=(1,
                  "pushover: reviewed JSON: " + record, "post failed"))):
                result = send.send(local_options(self.user_arguments()))
            self.assertTrue(result.detail.endswith(send.UNREVIEWED_FALLBACK))
            self.assertIs(send.as_dict(send.loads(self.failure_marker().read_text()))["reviewed"], False)

    def test_remote_outcomes_keep_payload_and_forward_answerability(self) -> None:
        self.writer_session()
        for header, payload, code in (
            ("HELD: answer these", "1. Which build?\n2. Which machine? " + "Details " * 60, 4),
            ("SENT: to the user, rewritten:", "Build choice\nAction: Choose.\n" + "Details " * 60 + "\n\n", 0),
            ("FAILED: post failed fallback text:", "Build stopped — Action: Choose in natedev terminal.", 3),
        ):
            with self.subTest(header=header), mock.patch.object(send, "run", return_value=(code, "remote banner\n" + header + "\n" + payload + "\n", "")) as run:
                result = send.send(send.parse(registered_arguments(self.user_arguments("--machine", "natedev", "--through-silence"))))
            if code == 3:
                self.assertEqual(result.detail, "on natedev: post failed " + send.UNREVIEWED_FALLBACK)
            else:
                self.assertEqual(result.detail, "on natedev: " + header.partition(": ")[2] + "\n" + payload)
            self.assertIn("--answerable", cast(list[str], run.call_args.args[0])[-1])
            self.assertIn("--through-silence", cast(list[str], run.call_args.args[0])[-1])
            self.assertTrue(cast(list[str], run.call_args.args[0])[-1].startswith("CLAUDE_PID= "))
            if code == 3:
                marker = send.as_dict(send.loads(self.failure_marker().read_text()))
                self.assertEqual(marker["fallback"], "Title: Build stopped\nAction: Choose in natedev terminal.\n"
                                 + "Choose whether to retry.\n\nSent by: Build writer · Template: alert.decision")
        arguments = ["--to", "user", "--machine", "natedev", "--text-id", "nate.adhoc", "--user-asked",
                     "--through-silence", "--value", "sender=writer", "--value", "title=Build passed",
                     "--value", "description=You asked to be told when the build passed."]
        with mock.patch.object(send, "run", return_value=(0, "SENT: to the user\n", "")) as run:
            self.assertEqual(send.send(send.parse(arguments)).outcome, "sent")
        forwarded = shlex.split(cast(list[str], run.call_args.args[0])[-1])
        self.assertIn("--user-asked", forwarded)
        self.assertIn("--through-silence", forwarded)
        with mock.patch.object(send, "run", return_value=(255, "", "ssh unavailable")):
            result = send.send(send.parse(registered_arguments(self.user_arguments("--machine", "natedev"))))
        self.assertIn(send.UNREVIEWED_FALLBACK, result.detail)
        self.assertTrue(self.failure_marker().exists())

    def test_remote_failure_retains_multiline_action_metadata(self) -> None:
        self.writer_session()
        record: send.FailedPushTransportRecord = {"reviewed": True, "need": "note", "title": "Build choice", "action": "Choose retry.\nUse natedev.",
                                          "body": "The build stopped.\nChoose retry or stop."}
        payload = "Build choice — Action: Choose retry. Use natedev."
        with mock.patch.object(send, "run", return_value=(3, "FAILED: post failed fallback text:\n" + payload + "\n",
                                                         "send.py: failed push JSON: " + json.dumps(record) + "\n")):
            result = send.send(send.parse(registered_arguments(self.user_arguments("--machine", "natedev"))))
        self.assertTrue(result.detail.endswith(send.UNREVIEWED_FALLBACK))
        marker = send.as_dict(send.loads(self.failure_marker().read_text()))
        self.assertEqual(marker["action"], record["action"])
        self.assertEqual(marker["body"], record["body"])
        self.assertEqual(marker["fallback"], "Title: Build choice\nAction: Choose retry.\nUse natedev.\n"
                         + "The build stopped.\nChoose retry or stop.\n\nSent by: Build writer · Template: alert.decision")

    def test_no_action_failure_and_unwritable_marker_keep_the_refusal(self) -> None:
        self.writer_session()
        arguments = ["--to", "user", "--summary", "Update ready", "--no-action", "--text", "Update is ready."]
        reviewed = "pushover: reviewed JSON: " + json.dumps({"title": "Update ready", "action": None, "body": "Update is ready."})
        with mock.patch.object(send, "run", return_value=(1, reviewed, "post failed")):
            result = send.send(local_options(arguments))
        self.assertTrue(result.detail.endswith(send.UNREVIEWED_FALLBACK))
        marker = send.as_dict(send.loads(self.failure_marker().read_text()))
        self.assertIsNone(marker["action"])
        self.assertEqual(marker["message"], "Update is ready.")
        with (mock.patch.object(send, "run", return_value=(1, reviewed, "post failed")),
              mock.patch.object(send, "write_atomic", side_effect=OSError("state unavailable")),
              redirect_stderr(io.StringIO()) as errors):
            # The message log uses a direct append, so only the failure marker write fails.
            result = send.send(local_options(arguments))
        self.assertEqual(result.outcome, "failed")
        self.assertIn(send.UNREVIEWED_FALLBACK, result.detail)
        self.assertIn("could not write fallback marker", errors.getvalue())

    def test_remote_uses_the_first_outcome_header_and_no_far_side_marker(self) -> None:
        self.writer_session()
        options = send.parse(self.user_arguments("--from", "script", "--machine", "natedev"))
        message = send.Message("user", "script", "title", "body", None)
        with mock.patch.object(send, "run", return_value=(4, "SENT: earlier\nHELD: current\n1. Which build?\n", "")) as run:
            result = send.remote(message, "natedev", options)
        self.assertEqual(result, send.Result("failed", "ssh natedev: SENT: earlier HELD: current 1. Which build?"))
        self.assertNotIn("--answerable", cast(list[str], run.call_args.args[0])[-1])
        with mock.patch.dict(os.environ, {"CLAUDE_PID": ""}), mock.patch.object(send, "run", return_value=(1, "", "post failed")):
            _ = send.send(local_options(self.user_arguments("--from", "script")))
        self.assertFalse(self.failure_marker().exists())

    def test_remote_preserves_each_confirmed_outcome_and_its_payload(self) -> None:
        options = send.parse(self.user_arguments("--machine", "natedev"))
        message = send.Message("user", "script", "title", "body", None)
        cases: tuple[tuple[send_result.Outcome, int], ...] = (
            ("sent", 0), ("skipped", 0), ("kept", 0), ("replaced", 0),
            ("queued", 1), ("failed", 3), ("refused", 2), ("held", 4))
        for outcome, code in cases:
            with self.subTest(outcome=outcome), mock.patch.object(send, "run", return_value=(
                    code, outcome.upper() + ": detail\nSENT: quoted payload\n", "SEND_RECIPIENT: session:fixture\n")):
                result = send.remote(message, "natedev", options)
            self.assertEqual(result, send.Result(outcome, "on natedev: detail\nSENT: quoted payload",
                                                 send.NO_FAILED_PUSH, "session:fixture"))

    def test_peer_preserves_the_repeat_guard_hold_reason(self) -> None:
        detail = "repeat guard: copy 5 held; owner notice queued"
        with (mock.patch.object(send, "send", return_value=send.RepeatGuardHeld("held", detail)),
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
            code = send.main(["--to", "session:fixture", "--from", "worker", "--text", "Done.", "--report-recipient"])
        options = send.parse(["--to", "session:fixture", "--from", "worker", "--text", "Done.", "--machine", "natedev"])
        message = send.Message("session:fixture", "worker", "", "Done.", None)
        with mock.patch.object(send, "run", return_value=(code, output.getvalue(), errors.getvalue())):
            result = send.remote(message, "natedev", options)
        self.assertIsInstance(result, send.RepeatGuardHeld)
        self.assertEqual(result.detail, f"on natedev: {detail}")

    def test_remote_requires_a_matching_exit_and_preserves_failure_metadata(self) -> None:
        options = send.parse(self.user_arguments("--machine", "natedev"))
        message = send.Message("user", "script", "title", "body", None)
        record: send.FailedPushTransportRecord = {"reviewed": True, "need": "note", "title": "Choice",
                                                 "action": "Choose retry.", "body": "The build stopped."}
        for code, output in ((4, "SENT: earlier\nHELD: current\n1. Which build?\n"),
                             (1, "SENT: apparent delivery"), (0, "QUEUED: offline"), (0, ""),
                             (None, "SENT: interrupted")):
            with self.subTest(code=code, output=output), mock.patch.object(send, "run", return_value=(
                    code, output, "send.py: failed push JSON: " + json.dumps(record))):
                result = send.remote(message, "natedev", options)
            self.assertEqual(result.outcome, "failed")
            self.assertIn("ssh natedev:", result.detail)
            self.assertIsInstance(result.failure, send.FailedPush)
            assert isinstance(result.failure, send.FailedPush)
            self.assertEqual(result.failure.action, ActionRequired("Choose retry."))
            self.assertEqual(result.failure.body, record["body"])

    def test_fallback_keeps_the_full_registered_rendering(self) -> None:
        failed = send.FailedPush("Build stopped", ActionRequired("Choose retry.\nUse natedev."), "Full body.",
                                 reviewed=True, need="blocked", text_id="alert.blocked", sender="writer")
        self.assertTrue(failed.fallback_allowed)
        self.assertEqual(failed.text, "Title: Build stopped\nAction: Choose retry.\nUse natedev.\nFull body.\n\n"
                         + "Sent by: writer · Template: alert.blocked")
        self.assertFalse(replace(failed, text_id="").fallback_allowed)
        self.assertFalse(replace(failed, reviewed=False).fallback_allowed)
        self.assertFalse(replace(failed, held=True).fallback_allowed)
        self.assertFalse(replace(failed, need="note").fallback_allowed)

    def test_unreviewed_channel_record_never_permits_an_emergency_fallback(self) -> None:
        record = {"title": "Build stopped", "action": "Repair the disk.", "body": "The disk is full.",
                  "reviewed": False, "text_id": "alert.blocked"}
        original = send.FailedPush("Build stopped", ActionRequired("Repair the disk."), "The disk is full.",
                                   need="blocked", text_id="alert.blocked", sender="writer")
        failed = send.reviewed_failure("pushover: reviewed JSON: " + json.dumps(record), original)
        self.assertFalse(failed.reviewed)
        self.assertFalse(failed.fallback_allowed)

    def test_remote_payload_headers_never_change_the_delivery_outcome(self) -> None:
        """F002: payload text cannot become an outcome header."""
        self.writer_session()
        for header, payload, outcome, marker in (
            ("FAILED: post failed", "SENT: previous repair completed.", "failed", True),
            ("SENT: to the user, rewritten:", "FAILED: previous repair failed.", "sent", False),
        ):
            with self.subTest(outcome=outcome), mock.patch.object(send, "run", return_value=(
                    3 if marker else 0, header + "\n" + payload + "\n", "")):
                result = send.send(send.parse(registered_arguments(self.user_arguments("--machine", "natedev"))))
            self.assertEqual(result.outcome, outcome)
            self.assertIn(payload, result.detail)
            self.assertEqual(self.failure_marker().exists(), marker)
            self.failure_marker().unlink(missing_ok=True)

    def test_quoted_review_record_cannot_replace_the_first_machine_record(self) -> None:
        """F003: a quoted body record cannot replace the reviewed version."""
        self.writer_session()
        record: send.FailedPushTransportRecord = {"reviewed": True, "need": "note", "title": "Reviewed choice", "action": "Choose retry.", "body": "Real body."}
        fake = {"title": "Wrong choice", "action": "Stop.", "body": "Wrong body."}
        for prefix, remote in (("pushover: reviewed JSON: ", False), ("send.py: failed push JSON: ", True)):
            records = prefix + json.dumps(record) + "\n" + prefix + json.dumps(fake) + "\n"
            reply = (3, "FAILED: post failed\n", records) if remote else (1, records, "post failed")
            arguments = self.user_arguments("--machine", "natedev") if remote else self.user_arguments("--here")
            with self.subTest(remote=remote), mock.patch.object(send, "run", return_value=reply):
                result = send.send(send.parse(registered_arguments(arguments)))
            self.assertTrue(result.detail.endswith(send.UNREVIEWED_FALLBACK))
            marker = send.as_dict(send.loads(self.failure_marker().read_text()))
            self.assertEqual(marker["title"], "Reviewed choice")
            self.assertEqual(marker["body"], "Real body.")

    def test_failed_revision_marker_retains_source_and_delivery_machine(self) -> None:
        """F004: the fallback can release the revision's restored hold."""
        self.writer_session()
        record: send.FailedPushTransportRecord = {"reviewed": True, "need": "note", "title": "Build choice", "action": "Choose retry.",
                                          "body": "The build stopped.", "held_source": "writer source",
                                          "held_identity": "original-hold-hash"}
        for remote in (False, True):
            reply = (3, "FAILED: post failed\n", "send.py: failed push JSON: " + json.dumps(record)) if remote else (
                1, "pushover: reviewed JSON: " + json.dumps(record), "post failed")
            arguments = self.user_arguments("--machine", "natedev") if remote else self.user_arguments("--here")
            with self.subTest(remote=remote), mock.patch.object(send, "run", return_value=reply):
                _ = send.send(send.parse(registered_arguments(arguments)))
            marker = send.as_dict(send.loads(self.failure_marker().read_text()))
            self.assertEqual(marker["held_source"], "writer source")
            self.assertEqual(marker["held_identity"], "original-hold-hash")
            self.assertEqual(marker["held_machine"], "natedev" if remote else "")

    def test_user_options_hold_one_typed_action(self) -> None:
        required = local_options(["--to", "user", "--summary", "choose", "--action", "pick one", "--text", "a or b"])
        none = local_options(["--to", "user", "--summary", "news", "--no-action", "--text", "done"])
        self.assertEqual(required.action, ActionRequired("pick one"))
        self.assertEqual(none.action, NoActionRequired())

    def test_non_user_options_have_no_user_recipient_state(self) -> None:
        options = local_options(["--to", "natedev", "--text", "hello"])
        self.assertEqual(options.action, send.NoUserRecipient())

    def test_action_flags_are_only_for_user_messages(self) -> None:
        for action in (["--no-action"], ["--action", "reply"], ["--through-silence"], ["--user-asked"]):
            errors = io.StringIO()
            with self.assertRaises(SystemExit) as raised, mock.patch("sys.stderr", errors):
                _ = local_options(["--to", "natedev", *action, "--text", "hello"])
            self.assertEqual(raised.exception.code, 2)
            self.assertIn("go with --to user", errors.getvalue())

    def test_usage_errors_exit_2(self) -> None:
        with redirect_stdout(io.StringIO()):
            self.assertEqual(send.main(["--to", "user", "--text", "t"]), 2)
        for argv in (["--to", "x", "--repeat-minutes", "5", "--text", "t"], ["--to", "x", "--codex", "--text", "t"],
                     ["--to", "x", "--text", "  "], ["ack"],
                     ["--to", "user", "--summary", "s", "--action", "none", "--text", "t"],
                     ["--to", "user", "--summary", "s", "--action", "do it", "--no-action", "--text", "t"],
                     ["--to", "user", "--summary", "s", "--need", "decision", "--no-action", "--text", "t"],
                     ["--to", "x", "--need", "decision", "--text", "t"]):
            if "user" in argv:
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(send.main(argv), 2)
            with self.assertRaises(SystemExit) as raised, mock.patch("sys.stderr"):
                _ = send.parse(argv) if "user" in argv else send.main(argv)
            self.assertEqual(raised.exception.code, 2, argv)


if __name__ == "__main__":
    _ = unittest.main()
