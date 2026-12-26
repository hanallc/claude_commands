#!/usr/bin/env python3
"""Tests for session-start-temp-root.py, run as Claude Code runs it: JSON on stdin."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import cast

from scripts.lib import file_lock, session_folder
from scripts.lint.memory_test_support import write_config_fixture

HOOK = Path(__file__).resolve().parent / "session-start-temp-root.py"


class SessionTempRootTests(unittest.TestCase):
    def run_hook(self, base: Path, payload: object, env_file: Path | None,
                 **extra: str) -> subprocess.CompletedProcess[str]:
        environment = {**os.environ, "SESSION_FORMER_ROOT": str(base / "former"),
                       "SESSION_TEMP_ROOT": str(base / "session")}
        for name in ("CLAUDE_ENV_FILE", "CLAUDE_SESSION_FOLDER"):
            _ = environment.pop(name, None)
        environment.update(extra)
        if env_file is not None:
            environment["CLAUDE_ENV_FILE"] = str(env_file)
        return subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), text=True, env=environment,
                              check=True, capture_output=True)

    def assert_told(self, result: subprocess.CompletedProcess[str], cause: str) -> None:
        text = f"This session has no folder for its temporary files: {cause}."
        self.assertEqual(json.loads(result.stdout), {"systemMessage": text, "hookSpecificOutput": {
            "hookEventName": "SessionStart", "additionalContext": text}})

    def assert_exported(self, env_file: Path, folder: Path) -> None:
        root = session_folder.temp_folder(folder)
        self.assertEqual(env_file.read_text(), f"export TMPDIR={root}\nexport CLAUDE_SESSION_FOLDER={folder.name}\n")
        shown = subprocess.run(["sh", "-c", f". {env_file}; printf %s \"$TMPDIR\""], capture_output=True,
                               text=True, check=True).stdout
        self.assertEqual(shown, str(root))

    def test_without_the_session_root_the_hook_tells_the_fault_and_makes_no_folder(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            env_file = base / "env.sh"
            for source in ("startup", "resume"):
                with self.subTest(source=source):
                    result = self.run_hook(base, {"session_id": "abc-123", "source": source}, env_file)
                    self.assert_told(result, f"the session root {base / 'session'} is unavailable")
                    self.assertEqual(list(base.iterdir()), [])

    def test_a_busy_session_root_is_told_and_no_other_folder_is_made(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            root = base / "session"
            root.mkdir()
            config = base / "config"
            _ = write_config_fixture(config / "build_folders.conf", "session.lock_wait_seconds=0.001\n")
            env_file = base / "env.sh"
            with file_lock.exclusive(root / session_folder.LOCK):
                result = self.run_hook(base, {"session_id": "abc-123", "cwd": "/checkout"}, env_file, CONF_DIR=str(config))
            self.assert_told(result, "timed out waiting for the session root lock")
            self.assertEqual(session_folder.session_folders(root), [])
            self.assertFalse((base / "former").exists())
            self.assertFalse(env_file.exists())

    def test_a_raw_start_exports_its_session_folder_once(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            (base / "session").mkdir()
            env_file = base / "env.sh"
            for _ in range(2):
                _ = self.run_hook(base, {"session_id": "abc-123", "cwd": "/checkout"}, env_file)
            root = base / "session" / "checkout"
            self.assertEqual(session_folder.read_record(root), {"owner": "abc-123", "session_id": "abc-123"})
            self.assertEqual(session_folder.temp_folder(root).stat().st_mode & 0o777, 0o700)
            self.assertFalse((base / "former").exists())
            self.assert_exported(env_file, root)

    def test_with_the_session_root_a_session_without_staff_takes_its_working_folder_name(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            (base / "session").mkdir()
            env_file = base / "env.sh"
            root = base / "session" / "hana-fix"
            cwd = base / "hana-fix"
            cwd.mkdir()
            launch = session_folder.claude_launch(["--session-id", "abc123-x"])
            with session_folder.prepare_launch(launch, {session_folder.ROOT_ENV: str(root.parent)}, cwd,
                                               member=session_folder.FolderOwner.UNSTAFFED) as environment:
                for _ in range(2):
                    _ = self.run_hook(base, {"session_id": "abc123-x", "cwd": str(cwd)}, env_file, **environment)
                self.assertEqual(environment["TMPDIR"], str(session_folder.temp_folder(root)))
            self.assertTrue(root.is_dir())
            self.assertEqual(os.readlink(base / "session" / ".id" / "abc123-x"), "hana-fix")
            self.assertFalse((base / "former").exists())
            self.assertFalse(env_file.exists())

    def test_a_launcher_folder_is_adopted(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            made = base / "session" / "verify"
            made.parent.mkdir()
            env_file = base / "env.sh"
            member = session_folder.Member("member-1", "verify")
            launch = session_folder.claude_launch(["--session-id", "first-id"])
            with session_folder.prepare_launch(launch, {session_folder.ROOT_ENV: str(made.parent)}, base,
                                               member=member) as environment:
                _ = self.run_hook(base, {"session_id": "new-id", "source": "clear"}, env_file, **environment)
                self.assertEqual(environment["TMPDIR"], str(session_folder.temp_folder(made)))
            self.assertFalse(env_file.exists())
            self.assertEqual(session_folder.folder_for(made.parent, "new-id"), made)
            record = cast(object, json.loads((made.parent / ".holds" / "verify.json").read_text()))
            self.assertEqual(record, {"owner": "member-1", "session_id": "new-id"})

    def test_a_bad_session_id_or_no_env_file_does_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            _ = self.run_hook(base, {"session_id": "../x"}, base / "env.sh")
            _ = self.run_hook(base, {"session_id": "abc"}, None)
            self.assertFalse((base / "former").exists())
            self.assertFalse((base / "session").exists())
            self.assertFalse((base / "env.sh").exists())


if __name__ == "__main__":
    _ = unittest.main()
