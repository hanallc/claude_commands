"""Check receipt coverage across timer rounds."""
from __future__ import annotations

import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import send, waiting_notice
from scripts.message.send_test_support import relay_transcript


class ReceiptReaderTests(unittest.TestCase):
    def test_late_receipt_after_a_change_to_the_transcript_or_group(self) -> None:
        now = datetime.now(timezone.utc)
        body = "Check this · Delivery ID: first"
        proof = relay_transcript(body, now).rstrip() + "\n"
        history = relay_transcript("other", now) * 4
        for case in ("idle", "shared", "restart", "replace", "shorter", "regrow", "read error", "partial",
                     "second", "older", "archive", "broken", "duplicate", "damaged", "stop", "append stop"):
            with self.subTest(case=case), TemporaryDirectory() as folder:
                root = Path(folder)
                state = root / "state"
                state.mkdir()
                project = root / ".claude/projects/a"
                project.mkdir(parents=True)
                path = project / "owner.jsonl"
                config = root / "config"
                config.mkdir()
                _ = write_config_fixture(config / "send.conf")
                with (patch.dict(os.environ, HOME=folder, CONF_DIR=str(config), CLAUDE_CONFIG_DIR=str(root / ".claude")),
                      patch.object(send, "STATE", state)):
                    receipt = send.RelayTranscriptReceipt(session="owner", delivery_id="first", text="",
                        sent_at=(now - timedelta(minutes=1)).isoformat(), body_sha256=send.text_hash(body))
                    saved = send.MissedReview(mailbox="session:owner", reason="limit", queued_at=now.isoformat(),
                        copies_exhausted=True, receipts=[receipt])
                    keys: send.KeyStates = {"review:key": {"last": {}, "review_notices": {"owner": "notice"},
                                                           "missed_reviews": {"owner": saved}}}
                    if case == "older":
                        saved["receipts"] = [{**receipt, "delivery_id": "other"}]
                    send.write_key_states(keys)
                    _ = path.write_text(history + (proof if case == "older" else proof[:30] if case == "partial" else ""))
                    reader = waiting_notice.ReceiptReader()
                    if case == "idle":
                        with patch.object(Path, "open", side_effect=AssertionError("Idle round opened a file")):
                            self.assertFalse(reader.prepare().waits)
                            self.assertFalse(reader.prepare().waits)
                        continue

                    def check() -> waiting_notice.TimerRound:
                        reader.requested.add("review:key")
                        return reader.prepare()

                    if case == "shared":
                        alias = root / ".claude2"
                        alias.mkdir()
                        (alias / "projects").symlink_to(project.parent, target_is_directory=True)
                    if case in ("read error", "broken", "duplicate", "damaged"):
                        other = project / "healthy.jsonl"
                        _ = other.write_text(history)
                        keys["review:healthy"] = {"last": {}, "missed_reviews": {"healthy": {
                            **saved, "mailbox": "session:healthy",
                            "receipts": [{**receipt, "session": "healthy", "delivery_id": "healthy"}]}}}
                        send.write_key_states(keys)
                        reader.requested.add("review:healthy")
                    if case in ("broken", "duplicate", "damaged"):
                        queue = send.queue_for("session:owner")
                        queue.parent.mkdir()
                        if case == "broken":
                            (project.parent / "missing").symlink_to(root / "missing")
                        elif case == "damaged":
                            _ = queue.write_text("{\n")
                        else:
                            row = json.dumps({"from": "List", "to": "session:owner", "key": "review:key",
                                "time": now.isoformat(), "text": body, "review_notice": "notice",
                                "summary": body, "reason": "waiting", "turn_order": 0, "kept_id": "notice"})
                            _ = queue.write_text((row + "\n") * 2)
                        with patch("builtins.print") as report:
                            for _ in range(2):
                                reader.requested.add("review:healthy")
                                waits = check().waits
                                self.assertIn(("review:healthy", "healthy"), waits)
                                self.assertEqual(("review:key", "owner") in waits, case == "broken")
                            report.assert_called_once()
                        continue
                    if case in ("stop", "append stop"):
                        if case == "append stop":
                            self.assertTrue(check().waits)
                        _ = path.write_text(history + proof + "x" * 300000)
                        reader.requested.add("review:key")
                        blocks = 0

                        def stopping() -> bool:
                            nonlocal blocks
                            blocks += 1
                            return blocks == 3

                        with patch.object(waiting_notice, "paths_for", return_value={"owner": {path}}):
                            self.assertFalse(reader.prepare(stopping).waits)
                        self.assertEqual(blocks, 3)
                        self.assertFalse(reader.files)
                        self.assertFalse(reader.coverage)
                        self.assertFalse(check().waits)
                        self.assertIn("first", reader.matches)
                        continue
                    with patch.object(waiting_notice, "scan", wraps=waiting_notice.scan) as scans:
                        self.assertIn(("review:key", "owner"), check().waits)
                        if case == "shared":
                            self.assertEqual(scans.call_count, 1)
                            continue
                    if case == "restart":
                        reader = waiting_notice.ReceiptReader()
                        _ = path.write_text(history + proof)
                    elif case == "replace":
                        other = project / "replacement"
                        _ = other.write_text(proof + history)
                        _ = other.replace(path)
                    elif case == "shorter":
                        _ = path.write_text(proof)
                        self.assertFalse(check().waits)
                        _ = path.write_text(proof + history)
                    elif case == "regrow":
                        _ = path.write_text(proof + history + history)
                    elif case == "read error":
                        healthy = project / "healthy.jsonl"
                        cursor = reader.files[healthy.resolve()]
                        reader.requested.add("review:healthy")
                        path.unlink()
                        path.mkdir()
                        self.assertEqual(set(check().waits), {("review:healthy", "healthy")})
                        self.assertIs(reader.files[healthy.resolve()], cursor)
                        self.assertNotIn(path.resolve(), reader.files)
                        path.rmdir()
                        _ = path.write_text(history + proof)
                    elif case == "partial":
                        with path.open("a") as stream:
                            _ = stream.write(proof[30:])
                    elif case == "second":
                        other = root / ".claude2/projects/b"
                        other.mkdir(parents=True)
                        _ = (other / path.name).write_text(proof)
                    elif case == "older":
                        saved["receipts"] = [receipt]
                        send.write_key_states(keys)
                    else:
                        _ = path.with_suffix(".jsonl.zst").touch()
                    self.assertFalse(check().waits)
                    self.assertFalse(check().waits)

    def test_an_appended_key_change_gives_a_new_snapshot(self) -> None:
        with TemporaryDirectory() as folder, patch.object(send, "STATE", Path(folder)):
            seen = {waiting_notice.FormerOwners().snapshot}
            for number, name in enumerate(("keys.json", "keys.changes", "keys.changes"), 2):
                with (send.STATE / name).open("a") as stream:
                    _ = stream.write("{}\n")
                seen.add(waiting_notice.FormerOwners().snapshot)
                self.assertEqual(len(seen), number)

    def test_only_a_staff_mailbox_needs_a_send_to_wake_delivery(self) -> None:
        from scripts.message import review_hold
        from scripts.production import staff

        with TemporaryDirectory() as folder, patch.dict(os.environ, HOME=folder, XDG_STATE_HOME=folder):
            root = Path(folder)
            person = staff.StaffId("owner")
            session = staff.StaffId("current")
            row = staff.StaffRow(person, "producer", "owner", staff.StaffRoot(), current_session=session,
                                 launch_folder=staff.SessionLaunchFolder(send.machine(), root))
            with patch.object(send, "STATE", root):
                for mailbox, queued, wake, start in (
                    ("session:current", True, True, False), ("staff:owner", True, False, False),
                    ("staff:owner", True, True, True), ("staff:owner", False, True, False),
                ):
                    with self.subTest(mailbox=mailbox, queued=queued, wake=wake):
                        for identity in (person, staff.StaffId("session:current")):
                            marker = review_hold.kept_marker(identity)
                            marker.parent.mkdir(parents=True, exist_ok=True)
                            marker.with_suffix(".retry").touch()
                            if wake:
                                marker.touch()
                            else:
                                marker.unlink(missing_ok=True)
                        claim = send.kept_claim_path(mailbox)
                        claim.parent.mkdir(parents=True, exist_ok=True)
                        claim.touch()
                        notice = waiting_notice.WaitingNotice(mailbox, send.text_hash("words") if queued else "",
                                                              [], {session}, "", float("inf"))
                        timer = waiting_notice.TimerRound(set(), {("review:key", person): notice})
                        self.assertEqual(timer.waiting("review:key", row, "words") is None, start)
