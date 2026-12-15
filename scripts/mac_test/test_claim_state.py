"""Check read-only access to the provider claim lock."""
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from scripts.mac_test import claim_state


class SharedLockTests(unittest.TestCase):
    def test_shared_lock_does_not_create_missing_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "target" / "state.lock"
            with self.assertRaises(FileNotFoundError), claim_state.shared_lock(path):
                self.fail("The lock file is missing.")
            self.assertFalse(path.parent.exists())

    def test_shared_lock_opens_for_read_and_excludes_writers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.lock"
            path.touch()
            with claim_state.shared_lock(path):
                with mock.patch.object(Path, "open", autospec=True, side_effect=Path.open) as open_file:
                    with claim_state.shared_lock(path):
                        open_file.assert_called_once_with(path, "rb")
                with self.assertRaises(BlockingIOError), claim_state.locked(path, wait=False):
                    self.fail("The shared lock excludes writers.")
            with claim_state.locked(path, wait=False), self.assertRaises(BlockingIOError):
                with claim_state.shared_lock(path):
                    self.fail("The exclusive lock excludes readers.")
