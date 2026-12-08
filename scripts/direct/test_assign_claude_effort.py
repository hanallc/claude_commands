"""Claude launcher effort integration coverage."""

from __future__ import annotations

import unittest
import json
from scripts.direct import assign
from scripts.direct.assign_claude_native_test_support import ClaudeLauncherFixture
from typing import cast


class AssignClaudeLauncherWorkerTests(ClaudeLauncherFixture):
    def test_new_claude_worker_uses_registry_effort(self) -> None:
        for row, expected_effort in (("sonnet:low", "low"), ("sonnet", "")):
            with self.subTest(row=row):
                session_dir = self.start_phase(f"effort-{row.replace(':', '-')}")
                launch = self.root / "launch_args.json"
                launch.unlink(missing_ok=True)
                result = self.claude_launch(
                    session_dir, row
                )

                if not expected_effort:
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("direct.impl: missing effort", result.stderr)
                    self.assertFalse(launch.exists())
                    continue
                self.assertEqual(result.returncode, 0, result.stderr)
                arguments = cast(list[str], json.loads(launch.read_text(encoding="utf-8")))
                self.assertEqual(arguments[arguments.index("--model") + 1], "sonnet")
                self.assertEqual(arguments[arguments.index("--effort") + 1], expected_effort)
                self.assertEqual(
                    self.recorded_worker(session_dir).current_session,
                    json.loads(next((self.root / "sessions").glob("*.json")).read_text())["sessionId"],
                )

        with self.subTest(shell_options="errexit"):
            environment = self.environment()
            environment["SHELLOPTS"] = "errexit"
            self.assertEqual(
                assign.resolve_model(assign.Arguments(), "impl", environment),
                ("claude", "sonnet", "", "default"),
            )


if __name__ == "__main__":
    _ = unittest.main()
