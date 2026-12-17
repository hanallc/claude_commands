"""Test message receipts."""

from __future__ import annotations

import io
import errno
import json
import os
import subprocess
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
from pathlib import Path
from typing import BinaryIO, cast, override
from unittest import mock
from scripts.lib import atomic_file
from scripts.lib.atomic_file import write_text_atomic
from scripts.message import review_hold, send, sessions
from scripts.lib import operation_deadline, transcripts
from scripts.message.test_review_hold import FakeProducerTimers
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.message.send_test_support import (
    SendFixture, stream, setUpModule as setUpModule,
)


class SendTests(SendFixture):
    def test_relay_checks_read_only_records_after_the_saved_byte_offset(self) -> None:
        source = self.root / ".claude2/projects/original/recipient.jsonl"
        source.parent.mkdir(parents=True)
        text = "Batch receipt: current"
        record = stream({"type": "user", "origin": {"kind": "peer"},
                         "message": {"role": "user", "content": text}}).encode()
        boundary = source.write_bytes(record)
        with mock.patch.object(sessions, "transcript_locations", return_value=[source]):
            receipt = send.RelayTranscriptReceipt(session="recipient", text=text,
                                                  offsets=send.relay_transcript_offsets("recipient"))
            self.assertFalse(send.relay_transcript_received(receipt))
            self.assertIs(send.director_relay_transcript_received(receipt), False)
            self.assertTrue(send.relay_transcript_received({"session": "recipient", "text": text}))
            with source.open("ab") as output:
                _ = output.write(record)

            positions: list[int] = []

            class CheckedTranscript(io.FileIO):
                @override
                def __next__(self) -> bytes:
                    positions.append(self.tell())
                    return super().__next__()

            open_file = Path.open

            def checked_open(path: Path, mode: str = "r", **_kwargs: object) -> object:
                if path == source.resolve() and mode == "rb":
                    return CheckedTranscript(path, mode)
                return open_file(path, mode)

            with mock.patch.object(Path, "open", autospec=True, side_effect=checked_open):
                self.assertTrue(send.relay_transcript_received(receipt))
                self.assertIs(send.director_relay_transcript_received(receipt), True)
                self.assertTrue(send.scan_fallback_transcripts(receipt, {}))
            self.assertEqual(positions, [boundary] * 3)
            _ = source.rename(source.with_suffix(".old"))
            _ = source.write_bytes(record)
            self.assertTrue(send.relay_transcript_received(receipt))

    def test_director_group_checks_the_live_owners_receipt_at_the_limit(self) -> None:
        at = self.director_batch()
        key, batch, text = self.pending_director_group(at, owner_alive=True)
        source = self.root / ".claude2/projects/original/recipient.jsonl"
        source.parent.mkdir(parents=True)
        _ = source.write_text(stream({"type": "user", "origin": {"kind": "peer"},
                                      "message": {"role": "user", "content": text}}))
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=39)):
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "pending")
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)):
            result = send.release_director_batch("recipient", force=True)
        self.assertEqual(result, send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertTrue(send.once_accepted(batch.receipt))
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertEqual(self.relayed, [])

    def test_director_group_reads_a_receipt_after_invalid_utf8(self) -> None:
        at = self.director_batch()
        key, batch, text = self.pending_director_group(at)
        source = self.root / ".claude2/projects/original/recipient.jsonl"
        source.parent.mkdir(parents=True)
        peer = stream({"type": "user", "origin": {"kind": "peer"},
                       "message": {"role": "user", "content": text}})
        _ = source.write_bytes(b'{"type":"user","message":"\xff"}\n' + peer.encode())
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)):
            result = send.release_director_batch("recipient", force=True)
        self.assertEqual(result, send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertTrue(send.once_accepted(batch.receipt))
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertEqual(self.relayed, [])

    def test_director_group_reads_a_receipt_after_a_nested_transcript_line(self) -> None:
        at = self.director_batch()
        key, batch, receipt = self.pending_director_group(at)
        source = self.root / ".claude2/projects/original/recipient.jsonl"
        source.parent.mkdir(parents=True)
        peer = stream({"type": "user", "origin": {"kind": "peer"},
                       "message": {"role": "user", "content": receipt}})
        _ = source.write_text("[" * 10_000 + "0" + "]" * 10_000 + "\n" + peer, encoding="utf-8")
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)):
            result = send.release_director_batch("recipient", force=True)
        self.assertEqual(result, send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertTrue(send.once_accepted(batch.receipt))
        self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY)

    def test_director_group_settles_with_a_peer_receipt_in_the_transcript(self) -> None:
        at = self.director_batch()
        key, batch, text = self.pending_director_group(at)
        meta_user = {"type": "user", "isMeta": True, "origin": {"kind": "peer"},
                     "message": {"role": "user", "content": [{"type": "text", "text": text}]}}
        queued_peer = {"type": "attachment", "attachment": {
            "type": "queued_command", "commandMode": "prompt", "isMeta": True,
            "origin": {"kind": "peer", "body": f"Report\n{text}"},
        }}
        plain = self.root / ".claude2/projects/original/recipient.jsonl"
        resumed = self.root / ".claude5/projects/resumed/recipient.jsonl"
        for path in (plain, resumed):
            path.parent.mkdir(parents=True)
        _ = plain.write_text(stream({"type": "user", "message": {"role": "user", "content": "Earlier prompt."}}))
        for kind, source, record in (("plain", resumed, meta_user),
                                     ("compressed", plain.with_suffix(".jsonl.zst"), queued_peer)):
            with self.subTest(kind=kind):
                saved_batch = key.state_path.read_bytes()
                saved_keys = (send.STATE / "keys.json").read_bytes()
                if source.suffix == ".zst":
                    compressed = subprocess.run(["zstd", "-q", "-c"], input=json.dumps(record).encode(),
                                                capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
                    _ = source.write_bytes(compressed.stdout)
                else:
                    _ = source.write_text(json.dumps(record))
                with mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)):
                    result = send.release_director_batch("recipient", force=True, stopped=True)
                self.assertEqual(result, send.Result("skipped", send.ONCE_ACCEPTED))
                self.assertTrue(send.once_accepted(batch.receipt))
                self.assertFalse(review_hold.has_producer_batch(key))
                self.assertFalse(key.state_path.with_suffix(".undeliverable").exists())
                self.assertEqual(self.relayed, [])
                source.unlink()
                _ = key.state_path.write_bytes(saved_batch)
                _ = (send.STATE / "keys.json").write_bytes(saved_keys)

    def test_director_receipt_scan_reads_each_real_transcript_once(self) -> None:
        projects = self.root / ".claude2/projects"
        project = projects / "original"
        project.mkdir(parents=True)
        (projects / "alias").symlink_to(project, target_is_directory=True)
        alias = self.root / ".claude3"
        alias.mkdir()
        (alias / "projects").symlink_to(projects, target_is_directory=True)
        plain = project / "recipient.jsonl"
        compressed = plain.with_suffix(".jsonl.zst")
        _ = plain.write_text('{"type": "assistant"}\n', encoding="utf-8")
        result = subprocess.run(["zstd", "-q", "-c", "--", str(plain)], check=True,
                                capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        _ = compressed.write_bytes(result.stdout)
        opened: list[Path] = []
        open_file = Path.open

        def open_transcript(path: Path, mode: str = "r", buffering: int = -1, encoding: str | None = None,
                            errors: str | None = None, newline: str | None = None) -> object:
            if mode == "rb" and path.name in (plain.name, compressed.name):
                opened.append(path.resolve())
            return open_file(path, mode, buffering, encoding, errors, newline)

        with mock.patch.object(Path, "open", autospec=True, side_effect=open_transcript):
            self.assertIs(send.director_relay_transcript_received(
                {"session": "recipient", "text": "Missing peer receipt."}), False)
        self.assertCountEqual(opened, [plain.resolve(), compressed.resolve()])

    def test_director_group_reads_a_compressed_receipt_through_a_plain_symlink(self) -> None:
        at = self.director_batch()
        key, batch, receipt = self.pending_director_group(at)
        link = self.root / ".claude2/projects/original/recipient.jsonl"
        link.parent.mkdir(parents=True)
        compressed = self.root / "archive/recipient.jsonl.zst"
        compressed.parent.mkdir()
        peer = stream({"type": "user", "origin": {"kind": "peer"},
                       "message": {"role": "user", "content": receipt}})
        result = subprocess.run(["zstd", "-q", "-c"], input=peer.encode(), capture_output=True,
                                check=True, timeout=TEST_HANG_GUARD_SECS)
        _ = compressed.write_bytes(result.stdout)
        link.symlink_to(compressed)
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)):
            released = send.release_director_batch("recipient", force=True, stopped=True)
        self.assertEqual(released, send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertTrue(send.once_accepted(batch.receipt))
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertFalse(key.state_path.with_suffix(".undeliverable").exists())
        self.assertEqual(self.relayed, [])

    def test_director_group_without_a_peer_receipt_archives_at_its_limit(self) -> None:
        at = self.director_batch()
        key, batch, text = self.pending_director_group(at)
        source = self.root / ".claude2/projects/original/recipient.jsonl"
        source.parent.mkdir(parents=True)
        _ = source.write_text(stream(
            {"type": "user", "origin": {"kind": "peer"}, "message": {"role": "user", "content": text + " extra"}},
            {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "prompt",
             "isMeta": True, "origin": {"kind": "human", "body": text}}},
            {"type": "assistant", "origin": {"kind": "peer"}, "message": {"role": "assistant", "content": text}},
        ))
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=39)):
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "pending")
        self.assertFalse(archive.exists())
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)):
            result = send.release_director_batch("recipient", force=True)
        self.assertEqual(result.outcome, "failed", result.detail)
        self.assertIn(f"Group {batch.id} is undeliverable.", result.detail)
        saved = cast(dict[str, object], json.loads(archive.read_bytes()))
        self.assertEqual(saved["id"], batch.id)
        self.assertIn(batch.id, str(saved["reason"]))
        self.assertIn("Original report.", archive.read_text())
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertFalse(send.once_accepted(batch.receipt))
        notice, = self.relayed
        self.assertIn("Your grouped message is undeliverable.", notice.text)

    def test_director_group_after_a_live_owner_reaches_the_limit_proceeds(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at, owner_alive=True)
        self.assertEqual(self.send_director("Next report.").outcome, "kept")
        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              redirect_stderr(io.StringIO()) as errors):
            expired = send.release_director_batch("recipient", force=True)
            self.assertEqual(expired.outcome, "failed", expired.detail)
            self.assertEqual(errors.getvalue(), expired.detail + "\n")
            self.assertIn(f"Group {batch.id} is undeliverable.", expired.detail)
            archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
            self.assertTrue(archive.is_file())
            notice, = self.relayed
            self.assertIn("Your grouped message is undeliverable.", notice.text)
            result = send.release_director_batch("recipient", force=True)
        self.assertEqual(result.outcome, "sent", result.detail)
        delivered, = self.relayed[1:]
        self.assertNotEqual(delivered.key, batch.receipt)
        self.assertIn("Next report.", delivered.text)
        self.assertNotIn("Original report.", delivered.text)
        self.assertFalse(review_hold.has_producer_batch(key))

    def test_an_ordinary_send_reports_the_director_group_it_archives(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at)
        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              redirect_stderr(io.StringIO()) as errors):
            result = self.send_director("Next report.")
        self.assertEqual(result.outcome, "kept", result.detail)
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        self.assertTrue(archive.is_file())
        saved = cast(dict[str, object], json.loads(archive.read_bytes()))
        self.assertIn(f"Group {batch.id} is undeliverable.", errors.getvalue())
        self.assertEqual(errors.getvalue(), f"{saved['reason']} The undeliverable group is saved in {archive}.\n")
        notice, = self.relayed
        self.assertIn("Your grouped message is undeliverable.", notice.text)

    def test_director_group_accepts_a_ready_claim_with_a_receipt_at_the_limit(self) -> None:
        at = self.director_batch()
        key, batch, text = self.pending_director_group(at, owner_alive=True, ready=True)
        source = self.root / ".claude2/projects/original/recipient.jsonl"
        source.parent.mkdir(parents=True)
        _ = source.write_text(stream({"type": "user", "origin": {"kind": "peer"},
                                      "message": {"role": "user", "content": text}}))
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=39)):
            self.assertEqual(send.release_director_batch("recipient").outcome, "pending")
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)):
            result = send.release_director_batch("recipient")
        self.assertEqual(result, send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertTrue(send.once_accepted(batch.receipt))
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertEqual(self.relayed, [])

    def test_an_early_receipt_query_allows_one_director_delivery(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at, ready=True)
        saved = (send.STATE / "keys.json").read_bytes()
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=39)):
            self.check_receipt_query_during_reservation_fault(key, batch.receipt)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(send.main(["once-receipt", batch.receipt]), send.EXIT["pending"])
            self.assertEqual((send.STATE / "keys.json").read_bytes(), saved)
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "sent")
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertEqual([entry.key for entry in self.relayed], [batch.receipt])

        _, queued, _ = self.pending_director_group(at, ready=True)
        address = send.staff_queue_key(self.staff_rows["recipient"].id)
        entry = send.Message(address, "send.py", "Grouped messages", "Original report.", queued.receipt,
                             sent_header="", once_per_key=True, review_batch=True)
        send.enqueue(entry, "Fixture queue entry", at, director_group=True)
        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=39)),
              redirect_stdout(io.StringIO())):
            self.assertEqual(send.main(["once-receipt", queued.receipt]), send.EXIT["skipped"])
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")
        self.assertEqual([entry["key"] for entry in send.read_queue(send.queue_path(address))], [queued.receipt])
        self.assertEqual([entry.key for entry in self.relayed], [batch.receipt])

    def test_receipt_queries_leave_the_ready_claim_for_a_due_match(self) -> None:
        at = self.director_batch()
        key, batch, text = self.pending_director_group(at, ready=True)
        saved = (send.STATE / "keys.json").read_bytes()
        for second in (39, 40):
            with (self.subTest(second=second),
                  mock.patch.object(send, "now", return_value=at + timedelta(seconds=second)),
                  redirect_stdout(io.StringIO())):
                self.check_receipt_query_during_reservation_fault(key, batch.receipt)
                self.assertEqual(send.main(["once-receipt", batch.receipt]), send.EXIT["pending"])
                self.assertEqual((send.STATE / "keys.json").read_bytes(), saved)
        source = self.root / ".claude2/projects/original/recipient.jsonl"
        source.parent.mkdir(parents=True)
        _ = source.write_text(stream({"type": "user", "origin": {"kind": "peer"},
                                      "message": {"role": "user", "content": text}}))
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)):
            result = send.release_director_batch("recipient", force=True)
        self.assertEqual(result, send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertTrue(send.once_accepted(batch.receipt))
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertEqual(self.relayed, [])

    def test_a_due_receipt_query_leaves_the_queue_and_claim_for_the_limit_report(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at, owner_alive=True, ready=True)
        address = send.staff_queue_key(self.staff_rows["recipient"].id)
        entry = send.Message(address, "send.py", "Grouped messages", "Original report.", batch.receipt,
                             sent_header="", once_per_key=True, review_batch=True)
        send.enqueue(entry, "Fixture queue entry", at, director_group=True)
        saved = (send.STATE / "keys.json").read_bytes()
        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO())):
            queue = send.queue_path(address)
            queued = queue.read_bytes()
            self.check_receipt_query_during_reservation_fault(key, batch.receipt)
            self.assertEqual(queue.read_bytes(), queued)
            self.assertEqual(send.main(["once-receipt", batch.receipt]), send.EXIT["pending"])
            self.assertEqual((send.STATE / "keys.json").read_bytes(), saved)
            result = send.release_director_batch("recipient", force=True)
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")
        self.assertIn(f"Group {batch.id} is undeliverable.", result.detail)
        self.assertEqual(errors.getvalue().splitlines(), [result.detail])
        self.assertFalse(send.once_accepted(batch.receipt))
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertFalse(send.queue_path(address).exists())
        self.assertEqual([entry.key for entry in self.relayed], [f"{batch.receipt}:undeliverable:staff:fixture"])
        self.assertEqual([entry["detail"] for entry in self.log() if entry.get("key") == batch.receipt], [result.detail])

    def test_director_group_ends_when_the_receipt_scan_times_out_at_the_limit(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at)
        elapsed = 39.0

        def scan(_receipt: send.RelayTranscriptReceipt) -> TimeoutError:
            nonlocal elapsed
            elapsed += operation_deadline.remaining()
            return TimeoutError("Scan deadline passed")

        with (mock.patch.object(send, "director_relay_transcript_received", side_effect=scan),
              mock.patch.object(send, "now", side_effect=lambda: at + timedelta(seconds=elapsed)),
              mock.patch.object(time, "monotonic", side_effect=lambda: elapsed)):
            before = send.release_director_batch("recipient", force=True)
            self.assertIn("Scan deadline passed", before.detail)
            self.assertEqual(review_hold.reserved_batch(key), batch)
            self.assertEqual(elapsed, 40)
            result = send.release_director_batch("recipient", force=True)
        self.assertEqual(elapsed, 80)
        self.assertIn("The transcript did not confirm delivery within the saved limit.", result.detail)
        self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY)

    def test_director_timer_keeps_the_group_when_listing_the_home_folder_times_out(self) -> None:
        at = self.director_batch()
        key, batch, receipt = self.pending_director_group(at)
        home = self.root / "receipt-home"
        source = home / ".claude2/projects/original/recipient.jsonl"
        source.parent.mkdir(parents=True)
        _ = source.write_text(stream({"type": "user", "origin": {"kind": "peer"},
                                      "message": {"role": "user", "content": receipt}}))
        address = send.staff_queue_key(self.staff_rows["recipient"].id)
        entry = send.Message(address, "send.py", "Grouped messages", "Original report.", batch.receipt,
                             sent_header="", once_per_key=True, review_batch=True)
        send.enqueue(entry, "Fixture queue entry", at, director_group=True)
        queue = send.queue_path(address)
        keys = send.STATE / "keys.json"
        queued, saved = queue.read_bytes(), keys.read_bytes()
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        review_root = key.state_path.parent.parent
        scandir = os.scandir

        def scan(path: str | os.PathLike[str]) -> object:
            if Path(path) == home:
                raise TimeoutError(errno.ETIMEDOUT, "Fixture home folder read timed out")
            return scandir(path)

        with (mock.patch.dict(os.environ, {"HOME": str(home), "CLAUDE_CONFIG_DIR": ""}),
              mock.patch.object(review_hold, "_review_root", return_value=review_root),
              mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              mock.patch.object(os, "scandir", side_effect=scan),
              redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
            self.assertEqual(result.outcome, "pending", result.detail)
            self.assertIn("Fixture home folder read timed out", result.detail)
            self.assertEqual(review_hold.reserved_batch(key), batch)
            self.assertEqual(keys.read_bytes(), saved)
            self.assertEqual(queue.read_bytes(), queued)
            self.assertFalse(archive.exists())
            self.assertEqual(errors.getvalue(), "")
            self.assertEqual(self.relayed, [])
            self.assertFalse(any(row.get("key") == batch.receipt for row in self.log()))
            os.environ["CLAUDE_CONFIG_DIR"] = "~/.claude2"
            retry = send.release_director_batch("recipient", force=True)
        self.assertEqual(retry, send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertTrue(send.once_accepted(batch.receipt))

    def test_director_timer_finds_a_receipt_after_an_account_directory_check_fails(self) -> None:
        at = self.director_batch()
        key, batch, receipt = self.pending_director_group(at)
        unreadable = self.root / ".claude2"
        unreadable.mkdir()
        source = self.root / ".claude3/projects/original/recipient.jsonl"
        source.parent.mkdir(parents=True)
        _ = source.write_text(stream({"type": "user", "origin": {"kind": "peer"},
                                      "message": {"role": "user", "content": receipt}}))
        stat = Path.stat

        def check(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if path == unreadable:
                raise OSError(errno.EIO, "Fixture account directory check failed")
            return stat(path, follow_symlinks=follow_symlinks)

        with (mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": ""}),
              mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              mock.patch.object(Path, "stat", autospec=True, side_effect=check) as checked,
              redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
        checked.assert_any_call(unreadable)
        self.assertEqual(result, send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertTrue(send.once_accepted(batch.receipt))
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(self.relayed, [])

    def test_director_timer_reads_the_account_returned_before_a_listing_error(self) -> None:
        self.check_director_timer_partial_home_listing(receipt_found=True)

    def test_director_timer_keeps_the_group_when_an_open_home_listing_reports_enoent(self) -> None:
        self.check_director_timer_partial_home_listing(receipt_found=False)

    def test_director_timer_checks_later_accounts_after_a_transcript_symlink_loop(self) -> None:
        at = self.director_batch()
        key, batch, receipt = self.pending_director_group(at)
        loop = self.root / ".claude2/projects/original/recipient.jsonl"
        loop.parent.mkdir(parents=True)
        loop.symlink_to(loop.name)
        resolve = Path.resolve

        def resolve_on_python312(path: Path, strict: bool = False) -> Path:
            if path == loop:
                raise RuntimeError("Fixture transcript symlink loop")
            return resolve(path, strict=strict)

        with (mock.patch.object(Path, "resolve", autospec=True, side_effect=resolve_on_python312),
              mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
            self.assertEqual(result.outcome, "pending", result.detail)
            self.assertEqual(review_hold.reserved_batch(key), batch)
            readable = self.root / ".claude3/projects/original/recipient.jsonl"
            readable.parent.mkdir(parents=True)
            _ = readable.write_text(stream({"type": "user", "origin": {"kind": "peer"},
                                            "message": {"role": "user", "content": receipt}}))
            retry = send.release_director_batch("recipient", force=True)
        self.assertEqual(retry, send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertTrue(send.once_accepted(batch.receipt))
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(self.relayed, [])

    def test_director_timer_keeps_the_group_when_the_plain_transcript_check_reports_eloop(self) -> None:
        at = self.director_batch()
        key, batch, receipt = self.pending_director_group(at)
        source = self.root / ".claude2/projects/original/recipient.jsonl"
        source.parent.mkdir(parents=True)
        _ = source.write_text(stream({"type": "user", "origin": {"kind": "peer"},
                                      "message": {"role": "user", "content": receipt}}))
        compressed = subprocess.run(["zstd", "-q", "-c"], input=b'{"type":"assistant"}\n',
                                    capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        _ = source.with_suffix(".jsonl.zst").write_bytes(compressed.stdout)
        plain = source.resolve(strict=True)
        stat = Path.stat
        checks = 0

        def read_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            nonlocal checks
            if path == plain:
                checks += 1
                if checks == 2:
                    raise OSError(errno.ELOOP, "Fixture transcript source check failed")
            return stat(path, follow_symlinks=follow_symlinks)

        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              mock.patch.object(Path, "stat", autospec=True, side_effect=read_stat),
              redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
        self.assertEqual(checks, 2)
        self.assertEqual(result.outcome, "pending", result.detail)
        self.assertIn("Fixture transcript source check failed", result.detail)
        self.assertEqual(review_hold.reserved_batch(key), batch)
        self.assertFalse(archive.exists())
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(self.relayed, [])

    def test_director_timer_keeps_the_group_when_an_open_transcript_reports_enoent(self) -> None:
        self.check_director_timer_transcript_stream_fault("read")

    def test_director_timer_accepts_the_receipt_when_closing_the_transcript_fails(self) -> None:
        self.check_director_timer_transcript_stream_fault("close")

    def test_director_timer_finds_the_receipt_with_an_invalid_override(self) -> None:
        self.check_director_timer_receipt_after_a_home_lookup_error("override")

    def test_director_timer_finds_the_receipt_in_an_absolute_override_after_home_lookup_fails(self) -> None:
        self.check_director_timer_receipt_after_a_home_lookup_error("home")

    def test_director_timer_keeps_the_group_after_a_receipt_stat_fails(self) -> None:
        at = self.director_batch()
        key, batch, receipt = self.pending_director_group(at)
        source = self.root / ".claude2/projects/original/recipient.jsonl"
        source.parent.mkdir(parents=True)
        peer = stream({"type": "user", "origin": {"kind": "peer"},
                       "message": {"role": "user", "content": receipt}})
        _ = source.write_text(peer)
        unreadable = source.resolve(strict=True)
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        keys = send.STATE / "keys.json"
        saved = keys.read_bytes()
        stat = Path.stat

        def read_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if path == unreadable:
                raise OSError(errno.EIO, "Fixture receipt stat failed")
            return stat(path, follow_symlinks=follow_symlinks)

        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              mock.patch.object(Path, "stat", autospec=True, side_effect=read_stat),
              redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
            self.assertEqual(result.outcome, "pending", result.detail)
            self.assertIn("Fixture receipt stat failed", result.detail)
            self.assertEqual(keys.read_bytes(), saved)
            self.assertEqual(review_hold.reserved_batch(key), batch)
            readable = self.root / ".claude3/projects/original/recipient.jsonl"
            readable.parent.mkdir(parents=True)
            _ = readable.write_text(peer)
            retry = send.release_director_batch("recipient", force=True)
        self.assertEqual(retry, send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertTrue(send.once_accepted(batch.receipt))
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertFalse(archive.exists())
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(self.relayed, [])

    def test_director_timer_keeps_the_claim_and_queue_when_zstd_cannot_start(self) -> None:
        at = self.director_batch()
        key, batch, receipt = self.pending_director_group(at)
        source = self.root / ".claude2/projects/original/recipient.jsonl.zst"
        source.parent.mkdir(parents=True)
        peer = stream({"type": "user", "origin": {"kind": "peer"},
                       "message": {"role": "user", "content": receipt}})
        compressed = subprocess.run(["zstd", "-q", "-c"], input=peer.encode(), capture_output=True,
                                    check=True, timeout=TEST_HANG_GUARD_SECS)
        _ = source.write_bytes(compressed.stdout)
        address = send.staff_queue_key(self.staff_rows["recipient"].id)
        entry = send.Message(address, "send.py", "Grouped messages", "Original report.", batch.receipt,
                             sent_header="", once_per_key=True, review_batch=True)
        send.enqueue(entry, "Fixture queue entry", at, director_group=True)
        queue = send.queue_path(address)
        keys = send.STATE / "keys.json"
        queued, saved = queue.read_bytes(), keys.read_bytes()
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)

        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              redirect_stderr(io.StringIO()) as errors):
            with mock.patch.object(transcripts, "_decoder_command", return_value=[str(self.root / "missing-zstd")]):
                result = send.release_director_batch("recipient", force=True)
            self.assertEqual(result.outcome, "pending", result.detail)
            self.assertIn("Cannot start zstd", result.detail)
            self.assertEqual(keys.read_bytes(), saved)
            self.assertEqual(queue.read_bytes(), queued)
            self.assertEqual(review_hold.reserved_batch(key), batch)
            retry = send.release_director_batch("recipient", force=True)
        self.assertEqual(retry, send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertTrue(send.once_accepted(batch.receipt))
        self.assertFalse(archive.exists())
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(self.relayed, [])

    def test_director_timer_reads_the_project_returned_before_a_listing_error(self) -> None:
        self.check_director_timer_partial_project_listing(receipt_found=True)

    def test_director_timer_keeps_the_group_when_decode_fails_after_archive_removal(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at)
        source = self.root / ".claude2/projects/original/recipient.jsonl.zst"
        source.parent.mkdir(parents=True)
        content = b"Invalid compressed data"
        _ = source.write_bytes(content)
        address = send.staff_queue_key(self.staff_rows["recipient"].id)
        entry = send.Message(address, "send.py", "Grouped messages", "Original report.", batch.receipt,
                             sent_header="", once_per_key=True, review_batch=True)
        send.enqueue(entry, "Fixture queue entry", at, director_group=True)
        queue = send.queue_path(address)
        keys = send.STATE / "keys.json"
        queued, saved = queue.read_bytes(), keys.read_bytes()
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        decoder_input: bytes | None = None

        def fail_decode(opened: Path | BinaryIO, _output: BinaryIO, *, timeout: float | None = None) -> None:
            nonlocal decoder_input
            self.assertIsNotNone(timeout)
            source.unlink()
            if not isinstance(opened, Path):
                decoder_input = opened.read()
            raise subprocess.CalledProcessError(1, "zstd")

        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              mock.patch.object(transcripts, "decompress_transcript", side_effect=fail_decode),
              redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
        self.assertEqual(result.outcome, "pending", result.detail)
        self.assertIn("zstd", result.detail)
        self.assertEqual(decoder_input, content)
        self.assertEqual(review_hold.reserved_batch(key), batch)
        self.assertEqual(keys.read_bytes(), saved)
        self.assertEqual(queue.read_bytes(), queued)
        self.assertFalse(archive.exists())
        self.assertFalse(any(row.get("key") == batch.receipt for row in self.log()))
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(self.relayed, [])

    def test_director_timer_keeps_the_group_when_an_open_project_listing_reports_enoent(self) -> None:
        self.check_director_timer_partial_project_listing(receipt_found=False)

    def test_director_timer_checks_the_caller_deadline_between_accounts(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at)
        homes = {self.root / ".claude2", self.root / ".claude3"}
        for home in homes:
            home.mkdir()
        keys = send.STATE / "keys.json"
        saved = keys.read_bytes()
        stat = Path.stat
        checked: list[Path] = []
        clock = 100.0

        def read_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            nonlocal clock
            if path in homes:
                checked.append(path)
                clock = 100.1
            return stat(path, follow_symlinks=follow_symlinks)

        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              mock.patch.object(time, "monotonic", side_effect=lambda: clock),
              mock.patch.object(Path, "stat", autospec=True, side_effect=read_stat),
              mock.patch.object(review_hold, "_run_timer", return_value=True),
              operation_deadline.within(100.1), redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
        self.assertEqual(len(checked), 1, checked)
        self.assertEqual(result.outcome, "pending", result.detail)
        self.assertIn("deadline passed", result.detail)
        self.assertEqual(keys.read_bytes(), saved)
        self.assertEqual(review_hold.reserved_batch(key), batch)
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(self.relayed, [])

    def test_director_timer_finds_a_receipt_after_another_transcript_times_out(self) -> None:
        self.check_director_timer_transcript_timeout(receipt_in_second_file=True)

    def test_director_timer_waits_one_delivery_timeout_after_the_saved_limit(self) -> None:
        self.check_director_timer_transcript_timeout(receipt_in_second_file=False)

    def test_a_short_caller_deadline_keeps_a_claim_after_a_project_folder_timeout(self) -> None:
        at = self.director_batch()
        key, batch, receipt = self.pending_director_group(at)
        address = send.staff_queue_key(self.staff_rows["recipient"].id)
        entry = send.Message(address, "send.py", "Grouped messages", "Original report.", batch.receipt,
                             sent_header="", once_per_key=True, review_batch=True)
        send.enqueue(entry, "Fixture queue entry", at, director_group=True)
        queue = send.queue_path(address)
        keys = send.STATE / "keys.json"
        queued, saved = queue.read_bytes(), keys.read_bytes()
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        first, last = self.root / ".claude2", self.root / ".claude3"
        (first / "projects").mkdir(parents=True)
        source = last / "projects/original/recipient.jsonl"
        source.parent.mkdir(parents=True)
        _ = source.write_text(stream({"type": "user", "origin": {"kind": "peer"},
                                      "message": {"role": "user", "content": receipt}}))
        elapsed = 80.0
        scandir = os.scandir

        def list_projects(path: str | os.PathLike[str]) -> object:
            nonlocal elapsed
            if Path(path) == last / "projects":
                self.assertAlmostEqual(operation_deadline.remaining(), 0.1)
                elapsed = 80.1
                raise TimeoutError(errno.ETIMEDOUT, "Fixture project folder read timed out")
            return scandir(path)

        # A fixture timer: a real systemctl call cannot finish inside the 0.1 s deadline on a slow host.
        with (mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": ""}),
              mock.patch.object(send, "now", side_effect=lambda: at + timedelta(seconds=elapsed)),
              mock.patch.object(time, "monotonic", side_effect=lambda: elapsed),
              mock.patch.object(review_hold, "_run_timer", return_value=True),
              redirect_stderr(io.StringIO()) as errors):
            with (operation_deadline.within(80.1),
                  mock.patch.object(os, "scandir", side_effect=list_projects)):
                result = send.release_director_batch("recipient", force=True)
            self.assertEqual(result.outcome, "pending", result.detail)
            self.assertIn("Fixture project folder read timed out", result.detail)
            self.assertEqual(review_hold.reserved_batch(key), batch)
            self.assertEqual(keys.read_bytes(), saved)
            self.assertEqual(queue.read_bytes(), queued)
            self.assertFalse(archive.exists())
            self.assertEqual(errors.getvalue(), "")
            self.assertEqual(self.relayed, [])
            retry = send.release_director_batch("recipient", force=True)
        self.assertEqual(retry, send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertFalse(archive.exists())
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(self.relayed, [])
        self.assertFalse(any(entry.get("key") == batch.receipt for entry in self.log()))

    def test_a_short_caller_deadline_keeps_a_due_director_claim_for_the_next_scan(self) -> None:
        at = self.director_batch()
        key, batch, receipt = self.pending_director_group(at)
        address = send.staff_queue_key(self.staff_rows["recipient"].id)
        entry = send.Message(address, "send.py", "Grouped messages", "Original report.", batch.receipt,
                             sent_header="", once_per_key=True, review_batch=True)
        send.enqueue(entry, "Fixture queue entry", at, director_group=True)
        queue = send.queue_path(address)
        keys = send.STATE / "keys.json"
        queued, saved = queue.read_bytes(), keys.read_bytes()
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        clock = 100.0

        def scan(_receipt: send.RelayTranscriptReceipt) -> TimeoutError:
            nonlocal clock
            self.assertEqual(operation_deadline.remaining(), 2)
            clock += 2
            return TimeoutError("Scan deadline passed")

        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              mock.patch.object(time, "monotonic", side_effect=lambda: clock),
              redirect_stderr(io.StringIO()) as errors):
            with (operation_deadline.within(clock + 2),
                  mock.patch.object(send, "director_relay_transcript_received", side_effect=scan)):
                first = send.release_director_batch("recipient", force=True, stopped=True)
            self.assertEqual(first.outcome, "pending", first.detail)
            self.assertEqual(review_hold.reserved_batch(key), batch)
            self.assertEqual(keys.read_bytes(), saved)
            self.assertEqual(queue.read_bytes(), queued)
            self.assertFalse(archive.exists())
            self.assertEqual(errors.getvalue(), "")
            self.assertEqual(self.relayed, [])
            self.assertFalse(any(entry.get("key") == batch.receipt for entry in self.log()))
            source = self.root / ".claude2/projects/original/recipient.jsonl"
            source.parent.mkdir(parents=True)
            _ = source.write_text(stream({"type": "user", "origin": {"kind": "peer"},
                                          "message": {"role": "user", "content": receipt}}))
            second = send.release_director_batch("recipient", force=True, stopped=True)
        self.assertEqual(second, send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertTrue(send.once_accepted(batch.receipt))
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertFalse(archive.exists())
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(self.relayed, [])

    def test_a_lifecycle_scan_that_times_out_across_the_limit_keeps_the_claim(self) -> None:
        at = self.director_batch()
        key, batch, receipt = self.pending_director_group(at)
        address = send.staff_queue_key(self.staff_rows["recipient"].id)
        entry = send.Message(address, "send.py", "Grouped messages", "Original report.", batch.receipt,
                             sent_header="", once_per_key=True, review_batch=True)
        queue = send.queue_path(address)
        keys = send.STATE / "keys.json"
        saved = keys.read_bytes()
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        source = self.root / ".claude2/projects/original/recipient.jsonl.zst"
        source.parent.mkdir(parents=True)
        peer = stream({"type": "user", "origin": {"kind": "peer"},
                       "message": {"role": "user", "content": receipt}})
        compressed = subprocess.run(["zstd", "-q", "-c"], input=peer.encode(), capture_output=True,
                                    check=True, timeout=TEST_HANG_GUARD_SECS)
        _ = source.write_bytes(compressed.stdout)
        elapsed = 39.8
        queued = b""

        def decode(_source: BinaryIO, _output: BinaryIO, *, timeout: float | None = None) -> None:
            nonlocal elapsed, queued
            self.assertIsNotNone(timeout)
            assert timeout is not None
            self.assertAlmostEqual(timeout, 0.1)
            send.enqueue(entry, "Fixture queue entry", at, director_group=True)
            queued = queue.read_bytes()
            elapsed = 40.1
            raise subprocess.TimeoutExpired("zstd", timeout)

        with (mock.patch.object(send, "now", side_effect=lambda: at + timedelta(seconds=elapsed)),
              mock.patch.object(time, "monotonic", side_effect=lambda: elapsed)):
            with (operation_deadline.within(39.9), redirect_stderr(io.StringIO()) as errors,
                  mock.patch.object(transcripts, "decompress_transcript", side_effect=decode) as decoder):
                send.release_director_batch_for_lifecycle("recipient", stopped=True)
            decoder.assert_called_once()
            self.assertEqual(review_hold.reserved_batch(key), batch)
            self.assertEqual(keys.read_bytes(), saved)
            self.assertEqual(queue.read_bytes(), queued)
            self.assertFalse(archive.exists())
            self.assertIn("transcript decode timed out", errors.getvalue())
            self.assertFalse(any(entry.get("key") == batch.receipt for entry in self.log()))
            self.assertEqual(self.relayed, [])
            with redirect_stderr(io.StringIO()) as retry_errors:
                send.release_director_batch_for_lifecycle("recipient", stopped=True)
        self.assertEqual(retry_errors.getvalue(), "")
        self.assertTrue(send.once_accepted(batch.receipt))
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertFalse(archive.exists())
        self.assertEqual(self.relayed, [])

    def test_director_group_sends_one_notice_to_the_sender_at_its_limit(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at, owner_alive=True, ready=True)
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)):
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "failed")
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")
        self.assertEqual(len(self.relayed), 1)
        notice, = self.relayed
        self.assertEqual(notice.to, f"uds:{self.root / 'fixture.sock'}")
        self.assertEqual(notice.key, f"{batch.receipt}:undeliverable:staff:fixture")
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        self.assertIn(str(archive), notice.text)
        self.assertNotIn("Original report.", notice.text)

    def test_director_group_settles_after_using_the_scan_deadline(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at)
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        real_monotonic = time.monotonic
        elapsed = 0.0

        def scan(_receipt: send.RelayTranscriptReceipt) -> TimeoutError:
            nonlocal elapsed
            elapsed += operation_deadline.remaining() + 0.01
            return TimeoutError("Scan deadline passed")

        with (mock.patch.object(send, "now", side_effect=lambda: at + timedelta(seconds=40 + elapsed)),
              mock.patch.object(time, "monotonic", side_effect=lambda: real_monotonic() + elapsed),
              mock.patch.object(send, "director_relay_transcript_received", side_effect=scan) as scanned,
              operation_deadline.within(real_monotonic() + 80), redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
        scanned.assert_called_once()
        self.assertIn("The transcript did not confirm delivery within the saved limit.", result.detail)
        self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY)
        self.assertTrue(archive.is_file())
        self.assertEqual(errors.getvalue().splitlines(), [result.detail])
        notice, = self.relayed
        self.assertIn(str(archive), notice.text)

    def test_director_group_settles_after_compressed_decode_uses_the_deadline(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at)
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        source = self.root / ".claude2/projects/original/recipient.jsonl.zst"
        source.parent.mkdir(parents=True)
        source.touch()
        real_monotonic = time.monotonic
        elapsed = 0.0

        def decode(command: list[str], **_options: object) -> object:
            nonlocal elapsed
            if command[0] == "zstd":
                elapsed += 41
                return subprocess.CompletedProcess(command, 0, b"", b"")
            return cast(object, mock.DEFAULT)

        with (mock.patch.object(send, "now", side_effect=lambda: at + timedelta(seconds=40 + elapsed)),
              mock.patch.object(time, "monotonic", side_effect=lambda: real_monotonic() + elapsed),
              mock.patch.object(subprocess, "run", wraps=subprocess.run, side_effect=decode),
              operation_deadline.within(real_monotonic() + 80), redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
        self.assertEqual(elapsed, 41)
        self.assertIn("The transcript did not confirm delivery within the saved limit.", result.detail)
        self.assertEqual(errors.getvalue().splitlines(), [result.detail])
        self.assertTrue(archive.is_file())
        self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY)

        self.assertEqual([entry["detail"] for entry in self.log() if entry.get("key") == batch.receipt],
                         [result.detail])
        notice, = self.relayed
        self.assertIn(str(archive), notice.text)

    def test_director_group_settles_a_timely_receipt_after_the_deadline(self) -> None:
        self.check_director_receipt_at_deadline(late=False)

    def test_director_group_settles_a_receipt_match_that_finishes_late(self) -> None:
        self.check_director_receipt_at_deadline(late=True)

    def test_director_group_settles_a_match_when_the_scan_crosses_its_limit(self) -> None:
        self.check_director_scan_crosses_limit("match")

    def test_director_group_reports_a_miss_when_the_scan_crosses_its_limit(self) -> None:
        self.check_director_scan_crosses_limit("miss")

    def test_director_group_stays_pending_when_the_scan_times_out_across_its_limit(self) -> None:
        self.check_director_scan_crosses_limit("timeout")

    def test_director_group_keeps_the_reservation_after_a_scan_timeout_before_the_limit(self) -> None:
        self.check_director_scan_crosses_limit("timeout", end=39)

    def test_a_later_early_timeout_preserves_a_director_receipt_match(self) -> None:
        self.check_director_scan_results(first_matches=True)

    def test_a_later_early_timeout_preserves_a_due_director_scan_miss(self) -> None:
        self.check_director_scan_results(first_matches=False)

    def test_a_director_scan_match_requires_the_same_claim_at_settlement(self) -> None:
        self.check_director_scan_results(first_matches=True, replace_first=True)

    def test_a_stalled_director_decoder_uses_the_earlier_deadline(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at)
        source = self.root / ".claude2/projects/original/recipient.jsonl.zst"
        source.parent.mkdir(parents=True)
        source.touch()
        elapsed = 39.0
        budgets: list[float | None] = []

        def decode(_source: BinaryIO, _output: BinaryIO, *, timeout: float | None = None) -> None:
            nonlocal elapsed
            budgets.append(timeout)
            if timeout is not None:
                elapsed += timeout
                raise subprocess.TimeoutExpired("zstd", timeout)

        with (mock.patch.object(send, "now", side_effect=lambda: at + timedelta(seconds=elapsed)),
              mock.patch.object(time, "monotonic", side_effect=lambda: elapsed),
              mock.patch.object(transcripts, "decompress_transcript", side_effect=decode),
              redirect_stderr(io.StringIO()) as errors):
            with operation_deadline.within(39.25):
                early = send.release_director_batch("recipient", force=True)
            self.assertIn("transcript decode timed out", early.detail)
            self.assertEqual(review_hold.reserved_batch(key), batch)
            self.assertEqual(self.relayed, [])
            elapsed = 39.0
            crossing = send.release_director_batch("recipient", force=True)
            self.assertEqual(crossing.outcome, "pending")
            self.assertIn("transcript decode timed out", crossing.detail)
            self.assertEqual(review_hold.reserved_batch(key), batch)
            result = send.release_director_batch("recipient", force=True)
        self.assertEqual(budgets, [0.25, 1.0, 40.0])
        self.assertIn(f"Group {batch.id} is undeliverable.", result.detail)
        self.assertEqual(errors.getvalue().splitlines(), [result.detail])
        self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY)

    def test_director_group_retries_an_archive_write_before_reporting(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at)
        timers = FakeProducerTimers(self.root)
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)

        def write(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if path == archive and send.as_dict(send.loads(text)).get("relay_limit_reached") is True:
                raise OSError(errno.EIO, "Fixture archive write failed")
            write_text_atomic(path, text, new_file_mode=new_file_mode)

        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)):
            with (mock.patch.object(send, "write_atomic", side_effect=write),
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(send.main(timers.active_callbacks()[-1].callback), send.EXIT["failed"])
            self.assertIn("Fixture archive write failed", output.getvalue())
            self.assertEqual(errors.getvalue(), "")
            self.assertFalse(archive.exists())
            self.assertEqual(self.relayed, [])
            self.assertEqual(review_hold.reserved_batch(key), batch)
            self.assertFalse(any(entry.get("key") == batch.receipt for entry in self.log()))
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(send.main(timers.active_callbacks()[-1].callback), send.EXIT["failed"])
        report = errors.getvalue().strip()
        self.assertIn(f"Group {batch.id} is undeliverable.", report)
        self.assertEqual(output.getvalue().splitlines(), [f"FAILED: {report}"])
        self.assertEqual([entry["detail"] for entry in self.log() if entry.get("key") == batch.receipt], [report])
        self.assertIs(send.as_dict(send.loads(archive.read_text())).get("relay_limit_reached"), True)
        self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY)
        notice, = self.relayed
        self.assertIn(str(archive), notice.text)

    def test_director_group_does_not_report_again_after_a_failed_settlement_write(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at, owner_alive=True, ready=True)
        timers = FakeProducerTimers(self.root)

        def write(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if path == key.state_path and send.as_dict(send.loads(text)).get("releasing") is None:
                raise OSError("Fixture settlement write failed")
            write_text_atomic(path, text, new_file_mode=new_file_mode)

        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              redirect_stdout(io.StringIO()) as output):
            with (mock.patch.object(review_hold, "write_text_atomic", side_effect=write),
                  redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(send.main(timers.active_callbacks()[-1].callback), send.EXIT["failed"])
            self.assertIn("Fixture settlement write failed", output.getvalue())
            self.assertEqual(review_hold.reserved_batch(key), batch)
            with redirect_stdout(io.StringIO()) as retry_output, redirect_stderr(io.StringIO()) as retry_errors:
                self.assertEqual(send.main(timers.active_callbacks()[-1].callback), send.EXIT["failed"])
        first_report = errors.getvalue().strip()
        self.assertIn(f"Group {batch.id} is undeliverable.", first_report)
        self.assertEqual(output.getvalue().splitlines().count(f"FAILED: {first_report}"), 1)
        self.assertEqual(retry_output.getvalue(), "")
        self.assertEqual(retry_errors.getvalue(), "")
        self.assertEqual([entry["detail"] for entry in self.log() if entry.get("key") == batch.receipt], [first_report])
        self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY)
        notice, = self.relayed
        self.assertEqual(notice.key, f"{batch.receipt}:undeliverable:staff:fixture")

    def test_director_group_keeps_the_reservation_when_queue_sync_fails(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at, owner_alive=True, ready=True)
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        address = send.staff_queue_key(self.staff_rows["recipient"].id)
        queue_sync = mock.Mock(side_effect=OSError("Fixture queue sync failed"))

        def sync(path: Path) -> None:
            if path == send.STATE / "queue":
                queue_sync()
            atomic_file.sync_folder(path)

        def write(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            write_text_atomic(path, text, new_file_mode=new_file_mode)
            if path == archive and not queue_sync.called:
                message = send.Message(address, "send.py", "Grouped messages", "Original report.", batch.receipt,
                                       sent_header="", once_per_key=True, review_batch=True)
                send.enqueue(message, "Fixture queue entry", at, director_group=True)

        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)):
            with (mock.patch.object(send, "write_atomic", side_effect=write),
                  mock.patch.object(send, "sync_folder", side_effect=sync), redirect_stderr(io.StringIO()) as errors):
                result = send.release_director_batch("recipient", force=True)
            self.assertIn("Fixture queue sync failed", result.detail)
            self.assertEqual(review_hold.reserved_batch(key), batch)
            after = send.release_director_batch("recipient", force=True)
        queue_sync.assert_called_once()
        self.assertEqual(after.outcome, "failed")
        report = errors.getvalue().strip()
        self.assertIn(f"Group {batch.id} is undeliverable.", report)
        self.assertEqual([entry["detail"] for entry in self.log() if entry.get("key") == batch.receipt], [report])
        self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY)
        notice, = self.relayed
        self.assertEqual(notice.key, f"{batch.receipt}:undeliverable:staff:fixture")

    def test_director_group_blocks_mailbox_delivery_until_queue_rewrite_succeeds(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at, owner_alive=True, ready=True)
        timers = FakeProducerTimers(self.root)
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        address = send.staff_queue_key(self.staff_rows["recipient"].id)
        queue = send.queue_path(address)

        def write(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            write_text_atomic(path, text, new_file_mode=new_file_mode)
            if path == archive and not queue.exists():
                entry = send.Message(address, "send.py", "Grouped messages", "Original report.", batch.receipt,
                                     sent_header="", once_per_key=True, review_batch=True)
                send.enqueue(entry, "Fixture queue entry", at, director_group=True)

        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              redirect_stdout(io.StringIO()) as output):
            with (mock.patch.object(send, "write_atomic", side_effect=write),
                  mock.patch.object(send, "_rewrite_queue", side_effect=PermissionError("Fixture queue rewrite failed")),
                  redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(send.main(timers.active_callbacks()[-1].callback), send.EXIT["failed"])
            self.assertEqual(send.pending(address), "")
            self.assertFalse(send.once_accepted(batch.receipt))
            self.assertTrue(queue.exists())
            self.assertEqual(review_hold.reserved_batch(key), batch)
            with redirect_stderr(io.StringIO()) as retry_errors:
                self.assertEqual(send.main(timers.active_callbacks()[-1].callback), send.EXIT["failed"])
        self.assertFalse(queue.exists())
        self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY)
        report = errors.getvalue().strip()
        self.assertIn(f"Group {batch.id} is undeliverable.", report)
        self.assertEqual(retry_errors.getvalue(), "")
        self.assertEqual(output.getvalue().splitlines().count(f"FAILED: {report}"), 1)
        self.assertEqual([entry["detail"] for entry in self.log() if entry.get("key") == batch.receipt], [report])
        notice, = self.relayed
        self.assertIn(str(archive), notice.text)


if __name__ == "__main__":
    _ = unittest.main()
