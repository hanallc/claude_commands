"""Test message recovery."""

from __future__ import annotations

from scripts.lib.groups_file_test_support import fixture_groups_file
from scripts.lint.memory_test_support import write_config_fixture
import io
import errno
import json
import os
import runpy
import subprocess
import time
import unittest
from collections.abc import Callable, Generator, Iterator
from contextlib import AbstractContextManager, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import final, BinaryIO, cast
from unittest import mock
from scripts.lib import atomic_file, file_lock
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.stop_injection_test_support import stop_in_child
from scripts.message import review_hold, send
from scripts.lib import conf, operation_deadline, process_start, models_registry, transcripts
from scripts.production import staff
from scripts.message import postmaster
from scripts.message.test_review_hold import FakeProducerTimers
from scripts.message import codex_daemon
from scripts.message import roster
from scripts.message import sessions
from scripts.accounts import accounts
from scripts.agents import shutdown
from scripts.production.staff_test_support import fixture_runtime_id
from scripts.message.send_test_support import (
    INIT, REAL_RELAY, REAL_STAFF_AUTHORITY, STAND_IN, SendFixture, answer, call, local_options, stream,
    setUpModule as setUpModule,
)


@final
class SendTests(SendFixture):
    def test_an_unreadable_group_archive_skips_only_its_queue_row(self) -> None:
        self.check_director_mailbox_archive("read")

    def test_a_group_archive_lookup_error_skips_only_its_queue_row(self) -> None:
        self.check_director_mailbox_archive("lookup")

    def test_a_malformed_group_archive_skips_only_its_queue_row(self) -> None:
        self.check_director_mailbox_archive("malformed")

    def test_a_nested_group_archive_skips_only_its_queue_row(self) -> None:
        self.check_director_mailbox_archive("nested")

    def test_an_unreadable_archive_folder_does_not_block_another_group(self) -> None:
        self.check_director_mailbox_archive("unrelated")

    def test_once_receipt_does_not_confirm_an_expired_group_after_a_queue_error(self) -> None:
        _, key, batch, _, address = self.prepare_expired_director_queue()
        for saved_claim in (True, False):
            with self.subTest(saved_claim=saved_claim):
                if not saved_claim:
                    with send.key_states() as states:
                        _ = states.pop(batch.receipt)
                saved_keys = (send.STATE / "keys.json").read_bytes()
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(send.main(["once-receipt", batch.receipt]), send.EXIT["pending"])
                self.assertEqual(output.getvalue().splitlines(), ["PENDING: no durable acceptance receipt"])
                self.assertFalse(send.once_accepted(batch.receipt))
                self.assertEqual((send.STATE / "keys.json").read_bytes(), saved_keys)
                self.assertEqual(review_hold.reserved_batch(key), batch)
                self.assertEqual([entry["key"] for entry in send.read_queue(send.queue_path(address))], [batch.receipt])

    def test_a_marked_archive_blocks_recovery_when_the_reservation_is_unreadable(self) -> None:
        at, key, batch, _, address = self.prepare_expired_director_queue()
        with send.key_states() as states:
            _ = states.pop(batch.receipt)
        read_text = Path.read_text

        def read(path: Path, encoding: str | None = None, errors: str | None = None,
                 newline: str | None = None) -> str:
            if path == key.state_path:
                raise OSError(errno.EIO, "Reservation read failed")
            return read_text(path, encoding=encoding, errors=errors, newline=newline)

        with mock.patch.object(Path, "read_text", autospec=True, side_effect=read):
            self.check_expired_director_recovery(batch.receipt, address, at)

    def test_an_archive_stat_error_blocks_only_the_group_with_unknown_ownership(self) -> None:
        at, key, batch, archive, address = self.prepare_expired_director_queue()
        producer_key = review_hold.BatchRecipientKey("other-producer")
        _ = review_hold.keep_producer_message(producer_key,
            review_hold.ReviewMessage("fixture", at.timestamp(), "Other message."), urgent=False)
        producer = review_hold.reserve_producer_batch(producer_key, at.timestamp(), force=True)
        assert isinstance(producer, review_hold.ReservedMessageBatch)
        send.enqueue(send.Message(address, "fixture", "Other message", "Other message.", producer.receipt,
                                   sent_header="", once_per_key=True), "Fixture queue entry", at, director_group=True)
        read_text, stat = Path.read_text, Path.stat

        def read(path: Path, encoding: str | None = None, errors: str | None = None,
                 newline: str | None = None) -> str:
            if path == key.state_path:
                raise FileNotFoundError(errno.ENOENT, "The reservation is missing")
            if path == send.STATE / "keys.json":
                raise OSError(errno.EIO, "Fixture state read failed")
            return read_text(path, encoding=encoding, errors=errors, newline=newline)

        def read_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if path.parent == archive.parent:
                raise OSError(errno.EIO, "Archive lookup failed")
            return stat(path, follow_symlinks=follow_symlinks)

        with (mock.patch.object(Path, "read_text", autospec=True, side_effect=read),
              mock.patch.object(Path, "stat", autospec=True, side_effect=read_stat)):
            with redirect_stdout(io.StringIO()):
                with self.subTest(group="unknown"):
                    self.assertEqual(send.main(["once-receipt", batch.receipt]), send.EXIT["pending"])
                with self.subTest(group="producer"):
                    self.assertEqual(send.main(["once-receipt", producer.receipt]), send.EXIT["skipped"])
            delivered = send.pending(address)
        self.assertIn("Other message.", delivered)
        self.assertNotIn("Original report.", delivered)
        self.assertEqual([entry["key"] for entry in send.read_queue(send.queue_path(address))], [batch.receipt])

    def test_a_settled_producer_row_drains_after_an_archive_read_fault(self) -> None:
        at = self.producer_batch()
        key = review_hold.BatchRecipientKey(str(self.staff_rows["recipient"].id))
        self.assertEqual(self.send_producer("Producer report.").outcome, "kept")
        batch = review_hold.reserve_producer_batch(key, at.timestamp(), force=True)
        assert isinstance(batch, review_hold.ReservedMessageBatch)
        address = send.staff_queue_key(self.staff_rows["recipient"].id)
        entry = send.Message(address, "fixture", "Grouped messages", "Producer report.", batch.receipt,
                             sent_header="", once_per_key=True)
        send.enqueue(entry, "Fixture queue entry", at, director_group=True)
        path = review_hold.BatchRecipientKey.director("other").state_path
        path.touch()
        archive = path.with_suffix(".undeliverable")
        archive.mkdir()
        read_text, iterdir, stat = Path.read_text, Path.iterdir, Path.stat

        def read(record: Path, encoding: str | None = None, errors: str | None = None,
                 newline: str | None = None) -> str:
            if record == path:
                raise OSError(errno.EIO, "Reservation read failed")
            return read_text(record, encoding=encoding, errors=errors, newline=newline)

        def records(directory: Path) -> Iterator[Path]:
            return iter(sorted(iterdir(directory), key=lambda record: record != path))

        def read_stat(record: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if record.parent == archive:
                raise OSError(errno.EIO, "Archive lookup failed")
            return stat(record, follow_symlinks=follow_symlinks)

        with mock.patch.object(Path, "stat", autospec=True, side_effect=read_stat):
            with (mock.patch.object(Path, "read_text", autospec=True, side_effect=read),
                  mock.patch.object(Path, "iterdir", autospec=True, side_effect=records)):
                self.assertTrue(send.recover_once(batch.receipt))
            path.unlink()
            review_hold.settle_producer_batch(key, batch, at.timestamp(), review_hold.BatchSettlement.ACCEPTED)
            self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY)
            self.assertEqual(send.pending(address), "")
            self.assertEqual([row["key"] for row in send.read_queue(send.queue_path(address))], [batch.receipt])
            with redirect_stdout(io.StringIO()):
                self.assertEqual(send.main(["once-receipt", batch.receipt]), send.EXIT["pending"])
        self.assertEqual(send.pending(address).count("Producer report."), 1)
        self.assertEqual(send.pending(address), "")
        self.assertFalse(send.queue_path(address).exists())

    def test_saved_director_expiry_blocks_recovery_after_an_archive_write_fails(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at)
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        address = send.staff_queue_key(self.staff_rows["recipient"].id)

        def write(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if path == archive:
                entry = send.Message(address, "send.py", "Grouped messages", "Original report.", batch.receipt,
                                     sent_header="", once_per_key=True, review_batch=True)
                send.enqueue(entry, "Fixture queue entry", at, director_group=True)
                raise OSError(errno.EIO, "Archive write failed")
            write_text_atomic(path, text, new_file_mode=new_file_mode)

        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              mock.patch.object(send, "write_atomic", side_effect=write)):
            result = send.release_director_batch("recipient", force=True)
        self.assertIn("Archive write failed", result.detail)
        self.assertFalse(archive.exists())
        self.assertEqual(review_hold.reserved_batch(key), batch)
        self.assertEqual(self.relayed, [])
        self.check_expired_director_recovery(batch.receipt, address, at)

    def test_director_group_settles_a_receipt_before_reading_a_malformed_queue(self) -> None:
        self.check_director_limit_with_malformed_queue(receipt_found=True)

    def test_director_group_reports_a_miss_before_reading_a_malformed_queue(self) -> None:
        self.check_director_limit_with_malformed_queue(receipt_found=False)

    def test_director_group_recovers_a_receipt_only_when_the_archive_is_missing(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at)
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        address = send.staff_queue_key(self.staff_rows["recipient"].id)
        expired = send.Message(address, "send.py", "Grouped messages", "Original report.", batch.receipt,
                               sent_header="", once_per_key=True, review_batch=True)
        send.enqueue(expired, "Fixture queue entry", at, director_group=True)
        read_text = Path.read_text
        exists = Path.exists

        def read(path: Path, encoding: str | None = None, errors: str | None = None,
                 newline: str | None = None) -> str:
            if path == archive:
                raise OSError(errno.EIO, "Archive read failed")
            return read_text(path, encoding=encoding, errors=errors, newline=newline)

        def hidden(path: Path, *, follow_symlinks: bool = True) -> bool:
            return path != archive and exists(path, follow_symlinks=follow_symlinks)

        with (mock.patch.object(Path, "read_text", autospec=True, side_effect=read),
              mock.patch.object(Path, "exists", autospec=True, side_effect=hidden),
              mock.patch.object(send, "director_batch_receipt", wraps=send.director_batch_receipt) as recovery):
            result = send.release_director_batch("recipient", force=True)
            recovery.assert_not_called()
        self.assertIn("Archive read failed", result.detail)
        self.assertEqual(review_hold.reserved_batch(key), batch)
        self.assertFalse(send.once_accepted(batch.receipt))
        self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")
        self.assertTrue(send.once_accepted(batch.receipt))
        self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY)

    def test_unreadable_legacy_hold_does_not_block_a_director_receipt(self) -> None:
        key = review_hold.BatchRecipientKey.director("recipient")
        receipt = "producer-batch:director-group"
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(receipt)
        archive.parent.mkdir(parents=True)
        record: dict[str, object] = {
            "id": "director-group", "reason": "Fixture archive", "messages": [], "relay_limit_reached": False,
        }
        _ = archive.write_text(json.dumps(record), encoding="utf-8")
        hold = review_hold.LegacyReviewHoldKey("unrelated").state_path
        hold.parent.mkdir(parents=True)
        _ = hold.write_text("{invalid", encoding="utf-8")
        send.record_once(receipt)

        self.assertTrue(send.recover_once(receipt))
        record["relay_limit_reached"] = True
        _ = archive.write_text(json.dumps(record), encoding="utf-8")
        self.assertFalse(send.recover_once(receipt))

    def test_director_group_uses_the_scan_timeout_for_its_report(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at)
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)

        def timeout() -> float:
            if archive.exists():
                raise conf.Unusable("Fixture timeout became unreadable after the mark")
            return 40

        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              mock.patch.object(send, "delivery_timeout", side_effect=timeout) as read_timeout,
              redirect_stderr(io.StringIO())):
            result = send.release_director_batch("recipient", force=True)
        read_timeout.assert_called_once()
        self.assertIn(f"Group {batch.id} is undeliverable.", result.detail)
        self.assertEqual([entry["detail"] for entry in self.log() if entry.get("key") == batch.receipt],
                         [result.detail])
        notice, = self.relayed
        self.assertIn(str(archive), notice.text)
        self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY)

    def test_director_group_skips_a_malformed_legacy_sender_id(self) -> None:
        at = self.director_batch()
        key = review_hold.BatchRecipientKey.director("recipient")
        self.session("second-sender", "Second sender")
        with mock.patch.object(staff, "runtime_id", return_value="second-sender"):
            self.assertEqual(self.send_director("Second report.").outcome, "kept")
        _ = review_hold.keep_producer_message(key,
            review_hold.ReviewMessage("Legacy sender", at.timestamp(), "Legacy report.", "session:bad id"),
            urgent=False, wait=review_hold.BatchWait.DIRECTOR,
            generation=review_hold.director_batch_generation(key), director_owner=review_hold.director_batch_owner(key))
        _, batch, _ = self.pending_director_group(at)
        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              redirect_stderr(io.StringIO())):
            result = send.release_director_batch("recipient", force=True)
        self.assertIn(f"Group {batch.id} is undeliverable.", result.detail)
        self.assertEqual([notice.key for notice in self.relayed],
                         [f"{batch.receipt}:undeliverable:staff:{sender}" for sender in ("fixture", "second-sender")])
        self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY)

    def test_director_group_skips_the_report_if_archive_sync_fails_after_replacement(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at)
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        sync_folder = atomic_file.sync_folder

        def sync(folder: Path) -> None:
            if folder == archive.parent and archive.is_file():
                raise OSError(errno.EIO, "Fixture archive directory sync failed")
            sync_folder(folder)

        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              redirect_stderr(io.StringIO()) as errors):
            with mock.patch.object(atomic_file, "sync_folder", side_effect=sync):
                result = send.release_director_batch("recipient", force=True)
            self.assertIn("new content visible; durability unconfirmed", result.detail)
            saved = send.as_dict(send.loads(archive.read_text()))
            self.assertIs(saved.get("relay_limit_reached"), True)
            self.assertNotIn("reported", saved)
            self.assertEqual(review_hold.reserved_batch(key), batch)
            retry = send.release_director_batch("recipient", force=True)
        self.assertEqual(retry.detail, "the archived group is settled")
        self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY)
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(self.relayed, [])
        self.assertFalse(any(entry.get("key") == batch.receipt for entry in self.log()))

    def test_director_group_settles_after_a_notice_uses_the_deadline(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at)
        real_monotonic = time.monotonic
        elapsed = 0.0
        send_notice = send.send

        def notify(options: send.Options) -> send.Result:
            nonlocal elapsed
            result = send_notice(options)
            elapsed += operation_deadline.remaining() + 0.01
            return result

        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              mock.patch.object(time, "monotonic", side_effect=lambda: real_monotonic() + elapsed),
              mock.patch.object(send, "send", side_effect=notify) as notice,
              operation_deadline.within(real_monotonic() + 40)):
            result = send.release_director_batch("recipient", force=True)
        notice.assert_called_once()
        self.assertIn(f"Group {batch.id} is undeliverable.", result.detail)
        self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY)
        delivered, = self.relayed
        self.assertEqual(delivered.key, f"{batch.receipt}:undeliverable:staff:fixture")

    def test_director_group_notifies_the_second_sender_after_the_first_notice_fails(self) -> None:
        at = self.director_batch()
        self.session("second-sender", "Second sender")
        with mock.patch.object(staff, "runtime_id", return_value="second-sender"):
            self.assertEqual(self.send_director("A report from the second sender.").outcome, "kept")
        key, batch, _ = self.pending_director_group(at, owner_alive=True, ready=True)
        first = f"{batch.receipt}:undeliverable:staff:fixture"
        second = f"{batch.receipt}:undeliverable:staff:second-sender"
        send_notice = send.send
        first_failure = mock.Mock(side_effect=PermissionError("Fixture notice lock failed"))

        def notify(options: send.Options) -> send.Result:
            if options.key == first:
                first_failure()
            return send_notice(options)

        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              mock.patch.object(send, "send", side_effect=notify)):
            result = send.release_director_batch("recipient", force=True)
        first_failure.assert_called_once()
        self.assertIn(f"Group {batch.id} is undeliverable.", result.detail)
        self.assertEqual([notice.key for notice in self.relayed], [second])
        self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY)

    def test_director_group_timer_clears_the_expired_queue_and_does_not_repeat_the_report(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at, owner_alive=True, ready=True)
        self.assertEqual(self.send_director("Next report.").outcome, "kept")
        timers = FakeProducerTimers(self.root)
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        address = send.staff_queue_key(self.staff_rows["recipient"].id)
        queue = send.queue_path(address)

        def write(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            write_text_atomic(path, text, new_file_mode=new_file_mode)
            if path == archive:
                entry = send.Message(address, "send.py", "Grouped messages", "Original report.", batch.receipt,
                                     sent_header="", once_per_key=True, review_batch=True)
                send.enqueue(entry, "Fixture queued the group during archive creation", at, director_group=True)

        with (mock.patch.object(send, "write_atomic", side_effect=write),
              mock.patch.object(send, "now", return_value=at + timedelta(seconds=40))):
            self.assertEqual(send.main(timers.active_callbacks()[-1].callback), send.EXIT["failed"])
        self.assertFalse(queue.exists())
        reports = [entry for entry in self.log() if entry.get("key") == batch.receipt]
        self.assertEqual(len(reports), 1)
        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=1000)),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(send.main(timers.active_callbacks()[-1].callback), 0)
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual([entry for entry in self.log() if entry.get("key") == batch.receipt], reports)
        notice, delivered = self.relayed
        self.assertIn("Your grouped message is undeliverable.", notice.text)
        self.assertIn("Next report.", delivered.text)
        self.assertFalse(review_hold.has_producer_batch(key))

    def test_director_group_expires_a_ready_claim_and_sends_the_next_group(self) -> None:
        at = self.director_batch()
        key, batch, text = self.pending_director_group(at, owner_alive=True, ready=True)
        self.assertEqual(self.send_director("Next report.").outcome, "kept")
        timers = FakeProducerTimers(self.root)
        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(send.main(timers.active_callbacks()[-1].callback), send.EXIT["failed"], output.getvalue())
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        self.assertTrue(archive.is_file())
        self.assertIn(batch.id, errors.getvalue())
        report, = [entry for entry in self.log() if entry.get("key") == batch.receipt]
        self.assertEqual(report["detail"], errors.getvalue().strip())
        notice, = self.relayed
        self.assertIn("Your grouped message is undeliverable.", notice.text)
        late = send.DirectRelayClaim(batch.receipt, "session:recipient", text.removeprefix("Batch receipt: "))
        write = mock.Mock(side_effect=AssertionError("the expired owner started a write"))
        with self.assertRaisesRegex(ValueError, "the relay no longer owns the key"):
            _ = send.mark_direct_relay_write(late, start_write=write)
        write.assert_not_called()
        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=1000)),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(send.main(timers.active_callbacks()[-1].callback), 0, output.getvalue())
        delivered, = self.relayed[1:]
        self.assertNotEqual(delivered.key, batch.receipt)
        self.assertIn("Next report.", delivered.text)
        self.assertFalse(review_hold.has_producer_batch(key))

    def test_newer_group_timer_sends_after_archiving_the_older_group(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at, owner_alive=True, ready=True)
        due = at + timedelta(minutes=15)
        with send.key_states() as states:
            send.pending_deliveries(states[batch.receipt])["session:recipient"]["limit_seconds"] = 15 * 60
        result = self.send_director("Newer report due at the old relay limit.")
        self.assertEqual(result.outcome, "kept")
        timer, = (callback for callback in FakeProducerTimers(self.root).active_callbacks()
                  if any(arg.startswith("--on-calendar=") for arg in callback.arguments))

        with (mock.patch.object(send, "now", return_value=due),
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO())):
            self.assertEqual(send.main(timer.callback), send.EXIT["failed"])
            self.assertIn(f"Group {batch.id} is undeliverable.", output.getvalue())
            self.assertEqual(send.main(timer.callback), send.EXIT["skipped"])
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        self.assertTrue(archive.is_file())
        notice, delivered = self.relayed
        self.assertIn("Your grouped message is undeliverable.", notice.text)
        self.assertIn("Newer report due at the old relay limit.", delivered.text)
        self.assertFalse(review_hold.has_producer_batch(key))

    def test_director_group_settles_when_the_message_log_is_unwritable(self) -> None:
        error = PermissionError(errno.EACCES, "Permission denied", str(send.STATE / "log.jsonl"))
        append = mock.Mock(side_effect=error)
        self.assert_director_group_settles_after_report_error(mock.patch.object(send, "append_record", append),
                                                              log_written=False)
        append.assert_called()

    def test_director_group_settles_when_the_message_log_sync_fails(self) -> None:
        def sync(path: Path) -> None:
            if path == send.STATE:
                raise OSError(errno.EIO, "Input/output error", str(path))
            atomic_file.sync_folder(path)

        self.assert_director_group_settles_after_report_error(mock.patch.object(send, "sync_folder", sync),
                                                              log_written=True)

    def test_director_group_settles_when_the_log_cannot_read_the_machine_name(self) -> None:
        error = OSError(errno.EIO, "Cannot read the machine name")
        self.assert_director_group_settles_after_report_error(mock.patch.object(send, "machine", side_effect=error),
                                                              log_written=False, notice_sent=False)

    def test_director_group_settles_when_standard_error_is_broken(self) -> None:
        broken_stderr = io.StringIO()
        with mock.patch.object(broken_stderr, "write", side_effect=BrokenPipeError(errno.EPIPE, "Broken pipe")) as write:
            self.assert_director_group_settles_after_report_error(redirect_stderr(broken_stderr),
                                                                  log_written=True, stderr_written=False)
        write.assert_called_once()

    def test_the_session_start_hook_records_an_undeliverable_group_in_the_message_log(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at)
        self.staff_rows["recipient"] = replace(self.staff_rows["recipient"], current_session=staff.StaffId("resumed"))
        hook = Path(__file__).resolve().parents[1] / "hooks/session-start-review-hold.py"
        main = cast(Callable[[], None], runpy.run_path(str(hook))["main"])
        payload = {"session_id": "resumed", "source": "resume"}
        with (mock.patch("sys.stdin", io.StringIO(json.dumps(payload))),
              mock.patch.object(review_hold, "_start_release") as launch):
            main()
        launch.assert_called_once()
        command = cast(list[str], launch.call_args.args[0])
        self.assertEqual(command[2:], ["_recover-director-groups", "recipient"])
        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              open(os.devnull, "w") as discarded, redirect_stdout(discarded), redirect_stderr(discarded)):
            _ = shutdown.main(command[2:])
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        self.assertTrue(archive.is_file())
        reports = [entry for entry in self.log() if entry.get("key") == batch.receipt]
        self.assertEqual(len(reports), 1)
        report, = reports
        self.assertEqual(report["outcome"], "failed")
        self.assertIn(batch.id, str(report["detail"]))
        self.assertIn(str(archive), str(report["detail"]))
        self.assertFalse(review_hold.has_producer_batch(key))
        notice, = self.relayed
        self.assertIn("Your grouped message is undeliverable.", notice.text)

    def test_director_group_releases_once_with_each_sender_and_time(self) -> None:
        at = self.director_batch()
        self.assertEqual(self.send_director("First report.").outcome, "kept")
        second = at + timedelta(minutes=2)
        self.session("reviewer", "reviewer")
        with (mock.patch.object(send, "now", return_value=second),
              mock.patch.object(staff, "runtime_id", return_value="reviewer")):
            result = self.send_director("Second report.")
            self.assertEqual(result.outcome, "kept", result.detail)
        with mock.patch.object(send, "now", return_value=at + timedelta(minutes=14, seconds=59)):
            self.assertEqual(send.release_director_batch("recipient").outcome, "skipped")
            with self.subTest(source="compact"):
                key = review_hold.BatchRecipientKey.director("recipient")
                before = key.state_path.read_bytes()
                hook = Path(__file__).resolve().parents[1] / "hooks/session-start-review-hold.py"
                main = cast(Callable[[], None], runpy.run_path(str(hook))["main"])
                payload = {"session_id": "recipient", "source": "compact"}
                with (mock.patch("sys.stdin", io.StringIO(json.dumps(payload))),
                      mock.patch.object(review_hold, "_start_release") as launch):
                    main()
                    for invoked in launch.call_args_list:
                        command = cast(list[str], invoked.args[0])
                        self.assertEqual(send.main(command[2:]), 0)
                self.assertEqual(key.state_path.read_bytes(), before)
                self.assertEqual(self.relayed, [])
        self.assertEqual(self.relayed, [])
        with mock.patch.object(send, "now", return_value=at + timedelta(minutes=15)):
            callback = FakeProducerTimers(self.root).callbacks()[-1]
            self.assertEqual(send.main(callback.callback), 0)
            self.assertEqual(send.release_director_batch("recipient").outcome, "skipped")
        delivered, = self.relayed
        self.assertIn(send.sent_line(at).replace("\n", "\n   "), delivered.text)
        self.assertIn("session:fixture", delivered.text)
        self.assertIn(send.sent_line(second).replace("\n", "\n   "), delivered.text)
        self.assertIn("session:reviewer", delivered.text)
        self.assertEqual(delivered.text.count("First report."), 1)
        self.assertEqual(delivered.text.count("Second report."), 1)

    def test_inline_batch_release_keeps_the_relay_account_and_each_author(self) -> None:
        at = self.director_batch()
        self.session("producer", "Producer")
        self.staff_rows["producer"] = replace(self.staff_rows["producer"], kind="producer", unit_type=staff.NotUnit())
        people = [replace(self.claude_row(f"{name}-session", name), registry_name=roster.RegistryName(name))
                  for name in ("linus", "brain", "bob")]
        observed = self.recipient_roster(people, [])
        notes = self.root / "notes"
        _ = self.enterContext(cast(AbstractContextManager[object], mock.patch.dict(os.environ, {
            "AGENT_NOTES_DIR": str(notes), "CLAUDE_CONFIG_DIR": str(self.root / "unnumbered"),
            "SESSION_TEMP_ROOT": str(self.root / "relay-sessions"),
        })))
        _ = write_config_fixture(self.root / "config/accounts.conf", "claude_credit_accounts=none")
        write_text_atomic(notes / "claude3.md", "---\nlogin: fixture@example.invalid\n---\n")
        write_text_atomic(self.root / ".claude.json", "{}")
        self.assertEqual(accounts.setup("claude3"), [])
        account_dir = accounts.account_dir("claude3")
        write_text_atomic(account_dir / ".claude.json", '{"oauthAccount":{"emailAddress":"fixture@example.invalid"}}')
        write_text_atomic(fixture_groups_file(self.root), json.dumps({"units": "claude3"}))

        def launch(message: send.Message, timeout: float, _command: list[str], env: dict[str, str],
                   _attempt: send.ClaudeDeliveryAttempt) -> send.Result:
            self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(account_dir))
            return self.relay(message, timeout)

        for recipient in ("recipient", "producer"):
            with self.subTest(recipient=recipient), mock.patch.object(roster, "roster", return_value=observed):
                before = len(self.relayed)
                for author in ("linus", "brain"):
                    with mock.patch.object(staff, "runtime_id", return_value=f"{author}-session"):
                        saved = self.send_director(f"Report from {author}.", "--from", author, recipient=recipient)
                    self.assertEqual(saved.outcome, "kept", saved.detail)
                self.assertEqual(len(self.relayed), before)

                with (mock.patch.object(staff, "runtime_id", return_value="bob-session"),
                      mock.patch.object(send, "now", return_value=at + timedelta(minutes=15)),
                      mock.patch.object(send, "relay", new=REAL_RELAY),
                      mock.patch.object(send, "claude_binary", return_value="/fixture/claude"),
                      mock.patch.object(models_registry, "claude_model", return_value="fixture"),
                      mock.patch("scripts.whoami.mac_fallback_token.prepare_child", return_value=False),
                      mock.patch.object(send, "_bound_relay", new=launch)):
                    saved = self.send_director("Report from bob.", "--from", "bob", recipient=recipient)
                self.assertEqual(saved.outcome, "kept", saved.detail)

                group, = self.relayed[before:]
                self.assertEqual(group.shown_sender, "send.py")
                self.assertIsInstance(group.stamp, send.UnavailableSender)
                text = self.batch_text(group)
                for number, author in enumerate(("linus", "brain"), start=1):
                    header = rf"(?m)^{number}\. {author}\n   Sent: [^\n]+\n"
                    self.assertRegex(text, header + rf"   Sender native id: session:{author}-session\n   Report from {author}\.$")

    def test_showrunner_messages_wait_only_while_nate_types(self) -> None:
        at = self.producer_batch()
        row = self.staff_rows["recipient"]
        self.staff_rows["recipient"] = replace(row, kind="showrunner")
        key = review_hold.BatchRecipientKey(str(row.id))
        result = self.send_producer("Report with no input.")
        self.assertEqual(result.outcome, "sent", result.detail)
        review_hold.record_user_prompt(key, at.timestamp())
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=10)):
            self.assertEqual(self.send_producer("Report while nate types.").outcome, "kept")
            held = key.state_path.read_bytes()
            announcement = "Announcement while the showrunner types."
            result = self.send_producer(announcement, "--announcement")
            self.assertEqual(result.outcome, "sent", result.detail)
            self.assertEqual([message.text for message in self.relayed[1:]], [announcement])
            self.assertEqual(key.state_path.read_bytes(), held)
            _ = self.relayed.pop()
        self.release_producer_batch(at + timedelta(seconds=60))
        self.assertEqual(len(self.relayed), 2)
        self.assertIn("Report while nate types.", self.batch_text(self.relayed[1]))
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=61)):
            result = self.send_producer("Report after the input window.")
        self.assertEqual(result.outcome, "sent", result.detail)
        self.assertEqual(self.relayed[2].text, "Report after the input window.")
        review_hold.record_user_prompt(key, at.timestamp() + 120)
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=130)):
            self.assertEqual(self.send_producer("Report kept before the urgent one.").outcome, "kept")
            result = self.send_producer("Urgent report.", "--urgent")
        self.assertEqual(result.outcome, "sent", result.detail)
        urgent = self.batch_text(self.relayed[3])
        self.assertIn("Urgent report.", urgent)
        self.assertIn("Report kept before the urgent one.", urgent)

        pause_lock = review_hold.pause_lock
        for index, flags in enumerate(((), ("--key", "typed-during-lock", "--repeat-minutes", "15"))):
            sent = at + timedelta(minutes=5 + 2 * index)
            typed = sent + timedelta(seconds=1)
            body = f"Report after input during the pause lock wait {index}."

            @contextmanager
            def type_during_lock(identity: staff.StaffId, **options: float) -> Generator[None]:
                self.assertEqual(identity, row.id)
                review_hold.record_user_prompt(key, typed.timestamp())
                clock.return_value = typed
                with pause_lock(identity, **options):
                    yield

            with (self.subTest(flags=flags), mock.patch.object(send, "now", return_value=sent) as clock,
                  mock.patch.object(review_hold, "pause_lock", new=type_during_lock)):
                previous = list(self.relayed)
                self.assertEqual(self.send_producer(body, *flags).outcome, "kept")
                self.assertEqual(self.relayed, previous)
            self.release_producer_batch(typed + timedelta(minutes=1))
            self.assertIn(body, self.batch_text(self.relayed[-1]))

    def test_urgent_and_script_messages_bypass_the_showrunner_group(self) -> None:
        _ = self.director_batch(showrunner=True)
        self.assertEqual(self.send_director("Routine report.").outcome, "kept")
        cases = (
            ("Explicit alert.", ("--urgent", "--key", "fixture-fault")),
            ("URGENT: Use the new order.", ()),
            ("FAULT: The runner failed.", ()),
            ("OUTAGE: The build host is offline.", ()),
            ("BLOCKED: The owner must renew access.", ()),
            ("Worker finished.", ("--from", "worker-turn-end", "--key", "worker-completion:one")),
            ("Run result.", ("--from", "detached-runs")),
            ("Announcement.", ("--announcement",)),
        )
        for body, flags in cases:
            with self.subTest(body=body):
                result = self.send_director(body, *flags)
                self.assertEqual(result.outcome, "sent", result.detail)
                self.assertEqual(self.relayed[-1].text, body)
        self.assertEqual(len(self.relayed), len(cases))
        self.assertTrue(review_hold.has_producer_batch(review_hold.BatchRecipientKey.director("recipient")))

    def test_codex_director_sends_at_once_without_a_batch(self) -> None:
        _ = self.director_batch()
        (self.root / "sessions/recipient.json").unlink()
        entry = self.daemon_row("recipient", "Recipient")
        with (mock.patch.object(roster, "roster", return_value=self.recipient_roster([entry], [])),
              mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.Queued()) as queue):
            result = send.send(local_options(["--to", "codex:recipient", "--text", "Direct report."]))
        self.assertEqual(result.outcome, "sent", result.detail)
        queue.assert_called_once()
        self.assertFalse(review_hold.has_producer_batch(review_hold.BatchRecipientKey.director("recipient")))

    def test_send_uses_direct_delivery_when_the_director_socket_closes(self) -> None:
        _ = self.director_batch()
        self.assertEqual(self.send_director("Report before the socket closed.").outcome, "kept")
        (self.root / "recipient.sock").unlink()
        result = self.send_director("Report after the socket closed.")
        self.assertEqual(result.outcome, "sent", result.detail)
        self.assertTrue(review_hold.has_producer_batch(review_hold.BatchRecipientKey.director("recipient")))
        self.assertEqual([message.text for message in self.relayed], ["Report after the socket closed."])

    def test_director_timer_failure_delivers_without_counting_the_repeat_twice(self) -> None:
        _ = self.director_batch()
        (self.root / "refuse-producer-timer").touch()
        _ = write_config_fixture(self.root / "config/send_repeat_guard.conf", "repeat_count=3\n")
        body = "Deliver without a timer."
        with mock.patch.object(review_hold, "keep_producer_message", wraps=review_hold.keep_producer_message) as keep:
            for _attempt in range(2):
                result = self.send_director(body)
                self.assertEqual(result.outcome, "sent", result.detail)
        self.assertEqual(keep.call_count, 2)
        self.assertEqual([message.text for message in self.relayed], [body, body])
        self.assertFalse(review_hold.has_producer_batch(review_hold.BatchRecipientKey.director("recipient")))

    def test_keyed_director_sends_use_the_normal_repeat_window(self) -> None:
        _ = self.director_batch()
        self.assertEqual(self.send_director("Keep this unkeyed report.").outcome, "kept")
        window = ("--key", "routine-report", "--repeat-minutes", "15")
        first = self.send_director("Send this keyed report now.", *window)
        self.assertEqual(first.outcome, "sent", first.detail)
        urgent = ("--key", "urgent-report", "--repeat-minutes", "15", "--urgent")
        self.assertEqual(self.send_director("Urgent report.", *urgent).outcome, "sent")
        self.assertEqual(self.send_director("Urgent report again.", *urgent).outcome, "skipped")
        self.assertEqual([message.text for message in self.relayed],
                         ["Send this keyed report now.", "Urgent report."])
        self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "sent")
        self.assertIn("Keep this unkeyed report.", self.relayed[-1].text)

    def test_director_group_falls_back_to_delivery_when_the_hold_write_fails(self) -> None:
        _ = self.director_batch()
        with mock.patch.object(review_hold, "keep_producer_message", side_effect=OSError("fixture write failure")):
            result = self.send_director("Deliver after the hold write fails.")
        self.assertEqual(result.outcome, "sent", result.detail)
        delivered, = self.relayed
        self.assertEqual(delivered.text, "Deliver after the hold write fails.")
        key = review_hold.BatchRecipientKey.director("recipient")
        self.assertFalse(review_hold.has_producer_batch(key))

        body = "Keep the report that the failed write published."
        sync = atomic_file.sync_folder

        def fail_after_publication(folder: Path) -> None:
            if folder == key.state_path.parent and key.state_path.exists() and body in key.state_path.read_text():
                raise OSError("fixture directory sync failure")
            sync(folder)

        with (self.subTest(published=True),
              mock.patch.object(atomic_file, "sync_folder", side_effect=fail_after_publication)):
            result = self.send_director(body)
        self.assertEqual(result.outcome, "kept", result.detail)
        self.assertEqual(self.relayed, [delivered])
        self.assertTrue(review_hold.has_producer_batch(key))
        self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "sent")
        self.assertEqual(self.relayed[-1].text.count(body), 1)

        with (self.subTest(hold_read_failure=True),
              mock.patch.object(review_hold, "keep_producer_message", side_effect=OSError("fixture write failure")),
              mock.patch.object(review_hold, "producer_message_is_saved", side_effect=ValueError("fixture read failure"))):
            read_failure = "Deliver when the hold file cannot be read after a write failure."
            result = self.send_director(read_failure)
            self.assertEqual(result.outcome, "sent", result.detail)
            self.assertEqual(self.relayed[-1].text, read_failure)
            self.assertFalse(review_hold.has_producer_batch(key))

        body = "Deliver once after the hold publishes and the check cannot read it."
        count = len(self.relayed)
        with (self.subTest(published=True, hold_read_failure=True),
              mock.patch.object(atomic_file, "sync_folder", side_effect=fail_after_publication),
              mock.patch.object(review_hold, "producer_message_is_saved", side_effect=ValueError("fixture read failure"))):
            result = self.send_director(body)
        self.assertEqual(result.outcome, "sent", result.detail)
        self.assertTrue(review_hold.has_producer_batch(key))
        self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")
        self.assertEqual([message.text for message in self.relayed[count:]], [body])
        self.assertFalse(review_hold.has_producer_batch(key))

    def test_director_group_recovers_a_fallback_after_its_receipt_write_fails(self) -> None:
        from scripts.production import worker_admission

        _ = self.director_batch()
        first = "Keep this other report."
        fallback = "Deliver this report after the hold read fails."
        self.assertEqual(self.send_director(first).outcome, "kept")
        key = review_hold.BatchRecipientKey.director("recipient")
        sync = atomic_file.sync_folder
        save = send.write_key_states
        received: list[str] = []
        transcript = self.root / "recipient-transcript.jsonl"
        _ = transcript.write_text("", encoding="utf-8")

        def transcript_locations(session: str) -> list[Path]:
            with file_lock.exclusive(send.STATE / ".lock", wait=False) as acquired:
                self.assertIs(acquired, file_lock.LockResult.ACQUIRED)
            return [transcript] if session == "recipient" else []

        def fail_hold_sync(folder: Path) -> None:
            if folder == key.state_path.parent and fallback in key.state_path.read_text():
                raise OSError("fixture hold sync failure")
            sync(folder)

        def accept(message: send.Message, timeout: float) -> send.Result:
            claim = message.direct_relay_claim
            if message.text == fallback and isinstance(claim, send.DirectRelayClaim):
                receipt = send.RelayTranscriptReceipt(session="recipient", text=send.relay_batch_receipt_text(claim))
                _ = send.mark_direct_relay_write(claim, receipt)
                text = send.agent_text(message, via_relay=True)
                self.assertIn(receipt["text"], text.splitlines())
                received.append(text)
            return self.relay(message, timeout)

        def fail_receipt_write(states: send.KeyStates) -> None:
            if any(name.startswith("director-fallback:") and state.get("once_accepted")
                   for name, state in states.items()):
                raise OSError("fixture receipt write failure")
            save(states)

        with (mock.patch.object(atomic_file, "sync_folder", side_effect=fail_hold_sync),
              mock.patch.object(review_hold, "producer_message_is_saved", side_effect=OSError("fixture hold read failure")),
              mock.patch.object(send, "relay", side_effect=accept),
              mock.patch.object(send, "write_key_states", side_effect=fail_receipt_write)):
            with self.assertRaisesRegex(OSError, "fixture receipt write failure"):
                _ = self.send_director(fallback)
        self.assertEqual([message.text for message in self.relayed], [fallback])

        with mock.patch.object(sessions, "transcript_locations", side_effect=transcript_locations):
            stalled = send.release_director_batch("recipient", force=True)
            self.assertEqual(stalled.outcome, "pending", stalled.detail)
            self.assertTrue(review_hold.has_producer_batch(key))
            self.assertEqual([message.text for message in self.relayed], [fallback])

            text, = received
            lines = ("First earlier record.", "Second earlier record.", text)
            _ = transcript.write_text("".join(
                json.dumps({"type": "user", "message": {"role": "user", "content": line}}) + "\n"
                for line in lines), encoding="utf-8")
            checked: list[str] = []
            parse = worker_admission.transcript_entry

            def one_record(fields: dict[str, object], changed: set[str], *, include_meta_user: bool = False) -> str:
                if checked:
                    raise TimeoutError("fixture scan reached its time limit")
                entry = parse(fields, changed, include_meta_user=include_meta_user)
                checked.append(entry.removeprefix("user:\n"))
                return entry

            with mock.patch.object(worker_admission, "transcript_entry", side_effect=one_record):
                for line in lines[:-1]:
                    checked.clear()
                    stalled = send.release_director_batch("recipient", force=True)
                    self.assertEqual(stalled.outcome, "pending", stalled.detail)
                    self.assertEqual(checked, [line])
                checked.clear()
                result = send.release_director_batch("recipient", force=True)
        self.assertEqual(result.outcome, "sent", result.detail)
        delivered, group = self.relayed
        self.assertEqual(delivered.text, fallback)
        self.assertIn(first, group.text)
        self.assertNotIn(fallback, group.text)
        self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")
        self.assertFalse(review_hold.has_producer_batch(key))

    def test_director_fallback_skips_finished_compressed_transcripts_on_retry(self) -> None:
        at = self.director_batch()
        fallback = "Report already sent by fallback."
        self.assertEqual(self.send_director("Report waiting in the group.").outcome, "kept")
        self.assertEqual(self.send_director(fallback).outcome, "kept")
        key = review_hold.BatchRecipientKey.director("recipient")
        batch = review_hold.reserve_producer_batch(key, at.timestamp(), force=True)
        assert isinstance(batch, review_hold.ReservedMessageBatch)
        saved, = (message for message in batch.messages if message.text == fallback)
        receipt_key = send.director_fallback_receipt(saved)
        entry = "0123456789abcdef0123456789abcdef"
        receipt = f"Batch receipt: {entry}"
        owner = process_start.process_start(os.getpid())
        assert isinstance(owner, process_start.Started)
        with send.key_states() as states:
            states[receipt_key] = {"last": {}, "pending": {"session:recipient": {
                "started": at.isoformat(), "limit_seconds": 40, "once_per_key": True,
                "postmaster": {"stage": "relay-unconfirmed", "entry_id": entry,
                               "owner_pid": os.getpid(), "owner_start": owner.start,
                               "transcript_receipt": {"session": "recipient", "text": receipt}},
            }}}
        first = self.root / "first.jsonl.zst"
        second = self.root / "second.jsonl.zst"
        _ = first.write_bytes(b"first")
        _ = second.write_bytes(b"second")
        decoded: list[bytes] = []
        elapsed = 0.0
        monotonic = time.monotonic

        def decode(source: Path | BinaryIO, output: BinaryIO, *, timeout: float | None = None) -> None:
            nonlocal elapsed
            name = source.read_bytes() if isinstance(source, Path) else source.read()
            decoded.append(name)
            seconds = 25 if name == b"first" else 20
            assert timeout is not None
            if timeout < seconds:
                elapsed += timeout
                raise subprocess.TimeoutExpired("zstd", timeout)
            elapsed += seconds
            text = "Earlier message." if name == b"first" else receipt
            record = {"type": "user", "message": {"role": "user", "content": text}}
            _ = output.write((json.dumps(record) + "\n").encode())

        with (mock.patch.object(send, "delivery_timeout", return_value=40),
              mock.patch.object(time, "monotonic", side_effect=lambda: monotonic() + elapsed),
              mock.patch.object(sessions, "transcript_locations", return_value=[first, second]),
              mock.patch.object(transcripts, "decompress_transcript", side_effect=decode)):
            first_try = send.release_director_batch("recipient", force=True)
            self.assertEqual(first_try.outcome, "pending", first_try.detail)
            self.assertEqual(decoded, [b"first", b"second"])
            self.assertEqual(self.relayed, [])
            second_try = send.release_director_batch("recipient", force=True)
            self.assertEqual(second_try.outcome, "sent", second_try.detail)
        self.assertEqual(decoded, [b"first", b"second", b"second"])
        delivered, = self.relayed
        self.assertIn("Report waiting in the group.", delivered.text)
        self.assertNotIn(fallback, delivered.text)
        self.assertFalse(review_hold.has_producer_batch(key))

    def test_director_group_releases_after_the_fallback_stops_before_publication(self) -> None:
        _ = self.director_batch()
        self.assertEqual(self.send_director("First report.").outcome, "kept")
        fallback = "Second report."
        key = review_hold.BatchRecipientKey.director("recipient")
        sync = atomic_file.sync_folder
        session, = [row for row in sessions.live_sessions() if row["sessionId"] == "recipient"]

        def fail_hold_sync(folder: Path) -> None:
            if folder == key.state_path.parent and fallback in key.state_path.read_text():
                raise OSError("fixture hold sync failure")
            sync(folder)

        with (mock.patch.object(atomic_file, "sync_folder", side_effect=fail_hold_sync),
              mock.patch.object(review_hold, "producer_message_is_saved", side_effect=OSError("fixture hold read failure")),
              mock.patch.object(send, "_postmaster_recipient", return_value=postmaster.RegisteredClaudeRecipient(session))):
            stop_in_child(lambda: self.send_director(fallback), send, "reserve_postmaster_claim", argument=3, matches=bool)
        self.assertEqual(self.relayed, [])
        result = send.release_director_batch("recipient", force=True)
        self.assertEqual(result.outcome, "sent", result.detail)
        group, = self.relayed
        self.assertEqual(group.text.count("First report."), 1)
        self.assertEqual(group.text.count(fallback), 1)
        self.assertFalse(review_hold.has_producer_batch(key))

    def test_director_group_releases_after_the_fallback_recipient_refuses(self) -> None:
        _ = self.director_batch()
        self.assertEqual(self.send_director("First report.").outcome, "kept")
        fallback = "Second report."
        key = review_hold.BatchRecipientKey.director("recipient")
        sync = atomic_file.sync_folder

        def fail_hold_sync(folder: Path) -> None:
            if folder == key.state_path.parent and fallback in key.state_path.read_text():
                raise OSError("fixture hold sync failure")
            sync(folder)

        def refuse(message: send.Message, *_args: object) -> send.RelayTransportResponse:
            claim = message.direct_relay_claim
            assert isinstance(claim, send.DirectRelayClaim)
            receipt = send.RelayTranscriptReceipt(session="recipient", text=send.relay_batch_receipt_text(claim))
            _ = send.mark_direct_relay_write(claim, receipt)
            events = stream(INIT, call(STAND_IN, target=message.to, summary=message.summary),
                            answer('{"success":false,"message":"Recipient refused the message."}'))
            return send.RelayTransportResponse(0, events, "", message.to,
                send.RelayRequestForwarded("t1", send.agent_text(message, via_relay=True)))

        with (mock.patch.object(atomic_file, "sync_folder", side_effect=fail_hold_sync),
              mock.patch.object(review_hold, "producer_message_is_saved", side_effect=OSError("fixture hold read failure")),
              mock.patch.object(send, "relay", REAL_RELAY),
              mock.patch.object(send, "claude_binary", return_value="fixture-claude"),
              mock.patch.object(send, "_relay_account", return_value=accounts.LegacyHomeLaunch()),
              mock.patch.object(models_registry, "claude_model", return_value="fixture"),
              mock.patch("scripts.whoami.mac_fallback_token.prepare_child", return_value=False),
              mock.patch.object(send, "_bound_relay", side_effect=refuse) as forwarded):
            self.assertEqual(self.send_director(fallback).outcome, "failed")
            forwarded.assert_called_once()
        result = send.release_director_batch("recipient", force=True)
        self.assertEqual(result.outcome, "sent", result.detail)
        group, = self.relayed
        self.assertEqual(group.text.count("First report."), 1)
        self.assertEqual(group.text.count(fallback), 1)
        self.assertFalse(review_hold.has_producer_batch(key))

    def test_showrunner_group_waits_until_typing_ends(self) -> None:
        at = self.director_batch(showrunner=True)
        self.assertEqual(self.send_director("Wait for the showrunner.").outcome, "kept")
        key = review_hold.BatchRecipientKey(str(self.staff_rows["recipient"].id))
        due = at + timedelta(minutes=15)
        review_hold.record_user_prompt(key, due.timestamp())
        with mock.patch.object(send, "now", return_value=due):
            self.assertEqual(send.release_director_batch("recipient").outcome, "retry")
            self.assertEqual(self.relayed, [])
        with mock.patch.object(send, "now", return_value=due + timedelta(minutes=1)):
            self.assertEqual(send.release_director_batch("recipient").outcome, "sent")
        delivered, = self.relayed
        self.assertIn("Wait for the showrunner.", delivered.text)

    def test_once_per_key_uses_one_delivery_across_directors(self) -> None:
        _ = self.director_batch()
        self.session("other", "Other director", listen=True)
        flags = ("--key", "director-once", "--once-per-key")
        first = self.send_director("Report to the first director.", *flags)
        second = self.send_director("Report to the second director.", *flags, recipient="other")
        self.assertEqual((first.outcome, second.outcome), ("sent", "skipped"))
        self.assertEqual([message.text for message in self.relayed], ["Report to the first director."])
        for identity in ("recipient", "other"):
            self.assertFalse(review_hold.has_producer_batch(review_hold.BatchRecipientKey.director(identity)))

    def test_sender_must_be_a_staff_member_and_send_as_itself(self) -> None:
        _ = self.director_batch()
        row = self.staff_rows["fixture"]
        for kind in ("unit", "showrunner", "producer"):
            with self.subTest(kind=kind):
                self.staff_rows["fixture"] = replace(row, kind=kind,
                    unit_type=staff.UnitDetails("direct") if kind == "unit" else staff.NotUnit())
                self.assertEqual(self.send_director(f"Report from {kind}.").outcome, "kept")
        self.assertEqual(self.send_director("Own staff name.", "--from", row.name).outcome, "kept")
        self.assertEqual(self.send_director("Script sender.", "--from", "script").outcome, "sent")
        del self.staff_rows["fixture"]
        self.assertEqual(self.send_director("Sender outside staff.").outcome, "sent")
        self.assertEqual([message.text for message in self.relayed], ["Script sender.", "Sender outside staff."])

    def test_director_flush_retries_a_failed_reservation_before_newer_messages(self) -> None:
        _ = self.director_batch()
        self.assertEqual(self.send_director("First report.").outcome, "kept")
        self.outcome = send.Result("failed", "fixture transport refusal")
        first = send.release_director_batch("recipient", force=True)
        self.assertEqual(first.outcome, "failed", first.detail)
        failed, = self.relayed
        self.assertIsNotNone(failed.key)
        self.assertEqual(self.send_director("Second report.").outcome, "kept")
        self.relayed.clear()
        self.outcome = send.Result("sent", "fixture delivered")
        self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "sent")
        original, next_group = self.relayed
        self.assertEqual((original.key, original.text), (failed.key, failed.text))
        self.assertNotEqual(next_group.key, original.key)
        self.assertIn("Second report.", next_group.text)
        self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")

    def test_director_group_keeps_an_uncertain_reservation(self) -> None:
        _ = self.director_batch()
        self.assertEqual(self.send_director("Report with an unknown result.").outcome, "kept")
        self.outcome = send.UncertainRelayDelivery("failed", "fixture lost reply")
        result = send.release_director_batch("recipient", force=True)
        self.assertEqual(result.outcome, "failed", result.detail)
        key = review_hold.BatchRecipientKey.director("recipient")
        reservation = review_hold.reserved_batch(key)
        self.assertIsInstance(reservation, review_hold.ReservedMessageBatch)
        self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "pending")
        self.assertEqual(review_hold.reserved_batch(key), reservation)
        self.assertEqual(len(self.relayed), 1)
        self.assertEqual(send.release_director_batch("recipient", stopped=True).outcome, "pending")
        self.assertEqual(review_hold.reserved_batch(key), reservation)
        self.assertFalse(send.queue_path("session-recipient").exists())

    def test_director_group_delivers_a_newer_batch_while_the_oldest_receipt_is_unconfirmed(self) -> None:
        at = self.director_batch()
        self.assertEqual(self.send_director("Original report.").outcome, "kept")
        key = review_hold.BatchRecipientKey.director("recipient")
        old = review_hold.reserve_producer_batch(key, at.timestamp(), force=True)
        assert isinstance(old, review_hold.ReservedMessageBatch)
        with send.key_states() as states:
            states[old.receipt] = {"last": {}, "once_delivery_interrupted": True}
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=1)):
            self.assertEqual(self.send_director("New report.").outcome, "kept")
        with mock.patch.object(send, "now", return_value=at + timedelta(minutes=16)):
            for _ in range(2):
                result = send.release_director_batch("recipient")
                self.assertEqual(result.outcome, "pending", result.detail)
                delivered, = self.relayed
                self.assertIn("New report.", delivered.text)
                self.assertNotIn("Original report.", delivered.text)
                self.assertNotEqual(delivered.key, old.receipt)
                self.assertEqual(review_hold.reserved_batch(key), old)
            send.record_once(old.receipt)
            self.assertEqual(send.release_director_batch("recipient").outcome, "skipped")
        self.assertEqual(len(self.relayed), 1)
        self.assertFalse(review_hold.has_producer_batch(key))

    def test_offline_director_group_queues_one_copy_for_the_current_session(self) -> None:
        _ = self.director_batch()
        self.assertEqual(self.send_director("Report for the original conversation.").outcome, "kept")
        (self.root / "sessions/recipient.json").unlink()
        row = self.staff_rows["recipient"]
        self.staff_rows["recipient"] = replace(row, current_session=staff.StaffId("replacement"))
        unrelated = send.queue_path("unrelated")
        unrelated.parent.mkdir(parents=True, exist_ok=True)
        _ = unrelated.write_bytes(b"\xff")
        queued = send.release_director_batch("recipient", force=True)
        self.assertEqual(queued.outcome, "queued", queued.detail)
        self.assertEqual(unrelated.read_bytes(), b"\xff")
        self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")
        address = send.staff_queue_key(row.id)
        entry, = send.read_queue(send.queue_path(address))
        self.assertEqual(entry["to"], address)
        self.assertIn("Report for the original conversation.", entry["text"])
        self.assertEqual(send.read_queue(send.queue_path("session-recipient")), [])
        self.assertEqual(self.relayed, [])

        with self.subTest(queue_sync_fails=True):
            key = review_hold.BatchRecipientKey.director("recipient")
            body = "Report with an interrupted queue write."
            _ = review_hold.keep_producer_message(key, review_hold.ReviewMessage("fixture", 1, body),
                                                  urgent=False, wait=review_hold.BatchWait.DIRECTOR,
                                                  director_owner=row.id)
            path = send.queue_path(address)
            sync = atomic_file.sync_folder

            def fail_queue_sync(folder: Path) -> None:
                if folder == path.parent:
                    raise OSError("fixture queue sync failure")
                sync(folder)

            with mock.patch.object(atomic_file, "sync_folder", side_effect=fail_queue_sync):
                self.assertEqual(send.release_director_batch("recipient", stopped=True).outcome, "failed")
            reservation = review_hold.reserved_batch(key)
            assert isinstance(reservation, review_hold.ReservedMessageBatch)
            self.assertFalse(send.once_accepted(reservation.receipt))
            self.staff_rows["recipient"] = replace(row, current_session=staff.StaffId("after-queue-sync-failure"))
            for unreadable in (path, send.queue_path("session-recipient")):
                with self.subTest(unreadable=unreadable.name):
                    original = unreadable.read_bytes() if unreadable.exists() else None
                    _ = unreadable.write_bytes(b"\xff")
                    retried = send.release_director_batch("recipient", force=True)
                    self.assertEqual(retried.outcome, "retry", retried.detail)
                    self.assertEqual(review_hold.reserved_batch(key), reservation)
                    self.assertFalse(send.once_accepted(reservation.receipt))
                    self.assertEqual(unreadable.read_bytes(), b"\xff")
                    self.assertEqual(self.relayed, [])
                    if original is None:
                        unreadable.unlink()
                    else:
                        _ = unreadable.write_bytes(original)
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")
            self.assertTrue(send.once_accepted(reservation.receipt))
            self.assertFalse(review_hold.has_producer_batch(key))
            copies = [item for item in send.read_queue(path) if item["key"] == reservation.receipt]
            self.assertEqual(len(copies), 1)
            self.assertIn(body, copies[0]["text"])
            self.assertEqual(send.read_queue(send.queue_path("session-recipient")), [])
            self.assertEqual(self.relayed, [])

    def test_director_group_reaches_the_new_conversation_after_clear(self) -> None:
        at = self.director_batch()
        body = "Report before the director cleared the conversation."
        self.assertEqual(self.send_director(body).outcome, "kept")
        key = review_hold.BatchRecipientKey.director("recipient")
        self.assertTrue(review_hold.has_producer_batch(key))

        row = self.staff_rows["recipient"]
        new_session = staff.StaffId("after-clear")
        self.staff_rows["recipient"] = replace(row, current_session=new_session)
        path = self.root / "sessions/recipient.json"
        record = cast(sessions.SessionRecord, json.loads(path.read_text(encoding="utf-8")))
        record["sessionId"] = new_session
        _ = path.write_text(json.dumps(record), encoding="utf-8")
        (self.root / "sessions/fixture.json").unlink()

        membership = staff.snapshot()
        registry = sessions.read_registry()
        running = sessions.running_records(registry)
        original = send.ConversationRecipient(send.machine(), "recipient")
        route = send.resolve_recipient(original.address, send.LocalOnly(), self.recipient_roster([], []),
                                       membership=membership, records=running)
        self.assertEqual(route, send.ClaudeRecipient(original.address))
        assert isinstance(route, send.ClaudeRecipient)
        plan = send.relay_plan(send.Message(route.address, "fixture", "", body, None),
                               registry, running, membership, original)
        self.assertIsInstance(plan, send.SessionIdWithoutLiveRecipient)

        released = send.release_director_batch("recipient", force=True)
        self.assertEqual(released.outcome, "sent", released.detail)
        self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")
        delivered, = self.relayed
        self.assertEqual(delivered.text.count(body), 1)
        attempt = delivered.claude_attempt
        assert isinstance(attempt, send.ClaudeDeliveryAttempt)
        self.assertEqual(attempt.recipient, send.ConversationRecipient(send.machine(), new_session))
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertEqual(send.read_queue(send.queue_for(original.address)), [])

        self.session("fixture", "fixture")
        for release_path in ("timer", "stop", "reused", "handoff", "mac"):
            with self.subTest(release=release_path):
                previous = f"before-clear-{release_path}"
                current = f"after-clear-{release_path}"
                report = f"Report kept before clear and {release_path}."
                self.session(previous, previous, listen=True)
                identity = staff.StaffId(fixture_runtime_id(f"director-{release_path}"))
                director = replace(self.staff_rows[previous], id=identity)
                self.staff_rows[previous] = director
                self.assertEqual(self.send_director(report, recipient=previous).outcome, "kept")

                self.staff_rows[previous] = replace(director, current_session=staff.StaffId(current))
                (self.root / "sessions" / f"{previous}.json").unlink()
                if release_path == "reused":
                    self.staff_rows[director.id] = self.staff_rows.pop(previous)
                    self.session(previous, previous, listen=True)
                membership = staff.snapshot()
                registry = sessions.read_registry()
                running = sessions.running_records(registry)
                original = send.ConversationRecipient(send.machine(), previous)
                route = send.resolve_recipient(original.address, send.LocalOnly(), self.recipient_roster([], []),
                                               membership=membership, records=running)
                self.assertEqual(route, send.ClaudeRecipient(original.address))
                assert isinstance(route, send.ClaudeRecipient)
                plan = send.relay_plan(send.Message(route.address, "fixture", "", report, None),
                                       registry, running, membership, original)
                if release_path == "reused":
                    self.assertIsInstance(plan, send.RelayAttempt)
                else:
                    self.assertIsInstance(plan, send.SessionIdWithoutLiveRecipient)

                if release_path == "timer":
                    callback = FakeProducerTimers(self.root).callbacks()[-1]
                    with mock.patch.object(send, "now", return_value=at + timedelta(minutes=15)):
                        self.assertEqual(send.main(callback.callback), send.EXIT["queued"])
                elif release_path == "stop":
                    send.release_director_batch_for_lifecycle(current, stopped=True)
                elif release_path == "reused":
                    self.assertEqual(send.release_director_batch(previous, force=True).outcome, "queued")
                elif release_path == "handoff":
                    self.assertEqual(send.release_director_batch(previous, force=True).outcome, "queued")
                else:
                    callback = FakeProducerTimers(self.root).callbacks()[-1]
                    parent = staff.StaffId(fixture_runtime_id("mac-showrunner"))
                    showrunner = staff.StaffRow(parent, "showrunner", "mac-showrunner", staff.StaffRoot(),
                                               current_session=parent)
                    remote_row = replace(director, parent=staff.ReportsTo(parent),
                                         current_session=staff.StaffId(fixture_runtime_id("after-clear-mac")))
                    current = str(remote_row.current_session)
                    self.staff_rows[previous] = remote_row
                    self.staff_rows[parent] = showrunner
                    reply = json.dumps({"rows": [showrunner.to_json(), remote_row.to_json()]})
                    _ = write_config_fixture(self.root / "config/staff.conf")
                    with (mock.patch.object(staff, "is_owner", return_value=False),
                          mock.patch.object(staff, "authority_snapshot", new=REAL_STAFF_AUTHORITY),
                          mock.patch.dict(os.environ, {"SSH_SNAPSHOT": reply}),
                          redirect_stdout(io.StringIO()) as output,
                          mock.patch.object(send, "now", return_value=at + timedelta(minutes=15))):
                        self.assertEqual(send.main(callback.callback), send.EXIT["queued"], output.getvalue())
                self.assertEqual(send.release_director_batch(previous, force=True).outcome, "skipped")
                self.assertEqual(send.read_queue(send.queue_for(original.address)), [])
                address = send.staff_queue_key(director.id)
                entry, = send.read_queue(send.queue_path(address))
                self.assertEqual(entry["to"], address)
                self.assertEqual(entry["text"].count(report), 1)
                self.assertEqual(self.relayed, [delivered])
                if release_path == "handoff":
                    latest = f"{current}-again"
                    self.staff_rows[previous] = replace(director, current_session=staff.StaffId(latest))
                    self.session(current, "Replacement director", listen=True)
                    self.assertEqual(send.pending(f"session:{current}"), "")
                    current = latest
                if release_path in ("handoff", "mac"):
                    self.session(current, "Original director", listen=True)
                    del self.staff_rows[current]
                    self.assertEqual(send.pending(f"session:{current}").count(report), 1)
                    self.assertEqual(send.pending(f"session:{current}"), "")

    def test_failed_director_group_release_still_keeps_a_worker_result_and_delivers_the_pause_notice(self) -> None:
        at = self.director_batch()
        self.assertEqual(self.send_director("Report before the pause.").outcome, "kept")
        row = self.staff_rows["recipient"]
        self.staff_rows["recipient"] = replace(row, paused=staff.Paused(at.isoformat(), "operator", "maintenance"))
        key = review_hold.BatchRecipientKey.director("recipient")
        before = key.state_path.read_bytes()
        with mock.patch.object(review_hold, "reserve_producer_batch", side_effect=OSError("fixture group refusal")):
            result = self.send_director("Worker completed its tests.", "--from", "worker-turn-end")
            self.assertEqual(result.outcome, "kept", result.detail)
            notice = self.send_director(review_hold.PAUSE_NOTICE, "--from", "shutdown", "--summary", "agents lifecycle")
            self.assertEqual(notice.outcome, "sent", notice.detail)
        self.assertEqual(before, key.state_path.read_bytes())
        hold = review_hold.director_pause(self.staff_rows["recipient"], directory=send.STATE)
        assert isinstance(hold, review_hold.DirectorPauseHold)
        self.assertIn("Worker completed its tests.", hold.path.read_text())
        self.assertEqual([message.text for message in self.relayed], [review_hold.PAUSE_NOTICE])

    def test_timer_moves_the_director_group_into_the_pause_hold(self) -> None:
        at = self.director_batch()
        self.assertEqual(self.send_director("Report before the pause.").outcome, "kept")
        row = self.staff_rows["recipient"]
        self.staff_rows["recipient"] = replace(row, paused=staff.Paused(at.isoformat(), "operator", "maintenance"))
        due = at + timedelta(minutes=15)
        callback = FakeProducerTimers(self.root).callbacks()[-1]
        with mock.patch.object(send, "now", return_value=due):
            self.assertEqual(send.main(callback.callback), 0)
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")
            self.assertEqual(send.release_director_batch("recipient", stopped=True).outcome, "skipped")
        self.assertFalse(send.queue_path("session-recipient").exists())
        self.assertEqual(self.relayed, [])
        hold = review_hold.director_pause(self.staff_rows["recipient"], directory=send.STATE)
        assert isinstance(hold, review_hold.DirectorPauseHold)
        self.assertEqual(hold.path.read_text().count("Report before the pause."), 1)
        key = review_hold.BatchRecipientKey.director("recipient")
        self.assertIsInstance(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch)
        resume = self.resume_recipient(self.staff_rows["recipient"])
        self.assertEqual(send.send(resume).outcome, "sent")
        self.assertEqual(len(self.relayed), 1)
        self.assertIn("Report before the pause.", hold.sealed_path.read_text())

    def test_director_group_retries_a_failed_pause_file_write(self) -> None:
        at = self.director_batch()
        self.assertEqual(self.send_director("Keep the report during the pause.").outcome, "kept")
        row = self.staff_rows["recipient"]
        paused = replace(row, paused=staff.Paused(at.isoformat(), "operator", "maintenance"))
        self.staff_rows["recipient"] = paused
        hold = review_hold.director_pause(paused, directory=send.STATE)
        assert isinstance(hold, review_hold.DirectorPauseHold)
        with mock.patch.object(review_hold.DirectorPauseHold, "keep_review", side_effect=OSError("fixture refusal")):
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "failed")
        self.assertFalse(hold.path.exists())
        self.assertTrue(review_hold.has_producer_batch(review_hold.BatchRecipientKey.director("recipient")))
        for _retry in range(2):
            _ = send.release_director_batch("recipient", force=True)
        self.assertEqual(hold.path.read_text().count("Keep the report during the pause."), 1)
        self.assertEqual(self.relayed, [])

    def test_director_resume_waits_for_the_saved_group_to_enter_the_pause_file(self) -> None:
        at = self.director_batch()
        report = "Deliver this report after the pause."
        self.assertEqual(self.send_director(report).outcome, "kept")
        row = self.staff_rows["recipient"]
        paused = replace(row, paused=staff.Paused(at.isoformat(), "operator", "maintenance"))
        self.staff_rows["recipient"] = paused
        with mock.patch.object(review_hold.DirectorPauseHold, "keep_review", side_effect=OSError("fixture refusal")):
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "failed")
            resume = self.resume_recipient(paused)
            self.assertEqual(send.send(resume).outcome, "pending")
        self.assertEqual(self.relayed, [])
        assert resume.key is not None
        files = review_hold.PauseFiles(row.id, resume.key)
        self.assertFalse(files.sealed_path.exists())
        self.assertEqual(send.send(resume).outcome, "sent")
        self.assertEqual(send.send(resume).outcome, "skipped")
        self.assertEqual(len(self.relayed), 1)
        self.assertEqual(self.continuation_file().read_text().count(report), 1)
        self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")

    def test_second_director_pause_retries_a_group_outside_both_sealed_snapshots(self) -> None:
        at = self.director_batch()
        row = self.staff_rows["recipient"]
        key = review_hold.BatchRecipientKey.director("recipient")
        first, late, uncovered = "First group.", "Follow-up group.", "Second pause group."
        self.assertEqual(self.send_director(first).outcome, "kept")
        paused = replace(row, paused=staff.Paused(at.isoformat(), "operator", "maintenance"))
        self.staff_rows["recipient"] = paused
        self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "kept")
        resume = self.resume_recipient(paused)
        assert resume.key is not None
        resuming = self.staff_rows["recipient"]
        files = review_hold.PauseFiles(row.id, resume.key)
        self.outcome = send.UncertainRelayDelivery("failed", "fixture lost the reply")
        self.assertIsInstance(send.send(resume), send.UncertainRelayDelivery)
        generation = review_hold.director_batch_generation(key)

        def hold_group(body: str) -> str:
            _ = review_hold.keep_producer_message(key, review_hold.ReviewMessage("fixture", at.timestamp(), body),
                                                 urgent=False, wait=review_hold.BatchWait.DIRECTOR,
                                                 generation=generation, director_owner=row.id)
            batch = review_hold.reserve_producer_batch(key, at.timestamp(), force=True)
            assert isinstance(batch, review_hold.ReservedMessageBatch)
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "kept")
            return batch.receipt

        _ = hold_group(late)
        send.record_once(resume.key)
        self.assertEqual(send.send(resume).outcome, "pending")
        snapshots = [files.sealed_path.read_bytes(), files.followup_path.read_bytes()]
        self.staff_rows["recipient"] = replace(resuming, paused=staff.Paused(
            (at + timedelta(minutes=1)).isoformat(), "operator", "maintenance again"))
        receipt = hold_group(uncovered)
        send.record_once(files.followup_key)
        self.staff_rows["recipient"] = resuming
        timers = FakeProducerTimers(self.root)
        for callback in timers.active_callbacks():
            timers.stop(callback)
        refusal = self.root / "refuse-producer-timer"
        refusal.touch()
        try:
            self.assertEqual(send.send(resume).outcome, "pending")
            self.assertIn(uncovered, files.path.read_text())
        finally:
            refusal.unlink()
        self.assertEqual(send.send(resume).outcome, "skipped")
        files.discard_accepted(directory=send.STATE)
        self.assertFalse(files.path.exists())
        self.assertEqual([files.sealed_path.read_bytes(), files.followup_path.read_bytes()], snapshots)
        self.staff_rows["recipient"] = row
        self.outcome = send.Result("sent", "accepted the group")
        callback, = (timer for timer in timers.active_callbacks() if timer.callback[0] == "_recover-director-groups")
        for _retry in range(2):
            self.assertEqual(shutdown.main(callback.callback), 0)
        self.assertEqual([message.key for message in self.relayed], [resume.key, files.followup_key, receipt])
        self.assertEqual(self.relayed[-1].text.count(uncovered), 1)

    def test_director_pause_recovers_each_accepted_snapshot_after_a_read_error(self) -> None:
        at = self.director_batch()
        row = self.staff_rows["recipient"]
        first, late = "Group before the seal.", "Group after the seal."
        self.assertEqual(self.send_director(first).outcome, "kept")
        paused = replace(row, paused=staff.Paused(at.isoformat(), "operator", "maintenance"))
        self.staff_rows["recipient"] = paused
        self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "kept")
        resume = self.resume_recipient(paused)
        assert resume.key is not None
        files = review_hold.PauseFiles(row.id, resume.key)
        key = review_hold.BatchRecipientKey.director("recipient")
        self.outcome = send.UncertainRelayDelivery("failed", "fixture lost the continuation reply")
        self.assertIsInstance(send.send(resume), send.UncertainRelayDelivery)
        generation = review_hold.director_batch_generation(key)
        _ = review_hold.keep_producer_message(key, review_hold.ReviewMessage("fixture", at.timestamp(), late),
                                              urgent=False, wait=review_hold.BatchWait.DIRECTOR,
                                              generation=generation, director_owner=row.id)
        self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "kept")
        # The late group reached the hold, but its source still names the first snapshot.
        saved = cast(dict[str, list[dict[str, object]]], json.loads(key.state_path.read_text()))
        saved["paused"][-1]["resume_key"] = resume.key
        _ = key.state_path.write_text(json.dumps(saved))
        send.record_once(resume.key)
        moved = "after-pause-move"
        self.session(moved, "Director after the account move", listen=True)
        del self.staff_rows[moved]
        self.staff_rows["recipient"] = replace(self.staff_rows["recipient"],
                                               current_session=staff.StaffId(moved))
        (self.root / "sessions/recipient.json").unlink()
        resume = resume._replace(selection=send.RosterLookup(f"session:{moved}"))
        self.outcome = send.Result("sent", "accepted the follow-up")
        save = review_hold._write_state  # pyright: ignore[reportPrivateUsage]

        def lose_source_update(path: Path, state: review_hold.RecipientBatchState) -> None:
            if path == key.state_path:
                raise OSError("fixture lost the group source update")
            save(path, state)

        with mock.patch.object(review_hold, "_write_state", side_effect=lose_source_update):
            self.assertEqual(send.send(resume).outcome, "pending")
        self.assertEqual(files.sealed_path.read_text().count(first), 1)
        self.assertNotIn(late, files.sealed_path.read_text())
        self.assertEqual(files.followup_path.read_text().count(late), 1)
        self.assertNotIn(first, files.followup_path.read_text())
        files.discard_accepted(directory=send.STATE)
        path = send.STATE / "keys.json"
        receipts = path.read_bytes()
        state = key.state_path.read_bytes()
        _ = path.write_bytes(b"{truncated")
        try:
            result = send.release_director_batch("recipient", force=True)
            self.assertIn(result.outcome, ("failed", "retry"))
            self.assertEqual(key.state_path.read_bytes(), state)
            self.assertEqual(path.read_bytes(), b"{truncated")
        finally:
            _ = path.write_bytes(receipts)
        self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertEqual([message.key for message in self.relayed], [resume.key, files.followup_key])
        self.assertEqual(self.relayed[-1].to, f"uds:{self.root / (moved + '.sock')}")


if __name__ == "__main__":
    _ = unittest.main()
