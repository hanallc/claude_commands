"""Check the warning when Claude starts without a session folder."""

from collections.abc import Callable
import importlib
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


class SessionStartTempRootTests(unittest.TestCase):
    def test_start_warns_when_the_launch_environment_has_no_session_folder(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        session_root = root / "session"
        session_root.mkdir()
        hook = Path(__file__).with_name("session-start-temp-root.py")
        published = root / "exports"
        environment = {**os.environ, "TMPDIR": str(root), "CLAUDE_SESSION_FOLDER": "",
                       "SESSION_TEMP_ROOT": str(session_root), "CLAUDE_ENV_FILE": str(published)}
        for source in ("startup", "compact"):
            with self.subTest(source=source):
                result = subprocess.run([sys.executable, str(hook)], env=environment, capture_output=True,
                    input=json.dumps({"session_id": "fixture", "cwd": str(root / "checkout"), "source": source}),
                    text=True, check=True)
                warning = "session temp root: Claude started without a session folder in TMPDIR"
                self.assertEqual(result.stderr.splitlines(), [warning] if source == "startup" else [])
                self.assertEqual(result.stdout, "")
                self.assertEqual(published.read_text().splitlines(), [
                    f"export TMPDIR={session_root / 'checkout/unit/tmp'}", "export CLAUDE_SESSION_FOLDER=checkout"])

    def test_a_former_export_does_not_stay_in_effect(self) -> None:
        exports = Path(self.enterContext(tempfile.TemporaryDirectory())) / "exports"
        export = cast(Callable[[Path, dict[str, str]], None], importlib.import_module("scripts.hooks.session-start-temp-root").export)
        for folder in ("a", "b", "a", "a"):
            export(exports, {"TMPDIR": folder, "OTHER": "c"})
        self.assertEqual(exports.read_text().splitlines(),
                         ["export TMPDIR=a", "export OTHER=c", "export TMPDIR=b", "export TMPDIR=a"])

    def test_a_helper_session_gets_no_folder_and_no_warning(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        session_root = root / "session"
        session_root.mkdir()
        published = root / "exports"
        with session_folder.helper_launch({**os.environ, "SESSION_TEMP_ROOT": str(session_root),
                                           "CLAUDE_ENV_FILE": str(published)}) as environment:
            result = subprocess.run([sys.executable, str(Path(__file__).with_name("session-start-temp-root.py"))],
                env=environment, input=json.dumps({"session_id": "helper", "cwd": str(root), "source": "startup"}),
                capture_output=True, text=True, check=True)
        self.assertEqual((result.stdout, result.stderr), ("", ""))
        self.assertFalse(published.exists())
        self.assertEqual(list(session_root.iterdir()), [])

    def test_clear_keeps_the_folder_of_the_running_claude_process(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        prepared_root = root / "session"
        prepared_root.mkdir()
        config = root / "config"
        _ = write_config_fixture(config / "build_folders.conf", "session.lock_wait_seconds=0.001\n")
        exports = root / "exports"
        environment = {**os.environ, "SESSION_TEMP_ROOT": str(prepared_root),
                       "CLAUDE_ENV_FILE": str(exports), "CONF_DIR": str(config)}
        hook = Path(__file__).with_name("session-start-temp-root.py")
        launch = session_folder.claude_launch(["--session-id", "original"])
        cwd = root / "checkout"
        with session_folder.prepare_launch(launch, environment, cwd,
                                           member=session_folder.Member("worker-id", "worker")) as claude:
            folder = prepared_root / "worker"

            def session_start(session_id: str, source: str) -> str:
                result = subprocess.run([sys.executable, str(hook)], env=claude, capture_output=True,
                    input=json.dumps({"session_id": session_id, "cwd": str(cwd), "source": source}),
                    text=True, check=True)
                return result.stderr

            self.assertEqual(session_start("original", "startup"), "")
            with file_lock.exclusive(prepared_root / session_folder.LOCK):
                self.assertEqual(session_start("cleared", "clear"),
                                 "session temp root: timed out waiting for the session root lock\n")
            self.assertIsNone(session_folder.folder_for(prepared_root, "cleared"))
            self.assertEqual(session_start("cleared", "clear"), "")
            self.assertEqual(Path(claude["TMPDIR"]), session_folder.temp_folder(folder))
            self.assertEqual(session_folder.folder_for(prepared_root, "cleared"), folder)
            self.assertEqual(session_folder.read_record(folder), {"owner": "worker-id", "session_id": "cleared"})
            self.assertFalse(exports.exists())
            other = session_folder.claude_launch(["--resume", "cleared"])
            with session_folder.prepare_launch(other, environment, cwd,
                                               member=session_folder.Member("worker-id", "worker")) as next_launch:
                self.assertEqual(Path(next_launch["TMPDIR"]), session_folder.temp_folder(prepared_root / "worker-2"))
