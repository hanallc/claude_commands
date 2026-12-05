"""Test escalation of classifier refusals with private transcripts and actions."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import override
from unittest.mock import patch

from scripts.for_you.action import ActionStore
from scripts.message import rca
from scripts.production import refused_actions, staff, stall_watch, update_registration
from scripts.production.staff_test_support import fixture_runtime_id

NOW = datetime(2026, 12, 5, 14, tzinfo=timezone.utc).timestamp()
MINUTE = 60
OWNER = staff.StaffRow(staff.StaffId(fixture_runtime_id("owner")), "showrunner", "release", staff.StaffRoot(),
                       current_session=staff.StaffId(fixture_runtime_id("owner-session")))
UNIT = staff.StaffRow(staff.StaffId(fixture_runtime_id("unit")), "unit", "report",
                      staff.ReportsTo(OWNER.id), unit_type=staff.UnitDetails("direct"),
                      current_session=staff.StaffId(fixture_runtime_id("unit-session")))


class RefusedActionTests(unittest.TestCase):
    root: Path = Path()
    store: ActionStore = ActionStore()
    path: Path = Path()
    checkout: Path = Path()
    alerts: list[list[str]] = []
    questions: list[update_registration.QuestionRecord] = []
    alert_status: int = 0

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = ActionStore(self.root / "actions")
        self.checkout = self.root / "checkout"
        config = self.root / "config"
        config.mkdir()
        settings = "# whole: 1..\nrefusal_question_minutes=60\n# range: 0..\ndelivery_reserve_seconds=5\n"
        _ = (config / "stall_watch.conf").write_text(settings, encoding="utf-8")
        _ = (config / "rca.conf").write_text("# range: 0.001..\nsend_seconds=10\n", encoding="utf-8")
        self.path = self.root / "projects" / "worktree" / f"{UNIT.current_session}.jsonl"
        self.path.parent.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(config), "USER_ZONE": "UTC",
                                                 "FOR_YOU_ACTIONS_DIR": str(self.store.folder)}))
        self.enterContext(staff.supplied_snapshot(staff.StaffSnapshot((OWNER, UNIT))))
        self.questions = []
        _ = self.enterContext(patch.object(update_registration, "question_records_for_owner",
                                          return_value=self.questions))
        self.alerts = []
        _ = self.enterContext(patch.object(refused_actions, "subprocess", SimpleNamespace(
            run=self.send, TimeoutExpired=subprocess.TimeoutExpired)))

    def send(self, command: list[str], *, capture_output: bool, check: bool,
             timeout: float) -> subprocess.CompletedProcess[bytes]:
        self.assertTrue(capture_output)
        self.assertFalse(check)
        self.assertGreater(timeout, 0)
        self.alerts.append(command)
        return subprocess.CompletedProcess(command, self.alert_status)

    def entry(self, kind: str, at: float, block: dict[str, object], *, cwd: Path | None = None, **extra: object) -> None:
        with self.path.open("a", encoding="utf-8") as stream:
            _ = stream.write(json.dumps({
                **extra, "type": kind, "timestamp": datetime.fromtimestamp(at, timezone.utc).isoformat(),
                "cwd": str(self.checkout if cwd is None else cwd), "gitBranch": "report",
                "message": {"content": [block]},
            }) + "\n")

    def call(self, tool_id: str, command: str, at: float, *, refused: bool = True) -> None:
        self.entry("assistant", at - 1, {"type": "tool_use", "id": tool_id, "name": "Bash",
                                        "input": {"command": command, "description": f"Run {tool_id}"}})
        if refused:
            self.entry("user", at, {"type": "tool_result", "tool_use_id": tool_id, "is_error": True,
                                   "content": f"{rca.CLASSIFIER_REFUSAL} Reason: [Git Destructive]. If you need to continue."},
                       toolDenialKind="automode-blocked")
        else:
            self.entry("user", at, {"type": "tool_result", "tool_use_id": tool_id, "content": "The command finished."})

    def scan(self, now: float = NOW) -> None:
        refused_actions.scan(now, projects=self.path.parent.parent, folder=self.root / "scan", send=self.root / "send.py",
                             machine="natedev", deadline=time.monotonic() + 5,
                             shows_progress=stall_watch.refusal_progress)

    def test_old_refusal_files_one_action_and_alert(self) -> None:
        self.call("reset", "git reset --hard report", NOW - 60 * MINUTE)
        self.scan()
        action, = self.store.list()
        self.assertEqual(action.requested_by, UNIT.id)
        self.assertEqual(action.title, "How should report proceed?")
        self.assertEqual(action.command, "Tell the session how to proceed.")
        self.assertIn("Bash git reset --hard report. [Git Destructive].", action.reason)
        self.assertNotIn("If you need to continue", action.reason)
        sent, = self.alerts
        self.assertIn(f"session:{OWNER.current_session}", sent)
        self.assertIn(action.key, sent[-1])

        self.scan()
        self.assertEqual(self.store.list(), (action,))
        self.assertEqual(len(self.alerts), 1)
        _ = self.store.mark_done(action.key, evidence="The user made a decision.")
        self.scan()
        self.assertEqual([(item.key, item.status) for item in self.store.list()], [(action.key, "done")])
        self.assertEqual(len(self.alerts), 1)

    def test_existing_question_covers_the_refusal(self) -> None:
        command = "git reset --hard report"
        self.call("reset", command, NOW - 70 * MINUTE)
        self.questions.append(update_registration.QuestionRecord(
            self.root / "question.md", OWNER.id, OWNER.id,
            {"text": "What should the report unit do?", "question": f"The permission check refused {command}.",
             "since": datetime.fromtimestamp(NOW - 65 * MINUTE, timezone.utc).isoformat()},
            "open",
        ))
        self.scan()
        self.assertEqual(self.store.list(), ())
        self.assertEqual(self.alerts, [])

    def test_young_refusal_waits_until_the_configured_delay(self) -> None:
        refused_at = NOW - 59 * MINUTE
        self.call("reset", "git reset --hard report", refused_at)
        self.scan()
        self.assertEqual(self.store.list(), ())
        self.assertEqual(self.alerts, [])
        self.scan(NOW + MINUTE)
        self.assertEqual(len(self.store.list()), 1)
        self.assertEqual(len(self.alerts), 1)

    def test_later_success_covers_the_refusal(self) -> None:
        command = "git reset --hard report"
        self.call("reset", command, NOW - 85 * MINUTE)
        self.call("retry", command, NOW - 80 * MINUTE, refused=False)
        self.scan()
        self.assertEqual(self.store.list(), ())
        self.assertEqual(self.alerts, [])

    def test_later_progress_in_the_same_checkout_covers_the_refusal(self) -> None:
        self.call("reset", "git reset --hard report", NOW - 85 * MINUTE)
        self.entry("assistant", NOW - 80 * MINUTE, {"type": "text", "text": "— done: the report is ready"})
        self.scan()
        self.assertEqual(self.store.list(), ())
        self.assertEqual(self.alerts, [])

    def test_two_refusals_of_one_unit_share_one_action(self) -> None:
        self.call("reset", "git reset --hard report", NOW - 85 * MINUTE)
        self.call("move", "mv old-report new-report", NOW - 80 * MINUTE)
        self.entry("assistant", NOW - 71 * MINUTE, {"type": "text", "text": "— done: the other checkout is ready"},
                   cwd=self.root / "other")
        self.scan()
        action, = self.store.list()
        self.assertIn("git reset --hard report", action.reason)
        self.assertIn("mv old-report new-report", action.reason)
        self.assertEqual(len(self.alerts), 1)

    def test_existing_for_you_action_covers_the_refusal(self) -> None:
        command = "git reset --hard report"
        self.call("reset", command, NOW - 85 * MINUTE)
        existing = self.store.add(
            title="What should the report unit do?", command="Tell report how to proceed.", machine="natedev",
            cwd=str(self.checkout), requested_by=UNIT.id, reason=f"The permission check refused {command}.",
            waits="The report", concerns="release", dedupe_key="report-reset",
        )
        self.scan()
        self.assertEqual(self.store.list(), (existing,))
        self.assertEqual(self.alerts, [])

    def test_a_failed_alert_retries_without_filing_another_action(self) -> None:
        self.call("reset", "git reset --hard report", NOW - 85 * MINUTE)
        self.alert_status = 1
        self.scan()
        action, = self.store.list()
        first, = self.alerts
        self.alert_status = 0
        self.scan()
        self.scan()
        self.assertEqual(self.store.list(), (action,))
        self.assertEqual(self.alerts, [first, first])

    def test_stall_watch_runs_the_refusal_scan(self) -> None:
        self.call("reset", "git reset --hard report", NOW - 85 * MINUTE)
        with (patch.object(stall_watch, "STATE_DIR", self.root / "watch"),
              patch.object(stall_watch, "PROJECTS_DIR", self.path.parent.parent),
              patch.object(stall_watch, "SEND", self.root / "send.py"),
              patch.object(stall_watch, "machine_name", return_value="natedev"),
              patch.object(stall_watch, "tick", return_value=0),
              patch.object(rca, "remind"),
              patch.dict(os.environ, {"STALL_WATCH_NOW_EPOCH": str(NOW)})):
            self.assertEqual(stall_watch.main(), 0)
        self.assertEqual(len(self.store.list()), 1)
        self.assertEqual(len(self.alerts), 1)
