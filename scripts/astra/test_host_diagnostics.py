"""The host diagnostics MCP server reads host processes and locks and gives Codex consultations its tools."""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest import mock

from scripts.astra import host_diagnostics  # noqa: E402
from scripts.herdr import worker_panes
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


def text(result: host_diagnostics.ToolResult) -> str:
    return result["content"][0]["text"]


def own_command() -> str:
    return Path("/proc/self/cmdline").read_bytes().split(b"\0")[0].decode()


class HostDiagnosticsTests(unittest.TestCase):
    def test_the_tool_list_has_only_the_three_read_only_tools(self) -> None:
        reply = host_diagnostics.answer({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert reply is not None
        tools = cast(list[dict[str, object]], cast(dict[str, object], reply["result"])["tools"])
        self.assertEqual([tool["name"] for tool in tools], ["list_processes", "list_locks", "read_process"])
        for tool in tools:
            self.assertEqual(tool["annotations"], host_diagnostics.READ_ONLY)

    def test_list_processes_shows_this_process_and_keeps_a_match(self) -> None:
        listed = host_diagnostics.call("list_processes", {"match": own_command()})
        self.assertFalse(listed["isError"])
        pids = [line.split("\t")[0] for line in text(listed).splitlines()[1:]]
        self.assertIn(str(os.getpid()), pids)
        everything = text(host_diagnostics.call("list_processes", {})).splitlines()
        self.assertIn("1", [line.split("\t")[0] for line in everything])

    def test_read_process_shows_status_command_line_and_fd_links(self) -> None:
        shown = text(host_diagnostics.call("read_process", {"pid": os.getpid()}))
        self.assertIn(f"Pid:\t{os.getpid()}", shown)
        self.assertIn(own_command(), shown.split("cmdline:", 1)[1])
        self.assertRegex(shown.split("fd links:", 1)[1], r"\n0 -> ")

    def test_a_bad_pid_is_an_error_result(self) -> None:
        for pid in ("x", 0, True, None):
            result = host_diagnostics.call("read_process", {"pid": pid})
            self.assertTrue(result["isError"], pid)
        self.assertTrue(host_diagnostics.call("delete_file", {})["isError"])

    @unittest.skipUnless(shutil.which("lslocks"), "lslocks is not installed")
    def test_list_locks_shows_a_lock_this_process_holds(self) -> None:
        with tempfile.TemporaryFile() as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            listed = host_diagnostics.call("list_locks", {"pid": os.getpid()})
        self.assertFalse(listed["isError"], text(listed))
        lines = text(listed).splitlines()
        self.assertEqual(lines[0], "COMMAND PID TYPE MODE M PATH")
        self.assertIn([str(os.getpid()), "FLOCK", "WRITE"], [line.split()[1:4] for line in lines[1:]])

    def test_list_locks_finds_a_held_lock_once_when_lslocks_omits_it(self) -> None:
        pid = os.getpid()
        with tempfile.NamedTemporaryFile(prefix="held lock ") as held, os.fdopen(os.dup(held.fileno())):
            fcntl.flock(held, fcntl.LOCK_EX)
            with mock.patch.object(shutil, "which", return_value="lslocks"), mock.patch.object(
                subprocess, "run", return_value=subprocess.CompletedProcess(["lslocks"], 0, stdout="")
            ) as run:
                listed = host_diagnostics.list_locks({"pid": pid})
            run.assert_called_once()
            path = held.name.replace(" ", r"\x20")
            rows = [line.split()[1:] for line in listed.splitlines() if line.endswith(path)]
            self.assertEqual(rows, [[str(pid), "FLOCK", "WRITE", "0", path]])

    def test_the_server_answers_over_stdio(self) -> None:
        requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": "read_process", "arguments": {"pid": 1}}},
                    {"jsonrpc": "2.0", "id": 3, "method": "resources/list"}]
        script = Path(host_diagnostics.__file__)
        done = subprocess.run([sys.executable, str(script)], input="\n".join(json.dumps(r) for r in requests) + "\n",
                              capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, check=True)
        replies = [cast(dict[str, object], json.loads(line)) for line in done.stdout.splitlines()]
        self.assertEqual([reply["id"] for reply in replies], [1, 2, 3])
        self.assertEqual(cast(dict[str, object], replies[0]["result"])["protocolVersion"], "2025-06-18")
        self.assertIn("Name:", cast(list[dict[str, str]], cast(dict[str, object], replies[1]["result"])["content"])[0]["text"])
        self.assertEqual(cast(dict[str, object], replies[2]["error"])["code"], -32601)

    def test_the_consultation_launch_adds_the_server_and_keeps_read_only_access(self) -> None:
        policy = worker_panes.astra_review_policy("gpt-6-astra", "xhigh")
        arguments = worker_panes.launch_arguments(policy, "", Path.cwd())
        pairs = [arguments[index:index + 2] for index in range(len(arguments) - 1)]
        self.assertIn(["--sandbox", "read-only"], pairs)
        self.assertIn(["--ask-for-approval", "never"], pairs)
        self.assertIn(["-c", host_diagnostics.codex_config()], pairs)
        self.assertIn('default_tools_approval_mode="approve"', host_diagnostics.codex_config())
        self.assertTrue(host_diagnostics.codex_config().startswith("mcp_servers.host_diagnostics={command="))
        reviewer = worker_panes.launch_arguments(worker_panes.worker_policy(policy.settings), "", Path.cwd())
        self.assertNotIn(host_diagnostics.codex_config(), reviewer)

    def test_every_astra_reviewer_launch_adds_the_server(self) -> None:
        settings = worker_panes.astra_review_policy("gpt-6-astra", "xhigh").settings
        with mock.patch.object(worker_panes, "role_launch_settings", return_value=settings):
            unit_route = worker_panes.launch_policy("astra-reviewer")
            code_reviewer = worker_panes.launch_policy("review")
        held = replace(unit_route, tools=worker_panes.ToolAccess.DOCUMENT_REVIEW)
        for name, policy in (("unit route", unit_route), ("held reviewer", held)):
            with self.subTest(name):
                arguments = worker_panes.launch_arguments(policy, "", Path.cwd())
                pairs = [arguments[index:index + 2] for index in range(len(arguments) - 1)]
                self.assertIn(["-c", host_diagnostics.codex_config()], pairs)
                self.assertIn(["--sandbox", "read-only"], pairs)
        self.assertNotIn(host_diagnostics.codex_config(),
                         worker_panes.launch_arguments(code_reviewer, "", Path.cwd()))


if __name__ == "__main__":
    _ = unittest.main()
