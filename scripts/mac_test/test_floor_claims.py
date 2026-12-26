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
        with (mock.patch.object(floor_claims, "claim_sources", return_value=floor_claims.ClaimSources(("",))),
              mock.patch.object(mac_test, "state_paths", return_value=mac_test.StatePaths(root)),
              mock.patch.object(mac_test, "read_claims", return_value=claims),
              mock.patch.object(mac_test, "read_lost_mac_fences", return_value=(fence,)),
              mock.patch.object(remote_copy_records, "held_remote_mirrors", return_value=(mirror,)),
              mock.patch.object(os, "kill", side_effect=(None, ProcessLookupError)),
              redirect_stdout(output)):
            self.assertEqual(floor_claims.serve(), 0)
        self.assertEqual(cast(object, json.loads(output.getvalue())), {
            "repositories": ["hana", "scripts"],
            "mirrors": [{"host": "mac", "path": "mirror", "session": "mirror holder"}],
            "worktrees": [
                {"path": str(root / "one"), "session": "work holder",
                 "what": ("mac-linux test-affected " + "w" * limit)[:limit]},
                {"session": "s" * limit, "what": "gate tests"},
                {"path": str(root / "two"), "session": "second", "what": "lost test"},
            ],
            "holders": {
                "hana": {"session": "work holder", "what": ("mac-linux test-affected " + "w" * limit)[:limit]},
                "scripts": {"session": "s" * limit, "what": "gate tests"},
            },
        })


class TwoMacClaimTests(unittest.TestCase):
    """List 2782: a run on one Mac stops no cleanup on the other Mac."""

    def setUpTwoMacs(self) -> Path:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = root / "config"
        config.mkdir()
        for name in ("mac_test", "second"):
            _ = (config / f"{name}.conf").write_text("")
        _ = (config / "build_targets.conf").write_text(
            "targets=second,mac,natedev\n"
            + "kind.second=ssh\nplatform.second=macos\nsettings.second=second.conf\nsync.hosts.second=second-host\n"
            + "kind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\nsync.hosts.mac=first-host\n"
            + "kind.natedev=local\nplatform.natedev=linux\nsync.hosts.natedev=natedev\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "CONF_DIR": str(config), "MAC_TEST_STATE_DIR": str(root / "first"),
            "BUILD_TARGETS_STATE_DIR": str(root / "targets")})))
        return root

    def test_each_mac_reads_its_own_claims_and_another_reader_reads_all(self) -> None:
        root = self.setUpTwoMacs()
        claims = {root / "first": SimpleNamespace(scope=SimpleNamespace(name="hana"), record={"remote_host": "mac"}),
                  root / "targets/second": SimpleNamespace(scope=SimpleNamespace(name="bevy"),
                                                           record={"remote_host": "second-host"})}
        leases = tuple(floor_claims.HeldMirror(floor_claims.MirrorIdentity(host, "mirror"), "holder")
                       for host in ("first-host", "second-host", "localhost"))

        def read_claims(paths: mac_test.StatePaths) -> tuple[object, ...]:
            return (claims[paths.directory],)

        for host, repositories, hosts in (
                ("first-host", ["hana"], ["first-host", "localhost"]),
                ("second-host", ["bevy"], ["second-host", "localhost"]),
                ("natedev", ["bevy", "hana"], ["first-host", "second-host", "localhost"])):
            with (self.subTest(host=host), redirect_stdout(io.StringIO()) as output,
                  mock.patch.object(mac_test, "read_claims", side_effect=read_claims),
                  mock.patch.object(remote_copy_records, "held_remote_mirrors", return_value=leases)):
                self.assertEqual(floor_claims.serve(host), 0)
            reply = cast(dict[str, list[object]], json.loads(output.getvalue()))
            self.assertEqual(reply["repositories"], repositories)
            self.assertEqual([cast(dict[str, str], mirror)["host"] for mirror in reply["mirrors"]], hosts)

    def test_a_shared_host_name_or_a_mac_outside_targets_hides_no_claim(self) -> None:
        root = self.setUpTwoMacs()
        config = root / "config/build_targets.conf"
        configured = config.read_text().replace("sync.hosts.mac=", "sync.hosts.mac=Mac,")
        both = floor_claims.ClaimSources(("", "second"))
        for targets in ("second,mac,natedev", "second,natedev", "mac,natedev", "natedev"):
            _ = config.write_text(configured.replace("targets=second,mac,natedev", f"targets={targets}"))
            with self.subTest(targets=targets):
                self.assertEqual(floor_claims.claim_sources("Mac"), both)
                self.assertEqual(floor_claims.claim_sources("natedev"), both)
                self.assertEqual(floor_claims.claim_sources("second-host").targets, ("second",))
                self.assertEqual(floor_claims.claim_sources("first-host").targets, ("",))

    def test_the_saved_claims_of_a_mac_that_left_the_registry_count(self) -> None:
        root = self.setUpTwoMacs()
        for folder in ("left/claims", "fenced/lost-mac-fences", "natedev/claims", "empty/claims"):
            (root / "targets" / folder).mkdir(parents=True)
            if not folder.startswith("empty"):
                _ = (root / "targets" / folder / "claim.json").write_text("{}")
        for host in ("left-host", "natedev"):
            with self.subTest(host=host):
                self.assertEqual(floor_claims.claim_sources(host).targets, ("", "second", "fenced", "left"))
        self.assertEqual(floor_claims.claim_sources("second-host").targets, ("second",))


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
        self.assertEqual(commands[0][-3:], ["--serve", "--host", "mac"])
        self.assertEqual(snapshot.repositories, frozenset({"hana"}))

    def test_off_natedev_without_local_only_also_asks_natedev(self) -> None:
        commands: list[list[str]] = []

        def reply(command: list[str], deadline: float) -> object:
            del deadline
            commands.append(command)
            host = "remote" if command[0] == "ssh" else "local"
            folders = [{"path": str(root / host / "work"), "session": host, "what": "tests"}, {}]
            return {"repositories": ["hana", host], "mirrors": [], "worktrees": folders}

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with (mock.patch.object(store, "host_name", return_value="mac"),
              mock.patch.object(floor_claims, "claim_reader_reply", side_effect=reply)):
            snapshot = floor_claims.read_claims(5)
        self.assertEqual([command[0] for command in commands][1:], ["ssh"])
        self.assertTrue(commands[1][-1].endswith(" --host mac"))
        for host in ("local", "remote"):
            with self.subTest(host=host):
                self.assertEqual(snapshot.clone_claim(root / "original", root / host),
                                 floor_claims.RepositoryClaimHolder(host, "tests"))
        self.assertIsInstance(snapshot.clone_claim(root / "other", root / "other"),
                              floor_claims.UnknownClaimHolder)
