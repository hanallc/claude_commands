"""Stall watch tests for prompts."""
from __future__ import annotations

import io
from contextlib import redirect_stderr, redirect_stdout
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4
from typing import cast, final
from zoneinfo import ZoneInfo
from scripts.production import staff
from scripts.agents.remote import local_machine
from scripts.production.staff_test_support import fixture_member, showrunner_relationship, unit_membership
from scripts.production import fake_unit_host
from scripts.herdr import herdr
from scripts.production import stall_watch
from scripts.production.session_pane import read_place
from scripts.message import rca
from scripts.notify import push_texts, pushover
from scripts.production import unit_lookup
from scripts.lint.memory_test_support import copy_config_file_fixture
from scripts.production.stall_watch_test_support import (
    AUTO_DENY_NOTICE, AUTO_DENY_PROMPT, BASH_PROMPT, CLAUDE_CREATE_PROMPT, CLAUDE_FOOTER, CLAUDE_PROMPT_160,
    CLAUDE_PROMPT_24, CLAUDE_PROMPT_50, DELETE_CALL, DELETE_REQUEST, EDIT_PROMPT, OUTSIDE_PROMPT,
    PANE, PROMPT_KEY, RETIRE, SCRIPT, SCROLLED_VIEW, START, StallWatchFixture, TOP_PRIORITY_COMMAND,
    host_prompt_key, rejected_tool, tool_call, tool_result, unit_session, setUpModule as setUpModule,
)


def warnings(output: str) -> str:
    """Leave out the decision lines, which each refusal prints for fire.log."""
    return "".join(line for line in output.splitlines(keepends=True) if not line.startswith(stall_watch.FIRE_LOG_MARK))


@final
class StallWatchTests(StallWatchFixture):
    def owner_messages(self) -> list[dict[str, str]]:
        """RCA owner deliveries have completed when tick returns."""
        return ([cast(dict[str, str], json.loads(line)) for line in self.rca_log.read_text().splitlines()]
                if self.rca_log.exists() else [])

    def test_an_unreadable_matching_prompt_keeps_its_cancellation_until_the_next_readable_pass(self) -> None:
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        self.assertEqual(self.tick(START).returncode, 0)
        launch = self.stop_unit()
        path = self.prompt_state()
        read = Path.read_text

        def unreadable(saved: Path, *arguments: object, **options: object) -> str:
            if saved == path:
                raise PermissionError("fixture prompt temporarily unreadable")
            self.assertFalse(arguments)
            encoding = options.get("encoding")
            return read(saved, encoding=encoding if isinstance(encoding, str) else None)

        with mock.patch.object(Path, "read_text", unreadable):
            result = self.tick(START + 1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.count(str(path)), 1, "one warning despite repeated cancellation scans")
        self.assertTrue(list(self.state.glob("*.prompt.cancel.json")))
        self.assertEqual(self.sent(), [])
        launch.unlink()
        self.panes.clear()
        self.assertEqual(self.tick(START + 2).returncode, 0)
        self.assertFalse(path.exists())
        self.assertEqual(self.prompt_followups(), [RETIRE])
        self.assertEqual(list(self.state.glob("*.prompt.cancel.json")), [])
        self.assertEqual(len(self.prompt_notices()), 0)

    def test_malformed_prompt_shapes_and_nonfinite_clocks_cannot_stop_other_alerts(self) -> None:
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        self.state.mkdir(exist_ok=True)
        bad = [self.state / f"bad-{number}.prompt.json" for number in range(7)]
        records: list[object] = [[], None,
            {"since": float("nan"), "alerted": True, "key": "bad-nan"},
            {"since": START, "created": float("inf"), "alerted": True, "key": "bad-inf", "session_id": "old"},
            {"since": START, "created": START, "alerted": True, "key": "bad-told", "session_id": "old", "told": float("nan")},
            {"since": START, "alerted": True}]
        for path, record in zip(bad, records):
            _ = path.write_text(json.dumps(record))
        _ = bad[-1].write_text("{")
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in bad:
            self.assertEqual(result.stderr.count(str(path)), 1)
            self.assertFalse(path.exists())
        self.assertCountEqual([item["key"] for item in self.prompt_followups()], ["bad-nan", "bad-inf", "bad-told"])
        self.assertEqual(self.tick(START + 60).returncode, 0)
        self.assertEqual(len(self.prompt_notices()), 1)
        self.assertEqual([item["key"] for item in self.prompt_followups() if item.get("command") != "retire"], [PROMPT_KEY])

    def test_legacy_identified_state_is_migrated_before_cancellation_matching(self) -> None:
        self.state.mkdir(exist_ok=True)
        path = self.state / "legacy.prompt.json"
        _ = path.write_text(json.dumps({"since": START, "session_id": "sid-old", "key": "legacy-key", "alerted": True}))
        os.utime(path, (START, START))
        with mock.patch.object(stall_watch, "STATE_DIR", self.state):
            stall_watch.retire_session_prompt("sid-old")
        result = self.tick(START + 1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.count(str(path)), 1)
        self.assertFalse(path.exists())
        self.assertEqual(self.prompt_followups(), [{**RETIRE, "key": "legacy-key"}])
        self.assertEqual(list(self.state.glob("*.prompt.cancel.json")), [])
        self.assertEqual(len(self.prompt_notices()), 0)

    def test_unconfirmed_unit_alert_keeps_its_old_key_until_retirement(self) -> None:
        self.state.mkdir()
        path = self.prompt_state()
        row = unit_membership("showrunner", "unit-one")
        old_key = f"stall-watch:prompt:{row.id}"
        stall_watch.save_prompt(path, stall_watch.PromptWait(
            session_id=row.current_session, created=START - 120, key=old_key, since=START - 120,
            alerted=False, tool="", retiring=False, told=START - 60))
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([item["key"] for item in self.prompt_followups()], [old_key])
        saved = stall_watch.saved_prompt(path)
        assert saved is not None
        self.assertEqual(saved["key"], old_key)
        self.assertTrue(saved["alerted"])
        self.panes["unit-one"].update(pane=PANE, agent_status="idle")
        result = self.tick(START + 60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.prompt_followups()[1:], [{**RETIRE, "key": old_key}])
        self.assertFalse(path.exists())
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        for offset in (120, 180):
            result = self.tick(START + offset)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([item["key"] for item in self.prompt_followups()], [old_key, old_key, PROMPT_KEY])

    def test_unit_wait_saved_before_grace_alerts_once_under_its_old_key(self) -> None:
        _ = self.watch_settings(prompt_grace_seconds="120")
        row = unit_membership("showrunner", "unit-one")
        old_key = f"stall-watch:prompt:{row.id}"
        since = START - 90
        self.state.mkdir()
        stall_watch.save_prompt(self.prompt_state(), stall_watch.PromptWait(
            session_id=row.current_session, created=since, key=old_key, since=since,
            alerted=False, tool="", retiring=False, told=since + 60))
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        result = self.tick(START + 89)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.prompt_followups(), [])
        for offset in (90, 150):
            result = self.tick(START + offset)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([item["key"] for item in self.prompt_followups()], [old_key])
        case_path = self.root / "state/message/rca/261006-1.json"
        case = cast(rca.Case, json.loads(case_path.read_text()))
        self.assertEqual(case["alert_key"], old_key)
        self.panes["unit-one"].update(pane=PANE, agent_status="idle")
        result = self.tick(START + 210)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.prompt_followups()[1:], [{**RETIRE, "key": old_key}])
        self.assertFalse(self.prompt_state().exists())

    def test_late_prompt_stop_leaves_the_removed_home_absent(self) -> None:
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            home = Path(directory)
            state = home / ".local/state/stall-watch"
            state.mkdir(parents=True)
            with mock.patch.object(stall_watch, "STATE_DIR", state):
                stall_watch.retire_session_prompt("unit")
                request, = state.glob("*.prompt.cancel.json")
                self.assertEqual(json.loads(request.read_text())["session_id"], "unit")
        with mock.patch.object(stall_watch, "STATE_DIR", state):
            stall_watch.retire_session_prompt("unit")
        self.assertFalse(home.exists())

        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            state = Path(directory) / "stall-watch"
            state.mkdir()

            def remove_state_before_write() -> UUID:
                state.rmdir()
                return uuid4()

            with (mock.patch.object(stall_watch, "STATE_DIR", state),
                  mock.patch.object(stall_watch, "uuid4", remove_state_before_write)):
                stall_watch.retire_session_prompt("unit")
            self.assertFalse(state.exists())

    def test_failed_atomic_prompt_or_cancel_replace_leaves_no_temporary_file(self) -> None:
        self.state.mkdir(exist_ok=True)
        path = self.prompt_state()
        prompt = stall_watch.PromptWait(session_id="unit", created=START, key=PROMPT_KEY,
            since=START, alerted=False, tool="", retiring=False)
        with mock.patch.object(stall_watch, "STATE_DIR", self.state):
            stall_watch.save_prompt(path, prompt)
            before = path.read_bytes()
            with mock.patch.object(os, "replace", side_effect=OSError("fixture failed replace")):
                with self.assertRaisesRegex(OSError, "fixture failed replace"):
                    stall_watch.retire_session_prompt("unit")
                with self.assertRaisesRegex(OSError, "fixture failed replace"):
                    stall_watch.save_prompt(path, {**prompt, "alerted": True})
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(self.state.iterdir()), [path])
            stall_watch.retire_session_prompt("unit")
            stall_watch.retire_session_prompt("unit")
            self.assertEqual(len(list(self.state.glob("*.prompt.cancel.json"))), 2)

    def test_slow_inspection_does_not_move_the_prompts_escalation_deadline(self) -> None:
        _ = self.watch_settings(prompt_grace_seconds="120")
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        elapsed = [0.0]
        original = stall_watch.processes

        def slow_scan(*, deadline: float, limits: stall_watch.SenderLimits | None = None
                      ) -> stall_watch.ProcessRows | stall_watch.ProcessSnapshotFailure:
            found = original(deadline=deadline, limits=limits)
            elapsed[0] = 90.0
            return found

        began = time.monotonic()
        with (mock.patch.object(time, "monotonic", side_effect=lambda: began + elapsed[0]),
              mock.patch.object(stall_watch, "processes", side_effect=slow_scan)):
            self.tell_prompt_owner(START + 60)
        prompt = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
        self.assertEqual(prompt.get("told", 0), START + 60)
        self.assertEqual(self.tick(START + 179).returncode, 0)
        self.assertEqual(self.prompt_followups(), [])
        self.panes["unit-one"]["agent_status"] = "idle"
        self.panes["unit-one"]["pane"] = "— done: answered\n"
        _ = self.tick(START + 200)
        self.assertEqual(self.prompt_followups(), [])
        self.assertEqual(len(self.prompt_notices()), 1)

    def test_invalid_grace_still_retires_cleared_alerts_and_recovers_pending_cases(self) -> None:
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        with mock.patch.object(rca, "save", side_effect=OSError("case disk unavailable")):
            _ = self.tick(START + 60)
        self.panes["unit-one"]["agent_status"] = "idle"
        self.panes["unit-one"]["pane"] = "— done: answered\n"
        for setting in ("invalid", "missing"):
            with self.subTest(setting=setting):
                self.write_grace_fault(setting)
                result = self.tick(START + 120)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("using zero prompt grace", result.stderr)
                self.assertFalse(self.prompt_state().exists())
                self.assertEqual(self.prompt_followups()[1:], [RETIRE])
                self.assertEqual([item["key"] for item in self.owner_messages()], ["rca-261006-1"])
        result = self.tick(START + 120 + 1800)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([item["key"] for item in self.owner_messages()], ["rca-261006-1", "rca-261006-1-remind"])
        self.assertEqual(len(self.prompt_notices()), 1)

    def test_a_unit_at_a_prompt_with_the_auto_deny_banner_gets_no_alert_and_no_bump(self) -> None:
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = AUTO_DENY_PROMPT
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 60).returncode, 0)
        self.assertEqual(self.tick(START + 900).returncode, 0)
        self.assertEqual(self.sent(), [])
        # The same unit at a prompt without the banner waits on the user, and its alert time starts then.
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        self.assertEqual(self.tick(START + 901).returncode, 0)
        self.assertEqual(self.sent(), [])
        self.tell_prompt_owner(START + 961)
        self.assertEqual(self.tick(START + 961).returncode, 0)
        self.assertEqual([item["to"] for item in self.prompt_followups()], ["user"])
        self.assertEqual(len(self.prompt_notices()), 1)

    def test_the_request_is_read_from_the_prompt_at_the_bottom_of_the_pane(self) -> None:
        from scripts.production import stall_watch
        self.assertEqual(stall_watch.prompt_request(EDIT_PROMPT), "edit panes.py")
        self.assertEqual(stall_watch.prompt_request(BASH_PROMPT),
                         "run a shell command to read lines 5 to the end of a saved output")
        self.assertEqual(stall_watch.prompt_request(" Do you want to create notes.md?\n ❯ 1. Yes\n"), "create notes.md")
        self.assertEqual(stall_watch.prompt_request("Bash command\n\n   ls\n\n Do you want to proceed?\n"),
                         "run a shell command")
        self.assertEqual(stall_watch.prompt_request("— holding: waiting\n"), "go on with its work")

    def test_the_request_skips_the_auto_deny_banner(self) -> None:
        from scripts.production import stall_watch
        self.assertEqual(stall_watch.prompt_request(AUTO_DENY_PROMPT),
                         "run a shell command to read lines 5 to the end of a saved output")
        self.assertTrue(stall_watch.auto_denied(AUTO_DENY_PROMPT))
        # The banner quoted in the transcript above a prompt is not the prompt's own banner.
        quoted = " The push said ⚠ Claude Code will automatically deny this request in 0:41.\n\n" + EDIT_PROMPT
        self.assertFalse(stall_watch.auto_denied(quoted))

    def test_the_request_comes_from_the_pending_tool_call_in_the_transcript(self) -> None:
        from scripts.production import stall_watch
        call = stall_watch.PendingTool("toolu_1", "Bash", dict(DELETE_CALL), START)
        # A Bash call reads as its command with each path shown by its file name, never as its description,
        # also when the screen shows a description or the outside warning.
        for pane in ("", BASH_PROMPT, OUTSIDE_PROMPT):
            self.assertEqual(stall_watch.prompt_request(pane, call), "run rm -f b1e4yc8b9.txt")
        for path, request in (("/home/natepiano/rust/x/src/panes.py", "edit panes.py"),
                              ("/home/natepiano/rust/x/src/line\nbreak.py", "edit line break.py")):
            with self.subTest(path=path):
                edit = stall_watch.PendingTool("toolu_1", "Edit", {"file_path": path}, START)
                self.assertEqual(stall_watch.prompt_request("", edit), request)
        # A tool the transcript cannot word falls back to the prompt on screen.
        other = stall_watch.PendingTool("toolu_1", "WebFetch", {"url": "https://example.com"}, START)
        self.assertEqual(stall_watch.prompt_request(EDIT_PROMPT, other), "edit panes.py")

    def test_a_code_mode_call_names_the_command_on_screen_or_its_description(self) -> None:
        path = self.projects / "project" / "code-mode.jsonl"
        script = tool_call("REPL", {"code": "x", "description": "Read a message."}, START)
        bash = stall_watch.PendingTool("x", "Bash", {"command": "API_TOKEN=made-up cat /tmp/saved.txt"}, START)
        self.assertEqual(stall_watch.prompt_request("", bash), "run API_TOKEN=[redacted]")
        plain = " Bash command\n\n   {}\n   Run shell command\n\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"
        ruled = CLAUDE_PROMPT_50.replace("Push the branch", "run shell command.").replace("│ git push", "│ {}")
        for entries in (script, script + tool_result() + tool_call("Poll", {}, START + 1, "toolu_2")):
            _ = path.write_text(entries)
            call = stall_watch.transcript_pending(path)
            self.assertEqual(stall_watch.prompt_request("", call), "run a script: Read a message")
            for pane, pending, command, request in (
                *((pane, pending, command, request) for pane in (plain, ruled) for pending in (call, None) for command, request in (
                    ("git log --oneline |\n │ cat - /tmp/saved.txt", "run git log --oneline | cat - saved.txt"),
                    ("cargo run --release -- --job nightly API_TOK\n │ EN=made-up go",
                     "run cargo run --release -- --job nightly API_TOK EN=[redacted]"),
                    ("cargo run --release -- --job nightly -H \"Coo\n │ kie: session=made-up; csrf_token=made-up\" go",
                     "run cargo run --release -- --job nightly -H \"Coo kie: [redacted]"),
                    ("echo 日本語日本語日本語日本語 gh\n │ p_made-up go", "run echo 日本語日本語日本語日本語 gh p_[redacted]"),
                    ("PASSWORD='it'\\''s made-\\\n │ up' go", "run PASSWORD=[redacted]"),
                    ("TOKEN=abc\"made-up\n │ go\" url", "run TOKEN=[redacted]"),
                    ("curl -s https://example.com -H 'Authorization:\n │ Basic bWFkZQ==' url",
                     "run curl -s https:example.com -H 'Authorization: [redacted]"))),
                (plain.replace("Run shell command", ""), call, "Push the branch\n   git push", "run git push"),
                (plain.replace("Bash command", "Bash command (unsandboxed)"), None, "git push", "run git push"),
                (" Run command\n   {}\n   Run shell command\n ❯ 1. Yes\n   2. No\n", None, "git push", "run git push"),
            ):
                with self.subTest(pane=pane, pending=pending, command=command):
                    self.assertEqual(stall_watch.prompt_request(pane.format(command), pending), request)

    def test_a_wrapped_prompt_with_the_outside_warning_reads_as_a_whole_sentence(self) -> None:
        from scripts.production import stall_watch
        self.assertEqual(stall_watch.prompt_request(OUTSIDE_PROMPT),
                         DELETE_REQUEST)
        # Without the warning, the wrapped description is the request, joined into one sentence.
        unwarned = OUTSIDE_PROMPT[:OUTSIDE_PROMPT.index("\n\n   rm -f deletes")] + "\n\n Do you want to proceed?\n"
        self.assertEqual(stall_watch.prompt_request(unwarned),
                         "run a shell command to write the 212 enrolled state and confirm the prompt names the worktree")

    def test_the_wait_starts_at_the_pending_tool_call_before_herdr_reports_blocked(self) -> None:
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        made = START - 3 * 3600
        _ = transcript.write_text(tool_call("Bash", DELETE_CALL, made))
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = OUTSIDE_PROMPT
        # An old pending call tells the owner at once; a zero-grace fixture alerts next tick.
        self.tell_prompt_owner(START)
        self.assertEqual(self.tick(START).returncode, 0)
        alerts = self.prompt_followups()
        self.assertEqual([item["to"] for item in alerts], ["user"])
        values = self.last_alert_values()
        self.assertEqual(values["since"], "09:00 PDT")
        self.assertIn("b1e4yc8b9.txt", values["request"])
        # The same prompt gets no second alert.
        self.assertEqual(self.tick(START + 60).returncode, 0)
        self.assertEqual(self.tick(START + 900).returncode, 0)
        self.assertEqual(len(self.prompt_followups()), 1)
        # The call is answered and the next call waits at a new prompt, with herdr blocked the whole time:
        # the first alert is retired, and the new prompt gets its own alert.
        _ = transcript.write_text(tool_call("Bash", DELETE_CALL, made) + tool_result()
                                  + tool_call("Bash", DELETE_CALL, START + 950, "toolu_2"))
        self.assertEqual(self.tick(START + 960).returncode, 0)
        self.assertEqual(self.prompt_followups()[1:], [RETIRE])
        self.tell_prompt_owner(START + 1020)
        self.assertEqual(self.tick(START + 1020).returncode, 0)
        values = self.last_alert_values()
        self.assertEqual((len(self.prompt_followups()), self.prompt_followups()[-1]["key"], values["since"]), (3, PROMPT_KEY, "12:15 PDT"))
        self.assertEqual(len(self.prompt_notices()), 2)

    def test_a_prompt_herdr_reports_idle_is_blocked_on_the_first_pass(self) -> None:
        """rca 261114-1: herdr reported the pane idle for 10 h while its screen showed the prompt."""
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        _ = transcript.write_text(tool_call("Bash", DELETE_CALL, START - 3 * 3600))
        self.panes["unit-one"].update(agent_status="idle", pane=OUTSIDE_PROMPT)
        self.tell_prompt_owner(START)
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("inspected showrunner/unit-one: permission prompt", result.stdout)
        self.assertEqual([item["to"] for item in self.prompt_followups()], ["user"])
        self.assertFalse(any(item["key"].endswith(":bump") for item in self.sent()))

    def test_the_usage_limit_menu_is_no_permission_prompt(self) -> None:
        """rca 261212-1: herdr reads the weekly limit menu as blocked; it got a prompt alert and an rca case."""
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        stamp = datetime.fromtimestamp(START - 60, ZoneInfo("UTC")).isoformat().replace("+00:00", "Z")
        limit = "You've hit your weekly limit · resets Dec 15, 12am (America/New_York)"
        _ = transcript.write_text(tool_call("Bash", DELETE_CALL, START - 600) + tool_result() + json.dumps({
            "type": "assistant", "uuid": "limit-entry", "timestamp": stamp, "isApiErrorMessage": True,
            "error": "rate_limit", "message": {"model": "<synthetic>", "content": [{"type": "text", "text": limit}]},
            "apiErrorParams": {"rate_limit_info": {"rateLimitType": "seven_day"}}}) + "\n")
        self.panes["unit-one"].update(agent_status="blocked", pane=(
            f"{limit}\n\n What do you want to do?\n\n ❯ 1. Stop and wait for limit to reset\n   2. Upgrade your plan\n"))
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("permission prompt", result.stdout)
        self.assertEqual(self.prompt_followups(), [])

    def test_a_prompt_in_a_scrolled_view_is_blocked_by_its_waiting_call(self) -> None:
        """admin-console, Nov 25: its view was scrolled up, so the screen hid the dialog for 5 h."""
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        _ = transcript.write_text(tool_call("Bash", DELETE_CALL, START - 3 * 3600))
        self.panes["unit-one"].update(agent_status="done", pane=SCROLLED_VIEW)
        self.tell_prompt_owner(START)
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("inspected showrunner/unit-one: permission prompt", result.stdout)
        self.assertEqual([item["to"] for item in self.prompt_followups()], ["user"])

    def test_a_call_from_before_the_live_process_started_is_not_a_prompt(self) -> None:
        """rca 261211-1: a restart stopped queue at a Poll, and its resumed process sat idle at the composer."""
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        _ = transcript.write_text(tool_call("Poll", {}, START - 300))
        record_path = self.sessions / f"{self.unit_one_pid}.json"
        record = cast(dict[str, object], json.loads(record_path.read_text()))
        _ = record_path.write_text(json.dumps({**record, "startedAt": (START - 60) * 1000}))
        self.panes["unit-one"].update(agent_status="idle", pane=SCROLLED_VIEW)
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("permission prompt", result.stdout)
        self.assertEqual(self.prompt_followups(), [])

    def test_a_helper_call_in_an_idle_session_is_not_a_prompt(self) -> None:
        """A helper in the background runs its tools while the session is idle."""
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        _ = transcript.write_text(tool_call("Agent", {"prompt": "read"}, START - 600) + tool_result())
        helpers = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee" / "subagents"
        helpers.mkdir(parents=True)
        _ = (helpers / "agent-one.jsonl").write_text(tool_call("Bash", DELETE_CALL, START - 300, "toolu_2"))
        self.panes["unit-one"].update(agent_status="done", pane=SCROLLED_VIEW)
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("permission prompt", result.stdout)
        self.assertEqual(self.prompt_followups(), [])

    def stage_priority_prompt(self, name: str = "unit-one", *, command: str = TOP_PRIORITY_COMMAND,
                              at: float = START, tool: str = "toolu_priority", transcript: bool = True,
                              auto: bool = False) -> Path:
        _ = self.watch_settings(prompt_grace_seconds="120")
        waiting = AUTO_DENY_NOTICE if auto else ""
        shown = command.replace("\n", "\n   ")
        pane = f" Bash command\n\n   {shown}\n\n{waiting} Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"
        self.panes[name].update(pane=pane, agent_status="blocked", proved_input=1)
        path = self.projects / "project" / f"{unit_session(name)}.jsonl"
        _ = path.write_text(tool_call("Bash", {"command": command}, at, tool) if transcript else "{}\n")
        return path

    def priority_delay(self) -> float:
        return stall_watch.prompt_alert_seconds() + stall_watch.prompt_grace_seconds()

    def priority_escapes(self) -> list[list[str]]:
        return [args for args in fake_unit_host.calls(self.environment) if args[-1:] == ["Escape"]]

    def priority_messages(self) -> list[dict[str, str]]:
        return [item for item in self.sent() if item["key"].startswith("stall-watch:top-priority:")]

    def test_top_priority_prompt_waits_for_the_full_stall_time(self) -> None:
        _ = self.stage_priority_prompt()
        at = START + self.priority_delay() - 1
        result = self.tick(at)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "stall-watch: unit-one: top priority prompt: stall delay has not elapsed\n")
        record, = (self.state / "top-priority").glob("*.json")
        saved = stall_watch.read_top_priority_attempt(record)
        self.assertEqual((saved.get("last_skip", ""), saved.get("last_skip_at")), ("stall delay has not elapsed", at))
        self.assertIn(TOP_PRIORITY_COMMAND, saved.get("last_screen", ""))
        self.assertEqual(self.priority_escapes(), [])
        self.assertEqual(self.sent(), [])

    def test_top_priority_prompt_refuses_once_at_the_stall_time(self) -> None:
        self.states["unit-one"] = "run-finished"
        name = "priority-owner"
        _ = self.unit(name)
        session = unit_session(name)
        producer = fixture_member("producer", name=name, runtime_id=session)
        priority = staff.set_producer_top_item(producer.id, staff.TopItem(2)).top_item
        path = self.stage_priority_prompt(name)
        at = START + self.priority_delay()
        with mock.patch.object(herdr, "check_target", wraps=herdr.check_target) as target:
            result = self.tick(at)
        self.assertEqual((result.returncode, warnings(result.stderr)), (0, ""))
        self.assertEqual(self.priority_escapes(), [["--session", "agents", "pane", "send-keys", "w2:p1", "Escape"]])
        target.assert_called_once()
        self.assertEqual(target.call_args.args, (session,))
        self.assertEqual(target.call_args.kwargs["text"], "Do you want to proceed?")
        self.assertEqual(self.sent(), [])
        rejected_tool(path)
        self.panes[name].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(at + 1).returncode, 0)
        caller, push = self.sent()
        self.assertEqual((caller["to"], push["to"]), (f"session:{session}", "user"))
        self.assertEqual(caller["key"], push["key"])
        self.assertEqual((push["text-id"], push["need"]), ("stall_watch.top_priority_refused", "note"))
        owner = staff.authority_snapshot().by_id(producer.id)
        assert owner is not None
        self.assertEqual(owner.top_item, priority)

    def test_top_priority_prompt_sends_nothing_again_on_the_next_tick(self) -> None:
        path = self.stage_priority_prompt()
        at = START + self.priority_delay()
        self.assertEqual(self.tick(at).returncode, 0)
        self.assertEqual(self.sent(), [])
        rejected_tool(path)
        self.panes["unit-one"].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(at + 1).returncode, 0)
        original = self.sent()
        self.assertEqual(len(original), 2)
        self.assertEqual(self.tick(at + 60).returncode, 0)
        self.assertEqual(self.sent(), original)
        self.assertEqual(len(self.priority_escapes()), 1)
        self.assertEqual(list((self.state / "top-priority").glob("*.json")), [])
        self.assertEqual(self.tick(at + 61).returncode, 0)
        self.assertEqual(self.priority_messages(), original)

    def test_top_priority_notice_requires_a_before_run_escape_result(self) -> None:
        cases: tuple[dict[str, object], ...] = (
            {},
            {"toolDenialAfterRun": True, "toolDenialBeforeRun": True},
            {"toolDenialBeforeRun": True, "permissionDecision": {"source": "user_reject", "decision": "reject"}},
        )
        for index, fields in enumerate(cases):
            with self.subTest(fields=fields):
                tool = f"toolu_priority_{index}"
                at = START + index * (self.priority_delay() + 3)
                path = self.stage_priority_prompt(at=at, tool=tool)
                self.assertEqual(self.tick(at + self.priority_delay()).returncode, 0)
                block = {"type": "tool_result", "tool_use_id": tool, "is_error": True}
                with path.open("a") as transcript:
                    _ = transcript.write(json.dumps({"type": "user", "toolDenialKind": "user-rejected",
                                                     "message": {"content": [block]}, **fields}) + "\n")
                self.panes["unit-one"].update(pane=PANE, agent_status="idle")
                self.assertEqual(self.tick(at + self.priority_delay() + 1).returncode, 0)
                self.assertEqual(self.priority_messages(), [])
        self.assertEqual(len(self.priority_escapes()), len(cases))

    def test_top_priority_notice_waits_for_the_dialog_to_close(self) -> None:
        path = self.stage_priority_prompt()
        at = START + self.priority_delay()
        self.assertEqual(self.tick(at).returncode, 0)
        rejected_tool(path)
        self.assertEqual(self.tick(at + 1).returncode, 0)
        self.assertEqual(self.priority_messages(), [])
        self.panes["unit-one"].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(at + 2).returncode, 0)
        self.assertEqual(len(self.priority_messages()), 2)
        self.assertEqual(len(self.priority_escapes()), 1)

    def test_top_priority_prompt_reads_the_result_after_auto_deny(self) -> None:
        cases: tuple[tuple[dict[str, object], str, bool, bool], ...] = (
            ({}, "L1 Priority item", False, False),
            ({"toolDenialUnanswered": True, "toolDenialAfterRun": True}, "L1 Priority item", True, False),
            ({"toolDenialKind": "user-rejected", "toolDenialBeforeRun": True}, "", True, False),
            ({"toolDenialKind": "user-rejected", "toolDenialUnanswered": True}, "", True, False),
            ({"toolDenialUnanswered": True}, "", True, True),
            ({"toolDenialUnanswered": "stream-closed", "toolDenialKind": "permission-rule"}, "", True, True),
            ({"toolDenialKind": "automode-blocked"}, "", True, False),
            ({}, "<tool_use_error>Permission request timed out.</tool_use_error>", True, True),
        )
        for index, (fields, body, error, notice) in enumerate(cases):
            with self.subTest(fields=fields, body=body):
                previous = len(self.sent())
                at = START + index * (self.priority_delay() + 2)
                tool = f"toolu_priority_{index}"
                path = self.stage_priority_prompt(at=at, tool=tool, auto=True)
                self.assertEqual(self.tick(at).returncode, 0)
                self.assertEqual(len(self.sent()), previous)
                block: dict[str, object] = {"type": "tool_result", "tool_use_id": tool,
                                           "is_error": error, "content": body}
                result_entry = {"type": "user", "message": {"content": [block]}, **fields}
                with path.open("a") as transcript:
                    _ = transcript.write(json.dumps(result_entry) + "\n")
                self.panes["unit-one"].update(pane=PANE, agent_status="idle")
                result = self.tick(at + 1)
                self.assertEqual((result.returncode, warnings(result.stderr)), (0, ""))
                self.assertEqual(len(self.priority_messages()), previous + (2 if notice else 0))
                self.assertEqual(self.priority_escapes(), [])
        self.assertEqual(len(self.priority_messages()), 6)
        self.assertEqual(self.sent(), self.priority_messages())
        callers = [item["text"] for item in self.priority_messages() if item["to"] != "user"]
        self.assertTrue(all(text.startswith("Claude Code refused your unanswered") for text in callers))

    def test_producer_prompt_watch_ignores_a_finished_call(self) -> None:
        self.states["unit-one"] = "run-finished"
        for name in ("priority-producer", "other-producer"):
            _ = self.unit(name)
            _ = fixture_member("producer", name=name, runtime_id=unit_session(name))
        path = self.stage_priority_prompt("priority-producer")
        self.panes["other-producer"].update(pane=PANE, agent_status="idle")
        result = self.tick(START + self.priority_delay())
        self.assertEqual((result.returncode, warnings(result.stderr)), (0, ""))
        self.assertEqual(self.priority_escapes(), [["--session", "agents", "pane", "send-keys", "w2:p1", "Escape"]])
        rejected_tool(path)
        self.panes["priority-producer"].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(START + self.priority_delay() + 1).returncode, 0)
        self.assertEqual([item["to"] for item in self.sent()], [f"session:{unit_session('priority-producer')}", "user"])

    def test_producer_delegate_prompt_uses_the_shared_refusal_checks(self) -> None:
        from scripts.production.delegate import DELEGATE_ASK_RULES

        self.states["unit-one"] = "run-finished"
        for name in ("delegate-producer", "other-producer"):
            _ = self.unit(name)
            _ = fixture_member("producer", name=name, runtime_id=unit_session(name))
        command = "~/.claude/scripts/lib/py ~/.claude/scripts/production/delegate.py --to builds --words 'go check Mac'"
        name = "delegate-producer"
        path = self.stage_priority_prompt(name, command=command, tool="toolu_delegate")
        self.panes[name]["pane"] = str(self.panes[name]["pane"]).replace(
            " Do you want to proceed?", f" Rule {DELEGATE_ASK_RULES[0]} from user settings says to ask.\n Do you want to proceed?"
        )
        _ = self.stage_priority_prompt("other-producer", command=f'echo "{command}"')
        due = START + self.priority_delay()
        self.assertEqual(self.tick(due - 1).returncode, 0)
        self.assertEqual(self.priority_escapes(), [])
        self.assertEqual(self.sent(), [])
        result = self.tick(due)
        self.assertEqual((result.returncode, warnings(result.stderr)), (0, ""))
        self.assertCountEqual(self.priority_escapes(), [
            ["--session", "agents", "pane", "send-keys", "w2:p1", "Escape"],
            ["--session", "agents", "pane", "send-keys", "w3:p1", "Escape"],
        ])
        self.assertEqual(self.sent(), [])
        refusal = {"type": "user", "toolDenialKind": "user-rejected", "toolDenialBeforeRun": True, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_unrelated", "is_error": True}]}}
        with path.open("a") as transcript:
            _ = transcript.write(json.dumps(refusal) + "\n")
        self.panes[name].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(due + 1).returncode, 0)
        self.assertEqual(self.sent(), [])
        rejected_tool(path, "toolu_delegate")
        self.assertEqual(self.tick(due + 2).returncode, 0)
        caller, push = self.sent()
        self.assertEqual((caller["to"], push["to"]), (f"session:{unit_session('delegate-producer')}", "user"))
        self.assertEqual(caller["key"], push["key"])
        self.assertEqual(caller["text"],
                         f"stall-watch refused your delegate call to builds ({command}). "
                         + "nate did not answer the permission prompt. Do not run it again by yourself. "
                         + "Run it again only when nate asks again. Go on with your other work.")
        self.assertEqual((push["text-id"], push["need"]), ("stall_watch.delegate_refused", "note"))
        rendered = push_texts.render(push["text-id"], **self.last_alert_values())
        self.assertEqual(rendered.body, "delegate-producer tried to type your words to builds while you were away. "
                         + "The prompt was refused. delegate-producer is not stuck at the permission prompt. "
                         + "It continues to work.")
        self.assertEqual(self.tick(due + 3).returncode, 0)
        self.assertEqual(self.sent(), [caller, push])
        self.assertEqual(len(self.priority_escapes()), 2)

    def test_producer_delegate_auto_denial_sends_no_notice(self) -> None:
        self.states["unit-one"] = "run-finished"
        name = "delegate-producer"
        _ = self.unit(name)
        _ = fixture_member("producer", name=name, runtime_id=unit_session(name))
        command = "scripts/lib/py scripts/production/delegate.py --to builds --words 'go check Mac'"
        path = self.stage_priority_prompt(name, command=command, tool="toolu_delegate", auto=True)
        self.assertEqual(self.tick(START).returncode, 0)
        with path.open("a") as transcript:
            _ = transcript.write(json.dumps({
                "type": "user", "toolDenialUnanswered": True,
                "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_delegate", "is_error": True}]},
            }) + "\n")
        self.panes[name].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(START + self.priority_delay()).returncode, 0)
        self.assertEqual(self.priority_escapes(), [])
        self.assertEqual(self.sent(), [])

    def test_producer_delegate_that_ran_after_escape_sends_no_notice(self) -> None:
        self.states["unit-one"] = "run-finished"
        name = "delegate-producer"
        _ = self.unit(name)
        _ = fixture_member("producer", name=name, runtime_id=unit_session(name))
        command = "scripts/lib/py scripts/production/delegate.py --to builds --words 'go check Mac'"
        results: tuple[tuple[dict[str, object], dict[str, object]], ...] = (
            ({}, {"is_error": False}),
            ({"toolDenialKind": "user-rejected", "toolDenialAfterRun": True}, {"is_error": True}),
            ({}, {"is_error": True, "content": "The user rejected this tool use"}),
        )
        for index, (fields, outcome) in enumerate(results):
            with self.subTest(outcome=outcome, fields=fields):
                tool = f"toolu_delegate_{index}"
                start = START + index * (self.priority_delay() + 2)
                path = self.stage_priority_prompt(name, command=command, at=start, tool=tool)
                due = start + self.priority_delay()
                self.assertEqual(self.tick(due).returncode, 0)
                self.assertEqual(len(self.priority_escapes()), index + 1)
                self.assertEqual(self.sent(), [])
                block = {"type": "tool_result", "tool_use_id": tool, **outcome}
                with path.open("a") as transcript:
                    _ = transcript.write(json.dumps({"type": "user", "message": {"content": [block]}, **fields}) + "\n")
                self.panes[name].update(pane=PANE, agent_status="idle")
                self.assertEqual(self.tick(due + 1).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(list((self.state / "top-priority").glob("*.json")), [])

    def test_producer_delegate_delivery_record_suppresses_refusal_notices(self) -> None:
        self.states["unit-one"] = "run-finished"
        name = "delegate-producer"
        session = unit_session(name)
        _ = self.unit(name)
        _ = fixture_member("producer", name=name, runtime_id=session)
        words = "go check Mac"
        command = f"scripts/lib/py scripts/production/delegate.py --to builds --words '{words}'"
        uses = self.root / ".local/state/delegate/uses.jsonl"
        uses.parent.mkdir(parents=True)
        for index, delivered in enumerate((True, False)):
            with self.subTest(delivered=delivered):
                start = START + index * (self.priority_delay() + 2)
                tool = f"toolu_delegate_{index}"
                path = self.stage_priority_prompt(name, command=command, at=start, tool=tool)
                due = start + self.priority_delay()
                result = self.tick(due)
                self.assertEqual((result.returncode, warnings(result.stderr)), (0, ""))
                self.assertEqual(len(self.priority_escapes()), index + 1)
                self.assertEqual(self.sent(), [])
                records = [(session, start - 1, "delivered"), (unit_session("other-producer"), due, "delivered"),
                           (session, due, "delivered" if delivered else "refused: withheld")]
                _ = uses.write_text("".join(json.dumps({
                    "time": datetime.fromtimestamp(at, UTC).isoformat(), "producer": {"session": producer},
                    "words": words, "target": {"name": "builds"}, "outcome": outcome,
                }) + "\n" for producer, at, outcome in records))
                rejected_tool(path, tool)
                self.panes[name].update(pane=PANE, agent_status="idle")
                result = self.tick(due + 1)
                self.assertEqual((result.returncode, warnings(result.stderr)), (0, ""))
                self.assertEqual(len(self.sent()), 0 if delivered else 2)

    def test_other_bash_prompt_keeps_its_normal_owner_notice_and_alert(self) -> None:
        command = TOP_PRIORITY_COMMAND.split(" --id", 1)[0]
        _ = self.stage_priority_prompt(command=command)
        self.panes["unit-one"]["proved_input"] = 0
        result = self.tick(START + self.priority_delay())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.priority_escapes(), [])
        self.assertEqual(self.priority_messages(), [])
        self.assertEqual(len(self.prompt_notices()), 1)
        self.assertEqual([item["text-id"] for item in self.prompt_followups()], ["stall_watch.permission_prompt"])

    def test_top_priority_words_on_the_screen_cannot_cause_a_priority_notice(self) -> None:
        _ = self.stage_priority_prompt(transcript=False)
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + self.priority_delay()).returncode, 0)
        self.assertEqual(len(self.priority_escapes()), 1)
        self.assertEqual(self.priority_messages(), [])
        self.assertEqual(self.permission_refusals(), [])

    def permission_refusals(self) -> list[dict[str, str]]:
        return [item for item in self.sent() if item["key"].startswith("stall-watch:refused:")]

    def check_permission_refusal(self, name: str) -> None:
        path = self.stage_priority_prompt(name, command="git push")
        at = START + self.priority_delay()
        before = self.tick(at - 1)
        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertEqual(self.priority_escapes(), [])
        self.assertEqual(self.permission_refusals(), [])
        first = self.tick(at)
        self.assertEqual(first.returncode, 0, first.stderr)
        pane = f"w{self.panes[name]['id']}:p1"
        self.assertEqual(self.priority_escapes(), [["--session", "agents", "pane", "send-keys", pane, "Escape"]])
        self.assertEqual(self.tick(at + 1).returncode, 0)
        self.assertEqual(len(self.priority_escapes()), 1)
        self.assertEqual(self.permission_refusals(), [])
        rejected_tool(path)
        self.panes[name].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(at + 2).returncode, 0)
        notice, = self.permission_refusals()
        self.assertEqual((notice["to"], notice["text"]), (f"session:{unit_session(name)}", stall_watch.PROMPT_REFUSED_TEXT))
        self.assertEqual(self.priority_messages(), [])

    def test_unanswered_producer_permission_prompt_is_refused(self) -> None:
        _ = self.unit("producer-one")
        _ = fixture_member("producer", name="producer-one", runtime_id=unit_session("producer-one"))
        self.check_permission_refusal("producer-one")

    def test_unanswered_showrunner_permission_prompt_is_refused(self) -> None:
        row = self.showrunner_pane("builds", parent="showrunner")
        self.check_permission_refusal(row.name)

    def test_unanswered_unit_permission_prompt_is_refused(self) -> None:
        self.check_permission_refusal("unit-one")

    def test_unanswered_unit_permission_prompt_without_a_run_is_refused(self) -> None:
        self.states["unit-one"] = "run-finished"
        self.check_permission_refusal("unit-one")

    def test_unanswered_worker_permission_prompt_is_refused(self) -> None:
        _ = self.unit("worker-one")
        parent = unit_membership("showrunner", "unit-one")
        _ = fixture_member("worker", name="worker-one", parent=parent.id, runtime_id=unit_session("worker-one"))
        self.check_permission_refusal("worker-one")

    def stage_unrefused_question(self, name: str, *, at: float = START, tool: str = "toolu_question") -> float:
        """Show a question that the watcher cannot read, and return the time of its first failed refusal."""
        self.states["unit-one"] = "run-finished"
        _ = self.stage_priority_prompt(name, command="git push", at=at, tool=tool)
        self.panes[name]["pane"] = CLAUDE_PROMPT_160.replace(CLAUDE_FOOTER, "git push --force shows here")
        return at + self.priority_delay()

    def question_producer(self, name: str, *, holder: bool = False) -> staff.StaffRow:
        _ = self.unit(name)
        row = fixture_member("producer", name=name, runtime_id=unit_session(name))
        if holder:
            _ = staff.move_duty(staff.Duty.MISSING_AGENT_QUESTIONS, row.id)
        return row

    def failure_text(self, name: str) -> str:
        return (f"{name} on {stall_watch.machine_name()} waits at a permission prompt since 12:00 PDT. "
                + "stall-watch could not refuse the prompt. Reason: the last line of the prompt is unknown.")

    def test_a_failed_producer_refusal_tells_the_duty_holder_one_time(self) -> None:
        holder = self.question_producer("holder-producer", holder=True)
        _ = self.question_producer("producer-one")
        failed = self.stage_unrefused_question("producer-one")
        for at in (failed, failed + 59):
            self.assertEqual(self.tick(at).returncode, 0)
            self.assertEqual(self.prompt_notices(), [])
        # Each tick starts from the saved state, as a restarted watcher does.
        for at in (failed + 60, failed + 120, failed + 3600):
            self.assertEqual(self.tick(at).returncode, 0)
        notice, = self.prompt_notices()
        self.assertEqual((notice["to"], notice["text"]), (f"staff:{holder.id}", self.failure_text("producer-one")))
        self.assertNotIn("git push", notice["text"])
        self.assertEqual([item for item in self.sent() if item["to"] == "user"], [])
        self.assertEqual(self.owner_messages(), [])

    def test_a_failed_refusal_of_the_duty_holder_tells_the_default_owner(self) -> None:
        owner = showrunner_relationship("showrunner")
        _ = (self.root / "console.conf").write_text(f"owner.default={owner.id}\n")
        _ = self.question_producer("holder-producer", holder=True)
        failed = self.stage_unrefused_question("holder-producer")
        for at in (failed, failed + 60):
            self.assertEqual(self.tick(at).returncode, 0)
        notice, = self.prompt_notices()
        self.assertEqual((notice["to"], notice["text"]), (f"staff:{owner.id}", self.failure_text("holder-producer")))

    def test_a_failed_producer_refusal_without_a_recipient_logs_a_line(self) -> None:
        holder = self.question_producer("holder-producer", holder=True)
        failed = self.stage_unrefused_question("holder-producer")
        self.assertEqual(self.tick(failed).returncode, 0)
        for index, owner in enumerate(("no-such-member", holder.id)):
            with self.subTest(owner=owner):
                _ = (self.root / "console.conf").write_text(f"owner.default={owner}\n")
                result = self.tick(failed + 60 + index)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stderr.count("stall-watch: holder-producer: no recipient for the failed refusal: "), 1)
                self.assertEqual(self.prompt_notices(), [])

    def test_a_failed_refusal_of_a_test_agent_sends_no_notice(self) -> None:
        _ = self.question_producer("holder-producer", holder=True)
        _ = self.unit("test-agent")
        _ = fixture_member("test_producer", name="test-agent", runtime_id=unit_session("test-agent"))
        failed = self.stage_unrefused_question("test-agent")
        for at in (failed, failed + 60):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0)
            self.assertIn("stall-watch: test-agent: permission refusal: the last line of the prompt is unknown", result.stderr)
        self.assertEqual(self.prompt_notices(), [])

    def test_a_failed_worker_refusal_tells_its_staff_parent(self) -> None:
        for name, parent in (("unit-worker", unit_membership("showrunner", "unit-one")),
                             ("showrunner-worker", showrunner_relationship("showrunner"))):
            with self.subTest(name=name):
                before = len(self.prompt_notices())
                _ = self.unit(name)
                _ = fixture_member("worker", name=name, parent=parent.id, runtime_id=unit_session(name))
                failed = self.stage_unrefused_question(name)
                for at in (failed, failed + 60, failed + 120):
                    self.assertEqual(self.tick(at).returncode, 0)
                notice, = self.prompt_notices()[before:]
                self.assertEqual((notice["to"], notice["text"]), (f"staff:{parent.id}", self.failure_text(name)))
                self.panes[name].update(pane=PANE, agent_status="idle")

    def test_a_failed_refusal_notice_is_sent_again_and_a_new_question_gets_its_own(self) -> None:
        holder = self.question_producer("holder-producer", holder=True)
        _ = self.question_producer("producer-one")
        failed = self.stage_unrefused_question("producer-one")
        _ = self.fail_file.write_text(json.dumps([f"staff:{holder.id}"]))
        for at in (failed, failed + 60):
            self.assertEqual(self.tick(at).returncode, 0)
        _ = self.fail_file.write_text("[]")
        for at in (failed + 120, failed + 180):
            self.assertEqual(self.tick(at).returncode, 0)
        first, retry = self.prompt_notices()
        self.assertEqual(first, retry)
        second = self.stage_unrefused_question("producer-one", at=failed + 200, tool="toolu_second")
        for at in (second, second + 59):
            self.assertEqual(self.tick(at).returncode, 0)
        self.assertEqual(len(self.prompt_notices()), 2)
        for at in (second + 60, second + 120):
            self.assertEqual(self.tick(at).returncode, 0)
        *_, new = self.prompt_notices()
        self.assertEqual(len(self.prompt_notices()), 3)
        self.assertNotEqual(new["key"], first["key"])

    def test_a_question_that_ends_before_the_failure_wait_sends_no_notice(self) -> None:
        _ = self.question_producer("holder-producer", holder=True)
        _ = self.question_producer("producer-one")
        for refused in (True, False):
            with self.subTest(refused=refused):
                tool = f"toolu_{refused}"
                failed = self.stage_unrefused_question("producer-one", at=START + (0 if refused else 1000), tool=tool)
                self.assertEqual(self.tick(failed).returncode, 0)
                if refused:
                    self.panes["producer-one"]["pane"] = CLAUDE_PROMPT_160
                    self.assertEqual(self.tick(failed + 60).returncode, 0)
                self.assertEqual(len(self.priority_escapes()), 1)
                self.panes["producer-one"].update(pane=PANE, agent_status="idle")
                rejected_tool(self.projects / "project" / f"{unit_session('producer-one')}.jsonl", tool)
                for at in (failed + 61, failed + 180):
                    self.assertEqual(self.tick(at).returncode, 0)
                self.assertEqual(self.prompt_notices(), [])

    def test_a_question_that_stays_after_escape_tells_the_duty_holder(self) -> None:
        _ = self.question_producer("holder-producer", holder=True)
        _ = self.question_producer("producer-one")
        failed = self.stage_unrefused_question("producer-one")
        self.assertEqual(self.tick(failed).returncode, 0)
        # The Escape starts a new wait, so the earlier failure causes no notice.
        self.panes["producer-one"]["pane"] = CLAUDE_PROMPT_160
        for at in (failed + 59, failed + 60, failed + 119):
            self.assertEqual(self.tick(at).returncode, 0)
        self.assertEqual((len(self.priority_escapes()), self.prompt_notices()), (1, []))
        self.assertEqual(self.tick(failed + 120).returncode, 0)
        notice, = self.prompt_notices()
        self.assertTrue(notice["text"].endswith("Reason: Escape already sent."))

    def decisions(self, stderr: str) -> list[str]:
        return [line.removeprefix(stall_watch.FIRE_LOG_MARK) for line in stderr.splitlines()
                if line.startswith(stall_watch.FIRE_LOG_MARK)]

    def test_each_width_of_the_claude_prompt_is_read(self) -> None:
        for screen in (CLAUDE_PROMPT_160, CLAUDE_PROMPT_50, CLAUDE_PROMPT_24, CLAUDE_CREATE_PROMPT):
            with self.subTest(screen=screen):
                self.assertTrue(stall_watch.permission_screen(screen, claude=True))
        for footer in ("tab to amend · ctrl+x r to report\n unwanted prompt · esc to cancel",
                       "tab to amend · ctrl+x r to report unwanted prompt\n · esc to\n cancel",
                       "Esc to cancel · Tab to amend", "Esc to cancel · Tab to amend · ctrl+e to explain",
                       "? for help · ESC TO CANCEL"):
            with self.subTest(footer=footer):
                self.assertTrue(stall_watch.permission_screen(CLAUDE_PROMPT_160.replace(CLAUDE_FOOTER, footer), claude=True))
        for footer in ("tab to amend", "The dialog closes · esc to cancel", "Press esc to cancel the turn"):
            with self.subTest(footer=footer):
                self.assertFalse(stall_watch.permission_screen(CLAUDE_PROMPT_160.replace(CLAUDE_FOOTER, footer), claude=True))

    def test_a_border_with_a_session_name_is_no_text_below_the_prompt(self) -> None:
        # A border closes the pane. It can hold the name of the session.
        two_options = CLAUDE_CREATE_PROMPT.replace("Yes, and switch to accept edits (auto-approve file edits and common"
                                                   + " file commands) for this session (shift+tab)\n   3. ", "")
        wrapped = two_options.replace(CLAUDE_FOOTER, "tab to amend · ctrl+x r to report\n unwanted prompt · esc to cancel")
        for border in ("─" * 80, "─" * 65 + " producer-one ─", "─── unit one ─"):
            for screen in (two_options, wrapped, CLAUDE_PROMPT_160):
                with self.subTest(border=border, screen=screen):
                    self.assertTrue(stall_watch.permission_screen(screen + border, claude=True))
                    self.assertEqual(stall_watch.read_permission(f"{screen}{border}\n Real text.\n", claude=True),
                                     stall_watch.PermissionRead((), "unknown text stands below the prompt"))
        name = "─" * 20 + " Password ─"
        for text in ("producer-one", "─ producer-one", "─── producer-one", "producer-one ───", "─── Press y to delete ───",
                     f"{name}\n │          │\n{'─' * 30}", f"{name}\n{name}"):
            with self.subTest(text=text):
                self.assertFalse(stall_watch.permission_screen(two_options + text, claude=True))
        self.assertFalse(stall_watch.permission_screen(two_options.replace(CLAUDE_FOOTER, f"{name}\n {CLAUDE_FOOTER}"), claude=True))
        codex = "Would you like to run the following command?\n  ls\n› 1. Yes, just this once\n  2. No, continue without running it"
        self.assertTrue(stall_watch.permission_screen(codex, claude=False))
        self.assertFalse(stall_watch.permission_screen(f"{codex}\n\n{name}", claude=False))
        _ = self.stage_priority_prompt(command="git push")
        self.panes["unit-one"].update(pane=two_options + "─" * 68 + " unit-one ─")
        logged = self.decisions(self.tick(START + self.priority_delay()).stderr)
        self.assertEqual(logged, ["unit-one: permission prompt: Escape sent"])

    def test_a_current_claude_prompt_is_refused_and_each_decision_is_logged_once(self) -> None:
        path = self.stage_priority_prompt(command="git push")
        self.panes["unit-one"].update(pane=CLAUDE_PROMPT_50)
        at = START + self.priority_delay()
        self.assertEqual(self.decisions(self.tick(at - 1).stderr), [])
        self.assertEqual(self.decisions(self.tick(at).stderr), ["unit-one: permission prompt: Escape sent"])
        self.assertEqual(len(self.priority_escapes()), 1)
        self.assertEqual(self.decisions(self.tick(at + 1).stderr), [])
        self.assertEqual(self.decisions(self.tick(at + 2).stderr), [])
        rejected_tool(path)
        self.panes["unit-one"].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.decisions(self.tick(at + 3).stderr),
                         ["unit-one: permission prompt: refused: the session has the notice"])
        self.assertEqual(len(self.permission_refusals()), 1)

    def test_an_unread_prompt_gets_no_escape_and_a_reason_without_its_command(self) -> None:
        _ = self.stage_priority_prompt(command="git push")
        at = START + self.priority_delay()
        unknown = "hold q for the other choices"
        for index, (pane, reason) in enumerate((
            (CLAUDE_PROMPT_160.replace(CLAUDE_FOOTER, unknown), f"the last line of the prompt is unknown: {unknown}"),
            (CLAUDE_PROMPT_160 + "\n That is the prompt that git push shows.\n", "unknown text stands below the prompt"),
            (CLAUDE_PROMPT_160.replace(CLAUDE_FOOTER, "It shows git push.\n\n ❯ "), "unknown text stands below the prompt"),
            (CLAUDE_PROMPT_160.replace("   3. Yes, and", " git push"), "the options of the prompt are unknown"),
        )):
            with self.subTest(reason=reason, index=index):
                self.panes["unit-one"].update(pane=pane)
                logged = self.decisions(self.tick(at + index).stderr)
                self.assertEqual(self.priority_escapes(), [])
                self.assertEqual(logged, [] if index == 2 else [f"unit-one: permission prompt: not refused: {reason}"])
                saved = stall_watch.saved_prompt(self.prompt_state())
                assert saved is not None
                self.assertEqual(saved.get("last_skip"), reason)

    def test_permission_refusal_retries_the_notice_after_the_prompt_closes(self) -> None:
        path = self.stage_priority_prompt(command="git push")
        self.assertEqual(self.tick(START).returncode, 0)
        _ = self.fail_file.write_text(json.dumps([f"session:{unit_session('unit-one')}"]))
        at = START + self.priority_delay()
        self.assertEqual(self.tick(at).returncode, 0)
        self.assertEqual(self.permission_refusals(), [])
        rejected_tool(path)
        self.panes["unit-one"].update(pane=PANE, agent_status="idle")
        result = self.tick(at + 1)
        self.assertIn("permission-refused", result.stderr)
        self.assertEqual(len(self.priority_escapes()), 1)
        _ = self.fail_file.write_text("[]")
        self.assertEqual(self.tick(at + 2).returncode, 0)
        self.assertEqual(self.tick(at + 3).returncode, 0)
        first, retry = self.permission_refusals()
        self.assertEqual(first, retry)
        self.assertEqual(len(self.priority_escapes()), 1)

    def test_permission_refusal_records_the_screen_when_escape_was_already_sent(self) -> None:
        _ = self.stage_priority_prompt(command="git push")
        at = START + self.priority_delay()
        self.assertEqual(self.tick(at).returncode, 0)
        result = self.tick(at + 1)
        self.assertIn("unit-one: permission refusal: Escape already sent", result.stderr)
        saved = stall_watch.saved_prompt(self.prompt_state())
        assert saved is not None
        self.assertEqual((saved.get("last_skip"), saved.get("last_skip_at")), ("Escape already sent", at + 1))
        self.assertIn("git push", saved.get("last_screen", ""))
        self.assertEqual(len(self.priority_escapes()), 1)

    def test_codex_permission_menu_requires_approval_and_refusal_choices(self) -> None:
        question = "Would you like to run the following command?"
        menu = f"{question}\n  git push\n› 1. Yes, just this once\n  2. No, continue without running it"
        self.assertTrue(stall_watch.permission_screen(menu, claude=False))
        self.assertFalse(stall_watch.permission_screen(menu, claude=True))
        self.assertFalse(stall_watch.permission_screen(menu.rsplit("\n", 1)[0], claude=False))
        self.assertFalse(stall_watch.permission_screen(menu + "\nEnter a token", claude=False))
        self.assertTrue(stall_watch.permission_screen(menu + "\n[Esc] Cancel", claude=False))
        self.assertFalse(stall_watch.permission_screen(menu + "\n› Next prompt\n[Esc] Cancel", claude=False))
        patch_menu = ("Would you like to make the following edits?\n  fixture.py\n"
                      + "› 1. Yes, proceed (y)\n  2. Yes, and don't ask again for these files\n"
                      + "  3. No, and tell Codex what to do differently\nPress enter to confirm or esc to cancel")
        self.assertTrue(stall_watch.permission_screen(patch_menu, claude=False))

    def test_codex_permission_grant_menu_uses_the_installed_labels(self) -> None:
        menu = ("Would you like to grant these permissions?\n"
                + "  Requested permissions: read `fixture.py`\n"
                + "› 1. Yes, grant these permissions for this turn (y)\n"
                + "  2. Yes, grant for this turn with strict auto review (r)\n"
                + "  3. Yes, grant these permissions for this session\n"
                + "  4. No, continue without permissions\n"
                + "Press enter to confirm or esc to cancel")
        self.assertTrue(stall_watch.permission_screen(menu, claude=False))
        self.assertFalse(stall_watch.permission_screen(menu.split("  4.", 1)[0], claude=False))

    def test_codex_approval_ids_distinguish_identical_dialogs(self) -> None:
        session = unit_session("unit-one")
        home = Path(self.environment["CODEX_HOME"]) / "sessions"
        home.mkdir(parents=True)
        transcript = home / f"rollout-fixture-{session}.jsonl"
        prompt_path = self.root / "codex.prompt.json"

        def observe(approval: str, at: float) -> stall_watch.PromptWait:
            record = {"type": "event_msg", "timestamp": datetime.fromtimestamp(at, ZoneInfo("UTC")).isoformat(),
                      "payload": {"type": "exec_approval_request", "call_id": "same-tool", "approval_id": approval}}
            with transcript.open("a") as file:
                _ = file.write(json.dumps(record) + "\n")
            call = stall_watch.codex_pending_tool(session, transcript)
            assert call is not None
            self.assertEqual((call.id, call.approval_id), ("same-tool", approval))
            return stall_watch.read_prompt(prompt_path, at, session, "codex", at, call, screen="same-screen")

        first = observe("approval-1", START)
        first["escaped"] = True
        stall_watch.save_prompt(prompt_path, first)
        second = observe("approval-2", START + 1)
        self.assertEqual((second["tool"], second["since"]), ("approval-2", START + 1))
        self.assertFalse(second.get("escaped"))

    def test_codex_changed_dialog_without_an_approval_id_starts_a_new_attempt(self) -> None:
        path = self.root / "codex.prompt.json"
        session = unit_session("unit-one")
        call = stall_watch.PendingTool("same-tool", "Codex approval", {}, START)
        first = stall_watch.read_prompt(path, START, session, "codex", START, call, screen="first", claude=False)
        first["escaped"] = True
        stall_watch.save_prompt(path, first)
        same = stall_watch.read_prompt(path, START + 1, session, "codex", START + 1, call, screen="first", claude=False)
        self.assertTrue(same.get("escaped"))
        new = stall_watch.read_prompt(path, START + 2, session, "codex", START + 2, call, screen="second", claude=False)
        self.assertFalse(new.get("escaped"))
        self.assertEqual((new["tool"], new.get("screen"), new["since"]), ("same-tool", "second", START + 2))
        stall_watch.save_prompt(path, new)
        next_tick = stall_watch.read_prompt(path, START + 3, session, "codex", START + 3, call, screen="second",
                                           claude=False)
        self.assertEqual(next_tick["since"], START + 2)

    def test_changed_codex_dialog_waits_the_full_delay_after_alert_retirement(self) -> None:
        watch = self.watches["unit-one"]
        session = unit_session("unit-one")
        call = stall_watch.PendingTool("same-tool", "Codex approval", {}, START)
        menu = ("Would you like to run the following command?\n  {command}\n"
                + "› 1. Yes, proceed\n  2. No, continue without running it\n")
        pending: list[stall_watch.Delivery] = []
        observed = START + 300
        deadline = time.monotonic() + 5
        limits = stall_watch.SenderLimits(2, 1)
        place = herdr.HerdrPlace("agents", "w1:p1")

        def queue(command: str, at: float) -> None:
            stall_watch.queue_prompt(watch, stall_watch.NoPromptRecipient(), menu.format(command=command),
                                     session, at, at, ZoneInfo("UTC"), 60, 120, pending,
                                     place=place, pid=0, deadline=deadline, claude=False, alerts=False)

        with (mock.patch.object(stall_watch, "codex_pending_tool", return_value=call),
              mock.patch.object(stall_watch, "refuse_permission_prompt", return_value=True) as refuse):
            queue("git status", START)
            previous = stall_watch.saved_prompt(watch.prompt_path)
            assert previous is not None
            previous["alerted"] = previous["escaped"] = True
            stall_watch.save_prompt(watch.prompt_path, previous)

            queue("git diff", observed)
            retire, = pending
            self.assertEqual(retire.kind, "retire")
            with redirect_stderr(io.StringIO()):
                stall_watch.send_all([retire._replace(command=[sys.executable, "-c", "raise SystemExit(1)"])],
                                     observed, limits=limits)
            pending.clear()
            queue("git diff", observed + 20)
            retire, = pending
            stall_watch.send_all([retire._replace(command=[sys.executable, "-c", "pass"])],
                                 observed + 20, limits=limits)
            pending.clear()

            new = stall_watch.saved_prompt(watch.prompt_path)
            assert new is not None
            self.assertEqual((new["created"], new["since"], new["alerted"]), (observed, observed, False))
            self.assertFalse(new.get("escaped"))
            queue("git diff", observed + 179)
            refuse.assert_not_called()
            queue("git diff", observed + 180)
            refuse.assert_called_once()

    def test_codex_refusal_result_matches_the_approval_and_precedes_execution(self) -> None:
        transcript = self.root / "codex.jsonl"
        call = {"type": "function_call", "call_id": "call"}
        first = {"type": "exec_approval_request", "call_id": "call", "approval_id": "first"}
        second = {**first, "approval_id": "second"}
        result = {"type": "exec_command_end", "call_id": "call", "status": "declined", "exit_code": -1}
        begin = {"type": "exec_command_begin", "call_id": "call"}
        verdict = stall_watch.TopPriorityResult
        for events, wanted, expected in (
            ((call, first, result, second), "second", None),
            ((call, first, second, result), "first", verdict.OTHER),
            ((call, first, second, result), "second", verdict.REFUSED),
            ((call, first, begin, second, result), "second", verdict.OTHER),
        ):
            with self.subTest(wanted=wanted, events=events):
                _ = transcript.write_text("".join(json.dumps({"payload": event}) + "\n" for event in events))
                self.assertIs(stall_watch.codex_permission_result(transcript, "call", wanted), expected)

    def test_codex_patch_refusal_requires_a_structured_decline_before_apply(self) -> None:
        transcript = self.root / "codex.jsonl"
        call = {"type": "custom_tool_call", "call_id": "edit"}
        approval = {"type": "apply_patch_approval_request", "call_id": "edit"}
        decline = {"type": "patch_apply_end", "call_id": "edit", "status": "declined", "success": False}
        completed = {"type": "item_completed", "item": {"type": "file_change", "id": "edit", "status": "declined"}}
        verdict = stall_watch.TopPriorityResult
        for events, expected in (
            ((decline,), verdict.REFUSED),
            ((completed,), verdict.REFUSED),
            (({**decline, "call_id": "other"},), None),
            (({**decline, "status": "failed"},), verdict.OTHER),
            (({**decline, "success": True},), verdict.OTHER),
            (({"type": "patch_apply_begin", "call_id": "edit"}, decline), verdict.OTHER),
        ):
            with self.subTest(events=events):
                _ = transcript.write_text("".join(json.dumps({"payload": event}) + "\n"
                                                  for event in (call, approval, *events)))
                self.assertIs(stall_watch.codex_permission_result(transcript, "edit", ""), expected)

    def test_permission_refusal_rejects_a_different_visible_dialog(self) -> None:
        for index, command in enumerate(("git push", TOP_PRIORITY_COMMAND)):
            with self.subTest(command=command):
                at = START + index * (self.priority_delay() + 3)
                _ = self.stage_priority_prompt(command=command, at=at, tool=f"toolu_{index}")
                with mock.patch.object(stall_watch, "visible_permission", return_value=BASH_PROMPT):
                    result = self.tick(at + self.priority_delay())
                self.assertIn("the permission prompt changed before the key press", result.stderr)
                self.assertEqual(self.priority_escapes(), [])
                self.assertEqual(self.permission_refusals(), [])
                self.assertEqual(self.priority_messages(), [])

    def test_permission_refusal_refuses_an_edit_to_token_py(self) -> None:
        path = self.stage_priority_prompt(command="git push")
        self.panes["unit-one"]["pane"] = EDIT_PROMPT.replace("panes.py", "token.py")
        _ = path.write_text(tool_call("Edit", {"file_path": "/tmp/token.py"}, START, "toolu_priority"))
        at = START + self.priority_delay()
        self.assertEqual(self.tick(at).returncode, 0)
        self.assertEqual(len(self.priority_escapes()), 1)
        rejected_tool(path)
        self.assertEqual(self.tick(at + 1).returncode, 0)
        self.assertEqual(self.permission_refusals(), [])
        self.panes["unit-one"].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(at + 2).returncode, 0)
        self.assertEqual(len(self.permission_refusals()), 1)

    def test_producer_priority_credential_skip_saves_the_reason_without_the_field(self) -> None:
        _ = self.unit("priority-producer")
        _ = fixture_member("producer", name="priority-producer", runtime_id=unit_session("priority-producer"))
        _ = self.stage_priority_prompt("priority-producer")
        at = START + self.priority_delay()
        self.assertEqual(self.tick(at - 1).returncode, 0)
        path, = (self.state / "top-priority").glob("*.json")
        self.assertIn("last_screen", stall_watch.read_top_priority_attempt(path))
        self.panes["priority-producer"]["pane"] = "Enter your GitHub token: fixture-token-value\n[Esc] Cancel"
        result = self.tick(at)
        self.assertIn("stall-watch: priority-producer: top priority prompt: pane shows a credential prompt", result.stderr)
        path, = (self.state / "top-priority").glob("*.json")
        saved = stall_watch.read_top_priority_attempt(path)
        self.assertEqual((saved.get("last_skip"), saved.get("last_skip_at")),
                         ("pane shows a credential prompt", at))
        self.assertNotIn("last_screen", saved)
        self.assertNotIn("fixture-token-value", path.read_text())
        self.assertEqual(self.priority_escapes(), [])

    def test_permission_refusal_sends_no_keys_to_credential_prompts(self) -> None:
        _ = self.stage_priority_prompt(command="git push")
        dialog = str(self.panes["unit-one"]["pane"])
        for index, question in enumerate(("Enter passphrase for key '/tmp/id':", "[sudo] password for agent:",
                                          "Paste your token:", "API token: fixture-input")):
            with self.subTest(question=question):
                self.panes["unit-one"]["pane"] = (dialog.replace(" ❯ 1.", question + "\n ❯ 1.") if index == 0
                                                  else dialog + question + "\n[Esc] Cancel")
                result = self.tick(START + self.priority_delay() + index)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("pane shows a credential prompt", result.stderr)
                saved = stall_watch.saved_prompt(self.prompt_state())
                assert saved is not None
                self.assertEqual(saved.get("last_skip_at"), START + self.priority_delay() + index)
                self.assertEqual(saved.get("last_skip"), "pane shows a credential prompt")
                self.assertNotIn("last_screen", saved)
                self.assertEqual(self.priority_escapes(), [])
                self.assertEqual(self.permission_refusals(), [])

    def test_a_credential_prompt_after_escape_logs_no_new_decision(self) -> None:
        for index, (command, subject) in enumerate((("git push", "permission"), (TOP_PRIORITY_COMMAND, "top priority"))):
            with self.subTest(command=command):
                at = START + index * (self.priority_delay() + 2)
                _ = self.stage_priority_prompt(command=command, at=at, tool=f"toolu_escaped_{index}")
                at += self.priority_delay()
                self.assertEqual(self.decisions(self.tick(at).stderr), [f"unit-one: {subject} prompt: Escape sent"])
                self.panes["unit-one"]["pane"] = "Paste your token:\n[Esc] Cancel"
                result = self.tick(at + 1)
                self.assertIn("pane shows a credential prompt", result.stderr)
                self.assertEqual(self.decisions(result.stderr), [])

    def test_permission_refusal_rechecks_for_a_credential_prompt(self) -> None:
        _ = self.stage_priority_prompt(command="git push")
        dialog = str(self.panes["unit-one"]["pane"])
        visible = dialog + "Password: fixture-value\ncontinued-value\n[Esc] Cancel\n"
        with mock.patch.object(stall_watch, "visible_permission", return_value=visible):
            result = self.tick(START + self.priority_delay())
        self.assertIn("the permission prompt changed before the key press", result.stderr)
        self.assertIn("pane shows a credential prompt", result.stderr)
        saved = stall_watch.saved_prompt(self.prompt_state())
        assert saved is not None
        self.assertNotIn("last_screen", saved)
        self.assertNotIn("fixture-value", self.prompt_state().read_text())
        self.assertNotIn("continued-value", self.prompt_state().read_text())
        self.assertEqual(self.priority_escapes(), [])
        self.assertEqual(self.permission_refusals(), [])

    def test_wrapped_bash_command_matches_the_visible_dialog(self) -> None:
        for index, command in enumerate(("git push origin target", TOP_PRIORITY_COMMAND)):
            with self.subTest(command=command):
                at = START + index * (self.priority_delay() + 1)
                _ = self.stage_priority_prompt(command=command, at=at, tool=f"toolu_wrapped_{index}")
                joined_pane = str(self.panes["unit-one"]["pane"])
                wrapped = joined_pane.replace(command, command[:10] + "\n   " + command[10:])

                def read(place: unit_lookup.Place, lines: int, *, joined: bool, ansi: bool = False,
                         deadline: float) -> str:
                    if lines == stall_watch.PROMPT_LINES and not joined:
                        return wrapped
                    return read_place(place, lines, joined=joined, ansi=ansi, deadline=deadline)

                with (mock.patch.object(stall_watch, "read_place", side_effect=read),
                      mock.patch.object(stall_watch, "visible_permission", return_value=wrapped)):
                    result = self.tick(at + self.priority_delay())
                self.assertEqual((result.returncode, warnings(result.stderr)), (0, ""))
                self.assertEqual(len(self.priority_escapes()), index + 1)

    def test_wrapped_bash_approval_choice_is_part_of_the_menu(self) -> None:
        _ = self.stage_priority_prompt()
        pane = str(self.panes["unit-one"]["pane"]).replace(
            "   2. No\n", "   2. Yes, and do not ask again for\n      this command\n   3. No\n")
        self.assertTrue(stall_watch.permission_screen(pane, claude=True))
        self.assertFalse(stall_watch.permission_screen(pane + "❯ Continue\n", claude=True))
        self.assertFalse(stall_watch.permission_screen(pane + "\n      Other input\n", claude=True))
        self.assertFalse(stall_watch.permission_screen(pane + "[Esc] Cancel\n      Other input\n", claude=True))
        self.panes["unit-one"]["pane"] = pane
        result = self.tick(START + self.priority_delay())
        self.assertEqual((result.returncode, warnings(result.stderr)), (0, ""))
        self.assertEqual(len(self.priority_escapes()), 1)

    def test_top_priority_attempt_keeps_only_the_latest_skip_and_screen(self) -> None:
        self.states["unit-one"] = "run-finished"
        name = "priority-producer"
        _ = self.unit(name)
        _ = fixture_member("producer", name=name, runtime_id=unit_session(name))
        _ = self.stage_priority_prompt(name)
        at = START + self.priority_delay()
        valid = str(self.panes[name]["pane"])
        wrong = ("\x1b[2molder pane line\x1b[22m\n" * stall_watch.PROMPT_LINES
                 + "\x1b[1mBash command\x1b[22m\n incomplete prompt\n")
        self.panes[name].update(pane=wrong, agent_status="blocked")
        result = self.tick(at)
        self.assertEqual(result.returncode, 0)
        self.assertIn("Bash prompt layout missing", result.stderr)
        self.assertEqual(self.decisions(result.stderr),
                         [f"{name}: top priority prompt: not refused: Bash prompt layout missing"])
        path, = (self.state / "top-priority").glob("*.json")
        saved = stall_watch.read_top_priority_attempt(path)
        self.assertEqual(saved.get("last_skip", ""), "Bash prompt layout missing")
        self.assertEqual(saved.get("last_skip_at"), at)
        self.assertNotIn("last_screen", saved)

        self.panes[name].update(pane=PANE, agent_status="working")
        result = self.tick(at + 1)
        self.assertIn("producer pane is not blocked", result.stderr)
        self.assertEqual(self.decisions(result.stderr), [])
        saved = stall_watch.read_top_priority_attempt(path)
        self.assertEqual((saved.get("last_skip", ""), saved.get("last_skip_at")), ("producer pane is not blocked", at + 1))

        self.panes[name].update(pane=wrong, agent_status="blocked")
        self.assertEqual(self.decisions(self.tick(at + 2).stderr), [])

        self.panes[name].update(pane=valid, agent_status="blocked")
        with mock.patch.object(herdr, "check_target", return_value=False):
            result = self.tick(at + 3)
        self.assertIn("would send keys to an unproved target", result.stderr)
        saved = stall_watch.read_top_priority_attempt(path)
        self.assertIn("would send keys to an unproved target", saved.get("last_skip", ""))
        self.assertEqual(saved.get("last_skip_at"), at + 3)
        self.assertEqual(self.priority_escapes(), [])

    def test_top_priority_refusal_rechecks_the_prompt_before_pressing_escape(self) -> None:
        _ = self.stage_priority_prompt()
        def read(place: unit_lookup.Place, lines: int, *, joined: bool, ansi: bool = False, deadline: float) -> str:
            if lines == stall_watch.PROMPT_LINES:
                return BASH_PROMPT
            return read_place(place, lines, joined=joined, ansi=ansi, deadline=deadline)

        with mock.patch.object(stall_watch, "read_place", side_effect=read):
            result = self.tick(START + self.priority_delay())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("the permission prompt changed before the key press", result.stderr)
        path, = (self.state / "top-priority").glob("*.json")
        saved = stall_watch.read_top_priority_attempt(path)
        self.assertNotIn("last_screen", saved)
        self.assertIn("screen does not match", saved.get("last_skip", ""))
        self.assertEqual(self.priority_escapes(), [])
        self.assertEqual(self.sent(), [])

    def test_top_priority_refusal_requires_the_displayed_command(self) -> None:
        transcript = self.stage_priority_prompt()
        description = "Set the top priority item"
        _ = transcript.write_text(tool_call("Bash", {"command": TOP_PRIORITY_COMMAND, "description": description},
                                           START, "toolu_priority"))
        question = "\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"
        at = START + self.priority_delay()
        for unrelated in (f"   git status\n   Inspect before {TOP_PRIORITY_COMMAND}\n",
                          f"   {TOP_PRIORITY_COMMAND.replace('--id L1', '--id L2')}\n   {description}\n"):
            with self.subTest(unrelated=unrelated):
                self.panes["unit-one"].update(pane=f" Bash command\n\n{unrelated}{question}")
                self.assertEqual(self.tick(at).returncode, 0)
                self.assertEqual(self.priority_escapes(), [])
                self.assertEqual(self.sent(), [])
        self.panes["unit-one"].update(
            pane=f" Bash command\n\n   \x1b[2m{description}\x1b[22m\n   {TOP_PRIORITY_COMMAND}\n{question}")
        self.assertEqual(self.tick(at).returncode, 0)
        self.assertEqual(len(self.priority_escapes()), 1)
        self.assertEqual(self.priority_messages(), [])

    def test_top_priority_refusal_rejects_the_command_in_the_description(self) -> None:
        transcript = self.stage_priority_prompt()
        description = "git status"
        _ = transcript.write_text(tool_call("Bash", {"command": TOP_PRIORITY_COMMAND, "description": description},
                                           START, "toolu_priority"))
        question = "\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"
        at = START + self.priority_delay()
        faint = f"\x1b[2m{TOP_PRIORITY_COMMAND}\x1b[22m"
        for first, second in ((faint, description), (description, faint)):
            with self.subTest(first=first):
                self.panes["unit-one"].update(pane=f" Bash command\n\n   {first}\n   {second}\n{question}")
                self.assertEqual(self.tick(at).returncode, 0)
                self.assertEqual(self.priority_escapes(), [])
                self.assertEqual(self.priority_messages(), [])
        self.panes["unit-one"].update(
            pane=f" Bash command\n\n   \x1b[2m{description}\x1b[22m\n   {TOP_PRIORITY_COMMAND}\n{question}")
        self.assertEqual(self.tick(at).returncode, 0)
        self.assertEqual(len(self.priority_escapes()), 1)

    def test_top_priority_refusal_ignores_both_lines_of_the_auto_deny_banner(self) -> None:
        _ = self.stage_priority_prompt(auto=True)
        pane = self.panes["unit-one"]
        pane["pane"] = str(pane["pane"]).replace("an unattended session.\n", "an\n   unattended session.\n")
        self.assertEqual(self.tick(START + self.priority_delay()).returncode, 0)
        self.assertEqual(len(self.priority_escapes()), 1)
        self.assertEqual(self.priority_messages(), [])

    def test_top_priority_refusal_reads_the_auto_mode_rule_and_countdown(self) -> None:
        command = ("~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py "
                   + 'top-priority --id L2919 --user-words "Make this repair our priority."')
        self.assertEqual(len(command), 135)
        description = "Set the top priority item"
        rule = "Bash(*the_list.py top-priority*--id*)"
        reason = f"   Rule \x1b[1m{rule}\x1b[22m from user settings overrides auto mode.\n"
        hint = "   \x1b[2m/permissions to let auto mode decide\x1b[22m\n"
        banner = ("   ⚠ Claude Code will automatically block this request in 0:41, "
                  + "to avoid holding up an unattended session\n")
        self.states["unit-one"] = "run-finished"
        name = "priority-producer"
        _ = self.unit(name)
        _ = fixture_member("producer", name=name, runtime_id=unit_session(name))
        for index, countdown in enumerate(("", banner)):
            with self.subTest(countdown=bool(countdown)):
                at = START + index * self.priority_delay()
                tool = f"toolu_auto_{index}"
                path = self.stage_priority_prompt(name, command=command, at=at, tool=tool)
                _ = path.write_text(tool_call("Bash", {"command": command, "description": description}, at, tool))
                self.panes[name].update(pane=(
                    f" Bash command\n\n   \x1b[2m{description}\x1b[22m\n   {command}\n\n"
                    + reason + hint + countdown + "\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"))
                self.assertFalse(stall_watch.top_priority_screen(str(self.panes[name]["pane"]), "git status",
                                                                 has_description=True))
                self.assertEqual(self.tick(at + self.priority_delay()).returncode, 0)
                self.assertEqual(len(self.priority_escapes()), index + 1)

    def test_top_priority_refusal_checks_both_new_bash_prompt_layouts(self) -> None:
        description = "Change the top priority item"
        faint = f"\x1b[2m{description}\x1b[22m"
        layouts = (
            ("Do you want to proceed?", " Bash command (unsandboxed)\n\n   {command}\n\n"
             + " Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"),
            ("Run command", f"╭──────────────────╮\n│ Run command      │\n│ {faint}          │\n"
             + "│ {command}        │\n│ ❯ 1. Yes         │\n│   2. No          │\n╰──────────────────╯\n"),
            ("Run command · unsandboxed", " Run command · unsandboxed\n\n   {command}\n\n ❯ 1. Yes\n   2. No\n"),
        )
        for index, (anchor, layout) in enumerate(layouts):
            with self.subTest(anchor=anchor):
                tool = f"toolu_priority_{index}"
                transcript = self.stage_priority_prompt(tool=tool)
                if anchor == "Run command":
                    _ = transcript.write_text(tool_call(
                        "Bash", {"command": TOP_PRIORITY_COMMAND, "description": description}, START, tool))
                at = START + self.priority_delay() + index
                wrong_command = TOP_PRIORITY_COMMAND.replace("--id L1", "--id L2")
                self.panes["unit-one"].update(pane=layout.format(command=wrong_command), agent_status="working")
                self.assertEqual(self.tick(at).returncode, 0)
                self.assertEqual(len(self.priority_escapes()), index)
                self.assertEqual(self.priority_messages(), [])

                self.panes["unit-one"].update(pane=layout.format(command=TOP_PRIORITY_COMMAND))
                with mock.patch.object(herdr, "check_target", wraps=herdr.check_target) as target:
                    result = self.tick(at)
                self.assertEqual((result.returncode, warnings(result.stderr)), (0, ""))
                target.assert_called_once()
                self.assertEqual(target.call_args.args, (unit_session("unit-one"),))
                self.assertEqual(target.call_args.kwargs["text"], anchor)
                self.assertEqual(len(self.priority_escapes()), index + 1)
                self.assertEqual(self.priority_messages(), [])

    def test_top_priority_refusal_reads_the_command_between_two_rules(self) -> None:
        transcript = self.stage_priority_prompt()
        _ = transcript.write_text(tool_call("Bash", {"command": TOP_PRIORITY_COMMAND, "description": "Push the branch"},
                                           START, "toolu_priority"))
        at = START + self.priority_delay()
        wrong = TOP_PRIORITY_COMMAND.replace("--id L1", "--id L2")
        cut = 40
        for index, (command, escapes) in enumerate((("git push", 0), (wrong, 0), (TOP_PRIORITY_COMMAND, 1))):
            with self.subTest(command=command):
                shown = f"{command[:cut]}\n │ {command[cut:]}" if command != "git push" else command
                self.panes["unit-one"].update(pane=CLAUDE_PROMPT_50.replace("│ git push", f"│ {shown}"))
                self.assertEqual(self.tick(at + index).returncode, 0)
                self.assertEqual(len(self.priority_escapes()), escapes)

    def test_top_priority_refusal_matches_a_continued_command_on_screen(self) -> None:
        continued = TOP_PRIORITY_COMMAND.replace(" --id ", " \\\n  --id ")
        _ = self.stage_priority_prompt(command=continued)
        self.assertEqual(self.tick(START + self.priority_delay()).returncode, 0)
        self.assertEqual(len(self.priority_escapes()), 1)
        self.assertEqual(self.priority_messages(), [])

    def test_top_priority_refusal_retries_from_the_record_saved_before_escape(self) -> None:
        path = self.stage_priority_prompt()
        at = START + self.priority_delay()
        session = unit_session("unit-one")
        send_keys = herdr.Herdr._send_keys  # pyright: ignore[reportPrivateUsage]

        def check_record(client: herdr.Herdr, pane: str, *keys: str) -> None:
            record, = (self.state / "top-priority").glob("*.json")
            saved = stall_watch.read_top_priority_attempt(record)
            self.assertFalse(saved["refused"])
            self.assertFalse(saved["escaped"])
            self.assertEqual((saved["session"], saved["tool"], saved["command"]),
                             (session, "toolu_priority", TOP_PRIORITY_COMMAND))
            send_keys(client, pane, *keys)

        _ = self.fail_file.write_text(json.dumps([f"session:{session}", "user"]))
        with mock.patch.object(herdr.Herdr, "_send_keys", autospec=True, side_effect=check_record):
            self.assertEqual(self.tick(at).returncode, 0)
        record, = (self.state / "top-priority").glob("*.json")
        self.assertTrue(stall_watch.read_top_priority_attempt(record)["escaped"])
        self.assertEqual(self.priority_messages(), [])
        rejected_tool(path)
        self.panes["unit-one"].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(at + 1).returncode, 0)
        self.assertTrue(stall_watch.read_top_priority_attempt(record)["refused"])
        original = self.priority_messages()
        self.assertEqual(len(original), 2)
        _ = self.fail_file.write_text("[]")
        with mock.patch.object(stall_watch, "top_priority_result", side_effect=OSError("transcript unreadable")) as read:
            self.assertEqual(self.tick(at + 60).returncode, 0)
            read.assert_not_called()
        self.assertEqual(self.priority_messages(), original + original)
        self.assertEqual(len(self.priority_escapes()), 1)

    def test_top_priority_attempt_needs_refusal_proof_after_a_crash(self) -> None:
        transcript = self.stage_priority_prompt()
        at = START + self.priority_delay()
        with (mock.patch.object(herdr.Herdr, "_send_keys", side_effect=RuntimeError("watcher stopped")),
              self.assertRaisesRegex(RuntimeError, "watcher stopped")):
            _ = self.tick(at)
        record, = (self.state / "top-priority").glob("*.json")
        self.assertFalse(stall_watch.read_top_priority_attempt(record)["refused"])
        self.assertFalse(stall_watch.read_top_priority_attempt(record)["escaped"])
        self.panes["unit-one"].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(at + 1).returncode, 0)
        self.assertEqual(self.priority_messages(), [])
        old = cast(dict[str, object], json.loads(record.read_text()))
        _ = old.pop("escaped")
        dialog = {"mux": "agents", "pane": "w1:p1", "screen": "old-dialog"}
        _ = record.write_text(json.dumps({**old, "refused": True, "result_seen": True, "dialog": dialog}) + "\n")
        rejected_tool(transcript)
        self.assertEqual(self.tick(at + 2).returncode, 0)
        self.assertFalse(record.exists())
        self.assertEqual(self.priority_escapes(), [])
        self.assertEqual(self.priority_messages(), [])

    def test_top_priority_escape_precedes_the_urgent_caller_delivery(self) -> None:
        from scripts.message import send
        from scripts.message.test_send import SendTests

        path = self.stage_priority_prompt()
        arguments: list[str] = []

        def after_escape(argv: list[str]) -> None:
            self.assertEqual(len(self.priority_escapes()), 1)
            arguments.extend(argv)

        self.priority_delivery_hook = after_escape
        at = START + self.priority_delay()
        result = self.tick(at)
        self.assertEqual((result.returncode, warnings(result.stderr)), (0, ""))
        self.assertEqual(arguments, [])
        rejected_tool(path)
        self.panes["unit-one"].update(pane=PANE, agent_status="idle")
        self.assertEqual(self.tick(at + 1).returncode, 0)
        session = unit_session("unit-one")
        self.assertEqual(arguments[arguments.index("--to") + 1], f"session:{session}")
        self.assertIn("--urgent", arguments)
        expected = (f"stall-watch refused your top priority change ({TOP_PRIORITY_COMMAND}). "
                    + "An agent can change a top priority item only while nate is present to answer the permission prompt. "
                    + "Do not run it again by yourself. Run it again only on the order of nate, when he is present. "
                    + "Go on with your other work.")
        self.assertEqual(arguments[arguments.index("--text") + 1], expected)
        fixture = SendTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.session(session, "unit-one", listen=True)
        with redirect_stdout(io.StringIO()) as output:
            code = send.main([*arguments, "--here"])
        self.assertEqual(code, 0, output.getvalue())
        next_prompt, = fixture.relayed
        self.assertEqual(next_prompt.to, f"uds:{fixture.root / (session + '.sock')}")
        self.assertTrue(next_prompt.urgent)
        self.assertIn(expected, send.agent_text(next_prompt, via_relay=True))

    def check_showrunner_prompt(self, row: staff.StaffRow, *, parent_address: str = "") -> None:
        _ = self.watch_settings(prompt_grace_seconds="120")
        self.panes[row.name].update(agent_status="idle", pane=EDIT_PROMPT)
        for offset in (0, 59, 60, 179, 180, 240):
            with self.subTest(seconds=offset):
                result = self.tick(START + offset)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"inspected showrunner {row.name}: permission prompt", result.stdout)
                notices = self.prompt_notices()
                self.assertEqual([item["to"] for item in notices],
                                 [parent_address] if parent_address and offset >= 60 else [])
                self.assertEqual([item["to"] for item in self.prompt_followups()],
                                 ["user"] if offset >= 180 else [])
        if parent_address:
            self.assertIn(f"Showrunner {row.name} waits at a permission prompt", self.prompt_notices()[0]["text"])
        self.assertEqual(self.last_alert_values()["unit"], row.name)
        self.assertEqual(self.prompt_followups()[0]["key"], host_prompt_key(row.id))
        case = cast(dict[str, object], json.loads((self.root / "state/message/rca/261006-1.json").read_text()))
        self.assertEqual((case["session"], case["kind"], case["alert_key"]),
                         (row.name, "prompt", host_prompt_key(row.id)))

    def test_child_showrunner_prompt_tells_parent_and_alerts_user_after_grace(self) -> None:
        row = self.showrunner_pane("builds", parent="showrunner")
        parent = showrunner_relationship("showrunner")
        self.check_showrunner_prompt(row, parent_address=f"staff:{parent.id}")

    def test_top_level_showrunner_prompt_alerts_user_after_grace(self) -> None:
        row = self.showrunner_pane("builds")
        self.check_showrunner_prompt(row)

    def test_cleared_showrunner_prompt_retires_its_key(self) -> None:
        row = self.showrunner_pane("builds")
        self.panes[row.name]["pane"] = EDIT_PROMPT
        for offset in (0, 60):
            result = self.tick(START + offset)
            self.assertEqual(result.returncode, 0, result.stderr)
        key = host_prompt_key(row.id)
        path = self.state / f"{row.id}.prompt.json"
        self.assertEqual([item["key"] for item in self.prompt_followups()], [key])
        self.assertTrue(path.exists())
        self.panes[row.name]["pane"] = PANE
        result = self.tick(START + 120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.prompt_followups()[1:], [{**RETIRE, "key": key}])
        self.assertFalse(path.exists())

    def test_scrolled_showrunner_pane_keeps_its_alert_while_its_call_waits(self) -> None:
        row = self.showrunner_pane("builds")
        transcript = self.projects / "project" / f"{row.current_session}.jsonl"
        call = tool_call("Bash", {"command": "pwd"}, START - 120)
        _ = transcript.write_text(call)
        self.panes[row.name]["pane"] = OUTSIDE_PROMPT
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        key = host_prompt_key(row.id)
        self.assertEqual([item["key"] for item in self.prompt_followups()], [key])
        self.panes[row.name].update(pane=SCROLLED_VIEW, agent_status="done")
        result = self.tick(START + 60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"inspected showrunner {row.name}: permission prompt", result.stdout)
        self.assertEqual([item["key"] for item in self.prompt_followups()], [key])
        _ = transcript.write_text(call + tool_result())
        result = self.tick(START + 120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.prompt_followups()[1:], [{**RETIRE, "key": key}])

    def test_wrapped_showrunner_prompt_alerts_and_retires_when_it_clears(self) -> None:
        row = self.showrunner_pane("builds")
        _ = staff.set_doc(row.id, staff.WrappedDoc(local_machine(), self.root / "builds-wrapped.md"))
        self.panes[row.name]["pane"] = EDIT_PROMPT
        for offset in (0, 60):
            result = self.tick(START + offset)
            self.assertEqual(result.returncode, 0, result.stderr)
        key = host_prompt_key(row.id)
        self.assertEqual([item["key"] for item in self.prompt_followups()], [key])
        self.panes[row.name]["pane"] = PANE
        result = self.tick(START + 120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.prompt_followups()[1:], [{**RETIRE, "key": key}])
        self.assertFalse((self.state / f"{row.id}.prompt.json").exists())

    def test_showrunner_retirement_write_error_does_not_skip_unit_discovery(self) -> None:
        row = fixture_member("showrunner", name="builds")
        self.state.mkdir()
        path = self.state / f"{row.id}.prompt.json"
        stall_watch.save_prompt(path, stall_watch.PromptWait(
            session_id=row.current_session, created=START - 60, key=host_prompt_key(row.id),
            since=START - 60, alerted=True, tool="", retiring=False))
        before = path.read_bytes()
        save_prompt = stall_watch.save_prompt

        def fail_showrunner_save(target: Path, prompt: stall_watch.PromptWait) -> None:
            if target == path:
                raise PermissionError("fixture cannot write the retirement")
            save_prompt(target, prompt)

        with mock.patch.object(stall_watch, "save_prompt", fail_showrunner_save):
            result = self.tick(START)
        self.assertIn("showrunner builds: retire prompt: fixture cannot write the retirement", result.stderr)
        self.assertIn("inspected showrunner/unit-one: fresh", result.stdout)
        self.assertEqual(path.read_bytes(), before)

    def test_unit_and_showrunner_with_same_name_and_command_open_separate_cases(self) -> None:
        showrunner = self.showrunner_pane("builds")
        unit = unit_membership("showrunner", "unit-one")
        _ = staff.rename(unit.id, showrunner.name)
        self.states["unit-one"] = "running"
        command = "cat note.txt"
        for name in ("unit-one", showrunner.name):
            self.panes[name]["pane"] = BASH_PROMPT
            transcript = self.projects / "project" / f"{unit_session(name)}.jsonl"
            _ = transcript.write_text(tool_call("Bash", {"command": command}, START - 60))
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        cases = [cast(dict[str, object], json.loads(path.read_text()))
                 for path in (self.root / "state/message/rca").glob("*.json")]
        self.assertCountEqual([(case["session"], case["commands"], case["alert_key"], case.get("showrunner_id"))
                               for case in cases],
                              [("builds", [command], host_prompt_key(unit.id), None),
                               ("builds", [command], host_prompt_key(showrunner.id), showrunner.id)])

    def test_delayed_retirement_on_one_host_preserves_the_other_hosts_alerts(self) -> None:
        row = self.showrunner_pane("builds")
        self.states["unit-one"] = "running"
        for name in ("unit-one", row.name):
            self.panes[name]["pane"] = EDIT_PROMPT
        for host, offset in (("host-a", 0), ("host-b", 120)):
            with (mock.patch.object(self, "state", self.root / host),
                  mock.patch.object(stall_watch, "machine_name", return_value=host)):
                for seconds in (offset, offset + 60):
                    result = self.tick(START + seconds)
                    self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.prompt_followups()), 4)
        host_b_tags = {pushover.push_tag(item["key"]) for item in self.prompt_followups()[2:]}
        self.assertEqual(len(host_b_tags), 2)
        for name in ("unit-one", row.name):
            self.panes[name]["pane"] = PANE
        with (mock.patch.object(self, "state", self.root / "host-a"),
              mock.patch.object(stall_watch, "machine_name", return_value="host-a")):
            result = self.tick(START + 240)
            self.assertEqual(result.returncode, 0, result.stderr)
        active_tags: set[str] = set()
        for item in self.prompt_followups():
            tag = pushover.push_tag(item["key"])
            if item.get("command") == "retire":
                active_tags.discard(tag)
            else:
                active_tags.add(tag)
        self.assertEqual(len(self.prompt_followups()), 6)
        self.assertEqual(active_tags, host_b_tags)

    def test_idle_showrunner_without_prompt_gets_no_alert_or_bump(self) -> None:
        row = self.showrunner_pane("builds")
        for offset in (0, 600):
            with self.subTest(seconds=offset):
                result = self.tick(START + offset)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"inspected showrunner {row.name}: no permission prompt", result.stdout)
        self.assertEqual(self.sent(), [])
        self.assertFalse((self.state / f"{row.id}.json").exists())
        self.assertFalse((self.state / f"{row.id}.prompt.json").exists())

    def alerted_at_a_prompt(self) -> None:
        """A zero-grace fixture tells the owner and alerts at the same threshold."""
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        self.tell_prompt_owner(START + 60)
        self.assertEqual(self.tick(START + 60).returncode, 0)
        self.assertEqual([item["key"] for item in self.prompt_followups()], [PROMPT_KEY])

    def test_a_failed_retire_is_sent_again_next_tick_and_no_new_alert_goes(self) -> None:
        self.alerted_at_a_prompt()
        _ = self.fail_file.write_text('["retire"]')
        self.panes["unit-one"].update(agent_status="idle", pane=PANE)
        failed = self.tick(START + 120)
        self.assertIn("stall-watch: retire:", failed.stderr)
        self.assertTrue(self.prompt_state().exists())
        # Blocked again while the retire still fails: the retire is sent again, and no alert.
        self.panes["unit-one"]["agent_status"] = "blocked"
        _ = self.tick(START + 180)
        _ = self.fail_file.write_text("[]")
        self.assertEqual(self.tick(START + 240).returncode, 0)
        self.assertEqual(self.prompt_followups()[1:], [RETIRE, RETIRE, RETIRE])
        self.assertFalse(self.prompt_state().exists())
        self.assertEqual(len(self.prompt_notices()), 1)

    def test_an_auto_denied_prompt_after_its_alert_retires_the_alert(self) -> None:
        self.alerted_at_a_prompt()
        self.panes["unit-one"]["pane"] = AUTO_DENY_PROMPT
        self.assertEqual(self.tick(START + 120).returncode, 0)
        self.assertEqual(self.prompt_followups()[1:], [RETIRE])
        self.assertFalse(self.prompt_state().exists())
        self.assertEqual(len(self.prompt_notices()), 1)

    def test_a_finished_run_keeps_its_prompt_alert_until_the_prompt_clears(self) -> None:
        self.alerted_at_a_prompt()
        self.states["unit-one"] = "run-finished"
        self.assertEqual(self.tick(START + 120).returncode, 0)
        self.assertEqual(self.prompt_followups()[1:], [])
        self.assertTrue(self.prompt_state().exists())

        self.panes["unit-one"].update(agent_status="idle", pane=PANE)
        self.assertEqual(self.tick(START + 180).returncode, 0)
        self.assertEqual(self.prompt_followups()[1:], [RETIRE])
        self.assertFalse(self.prompt_state().exists())
        self.assertEqual(len(self.prompt_notices()), 1)

    def test_a_stopped_owner_without_a_pane_retires_its_saved_prompt_alert(self) -> None:
        _ = copy_config_file_fixture(SCRIPT.parents[2] / "config/machines.conf", self.root / "machines.conf")
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        parent = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        row = fixture_member("test_unit", name=f"{prefix}-unit", parent=parent.id)
        started = datetime.fromtimestamp(START - 180, ZoneInfo("UTC"))
        row = staff.publish_owner(row, row.current_session, "claude", local_machine(), started_at=started)
        _ = staff.set_hold(row.id, staff.Exited(started.isoformat(), prefix, "fixture stop"))
        self.state.mkdir(exist_ok=True)
        with mock.patch.object(stall_watch, "STATE_DIR", self.state):
            watch = stall_watch.watched_staff_unit(parent.name, row.name, row)
        stall_watch.save_prompt(watch.prompt_path, stall_watch.PromptWait(
            session_id=row.current_session, created=START - 150, key=watch.prompt_key,
            since=START - 150, alerted=True, tool="tool", retiring=False))
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.prompt_followups(), [{**RETIRE, "key": watch.prompt_key}])
        self.assertFalse(watch.prompt_path.exists())

    def test_a_prompt_that_never_alerted_sends_no_retire(self) -> None:
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        self.assertTrue(self.prompt_state().exists())
        self.panes["unit-one"].update(agent_status="idle", pane=PANE)
        self.assertEqual(self.tick(START + 30).returncode, 0)
        self.assertEqual(self.sent(), [])
        self.assertFalse(self.prompt_state().exists())

    def test_a_sent_prompt_alert_opens_one_rca_case_and_its_owner_is_reminded_once(self) -> None:
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        _ = transcript.write_text(tool_call("Bash", DELETE_CALL, START - 60))
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = OUTSIDE_PROMPT
        # A failed alert opens no case; the alert sent on the next tick opens one.
        _ = self.fail_file.write_text('["user"]')
        self.tell_prompt_owner(START)
        self.assertEqual(self.owner_messages(), [])
        _ = self.fail_file.write_text("[]")
        result = self.tick(START + 60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rca: opened 261006-1", result.stdout)
        case = cast(dict[str, object], json.loads((self.root / "state/message/rca/261006-1.json").read_text()))
        self.assertEqual((case["session"], case["production"], case["kind"], case["status"], case["commands"],
                          case["transcript"]),
                         ("unit-one", "showrunner", "prompt", "open", [DELETE_CALL["command"]], str(transcript)))
        # The case keeps when the wait began (the pending call's time), and the alert's sender and key,
        # which `rca.py fixed` retires it by.
        self.assertEqual((case["stopped"], case["alert_source"], case["alert_key"], case["waits"]),
                         (datetime.fromtimestamp(START - 60, ZoneInfo("UTC")).isoformat(), "stall-watch",
                          PROMPT_KEY, ""))
        owner = self.owner_messages()
        self.assertEqual([(item["to"], item["from"], item["key"]) for item in owner],
                         [(f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}", "rca", "rca-261006-1")])
        self.assertIn(DELETE_CALL["command"], owner[0]["text"])
        self.assertIn("rca.py start 261006-1 --owner", owner[0]["text"])
        # The same prompt opens nothing more; 30 minutes after the case opened its owner gets one reminder.
        _ = self.tick(START + 120)
        _ = self.tick(START + 60 + 1799)
        self.assertEqual(len(self.owner_messages()), 1)
        _ = self.tick(START + 60 + 1800)
        _ = self.tick(START + 60 + 1900)
        self.assertEqual([item["key"] for item in self.owner_messages()], ["rca-261006-1", "rca-261006-1-remind"])

    def test_a_pending_case_retries_without_resending_the_delivered_prompt_alert(self) -> None:
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        _ = transcript.write_text(tool_call("Bash", DELETE_CALL, START - 60))
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        with mock.patch.object(rca, "save", side_effect=OSError("case disk unavailable")):
            failed = self.tick(START)
        self.assertIn("rca: no case opened: OSError: case disk unavailable", failed.stderr)
        prompt = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
        self.assertTrue(prompt["alerted"])
        self.assertIn("case_pending", prompt)
        self.assertEqual(self.owner_messages(), [])
        result = self.tick(START + 120)
        self.assertIn("rca: opened 261006-1", result.stdout)
        prompt = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
        self.assertTrue(prompt["alerted"])
        self.assertNotIn("case_pending", prompt)
        case = self.root / "state/message/rca/261006-1.json"
        self.assertTrue(case.exists())
        saved = cast(dict[str, object], json.loads(case.read_text()))
        self.assertEqual(saved["commands"], [DELETE_CALL["command"]])
        self.assertEqual(saved["transcript"], str(transcript))
        _ = self.tick(START + 180)
        self.assertEqual([item["key"] for item in self.prompt_followups()], [PROMPT_KEY])
        self.assertEqual([item["key"] for item in self.owner_messages()], ["rca-261006-1"])
        self.assertEqual(len(self.prompt_notices()), 1)

    def test_a_cleared_prompt_retires_its_alert_and_keeps_retrying_its_pending_case(self) -> None:
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        with mock.patch.object(rca, "save", side_effect=OSError("case disk unavailable")):
            failed = self.tick(START + 60)
            self.assertIn("rca: no case opened: OSError: case disk unavailable", failed.stderr)
            prompt = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
            self.assertTrue(prompt["alerted"])
            self.assertIn("case_pending", prompt)
            self.assertEqual(self.owner_messages(), [])
            self.panes["unit-one"].update(agent_status="idle", pane=PANE)
            cleared = self.tick(START + 120)
        self.assertIn("rca: no case opened: OSError: case disk unavailable", cleared.stderr)
        self.assertEqual(self.prompt_followups()[1:], [RETIRE])
        self.assertFalse(self.prompt_state().exists())
        pending = list(self.state.glob("*.case.json"))
        self.assertEqual(len(pending), 1)
        prompt = cast(stall_watch.PromptWait, json.loads(pending[0].read_text()))
        self.assertTrue(prompt["retiring"])
        self.assertIn("case_pending", prompt)
        self.assertEqual(self.owner_messages(), [])
        result = self.tick(START + 180)
        self.assertIn("rca: opened 261006-1", result.stdout)
        self.assertTrue((self.root / "state/message/rca/261006-1.json").exists())
        self.assertFalse(self.prompt_state().exists())
        self.assertFalse(pending[0].exists())
        _ = self.tick(START + 240)
        self.assertEqual(self.prompt_followups()[1:], [RETIRE])
        self.assertEqual([item["key"] for item in self.owner_messages()], ["rca-261006-1"])
        self.assertEqual(len(self.prompt_notices()), 1)

    def test_a_retired_alerts_pending_case_does_not_delay_a_new_prompt_alert(self) -> None:
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        with mock.patch.object(rca, "save", side_effect=OSError("case disk unavailable")):
            failed = self.tick(START + 60)
            self.assertIn("rca: no case opened: OSError: case disk unavailable", failed.stderr)
            self.panes["unit-one"].update(agent_status="idle", pane=PANE)
            _ = self.tick(START + 120)
            self.assertEqual(self.prompt_followups()[1:], [RETIRE])
            self.assertFalse(self.prompt_state().exists())
            old_cases = list(self.state.glob("*.case.json"))
            self.assertEqual(len(old_cases), 1)
            transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
            _ = transcript.write_text(tool_call("Bash", DELETE_CALL, START + 180))
            self.panes["unit-one"]["agent_status"] = "blocked"
            self.panes["unit-one"]["pane"] = BASH_PROMPT
            _ = self.tick(START + 180)
            _ = self.tick(START + 180 + stall_watch.prompt_alert_seconds() - 1)
            self.assertEqual(self.prompt_followups()[1:], [RETIRE])
            self.tell_prompt_owner(START + 180 + stall_watch.prompt_alert_seconds())
            retry = self.tick(START + 180 + stall_watch.prompt_alert_seconds())
        self.assertIn("rca: no case opened: OSError: case disk unavailable", retry.stderr)
        self.assertEqual([item["key"] for item in self.prompt_followups()], [PROMPT_KEY, PROMPT_KEY, PROMPT_KEY])
        self.assertEqual(self.prompt_followups()[1], RETIRE)
        self.assertEqual(self.prompt_followups()[2]["text-id"], "stall_watch.permission_prompt")
        self.assertTrue(old_cases[0].exists())
        current = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
        self.assertTrue(current["alerted"])
        self.assertFalse(current["retiring"])
        self.assertIn("case_pending", current)
        self.assertEqual(self.owner_messages(), [])
        result = self.tick(START + 300)
        self.assertIn("rca: opened", result.stdout)
        self.assertFalse(old_cases[0].exists())
        self.assertEqual(list(self.state.glob("*.case.json")), [])
        current = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
        self.assertTrue(current["alerted"])
        self.assertNotIn("case_pending", current)
        _ = self.tick(START + 360)
        self.assertEqual([item["key"] for item in self.prompt_followups()], [PROMPT_KEY, PROMPT_KEY, PROMPT_KEY])
        self.assertEqual(len(self.owner_messages()), 2)
        self.assertEqual(len(self.prompt_notices()), 2)

    def test_a_helpers_pending_bash_call_names_its_command_cut_to_90_characters(self) -> None:
        from scripts.production import stall_watch
        from scripts.notify import push_texts
        helpers = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee" / "subagents"
        helpers.mkdir(parents=True)
        _ = (self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl").write_text(
            tool_call("Bash", {"command": "ls"}, START - 600) + tool_result())
        _ = (helpers / "agent-a1.jsonl").write_text(tool_call("Bash", {"command": "git status"}, START - 300, "toolu_a"))
        _ = (helpers / "agent-a2.jsonl").write_text(tool_call(
            "Bash", {"command": "cargo build -p cargo-handler", "description": "Build the handler crate"}, START - 60, "toolu_b"))
        with mock.patch.object(stall_watch, "PROJECTS_DIR", self.projects):
            pending = stall_watch.pending_tool("204f532d-a97a-59e7-a6a7-caf86af3f5ee")
        assert pending is not None
        self.assertEqual(pending.id, "toolu_b")
        # The command, never the description.
        self.assertEqual(stall_watch.prompt_request(BASH_PROMPT, pending), "run cargo build -p cargo-handler")
        long = stall_watch.PendingTool("x", "Bash", {"command": "echo " + "y" * 120}, START)
        self.assertEqual(stall_watch.prompt_request("", long), "run echo " + "y" * 84 + "…")
        for unit, title in (("handler", "handler is stuck at a permission prompt"),
                            ("cargo-handler", "cargo-handler stuck at a permission prompt"),
                            ("cargo-handler-worker", "cargo-handler-… stuck at a permission prompt")):
            with self.subTest(unit=unit):
                rendered = push_texts.render(stall_watch.PROMPT_TEXT_ID, unit=unit, machine="natedev",
                                             since="09:01 AST", request="run cargo build -p cargo-handler")
                self.assertEqual(rendered.title, title)
                self.assertLessEqual(len(rendered.title), 44)
                self.assertEqual(rendered.body, "It asks to run cargo build -p cargo-handler.")
                self.assertEqual(rendered.message, f"Session: {unit}\n"
                                 + f"Action: On natedev, open the {unit} herdr tab and answer its prompt\n"
                                 + "It asks to run cargo build -p cargo-handler.")


if __name__ == "__main__":
    _ = unittest.main()
