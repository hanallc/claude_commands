"""A program in the closed copy changes no real run, repository or state file."""
from __future__ import annotations

import contextlib
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.direct import closed_copy
from scripts.herdr import pane_reader
from scripts.lib import session_folder
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

# The program enters each folder first, because a socket address has a short length limit.
REACH = """
import os, socket, sys
for folder in sys.argv[1:]:
    try:
        os.chdir(folder)
        socket.socket(socket.AF_UNIX).connect("live.sock")
    except OSError:
        print("closed")
    else:
        print("reached")
"""

ENROLL = """
import sys
from pathlib import Path
from unittest import mock
from scripts.direct import phase_reservation
from scripts.lib import conf
with mock.patch.object(conf, "repository_root", return_value=Path(sys.argv[1])):
    directory = phase_reservation.phase_directory(Path(sys.argv[2]), "34h")
    print(directory)
    _ = phase_reservation.enroll(directory, "34h", "board_ready")
"""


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

    def test_worktree_code_can_write_the_layer_of_a_live_run(self) -> None:
        # List 6018: phase_reservation.py refuses a live run to this code, but the layer of the closed copy is not live.
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repository, session = root / "repo", root / "sessions/one/unit"
        _ = subprocess.run(["git", "init", "-q", str(repository)], check=True, env=fixture_git_environment(root),
                           timeout=TEST_HANG_GUARD_SECS)
        for folder in (session, root / "config", root / closed_copy.STATE):
            folder.mkdir(parents=True)
        _ = (root / "config/build_folders.conf").write_text(f"roots.session={root / 'sessions'}\n")
        program = [sys.executable, "-c", ENROLL, str(root), str(session)]
        code = Path(closed_copy.__file__).resolve().parents[2]
        environment = {"HOME": str(root), session_folder.ROOT_ENV: str(root / "sessions")}
        with mock.patch.dict(os.environ, environment), contextlib.chdir(code):
            for command, code in ((program, 1), (closed_copy.command(session, repository, program), 0)):
                result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual("is a live run folder" in result.stderr, code == 1, result.stderr)
                # The phase folder is beside the run folder, in the program and in its refusal.
                self.assertEqual(result.stdout.strip(), str(session.parent / "task-34h"))
                self.assertEqual(list((root / "sessions").rglob("*")), [session.parent, session])

    def test_a_program_reaches_no_live_socket(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repository, session = root / "repo", root / "one" / session_folder.UNIT
        _ = subprocess.run(["git", "init", "-q", str(repository)], check=True, env=fixture_git_environment(root),
                           timeout=TEST_HANG_GUARD_SECS)
        session.mkdir(parents=True)
        (root / closed_copy.STATE).mkdir(parents=True)
        with mock.patch.dict(os.environ, HOME=str(root), XDG_CONFIG_HOME=str(root / ".config")):
            folders = [pane_reader.session_socket("default").parent, pane_reader.session_socket("one").parent,
                       *(root / place for place in closed_copy.APP_SOCKETS), session.parent / "task-34h"]
            for folder in folders:
                folder.mkdir(parents=True)
                opened = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
                self.addCleanup(os.close, opened)
                live = self.enterContext(socket.socket(socket.AF_UNIX))
                live.bind(f"/proc/self/fd/{opened}/live.sock")
                live.listen()
            program = [sys.executable, "-c", REACH, *map(str, folders)]
            for command, answer in ((program, "reached"), (closed_copy.command(session, repository, program), "closed")):
                result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.stdout.split(), [answer] * len(folders), result.stderr)
            command = closed_copy.command(session, repository, ["/bin/sh", "-c", "ls /run"])
            result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertIn(result.stdout.split(), ([], [closed_copy.SYSTEM.name]), result.stderr)


if __name__ == "__main__":
    _ = unittest.main()
