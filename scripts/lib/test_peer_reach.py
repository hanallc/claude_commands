"""Test the peer reach record with a private state folder."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import cast, override
from unittest.mock import Mock, patch

from scripts.accounts import role_map
from scripts.agents import remote
from scripts.lib import conf, peer_reach
from scripts.message import roster


class PeerReachTests(unittest.TestCase):
    state: Path = Path()

    @override
    def setUp(self) -> None:
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder = self.state / peer_reach.RECORD_FOLDER
        _ = cast(object, self.enterContext(patch.object(peer_reach, "_record_folder", return_value=folder)))
        limits = {peer_reach.CONNECT_KEY: 7.0, peer_reach.NOT_REACHED_KEY: 30.0}
        _ = cast(object, self.enterContext(patch.object(peer_reach, "_seconds", side_effect=limits.__getitem__)))

    def test_a_failed_connection_answers_at_once_until_its_record_ends(self) -> None:
        self.assertIsNone(peer_reach.recent_not_reached("fixture"))
        peer_reach.note("fixture", 255, "ssh: connect to host fixture port 22: Connection timed out\n")
        down = peer_reach.recent_not_reached("fixture")
        assert down is not None
        self.assertIn("Connection timed out", down.reason)
        with patch.object(time, "time", return_value=time.time() + 31):
            self.assertIsNone(peer_reach.recent_not_reached("fixture"))
        peer_reach.note("fixture", 0, "")
        self.assertIsNone(peer_reach.recent_not_reached("fixture"))
        self.assertFalse((self.state / peer_reach.RECORD_FOLDER / "fixture.json").exists())

    def test_a_command_that_fails_after_it_connects_keeps_no_record(self) -> None:
        peer_reach.note("fixture", 255, "Connection to fixture closed by remote host.\n")
        self.assertIsNone(peer_reach.recent_not_reached("fixture"))
        peer_reach.note("fixture", 1, "remote error")
        peer_reach.note("fixture", None, "")
        self.assertIsNone(peer_reach.recent_not_reached("fixture"))

    def test_ssh_options_carry_the_configured_connection_limit(self) -> None:
        options = peer_reach.ssh_options()
        self.assertEqual(options[:2], ["-o", "BatchMode=yes"])
        self.assertEqual(options[2:], ["-o", "ConnectTimeout=7"])

    def test_peer_reads_skip_ssh_while_the_record_lasts(self) -> None:
        host = remote.other_machine()
        failed = subprocess.CompletedProcess(["ssh"], 255, "", "ssh: connect to host mac port 22: Connection timed out\n")
        with patch.object(subprocess, "run", return_value=failed) as run:
            first = roster.peer_snapshot(os.environ)
            second = roster.peer_snapshot(os.environ)
            self.assertEqual(remote.run_remote(["status"]), (255, ""))
        self.assertEqual(run.call_count, 1)
        self.assertIn("ConnectTimeout=", " ".join(cast(list[str], run.call_args.args[0])))
        for answer in (first, second):
            self.assertIsInstance(answer, roster.PeerNotReached)
        assert isinstance(second, roster.PeerNotReached)
        self.assertIn("Connection timed out", second.reason)
        record = cast(dict[str, object], json.loads((self.state / peer_reach.RECORD_FOLDER / f"{host}.json").read_text()))
        self.assertIn("at", record)


    def test_role_map_calls_skip_ssh_while_the_record_lasts(self) -> None:
        failed = subprocess.CompletedProcess(["ssh"], 255, "", "ssh: connect to host mac port 22: Connection timed out\n")
        with (patch.object(conf, "read", return_value=Mock(whole=Mock(return_value=30))),
              patch.object(subprocess, "run", return_value=failed) as run):
            for _ in range(2):
                with self.assertRaisesRegex(OSError, "Connection timed out"):
                    _ = role_map.ssh_role_map(("status", "--stored", "--json"), machine="mac")
        self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    _ = unittest.main()
