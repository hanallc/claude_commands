"""Test how Claude selects and prepares Code Mode."""
from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.accounts import accounts
from scripts.agents import code_mode, member_launch, pane_record, remote, shutdown
from scripts.herdr import herdr
from scripts.lib import models_registry, registry_rows
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lib.test_models_registry import write_registry
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member
from scripts.whoami import account, agent_accounts


class CodeModeTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.home: Path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.session: str = "fixture-session"
        self.transcript: Path = self.home / "projects" / "fixture" / f"{self.session}.jsonl"
        self.transcript.parent.mkdir(parents=True)

    @override
    def setUp(self) -> None:
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.home),
        })))

    def write_transcript(self, *entries: dict[str, object]) -> None:
        _ = self.transcript.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")

    @staticmethod
    def configuration(text: str) -> models_registry.LaunchModelConfiguration:
        return models_registry.LaunchModelConfiguration(Path("models.conf"), text, registry_rows.configuration_rows(text))

    def test_the_setting_of_the_role_decides_which_conversation_needs_a_takeover(self) -> None:
        claude, codex = staff.SessionHome(self.home), staff.SessionHome(self.home / ".codex2")
        switch, keep = code_mode.CodeModeSwitch(self.transcript), code_mode.ResumeConversation.CURRENT
        marked = staff.CodeMode()
        cases: tuple[tuple[str, staff.Kind, str, bool, staff.SessionHome, staff.CodeMode | staff.NoCodeMode,
                           code_mode.CodeModeSwitch | code_mode.ResumeConversation], ...] = (
            ("no value", "unit", "", False, claude, staff.NoCodeMode(), switch),
            ("no value for a showrunner", "showrunner", "", False, claude, staff.NoCodeMode(), switch),
            ("true", "unit", "unit=true", False, claude, staff.NoCodeMode(), switch),
            ("already in Code Mode", "unit", "", True, claude, staff.NoCodeMode(), keep),
            ("left Code Mode", "showrunner", "", True, claude, staff.NoCodeMode(), switch),
            ("left Code Mode with a mark", "showrunner", "", True, claude, marked, switch),
            ("false", "unit", "unit=false", False, claude, staff.NoCodeMode(), keep),
            ("false for the other role", "unit", "showrunner=false", False, claude, staff.NoCodeMode(), switch),
            ("false with a mark", "unit", "unit=false", False, claude, marked, switch),
            ("codex", "unit", "", False, codex, staff.NoCodeMode(), keep),
            ("producer", "producer", "", False, claude, staff.NoCodeMode(), keep),
            ("session", "session", "", False, claude, staff.NoCodeMode(), keep),
        )
        for name, kind, setting, running, home, mark, expected in cases:
            with self.subTest(name=name), patch.object(models_registry, "optional_launch_snapshot",
                    return_value=self.configuration(f"[code_mode]\n{setting}\n")):
                self.write_transcript({"type": "repl-mode", "replMode": running, "left": name.startswith("left")})
                row = staff.StaffRow(staff.StaffId("fixture"), kind, "fixture", staff.STAFF_ROOT, home=home,
                                     current_session=staff.StaffId(self.session), code_mode=mark)
                self.assertEqual(code_mode.switch_for(row, home), expected)

    def test_an_unavailable_transcript_keeps_the_conversation_and_stops_no_start(self) -> None:
        row = staff.StaffRow(staff.StaffId("fixture"), "unit", "fixture", staff.STAFF_ROOT, home=staff.SessionHome(self.home),
                             current_session=staff.StaffId(self.session), code_mode=staff.CodeMode())
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(code_mode.switch_for(row, staff.SessionHome(self.home)), code_mode.ResumeConversation.CURRENT)
        self.assertEqual(errors.getvalue(), f"anomaly: {self.session}: Code Mode transcript: no transcript\n")

    def test_agents_resume_keeps_the_codex_conversation_of_a_marked_showrunner(self) -> None:
        from scripts.agents.test_stop_resume import StopResumeTests

        with ExitStack() as scope:
            case = set_up_fixture(scope.callback, StopResumeTests())
            home = staff.SessionHome(case.root / ".codex1")
            document = case.root / "production.md"
            _ = document.write_text("# alpha\n")
            _ = subprocess.run(["git", "init", "-q", str(case.root)], check=True, capture_output=True)
            native = case.entry["session_id"]
            row = fixture_member("showrunner", name="alpha", runtime_id=native,
                                 doc=staff.LiveDoc(remote.local_machine(), document))
            _ = staff.set_home(row.id, home)
            row = staff.set_code_mode(row.id)
            _ = write_registry(case.root / "configuration/models.conf",
                               {"roles": {"showrunner": "claude:opus:high"}}, update=True)
            entry = pane_record.launch("w1:p2", native, str(case.root), {"CODEX_HOME": str(home.path)},
                                       ["codex", "--model", "gpt-test", "-c", 'model_reasoning_effort="high"'], kind="codex")
            entry["name"] = "alpha"
            pane_record.save("agents", {"w1:p2": entry})
            live = herdr.LiveConversation("codex", (456,))
            with (patch.object(herdr, "read_conversation", side_effect=[herdr.StoppedConversation(), live, live]),
                  patch.object(account, "process_codex_home", return_value=account.ProcessCodexHome(home.path)),
                  patch.object(accounts, "codex_home_label", return_value="codex1"),
                  patch.object(agent_accounts, "codex_home_role_label", return_value="codex1"),
                  patch.object(herdr, "launch_prepared_agent", return_value=herdr.AgentLaunched(
                      "w1:p2", herdr.PromptSubmissionNotRequired())) as launch,
                  patch.object(case.client, "prompt")):
                with redirect_stderr(io.StringIO()) as errors:
                    status = shutdown.main(["resume", "alpha"])
                self.assertEqual(status, 0, errors.getvalue())
            launch.assert_called_once()
            self.assertEqual(launch.call_args.args[3], "codex")
            arguments = cast(list[str], launch.call_args.args[4])
            self.assertEqual(arguments[arguments.index("resume") + 1], native)
            configured = cast(member_launch.ConfiguredLaunch, launch.call_args.kwargs["configured"])
            self.assertEqual((configured.account.tool, configured.model), ("codex", "gpt-test"))
            self.assertNotIn(code_mode.CODE_MODE_ENV, cast(herdr.PreparedAgentEnvironment, launch.call_args.args[2]).env)
            self.assertEqual(staff.by_id(row.id), row)

    def test_last_mode_entry_wins_over_the_last_tool(self) -> None:
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                self.write_transcript(
                    {"type": "repl-mode", "replMode": not enabled},
                    {"type": "repl-mode", "replMode": enabled},
                    {"type": "assistant", "message": {"content": [
                        {"type": "tool_use", "name": "Read" if enabled else "REPL"},
                    ]}},
                )
                self.assertIsInstance(code_mode.transcript_mode(self.transcript),
                                      staff.CodeMode if enabled else staff.NoCodeMode)

    def test_a_conversation_that_left_code_mode_is_ordinary(self) -> None:
        self.write_transcript({"type": "repl-mode", "replMode": True}, {"type": "repl-mode", "replMode": True, "left": True})
        self.assertIsInstance(code_mode.transcript_mode(self.transcript), staff.NoCodeMode)

    def test_last_repl_tool_selects_code_mode_without_a_mode_entry(self) -> None:
        self.write_transcript({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Read"},
            {"type": "tool_use", "name": "REPL"},
            {"type": "text", "text": "fixture response"},
        ]}})
        self.assertIsInstance(code_mode.transcript_mode(self.transcript), staff.CodeMode)

    def test_no_mode_entry_or_final_repl_tool_selects_normal_mode(self) -> None:
        self.write_transcript()
        self.assertIsInstance(code_mode.transcript_mode(self.transcript), staff.NoCodeMode)
        self.write_transcript(
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "REPL"}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read"}]}},
        )
        self.assertIsInstance(code_mode.transcript_mode(self.transcript), staff.NoCodeMode)

    def test_an_incomplete_last_line_keeps_the_mode_of_the_conversation(self) -> None:
        _ = self.transcript.write_text('{"type":"repl-mode","replMode":true}\n{"type":"repl-mode","repl', encoding="utf-8")
        self.assertIsInstance(code_mode.transcript_mode(self.transcript), staff.CodeMode)

    def test_a_damaged_line_keeps_the_entries_around_it(self) -> None:
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                before = json.dumps({"type": "repl-mode", "replMode": not enabled})
                after = json.dumps({"type": "repl-mode", "replMode": enabled})
                _ = self.transcript.write_text(f'{before}\n{{"type":"assistant"{before}\n{after}\n', encoding="utf-8")
                self.assertIsInstance(code_mode.transcript_mode(self.transcript),
                                      staff.CodeMode if enabled else staff.NoCodeMode)

    def test_staff_code_mode_wins_over_the_saved_key_and_transcript(self) -> None:
        self.write_transcript({"type": "repl-mode", "replMode": False})
        row = staff.StaffRow(staff.StaffId("fixture-unit"), "unit", "fixture", staff.STAFF_ROOT,
                             current_session=staff.StaffId(self.session),
                             code_mode=staff.CodeMode(), home=staff.SessionHome(self.home))
        self.assertIsInstance(code_mode.resume_mode(row, self.session, {}), staff.CodeMode)
        self.assertIsInstance(code_mode.resume_mode(row, self.session, {code_mode.CODE_MODE_ENV: "0"}),
                              staff.CodeMode)

    def test_a_conversation_that_left_code_mode_starts_without_it(self) -> None:
        self.write_transcript({"type": "repl-mode", "replMode": True}, {"type": "repl-mode", "replMode": True, "left": True},
                              {"type": "user"})
        row = staff.StaffRow(staff.StaffId("fixture-unit"), "unit", "fixture", staff.STAFF_ROOT,
                             current_session=staff.StaffId(self.session),
                             code_mode=staff.CodeMode(), home=staff.SessionHome(self.home))
        self.assertIsInstance(code_mode.resume_mode(row, self.session, {}), staff.NoCodeMode)
        self.assertIsInstance(code_mode.resume_mode(None, self.session, {code_mode.CODE_MODE_ENV: "1"}, self.home),
                              staff.NoCodeMode)

    def test_an_unreadable_transcript_keeps_the_known_mode(self) -> None:
        self.write_transcript({"type": "repl-mode", "replMode": True})
        with (patch.object(code_mode, "transcript_lines_from_end", side_effect=PermissionError("fixture denied")),
              redirect_stderr(io.StringIO()) as errors):
            mode = code_mode.resume_mode(None, self.session, {code_mode.CODE_MODE_ENV: "1"}, self.home)
        self.assertIsInstance(mode, staff.CodeMode)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)

    def test_the_setting_of_the_role_never_changes_the_mode_of_a_kept_conversation(self) -> None:
        self.write_transcript({"type": "repl-mode", "replMode": False})
        row = staff.StaffRow(staff.StaffId("fixture-unit"), "unit", "fixture", staff.STAFF_ROOT,
                             current_session=staff.StaffId(self.session), home=staff.SessionHome(self.home))
        with patch.object(models_registry, "optional_launch_snapshot", return_value=self.configuration("")):
            self.assertIsInstance(code_mode.role_mode(row), staff.CodeMode)
            self.assertIsInstance(code_mode.resume_mode(row, self.session, {}), staff.NoCodeMode)

    def test_saved_code_mode_key_wins_over_the_transcript(self) -> None:
        for saved, enabled in (("1", False), ("0", True)):
            with self.subTest(saved=saved):
                self.write_transcript({"type": "repl-mode", "replMode": enabled})
                mode = code_mode.resume_mode(None, self.session, {code_mode.CODE_MODE_ENV: saved}, self.home)
                self.assertIsInstance(mode, staff.CodeMode if saved == "1" else staff.NoCodeMode)

    def test_unreadable_transcript_reports_one_anomaly_and_selects_normal_mode(self) -> None:
        self.write_transcript({"type": "repl-mode", "replMode": True})
        with (patch.object(code_mode, "transcript_lines_from_end", side_effect=PermissionError("fixture denied\nread")),
              redirect_stderr(io.StringIO()) as errors):
            mode = code_mode.resume_mode(None, self.session, {}, self.home)
        self.assertIsInstance(mode, staff.NoCodeMode)
        self.assertEqual(errors.getvalue().splitlines(),
                         [f"anomaly: {self.session}: Code Mode transcript {self.transcript}: fixture denied read"])

    def test_start_mode_reads_the_role_row_and_refuses_a_wrong_row(self) -> None:
        rows = self.configuration("[code_mode]\nunit=true\nshowrunner=false\n")
        self.assertIsInstance(code_mode.start_mode("unit", rows), staff.CodeMode)
        self.assertIsInstance(code_mode.start_mode("showrunner", rows), staff.NoCodeMode)
        for role in code_mode.START_ROLES:
            self.assertIsInstance(code_mode.start_mode(role, self.configuration("")), staff.CodeMode)
        for row in ("unit=yes", "units=true"):
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, r"\[code_mode\] units?: use"):
                _ = code_mode.start_mode("unit", self.configuration(f"[code_mode]\n{row}\n"))

    def test_launch_environment_sets_and_removes_the_code_mode_key(self) -> None:
        environment = {"FIXTURE": "kept"}
        enabled = code_mode.launch_environment(staff.CodeMode(), environment)
        self.assertEqual(enabled, {**environment, code_mode.CODE_MODE_ENV: "1"})
        self.assertEqual(code_mode.launch_environment(staff.NoCodeMode(), enabled), environment)
        self.assertEqual(environment, {"FIXTURE": "kept"})
        self.assertEqual(enabled[code_mode.CODE_MODE_ENV], "1")

    def test_code_mode_always_has_remote_control(self) -> None:
        for mode, requested, remote_control in ((staff.CodeMode(), True, True), (staff.CodeMode(), False, True),
                                                (staff.NoCodeMode(), True, True), (staff.NoCodeMode(), False, False)):
            with self.subTest(mode=mode, requested=requested):
                self.assertEqual(code_mode.launch_form(mode, "fixture", remote_control=requested),
                                 ["-n", "fixture", *(["--remote-control", "fixture"] if remote_control else [])])

    def test_start_screen_keys_keep_other_account_settings(self) -> None:
        path = self.home / ".claude.json"
        other_settings = {"projects": {"fixture": {"hasTrustDialogAccepted": True}}}
        _ = path.write_text(json.dumps({**other_settings, "codeModeCaveatsAcceptedV1": False}), encoding="utf-8")
        code_mode.ensure_start_screen_keys(path)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                         {**other_settings, "codeModeCaveatsAcceptedV1": True,
                          "codeModeAutoModeCaveatAcceptedV1": True})
