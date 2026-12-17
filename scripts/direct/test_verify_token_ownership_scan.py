"""Check Linux process group scans with private proc files."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts.direct import verify_token_ownership_test_support as support


class ProcessGroupScanTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "Linux proc stat format")
    def test_scan_excludes_dead_group_members(self) -> None:
        scanner = support.VerifyTokenOwnershipFixture()
        group = 100
        with TemporaryDirectory() as root:
            proc = Path(root)
            dead = proc / "101"
            dead.mkdir()
            with patch.object(support, "_PROC_ROOT", proc), patch.object(os, "getpgid", return_value=group):
                for state in ("Z", "X", "x"):
                    with self.subTest(state=state):
                        _ = (dead / "stat").write_text(f"101 (test child) {state} 1 {group} {group}\n")
                        self.assertEqual(scanner.live_group_processes(group), [])

                sleeping = proc / "102"
                sleeping.mkdir()
                _ = (sleeping / "stat").write_text(f"102 (test child) S 1 {group} {group}\n")
                self.assertEqual(scanner.live_group_processes(group), [102])
