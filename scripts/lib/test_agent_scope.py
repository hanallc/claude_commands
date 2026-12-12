"""Test live configuration for the shared agent scope."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.lib import agent_scope


def _memory(swap_gib: str = "2") -> str:
    return "".join(f"# range: 0..\nagent_memory.{key}={value}\n"
                   for key, value in (("high_gib", "6"), ("max_gib", "10"), ("swap_max_gib", swap_gib)))


class AgentScopeTests(unittest.TestCase):
    def test_probe_uses_each_live_slice_value(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stub = root / "systemd-run"
            _ = stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$CONF_DIR/probe"\n')
            stub.chmod(0o755)
            with patch.dict(os.environ, {"PATH": directory, "CONF_DIR": directory}, clear=True):
                for slice_name in ("app-first.slice", "app-second.slice"):
                    _ = (root / "codex_daemon.conf").write_text(f"agents_slice={slice_name}\n{_memory()}")
                    prefix, reason = agent_scope.agent_scope_prefix()
                    self.assertEqual(reason, "")
                    self.assertEqual((root / "probe").read_text().splitlines(), [*prefix[1:], "true"])
                    self.assertIn(f"--slice={slice_name}", prefix)

    def test_each_scope_takes_the_memory_limit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stub = root / "systemd-run"
            _ = stub.write_text("#!/bin/sh\nexit 0\n")
            stub.chmod(0o755)
            _ = (root / "codex_daemon.conf").write_text(f"agents_slice=app-agents.slice\n{_memory('2.5')}")
            with patch.dict(os.environ, {"PATH": directory, "CONF_DIR": directory}, clear=True):
                prefix, reason = agent_scope.agent_scope_prefix()
        self.assertEqual(reason, "")
        self.assertEqual(prefix[prefix.index("--slice=app-agents.slice") + 1:prefix.index("--")],
                         [f"--property=MemoryHigh={6 * 1024 ** 3}", f"--property=MemoryMax={10 * 1024 ** 3}",
                          f"--property=MemorySwapMax={int(2.5 * 1024 ** 3)}", "--property=OOMPolicy=continue"])

    def test_run_starts_the_command_in_its_own_limited_scope(self) -> None:
        prefix = ["/bin/systemd-run", "--user", "--scope", "--property=MemoryMax=1", "--"]
        with (patch.object(agent_scope, "agent_scope_prefix", return_value=(prefix, "")),
              patch.object(os, "execvp") as execvp):
            _ = agent_scope.main(["run", "--", "hana", "--flag"])
        execvp.assert_called_once_with("/bin/systemd-run", [*prefix, "hana", "--flag"])

    def test_run_refuses_without_a_scope_or_a_command(self) -> None:
        with patch.object(agent_scope, "agent_scope_prefix", return_value=([], "probe failed")):
            self.assertEqual(agent_scope.main(["run", "--", "hana"]), 1)
        self.assertEqual(agent_scope.main(["run", "--"]), 2)
        self.assertEqual(agent_scope.main(["hana"]), 2)
