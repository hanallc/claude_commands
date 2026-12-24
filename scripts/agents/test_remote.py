"""Tests for the cross-machine shutdown command transport."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import TypedDict, cast, final, override
from unittest.mock import patch

from scripts.agents.test_support import linux_process_fixture, ShutdownSendLeaf, ShutdownTestCase, write_machine_config
from scripts.agents import remote, status_entry
from scripts.lib import peer_reach
from scripts.mac_test.mac_ssh_test_support import hidden_exit_codes, real_exit_codes
from scripts.accounts import role_map
from scripts.production import staff


class SshInvocation(TypedDict):
    arguments: list[str]
    stdin: str


@final
class RemoteTests(ShutdownTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root = Path()
        self.bin = Path()
        self.log = Path()

    @override
    def setUp(self) -> None:
        configuration = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_machine_config(configuration)
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(configuration)})))
        super().setUp()
        _ = self.enterContext(real_exit_codes())
        linux_process_fixture(self)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "ssh.json"
        ssh = self.bin / "ssh"
        _ = ssh.write_text(
            f"""#!{sys.executable}
import json
import os
from pathlib import Path
import sys
import time

Path(os.environ["SHUTDOWN_TEST_SSH_LOG"]).write_text(json.dumps({{
    "arguments": sys.argv[1:],
    "stdin": sys.stdin.read(),
}}))
time.sleep(float(os.environ.get("SHUTDOWN_TEST_DELAY", "0")))
print(os.environ.get("SHUTDOWN_TEST_OUTPUT", "remote output"))
status = os.environ.get("SHUTDOWN_TEST_REMOTE_STATUS")
if status is not None:
    print("rc=" + status)
if "SHUTDOWN_TEST_PEER_EXIT" in os.environ:
    print("\\npeer_exit=" + os.environ["SHUTDOWN_TEST_PEER_EXIT"])
raise SystemExit(int(os.environ.get("SHUTDOWN_TEST_SSH_STATUS", "0")))
""",
            encoding="utf-8",
        )
        ssh.chmod(0o755)
        environment = {
            **os.environ,
            "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
            "SHUTDOWN_TEST_SSH_LOG": str(self.log),
        }
        patch_dict_context: object = cast(
            object,
            self.enterContext(patch.dict(os.environ, environment, clear=True)),
        )
        del patch_dict_context
        self.allow_leaf(ShutdownSendLeaf.RUN_REMOTE)

    def test_failed_peer_restart_preserves_the_desktop_refusal_in_json_lines(self) -> None:
        refusal = "the Mac desktop is not signed in: restart from the Mac"
        payload = json.dumps({"machine": "Mac", "label": "claude2", "outcome": "partial",
                              "lines": [refusal], "no_remote_control": [], "refused": []})
        with patch.dict(os.environ, {"SHUTDOWN_TEST_OUTPUT": payload, "SHUTDOWN_TEST_REMOTE_STATUS": "1"}):
            code, output = remote.run_remote(["up", "owner@example.com", "--here", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(output, payload)
        self.assertIn("up owner@example.com --here --json", self.invocation()["arguments"][-1])

    def invocation(self) -> SshInvocation:
        decoded = cast(object, json.loads(self.log.read_text(encoding="utf-8")))
        assert isinstance(decoded, dict)
        values = cast(dict[str, object], decoded)
        arguments = values.get("arguments")
        stdin = values.get("stdin")
        assert isinstance(arguments, list)
        argument_values = cast(list[object], arguments)
        assert all(isinstance(item, str) for item in argument_values)
        assert isinstance(stdin, str)
        return SshInvocation(arguments=cast(list[str], argument_values), stdin=stdin)

    def test_remote_status_line_controls_return_code(self) -> None:
        os.environ["SHUTDOWN_TEST_REMOTE_STATUS"] = "3"

        status, output = remote.run_remote(
            ["status", "claude2", "--json"], stdin="request body"
        )

        self.assertEqual((status, output), (3, "remote output"))
        called = self.invocation()
        self.assertEqual(called["arguments"][:5], [*peer_reach.ssh_options(), "mac"])
        self.assertEqual(called["stdin"], "request body")
        self.assertNotIn("ServerAliveInterval=15", called["arguments"])
        self.assertNotIn("ServerAliveCountMax=4", called["arguments"])
        command = called["arguments"][5]
        self.assertIn('"$HOME/.claude/scripts/lib/py"', command)
        self.assertIn('"$HOME/.claude/scripts/agents/shutdown.py"', command)
        self.assertIn("status claude2 --json", command)
        self.assertTrue(command.endswith('; printf "rc=%s\\n" $?'))

        authority = status_entry.PeerStatusAuthority(staff.snapshot(), role_map.RoleMap({"units": "claude2"}, "codex1"))
        result = remote.run_remote(["status", "claude2", "--json", "--here"], stdin=authority.encode())
        self.assertEqual(result, (status, output))
        called = self.invocation()
        self.assertTrue(called["arguments"][5].startswith("AGENTS_STATUS_STAFF_STDIN=1 "))
        self.assertEqual(status_entry.decode_peer_status_authority(called["stdin"]), authority)

    def test_the_exit_code_of_the_mac_leaves_the_answer_of_the_command_intact(self) -> None:
        for peer_exit, expected in (("0", (3, "remote output")), (None, (255, "remote output\nrc=3"))):
            environment = {"SHUTDOWN_TEST_REMOTE_STATUS": "3"}
            if peer_exit is not None:
                environment["SHUTDOWN_TEST_PEER_EXIT"] = peer_exit
            with self.subTest(peer_exit=peer_exit), hidden_exit_codes(), patch.dict(os.environ, environment):
                self.assertEqual(remote.run_remote(["status", "claude2", "--json"], stdin="body"), expected)
                self.assertEqual(remote.run_remote(["pause"], limit=remote.WhileLinkAlive(kind="while link alive"),
                                                   progress=self.fail), expected)

    def test_missing_remote_status_line_is_unreachable(self) -> None:
        _ = os.environ.pop("SHUTDOWN_TEST_REMOTE_STATUS", None)
        os.environ["SHUTDOWN_TEST_OUTPUT"] = "partial output"

        status, output = remote.run_remote(["status", "owner@example.com", "--json"])

        self.assertEqual(status, 255)
        self.assertEqual(output, "partial output")

    def test_while_link_alive_leaves_link_bounds_in_the_ssh_config(self) -> None:
        os.environ["SHUTDOWN_TEST_REMOTE_STATUS"] = "0"

        status, _ = remote.run_remote(
            ["stop", "owner@example.com"],
            limit=remote.WhileLinkAlive(kind="while link alive"),
        )

        self.assertEqual(status, 0)
        called = self.invocation()
        self.assertEqual(called["arguments"][:5], [*peer_reach.ssh_options(), "mac"])

    def test_while_link_alive_waits_for_remote_status_beyond_a_time_limit(
        self,
    ) -> None:
        os.environ["SHUTDOWN_TEST_DELAY"] = "2"
        os.environ["SHUTDOWN_TEST_REMOTE_STATUS"] = "7"

        linked_status, _ = remote.run_remote(
            ["stop", "owner@example.com"],
            limit=remote.WhileLinkAlive(kind="while link alive"),
        )
        limited_status, _ = remote.run_remote(
            ["stop", "owner@example.com"],
            limit=remote.TimeLimit(kind="time limit", seconds=1),
        )

        self.assertEqual(linked_status, 7)
        self.assertEqual(limited_status, 255)

    def test_pause_progress_uses_the_callback_and_preserves_the_final_status(self) -> None:
        step = 'pause-progress {"done": 1, "total": 3}'
        received: list[str] = []
        with patch.dict(os.environ, {"SHUTDOWN_TEST_OUTPUT": step + "\nfixture refused",
                                     "SHUTDOWN_TEST_REMOTE_STATUS": "2"}):
            result = remote.run_remote(["pause", "--all", "units", "--why", "fixture", "--progress"],
                                       limit=remote.WhileLinkAlive(kind="while link alive"), progress=received.append)
        self.assertEqual(received, [step])
        self.assertEqual(result, (2, "fixture refused"))


if __name__ == "__main__":
    _ = unittest.main()
