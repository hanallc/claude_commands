"""Check the warning when Claude starts without a session folder."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.lib import session_folder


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

    def test_resume_uses_only_its_own_claim_when_the_saved_link_is_stale(self) -> None:
        hook = Path(__file__).with_name("session-start-temp-root.py")
        for case, expected in (("no launch folder", "checkout-2"), ("pending", "checkout-2"),
                               ("replaced pending", "checkout-3")):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                session_root = root / "session"
                checkout = session_root / "checkout"
                checkout.mkdir(parents=True)
                saved = "resumed"
                competing = session_folder.FolderRecord(owner="other", session_id="other")
                session_folder.write_record(checkout, competing)
                session_folder.link(session_root, saved, checkout)
                published = root / "exports"
                environment = {**os.environ, "TMPDIR": str(root), "CLAUDE_SESSION_FOLDER": "",
                               "SESSION_TEMP_ROOT": str(session_root), "CLAUDE_ENV_FILE": str(published),
                               "NOTIFIER_SESSIONS_DIR": str(root / "registry")}
                (root / "registry").mkdir()
                occupied = {checkout: competing}
                if case != "no launch folder":
                    launch = session_folder.claude_launch(["--continue"])
                    environment = session_folder.prepare_launch(launch, environment, root / "checkout",
                                                                 member=session_folder.FolderOwner.UNSTAFFED)
                    claimed = Path(environment["TMPDIR"])
                    self.assertEqual(claimed, session_root / "checkout-2")
                    if case == "replaced pending":
                        replacement = session_folder.FolderRecord(owner="replacement", session_id="replacement")
                        session_folder.write_record(claimed, replacement)
                        occupied[claimed] = replacement
                _ = subprocess.run([sys.executable, str(hook)], env=environment, capture_output=True,
                    input=json.dumps({"session_id": saved, "cwd": str(root / "checkout"), "source": "resume"}),
                    text=True, check=True)
                selected = session_root / expected
                self.assertEqual(published.read_text(), f"export TMPDIR={selected}\n")
                self.assertEqual(os.readlink(session_root / ".id" / saved), expected)
                self.assertEqual(session_folder.read_record(selected), {"owner": saved, "session_id": saved})
                for path, record in occupied.items():
                    self.assertEqual(session_folder.read_record(path), record)
