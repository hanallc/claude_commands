"""Test live configuration for the shared agent scope."""

from contextlib import redirect_stderr
from functools import cached_property
import io
import os
from pathlib import Path
import sys
import tempfile
from typing import override
import unittest
from unittest.mock import patch

from scripts.lib import agent_scope, conf, process_stop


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


class ApplyAgentScopesTests(unittest.TestCase):
    @cached_property
    def root(self) -> Path:
        return Path(self.enterContext(tempfile.TemporaryDirectory()))

    @cached_property
    def slice(self) -> Path:
        return self.root / "user.slice/app-agents.slice"

    @override
    def setUp(self) -> None:
        self.slice.mkdir(parents=True)
        _ = (self.root / "codex_daemon.conf").write_text(f"agents_slice=app-agents.slice\n{_memory('2.5')}")
        systemctl = self.root / "systemctl"
        _ = systemctl.write_text(
            '#!/bin/sh\n'
            + 'if [ "$2" = show ] && [ "$6" = app-agents.slice ]; then\n'
            + '  printf "%s\\n" "/user.slice/app-agents.slice"\n'
            + '  exit 0\n'
            + 'fi\n'
            + 'printf "%s\\n" "$*" >> "$CONF_DIR/updates"\n'
            + 'if [ "$4" = a-refused.scope ]; then\n'
            + '  printf "scope refused\\nsecond detail\\n" >&2\n'
            + '  printf "scope disappeared\\n"\n'
            + '  exit 1\n'
            + 'fi\n')
        systemctl.chmod(0o755)
        self.enterContext(patch.dict(os.environ, {"PATH": str(self.root), "CONF_DIR": str(self.root)}, clear=True))
        _ = self.enterContext(patch.object(process_stop, "SYSTEM_CGROUP_ROOT", self.root))
        _ = self.enterContext(patch.object(sys, "platform", "linux"))

    def scope(self, name: str, high: str) -> None:
        path = self.slice / name
        path.mkdir(parents=True)
        _ = (path / "memory.high").write_text(f"{high}\n")

    def test_apply_updates_only_direct_scopes_with_a_high_limit(self) -> None:
        self.scope("a-capped.scope", "6")
        self.scope("b-uncapped.scope", "max")
        self.scope("c-other.service", "6")
        self.scope("d-inner.slice/e-nested.scope", "6")
        properties = [value.removeprefix("--property=") for value in agent_scope.agent_memory_properties()[:-1]]
        self.assertEqual(agent_scope.main(["apply"]), 0)
        self.assertEqual((self.root / "updates").read_text().splitlines(),
                         [" ".join(["--user", "set-property", "--runtime", "a-capped.scope", *properties])])

    def test_apply_continues_after_scope_refusal(self) -> None:
        self.scope("a-refused.scope", "6")
        (self.slice / "b-gone.scope").mkdir()
        self.scope("c-updated.scope", "6")
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(agent_scope.main(["apply"]), 1)
        self.assertEqual([line.split()[3] for line in (self.root / "updates").read_text().splitlines()],
                         ["a-refused.scope", "c-updated.scope"])
        lines = errors.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("a-refused.scope: stderr: second detail stdout: scope disappeared", lines[0])
        self.assertIn("b-gone.scope:", lines[1])

    def test_apply_does_nothing_outside_linux(self) -> None:
        with patch.object(sys, "platform", "darwin"), patch.object(conf, "read") as read:
            self.assertEqual(agent_scope.main(["apply"]), 0)
        read.assert_not_called()
