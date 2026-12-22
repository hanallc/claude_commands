"""Check the claim reply used by mirror removal."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from typing import cast
import unittest
from unittest import mock

from scripts.copies import remote_copy_records
from scripts.buildlog import store
from scripts.mac_test import floor_claims, mac_test


class FloorClaimReplyTests(unittest.TestCase):
    def test_reply_includes_live_claim_holders_and_uses_the_submitting_session(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        limit = floor_claims.DIAGNOSTIC_FIELD_CHARS
        claims = (
            SimpleNamespace(scope=SimpleNamespace(name="hana"), record={
                "worktree": str(root / "one"), "remote_host": "mac",
                "holder_session": "work\nholder\x1b", "submitting_session": "submitter",
                "what": "mac-linux\ttest-affected\x00 " + "w" * limit,
            }),
            SimpleNamespace(scope=SimpleNamespace(name="scripts"), record={
                "pid": os.getpid(), "submitting_session": "s" * (limit + 1), "what": "gate tests",
            }),
            SimpleNamespace(scope=SimpleNamespace(name="ended"), record={
                "pid": 1, "submitting_session": "ended-holder", "what": "ended tests",
            }),
        )
        fence = SimpleNamespace(scope=SimpleNamespace(name="hana"), record={
            "pid": 1, "worktree": str(root / "two"), "holder_session": "second", "what": "lost test",
        })
        output = io.StringIO()
        mirror = floor_claims.HeldMirror(floor_claims.MirrorIdentity("mac", "mirror"), "mirror\nholder\x1b")
        with (mock.patch.object(mac_test, "state_paths", return_value=mac_test.StatePaths(root)),
              mock.patch.object(mac_test, "read_claims", return_value=claims),
              mock.patch.object(mac_test, "read_lost_mac_fences", return_value=(fence,)),
              mock.patch.object(remote_copy_records, "held_remote_mirrors", return_value=(mirror,)),
              mock.patch.object(os, "kill", side_effect=(None, ProcessLookupError)),
              redirect_stdout(output)):
            self.assertEqual(floor_claims.serve(), 0)
        self.assertEqual(cast(object, json.loads(output.getvalue())), {
            "repositories": ["hana", "scripts"],
            "mirrors": [{"host": "mac", "path": "mirror", "session": "mirror holder"}],
            "worktrees": {
                "hana": [{"path": str(root / "one"), "session": "work holder",
                          "what": ("mac-linux test-affected " + "w" * limit)[:limit]},
                         {"path": str(root / "two"), "session": "second", "what": "lost test"}],
                "scripts": [{"session": "s" * limit, "what": "gate tests"}],
            },
            "holders": {
                "hana": {"session": "work holder", "what": ("mac-linux test-affected " + "w" * limit)[:limit]},
                "scripts": {"session": "s" * limit, "what": "gate tests"},
            },
        })


class LocalClaimReadTests(unittest.TestCase):
    def test_local_only_reads_this_machine_without_ssh(self) -> None:
        commands: list[list[str]] = []

        def reply(command: list[str], deadline: float) -> object:
            del deadline
            commands.append(command)
            return {"repositories": ["hana"], "mirrors": [], "holders": {}}

        with (mock.patch.object(store, "host_name", return_value="mac"),
              mock.patch.object(floor_claims, "claim_reader_reply", side_effect=reply)):
            snapshot = floor_claims.read_claims(5, local_only=True)
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0][-1], "--serve")
        self.assertEqual(snapshot.repositories, frozenset({"hana"}))

    def test_off_natedev_without_local_only_also_asks_natedev(self) -> None:
        commands: list[list[str]] = []

        def reply(command: list[str], deadline: float) -> object:
            del deadline
            commands.append(command)
            host = "remote" if command[0] == "ssh" else "local"
            folders = {"hana": [{"path": str(root / host / "work"), "session": host, "what": "tests"}],
                       host: [{"path": str(root / host)}]}
            return {"repositories": ["hana", "local", "remote"], "mirrors": [], "worktrees": folders}

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with (mock.patch.object(store, "host_name", return_value="mac"),
              mock.patch.object(floor_claims, "claim_reader_reply", side_effect=reply)):
            snapshot = floor_claims.read_claims(5)
        self.assertEqual([command[0] for command in commands][1:], ["ssh"])
        for host in ("local", "remote"):
            with self.subTest(host=host):
                self.assertEqual(snapshot.clone_claim("hana", root / "original", root / host),
                                 floor_claims.RepositoryClaimHolder(host, "tests"))
                self.assertIsInstance(snapshot.clone_claim(host, root / "other", root / "other"),
                                      floor_claims.UnknownClaimHolder)
