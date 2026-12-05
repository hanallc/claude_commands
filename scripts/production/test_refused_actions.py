"""Exercise refusal outcomes with private stores and a fake sender."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import override
from unittest.mock import patch

from scripts.lib import transcripts
from scripts.message import rca
from scripts.production import refused_actions, staff, stall_watch, the_list, update_registration
from scripts.production.staff_test_support import fixture_runtime_id
from scripts.review_links import review_items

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
        _ = (config / "console.conf").write_text(f"page.list.owner={PRODUCER.id}\n")
        self.enterContext(patch.dict(os.environ, {"USER_ZONE": "UTC", "CONF_DIR": str(config),
            "SHOWRUNNER_STATE_DIR": str(self.root / "production"), "NOTIFY_STATE_DIR": str(self.root / "notify"),
            "NOTIFIER_STATE_DIR": str(self.root / "notifier"), "REVIEW_LINKS_ROOT": str(self.root / "links"),
            "FOR_YOU_ACTIONS_DIR": str(self.root / "actions"), "CLAUDE_CODE_SESSION_ID": UNIT.current_session,
            "CODEX_THREAD_ID": "", "STALL_WATCH_STATE_DIR": str(self.folder.parent),
            "STALL_WATCH_PROJECTS_DIR": str(self.projects), "STALL_WATCH_SEND": str(self.root / "send.py")}))
        self.members = staff.StaffSnapshot((OWNER, UNIT))
        self.alerts = []
        _ = self.enterContext(patch.object(refused_actions, "local_machine", return_value="natedev"))
        _ = self.enterContext(patch.object(refused_actions, "subprocess", SimpleNamespace(
            run=self.send, SubprocessError=subprocess.SubprocessError)))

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
        self.scan(NOW - MINUTE)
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
        self.scan(NOW - MINUTE)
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
        self.assertEqual(only.status, "closed")
        path = self.folder / f"{UNIT.id}.json"
        self.assertNotIn("git reset --hard", path.read_text())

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

    def test_standalone_unit_files_a_go_ask(self) -> None:
        self.members = staff.StaffSnapshot((PRODUCER, replace(UNIT, parent=staff.ReportsTo(PRODUCER.id))))
        with (staff.supplied_snapshot(self.members), patch.object(staff, "authority_snapshot", return_value=self.members),
              patch.object(the_list, "_send_assignment_notice")):
            item = the_list.add(PRODUCER.id, "Prepare the report", owner=UNIT.id, source="nate", changes={})
        self.call("reset", "git reset --hard", NOW - 59 * MINUTE)
        self.scan()
        ask, = the_list.load(PRODUCER.id, item.id).asks
        self.assertTrue(ask.is_open)
        self.assertEqual(ask.target, UNIT.id)
        self.assertEqual(len(ask.permission_refusals), 1)
        notification, = self.alerts
        self.assertIn("session.needs_go", notification)
        self.assertIn(f"item={item.number}", notification)
