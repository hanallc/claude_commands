"""Test how Claude selects and prepares Code Mode."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.agents import code_mode
from scripts.lib import models_registry, registry_rows
from scripts.production import staff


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

    def test_invalid_json_makes_the_transcript_unavailable(self) -> None:
        _ = self.transcript.write_text('{"type":"repl-mode","replMode":true}\n{\n', encoding="utf-8")
        mode = code_mode.transcript_mode(self.transcript)
        assert isinstance(mode, code_mode.TranscriptUnavailable)
        self.assertIn("invalid JSON on line 2", mode.reason)

    def test_staff_code_mode_wins_over_the_saved_key_and_transcript(self) -> None:
        self.write_transcript({"type": "repl-mode", "replMode": False})
        row = staff.StaffRow(staff.StaffId("fixture-unit"), "unit", "fixture", staff.STAFF_ROOT,
                             current_session=staff.StaffId(self.session),
                             code_mode=staff.CodeMode(), home=staff.SessionHome(self.home))
        self.assertIsInstance(code_mode.resume_mode(row, self.session, {}), staff.CodeMode)
        self.assertIsInstance(code_mode.resume_mode(row, self.session, {code_mode.CODE_MODE_ENV: "0"}),
                              staff.CodeMode)

    def test_saved_code_mode_key_wins_over_the_transcript(self) -> None:
        for saved, enabled in (("1", False), ("0", True)):
            with self.subTest(saved=saved):
                self.write_transcript({"type": "repl-mode", "replMode": enabled})
                mode = code_mode.resume_mode(None, self.session, {code_mode.CODE_MODE_ENV: saved}, self.home)
                self.assertIsInstance(mode, staff.CodeMode if saved == "1" else staff.NoCodeMode)

    def test_unreadable_transcript_reports_one_anomaly_and_selects_normal_mode(self) -> None:
        self.write_transcript({"type": "repl-mode", "replMode": True})
        with (patch.object(code_mode, "transcript_lines", side_effect=PermissionError("fixture denied\nread")),
              redirect_stderr(io.StringIO()) as errors):
            mode = code_mode.resume_mode(None, self.session, {}, self.home)
        self.assertIsInstance(mode, staff.NoCodeMode)
        self.assertEqual(errors.getvalue().splitlines(),
                         [f"anomaly: {self.session}: Code Mode transcript {self.transcript}: fixture denied read"])

    def test_start_mode_reads_the_role_row_and_refuses_a_wrong_row(self) -> None:
        def configuration(text: str) -> models_registry.LaunchModelConfiguration:
            return models_registry.LaunchModelConfiguration(self.home / "models.conf", text, registry_rows.configuration_rows(text))

        rows = configuration("[code_mode]\nunit=true\nshowrunner=false\n")
        self.assertIsInstance(code_mode.start_mode("unit", rows), staff.CodeMode)
        self.assertIsInstance(code_mode.start_mode("showrunner", rows), staff.NoCodeMode)
        self.assertIsInstance(code_mode.start_mode("unit", configuration("")), staff.NoCodeMode)
        for row in ("unit=yes", "units=true"):
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, r"\[code_mode\] units?: use"):
                _ = code_mode.start_mode("unit", configuration(f"[code_mode]\n{row}\n"))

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
