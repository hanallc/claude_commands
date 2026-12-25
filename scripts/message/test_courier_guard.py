"""Test that send.py stores and delivers nothing for a member with a transferred mailbox."""
from __future__ import annotations

import io
import json
import os
import shlex
import sys
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.agents import shutdown
from scripts.lib import process_start
from scripts.message import mailbox_guard, review_hold, send, sessions
from scripts.message.send_test_support import SendFixture, local_options, setUpModule as setUpModule
from scripts.message.test_review_hold import FakeProducerTimers, write_legacy_hold
from scripts.production import courier_index, staff
from scripts.production.staff_test_support import duty_holder_fixture, fixture_runtime_id

PROGRAM = "/fixture/cargo-courier"
MEMBER = staff.StaffId("recipient")
OWNER_KEY = send.staff_queue_key(MEMBER)
COURIER = "cargo-courier"
UNKNOWN = "other-program"
BODY = "Saved report."
NAME = "Recipient (recipient)"
RECEIPT = "0123456789abcdef0123456789abcdef"
WAKES = [[PROGRAM, "wake", "--mailbox", name] for name in ("staff-recipient", "session-recipient")]


class CourierGuardFixture(SendFixture):
    """A record in which each test can transfer a mailbox."""

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.wakes: list[list[str]] = []
        self.start_program: mock.Mock = mock.Mock()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ, {"STAFF_FILE": str(self.root / "staff.json")}))
        _ = self.enterContext(mock.patch.object(courier_index, "find_courier", return_value=PROGRAM))
        programs = self.enterContext(mock.patch.object(courier_index, "subprocess"))
        self.start_program = cast(mock.Mock, programs.Popen)
        self.start_program.side_effect = self.record_wake
        _ = self.enterContext(mock.patch.object(review_hold, "start_kept_delivery"))
        self.write_record()

    def record_wake(self, command: list[str], **options: object) -> None:
        self.assertTrue(options["start_new_session"])
        self.wakes.append(command)

    def write_record(self) -> None:
        rows = [row.to_json() for row in self.staff_rows.values()]
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 2, "rows": rows}))

    def set_mailbox(self, value: str = COURIER, identity: str = MEMBER) -> None:
        """Write the field as the staff authority will write it."""
        row = self.staff_rows[identity]
        self.staff_rows[identity] = replace(row, unknown_fields={**row.unknown_fields, "mailbox": value})
        self.write_record()

    def clear_mailbox(self) -> None:
        self.staff_rows[MEMBER] = replace(self.staff_rows[MEMBER], unknown_fields={})
        self.write_record()

    def saved(self, text: str = BODY) -> dict[Path, bytes]:
        """Return each file that has the text. The message log is not a mailbox."""
        found = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file() and path.name != "log.jsonl"}
        return {path: raw for path, raw in found.items() if text.encode() in raw}

    def add_reader(self, duty: staff.Duty = staff.Duty.MESSAGE_OWNER_NOTICES) -> staff.StaffId:
        """Give the duty to a new member."""
        reader = duty_holder_fixture(duty, duty.value)
        self.staff_rows[reader.id] = reader
        self.write_record()
        return reader.id

    def queued(self, identity: str) -> list[send.QueuedMessage]:
        path = send.queue_path(send.staff_queue_key(staff.StaffId(identity)))
        return send.read_queue(path) if path.exists() else []

    def take(self, identity: str) -> list[send.QueuedMessage]:
        """Return the messages of a queue and remove the queue."""
        found = self.queued(identity)
        send.queue_path(send.staff_queue_key(staff.StaffId(identity))).unlink(missing_ok=True)
        return found

    def outbox(self, identity: str = MEMBER) -> list[send.QueuedMessage]:
        """Return the messages that wait for cargo-courier."""
        return self.queued(send.outbox_identity(identity))

    def message(self) -> send.Message:
        return send.Message(OWNER_KEY, "fixture", "", BODY, None)

    def keep(self, identity: staff.StaffId = MEMBER) -> None:
        """Save one waiting message in the old mailbox."""
        key = send.staff_queue_key(identity)
        send.enqueue(replace(self.message(), to=key), "busy", send.now(), recipient=send.StableRecipient(key),
                     kept_after_busy=True)

    def send_report(self, *flags: str, to: str = "session:recipient") -> send.Result:
        with redirect_stderr(io.StringIO()):
            return send.send(local_options(["--to", to, "--from", "fixture", "--text", BODY, *flags]))

    def assert_refused(self, result: send.Result) -> None:
        self.assertEqual(result.outcome, "refused", result.detail)
        self.assertIn(NAME, result.detail)
        self.assertIn("transferred", result.detail)
        self.assertEqual(self.relayed, [])
        self.assertEqual(self.saved(), {})

    def assert_handed_over(self) -> None:
        """A new send starts cargo-courier one time and saves nothing in the old mailbox."""
        answer = "KEPT: saved\nSEND_ID: 0199\nSEND_STATE: saved\n"
        with mock.patch.object(send, "run", return_value=(0, answer, "")) as run:
            result = self.send_report()
        self.assertEqual(result.outcome, "kept", result.detail)
        run.assert_called_once()
        self.assertEqual(cast(list[str], run.call_args.args[0])[:4], [PROGRAM, "send", "--to", OWNER_KEY])
        self.assertEqual((self.relayed, self.saved()), ([], {}))

    def assert_left(self, saved: dict[Path, bytes], release: Callable[[], object]) -> None:
        """A release leaves the saved bytes and the timers, and starts one wake for each mailbox of the member."""
        self.assertTrue(saved)
        timers = self.root / "producer-timers"
        started = timers.read_bytes() if timers.exists() else b""
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
            _ = release()
        self.assertEqual(self.saved(), saved)
        self.assertEqual(self.relayed, [])
        self.assertEqual(self.wakes, WAKES)
        self.assertEqual(timers.read_bytes() if timers.exists() else b"", started)
        line, = errors.getvalue().splitlines()
        self.assertIn(f"{NAME}: the mailbox is transferred to cargo-courier", line)


class CourierGuardTests(CourierGuardFixture):
    def test_each_address_of_a_transferred_member_is_refused(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        for target in ("recipient", OWNER_KEY, "session:recipient", "codex:recipient", "session-recipient",
                       "director:recipient", f"uds:{self.root / 'recipient.sock'}"):
            with self.subTest(target=target), self.assertRaisesRegex(mailbox_guard.MailboxNotOwned, "transferred"):
                mailbox_guard.require_old_mailbox(target)
        for target in ("user", "session:id-1", "staff:id-1", "session:no-member", "uds:/fixture/no-member.sock"):
            with self.subTest(target=target):
                mailbox_guard.require_old_mailbox(target)

    def test_an_unknown_owner_is_refused_with_its_value(self) -> None:
        self.set_mailbox(UNKNOWN)
        with self.assertRaisesRegex(mailbox_guard.MailboxNotOwned, "unknown mailbox owner: 'other-program'"):
            mailbox_guard.require_old_mailbox(OWNER_KEY)
        self.assertEqual(send.release_producer_batch(review_hold.BatchRecipientKey(MEMBER)).outcome, "skipped")
        self.assertEqual(self.wakes, [])

    def test_a_record_that_gives_no_answer_stops_no_write(self) -> None:
        record = self.root / "staff.json"
        with mock.patch.object(staff, "local_snapshot", side_effect=staff.StaffUnreadable("damaged")) as load:
            mailbox_guard.require_old_mailbox(OWNER_KEY)
            load.assert_not_called()
            _ = record.write_text('{"mailbox"')
            mailbox_guard.require_old_mailbox(OWNER_KEY)
            load.assert_called_once()
            record.unlink()
            mailbox_guard.require_old_mailbox(OWNER_KEY)

    def test_each_writer_refuses_a_transferred_member(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        worker = self.staff_rows["id-1"]
        checkpoint = self.root / "checkpoint"

        def keep_group() -> None:
            _ = review_hold.keep_producer_message(review_hold.BatchRecipientKey(MEMBER),
                                                  review_hold.ReviewMessage("fixture", 0, BODY), urgent=False)

        def keep_unread() -> None:
            with mock.patch.object(send, "unread_peers", return_value=send.UnreadSearch([self.message()], {})):
                _ = send.keep_unread(MEMBER, staff.StaffId("gone"), [], checkpoint)

        def give_to_holder() -> None:
            with mock.patch.object(staff.StaffSnapshot, "parent_of", return_value=self.staff_rows[MEMBER]):
                _ = send.deliver_worker_text(worker, staff.snapshot(), BODY, sender="fixture", timeout=5, reason="offline")

        writers: dict[str, Callable[[], None]] = {
            "queue": self.keep,
            "group": keep_group,
            "unread": keep_unread,
            "switched inputs": lambda: send.keep_switched_inputs(MEMBER, [("input", BODY)]),
            "worker holder": give_to_holder,
        }
        for name, write in writers.items():
            with self.subTest(writer=name), self.assertRaisesRegex(mailbox_guard.MailboxNotOwned, "transferred"):
                write()
            self.assertEqual(self.saved(), {}, name)
        self.assertEqual(self.relayed, [])
        self.assert_handed_over()

    def test_a_relay_reply_stays_in_its_file(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        socket_address = f"uds:{self.root / 'recipient.sock'}"
        held = self.root / "unresolved-replies" / f"{RECEIPT}.jsonl"
        held.parent.mkdir()
        _ = held.write_text(json.dumps({
            "to": socket_address, "stable_recipient": "session:recipient", "from": "fixture", "summary": "", "text": BODY,
            "time": send.now().isoformat(), "key": None, "reason": "relay ended"}) + "\n")
        saved = self.saved()
        with redirect_stderr(io.StringIO()) as errors:
            send._recover_relay_replies(send.now(), sessions.read_registry())  # pyright: ignore[reportPrivateUsage]
        self.assertIn("transferred", errors.getvalue())
        self.assertEqual(self.saved(), saved)
        self.clear_mailbox()
        send._recover_relay_replies(send.now(), sessions.read_registry())  # pyright: ignore[reportPrivateUsage]
        self.assertFalse(held.exists())
        self.assertIn(BODY, send.pending("session:recipient"))

    def test_the_field_stops_a_write_that_waits_for_the_lock(self) -> None:
        locked = send.locked

        def transfer_then_lock() -> object:
            self.set_mailbox()
            return locked()

        with (mock.patch.object(send, "locked", side_effect=transfer_then_lock),
              self.assertRaisesRegex(mailbox_guard.MailboxNotOwned, "transferred")):
            self.keep()
        self.assertEqual(self.saved(), {})

    def test_the_field_stops_a_send_after_its_first_check(self) -> None:
        check = mailbox_guard.require_old_mailbox

        def transfer_after_check(*targets: staff.StaffRow | str) -> None:
            check(*targets)
            self.set_mailbox()

        cases: dict[str, Callable[[], object]] = {
            "direct": lambda: self.session("recipient", "Recipient"),
            "pause": self.pause_recipient,
            "group": self.producer_batch,
        }
        for name, prepare in cases.items():
            with self.subTest(write=name):
                _ = prepare()
                self.write_record()
                with mock.patch.object(mailbox_guard, "require_old_mailbox", side_effect=transfer_after_check):
                    self.assert_handed_over()
                self.clear_mailbox()

    def test_a_refused_send_waits_in_the_outbox(self) -> None:
        self.session("recipient", "Recipient")
        for name, flags in (("once", ["--key", "once", "--once-per-key"]),
                            ("repeat", ["--key", "repeat", "--repeat-minutes", "60"])):
            with self.subTest(key=name):
                self.set_mailbox()
                with mock.patch.object(send, "run", return_value=(2, "REFUSED: a reason\nSEND_ID: 0199\n", "")) as run:
                    # The outbox has the message, so a repeat makes no second copy.
                    self.assertEqual([self.send_report(*flags).outcome for _ in range(2)], ["kept", "skipped"])
                run.assert_called_once()
                self.assertEqual([entry["text"] for entry in self.take(send.outbox_identity(MEMBER))], [BODY])
                self.assertEqual((self.relayed, self.queued(MEMBER)), ([], []))
                self.clear_mailbox()

    def test_a_scan_delivers_to_the_ordinary_member(self) -> None:
        for identity in ("recipient", "id-1"):
            self.session(identity, identity)
            self.keep(staff.StaffId(identity))
        path = send.queue_path(OWNER_KEY)
        saved = path.read_bytes()
        self.set_mailbox()
        with redirect_stderr(io.StringIO()):
            _ = send.release_waiting_batches()
        delivery, = self.relayed
        self.assertEqual(delivery.to, f"uds:{self.root / 'id-1.sock'}")
        self.assertIn(BODY, delivery.text)
        self.assertEqual(path.read_bytes(), saved)

    def test_a_kept_release_leaves_the_queue(self) -> None:
        self.session("recipient", "Recipient")
        self.keep()
        self.set_mailbox()
        self.assert_left(self.saved(), lambda: self.assertEqual(send.main(["deliver-kept", MEMBER]), 0))
        self.assertIn(BODY, send.pending("session:recipient"))

    def test_a_producer_release_leaves_the_group(self) -> None:
        at = self.producer_batch()
        self.assertEqual(self.send_report().outcome, "kept")
        self.set_mailbox()
        self.assert_left(self.saved(), lambda: self.release_producer_batch(at + timedelta(minutes=2)))

    def test_a_scan_leaves_a_group_without_a_timer(self) -> None:
        at = self.producer_batch()
        self.assertEqual(self.send_report().outcome, "kept")
        timers = FakeProducerTimers(self.root)
        timer, = timers.active_callbacks()
        timers.stop(timer)
        self.set_mailbox()
        with mock.patch.object(send, "now", return_value=at + timedelta(minutes=2)):
            _ = send.release_waiting_batches()
        self.assertEqual(self.relayed, [])
        self.assertEqual(timers.active_callbacks(), [])
        self.assertTrue(self.saved())

    def test_a_director_release_leaves_the_group(self) -> None:
        at = self.director_batch()
        self.assertEqual(self.send_director(BODY).outcome, "kept")
        self.set_mailbox()
        under_lock = review_hold.release_marked_group
        assert under_lock is not None
        for release in (lambda: send.main(["release-director-batch", "recipient"]), lambda: under_lock("recipient")):
            self.wakes.clear()
            with mock.patch.object(send, "now", return_value=at + timedelta(hours=1)):
                self.assert_left(self.saved(), release)

    def test_an_old_review_release_leaves_the_file(self) -> None:
        self.session("recipient", "Recipient")
        report, _ = write_legacy_hold(review_hold.BatchRecipientKey(MEMBER).state_path, send.now().timestamp(), report_for=BODY)
        self.assertIn(BODY, report)
        self.set_mailbox()
        self.assert_left(self.saved(), lambda: send.main(["release-legacy-review", "recipient"]))

    def test_the_unread_recovery_gives_each_message_to_the_reader_one_time(self) -> None:
        self.set_mailbox()
        reader = self.add_reader()
        found = send.UnreadSearch([self.message()], {})
        with (mock.patch.object(send, "unread_peers", return_value=found), redirect_stderr(io.StringIO()),
              mock.patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive())):
            for _ in range(2):
                self.assertTrue(send.recover_unread(
                    MEMBER, ["deliver-kept", MEMBER, "--unread", fixture_runtime_id("previous")], [], self.root))
        notice, = self.queued(reader)
        self.assertIn(BODY, notice["text"])
        self.assertIn("The mailbox is transferred to cargo-courier", notice["text"])
        self.assertEqual(self.queued(MEMBER), [])

    def test_an_absent_program_gives_one_line(self) -> None:
        with (mock.patch.object(courier_index, "find_courier", side_effect=courier_index.CourierAbsent("no program")),
              redirect_stderr(io.StringIO()) as errors):
            courier_index.start_wake(self.root / "staff.json", ["staff-recipient", "session-recipient"])
        self.assertEqual(errors.getvalue(), "cargo-courier has no wake for staff-recipient, session-recipient: no program\n")

    def test_a_failed_wake_does_not_stop_the_other_wake(self) -> None:
        logs: list[str] = []

        def start(command: list[str], **options: object) -> None:
            logs.append(cast(io.TextIOWrapper, options["stderr"]).name)
            if command == WAKES[0]:
                raise OSError("no process")
            self.record_wake(command, **options)

        self.start_program.side_effect = start
        with redirect_stderr(io.StringIO()) as errors:
            courier_index.start_wake(self.root / "staff.json", ["staff-recipient", "session-recipient"])
        self.assertEqual(self.wakes, WAKES[1:])
        self.assertEqual(errors.getvalue(), "cargo-courier has no wake for staff-recipient: no process\n")
        self.assertEqual(logs, [str(self.root / courier_index.COURIER_LOG)] * 2)

    def test_a_run_result_waits_in_the_outbox(self) -> None:
        reader = self.add_reader()
        self.set_mailbox()
        log = "Log: /fixture/run.log"
        with redirect_stderr(io.StringIO()) as errors:
            for _ in range(2):
                send.queue_run_result(MEMBER, "fixture-run", f"{BODY}\n{log}", result_details=f"Result: exit 3\n{log}")
        result, = self.outbox()
        self.assertEqual((result["text"], errors.getvalue()), (f"Result: exit 3\n{BODY}\n{log}", ""))
        self.assertEqual((self.queued(MEMBER), self.queued(reader)), ([], []))

    def test_a_result_of_a_transferred_worker_goes_to_its_director(self) -> None:
        reader = self.add_reader()
        worker = replace(self.staff_rows["id-1"], kind="worker", parent=staff.ReportsTo(MEMBER))
        self.staff_rows[worker.id] = worker
        self.set_mailbox(identity=worker.id)
        log = "Log: /fixture/run.log"

        def finish(transferred: bool, after_stop: bool, run_stopped: bool) -> None:
            for _ in range(2):
                with redirect_stderr(io.StringIO()):
                    send.queue_run_result(worker.id, f"fixture-run-{transferred}-{after_stop}-{run_stopped}", f"{BODY}\n{log}",
                                          after_stop=after_stop, run_stopped=run_stopped,
                                          result_details=f"Result: exit 3\n{log}")

        for transferred in (False, True):
            if transferred:
                self.set_mailbox()
            for after_stop, run_stopped in ((True, False), (False, False), (False, True), (True, True)):
                director = send.outbox_identity(MEMBER) if transferred else MEMBER
                receiver, other = (reader, director) if run_stopped else (director, reader)
                with self.subTest(transferred_director=transferred, after_stop=after_stop, run_stopped=run_stopped):
                    finish(transferred, after_stop, run_stopped)
                    notice, = self.take(receiver)
                    self.assertTrue(notice["text"].endswith(f"\nResult: exit 3\n{BODY}\n{log}"), notice["text"])
                    self.assertEqual((self.queued(other), self.queued(worker.id), self.outbox(worker.id)), ([], [], []))

    def test_an_undeliverable_group_of_a_transferred_author_settles(self) -> None:
        self.session("fixture", "fixture")
        reader = self.add_reader()
        del self.staff_rows[MEMBER]
        self.set_mailbox(identity="fixture")
        key = review_hold.BatchRecipientKey.director("recipient")
        _ = review_hold.keep_producer_message(
            key, review_hold.DirectorReviewMessage("fixture", 1, BODY, "session:fixture", sender_staff_id=staff.StaffId("fixture")),
            urgent=False, wait=review_hold.BatchWait.DIRECTOR,
            generation=review_hold.DirectorBatchGeneration(12345678, "original process"), director_owner=MEMBER)
        outcomes: list[str] = []
        for _ in range(2):
            with (mock.patch.object(process_start, "process_start", return_value=process_start.Gone()),
                  mock.patch.object(send, "run") as run, redirect_stderr(io.StringIO())):
                outcomes.append(send.release_director_batch("recipient", force=True).outcome)
            run.assert_not_called()
            notice, = self.outbox("fixture")
            self.assertIn("Your grouped message is undeliverable.", notice["text"])
            self.assertFalse(review_hold.has_producer_batch(key))
        self.assertEqual(outcomes, ["failed", "skipped"])
        self.assertEqual((self.queued("fixture"), self.queued(reader), self.relayed), ([], [], []))

    def test_an_archived_group_gives_each_author_its_notice(self) -> None:
        at = self.producer_batch()
        reader = self.add_reader()
        self.staff_rows["later"] = replace(self.staff_rows["id-1"], id=staff.StaffId("later"), name="later",
                                           current_session=staff.StaffId("later"))
        self.set_mailbox(identity="id-1")
        key = review_hold.BatchRecipientKey(MEMBER)

        def keep(author: str, text: str) -> None:
            _ = review_hold.keep_producer_message(key, review_hold.DirectorReviewMessage(
                author, at.timestamp(), text, f"session:{author}", sender_staff_id=staff.StaffId(author)), urgent=False)

        def release(when: datetime) -> str:
            with mock.patch.object(send, "now", return_value=when), redirect_stderr(io.StringIO()) as errors:
                _ = send.release_producer_batch(key)
            return errors.getvalue()

        keep("id-1", "First report.")
        keep("later", "Second report.")
        with mock.patch.object(send, "send", return_value=send.ProducerCopiesExhausted("pending", "no receipt")):
            errors = release(at + timedelta(minutes=2))
        self.assertEqual(errors, "")
        self.assertEqual((review_hold.reservation_snapshot(key).reservations, self.queued("id-1"), self.queued(reader)), ((), [], []))
        copy, = self.outbox("id-1")
        self.assertIn("First report.", copy["text"])
        notice, = self.queued("later")
        self.assertIn("Second report.", notice["text"])
        self.assertNotIn("First report.", notice["text"])
        keep("later", "Third report.")
        _ = release(at + timedelta(minutes=4))
        delivery, = self.relayed
        self.assertIn("Third report.", self.batch_text(delivery))

    def test_a_socket_queue_stays_in_its_file(self) -> None:
        _ = self.pause_recipient()
        paused = self.staff_rows[MEMBER]
        address = f"uds:{self.root / 'recipient.sock'}"
        for name, row, age in (("paused", paused, 0), ("not paused", replace(paused, paused=staff.Active()), 0),
                               ("old", replace(paused, paused=staff.Active()), 48)):
            with self.subTest(member=name):
                self.staff_rows[MEMBER] = row
                path = self.socket_queue(address, (send.now() - timedelta(hours=age), BODY), conversation="recipient")
                self.set_mailbox()
                saved = self.saved()
                code, lines = self.drain()
                line, = lines
                self.assertIn(f"{path}: {NAME}: the mailbox is transferred to cargo-courier; left in place", line)
                self.assertEqual((code, self.saved(), self.relayed), (0, saved, []))
        self.staff_rows[MEMBER] = replace(paused, paused=staff.Active())
        path = self.socket_queue(address, (send.now(), BODY), conversation="recipient")
        self.clear_mailbox()
        self.assertEqual(self.drain()[0], 0)
        self.assertEqual((len(self.relayed), path.exists()), (1, False))

    def test_a_reply_to_a_live_relay_stays_in_its_file(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        address = self.relay_record(os.getpid(), "recipient", stale=True)
        held = self.root / "unresolved-replies" / f"{RECEIPT}.jsonl"
        held.parent.mkdir()
        _ = held.write_text(json.dumps({
            "to": address, "relay_sender": "recipient", "from": "fixture", "summary": "", "text": BODY,
            "time": send.now().isoformat(), "key": None, "reason": "relay ended"}) + "\n")
        saved = self.saved()
        with redirect_stderr(io.StringIO()) as errors:
            send._recover_relay_replies(send.now(), sessions.read_registry())  # pyright: ignore[reportPrivateUsage]
        self.assertIn("transferred", errors.getvalue())
        self.assertEqual((self.saved(), self.relayed), (saved, []))
        self.clear_mailbox()
        send._recover_relay_replies(send.now(), sessions.read_registry())  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(([message.to for message in self.relayed], held.exists()), ([address], False))

    def waiting_entry(self, author: str) -> send.QueuedMessage:
        """Save one late message for an ordinary member."""
        key = send.staff_queue_key(staff.StaffId("id-1"))
        path = send.queue_path(key)
        path.unlink(missing_ok=True)
        native = author.removeprefix("session:")
        stamp = send.ClaudeSender(native) if native != author else send.UnavailableSender()
        message = send.Message(key, author, "", BODY, None, stamp=stamp)
        send.enqueue(message, "busy", send.now() - timedelta(days=1), recipient=send.StableRecipient(key), kept_after_busy=True)
        entry, = send.read_queue(path)
        return entry

    def test_a_notice_for_a_transferred_author_waits_in_the_outbox(self) -> None:
        self.session("recipient", "Recipient")
        reader = self.add_reader()
        self.set_mailbox()
        cases: dict[str, Callable[[send.QueuedMessage], object]] = {
            "late": lambda entry: send.report_late_kept(self.staff_rows["id-1"], [entry]),
            "undeliverable": lambda entry: send.queue_delivery_notice(entry, staff.snapshot(), "no longer exists"),
        }
        for name, report in cases.items():
            with self.subTest(notice=name):
                entry = self.waiting_entry("session:recipient")
                with redirect_stderr(io.StringIO()) as errors:
                    for _ in range(2):
                        _ = report(entry)
                self.assertEqual(errors.getvalue(), "")
                notice, = self.take(send.outbox_identity(MEMBER))
                self.assertIn(BODY, notice["text"])
        self.assertEqual((self.queued(MEMBER), self.queued(reader), self.relayed), ([], [], []))

    def test_a_late_message_of_a_transferred_member_gives_no_notice(self) -> None:
        reader = self.add_reader()
        with mock.patch.object(send, "now", return_value=send.now() - timedelta(days=1)):
            self.keep()
        self.set_mailbox()
        saved = self.saved()
        self.assertIsNone(send.check_kept_notices(send.kept_member(MEMBER)))
        self.assertEqual((self.saved(), self.queued(reader)), (saved, []))

    def test_a_transferred_holder_reads_its_notices(self) -> None:
        holder, second = self.add_reader(), self.add_reader(staff.Duty.UNROUTED_ALERTS)
        self.set_mailbox(identity=holder)
        snapshot = staff.snapshot()
        self.assertEqual(send.message_notice_holder(snapshot).id, holder)
        other = send.second_notice_reader(snapshot, OWNER_KEY)
        self.assertIsNotNone(other)
        self.assertEqual(other and other.id, second)
        other = send.second_notice_reader(snapshot, send.staff_queue_key(second))
        self.assertEqual(other and other.id, holder)
        entry = self.waiting_entry("unlisted")
        notices: dict[str, Callable[[], object]] = {
            "undeliverable": lambda: send.queue_delivery_notice(entry, snapshot, "no longer exists"),
            "unowned group": lambda: shutdown.report_unowned_group(
                "session:gone", RECEIPT, BODY, self.root / "group.json", snapshot),
        }
        for name, report in notices.items():
            with self.subTest(notice=name), redirect_stderr(io.StringIO()):
                for _ in range(2):
                    _ = report()
                notice, = self.take(send.outbox_identity(holder))
                self.assertIn(BODY, notice["text"])
        self.assertEqual((self.queued(holder), self.queued(second)), ([], []))
        for identity in (holder, second):
            self.set_mailbox(UNKNOWN, identity)
        with redirect_stderr(io.StringIO()):
            kept = send.keep_for_reader(OWNER_KEY, "fixture", BODY, "Offline.", RECEIPT, staff.snapshot(),
                                        context=send.OrdinaryMessage.ORDINARY)
        self.assertIn("Archived the message in", kept.detail)
        self.assertEqual((self.queued(holder), self.queued(second), len(self.queued(send.PENDING_READER))), ([], [], 1))

    def test_a_result_for_a_transferred_director_stays_in_its_queue(self) -> None:
        worker = replace(self.staff_rows["id-1"], kind="worker", parent=staff.ReportsTo(MEMBER))
        self.staff_rows[worker.id] = worker
        self.write_record()
        send.queue_run_result(worker.id, "fixture-run", BODY)
        entry, = self.queued(worker.id)
        self.set_mailbox()
        with redirect_stderr(io.StringIO()) as errors:
            send.queue_result_staff_error(entry, staff.StaffUnreadable("no answer"))
        self.assertIn(f"no result queued: recipient ({MEMBER}): the mailbox is transferred", errors.getvalue())
        kept, = self.queued(worker.id)
        self.assertEqual((kept["text"], kept["reason"], self.queued(MEMBER)), (BODY, send.RUN_RESULT, []))

    def answer_as_peer(self, command: list[str], text: str, _timeout: float) -> tuple[int, str, str]:
        """Run the receiver of another machine in its own state folder."""
        arguments = shlex.split(command[-1])[2:]
        if arguments != ["receive-parked"]:
            arguments += ["--text", text]
        with (mock.patch.dict(os.environ, {"SSH_CONNECTION": "fixture"}),
              mock.patch.object(send, "machine", return_value="mac"),
              mock.patch.object(send, "STATE", self.root / "peer-state"),
              mock.patch.object(sys, "stdin", io.StringIO(text)),
              redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as errors):
            code = send.main(arguments)
        return code, out.getvalue(), errors.getvalue()

    def assert_peer_saved_nothing(self) -> None:
        peer = self.root / "peer-state"
        self.assertFalse((peer / "queue").exists())
        self.assertFalse((peer / "keys.json").exists())
        self.assertFalse(any(path.is_relative_to(peer) for path in self.saved()))

    def test_a_forwarded_send_is_refused_before_the_peer_saves_it(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        for flags in ([], ["--key", "once", "--once-per-key"]):
            with self.subTest(flags=flags):
                options = send.parse(["--machine", "mac", "--to", "session:recipient", "--from", "fixture", "--text", BODY,
                                      *flags])
                message = send.Message("session:recipient", "fixture", "", BODY, options.key, once_per_key=options.once_per_key)
                with mock.patch.object(send, "run", side_effect=self.answer_as_peer) as ssh:
                    result = send.remote(message, "mac", options)
                ssh.assert_called_once()
                self.assertIsInstance(result, send.MailboxRefused)
                self.assert_refused(result)
                self.assert_peer_saved_nothing()

    def test_the_sending_machine_keeps_a_waiting_row(self) -> None:
        self.session("recipient", "Recipient")
        self.session("origin", "origin")
        self.write_record()
        options = send.parse(["--machine", "mac", "--to", "session:recipient", "--from", "session:origin", "--text", BODY])
        message = send.Message("session:recipient", "session:origin", "", BODY, None)
        with (mock.patch.object(send, "run", return_value=(255, "", "connection refused")),
              mock.patch.object(review_hold, "start_kept_delivery") as start):
            self.assertEqual(send.remote(message, "mac", options).outcome, "kept")
        identity = cast(staff.StaffId, start.call_args.args[0])

        def transfer_then_answer(command: list[str], text: str, timeout: float) -> tuple[int, str, str]:
            self.set_mailbox()
            return self.answer_as_peer(command, text, timeout)

        with (mock.patch.object(send, "run", side_effect=transfer_then_answer) as ssh, redirect_stderr(io.StringIO())):
            send.release_kept(identity, {}, ready=True)
        ssh.assert_called_once()
        self.assertEqual(self.relayed, [])
        entry, = send.read_queue(send.queue_path(identity))
        self.assertEqual(entry["text"], BODY)
        self.assert_peer_saved_nothing()

    def test_a_parked_message_is_refused_before_the_peer_saves_it(self) -> None:
        self.set_mailbox()
        entry = json.dumps({"to": OWNER_KEY, "stable_recipient": "peer:" + RECEIPT, "peer_host": "mac", "kept_id": RECEIPT,
                            "from": "fixture", "summary": "", "text": BODY, "time": send.now().isoformat(), "key": None,
                            "reason": "offline"})
        code, out, _ = self.answer_as_peer(["send.py . receive-parked"], entry, 5)
        self.assertEqual(code, send.EXIT["refused"])
        self.assertTrue(out.startswith("REFUSED parked message: recipient (recipient)"), out)
        self.assertIn("transferred", out)
        self.assert_peer_saved_nothing()
        self.clear_mailbox()
        self.assertEqual(self.answer_as_peer(["send.py . receive-parked"], entry, 5)[0], 0)
