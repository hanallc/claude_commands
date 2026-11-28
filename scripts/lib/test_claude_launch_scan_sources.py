"""Check launch guards and executable lookups in the repository scripts."""
from __future__ import annotations

from pathlib import Path
import unittest

from scripts.lib.test_claude_launch_scan import unguarded_launches


class ClaudeLaunchScanTests(unittest.TestCase):
    def test_repository_launches_use_shell_guards_and_shared_lookup(self) -> None:
        self.assertEqual(unguarded_launches(Path(__file__).resolve().parents[1]), [])


if __name__ == "__main__":
    _ = unittest.main()
