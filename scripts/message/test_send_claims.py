"""Test message claims."""

from __future__ import annotations

import io
import errno
import json
import math
import os
import time
import unittest
from contextlib import AbstractContextManager, redirect_stderr
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import BinaryIO, cast
from unittest import mock
from scripts.lib.atomic_file import write_text_atomic
from scripts.message import review_hold, send
from scripts.lib import operation_deadline, process_start, transcripts
from scripts.production import staff
from scripts.message import sessions
from scripts.message.send_test_support import (
    SendFixture, setUpModule as setUpModule,
)


class SendTests(SendFixture):
    def test_a_rejected_mailbox_replay_clears_its_claim_and_preserves_author_ids(self) -> None:
        self.check_managed_replay(timeout=False)

    def test_managed_staff_recovers_a_kept_worker_notice_after_a_relay_timeout(self) -> None:
        self.check_managed_replay(timeout=True)

    def test_a_queued_director_group_waits_while_the_director_is_not_live(self) -> None:
        member, _ = self.queue_director_group_for_a_stopped_director()
        starts: list[staff.StaffId] = []
        with (mock.patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()),
              mock.patch.object(review_hold, "start_kept_delivery", side_effect=starts.append),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(send.deliver_kept(member.id), send.EXIT["failed"])
        self.assertIn("the director's session is not live", errors.getvalue())
        # The mark returns after the unlock, so the run starts no new run of its own.
        self.assertEqual(starts, [])
        self.assertTrue(review_hold.kept_marker(member.id).exists())
        self.assertEqual(self.relayed, [])
        self.assertEqual(len(self.kept_entries(member)), 1)

    def test_director_group_expires_reserved_and_refused_claims_without_reading_the_refusal(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at, ready=True)
        self.set_director_claim_stage(batch, "reserved")
        self.check_director_claim_expires(key, batch, at)

        key, batch, text = self.pending_director_group(at, ready=True, body="Another report.")
        self.set_director_claim_stage(batch, "submitting")
        path = send.relay_refusal_path(text.removeprefix("Batch receipt: "))
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(path, path.name)
        with mock.patch.object(send, "relay_refusal_path", wraps=send.relay_refusal_path) as refusal_path:
            self.check_director_claim_expires(key, batch, at)
        refusal_path.assert_not_called()
        self.assertEqual(path.read_text(), path.name)

    def test_director_group_expires_when_a_claim_owner_is_live_or_unreadable(self) -> None:
        at = self.director_batch()
        for stage in ("ready", "prepared", "failed", "withdrawn", "owner-error"):
            with self.subTest(stage=stage):
                key, batch, _ = self.pending_director_group(at, owner_alive=stage != "owner-error", ready=True,
                                                           body=f"Original report. {stage}")
                if stage in ("prepared", "failed", "withdrawn"):
                    self.set_director_claim_stage(batch, stage)
                if stage == "owner-error":
                    with mock.patch.object(send, "_owner_released", side_effect=OSError(errno.EIO)):
                        self.check_director_claim_expires(key, batch, at)
                else:
                    self.check_director_claim_expires(key, batch, at)

    def test_director_group_expires_with_another_uncertain_attempt_or_key_marker(self) -> None:
        at = self.director_batch()
        for case in ("younger", "remote", "interrupted", "submitting", "codex-queue", "codex-pane", "worker-pane"):
            with self.subTest(case=case):
                key, batch, _ = self.pending_director_group(at, ready=True, body=f"Original report. {case}")
                with send.key_states() as states:
                    state = states[batch.receipt]
                    if case in ("younger", "codex-pane"):
                        attempt = send.pending_deliveries(state)["session:recipient"]
                        assert "postmaster" in attempt and "pending" in state
                        ready = attempt["postmaster"]
                        younger = send.PendingDelivery(started=(at + timedelta(seconds=10)).isoformat(),
                                                       limit_seconds=40, once_per_key=True)
                        if case == "younger":
                            younger["postmaster"] = send.RelayAcceptanceUnconfirmed(
                                stage="relay-unconfirmed", entry_id="fedcba9876543210fedcba9876543210",
                                owner_pid=ready["owner_pid"], owner_start=ready["owner_start"],
                                transcript_receipt={"session": "younger", "text": "Batch receipt: other"})
                        else:
                            younger["codex_pane_unconfirmed"] = True
                        state["pending"]["session:younger"] = younger
                    elif case == "remote":
                        state["once_remote"] = {"host": "other", "recipient": "session:recipient"}
                    elif case == "interrupted":
                        state["once_delivery_interrupted"] = True
                    elif case == "submitting":
                        state["batch_submission"] = {"stage": "submitting", "owner_pid": 987654, "owner_start": "owner"}
                    elif case == "codex-queue":
                        state["codex_batch_queue"] = {"thread": "other", "message_id": "saved", "text": "Report"}
                    else:
                        state["legacy_worker_pane"] = {"worker": "other", "session": "recipient"}
                self.check_director_claim_expires(key, batch, at)

    def test_director_group_expires_with_a_row_in_either_queue(self) -> None:
        at = self.director_batch()
        row = self.staff_rows["recipient"]
        native = send.ConversationRecipient(send.machine(), "recipient")
        for mailbox in (native, send.StaffClaudeRecipient(row.id, native)):
            with self.subTest(mailbox=mailbox):
                address = send.stable_mailbox_key(mailbox)
                key, batch, _ = self.pending_director_group(at, ready=True, body=f"Original report. {address}")
                entry = send.Message(address, "send.py", "Grouped messages", "Original report.", batch.receipt,
                                     sent_header="", once_per_key=True, review_batch=True)
                send.enqueue(entry, "Fixture queue entry", at, mailbox=mailbox, director_group=True)
                queue = send.queue_for(address) if mailbox is native else send.queue_path(address)
                self.assertTrue(queue.is_file())
                self.check_director_claim_expires(key, batch, at)
                self.assertFalse(queue.exists())

    def test_director_group_expires_with_a_staff_copy_in_a_former_session_queue(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at, ready=True)
        row = self.staff_rows["recipient"]
        native = send.ConversationRecipient(send.machine(), "recipient")
        mailbox = send.StaffClaudeRecipient(row.id, native)
        address = send.stable_mailbox_key(mailbox)
        message = send.Message(address, "fixture", "", "Original report.", batch.receipt,
                               once_per_key=True, review_batch=True)
        send.enqueue(message, "Fixture queue entry", at, mailbox=mailbox, director_group=True)
        former = send.queue_for("session:former")
        _ = send.queue_path(address).rename(former)
        before = former.read_bytes()
        self.check_director_claim_expires(key, batch, at)
        self.assertEqual(former.read_bytes(), before)

    def test_director_group_expires_if_a_transcript_scan_is_incomplete(self) -> None:
        at = self.director_batch()
        source = self.root / ".claude2/projects/original/recipient.jsonl"
        source.parent.mkdir(parents=True)
        for disappears in (False, True):
            with self.subTest(disappears=disappears):
                key, batch, _ = self.pending_director_group(at, ready=True, body=f"Original report. {disappears}")
                write_text_atomic(source, '{"type":"user"}\n{"type":"user"')
                if not disappears:
                    self.check_director_claim_expires(key, batch, at)
                    continue
                open_source = transcripts.open_transcript

                def open_transcript(path: Path, *, decode_timeout: float | None = None) -> AbstractContextManager[BinaryIO]:
                    if path == source:
                        path.unlink()
                    return open_source(path, decode_timeout=decode_timeout)

                with mock.patch.object(transcripts, "open_transcript", side_effect=open_transcript):
                    self.check_director_claim_expires(key, batch, at)

    def test_director_group_retries_the_original_staff_claim_after_the_director_moves(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at, ready=True)
        row = self.staff_rows["recipient"]
        with send.key_states() as states:
            state = states[batch.receipt]
            assert "pending" in state
            attempt = send.pending_deliveries(state)["session:recipient"]
            attempt["recipient"] = {"kind": "staff", "machine": send.machine(), "conversation": "recipient",
                                    "staff_id": str(row.id)}
            del state["pending"]["session:recipient"]
            state["pending"][send.staff_queue_key(row.id)] = attempt
        self.session("moved", "Moved", listen=True)
        del self.staff_rows["moved"]
        self.staff_rows["recipient"] = replace(row, current_session=staff.StaffId("moved"))
        self.check_stopped_director_claim_retries(key, batch, at)
        self.assertEqual(self.relayed[0].to, f"uds:{self.root / 'moved.sock'}")

    def test_director_group_expires_if_the_director_role_changes_during_the_scan(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at, ready=True)
        row = self.staff_rows["recipient"]

        def scan(_receipt: send.RelayTranscriptReceipt) -> bool:
            self.staff_rows["recipient"] = replace(row, kind="showrunner", unit_type=staff.NotUnit())
            return False

        with mock.patch.object(send, "director_relay_transcript_received", side_effect=scan):
            self.check_director_claim_expires(key, batch, at)

    def test_director_group_expires_after_an_unreadable_receipt_uses_the_extra_limit(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at, ready=True)
        real_monotonic = time.monotonic
        elapsed = 0.0

        def scan(_receipt: send.RelayTranscriptReceipt) -> TimeoutError:
            nonlocal elapsed
            elapsed += operation_deadline.remaining() + 0.01
            return TimeoutError("The transcript is still unreadable.")

        with (mock.patch.object(send, "now", side_effect=lambda: at + timedelta(seconds=41 + elapsed)),
              mock.patch.object(time, "monotonic", side_effect=lambda: real_monotonic() + elapsed),
              mock.patch.object(send, "director_relay_transcript_received", side_effect=scan) as scanned,
              redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
            self.assertEqual(result.outcome, "failed", result.detail)
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")
        scanned.assert_called_once()
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        self.assertTrue(send.read_director_group_archive(archive, batch.id).relay_limit_reached)
        self.assertEqual(errors.getvalue().splitlines(), [result.detail])
        self.assertEqual([entry["detail"] for entry in self.log() if entry.get("key") == batch.receipt], [result.detail])
        notice, = self.relayed
        self.assertEqual(notice.key, f"{batch.receipt}:undeliverable:staff:fixture")

    def test_director_group_expires_with_a_copy_in_an_implicated_queue(self) -> None:
        at = self.director_batch()
        row = self.staff_rows["recipient"]
        native = send.ConversationRecipient(send.machine(), "recipient")
        for case in ("native without flag", "staff with false flag", "replacement", "uncertain owner"):
            with self.subTest(case=case):
                key, batch, _ = self.pending_director_group(at, ready=True, body=f"Original report. {case}")
                mailbox: send.ClaudeMailbox
                if case == "replacement":
                    mailbox = send.ConversationRecipient(send.machine(), "replacement")
                    with send.key_states() as states:
                        state = states[batch.receipt]
                        due = send.pending_deliveries(state)["session:recipient"]
                        assert "pending" in state and "postmaster" in due
                        state["pending"][mailbox.address] = {
                            **due, "started": (at + timedelta(seconds=10)).isoformat(),
                            "recipient": {"kind": "conversation", "machine": send.machine(), "conversation": "replacement"},
                        }
                else:
                    mailbox = native if case == "native without flag" else send.StaffClaudeRecipient(row.id, native)
                address = send.stable_mailbox_key(mailbox)
                entry = send.Message(address, "send.py", "Grouped messages", "Original report.", batch.receipt,
                                     sent_header="", once_per_key=case in ("replacement", "uncertain owner"), review_batch=True)
                send.enqueue(entry, "Fixture queue entry", at, mailbox=mailbox, director_group=True)
                queue = send.queue_path(address) if isinstance(mailbox, send.StaffClaudeRecipient) else send.queue_for(address)
                if case == "staff with false flag":
                    saved, = send.read_queue(queue)
                    saved["once_per_key"] = False
                    write_text_atomic(queue, json.dumps(saved) + "\n")
                if case == "uncertain owner":
                    record = send.as_dict(send.loads(key.state_path.read_text()))
                    record["director_owner"] = []
                    write_text_atomic(key.state_path, json.dumps(record))
                before = queue.read_bytes()
                self.check_director_claim_expires(key, batch, at)
                self.assertEqual(queue.read_bytes(), before)
                queue.unlink()

    def test_director_group_expires_with_an_unproved_claim_recipient(self) -> None:
        at = self.director_batch()
        for case in ("unknown kind", "wrong conversation", "false keyed flag", "missing keyed flag",
                     "impossible generation PID", "blank generation start"):
            with self.subTest(case=case):
                key, batch, _ = self.pending_director_group(at, ready=True, body=f"Original report. {case}")
                with send.key_states() as states:
                    state = states[batch.receipt]
                    due = send.pending_deliveries(state)["session:recipient"]
                    assert "pending" in state
                    if case in ("unknown kind", "wrong conversation"):
                        send.as_dict(due)["recipient"] = {
                            "kind": "unknown" if case == "unknown kind" else "conversation",
                            "machine": send.machine(), "conversation": "other",
                        }
                    elif case in ("impossible generation PID", "blank generation start"):
                        due["recipient"] = {
                            "kind": "conversation", "machine": send.machine(), "conversation": "recipient",
                            "generation": {"pid": 4_194_304 if case == "impossible generation PID" else 42,
                                           "started": " " if case == "blank generation start" else "1000", "socket": ""},
                        }
                    else:
                        younger: send.PendingDelivery = {**due, "started": (at + timedelta(seconds=10)).isoformat()}
                        if case == "false keyed flag":
                            younger["once_per_key"] = False
                        else:
                            del younger["once_per_key"]
                        state["pending"]["session:younger"] = younger
                self.check_director_claim_expires(key, batch, at)

    def test_director_group_expires_with_invalid_acceptance_timestamps(self) -> None:
        at = self.director_batch()
        for field in ("last", "accepted_before"):
            for stamp in ("invalid", "2026-12-06T00:00:00"):
                with self.subTest(field=field, stamp=stamp):
                    key, batch, _ = self.pending_director_group(at, ready=True, body=f"Original report. {field} {stamp}")
                    with send.key_states() as states:
                        state = states[batch.receipt]
                        if field == "last":
                            state["last"]["session:recipient"] = stamp
                        else:
                            send.pending_deliveries(state)["session:recipient"]["accepted_before"] = stamp
                    self.check_director_claim_expires(key, batch, at)

    def test_director_group_expires_with_conflicting_saved_markers(self) -> None:
        at = self.director_batch()
        cases: tuple[tuple[bool, str, object], ...] = (
            (False, "codex_pane_expires_at", None), (False, "codex_pane_logical_recipient", "recipient"),
            (False, "owner_pid", os.getpid()), (False, "owner_start", "1000"), (False, "clearing", {}),
            (True, "clearing", {}), (True, "acknowledged", at.isoformat()), (True, "clearings", []),
            (True, "user_question", {}),
        )
        for on_key, field, value in cases:
            with self.subTest(on_key=on_key, field=field):
                key, batch, _ = self.pending_director_group(at, ready=True, body=f"Original report. {on_key} {field}")
                with send.key_states() as states:
                    state = states[batch.receipt]
                    record = state if on_key else send.pending_deliveries(state)["session:recipient"]
                    send.as_dict(record)[field] = value
                self.check_director_claim_expires(key, batch, at)

    def test_director_group_expires_with_a_malformed_live_owner_start(self) -> None:
        at = self.director_batch()
        for start in (" ", "not a process start"):
            with self.subTest(start=start):
                key, batch, _ = self.pending_director_group(at, owner_alive=True, ready=True,
                                                           body=f"Original report. {start!r}")
                with send.key_states() as states:
                    due = send.pending_deliveries(states[batch.receipt])["session:recipient"]
                    assert "postmaster" in due
                    self.assertEqual(due["postmaster"]["owner_pid"], os.getpid())
                    due["postmaster"]["owner_start"] = start
                self.check_director_claim_expires(key, batch, at)

    def test_director_group_validates_the_owner_format_and_pid_for_each_host(self) -> None:
        at = self.director_batch()
        for identity_format, valid, invalid, max_pid in (
                ("linux-proc-stat22-v1", "123456", "１２３", 4_194_303),
                ("darwin-lstart-utc-c-v1", "Tue Jan  2 03:04:05 2024", "Tue Jan 32 03:04:05 2024", 99_999)):
            for case in ("valid", "invalid start", "impossible PID"):
                with self.subTest(identity_format=identity_format, case=case):
                    key, batch, _ = self.pending_director_group(at, ready=True, body=f"Original report. {identity_format} {case}")
                    with send.key_states() as states:
                        due = send.pending_deliveries(states[batch.receipt])["session:recipient"]
                        assert "postmaster" in due
                        postmaster_claim = due["postmaster"]
                        postmaster_claim["owner_start"] = invalid if case == "invalid start" else valid
                        if case == "impossible PID":
                            postmaster_claim["owner_pid"] = max_pid + 1
                    observed_start = process_start.process_start

                    def observe(pid: int) -> process_start.ProcessStart:
                        return process_start.Gone() if pid == max_pid + 1 else observed_start(pid)

                    with (mock.patch.object(process_start, "process_start_format", return_value=identity_format),
                          mock.patch.object(process_start, "process_start", side_effect=observe)):
                        if case == "valid":
                            self.check_stopped_director_claim_retries(key, batch, at)
                        else:
                            self.check_director_claim_expires(key, batch, at)

    def test_director_group_expires_with_a_younger_claim_without_a_stage(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at, ready=True)
        with send.key_states() as states:
            state = states[batch.receipt]
            assert "pending" in state
            claim = {"entry_id": "fedcba9876543210fedcba9876543210", "owner_pid": 987654,
                     "owner_start": "saved owner lifetime"}
            state["pending"]["session:younger"] = send.PendingDelivery(
                started=(at + timedelta(seconds=10)).isoformat(), limit_seconds=40, once_per_key=False,
                postmaster=cast(send.PostmasterReservation, cast(object, claim)))
        self.check_director_claim_expires(key, batch, at)

    def test_director_group_expires_with_invalid_claim_values(self) -> None:
        at = self.director_batch()
        for case in ("not a timestamp", "invalid", "NaN limit", "blank entry ID"):
            with self.subTest(case=case):
                key, batch, _ = self.pending_director_group(at, ready=True, body=f"Original report. {case}")
                with send.key_states() as states:
                    state = states[batch.receipt]
                    due = send.pending_deliveries(state)["session:recipient"]
                    assert "pending" in state and "postmaster" in due
                    ready = due["postmaster"]
                    assert ready["stage"] == "direct-relay-ready"
                    if case == "blank entry ID":
                        ready["entry_id"] = " "
                    else:
                        invalid_limit = case == "NaN limit"
                        state["pending"]["session:younger"] = send.PendingDelivery(
                            started=(at + timedelta(seconds=10)).isoformat() if invalid_limit else case,
                            limit_seconds=math.nan if invalid_limit else 40, once_per_key=invalid_limit,
                            postmaster={**ready, "entry_id": "fedcba9876543210fedcba9876543210"})
                self.check_director_claim_expires(key, batch, at)

    def test_director_group_keeps_either_queue_with_a_younger_keyed_claim_without_a_stage(self) -> None:
        at = self.director_batch()
        row = self.staff_rows["recipient"]
        native = send.ConversationRecipient(send.machine(), "recipient")
        for mailbox in (native, send.StaffClaudeRecipient(row.id, native)):
            with self.subTest(mailbox=mailbox):
                address = send.stable_mailbox_key(mailbox)
                key, batch, _ = self.pending_director_group(at, ready=True, body=f"Original report. {address}")
                entry = send.Message(address, "send.py", "Grouped messages", "Original report.", batch.receipt,
                                     sent_header="", once_per_key=True, review_batch=True)
                send.enqueue(entry, "Fixture queue entry", at, mailbox=mailbox, director_group=True)
                queue = send.queue_for(address) if mailbox is native else send.queue_path(address)
                before = queue.read_bytes()
                with send.key_states() as states:
                    state = states[batch.receipt]
                    assert "pending" in state
                    claim = {"entry_id": "fedcba9876543210fedcba9876543210", "owner_pid": 987654,
                             "owner_start": "saved owner lifetime"}
                    state["pending"]["session:younger"] = send.PendingDelivery(
                        started=(at + timedelta(seconds=10)).isoformat(), limit_seconds=40, once_per_key=True,
                        postmaster=cast(send.PostmasterReservation, cast(object, claim)))
                before_claims = send.read_key_states()[batch.receipt]
                with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=41)),
                      redirect_stderr(io.StringIO()) as errors):
                    result = send.release_director_batch("recipient", force=True)
                self.assertEqual(result, send.Result("failed", "'stage'"))
                self.assertEqual(queue.read_bytes(), before)
                self.assertEqual(review_hold.reserved_batch(key), batch)
                self.assertEqual(send.read_key_states()[batch.receipt], before_claims)
                archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
                self.assertFalse(archive.exists())
                self.assertEqual(errors.getvalue(), "")
                self.assertEqual(self.relayed, [])
                queue.unlink()
                review_hold.settle_producer_batch(key, batch, at.timestamp(),
                                                  review_hold.BatchSettlement.ACCEPTED, schedule=False)

    def test_director_group_expires_with_a_submission_without_a_stage(self) -> None:
        self.check_director_group_with_invalid_submission({})

    def test_director_group_expires_with_an_unknown_submission_stage(self) -> None:
        self.check_director_group_with_invalid_submission({"stage": "unknown"})

    def test_director_group_expires_with_a_deeply_nested_queue_row(self) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at, ready=True)
        queue = send.queue_path(send.staff_queue_key(self.staff_rows["recipient"].id))
        queue.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(queue, "[" * 10_000 + "0" + "]" * 10_000 + "\n")
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=41)),
              redirect_stderr(io.StringIO()) as errors):
            with self.assertRaises(RecursionError):
                _ = send.release_director_batch("recipient", force=True)
            self.assertTrue(archive.is_file())
            self.assertTrue(send.read_director_group_archive(archive, batch.id).relay_limit_reached)
            self.assertTrue(send.read_key_states()[batch.receipt].get("director_relay_expired"))
            self.assertEqual(review_hold.reserved_batch(key), batch)
            queue.unlink()
            result = send.release_director_batch("recipient", force=True)
            self.assertEqual(result.detail, "the archived group is settled")
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")
        report, = errors.getvalue().splitlines()
        self.assertIn(send.DIRECTOR_RELAY_EXPIRED, report)
        self.assertEqual([entry["detail"] for entry in self.log() if entry.get("key") == batch.receipt], [report])
        self.assertFalse(send.once_accepted(batch.receipt))
        self.assertNotIn(batch.receipt, [delivery.key for delivery in self.relayed])


if __name__ == "__main__":
    _ = unittest.main()
