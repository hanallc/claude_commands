"""Claude launcher accounts integration coverage."""

from __future__ import annotations

import unittest
import json
from scripts.direct.assign_claude_native_test_support import ClaudeLauncherFixture
from scripts.accounts import accounts
from scripts.lib.groups_file_test_support import fixture_groups_file
import os
from pathlib import Path
from unittest.mock import patch


class AssignClaudeLauncherWorkerTests(ClaudeLauncherFixture):
    def test_copied_claude_launcher_uses_showrunners_before_and_after_cutover(self) -> None:
        environment = self.environment()
        with patch.dict(os.environ, environment, clear=True):
            self.assertEqual(accounts.setup("claude2"), [])
            _ = (accounts.account_dir("claude2") / ".claude.json").write_text(json.dumps({
                "oauthAccount": {"emailAddress": "worker@example.invalid"},
            }))
            groups = fixture_groups_file(Path(environment["HOME"]))
            groups.parent.mkdir(parents=True, exist_ok=True)
            _ = groups.write_text(json.dumps({"showrunners": "claude2"}))
        for cutover in (False, True):
            with self.subTest(cutover=cutover):
                if cutover:
                    _ = (self.root / ".claude.json").write_text("{}")
                session_dir = self.start_phase(f"copied-account-{cutover}")

                result = self.claude_launch(session_dir, "sonnet:low")

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads((self.root / "launch_environment.json").read_text()), {
                    "CLAUDE_CONFIG_DIR": str(self.root / ".claude2"),
                    "CLAUDE_CODE_REMOTE_MEMORY_DIR": str(self.root / ".claude"),
                })


if __name__ == "__main__":
    _ = unittest.main()
