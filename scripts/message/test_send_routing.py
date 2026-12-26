"""Test message routing."""

from __future__ import annotations

from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lint.memory_test_support import write_config_fixture
import io
import errno
import fcntl
import json
import math
import os
import re
import runpy
import socket
import subprocess
import shlex
import sys
import tempfile
import time
import threading
import unittest
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, Event
from typing import Literal, cast, final, override
from unittest import mock
from uuid import uuid4
from scripts.herdr import herdr, herdr_types
from scripts.herdr.place import HerdrPlace
from scripts.lib import atomic_file
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.script_envelope import script_prompt
from scripts.lib.stop_injection_test_support import stop_in_child
from scripts.lib.socket_test_support import short_socket_directory
from scripts.mac_test.mac_ssh_test_support import hidden_exit_codes, printed, real_exit_codes
from scripts.message import review_hold, send, send_later
from scripts.message import failed_lookup
from scripts.message.send_result import SEND_ABSENT_EXIT, SEND_CLOSED_EXIT, HandoffWait
from scripts.message.roster import roster as read_roster
from scripts.message import repeat_guard
from scripts.lib import conf, operation_deadline, process_start, models_registry, peer_reach
from scripts.production import staff, stall_watch, unit_lookup
from scripts.message.test_review_hold import FakeProducerTimers, write_legacy_hold
from scripts.message import codex_daemon
from scripts.message.codex_test_support import FakeDaemon, daemon_session_row, receive_frame, reply, send_frame
from scripts.message import roster
from scripts.message import sessions, session_records
from scripts.accounts import accounts
from scripts.agents import shutdown, staff_record, unit_retirement
from scripts.agents.test_support import ShutdownTestCase, write_machine_config
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production.staff_test_support import (
    duty_holder_fixture, fixture_member, fixture_worker, fixture_runtime_id, fixture_session,
    isolated_staff_file,
)
from scripts.message.send_test_support import (
    INIT, OK, REAL_RELAY, RELAY, RecipientStaffFixture, STAND_IN, SendFixture, answer,
    approve_relay_call, call, codex_batch_transcript, daemon_environment, expected_relay_text, guarded_payload, local_options,
    registered_main, relay_wire, stream, write_send_config, setUpModule as setUpModule,
)


def _ssh_host(arguments: list[str]) -> str:
    """Return the host of an SSH call: the first argument after the "-o" options."""
    index = 0
    while arguments[index] == "-o":
        index += 2
    return arguments[index]


@final
class SendTests(SendFixture):
    def test_retirement_retries_an_uncertain_send_until_the_supervisor_accepts(self) -> None:
        from zoneinfo import ZoneInfo

        from scripts.agents import shutdown
        from scripts.production.production_doc import Production

        _ = self.director_batch()
        self.session("parent", "Parent", listen=True)
        self.session("supervisor", "Supervisor", listen=True)
        self.staff_rows["supervisor"] = replace(self.staff_rows["supervisor"], kind="showrunner", unit_type=staff.NotUnit())
        parent = replace(self.staff_rows["parent"], kind="showrunner", unit_type=staff.NotUnit(),
                         parent=staff.ReportsTo(self.staff_rows["supervisor"].id))
        self.staff_rows["parent"] = parent
        row = replace(self.staff_rows["recipient"], parent=staff.ReportsTo(parent.id),
                      worktree=staff.PresentWorktree(send.machine(), self.root / "retired"))
        self.staff_rows["recipient"] = row
        for body in ("First queued report.", "Second queued report."):
            self.assertEqual(self.send_director(body).outcome, "kept")
        self.assertEqual(send.release_director_batch("recipient", stopped=True).outcome, "queued")
        queue = send.queue_path(send.staff_queue_key(row.id))
        original, = send.read_queue(queue)
        del self.staff_rows["recipient"]
        token = "fixture-retirement"
        retired = self.root / "retired"
        claim = staff.RetirementCheckoutClaim(token, send.machine(), retired, retired)
        production = Production(self.root / "plan.md", "fixture", "main", self.root, self.root / "log.md",
                                ZoneInfo("UTC"), parent)
        unit = unit_retirement.RetiringUnit(production, row.name, self.root / "retired", "retired", row)
        attempts: list[send.Message] = []

        def deliver(message: send.Message, _timeout: float) -> send.Result:
            attempts.append(message)
            if message.to.endswith("/parent.sock"):
                return send.ConfirmedSocketMiss("queued", "the supervisor socket is stale")
            if len(attempts) == 2:
                return send.UncertainRelayDelivery("failed", "the supervisor reply was lost")
            return send.Result("sent", "the supervisor accepted the retry")

        authority = staff.StaffSnapshot(tuple(self.staff_rows.values()), retirement_cleanup={row.id: claim})
        saved = queue.read_bytes()
        with (mock.patch.object(staff, "authority_snapshot", return_value=authority),
              mock.patch.object(send, "relay", side_effect=deliver),
              mock.patch.object(shutdown, "clean_retired_unit", return_value=shutdown.RetirementResult.COMPLETE),
              mock.patch.object(shutdown, "save_retirement_completion"),
              redirect_stdout(io.StringIO())):
            def cleanup() -> shutdown.RetirementResult:
                return shutdown.run_retirement_cleanup(unit, authority, {}, token, settings=conf.read("shutdown"))

            self.assertEqual(cleanup(), shutdown.RetirementResult.PENDING)
            self.assertEqual(queue.read_bytes(), saved)
            self.assertEqual(cleanup(), shutdown.RetirementResult.COMPLETE)
            self.assertEqual([message.to for message in attempts],
                             [f"uds:{self.root / socket_name}" for socket_name in ("parent.sock", "supervisor.sock")] * 2)
            _, uncertain, _, retried = attempts
            self.assertIsNotNone(uncertain.key)
            self.assertEqual(uncertain.text, original["text"])
            self.assertEqual((retried.key, retried.text), (uncertain.key, uncertain.text))
            self.assertEqual(cleanup(), shutdown.RetirementResult.COMPLETE)
        self.assertEqual(send.read_queue(queue), [])
        self.assertEqual(len(attempts), 4)

    def test_director_group_checks_the_recipient_before_the_final_write_after_clear(self) -> None:
        at = self.director_batch()
        bodies = ("First report during clear.", "Second report during clear.")
        for body in bodies:
            self.assertEqual(self.send_director(body).outcome, "kept")
        path = self.root / "recipient.sock"
        path.unlink()
        row = self.staff_rows["recipient"]
        current = "after-final-clear"
        mark = send.mark_direct_relay_write
        finished = Event()

        def clear_before_final(claim: send.DirectRelayClaim,
                               receipt: send.RelayTranscriptReceipt | send.NoRelayTranscriptReceipt,
                               start_write: Callable[[], unit_lookup.SocketUnavailable | None], *,
                               finish_write: Callable[[], unit_lookup.SocketUnavailable | None] | None
                               ) -> unit_lookup.SocketUnavailable | None:
            assert finish_write is not None

            def finish() -> unit_lookup.SocketUnavailable | None:
                self.staff_rows["recipient"] = replace(row, current_session=staff.StaffId(current))
                (self.root / "sessions/recipient.json").unlink()
                try:
                    return finish_write()
                finally:
                    finished.set()

            return mark(claim, receipt, start_write, finish_write=finish)

        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(path))
            listener.listen()
            listener.settimeout(3)

            def launch(command: list[str], prompt: str, *_args: object) -> tuple[int, str, str]:
                destination = cast(str, json.loads(next(line[6:] for line in prompt.splitlines()
                                                       if line.startswith("- to: "))))
                summary = "Grouped messages"
                self.assertEqual(approve_relay_call(command, destination, STAND_IN, summary), 0)
                wire = relay_wire(expected_relay_text(command))
                with socket.socket(socket.AF_UNIX) as client, listener.accept()[0] as peer:
                    client.settimeout(3)
                    client.connect(destination[4:])
                    client.sendall(wire)
                    client.shutdown(socket.SHUT_WR)
                    self.assertTrue(finished.wait(3))
                    peer.setblocking(False)
                    self.assertEqual(peer.recv(len(wire)), wire[:-2])
                return 1, "", ""

            with (mock.patch.object(send, "now", return_value=at + timedelta(minutes=16)),
                  mock.patch.object(send, "relay", REAL_RELAY),
                  mock.patch.object(send, "claude_binary", return_value="/fixture/claude"),
                  mock.patch.object(accounts, "account_for_unscoped_launch", return_value=accounts.LegacyHomeLaunch()),
                  mock.patch.object(models_registry, "claude_model", return_value="fixture"),
                  mock.patch.object(send, "mark_direct_relay_write", new=clear_before_final),
                  mock.patch.object(send, "run", side_effect=launch)):
                self.assertEqual(send.release_director_batch("recipient").outcome, "kept")
        self.session(current, "Director after clear", listen=True)
        del self.staff_rows[current]
        self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "sent")
        self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")
        delivered, = self.relayed
        self.assertEqual(delivered.to, f"uds:{self.root / (current + '.sock')}")
        self.assertTrue(all(delivered.text.count(body) == 1 for body in bodies))

    def test_director_start_releases_expired_groups_in_order_after_a_reboot(self) -> None:
        at = self.director_batch()
        row = self.staff_rows["recipient"]
        current = "after-reboot"
        old_reports = ("First old report.", "Second old report.")
        for report in old_reports:
            self.assertEqual(self.send_director(report).outcome, "kept")
        self.session(current, "Current director", listen=True)
        self.staff_rows["recipient"] = replace(row, current_session=staff.StaffId(current))
        del self.staff_rows[current]
        (self.root / "sessions" / "recipient.json").unlink()
        _ = review_hold.keep_producer_message(
            review_hold.BatchRecipientKey.director(current),
            review_hold.ReviewMessage("fixture", (at + timedelta(seconds=5)).timestamp(), "New report."),
            urgent=False, wait=review_hold.BatchWait.DIRECTOR, director_owner=row.id)
        timers = FakeProducerTimers(self.root)
        for callback in timers.active_callbacks():
            timers.stop(callback)
        hook = Path(__file__).resolve().parents[1] / "hooks/session-start-review-hold.py"
        main = cast(Callable[[], None], runpy.run_path(str(hook))["main"])
        for session in ("recipient", current):
            payload = json.dumps({"session_id": session, "source": "startup"})
            with (mock.patch("sys.stdin", io.StringIO(payload)),
                  mock.patch.object(review_hold, "_start_release") as launch,
                  mock.patch.object(send, "now", return_value=at + timedelta(minutes=16))):
                main()
                if session == "recipient":
                    launch.assert_not_called()
                    continue
                launch.assert_called_once()
                command = cast(list[str], launch.call_args.args[0])
                self.assertEqual(shutdown.main(command[2:]), 0)
                self.assertEqual(shutdown.main(command[2:]), 0)
        old, new = self.relayed
        self.assertEqual([message.to for message in (old, new)], [f"uds:{self.root / (current + '.sock')}"] * 2)
        self.assertLess(old.text.index(old_reports[0]), old.text.index(old_reports[1]))
        self.assertIn("New report.", new.text)

    def test_old_director_tick_hands_a_saved_group_to_the_next_scan(self) -> None:
        at = self.director_batch()
        row = self.staff_rows["recipient"]
        timers = FakeProducerTimers(self.root)
        self.assertEqual(self.send_director("Only the old timer remains.").outcome, "kept")
        for callback in timers.active_callbacks(include_scan=True):
            timers.stop(callback)
        timer = self.root / f"{review_hold.director_retry_unit(row.id)}.timer"
        timer.touch()
        with mock.patch.object(send, "now", return_value=at + timedelta(minutes=16)):
            self.assertEqual(shutdown.main(["_recover-director-groups", row.id]), 0)
            self.assertFalse(timer.exists())
            self.assertEqual(self.relayed, [])
            scan, = timers.active_callbacks(include_scan=True)
            self.assertEqual(scan.callback, ["_retry-director-groups"])
            self.assertEqual(shutdown.main(scan.callback), 0)
        delivered, = self.relayed
        self.assertIn("Only the old timer remains.", delivered.text)
        self.assertEqual(delivered.to, f"uds:{self.root / 'recipient.sock'}")

    def test_director_scan_keeps_an_arm_during_its_empty_check(self) -> None:
        at = self.director_batch()
        review_hold.arm_director_group_retry()
        timers = FakeProducerTimers(self.root)
        scan, = timers.active_callbacks(include_scan=True)
        self.assertEqual(shutdown.main(scan.callback), 0)
        self.assertEqual(timers.active_callbacks(include_scan=True), [scan])
        self.assertEqual(self.send_director("Report during the empty scan.").outcome, "kept")
        for callback in timers.active_callbacks():
            timers.stop(callback)
        self.assertEqual(timers.active_callbacks(include_scan=True), [scan])
        with mock.patch.object(send, "now", return_value=at + timedelta(minutes=16)):
            self.assertEqual(shutdown.main(scan.callback), 0)
            self.assertEqual(shutdown.main(scan.callback), 0)
        delivered, = self.relayed
        self.assertIn("Report during the empty scan.", delivered.text)
        self.assertEqual(timers.active_callbacks(include_scan=True), [scan])

    def test_scan_reports_each_directory_failure_on_every_attempt(self) -> None:
        _ = self.director_batch()
        entries = Path.iterdir
        for folder in (send.STATE / "queue", review_hold.retirement_journal_folder()):
            def denied(path: Path) -> Iterator[Path]:
                if path == folder:
                    raise PermissionError(f"cannot list {folder}")
                yield from entries(path)

            with self.subTest(folder=folder), mock.patch.object(Path, "iterdir", denied):
                for _attempt in range(2):
                    with redirect_stderr(io.StringIO()) as errors:
                        self.assertNotEqual(shutdown.scan_director_group_recovery(), 0)
                    self.assertIn(str(folder), errors.getvalue())

    def test_scan_reports_unfinished_owners_before_the_last_join(self) -> None:
        at = self.director_batch()
        self.assertEqual(self.send_director("Delayed report.").outcome, "kept")
        stopped = Event()
        join = threading.Thread.join
        recover = send.recover_director_groups
        errors = io.StringIO()
        reports: list[str] = []

        def delayed(row: staff.StaffRow) -> send.Result:
            if not stopped.wait(TEST_HANG_GUARD_SECS):
                raise AssertionError("The scan did not release the test owner.")
            return recover(row)

        def finish(thread: threading.Thread, timeout: float | None = None) -> None:
            if timeout is None:
                reports.append(errors.getvalue())
                stopped.set()
                join(thread)

        with (mock.patch.object(send, "now", return_value=at + timedelta(minutes=16)),
              mock.patch.object(send, "recover_director_groups", delayed),
              mock.patch.object(threading.Thread, "join", finish), redirect_stderr(errors)):
            result = shutdown.scan_director_group_recovery()
        self.assertIn("recipient", reports[0])
        self.assertNotEqual(result, 0)
        delivered, = self.relayed
        self.assertIn("Delayed report.", delivered.text)

    def test_scan_cutoff_preserves_a_reservation_during_delivery(self) -> None:
        at = self.director_batch()
        key = review_hold.BatchRecipientKey.director("recipient")
        self.assertEqual(self.send_director("Interrupted report.").outcome, "kept")

        with mock.patch.object(send, "now", return_value=at + timedelta(minutes=16)):
            stop_in_child(shutdown.scan_director_group_recovery, send, "route_director_batch", when="before")
            batch = review_hold.reserved_batch(key)
            assert isinstance(batch, review_hold.ReservedMessageBatch)
            self.assertEqual(shutdown.main(["_retry-director-groups"]), 0)
            delivered, = self.relayed
            self.assertEqual(delivered.key, batch.receipt)
            self.assertIn("Interrupted report.", delivered.text)
            self.assertTrue(send.once_accepted(batch.receipt))
            self.assertEqual(shutdown.main(["_retry-director-groups"]), 0)
            self.assertEqual(self.relayed, [delivered])

    def test_scan_continues_when_one_owner_thread_cannot_start(self) -> None:
        at = self.director_batch()
        self.session("other", "Other director", listen=True)
        self.assertEqual(self.send_director("First report.").outcome, "kept")
        self.assertEqual(self.send_director("Other report.", recipient="other").outcome, "kept")
        start = threading.Thread.start
        failures = ["no worker"]

        def refuse_first(thread: threading.Thread) -> None:
            if failures:
                raise RuntimeError(failures.pop())
            start(thread)

        with mock.patch.object(send, "now", return_value=at + timedelta(minutes=16)):
            with mock.patch.object(threading.Thread, "start", refuse_first), redirect_stderr(io.StringIO()) as errors:
                self.assertNotEqual(shutdown.main(["_retry-director-groups"]), 0)
            self.assertIn("no worker", errors.getvalue())
            self.assertEqual(len(self.relayed), 1)
            self.assertEqual(shutdown.main(["_retry-director-groups"]), 0)
            self.assertEqual(len(self.relayed), 2)

    def test_director_scan_releases_other_groups_while_one_owner_is_busy(self) -> None:
        at = self.director_batch()
        self.session("other", "Other director", listen=True)
        self.assertEqual(self.send_director("First director.").outcome, "kept")
        self.assertEqual(self.send_director("Second director.", recipient="other").outcome, "kept")
        review_hold.arm_director_group_retry()
        both = Barrier(2, timeout=TEST_HANG_GUARD_SECS)
        recover = send.recover_director_groups

        def simultaneous(row: staff.StaffRow) -> send.Result:
            _ = both.wait()
            return recover(row)

        with mock.patch.object(send, "now", return_value=at + timedelta(minutes=16)):
            with (review_hold.try_pause_lock(staff.StaffId("other")) as held,
                  mock.patch.object(send, "recover_director_groups", simultaneous)):
                self.assertTrue(held)
                with redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(shutdown.scan_director_group_recovery(), 0)
                self.assertIn("The next line comes when the wait ends.", errors.getvalue())
                delivered, = self.relayed
                self.assertIn("First director.", delivered.text)
            self.assertEqual(shutdown.main(["_retry-director-groups"]), 0)
            self.assertEqual(len(self.relayed), 2)
            self.assertIn("Second director.", self.relayed[-1].text)

    def test_scan_retries_a_message_lock_collision_between_due_directors(self) -> None:
        at = self.director_batch()
        self.session("other", "Other director", listen=True)
        recipient = review_hold.BatchRecipientKey.director("recipient")
        resume = review_hold.record_resumed_producer_batches
        for index, collisions in enumerate((1, 2, 5, "deadline")):
            start = at + timedelta(hours=index)
            with self.subTest(collisions=collisions), mock.patch.object(send, "now", return_value=start) as clock:
                self.relayed.clear()
                self.assertEqual(self.send_director("First director.").outcome, "kept")
                self.assertEqual(self.send_director("Second director.", recipient="other").outcome, "kept")
                clock.return_value = start + timedelta(minutes=16)
                attempts = 0
                pauses: list[float] = []
                blocked_thread = 0

                def resume_group(key: review_hold.BatchRecipientKey, stamp: float, folder: Path, *, schedule: bool) -> None:
                    nonlocal attempts, blocked_thread
                    if key == recipient:
                        attempts += 1
                        if isinstance(collisions, str) or attempts <= collisions:
                            blocked_thread = threading.get_ident()
                            raise review_hold.MessageStateBusy("Another director holds the message lock.")
                    resume(key, stamp, folder, schedule=schedule)

                complete = send.complete_postmaster_fallback

                def save_receipt(message: send.Message, target: send.StableRecipient, entry_id: str,
                                 at: datetime, result: send.Result, *, receipt: send.RelayTranscriptReceipt | None = None
                                 ) -> bool | send.RelayTriesExhausted:
                    if collisions == 2 and threading.get_ident() == blocked_thread:
                        raise review_hold.MessageStateBusy("The message lock is busy after the relay.")
                    return complete(message, target, entry_id, at, result, receipt=receipt)

                def pause(seconds: float) -> None:
                    if threading.get_ident() == blocked_thread:
                        pauses.append(seconds)

                def monotonic() -> float:
                    if collisions == "deadline" and pauses and threading.get_ident() == blocked_thread:
                        return math.inf
                    return time.monotonic()

                with (mock.patch.object(review_hold, "record_resumed_producer_batches", resume_group),
                      mock.patch.object(send, "complete_postmaster_fallback", save_receipt),
                      mock.patch.object(send, "time", wraps=time) as timer):
                    cast(mock.Mock, timer.monotonic).side_effect = monotonic
                    cast(mock.Mock, timer.sleep).side_effect = pause
                    if collisions == "deadline":
                        with redirect_stderr(io.StringIO()):
                            self.assertEqual(shutdown.scan_director_group_recovery(), 0)
                        self.assertTrue(review_hold.has_producer_batch(recipient))
                        self.assertEqual([item.to for item in self.relayed], [f"uds:{self.root / 'other.sock'}"])
                    else:
                        self.assertEqual(shutdown.scan_director_group_recovery(), 0)
                        self.assertGreater(attempts, collisions)
                if collisions == "deadline":
                    self.assertEqual(shutdown.scan_director_group_recovery(), 0)
                if collisions != 1:
                    self.assertTrue(pauses)
                    self.assertGreater(min(pauses), 0)
                self.assertCountEqual([item.to for item in self.relayed],
                                      [f"uds:{self.root / 'recipient.sock'}", f"uds:{self.root / 'other.sock'}"])

    def test_a_lock_collision_after_the_relay_accepts_a_group_saves_a_finished_receipt(self) -> None:
        at = self.director_batch()
        key = review_hold.BatchRecipientKey.director("recipient")
        self.assertEqual(self.send_director("Report for the director.").outcome, "kept")
        forwarded: list[str] = []
        record = send.record_once

        def forward(message: send.Message, *_args: object) -> send.RelayTransportResponse:
            claim = message.direct_relay_claim
            assert isinstance(claim, send.DirectRelayClaim)
            _ = send.mark_direct_relay_write(claim)
            forwarded.append(claim.key)
            return send.RelayTransportResponse(0, "", "", message.to,
                send.RelayRequestForwarded("fixture-tool", send.agent_text(message, via_relay=True)))

        def collide(receipt: str) -> None:
            if forwarded == [receipt]:
                raise review_hold.MessageStateBusy("The message lock is busy after the relay.")
            record(receipt)

        with (mock.patch.object(send, "now", return_value=at + timedelta(minutes=16)),
              mock.patch.object(send, "relay", RELAY),
              mock.patch.object(send, "claude_binary", return_value="fixture-claude"),
              mock.patch.object(accounts, "account_for_unscoped_launch", return_value=accounts.LegacyHomeLaunch()),
              mock.patch.object(models_registry, "claude_model", return_value="fixture"),
              mock.patch("scripts.whoami.mac_fallback_token.prepare_child", return_value=False),
              mock.patch.object(send, "_bound_relay", side_effect=forward),
              mock.patch.object(send, "read_relay", return_value=send.CheckedRelayAcceptance("fixture-tool", "fixture")),
              mock.patch.object(send, "record_once", side_effect=collide)):
            self.assertIsInstance(send.release_director_batch("recipient"), send.BatchMessageStateBusy)
            receipt, = forwarded
            state = send.read_key_states()[receipt]
            self.assertTrue(state.get("once_accepted"))
            self.assertFalse(state.get("pending"))
            self.assertTrue(state["last"])
            rows = [cast(dict[str, object], json.loads(line)) for line in (send.STATE / "log.jsonl").read_text().splitlines()]
            self.assertEqual([(row["to"], row["outcome"]) for row in rows if row["key"] == receipt],
                             [("session:recipient", "sent")])
            self.assertEqual(send.release_director_batch("recipient").outcome, "skipped")
        self.assertEqual(forwarded, [receipt])
        self.assertFalse(review_hold.has_producer_batch(key))

    def test_a_deadline_during_the_late_notices_keeps_the_busy_result(self) -> None:
        at = self.director_batch()
        self.assertEqual(self.send_director("Report for the director.").outcome, "kept")
        with (mock.patch.object(send, "now", return_value=at + timedelta(hours=1)),
              mock.patch.object(review_hold, "record_resumed_producer_batches",
                                side_effect=review_hold.MessageStateBusy("The message lock is busy.")) as busy,
              mock.patch.object(send, "send_delay_notice") as notice):
            check = operation_deadline.check

            def expire() -> None:
                if busy.called:
                    raise TimeoutError("deadline passed")
                check()

            with mock.patch.object(operation_deadline, "check", expire):
                self.assertIsInstance(send.release_director_batch("recipient"), send.BatchMessageStateBusy)
            notice.assert_not_called()
        self.assertTrue(review_hold.has_producer_batch(review_hold.BatchRecipientKey.director("recipient")))

    def test_scan_reports_each_unowned_group_once_and_skips_an_empty_retired_mailbox(self) -> None:
        at = self.director_batch()
        self.session("owner", "Owner")
        self.staff_rows["owner"] = replace(self.staff_rows["owner"], duties=(staff.Duty.MESSAGE_OWNER_NOTICES,))
        self.session("no-director", "Producer")
        self.staff_rows["no-director"] = replace(self.staff_rows["no-director"], kind="producer", unit_type=staff.NotUnit())
        before_retirement = staff.snapshot()
        retired = self.staff_rows.pop("gone").id
        target = send.staff_queue_key(retired)
        queue = send.queue_path(target)
        queue.parent.mkdir(parents=True, exist_ok=True)
        queue.touch()
        claim = staff.RetirementCheckoutClaim("token", send.machine(), self.root, self.root)
        record = staff.StaffSnapshot(tuple(self.staff_rows.values()), retirement_cleanup={retired: claim})
        with (mock.patch.object(staff, "authority_snapshot", return_value=record),
              mock.patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(self.root / "shutdown")}),
              mock.patch.object(review_hold, "request_kept_delivery"), redirect_stderr(io.StringIO()) as errors):
            with self.subTest(case="empty"):
                self.assertEqual(shutdown.scan_director_group_recovery(), 0)
                self.assertEqual(errors.getvalue(), "")
            _ = errors.seek(0)
            _ = errors.truncate()
            send.enqueue(send.Message(target, "send.py", "Grouped messages", "Retired report.",
                                      "producer-batch:gone", once_per_key=True, review_batch=True),
                         "busy", at, recipient=send.StableRecipient(target), membership=before_retirement,
                         kept_after_busy=True)
            keys = {session: review_hold.BatchRecipientKey.director(session) for session in ("lost-session", "no-director")}
            for key in keys.values():
                _ = review_hold.keep_producer_message(
                    key, review_hold.ReviewMessage("fixture", at.timestamp(), "Lost report."),
                    urgent=False, wait=review_hold.BatchWait.DIRECTOR)
            for _ in range(2):
                self.assertNotEqual(shutdown.scan_director_group_recovery(), 0)
            notices = send.read_queue(send.queue_path("staff:owner"))
            for identity, saved in ((retired, queue), *((session, key.state_path) for session, key in keys.items())):
                with self.subTest(owner=identity):
                    self.assertEqual(sum(identity in line for line in errors.getvalue().splitlines()), 1)
                    self.assertEqual(sum(identity in entry["text"] for entry in notices), 1)
                    self.assertEqual(sum(str(saved) in entry["text"] for entry in notices), 1)
            for key in keys.values():
                self.assertTrue(review_hold.has_producer_batch(key))
            self.assertTrue(send.retired_director_mailbox(retired))

    def test_scan_continues_when_an_owner_notice_fails(self) -> None:
        at = self.director_batch()
        self.assertEqual(self.send_director("Report of a known director.").outcome, "kept")
        _ = review_hold.keep_producer_message(
            review_hold.BatchRecipientKey.director("lost-session"),
            review_hold.ReviewMessage("fixture", at.timestamp() - 1, "Lost report."),
            urgent=False, wait=review_hold.BatchWait.DIRECTOR)
        with (mock.patch.object(send, "now", return_value=at + timedelta(minutes=16)),
              mock.patch.object(shutdown, "report_unowned_session", side_effect=RuntimeError("no notice")),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(shutdown.scan_director_group_recovery(), 1)
        self.assertIn("lost-session: no notice", errors.getvalue())
        delivered, = self.relayed
        self.assertIn("Report of a known director.", delivered.text)

    def test_director_start_restores_the_retry_before_locks_and_receipts(self) -> None:
        at = self.director_batch()
        row = self.staff_rows["recipient"]
        old_key = review_hold.BatchRecipientKey.director("recipient")
        current = "after-reboot"
        self.assertEqual(self.send_director("Old report before reboot.").outcome, "kept")
        self.session(current, "Current director", listen=True)
        self.staff_rows["recipient"] = replace(row, current_session=staff.StaffId(current))
        del self.staff_rows[current]
        (self.root / "sessions/recipient.json").unlink()
        _ = review_hold.keep_producer_message(review_hold.BatchRecipientKey.director(current),
            review_hold.ReviewMessage("fixture", at.timestamp() + 1, "New report before reboot."),
            urgent=False, wait=review_hold.BatchWait.DIRECTOR, director_owner=row.id)
        batch = review_hold.reserve_producer_batch(old_key, at.timestamp(), force=True)
        assert isinstance(batch, review_hold.ReservedMessageBatch)
        new_key = review_hold.BatchRecipientKey.director(current)
        newer = review_hold.reserve_producer_batch(new_key, at.timestamp(), force=True)
        assert isinstance(newer, review_hold.ReservedMessageBatch)
        timers = FakeProducerTimers(self.root)
        hook = Path(__file__).resolve().parents[1] / "hooks/session-start-review-hold.py"
        main = cast(Callable[[], None], runpy.run_path(str(hook))["main"])
        payload = json.dumps({"session_id": current, "source": "startup"})
        receipts = send.STATE / "keys.json"
        due = at + timedelta(minutes=16)
        with mock.patch.object(send, "now", return_value=due):
            for callback in timers.active_callbacks(include_scan=True):
                timers.stop(callback)
            refusal = self.root / "refuse-producer-timer"
            refusal.touch()
            try:
                with (mock.patch("sys.stdin", io.StringIO(payload)), redirect_stderr(io.StringIO()) as errors,
                      mock.patch.object(review_hold, "_start_release") as launch):
                    main()
                    launch.assert_called_once()
                    self.assertEqual(launch.call_args.args[0][-2:], ["_release-director-groups", row.id])
                self.assertIn("cannot start the group retry timer", errors.getvalue())
                self.assertEqual(review_hold.reserved_batch(old_key), batch)
            finally:
                refusal.unlink()
            for fault in ("lock", "receipt", "batch", "directory"):
                # A busy lock is a normal wait. The other faults must fail the service.
                expected = int(fault != "lock")
                with (self.subTest(fault=fault), mock.patch.object(review_hold, "_start_release"),
                      ExitStack() as fault_context):
                    for callback in timers.active_callbacks(include_scan=True):
                        timers.stop(callback)
                    if fault == "lock":
                        self.assertTrue(fault_context.enter_context(review_hold.try_pause_lock(staff.StaffId(old_key.value))))
                    elif fault == "receipt":
                        saved = receipts.read_bytes()
                        _ = receipts.write_bytes(b"{truncated")
                        _ = fault_context.callback(receipts.write_bytes, saved)
                    elif fault == "batch":
                        before = old_key.state_path.read_bytes()
                        _ = old_key.state_path.write_bytes(b"{truncated")
                        _ = fault_context.callback(old_key.state_path.write_bytes, before)
                    else:
                        iterdir = Path.iterdir

                        def unreadable(path: Path) -> Iterator[Path]:
                            if path == old_key.state_path.parent:
                                raise PermissionError("the batch directory is unreadable")
                            yield from iterdir(path)

                        _ = fault_context.enter_context(mock.patch.object(Path, "iterdir", unreadable))
                    with mock.patch.object(review_hold, "_start_release") as launch:
                        for _start in range(2):
                            with mock.patch("sys.stdin", io.StringIO(payload)):
                                main()
                        for start in launch.call_args_list:
                            command = cast(list[str], start.args[0])
                            self.assertEqual(shutdown.main(command[2:]), expected)
                    callback, = timers.active_callbacks(include_scan=True)
                    self.assertIn(f"--on-unit-inactive={review_hold.batch_retry_seconds()}s", callback.arguments)
                    self.assertEqual(callback.callback, ["_retry-director-groups"])
                    self.assertEqual(shutdown.main(callback.callback), expected)
                    self.assertEqual(timers.active_callbacks(include_scan=True), [callback])
                    delivered, = self.relayed
                    self.assertEqual(delivered.key, newer.receipt)
            self.assertEqual(shutdown.main(callback.callback), 0)
            self.assertEqual(shutdown.main(callback.callback), 0)
        new, old = self.relayed
        self.assertEqual(old.key, batch.receipt)
        self.assertEqual(new.key, newer.receipt)
        self.assertIn("Old report before reboot.", old.text)
        self.assertIn("New report before reboot.", new.text)
        self.assertEqual(timers.active_callbacks(include_scan=True), [callback])

    def test_session_start_with_no_saved_group_or_journal_makes_no_timer_call(self) -> None:
        hook = Path(__file__).resolve().parents[1] / "hooks/session-start-review-hold.py"
        start = cast(Callable[[], None], runpy.run_path(str(hook))["main"])
        log = self.root / "producer-timers"
        with (mock.patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(self.root / "shutdown")}),
              mock.patch("sys.stdin", io.StringIO('{"session_id":"fixture","source":"startup"}'))):
            start()
        self.assertNotIn("director-group-", log.read_text() if log.exists() else "")

    def test_unrelated_session_start_recovers_a_retired_directors_mailbox(self) -> None:
        _ = self.director_batch()
        self.session("supervisor", "Supervisor", listen=True)
        supervisor = replace(self.staff_rows["supervisor"], kind="showrunner", unit_type=staff.NotUnit())
        self.staff_rows["supervisor"] = supervisor
        checkout = self.root / "retired"
        row = replace(self.staff_rows["recipient"], parent=staff.ReportsTo(supervisor.id),
                      worktree=staff.PresentWorktree(send.machine(), checkout))
        self.staff_rows["recipient"] = row
        self.assertEqual(self.send_director("Report in the retired director's mailbox.").outcome, "kept")
        self.assertEqual(send.release_director_batch("recipient", stopped=True).outcome, "queued")
        queue = send.queue_path(send.staff_queue_key(row.id))
        original, = send.read_queue(queue)
        self.assertFalse(review_hold.director_batch_needs_retry("recipient"))
        del self.staff_rows["recipient"]
        token = "fixture-retirement"
        with mock.patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(self.root / "shutdown")}):
            journal = unit_retirement.retirement_journal(row)
            journal.parent.mkdir(parents=True)
            _ = journal.write_text(json.dumps({"completed_row": row.to_json(), "cleanup_token": token,
                "session": row.current_session, "worktree": str(checkout), "checkout": str(checkout),
                "branch": "retired", "pane_id": "", "pane_session": ""}))
            claim = staff.RetirementCheckoutClaim(token, send.machine(), checkout, checkout)
            authority = staff.StaffSnapshot(tuple(self.staff_rows.values()), retirement_cleanup={row.id: claim})
            timers = FakeProducerTimers(self.root)
            for callback in timers.active_callbacks(include_scan=True):
                timers.stop(callback)
            hook = Path(__file__).resolve().parents[1] / "hooks/session-start-review-hold.py"
            start = cast(Callable[[], None], runpy.run_path(str(hook))["main"])
            # The retirement journal is read with the full row check; fixture rows use readable IDs.
            with (mock.patch.object(staff, "authority_snapshot", return_value=authority),
                  mock.patch.object(staff_record, "_STAFF_ID", re.compile(r"[a-z][a-z0-9-]*"))):
                for _start in range(2):
                    with mock.patch("sys.stdin", io.StringIO('{"session_id":"fixture","source":"startup"}')):
                        start()
                scanning = timers.active_callbacks(include_scan=True)
                self.assertEqual([timer.callback for timer in scanning], [["_retry-director-groups"]])
                scanner, = scanning
                missing = staff.StaffSnapshot(tuple(self.staff_rows.values()))
                with mock.patch.object(staff, "authority_snapshot", return_value=missing):
                    for _attempt in range(2):
                        with redirect_stderr(io.StringIO()) as errors:
                            self.assertNotEqual(shutdown.main(scanner.callback), 0)
                        self.assertIn(row.id, errors.getvalue())
                        self.assertIn("does not confirm retirement", errors.getvalue())
                        self.assertEqual(send.read_queue(queue), [original])
                        self.assertEqual(timers.active_callbacks(include_scan=True), [scanner])
                with review_hold.try_pause_lock(row.id) as held:
                    self.assertTrue(held)
                    self.assertNotEqual(shutdown.main(scanner.callback), 0)
                    self.assertEqual(timers.active_callbacks(include_scan=True), [scanner])
                    self.assertEqual(send.read_queue(queue), [original])
                entries = Path.iterdir

                def no_queue_listing(path: Path) -> Iterator[Path]:
                    if path == queue.parent:
                        raise PermissionError(f"cannot list {path}")
                    yield from entries(path)

                with mock.patch.object(Path, "iterdir", no_queue_listing), redirect_stderr(io.StringIO()) as scan_errors:
                    self.assertNotEqual(shutdown.main(scanner.callback), 0)
                self.assertIn(str(queue.parent), scan_errors.getvalue())
                self.assertEqual(send.read_queue(queue), [])
                for _repeat in range(2):
                    self.assertEqual(shutdown.main(scanner.callback), 0)
                    self.assertEqual(timers.active_callbacks(include_scan=True), [scanner])
                    self.assertEqual(send.read_queue(queue), [])
            self.assertTrue(journal.exists())
        delivered, = self.relayed
        self.assertEqual(delivered.key, f"retired-director:{row.id}:{original['key']}")
        self.assertEqual(delivered.text, original["text"])
        self.assertEqual(send.read_queue(queue), [])

    def test_director_group_release_uses_the_original_conversation_after_retirement(self) -> None:
        _ = self.director_batch()
        self.assertEqual(self.send_director("Report before retirement.").outcome, "kept")
        del self.staff_rows["recipient"]
        self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "sent")
        delivered, = self.relayed
        self.assertIn("Report before retirement.", delivered.text)
        self.assertEqual(delivered.to, f"uds:{self.root / 'recipient.sock'}")

        with self.subTest(legacy="original process"):
            self.session("legacy-original", "Legacy director", listen=True)
            started = sessions.process_start(os.getpid())
            assert started is not None
            key = review_hold.BatchRecipientKey.director("legacy-original")
            _ = review_hold.keep_producer_message(key, review_hold.ReviewMessage("fixture", 1, "Legacy report."),
                urgent=False, wait=review_hold.BatchWait.DIRECTOR,
                generation=review_hold.DirectorBatchGeneration(os.getpid(), started))
            released = send.release_director_batch("legacy-original", force=True)
            self.assertEqual(released.outcome, "sent", released.detail)
            self.assertIn("Legacy report.", self.relayed[-1].text)
            self.assertEqual(send.release_director_batch("legacy-original", force=True).outcome, "skipped")

        for retired in (True, False):
            with self.subTest(retired=retired):
                session = "before-retirement" if retired else "legacy-conversation"
                body = f"Saved report for {session}."
                self.session(session, session, listen=True)
                member = self.staff_rows[session]
                key = review_hold.BatchRecipientKey.director(session)
                generation = review_hold.DirectorBatchGeneration(12345678, "original process")
                saved_owner = member.id if retired else review_hold.NoDirectorBatchOwner.UNSAVED
                _ = review_hold.keep_producer_message(key,
                    review_hold.ReviewMessage("fixture", 1, body, "session:fixture"), urgent=False,
                    wait=review_hold.BatchWait.DIRECTOR, generation=generation, director_owner=saved_owner)
                if retired:
                    self.staff_rows[session] = replace(member, current_session=staff.StaffId("after-retirement-clear"))
                    (self.root / "sessions" / f"{session}.json").unlink()
                    del self.staff_rows[session]
                else:
                    self.staff_rows[session] = replace(member, id=staff.StaffId("replacement-member"))
                observed_start = process_start.process_start

                def process_status(pid: int) -> process_start.ProcessStart:
                    return process_start.Gone() if pid == generation.pid else observed_start(pid)

                reserved = review_hold.reserve_producer_batch(key, send.now().timestamp(), force=True)
                assert isinstance(reserved, review_hold.ReservedMessageBatch)
                initial = len(self.relayed)
                with mock.patch.object(staff, "authority_snapshot", side_effect=staff.StaffUnreadable("fixture")):
                    self.assertEqual(send.release_director_batch(session, force=True).outcome, "retry")
                self.assertEqual(len(self.relayed), initial)
                with mock.patch.object(process_start, "process_start", side_effect=process_status):
                    failed = send.release_director_batch(session, force=True)
                    self.assertEqual(failed.outcome, "failed", failed.detail)
                    self.assertEqual(send.release_director_batch(session, force=True).outcome, "skipped")
                archive, = key.state_path.with_suffix(".undeliverable").iterdir()
                self.assertIn(body, archive.read_text())
                self.assertEqual([row["outcome"] for row in self.log() if row["key"] == reserved.receipt], ["kept"])
                notice, = self.relayed[initial:]
                self.assertIn("Your grouped message is undeliverable.", notice.text)
                self.assertEqual(notice.to, f"uds:{self.root / 'fixture.sock'}")
                self.assertFalse(send.once_accepted(reserved.receipt))
                self.assertFalse(review_hold.has_producer_batch(key))
                if retired:
                    self.session(session, "After retirement", listen=True)
                self.assertEqual(send.pending(f"session:{session}"), "")
                self.assertEqual(send.read_queue(send.queue_path(send.staff_queue_key(member.id))), [])

        for boundary in ("publication", "recovery", "archive", "sync", "receipt"):
            with self.subTest(retirement=boundary):
                session = f"retire-at-{boundary}"
                sender = f"sender-{boundary}"
                current = f"new-{sender}"
                self.session(session, session, listen=True)
                self.session(sender, sender)
                director = self.staff_rows[session]
                original_sender = self.staff_rows[sender]
                body = f"Report for the director who retires at {boundary}."
                self.assertEqual(self.send_director(body, recipient=session).outcome, "kept")
                with mock.patch.object(staff, "runtime_id", return_value=sender):
                    for suffix in ("First", "Second"):
                        self.assertEqual(self.send_director(f"{body} {suffix}", recipient=session).outcome, "kept")
                key = review_hold.BatchRecipientKey.director(session)
                batch = review_hold.reserve_producer_batch(key, send.now().timestamp(), force=True)
                assert isinstance(batch, review_hold.ReservedMessageBatch)
                receipt = batch.receipt
                self.session(current, current)
                self.staff_rows[current] = replace(original_sender, current_session=staff.StaffId(current))
                self.staff_rows[sender] = replace(original_sender, id=staff.StaffId(f"replacement-{boundary}"),
                                                  name=f"replacement-{boundary}")
                (self.root / "sessions" / f"{session}.json").unlink()
                queue = send.queue_path(send.staff_queue_key(director.id))
                archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
                sync = atomic_file.sync_folder
                write_keys = send.write_key_states

                def retire_at_publication(folder: Path) -> None:
                    sync(folder)
                    if boundary in ("publication", "recovery", "archive") and folder == queue.parent and queue.exists():
                        del self.staff_rows[session]
                        if boundary == "recovery":
                            raise OSError("fixture lost the queue publication result")

                def retire_at_queue_sync(folder: Path) -> None:
                    sync(folder)
                    if boundary == "sync" and folder == queue.parent:
                        _ = self.staff_rows.pop(session, None)

                def retire_at_receipt_write(states: send.KeyStates) -> None:
                    write_keys(states)
                    if boundary == "receipt" and states.get(receipt, {"last": {}}).get("once_accepted"):
                        del self.staff_rows[session]

                initial = len(self.relayed)
                report = send.report_undeliverable_director_batch
                with (mock.patch.object(atomic_file, "sync_folder", side_effect=retire_at_publication),
                      mock.patch.object(send, "sync_folder", side_effect=retire_at_queue_sync),
                      mock.patch.object(send, "write_key_states", side_effect=retire_at_receipt_write),
                      mock.patch.object(send, "report_undeliverable_director_batch", wraps=report) as notices):
                    if boundary == "archive":
                        notices.return_value = False
                    released = send.release_director_batch(session, stopped=True)
                    self.assertEqual(released.outcome, "failed", released.detail)
                if boundary == "recovery":
                    entry, = send.read_queue(queue)
                    self.assertEqual(entry["key"], batch.receipt)
                    self.assertFalse(archive.exists())
                if boundary in ("recovery", "archive"):
                    self.assertEqual(len(self.relayed), initial)
                    send.record_once(batch.receipt)
                    released = send.release_director_batch(session, force=True)
                    self.assertEqual(released.outcome, "failed", released.detail)
                self.assertIn(body, archive.read_text())
                self.assertFalse(send.once_accepted(batch.receipt))
                self.assertEqual(send.read_queue(queue), [])
                self.assertEqual(send.release_director_batch(session, force=True).outcome, "skipped")
                self.assertEqual([item.to for item in self.relayed[initial:]],
                                 [f"uds:{self.root / 'fixture.sock'}", f"uds:{self.root / (current + '.sock')}"])
                self.assertEqual(send.pending(f"session:{sender}"), "")

        with self.subTest(legacy="unverified sender"):
            key = review_hold.BatchRecipientKey.director("legacy-without-sender")
            _ = review_hold.keep_producer_message(key,
                review_hold.ReviewMessage("original sender", 1, "Legacy report.", "session:sender-publication"),
                urgent=False, wait=review_hold.BatchWait.DIRECTOR)
            initial = len(self.relayed)
            for _ in range(2):
                self.assertEqual(send.release_director_batch("legacy-without-sender", force=True).outcome, "failed")
            self.assertEqual(len(self.relayed), initial)
            self.assertTrue(review_hold.has_producer_batch(key))
            archive, = key.state_path.with_suffix(".undeliverable").iterdir()
            self.assertIn("Legacy report.", archive.read_text())

    def test_director_group_releases_before_overflow_and_sends_a_large_message_directly(self) -> None:
        at = self.director_batch()
        first, second, large = "a" * 20_000, "b" * 20_000, "c" * 33_000
        self.assertEqual(self.send_director(first).outcome, "kept")
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=1)):
            self.assertEqual(self.send_director(second).outcome, "kept")
            delivered, = self.relayed
            self.assertIn(first, delivered.text)
            self.assertEqual(self.send_director(large).outcome, "sent")
        self.assertEqual(self.relayed[1].text, large)
        self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "sent")
        self.assertIn(second, self.relayed[2].text)
        self.assertFalse(review_hold.has_producer_batch(review_hold.BatchRecipientKey.director("recipient")))

    def test_producer_batch_skips_a_saved_key_without_a_repeat_window(self) -> None:
        at = self.producer_batch()
        key = ["--key", "producer-update"]
        self.assertEqual(self.send_producer("Original update.", *key).outcome, "kept")
        self.assertEqual(self.send_producer("Duplicate update.", *key).outcome, "skipped")
        self.release_producer_batch(at + timedelta(seconds=60))
        batch = self.batch_text(self.relayed[0])
        self.assertEqual(batch.count("Original update."), 1)
        self.assertNotIn("Duplicate update.", batch)
        self.assertEqual(len(self.relayed), 1)

    def test_due_producer_batch_reaches_the_current_session_after_clear(self) -> None:
        at = self.producer_batch()
        self.assertEqual(self.send_producer("Report saved before clear.").outcome, "kept")
        producer = self.staff_rows["recipient"]
        (self.root / "sessions/recipient.json").unlink()
        self.session("after-clear", producer.name)
        del self.staff_rows["after-clear"]
        self.staff_rows[producer.id] = replace(producer, current_session=staff.StaffId("after-clear"))
        hook = Path(__file__).resolve().parents[1] / "hooks/session-start-review-hold.py"
        main = cast(Callable[[], None], runpy.run_path(str(hook))["main"])
        payload = {"session_id": "after-clear", "source": "clear", "hook_event_name": "SessionStart"}
        with (mock.patch("sys.stdin", io.StringIO(json.dumps(payload))),
              mock.patch.object(send, "now", return_value=at + timedelta(seconds=60)),
              mock.patch.object(review_hold, "_start_release") as launch):
            main()
            launch.assert_called_once()
            command = cast(list[str], launch.call_args.args[0])
            self.assertEqual(command[-2:], ["release-producer-batch", str(producer.id)])
        callback, = [timer for timer in FakeProducerTimers(self.root).active_callbacks()
                     if timer.callback[1] == producer.id]
        self.run_producer_callback(at + timedelta(seconds=60), callback)
        delivered, = self.relayed
        self.assertEqual(delivered.to, f"uds:{self.root / 'after-clear.sock'}")
        self.assertEqual(self.batch_text(delivered).count("Report saved before clear."), 1)
        self.run_producer_callback(at + timedelta(seconds=120), callback)
        self.assertEqual(self.relayed, [delivered])

    def test_stale_continuation_cannot_record_acceptance(self) -> None:
        _ = self.director_batch()
        key = "agents-resume:recipient:stale"
        options = local_options(["--to", "session:recipient", "--from", "shutdown", "--summary", "agents lifecycle",
                                 "--text", review_hold.PAUSE_CONTINUATION, "--key", key, "--once-per-key"])
        with (mock.patch.object(send, "sender_stamp", return_value=send.UnavailableSender()),
              mock.patch.object(send, "keep_for_reader") as keep):
            result = send.send(options)
            self.assertEqual(result.outcome, "refused", result.detail)
            self.assertFalse(send.once_accepted(key))
            keep.assert_not_called()

    def test_urgent_batch_refunds_the_reservation_after_a_busy_release_lock(self) -> None:
        at = self.producer_batch()
        row = self.staff_rows["recipient"]
        address = send.StableRecipient(send.staff_queue_key(row.id))
        message = send.Message(address.value, "fixture", "Report", "Urgent report.", None, urgent=True)
        saved = review_hold.ReviewMessage(message.sender, at.timestamp(), message.text)
        with (mock.patch.object(review_hold, "keep_producer_message", side_effect=review_hold.DirectorReleaseLockBusy()),
              mock.patch.object(repeat_guard, "cancel", wraps=repeat_guard.cancel) as cancel,
              self.assertRaises(send.UrgentStateBusy)):
            _ = send.keep_producer_send(message, row, address, address, at, None, urgent=True, saved=saved)
        cancel.assert_called_once()

    def test_unsaved_producer_batch_refunds_the_reservation_in_process(self) -> None:
        _ = self.producer_batch()
        _ = write_config_fixture(self.root / "config/send_repeat_guard.conf", "repeat_count=3\n")
        with (mock.patch.object(review_hold, "keep_producer_message", side_effect=OSError("offline")),
              mock.patch.object(repeat_guard, "bounded", wraps=repeat_guard.bounded) as guard):
            for _ in range(3):
                self.assertNotEqual(self.send_producer("Report.").outcome, "held")
            self.assertNotIn("cancel", [call.args[0] for call in guard.call_args_list])
        self.assertEqual(self.send_producer("Report.").outcome, "kept")

    def test_due_producer_batch_survives_a_timer_start_failure(self) -> None:
        at = self.producer_batch()
        refusal = self.root / "refuse-producer-timer"
        refusal.touch()
        with redirect_stderr(io.StringIO()) as errors, mock.patch.object(review_hold, "_start_release"):
            self.assertEqual(self.send_producer("Report with no timer.").outcome, "kept")
        self.assertIn("producer batch timer:", errors.getvalue())
        self.assertEqual(self.relayed, [])
        refusal.unlink()
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=60)):
            _ = self.send_producer("Report that triggers the release.")
        self.assertEqual(len(self.relayed), 1)
        self.assertIn("Report with no timer.", self.batch_text(self.relayed[0]))
        self.release_producer_batch(at + timedelta(seconds=120))
        delivery = "\n".join(self.batch_text(message) for message in self.relayed)
        self.assertEqual(delivery.count("Report with no timer."), 1)
        self.assertEqual(delivery.count("Report that triggers the release."), 1)

        checkpoints: tuple[tuple[str, Literal["before", "after"]], ...] = (
            ("reserve_producer_batch", "before"),
            ("file_release", "after"),
        )
        for checkpoint, when in checkpoints:
            with self.subTest(checkpoint=checkpoint):
                self.relayed.clear()
                at += timedelta(minutes=3)
                report = f"Report saved before {checkpoint}."
                with mock.patch.object(send, "now", return_value=at):
                    self.assertEqual(self.send_producer(report).outcome, "kept")
                timers = FakeProducerTimers(self.root)
                callback, = timers.active_callbacks()
                self.assertIn(f"--on-unit-inactive={review_hold.batch_retry_seconds()}s", callback.arguments)
                stop_in_child(
                    lambda: self.run_producer_callback(at + timedelta(minutes=1), callback),
                    review_hold, checkpoint, when=when,
                )
                retry, = timers.active_callbacks()
                self.assertEqual(retry.unit, callback.unit)
                self.run_producer_callback(at + timedelta(minutes=2), retry)
                delivered, = self.relayed
                self.assertEqual(self.batch_text(delivered).count(report), 1)
                self.assertEqual(timers.active_callbacks(), [])

        with self.subTest(checkpoint="first message save"):
            at += timedelta(minutes=3)
            report = "Report saved before the first send stopped."
            with mock.patch.object(send, "now", return_value=at):
                stop_in_child(lambda: self.send_producer(report), review_hold, "_write_state", argument=1,
                              matches=lambda state: isinstance(state, review_hold.RecipientBatchState)
                              and any(item.text == report for item in state.messages))
            timers = FakeProducerTimers(self.root)
            callback, = timers.active_callbacks()
            self.relayed.clear()
            self.run_producer_callback(at + timedelta(minutes=1), callback)
            self.run_producer_callback(at + timedelta(minutes=2), callback)
            delivered, = self.relayed
            self.assertEqual(self.batch_text(delivered).count(report), 1)

    def test_a_bad_hold_does_not_block_a_ready_batch(self) -> None:
        at = self.producer_batch()
        ready = "Report in the ready batch."
        self.assertEqual(self.send_producer(ready).outcome, "kept")
        source = review_hold.BatchRecipientKey("damaged").state_path
        bad = json.dumps({"messages": [{"sender": "impl", "sent": 10**400, "text": "Bad timestamp."}]})
        _ = source.write_text(bad, encoding="utf-8")

        with redirect_stderr(io.StringIO()) as errors:
            self.release_producer_batch(at + timedelta(seconds=60))

        delivered, = self.relayed
        self.assertIn(ready, self.batch_text(delivered))
        self.assertEqual(source.read_text(encoding="utf-8"), bad)
        self.assertIn(f"saved review messages: {source}:", errors.getvalue())

    def test_producer_batch_recovers_keys_after_acceptance(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        at = self.producer_batch()
        args = ("--key", "producer-acceptance", "--repeat-minutes", "30")
        self.assertEqual(self.send_producer("Report to accept once.", *args).outcome, "kept")
        callback = FakeProducerTimers(self.root).callbacks()[-1]
        with mock.patch.object(send, "record_released_acceptances", side_effect=OSError("fixture key write failed")):
            self.run_producer_callback(at + timedelta(seconds=60), callback, expected=3)
        delivered, = self.relayed
        self.assertIn("Report to accept once.", self.batch_text(delivered))
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=90)):
            self.assertEqual(self.send_producer("Report to accept once.", *args).outcome, "skipped")
            self.assertEqual(self.send_producer("Repeat after the write failed.", *args).outcome, "skipped")
            _ = send.release_producer_batch(review_hold.BatchRecipientKey("recipient"))
            self.assertEqual(self.send_producer("Repeat after recovery.", *args).outcome, "skipped")
        self.assertEqual(self.relayed, [delivered])

        def relay_batch(message: send.Message, timeout: float) -> send.Result:
            acceptance = message.acceptance
            assert isinstance(acceptance, send.StaffTransportAcceptance)
            acceptance.start()
            result = self.relay(message, timeout)
            acceptance.save_proof("accepted")
            return result

        _ = write_config_fixture(self.root / "config/staff.conf", "# range: 1..\ndelivery_receipt_days=7\n")
        staff_path = self.root / "staff.json"
        with (isolated_staff_file(staff_path, {"NOTIFIER_SESSIONS_DIR": str(self.root / "sessions")}),
              mock.patch.object(staff, "snapshot", staff.mirror_authority_snapshot),
              mock.patch.object(staff, "local_snapshot", staff.mirror_authority_snapshot),
              mock.patch.object(staff, "authority_snapshot", staff.mirror_authority_snapshot)):
            for published, retry_outcome in ((False, "kept"), (True, "pending")):
                with self.subTest(published=published):
                    name = f"i1716-{uuid4().hex[:8]}-1-producer"
                    native = staff.native_id(fixture_runtime_id(name))
                    self.session(native, name)
                    identity = staff.StaffId(fixture_runtime_id(f"{name}-staff"))
                    producer = staff.StaffRow(identity, "test_producer", name, staff.StaffRoot(), current_session=native)
                    write_text_atomic(staff_path, json.dumps({"schema": 2, "rows": [producer.to_json()]}))
                    _ = staff.publish_owner(producer, native, "claude", send.machine(), started_at=at)
                    report = f"Report for {name}."
                    delivery_id = f"{name}-delivery"
                    options = local_options(["--to", f"staff:{identity}", "--from", "fixture", "--text", report,
                                             "--delivery-id", delivery_id])
                    batch_key = review_hold.BatchRecipientKey(identity)
                    batch_path = batch_key.state_path
                    replace_file = os.replace
                    sync_folder = atomic_file.sync_folder

                    def refuse_publication(source: Path, destination: Path) -> None:
                        if Path(destination) == batch_path and report in Path(source).read_text():
                            raise OSError(errno.ENOSPC, "fixture filesystem full")
                        replace_file(source, destination)

                    def refuse_folder_sync(folder: Path) -> None:
                        if folder == batch_path.parent and batch_path.exists() and report in batch_path.read_text():
                            raise OSError(errno.EIO, "fixture folder sync failure")
                        sync_folder(folder)

                    write_fault = (mock.patch.object(atomic_file, "sync_folder", side_effect=refuse_folder_sync)
                                   if published else
                                   mock.patch.object(os, "replace", side_effect=refuse_publication))
                    before = len(self.relayed)
                    with write_fault:
                        first = send.send(options)
                    self.assertIn("durability unconfirmed" if published else "previous content retained", first.detail)
                    self.assertEqual(len(self.relayed), before)
                    retry = send.send(options)
                    self.assertEqual(retry.outcome, retry_outcome, retry.detail)
                    if published:
                        self.assertEqual(first.outcome, "pending", first.detail)
                        self.assertIn(delivery_id, retry.detail)
                    else:
                        self.assertEqual(first.outcome, "kept", first.detail)
                        self.assertEqual(send.send(options).outcome, "skipped")
                    with (mock.patch.object(send, "now", return_value=at + timedelta(minutes=1)),
                          mock.patch.object(send, "relay", side_effect=relay_batch)):
                        released = send.release_producer_batch(batch_key)
                    self.assertEqual(released.outcome, "sent", released.detail)
                    report_delivery, = self.relayed[before:]
                    self.assertEqual(self.batch_text(report_delivery).count(report), 1)

    def test_producer_timer_and_send_race_delivers_each_report_once(self) -> None:
        at = self.producer_batch()
        self.assertEqual(self.send_producer("Report before the race.").outcome, "kept")
        due = at + timedelta(seconds=60)
        start = Barrier(2, timeout=TEST_HANG_GUARD_SECS)

        def release() -> None:
            _ = start.wait()
            result = send.release_producer_batch(review_hold.ProducerBatchKey("recipient"))
            self.assertIn(result.outcome, ("sent", "skipped"), result.detail)

        def report() -> None:
            _ = start.wait()
            result = self.send_producer("Report during the race.")
            self.assertEqual(result.outcome, "kept", result.detail)

        with mock.patch.object(send, "now", return_value=due), ThreadPoolExecutor(2) as workers:
            releasing = workers.submit(release)
            reporting = workers.submit(report)
            releasing.result(timeout=TEST_HANG_GUARD_SECS)
            reporting.result(timeout=TEST_HANG_GUARD_SECS)
        self.release_producer_batch(due + timedelta(seconds=60))
        self.release_producer_batch(due + timedelta(seconds=120))
        messages = "\n".join(self.batch_text(message) for message in self.relayed)
        for body in ("Report before the race.", "Report during the race."):
            self.assertEqual(messages.count(body), 1)

    def test_once_queue_drain_records_acceptance_without_staff_calls_under_the_lock(self) -> None:
        key = "agents-resume:recipient:2026-11-24T08:31:00-08:00"
        options = local_options(["--to", "session:recipient", "--key", key, "--once-per-key",
                                 "--text", "Continue where you stopped."])
        self.assertEqual(send.send(options).outcome, "queued")
        with send.key_states() as states:
            del states[key]
        self.session("recipient", "Recipient")
        membership = staff.snapshot()

        def read_staff() -> staff.StaffSnapshot:
            with (self.root / ".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return membership

        with (mock.patch.object(staff, "snapshot", side_effect=read_staff) as read,
              mock.patch.object(staff, "initial_snapshot", side_effect=AssertionError("unexpected staff read")),
              mock.patch.object(staff, "set_hold", side_effect=AssertionError("unexpected staff write"))):
            self.assertEqual(send.pending("session:recipient").count("Continue where you stopped."), 1)
        read.assert_called_once_with()
        self.assertEqual(send.pending("session:recipient"), "")
        self.assertEqual(send.send(options), send.Result("skipped", send.ONCE_ACCEPTED))

    def test_once_recovery_reads_kept_messages_outside_the_key_lock(self) -> None:
        at = self.director_batch()
        _, batch, _ = self.pending_director_group(at)
        send.STATE.mkdir(exist_ok=True)

        def kept(key: str) -> bool:
            self.assertEqual(key, batch.receipt)
            with (send.STATE / ".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True

        with (mock.patch.object(send, "now", return_value=at),
              mock.patch.object(review_hold, "kept_once", side_effect=kept) as read):
            self.assertTrue(send.recover_once(batch.receipt))
        read.assert_called_once_with(batch.receipt)
        self.assertTrue(send.once_accepted(batch.receipt))

    def test_once_queue_drain_retries_when_output_stops_after_the_receipt(self) -> None:
        key = "agents-resume:recipient:2026-11-24T08:31:00-08:00"
        address = "session:recipient"
        body = "Continue where you stopped."
        options = local_options(["--to", address, "--key", key, "--once-per-key", "--text", body])
        self.assertEqual(send.send(options).outcome, "queued")
        with send.key_states() as states:
            del states[key]
        self.session("recipient", "Recipient")
        path = send.queue_path("session-recipient")
        with (redirect_stdout(io.StringIO()) as first,
              mock.patch.object(first, "write", side_effect=OSError("fixture drain interruption")),
              self.assertRaisesRegex(OSError, "fixture drain interruption")):
            _ = send.pending(address, emit=True)
        self.assertEqual(first.getvalue(), "")
        self.assertTrue(path.exists())
        self.assertTrue(send.once_accepted(key))
        self.assertEqual(send.send(options), send.Result("skipped", send.ONCE_ACCEPTED))
        with redirect_stdout(io.StringIO()) as retry:
            _ = send.pending(address, emit=True)
        self.assertEqual(retry.getvalue().count(body), 1)
        self.assertFalse(path.exists())

    def test_once_send_reaches_the_original_recipient_after_a_definite_failure(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        self.session("recipient", "Recipient")
        key = "test-continuation"
        options = local_options(["--to", "session:recipient", "--key", key, "--once-per-key",
                                 "--text", "Continue where you stopped."])
        self.outcome = send.Result("failed", "fixture delivery failure")
        reader = self.staff_rows["id-1"]
        _ = self.enterContext(mock.patch.object(staff, "require_duty_holder", return_value=reader))
        wake = self.enterContext(mock.patch.object(review_hold, "request_kept_delivery"))
        result = send.send(options)
        self.assertEqual(result.outcome, "kept")
        self.assertIn("fixture delivery failure", result.detail)
        self.assertTrue(send.once_accepted(key))
        wake.assert_any_call("session:recipient")
        wake.assert_any_call(reader.id)
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertIn("Continue where you stopped.", notice["text"])
        queued, = send.read_queue(send.queue_for("session:recipient"))
        self.assertEqual(queued["key"], key)
        self.outcome = send.Result("sent", "fixture delivery confirmed")
        self.assertEqual(send.send(options), send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertEqual(send.deliver_kept(staff.StaffId("session:recipient")), 0)
        self.assertEqual(send.deliver_kept(staff.StaffId("session:recipient")), 0)
        self.assertEqual([item.text for item in self.relayed], ["Continue where you stopped."] * 2)
        self.assertFalse(send.read_queue(send.queue_for("session:recipient")))

    def test_accepted_legacy_once_key_skips_without_reading_staff(self) -> None:
        self.session("recipient", "Recipient")
        key = "legacy-continuation"
        message = ["--key", key, "--once-per-key", "--text", "Continue where you stopped."]
        native = local_options(["--to", "session:recipient", *message])
        fixed = local_options(["--to", "recipient", "--recipient-kind", "unit", *message])
        live_staff = local_options(["--to", "staff:7c0e5a3e-2f4b-4c1d-9a8e-3b6f1d2c4e5a", *message])
        self.assertEqual(send.send(native).outcome, "sent")
        self.assertTrue(send.once_accepted(key))
        with (mock.patch.object(staff, "local_snapshot", side_effect=AssertionError("unexpected staff read")),
              mock.patch.object(staff, "snapshot", side_effect=AssertionError("unexpected staff read")),
              mock.patch.object(staff, "authority_snapshot", side_effect=AssertionError("unexpected staff read"))):
            for options in (native, fixed, live_staff):
                with self.subTest(target=options.to):
                    self.assertEqual(send.send_once(options, key), send.Result("skipped", send.ONCE_ACCEPTED))

    def test_once_send_reclaims_a_dead_owner_before_the_relay(self) -> None:
        self.session("recipient", "Recipient")
        key = "interrupted-before-relay"
        options = local_options(["--to", "recipient", "--recipient-kind", "unit", "--key", key,
                                 "--once-per-key", "--text", "Continue where you stopped."])
        stop_in_child(lambda: send.send(options), send, "relay", when="before")

        session_record = self.root / "sessions/recipient.json"
        recorded = session_record.read_text(encoding="utf-8")
        session_record.unlink()
        self.assertEqual(send.send(options).outcome, "pending")
        self.assertEqual(self.relayed, [])

        _ = session_record.write_text(recorded, encoding="utf-8")
        self.assertEqual(send.send(options).outcome, "sent")
        self.assertEqual(send.send(options), send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertEqual([message.key for message in self.relayed], [key])

    def test_once_send_recovers_a_relay_receipt_after_the_sender_dies(self) -> None:
        self.session("recipient", "Recipient")
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed):
                key = f"interrupted-after-relay-{confirmed}"
                delivered = self.root / key
                options = local_options(["--to", "session:recipient", "--key", key, "--once-per-key",
                                         "--text", "Continue where you stopped."])

                def forward(message: send.Message, *_args: object) -> send.RelayTransportResponse:
                    claim = message.direct_relay_claim
                    assert isinstance(claim, send.DirectRelayClaim)
                    _ = send.mark_direct_relay_write(claim)
                    with delivered.open("a", encoding="utf-8") as log:
                        _ = log.write(message.text + "\n")
                    return send.RelayTransportResponse(0, "", "", message.to,
                        send.RelayRequestForwarded("fixture-tool", send.agent_text(message, via_relay=True)))

                with (mock.patch.object(send, "relay", RELAY),
                      mock.patch.object(send, "claude_binary", return_value="fixture-claude"),
                      mock.patch.object(accounts, "account_for_unscoped_launch", return_value=accounts.LegacyHomeLaunch()),
                      mock.patch.object(models_registry, "claude_model", return_value="fixture"),
                      mock.patch("scripts.whoami.mac_fallback_token.prepare_child", return_value=False),
                      mock.patch.object(send, "_bound_relay", side_effect=forward),
                      mock.patch.object(send, "read_relay", return_value=send.CheckedRelayAcceptance("fixture-tool", "fixture"))):
                    stop_in_child(lambda: send.send(options), send, "relay" if confirmed else "read_relay",
                                  when="after" if confirmed else "before")
                    result = send.send(options)
                self.assertEqual(result.outcome, "skipped" if confirmed else "kept")
                if not confirmed:
                    self.assertIn("Continue where you stopped.", send.pending("session:recipient"))
                self.assertEqual(send.pending("session:recipient"), "")
                self.assertEqual(delivered.read_text(encoding="utf-8").splitlines(), ["Continue where you stopped."])

    def test_pause_relay_accepts_only_the_transcript_from_its_saved_relay(self) -> None:
        files = review_hold.PauseFiles(staff.StaffId("director"), "agents-resume:director:pause")
        files.sealed_path.parent.mkdir(parents=True, exist_ok=True)
        _ = files.sealed_path.write_text("Held message.")
        address = "session:recipient"
        attempt = send.PendingDelivery(
            started="2026-12-08T18:29:34+00:00", limit_seconds=40, once_per_key=True,
            recipient={"kind": "conversation", "machine": send.machine(), "conversation": "recipient"},
            postmaster=send.RelayAcceptanceUnconfirmed(
                stage="relay-unconfirmed", entry_id="f" * 32, owner_pid=123, owner_start="456"))
        send.write_key_states({files.continuation_key: {"last": {}, "pending": {address: attempt}}})
        source = self.root / ".claude2/projects/original/recipient.jsonl"
        source.parent.mkdir(parents=True)
        body = f"{review_hold.PAUSE_CONTINUATION}\n\n{review_hold.PAUSE_FILE_NOTICE}{files.sealed_path}."
        origin: dict[str, str | int] = {
            "kind": "peer", "name": "relay/shutdown", "verifiedPeerPid": 123,
            "verifiedPeerProcStart": "wrong-lifetime", "body": body,
        }
        record: dict[str, object] = {"type": "attachment", "sessionId": "recipient", "attachment": {
            "type": "queued_command", "commandMode": "prompt", "isMeta": True, "origin": origin,
        }}
        options = local_options(["--to", address, "--from", "shutdown", "--summary", "agents lifecycle",
                                 "--key", files.continuation_key, "--once-per-key",
                                 "--text", review_hold.PAUSE_CONTINUATION])
        _ = source.write_text(stream(record))
        self.assertEqual(send.send(options).outcome, "pending")
        self.assertFalse(send.once_accepted(files.continuation_key))

        origin["verifiedPeerProcStart"] = "456"
        _ = source.write_text(stream(record))
        self.assertEqual(send.send(options), send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertTrue(send.once_accepted(files.continuation_key))
        self.assertEqual(send.send(options), send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertEqual(self.relayed, [])

    def test_once_send_allows_matching_message_and_recipient_keys(self) -> None:
        self.session("recipient", "Recipient")
        options = local_options(["--to", "session:recipient", "--key", "once", "--recipient-key", "once",
                                 "--once-per-key", "--text", "Continue where you stopped."])
        self.assertEqual(send.send(options).outcome, "sent")
        self.assertEqual(send.send(options), send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertEqual(len(self.relayed), 1)

    def test_urgent_send_delivers_the_active_producer_batch_once(self) -> None:
        for flag in ("argument", "prefix", "interrupted release", "lost Codex reply",
                     "Codex prepared", "Codex prepared before thread change", "announcement"):
            with self.subTest(flag=flag):
                at = self.producer_batch()
                if "Codex" in flag:
                    self.check_codex_batch_recovery(at, flag)
                    continue
                if flag == "announcement":
                    report = "Report held before the announcement."
                    self.assertEqual(self.send_producer(report).outcome, "kept")
                    key = review_hold.BatchRecipientKey(str(self.staff_rows["recipient"].id))
                    held = key.state_path.read_bytes()
                    body = "Announcement during the producer batch."
                    args = ("--announcement", "--key", "batch-announcement", "--repeat-minutes", "30")
                    result = self.send_producer(body, *args)
                    self.assertEqual(result.outcome, "sent", result.detail)
                    self.assertEqual(self.log()[-1]["outcome"], "sent")
                    self.assertEqual(self.send_producer(body, *args).outcome, "sent")
                    self.assertEqual([message.text for message in self.relayed], [body, body])
                    self.assertEqual(key.state_path.read_bytes(), held)
                    self.release_producer_batch(at + timedelta(seconds=60))
                    self.assertEqual(len(self.relayed), 3)
                    self.assertEqual(self.batch_text(self.relayed[2]).count(report), 1)
                    continue
                self.assertEqual(self.send_producer("Report to include.").outcome, "kept")
                self.assertEqual(self.relayed, [])
                timers = FakeProducerTimers(self.root)
                if flag == "interrupted release":
                    callback, = timers.active_callbacks()
                    with mock.patch.object(send, "relay", return_value=send.Result("failed", "fixture refused the send")):
                        self.run_producer_callback(at + timedelta(seconds=60), callback, expected=3)
                args = ("Check the build.", "--urgent") if flag == "argument" else ("URGENT: Check the build.",)
                self.assertEqual(self.send_producer(*args).outcome, "sent")
                urgent, = self.relayed
                self.assertTrue(send.agent_text(urgent, via_relay=True).startswith("URGENT:"))
                self.assertEqual(urgent.text.count("Check the build."), 1)
                if flag == "interrupted release":
                    self.assertNotIn("Report to include.", self.batch_text(urgent))
                    retry, = timers.active_callbacks()
                    self.run_producer_callback(at + timedelta(seconds=90), retry)
                    _, report = self.relayed
                    self.assertNotIn("Check the build.", self.batch_text(report))
                else:
                    report = urgent
                self.assertEqual(self.batch_text(report).count("Report to include."), 1)
                self.assertEqual(timers.active_callbacks(), [])
                delivered = self.relayed.copy()
                self.release_producer_batch(at + timedelta(seconds=120))
                self.assertEqual(self.relayed, delivered)
                self.relayed.clear()

    def test_urgent_send_reaches_a_producer_at_once_while_nate_types(self) -> None:
        at = self.producer_batch()
        key = review_hold.BatchRecipientKey(str(self.staff_rows["recipient"].id))
        before = "Report before nate types."
        after = "Report while nate types."
        self.assertEqual(self.send_producer(before).outcome, "kept")
        original, = FakeProducerTimers(self.root).active_callbacks()
        review_hold.record_user_prompt(key, at.timestamp() + 57)
        self.run_producer_callback(at + timedelta(seconds=60), original)
        self.assertEqual(self.relayed, [])

        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=62)):
            self.assertEqual(self.send_producer(after).outcome, "kept")
            self.assertEqual(self.relayed, [])
            result = self.send_producer("Check the build.", "--urgent")
        self.assertEqual(result.outcome, "sent", result.detail)
        urgent, = self.relayed
        self.assertTrue(send.agent_text(urgent, via_relay=True).startswith("URGENT:"))
        self.assertEqual(urgent.text.count("Check the build."), 1)
        batch = self.batch_text(urgent)
        self.assertEqual(batch.count(before), 1)
        self.assertEqual(batch.count(after), 1)
        self.release_producer_batch(at + timedelta(seconds=120))
        self.assertEqual(self.relayed, [urgent])

    def test_a_producer_group_costs_one_transport_call_and_keeps_sent_order(self) -> None:
        at = self.producer_batch()
        calls: list[float] = []
        relay = send.relay

        def counted(message: send.Message, timeout: float) -> send.Result:
            started = time.monotonic()
            try:
                return relay(message, timeout)
            finally:
                calls.append(time.monotonic() - started)

        reports = [(2, "Third by clock."), (0, "First by clock."), (1, "Second by clock.")]
        with mock.patch.object(send, "relay", side_effect=counted):
            for offset, body in reports:
                with mock.patch.object(send, "now", return_value=at + timedelta(seconds=offset)):
                    self.assertEqual(self.send_producer(body).outcome, "kept")
            self.assertEqual(calls, [])
            self.release_producer_batch(at + timedelta(seconds=60))
            self.release_producer_batch(at + timedelta(seconds=120))
        self.assertEqual(len(calls), 1)
        delivered, = self.relayed
        text = self.batch_text(delivered)
        self.assertLess(text.index("First by clock."), text.index("Second by clock."))
        self.assertLess(text.index("Second by clock."), text.index("Third by clock."))

    def test_a_codex_producer_group_moves_to_the_pause_and_back_once(self) -> None:
        at = self.producer_batch()
        daemon = self.daemon_owner()
        entry = daemon_session_row(daemon, "recipient", "Recipient")
        (self.root / "sessions/recipient.json").unlink()
        inbox = self.root / "codex-batch-inbox.json"
        _ = inbox.write_text("[]")
        report = "Codex producer report before the pause."

        def queue(_daemon: codex_daemon.CodexDaemon, thread_id: str, text: str, *,
                  timeout: float, message_id: str, before_request: Callable[[], None] | None = None) -> codex_daemon.QueueResult:
            del timeout
            if before_request is not None:
                before_request()
            accepted = cast(list[list[str]], json.loads(inbox.read_text()))
            accepted.append([thread_id, message_id, text])
            _ = inbox.write_text(json.dumps(accepted))
            return codex_daemon.Queued()

        def received(path: Path, thread: str, message_id: str, text: str, *, timeout: float) -> codex_daemon.BatchReceipt:
            del path, timeout
            found = [thread, message_id, text] in cast(list[list[str]], json.loads(inbox.read_text()))
            return codex_daemon.BatchReceipt.RECEIVED if found else codex_daemon.BatchReceipt.ABSENT

        with (mock.patch.object(roster, "roster", return_value=roster.Roster([entry], [])),
              mock.patch.object(codex_daemon, "queue", side_effect=queue),
              mock.patch.object(codex_daemon, "batch_received", side_effect=received)):
            kept = send.send(local_options(["--to", "codex:recipient", "--from", "fixture", "--text", report]))
            self.assertEqual(kept.outcome, "kept", kept.detail)
            callback, = FakeProducerTimers(self.root).active_callbacks()
            row = self.pause_producer(at)
            self.run_producer_callback(at + timedelta(seconds=60), callback)
            self.assertEqual(json.loads(inbox.read_text()), [])
            with mock.patch.object(send, "now", return_value=at + timedelta(seconds=61)):
                resumed = send.send(self.resume_recipient(row))
            self.assertEqual(resumed.outcome, "sent", resumed.detail)
            self.run_producer_callback(at + timedelta(seconds=120), callback)
        (_, _, continuation), = cast(list[list[str]], json.loads(inbox.read_text()))
        notice = next(line for line in continuation.splitlines() if line.startswith(review_hold.PAUSE_FILE_NOTICE))
        saved = Path(notice.removeprefix(review_hold.PAUSE_FILE_NOTICE).removesuffix(".")).read_text(encoding="utf-8")
        self.assertEqual(saved.count(report), 1)

    def test_codex_batch_crash_after_the_marker_sends_again_at_once_after_a_complete_miss(self) -> None:
        at = self.producer_batch()
        owner = self.daemon_owner()
        owner.socket.parent.mkdir(parents=True)
        row = daemon_session_row(owner, "recipient", "Recipient")
        (self.root / "sessions/recipient.json").unlink()
        key = review_hold.BatchRecipientKey("recipient")
        transport: list[str] = []
        copies: list[dict[str, object]] = []

        def daemon(connection: socket.socket) -> None:
            reply(connection, receive_frame(connection), {})
            self.assertEqual(receive_frame(connection)["method"], "initialized")
            try:
                request = receive_frame(connection)
            except EOFError:
                return
            transport.append(cast(str, request["method"]))
            if request["method"] == "thread/queue/add":
                copies.append(cast(dict[str, object], request["params"]))
                reply(connection, request, {"result": "accepted", "queueItemId": "fixture-id"})
                return
            reply(connection, request, {"data": []})
            if request["method"] == "thread/queue/list":
                history = receive_frame(connection)
                transport.append(cast(str, history["method"]))
                reply(connection, history, {"data": []})

        with (FakeDaemon(owner.socket, daemon, repeat=True),
              mock.patch.object(roster, "roster", return_value=roster.Roster([row], []))):
            for body in ("First report.", "Second report."):
                result = send.send(local_options(["--to", "codex:recipient", "--text", body]))
                self.assertEqual(result.outcome, "kept", result.detail)
            with mock.patch.object(send, "now", return_value=at + timedelta(minutes=1)):
                stop_in_child(lambda: send.release_producer_batch(key), send, "mark_batch_submitting")
                batch = review_hold.reserved_batch(key)
                assert isinstance(batch, review_hold.ReservedMessageBatch)
                saved = send.read_key_states()[batch.receipt].get("codex_batch_queue")
                assert saved is not None
                result = send.release_producer_batch(key)
                self.assertEqual(result.outcome, "sent", result.detail)
                self.assertFalse(review_hold.has_producer_batch(key))
                self.assertEqual(send.release_producer_batch(key).outcome, "skipped")
        self.assertEqual(transport, ["thread/queue/list", "thread/turns/list", "thread/queue/add"])
        copy, = copies
        self.assertEqual(copy["clientUserMessageId"], saved["message_id"])
        notice, = cast(list[dict[str, str]], copy["input"])
        self.assertNotIn("This notice may repeat.", notice["text"])
        location = re.search(r'held messages in ([^\n]+), under "([^"\n]+)"', notice["text"])
        assert location is not None
        saved_text = Path(location[1]).read_text()
        self.assertEqual(saved_text.count("First report."), 1)
        self.assertEqual(saved_text.count("Second report."), 1)
        self.assertFalse(review_hold.uncertain_batch_log(key.state_path).exists())

    def test_codex_batch_lost_reply_sends_one_copy_with_the_same_id_after_a_complete_miss(self) -> None:
        at, key, submitted = self.codex_batch_receipts(lambda: codex_daemon.BatchReceipt.ABSENT, confirm_second=True)
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=60)):
            result = send.release_producer_batch(key)
        self.assertEqual(result.outcome, "sent", result.detail)
        (first_id, first), (second_id, second) = submitted
        self.assertEqual((second_id, second), (first_id, first))
        self.assertNotIn("This notice may repeat.", first)
        self.assertFalse(review_hold.has_producer_batch(key))

    def test_codex_batch_failed_receipt_read_keeps_the_group_pending_with_no_copy(self) -> None:
        receipts = [codex_daemon.BatchReceipt.UNKNOWN]
        at, key, submitted = self.codex_batch_receipts(lambda: receipts[-1], confirm_second=False)
        _ = write_config_fixture(self.root / "config/send.conf", "receipt_scan_max_seconds=720")
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=60)):
            self.assertIsInstance(send.release_producer_batch(key), send.CodexBatchPending)
        with mock.patch.object(send, "now", return_value=at + timedelta(minutes=10)):
            self.assertIsInstance(send.release_producer_batch(key), send.CodexBatchPending)
        self.assertEqual(len(submitted), 1)
        self.assertIsInstance(review_hold.reserved_batch(key), review_hold.ReservedMessageBatch)
        self.assertFalse(review_hold.uncertain_batch_log(key.state_path).exists())
        receipts.append(codex_daemon.BatchReceipt.RECEIVED)
        with mock.patch.object(send, "now", return_value=at + timedelta(minutes=11)):
            arrival = codex_daemon.UnknownClient(
                f"A Codex client in {self.daemon_owner().home} has no thread claim", "codex:recipient")
            self.assertEqual(send.release_producer_batch(key), send.Result("skipped", send.ONCE_ACCEPTED, arrival=arrival))
        self.assertEqual(len(submitted), 1)
        self.assertFalse(review_hold.has_producer_batch(key))

    def test_urgent_send_while_a_codex_group_is_pending_goes_at_once_alone(self) -> None:
        at, key, submitted = self.codex_batch_receipts(lambda: codex_daemon.BatchReceipt.UNKNOWN, confirm_second=False)
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=60)):
            self.assertIsInstance(send.release_producer_batch(key), send.CodexBatchPending)
            result = send.send(local_options(["--to", "codex:recipient", "--text", "Check the build now.", "--urgent"]))
        self.assertEqual(result.outcome, "sent", result.detail)
        (group_id, group), (urgent_id, urgent) = submitted
        self.assertNotEqual(urgent_id, group_id)
        self.assertIn("Check the build now.", urgent)
        self.assertNotIn("Report for the producer.", urgent)
        self.assertNotIn("Check the build now.", group)
        self.assertIsInstance(review_hold.reserved_batch(key), review_hold.ReservedMessageBatch)

    def test_codex_batch_finishes_a_claude_retry_after_a_complete_miss(self) -> None:
        at = self.producer_batch()
        owner = self.daemon_owner()
        codex = daemon_session_row(owner, "recipient", "Recipient")
        (self.root / "sessions/recipient.json").unlink()
        key = review_hold.BatchRecipientKey("recipient")
        submitted: list[tuple[Path, str, str, str]] = []

        def queue(daemon: codex_daemon.CodexDaemon, thread_id: str, text: str, *,
                  timeout: float, message_id: str, before_request: Callable[[], None]) -> codex_daemon.QueueResult:
            self.assertGreater(timeout, 0)
            before_request()
            submitted.append((daemon.socket, thread_id, message_id, text))
            return codex_daemon.QueueUnconfirmed("fixture lost the queue reply")

        def received(path: Path, thread: str, message_id: str, text: str, *, timeout: float) -> codex_daemon.BatchReceipt:
            self.assertGreater(timeout, 0)
            self.assertIn((path, thread, message_id, text), submitted)
            return codex_daemon.BatchReceipt.ABSENT

        with (mock.patch.object(roster, "roster", return_value=roster.Roster([codex], [])) as observe,
              mock.patch.object(codex_daemon, "queue", side_effect=queue),
              mock.patch.object(codex_daemon, "batch_received", side_effect=received)):
            result = send.send(local_options(["--to", "codex:recipient", "--text", "Report for the producer."]))
            self.assertEqual(result.outcome, "kept", result.detail)
            with mock.patch.object(send, "now", return_value=at + timedelta(seconds=60)):
                self.assertIsInstance(send.release_producer_batch(key), send.CodexBatchPending)
            batch = review_hold.reserved_batch(key)
            assert isinstance(batch, review_hold.ReservedMessageBatch)

            claude = self.claude_row("claude-retry", "Claude retry")
            del self.staff_rows["claude-retry"]
            self.staff_rows["recipient"] = replace(self.staff_rows["recipient"], current_session=staff.StaffId("claude-retry"))
            observe.return_value = roster.Roster([claude], [])
            with mock.patch.object(send, "now", return_value=at + timedelta(seconds=120)):
                stop_in_child(lambda: send.release_producer_batch(key), send, "_reserve_claude_delivery",
                              argument=3, matches=bool)
            claims = send.pending_deliveries(send.read_key_states()[batch.receipt])
            (claim,) = [attempt["postmaster"] for attempt in claims.values() if "postmaster" in attempt]
            self.assertEqual(claim["stage"], "direct-relay-ready")
            with mock.patch.object(send, "now", return_value=at + timedelta(seconds=121)):
                result = send.release_producer_batch(key)
            self.assertEqual(result.outcome, "sent", result.detail)
            # After a complete miss, the lost reply gives one more copy with the same ID.
            first, second = submitted
            self.assertEqual(first, second)
            self.assertEqual(len(self.relayed), 1)
            self.assertFalse(review_hold.has_producer_batch(key))

    def test_codex_batch_with_a_legacy_unmarked_pane_sends_again_at_once(self) -> None:
        at = self.producer_batch()
        owner = self.daemon_owner()
        row = replace(daemon_session_row(owner, "recipient", "Recipient"),
                      reach=roster.Messageable("codex:recipient"), pane=HerdrPlace("fixture", "w1:p1"))
        (self.root / "sessions/recipient.json").unlink()
        key = review_hold.BatchRecipientKey("recipient")
        prompts: list[str] = []

        def prompt(_place: HerdrPlace, text: str, *, target: str, timeout: float,
                   before_prompt: Callable[[], None]) -> None:
            self.assertEqual(target, "recipient")
            self.assertGreater(timeout, 0)
            before_prompt()
            prompts.append(text)

        with (mock.patch.object(roster, "roster", return_value=roster.Roster([row], [])),
              mock.patch.object(send, "_prompt_pane", side_effect=prompt)):
            for body in ("First report.", "Second report."):
                result = send.send(local_options(["--to", "codex:recipient", "--text", body]))
                self.assertEqual(result.outcome, "kept", result.detail)
            with mock.patch.object(send, "now", return_value=at + timedelta(seconds=60)):
                stop_in_child(lambda: send.release_producer_batch(key), send, "mark_batch_submitting")
                batch = review_hold.reserved_batch(key)
                assert isinstance(batch, review_hold.ReservedMessageBatch)
                with send.key_states() as states:
                    del states[batch.receipt]["codex_batch_pane"]
                result = send.release_producer_batch(key)
                self.assertEqual(result.outcome, "sent", result.detail)
                self.assertFalse(review_hold.has_producer_batch(key))
                self.assertEqual(send.release_producer_batch(key).detail, "no message batch is due")
        text, = prompts
        self.assertNotIn("This notice may repeat.", text.splitlines())
        self.assertIn(f"Batch receipt: {batch.receipt}", text.splitlines())
        self.assertFalse(review_hold.uncertain_batch_log(key.state_path).exists())

    def test_codex_batch_recovers_a_legacy_target_after_an_unreadable_receipt(self) -> None:
        at = self.producer_batch()
        owner = self.daemon_owner()
        owner.socket.parent.mkdir(parents=True)
        row = daemon_session_row(owner, "recipient", "Recipient")
        (self.root / "sessions/recipient.json").unlink()
        key = review_hold.BatchRecipientKey("recipient")
        accepted: list[dict[str, object]] = []
        readable = Event()

        def daemon(connection: socket.socket) -> None:
            reply(connection, receive_frame(connection), {})
            self.assertEqual(receive_frame(connection)["method"], "initialized")
            request = receive_frame(connection)
            params = cast(dict[str, object], request["params"])
            self.assertEqual(params["threadId"], "recipient")
            if request["method"] == "thread/queue/add":
                accepted.append(params)
                return
            self.assertEqual(request["method"], "thread/queue/list")
            if not readable.is_set():
                return
            copy, = accepted
            reply(connection, request, {"data": [{**copy, "input": [{"type": "text", "text": "another body"}]}]})
            history = receive_frame(connection)
            self.assertEqual(history["method"], "thread/turns/list")
            self.assertEqual(cast(dict[str, object], history["params"])["threadId"], "recipient")
            reply(connection, history, {"data": [{"items": [{"type": "userMessage",
                "clientId": copy["clientUserMessageId"], "content": copy["input"]}]}]})

        discovered = codex_daemon.DaemonRead(owner, [codex_daemon.DaemonSession("recipient", "/work", "idle")])
        with (FakeDaemon(owner.socket, daemon, repeat=True),
              mock.patch.object(roster, "roster", return_value=roster.Roster([row], [])),
              mock.patch.object(codex_daemon, "read_daemons", return_value=[discovered])):
            for body in ("First report.", "Second report."):
                result = send.send(local_options(["--to", "codex:recipient", "--text", body]))
                self.assertEqual(result.outcome, "kept", result.detail)
            with mock.patch.object(send, "now", return_value=at + timedelta(minutes=1)):
                self.assertEqual(send.release_producer_batch(key).outcome, "pending")
                batch = review_hold.reserved_batch(key)
                self.assertIsInstance(batch, review_hold.ReservedMessageBatch)
                assert isinstance(batch, review_hold.ReservedMessageBatch)
                with send.key_states() as states:
                    state = states[batch.receipt]
                    _ = state.pop("batch_submission")
                    target = state.get("codex_batch_queue")
                    assert target is not None
                    del target["socket"]
                self.assertEqual(send.release_producer_batch(key).outcome, "pending")
                self.assertEqual(review_hold.reserved_batch(key), batch)
                readable.set()
                arrival = codex_daemon.UnknownClient(
                    f"A Codex client in {self.daemon_owner().home} has no thread claim", "codex:recipient")
                self.assertEqual(send.release_producer_batch(key), send.Result("skipped", send.ONCE_ACCEPTED, arrival=arrival))
                self.assertEqual(send.release_producer_batch(key).detail, "no message batch is due")
        copy, = accepted
        notice, = cast(list[dict[str, str]], copy["input"])
        location = re.search(r'held messages in ([^\n]+), under "([^"\n]+)"', notice["text"])
        assert location is not None
        saved = Path(location[1]).read_text()
        self.assertEqual(saved.count("First report."), 1)
        self.assertEqual(saved.count("Second report."), 1)

    def test_codex_batch_recovers_the_pane_after_the_daemon_refuses(self) -> None:
        at = self.producer_batch()
        owner = self.daemon_owner()
        owner.socket.parent.mkdir(parents=True)
        row = daemon_session_row(owner, "recipient", "Recipient")
        (self.root / "sessions/recipient.json").unlink()
        key = review_hold.BatchRecipientKey("recipient")
        requests: list[object] = []
        prompts: list[str] = []

        def daemon(connection: socket.socket) -> None:
            reply(connection, receive_frame(connection), {})
            self.assertEqual(receive_frame(connection)["method"], "initialized")
            request = receive_frame(connection)
            self.assertEqual(request["method"], "thread/queue/add")
            requests.append(request["params"])
            send_frame(connection, {"id": request["id"], "error": {"code": -32600, "message": "thread closed"}})

        def prompt(place: HerdrPlace, text: str, *, target: str, timeout: float, before_prompt: Callable[[], None]) -> None:
            self.assertEqual(place, HerdrPlace("fixture", "w1:p1"))
            self.assertEqual(target, "pane-thread")
            self.assertGreater(timeout, 0)
            before_prompt()
            prompts.append(text)
            raise OSError("fixture lost the pane reply")

        with (FakeDaemon(owner.socket, daemon),
              mock.patch.object(roster, "roster", return_value=roster.Roster([row], [])) as observe,
              mock.patch.object(send, "_prompt_pane", side_effect=prompt)):
            for body in ("First report.", "Second report."):
                result = send.send(local_options(["--to", "codex:recipient", "--text", body]))
                self.assertEqual(result.outcome, "kept", result.detail)
            with mock.patch.object(send, "now", return_value=at + timedelta(minutes=1)):
                self.assertEqual(send.release_producer_batch(key).outcome, "failed")
                batch = review_hold.reserved_batch(key)
                assert isinstance(batch, review_hold.ReservedMessageBatch)
                pane = replace(row, reach=roster.Messageable("codex:pane-thread"),
                               thread=roster.CodexThread("pane-thread"), pane=HerdrPlace("fixture", "w1:p1"))
                observe.return_value = roster.Roster([pane], [])
                self.staff_rows["recipient"] = replace(self.staff_rows["recipient"], current_session=staff.StaffId("pane-thread"))
                self.assertEqual(send.release_producer_batch(key).outcome, "pending")
                self.assertEqual(review_hold.reserved_batch(key), batch)
                text, = prompts
                self.assertIn(f"Batch receipt: {batch.receipt}", text.splitlines())
                codex_batch_transcript(owner.home, "unrelated-thread", text)
                self.assertEqual(send.release_producer_batch(key).outcome, "pending")
                codex_batch_transcript(owner.home, "pane-thread", text)
                self.assertEqual(send.release_producer_batch(key), send.Result("skipped", send.ONCE_ACCEPTED))
                self.assertEqual(send.release_producer_batch(key).detail, "no message batch is due")
        self.assertEqual(len(requests), 1)
        self.assertEqual(prompts, [text])

    def test_urgent_producer_send_replaces_only_the_matching_key(self) -> None:
        first = self.producer_batch()
        for reserved in (False, True):
            with self.subTest(reserved=reserved):
                at = first + timedelta(hours=int(reserved))
                key = ["--key", f"build-status-{reserved}", "--repeat-minutes", "30"]
                self.relayed.clear()
                with mock.patch.object(send, "now", return_value=at):
                    self.assertEqual(self.send_producer("Old build status.", *key).outcome, "kept")
                    self.assertEqual(self.send_producer("Independent report.").outcome, "kept")
                due = at + timedelta(seconds=60)
                if reserved:
                    callback, = FakeProducerTimers(self.root).active_callbacks()
                    stop_in_child(lambda: self.run_producer_callback(due, callback), send, "send",
                                  when="before", matches=lambda options: isinstance(options, send.Options)
                                  and options.review_delivery)
                with mock.patch.object(send, "now", return_value=due):
                    self.assertEqual(self.send_producer("New build status.", "--urgent", *key).outcome, "sent")
                    self.assertEqual(self.send_producer("Repeat build status.", *key).outcome, "skipped")
                self.release_producer_batch(due + timedelta(seconds=60))
                delivered, = self.relayed
                batch = self.batch_text(delivered)
                self.assertEqual(batch.count("New build status."), 1)
                self.assertEqual(batch.count("Independent report."), 1)
                self.assertNotIn("Old build status.", batch)

    def test_urgent_postmaster_delivery_prefixes_an_explicit_summary(self) -> None:
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        self.postmaster_heartbeat(clock)
        texts: list[str] = []
        self.postmaster_mod(clock, texts)
        result = send.send(local_options(["--to", "session:recipient", "--from", "test", "--urgent",
                                         "--summary", "Check the phase", "--text", "The work is blocked."]))
        self.assertEqual(result.outcome, "sent", result.detail)
        self.assertEqual([text.splitlines()[0] for text in texts], ["URGENT: test: Check the phase"])
        self.assertIn("The work is blocked.", texts[0])

    def test_urgent_delivery_keeps_its_prefix_in_the_mailbox(self) -> None:
        result = send.send(local_options(["--to", "session:recipient", "--from", "test", "--urgent",
                                         "--text", "Read when you return."]))
        self.assertEqual(result.outcome, "queued", result.detail)
        self.session("recipient", "Recipient")
        queued = send.pending("session:recipient")
        self.assertTrue(queued.startswith("URGENT: Queued message 1 of 1"), queued)
        self.assertIn("Read when you return.", queued)

    def test_unique_session_address_selects_one_of_two_recipients_with_the_same_name(self) -> None:
        first = self.claude_row("first-recipient", "Same name")
        second = self.claude_row("second-recipient", "Same name")
        with mock.patch.object(roster, "roster", return_value=roster.Roster([first, second], [])):
            result = send.send(local_options(["--to", "session:second-recipient", "--text", "For the second recipient."]))
        self.assertEqual(result.outcome, "sent", result.detail)
        self.assertEqual([message.to for message in self.relayed], [f"uds:{self.root / 'second-recipient.sock'}"])

    def test_producer_batch_keeps_stall_watch_and_send_later_timer_prompts(self) -> None:
        at = self.producer_batch()
        stall = stall_watch.delivery(self.root / "timer", "producer", str(self.root / "recipient.sock"),
                                     "stall-producer", "Report the current status.")
        delayed = send_later.timer_argv("5m", None,
            ["--to", "session:recipient", "--from", "timer", "--text", "Read the phase report."], 1)
        for command in (stall.command, delayed):
            script = next(index for index, word in enumerate(command) if word.endswith("/send.py"))
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(send.main([*command[script + 1:]]), 0)
            self.assertTrue(output.getvalue().startswith("KEPT:"), output.getvalue())
        self.assertEqual(self.relayed, [])
        self.release_producer_batch(at + timedelta(seconds=60))
        delivered, = self.relayed
        self.assertIn("Report the current status.", self.batch_text(delivered))
        self.assertIn("Read the phase report.", self.batch_text(delivered))

    def test_refusals_leave_three_real_copies_available(self) -> None:
        _ = write_config_fixture(self.root / "config/send_repeat_guard.conf", "repeat_count=4\n")
        self.session("recipient", "Recipient")
        options = local_options(["--to", "session:recipient", "--from", "session:test", "--text", "Check the report."])
        self.outcome = send.Result("failed", "refused before submission")
        reader = self.staff_rows["id-1"]
        with (mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(review_hold, "start_kept_delivery")):
            self.assertEqual([send.send(options).outcome for _ in range(3)], ["kept"] * 3)
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertIn("refused before submission", notice["text"])
        self.outcome = send.Result("sent", "confirmed")
        self.assertEqual([send.send(options).outcome for _ in range(4)], ["sent"] * 3 + ["held"])

    def test_forwarded_retry_does_not_reserve_another_copy(self) -> None:
        self.session("recipient", "Recipient")
        options = local_options(["--to", "session:recipient", "--text", "Retry the report."])
        with mock.patch.object(repeat_guard, "check") as guard:
            result = send.send(options._replace(forwarded_kept=True))
        self.assertEqual(result.outcome, "sent", result.detail)
        guard.assert_not_called()

    def test_log_marks_a_socket_timeout_as_unconfirmed(self) -> None:
        message = send.Message("session:recipient", "session:test", "Report", "Check the report.", None)
        send.log(message, send.UncertainRelayDelivery("failed", "socket timeout, delivery unconfirmed"), send.now())
        self.assertEqual(self.log()[-1]["outcome"], "unconfirmed")

    def test_repeat_guard_holds_the_third_delivery_and_logs_each_held_copy(self) -> None:
        _ = write_config_fixture(self.root / "config/send_repeat_guard.conf", "repeat_count=3\n")
        with mock.patch.object(repeat_guard, "check", wraps=repeat_guard.check) as guard:
            results = [self.send("--text", "Morty stopped at 02:00 EDT, pid 100") for _ in range(5)]
        outcomes = [result.outcome for result in results]
        self.assertEqual([cast(repeat_guard.Attempt, call.args[1]).receiver for call in guard.call_args_list], ["staff:bogus"] * 5)
        self.assertEqual(outcomes, ["sent", "sent", "held", "held", "held"])
        for result in results[2:]:
            self.assertIsInstance(result, send.RepeatGuardHeld)
        self.assertEqual(len(self.relayed), 2)
        self.assertEqual([row["outcome"] for row in self.log()], outcomes)
        self.assertEqual(self.send("--text", "Morty recovered").outcome, "sent")

    def test_repeat_guard_held_copy_keeps_its_key_claim(self) -> None:
        _ = write_config_fixture(self.root / "config/send_repeat_guard.conf", "repeat_count=3\n")
        self.session("recipient", "Recipient")
        plain = ["--to", "session:recipient", "--from", "shutdown", "--text", "Continue where you stopped."]
        keyed = [*plain, "--key", "quota-continue-recipient-entry", "--repeat-minutes", "10080"]
        outcomes = [send.send(local_options(plain)).outcome for _ in range(2)]
        outcomes += [send.send(local_options(keyed)).outcome for _ in range(2)]
        self.assertEqual(outcomes, ["sent", "sent", "held", "skipped"])
        review = send.send(local_options([*keyed, "--review-delivery"]))
        self.assertEqual(review.outcome, "held", review.detail)
        self.assertEqual(len(self.relayed), 2)
        result = send.send(local_options([*keyed, "--announcement"]))
        self.assertEqual(result.outcome, "sent", result.detail)
        self.assertEqual(len(self.relayed), 3)

    def test_review_send_retries_a_guard_hold_when_the_guard_window_ends(self) -> None:
        _ = write_config_fixture(self.root / "config/send_repeat_guard.conf", "repeat_count=3\nwindow_seconds=1800\n")
        self.session("recipient", "Recipient")
        plain = ["--to", "session:recipient", "--from", "images", "--text", "Keep the border."]
        keyed = local_options([*plain, "--key", "review:guarded-picture", "--recipient-key", "fixture-owner",
                               "--repeat-minutes", "52560000", "--review-delivery"])
        start = send.now()
        with mock.patch.object(send, "now", return_value=start):
            for _ in range(2):
                self.assertEqual(send.send(local_options(plain)).outcome, "sent")
            self.assertIsInstance(send.send(keyed), send.RepeatGuardHeld)
        with mock.patch.object(send, "now", return_value=start + timedelta(minutes=29)):
            self.assertIsInstance(send.send(keyed), send.RepeatGuardHeld)
        self.assertEqual(len(self.relayed), 2)
        with mock.patch.object(send, "now", return_value=start + timedelta(minutes=31)):
            self.assertEqual(send.send(keyed).outcome, "sent")
            self.assertEqual(send.send(keyed).outcome, "skipped")
        self.assertEqual(len(self.relayed), 3)

    def test_announcement_passes_the_repeat_guard(self) -> None:
        _ = write_config_fixture(self.root / "config/send_repeat_guard.conf", "repeat_count=3\n")
        body = "The build is ready."
        for expected in ("sent", "sent", "held"):
            self.assertEqual(self.send("--text", body).outcome, expected)
        for _ in range(2):
            result = self.send("--text", body, "--announcement")
            self.assertEqual(result.outcome, "sent", result.detail)
        self.assertEqual(self.send("--text", body).outcome, "held")
        self.assertEqual([message.text for message in self.relayed], [body] * 4)

    def test_local_announcement_reaches_the_live_session_when_staff_cannot_be_read(self) -> None:
        self.session("recipient", "Recipient")
        args = ["--here", "--to", "session:recipient", "--from", "session:test", "--text", "Read the report."]
        unreadable = staff.StaffUnreadable("unreadable staff")
        with (mock.patch.object(staff, "snapshot", side_effect=unreadable),
              mock.patch.object(staff, "local_snapshot", side_effect=unreadable),
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO())):
            self.assertEqual(send.main(args), 0)
            self.assertIn("KEPT:", output.getvalue())
            self.assertEqual(self.relayed, [])
            self.assertEqual(send.main([*args, "--announcement"]), 0, output.getvalue())
        delivered, = self.relayed
        self.assertEqual((delivered.to, delivered.text), (f"uds:{self.root / 'recipient.sock'}", "Read the report."))

    def test_claude_announcement_from_a_known_sender_reaches_the_socket_without_staff(self) -> None:
        body = "Read the report."
        sender = "fixture-sender"
        unreadable = staff.StaffUnreadable("unreadable staff")
        received: list[bytes] = []
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(self.root / "recipient.sock"))
            listener.listen()
            listener.settimeout(3)
            self.session("recipient", "Recipient")

            def launch(command: list[str], prompt: str, *_args: object) -> tuple[int, str, str]:
                target = cast(str, json.loads(next(line[6:] for line in prompt.splitlines() if line.startswith("- to: "))))
                payload = guarded_payload(command, target, body)
                with socket.socket(socket.AF_UNIX) as client, listener.accept()[0] as peer:
                    client.settimeout(3)
                    peer.settimeout(3)
                    client.connect(target[4:])
                    client.sendall(relay_wire(payload))
                    client.shutdown(socket.SHUT_WR)
                    with peer.makefile("rb") as request:
                        received.append(request.read())
                    peer.sendall(b"ok")
                    self.assertEqual(client.recv(2), b"ok")
                return 0, stream(INIT, call(STAND_IN, target=target, summary=body), answer(OK)), ""

            with (mock.patch.dict(os.environ, {"CODEX_THREAD_ID": sender}),
                  mock.patch.object(staff, "snapshot", side_effect=unreadable),
                  mock.patch.object(staff, "local_snapshot", side_effect=unreadable),
                  mock.patch.object(send, "relay", REAL_RELAY),
                  mock.patch.object(send, "claude_binary", return_value="/fixture/claude"),
                  mock.patch.object(accounts, "account_for_unscoped_launch", return_value=accounts.LegacyHomeLaunch()),
                  mock.patch.object(models_registry, "claude_model", return_value="fixture"),
                  mock.patch("scripts.whoami.mac_fallback_token.prepare_child", return_value=False),
                  mock.patch.object(send, "run", side_effect=launch), redirect_stderr(io.StringIO())):
                result = send.send(local_options(["--to", "session:recipient", "--from", "fixture",
                                                  "--announcement", "--text", body]))
        self.assertEqual(result.outcome, "sent", result.detail)
        wire, = received
        self.assertIn(body.encode(), wire)
        self.assertIn(f"codex:{sender}".encode(), wire)

    def test_announcement_passes_the_repeat_guard_in_a_producer_batch(self) -> None:
        _ = self.producer_batch()
        _ = write_config_fixture(self.root / "config/send_repeat_guard.conf", "repeat_count=3\n")
        offline = send.SessionIdWithoutLiveRecipient(send.ConversationRecipient(send.machine(), "recipient"))
        body = "The build is ready."
        with mock.patch.object(send, "relay_plan", return_value=offline):
            for expected in ("kept", "kept", "held"):
                self.assertEqual(self.send_producer(body).outcome, expected)
            result = self.send_producer(body, "--announcement")
            self.assertEqual(result.outcome, "kept", result.detail)

    def test_announcement_passes_the_repeat_window_in_a_producer_batch(self) -> None:
        _ = self.producer_batch()
        _ = write_config_fixture(self.root / "config/send_repeat_guard.conf", "repeat_count=3\n")
        body = "The build is ready."
        key = ("--key", "build-ready", "--repeat-minutes", "30")
        for _ in range(2):
            self.assertEqual(self.send_producer(body, "--urgent").outcome, "sent")
        self.assertIsInstance(self.send_producer(body, "--urgent", *key), send.RepeatGuardHeld)
        offline = send.SessionIdWithoutLiveRecipient(send.ConversationRecipient(send.machine(), "recipient"))
        with mock.patch.object(send, "relay_plan", return_value=offline):
            self.assertEqual(self.send_producer(body, *key).outcome, "skipped")
            result = self.send_producer(body, "--announcement", *key)
            self.assertEqual(result.outcome, "kept", result.detail)
        self.assertEqual(len(self.relayed), 2)

    def test_named_processes_are_distinct_and_a_busy_guard_admits_delivery(self) -> None:
        for name in ("Ada", "Abe", "Bea"):
            self.assertEqual(self.send("--text", f"process {name} stopped").outcome, "sent")
        with repeat_guard.sender_record(send.STATE / "repeats", "test"):
            self.assertEqual(self.send("--text", "same notice").outcome, "sent")
        self.assertEqual(len(self.relayed), 4)

    def test_peer_reports_the_first_uncertain_pane_submission_to_the_origin(self) -> None:
        options = send.parse(["--machine", "mac", "--to", "codex:remote-thread", "--from", "job",
                              "--key", "pane-report", "--once-per-key", "--text", "Read the report."])
        peer = self.root / "peer"
        peer.mkdir()
        reader = self.staff_rows["id-1"]

        def ssh(command: list[str], text: str, timeout: float) -> tuple[int, str, str]:
            self.assertGreater(timeout, 0)
            args = shlex.split(command[-1])[2:]
            with (mock.patch.object(send, "STATE", peer), mock.patch.object(sys, "stdin", io.StringIO(text)),
                  mock.patch.dict(os.environ, {"SSH_CONNECTION": "192.0.2.1 12345 192.0.2.2 22"}),
                  mock.patch.object(send, "send_with_membership",
                                    return_value=send.UncertainRelayDelivery("pending", send.CODEX_PANE_UNCONFIRMED)),
                  redirect_stdout(output := io.StringIO()), redirect_stderr(errors := io.StringIO())):
                code = send.main(args)
            return code, output.getvalue(), errors.getvalue()

        with (mock.patch.object(send, "run", side_effect=ssh) as submit,
              mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(review_hold, "request_kept_delivery")):
            self.assertIsInstance(send.send(options), send.UncertainRelayDelivery)
            submit.assert_called_once()
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertIn("Read the report.", notice["text"])

    def test_ambiguous_peer_name_refuses_without_a_retry(self) -> None:
        peer = self.root / "peer"
        peer.mkdir()
        entries = [roster.RosterEntry(
            "mac", "claude", "freestanding", "research", "running",
            roster.Messageable(f"session:{identity}"), "/work", roster.NoShowrunner(),
            roster.NoDirector(), roster.NotAWorker(), registry_name=roster.RegistryName("research"),
        ) for identity in ("first", "second")]

        def ssh(command: list[str], text: str, timeout: float) -> tuple[int, str, str]:
            self.assertEqual(command[-2], "mac")
            self.assertGreater(timeout, 0)
            args = shlex.split(command[-1])[2:]
            with (mock.patch.object(send, "STATE", peer), mock.patch.object(sys, "stdin", io.StringIO(text)),
                  mock.patch.dict(os.environ, {"SSH_CONNECTION": "192.0.2.1 12345 192.0.2.2 22"}),
                  mock.patch.object(roster, "roster", return_value=roster.Roster(entries, [])),
                  redirect_stdout(output := io.StringIO()), redirect_stderr(errors := io.StringIO())):
                try:
                    code = send.main(args)
                except SystemExit as error:
                    self.assertEqual(error.code, 2)
                    code = 2
            return code, output.getvalue(), errors.getvalue()

        key = "peer-ambiguous"
        for extra in ([], ["--key", key, "--once-per-key"]):
            with (self.subTest(extra=extra), mock.patch.object(send, "run", side_effect=ssh) as submit,
                  mock.patch.object(review_hold, "request_kept_delivery") as wake,
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                code = send.main(["--machine", "mac", "--to", "research", "--from", "job", "--text", "Read this.", *extra])
                self.assertEqual(code, 2, output.getvalue() + errors.getvalue())
                self.assertTrue(output.getvalue().startswith("REFUSED:"), output.getvalue())
                for identity in ("first", "second"):
                    self.assertIn(f"--to session:{identity}", output.getvalue())
                submit.assert_called_once()
                wake.assert_not_called()
                self.assertEqual(self.relayed, [])
                self.assertNotIn("once_remote", send.read_key_states().get(key, {"last": {}}))
                for root in (self.root, peer):
                    for folder in ("queue", "undelivered-messages"):
                        self.assertFalse(list((root / folder).glob("*.jsonl")))

    def test_the_answer_of_the_mac_decides_the_message_although_ssh_ends_with_zero(self) -> None:
        command = ["--machine", "mac", "--from", "job", "--text", "Read the report."]
        for name, answer, errors, expected, kept in (
                ("unknown", printed(2, "REFUSED: no recipient\n"), "SEND_RECIPIENT_MISSING\n", "REFUSED: ", 0),
                ("ambiguous", printed(2, "REFUSED: more than one\n"), "SEND_RECIPIENT_AMBIGUOUS\n", "REFUSED: ", 0),
                ("sent", printed(0, "SENT: recipient\n"), "", "SENT: ", 0),
                ("no exit code", "SENT: recipient\n", "", "KEPT: ", 1)):
            with (self.subTest(name=name), hidden_exit_codes(), mock.patch.object(review_hold, "request_kept_delivery"),
                  mock.patch.object(send, "run", return_value=(0, answer, errors)) as submit,
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO())):
                code = send.main([*command, "--to", "session:" + name.replace(" ", "-")])
                self.assertTrue(output.getvalue().startswith(expected), output.getvalue())
                self.assertEqual(code, 2 if expected == "REFUSED: " else 0)
                submit.assert_called_once()
                self.assertEqual(submit.call_args.args[1], "Read the report.")
                self.assertEqual(len(list((self.root / "queue").glob("*.jsonl"))), kept)

    def test_unknown_peer_name_refuses_the_send_and_releases_the_key(self) -> None:
        peer = self.root / "peer"
        peer.mkdir()
        key = "peer-typo"
        common = ["--from", "job", "--key", key, "--once-per-key", "--text", "Read the report."]

        def ssh(command: list[str], text: str, timeout: float) -> tuple[int, str, str]:
            self.assertGreater(timeout, 0)
            args = shlex.split(command[-1])[2:]
            with (mock.patch.object(send, "STATE", peer), mock.patch.object(sys, "stdin", io.StringIO(text)),
                  mock.patch.dict(os.environ, {"SSH_CONNECTION": "192.0.2.1 12345 192.0.2.2 22"}),
                  redirect_stdout(output := io.StringIO()), redirect_stderr(errors := io.StringIO())):
                code = send.main(args)
                self.assertEqual(code, 2, output.getvalue() + errors.getvalue())
                self.assertFalse(send.once_accepted(key))
            return code, output.getvalue(), errors.getvalue()

        with (mock.patch.object(send, "run", side_effect=ssh) as submit,
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO())):
            self.assertEqual(send.main(["--machine", "mac", "--to", "misspelled", *common]), 2)
            self.assertTrue(output.getvalue().startswith("REFUSED:"))
            submit.assert_called_once()
            self.assertFalse(send.once_accepted(key))
            for root in (self.root, peer):
                self.assertFalse(list((root / "queue").glob("*.jsonl")))
            self.session("recipient", "Recipient")
            self.assertEqual(send.main(["--here", "--to", "session:recipient", *common]), 0)
            self.assertTrue(send.once_accepted(key))
        self.assertEqual(len(self.relayed), 1)

    def test_broadcast_keeps_the_original_and_reports_the_failure_to_the_broadcast(self) -> None:
        self.outcome = send.RecipientNotReached("failed", "Cannot prepare the relay.")
        later = send.now() + timedelta(days=1)
        with (mock.patch.object(send, "keep_for_reader") as notice,
              mock.patch.object(send, "send_delay_notice") as delay,
              mock.patch.object(review_hold, "request_kept_delivery") as wake,
              redirect_stderr(io.StringIO()) as errors):
            for name in ("first", "second"):
                self.session(name, name)
                address = f"session:{name}"
                options = local_options(["--to", address, "--from", "job", "--text", "Report.",
                                         "--broadcast-notice", "broadcast:one:report"])
                self.assertEqual(send.send(options).outcome, "kept")
                wake.assert_any_call(address)
                queued, = send.read_queue(send.queue_for(address))
                self.assertEqual(queued["text"], "Report.")
                self.assertEqual(queued.get("broadcast_notice"), "broadcast:one:report")
                with mock.patch.object(send, "now", return_value=later):
                    self.assertIsNone(send.check_kept_notices(send.kept_member(staff.StaffId(address))))
                    send.queue_delivery_notice(queued, staff.snapshot(), "Offline.")
            notice.assert_not_called()
            delay.assert_not_called()
        self.assertEqual(errors.getvalue().splitlines().count("BROADCAST_NOTICE"), 2)

    def test_broadcast_preserves_a_pending_row_without_a_final_newline(self) -> None:
        path = send.queue_path(send.staff_queue_key(send.PENDING_READER))
        with mock.patch.object(review_hold, "request_kept_delivery"):
            send.save_broadcast_failure("first", "job", "First.", "broadcast:one:first")
            raw = path.read_bytes().rstrip(b"\n")
            _ = path.write_bytes(raw)
            send.save_broadcast_failure("second", "job", "Second.", "broadcast:one:second")
        self.assertTrue(path.read_bytes().endswith(raw))
        self.assertEqual([entry["text"] for entry in send.read_queue(path)], ["Second.", "First."])

    def test_exhaustion_absence_and_delay_each_update_the_pending_broadcast(self) -> None:
        path = send.queue_path(send.staff_queue_key(send.PENDING_READER))
        receipt = "broadcast:one:report"
        with (mock.patch.object(review_hold, "request_kept_delivery"),
              mock.patch.object(send, "hand_off_kept", return_value=send.DirectorHandoff.NO_DIRECTOR),
              mock.patch.object(send, "sustained_absence", return_value=True)):
            send.save_broadcast_failure("first", "job", "Report.", receipt)
            expected = ["first"]
            for name, outcome in (("exhaustion", send.DeliveryLimitReached("retry", "Limit.")),
                                  ("absence", send.KeptLookupMiss("retry", "Absent.")),
                                  ("delay", None)):
                self.session(name, name)
                address = "session:" + name
                identity = staff.StaffId(address)
                send.enqueue(send.Message(address, "job", "", "Report.", None), "busy", send.now(),
                             recipient=send.StableRecipient(address), kept_after_busy=True, broadcast_notice=receipt)
                if outcome is None:
                    with mock.patch.object(send, "now", return_value=send.now() + timedelta(days=1)):
                        self.assertIsNone(send.check_kept_notices(send.kept_member(identity)))
                else:
                    with mock.patch.object(send, "send_kept", return_value=outcome) as attempt:
                        self.assertEqual(send.deliver_kept(identity), 0)
                        attempt.assert_called_once()
                expected.append(address)
                pending, = send.read_queue(path)
                self.assertEqual(pending["summary"], ", ".join(expected))

    def test_stopped_broadcast_reports_both_failures_once_after_the_deadline(self) -> None:
        self.outcome = send.RecipientNotReached("failed", "Cannot prepare the relay.")
        reader = self.staff_rows["id-1"]
        receipt = "broadcast:one:report"
        path = send.queue_path(send.staff_queue_key(send.PENDING_READER))
        later = send.now() + timedelta(days=1)
        with (mock.patch.object(review_hold, "request_kept_delivery"),
              mock.patch.object(staff, "require_duty_holder", return_value=reader),
              redirect_stderr(io.StringIO())):
            for name in ("first", "second"):
                self.session(name, name)
                options = local_options(["--to", f"session:{name}", "--from", "job", "--text", "Report.",
                                         "--broadcast-notice", receipt])
                self.assertEqual(send.send(options).outcome, "kept")
            pending, = send.read_queue(path)
            self.assertEqual(send.deliver_kept(send.PENDING_READER), send.EXIT["failed"])
            self.assertFalse(send.read_queue(send.queue_path(send.staff_queue_key(reader.id))))
            with mock.patch.object(send, "now", return_value=later):
                self.assertEqual(send.deliver_kept(send.PENDING_READER), 0)
                self.assertFalse(send.read_queue(path))
                _ = send.finish_broadcast_notice("session:first", "job", "Report.", receipt, staff.snapshot())
                _ = send.recover_broadcast_notice(pending)
                send.save_broadcast_failure("session:first", "job", "Report.", receipt)
                self.assertFalse(send.read_queue(path))
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertIn("session:first, session:second", notice["text"])
        self.assertIn("Report.", notice["text"])

        with (self.subTest(case="release before the local report deadline"),
              mock.patch.object(review_hold, "request_kept_delivery"),
              mock.patch.object(staff, "require_duty_holder", return_value=reader),
              redirect_stderr(io.StringIO())):
            send.save_broadcast_failure("third", "job", "Next report.", "broadcast:two:report")
            report, = send.read_queue(path)
            deadline = datetime.fromtimestamp(report.get("kept_notice_at", 0), timezone.utc)
            retries: dict[staff.StaffId, float] = {}
            with mock.patch.object(send, "now", return_value=deadline - timedelta(seconds=1)) as clock:
                send.release_kept(send.PENDING_READER, retries)
                self.assertEqual(retries[send.PENDING_READER], deadline.timestamp())
                clock.return_value = deadline
                send.release_kept(send.PENDING_READER, retries)
            self.assertFalse(send.read_queue(path))
            notices = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
            self.assertTrue(any("Next report." in item["text"] for item in notices))

    def test_broadcast_final_report_settles_a_claimed_notice_before_recovery(self) -> None:
        reader = self.staff_rows["id-1"]
        receipt = "broadcast:one:report"
        path = send.queue_path(send.staff_queue_key(send.PENDING_READER))
        with (mock.patch.object(review_hold, "request_kept_delivery"),
              mock.patch.object(staff, "require_duty_holder", return_value=reader)):
            send.save_broadcast_failure("session:first", "job", "Report.", receipt)
            pending, = send.read_queue(path)
            _ = send.finish_broadcast_notice("session:first, mac session:second", "job", "Report.", receipt, staff.snapshot())
            self.assertFalse(send.read_queue(path))
            with mock.patch.object(send, "now", return_value=send.now() + timedelta(days=1)):
                _ = send.recover_broadcast_notice(pending)
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertIn("session:first, mac session:second", notice["text"])

    def test_known_native_session_without_staff_receives_the_retry_after_relay_preparation_fails(self) -> None:
        self.session("recipient", "Recipient")
        del self.staff_rows["recipient"]
        reader = self.staff_rows["id-1"]
        address = "session:recipient"
        options = local_options(["--to", address, "--from", "job", "--text", "Native report."])
        self.outcome = send.RecipientNotReached("failed", "Cannot prepare the relay.")
        with (mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(review_hold, "request_kept_delivery") as wake):
            self.assertEqual(send.send(options).outcome, "kept")
            wake.assert_any_call(address)
            wake.assert_any_call(reader.id)
            queued, = send.read_queue(send.queue_for(address))
            self.assertEqual(queued["text"], "Native report.")
            self.outcome = send.Result("sent", "OK")
            self.assertEqual(send.deliver_kept(staff.StaffId(address)), 0)
        self.assertFalse(send.read_queue(send.queue_for(address)))
        self.assertEqual([item.text for item in self.relayed], ["Native report."] * 2)

    def test_automatic_peer_retry_uses_the_original_host(self) -> None:
        options = send.parse(["--to", "codex:remote-thread", "--from", "job", "--text", "Peer report."])
        route = send.RemoteDelivery("mac", options.to)
        reader = self.staff_rows["id-1"]
        with (mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(review_hold, "request_kept_delivery") as wake,
              mock.patch.object(send, "run", side_effect=[(3, "FAILED: unavailable", ""), (0, "SENT: accepted", "")]) as ssh):
            with mock.patch.object(send, "resolve_recipient", return_value=route):
                self.assertEqual(send.send(options).outcome, "kept")
            identity, = [cast(staff.StaffId, call.args[0]) for call in wake.call_args_list if cast(str, call.args[0]).startswith("peer:")]
            queued, = send.read_queue(send.queue_path(identity))
            self.assertEqual(queued.get("peer_host"), "mac")
            self.assertEqual(send.deliver_kept(identity), 0)
            self.assertEqual([call.args[0][-2] for call in ssh.call_args_list], ["mac", "mac"])
        self.assertFalse(send.read_queue(send.queue_path(identity)))

    def test_retry_uses_the_native_address_when_only_the_peer_knows_the_name(self) -> None:
        self.check_peer_address("session:peer-native")

    def test_peer_worker_retry_uses_the_worker_id_after_the_holder_returns(self) -> None:
        worker = replace(self.staff_rows["id-1"], kind="worker", name="peer-only",
                         id=staff.StaffId("peer-worker"), parent=staff.ReportsTo(staff.StaffId("missing")))
        failed = send.deliver_worker_text(worker, staff.StaffSnapshot(()), "Peer report.",
                                          sender="job", timeout=send.delivery_timeout())
        self.assertEqual(failed.outcome, "failed")
        self.assertEqual(failed.receiver, send.staff_queue_key(worker.id))
        self.check_peer_address(failed.receiver)

    def check_peer_address(self, address: str) -> None:
        options = send.parse(["--machine", "mac", "--to", "peer-only", "--from", "job", "--text", "Peer report."])
        reader = self.staff_rows["id-1"]
        destinations: list[str] = []

        def ssh(command: list[str], text: str, timeout: float) -> tuple[int, str, str]:
            self.assertEqual(command[-2], "mac")
            self.assertEqual(text, "Peer report.")
            self.assertGreater(timeout, 0)
            args = shlex.split(command[-1])
            destinations.append(args[args.index("--to") + 1])
            if len(destinations) == 1:
                return 3, "FAILED: unavailable", f"SEND_RECIPIENT: {address}\n"
            return 0, "SENT: accepted", ""

        with (mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(review_hold, "request_kept_delivery") as wake,
              mock.patch.object(send, "run", side_effect=ssh)):
            self.assertEqual(send.send(options).outcome, "kept")
            identity, = [cast(staff.StaffId, call.args[0]) for call in wake.call_args_list if cast(str, call.args[0]).startswith("peer:")]
            queued, = send.read_queue(send.queue_path(identity))
            self.assertEqual(queued["to"], address)
            self.assertEqual(send.deliver_kept(identity), 0)
        self.assertEqual(destinations, ["peer-only", address])
        self.assertFalse(send.read_queue(send.queue_path(identity)))

    def test_first_uncertain_peer_reply_reaches_a_reader_and_leaves_the_receipt_open(self) -> None:
        key = "uncertain-peer-report"
        self.session("recipient", "Recipient")
        reader = self.staff_rows["id-1"]
        options = send.parse(["--machine", "mac", "--to", "session:recipient", "--from", "job",
                              "--key", key, "--once-per-key", "--text", "Read the report."])
        with (mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(review_hold, "request_kept_delivery") as wake,
              mock.patch.object(send, "run", return_value=(1, "QUEUED: no receipt", "")) as submit):
            result = send.send(options)
            self.assertIsInstance(result, send.UncertainRelayDelivery)
            self.assertFalse(send.once_accepted(key))
            self.assertEqual(self.log()[-2]["outcome"], "unconfirmed")
            self.assertEqual(self.log()[-1]["kept_event"], "reader")
            self.assertEqual(self.log()[-1]["outcome"], "kept")
            wake.assert_called_once_with(reader.id)
            notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
            self.assertIn("Read the report.", notice["text"])
            self.assertIn("unconfirmed", notice["text"])
            with mock.patch.object(send, "remote_once_receipt", return_value=False) as absent:
                for _ in range(send.delivery_copy_limit() + 1):
                    self.assertEqual(send.send(options).outcome, "pending")
                self.assertEqual(absent.call_count, send.delivery_copy_limit() + 1)
            self.assertEqual(send.read_queue(send.queue_path(send.staff_queue_key(reader.id))), [notice])
            wake.assert_called_once_with(reader.id)
            with mock.patch.object(send, "remote_once_receipt", return_value=True) as check:
                self.assertEqual(send.send(options), send.Result("skipped", send.ONCE_ACCEPTED))
                check.assert_called_once_with({"host": "mac", "recipient": "session:recipient"}, key)
            submit.assert_called_once()
            self.assertTrue(send.once_accepted(key))
            self.assertEqual(self.log()[-1]["outcome"], "sent")
            self.assertEqual(self.log()[-1]["kept_event"], "delivered")

    def test_once_key_survives_an_ssh_refusal_and_a_lost_retry_reply(self) -> None:
        key = "peer-report"
        options = send.parse(["--machine", "mac", "--to", "session:recipient", "--from", "fixture",
                              "--key", key, "--once-per-key", "--text", "Read the report."])
        receipts: list[str] = []
        peer = self.root / "peer"
        peer.mkdir()
        self.session("recipient", "Recipient")

        def ssh(command: list[str], text: str, timeout: float) -> tuple[int | None, str, str]:
            self.assertGreater(timeout, 0)
            args = shlex.split(command[-1])[2:]
            self.assertIn("--once-per-key", args)
            self.assertEqual(args[args.index("--key") + 1], key)
            receipts.append(args[args.index("--peer-receipt") + 1])
            if len(receipts) == 1:
                return 255, "", "ssh: connection refused"
            with (mock.patch.object(send, "STATE", peer), mock.patch.object(sys, "stdin", io.StringIO(text)),
                  mock.patch.dict(os.environ, {"SSH_CONNECTION": "192.0.2.1 12345 192.0.2.2 22"}),
                  redirect_stdout(output := io.StringIO()), redirect_stderr(errors := io.StringIO())):
                code = send.main(args)
                self.assertTrue(send.once_accepted(key), output.getvalue() + errors.getvalue())
            if len(receipts) == 2:
                return 255, "", "connection lost"
            return code, output.getvalue(), errors.getvalue()

        with (mock.patch.object(send, "run", side_effect=ssh),
              mock.patch.object(review_hold, "start_kept_delivery") as start, redirect_stderr(io.StringIO())):
            self.assertEqual(send.send(options).outcome, "kept")
            identity = cast(staff.StaffId, start.call_args.args[0])
            entry, = send.read_queue(send.queue_path(identity))
            self.assertEqual(entry["key"], key)
            self.assertTrue(send.queued_once(entry))
            self.assertEqual(self.relayed, [])
            retries: dict[staff.StaffId, float] = {}
            send.release_kept(identity, retries)
            self.assertIn(identity, retries)
            with mock.patch.object(send, "now", return_value=datetime.fromtimestamp(retries[identity], timezone.utc)):
                send.release_kept(identity, retries)
            self.assertEqual(send.send(options).outcome, "skipped")
        self.assertEqual(receipts, [identity.removeprefix("peer:")] * 3)
        self.assertEqual([message.text for message in self.relayed], ["Read the report."])
        self.assertEqual(send.read_queue(send.queue_path(identity)), [])

    def test_initial_ssh_failure_keeps_one_row_and_retries_on_the_peer(self) -> None:
        options = send.parse(["--machine", "mac", "--to", "codex:missing", "--from", "test", "--text", "failure notice"])
        with (mock.patch.object(send, "run", return_value=(255, "", "unreachable")) as forward,
              mock.patch.object(review_hold, "start_kept_delivery") as start):
            result = send.send(options)
        self.assertEqual(result.outcome, "kept")
        rows = self.log()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["outcome"], rows[0]["to"]), ("kept", "codex:missing"))
        command = cast(list[str], forward.call_args.args[0])
        self.assertIn("--no-accounting", command[-1])
        self.assertIn("--report-recipient", command[-1])

        identity = cast(staff.StaffId, start.call_args.args[0])
        with mock.patch.object(send, "run", return_value=(0, "SENT: received", "")) as retry:
            self.assertEqual(send.deliver_kept(identity), 0)
        retry.assert_called_once()
        self.assertIn("codex:missing", cast(list[str], retry.call_args.args[0])[-1])
        self.assertEqual(send.read_queue(send.queue_path(identity)), [])

    def test_person_authored_and_relayed_messages_never_get_repeat_held(self) -> None:
        for flags in (("--from", "user"), ("--human",)):
            for attempt in range(5):
                with self.subTest(flags=flags, attempt=attempt):
                    self.assertEqual(self.send(*flags, "--text", "Please inspect this again").outcome, "sent")
        self.assertTrue(all(row["human"] for row in self.log()[5:]))

    def test_repeat_guard_never_holds_a_question_or_blocking_user_push(self) -> None:
        with mock.patch.object(send, "user", return_value=send.Result("sent", "fake push sink")) as push:
            for need in ("decision", "blocked"):
                options = local_options(["--to", "user", "--from", "watchdog", "--summary", "Answer needed",
                    "--need", need, "--action", "Answer the prompt", "--self-clearing", "--key", "prompt",
                    "--repeat-minutes", "0", "--text", "The prompt still waits"] if need == "blocked" else
                    ["--to", "user", "--from", "watchdog", "--summary", "Answer needed", "--need", need,
                     "--action", "Answer the prompt", "--text", "The prompt still waits"])
                for attempt in range(5):
                    with self.subTest(need=need, attempt=attempt):
                        self.assertEqual(send.send(options).outcome, "sent")
            self.assertEqual(push.call_count, 10)


class PeerSendTests(RecipientStaffFixture, ShutdownTestCase):
    root: Path = Path()
    local: roster.Roster = roster.Roster([], [])
    ssh_log: Path = Path()
    relayed: list[send.Message] = []
    daemon_calls: list[str] = []

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(real_exit_codes())
        self.staff_rows: dict[str, staff.StaffRow] = {}
        reader = duty_holder_fixture(staff.Duty.MESSAGE_OWNER_NOTICES)
        _ = self.enterContext(mock.patch.object(staff, "require_duty_holder", return_value=reader))
        _ = self.enterContext(mock.patch.object(review_hold, "start_kept_delivery"))
        def read_membership() -> staff.StaffSnapshot:
            return staff.StaffSnapshot(tuple(self.staff_rows.values()))
        for reader in ("snapshot", "authority_snapshot"):
            _ = self.enterContext(mock.patch.object(staff, reader, side_effect=read_membership))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "config").mkdir()
        write_machine_config(self.root / "config")
        _ = write_send_config(self.root / "config/send.conf", "")
        binaries = self.root / "bin"
        binaries.mkdir()
        (self.root / "sessions").mkdir()
        (self.root / "peer-sessions").mkdir()
        self.ssh_log = self.root / "ssh.jsonl"
        ssh = binaries / "ssh"
        _ = ssh.write_text(
            f"#!{sys.executable}\n"
            + "import base64, gzip, json, os, shlex, sys\n"
            + "with open(os.environ['SSH_RECORD'], 'a') as log: log.write(json.dumps({'args': sys.argv[1:], 'stdin': sys.stdin.read()}) + '\\n')\n"
            + "if 'roster.py' in sys.argv[-1]:\n"
            + "    print(base64.b64encode(gzip.compress(os.environ['SSH_SNAPSHOT'].encode())).decode() if '--gzip' in sys.argv[-1] else os.environ['SSH_SNAPSHOT'])\n"
            + "    raise SystemExit(int(os.environ.get('SSH_ROSTER_STATUS', '0')))\n"
            + "if 'sessions.py' in sys.argv[-1]:\n"
            + "    os.environ['NOTIFIER_SESSIONS_DIR'] = os.path.join(os.environ['HOME'], 'peer-sessions')\n"
            + f"    os.execv(sys.executable, [sys.executable, {sessions.__file__!r}, *shlex.split(sys.argv[-1])[2:]])\n"
            + "print(os.environ.get('SSH_SEND_RESULT', 'SENT: fixture recipient'))\n"
            + "raise SystemExit(int(os.environ.get('SSH_SEND_STATUS', '0')))\n",
            encoding="utf-8",
        )
        ssh.chmod(0o755)
        _ = self.enterContext(cast(AbstractContextManager[object], mock.patch.dict(os.environ, {
            **daemon_environment(self.root), "HOME": str(self.root), "PATH": f"{binaries}{os.pathsep}{os.environ.get('PATH', '')}",
            "CONF_DIR": str(self.root / "config"),
            "CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": "",
            "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions"),
            "SSH_RECORD": str(self.ssh_log),
            "SSH_SNAPSHOT": roster.RosterSnapshot(self.recipient_roster([], [])).encode(),
        }, clear=True)))
        self.local = self.recipient_roster([], [])
        self.relayed, self.daemon_calls = [], []
        _ = self.enterContext(mock.patch.object(send, "STATE", self.root / "state"))
        _ = self.enterContext(mock.patch.object(roster, "roster", side_effect=self.read_local))
        _ = self.enterContext(mock.patch.object(send, "relay", side_effect=self.relay))
        _ = self.enterContext(mock.patch.object(unit_lookup, "checked_conversation", side_effect=self.checked_recipient))
        _ = self.enterContext(mock.patch.object(unit_lookup, "current_claude_record", side_effect=self.current_fixture_record))
        _ = self.enterContext(mock.patch.object(codex_daemon, "queue", side_effect=self.daemon))
        _ = self.enterContext(mock.patch.object(send, "user", side_effect=AssertionError("never reach a real user channel")))

    def read_local(self, _environment: object, scope: roster.RosterScope, *, membership: staff.StaffSnapshot,
                   registry: sessions.RegistryRead,
                   participants: roster.AllRosterSessions | roster.MessageParticipants) -> roster.Roster:
        del registry
        self.assertEqual(scope, roster.ThisMachine())
        self.assertEqual(membership, staff.StaffSnapshot(tuple(self.staff_rows.values())))
        if isinstance(participants, roster.MessageParticipants):
            return replace(self.local, entries=[entry for entry in self.local.entries if not (
                entry.kind == "codex" and isinstance(entry.thread, roster.NoCodexThread)
                and isinstance(entry.pane, HerdrPlace))])
        return self.local

    def relay(self, message: send.Message, _timeout: float) -> send.Result:
        self.relayed.append(message)
        return send.Result("sent", "fixture Claude")

    def daemon(self, owner: codex_daemon.CodexDaemon, thread: str, _text: str, **_options: object) -> codex_daemon.QueueResult:
        self.assertIsInstance(owner, codex_daemon.CodexDaemon)
        self.daemon_calls.append(thread)
        return codex_daemon.Queued()

    def row(self, name: str, address: str, *, machine: str = "mac") -> roster.RosterEntry:
        identity = "native-" + address.removeprefix("worker:") if address.startswith("worker:") else address.split(":", 1)[1]
        self.staff_member(identity, name)
        kind = "claude" if address.startswith("session:") else "codex"
        worker = address.startswith("worker:")
        return roster.RosterEntry(
            machine, kind, "worker" if worker else "freestanding", name, "working",
            roster.Messageable(address), "/fixture", roster.NoShowrunner(), roster.NoDirector(),
            roster.WorkerAssignment("impl", "/fixture/run") if worker else roster.NotAWorker(),
            roster.CodexThread(identity) if kind == "codex" else roster.NoCodexThread(),
            roster.ClaudeSession(address.removeprefix("session:")) if kind == "claude" else roster.NoClaudeSession(),
            daemon=(codex_daemon.CodexDaemon(self.root / ".codex2", self.root / "daemon.sock")
                    if address.startswith("codex:") else roster.NotDaemonSession()),
        )

    def peer(self, rows: list[roster.RosterEntry], *, problems: tuple[str, ...] = ()) -> None:
        os.environ["SSH_SNAPSHOT"] = roster.RosterSnapshot(self.recipient_roster(rows, list(problems))).encode()

    def ssh_calls(self) -> list[dict[str, object]]:
        if not self.ssh_log.exists():
            return []
        return [cast(dict[str, object], json.loads(line)) for line in self.ssh_log.read_text().splitlines()]

    def forwarded(self) -> list[list[str]]:
        calls = [cast(list[str], call["args"]) for call in self.ssh_calls()]
        return [shlex.split(call[-1]) for call in calls if "send.py" in call[-1]]

    def run_main(self, to: str, *options: str, text: str = "fixture text") -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            try:
                status = registered_main(["--to", to, "--from", "session:fixture-sender", *options, "--text", text])
            except SystemExit as error:
                status = int(cast(int, error.code))
        return status, output.getvalue(), errors.getvalue()

    def test_skip_closed_uses_live_peer_worker_after_closed_local_worker(self) -> None:
        peer = self.row("impl", "worker:peer-run/impl")
        assert isinstance(peer.thread, roster.CodexThread)
        address = f"codex:{peer.thread.thread_id}"
        closed = replace(peer, machine="natedev", status="closed", reach=roster.CannotReceiveMessages("closed"))
        self.local = self.recipient_roster([closed], [])
        self.peer([peer])
        status, output, errors = self.run_main(address, "--skip-closed")
        self.assertEqual((status, errors), (0, ""), output)
        forwarded, = self.forwarded()
        self.assertEqual(forwarded[forwarded.index("--to") + 1], address)
        self.assertIn("--skip-closed", forwarded)
        self.assertEqual(self.relayed + self.daemon_calls, [])

    def test_skip_closed_accepts_the_peer_closed_result(self) -> None:
        with mock.patch.object(send, "run",
                               return_value=(SEND_CLOSED_EXIT, "CLOSED: closed worker\n", "")):
            status, output, errors = self.run_main("codex:peer-thread", "--skip-closed", "--machine", "mac")
        self.assertEqual((status, output, errors), (SEND_CLOSED_EXIT, "CLOSED: on mac: closed worker\n", ""))

    def test_skip_closed_reports_proven_absence_after_a_clean_peer_miss(self) -> None:
        with mock.patch.object(failed_lookup, "report") as report:
            status, output, errors = self.run_main("codex:gone", "--skip-closed")
        self.assertEqual((status, output, errors),
                         (SEND_ABSENT_EXIT, "ABSENT: no live Codex session has address codex:gone\n", ""))
        self.assertEqual(len(self.ssh_calls()), 1)
        self.assertEqual(self.forwarded(), [])
        report.assert_not_called()

    def test_skip_closed_cannot_prove_absence_with_an_incomplete_roster(self) -> None:
        unknown = replace(self.row("", "codex:unknown"), thread=roster.NoCodexThread(),
                          reach=roster.CannotReceiveMessages("interactive Codex in a herdr pane"),
                          pane=HerdrPlace("agents", "w1:p1"))
        clean = self.recipient_roster([], [])
        unreadable = self.recipient_roster([], ["Codex daemon: socket unreadable"])
        unidentified = self.recipient_roster([unknown], [])
        self.staff_member("holder", "holder")
        worker = staff.StaffRow(staff.StaffId("worker"), "worker", "impl", staff.ReportsTo(staff.StaffId("holder")),
                                current_session=staff.StaffId("worker-thread"))
        self.staff_rows[worker.id] = worker
        for address, local, peer in (
            ("codex:gone", unreadable, clean), ("codex:gone", clean, unreadable),
            ("codex:gone", unidentified, clean), ("codex:gone", clean, unidentified),
            (f"codex:{worker.current_session}", unidentified, clean),
        ):
            with self.subTest(address=address, local=local, peer=peer):
                self.local = local
                self.peer(peer.entries, problems=tuple(peer.problems))
                with mock.patch.object(failed_lookup, "report") as report:
                    status, output, errors = self.run_main(address, "--skip-closed")
                self.assertEqual(status, 0, output + errors)
                self.assertTrue(output.startswith("KEPT: "), output)
                report.assert_not_called()
        self.assertEqual(self.forwarded(), [])

    def test_skip_closed_reports_pending_when_ssh_loses_the_response(self) -> None:
        for code in (None, 255):
            with (self.subTest(code=code), mock.patch.object(send, "run", return_value=(code, "", "connection lost"))):
                status, output, errors = self.run_main("codex:gone", "--machine", "mac", "--skip-closed")
                self.assertEqual(status, send.EXIT["pending"], output + errors)
                self.assertTrue(output.startswith("PENDING: ssh mac:"), output)

    def test_skip_closed_accepts_only_a_confirmed_peer_absence_result(self) -> None:
        reply = "ABSENT: no live Codex session has address codex:gone\n"
        for code, flags, expected in (
            (SEND_ABSENT_EXIT, ("--skip-closed",), SEND_ABSENT_EXIT),
            (SEND_ABSENT_EXIT, (), 0),
            (3, ("--skip-closed",), 3),
        ):
            with (self.subTest(code=code, flags=flags),
                  mock.patch.object(send, "run", return_value=(code, reply, ""))):
                status, output, errors = self.run_main("codex:gone", "--machine", "mac", *flags)
            self.assertEqual((status, errors), (expected, ""), output)
            if expected == SEND_ABSENT_EXIT:
                self.assertEqual(output, "ABSENT: on mac: no live Codex session has address codex:gone\n")
            elif expected == 3:
                self.assertTrue(output.startswith("FAILED: ssh mac:"), output)
            else:
                self.assertTrue(output.startswith("KEPT: "), output)

    def test_skip_closed_requires_local_absence_when_the_peer_loses_its_route(self) -> None:
        address = "codex:peer-thread"
        self.peer([self.row("peer", address)])
        for problems, expected in ((["Codex daemon: socket unreadable"], 0), ([], SEND_ABSENT_EXIT)):
            with (self.subTest(problems=problems), mock.patch.dict(os.environ, {
                "SSH_SEND_RESULT": f"ABSENT: no live Codex session has address {address}",
                "SSH_SEND_STATUS": str(SEND_ABSENT_EXIT),
            })):
                self.local = self.recipient_roster([], problems)
                status, output, errors = self.run_main(address, "--skip-closed")
            self.assertEqual((status, errors), (expected, ""), output)
            if expected == SEND_ABSENT_EXIT:
                self.assertEqual(output, f"ABSENT: on mac: no live Codex session has address {address}\n")
            else:
                self.assertTrue(output.startswith("KEPT: "), output)
                self.assertIn(f"cannot prove local absence of {address} after the peer lost its route", output)
        self.assertEqual(len(self.ssh_calls()), 4)
        self.assertEqual(len(self.forwarded()), 2)

    def test_peer_worker_staff_identity_uses_the_native_thread(self) -> None:
        previous = self.row("peer worker", "worker:peer-run/impl")
        current = self.row("new worker", "worker:new-run/impl")
        self.peer([previous, current])
        self.staff_rows = {"native-peer-run/impl": staff.StaffRow(
            staff.StaffId("native-peer-run/impl"), "worker", "peer worker", staff.StaffRoot(),
            current_session=staff.StaffId("native-new-run/impl"))}
        status, output, errors = self.run_main("worker:peer-run/impl")
        self.assertEqual((status, errors), (0, ""), output)
        self.assertEqual(self.forwarded()[0][self.forwarded()[0].index("--to") + 1], "worker:new-run/impl")

    def test_nonstaff_peer_names_refuse_and_addresses_keep_their_transport(self) -> None:
        for address in ("session:peer", "codex:peer-thread", "worker:peer-run/impl"):
            for target in ("morty", address, "unowned-name"):
                with self.subTest(address=address, target=target):
                    name = "unowned-name" if target == "unowned-name" else "morty"
                    self.peer([self.row(name, address)])
                    director = self.row("queue", "session:director-session", machine="natedev")
                    self.local = self.recipient_roster([director], [])
                    self.staff_rows.clear()
                    self.staff_member("director-session", "queue")
                    before = self.forwarded()
                    status, output, errors = self.run_main(target)
                    if target != address:
                        self.assertEqual(status, 2, errors)
                        self.assertTrue(output.startswith("REFUSED:"), output)
                        self.assertIn(target, errors)
                        self.assertEqual(self.forwarded(), before)
                        continue
                    self.assertEqual((status, errors), (0, ""), output)
                    forwarded = self.forwarded()[-1]
                    self.assertEqual(forwarded[forwarded.index("--to") + 1], address)
        self.assertEqual(self.relayed + self.daemon_calls, [])

    def test_remote_fixed_staff_recipient_forwards_the_id_and_required_kind(self) -> None:
        peer = self.row("runner", "session:runner-session")
        self.staff_rows.clear()
        runner = staff.StaffRow(staff.StaffId("fixed-runner"), "showrunner", "runner", staff.StaffRoot(),
                                current_session=staff.StaffId("runner-session"))
        self.staff_rows[runner.id] = runner
        self.peer([peer])
        status, output, errors = self.run_main(runner.id, "--recipient-kind", "showrunner")
        self.assertEqual((status, errors), (0, ""), output)
        forwarded = self.forwarded()[-1]
        self.assertEqual(forwarded[forwarded.index("--to") + 1], runner.id)
        self.assertEqual(forwarded[forwarded.index("--recipient-kind") + 1], "showrunner")
        self.assertEqual(self.relayed, [])

    def test_remote_only_claude_worker_and_daemon_recipients_forward_their_addresses(self) -> None:
        for address in ("session:peer", "worker:peer-run/impl", "codex:peer-thread"):
            with self.subTest(address=address):
                self.staff_rows.clear()
                self.peer([self.row("peer name", address)])
                status, output, errors = self.run_main("peer name")
                self.assertEqual((status, errors), (0, ""), output)
                forwarded = self.forwarded()[-1]
                expected = "staff:peer" if address.startswith("session:") else address
                self.assertEqual(forwarded[forwarded.index("--to") + 1], expected)
                self.assertIn("--here", forwarded)
                self.assertNotIn("--forwarded-conversation", forwarded)
                self.assertNotIn("--action", forwarded)
                self.assertNotIn("--no-action", forwarded)
        self.assertEqual(len(self.forwarded()), 3)
        self.assertEqual(self.relayed, [])
        self.assertEqual(self.daemon_calls, [])
        peer = replace(self.row("", "session:registry-peer"), registry_name=roster.RegistryName("mac"))
        self.peer([peer])
        self.staff_rows.clear()
        status, output, errors = self.run_main("mac")
        self.assertEqual((status, errors), (0, ""), output)
        forwarded = self.forwarded()[-1]
        self.assertEqual(forwarded[forwarded.index("--to") + 1], "session:registry-peer")
        self.assertTrue(all(_ssh_host(cast(list[str], call["args"])) == "mac" for call in self.ssh_calls()))
        self.assertEqual(self.relayed + self.daemon_calls, [])
        status, output, errors = self.run_main("mac", "--machine", "mac", text="Explicit machine")
        self.assertEqual((status, errors), (0, ""), output)
        forwarded = self.forwarded()[-1]
        self.assertEqual(forwarded[forwarded.index("--to") + 1], "mac")

    def test_remote_only_addresses_are_looked_up_before_local_transport_fallback(self) -> None:
        directory = self.enterContext(short_socket_directory())
        listener = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        path = str(Path(directory) / "peer.sock")
        listener.bind(path)
        write_text_atomic(self.root / "peer-sessions" / f"{os.getpid()}.json", json.dumps({
            "pid": os.getpid(), "sessionId": "peer", "name": "peer", "updatedAt": 1, "messagingSocketPath": path,
        }))
        for address, problems in (
            ("session:peer", ()), ("worker:peer-run/impl", ()), ("codex:peer-thread", ()),
            ("session:peer", ("peer session source unreadable",)),
        ):
            with self.subTest(address=address, problems=problems):
                if problems:
                    self.peer([], problems=problems)
                    target, host = address, "mac"
                else:
                    self.peer([self.row("peer", address)])
                    listed = roster.peer_roster(os.environ)
                    listing = io.StringIO()
                    with mock.patch.object(roster, "roster", return_value=listed), redirect_stdout(listing):
                        self.assertEqual(roster.main(["--json"]), 0)
                    document = cast(dict[str, object], json.loads(listing.getvalue()))
                    printed = cast(list[roster.SerializedRosterEntry], document["entries"])[0]
                    self.assertEqual(printed["machine"], "mac")
                    target, host = printed["address"], printed["machine"]
                status, output, errors = self.run_main(target)
                self.assertEqual((status, errors), (0, ""), output)
                forwarded = self.forwarded()[-1]
                self.assertEqual(forwarded[forwarded.index("--to") + 1], address)
                self.assertIn("--here", forwarded)
                self.assertTrue(all(_ssh_host(cast(list[str], call["args"])) == host
                                    for call in self.ssh_calls()))
        self.assertEqual(len(self.forwarded()), 4)
        self.assertEqual(self.relayed, [])
        self.assertEqual(self.daemon_calls, [])

    def test_a_name_on_both_machines_delivers_here_without_ssh(self) -> None:
        self.local = self.recipient_roster([self.row("shared", "codex:local", machine="natedev")], [])
        self.peer([self.row("shared", "codex:peer")])
        self.staff_member("peer", "different staff name")
        status, output, errors = self.run_main("shared")
        self.assertEqual((status, errors), (0, ""), output)
        self.assertEqual(self.daemon_calls, ["local"])
        self.assertEqual(self.ssh_calls(), [])

    def test_here_and_uds_never_ask_the_other_machine(self) -> None:
        self.peer([self.row("remote transport", "codex:peer")])
        self.staff_member("local", "remote")
        with short_socket_directory() as directory, socket.socket(socket.AF_UNIX) as listener:
            address = f"uds:{directory}/local.sock"
            listener.bind(address.removeprefix("uds:"))
            _ = (self.root / "sessions/local.json").write_text(json.dumps({
                "pid": os.getpid(), "sessionId": "local", "name": "local transport", "updatedAt": 1,
                "messagingSocketPath": address.removeprefix("uds:")}))
            for index, (target, flags) in enumerate((("remote", ["--here"]), (address, []), (address, ["--machine", "mac"]))):
                with self.subTest(target=target):
                    status, output, errors = self.run_main(target, *flags, text=f"Routing case {index}")
                    self.assertEqual((status, errors), (0, ""), output)
        self.assertEqual(self.ssh_calls(), [])
        self.assertEqual(len(self.relayed), 3)

    def test_parse_names_each_resolution_scope_and_each_recipient_selection(self) -> None:
        for flags, expected_scope in (([], send.LocalThenPeer()), (["--here"], send.LocalOnly()),
                                      (["--machine", "mac"], send.NamedMachine("mac"))):
            for selection_flags, expected_selection in (
                ([], send.RosterLookup("recipient")),
            ):
                with self.subTest(scope=expected_scope, selection=expected_selection):
                    options = send.parse(["--to", "recipient", *flags, *selection_flags, "--text", "hello"])
                    self.assertEqual(options.scope, expected_scope)
                    self.assertEqual(options.selection, expected_selection)
        with self.assertRaises(SystemExit) as raised, redirect_stderr(io.StringIO()):
            _ = send.parse(["--to", "x", "--here", "--machine", "mac", "--text", "hello"])
        self.assertEqual(raised.exception.code, 2)


    def test_named_machine_skips_local_and_peer_roster_resolution(self) -> None:
        self.staff_member("remote", "bare name")
        self.local = self.recipient_roster([], ["local source unavailable"])
        status, output, errors = self.run_main("bare name", "--machine", "mac")
        self.assertEqual((status, errors), (0, ""), output)
        self.assertEqual(len(self.ssh_calls()), 1)
        self.assertEqual(_ssh_host(cast(list[str], self.ssh_calls()[0]["args"])), "mac")
        self.assertEqual(self.forwarded()[0][self.forwarded()[0].index("--to") + 1], "staff:remote")
        self.assertIn("--here", self.forwarded()[0])
        for host in ("Nates-MacBook-Pro-2023", "MAC", "nates-MACBOOK-pro-2023"):
            with self.subTest(host=host):
                status, output, errors = self.run_main("bare name", "--machine", host)
                self.assertEqual((status, errors), (0, ""), output)
                self.assertEqual(_ssh_host(cast(list[str], self.ssh_calls()[-1]["args"])), "mac")
        before = len(self.ssh_calls())
        status, output, errors = self.run_main("bare name", "--machine", "other-host")
        self.assertEqual(status, 2)
        self.assertEqual(output, "")
        for value in ("unknown machine", "other-host", "accepted names", "mac", "natedev", "Nates-MacBook-Pro-2023"):
            self.assertIn(value, errors)
        self.assertEqual(len(self.ssh_calls()), before)

    def test_clean_peer_misses_keep_each_forms_local_outcome(self) -> None:
        for target, expected in (("session:gone", 1), ("codex:gone", 2), ("worker:gone/impl", 2), ("bare missing", 2)):
            with self.subTest(target=target):
                before = len(self.ssh_calls())
                status, output, errors = self.run_main(target)
                self.assertEqual(status, expected, output + errors)
                self.assertEqual(len(self.ssh_calls()), before + 1)
                if target.startswith("session:"):
                    self.assertIn("fixture text", send.queue_path("session-gone").read_text())
                elif target.startswith("worker:"):
                    self.assertIn("no roster session has address", errors)
                elif target.startswith("codex:"):
                    self.assertIn("no live Codex daemon has thread gone loaded; checked ~/.codex", output)
                else:
                    self.assertIn("no staff row or live session for 'bare missing'", errors)
        self.assertEqual(self.daemon_calls, [])
        self.assertEqual(self.relayed, [])
        self.assertEqual(self.forwarded(), [])

    def test_local_problems_prevent_unproven_bare_name_fallback_to_the_peer(self) -> None:
        director = self.row("queue", "codex:director-thread", machine="natedev")
        self.peer([self.row("visitor", "codex:peer")])
        # The peer fixture also registers the name locally. Only the peer knows this name.
        del self.staff_rows["peer"]
        for target, expected_status, problems in (
            ("visitor", 0, ["worker source unreadable"]),
            ("queue-unit", 0, ["worker source unreadable"]),
            ("queue-unit", 0, []),
        ):
            with self.subTest(target=target, problems=problems):
                self.local = self.recipient_roster([director], problems)
                status, output, errors = self.run_main(target)
                self.assertEqual(status, expected_status, output + errors)
                if target == "visitor":
                    self.assertIn("absence of visitor here is not proven", errors)
                    self.assertNotIn("worker source unreadable", errors)
                    self.assertIn("roster problems omitted: 1; run ~/.claude/scripts/lib/py "
                                  + "~/.claude/scripts/message/roster.py", errors)
                    self.assertIn("--machine", errors)
                    self.assertIn("address", errors)
                    self.assertEqual(self.relayed + self.daemon_calls, [])
                else:
                    self.assertEqual(errors, "")
                    self.assertEqual(self.daemon_calls[-1], "director-thread")
        self.assertEqual(self.ssh_calls(), [])
        self.assertEqual(self.relayed, [])

    def test_missing_live_name_is_refused_after_peer_durable_warnings(self) -> None:
        holder = duty_holder_fixture(staff.Duty.UNIT_ANOMALIES)
        self.staff_rows[holder.id] = holder
        warning = 'durable role /fixture/design.json: missing or invalid repository'
        os.environ['SSH_SNAPSHOT'] = roster.RosterSnapshot(roster.Roster([], [], [warning])).encode()
        with mock.patch.object(failed_lookup, "send_notice") as notice:
            status, output, errors = self.run_main('bare missing')
        notice.assert_not_called()
        self.assertEqual(status, 2, output + errors)
        self.assertTrue(output.startswith("REFUSED:"), output)
        self.assertEqual(self.relayed, [])
        self.assertEqual(errors.splitlines(), [
            "send.py: no staff row or live session for 'bare missing'",
            'send.py: roster problems omitted: 1; run ~/.claude/scripts/lib/py '
            + '~/.claude/scripts/message/roster.py',
        ])
        self.assertEqual(len(self.ssh_calls()), 1)

    def test_an_address_can_resolve_on_peer_even_when_a_local_source_failed(self) -> None:
        self.local = self.recipient_roster([], ["worker source unreadable"])
        self.peer([self.row("peer", "codex:peer")])
        status, output, errors = self.run_main("codex:peer")
        self.assertEqual(status, 0, output + errors)
        self.assertEqual(errors, "")
        self.assertEqual(len(self.forwarded()), 1)

    def test_remote_between_turns_worker_address_keeps_no_roster_address_error(self) -> None:
        row = self.row("impl", "worker:remote/impl")
        row = roster.RosterEntry(row.machine, row.kind, row.role, row.name, row.status,
            roster.CannotReceiveMessages("between turns; its unit director resumes it"), row.cwd,
            row.showrunner, row.director, row.assignment, row.thread, row.session)
        self.peer([row])
        status, output, errors = self.run_main("worker:remote/impl")
        self.assertEqual(status, 2, output + errors)
        self.assertTrue(output.startswith("REFUSED:"), output)
        self.assertIn("no roster session has address worker:remote/impl", errors)
        self.assertEqual(self.forwarded(), [])

    def test_ambiguous_peer_name_lists_every_address_before_sending(self) -> None:
        self.peer([self.row("shared", "codex:one"), self.row("shared", "worker:run/two")])
        self.staff_rows.clear()
        status, output, errors = self.run_main("shared")
        self.assertEqual(status, 2, output + errors)
        self.assertTrue(output.startswith("REFUSED:"), output)
        self.assertIn("no staff row or live session for 'shared'", errors)
        self.assertEqual(self.forwarded(), [])

    def test_unreachable_peer_keeps_known_staff_and_reports_unknown_targets(self) -> None:
        self.staff_member("remote", "only peer")
        holder = duty_holder_fixture(staff.Duty.UNIT_ANOMALIES)
        self.staff_rows[holder.id] = holder
        director = self.row("queue", "codex:director-thread", machine="natedev")
        self.local = self.recipient_roster([director], [])
        os.environ["SSH_SNAPSHOT"], os.environ["SSH_ROSTER_STATUS"] = "ssh: connection refused", "255"
        for target in ("only peer", "queue-unit", "missing-peer", "session:missing-peer", "missing-name"):
            if target == "missing-name":
                self.local = roster.Roster([], [])
                self.staff_rows = {holder.id: holder}
                self.peer([])
                os.environ["SSH_ROSTER_STATUS"] = "0"
            with (self.subTest(target=target),
                  mock.patch.object(review_hold, "start_kept_delivery") as start,
                  mock.patch.object(failed_lookup, "send_notice") as notice,
                  mock.patch.object(failed_lookup, "report", wraps=failed_lookup.report) as report):
                status, output, errors = self.run_main(target)
                self.assertEqual(status, 2 if target == "missing-name" else 0, output + errors)
                if target in ("missing-peer", "session:missing-peer"):
                    notice.assert_not_called()
                    self.assertEqual(len(errors.splitlines()), 1)
                    self.assertEqual(errors, "send.py: roster problems omitted: 1; "
                                     + "run ~/.claude/scripts/lib/py ~/.claude/scripts/message/roster.py\n")
                    self.assertNotIn("not reached", errors)
                    self.assertTrue(output.startswith("KEPT:"), output)
                    self.assertIn(f"recipient lookup failed for {target!r}", output)
                    report.assert_not_called()
                    start.assert_called_once()
                elif target == "only peer":
                    self.assertTrue(output.startswith("KEPT:"), output)
                    start.assert_called_once()
                    notice.assert_not_called()
                    report.assert_not_called()
                elif target == "missing-name":
                    notice.assert_not_called()
                    reason = f"send.py: no staff row or live session for {target!r}"
                    self.assertTrue(output.startswith("REFUSED:"), output)
                    self.assertEqual(errors, reason + "\n")
                    report.assert_not_called()
                    start.assert_not_called()
                else:
                    notice.assert_not_called()
                    report.assert_not_called()
                    self.assertEqual(errors, "")
                    self.assertEqual(self.daemon_calls[-1], "director-thread")
        self.assertEqual(self.forwarded(), [])

    def test_refusal_advice_matches_worker_ownership_and_socketless_claude_state(self) -> None:
        for role, kind, relationship, reason, expected_tail in (
            ("worker", "codex", roster.UnderDirector("unit", "director", "session:director"), "blind reviewer",
             "; contact its unit director director or wait"),
            ("worker", "codex", roster.NoDirector(), "between turns; no unit director is running", ""),
            ("freestanding", "claude", roster.NoDirector(), "no messaging socket",
             "; wait for it to open its messaging socket, then read the roster again and send again"),
        ):
            for remote in (False, True):
                with self.subTest(role=role, remote=remote):
                    row = roster.RosterEntry("mac" if remote else "natedev", kind, cast(roster.Role, role), "recipient", "waiting",
                        roster.CannotReceiveMessages(reason), "/fixture", roster.NoShowrunner(), relationship,
                        roster.WorkerAssignment("review", "/run") if role == "worker" else roster.NotAWorker())
                    target = "recipient"
                    if kind == "claude":
                        row = replace(row, session=roster.ClaudeSession("socketless"))
                        target = "session:socketless"
                    self.local = self.recipient_roster([] if remote else [row], [])
                    self.peer([row] if remote else [])
                    before = len(self.forwarded())
                    status, output, errors = self.run_main(target)
                    self.assertEqual(status, 0, output + errors)
                    self.assertTrue(output.startswith("KEPT:"), output)
                    self.assertIn(f"recipient cannot take messages ({reason}){expected_tail}\n", errors)
                    self.assertEqual(len(self.forwarded()), before)


@final
class PaneWorkerMessageTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        from scripts.herdr import test_worker_panes as pane_fixtures

        super().__init__(methodName)
        self.fixture = pane_fixtures.WorkerPaneTests("runTest")
        self.row_id = staff.StaffId("")
        self.state = Path()

    @property
    def row(self) -> staff.StaffRow:
        return next(row for row in staff.snapshot().rows if row.id == self.row_id)

    @override
    def setUp(self) -> None:
        _ = set_up_fixture(self.addCleanup, self.fixture)
        self.row_id = self.fixture.worker("impl").id
        self.fixture.world.add(self.row, "w1:p1")
        self.state = self.fixture.root / "messages"
        _ = (self.fixture.root / "conf/direct.conf").write_text("worker_split_ratio=0.667\n")
        _ = self.enterContext(mock.patch.object(send, "STATE", self.state))
        _ = self.enterContext(mock.patch.object(roster, "roster", return_value=roster.Roster([], [])))
        _ = self.enterContext(mock.patch.object(unit_lookup, "checked_conversation",
                                                 return_value=unit_lookup.ProvedAbsentUnit()))
        _ = self.enterContext(mock.patch.object(sessions, "read_registry", return_value=sessions.RegistryRead((), ())))
        _ = self.enterContext(mock.patch.object(sessions, "live_sessions", return_value=[]))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "CODEX_THREAD_ID": str(self.fixture.parent.current_session), "CLAUDE_CODE_SESSION_ID": "",
        })))
        _ = write_send_config(self.fixture.root / "conf/send.conf", "")

    def deliver(self, address: str, text: str, *flags: str) -> send.Result:
        return send.send(send.parse(["--here", "--to", address, "--from", "fixture",
                                     "--forwarded-shown-sender", "fixture", "--text", text, *flags]))

    def codex_agent(self) -> tuple[staff.StaffRow, roster.Roster]:
        """Add one private Codex agent and its pane route."""
        from scripts.herdr import herdr

        row = fixture_member("producer", name="pane-agent")
        self.fixture.world.add(row, "w2:p1", family="codex", workspace="w2", tab="w2:t1")
        pane_result = self.fixture.world.result

        def result(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
            if arguments[:2] == ("agent", "list"):
                return {"agents": [{"pane_id": "w2:p1", "agent": "codex", "agent_status": "idle"}]}
            return pane_result(*arguments, deadline=deadline)

        with (mock.patch.object(herdr, "live_sessions", return_value=[{"name": "reported"}]),
              mock.patch.object(herdr, "herdr_processes", return_value=[]),
              mock.patch.object(self.fixture.world, "result", side_effect=result)):
            found = read_roster(os.environ, roster.ThisMachine())
        observed = roster.Roster([entry for entry in found.entries
                                  if entry.pane == herdr.HerdrPlace("reported", "w2:p1")], found.problems)
        return row, observed

    def test_codex_pane_agent_resolves_by_staff_and_thread_and_submits_once(self) -> None:
        from scripts.herdr import herdr

        row, observed = self.codex_agent()
        self.assertEqual(observed.entries[0].thread, roster.CodexThread(str(row.current_session)))
        self.assertEqual(observed.entries[0].reach, roster.Messageable(f"codex:{row.current_session}"))
        routes = [send.resolve_recipient(address, send.LocalOnly(), observed, membership=staff.snapshot())
                  for address in (row.name, f"codex:{row.current_session}")]
        self.assertIsInstance(routes[0], send.CodexPaneRecipient)
        self.assertEqual(routes[0], routes[1])
        for address in (row.name, f"codex:{row.current_session}"):
            with (self.subTest(address=address), mock.patch.object(roster, "roster", return_value=observed),
                  mock.patch.object(herdr, "Herdr", return_value=self.fixture.world) as client,
                  mock.patch.object(self.fixture.world, "prompt", wraps=self.fixture.world.prompt) as submit):
                result = self.deliver(address, "Read the private report.", "--urgent")
                self.assertEqual(result.outcome, "sent", result.detail)
                client.assert_called_once_with("reported")
                submit.assert_called_once()
                self.assertEqual(submit.call_args.args[0], "w2:p1")
                self.assertIn("Read the private report.", cast(str, submit.call_args.args[1]))
                self.assertEqual(submit.call_args.kwargs["target"], row.current_session)
                self.assertEqual(submit.call_args.kwargs["proof"], herdr.SubmitStarts(40000))
                self.assertIsInstance(cast(object, submit.call_args.kwargs["on_submission"]), herdr.TrackedPromptSubmission)
        prompts = [command for command in self.fixture.world.commands if command[:2] == ("agent", "prompt")]
        self.assertEqual([command[2] for command in prompts], ["w2:p1", "w2:p1"])
        for stop in ("before pane input", "inside pane input"):
            with self.subTest(stop=stop):
                self.check_codex_pane_batch_recovery(row, observed, stop)

    def check_codex_pane_batch_recovery(self, row: staff.StaffRow, observed: roster.Roster, stop: str) -> None:
        world = self.fixture.world
        world.locations["w2:p1"]["agent_status"] = "idle"
        pane_run = world.run
        thread = str(row.current_session)
        key = review_hold.BatchRecipientKey(stop.replace(" ", "-"))
        inbox = self.state / f"{key.value}.jsonl"

        def run(*arguments: str, deadline: float = math.inf) -> str:
            response = pane_run(*arguments, deadline=deadline)
            if arguments[:2] == ("agent", "prompt"):
                with inbox.open("a", encoding="utf-8") as output:
                    _ = output.write(json.dumps(arguments[3]) + "\n")
            return response

        def release() -> send.Result:
            with review_hold.pause_lock(staff.StaffId(key.value)):
                return send.release_saved_batch(key, send.RosterLookup(f"codex:{thread}"),
                                                review_hold.NoDirectorPause(), legacy=True)

        at = send.now().timestamp()
        reports = write_legacy_hold(key.state_path, at)
        with (mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(world, "run", side_effect=run)):
            if stop == "before pane input":
                stop_in_child(release, send, "mark_batch_submitting", when="before")
                self.assertEqual(release().outcome, "sent")
                expected = 1
            else:
                stop_in_child(release, world, "run", argument=1, matches=lambda verb: verb == "prompt")
                result = release()
                self.assertIsInstance(result, send.CodexBatchPending)
                reserved = review_hold.reserved_batch(key)
                assert isinstance(reserved, review_hold.ReservedMessageBatch)
                self.assertEqual(reserved.messages[0].text, reports[0])
                submitted, = [cast(str, json.loads(line)) for line in inbox.read_text().splitlines()]
                codex_batch_transcript(Path.home() / ".codex", thread, submitted)
                self.assertEqual(release(), send.Result("skipped", send.ONCE_ACCEPTED))
                _ = write_legacy_hold(key.state_path, at + 1)
                world.locations["w2:p1"]["agent_status"] = "idle"
                self.assertEqual(release().outcome, "sent")
                expected = 2
            self.assertEqual(release().detail, "no message batch is due")
        received = [cast(str, json.loads(line)) for line in inbox.read_text().splitlines()]
        self.assertEqual(len(received), expected)
        self.assertEqual(len(set(received)), expected)

    def test_codex_pane_failure_reports_the_herdr_error(self) -> None:
        row, observed = self.codex_agent()
        pane_run = self.fixture.world.run

        def run(*arguments: str, deadline: float = math.inf) -> str:
            if arguments[:2] == ("agent", "prompt"):
                raise herdr_types.HerdrFailure("agent_prompt_stalled: private pane did not start", code="agent_prompt_stalled")
            return pane_run(*arguments, deadline=deadline)

        output = io.StringIO()
        with (mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(self.fixture.world, "run", side_effect=run), redirect_stdout(output)):
            code = send.main(["--here", "--to", row.name, "--from", "fixture", "--urgent",
                              "--forwarded-shown-sender", "fixture", "--text", "Read the failure report."])
        self.assertEqual(code, 0)
        self.assertTrue(output.getvalue().startswith("KEPT:"))
        self.assertIn("agent_prompt_stalled: private pane did not start", output.getvalue())
        self.assertIn("Read the failure report.", send.pending(f"staff:{row.id}"))
        self.assertEqual(send.pending(f"staff:{row.id}"), "")

    def test_keyed_codex_pane_retry_stays_pending_after_lost_confirmation(self) -> None:
        row, observed = self.codex_agent()
        address = f"codex:{row.current_session}"
        route = send.resolve_recipient(address, send.LocalOnly(), observed, membership=staff.snapshot())
        assert isinstance(route, send.CodexPaneRecipient)
        message = send.Message(address, "fixture", "Read the report.", "", "report", review_delivery=True)
        copies: list[str] = []

        def prompt(_place: HerdrPlace, text: str, *, target: str, timeout: float) -> None:
            self.assertEqual((target, timeout), (row.current_session, 1))
            copies.append(text)
            if len(copies) == 1:
                raise OSError("The pane lost confirmation.")

        with mock.patch("scripts.message.send._prompt_pane", side_effect=prompt):
            first = send.deliver_codex(message, route, 1, selection=send.RosterLookup(address))
            with mock.patch.object(send, "now", return_value=send.now() + timedelta(minutes=2)):
                retry = send.deliver_codex(message, route, 1, selection=send.RosterLookup(address))
        self.assertEqual(len(copies), 1)
        self.assertEqual([first.outcome, retry.outcome], ["pending", "pending"])

    def test_first_keyed_pane_timeout_keeps_one_reader_notice_and_the_claim(self) -> None:
        row, observed = self.codex_agent()
        reader = self.fixture.parent
        options = send.parse(["--here", "--to", row.name, "--from", "fixture", "--urgent",
                              "--text", "Read the report.", "--key", "report", "--repeat-minutes", "5"])
        with (mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(review_hold, "request_kept_delivery") as wake,
              mock.patch.object(send, "_prompt_pane", side_effect=OSError("Lost confirmation.")) as prompt):
            first = send.send(options)
            self.assertIsInstance(first, send.UncertainRelayDelivery)
            self.assertEqual(first.outcome, "pending")
            claims = send.pending_deliveries(send.read_key_states()["report"])
            claim, = claims.values()
            self.assertTrue(claim.get("codex_pane_unconfirmed"))
            retry = send.send(options)
            self.assertEqual(retry.outcome, "pending")
            self.assertNotIsInstance(retry, send.UncertainRelayDelivery)
            self.assertEqual(send.pending_deliveries(send.read_key_states()["report"]), claims)
            prompt.assert_called_once()
            wake.assert_called_once_with(reader.id)
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertIn("Read the report.", notice["text"])
        self.assertIn("unconfirmed", notice["text"])

    def test_codex_pane_addresses_share_one_claim_until_the_repeat_window_ends(self) -> None:
        row, observed = self.codex_agent()
        options = send.parse(["--here", "--to", row.name, "--from", "fixture", "--urgent", "--text", "Read the report.",
                              "--key", "report", "--repeat-minutes", "5", "--timeout", "600"])
        native = options._replace(selection=send.RosterLookup(f"session:{row.current_session}"))
        started = send.now()
        with (mock.patch.object(roster, "roster", return_value=observed),
              mock.patch("scripts.message.send._prompt_pane", side_effect=[OSError("The pane lost confirmation."), None]) as prompt,
              mock.patch.object(send, "now", return_value=started) as clock):
            first = send.send(options)
            clock.return_value = started + timedelta(minutes=1)
            retry = send.send(native)
            self.assertEqual((first.outcome, retry.outcome), ("pending", "pending"))
            prompt.assert_called_once()

            clock.return_value = started + timedelta(minutes=5)
            after_expiry = send.send(native._replace(repeat_minutes=30))
            after_acceptance = send.send(options)
        self.assertEqual((after_expiry.outcome, after_acceptance.outcome), ("sent", "skipped"))
        self.assertEqual(prompt.call_count, 2)

    def test_codex_pane_staff_retry_stays_pending_after_the_thread_changes(self) -> None:
        row, observed = self.codex_agent()
        options = send.parse(["--here", "--to", row.name, "--from", "fixture", "--urgent", "--text", "Read the report.",
                              "--key", "report", "--repeat-minutes", "5"])
        started = send.now()
        with (mock.patch.object(roster, "roster", return_value=observed) as observe,
              mock.patch("scripts.message.send._prompt_pane", side_effect=[OSError("The pane lost confirmation."), None]) as prompt,
              mock.patch.object(send, "now", return_value=started) as clock):
            first = send.send(options)
            new_thread = staff.native_id(fixture_runtime_id("pane-agent-new-thread"))
            _ = staff.update_current_session(row.current_session, new_thread)
            entry, = observed.entries
            observe.return_value = roster.Roster([
                replace(entry, thread=roster.CodexThread(new_thread), reach=roster.Messageable(f"codex:{new_thread}")),
            ], [])
            clock.return_value = started + timedelta(minutes=1)
            retry = send.send(options)
        self.assertEqual((first.outcome, retry.outcome), ("pending", "pending"))
        prompt.assert_called_once()

    def test_codex_pane_late_confirmation_keeps_the_newer_staff_send_time(self) -> None:
        row, observed = self.codex_agent()
        options = send.parse(["--here", "--to", row.name, "--from", "fixture", "--urgent", "--text", "Read the report.",
                              "--key", "report", "--repeat-minutes", "5"])
        started = send.now()
        thread_a = row.current_session
        thread_b = staff.native_id(fixture_runtime_id("pane-agent-thread-b"))
        thread_c = staff.native_id(fixture_runtime_id("pane-agent-thread-c"))
        entry, = observed.entries
        submitted: list[str] = []

        def prompt(_place: HerdrPlace, _text: str, *, target: str, timeout: float) -> None:
            self.assertEqual(timeout, options.timeout)
            submitted.append(target)
            if target == thread_a:
                move_staff(thread_a, thread_b, minutes=6)
                self.assertEqual(send.send(options).outcome, "sent")

        with (mock.patch.object(roster, "roster", return_value=observed) as observe,
              mock.patch("scripts.message.send._prompt_pane", side_effect=prompt),
              mock.patch.object(repeat_guard, "check", return_value=repeat_guard.Decision()),
              mock.patch.object(send, "now", return_value=started) as clock):
            def move_staff(previous: staff.StaffId, current: staff.StaffId, *, minutes: int) -> None:
                _ = staff.update_current_session(previous, current)
                observe.return_value = roster.Roster([
                    replace(entry, thread=roster.CodexThread(current), reach=roster.Messageable(f"codex:{current}")),
                ], [])
                clock.return_value = started + timedelta(minutes=minutes)

            first = send.send(options)
            move_staff(thread_b, thread_c, minutes=7)
            retry = send.send(options)
        self.assertEqual((first.outcome, retry.outcome), ("sent", "skipped"))
        self.assertEqual(submitted, [thread_a, thread_b])

    def test_codex_pane_releases_a_claim_when_its_folder_sync_fails_before_input(self) -> None:
        row, observed = self.codex_agent()
        options = send.parse(["--here", "--to", row.name, "--from", "fixture", "--urgent", "--text", "Read the report.",
                              "--key", "report", "--repeat-minutes", "5"])
        keys = self.state / "keys.json"
        sync_folder = atomic_file.sync_folder
        claim_sync_failed = False

        def sync(folder: Path) -> None:
            nonlocal claim_sync_failed
            if not claim_sync_failed and folder == self.state and keys.is_file():
                claim_sync_failed = True
                raise OSError("The key folder sync failed.")
            sync_folder(folder)

        with (mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(atomic_file, "sync_folder", side_effect=sync),
              mock.patch.object(staff, "require_duty_holder", return_value=self.fixture.parent),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch("scripts.message.send._prompt_pane") as prompt):
            first = send.send(options)
            self.assertTrue(claim_sync_failed)
            prompt.assert_not_called()
            retry = send.send(options)
        self.assertEqual((first.outcome, retry.outcome), ("kept", "sent"))
        self.assertIn("The key folder sync failed.", first.detail)
        prompt.assert_called_once()

    def test_codex_pane_keeps_confirmation_when_the_key_file_disappears_after_input(self) -> None:
        row, observed = self.codex_agent()
        started = send.now()
        for key, repeat_args, delay, retry_outcome, copies in (
                ("no-window", [], timedelta(days=1), "sent", 2),
                ("repeat-window", ["--repeat-minutes", "5"], timedelta(minutes=1), "skipped", 1)):
            with self.subTest(key=key):
                options = send.parse(["--here", "--to", row.name, "--from", "fixture", "--urgent", "--text", f"Read report {key}.",
                                      "--key", key, *repeat_args])

                def prompt(_place: HerdrPlace, _text: str, *, target: str, timeout: float) -> None:
                    self.assertEqual((target, timeout), (row.current_session, options.timeout))
                    (self.state / "keys.json").unlink()

                with (mock.patch.object(roster, "roster", return_value=observed),
                      mock.patch("scripts.message.send._prompt_pane", side_effect=prompt) as submit,
                      mock.patch.object(send, "now", return_value=started) as clock):
                    first = send.send(options)
                    clock.return_value = started + delay
                    retry = send.send(options)
                self.assertEqual((first.outcome, retry.outcome), ("sent", retry_outcome))
                self.assertEqual(submit.call_count, copies)

    def test_codex_pane_once_per_key_keeps_confirmation_when_the_key_file_disappears(self) -> None:
        row, observed = self.codex_agent()
        options = send.parse(["--here", "--to", row.name, "--from", "fixture", "--text", "URGENT: Read the report.",
                              "--key", "report", "--once-per-key"])

        def prompt(_place: HerdrPlace, _text: str, *, target: str, timeout: float) -> None:
            self.assertEqual((target, timeout), (row.current_session, options.timeout))
            (self.state / "keys.json").unlink()

        with (mock.patch.object(roster, "roster", return_value=observed),
              mock.patch("scripts.message.send._prompt_pane", side_effect=prompt) as submit):
            first = send.send(options)
            retry = send.send(options)
        self.assertEqual(first.outcome, "sent")
        self.assertEqual(retry, send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertEqual(send.pending_deliveries(send.read_key_states()["report"]), {})
        submit.assert_called_once()

    def test_keyed_codex_pane_confirms_one_copy_on_the_first_send(self) -> None:
        row, observed = self.codex_agent()
        options = send.parse(["--here", "--to", row.name, "--from", "fixture", "--urgent", "--text", "Read the report.",
                              "--key", "report", "--repeat-minutes", "1"])
        with mock.patch.object(roster, "roster", return_value=observed):
            first = send.send(options)
            retry = send.send(options)
        self.assertEqual((first.outcome, retry.outcome), ("sent", "skipped"))
        prompt, = [command for command in self.fixture.world.commands if command[:2] == ("agent", "prompt")]
        self.assertIn("Read the report.", prompt[3])

    def test_review_send_checks_a_codex_pane_hold_without_renewing_it(self) -> None:
        _ = write_config_fixture(self.fixture.root / "conf/send_repeat_guard.conf",
                                 "repeat_count=3\nwindow_seconds=1800\n")
        row, observed = self.codex_agent()
        arguments = ["--to", row.name, "--from", "images", "--text", "Keep the border.", "--urgent"]
        plain = local_options(arguments)
        keyed = local_options([*arguments, "--key", "review:pane-picture", "--recipient-key", "fixture-owner",
                               "--repeat-minutes", "52560000", "--review-delivery"])
        start = send.now()
        with (mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(send, "now", return_value=start) as clock,
              mock.patch.object(repeat_guard, "check", wraps=repeat_guard.check) as guard):
            for _ in range(2):
                self.assertEqual(send.send(plain).outcome, "sent")
            self.assertIsInstance(send.send(keyed), send.RepeatGuardHeld)
            clock.return_value = start + timedelta(minutes=29)
            self.assertIsInstance(send.send(keyed), send.RepeatGuardHeld)
            self.assertEqual(guard.call_count, 3)
            clock.return_value = start + timedelta(minutes=31)
            self.assertEqual(send.send(keyed).outcome, "sent")
            self.assertEqual(send.send(keyed).outcome, "skipped")
        prompts = [command for command in self.fixture.world.commands if command[:2] == ("agent", "prompt")]
        self.assertEqual(len(prompts), 3)

    def test_codex_pane_sends_the_same_text_with_a_different_key(self) -> None:
        row, observed = self.codex_agent()
        options = send.parse(["--here", "--to", row.name, "--from", "fixture", "--urgent", "--text", "Read the report.",
                              "--key", "report", "--recipient-key", "reader", "--review-delivery"])
        pane_run = self.fixture.world.run
        copies: list[str] = []

        def run(*arguments: str, deadline: float = math.inf) -> str:
            result = pane_run(*arguments, deadline=deadline)
            if arguments[:2] == ("agent", "prompt"):
                copies.append(arguments[3])
                if len(copies) == 1:
                    raise OSError("The pane lost confirmation.")
            return result

        with (mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(self.fixture.world, "run", side_effect=run)):
            first = send.send(options)
            retry = send.send(options)
            other = send.send(options._replace(key="next-report"))
        self.assertEqual(len(copies), 2)
        self.assertEqual([first.outcome, retry.outcome, other.outcome], ["pending", "pending", "sent"])
        for copy in copies:
            self.assertIn("Read the report.", copy)

    def live_codex_worker(self) -> tuple[staff.StaffRow, str, roster.Roster]:
        worker = self.fixture.worker("codex-impl", family="codex")
        pane = "w1:p2"
        self.fixture.world.add(worker, pane, family="codex")
        entry = roster.RosterEntry(
            "natedev", "codex", "worker", worker.name, f"working; pane {pane}",
            roster.Messageable(f"worker:{self.fixture.parent.name}/{worker.name}"), "/fixture",
            roster.NoShowrunner(), roster.NoDirector(), roster.WorkerAssignment("impl", "/fixture/run"),
            thread=roster.CodexThread(str(worker.current_session)),
        )
        return worker, pane, roster.Roster([entry], [])

    def test_skip_closed_delivers_to_a_live_codex_worker_pane(self) -> None:
        worker, pane, observed = self.live_codex_worker()
        with mock.patch.object(roster, "roster", return_value=observed):
            result = send.send(send.parse(["--here", "--skip-closed", "--to", f"codex:{worker.current_session}",
                "--from", "fixture", "--forwarded-shown-sender", "fixture", "--text", "Start the build."]))
        self.assertEqual(result.outcome, "sent", result.detail)
        prompt, = [command for command in self.fixture.world.commands if command[:2] == ("agent", "prompt")]
        self.assertEqual(prompt[2], pane)
        self.assertIn("Start the build.", prompt[3])

    def test_worker_announcement_uses_the_live_roster_when_staff_is_unreadable(self) -> None:
        from scripts.herdr import herdr

        worker, pane, observed = self.live_codex_worker()
        address = f"worker:{self.fixture.parent.name}/{worker.name}"
        unreadable = staff.StaffUnreadable("unreadable staff")
        with (mock.patch.object(staff, "snapshot", side_effect=unreadable),
              mock.patch.object(staff, "local_snapshot", side_effect=unreadable),
              mock.patch.object(roster, "roster", return_value=observed) as read_roster,
              mock.patch.object(herdr, "Herdr", return_value=self.fixture.world), redirect_stderr(io.StringIO())):
            result = self.deliver(address, "Read the report.", "--announcement")
            self.assertEqual(result.outcome, "sent", result.detail)
            for entry in (replace(observed.entries[0], status=f"stopped; pane {pane}"),
                          replace(observed.entries[0], thread=roster.NoCodexThread())):
                read_roster.return_value = roster.Roster([entry], [])
                result = self.deliver(address, "Do not submit this report.", "--announcement")
                self.assertEqual(result.outcome, "kept", result.detail)
        prompt, = [command for command in self.fixture.world.commands if command[:2] == ("agent", "prompt")]
        self.assertEqual(prompt[2], pane)
        self.assertIn("Read the report.", prompt[3])

    def test_announcement_reaches_an_open_worker_with_unknown_agent_status(self) -> None:
        worker, pane, observed = self.live_codex_worker()
        self.fixture.world.locations[pane]["agent_status"] = "unknown"
        unknown = replace(observed.entries[0], status=f"unknown; pane {pane}")
        address = f"worker:{self.fixture.parent.name}/{worker.name}"
        for staff_unreadable in (False, True):
            with self.subTest(staff_unreadable=staff_unreadable), ExitStack() as fixture:
                _ = fixture.enter_context(mock.patch.object(roster, "roster", return_value=roster.Roster([unknown], [])))
                if staff_unreadable:
                    for reader in ("snapshot", "local_snapshot"):
                        _ = fixture.enter_context(mock.patch.object(staff, reader, side_effect=staff.StaffUnreadable("unreadable staff")))
                    _ = fixture.enter_context(redirect_stderr(io.StringIO()))
                result = self.deliver(address, "Read the report.", "--announcement")
                self.assertEqual(result.outcome, "sent", result.detail)
        prompts = [command for command in self.fixture.world.commands if command[:2] == ("agent", "prompt")]
        self.assertEqual([command[2] for command in prompts], [pane, pane])

    def test_skip_closed_at_pane_recheck_keeps_default_holder_forward(self) -> None:
        from scripts.herdr import worker_panes

        worker, pane, observed = self.live_codex_worker()
        address = f"codex:{worker.current_session}"
        holder = f"staff:{self.fixture.parent.id}"
        args = ["--here", "--to", address, "--from", "fixture", "--forwarded-shown-sender", "fixture"]
        for state, reason in (
            (worker_panes.ClosedWorker(worker), "worker pane is closed"),
            (worker_panes.StoppedWorker(worker, pane, "terminal-" + pane), "worker is stopped"),
        ):
            text = f"Release message for {type(state).__name__}."
            output = io.StringIO()
            with (self.subTest(state=type(state).__name__),
                  mock.patch.object(roster, "roster", return_value=observed),
                  mock.patch.object(worker_panes, "observe", return_value=[state]) as recheck,
                  mock.patch.object(failed_lookup, "report") as report):
                with redirect_stdout(output):
                    self.assertEqual(send.main([*args, "--skip-closed", "--text", text]), SEND_CLOSED_EXIT)
                self.assertEqual(output.getvalue(), f"CLOSED: {address} has a closed or stopped worker pane\n")
                recheck.assert_called_once()
                self.assertNotIn(text, send.pending(holder))
                report.assert_not_called()

                with redirect_stdout(io.StringIO()):
                    self.assertEqual(send.main([*args, "--text", text]), 1)
                retained = send.pending(holder)
                self.assertIn(f"Worker {worker.name}: {reason}", retained)
                self.assertIn(text, retained)
                report.assert_not_called()
        self.assertFalse(any(command[:2] == ("agent", "prompt") for command in self.fixture.world.commands))

    def test_roster_problem_is_silent_while_a_usable_worker_still_succeeds(self) -> None:
        with (mock.patch.object(roster, "roster", return_value=roster.Roster([], ["one run was unreadable"])),
              redirect_stderr(io.StringIO()) as errors):
            result = self.deliver(f"worker:{self.fixture.parent.name}/{self.row.name}", "Read the private report.")
        self.assertEqual(result.outcome, "sent", result.detail)
        self.assertEqual(errors.getvalue(), "")
        prompts = [command for command in self.fixture.world.commands if command[:2] == ("agent", "prompt")]
        self.assertEqual([command[2] for command in prompts], ["w1:p1"])
        self.assertIn("Read the private report.", prompts[0][3])

    def test_skipped_send_starts_no_worker_turn(self) -> None:
        worker = self.row
        _ = self.fixture.session_record(str(worker.current_session), worker.name)
        registry = session_records.read_registry()
        args = ["--here", "--to", f"worker:{self.fixture.parent.name}/{worker.name}", "--from", "fixture"]
        repeated = send.parse([*args, "--key", "repeat", "--repeat-minutes", "60", "--text", "Skip this report."])
        with mock.patch.object(sessions, "read_registry", return_value=registry):
            first = send.send(repeated._replace(text="Initial report."))
            self.assertEqual(first.outcome, "sent", first.detail)
            world = self.fixture.world
            for status in ("blocked", "idle"):
                with self.subTest(status=status):
                    world.commands.clear()
                    world.locations["w1:p1"]["agent_status"] = status
                    self.assertEqual(send.send(repeated).outcome, "skipped")
                    self.assertEqual(send.pending(f"staff:{self.fixture.parent.id}"), "")
                    self.assertFalse(any(command[:2] == ("agent", "prompt") for command in world.commands))

    def test_director_fallback_uses_one_handoff_key_on_retry(self) -> None:
        with mock.patch.object(review_hold, "start_kept_delivery"):
            results = [send.deliver_worker_text(self.row, staff.snapshot(), "Run complete.", sender="detached-runs",
                                                timeout=5, reason="offline", handoff_key="kept:result")
                       for _ in range(2)]
        self.assertEqual([result.outcome for result in results], ["queued", "skipped"])
        entry, = send.read_queue(send.queue_path(send.staff_queue_key(self.fixture.parent.id)))
        self.assertEqual(entry["key"], "kept-handoff:kept:result")

    def test_program_result_reaches_the_director_when_the_worker_has_no_holder(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": ""})))
        worker, _, observed = self.live_codex_worker()
        options = send.parse(["--here", "--to", worker.id, "--from", "detached-runs",
                              "--text", "Run complete.", "--key", "detached-run:lost", "--once-per-key"])
        with (mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(send, "resolve_recipient", return_value=send.PaneWorkerRecipient(worker)),
              mock.patch.object(staff.StaffSnapshot, "parent_of", return_value=None),
              mock.patch.object(review_hold, "start_kept_delivery")):
            result = send.send(options)
            self.assertEqual(result.outcome, "kept", result.detail)
            self.assertEqual(send.send(options).outcome, "skipped")
        entry, = send.read_queue(send.queue_path(send.staff_queue_key(self.fixture.parent.id)))
        for part in (worker.id, "detached-runs", "worker holder is unavailable", "Run complete."):
            self.assertIn(part, entry["text"])
        self.assertEqual(json.loads((self.state / "log.jsonl").read_text().splitlines()[0])["outcome"], "kept")

    def test_program_failure_without_a_director_reaches_the_duty_holder(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": ""})))
        options = send.parse(["--here", "--to", "session:gone", "--from", "folder-audit", "--text", "Check the folder."])
        with (mock.patch.object(send, "_staff_delivery_owner", return_value=send.NoStaffRecipient()),
              mock.patch.object(staff, "require_duty_holder", return_value=self.fixture.parent) as duty,
              mock.patch.object(review_hold, "start_kept_delivery")):
            result = send.send(options._replace(owner_generation=1))
        self.assertEqual(result.outcome, "kept", result.detail)
        duty.assert_called_once_with(mock.ANY, staff.Duty.MESSAGE_OWNER_NOTICES)
        self.assertIn("Check the folder.", send.pending(send.staff_queue_key(self.fixture.parent.id)))

    def test_unknown_target_refuses_agent_and_human_sends_without_a_queue(self) -> None:
        with (mock.patch.object(review_hold, "request_kept_delivery") as wake,
              mock.patch.object(send, "enqueue") as enqueue, redirect_stderr(io.StringIO())):
            for flags in ([], ["--human"]):
                with self.subTest(flags=flags), redirect_stdout(io.StringIO()) as output:
                    code = send.main(["--here", *flags, "--to", "missing-agent", "--from", "author", "--text", "Report."])
                    self.assertEqual(code, 2)
                    self.assertTrue(output.getvalue().startswith("REFUSED:"), output.getvalue())
                    self.assertIn("missing-agent", output.getvalue())
            enqueue.assert_not_called()
            wake.assert_not_called()

    def test_unkeyed_failure_gets_a_new_notice_after_the_repeat_window(self) -> None:
        reader = self.fixture.parent
        _ = write_config_fixture(self.fixture.root / "conf/send_repeat_guard.conf", "window_seconds=60\n")
        options = send.parse(["--here", "--to", "session:gone", "--from", "tool", "--text", "Report."])
        start = datetime(2026, 12, 18, 12, 0, 55, tzinfo=timezone.utc)
        queue = send.queue_path(send.staff_queue_key(reader.id))
        with (mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(review_hold, "start_kept_delivery"), mock.patch.object(send, "now") as clock):
            for seconds, count in ((0, 1), (59, 1), (60, 2)):
                clock.return_value = start + timedelta(seconds=seconds)
                result = send.send(options._replace(owner_generation=1))
                self.assertEqual(result.outcome, "kept", result.detail)
                self.assertEqual(len(send.read_queue(queue)), count)

        windows = send.read_key_states()["failure-windows"]["last"]
        self.assertEqual(list(windows.values()), [(start + timedelta(seconds=60)).isoformat()])

    def test_unreadable_keys_do_not_lose_the_notice_or_overwrite_the_key_file(self) -> None:
        reader, _, observed = self.live_codex_worker()
        options = send.parse(["--here", "--to", "session:gone", "--from", "tool", "--text", "Report."])
        path = self.state / "keys.json"
        write_text_atomic(path, "unreadable")
        with (mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(review_hold, "start_kept_delivery") as start, redirect_stderr(io.StringIO())):
            result = send.send(options._replace(owner_generation=1))
        self.assertEqual(result.outcome, "kept", result.detail)
        start.assert_called_once_with(reader.id)
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertIn("Report.", notice["text"])
        with mock.patch.object(roster, "roster", return_value=observed):
            self.assertEqual(send.deliver_kept(reader.id), 0)
        prompts = [command for command in self.fixture.world.commands if command[:2] == ("agent", "prompt")]
        prompt, = prompts
        self.assertIn("Report.", prompt[3])
        self.assertFalse(send.read_queue(send.queue_path(send.staff_queue_key(reader.id))))
        self.assertEqual(path.read_text(), "unreadable")

    def test_recovery_and_ordinary_notices_alternate_without_losing_receipts(self) -> None:
        reader = self.row
        path = self.state / "keys.json"
        queue = send.queue_path(send.staff_queue_key(reader.id))
        with (mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(review_hold, "start_kept_delivery"), redirect_stderr(io.StringIO()),
              mock.patch.object(send, "send_kept", side_effect=[
                  send.Result("refused", "Offline."), send.Result("sent", "Accepted."),
                  send.Result("sent", "Accepted.")]) as attempt):
            write_text_atomic(path, "unreadable")
            _ = send.keep_for_reader("gone", "tool", "First.", "Absent.", "event:window", staff.snapshot(),
                                     context=send.OrdinaryMessage.ORDINARY)
            write_text_atomic(path, "{}")
            _ = send.keep_for_reader("gone", "tool", "Second.", "Absent.", "ordinary", staff.snapshot(),
                                     context=send.OrdinaryMessage.ORDINARY)
            self.assertEqual(send.deliver_kept(reader.id), send.EXIT["failed"])
            first, second = send.read_queue(queue)
            self.assertIn(":window:recovery:", first["key"] or "")
            self.assertIn("kept_receipt", first)
            self.assertNotIn("kept_receipt", second)
            self.assertEqual(send.deliver_kept(reader.id), 0)
            remaining, = send.read_queue(queue)
            self.assertEqual(remaining.get("kept_receipt"), first.get("kept_receipt"))
            self.assertEqual(send.deliver_kept(reader.id), 0)
        self.assertEqual([cast(send.QueuedMessage, call.args[0])["text"].splitlines()[-1]
                          for call in attempt.call_args_list],
                         ["First.", "Second.", "First."])
        self.assertFalse(send.read_queue(queue))

    def test_mixed_mailbox_uses_only_the_readable_receipt_store(self) -> None:
        reader = self.row
        main = self.state / "keys.json"
        recovery = self.state / "notice-recovery/keys.json"
        with (mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(review_hold, "start_kept_delivery"), redirect_stderr(io.StringIO())):
            write_text_atomic(main, "unreadable")
            _ = send.keep_for_reader("gone", "tool", "First.", "Absent.", "event:window", staff.snapshot(),
                                     context=send.OrdinaryMessage.ORDINARY)
            write_text_atomic(main, "{}")
            _ = send.keep_for_reader("gone", "tool", "Second.", "Absent.", "ordinary", staff.snapshot(),
                                     context=send.OrdinaryMessage.ORDINARY)
        recovery.parent.mkdir(exist_ok=True)
        write_text_atomic(recovery, "unreadable")
        with ExitStack() as delivery:
            _, ordinary, _ = send.claim_kept(reader, delivery=delivery)
            self.assertIn("Second.", ordinary[0]["text"])
        self.assertEqual(recovery.read_text(), "unreadable")
        write_text_atomic(recovery, "{}")
        with ExitStack() as delivery:
            _, first, _ = send.claim_kept(reader, delivery=delivery)
            self.assertIn("First.", first[0]["text"])
        write_text_atomic(main, "unreadable")
        with ExitStack() as delivery:
            _, retry, _ = send.claim_kept(reader, delivery=delivery)
            self.assertEqual(retry, first)
        self.assertEqual(main.read_text(), "unreadable")

    def test_settlement_removes_the_unique_notice_key_and_preserves_the_window(self) -> None:
        reader, _, observed = self.live_codex_worker()
        queue = send.queue_path(send.staff_queue_key(reader.id))
        with (mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(roster, "roster", return_value=observed)):
            _ = send.keep_for_reader("gone", "tool", "Report.", "Absent.", "event:window", staff.snapshot(),
                                     context=send.OrdinaryMessage.ORDINARY)
            entry, = send.read_queue(queue)
            key = entry["key"]
            assert key is not None
            self.assertEqual(send.deliver_kept(reader.id), 0)
            self.assertFalse(send.read_queue(queue))
            self.assertNotIn(key, send.read_key_states())
            _ = send.keep_for_reader("gone", "tool", "Report.", "Absent.", "event:window", staff.snapshot(),
                                     context=send.OrdinaryMessage.ORDINARY)
            self.assertFalse(send.read_queue(queue))

    def test_peer_leaves_both_lookup_notices_to_the_origin(self) -> None:
        with (mock.patch.object(failed_lookup, "report") as report, redirect_stderr(io.StringIO()),
              mock.patch.object(review_hold, "start_kept_delivery") as start):
            for target in ("missing-agent", "codex:missing"):
                options = send.parse(["--here", "--to", target, "--from", "job", "--text", "Report."])
                with self.subTest(target=target):
                    try:
                        result = send.send(options._replace(no_accounting=True))
                    except send.RecipientNameMissing as error:
                        self.assertIn(target.removeprefix("codex:"), error.reason)
                    else:
                        self.assertEqual(result.outcome, "failed", result.detail)
            report.assert_not_called()
            start.assert_not_called()

    def test_removed_worker_at_the_deadline_reaches_the_owner(self) -> None:
        worker = self.row
        address = send.staff_queue_key(worker.id)
        send.enqueue(send.Message(address, "detached-runs", "", "Run complete.", None), send.WORKER_UNCONFIRMED,
                     send.now(), recipient=send.StableRecipient(address), kept_after_busy=True, attempted=True)
        entry, = send.read_queue(send.queue_path(address))
        membership = staff.StaffSnapshot(tuple(row for row in staff.snapshot().rows if row.id != worker.id))
        deadline = datetime.fromtimestamp(entry.get("kept_notice_at", 0), timezone.utc)
        with (mock.patch.object(send, "now", return_value=deadline),
              mock.patch.object(staff, "authority_snapshot", return_value=membership),
              mock.patch.object(staff, "require_duty_holder", return_value=self.fixture.parent) as duty,
              mock.patch.object(review_hold, "start_kept_delivery"), redirect_stderr(io.StringIO())):
            self.assertEqual(send.deliver_kept(worker.id), 0)
        duty.assert_called_once_with(membership, staff.Duty.MESSAGE_OWNER_NOTICES)
        self.assertFalse(send.read_queue(send.queue_path(address)))
        self.assertIn("Run complete.", send.pending(send.staff_queue_key(self.fixture.parent.id)))

    def test_late_and_missing_notices_without_a_reader_share_one_owner_copy(self) -> None:
        membership = staff.snapshot()
        address = "session:gone"
        message = send.Message(address, "detached-runs", "", "Run complete.", None, stamp=send.sender_stamp())
        send.enqueue(message, "busy", send.now(), recipient=send.StableRecipient(address), kept_after_busy=True)
        entry, = send.read_queue(send.queue_for(address))
        self.assertNotIn("sender_staff_id", entry)
        self.assertEqual(send.queued_reader(entry, membership), "")
        # Old queue rows can contain the identity of the agent that started the program.
        entry["sender_staff_id"] = self.row.id
        entry["sender_native_id"] = f"codex:{self.row.current_session}"
        entry["kept_notice_at"] = 1
        with (mock.patch.object(staff, "require_duty_holder", return_value=self.fixture.parent),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "send_delay_notice") as delay):
            self.assertIsNone(send.report_late_kept(self.row, [entry]))
            send.queue_delivery_notice(entry, membership, "no longer exists")
        delay.assert_not_called()
        copy, = send.read_queue(send.queue_path(send.staff_queue_key(self.fixture.parent.id)))
        self.assertIn("Run complete.", copy["text"])

    def test_failed_director_handoff_stops_at_the_worker_deadline(self) -> None:
        worker = self.row
        address = send.staff_queue_key(worker.id)
        send.enqueue(send.Message(address, "detached-runs", "", "Run complete.", None), send.WORKER_UNCONFIRMED,
                     send.now(), recipient=send.StableRecipient(address), kept_after_busy=True, attempted=True)
        entry, = send.read_queue(send.queue_path(address))
        deadline = datetime.fromtimestamp(entry.get("kept_notice_at", 0), timezone.utc)
        with (mock.patch.object(send, "now", return_value=deadline),
              mock.patch.object(send, "hand_off_kept", return_value=send.DirectorHandoff.RETRY) as handoff,
              mock.patch.object(staff, "require_duty_holder", return_value=self.fixture.parent),
              mock.patch.object(review_hold, "start_kept_delivery"), redirect_stderr(io.StringIO())):
            self.assertEqual(send.deliver_kept(worker.id), 0)
            self.assertEqual(send.deliver_kept(worker.id), 0)
        handoff.assert_called_once()
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(self.fixture.parent.id)))
        self.assertIn("Run complete.", notice["text"])
        self.assertIn("director did not accept", notice["text"])

        with (self.subTest(case="the director queue is unavailable at the deadline"),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "send_kept", return_value=send.Result("retry", "offline")),
              mock.patch.object(send, "hand_off_kept", side_effect=OSError("busy")) as retry,
              redirect_stderr(io.StringIO())):
            send.enqueue(send.Message(address, "job", "", "Next result.", None), send.WORKER_UNCONFIRMED,
                         send.now(), recipient=send.StableRecipient(address), kept_after_busy=True, attempted=True)
            pending, = send.read_queue(send.queue_path(address))
            due = datetime.fromtimestamp(pending.get("kept_notice_at", 0), timezone.utc)
            retries: dict[staff.StaffId, float] = {}
            with mock.patch.object(send, "now", return_value=due - timedelta(seconds=1)) as clock:
                send.release_kept(worker.id, retries)
                self.assertEqual(retries[worker.id], due.timestamp())
                clock.return_value = due
                send.release_kept(worker.id, retries)
                retry.assert_called_once()
                next_try = retries[worker.id]
                self.assertGreater(next_try, due.timestamp() + 1)
                clock.return_value += timedelta(seconds=1)
                send.release_kept(worker.id, retries)
                retry.assert_called_once()
                self.assertEqual(retries[worker.id], next_try)
                clock.return_value = datetime.fromtimestamp(next_try, timezone.utc)
                send.release_kept(worker.id, retries)
                self.assertEqual(retry.call_count, 2)

    def test_program_lookup_failure_saves_the_body_for_a_reader(self) -> None:
        options = send.parse(["--here", "--to", "report", "--from", "job", "--text", "Read this."])
        with (mock.patch.dict(os.environ, {"CODEX_THREAD_ID": ""}),
              mock.patch.object(send, "resolve_staff_recipient", return_value=send.RecipientLookupFailed("lookup unavailable", temporary=True)),
              mock.patch.object(staff, "require_duty_holder", return_value=self.fixture.parent),
              mock.patch.object(review_hold, "start_kept_delivery"), redirect_stderr(io.StringIO())):
            self.assertEqual(send.send(options).outcome, "kept")
        self.assertIn("Read this.", send.pending(send.staff_queue_key(self.fixture.parent.id)))

    def test_changed_program_body_with_the_same_regular_key_gets_another_notice(self) -> None:
        options = send.parse(["--here", "--to", "session:gone", "--from", "job",
                              "--key", "status", "--repeat-minutes", "5", "--text", "First report."])
        with (mock.patch.dict(os.environ, {"CODEX_THREAD_ID": ""}),
              mock.patch.object(send, "_attempt_send", return_value=send.Result("failed", "offline")),
              mock.patch.object(staff, "require_duty_holder", return_value=self.fixture.parent),
              mock.patch.object(review_hold, "start_kept_delivery")):
            for text in ("First report.", "Second report.", "Second report."):
                self.assertEqual(send.send(options._replace(text=text)).outcome, "kept")
        notices = send.read_queue(send.queue_path(send.staff_queue_key(self.fixture.parent.id)))
        self.assertEqual([notice["text"].splitlines()[-1] for notice in notices], ["First report.", "Second report."])

    def test_program_routing_exit_keeps_one_notice_for_the_same_regular_key(self) -> None:
        options = send.parse(["--here", "--to", "session:gone", "--from", "job",
                              "--key", "status", "--repeat-minutes", "5", "--text", "Read this."])
        with (mock.patch.dict(os.environ, {"CODEX_THREAD_ID": ""}),
              mock.patch.object(send, "resolve_recipient", side_effect=SystemExit(2)),
              mock.patch.object(staff, "require_duty_holder", return_value=self.fixture.parent),
              mock.patch.object(review_hold, "start_kept_delivery")):
            for _ in range(2):
                self.assertEqual(send.send(options).outcome, "kept")
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(self.fixture.parent.id)))
        self.assertIn("Read this.", notice["text"])

    def test_unknown_tool_inherits_the_agent_stamp_and_keeps_one_notice_per_body(self) -> None:
        reader = self.fixture.parent
        options = send.parse(["--here", "--to", "session:gone", "--from", "unregistered", "--text", "Report."])
        with (mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(review_hold, "start_kept_delivery")):
            for body in ("First.", "First.", "Second."):
                result = send.send(options._replace(text=body, owner_generation=1))
                self.assertEqual(result.outcome, "kept", result.detail)
        notices = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertEqual([item["text"].splitlines()[-1] for item in notices], ["First.", "Second."])
        logs = [cast(send.LogEntry, json.loads(line)) for line in (self.state / "log.jsonl").read_text().splitlines()]
        self.assertEqual([row.get("sender_native_id") for row in logs], [f"codex:{reader.current_session}"] * 3)

    def test_duty_holder_failure_goes_to_another_reader(self) -> None:
        reader = self.fixture.parent
        with (mock.patch.object(staff, "require_duty_holder", side_effect=[self.row, reader]),
              mock.patch.object(review_hold, "start_kept_delivery")):
            _ = send.keep_for_reader(send.staff_queue_key(self.row.id), "job", "Body.", "Absent.", "key", staff.snapshot(),
                                     context=send.OrdinaryMessage.ORDINARY)
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertIn("Body.", notice["text"])

    def test_program_missing_name_leaves_the_once_key_available(self) -> None:
        options = send.parse(["--here", "--to", "missing-reader", "--from", "send.py",
                              "--text", "Read this.", "--key", "missing-name", "--once-per-key"])
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": ""}), redirect_stderr(io.StringIO()):
            self.assertEqual(send.send(options).outcome, "refused")
        self.assertFalse(send.once_accepted("missing-name"))

    def test_missing_duty_holder_archives_the_body(self) -> None:
        _ = self.enterContext(mock.patch.object(review_hold, "start_kept_delivery"))
        errors = io.StringIO()
        with (mock.patch.object(staff, "require_duty_holder", side_effect=staff.StaffRefused("No holder.")),
              redirect_stderr(errors)):
            result = send.keep_for_reader("gone", "job", "Read this.", "Absent.", "receipt", staff.snapshot(),
                                          context=send.OrdinaryMessage.ORDINARY)
        self.assertEqual(result.outcome, "kept")
        pending, = send.read_queue(send.queue_path(send.staff_queue_key(send.PENDING_READER)))
        self.assertTrue(send.active_kept(pending))
        archive, = (self.state / "undelivered-messages").glob("*.jsonl")
        self.assertIn(str(archive), errors.getvalue())
        self.assertIn(str(archive), result.detail)
        entry, = send.read_queue(archive)
        self.assertEqual(entry["text"], "Read this.")
        with mock.patch.object(staff, "require_duty_holder", return_value=self.fixture.parent):
            self.assertEqual(send.deliver_kept(send.PENDING_READER), 0)
        self.assertFalse(send.read_queue(send.queue_path(send.staff_queue_key(send.PENDING_READER))))
        self.assertIn("Read this.", send.pending(send.staff_queue_key(self.fixture.parent.id)))

    def test_unreadable_staff_archives_the_once_only_program_body(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": ""})))
        options = send.parse(["--here", "--to", self.row.id, "--from", "detached-runs",
                              "--text", "Run complete.", "--key", "detached-run:missing", "--once-per-key"])
        _ = self.enterContext(mock.patch.object(review_hold, "start_kept_delivery"))
        errors = io.StringIO()
        with (mock.patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("Unreadable staff.")),
              redirect_stderr(errors)):
            result = send.send(options)
        self.assertEqual(result.outcome, "kept")
        pending, = send.read_queue(send.queue_path(send.staff_queue_key(send.PENDING_READER)))
        self.assertTrue(send.active_kept(pending))
        archive, = (self.state / "undelivered-messages").glob("*.jsonl")
        self.assertIn(str(archive), errors.getvalue())
        self.assertIn(str(archive), result.detail)
        entry, = send.read_queue(archive)
        self.assertEqual((entry["from"], entry["to"], entry["text"]), ("detached-runs", self.row.id, "Run complete."))

    def test_absence_notice_reaches_the_owner_when_the_director_exhausts_the_limit(self) -> None:
        director = self.row
        reader = self.fixture.parent
        address = "session:gone"
        message = send.Message(address, "job", "", "Read this.", None)
        send.enqueue(message, "busy", send.now(), recipient=send.StableRecipient(address), kept_after_busy=True)
        entry, = send.read_queue(send.queue_for(address))
        entry["director_id"] = director.id
        with (mock.patch.object(staff, "require_duty_holder", return_value=reader) as duty,
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "send_kept", return_value=send.Result("failed", "Offline."))):
            send.queue_delivery_notice(entry, staff.snapshot(), "no longer exists")
            mailbox = send.staff_queue_key(director.id)
            notice_row, = send.read_queue(send.queue_path(mailbox))
            _ = send.deliver_kept(director.id)
            self.assertEqual(send.delivery_copies([send.kept_attempt_key(notice_row)], mailbox), 0)
            for _ in range(send.delivery_copy_limit()):
                _ = send.deliver_kept(director.id)
        duty.assert_called_once()
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertEqual(notice["key"], "missing-recipient:owner:" + send.kept_attempt_key(entry))
        self.assertIn("Read this.", notice["text"])

    def test_director_and_delay_notices_keep_the_alternate_reader(self) -> None:
        director, alternate = self.row, self.fixture.parent
        address = send.staff_queue_key(director.id)
        for key in ("missing-recipient:director:original", "group-delay:late"):
            with (self.subTest(key=key), mock.patch.object(review_hold, "start_kept_delivery"),
                  mock.patch.object(staff, "require_duty_holder", side_effect=[director, alternate]),
                  mock.patch.object(send, "send_kept", return_value=send.Result("failed", "Offline."))):
                message = send.Message(address, "send.py", "Delivery", key, key, once_per_key=True)
                send.enqueue(message, "busy", send.now(), recipient=send.StableRecipient(address), kept_after_busy=True)
                for _ in range(send.delivery_copy_limit()):
                    _ = send.deliver_kept(director.id)
                rows = send.read_queue(send.queue_path(send.staff_queue_key(alternate.id)))
                self.assertTrue(any(key in row["text"] for row in rows))

    def test_implicit_agent_keeps_its_staff_notice_address(self) -> None:
        address = "session:gone"
        options = send.parse(["--here", "--to", address, "--text", "Read this."])
        self.assertTrue(send.keeps_failed_send(options))
        message = send.Message(address, send.default_sender(), "", "Read this.", None,
                               stamp=send.sender_stamp(), implicit_sender=True)
        send.enqueue(message, "busy", send.now(), recipient=send.StableRecipient(address), kept_after_busy=True)
        entry, = send.read_queue(send.queue_for(address))
        self.assertEqual(entry.get("sender_staff_id"), self.fixture.parent.id)
        reader = send.staff_queue_key(self.fixture.parent.id)
        self.assertEqual(send.queued_reader(entry, staff.StaffSnapshot((self.fixture.parent,))), reader)
        incomplete = staff.StaffSnapshot((), completeness=staff.StaffCompleteness.INCOMPLETE)
        self.assertEqual(send.queued_reader(entry, incomplete), reader)
        self.assertEqual(send.queued_reader(entry, staff.StaffSnapshot(())), "")

    def test_pending_notice_for_both_readers_allows_a_later_broadcast_report(self) -> None:
        reader = self.row
        alternate = self.fixture.parent
        targets = f"staff:{reader.id}, staff:{alternate.id}"
        receipt = "broadcast:" + "a" * 32 + ":" + "b" * 64
        report = json.dumps(["BROADCAST_NOTICE=" + "b" * 64 + " session:there"])
        with (mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(staff, "require_duty_holder", side_effect=[reader, alternate, reader]),
              mock.patch.object(roster.remote, "other_machine", return_value="mac"),
              mock.patch.object(peer_reach, "run", return_value=(0, report, "")) as peer):
            _ = send.archive_failed_message(targets, "job", "Earlier.", "Offline.", "earlier",
                                            context=send.OrdinaryMessage.ORDINARY)
            send.defer_broadcast_notice("session:here", "job", "Later.", receipt)
            self.assertEqual(send.deliver_kept(send.PENDING_READER), send.EXIT["failed"])
            peer.assert_not_called()
            self.assertEqual(send.deliver_kept(send.PENDING_READER), 0)
            peer.assert_called_once()
        earlier, = send.read_queue(send.queue_path(send.staff_queue_key(send.PENDING_READER)))
        self.assertTrue(send.active_kept(earlier))
        self.assertEqual(earlier["text"], "Earlier.")
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertIn("Later.", notice["text"])

    def test_lost_broadcast_report_retries_only_the_read_and_combines_both_machines(self) -> None:
        reader = self.row
        receipt = "broadcast:" + "a" * 32 + ":" + "b" * 64
        report = json.dumps(["BROADCAST_NOTICE=" + "b" * 64 + " session:there"])
        with (mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(roster.remote, "other_machine", return_value="mac"),
              mock.patch.object(peer_reach, "run", side_effect=[(255, "", "Offline"), (0, report, "")]) as peer):
            send.defer_broadcast_notice("session:here", "job", "Report.", receipt)
            self.assertEqual(send.deliver_kept(send.PENDING_READER), send.EXIT["failed"])
            pending = send.queue_path(send.staff_queue_key(send.PENDING_READER))
            self.assertTrue(send.active_kept(send.read_queue(pending)[0]))
            self.assertEqual(send.deliver_kept(send.PENDING_READER), 0)
            self.assertFalse(send.read_queue(pending))
        for call in peer.call_args_list:
            self.assertIn("--read-notices " + "a" * 32, cast(list[str], call.args[1])[0])
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertIn("session:here, mac session:there", notice["text"])
        self.assertIn("Report.", notice["text"])

    def test_refused_owner_does_not_escalate_to_a_failed_broadcast_recipient(self) -> None:
        reader = self.row
        alternate = self.fixture.parent

        def require(_membership: staff.StaffSnapshot, duty: staff.Duty) -> staff.StaffRow:
            return {staff.Duty.MESSAGE_OWNER_NOTICES: reader, staff.Duty.UNROUTED_ALERTS: alternate}[duty]

        with (mock.patch.object(staff, "require_duty_holder", side_effect=require),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "send_kept", return_value=send.Result("refused", "Offline."))):
            targets = f"session:other, mac session:{alternate.current_session}"
            _ = send.keep_for_reader(targets, "job", "Report.", "Offline.", "broadcast:one:report", staff.snapshot(),
                                     context=send.OrdinaryMessage.ORDINARY)
            for _ in range(send.delivery_copy_limit() + 1):
                _ = send.deliver_kept(reader.id)
        self.assertFalse(send.read_queue(send.queue_path(send.staff_queue_key(alternate.id))))
        remaining, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertFalse(send.active_kept(remaining))

    def test_broadcast_skips_the_failed_owner_and_stops_after_alternate_refusals(self) -> None:
        reader = self.row
        alternate = self.fixture.parent
        with (mock.patch.object(staff, "require_duty_holder", side_effect=[reader, alternate]) as duty,
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "send_kept", return_value=send.Result("refused", "Offline.")) as attempt):
            targets = f"session:other, mac session:{reader.current_session}"
            _ = send.keep_for_reader(targets, "job", "Report.", "Offline.", "broadcast:one:report", staff.snapshot(),
                                     context=send.OrdinaryMessage.ORDINARY)
            for _ in range(send.delivery_copy_limit() + 2):
                _ = send.deliver_kept(alternate.id)
            self.assertEqual(duty.call_count, 2)
            self.assertLessEqual(attempt.call_count, send.delivery_copy_limit())
            remaining, = send.read_queue(send.queue_path(send.staff_queue_key(alternate.id)))
            self.assertFalse(send.active_kept(remaining))
            self.assertIn(targets, remaining["text"])

    def test_refused_owner_notice_reaches_one_alternate_reader(self) -> None:
        reader = self.row
        alternate = self.fixture.parent
        with (mock.patch.object(staff, "require_duty_holder", side_effect=[reader, alternate]) as duty,
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "send_kept", return_value=send.Result("refused", "Offline."))):
            _ = send.keep_for_reader("gone", "job", "Read this.", "Absent.", "receipt", staff.snapshot(),
                                     context=send.OrdinaryMessage.ORDINARY)
            for _ in range(send.delivery_copy_limit() + 1):
                _ = send.deliver_kept(reader.id)
            notice, = send.read_queue(send.queue_path(send.staff_queue_key(alternate.id)))
            self.assertIn("Read this.", notice["text"])
            for _ in range(send.delivery_copy_limit() + 1):
                _ = send.deliver_kept(alternate.id)
            self.assertEqual(duty.call_count, 2)
            remaining, = send.read_queue(send.queue_path(send.staff_queue_key(alternate.id)))
            self.assertFalse(send.active_kept(remaining))
            with mock.patch.object(send, "send_kept") as retry:
                self.assertEqual(send.deliver_kept(alternate.id), 0)
                retry.assert_not_called()
            self.assertIn("Read this.", remaining["text"])

    def test_refused_notice_waits_for_a_holder_that_did_not_get_it(self) -> None:
        reader = self.row
        holder = self.fixture.parent
        holders = {staff.Duty.UNROUTED_ALERTS: reader}

        def require(_membership: staff.StaffSnapshot, duty: staff.Duty) -> staff.StaffRow:
            if duty not in holders:
                raise staff.StaffRefused("No holder.")
            return holders[duty]

        queue = send.queue_path(send.staff_queue_key(reader.id))
        with (mock.patch.object(staff, "require_duty_holder", side_effect=require),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "send_kept", return_value=send.Result("refused", "Offline."))):
            _ = send.keep_for_reader("gone", "job", "Read this.", "Absent.", "receipt", staff.snapshot(),
                                     context=send.OrdinaryMessage.ORDINARY)
            for _ in range(send.delivery_copy_limit() + 1):
                self.assertEqual(send.deliver_kept(reader.id), send.EXIT["failed"])
            notice, = send.read_queue(queue)
            self.assertTrue(send.active_kept(notice))
            holders = {staff.Duty.MESSAGE_OWNER_NOTICES: holder}
            _ = send.deliver_kept(reader.id)
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(holder.id)))
        self.assertIn("Read this.", notice["text"])
        self.assertFalse(any(send.active_kept(item) for item in send.read_queue(queue)))

    def test_owner_notice_retries_after_one_uncertain_copy_and_two_refusals(self) -> None:
        reader = self.row
        address = send.staff_queue_key(reader.id)
        refused = send.Result("refused", "Offline.")
        outcomes = [send.UncertainRelayDelivery("failed", "No receipt."), refused, refused, send.Result("sent", "OK")]
        with (mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "send_kept", side_effect=outcomes)):
            _ = send.keep_for_reader("gone", "job", "Read this.", "Absent.", "receipt", staff.snapshot(),
                                     context=send.OrdinaryMessage.ORDINARY)
            for _ in range(3):
                self.assertEqual(send.deliver_kept(reader.id), send.EXIT["failed"])
            notice, = send.read_queue(send.queue_path(address))
            self.assertTrue(send.active_kept(notice))
            self.assertEqual(send.delivery_copies([send.kept_attempt_key(notice)], address), 1)
            self.assertEqual(send.deliver_kept(reader.id), 0)
            self.assertFalse(send.read_queue(send.queue_path(address)))

    def test_unconfirmed_owner_notice_stops_at_the_copy_limit(self) -> None:
        self.check_owner_limit(send.UncertainRelayDelivery("failed", "No receipt."))

    def check_owner_limit(self, result: send.Result) -> None:
        reader = self.row
        address = send.staff_queue_key(reader.id)
        with (mock.patch.object(staff, "require_duty_holder", return_value=reader) as duty,
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "send_kept", return_value=result) as attempt):
            _ = send.keep_for_reader("gone", "job", "Read this.", "Absent.", "receipt", staff.snapshot(),
                                     context=send.OrdinaryMessage.ORDINARY)
            for _ in range(send.delivery_copy_limit() + 1):
                _ = send.deliver_kept(reader.id)
        duty.assert_called_once()
        self.assertEqual(attempt.call_count, send.delivery_copy_limit())
        entry, = send.read_queue(send.queue_path(address))
        self.assertFalse(send.active_kept(entry))

    def test_agent_not_running_keeps_one_result_until_the_worker_is_idle(self) -> None:
        worker, pane, observed = self.live_codex_worker()
        world = self.fixture.world
        original_run = world.run
        key = "detached-run:private-run"
        body = "Detached run: private-run\nResult: PASS"
        options = send.parse(["--here", "--to", worker.id, "--from", "detached-runs",
                              "--text", body, "--key", key, "--once-per-key"])
        owner = send.staff_queue_key(worker.id)
        path = send.queue_path(owner)
        at = send.now()
        retries: dict[staff.StaffId, float] = {}

        def lose_receipt(*arguments: str, deadline: float = math.inf) -> str:
            output = original_run(*arguments, deadline=deadline)
            if arguments[:2] == ("agent", "prompt"):
                raise herdr_types.HerdrFailure("agent_not_running", code="agent_not_running")
            return output

        with (mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(review_hold, "start_kept_delivery") as start,
              mock.patch.object(send, "now", return_value=at) as clock):
            with mock.patch.object(world, "run", side_effect=lose_receipt):
                result = send.send(options)
            self.assertEqual(result.outcome, "kept", result.detail)
            self.assertEqual(json.loads((self.state / "log.jsonl").read_text().splitlines()[-1])["outcome"], "kept")
            self.assertTrue(send.once_accepted(key))
            self.assertEqual(send.send(options).outcome, "skipped")
            start.assert_called_once_with(worker.id)
            entry, = send.read_queue(path)
            self.assertEqual((entry["key"], entry["text"]), (key, body))
            self.assertEqual(send.delivery_copies([send.kept_attempt_key(entry)], owner), 1)
            world.locations[pane]["agent_status"] = "blocked"
            with redirect_stderr(io.StringIO()):
                send.release_kept(worker.id, retries)
            self.assertGreater(retries[worker.id], at.timestamp())
            world.locations[pane]["agent_status"] = "idle"
            send.release_kept(worker.id, retries)
            self.assertEqual(len(send.read_queue(path)), 1)
            clock.return_value = datetime.fromtimestamp(retries[worker.id], timezone.utc)
            send.release_kept(worker.id, retries)
        self.assertFalse(send.read_queue(path))
        self.assertFalse(retries)
        self.assertTrue(send.once_accepted(key))
        prompts = [command for command in world.commands if command[:2] == ("agent", "prompt")]
        self.assertEqual(len(prompts), 2)
        for line in body.splitlines():
            self.assertIn(line, prompts[-1][3].splitlines())

    def test_unconfirmed_worker_prompt_reaches_the_director_at_the_retry_deadline(self) -> None:
        worker, pane, observed = self.live_codex_worker()
        self.fixture.world.locations[pane]["agent_status"] = "blocked"
        owner = send.staff_queue_key(worker.id)
        body = "The verification finished."
        at = send.now()
        send.enqueue(send.Message(owner, "detached-runs", "", body, "result", once_per_key=True),
                     send.WORKER_UNCONFIRMED, at, recipient=send.StableRecipient(owner),
                     kept_after_busy=True, attempted=True)
        entry, = send.read_queue(send.queue_path(owner))
        deadline = entry.get("kept_notice_at", 0)
        retries: dict[staff.StaffId, float] = {}
        with (mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "now", return_value=datetime.fromtimestamp(deadline - 1, timezone.utc)) as clock,
              redirect_stderr(io.StringIO())):
            send.release_kept(worker.id, retries)
            self.assertEqual(retries[worker.id], deadline)
            clock.return_value = datetime.fromtimestamp(deadline, timezone.utc)
            send.release_kept(worker.id, retries)
        self.assertFalse(send.read_queue(send.queue_path(owner)))
        self.assertNotIn(worker.id, retries)
        self.assertIn(body, send.pending(send.staff_queue_key(self.fixture.parent.id)))

    def test_worker_message_requires_one_prompt_to_start_a_turn(self) -> None:
        message = "Detached run: private-run\nResult: PASS"
        for status in ("idle", "working"):
            with self.subTest(status=status):
                self.fixture.world.commands.clear()
                self.fixture.world.locations["w1:p1"]["agent_status"] = status
                result = send.deliver_worker_text(self.row, staff.snapshot(), message, sender="detached-runs", timeout=60)
                self.assertIsInstance(result, send.PaneTextDelivered)
                assert isinstance(result, send.PaneTextDelivered)
                self.assertEqual(result.outcome, "sent", result.detail)
                prompts = [command for command in self.fixture.world.commands if command[:2] == ("agent", "prompt")]
                self.assertEqual(prompts, [("agent", "prompt", "w1:p1", script_prompt(message),
                                            "--wait", "--until", "working", "--until", "blocked", "--timeout", "60000")])
                self.assertFalse(any(command[:2] == ("agent", "wait") for command in self.fixture.world.commands))
                self.assertEqual(send.pending(f"staff:{self.fixture.parent.id}"), "")
        for stop in ("before legacy input", "inside legacy input", "after legacy receipt"):
            with self.subTest(stop=stop):
                self.check_legacy_worker_prompt_recovery(stop)

    def test_legacy_worker_scan_stops_at_the_receipt_deadline(self) -> None:
        from scripts.lib import operation_deadline
        from scripts.production import worker_admission

        target = send.LegacyWorkerPaneTarget(worker=str(self.row.id), session=str(self.row.current_session))
        interval = review_hold.batch_retry_seconds()
        elapsed = 0.0

        def slow_records(*_args: object) -> Iterator[str]:
            nonlocal elapsed
            elapsed = interval
            yield "user:\nUnrelated report."
            self.fail("The scan read another record after the deadline.")

        with (mock.patch.object(time, "monotonic", side_effect=lambda: elapsed),
              mock.patch.object(worker_admission, "transcript_entries", side_effect=slow_records),
              operation_deadline.within(interval), self.assertRaises(TimeoutError)):
            _ = send.legacy_worker_prompt_received("producer-batch:slow", target)

    def check_legacy_worker_prompt_recovery(self, stop: str) -> None:
        from scripts.production import worker_admission

        worker = self.row
        backend = staff.backend(worker)
        assert isinstance(backend, staff.ClaudeBackend)
        transcript = worker_admission.transcript_source(worker, backend)
        _ = transcript.write_text("", encoding="utf-8")
        at = send.now().timestamp() - 60
        key = review_hold.BatchRecipientKey(worker.id)
        reports = write_legacy_hold(key.state_path, at, report_for=stop)
        inbox = self.state / "worker-inbox.jsonl"
        inbox.unlink(missing_ok=True)
        world = self.fixture.world
        world.locations["w1:p1"]["agent_status"] = "idle"
        world_run = world.run

        def run(*arguments: str, deadline: float = math.inf) -> str:
            response = world_run(*arguments, deadline=deadline)
            if arguments[:2] == ("agent", "prompt"):
                row = {"type": "user", "message": {"role": "user", "content": arguments[3]}}
                target = inbox if stop == "inside legacy input" else transcript
                with target.open("a", encoding="utf-8") as output:
                    _ = output.write(json.dumps(row) + "\n")
            return response

        def release() -> send.Result:
            return send.release_legacy_review(str(worker.current_session), staff.local_snapshot())

        with mock.patch.object(world, "run", side_effect=run):
            if stop == "before legacy input":
                stop_in_child(release, send, "mark_batch_submitting", when="before")
                self.assertEqual(release().outcome, "sent")
            elif stop == "inside legacy input":
                stop_in_child(release, world, "run", argument=1, matches=lambda verb: verb == "prompt")
                self.assertIsInstance(release(), send.UncertainBatchDelivery)
                (first,) = inbox.read_text().splitlines()
                self.assertIn(reports[0], review_hold.uncertain_batch_log(key.state_path).read_text())
                _ = write_legacy_hold(key.state_path, at + 1, report_for="the later batch")
                self.assertEqual(release().outcome, "sent")
                self.assertEqual(release().detail, "no old review messages are due")
                first_copy, next_copy = inbox.read_text().splitlines()
                self.assertEqual(first_copy, first)
                self.assertNotEqual(next_copy, first_copy)
                return
            else:
                stop_in_child(release, send, "record_once", when="before")
                self.assertEqual(release(), send.Result("skipped", send.ONCE_ACCEPTED))
            self.assertEqual(release().detail, "no old review messages are due")
        prompts = [line for line in worker_admission.transcript_entries(transcript, set())
                   if isinstance(line, str) and "held messages in " in line]
        prompt, = prompts
        notice = re.search(r'held messages in ([^\n]+), under "', prompt)
        assert notice is not None
        batch = Path(notice[1]).read_text()
        for report in reports:
            self.assertEqual(batch.count(report), 1)

    def test_prompt_failure_routes_to_the_holder_only_when_input_was_not_submitted(self) -> None:
        from scripts.herdr import pane_reader, herdr
        from scripts.lib import script_prompts

        world = self.fixture.world
        pane_run, pane_composer = world.run, world.composer
        pane_result, record_prompt = world.result, script_prompts.record
        read_shared_session = herdr.shared_session
        pane = "w1:p1"
        stall = "agent_prompt_stalled: no working or blocked state"
        for case, reason, submitted in (
                ("launch refused", "prompt command did not start", False),
                ("Popen failed", f"{world.binary}: [Errno {errno.EMFILE}] too many open files", False),
                ("pane became blocked", "worker is blocked", False),
                ("slash record denied", "slash record denied", False),
                ("invalid readiness bytes", "the Herdr reply cannot be decoded", False),
                ("client setup denied", "shared-session read denied", False),
                ("prompt stalled", stall, True),
                ("invalid reply bytes", "the Herdr prompt reply cannot be decoded", True)):
            message = "/resume" if case == "slash record denied" else "Detached run: stalled-run\nResult: PASS"
            world.commands.clear()
            world.locations[pane]["agent_status"] = "working"
            session_reads = 0

            def shared_session(*, dependencies: Callable[[Path], None] | None = None) -> str:
                nonlocal session_reads
                session_reads += 1
                if case == "client setup denied" and session_reads == 2:
                    raise PermissionError("shared-session read denied")
                return read_shared_session(dependencies=dependencies)

            def composer(target: str) -> herdr.ComposerInput | herdr.NoComposer:
                if case == "pane became blocked":
                    world.locations[target]["agent_status"] = "blocked"
                return pane_composer(target)

            def record(target: str, text: str) -> None:
                if case == "slash record denied":
                    self.assertEqual(text, "/resume")
                    raise PermissionError("slash record denied")
                record_prompt(target, text)

            def read(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
                if case == "invalid readiness bytes" and arguments == ("agent", "get", pane):
                    decode_error = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid byte")
                    with mock.patch.object(subprocess, "run", side_effect=decode_error):
                        _ = pane_reader.run_program(world.argv(*arguments))
                return pane_result(*arguments, deadline=deadline)

            def run(*arguments: str, deadline: float = math.inf) -> str:
                if arguments[:2] != ("agent", "prompt"):
                    return pane_run(*arguments, deadline=deadline)
                if case == "launch refused":
                    raise pane_reader.HerdrLaunchRefused("prompt command did not start")
                if case == "prompt stalled":
                    _ = pane_run(*arguments, deadline=deadline)
                    raise herdr_types.HerdrFailure(stall, code="agent_prompt_stalled")

                def spawn(*_args: object, **_kwargs: object) -> object:
                    if case == "Popen failed":
                        raise OSError(errno.EMFILE, "too many open files")
                    _ = pane_run(*arguments, deadline=deadline)
                    decode_error = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid byte")
                    return mock.MagicMock(communicate=mock.Mock(side_effect=decode_error))

                with mock.patch.object(subprocess, "Popen", side_effect=spawn):
                    reply = pane_reader.run_program(world.argv(*arguments))
                    pane_reader.require_success(reply, "herdr agent prompt")
                    return reply.stdout

            with (self.subTest(case=case), mock.patch.object(world, "run", side_effect=run),
                  mock.patch.object(herdr, "shared_session", side_effect=shared_session),
                  mock.patch.object(world, "composer", side_effect=composer),
                  mock.patch.object(world, "result", side_effect=read),
                  mock.patch.object(script_prompts, "record", side_effect=record)):
                result = send.deliver_worker_text(self.row, staff.snapshot(), message, sender="detached-runs", timeout=60)
                assert isinstance(result, send.Result)
                retained = send.pending(f"staff:{self.fixture.parent.id}")
                prompts = [command for command in world.commands if command[:2] == ("agent", "prompt")]
                if submitted:
                    self.assertIsInstance(result, send.WorkerMessageUnconfirmed)
                    assert isinstance(result, send.WorkerMessageUnconfirmed)
                    self.assertEqual(result.outcome, "failed", result.detail)
                    self.assertEqual(result.detail,
                                     f"worker message delivery unconfirmed: {reason}. "
                                     + "The message may already have arrived. Do not resend it.")
                    self.assertEqual(retained, "")
                    self.assertEqual(prompts, [("agent", "prompt", "w1:p1", script_prompt(message),
                                                "--wait", "--until", "working", "--until", "blocked", "--timeout", "60000")])
                else:
                    assert isinstance(result, send.Result)
                    self.assertEqual(result.outcome, "queued", result.detail)
                    self.assertIn(f"Worker impl: {reason}", retained)
                    self.assertIn(message, retained)
                    self.assertEqual(prompts, [])

    def test_short_worker_path_prefers_the_sender_showrunner_over_an_absolute_collision(self) -> None:
        collision = fixture_member("showrunner", name="unit")
        direct = fixture_worker("impl", collision.id)
        self.fixture.world.add(direct, "w2:p2", tab="w2:t2", workspace="w2")
        result = self.deliver("worker:unit/impl", "Use the sender's unit.")
        self.assertEqual(result.outcome, "sent", result.detail)
        prompts = [command for command in self.fixture.world.commands if command[:2] == ("agent", "prompt")]
        self.assertEqual([command[2] for command in prompts], ["w1:p1"])
        self.assertIn("Use the sender's unit.", prompts[0][3])


    def test_short_worker_path_does_not_escape_the_sender_showrunner_when_the_worker_is_missing(self) -> None:
        collision = fixture_member("showrunner", name="unit")
        direct = fixture_worker("missing", collision.id)
        self.fixture.world.add(direct, "w2:p2", tab="w2:t2", workspace="w2")
        with (redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()),
              mock.patch.object(review_hold, "start_kept_delivery")):
            code = send.main(["--here", "--to", "worker:unit/missing", "--from", "fixture", "--text", "Keep this scoped."])
        self.assertEqual(code, 2)
        self.assertIn("worker:unit/missing", errors.getvalue())
        self.assertEqual(self.fixture.world.commands, [])
        self.assertEqual(send.pending(f"staff:{direct.id}"), "")
        self.assertEqual(send.pending(f"staff:{collision.id}"), "")
        root = staff.snapshot().parent_of(self.fixture.parent)
        assert root is not None
        own = fixture_worker("root-worker", root.id)
        self.fixture.world.add(own, "w1:p3")
        result = self.deliver("worker:showrunner/root-worker", "Use the sender's showrunner.")
        self.assertEqual(result.outcome, "sent", result.detail)
        prompts = [command for command in self.fixture.world.commands if command[:2] == ("agent", "prompt")]
        self.assertEqual([command[2] for command in prompts], ["w1:p3"])
        sender = self.fixture.worker("sender")
        outside = fixture_member("showrunner", name="builds")
        foreign: list[staff.StaffRow] = []
        for index, unit_name in enumerate(("panes", "report"), 1):
            holder = fixture_member("unit", name=unit_name, parent=outside.id)
            worker = fixture_worker("test2", holder.id)
            foreign.append(worker)
            self.fixture.world.add(worker, f"w2:p{index + 3}", tab="w2:t3", workspace="w2")
            observed = roster.Roster([roster.RosterEntry(
                "fixture", "claude", "worker", worker.name, "working",
                roster.Messageable(f"session:{worker.current_session}"), str(self.fixture.root),
                roster.UnderShowrunner(outside.name, outside.name, f"session:{outside.current_session}"),
                roster.UnderDirector(holder.name, holder.name, f"session:{holder.current_session}"),
                roster.WorkerAssignment("test", str(self.fixture.root / "run")),
                session=roster.ClaudeSession(str(worker.current_session)),
            )], [])
            commands = self.fixture.world.commands.copy()
            state = self.fixture.staff_state()
            with self.subTest(other_units=index):
                with (mock.patch.dict(os.environ, {"CODEX_THREAD_ID": str(sender.current_session)}),
                      mock.patch.object(roster, "roster", return_value=observed),
                      redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()),
                      mock.patch.object(review_hold, "start_kept_delivery")):
                    result = self.deliver("test2", "Keep this message in the sender's unit.")
                self.assertEqual(result.outcome, "refused", result.detail)
                self.assertIn("ambiguous staff row for 'test2'", errors.getvalue())
                for candidate, candidate_unit in zip(foreign, ("panes", "report")):
                    self.assertIn(f"builds/{candidate_unit}/test2", errors.getvalue())
                    self.assertEqual(send.pending(f"staff:{candidate.id}"), "")
                self.assertEqual(self.fixture.world.commands, commands)
                self.assertEqual(self.fixture.staff_state(), state)

    def test_delivery_requires_the_callers_snapshot_and_retains_its_holder(self) -> None:
        holder = staff.update_current_session(self.fixture.parent.current_session,
                                              staff.native_id(fixture_runtime_id("holder-before-lock")))
        original_body_text = send.body_text

        def replace_session_at_body_read(options: send.Options) -> str:
            text = original_body_text(options)
            _ = staff.update_current_session(holder.current_session,
                                             staff.native_id(fixture_runtime_id("holder-after-body-read")))
            return text

        options = send.parse(["--here", "--to", f"staff:{holder.id}",
                              "--from", "fixture", "--forwarded-shown-sender", "fixture", "--text", "Keep the supplied holder."])
        with mock.patch.object(send, "body_text", replace_session_at_body_read):
            result = send.send(options)
        self.assertEqual(result.outcome, "queued", result.detail)
        self.assertIn("Keep the supplied holder.", send.pending(f"staff:{holder.id}"))
        self.assertEqual(self.fixture.world.commands, [])

    def test_missing_worker_observation_routes_the_message_to_the_holder(self) -> None:
        row = self.row
        membership = staff.StaffSnapshot(tuple(item for item in staff.snapshot().rows if item.id != row.id))
        result = send.deliver_worker_text(row, membership, "Keep the absent observation message.",
                                          sender="fixture", timeout=send.delivery_timeout())
        assert isinstance(result, send.Result)
        self.assertEqual(result.outcome, "queued", result.detail)
        retained = send.pending(f"staff:{self.fixture.parent.id}")
        self.assertEqual(retained.count("Worker impl: worker observation is unavailable"), 1)
        self.assertIn("Keep the absent observation message.", retained)
        self.assertEqual(self.fixture.world.commands, [])

    def test_worker_path_uses_the_sender_showrunner_and_the_current_native_process(self) -> None:
        other = fixture_member("showrunner", name="other")
        unit = fixture_member("unit", name="unit", parent=other.id)
        sibling = fixture_worker("impl", unit.id)
        self.fixture.world.add(sibling, "w2:p2", tab="w2:t2", workspace="w2")
        root = staff.snapshot().parent_of(self.fixture.parent)
        assert root is not None
        second_unit = fixture_member("unit", name="second-unit", parent=root.id)
        second_worker = fixture_worker("impl", second_unit.id)
        self.fixture.world.add(second_worker, "w2:p3", tab="w2:t3", workspace="w2")
        sender = self.fixture.worker("sender")
        location = self.fixture.world.locations["w1:p1"]
        location.update({"label": "changed", "workspace_id": "w2", "tab_id": "w2:t2"})
        location["agent_status"] = "idle"
        observed = roster.Roster([roster.RosterEntry(
            "fixture", "claude", "worker", sibling.name, "working",
            roster.Messageable(f"session:{sibling.current_session}"), str(self.fixture.root),
            roster.UnderShowrunner(other.name, other.name, f"session:{other.current_session}"),
            roster.UnderDirector(unit.name, unit.name, f"session:{unit.current_session}"),
            roster.WorkerAssignment("impl", str(self.fixture.root / "run")),
            session=roster.ClaudeSession(str(sibling.current_session)),
        )], [])
        cases = ((self.fixture.parent, "worker:unit/impl", self.row, "w1:p1"),
                 (sender, "impl", self.row, "w1:p1"),
                 (self.fixture.parent, "impl", self.row, "w1:p1"),
                 (sender, "IMPL", self.row, "w1:p1"),
                 (sender, "other/unit/impl", sibling, "w2:p2"),
                 (sender, "worker:showrunner/second-unit/impl", second_worker, "w2:p3"),
                 (sender, "showrunner/second-unit/impl", second_worker, "w2:p3"),
                 (sender, "worker:second-unit/impl", second_worker, "w2:p3"))
        for source, target, recipient, pane in cases:
            with self.subTest(sender=source.kind, target=target):
                with (mock.patch.dict(os.environ, {"CODEX_THREAD_ID": str(source.current_session)}),
                      mock.patch.object(roster, "roster", return_value=observed)):
                    before = len(self.fixture.world.commands)
                    result = self.deliver(target, f"Continue the active turn. From {source.kind} to {target}.")
                self.assertEqual(result.outcome, "sent")
                self.assertIsInstance(result, send.PaneTextDelivered)
                prompts = [command for command in self.fixture.world.commands[before:] if command[:2] == ("agent", "prompt")]
                self.assertEqual([command[2] for command in prompts], [pane])
                self.assertIn("Continue the active turn.", prompts[0][3])
                self.assertEqual(self.fixture.world.processes[self.fixture.world.foreground[pane][0]].identity.id,
                                 recipient.current_session)
        self.assertNotEqual(self.row.id, self.row.current_session)

    def test_full_worker_path_accepts_an_outside_sender_and_a_showrunner_holder(self) -> None:
        root = staff.snapshot().parent_of(self.fixture.parent)
        assert root is not None
        direct = fixture_worker("root-worker", root.id)
        self.fixture.world.add(direct, "w1:p3")
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "outside"}):
            self.assertEqual(self.deliver("worker:showrunner/unit/impl", "Unit message.").outcome, "sent")
            self.assertEqual(self.deliver("worker:showrunner/root-worker", "Root message.").outcome, "sent")
        prompts = [command for command in self.fixture.world.commands if command[:2] == ("agent", "prompt")]
        self.assertEqual([command[2] for command in prompts], ["w1:p1", "w1:p3"])
        before = self.fixture.world.commands.copy()
        with (redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()),
              mock.patch.object(review_hold, "start_kept_delivery")):
            code = send.main(["--here", "--to", "worker:unit/missing", "--from", "fixture", "--text", "Keep this private."])
        self.assertEqual(code, 2)
        self.assertIn("worker:unit/missing", errors.getvalue())
        self.assertEqual(self.fixture.world.commands, before)
        self.assertEqual(send.pending(f"session:{self.fixture.parent.current_session}"), "")

    def test_worker_message_follows_a_replaced_session_and_protects_the_reused_pane(self) -> None:
        sibling = self.fixture.worker("sibling")
        current = staff.native_id(fixture_runtime_id("message-current-session"))
        updated = staff.update_current_session(self.row.current_session, current)
        fixture_session(current, staff.ClaudeBackend())
        self.fixture.world.activate(str(sibling.current_session), "w1:p1", "claude")
        self.fixture.world.add(updated, "w2:p9", tab="w2:t2", workspace="w2", label="moved")
        self.assertEqual(self.deliver("worker:unit/impl", "Use the current conversation.").outcome, "sent")
        prompts = [command for command in self.fixture.world.commands if command[:2] == ("agent", "prompt")]
        self.assertEqual([command[2] for command in prompts], ["w2:p9"])
        self.assertIn("Use the current conversation.", prompts[0][3])

    def test_a_codex_result_reaches_a_scrolled_pane_with_a_cut_placeholder(self) -> None:
        worker, pane, _ = self.live_codex_worker()
        world = self.fixture.world
        text = "Detached run: codex-run\nResult: PASS"
        with mock.patch.object(review_hold, "message_state_directory", return_value=self.state):
            for full, prefix in (("Ask Codex to do anything", "Ask Codex to do any"),
                                 ("Ask a follow-up question", "Ask a follow-up ques")):
                for hint in (full, f"\x1b[2m{full}\x1b[0m", f"\x1b[2m{prefix}…\x1b[0m",
                             f"\x1b[2m{prefix}\x1b[0m…", f"{prefix}…"):
                    with self.subTest(hint=hint):
                        world.screens[pane] = f"↓ Back to bottom\n\n› {hint}\n"
                        self.assertEqual(world.composer(pane, codex=True), herdr.ComposerInput(""))
                        before = len(world.commands)
                        result = send.deliver_worker_text(worker, staff.snapshot(), text, sender="detached-runs", timeout=60)
                        self.assertIsInstance(result, send.PaneTextDelivered, result.detail)
                        prompt, = [cmd[3] for cmd in world.commands[before:] if cmd[:3] == ("agent", "prompt", pane)]
                        self.assertIn(text, prompt)

    def test_a_result_preserves_a_cut_codex_draft(self) -> None:
        self.check_codex_draft("worker")

    def test_a_result_preserves_a_cut_codex_draft_on_a_test_worker(self) -> None:
        self.fixture.forget_rows(self.row_id)
        self.fixture.use_test_parent()
        self.check_codex_draft("test_worker")

    def check_codex_draft(self, kind: staff.Kind) -> None:
        worker, pane, _ = self.live_codex_worker()
        self.assertEqual(worker.kind, kind)
        world = self.fixture.world
        world.screens[pane] = "↓ Back to bottom\n\n› Ask Codex to do more…\n"
        draft = herdr.ComposerInput("Ask Codex to do more…")
        self.assertEqual(world.composer(pane, codex=True), draft)
        text = "Detached run: codex-run\nResult: PASS"
        result = send.deliver_worker_text(worker, staff.snapshot(), text, sender="detached-runs", timeout=60)
        self.assertEqual(world.composer(pane, codex=True), draft)
        self.assertEqual([cmd for cmd in world.commands if cmd[:2] == ("agent", "prompt")], [])
        self.assertEqual([cmd for cmd in world.commands if cmd[:2] == ("pane", "send-keys")], [])
        self.assertEqual(result.outcome, "queued", result.detail)
        retained = send.pending(f"staff:{self.fixture.parent.id}")
        self.assertIn("would overwrite unsaved input", retained)
        self.assertIn(text, retained)

    def test_unknown_worker_keeps_the_run_result_until_idle(self) -> None:
        worker, pane, observed = self.live_codex_worker()
        world = self.fixture.world
        world.locations[pane]["agent_status"] = "unknown"
        owner = send.staff_queue_key(worker.id)
        director = send.staff_queue_key(self.fixture.parent.id)
        body = "Detached run: waiting-run\nResult: PASS"
        retries: dict[staff.StaffId, float] = {}
        at = send.now()
        with (mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "now", return_value=at) as clock,
              redirect_stderr(io.StringIO())):
            send.queue_run_result(worker.id, "waiting-run", body)
            send.release_kept(worker.id, retries)
            self.assertFalse(send.read_queue(send.queue_path(director)))
            entry, = send.read_queue(send.queue_path(owner))
            self.assertEqual(entry["text"], body)
            self.assertEqual(send.delivery_copies([send.kept_attempt_key(entry)], owner), 0)
            self.assertGreater(retries[worker.id], at.timestamp())
            self.assertLessEqual(retries[worker.id], entry.get("kept_notice_at", 0))
            for attempt in range(2):
                with self.subTest(attempt=attempt):
                    start = retries[worker.id]
                    clock.return_value = datetime.fromtimestamp(start, timezone.utc)
                    send.release_kept(worker.id, retries)
                    self.assertLessEqual(retries[worker.id] - start, 30)
                    self.assertEqual([item["text"] for item in send.read_queue(send.queue_path(owner))], [body])
            world.locations[pane]["agent_status"] = "idle"
            clock.return_value = datetime.fromtimestamp(retries[worker.id], timezone.utc)
            send.release_kept(worker.id, retries)
            send.release_kept(worker.id, retries)
        prompt, = [cmd[3] for cmd in world.commands if cmd[:3] == ("agent", "prompt", pane)]
        for line in body.splitlines():
            self.assertIn(line, prompt.splitlines())
        self.assertFalse(send.read_queue(send.queue_path(owner)))
        self.assertFalse(send.read_queue(send.queue_path(director)))
        self.assertNotIn(worker.id, retries)

    def test_resume_requests_delivery_during_the_last_retry_interval(self) -> None:
        worker, pane, observed = self.live_codex_worker()
        owner = send.staff_queue_key(worker.id)
        queue = send.queue_path(owner)
        world = self.fixture.world
        world.locations[pane]["agent_status"] = "unknown"
        retries: dict[staff.StaffId, float] = {}
        send.queue_run_result(worker.id, "last-interval", "Result: PASS")
        original, = send.read_queue(queue)
        deadline = datetime.fromtimestamp(original.get("kept_notice_at", 0), timezone.utc)
        with (mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(review_hold, "start_kept_delivery") as request,
              mock.patch.object(send, "now", return_value=deadline - timedelta(seconds=2)) as clock,
              redirect_stderr(io.StringIO())):
            send.release_kept(worker.id, retries)
            self.assertEqual(retries[worker.id], deadline.timestamp())
            self.assertTrue(review_hold.kept_marker(worker.id).exists())
            before = queue.read_bytes()
            request.reset_mock()
            clock.return_value = deadline - timedelta(seconds=1)
            world.locations[pane]["agent_status"] = "idle"
            send.resume_run_results(worker.id)
            request.assert_called_once_with(worker.id)
            self.assertEqual(queue.read_bytes(), before)
            send.release_kept(worker.id, retries, ready=True)
        self.assertFalse(send.read_queue(queue))
        self.assertNotIn(worker.id, retries)
        prompt, = [cmd[3] for cmd in world.commands if cmd[:3] == ("agent", "prompt", pane)]
        self.assertIn("Result: PASS", prompt)

    def test_run_result_waits_if_status_becomes_unknown_before_submission(self) -> None:
        worker, pane, observed = self.live_codex_worker()
        self.fixture.world.locations[pane]["agent_status"] = "idle"
        owner = send.staff_queue_key(worker.id)
        send.queue_run_result(worker.id, "changed-status", "Result: PASS")
        retries: dict[staff.StaffId, float] = {}
        with (mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(self.fixture.world, "readiness", return_value={"agent_status": herdr.AgentStatus.UNKNOWN}) as check,
              redirect_stderr(io.StringIO())):
            send.release_kept(worker.id, retries)
        check.assert_called_with(pane)
        self.assertFalse(send.read_queue(send.queue_path(send.staff_queue_key(self.fixture.parent.id))))
        entry, = send.read_queue(send.queue_path(owner))
        self.assertEqual(send.delivery_copies([send.kept_attempt_key(entry)], owner), 0)
        self.assertIn(worker.id, retries)

    def test_closed_and_stopped_workers_keep_the_result_until_the_pane_opens(self) -> None:
        worker, pane, observed = self.live_codex_worker()
        owner = send.staff_queue_key(worker.id)
        director = send.staff_queue_key(self.fixture.parent.id)
        retries: dict[staff.StaffId, float] = {}
        send.queue_run_result(worker.id, "parked", "Result: PASS")
        with (mock.patch.object(roster, "roster") as inventory,
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "now", return_value=send.now()) as clock,
              redirect_stderr(io.StringIO())):
            for status in ("closed", f"stopped; pane {pane}"):
                unavailable = replace(observed.entries[0], status=status, reach=roster.CannotReceiveMessages(status))
                inventory.return_value = roster.Roster([unavailable], [])
                send.release_kept(worker.id, retries)
                self.assertFalse(send.read_queue(send.queue_path(director)))
                entry, = send.read_queue(send.queue_path(owner))
                self.assertEqual(send.delivery_copies([send.kept_attempt_key(entry)], owner), 0)
                self.assertGreater(retries[worker.id], clock.return_value.timestamp())
                clock.return_value = datetime.fromtimestamp(retries[worker.id], timezone.utc)
            inventory.return_value = observed
            send.release_kept(worker.id, retries)
        self.assertFalse(send.read_queue(send.queue_path(owner)))
        self.assertFalse(retries)
        prompt, = [cmd[3] for cmd in self.fixture.world.commands if cmd[:3] == ("agent", "prompt", pane)]
        self.assertIn("Result: PASS", prompt)

    def test_an_accepted_result_leaves_the_queue_after_its_worker_leaves_the_staff(self) -> None:
        worker, _, _ = self.live_codex_worker()
        director = self.fixture.parent
        queue = send.queue_path(send.staff_queue_key(worker.id))
        for run in ("accepted", "waiting"):
            send.queue_run_result(worker.id, run, f"Detached run: {run}\nResult: PASS")
        with send.locked():
            rows = send.result_rows_locked(queue)
            for row in rows:
                assert isinstance(row, send.ReadableQueueRow)
                row.message["director_id"] = director.id
                _ = row.message.pop("kept_after_busy", None)
                accepted = "accepted" in row.message["text"]
                row.message["director_delivery"] = "confirmed" if accepted else "pending"
                if accepted:
                    row.message["director_proof"] = send.result_proof(row.message)
            send._rewrite_queue(queue, [send._new_queue_row(row.message) for row in rows  # pyright: ignore[reportPrivateUsage]
                                        if isinstance(row, send.ReadableQueueRow)])
        saved = queue.read_bytes()
        worker_gone = staff.StaffSnapshot((director,))
        kept = {
            "both are on the staff": staff.StaffSnapshot((worker, director)),
            "only the director left": staff.StaffSnapshot((worker,)),
            "the staff record is incomplete": replace(worker_gone, completeness=staff.StaffCompleteness.INCOMPLETE),
            "a retirement is open": replace(worker_gone, pending_retire=(worker.id,)),
        }
        with mock.patch.object(review_hold, "start_kept_delivery"), mock.patch.object(staff, "authority_snapshot") as authority:
            for case, membership in kept.items():
                with self.subTest(case):
                    authority.return_value = membership
                    send.check_result_timers()
                    self.assertEqual(queue.read_bytes(), saved)
            authority.return_value = worker_gone
            send.check_result_timers()
        remaining, = send.read_queue(queue)
        self.assertIn("waiting", remaining["text"])
        rows = [cast(dict[str, object], json.loads(line)) for line in (send.STATE / "log.jsonl").read_text().splitlines()]
        gone, = (row for row in rows if row.get("kept_event") == "removed")
        self.assertIn("accepted", str(gone["text"]))
        self.assertIn("worker left the staff", str(gone["detail"]))

    def result_without_readers(
        self, holder: staff.StaffRow, *, text: str = "Detached run: no-reader\nResult: PASS", result_details: str = "",
        result_pass: send.LinkedResultPass | send.ResultWithoutLink = send.ResultWithoutLink.OUTSIDE_PASS,
    ) -> tuple[staff.StaffRow, Path, mock.Mock]:
        """Queue a result. Then the staff has only the holder of the notices. Read each other row before this call."""
        worker, _, _ = self.live_codex_worker()
        send.queue_run_result(worker.id, "no-reader", text, result_details=result_details, result_pass=result_pass)
        _ = self.enterContext(mock.patch.object(review_hold, "start_kept_delivery"))
        _ = self.enterContext(mock.patch.object(staff, "require_duty_holder", return_value=holder))
        _ = self.enterContext(redirect_stderr(io.StringIO()))
        authority = self.enterContext(mock.patch.object(staff, "authority_snapshot"))
        authority.return_value = staff.StaffSnapshot((holder,))
        return worker, send.queue_path(send.staff_queue_key(worker.id)), authority

    def take_result_notice(self) -> None:
        """Deliver the only notice to its holder."""
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(self.row_id)))
        self.assertIn("Result: PASS", notice["text"])
        self.assertTrue(send.once_accepted(notice["key"] or ""), "the queue marks the key before the delivery")
        with mock.patch.object(send, "send_kept", return_value=send.Result("sent", "OK")) as deliver:
            self.assertEqual(send.deliver_kept(self.row_id), 0)
        deliver.assert_called_once()

    def check_result_stays_with_stopped_tries(self, queue: Path) -> None:
        for _ in range(2):
            send.check_result_timers()
        entry, = send.read_queue(queue)
        self.assertIn("Result: PASS", entry["text"])
        self.assertTrue(entry.get("tries_stopped"))
        self.assertFalse(send.needs_release(entry))

    def check_result_ends_after_its_notice(self, worker: staff.StaffRow, queue: Path) -> None:
        with mock.patch.object(send, "queue_reader_notice", wraps=send.queue_reader_notice) as request:
            for _ in range(3):
                send.check_result_timers()
                _ = send.deliver_kept(worker.id)
            send.check_result_timers()
        request.assert_called_once()
        self.check_result_stays_with_stopped_tries(queue)
        self.take_result_notice()
        send.check_result_timers()
        self.assertFalse(send.read_queue(queue))
        rows = [cast(dict[str, object], json.loads(line)) for line in (send.STATE / "log.jsonl").read_text().splitlines()]
        removed, = (row for row in rows if row.get("kept_event") == "removed")
        self.assertIn("Result: PASS", str(removed["text"]))
        self.assertIn("The worker and the director left the staff.", str(removed["detail"]))

    def test_a_result_with_a_pass_ends_after_the_notice_holder_has_it(self) -> None:
        worker, queue, _ = self.result_without_readers(self.row, result_pass=send.LinkedResultPass("fixture-pass"))
        entry, = send.read_queue(queue)
        self.assertEqual(entry.get("result_pass"), "fixture-pass")
        self.check_result_ends_after_its_notice(worker, queue)

    def test_a_result_without_a_pass_ends_after_the_notice_holder_has_it(self) -> None:
        worker, queue, _ = self.result_without_readers(self.row)
        entry, = send.read_queue(queue)
        self.assertNotIn("result_pass", entry)
        self.assertTrue(send.active_kept(entry))
        self.check_result_ends_after_its_notice(worker, queue)

    def test_a_result_that_the_worker_read_ends_after_the_notice_holder_has_it(self) -> None:
        worker, queue, _ = self.result_without_readers(self.row)
        with send.locked():
            row, = send.result_rows_locked(queue)
            assert isinstance(row, send.ReadableQueueRow)
            row.message["worker_delivery"] = "consumed"
            _ = row.message.pop("kept_after_busy", None)
            send._rewrite_queue(queue, [send._new_queue_row(row.message)])  # pyright: ignore[reportPrivateUsage]
        entry, = send.read_queue(queue)
        self.assertNotIn("duty_due", entry)
        self.assertEqual(entry.get("director_delivery"), "pending")
        self.check_result_ends_after_its_notice(worker, queue)

    def test_a_delivered_notice_ends_a_result_only_when_no_reader_can_return(self) -> None:
        holder, director = self.row, self.fixture.parent
        worker, queue, authority = self.result_without_readers(holder)
        gone = staff.StaffSnapshot((holder,))
        _ = send.deliver_kept(worker.id)
        self.take_result_notice()
        saved = queue.read_bytes()
        kept = {
            "the director is on the staff": staff.StaffSnapshot((holder, director)),
            "the worker is on the staff": staff.StaffSnapshot((holder, worker)),
            "the staff record is incomplete": replace(gone, completeness=staff.StaffCompleteness.INCOMPLETE),
            "the retirement of the director is open": replace(gone, pending_retire=(director.id,)),
            "the retirement of the worker is open": replace(gone, pending_retire=(worker.id,)),
        }
        for case, membership in kept.items():
            with self.subTest(case):
                authority.return_value = membership
                send.check_result_timers()
                self.assertEqual(queue.read_bytes(), saved)
        authority.return_value = gone
        authority.side_effect = staff.StaffUnreadable("The staff record is unreadable.")
        send.check_result_timers()
        self.assertEqual(queue.read_bytes(), saved, "the staff record is unreadable")
        authority.side_effect = None
        entry, = send.read_queue(queue)
        address = send.staff_queue_key(director.id)
        copy = send.Message(address, "send.py", "Run result", entry["text"], send.RESULT_HANDOFF + entry.get("kept_id", ""),
                            once_per_key=True, result_context=send.handoff_context(entry))
        send.enqueue(copy, "The director is busy.", send.now(), recipient=send.StableRecipient(address), membership=gone,
                     kept_after_busy=True)
        send.check_result_timers()
        self.assertEqual(queue.read_bytes(), saved, "a copy waits for the director")
        send.queue_path(address).unlink()
        with mock.patch.object(send, "read_key_states", side_effect=ValueError("The message keys are damaged.")):
            send.remove_results_without_readers({queue})
        entry, = send.read_queue(queue)
        self.assertTrue(entry.get("tries_stopped"), "no delivery is known if the message keys are unreadable")
        send.check_result_timers()
        self.assertFalse(send.read_queue(queue))

    def test_stopped_tries_start_again_when_a_reader_returns(self) -> None:
        holder, director = self.row, self.fixture.parent
        worker, queue, authority = self.result_without_readers(holder)
        gone = staff.StaffSnapshot((holder,))
        _ = send.deliver_kept(worker.id)
        for reader in ("director", "worker"):
            with self.subTest(reader=reader):
                authority.return_value = gone
                send.check_result_timers()
                entry, = send.read_queue(queue)
                self.assertTrue(entry.get("tries_stopped"))
                self.assertFalse(send.needs_release(entry))
                if reader == "director":
                    authority.return_value = staff.StaffSnapshot((holder, director))
                    send.check_result_timers()
                else:
                    send.resume_run_results(worker.id)
                entry, = send.read_queue(queue)
                self.assertNotIn("tries_stopped", entry)
                self.assertTrue(send.needs_release(entry))
                self.assertEqual(send.active_kept(entry), reader == "worker")

    def test_a_result_notice_has_the_exit_status_and_the_log_path(self) -> None:
        worker, _, _ = self.result_without_readers(
            self.row, text="The report is ready.", result_details="Exit status: 1\nLog: /fixture/no-reader.log")
        _ = send.deliver_kept(worker.id)
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(self.row_id)))
        for line in ("The report is ready.", "Exit status: 1", "Log: /fixture/no-reader.log"):
            self.assertEqual(notice["text"].count(line), 1, line)

    def test_a_manual_retire_of_the_notice_keeps_the_result_and_sends_no_new_notice(self) -> None:
        worker, queue, _ = self.result_without_readers(self.row)
        _ = send.deliver_kept(worker.id)
        address = send.staff_queue_key(self.row_id)
        notice, = send.read_queue(send.queue_path(address))
        self.assertEqual(send.retire(address, "send.py", notice["key"] or ""), 1)
        for _ in range(3):
            send.check_result_timers()
            _ = send.deliver_kept(worker.id)
        self.assertFalse(send.read_queue(send.queue_path(address)))
        self.check_result_stays_with_stopped_tries(queue)

    def check_pause_file_keeps_the_result(self, queue: Path, hold: review_hold.DirectorPauseHold) -> None:
        """The pause file has the only copy of the notice."""
        self.assertFalse(send.read_queue(send.queue_path(send.staff_queue_key(hold.identity))))
        self.assertIn("Result: PASS", hold.path.read_text(encoding="utf-8"))
        self.check_result_stays_with_stopped_tries(queue)

    def test_a_notice_in_the_pause_file_of_its_holder_keeps_the_result(self) -> None:
        holder = fixture_member("producer", name="notice-holder")
        worker, queue, authority = self.result_without_readers(holder)
        _ = send.deliver_kept(worker.id)
        pause = staff.Paused("2026-11-29T21:59:00-05:00", "operator", "maintenance")
        authority.return_value = staff.StaffSnapshot((replace(holder, paused=pause),))
        self.assertEqual(send.pending(send.staff_queue_key(holder.id)), "")
        self.check_pause_file_keeps_the_result(queue, review_hold.DirectorPauseHold(
            holder.id, pause.resume_key(holder.id), review_hold.PausedDirector()))

    def test_a_pause_during_the_notice_delivery_keeps_the_result(self) -> None:
        worker, queue, _ = self.result_without_readers(self.row)
        _ = send.deliver_kept(worker.id)
        hold = review_hold.DirectorPauseHold(self.row_id, f"agents-resume:{self.row_id}:first", review_hold.PausedDirector())

        def pause(entry: send.QueuedMessage, receipt: str) -> send.Result:
            message = send.Message(entry["to"], entry["from"], entry["summary"], entry["text"], receipt, once_per_key=True)
            held = review_hold.ReviewMessage(message.sender, send.now().timestamp(), message.text, key=receipt, once_per_key=True)
            hold.keep((review_hold.PauseHeldMessage.incoming(held),), held.sent)
            send.record_acceptance(message, send.now(), wait=HandoffWait.RESUME, resume_key=hold.continuation_key)
            return send.PauseHandoff("kept", f"held in {hold.path}")

        with mock.patch.object(send, "send_kept", side_effect=pause):
            self.assertEqual(send.deliver_kept(self.row_id), 0)
        self.check_pause_file_keeps_the_result(queue, hold)

    def test_a_result_ends_after_the_holder_reads_the_notice_from_the_queue(self) -> None:
        worker, queue, _ = self.result_without_readers(self.row)
        _ = send.deliver_kept(worker.id)
        self.assertIn("Result: PASS", send.pending(send.staff_queue_key(self.row_id)))
        send.check_result_timers()
        self.assertFalse(send.read_queue(queue))

    def test_a_notice_that_the_queue_read_cannot_print_keeps_the_result(self) -> None:
        worker, queue, _ = self.result_without_readers(self.row)
        _ = send.deliver_kept(worker.id)
        address = send.staff_queue_key(self.row_id)
        with (redirect_stdout(io.StringIO()) as printed,
              mock.patch.object(printed, "write", side_effect=OSError("fixture print failure")),
              self.assertRaisesRegex(OSError, "fixture print failure")):
            _ = send.pending(address, emit=True)
        notice, = send.read_queue(send.queue_path(address))
        self.assertIn("Result: PASS", notice["text"])
        self.assertNotIn("notice_delivered", send.read_key_states()[notice["key"] or ""])
        self.check_result_stays_with_stopped_tries(queue)

    def test_a_result_that_the_worker_reads_stays_if_the_timer_stops_the_tries_during_the_print(self) -> None:
        holder = self.row
        worker, queue, authority = self.result_without_readers(holder)
        _ = send.deliver_kept(worker.id)

        def stop_tries(text: str) -> int:
            # The timer read the staff before the worker returned.
            authority.return_value = staff.StaffSnapshot((holder,))
            send.check_result_timers()
            entry, = send.read_queue(queue)
            self.assertTrue(entry.get("tries_stopped"))
            return len(text)

        authority.return_value = staff.StaffSnapshot((holder, worker))
        reader = send.CodexQueueOwner(str(worker.current_session))
        with redirect_stdout(io.StringIO()) as printed, mock.patch.object(printed, "write", side_effect=stop_tries):
            self.assertIn("Result: PASS", send.pending(reader, emit=True))
        entry, = send.read_queue(queue)
        self.assertEqual(entry.get("worker_delivery"), "consumed")
        authority.return_value = staff.StaffSnapshot((holder, worker))
        send.check_result_timers()
        entry, = send.read_queue(queue)
        self.assertTrue(send.needs_release(entry), "the tries start again for the worker that returned")

    def test_a_result_stays_if_the_timer_stops_the_tries_during_the_arrival_warning(self) -> None:
        worker, queue, _ = self.result_without_readers(self.row)
        _ = send.deliver_kept(worker.id)
        entry, = send.read_queue(queue)
        with send.key_states() as states:
            # An earlier try sent the message and stopped before it saved the warning.
            states[entry.get("kept_receipt", "")] = {"last": {}, "arrival": codex_daemon.encode_arrival(
                codex_daemon.UnknownClient("scan timeout", "codex-impl"))}

        def stop_tries(*_arguments: object, **_options: object) -> bool:
            send.check_result_timers()
            return True

        with mock.patch.object(send, "save_arrival_warnings", side_effect=stop_tries) as warn:
            _ = send.deliver_kept(worker.id)
        warn.assert_called_once()
        self.check_result_stays_with_stopped_tries(queue)

    def test_a_result_ends_after_the_alternate_reader_has_the_notice(self) -> None:
        holder, alternate = self.row, fixture_member("producer", name="alternate-reader")
        worker, queue, authority = self.result_without_readers(holder)
        authority.return_value = staff.StaffSnapshot((holder, alternate))

        def duty_holder(_membership: staff.StaffSnapshot, duty: staff.Duty) -> staff.StaffRow:
            return {staff.Duty.MESSAGE_OWNER_NOTICES: holder, staff.Duty.UNROUTED_ALERTS: alternate}[duty]

        _ = self.enterContext(mock.patch.object(staff, "require_duty_holder", side_effect=duty_holder))
        _ = send.deliver_kept(worker.id)
        with mock.patch.object(send, "send_kept", return_value=send.Result("refused", "The holder refused the notice.")):
            for _ in range(send.delivery_copy_limit()):
                _ = send.deliver_kept(holder.id)
        self.check_result_stays_with_stopped_tries(queue)
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(alternate.id)))
        self.assertTrue((notice["key"] or "").startswith("missing-recipient:alternate:"))
        with mock.patch.object(send, "send_kept", return_value=send.Result("sent", "OK")):
            self.assertEqual(send.deliver_kept(alternate.id), 0)
        send.check_result_timers()
        self.assertFalse(send.read_queue(queue))

    def test_a_result_stays_while_no_member_holds_the_notices(self) -> None:
        worker, queue, _ = self.result_without_readers(self.row)
        with mock.patch.object(staff, "require_duty_holder", side_effect=staff.StaffRefused("No staff row holds the duty.")):
            _ = send.deliver_kept(worker.id)
            self.check_result_stays_with_stopped_tries(queue)

    def test_a_result_ends_after_a_receipt_proves_an_earlier_notice_delivery(self) -> None:
        worker, queue, _ = self.result_without_readers(self.row)
        _ = send.deliver_kept(worker.id)
        with mock.patch.object(send, "recover_relay_body", return_value=True):
            self.assertEqual(send.deliver_kept(self.row_id), 0)
        send.check_result_timers()
        self.assertFalse(send.read_queue(queue))

    def test_a_skipped_notice_without_proof_of_delivery_keeps_the_result(self) -> None:
        worker, queue, _ = self.result_without_readers(self.row)
        _ = send.deliver_kept(worker.id)
        with mock.patch.object(send, "send_kept", return_value=send.Result("skipped", send.ONCE_ACCEPTED)):
            self.assertEqual(send.deliver_kept(self.row_id), 0)
        self.assertFalse(send.read_queue(send.queue_path(send.staff_queue_key(self.row_id))))
        self.check_result_stays_with_stopped_tries(queue)

    def test_an_uncertain_notice_delivery_keeps_the_result(self) -> None:
        worker, queue, _ = self.result_without_readers(self.row)
        _ = send.deliver_kept(worker.id)
        uncertain = send.UncertainRelayDelivery("failed", "The relay has no receipt.")
        with mock.patch.object(send, "send_kept", return_value=uncertain) as deliver:
            for _ in range(send.delivery_copy_limit()):
                _ = send.deliver_kept(self.row_id)
        self.assertEqual(deliver.call_count, send.delivery_copy_limit())
        self.check_result_stays_with_stopped_tries(queue)

    def test_a_notice_with_an_unsure_arrival_keeps_the_result(self) -> None:
        worker, queue, _ = self.result_without_readers(self.row)
        _ = send.deliver_kept(worker.id)
        unsure = send.Result("sent", "OK", arrival=codex_daemon.UnknownClient("scan timeout", "notice-holder"))
        with mock.patch.object(send, "send_kept", return_value=unsure) as deliver:
            self.assertEqual(send.deliver_kept(self.row_id), 0)
        deliver.assert_called_once()
        self.check_result_stays_with_stopped_tries(queue)

    def test_an_old_notice_without_a_delivery_mark_stops_the_tries_and_keeps_the_result(self) -> None:
        worker, queue, _ = self.result_without_readers(self.row)
        _ = send.deliver_kept(worker.id)
        address = send.staff_queue_key(self.row_id)
        notice, = send.read_queue(send.queue_path(address))
        send.queue_path(address).unlink()
        self.assertTrue(send.once_accepted(notice["key"] or ""))
        with send.locked():
            row, = send.result_rows_locked(queue)
            assert isinstance(row, send.ReadableQueueRow)
            for field in ("kept_after_busy", "duty_due"):
                _ = row.message.pop(field, None)
            send._rewrite_queue(queue, [send._new_queue_row(row.message)])  # pyright: ignore[reportPrivateUsage]
        entry, = send.read_queue(queue)
        self.assertEqual(entry.get("director_delivery"), "pending")
        for _ in range(3):
            send.check_result_timers()
            _ = send.deliver_kept(worker.id)
        self.assertFalse(send.read_queue(send.queue_path(address)), "no second notice")
        self.check_result_stays_with_stopped_tries(queue)

    def test_expired_run_result_logs_director_handoff_without_worker_delivery(self) -> None:
        worker, pane, observed = self.live_codex_worker()
        world = self.fixture.world
        world.locations[pane]["agent_status"] = "unknown"
        owner = send.staff_queue_key(worker.id)
        body = "Detached run: expired-run\nResult: PASS"
        send.queue_run_result(worker.id, "expired-run", body)
        entry, = send.read_queue(send.queue_path(owner))
        deadline = datetime.fromtimestamp(entry.get("kept_notice_at", 0), timezone.utc)
        retries: dict[staff.StaffId, float] = {}
        with (mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "now", return_value=deadline),
              redirect_stderr(io.StringIO())):
            send.release_kept(worker.id, retries)
            send.release_kept(worker.id, retries)
        saved, = send.read_queue(send.queue_path(owner))
        self.assertEqual(saved["text"], body)
        self.assertFalse(send.active_kept(saved))
        self.assertNotIn(worker.id, send.restore_kept_notices())
        self.assertNotIn(worker.id, retries)
        self.assertFalse(any(cmd[:3] == ("agent", "prompt", pane) for cmd in world.commands))
        # pending() confirms delivery. Inspect the queue before the director accepts the result.
        director_queue = send.queue_path(send.staff_queue_key(self.fixture.parent.id))
        retained = "\n".join(row["text"] for row in send.read_queue(director_queue))
        self.assertEqual(retained.count(body), 1)
        rows = [send.as_dict(send.loads(line)) for line in (self.state / "log.jsonl").read_text().splitlines()]
        handoff, = [row for row in rows if row.get("kept_id") == entry.get("kept_id") and row.get("kept_event") == "handoff"]
        self.assertEqual((handoff["kept_event"], handoff["outcome"]), ("handoff", "kept"))
        self.assertIn("director", str(handoff["detail"]))

        with (mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "now", return_value=deadline) as clock,
              mock.patch.object(send, "hand_off_kept") as notice,
              redirect_stderr(io.StringIO())):
            send.resume_run_results(worker.id)
            send.release_kept(worker.id, retries)
            resumed, = send.read_queue(send.queue_path(owner))
            self.assertEqual(resumed.get("kept_receipt"), saved.get("kept_receipt"))
            self.assertGreater(retries[worker.id], deadline.timestamp())
            self.assertLessEqual(retries[worker.id], resumed.get("kept_notice_at", 0))
            clock.return_value = datetime.fromtimestamp(resumed.get("kept_notice_at", 0), timezone.utc)
            send.release_kept(worker.id, retries)
            self.assertNotIn(worker.id, retries)
            send.resume_run_results(worker.id)
            send.release_kept(worker.id, retries)
            world.locations[pane]["agent_status"] = "idle"
            clock.return_value = datetime.fromtimestamp(retries[worker.id], timezone.utc)
            send.release_kept(worker.id, retries)
            notice.assert_not_called()
        prompt, = [cmd[3] for cmd in world.commands if cmd[:3] == ("agent", "prompt", pane)]
        self.assertIn("Detached run: expired-run", prompt)
        source, = send.read_queue(send.queue_path(owner))
        self.assertEqual(source.get("worker_delivery"), "consumed")
        self.assertEqual(source.get("director_delivery"), "pending")
        self.assertNotIn(worker.id, retries)

        director = self.fixture.parent.id
        received: list[str] = []

        def receive(message: send.QueuedMessage, receipt: str) -> send.Result:
            self.assertEqual(message["to"], send.staff_queue_key(director))
            received.append(message["text"])
            return send.Result("sent", f"The director accepted {receipt}.")

        with (mock.patch.object(send, "now", return_value=clock.return_value),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "send_kept", receive)):
            send.release_kept(director, retries, ready=True)
        delivered, = received
        self.assertIn(body, delivered)
        self.assertFalse(send.read_queue(send.queue_path(owner)))
        self.assertEqual([cmd[3] for cmd in world.commands if cmd[:3] == ("agent", "prompt", pane)], [prompt])

        with (self.subTest(case="the result retry falls after the notice deadline"),
              mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(review_hold, "start_kept_delivery"),
              redirect_stderr(io.StringIO())):
            world.locations[pane]["agent_status"] = "unknown"
            send.queue_run_result(worker.id, "last-second", "Detached run: last-second")
            pending, = send.read_queue(send.queue_path(owner))
            due = datetime.fromtimestamp(pending.get("kept_notice_at", 0), timezone.utc)
            with mock.patch.object(send, "now", return_value=due - timedelta(seconds=1)) as clock:
                send.release_kept(worker.id, retries)
                self.assertEqual(retries[worker.id], due.timestamp())
                clock.return_value = due
                send.release_kept(worker.id, retries)
            parked, = send.read_queue(send.queue_path(owner))
            self.assertFalse(send.active_kept(parked))
            self.assertNotIn(worker.id, retries)

    def test_unavailable_workers_route_the_original_message_and_one_reason_to_the_holder(self) -> None:
        for state in ("blocked", "stopped", "closed", "unknown", "uncertain", "unknown-status"):
            with self.subTest(state=state):
                row = self.fixture.worker(state)
                pane = "w1:p" + str(10 + len(self.fixture.world.locations))
                if state != "closed":
                    self.fixture.world.add(row, pane, live=state != "stopped")
                if state == "blocked":
                    self.fixture.world.locations[pane]["agent_status"] = state
                elif state == "unknown-status":
                    self.fixture.world.locations[pane]["agent_status"] = "unknown"
                elif state == "unknown":
                    self.fixture.world.unknown[pane] = "process read unavailable"
                elif state == "uncertain":
                    self.fixture.world.locations[pane]["terminal_id"] = ""
                before = self.fixture.world.commands.copy()
                with redirect_stderr(io.StringIO()) as errors:
                    result = self.deliver(f"worker:unit/{state}", f"Original {state} message.")
                self.assertEqual(result.outcome, "queued", result.detail)
                retained = send.pending(f"staff:{self.fixture.parent.id}")
                self.assertIn(f"Worker {state}:", retained)
                self.assertIn(f"Original {state} message.", retained)
                self.assertEqual(self.fixture.world.commands, before)
                if state == "blocked":
                    self.assertIn("Worker blocked: worker is blocked", retained)
                elif state == "unknown":
                    notes = [line for line in errors.getvalue().splitlines() if "process read unavailable" in line]
                    self.assertEqual(len(notes), 1, errors.getvalue())
                    self.assertIn("process read unavailable", retained)
                elif state == "uncertain":
                    self.assertIn("terminal identity", retained)
                elif state == "unknown-status":
                    self.assertIn("Worker unknown-status: worker is unknown", retained)
                if state == "unknown":
                    del self.fixture.world.unknown[pane]

        with self.subTest(state="holder row unavailable"):
            row = self.fixture.worker("no-holder")
            with mock.patch.object(send, "_send") as fallback:
                result = send.deliver_worker_text(row, staff.StaffSnapshot(()), "Detached run: fixture",
                    sender="detached-runs", timeout=send.delivery_timeout())
            assert isinstance(result, send.Result)
            self.assertEqual(result.outcome, "failed")
            self.assertIn("worker holder is unavailable", result.detail)
            fallback.assert_not_called()


if __name__ == "__main__":
    _ = unittest.main()
