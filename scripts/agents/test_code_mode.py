"""Test how Claude selects and prepares Code Mode."""
from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import time
import unittest
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from typing import cast, override
from unittest.mock import Mock, patch

from scripts.accounts import accounts
from scripts.agents import code_mode
from scripts.lib import file_lock, waits
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import staff


CODE_MODE_ENV = "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"
ACCEPTED = {
    "codeModeCaveatsAcceptedV1": True,
    "codeModeAutoModeCaveatAcceptedV1": True,
}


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

    def test_launch_environment_sets_and_removes_the_code_mode_key(self) -> None:
        environment = {"FIXTURE": "kept"}
        enabled = code_mode.launch_environment(staff.CodeMode(), environment)
        self.assertEqual(enabled, {**environment, code_mode.CODE_MODE_ENV: "1"})
        self.assertEqual(code_mode.launch_environment(staff.NoCodeMode(), enabled), environment)
        self.assertEqual(environment, {"FIXTURE": "kept"})
        self.assertEqual(enabled[code_mode.CODE_MODE_ENV], "1")

    def test_launch_form_keeps_the_name_and_limits_remote_control_to_normal_mode(self) -> None:
        self.assertEqual(code_mode.launch_form(staff.CodeMode(), "fixture", remote_control=True).arguments,
                         ["-n", "fixture"])
        self.assertEqual(code_mode.launch_form(staff.NoCodeMode(), "fixture", remote_control=True).arguments,
                         ["-n", "fixture", "--remote-control", "fixture"])

    def test_start_screen_keys_keep_other_account_settings(self) -> None:
        path = self.home / ".claude.json"
        other_settings = {"projects": {"fixture": {"hasTrustDialogAccepted": True}}}
        _ = path.write_text(json.dumps({**other_settings, "codeModeCaveatsAcceptedV1": False}), encoding="utf-8")
        _ = code_mode.ensure_start_screen_keys(path)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                         {**other_settings, "codeModeCaveatsAcceptedV1": True,
                          "codeModeAutoModeCaveatAcceptedV1": True})

    def test_launch_form_uses_the_staff_setting(self) -> None:
        cases: tuple[tuple[staff.Kind, staff.CodeMode | staff.NoCodeMode], ...] = (
            ("unit", staff.CodeMode()), ("showrunner", staff.CodeMode()),
            ("unit", staff.NoCodeMode()), ("showrunner", staff.NoCodeMode()),
        )
        for kind, mode in cases:
            with self.subTest(kind=kind, mode=mode):
                name = f"example-{kind}"
                row = staff.StaffRow(staff.StaffId(name), kind, name, staff.StaffRoot(),
                                     current_session=staff.StaffId(name),
                                     unit_type=staff.UnitDetails("direct") if kind == "unit" else staff.NotUnit(),
                                     code_mode=mode)
                form = code_mode.launch_form(row.code_mode, row.name)
                self.assertEqual(form.arguments[form.arguments.index("-n") + 1], name)
                if isinstance(mode, staff.CodeMode):
                    self.assertEqual(form.environment[CODE_MODE_ENV], "1")
                    self.assertNotIn("--remote-control", form.arguments)
                else:
                    self.assertNotIn(CODE_MODE_ENV, form.environment)
                    self.assertEqual(form.arguments[form.arguments.index("--remote-control") + 1], name)

    def test_transcript_mode_prefers_the_last_pin_and_uses_the_last_tool_without_a_pin(self) -> None:
        pin_on = {"type": "repl-mode", "replMode": True}
        pin_off = {"type": "repl-mode", "replMode": False}
        repl = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "REPL"}]}}
        read = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read"}]}}
        cases = (
            ("ordinary tools", (repl, read), staff.NoCodeMode()),
            ("last tool is REPL", (read, repl), staff.CodeMode()),
            ("pin on", (pin_off, pin_on, read), staff.CodeMode()),
            ("pin off", (pin_on, pin_off, repl), staff.NoCodeMode()),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "conversation.jsonl"
            for name, entries, expected in cases:
                with self.subTest(name=name):
                    _ = path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
                    self.assertEqual(code_mode.transcript_mode(path), expected)
            _ = path.write_text(json.dumps(pin_on) + "\ninvalid JSON\n")
            invalid = code_mode.transcript_mode(path)
            self.assertIsInstance(invalid, code_mode.TranscriptUnavailable)
            assert isinstance(invalid, code_mode.TranscriptUnavailable)
            self.assertEqual(invalid.path, path)
            self.assertIn("line 2", invalid.reason)

    def test_ensure_preserves_existing_settings_and_skips_a_rewrite(self) -> None:
        cases: tuple[tuple[Mapping[str, object], bool], ...] = (
            ({}, True), ({"codeModeCaveatsAcceptedV1": 1, "codeModeAutoModeCaveatAcceptedV1": False}, True),
            (ACCEPTED, False),
        )
        for existing, changes in cases:
            with self.subTest(existing=existing), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / ".claude.json"
                settings = {"projects": {"/fixture": {"hasTrustDialogAccepted": True}}, "other": [1, None]}
                _ = path.write_text(json.dumps({**settings, **existing}))
                path.chmod(0o644)
                before = path.stat()
                _ = code_mode.ensure_start_screen_keys(path)
                after = path.stat()
                result = cast(dict[str, object], json.loads(path.read_text()))
                self.assertEqual(result, {**settings, **ACCEPTED})
                for key in ACCEPTED:
                    self.assertIs(result[key], True)
                if changes:
                    self.assertEqual(stat.S_IMODE(after.st_mode), 0o600)
                    self.assertNotEqual(after.st_ino, before.st_ino)
                else:
                    self.assertEqual((after.st_mtime_ns, after.st_ino), (before.st_mtime_ns, before.st_ino))

    def test_ensure_reads_settings_after_the_held_lock_releases(self) -> None:
        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as threads:
            path = Path(directory) / ".claude.json"
            lock = path.with_name(path.name + ".lock")
            original = b'{"saved": "before"}'
            _ = path.write_bytes(original)
            lock.mkdir()
            contended = Event()
            mkdir = Path.mkdir

            def observe(folder: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False) -> None:
                try:
                    mkdir(folder, mode, parents, exist_ok)
                except FileExistsError:
                    if folder == lock:
                        contended.set()
                    raise

            def release() -> bytes:
                self.assertTrue(contended.wait(TEST_HANG_GUARD_SECS))
                before = path.read_bytes()
                _ = path.write_text('{"saved": "under the lock"}')
                lock.rmdir()
                return before

            released = threads.submit(release)
            with patch.object(Path, "mkdir", observe):
                _ = code_mode.ensure_start_screen_keys(path)
            self.assertEqual(released.result(timeout=TEST_HANG_GUARD_SECS), original)
            self.assertEqual(json.loads(path.read_text()), {"saved": "under the lock", **ACCEPTED})

    def test_concurrent_ensures_preserve_settings(self) -> None:
        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=6) as threads:
            path = Path(directory) / ".claude.json"
            initial = {"worktrees": {"one": [1, 2], "two": {"keep": "value"}}}
            _ = path.write_text(json.dumps(initial))
            start = Barrier(6, timeout=TEST_HANG_GUARD_SECS)

            def ensure() -> None:
                _ = start.wait()
                _ = code_mode.ensure_start_screen_keys(path)

            checks = [threads.submit(ensure) for _ in range(start.parties)]
            for check in checks:
                check.result(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(json.loads(path.read_text()), {**initial, **ACCEPTED})

    def test_ensure_refuses_a_lock_that_does_not_release(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".claude.json"
            original = b'{"saved": "value"}'
            _ = path.write_bytes(original)
            lock = path.with_name(path.name + ".lock")
            lock.mkdir()
            locked = lock.stat()
            limit = waits.read(waits.WaitKind.LOCK).seconds
            wall_now = time.time_ns()
            readings = iter((0.0, 0.0, limit))
            clock = SimpleNamespace(monotonic=lambda: next(readings), time_ns=lambda: wall_now, sleep=Mock())
            with (patch.object(file_lock, "time", clock),
                  self.assertRaises(code_mode.CodeModeRefused) as refusal):
                _ = code_mode.ensure_start_screen_keys(path)
            self.assertIn(directory, str(refusal.exception))
            self.assertIn("timed out waiting", str(refusal.exception))
            self.assertEqual(len(str(refusal.exception).splitlines()), 1)
            self.assertTrue(lock.is_dir())
            self.assertEqual(lock.stat().st_ino, locked.st_ino)
            self.assertEqual(path.read_bytes(), original)

    def test_keys_command_reports_each_account_and_continues_after_a_refusal(self) -> None:
        for scenario in ("write", "dry-run", "invalid settings", "read-back failure"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                (home / ".claude").mkdir()
                files = {"claude": home / ".claude.json"}
                for number in range(1, 8):
                    label = f"claude{number}"
                    files[label] = home / f".{label}" / ".claude.json"
                    files[label].parent.mkdir()
                refused = "claude3" if scenario in ("invalid settings", "read-back failure") else ""
                ready = "claude7"
                saved: dict[str, tuple[bytes, int, int]] = {}
                for label, path in files.items():
                    settings = {"saved": ["value"], **(ACCEPTED if label == ready else {})}
                    original = (b"invalid settings" if scenario == "invalid settings" and label == refused
                                else json.dumps(settings).encode())
                    _ = path.write_bytes(original)
                    saved[label] = original, path.stat().st_ino, path.stat().st_mtime_ns
                output = io.StringIO()
                ensure = code_mode.ensure_start_screen_keys

                def ensure_then_change(path: Path, *, dry_run: bool = False) -> code_mode.KeyStatus:
                    result = ensure(path, dry_run=dry_run)
                    if scenario == "read-back failure" and path == files[refused]:
                        _ = path.write_bytes(saved[refused][0])
                    return result

                with (patch.object(accounts, "accounts_home", return_value=home),
                      patch.dict(os.environ, {"HOME": str(home), "AGENT_NOTES_DIR": str(home / "notes")}),
                      patch.object(code_mode, "ensure_start_screen_keys", side_effect=ensure_then_change),
                      redirect_stdout(output), redirect_stderr(output)):
                    status = code_mode.main(["keys", *(["--dry-run"] if scenario == "dry-run" else [])])
                if refused:
                    self.assertNotEqual(status, 0, output.getvalue())
                else:
                    self.assertEqual(status, 0, output.getvalue())
                lines = output.getvalue().splitlines()
                writes = 0
                for label, path in files.items():
                    line, = [line for line in lines if str(path) in line]
                    if label != "claude":
                        self.assertIn(label, line)
                    if label == ready:
                        self.assertIn("already set", line)
                        self.assertEqual((path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns), saved[label])
                    elif scenario == "read-back failure" and label == refused:
                        self.assertIn("refused:", line)
                        self.assertIn("read back", line)
                        self.assertEqual(path.read_bytes(), saved[label][0])
                    elif scenario == "dry-run" or label == refused:
                        self.assertIn("refused:" if label == refused else "would write", line)
                        self.assertEqual((path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns), saved[label])
                    else:
                        self.assertIn("written", line)
                        self.assertEqual(json.loads(path.read_text()), {"saved": ["value"], **ACCEPTED})
                        writes += 1
                self.assertEqual(sum("read back: both keys true" in line for line in lines), writes)
