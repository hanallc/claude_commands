"""Check the warning when Claude starts without a session folder."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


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
                self.assertEqual(published.read_text(), f"export TMPDIR={session_root / 'checkout'}\n")
