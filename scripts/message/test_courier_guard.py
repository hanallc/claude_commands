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
from datetime import timedelta
from pathlib import Path
from typing import cast, override
from unittest import mock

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


class CourierGuardTests(SendFixture):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.wakes: list[list[str]] = []

    @override
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ, {"STAFF_FILE": str(self.root / "staff.json")}))
        _ = self.enterContext(mock.patch.object(courier_index, "find_courier", return_value=PROGRAM))
        programs = self.enterContext(mock.patch.object(courier_index, "subprocess"))
        cast(mock.Mock, programs.Popen).side_effect = self.record_wake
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

    def assert_left(self, saved: dict[Path, bytes], release: Callable[[], object]) -> None:
        """A release leaves the saved bytes and the timers, and starts one wake."""
        self.assertTrue(saved)
        timers = self.root / "producer-timers"
        started = timers.read_bytes() if timers.exists() else b""
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
            _ = release()
        self.assertEqual(self.saved(), saved)
        self.assertEqual(self.relayed, [])
        self.assertEqual(self.wakes, [[PROGRAM, "wake", "--mailbox", "staff-recipient"]])
        self.assertEqual(timers.read_bytes() if timers.exists() else b"", started)
        line, = errors.getvalue().splitlines()
        self.assertIn(f"{NAME}: the mailbox is transferred to cargo-courier", line)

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
        self.assert_refused(self.send_report())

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
                    self.assert_refused(self.send_report())
                self.clear_mailbox()

    def test_a_refused_send_leaves_its_key_free(self) -> None:
        self.session("recipient", "Recipient")
        for name, flags in (("once", ["--key", "once", "--once-per-key"]),
                            ("repeat", ["--key", "repeat", "--repeat-minutes", "60"])):
            with self.subTest(key=name):
                self.relayed.clear()
                saved = self.saved()
                self.set_mailbox()
                self.assertEqual(self.send_report(*flags).outcome, "refused")
                self.assertEqual(self.relayed, [])
                self.assertEqual(self.saved(), saved)
                self.clear_mailbox()
                self.assertEqual(self.send_report(*flags).outcome, "sent")
                self.assertEqual(len(self.relayed), 1)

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

    def test_the_unread_recovery_ends_without_a_search(self) -> None:
        self.set_mailbox()
        with (mock.patch.object(send, "unread_peers") as search, redirect_stderr(io.StringIO())):
            self.assertTrue(send.recover_unread(MEMBER, ["deliver-kept", MEMBER, "--unread", fixture_runtime_id("previous")],
                                                [], self.root))
        search.assert_not_called()

    def test_an_absent_program_gives_one_line(self) -> None:
        with (mock.patch.object(courier_index, "find_courier", side_effect=courier_index.CourierAbsent("no program")),
              redirect_stderr(io.StringIO()) as errors):
            courier_index.start_wake(MEMBER)
        self.assertEqual(errors.getvalue(), "cargo-courier has no wake for staff-recipient: no program\n")

    def test_a_run_result_goes_to_the_reader(self) -> None:
        reader = duty_holder_fixture(staff.Duty.MESSAGE_OWNER_NOTICES)
        self.staff_rows[reader.id] = reader
        self.set_mailbox()
        with redirect_stderr(io.StringIO()) as errors:
            send.queue_run_result(MEMBER, "fixture-run", BODY)
        self.assertIn("transferred", errors.getvalue())
        self.assertFalse(send.queue_path(OWNER_KEY).exists())
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertIn(BODY, notice["text"])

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
