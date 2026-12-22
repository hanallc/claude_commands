"""Check the groups file guard without opening the live file."""

import os
from pathlib import Path
import pwd
import tempfile
import unittest
from unittest.mock import patch

from scripts.lib.groups_file_test_support import checked_groups_file


class GroupsFileGuardTests(unittest.TestCase):
    def test_groups_file_guard_refuses_the_live_path_and_its_alias(self) -> None:
        live = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state/accounts/groups.json"
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HOME": directory}):
            fixture = Path(directory) / ".local/state/accounts/groups.json"
            alias = Path(directory) / "alias.json"
            alias.symlink_to(live)
            self.assertEqual(checked_groups_file(fixture), fixture)
            for path in (live, alias):
                with self.subTest(path=path), self.assertRaisesRegex(AssertionError, "live groups file"):
                    _ = checked_groups_file(path)
