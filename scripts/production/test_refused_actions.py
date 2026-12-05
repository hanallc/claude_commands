"""Test escalation of classifier refusals with private transcripts and actions."""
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
from typing import cast, override
from unittest.mock import patch
from zoneinfo import ZoneInfo

from scripts.for_you.action import ActionStore
from scripts.lib import transcripts
from scripts.message import rca
from scripts.production import refused_actions, staff, stall_watch, update_registration
from scripts.production.production_doc import Production
from scripts.production.staff_test_support import fixture_runtime_id
from scripts.review_links import review_items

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
                                                 "SHOWRUNNER_STATE_DIR": str(self.root / "production"),
                                                 "FOR_YOU_ACTIONS_DIR": str(self.store.folder)}))
        self.enterContext(staff.supplied_snapshot(staff.StaffSnapshot((OWNER, UNIT))))
        self.questions = []
        read_questions = update_registration.question_records_for_owner

        def question_records(owner: staff.StaffId, *, strict: bool, document: Path | None) -> list[update_registration.QuestionRecord]:
            return [*self.questions, *read_questions(owner, strict=strict, document=document)]

        _ = self.enterContext(patch.object(update_registration, "question_records_for_owner", side_effect=question_records))
        self.alerts = []
        _ = self.enterContext(patch.object(refused_actions, "subprocess", SimpleNamespace(
            run=self.send, TimeoutExpired=subprocess.TimeoutExpired, SubprocessError=subprocess.SubprocessError)))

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

    def saved_questions(self) -> list[update_registration.QuestionRecord]:
        folder = self.root / "production" / OWNER.id / "questions"
        return [update_registration.read_question_record(path, OWNER.id) for path in sorted(folder.glob("*.md"))]

    def run_watcher(self, *, now: float = NOW) -> None:
        with (patch.object(stall_watch, "STATE_DIR", self.root / "watch"),
              patch.object(stall_watch, "PROJECTS_DIR", self.path.parent.parent),
              patch.object(stall_watch, "SEND", self.root / "send.py"),
              patch.object(stall_watch, "machine_name", return_value="natedev"),
              patch.object(stall_watch, "tick", return_value=0) as tick,
              patch.object(rca, "remind") as remind,
              patch.dict(os.environ, {"STALL_WATCH_NOW_EPOCH": str(now)})):
            self.assertEqual(stall_watch.main(), 0)
            tick.assert_called_once()
            remind.assert_called_once()

    def test_question_accepts_an_answer_for_the_unit(self) -> None:
        self.call("reset", "git reset --hard report", NOW - 85 * MINUTE)
        self.scan()
        question, = self.saved_questions()
        members = staff.snapshot()
        item = review_items.question_item(question, members)
        self.assertIn("answer", item.actions)
        self.assertEqual(item.source_unit, UNIT.id)
        self.assertIn(item.id.rsplit("/", 1)[-1], self.store.list()[0].reason)
        scope = Production(self.root / "release.md", OWNER.name, "main", self.checkout,
                           self.root / "release.log", ZoneInfo("UTC"), OWNER)
        relay = update_registration.question_relay(question, scope, update_registration.QuestionStaff.for_record(members))
        self.assertEqual(relay.recipient_or_owner(OWNER.id), UNIT.id)

    def test_helper_and_pre_resume_refusals_share_one_question(self) -> None:
        self.call("reset", "git reset --hard report", NOW - 85 * MINUTE)
        old = self.path
        self.path = old.parent / str(UNIT.current_session) / "subagents" / "agent-editor.jsonl"
        self.path.parent.mkdir(parents=True)
        self.call("move", "mv old-report new-report", NOW - 83 * MINUTE)
        resumed = old.parent.parent / "resumed"
        resumed.mkdir()
        self.path = resumed / old.name
        self.entry("assistant", NOW - 75 * MINUTE, {"type": "text", "text": "Checking the status."})
        self.scan()
        question, = self.saved_questions()
        self.assertEqual(len(question.item.get("permission_refusals", [])), 2)
        self.assertIn("git reset --hard report", question.item.get("question", ""))
        self.assertIn("mv old-report new-report", question.item.get("question", ""))
        self.scan()
        self.assertEqual(self.saved_questions(), [question])

    def test_later_success_after_resume_covers_a_helper_refusal(self) -> None:
        main = self.path
        self.path = main.parent / str(UNIT.current_session) / "subagents" / "agent-editor.jsonl"
        self.path.parent.mkdir(parents=True)
        self.call("reset", "git reset --hard report", NOW - 85 * MINUTE)
        self.path = main
        self.call("retry", "git reset --hard report", NOW - 80 * MINUTE, refused=False)
        self.scan()
        self.assertEqual(self.saved_questions(), [])

    def test_unrelated_edit_and_push_leave_refusal_open(self) -> None:
        self.call("move", "mv draft.md report.md", NOW - 86 * MINUTE)
        self.call("force-push", "git push --force origin report", NOW - 85 * MINUTE)
        self.entry("assistant", NOW - 80 * MINUTE, {"type": "tool_use", "id": "edit", "name": "Edit",
                                                   "input": {"file_path": str(self.checkout / "other.md")}})
        self.entry("user", NOW - 79 * MINUTE, {"type": "tool_result", "tool_use_id": "edit"})
        self.call("push", f"git -C {self.root / 'other'} push origin report", NOW - 78 * MINUTE, refused=False)
        self.scan()
        question, = self.saved_questions()
        self.assertIn("mv draft.md report.md", question.item.get("question", ""))
        self.assertIn("git push --force origin report", question.item.get("question", ""))

    def test_edit_on_the_named_path_covers_the_refusal(self) -> None:
        self.call("move", "mv draft.md report.md", NOW - 85 * MINUTE)
        self.entry("assistant", NOW - 80 * MINUTE, {"type": "tool_use", "id": "edit", "name": "Edit",
                                                   "input": {"file_path": str(self.checkout / "report.md")}})
        self.entry("user", NOW - 79 * MINUTE, {"type": "tool_result", "tool_use_id": "edit"})
        self.scan()
        self.assertEqual(self.saved_questions(), [])

    def test_watcher_leaves_time_for_the_timer_and_scan(self) -> None:
        self.call("reset", "git reset --hard report", NOW - 59 * MINUTE)
        self.run_watcher(now=NOW - MINUTE)
        self.assertEqual(self.saved_questions(), [])
        self.run_watcher()
        self.assertEqual(len(self.saved_questions()), 1)

    def test_scan_errors_leave_the_watcher_and_reminders_running(self) -> None:
        errors = (update_registration.RegistrationFailure("questions", "Invalid question."),
                  subprocess.CalledProcessError(1, ["zstd"]))
        for error in errors:
            with self.subTest(error=type(error).__name__), patch.object(refused_actions, "scan", side_effect=error):
                self.run_watcher()

    def test_closed_question_keeps_coverage_if_scan_state_write_fails(self) -> None:
        self.call("reset", "git reset --hard report", NOW - 85 * MINUTE)
        self.scan()
        self.call("move", "mv old-report new-report", NOW - 80 * MINUTE)
        state_path = self.root / "scan" / f"{UNIT.id}.json"
        save = refused_actions._save_scan  # pyright: ignore[reportPrivateUsage]

        def save_until_question_changes(path: Path, state: refused_actions.RefusalScan) -> None:
            if len(state["covered"]) == 2:
                raise OSError("Cannot write the scan state.")
            save(path, state)

        with patch.object(refused_actions, "_save_scan", side_effect=save_until_question_changes):
            self.scan()
        question, = self.saved_questions()
        self.assertEqual(len(question.item.get("permission_refusals", [])), 2)
        state = cast(refused_actions.RefusalScan, json.loads(state_path.read_text(encoding="utf-8")))
        self.assertEqual(len(state["covered"]), 1)
        update_registration.write_question_record(replace(question, status="closed"))
        action, = self.store.list()
        _ = self.store.mark_done(action.key, evidence="The user made a decision.")
        self.scan()
        self.assertEqual(self.saved_questions(), [replace(question, status="closed")])
        self.assertEqual(len(self.store.list()), 1)

    def test_due_units_share_the_action_and_question_reads(self) -> None:
        self.call("move", "mv draft.md report.md", NOW - 85 * MINUTE)
        other = replace(UNIT, id=staff.StaffId(fixture_runtime_id("other")), name="docs",
                        current_session=staff.StaffId(fixture_runtime_id("other-session")))
        self.path = self.path.with_name(f"{other.current_session}.jsonl")
        self.call("reset", "git reset --hard docs", NOW - 85 * MINUTE)
        records = update_registration.question_records_for_owner
        with (staff.supplied_snapshot(staff.StaffSnapshot((OWNER, UNIT, other))),
              patch.object(ActionStore, "list", autospec=True, side_effect=ActionStore.list) as actions,
              patch.object(update_registration, "question_records_for_owner", wraps=records) as questions):
            self.scan()
            actions.assert_called_once()
            questions.assert_called_once()
        self.assertEqual(len(self.saved_questions()), 2)
        self.assertEqual(len(self.store.list()), 2)

    def test_compressed_helper_decodes_once_with_a_time_budget(self) -> None:
        main = self.path
        self.path = main.parent / str(UNIT.current_session) / "subagents" / "agent-editor.jsonl"
        self.path.parent.mkdir(parents=True)
        self.call("reset", "git reset --hard report", NOW - 85 * MINUTE)
        with self.path.with_suffix(".jsonl.zst").open("wb") as output:
            _ = transcripts.compress_transcript(self.path, output)
        self.path.unlink()
        self.path = main
        with patch.object(transcripts, "decompress_transcript", wraps=transcripts.decompress_transcript) as decode:
            self.scan()
            self.scan()
            decode.assert_called_once()
            timeout = cast(float, decode.call_args.kwargs["timeout"])
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 5)
        self.assertEqual(len(self.saved_questions()), 1)
