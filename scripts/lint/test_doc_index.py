"""Exercise recovery in private Cargo targets."""
from __future__ import annotations

import fcntl
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint import doc_index


class DocIndexTests(unittest.TestCase):
    def test_recovery_respects_locks_links_and_mark_ownership(self) -> None:
        for case in ("cargo", "flock", "lockf", "target", "doc", "search.index", "unmarked", "replacement"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                target = root / "target"
                doc = target / "doc"
                index = doc / "search.index"
                index.mkdir(parents=True)
                _ = (index / "entry").write_text("saved")
                mark = doc / doc_index.MARK
                if case != "unmarked":
                    _ = mark.write_text("prior")
                if case in ("target", "doc", "search.index"):
                    folder = {"target": target, "doc": doc, "search.index": index}[case]
                    other = folder.rename(root / "other")
                    folder.symlink_to(other, target_is_directory=True)
                lock = target / "debug/.cargo-lock" if case == "cargo" else doc / ".lock"
                lock.parent.mkdir(exist_ok=True)
                with lock.open("wb") as stream:
                    if case in ("cargo", "flock"):
                        fcntl.flock(stream, fcntl.LOCK_EX)
                    elif case == "lockf":
                        fcntl.lockf(stream, fcntl.LOCK_EX)
                    child = "import sys; sys.exit(41)"
                    if case == "replacement":
                        child = "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('next')"
                    result = subprocess.run(
                        [sys.executable, "-m", "scripts.lint.doc_index", sys.executable, "-c", child,
                         str(mark), "--target-dir", str(target)],
                        env={**os.environ, "CARGO_TARGET_DIR": str(root / "unused")},
                        capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
                if case == "replacement":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(mark.read_text(), "next")
                else:
                    self.assertEqual(result.returncode, 41, result.stderr)
                    self.assertEqual((index / "entry").read_text(), "saved")
                    if case in ("target", "doc"):
                        self.assertEqual(mark.read_text(), "prior")
                    else:
                        self.assertNotEqual(mark.read_text(), "prior")
                    if case in ("cargo", "flock", "lockf"):
                        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
