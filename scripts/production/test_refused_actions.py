"""Exercise refusal outcomes with private stores and a fake sender."""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from dataclasses import replace
from contextlib import redirect_stderr
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO, override
from unittest.mock import patch

from scripts.lib import transcripts
from scripts.message import rca
from scripts.production import investigation, refused_actions, staff, stall_watch, update_registration
from scripts.production.staff_test_support import fixture_runtime_id
from scripts.review_links import review_events, review_items

NOW = datetime(2026, 12, 5, 14, tzinfo=timezone.utc).timestamp()
MINUTE = 60
OWNER = staff.StaffRow(staff.StaffId(fixture_runtime_id("owner")), "showrunner", "release", staff.StaffRoot(),
                       current_session=staff.StaffId(fixture_runtime_id("owner-session")))
UNIT = staff.StaffRow(staff.StaffId(fixture_runtime_id("unit")), "unit", "report", staff.ReportsTo(OWNER.id),
                     current_session=staff.StaffId(fixture_runtime_id("unit-session")),
                     unit_type=staff.UnitDetails("direct"))
PRODUCER = staff.StaffRow(staff.StaffId(fixture_runtime_id("producer")), "producer", "bob", staff.StaffRoot(),
                          current_session=staff.StaffId(fixture_runtime_id("producer-session")))


class RefusedActionTests(unittest.TestCase):
    root: Path = Path()
    path: Path = Path()
    projects: Path = Path()
    folder: Path = Path()
    alerts: list[list[str]] = []
    alert_status: int = 0
    members: staff.StaffSnapshot = staff.StaffSnapshot(())

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.projects = self.root / "projects"
        self.folder = self.root / "watch" / "refused-actions"
        self.path = self.projects / "worktree" / f"{UNIT.current_session}.jsonl"
        self.path.parent.mkdir(parents=True)
        config = self.root / "config"
        config.mkdir()
        _ = (config / "stall_watch.conf").write_text(
            "# whole: 1..\nrefusal_question_minutes=60\n# range: 0.001..\nrefusal_scan_seconds=10\n")
        _ = (config / "rca.conf").write_text("# range: 0.001..\nsend_seconds=10\n")
        _ = (config / "console.conf").write_text(f"owner.default={OWNER.id}\n")
        self.enterContext(patch.dict(os.environ, {"USER_ZONE": "UTC", "CONF_DIR": str(config),
            "SHOWRUNNER_STATE_DIR": str(self.root / "production"), "NOTIFY_STATE_DIR": str(self.root / "notify"),
            "NOTIFIER_STATE_DIR": str(self.root / "notifier"), "REVIEW_LINKS_ROOT": str(self.root / "links"),
            "FOR_YOU_ACTIONS_DIR": str(self.root / "actions"), "CLAUDE_CODE_SESSION_ID": UNIT.current_session,
            "CODEX_THREAD_ID": "", "STALL_WATCH_STATE_DIR": str(self.folder.parent),
            "STALL_WATCH_PROJECTS_DIR": str(self.projects), "STALL_WATCH_SEND": str(self.root / "send.py"),
            "STAFF_FILE": str(self.root / "staff.json")}))
        self.members = staff.StaffSnapshot((OWNER, UNIT))
        self.alerts = []
        _ = self.enterContext(patch.object(refused_actions, "local_machine", return_value="natedev"))
        _ = self.enterContext(patch.object(refused_actions, "subprocess", SimpleNamespace(
            run=self.send, SubprocessError=subprocess.SubprocessError, CalledProcessError=subprocess.CalledProcessError)))
        _ = self.enterContext(patch.object(refused_actions, "_queue_decode", side_effect=self.decode_inline))

    def decode_inline(self, path: Path, source: str, folder: Path, deadline: float) -> None:
        target = folder / hashlib.sha256(source.encode()).hexdigest()
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile() as output:
            transcripts.decompress_transcript(path, output, timeout=deadline - time.monotonic())
            _ = output.seek(0)
            _ = target.write_bytes(output.read())

    def send(self, command: list[str], *, capture_output: bool, check: bool,
             timeout: float) -> subprocess.CompletedProcess[bytes]:
        self.assertTrue(capture_output)
        self.assertFalse(check)
        self.assertGreater(timeout, 0)
        self.alerts.append(command)
        return subprocess.CompletedProcess(command, self.alert_status)

    def call(self, tool_id: str, command: str, at: float, *, refused: bool = True) -> None:
        call = {"type": "tool_use", "id": tool_id, "name": "Bash", "input": {"command": command}}
        result = {"type": "tool_result", "tool_use_id": tool_id, "is_error": refused,
                  "content": rca.CLASSIFIER_REFUSAL + " Reason: [Git Destructive]." if refused else "Success."}
        for kind, block, stamp in (("assistant", call, at - 1), ("user", result, at)):
            entry = {"type": kind, "timestamp": datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
                     "message": {"content": [block]}, "toolDenialKind": "automode-blocked" if refused else ""}
            with self.path.open("a", encoding="utf-8") as stream:
                _ = stream.write(json.dumps(entry) + "\n")

    def run_command(self, *words: str, now: float = NOW) -> None:
        with staff.supplied_snapshot(self.members), patch.object(time, "time", return_value=now):
            self.assertEqual(refused_actions.main(list(words)), 0)

    def scan(self, now: float = NOW) -> None:
        self.run_command("scan", now=now)

    def questions(self) -> list[update_registration.QuestionRecord]:
        return update_registration.question_records_for_owner(OWNER.id, strict=True)

    def test_status_after_a_refused_reset_still_files_at_the_hour(self) -> None:
        self.call("reset", "git reset --hard", NOW - 59 * MINUTE)
        self.call("status", "git status", NOW - 58 * MINUTE, refused=False)
        self.scan(NOW - 2 * MINUTE)
        self.assertEqual(self.questions(), [])
        self.scan()
        question, = self.questions()
        self.assertIn("git reset --hard", question.item.get("question", ""))
        self.assertIn("answer", review_items.question_item(question, self.members).actions)
        sent, = self.alerts
        self.assertIn(f"session:{OWNER.current_session}", sent)

    def test_later_success_waits_for_explicit_resume(self) -> None:
        self.call("reset", "git reset --hard", NOW - 59 * MINUTE)
        self.call("retry", "git reset --hard", NOW - 58 * MINUTE, refused=False)
        self.run_command("resumed", "--all")
        self.scan()
        self.assertEqual(self.questions(), [])
        self.assertEqual(self.alerts, [])

    def test_resume_all_covers_unread_refusals_through_the_cutoff(self) -> None:
        self.call("first", "mv old new", NOW - 59 * MINUTE)
        with patch.object(refused_actions, "_discover", side_effect=AssertionError("The scan could time out.")):
            self.run_command("resumed", "--all")
        self.scan()
        self.assertEqual(self.questions(), [])
        self.call("second", "mv next archive", NOW + 1)
        self.scan(NOW + 60 * MINUTE)
        question, = self.questions()
        self.assertEqual(question.item.get("permission_refusals"), [f"{UNIT.id}/{UNIT.current_session}/second"])

    def test_resumed_id_survives_later_transcript_compression(self) -> None:
        self.call("reset", "git reset --hard", NOW - 59 * MINUTE)
        self.run_command("resumed", f"{UNIT.id}/{UNIT.current_session}/reset")
        compressed = self.path.with_suffix(".jsonl.zst")
        _ = self.path.rename(compressed)
        def decode(path: Path, stream: BinaryIO, *, timeout: float) -> None:
            self.assertGreater(timeout, 0)
            _ = stream.write(path.read_bytes())

        with patch.object(transcripts, "decompress_transcript", side_effect=decode):
            self.scan(NOW + 2 * 86400)
        self.assertEqual(self.questions(), [])

    def test_scan_prunes_missing_transcripts_and_expired_decoded_files(self) -> None:
        self.call("reset", "git reset --hard", NOW - 59 * MINUTE)
        self.run_command("resumed", f"{UNIT.id}/{UNIT.current_session}/reset")
        self.path.unlink()
        newer = staff.StaffId(fixture_runtime_id("new-session"))
        self.members = staff.StaffSnapshot((OWNER, replace(UNIT, current_session=newer)))
        cache = self.folder / "decoded" / "unused"
        cache.parent.mkdir()
        cache.touch()
        os.utime(cache, (NOW, NOW))
        self.scan(NOW + 2 * 86400)
        saved = (self.folder / f"{UNIT.id}.json").read_text()
        self.assertNotIn(UNIT.current_session, saved)
        self.assertNotIn(str(self.path), saved)
        self.assertFalse(cache.exists())

    def test_a_successful_retry_and_a_failed_notice_keep_one_question(self) -> None:
        self.call("reset", "git reset --hard", NOW - 59 * MINUTE)
        self.call("retry", "git reset --hard", NOW - 58 * MINUTE, refused=False)
        self.alert_status = 1
        self.scan()
        first, = self.questions()
        self.alert_status = 0
        self.scan()
        self.scan()
        self.assertEqual(self.questions(), [first])
        self.assertEqual(len(self.alerts), 2)
        self.assertEqual(self.alerts[0], self.alerts[1])

    def test_resumed_one_refusal_keeps_the_first_deadline_for_the_other(self) -> None:
        self.call("reset", "git reset --hard", NOW - 59 * MINUTE)
        old = self.path
        resumed = staff.StaffId(fixture_runtime_id("resumed-session"))
        self.scan(NOW - 2 * MINUTE)
        self.members = staff.StaffSnapshot((OWNER, replace(UNIT, current_session=resumed)))
        self.path = old.with_name(f"{resumed}.jsonl")
        self.call("retry", "git reset --hard", NOW - 15 * MINUTE)
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": resumed}):
            self.run_command("resumed", f"{UNIT.id}/{UNIT.current_session}/reset")
        self.scan()
        question, = self.questions()
        self.assertEqual(question.item.get("permission_refusals"), [f"{UNIT.id}/{resumed}/retry"])

    def test_two_refusals_share_one_question(self) -> None:
        self.call("reset", "git reset --hard", NOW - 59 * MINUTE)
        self.call("move", "mv old new", NOW - 15 * MINUTE)
        self.scan()
        question, = self.questions()
        self.assertEqual(len(question.item.get("permission_refusals", [])), 2)
        self.assertEqual(len(self.alerts), 1)

    def test_manual_filing_and_timer_share_an_open_question(self) -> None:
        self.call("reset", "git reset --hard", NOW - MINUTE)
        self.run_command("file")
        first, = self.questions()
        self.call("move", "mv old new", NOW - 30)
        self.scan()
        updated, = self.questions()
        self.assertEqual(updated.path, first.path)
        self.assertEqual(len(updated.item.get("permission_refusals", [])), 2)
        self.assertEqual(len(self.alerts), 1)

    def test_closed_question_retires_pending_and_keeps_the_daily_limit(self) -> None:
        self.call("reset", "git reset --hard", NOW - 59 * MINUTE)
        self.scan()
        question, = self.questions()
        update_registration.write_question_record(replace(question, status="closed"))
        self.call("move", "mv old new", NOW - 10)
        self.run_command("file")
        only, = self.questions()
        self.assertEqual(only.status, "open")
        self.assertEqual(only.path, question.path)
        self.assertEqual(only.item.get("permission_refusals_settled"), [f"{UNIT.id}/{UNIT.current_session}/reset"])
        self.assertIn("mv old new", only.item.get("question", ""))
        path = self.folder / f"{UNIT.id}.json"
        self.assertNotIn("git reset --hard", path.read_text())

    def test_second_stop_reopens_todays_answered_question(self) -> None:
        self.call("first", "mv old new", NOW - 59 * MINUTE)
        self.scan()
        first, = self.questions()
        answer = review_events.ReviewLog(datetime.fromtimestamp(NOW, timezone.utc), "nate", "answer: Keep both files.")
        log = review_events.encode((answer,))
        update_registration.write_question_record(replace(first, status="closed", item={**first.item, "review_log": log}))
        self.call("second", "mv next archive", NOW + MINUTE)
        self.scan(NOW + 60 * MINUTE)
        reopened, = self.questions()
        self.assertEqual(reopened.path, first.path)
        self.assertEqual(reopened.item.get("review_id"), first.item.get("review_id"))
        self.assertEqual(reopened.item.get("review_log"), log)
        self.assertEqual(reopened.status, "open")
        self.assertEqual(len(reopened.item.get("permission_refusals", [])), 2)
        self.assertIn("answer", review_items.question_item(reopened, self.members).actions)
        self.assertNotEqual(self.alerts[0][-1], self.alerts[1][-1])

    def test_second_stop_reopens_a_question_after_feedback(self) -> None:
        self.call("first", "mv old new", NOW - 59 * MINUTE)
        self.scan()
        first, = self.questions()
        feedback = review_events.ReviewLog(datetime.fromtimestamp(NOW, timezone.utc), "nate", "feedback sent: Keep both files.")
        log = review_events.encode((feedback,))
        update_registration.write_question_record(replace(first, status="closed", item={**first.item, "review_log": log}))
        self.call("second", "mv next archive", NOW + MINUTE)
        self.scan(NOW + 59 * MINUTE)
        reopened, = self.questions()
        self.assertEqual((reopened.path, reopened.status), (first.path, "open"))
        self.assertEqual(reopened.item.get("review_log"), log)
        self.assertEqual(reopened.item.get("permission_refusals_settled"), [f"{UNIT.id}/{UNIT.current_session}/first"])

    def test_second_stop_reopens_a_question_with_a_withdrawal_receipt(self) -> None:
        self.call("first", "mv old new", NOW - 59 * MINUTE)
        self.scan()
        first, = self.questions()
        withdrawal = update_registration.ListQuestionWithdrawal(investigation.ListDestination(PRODUCER.id, 1),
            PRODUCER.id, "List", "The first stop was settled.", datetime.fromtimestamp(NOW, timezone.utc),
            update_registration.WithdrawalListState.CHECK_LOG)
        with update_registration.wrap_question_locks(OWNER.id):
            _ = update_registration.save_list_question_withdrawal(first, withdrawal)
        self.call("second", "mv next archive", NOW + MINUTE)
        self.scan(NOW + 59 * MINUTE)
        question, = self.questions()
        self.assertEqual((question.path, question.status), (first.path, "open"))
        self.assertNotIn("list_withdrawal", question.item)
        self.assertIn(withdrawal.words, question.item.get("review_log", ""))
        self.assertIn("answer", review_items.question_item(question, self.members).actions)

    def test_handoff_retains_a_session_replaced_between_scans(self) -> None:
        self.scan(NOW - 59 * MINUTE)
        middle = staff.StaffId(fixture_runtime_id("middle-session"))
        latest = staff.StaffId(fixture_runtime_id("latest-session"))
        _ = staff.record_path().write_text(json.dumps({"schema": 2, "rows": [OWNER.to_json(), UNIT.to_json()]}))
        _ = staff.update_current_session(UNIT.current_session, middle)
        self.path = self.path.with_name(f"{middle}.jsonl")
        self.call("middle", "mv old new", NOW - 58 * MINUTE)
        _ = staff.update_current_session(middle, latest)
        self.members = staff.snapshot()
        self.scan()
        question, = self.questions()
        self.assertEqual(question.item.get("permission_refusals"), [f"{UNIT.id}/{middle}/middle"])
        self.assertEqual(staff.refusal_handoff_paths(UNIT.id), [])

    def test_partial_archive_advances_across_scans(self) -> None:
        self.call("first", "mv old new", NOW - 59 * MINUTE)
        self.call("second", "mv next archive", NOW - 58 * MINUTE)
        lines = self.path.read_bytes().splitlines(keepends=True)
        archive = self.path.with_suffix(".jsonl.zst")
        _ = self.path.rename(archive)
        cache = self.folder / "decoded"
        cache.mkdir(parents=True)
        source = refused_actions._source_key(archive, archive.stat())  # pyright: ignore[reportPrivateUsage]
        target = refused_actions._archive_cache(cache, source)  # pyright: ignore[reportPrivateUsage]
        partial = target.with_suffix(".partial")
        _ = partial.write_bytes(b"".join(lines[:2]) + lines[2][:20])
        with patch.object(refused_actions, "_queue_decode"):
            self.scan()
            first, = self.questions()
            self.assertEqual(first.item.get("permission_refusals"), [f"{UNIT.id}/{UNIT.current_session}/first"])
            _ = partial.write_bytes(b"".join(lines))
            self.scan(NOW + MINUTE)
            second, = self.questions()
            self.assertEqual(second.path, first.path)
            self.assertEqual(len(second.item.get("permission_refusals", [])), 2)
            self.assertTrue(partial.is_file())

    def test_next_source_runs_after_a_slow_transcript(self) -> None:
        self.call("first", "mv old new", NOW - 59 * MINUTE)
        first = self.path
        self.path = first.parent / UNIT.current_session / "subagents" / "agent-helper.jsonl"
        self.path.parent.mkdir(parents=True)
        self.call("helper", "mv next archive", NOW - 58 * MINUTE)
        real = refused_actions._read_transcript  # pyright: ignore[reportPrivateUsage]
        clock = 0.0

        def read(path: Path, state: refused_actions.UnitRefusals, member: staff.StaffId, session: str,
                 deadline: float, cache: Path) -> bool:
            nonlocal clock
            if path == first:
                clock = deadline
                return False
            return real(path, state, member, session, deadline, cache)

        def monotonic() -> float:
            return clock

        with patch.object(refused_actions, "_read_transcript", side_effect=read), patch.object(time, "monotonic", monotonic):
            self.scan()
            self.assertEqual(self.questions(), [])
            self.scan(NOW + MINUTE)
            self.assertIn("mv next archive", (self.folder / f"{UNIT.id}.json").read_text())
            self.scan(NOW + 2 * MINUTE)
            question, = self.questions()
        self.assertEqual(question.item.get("permission_refusals"), [f"{UNIT.id}/{UNIT.current_session}/helper"])

    def test_manual_file_reports_incomplete_discovery_without_a_question(self) -> None:
        with (staff.supplied_snapshot(self.members), redirect_stderr(io.StringIO()) as output,
              patch.object(refused_actions, "_discover", return_value=refused_actions.Discovery.INCOMPLETE)):
            self.assertEqual(refused_actions.main(["file"]), 1)
        self.assertIn("The scan is incomplete", output.getvalue())

    def test_retry_filing_after_a_busy_lock_within_the_hour(self) -> None:
        from scripts.lib.file_lock import exclusive

        self.call("reset", "git reset --hard", NOW - 60 * MINUTE)
        self.scan(NOW - 3 * MINUTE)
        owner_lock = update_registration.outstanding_path_for_owner(OWNER.id).with_suffix(".lock")
        owner_lock.parent.mkdir(parents=True, exist_ok=True)
        with exclusive(owner_lock):
            self.scan(NOW - 2 * MINUTE)
            self.assertEqual(self.questions(), [])
        self.scan(NOW - MINUTE)
        self.assertEqual(len(self.questions()), 1)

    def test_transfer_keeps_the_existing_question(self) -> None:
        self.call("first", "mv old new", NOW - 59 * MINUTE)
        self.scan()
        first, = self.questions()
        other = replace(OWNER, id=staff.StaffId(fixture_runtime_id("other-owner")), name="another showrunner")
        self.members = staff.StaffSnapshot((OWNER, other, replace(UNIT, parent=staff.ReportsTo(other.id))))
        self.call("second", "mv next archive", NOW + MINUTE)
        self.scan(NOW + MINUTE)
        question, = self.questions()
        self.assertEqual(question.path, first.path)
        self.assertEqual(len(question.item.get("permission_refusals", [])), 2)
        self.assertEqual(update_registration.question_records_for_owner(other.id, strict=True), [])

    def test_helper_and_pre_resume_refusals_share_one_question(self) -> None:
        self.call("reset", "git reset --hard", NOW - 59 * MINUTE)
        old = self.path
        self.path = old.parent / UNIT.current_session / "subagents" / "agent-editor.jsonl"
        self.path.parent.mkdir(parents=True)
        self.call("move", "mv old new", NOW - 58 * MINUTE)
        self.path = self.projects / "resumed" / old.name
        self.path.parent.mkdir()
        self.call("status", "git status", NOW - 57 * MINUTE, refused=False)
        self.scan()
        question, = self.questions()
        self.assertEqual(len(question.item.get("permission_refusals", [])), 2)

    def test_damaged_helper_cannot_block_a_known_case(self) -> None:
        self.call("reset", "git reset --hard", NOW - 59 * MINUTE)
        self.scan(NOW - MINUTE)
        helper = self.path.parent / UNIT.current_session / "subagents" / "agent-editor.jsonl.zst"
        helper.parent.mkdir(parents=True)
        _ = helper.write_bytes(b"Damaged archive")
        error = subprocess.CalledProcessError(1, ["zstd"])
        with patch.object(transcripts, "decompress_transcript", side_effect=error):
            self.scan()
        self.assertEqual(len(self.questions()), 1)

    def test_busy_question_lock_defers_the_case(self) -> None:
        self.call("reset", "git reset --hard", NOW - 59 * MINUTE)
        owner_lock = update_registration.outstanding_path_for_owner(OWNER.id).with_suffix(".lock")
        owner_lock.parent.mkdir(parents=True)
        from scripts.lib.file_lock import exclusive

        with exclusive(owner_lock):
            self.scan()
            self.assertEqual(self.questions(), [])
        self.scan()
        self.assertEqual(len(self.questions()), 1)

    def test_stall_watch_runs_without_the_refusal_job(self) -> None:
        with (patch.object(refused_actions, "scan", side_effect=AssertionError("Refusal job ran")),
              patch.object(stall_watch, "STATE_DIR", self.root / "watch"),
              patch.object(stall_watch, "tick", return_value=0) as tick, patch.object(rca, "remind") as remind):
            self.assertEqual(stall_watch.main(), 0)
            tick.assert_called_once()
            remind.assert_called_once()

    def test_standalone_unit_files_to_the_default_review_owner(self) -> None:
        standalone = replace(UNIT, parent=staff.ReportsTo(PRODUCER.id))
        self.members = staff.StaffSnapshot((OWNER, PRODUCER, standalone))
        self.call("reset", "git reset --hard", NOW - 59 * MINUTE)
        self.scan()
        question, = self.questions()
        self.assertEqual((question.owner, question.asker), (OWNER.id, UNIT.id))
        self.assertIn(f"session:{OWNER.current_session}", self.alerts[0])
