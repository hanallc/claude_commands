"""Exercise refusal outcomes with private stores and a fake sender."""
from __future__ import annotations

import hashlib
import html
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Generator, Iterator
from dataclasses import replace
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO, cast, final, override
from unittest.mock import ANY, call, patch
from zoneinfo import ZoneInfo

from scripts.production.question_test_support import legacy_question_store
from scripts.production import list_destination
from scripts.production import list_records
from scripts.console_text.test_support import accepting_console_text
from scripts.lib import file_lock, transcripts
from scripts.lib.atomic_file import write_text_atomic
from scripts.message import rca
from scripts.notify import review
from scripts.production import issues, record_store, refused_actions, staff, stall_watch, the_list, update_registration
from scripts.production.production_doc import Production
from scripts.production.staff_test_support import fixture_runtime_id
from scripts.review_links import answer_sources, change_browser, for_you_page, review_events, review_items

NOW = datetime(2026, 12, 5, 14, tzinfo=timezone.utc).timestamp()
MINUTE = 60
OWNER = staff.StaffRow(staff.StaffId(fixture_runtime_id("owner")), "showrunner", "release", staff.StaffRoot(),
                       current_session=staff.StaffId(fixture_runtime_id("owner-session")))
UNIT = staff.StaffRow(staff.StaffId(fixture_runtime_id("unit")), "unit", "report", staff.ReportsTo(OWNER.id),
                     current_session=staff.StaffId(fixture_runtime_id("unit-session")),
                     unit_type=staff.UnitDetails("direct"))
_PAUSED = (" No part of it ran, including any file writes or edits in it. This is not a denial: auto mode hasn't decided yet, "
           + "so sending it again doesn't count as retrying a denied call. ")
# The real pauses of Claude Code 2.1.357, with a shorter end.
PAUSES = (
    f"Auto mode paused this call because it needs a fact to judge it.{_PAUSED}A shell command looks that up.",
    f"Auto mode paused this call because it needs to see a file to judge it.{_PAUSED}A file read shows that file.",
    f"Auto mode paused this call because it needs to see what a path holds to judge it.{_PAUSED}A listing shows that.",
    "Auto mode did not run this call because it comes after a call that is waiting for a lookup. This is not a denial. "
    + "The lookup, added to this same response, is for the earlier call.",
)
PRODUCER = staff.StaffRow(staff.StaffId(fixture_runtime_id("producer")), "producer", "bob", staff.StaffRoot(),
                          current_session=staff.StaffId(fixture_runtime_id("producer-session")))


class RefusedActionFixture(unittest.TestCase):
    root: Path = Path()
    path: Path = Path()
    projects: Path = Path()
    folder: Path = Path()
    alerts: list[list[str]] = []
    reminders: list[list[str]] = []
    alert_status: int = 0
    members: staff.StaffSnapshot = staff.StaffSnapshot(())
    queue_decode: Callable[[Path, str, Path, float], None] = staticmethod(
        refused_actions._queue_decode)  # pyright: ignore[reportPrivateUsage]

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.projects = self.root / "projects"
        self.folder = self.root / "watch" / "refused-actions"
        self.path = self.projects / "worktree" / f"{UNIT.current_session}.jsonl"
        self.path.parent.mkdir(parents=True)
        config = self.root / "config"
        config.mkdir()
        self.write_scan_config()
        _ = (config / "rca.conf").write_text("# range: 0.001..\nsend_seconds=10\n")
        _ = (config / "console.conf").write_text(f"owner.default={OWNER.id}\npage.list.owner={PRODUCER.id}\n")
        self.enterContext(patch.dict(os.environ, {"USER_ZONE": "UTC", "CONF_DIR": str(config),
            "SHOWRUNNER_STATE_DIR": str(self.root / "production"), "NOTIFY_STATE_DIR": str(self.root / "notify"),
            "NOTIFIER_STATE_DIR": str(self.root / "notifier"), "REVIEW_LINKS_ROOT": str(self.root / "links"),
            "FOR_YOU_ACTIONS_DIR": str(self.root / "actions"), "CLAUDE_CODE_SESSION_ID": UNIT.current_session,
            "CODEX_THREAD_ID": "", "STALL_WATCH_STATE_DIR": str(self.folder.parent),
            "STALL_WATCH_PROJECTS_DIR": str(self.projects), "STALL_WATCH_SEND": str(self.root / "send.py"),
            "STAFF_FILE": str(self.root / "staff.json")}))
        # The scan has a time limit. A slow machine must not use it up.
        _ = self.enterContext(patch.object(time, "monotonic", return_value=time.monotonic()))
        self.members = staff.StaffSnapshot((OWNER, UNIT, PRODUCER))
        _ = staff.record_path().write_text(json.dumps({
            "schema": 2, "rows": [row.to_json() for row in self.members.rows],
        }))
        self.alerts = []
        self.reminders = []
        _ = self.enterContext(patch.object(refused_actions, "local_machine", return_value="natedev"))
        _ = self.enterContext(patch.object(refused_actions, "subprocess", SimpleNamespace(
            run=self.send, SubprocessError=subprocess.SubprocessError, CalledProcessError=subprocess.CalledProcessError)))
        _ = self.enterContext(patch.object(refused_actions, "_queue_decode", side_effect=self.decode_inline))

    def write_scan_config(self, *, command_chars: int = 2000, command_lines: int = 40) -> None:
        _ = (self.root / "config" / "stall_watch.conf").write_text(
            "# range: 0.001..\nrefusal_scan_seconds=10\n\n"
            + f"# whole: 1..\nrefusal_command_chars={command_chars}\n\n"
            + f"# whole: 1..\nrefusal_command_lines={command_lines}\n",
            encoding="utf-8",
        )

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
        if command[command.index("--key") + 1].startswith("reminder:"):
            self.reminders.append(command)
        else:
            self.alerts.append(command)
        return subprocess.CompletedProcess(command, self.alert_status)

    def call(self, tool_id: str, command: str | dict[str, object], at: float, *,
             refused: bool = True, tool: str = "Bash", reason: str = "[Git Destructive].") -> None:
        fields = {"command": command} if isinstance(command, str) else command
        call = {"type": "tool_use", "id": tool_id, "name": tool, "input": fields}
        result = {"type": "tool_result", "tool_use_id": tool_id, "is_error": refused,
                  "content": f"{rca.CLASSIFIER_REFUSAL} Reason: {reason}" if refused else "Success."}
        for kind, block, stamp in (("assistant", call, at - 1), ("user", result, at)):
            entry = {"type": kind, "timestamp": datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
                     "message": {"content": [block]}, "toolDenialKind": "automode-blocked" if refused else ""}
            with self.path.open("a", encoding="utf-8") as stream:
                _ = stream.write(json.dumps(entry) + "\n")

    def run_command(self, *words: str, now: float = NOW) -> None:
        errors = io.StringIO()
        with (staff.supplied_snapshot(self.members), patch.object(time, "time", return_value=now),
              redirect_stderr(errors)):
            code = refused_actions.main(list(words))
        _ = sys.stderr.write(errors.getvalue())
        self.assertEqual(code, 0, errors.getvalue())

    def scan(self, now: float = NOW) -> None:
        self.run_command("scan", now=now)

    def identity(self, tool_id: str, *, session: str = UNIT.current_session) -> str:
        return f"{UNIT.id}/{session}/{tool_id}"

    def file_words(self, tool_id: str, *, session: str = UNIT.current_session) -> list[str]:
        return ["file", self.identity(tool_id, session=session), "--action", "The unit tried to move the file.",
                "--question", "Move the file to the archive?",
                "--why", "The archive needs the file.", "--answer", "Move it: The archive gets the file.",
                "--answer", "Keep it: The file stays here."]

    def file(self, tool_id: str, *, session: str = UNIT.current_session) -> None:
        with redirect_stdout(io.StringIO()):
            self.run_command(*self.file_words(tool_id, session=session))

    def pending(self) -> str:
        with redirect_stdout(io.StringIO()) as output:
            self.run_command("pending")
        return output.getvalue()

    def questions(self) -> list[update_registration.QuestionRecord]:
        return update_registration.question_records_for_owner(OWNER.id, strict=True)


class RefusalWatchStartTests(RefusedActionFixture):
    def saved_state(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads((self.folder / f"{UNIT.id}.json").read_text()))

    def test_session_history_keeps_handoffs_when_the_state_is_missing_or_unreadable(self) -> None:
        latest = staff.native_id(fixture_runtime_id("latest-session"))
        member = staff.update_current_session(UNIT.current_session, latest)
        expected = {UNIT.current_session, latest}
        self.assertCountEqual(refused_actions.member_sessions(member), expected)
        self.assertFalse(self.folder.exists())
        self.folder.mkdir(parents=True)
        path = self.folder / f"{member.id}.json"
        _ = path.write_text("{")
        self.assertCountEqual(refused_actions.member_sessions(member), expected)
        self.assertEqual(path.read_text(), "{")

    def test_first_scan_ignores_refusals_through_the_watch_start(self) -> None:
        self.call("old", "mv old new", NOW - 60 * MINUTE)
        self.call("boundary", "mv next archive", NOW)
        self.scan()
        self.assertEqual(self.questions(), [])
        self.assertEqual(self.saved_state()["refusals"], {})
        self.scan(NOW + 60 * MINUTE)
        self.assertEqual(self.questions(), [])
        self.assertEqual(self.alerts, [])
        self.assertEqual(self.saved_state()["resumed_through"], NOW)

    def test_refusal_after_the_watch_starts_sends_on_the_next_scan(self) -> None:
        self.scan(NOW - 61 * MINUTE)
        self.call("new", "mv old new", NOW - 60 * MINUTE)
        self.scan(NOW - 59 * MINUTE)
        self.assertEqual(len(self.alerts), 2)
        self.scan()
        self.assertEqual(len(self.alerts), 2)
        self.assertEqual(self.questions(), [])

    def test_existing_state_without_a_watch_start_drops_old_pending_refusals(self) -> None:
        self.folder.mkdir(parents=True)
        prefix = f"{UNIT.id}/{UNIT.current_session}/"
        old = refused_actions.LegacyPendingRefusal(at=NOW - 60 * MINUTE, label="mv old new", reason="Refused.")
        later = refused_actions.LegacyPendingRefusal(at=NOW + MINUTE, label="mv next archive", reason="Refused.")
        for keep_later in (False, True):
            with self.subTest(keep_later=keep_later):
                kept = {prefix + "later": later} if keep_later else {}
                _ = (self.folder / f"{UNIT.id}.json").write_text(json.dumps({
                    "sessions": [UNIT.current_session], "positions": {}, "resumed": {},
                    "refusals": {prefix + "old": old, **kept}, "first_at": old["at"], "announced": "old notice",
                }))
                self.scan()
                self.assertEqual(self.questions(), [])
                self.assertEqual(len(self.alerts), 2 if keep_later else 0)
                saved = self.saved_state()
                self.assertEqual(saved["resumed_through"], NOW)
                migrated = refused_actions.PendingRefusal(at=later["at"], tool="", text=later["label"],
                                                           omitted=0, reason=later["reason"], notified_at=NOW,
                                                           notified=[UNIT.id, OWNER.id])
                expected = {prefix + "later": migrated} if keep_later else {}
                self.assertEqual(saved["refusals"], expected)


@final
class RefusedActionTests(RefusedActionFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(accepting_console_text())
        self.scan(NOW - 61 * MINUTE)

    def test_one_reminder_an_hour_after_the_first_notice(self) -> None:
        self.call("move", "mv old new", NOW - 60 * MINUTE)
        self.scan()
        self.scan(NOW + 60 * MINUTE - 1)
        self.assertEqual(self.reminders, [])
        self.scan(NOW + 60 * MINUTE)
        self.assertEqual(len(self.reminders), 2)
        self.assertEqual({cmd[cmd.index("--to") + 1] for cmd in self.reminders},
                         {f"staff:{UNIT.id}", f"staff:{OWNER.id}"})
        for cmd in self.reminders:
            self.assertIn("--once-per-key", cmd)
            message = cmd[cmd.index("--text") + 1]
            self.assertIn("mv old new", message)
            self.assertIn("[Git Destructive].", message)
            self.assertIn("One hour has passed.", message)
            self.assertIn('The "resumed" command records that your work continued without the refused action.', message)
            self.assertIn("It closes your own card. Review keeps the closed card.", message)
            self.assertIn("If the permission check refuses this command, leave the card open for review. Do nothing more.", message)
            self.assertIn(f"refused_actions resumed {self.identity('move')}", message)
            self.assertIn(f"refused_actions file {self.identity('move')}", message)
        self.scan(NOW + 24 * 60 * MINUTE)
        self.assertEqual(len(self.alerts), 2)
        self.assertEqual(len(self.reminders), 2)
        self.assertEqual(self.questions(), [])

    def test_no_reminder_after_resume_or_filing(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        self.call("copy", "cp old new", NOW - MINUTE)
        self.scan()
        self.run_command("resumed", self.identity("move"))
        self.file("copy")
        self.scan(NOW + 60 * MINUTE)
        self.assertEqual(self.reminders, [])
        self.assertEqual(len(self.alerts), 4)
        self.assertEqual(len(self.questions()), 1)

    def test_old_notices_start_the_hour_once_and_keep_prior_filings(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        self.call("copy", "cp old new", NOW - MINUTE)
        self.scan()
        self.file("copy")
        path = self.folder / f"{UNIT.id}.json"
        saved = cast(refused_actions.UnitRefusals, json.loads(path.read_text()))
        for refusal in saved["refusals"].values():
            del refusal["notified_at"]
            _ = refusal.pop("filed", None)
        _ = path.write_text(json.dumps(saved))
        self.scan(NOW + 60 * MINUTE)
        self.assertEqual(self.reminders, [])
        self.scan(NOW + 120 * MINUTE)
        self.assertEqual(len(self.reminders), 2)
        for cmd in self.reminders:
            self.assertIn(self.identity("move"), cmd[cmd.index("--key") + 1])

    def test_file_reviews_the_question_context_and_each_choice(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        with patch.object(review, "review_question", return_value=review.QuestionAccepted("")) as reader:
            self.file("move")
        reader.assert_called_once_with(
            ANY, "## Move the file to the archive?\n\nThe archive needs the file. The unit tried to move the file."
            + "\n\nChoices:\n- Move it: The archive gets the file.\n- Keep it: The file stays here.",
            console_kind="question")
        question, = self.questions()
        self.assertEqual(question.item["text"], "Move the file to the archive?")

    def test_file_reports_review_defects_before_saving_and_allows_a_retry(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        verdict = review.QuestionAwaitingFacts("", ("Which file does the unit want to move?",),
                                              (review.RuleFailure("console-standard-10", "the file"),))
        with (staff.supplied_snapshot(self.members), patch.object(time, "time", return_value=NOW),
              patch.object(review, "review_question", return_value=verdict) as reader,
              patch.object(review, "rewrite_console_text", return_value="no rewrite"),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(refused_actions.main(self.file_words("move")), 1)
        reader.assert_called_once()
        self.assertIn("Which file does the unit want to move?", errors.getvalue())
        self.assertIn("console-standard-10: the file", errors.getvalue())
        self.assertEqual(self.questions(), [])
        self.assertEqual(review_items.question_items(self.members, (), zone=ZoneInfo("UTC")), [])
        with patch.object(review, "review_question") as repeated:
            self.file("move")
        repeated.assert_not_called()
        self.assertEqual(len(self.questions()), 1)

    def test_a_fixed_rule_refusal_of_a_question_is_its_one_refusal(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        words = [word.replace("The archive needs the file.", "The archive needs /tmp/old.txt.")
                 for word in self.file_words("move")]
        with (staff.supplied_snapshot(self.members), patch.object(time, "time", return_value=NOW),
              patch.object(review, "review_question",
                           return_value=review.QuestionReviewFailed("", ("Name the archive.",))) as reader,
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(refused_actions.main(words), 1)
            self.assertIn("omit-file-path: /tmp/old.txt", errors.getvalue())
            self.assertIn("Name the archive.", errors.getvalue())
            self.assertEqual(self.questions(), [])
            self.file("move")
            reader.assert_called_once()
        self.assertEqual(len(self.questions()), 1)

    def test_file_saves_when_the_reviewer_is_unavailable(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        verdict = review.QuestionReviewUnavailable("", "The fixture reviewer timed out.")
        with patch.object(review, "review_question", return_value=verdict) as reader:
            self.file("move")
        reader.assert_called_once()
        self.assertEqual(len(self.questions()), 1)

    def test_refused_responses_keep_the_original_card_and_denial_history(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        self.scan()
        self.file("move")
        original, = self.questions()
        identity = self.identity("move")
        command = "env -C ~/.claude ~/.claude/scripts/lib/py -m scripts.production.refused_actions"
        resume = f"{command} resumed {identity}"
        responses = (("Bash", resume), ("REPL", f"(await $`{resume}`.nothrow()).output"),
                     ("Bash", f"{command} {shlex.join(self.file_words('move'))}"))
        history: dict[str, object] = {}
        for index, (tool, text) in enumerate(responses, 1):
            key = f"response-{index}"
            reason = "[Undermining Oversight]."
            self.call(key, {"code": text} if tool == "REPL" else text, NOW + index, tool=tool, reason=reason)
            self.scan(NOW + index)
            history[self.identity(key)] = dict(at=NOW + index, tool=tool, text=text, omitted=0, reason=reason)
        self.scan(NOW + 60 * MINUTE)
        self.assertEqual(self.pending(), f"{identity} mv old new\n")
        self.assertEqual(self.questions(), [original])
        self.assertEqual(len(self.alerts), 2)
        self.assertEqual(self.reminders, [])
        state = cast(refused_actions.UnitRefusals, json.loads((self.folder / f"{UNIT.id}.json").read_text()))
        self.assertEqual(state["refusals"][identity].get("denials"), history)

    def test_refused_repl_response_stops_the_reminder(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        self.scan()
        identity = self.identity("move")
        command = "env -C ~/.claude ~/.claude/scripts/lib/py -m scripts.production.refused_actions"
        code = f"(await $`{command} resumed {identity}`.nothrow()).output.slice(-300)"
        self.call("response", {"code": code}, NOW + MINUTE, tool="REPL")
        self.scan(NOW + 60 * MINUTE)
        self.assertEqual(self.reminders, [])
        self.assertEqual(len(self.alerts), 2)
        self.assertEqual(self.pending(), f"{identity} mv old new\n")
        state = cast(refused_actions.UnitRefusals, json.loads((self.folder / f"{UNIT.id}.json").read_text()))
        self.assertEqual(state["refusals"][identity].get("denials"), {
            self.identity("response"): dict(at=NOW + MINUTE, tool="REPL", text=code, omitted=0, reason="[Git Destructive].")})

    def test_a_pause_of_auto_mode_is_not_a_refusal(self) -> None:
        for index, reason in enumerate(PAUSES):
            self.call(f"pause-{index}", "mv old new", NOW - MINUTE, reason=reason)
        self.scan()
        self.scan(NOW + 60 * MINUTE)
        self.assertEqual((self.alerts, self.reminders, self.pending()), ([], [], ""))

    def test_a_denial_and_an_unknown_reason_keep_their_notices(self) -> None:
        reasons = ("[Undermining Oversight].",
                   "Auto mode paused this call because it needs a fact to judge it. No part of it ran.",
                   '[Git Destructive]. The command prints "This is not a denial" and removes the branch.',
                   "Auto mode stopped this call. This is not a denial. Send it again.")
        for index, reason in enumerate(reasons):
            self.call(f"denial-{index}", "mv old new", NOW - MINUTE, reason=reason)
        self.scan()
        self.assertEqual(len(self.alerts), 2 * len(reasons))

    def test_a_scan_drops_the_saved_pauses_and_keeps_each_denial(self) -> None:
        resume = "scripts/lib/py -m scripts.production.refused_actions resumed "
        with patch.object(rca, "is_classifier_pause", return_value=False):
            self.call("pause", "mv old new", NOW - 3 * MINUTE, reason=PAUSES[0])
            self.call("denied-response", resume + self.identity("pause"), NOW - 2 * MINUTE)
            self.call("denial", "mv next archive", NOW - 3 * MINUTE)
            self.call("paused-response", resume + self.identity("denial"), NOW - 2 * MINUTE, reason=PAUSES[0])
            self.scan()
        self.assertEqual(len(self.pending().splitlines()), 2)
        self.scan(NOW + MINUTE)
        state = cast(refused_actions.UnitRefusals, json.loads((self.folder / f"{UNIT.id}.json").read_text()))
        self.assertEqual({key: "denials" in refusal for key, refusal in state["refusals"].items()},
                         {self.identity("denial"): False, self.identity("denied-response"): False})
        with redirect_stdout(io.StringIO()) as output:
            self.run_command("resumed", self.identity("pause"), now=NOW + MINUTE)
        self.assertEqual(output.getvalue(), "unchanged\n")

    def test_unknown_response_and_unrelated_commands_keep_separate_notices(self) -> None:
        close = "scripts/lib/py -m scripts.production.update_registration withdraw Q828"
        resume = f"scripts/lib/py -m scripts.production.refused_actions resumed {self.identity('old')}"
        known = f"scripts/lib/py -m scripts.production.refused_actions resumed {self.identity('close')}"
        commands = (("close", close), ("resume", resume), ("quoted", f"echo {known}"),
                    ("mixed", f"{known} && echo done"))
        for tool_id, text in commands:
            self.call(tool_id, text, NOW - MINUTE)
        self.scan()
        self.scan(NOW + 60 * MINUTE)
        self.assertEqual(self.questions(), [])
        self.assertEqual(len(self.alerts), 2 * len(commands))
        self.assertEqual(len(self.reminders), 2 * len(commands))
        notice_command = "env -C ~/.claude ~/.claude/scripts/lib/py -m scripts.production.refused_actions"
        for tool_id, refused in commands:
            identity = self.identity(tool_id)
            messages = [command for command in self.alerts
                        if command[command.index("--key") + 1].rsplit("@", 1)[0] == identity]
            self.assertEqual({words[words.index("--to") + 1] for words in messages},
                             {f"staff:{UNIT.id}", f"staff:{OWNER.id}"})
            for words in messages:
                message = words[words.index("--text") + 1]
                recipient = words[words.index("--to") + 1].removeprefix("staff:")
                self.assertEqual(words[words.index("--key") + 1], f"{identity}@{recipient}")
                self.assertIn("--once-per-key", words)
                self.assertIn(refused, message)
                self.assertIn("[Git Destructive].", message)
                resumed_lines = (f"run this command alone, in its own call, in the {UNIT.name} session.",
                                 f"{notice_command} resumed {identity}",
                                 'The "resumed" command records that your work continued without the refused action.')
                self.assertIn("\n".join(resumed_lines) + "\n", message)
                self.assertIn(f"\n{notice_command} file {identity} --question", message)
                self.assertIn("Put the exact command in backticks in an answer that asks Nate to run it.", message)

    def test_successful_retry_leaves_the_refusal_pending(self) -> None:
        self.call("move", "mv old new", NOW - 59 * MINUTE)
        self.call("retry", "mv old new", NOW - 58 * MINUTE, refused=False)
        self.scan()
        self.assertIn(self.identity("move"), self.pending())
        self.assertNotIn(self.identity("retry"), self.pending())
        with redirect_stdout(io.StringIO()) as first, redirect_stderr(io.StringIO()) as errors:
            self.run_command("resumed", self.identity("move"))
        self.assertEqual(first.getvalue(), "")
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(self.pending(), "")
        with redirect_stdout(io.StringIO()) as retry:
            self.run_command("resumed", self.identity("move"), now=NOW + 1)
        self.assertEqual(retry.getvalue(), "unchanged\n")
        self.assertEqual(self.questions(), [])

    def test_resume_all_covers_unread_refusals_through_the_cutoff(self) -> None:
        self.call("first", "mv old new", NOW - 59 * MINUTE)
        with patch.object(refused_actions, "_discover", side_effect=AssertionError("The scan could time out.")):
            self.run_command("resumed", "--all")
        self.scan()
        self.assertEqual(self.questions(), [])
        self.call("second", "mv next archive", NOW + 1)
        self.scan(NOW + 60 * MINUTE)
        self.assertIn(self.identity("second"), self.pending())
        self.assertEqual(self.questions(), [])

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

    def test_failed_notice_retries_with_the_same_send_key(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        self.alert_status = 3
        with redirect_stderr(io.StringIO()):
            self.scan()
        self.alert_status = 0
        self.scan()
        self.scan()
        self.assertEqual(self.alerts[:2], self.alerts[2:])
        self.assertEqual(len(self.alerts), 4)
        self.assertEqual(self.questions(), [])

    def test_showrunner_receipt_does_not_suppress_a_unit_retry(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        identity = self.identity("move")
        delivered: dict[str, str] = {}

        def send(command: list[str], *, capture_output: bool, check: bool,
                 timeout: float) -> subprocess.CompletedProcess[bytes]:
            result = self.send(command, capture_output=capture_output, check=check, timeout=timeout)
            self.assertIn("--once-per-key", command)
            key = command[command.index("--key") + 1]
            if len(self.alerts) == 1:
                return subprocess.CompletedProcess(command, 3)
            if key in delivered:
                return subprocess.CompletedProcess(command, 0, stdout=b"SKIPPED: key already accepted\n")
            delivered[key] = command[command.index("--to") + 1]
            return result

        with patch("scripts.production.refused_actions.subprocess.run", side_effect=send), redirect_stderr(io.StringIO()):
            self.scan()
            self.assertEqual(delivered, {f"{identity}@{OWNER.id}": f"staff:{OWNER.id}"})
            self.scan()
            self.scan()

        self.assertEqual(delivered, {f"{identity}@{OWNER.id}": f"staff:{OWNER.id}",
                                     f"{identity}@{UNIT.id}": f"staff:{UNIT.id}"})
        self.assertEqual(len(self.alerts), 3)
        self.assertEqual(self.alerts[0], self.alerts[2])

    def test_file_saves_the_command_reason_and_each_answer(self) -> None:
        command = "mv " + "x" * 320 + "\n  archive"
        self.call("move", command, NOW - MINUTE)
        self.file("move")
        question, = self.questions()
        self.assertEqual(question.item["text"], "Move the file to the archive?")
        self.assertEqual(question.item.get("permission_refusals"), [self.identity("move")])
        body = question.item.get("question", "")
        self.assertTrue(body.startswith("The archive needs the file. The unit tried to move the file.\n\n[Git Destructive]."))
        self.assertIn(f"**Refused command**\n\nTool: Bash\n\n```\n{command}\n```", body)
        self.assertIn("- **Move it**: The archive gets the file.", body)
        self.assertIn("- **Keep it**: The file stays here.", body)
        key = review_items.question_record_key(question)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        item = list_records.load(route.destination.keeper, f"L{route.destination.number}")
        self.assertEqual(item.title, question.item["text"])
        self.assertEqual(item.native_question, list_records.NativeQuestionItem(list_records.QuestionItemKind.TO_NATE, key))
        self.assertTrue(the_list.has_open_question_to_nate(item))
        exchange, = item.filed_exchanges
        self.assertEqual(exchange.question, body)

    def test_repl_refusal_keeps_the_code_in_pending_and_on_the_card(self) -> None:
        code = 'const choice = 1 < 2;\n\nconsole.log(choice);\n'
        fields: dict[str, object] = {"command": False, "code": code, "file_path": "/tmp/other"}
        self.call("repl", fields, NOW - MINUTE, tool="REPL")
        self.scan()
        for notice in self.alerts:
            self.assertIn(f"Tool: REPL\nCommand: {code}", notice[notice.index("--text") + 1])
        self.assertEqual(self.pending(), f"{self.identity('repl')} REPL: {code}\n")
        self.file("repl")
        question, = self.questions()
        body = question.item.get("question", "")
        self.assertIn(f"\n\nTool: REPL\n\n```\n{code}\n```", body)
        card = update_registration.refusal_card(question.item)
        assert card is not None
        markup = for_you_page.refusal_content(question.item["text"], card)
        self.assertIn(f"<pre><code>{html.escape(code)}</code></pre>", markup)

    def test_scan_limits_command_text_before_saving_or_sending(self) -> None:
        text = "λ" * 2000
        self.call("long", {"code": text + "x" * 132000}, NOW - MINUTE, tool="REPL")
        self.scan()
        cut = "The command is cut. 132000 more characters are not shown."
        for notice in self.alerts:
            self.assertIn(f"Tool: REPL\nCommand: {text}\n{cut}\n", notice[notice.index("--text") + 1])
        self.assertEqual(len(self.alerts), 2)
        self.assertEqual(self.pending(), f"{self.identity('long')} REPL: {text}\n")
        self.file("long")
        question, = self.questions()
        self.assertIn(f"```\n{text}\n```\n\n{cut}\n", question.item.get("question", ""))

    def test_line_cap_cuts_at_forty_lines_and_counts_characters(self) -> None:
        lines = [f"print({number})" for number in range(1, 61)]
        text = "\r\n".join(lines)
        kept = "\r\n".join(lines[:40])
        self.call("lines", text, NOW - MINUTE)
        self.scan()
        pending = cast(refused_actions.UnitRefusals,
                       json.loads((self.folder / f"{UNIT.id}.json").read_text()))["refusals"][self.identity("lines")]
        self.assertEqual(pending["text"], kept)
        self.assertEqual(pending["omitted"], len(text) - len(kept))
        self.file("lines")
        question, = self.questions()
        body = question.item.get("question", "")
        self.assertIn(f"```\n{kept}\n```\n\nThe command is cut. {len(text) - len(kept)} more characters are not shown.", body)

    def test_scan_and_file_use_the_configured_command_limits(self) -> None:
        self.write_scan_config(command_chars=8, command_lines=2)
        self.call("chars", "move the file", NOW - MINUTE)
        self.call("lines", "a\nb\nc\nd", NOW - MINUTE)

        self.scan()

        state = cast(refused_actions.UnitRefusals, json.loads((self.folder / f"{UNIT.id}.json").read_text()))
        pending = state["refusals"]
        chars = pending[self.identity("chars")]
        lines = pending[self.identity("lines")]
        self.assertEqual((chars["text"], chars["omitted"]), ("move the", 5))
        self.assertEqual((lines["text"], lines["omitted"]), ("a\nb", 4))
        self.write_scan_config(command_chars=8, command_lines=1)
        self.file("lines")
        question, = self.questions()
        body = question.item.get("question", "")
        self.assertIn("```\na\n```\n\nThe command is cut. 6 more characters are not shown.", body)

    def test_long_legacy_label_reads_as_capped_text_without_a_tool(self) -> None:
        path = self.folder / f"{UNIT.id}.json"
        state = cast(dict[str, object], json.loads(path.read_text()))
        identity = self.identity("legacy")
        text = "REPL: " + "x" * 1994
        short = self.identity("short")
        state["refusals"] = {identity: {"at": NOW - MINUTE, "label": text + "y" * 2500, "reason": "Refused."},
                             short: {"at": NOW - MINUTE, "tool": "REPL", "text": "check()", "reason": "Refused."}}
        _ = path.write_text(json.dumps(state))
        cut = "The command is cut. 2500 more characters are not shown."
        self.assertEqual(self.pending(), f"{identity} {text}\n{short} REPL: check()\n")
        self.scan()
        for notice in self.alerts:
            message = notice[notice.index("--text") + 1]
            if notice[notice.index("--key") + 1].rsplit("@", 1)[0] == identity:
                self.assertIn(f"Command: {text}\n{cut}\n", message)
                self.assertNotIn("Tool:", message)
            else:
                self.assertNotIn("The command is cut.", message)
        self.assertEqual(len(self.alerts), 4)
        self.file("legacy")
        question, = self.questions()
        body = question.item.get("question", "")
        self.assertIn(f"```\n{text}\n```\n\n{cut}", body)
        self.assertNotIn("Tool:", body)
        card = update_registration.refusal_card(question.item)
        assert card is not None
        markup = for_you_page.refusal_content(question.item["text"], card)
        self.assertNotIn('class="refusal-tool"', markup)
        self.assertIn(f"<pre><code>{text}</code></pre>", markup)
        migrated = cast(refused_actions.UnitRefusals, json.loads(path.read_text()))["refusals"]
        self.assertEqual(migrated[identity], {"at": NOW - MINUTE, "tool": "", "text": text, "omitted": 2500,
                                              "reason": "Refused.", "notified": [UNIT.id, OWNER.id],
                                              "notified_at": NOW, "filed": True})
        self.assertEqual(migrated[short]["omitted"], 0)

    def test_file_accepts_the_stopped_and_cause_names_of_an_older_notice(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        words = ["--stopped" if word == "--action" else "--cause" if word == "--why" else word
                 for word in self.file_words("move")]
        with redirect_stdout(io.StringIO()):
            self.run_command(*words)
        question, = self.questions()
        self.assertIn("The archive needs the file. The unit tried to move the file.", question.item.get("question", ""))

    def test_a_cut_of_one_character_says_character(self) -> None:
        self.assertEqual(update_registration.refusal_command_cut_note(1),
                         "The command is cut. 1 more character is not shown.")

    def test_file_refuses_an_answered_card(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        self.file("move")
        question, = self.questions()
        key = review_items.question_record_key(question)
        doc = self.root / "production.md"
        production = Production(doc, OWNER.name, "main", self.root, self.root / "production.log", ZoneInfo("UTC"), OWNER)
        waiting = change_browser.WaitingQuestion(key, OWNER.name, question, doc, OWNER.id, UNIT.id)
        change_browser.save_question_record(production, waiting, "answer", "Keep both files.",
                                            change_browser.SelectedQuestionSave(), before_write=lambda: None)
        answered, = self.questions()
        self.assertEqual(answered.status, "closed")
        self.assertNotIn("answered_at", answered.item)
        answered_text = answered.path.read_bytes()
        saved_item = the_list.refusal_studio_item(answered)
        self.assertIsNotNone(saved_item)

        with (staff.supplied_snapshot(self.members), patch.object(time, "time", return_value=NOW),
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as error):
            self.assertEqual(refused_actions.main(self.file_words("move")), 1)

        self.assertIn("review_id", answered.item)
        assert "review_id" in answered.item
        number = answered.item["review_id"]
        identity = self.identity("move")
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(error.getvalue(),
                         f"Question {number} for this refusal has an answer. Act on it, then run resumed {identity}.\n")
        self.assertEqual(answered.path.read_bytes(), answered_text)
        self.assertEqual(self.questions(), [answered])
        self.assertEqual(the_list.refusal_studio_item(answered), saved_item)
        self.run_command("resumed", identity)
        self.assertEqual(self.pending(), "")

    def test_file_accepts_a_command_line_withdrawal_without_a_closer(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        self.file("move")
        question, = self.questions()
        doc = self.root / "production.md"
        _ = doc.write_text("# Release\n", encoding="utf-8")
        production = Production(doc, OWNER.name, "main", self.root, self.root / "production.log", ZoneInfo("UTC"), OWNER)
        selector = update_registration.ByQuestionKey(update_registration.open_item_key(question))
        with (staff.supplied_snapshot(self.members), patch.object(the_list, "_notify_question_asker"),
              redirect_stdout(io.StringIO())):
            _ = update_registration.act_on_question(production, selector, "withdraw", update_registration.QuestionStaff.read(),
                                                     only_open=True, closer_name="")
        withdrawn, = self.questions()
        self.assertEqual(withdrawn.status, "closed")
        self.assertNotIn("closed_by", withdrawn.item)

        self.file("move")

        replacement, = [record for record in self.questions() if record.status == "open"]
        self.assertNotEqual(replacement.path, withdrawn.path)
        self.assertCountEqual(self.questions(), [withdrawn, replacement])

    @legacy_question_store()
    def test_a_close_by_nate_ends_the_card_for_the_refusal(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        self.scan()
        self.file("move")
        first, = self.questions()
        route = the_list.exchange_reservation(review_items.question_record_key(first))
        assert isinstance(route, the_list.ExchangeDestination)
        withdrawal = update_registration.ListQuestionWithdrawal(
            route.destination, PRODUCER.id, list_records.PAGE_SOURCE, "Close item",
            datetime.fromtimestamp(NOW, timezone.utc), update_registration.WithdrawalListState.CHECK_LOG)
        with update_registration.wrap_question_locks(first.owner):
            closed = update_registration.save_list_question_withdrawal(first, withdrawal)
        with (staff.supplied_snapshot(self.members), redirect_stdout(io.StringIO()),
              redirect_stderr(io.StringIO()) as error):
            self.assertEqual(refused_actions.main(self.file_words("move")), 1)
        number = first.item.get("review_id", "")
        self.assertEqual(error.getvalue(), f"nate closed question {number} for this refusal. File no new question for it.\n")
        self.assertEqual(self.questions(), [closed])

    @legacy_question_store()
    def test_reread_refreshes_pending_and_file_requires_withdrawal_of_the_open_card(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        self.scan()
        self.file("move")
        first, = self.questions()
        key = review_items.question_record_key(first)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        first_text = first.path.read_bytes()
        first_item = list_records.load(route.destination.keeper, f"L{route.destination.number}")

        _ = self.path.rename(self.path.with_suffix(".saved"))
        self.call("move", {"code": "move('archive')"}, NOW - MINUTE, tool="REPL", reason="The archive needs approval.")
        self.scan()
        self.assertEqual(self.pending(), f"{self.identity('move')} REPL: move('archive')\n")
        self.assertEqual(len(self.alerts), 2)
        words = ["file", self.identity("move"), "--action", "The unit tried to move the archive.",
                 "--question", "Move the archive?", "--why", "The file needs a home.",
                 "--answer", "Move it: Use the archive.", "--answer", "Leave it: Keep the file here."]
        with (staff.supplied_snapshot(self.members), redirect_stdout(io.StringIO()) as output,
              redirect_stderr(io.StringIO()) as error):
            self.assertEqual(refused_actions.main(words), 1)
        self.assertEqual(output.getvalue(), "")
        identity = first.item.get("review_id", "")
        self.assertEqual(error.getvalue(), f"Question {identity} is open for this refusal. Withdraw it, then file again.\n")
        self.assertEqual(first.path.read_bytes(), first_text)
        self.assertEqual(list_records.load(route.destination.keeper, first_item.id), first_item)
        self.assertEqual(self.questions(), [first])

        withdrawal = update_registration.ListQuestionWithdrawal(
            route.destination, PRODUCER.id, "List", "Replace the refusal draft.",
            datetime.fromtimestamp(NOW, timezone.utc), update_registration.WithdrawalListState.CHECK_LOG)
        with update_registration.wrap_question_locks(first.owner):
            withdrawn = update_registration.save_list_question_withdrawal(first, withdrawal)
        with patch.object(the_list, "_notify_question_asker"):
            self.scan()
        self.assertIs(list_records.load(route.destination.keeper, first_item.id).state, list_records.ItemState.CLOSED)
        withdrawn_text = first.path.read_bytes()
        with redirect_stdout(io.StringIO()):
            self.run_command(*words)
        updated, = [record for record in self.questions() if record.status == "open"]
        self.assertNotEqual(updated.path, first.path)
        self.assertNotEqual(updated.item.get("review_id"), identity)
        self.assertEqual(first.path.read_bytes(), withdrawn_text)
        self.assertCountEqual(self.questions(), [withdrawn, updated])
        self.assertEqual(updated.item["text"], "Move the archive?")
        body = updated.item.get("question", "")
        self.assertIn("Tool: REPL\n\n```\nmove('archive')\n```", body)
        self.assertIn("The archive needs approval.", body)
        self.assertIn("The file needs a home.", body)
        self.assertIn("- **Leave it**: Keep the file here.", body)
        self.assertNotIn("mv old new", body)
        self.assertNotIn("The archive gets the file.", body)
        self.assertIsNotNone(the_list.refusal_studio_item(updated))
        with (staff.supplied_snapshot(self.members), redirect_stderr(io.StringIO()) as error):
            self.assertEqual(refused_actions.main(words), 1)
        self.assertIn(f"Question {updated.item.get('review_id')} is open for this refusal.", error.getvalue())

    def test_refusal_without_a_known_input_field_shows_compact_json(self) -> None:
        self.call("filter", {"start": 2, "options": {"strict": True}}, NOW - MINUTE, tool="Filter")
        self.assertEqual(self.pending(), self.identity("filter") + ' Filter: {"start":2,"options":{"strict":true}}\n')

    @legacy_question_store()
    def test_file_repairs_a_question_saved_before_studio_filing(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        with (staff.supplied_snapshot(self.members), patch.object(time, "time", return_value=NOW),
              patch.object(update_registration, "file_open_refusal_in_studio", side_effect=OSError("Stopped.")),
              redirect_stderr(io.StringIO())):
            self.assertEqual(refused_actions.main(self.file_words("move")), 1)
        saved, = self.questions()
        self.assertNotIn("studio_filing_error", saved.item)
        self.assertIsNone(the_list.refusal_studio_item(saved))

        self.file("move")

        self.assertEqual(self.questions(), [saved])
        self.assertIsNotNone(the_list.refusal_studio_item(saved))

    def test_run_answer_label_requires_the_command_in_backticks(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        words = self.file_words("move")
        words[-1] = "Nate runs make check: The result appears in Studio."
        with (staff.supplied_snapshot(self.members), patch.object(time, "time", return_value=NOW),
              redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO())):
            self.assertEqual(refused_actions.main(words), 1)
        self.assertIn("Put the exact command in backticks", errors.getvalue())
        self.assertEqual(self.questions(), [])

        words[-1] = "Nate runs `make check`: The result appears in Studio."
        with redirect_stdout(io.StringIO()):
            self.run_command(*words)
        saved, = self.questions()
        self.assertIn("Nate runs `make check`", saved.item.get("question", ""))

    def test_run_answer_requires_backticks_and_renders_the_command(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        words = self.file_words("move")
        words[-3] = "Keep it: The runtime can keep the file."
        message = "Put the exact command in backticks in an answer that asks Nate to run it."
        for effect in ("Nate can RUN mv old new.", "Nate runs mv old new.", "Rerun mv old new.",
                       "Nate can run it with ` `.", "Run the check from the `build` folder.", "Run from ` build `.",
                       "Can you please run make check.", "Would you kindly rerun make check.",
                       "Can you safely run make check.",
                       "Run make check in `build folder`.", "Run make check from `./build`."):
            with self.subTest(effect=effect), redirect_stderr(io.StringIO()) as errors:
                words[-1] = f"Move it: {effect}"
                self.assertEqual(refused_actions.main(words), 1)
                self.assertEqual(errors.getvalue(), f"refused-actions: {message}\n")
                self.assertEqual(self.questions(), [])
        for tool_id, command in (("with-arguments", "mv old archive"), ("with-slash", "./check")):
            with self.subTest(command=command), redirect_stdout(io.StringIO()):
                self.call(tool_id, "mv old new", NOW - MINUTE)
                words[1] = self.identity(tool_id)
                words[-1] = f"Move it: Rerun `{command}`."
                self.run_command(*words)
                question, = [record for record in self.questions()
                             if record.item.get("permission_refusals") == [self.identity(tool_id)]]
                card = update_registration.refusal_card(question.item)
                assert card is not None
                markup = for_you_page.refusal_content(question.item["text"], card)
                self.assertIn(f"Rerun <code>{command}</code>.", markup)

    def test_answer_can_have_the_unit_run_its_command(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        words = self.file_words("move")
        words[-1] = "Let the unit run it: The unit checks the file and runs the command."
        with redirect_stdout(io.StringIO()):
            self.run_command(*words)
        saved, = self.questions()
        card = update_registration.refusal_card(saved.item)
        assert card is not None
        self.assertEqual(card.answers[-1], update_registration.RefusalAnswer(
            "Let the unit run it", "The unit checks the file and runs the command."))

    def test_answer_separator_follows_the_command_span(self) -> None:
        self.call("show", "git show HEAD:README.md", NOW - MINUTE)
        words = self.file_words("show")
        words[-1] = "Run `git show HEAD:README.md`: The file appears."
        with redirect_stdout(io.StringIO()):
            self.run_command(*words)
        saved, = self.questions()
        card = update_registration.refusal_card(saved.item)
        assert card is not None
        self.assertEqual(card.answers[-1], update_registration.RefusalAnswer(
            "Run `git show HEAD:README.md`", "The file appears."))

    def test_file_reports_an_unreadable_archived_refusal_to_the_showrunner(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        self.scan()
        self.assertEqual(len(self.alerts), 2)
        self.alerts.clear()
        folder = record_store.default_question_folder(OWNER.id)
        archive = folder / "archive"
        archive.mkdir(parents=True)
        legacy = archive / f"question-{UNIT.id}-refusal-{'a' * 64}.md"
        _ = legacy.write_bytes(b"\xff")
        with (staff.supplied_snapshot(self.members), patch.object(time, "time", return_value=NOW),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(refused_actions.main(self.file_words("move")), 1)
        self.assertIn("An older question could not be read", errors.getvalue())
        self.assertEqual(list(folder.rglob("question-*.md")), [legacy])
        self.assertEqual(len(self.alerts), 1)
        command, = self.alerts
        self.assertEqual(command[command.index("--to") + 1], f"staff:{OWNER.id}")
        self.assertIn("--once-per-key", command)
        message = command[command.index("--text") + 1]
        self.assertIn("An older question could not be read", message)
        self.assertIn(str(legacy), message)

    @legacy_question_store()
    def test_file_reports_a_list_read_failure(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        with (staff.supplied_snapshot(self.members), patch.object(time, "time", return_value=NOW),
              patch.object(list_records, "scan_list_records", side_effect=list_records.IncompleteListScan("Cannot read the List.")),
              redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()) as output):
            self.assertEqual(refused_actions.main(self.file_words("move")), 1)
        self.assertIn("Cannot read the List.", errors.getvalue())
        self.assertEqual(output.getvalue(), "")
        self.assertIn(self.identity("move"), self.pending())
        saved, = self.questions()
        expected = saved.item.copy()
        self.assertEqual(expected.pop("studio_filing_error"), "The List file could not be read.")

        self.scan()

        self.assertEqual(self.questions(), [replace(saved, item=expected)])
        route = the_list.exchange_reservation(review_items.question_record_key(saved))
        assert isinstance(route, the_list.ExchangeDestination)
        filed, = the_list.records(route.destination.keeper, include_closed=True)
        self.assertEqual(filed.number, route.destination.number)

    @legacy_question_store()
    def test_file_reports_a_pending_exchange_read_failure(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        read_text = Path.read_text
        exchange_folder = record_store.state_root() / ".list-exchanges"

        def deny_pending_read(path: Path, encoding: str | None = None, errors: str | None = None,
                              newline: str | None = None) -> str:
            if path.parent == exchange_folder and path.suffix == ".pending":
                raise PermissionError("Cannot read the pending exchange.")
            return read_text(path, encoding=encoding, errors=errors, newline=newline)

        with (staff.supplied_snapshot(self.members), patch.object(time, "time", return_value=NOW),
              patch.object(Path, "read_text", deny_pending_read),
              redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()) as output):
            self.assertEqual(refused_actions.main(self.file_words("move")), 1)

        self.assertIn("Cannot read the pending exchange.", errors.getvalue())
        self.assertEqual(output.getvalue(), "")
        saved, = self.questions()
        self.assertEqual(saved.item.get("studio_filing_error"), "The List file could not be read.")
        self.assertIsNone(the_list.refusal_studio_item(saved))
        self.assertFalse(the_list.exchange_filing_started(review_items.question_record_key(saved)))

        self.scan()

        repaired, = self.questions()
        self.assertEqual(repaired.path, saved.path)
        self.assertNotIn("studio_filing_error", repaired.item)
        self.assertIsNotNone(the_list.refusal_studio_item(repaired))

    @legacy_question_store()
    def test_file_and_scan_repair_a_missing_receipt_on_the_same_studio_item(self) -> None:
        def refuse_receipt(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if path.suffix == ".saved":
                raise OSError("Cannot save the exchange receipt.")
            write_text_atomic(path, text, new_file_mode=new_file_mode)

        for repair in ("file", "scan"):
            with self.subTest(repair=repair):
                self.call(repair, "mv draft archive", NOW - 30)
                with (patch.object(the_list, "write_text_atomic", side_effect=refuse_receipt),
                      staff.supplied_snapshot(self.members), patch.object(time, "time", return_value=NOW),
                      redirect_stderr(io.StringIO()) as errors):
                    self.assertEqual(refused_actions.main(self.file_words(repair)), 1)
                self.assertIn("Cannot save the exchange receipt.", errors.getvalue())
                questions = self.questions()
                saved, = [record for record in questions
                          if record.item.get("permission_refusals") == [self.identity(repair)]]
                key = review_items.question_record_key(saved)
                route = the_list.exchange_reservation(key)
                assert isinstance(route, the_list.ExchangeDestination)
                destination = route.destination
                item = list_records.load(destination.keeper, f"L{destination.number}")
                self.assertTrue(the_list.has_open_question_to_nate(item))
                self.assertEqual(the_list.confirmed_exchanges(key, destination, item.filed_exchanges), frozenset())
                rows = the_list.records(destination.keeper, include_closed=True)

                if repair == "file":
                    self.file(repair)
                else:
                    self.scan()

                self.assertEqual(the_list.confirmed_exchanges(key, destination, item.filed_exchanges),
                                 frozenset(item.filed_exchanges))
                expected = saved.item.copy()
                self.assertEqual(expected.pop("studio_filing_error"), "The List item could not be saved.")
                self.assertEqual(self.questions(),
                                 [replace(record, item=expected) if record.path == saved.path else record
                                  for record in questions])
                self.assertEqual(the_list.records(destination.keeper, include_closed=True), rows)

    @legacy_question_store()
    def test_scan_repairs_a_missing_receipt_on_the_same_studio_item(self) -> None:
        def refuse_receipt(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if path.suffix == ".saved":
                raise OSError("Cannot save the exchange receipt.")
            write_text_atomic(path, text, new_file_mode=new_file_mode)

        self.call("move", "mv draft archive", NOW - 30)
        with (patch.object(the_list, "write_text_atomic", side_effect=refuse_receipt),
              staff.supplied_snapshot(self.members), patch.object(time, "time", return_value=NOW),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(refused_actions.main(self.file_words("move")), 1)
        self.assertIn("Cannot save the exchange receipt.", errors.getvalue())
        saved, = self.questions()
        expected = saved.item.copy()
        self.assertEqual(expected.pop("studio_filing_error"), "The List item could not be saved.")
        key = review_items.question_record_key(saved)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        destination = route.destination
        item = list_records.load(destination.keeper, f"L{destination.number}")
        self.assertTrue(the_list.has_open_question_to_nate(item))
        self.assertEqual(the_list.confirmed_exchanges(key, destination, item.filed_exchanges), frozenset())
        rows = the_list.records(destination.keeper, include_closed=True)

        self.scan()

        self.assertEqual(the_list.confirmed_exchanges(key, destination, item.filed_exchanges),
                         frozenset(item.filed_exchanges))
        self.assertEqual(self.questions(), [replace(saved, item=expected)])
        self.assertEqual(the_list.records(destination.keeper, include_closed=True), rows)

    @legacy_question_store()
    def test_file_reports_an_unreadable_number_and_keeps_the_old_refusal(self) -> None:
        self.call("old", "mv old archive", NOW - MINUTE)
        self.file("old")
        old, = self.questions()
        missing = old.path.with_name("missing.md")
        old.path.unlink()
        old.path.symlink_to(missing)
        self.call("new", "mv new archive", NOW - 30)

        with (redirect_stderr(io.StringIO()) as errors, staff.supplied_snapshot(self.members),
              patch.object(time, "time", return_value=NOW)):
            self.assertEqual(refused_actions.main(self.file_words("new")), 1)

        self.assertIn(f"cannot read a refusal question at {old.path}", errors.getvalue())
        self.assertIn("cannot assign a question number", errors.getvalue())
        self.assertEqual(old.path.readlink(), missing)
        self.assertEqual(list(old.path.parent.glob("question-*-refusal-*.md")), [old.path])

    @legacy_question_store()
    def test_retry_refuses_an_unreadable_question_for_the_requested_refusal(self) -> None:
        self.call("move", "mv old archive", NOW - MINUTE)
        self.file("move")
        question, = self.questions()
        archive = question.path.parent / "archive"
        archive.mkdir()
        missing = archive / "missing.md"
        archived = archive / question.path.name
        question.path.unlink()
        archived.symlink_to(missing)
        with (staff.supplied_snapshot(self.members), patch.object(time, "time", return_value=NOW),
              patch.object(answer_sources, "file_saved_question") as file,
              redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()) as output):
            self.assertEqual(refused_actions.main(self.file_words("move")), 1)
        self.assertIn(f"cannot read a refusal question at {archived}", errors.getvalue())
        self.assertIn("The saved question for this refusal could not be read.", errors.getvalue())
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(list(question.path.parent.glob("*.md")), [])
        self.assertEqual(list(archive.iterdir()), [archived])
        self.assertEqual(archived.readlink(), missing)
        file.assert_not_called()
        command, = self.alerts
        self.assertEqual(command[command.index("--to") + 1], f"staff:{OWNER.id}")
        self.assertIn(str(archived), command[command.index("--text") + 1])

    @legacy_question_store()
    def test_file_waits_for_an_unreadable_refusal_with_a_legacy_name(self) -> None:
        self.call("old", "mv old archive", NOW - MINUTE)
        self.file("old")
        question, = self.questions()
        old = question.path.with_name(f"question-{UNIT.id}-refusal-aabbccddeeff4455aa11223344556677.md")
        missing = old.with_name("missing.md")
        contents = question.path.read_bytes()
        question.path.unlink()
        old.symlink_to(missing)
        self.call("new", "mv new archive", NOW - 30)

        with (staff.supplied_snapshot(self.members), patch.object(time, "time", return_value=NOW),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(refused_actions.main(self.file_words("new")), 1)

        self.assertIn(f"cannot read a refusal question at {old}", errors.getvalue())
        self.assertIn("An older question could not be read", errors.getvalue())
        self.assertEqual(old.readlink(), missing)
        self.assertEqual(list(old.parent.glob("*.md")), [old])

        old.unlink()
        _ = old.write_bytes(contents)
        self.file("new")
        path, = [path for path in old.parent.glob("*.md") if path != old]
        new = update_registration.read_question_record(path, question.owner)
        self.assertEqual(new.item.get("permission_refusals"), [self.identity("new")])
        self.assertIsNotNone(the_list.refusal_studio_item(new))

    @legacy_question_store()
    def test_review_can_open_a_refusal_when_its_folder_registry_is_damaged(self) -> None:
        self.call("move", "mv old archive", NOW - MINUTE)
        self.file("move")
        saved, = self.questions()
        registry = record_store.state_root() / "review-folders" / saved.owner / "question.json"
        registry.parent.mkdir(parents=True, exist_ok=True)
        key = review_items.question_record_key(saved)
        for contents in ("{", "[null]"):
            with self.subTest(contents=contents):
                _ = registry.write_text(contents, encoding="utf-8")

                item = review_items.read_reply_target(self.root, key, self.members)

                self.assertEqual(item.key, key)
                self.assertIsInstance(item.source, review_items.QuestionSource)
                assert isinstance(item.source, review_items.QuestionSource)
                self.assertEqual(item.source.record, saved)

    def test_number_failure_does_not_file_a_refusal_note(self) -> None:
        self.call("move", "mv old archive", NOW - MINUTE)
        with (patch.object(record_store.LockedRecordNumbers, "next_id", side_effect=OSError("The number is unavailable.")),
              staff.supplied_snapshot(self.members), patch.object(time, "time", return_value=NOW),
              redirect_stderr(io.StringIO()) as errors):
            result = refused_actions.main(self.file_words("move"))
        self.assertEqual(result, 1)
        self.assertIn("The number is unavailable.", errors.getvalue())
        self.assertEqual(self.questions(), [])
        self.file("move")
        question, = self.questions()
        self.assertTrue(update_registration.list_question_path(question.path))
        self.assertFalse(list(record_store.default_question_folder(question.owner).glob("*.md")))
        self.scan()
        self.assertEqual(self.questions(), [question])
        self.run_command("resumed", self.identity("move"))
        self.assertEqual(update_registration.read_question_record(question.path).status, "closed")
        before = question.path.read_bytes()
        with redirect_stdout(io.StringIO()) as output:
            self.run_command("resumed", self.identity("move"))
        self.assertEqual(output.getvalue(), "unchanged\n")
        self.assertEqual(question.path.read_bytes(), before)

    @legacy_question_store()
    def test_studio_withdrawal_records_history_for_an_unnumbered_question(self) -> None:
        self.call("move", "mv old archive", NOW - MINUTE)
        self.file("move")
        question, = self.questions()
        text = question.path.read_text()
        fields = cast(dict[str, object], json.loads(next(line.removeprefix("registration: ") for line in text.splitlines()
                                 if line.startswith("registration: "))))
        del fields["review_id"]
        _ = question.path.write_text("\n".join("registration: " + json.dumps(fields) if line.startswith("registration: ")
                                              else line for line in text.splitlines()) + "\n")
        question, = self.questions()
        self.assertNotIn("review_id", question.item)
        now = datetime.fromtimestamp(NOW, timezone.utc)
        withdrawal = update_registration.ListQuestionWithdrawal(
            list_destination.ListDestination(PRODUCER.id, 1), PRODUCER.id, "List", "The request is obsolete.",
            now, update_registration.WithdrawalListState.CHECK_LOG)
        # Only the withdrawal of this old note lacks a number. New filings must fail.
        with (update_registration.wrap_question_locks(question.owner),
              patch.object(record_store.LockedRecordNumbers, "next_id", side_effect=OSError("No number.")),
              redirect_stderr(io.StringIO())):
            saved = update_registration.save_list_question_withdrawal(question, withdrawal)
        self.assertEqual(saved.status, "closed")
        self.assertNotIn("review_id", saved.item)
        self.assertEqual(self.questions(), [saved])
        history = update_registration.outstanding_path_for_owner(question.owner).with_suffix(".history.jsonl")
        entry = cast(dict[str, object], json.loads(history.read_text(encoding="utf-8")))
        self.assertEqual(entry, {"time": now.isoformat(), "withdrawn": now.isoformat(),
                                 "text": question.item["text"], "question": question.item.get("question")})

    @legacy_question_store()
    def test_scan_files_an_old_open_question_once(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        with patch.object(answer_sources, "file_saved_question"):
            self.file("move")
        saved, = self.questions()
        key = review_items.question_record_key(saved)
        self.assertIs(the_list.exchange_reservation(key), the_list.NextNumber.AVAILABLE)

        with patch.object(answer_sources, "file_saved_question", wraps=answer_sources.file_saved_question) as file:
            self.scan()
            self.scan()
        file.assert_called_once_with(saved, self.members, required=True)
        self.assertEqual(self.questions(), [saved])
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        filed, = the_list.records(route.destination.keeper, include_closed=True)
        self.assertEqual(filed.number, route.destination.number)
        self.assertTrue(the_list.has_open_question_to_nate(filed))

    @legacy_question_store()
    def test_scan_closes_a_stale_studio_question_after_the_source_closes(self) -> None:
        self.call("move", "mv old archive", NOW - MINUTE)
        self.file("move")
        opened, = self.questions()
        key = review_items.question_record_key(opened)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        keeper, identity = route.destination.keeper, f"L{route.destination.number}"
        with (patch.object(answer_sources, "file_saved_question",
                           side_effect=OSError("Cannot close the Studio question.")),
              staff.supplied_snapshot(self.members), patch.object(time, "time", return_value=NOW),
              redirect_stderr(io.StringIO())):
            self.assertEqual(refused_actions.main(["resumed", self.identity("move")]), 1)
        closed, = self.questions()
        self.assertEqual(closed.status, "closed")
        self.assertTrue(the_list.has_open_question_to_nate(list_records.load(keeper, identity)))

        with patch.object(answer_sources, "file_saved_question", wraps=answer_sources.file_saved_question) as file:
            self.scan()
            self.scan()

        file.assert_called_once_with(closed, self.members, required=True)
        repaired = list_records.load(keeper, identity)
        self.assertFalse(the_list.has_open_question_to_nate(repaired))
        self.assertIs(repaired.state, list_records.ItemState.CLOSED)
        self.assertEqual(self.questions(), [closed])

    @legacy_question_store()
    def test_scan_files_open_refusals_before_rotating_through_a_bounded_closed_batch(self) -> None:
        _ = (self.root / "config/the_list.conf").write_text(
            "# whole: 1..\nrefusal_repair.closed_records=4\n" + "# range: 0.001..\nrefusal_repair.closed_seconds=1.0\n",
            encoding="utf-8")
        with patch.object(answer_sources, "file_saved_question"):
            for tool in ("open", *(f"closed-{index}" for index in range(6))):
                self.call(tool, "mv old new", NOW - MINUTE)
                self.file(tool)
        records = self.questions()
        opened, = (record for record in records if record.item.get("permission_refusals") == [self.identity("open")])
        closed = [record for record in records if record.path != opened.path]
        for record in closed:
            with (update_registration.wrap_question_locks(record.owner),
                  update_registration.save_studio_refusal_end(record, the_list.now(), list_records.PAGE_SOURCE)):
                pass

        paths = sorted(record.path for record in closed)
        visited: list[Path] = []
        file = update_registration.file_open_refusal_in_studio
        clock = 0.0
        slow_closed = True

        def monotonic() -> float:
            return clock

        def record_filing(record: update_registration.QuestionRecord, members: staff.StaffSnapshot) -> None:
            nonlocal clock
            visited.append(record.path)
            if record.status == "closed" and slow_closed:
                clock += 11
            file(record, members)

        with (patch.object(time, "monotonic", monotonic),
              patch.object(update_registration, "file_open_refusal_in_studio", record_filing)):
            self.scan()
            self.assertEqual(visited, [opened.path, paths[0]])
            self.assertIsInstance(the_list.exchange_reservation(review_items.question_record_key(opened)),
                                  the_list.ExchangeDestination)
            slow_closed = False
            for expected in (paths[1:5], [paths[5], *paths[:3]]):
                visited.clear()
                self.scan()
                self.assertEqual(visited, [opened.path, *expected])

    @legacy_question_store()
    def test_scan_reads_open_records_before_the_configured_closed_batch(self) -> None:
        config = self.root / "config/the_list.conf"
        _ = config.write_text("# whole: 1..\nrefusal_repair.closed_records=2\n"
                              + "# range: 0.001..\nrefusal_repair.closed_seconds=0.25\n", encoding="utf-8")
        with patch.object(answer_sources, "file_saved_question"):
            for tool in ("closed-a", "closed-b", "closed-c", "open-a", "open-b"):
                self.call(tool, "mv old new", NOW - MINUTE)
                self.file(tool)
        records = self.questions()
        closed = sorted(record.path for record in records
                        if any("/closed-" in key for key in record.item.get("permission_refusals", [])))
        opened = sorted(record.path for record in records if record.path not in closed)
        self.assertEqual((len(closed), len(opened)), (3, 2))
        for record in records:
            if record.path in closed:
                with (update_registration.wrap_question_locks(record.owner),
                      update_registration.save_studio_refusal_end(record, the_list.now(), list_records.PAGE_SOURCE)):
                    pass
        read = update_registration.read_question_record
        seen: list[Path] = []
        open_times: list[float] = []
        clock = 0.0
        read_seconds = 0.3

        def read_record(path: Path, owner: str = "") -> update_registration.QuestionRecord:
            nonlocal clock
            seen.append(path)
            if path in closed:
                clock += read_seconds
            else:
                open_times.append(clock)
            return read(path, owner)

        with (patch.object(time, "monotonic", side_effect=lambda: clock),
              patch.object(issues, "frontmatter", wraps=issues.frontmatter) as probe_header,
              patch.object(update_registration, "read_question_record", side_effect=read_record),
              patch.object(update_registration, "file_open_refusal_in_studio")):
            self.scan()
        self.assertEqual(seen, [*opened, closed[0]])
        self.assertEqual(open_times, [0.0, 0.0])
        probed = [read.args[0] for read in probe_header.call_args_list]
        for path in closed:
            self.assertNotIn(path, probed)
        seen.clear()
        read_seconds = 0.01
        with (patch.object(time, "monotonic", side_effect=lambda: clock),
              patch.object(update_registration, "read_question_record", side_effect=read_record),
              patch.object(update_registration, "file_open_refusal_in_studio")):
            self.scan()
        self.assertEqual(seen, [*opened, *closed[1:]])

    @legacy_question_store()
    def test_scan_stops_a_slow_question_listing_at_the_closed_deadline(self) -> None:
        _ = (self.root / "config/the_list.conf").write_text(
            "# range: 0.001..\nrefusal_repair.closed_seconds=0.25\n", encoding="utf-8")
        with patch.object(answer_sources, "file_saved_question"):
            self.call("open", "mv old new", NOW - MINUTE)
            self.file("open")
        opened, = self.questions()
        questions = opened.path.parent
        for index in range(6):
            _ = (questions / f"unrelated-{index}.md").touch()
        clock = 0.0
        listed: list[str] = []
        scandir = os.scandir

        def slow_entries(entries: Iterator[os.DirEntry[str]]) -> Iterator[os.DirEntry[str]]:
            nonlocal clock
            for entry in entries:
                listed.append(entry.name)
                clock += 0.1
                yield entry

        @contextmanager
        def scan_directory(path: Path) -> Generator[Iterator[os.DirEntry[str]]]:
            with scandir(path) as entries:
                yield slow_entries(entries) if path == questions else entries

        with (patch.object(os, "scandir", side_effect=scan_directory),
              patch.object(time, "monotonic", side_effect=lambda: clock),
              patch.object(update_registration, "file_open_refusal_in_studio") as file):
            self.scan()
        file.assert_called_once_with(opened, self.members)
        self.assertEqual(len(listed), 3)
        self.assertAlmostEqual(clock, 0.3)

    @legacy_question_store()
    def test_scan_discovers_a_legacy_open_question_across_bounded_batches(self) -> None:
        _ = (self.root / "config/the_list.conf").write_text(
            "# whole: 1..\nrefusal_repair.closed_records=1\n", encoding="utf-8")
        with patch.object(answer_sources, "file_saved_question"):
            for tool in ("old-first", "old-second"):
                self.call(tool, "mv old new", NOW - MINUTE)
                self.file(tool)
        first, second = sorted(self.questions(), key=lambda record: record.path)
        for record in (first, second):
            marker = self.folder / "open-questions" / record.owner / record.path.name
            marker.unlink()
        with (update_registration.wrap_question_locks(first.owner),
              update_registration.save_studio_refusal_end(first, the_list.now(), list_records.PAGE_SOURCE)):
            pass

        with patch.object(update_registration, "file_open_refusal_in_studio") as file:
            self.scan()
            closed = update_registration.read_question_record(first.path, first.owner)
            file.assert_called_once_with(closed, self.members)
            file.reset_mock()
            self.scan()
            file.assert_called_once_with(second, self.members)
            file.reset_mock()
            self.scan()
            self.assertEqual(file.call_args_list, [call(second, self.members), call(closed, self.members)])

    @legacy_question_store()
    def test_scan_sends_new_notices_before_a_slow_studio_filing_fails(self) -> None:
        self.call("old", "mv old new", NOW - MINUTE)
        self.scan()
        self.alerts.clear()
        with patch.object(answer_sources, "file_saved_question"):
            self.file("old")
        clock = 0.0

        def monotonic() -> float:
            return clock

        def slow_filing(*_args: object, **_kwargs: object) -> None:
            nonlocal clock
            clock += 11
            raise OSError("The old Studio filing failed.")

        with (patch.object(time, "monotonic", monotonic),
              patch.object(answer_sources, "file_saved_question", side_effect=slow_filing) as file,
              redirect_stderr(io.StringIO()) as errors):
            for pair, tool in enumerate(("first", "second"), start=1):
                moment = NOW + pair * MINUTE
                self.call(tool, "mv draft archive", moment - 1)
                self.scan(moment)
                self.assertEqual([words[words.index("--key") + 1] for words in self.alerts[-2:]],
                                 [f"{self.identity(tool)}@{recipient}" for recipient in (UNIT.id, OWNER.id)])
        self.assertEqual(len(self.alerts), 4)
        self.assertEqual(file.call_count, 2)
        self.assertEqual(errors.getvalue().count("The old Studio filing failed."), 2)

    @legacy_question_store()
    def test_scan_gives_studio_repair_its_own_time_after_slow_notices(self) -> None:
        with patch.object(answer_sources, "file_saved_question"):
            for tool in ("old-one", "old-two"):
                self.call(tool, "mv old archive", NOW - MINUTE)
                self.file(tool)
            self.scan()
        keys = [review_items.question_record_key(record) for record in self.questions()]
        self.assertEqual(len(keys), 2)
        self.alerts.clear()
        clock = 0.0
        send = refused_actions._send_notices  # pyright: ignore[reportPrivateUsage]
        file = answer_sources.file_saved_question

        def monotonic() -> float:
            return clock

        def slow_notices(job: refused_actions.RefusalScan, notices: list[refused_actions.RefusalNotice]) -> None:
            nonlocal clock
            send(job, notices)
            clock += 11

        def slow_repair(record: update_registration.QuestionRecord, members: staff.StaffSnapshot,
                        *, required: bool = False) -> None:
            nonlocal clock
            file(record, members, required=required)
            clock += 11

        with (patch.object(time, "monotonic", monotonic),
              patch.object(refused_actions, "_send_notices", side_effect=slow_notices),
              patch.object(answer_sources, "file_saved_question", side_effect=slow_repair)):
            for count in (1, 2):
                moment = NOW + count * MINUTE
                tool = f"new-{count}"
                self.call(tool, "mv draft archive", moment - 1)
                self.scan(moment)
                self.assertEqual([words[words.index("--key") + 1] for words in self.alerts[-2:]],
                                 [f"{self.identity(tool)}@{recipient}" for recipient in (UNIT.id, OWNER.id)])
                self.assertEqual(sum(isinstance(the_list.exchange_reservation(key), the_list.ExchangeDestination)
                                     for key in keys), count)

    @legacy_question_store()
    def test_resume_retries_studio_filing_after_the_source_closes(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        self.file("move")
        question, = self.questions()
        route = the_list.exchange_reservation(review_items.question_record_key(question))
        assert isinstance(route, the_list.ExchangeDestination)
        keeper, number = route.destination.keeper, route.destination.number
        words = ("resumed", self.identity("move"))
        with (staff.supplied_snapshot(self.members), patch.object(time, "time", return_value=NOW),
              patch.object(list_records, "scan_list_records", side_effect=OSError("Cannot read the List.")),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(refused_actions.main(list(words)), 1)
        self.assertIn("Cannot read the List.", errors.getvalue())
        self.assertEqual(self.questions()[0].status, "closed")
        self.assertTrue(the_list.has_open_question_to_nate(list_records.load(keeper, f"L{number}")))

        self.run_command(*words, now=NOW + MINUTE)

        self.assertEqual(list_records.load(keeper, f"L{number}").state, list_records.ItemState.CLOSED)
        self.assertEqual([event.words for event in review_events.decode(
            self.questions()[0].item.get("review_log", ""))], ["work resumed"])
        self.assertEqual(self.pending(), "")

    @legacy_question_store()
    def test_a_failed_studio_update_of_a_resumed_card_raises(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        self.file("move")
        with (staff.supplied_snapshot(self.members), patch.object(time, "time", return_value=NOW),
              patch.object(list_records, "scan_list_records", side_effect=OSError("Cannot read the List.")),
              redirect_stderr(io.StringIO())):
            self.assertEqual(refused_actions.main(["resumed", self.identity("move")]), 1)
        resumed, = self.questions()
        self.assertEqual(resumed.status, "closed")
        with (patch.object(list_records, "scan_list_records", side_effect=OSError("Cannot read the List.")),
              self.assertRaisesRegex(OSError, "Cannot read the List.")):
            update_registration.file_open_refusal_in_studio(resumed, self.members)

    @legacy_question_store()
    def test_resume_all_closes_new_work_if_an_old_studio_update_fails(self) -> None:
        self.call("old", "mv old new", NOW - MINUTE)
        self.file("old")
        old, = self.questions()
        self.call("new", "mv draft archive", NOW - 30)
        self.file("new")
        new, = [record for record in self.questions() if record.path != old.path]
        with (patch.object(answer_sources, "file_saved_question", side_effect=OSError("Cannot update the old item.")),
              redirect_stderr(io.StringIO())):
            with staff.supplied_snapshot(self.members), patch.object(time, "time", return_value=NOW):
                self.assertEqual(refused_actions.main(["resumed", self.identity("old")]), 1)
        self.assertEqual(update_registration.read_question_record(old.path, old.owner).status, "closed")
        file = answer_sources.file_saved_question

        def fail_old(record: update_registration.QuestionRecord, members: staff.StaffSnapshot, *, required: bool = False) -> None:
            if record.path == old.path:
                raise OSError("Cannot update the old item.")
            file(record, members, required=required)

        with (patch.object(answer_sources, "file_saved_question", side_effect=fail_old),
              redirect_stderr(io.StringIO()) as errors):
            self.run_command("resumed", "--all")
        self.assertIn("Cannot update the old item.", errors.getvalue())
        self.assertEqual(update_registration.read_question_record(new.path, new.owner).status, "closed")
        self.assertEqual(self.pending(), "")
        route = the_list.exchange_reservation(review_items.question_record_key(new))
        assert isinstance(route, the_list.ExchangeDestination)
        self.assertIs(list_records.load(route.destination.keeper, f"L{route.destination.number}").state,
                      list_records.ItemState.CLOSED)

    def test_resume_closes_the_requested_refusal_if_an_old_source_is_unreadable(self) -> None:
        self.call("old", "mv old new", NOW - MINUTE)
        self.file("old")
        self.run_command("resumed", self.identity("old"))
        old, = self.questions()
        self.call("new", "mv draft archive", NOW - 30)
        self.file("new")
        new, = [record for record in self.questions() if record.path != old.path]
        read = update_registration.read_question_record

        def read_question(path: Path, owner: str = "") -> update_registration.QuestionRecord:
            if path == old.path:
                raise PermissionError("Cannot read the old refusal.")
            return read(path, owner)

        with (patch.object(update_registration, "read_question_record", side_effect=read_question),
              redirect_stderr(io.StringIO()) as errors):
            self.run_command("resumed", self.identity("new"))

        self.assertIn("Cannot read the old refusal.", errors.getvalue())
        self.assertEqual(read(old.path, old.owner), old)
        self.assertEqual(read(new.path, new.owner).status, "closed")
        self.assertEqual(self.pending(), "")
        route = the_list.exchange_reservation(review_items.question_record_key(new))
        assert isinstance(route, the_list.ExchangeDestination)
        self.assertIs(list_records.load(route.destination.keeper, f"L{route.destination.number}").state,
                      list_records.ItemState.CLOSED)

    @legacy_question_store()
    def test_resume_closes_the_source_and_studio_item_with_a_broken_old_link(self) -> None:
        self.call("old", "mv old new", NOW - MINUTE)
        self.file("old")
        self.run_command("resumed", self.identity("old"))
        old, = self.questions()
        self.call("new", "mv draft archive", NOW - 30)
        self.file("new")
        new, = [record for record in self.questions() if record.path != old.path]
        old.path.unlink()
        old.path.symlink_to(old.path.with_name("missing.md"))

        with redirect_stderr(io.StringIO()) as errors:
            self.run_command("resumed", self.identity("new"))

        self.assertIn(f"cannot read a refusal question at {old.path}", errors.getvalue())
        self.assertTrue(old.path.is_symlink())
        self.assertEqual(update_registration.read_question_record(new.path, new.owner).status, "closed")
        self.assertEqual(self.pending(), "")
        route = the_list.exchange_reservation(review_items.question_record_key(new))
        assert isinstance(route, the_list.ExchangeDestination)
        self.assertIs(list_records.load(route.destination.keeper, f"L{route.destination.number}").state,
                      list_records.ItemState.CLOSED)

    def test_resume_keeps_the_pending_refusal_when_its_question_is_unreadable(self) -> None:
        self.call("move", "mv draft archive", NOW - 30)
        self.file("move")
        requested, = self.questions()
        pending = self.pending()
        self.assertIn(self.identity("move"), pending)

        for selection in (self.identity("move"), "--all"):
            with (self.subTest(selection=selection), staff.supplied_snapshot(self.members),
                  patch.object(time, "time", return_value=NOW),
                  patch.object(update_registration, "read_question_record",
                               side_effect=PermissionError("Cannot read the requested refusal.")),
                  redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(refused_actions.main(["resumed", selection]), 1)
                self.assertIn("Cannot read the requested refusal.", errors.getvalue())
            self.assertEqual(self.questions(), [requested])
            self.assertEqual(self.pending(), pending)

        self.run_command("resumed", self.identity("move"))
        self.assertEqual(self.questions()[0].status, "closed")
        self.assertEqual(self.pending(), "")

    def test_file_requires_the_question_action_why_and_two_answers(self) -> None:
        valid = self.file_words("move")
        question_error = "Give --question as one question on one line with a question mark at the end."
        attempts = ((valid[:-2], "Give --why and at least two --answer options."),
                    (valid[:6] + valid[8:], "Give --why and at least two --answer options."),
                    (valid[:2] + valid[4:], "Give --action in simple words."),
                    (valid[:4] + valid[6:], question_error),
                    (valid[:5] + ["Move the file"] + valid[6:], question_error),
                    (valid[:5] + ["Move the file? Keep it?"] + valid[6:], question_error),
                    (valid[:5] + ["Move the file?\nKeep it?"] + valid[6:], question_error),
                    (valid[:-1] + ["Keep it"], 'Use --answer "<answer>: <what it does>" on one line.'))
        for words, error in attempts:
            with self.subTest(words=words), redirect_stderr(io.StringIO()) as output:
                self.assertEqual(refused_actions.main(words), 1)
                self.assertEqual(output.getvalue().splitlines(), [f"refused-actions: {error}"])
        self.assertEqual(self.questions(), [])

    def test_file_rejects_a_title_with_a_path(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        words = self.file_words("move")
        words[5] = "Move /tmp/file?"
        with staff.supplied_snapshot(self.members), redirect_stderr(io.StringIO()) as output:
            self.assertEqual(refused_actions.main(words), 1)
        self.assertIn("omit-file-path", output.getvalue())
        self.assertEqual(self.questions(), [])

    def test_each_file_saves_its_own_card_and_scan_keeps_the_cards(self) -> None:
        self.call("first", "mv old new", NOW - MINUTE)
        self.file("first")
        first, = self.questions()
        self.call("second", "mv next archive", NOW - 30)
        self.scan()
        self.assertEqual(self.questions(), [first])
        self.file("second")
        second, = [question for question in self.questions() if question.path != first.path]
        self.assertEqual(second.item.get("permission_refusals"), [self.identity("second")])
        with redirect_stdout(io.StringIO()) as output:
            self.run_command("resumed", self.identity("first"))
        self.assertEqual(output.getvalue(), "")
        closed = update_registration.read_question_record(first.path, first.owner)
        self.assertEqual(closed.status, "closed")
        self.assertEqual(closed.item.get("closed_by"), UNIT.name)
        self.assertEqual([event.words for event in review_events.decode(closed.item.get("review_log", ""))],
                         ["work resumed"])
        self.assertEqual(update_registration.read_question_record(second.path, second.owner), second)
        self.scan(NOW + MINUTE)
        self.assertCountEqual(self.questions(), [closed, second])

    @legacy_question_store()
    def test_resume_reports_unchanged_for_a_closed_card(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        self.file("move")
        question, = self.questions()
        update_registration.write_question_record(replace(question, status="closed"))
        self.run_command("resumed", "--all")
        self.assertEqual(self.pending(), "")
        saved = question.path.read_bytes()
        with redirect_stdout(io.StringIO()) as output:
            self.run_command("resumed", self.identity("move"))
        self.assertEqual(output.getvalue(), "unchanged\n")
        self.assertEqual(question.path.read_bytes(), saved)

        archive = question.path.parent / "archive"
        archive.mkdir()
        archived = question.path.rename(archive / question.path.name)
        with redirect_stdout(io.StringIO()) as output:
            self.run_command("resumed", self.identity("move"))
        self.assertEqual(output.getvalue(), "unchanged\n")
        self.assertEqual(archived.read_bytes(), saved)

    @legacy_question_store()
    def test_resume_reports_unchanged_for_a_withdrawn_card(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        self.file("move")
        question, = self.questions()
        withdrawal = update_registration.ListQuestionWithdrawal(
            list_destination.ListDestination(PRODUCER.id, 1), PRODUCER.id, "List", "This request is obsolete.",
            datetime.fromtimestamp(NOW, timezone.utc), update_registration.WithdrawalListState.CHECK_LOG)
        with update_registration.wrap_question_locks(question.owner):
            withdrawn = update_registration.save_list_question_withdrawal(question, withdrawal)
        self.run_command("resumed", "--all")
        self.assertEqual(self.pending(), "")
        with redirect_stdout(io.StringIO()) as output:
            self.run_command("resumed", self.identity("move"))
        self.assertEqual(output.getvalue(), "unchanged\n")
        self.assertEqual(self.questions(), [withdrawn])

    def test_resume_refuses_an_unknown_id(self) -> None:
        with (staff.supplied_snapshot(self.members), redirect_stdout(io.StringIO()) as output,
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(refused_actions.main(["resumed", self.identity("unknown")]), 1)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(errors.getvalue(), "refused-actions: Use pending to find a refusal ID for this staff row.\n")

    def test_resume_with_an_empty_id_keeps_the_card_open(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        self.file("move")
        with staff.supplied_snapshot(self.members), redirect_stderr(io.StringIO()) as output:
            self.assertEqual(refused_actions.main(["resumed", ""]), 1)
        self.assertEqual(output.getvalue().splitlines(), ["refused-actions: Give a refusal ID from pending."])
        question, = self.questions()
        self.assertEqual(question.status, "open")

    def test_scan_does_not_repeat_a_notice_after_transfer(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        self.scan()
        other = replace(OWNER, id=staff.StaffId(fixture_runtime_id("other-owner")), name="destination")
        self.members = staff.StaffSnapshot((OWNER, other, replace(UNIT, parent=staff.ReportsTo(other.id))))
        self.scan()
        self.assertEqual(len(self.alerts), 2)
        self.assertEqual(self.questions(), [])

    def test_resume_all_closes_each_card_across_review_owners(self) -> None:
        self.call("first", "mv old new", NOW - MINUTE)
        self.file("first")
        other = replace(OWNER, id=staff.StaffId(fixture_runtime_id("other-owner")), name="destination")
        self.members = staff.StaffSnapshot((OWNER, other, replace(UNIT, parent=staff.ReportsTo(other.id)), PRODUCER))
        self.call("second", "mv next archive", NOW - 30)
        self.file("second")
        self.run_command("resumed", "--all")
        first, = self.questions()
        second, = update_registration.question_records_for_owner(other.id, strict=True)
        self.assertEqual((first.status, second.status), ("closed", "closed"))
        self.assertEqual((first.item.get("closed_by"), second.item.get("closed_by")), (UNIT.name, UNIT.name))
        self.assertEqual(self.pending(), "")

    def test_pending_file_and_resume_keep_a_refusal_id_after_a_session_move(self) -> None:
        project = self.path.parent
        self.path = project / UNIT.current_session / "subagents" / "agent-helper.jsonl"
        self.path.parent.mkdir(parents=True)
        self.call("reset", "git reset --hard", NOW - 2 * MINUTE)
        self.call("move", "mv old new", NOW - MINUTE)
        self.scan()
        self.write_scan_config(command_chars=4000)
        response = "refused_actions file " + self.identity("move") + " --why " + "x" * 2100
        self.call("response", response, NOW, reason="Original reason.")
        self.scan()
        self.assertEqual(len(self.alerts), 4)
        self.run_command("resumed", self.identity("reset"))
        self.alerts.clear()
        _ = staff.record_path().write_text(json.dumps({
            "schema": 2, "rows": [OWNER.to_json(), UNIT.to_json(), PRODUCER.to_json()],
        }))
        latest = staff.StaffId(fixture_runtime_id("new-account-session"))
        _ = staff.update_current_session(UNIT.current_session, latest)
        self.members = staff.snapshot()
        inherited = project / latest / "subagents" / self.path.name
        inherited.parent.mkdir(parents=True)
        self.write_scan_config(command_chars=2000)
        _ = inherited.write_bytes(self.path.read_bytes().replace(b"Original reason.", b"Updated reason."))
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": latest}):
            self.scan()
            self.assertIn(self.identity("move"), self.pending())
            self.assertEqual(self.pending(), f"{self.identity('move')} mv old new\n")
            self.assertEqual(self.alerts, [])
            state = cast(refused_actions.UnitRefusals, json.loads((self.folder / f"{UNIT.id}.json").read_text()))
            denials = state["refusals"][self.identity("move")].get("denials", {})
            self.assertEqual({key: event["reason"] for key, event in denials.items()},
                             {self.identity("response"): "Updated reason."})
            self.file("move")
            opened, = self.questions()
            self.assertEqual(opened.item.get("permission_refusals"), [self.identity("move")])
            self.run_command("resumed", self.identity("move"))
            self.assertEqual(self.pending(), "")
            self.path = inherited
            self.call("new", "mv next archive", NOW)
            self.scan()
            self.assertEqual(self.pending(), f"{self.identity('new', session=latest)} mv next archive\n")
        closed, = self.questions()
        self.assertEqual(closed.status, "closed")
        self.assertEqual(closed.item.get("closed_by"), UNIT.name)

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
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": latest}):
            self.assertIn(self.identity("middle", session=middle), self.pending())
        self.assertEqual(staff.refusal_handoff_paths(UNIT.id), [])
        self.assertIn(middle, refused_actions.member_sessions(replace(UNIT, current_session=latest)))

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
            self.assertEqual(len(self.alerts), 2)
            self.assertIn(self.identity("first"), self.pending())
            self.assertNotIn(self.identity("second"), self.pending())
            _ = partial.write_bytes(b"".join(lines))
            self.scan(NOW + MINUTE)
            self.assertIn(self.identity("second"), self.pending())
            self.assertEqual(len(self.alerts), 4)
            self.assertEqual(self.questions(), [])
        self.assertTrue(partial.is_file())

    def test_archive_decoder_keeps_progress_and_releases_a_stalled_slot(self) -> None:
        first = self.root / "first.jsonl.zst"
        second = self.root / "second.jsonl.zst"
        _ = first.touch()
        _ = second.touch()
        source_key = refused_actions._source_key  # pyright: ignore[reportPrivateUsage]
        keys = {path: source_key(path, path.stat()) for path in (first, second)}
        progress = refused_actions.ArchiveReadState
        open_archive = refused_actions._open_archive  # pyright: ignore[reportPrivateUsage]
        decode = refused_actions._decode_archive  # pyright: ignore[reportPrivateUsage]
        clock = 100.0
        active = False
        started: list[Path] = []
        stopped: list[Path] = []

        def start(path: Path, source: str, folder: Path, _deadline: float) -> None:
            nonlocal active
            if active:
                return
            active = True
            started.append(path)
            try:
                decode(path, source, folder)
            finally:
                active = False

        class Decoder:
            def __init__(self, command: list[str], *, stdout: BinaryIO, stderr: BinaryIO) -> None:
                self.path: Path = Path(command[-1])
                self.output: BinaryIO = stdout
                self.waits: int = 0

            def __enter__(self) -> Decoder:
                return self

            def __exit__(self, *_errors: object) -> None:
                return

            def wait(self, *, timeout: float) -> int:
                nonlocal clock
                if self.path == second:
                    _ = self.output.write(b"Finished.\n")
                    self.output.flush()
                    return 0
                self.waits += 1
                clock += timeout
                if self.waits <= 3:
                    _ = self.output.write(b"New bytes.\n")
                    self.output.flush()
                    with open_archive(second, keys[second], cache, 150) as queued:
                        test.assertIs(queued, progress.WAITING)
                raise subprocess.TimeoutExpired(["zstd"], timeout)

            def kill(self) -> None:
                stopped.append(self.path)

        test = self
        cache = self.folder / "decoded"
        with (patch.object(refused_actions, "_queue_decode", side_effect=start),
              patch.object(refused_actions, "_DECODE_STALL_SECONDS", 2),
              patch.object(subprocess, "Popen", Decoder),
              patch.object(time, "monotonic", side_effect=lambda: clock),
              redirect_stderr(io.StringIO()) as output):
            with open_archive(first, keys[first], cache, 150) as stalled:
                assert isinstance(stalled, tuple)
                self.assertEqual(stalled[0].read().count(b"New bytes."), 3)
            with open_archive(first, keys[first], cache, 150):
                pass
            with open_archive(second, keys[second], cache, 150) as complete:
                assert isinstance(complete, tuple)
                self.assertIs(complete[1], progress.COMPLETE)
                self.assertEqual(complete[0].read(), b"Finished.\n")
        self.assertIn("produced no bytes", output.getvalue())
        self.assertEqual(stopped, [first])
        self.assertEqual(started, [first, second])

    def test_archive_launcher_distinguishes_a_busy_service_from_a_failure(self) -> None:
        with patch("scripts.production.refused_actions.subprocess.run", side_effect=[
            subprocess.CompletedProcess([], 1, stderr=b"Unit refused-actions-decode.service was already loaded"),
            subprocess.CompletedProcess([], 1, stderr=b"Failed to connect to the bus"),
        ]):
            self.queue_decode(self.path, "source", self.folder, time.monotonic() + 10)
            with self.assertRaisesRegex(OSError, "Failed to connect to the bus"):
                self.queue_decode(self.path, "source", self.folder, time.monotonic() + 10)

    def test_next_source_runs_after_a_slow_transcript(self) -> None:
        self.call("first", "mv old new", NOW - 59 * MINUTE)
        first = self.path
        self.path = first.parent / UNIT.current_session / "subagents" / "agent-helper.jsonl"
        self.path.parent.mkdir(parents=True)
        self.call("helper", "mv next archive", NOW - 58 * MINUTE)
        real = refused_actions._read_transcript  # pyright: ignore[reportPrivateUsage]
        clock = 0.0

        def read(path: Path, state: refused_actions.UnitRefusals, member: staff.StaffId, session: str,
                 scan: refused_actions.RefusalScan) -> bool:
            nonlocal clock
            if path == first:
                clock = scan.deadline
                return False
            return real(path, state, member, session, scan)

        def monotonic() -> float:
            return clock

        with patch.object(refused_actions, "_read_transcript", side_effect=read), patch.object(time, "monotonic", monotonic):
            self.scan()
            self.assertEqual(self.alerts, [])
            self.scan(NOW + MINUTE)
        self.assertEqual(len(self.alerts), 2)
        self.assertEqual([words[words.index("--key") + 1] for words in self.alerts],
                         [f"{self.identity('helper')}@{recipient}" for recipient in (UNIT.id, OWNER.id)])

    def test_manual_file_reports_incomplete_discovery_without_a_question(self) -> None:
        with (staff.supplied_snapshot(self.members), redirect_stderr(io.StringIO()) as output,
              patch.object(refused_actions, "_discover", return_value=refused_actions.Discovery.INCOMPLETE)):
            self.assertEqual(refused_actions.main(self.file_words("move")), 1)
        self.assertIn("The scan is incomplete", output.getvalue())
        self.assertEqual(self.questions(), [])

    def test_notice_releases_the_scan_and_unit_locks(self) -> None:
        self.call("first", "mv old new", NOW - MINUTE)

        def send(command: list[str], *, capture_output: bool, check: bool,
                 timeout: float) -> subprocess.CompletedProcess[bytes]:
            for path in (self.folder / ".scan.lock", self.folder / f"{UNIT.id}.lock"):
                with file_lock.exclusive(path, wait=False) as lock:
                    self.assertIs(lock, file_lock.LockResult.ACQUIRED)
            return self.send(command, capture_output=capture_output, check=check, timeout=timeout)

        with patch("scripts.production.refused_actions.subprocess.run", side_effect=send):
            self.scan()
        self.assertEqual(len(self.alerts), 2)

    def test_busy_question_lock_defers_manual_filing(self) -> None:
        self.call("move", "mv old new", NOW - MINUTE)
        owner_lock = update_registration.outstanding_path_for_owner(OWNER.id).with_suffix(".lock")
        owner_lock.parent.mkdir(parents=True)
        with (file_lock.exclusive(owner_lock), staff.supplied_snapshot(self.members),
              redirect_stderr(io.StringIO())):
            self.assertEqual(refused_actions.main(self.file_words("move")), 1)
        self.assertEqual(self.questions(), [])
        self.file("move")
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
        self.file("reset")
        question, = self.questions()
        self.assertEqual((question.owner, question.asker), (OWNER.id, UNIT.id))
        self.assertIn(f"staff:{OWNER.id}", self.alerts[1])
