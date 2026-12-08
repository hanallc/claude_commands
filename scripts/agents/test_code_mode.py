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
from scripts.lib import file_lock, models_registry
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

    def test_role_mode_reads_the_registry_setting(self) -> None:
        path = self.home / "models.conf"
        _ = path.write_text(
            "[roles]\nunit.code_mode=true\nunit.cargo-liner.code_mode=false\nshowrunner.cargo-liner.code_mode=true\n",
            encoding="utf-8",
        )
        configuration = models_registry.launch_snapshot({"MODELS_CONFIG_FILE": str(path), "HOME": str(self.home)})
        self.assertEqual(code_mode.role_mode("unit", ("other",), configuration), staff.CodeMode())
        self.assertEqual(code_mode.role_mode("unit", ("cargo-liner",), configuration), staff.NoCodeMode())
        self.assertEqual(code_mode.role_mode("showrunner", ("cargo-liner",), configuration), staff.CodeMode())
        self.assertEqual(code_mode.role_mode("showrunner", ("demo",), configuration), staff.NoCodeMode())
        self.assertEqual(code_mode.role_mode("producer", ("demo",), configuration), staff.NoCodeMode())

    def test_installed_registry_without_roles_keeps_ordinary_starts(self) -> None:
        path = self.home / "models.conf"
        _ = path.write_text("[production.claude]\ndirector=opus:high\n", encoding="utf-8")
        configuration = models_registry.launch_snapshot({"MODELS_CONFIG_FILE": str(path), "HOME": str(self.home)})
        self.assertEqual(code_mode.role_mode("unit", ("demo",), configuration), staff.NoCodeMode())
        self.assertEqual(code_mode.role_mode("showrunner", ("demo",), configuration), staff.NoCodeMode())

    def test_unit_addresses_use_the_production_and_unit_names(self) -> None:
        path = self.home / "models.conf"
        _ = path.write_text("[roles]\nunit.code_mode=true\nunit.rails.code_mode=false\n"
                            + "unit.scenic/rails.code_mode=false\n", encoding="utf-8")
        configuration = models_registry.launch_snapshot({"MODELS_CONFIG_FILE": str(path), "HOME": str(self.home)})
        scenic = staff.StaffId("scenic")
        other = staff.StaffId("other")
        first = staff.StaffId("first")
        second = staff.StaffId("second")
        scenic_unit = staff.StaffRow(first, "unit", "rails", staff.ReportsTo(scenic), current_session=first)
        other_unit = staff.StaffRow(second, "unit", "rails", staff.ReportsTo(other), current_session=second)
        record = staff.StaffSnapshot((
            staff.StaffRow(scenic, "showrunner", "scenic", staff.STAFF_ROOT, current_session=scenic),
            staff.StaffRow(other, "showrunner", "other", staff.STAFF_ROOT, current_session=other),
            scenic_unit, other_unit,
        ))
        self.assertEqual(code_mode.member_mode(scenic_unit, record, configuration), staff.NoCodeMode())
        self.assertEqual(code_mode.member_mode(other_unit, record, configuration), staff.CodeMode())
        unique = staff.StaffSnapshot(tuple(row for row in record.rows if row != scenic_unit))
        self.assertEqual(code_mode.member_mode(other_unit, unique, configuration), staff.NoCodeMode())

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

    def test_conversation_mode_uses_the_launch_record(self) -> None:
        self.write_transcript({"type": "repl-mode", "replMode": False})
        row = staff.StaffRow(staff.StaffId("fixture-unit"), "unit", "fixture", staff.STAFF_ROOT,
                             current_session=staff.StaffId(self.session),
                             home=staff.SessionHome(self.home))
        self.assertIsInstance(code_mode.resume_mode(row, self.session, {}), staff.NoCodeMode)
        self.assertIsInstance(code_mode.resume_mode(row, self.session, {code_mode.CODE_MODE_ENV: "1"}),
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
            mode = code_mode.resume_mode(None, self.session, None, self.home)
        self.assertIsInstance(mode, staff.NoCodeMode)
        self.assertEqual(errors.getvalue().splitlines(),
                         [f"anomaly: {self.session}: Code Mode transcript {self.transcript}: fixture denied read"])

    def test_launch_environment_sets_and_removes_the_code_mode_key(self) -> None:
        environment = {"FIXTURE": "kept"}
        enabled = code_mode.launch_environment(staff.CodeMode(), environment)
        self.assertEqual(enabled, {**environment, code_mode.CODE_MODE_ENV: "1"})
        self.assertEqual(code_mode.launch_environment(staff.NoCodeMode(), enabled), environment)
        self.assertEqual(environment, {"FIXTURE": "kept"})
        self.assertEqual(enabled[code_mode.CODE_MODE_ENV], "1")

    def test_launch_form_keeps_the_name_and_limits_remote_control_to_normal_mode(self) -> None:
        self.assertEqual(code_mode.launch_form(staff.CodeMode(), "fixture", remote_control=True),
                         ["-n", "fixture"])
        self.assertEqual(code_mode.launch_form(staff.NoCodeMode(), "fixture", remote_control=True),
                         ["-n", "fixture", "--remote-control", "fixture"])

    def test_move_prepares_code_mode_without_waiting_for_the_settings_lock(self) -> None:
        path = self.home / ".claude.json"
        _ = path.write_text("{}")
        environment = {"CLAUDE_CONFIG_DIR": str(self.home), code_mode.CODE_MODE_ENV: "1"}
        with file_lock.claude_config_lock(path):
            code_mode.prepare_move(environment)
            self.assertEqual(path.read_text(), "{}")
        code_mode.prepare_move(environment)
        self.assertEqual(json.loads(path.read_text()), dict.fromkeys(code_mode.START_SCREEN_KEYS, True))

    def test_start_screen_keys_keep_other_account_settings(self) -> None:
        path = self.home / ".claude.json"
        other_settings = {"projects": {"fixture": {"hasTrustDialogAccepted": True}}}
        _ = path.write_text(json.dumps({**other_settings, "codeModeCaveatsAcceptedV1": False}), encoding="utf-8")
        code_mode.ensure_start_screen_keys(path)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                         {**other_settings, "codeModeCaveatsAcceptedV1": True,
                          "codeModeAutoModeCaveatAcceptedV1": True})
