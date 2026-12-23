"""Exercise recovery in private Cargo targets."""
from __future__ import annotations

import fcntl
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from uuid import uuid4

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint import doc_index


# The outer command fails after the inner command succeeds.
OVERLAP = """
from pathlib import Path
import subprocess, sys
doc = Path(sys.argv[1])
pattern = sys.argv[2]
outer, = doc.glob(pattern)
print(outer.name, flush=True)
child = "from pathlib import Path; import sys; print(len(list(Path(sys.argv[1]).glob(sys.argv[2]))))"
subprocess.run([sys.executable, "-m", "scripts.lint.doc_index", sys.executable, "-c",
                child, *sys.argv[1:]], check=True)
sys.exit(41)
"""

# Remove the prior mark at the start of the real Cargo lock scan.
COMPLETED = """
from pathlib import Path
import sys
from scripts.lint import doc_index
mark = Path(sys.argv[1])
def complete(event, args):
    if event == "os.walk" and Path(args[0]) == mark.parent.parent:
        mark.unlink()
        print("completed")
sys.addaudithook(complete)
sys.exit(doc_index.run_doc(sys.argv[2:]))
"""

REPLACE = """
from pathlib import Path
import sys
doc = Path(sys.argv[1])
mark, = doc.glob(sys.argv[2])
print(mark.name)
other = doc / "other"
other.write_text("next")
other.replace(mark)
"""


class DocIndexTests(unittest.TestCase):
    def test_recovery_respects_locks_links_and_mark_ownership(self) -> None:
        for case in ("cargo", "rustdoc", "target", "doc", "search.index", "unmarked", "replacement",
                     "live", "completed", "overlap", "absent", "--target", "--target=other"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                target = root / "target"
                doc = target / "doc"
                index = doc / "search.index"
                doc.mkdir(parents=True)
                if case != "absent":
                    index.mkdir()
                    _ = (index / "entry").write_text("saved")
                pattern = doc_index.MARK_PREFIX + "*"
                prior = doc / (doc_index.MARK_PREFIX + uuid4().hex)
                if case not in ("unmarked", "overlap", "replacement"):
                    _ = prior.write_text("prior")
                if case in ("target", "doc", "search.index"):
                    folder = {"target": target, "doc": doc, "search.index": index}[case]
                    other = folder.rename(root / "other")
                    folder.symlink_to(other, target_is_directory=True)
                lock = target / "debug/.cargo-lock" if case == "cargo" else doc / ".lock"
                if case == "live":
                    lock = prior
                lock.parent.mkdir(exist_ok=True)
                with lock.open("ab") as stream:
                    if case in ("cargo", "live"):
                        fcntl.flock(stream, fcntl.LOCK_EX)
                    elif case == "rustdoc":
                        acquire = fcntl.flock if sys.platform == "linux" else fcntl.lockf
                        _ = acquire(stream, fcntl.LOCK_EX)
                    child = {"replacement": REPLACE, "overlap": OVERLAP}.get(case, "import sys; sys.exit(41)")
                    launcher = [sys.executable, "-m", "scripts.lint.doc_index"]
                    if case == "completed":
                        launcher = [sys.executable, "-c", COMPLETED, str(prior)]
                    args = [sys.executable, "-c", child, str(doc), pattern, "--target-dir", str(target)]
                    if case.startswith("--target"):
                        args.extend(["--target", "other"] if case == "--target" else [case])
                    result = subprocess.run(
                        [*launcher, *args], env={**os.environ, "CARGO_TARGET_DIR": str(root / "unused")},
                        capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 0 if case == "replacement" else 41, result.stderr)
                marks = set(doc.glob(pattern))
                if case != "absent":
                    self.assertEqual((index / "entry").read_text(), "saved")
                if case == "replacement":
                    replacement, = marks
                    self.assertEqual(result.stdout.strip(), replacement.name)
                    self.assertEqual(replacement.read_text(), "next")
                    self.assertEqual(result.stderr, "")
                    continue
                if case in ("target", "doc") or case.startswith("--target"):
                    self.assertEqual(marks, {prior})
                    self.assertEqual(prior.read_text(), "prior")
                    continue
                if case in ("cargo", "rustdoc", "search.index", "live"):
                    self.assertEqual(prior.read_text(), "prior")
                    marks.remove(prior)
                failed, = marks
                self.assertNotEqual(failed, prior)
                self.assertEqual(failed.name, doc_index.MARK_PREFIX + failed.read_text())
                with failed.open("rb") as released:
                    fcntl.flock(released, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if case in ("cargo", "rustdoc"):
                    self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                elif case == "completed":
                    self.assertEqual(result.stdout.strip(), "completed")
                elif case == "overlap":
                    self.assertEqual(result.stdout.splitlines(), [failed.name, "2"])
                    self.assertEqual(result.stderr, "")
