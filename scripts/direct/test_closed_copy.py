"""A program in the closed copy changes no real run, repository or state file."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.direct import closed_copy
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


@unittest.skipUnless(shutil.which("bwrap"), "this machine has no bwrap")
class ClosedCopyTests(unittest.TestCase):
    def test_a_write_ends_with_the_program_and_each_other_place_is_read_only(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repository, session, state = root / "repo", root / "run", root / closed_copy.STATE
        _ = subprocess.run(["git", "init", "-q", str(repository)], check=True, env=fixture_git_environment(root),
                           timeout=TEST_HANG_GUARD_SECS)
        files = [folder / "note" for folder in (session, repository / ".git", state)]
        for path in (*files, root / "outside"):
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text("old\n")
        script = 'for name; do echo new > "$name" && cat "$name"; done; exit 3'
        with mock.patch.dict(os.environ, HOME=str(root)):
            command = closed_copy.command(session, repository, ["/bin/sh", "-c", script, "sh", *map(str, files)])
            result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual((result.returncode, result.stdout), (3, "new\n" * len(files)), result.stderr)
            source = str(Path(closed_copy.__file__).resolve())
            command = closed_copy.command(session, repository, ["/bin/sh", "-c", f"echo new >> {source}"])
            self.assertNotEqual(subprocess.run(command, capture_output=True, check=False, timeout=TEST_HANG_GUARD_SECS).returncode, 0)
        for path in (*files, root / "outside"):
            self.assertEqual(path.read_text(), "old\n")


if __name__ == "__main__":
    _ = unittest.main()
