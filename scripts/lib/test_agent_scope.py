"""Test live configuration for the shared agent scope."""

from contextlib import redirect_stderr, redirect_stdout
from functools import cached_property
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from typing import override
import unittest
from unittest.mock import patch

from scripts.lib import agent_scope, conf, file_lock, process_stop


def _memory(swap_gib: str = "2") -> str:
    return "".join(f"# range: 0..\nagent_memory.{key}={value}\n"
                   for key, value in (("high_gib", "6"), ("max_gib", "10"), ("swap_max_gib", swap_gib)))


class AgentScopeTests(unittest.TestCase):
    def test_detached_run_uses_the_configured_agent_slice(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _ = (Path(directory) / "codex_daemon.conf").write_text(f"agents_slice=app-test.slice\n{_memory()}")
            with patch.dict(os.environ, {"CONF_DIR": directory, "PATH": directory,
                                         process_stop.DETACHED_SLICE_ENV: "builds-detached-test.slice"}, clear=True):
                slices = [arg for arg in agent_scope.agent_scope_command() if arg.startswith("--slice=")]
                self.assertEqual(slices, ["--slice=app-test.slice"])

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


class MigrateAgentScopesTests(unittest.TestCase):
    @cached_property
    def root(self) -> Path:
        return Path(self.enterContext(tempfile.TemporaryDirectory()))

    @cached_property
    def slice(self) -> Path:
        return self.root / "user.slice/app-agents.slice"

    @cached_property
    def writes(self) -> list[list[str]]:
        return []

    source: Path = Path()

    @cached_property
    def handles(self) -> dict[int, int]:
        return {}

    @cached_property
    def scenarios(self) -> dict[str, str]:
        return {}

    def pane(self, scenario: str, pids: str) -> Path:
        name = f"run-p{100 + len(self.scenarios)}-i123.scope"
        self.scenarios[name] = scenario
        return self.scope(name, pids)

    def open_pid(self, pid: int) -> int:
        if self.scenarios[self.source.name] == "denied.scope":
            raise PermissionError("pidfd")
        if self.scenarios[self.source.name] == "reuse.scope" and pid == 42:
            _ = (self.source / "cgroup.procs").write_text("43")
        descriptor = os.open(os.devnull, os.O_RDONLY)
        self.handles[descriptor] = pid
        return descriptor

    @override
    def setUp(self) -> None:
        self.slice.mkdir(parents=True)
        _ = (self.root / "codex_daemon.conf").write_text(f"agents_slice=app-agents.slice\n{_memory()}")
        self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(self.root), "XDG_RUNTIME_DIR": str(self.root)}))
        _ = self.enterContext(patch.object(process_stop, "SYSTEM_CGROUP_ROOT", self.root))
        _ = self.enterContext(patch.object(process_stop, "PROC", self.root / "proc"))
        _ = self.enterContext(patch.object(sys, "platform", "linux"))
        _ = self.enterContext(patch.object(subprocess, "run", self.systemd))
        _ = self.enterContext(patch.object(process_stop, "cgroup_path", return_value=Path("/other.scope")))
        _ = self.enterContext(patch.object(os, "pidfd_open", self.open_pid, create=True))

    def scope(self, name: str, pids: str) -> Path:
        scope = self.slice / name
        scope.mkdir(parents=True)
        _ = (scope / "cgroup.events").write_text("frozen 0")
        _ = (scope / "cgroup.procs").write_text(pids)
        return scope

    def systemd(self, command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        self.assertEqual(_options["timeout"], 2)
        unit = command[-1]
        if command[2] == "is-active":
            return subprocess.CompletedProcess(command, 3 if self.scenarios.get(self.source.name) == "absent.scope" else 0, "", "")
        if command[2] == "show":
            if unit == self.slice.name:
                return subprocess.CompletedProcess(command, 0, "/user.slice/app-agents.slice\n", "")
            self.source = self.slice / unit
            policy = "continue" if self.scenarios.get(unit) == "safe.scope" else "stop"
            parent = "other.slice" if self.scenarios.get(unit) == "other.scope" else self.slice.name
            info = (f"Slice={parent}\nControlGroup=/user.slice/{parent}/{unit}\nSubState=running\n"
                    f"OOMPolicy={policy}\nActiveEnterTimestamp=Tue 2026-12-08 00:01:02 EST\n")
            return subprocess.CompletedProcess(command, 0, info, "")
        self.writes.append(command)
        if command[0] == "systemd-run":
            self.assertIn("--on-active=12s", command)
            self.assertEqual(command[-5:], ["systemctl", "--user", "thaw", "--", unit])
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[2] == "thaw":
            self.source = self.slice / unit
        members = self.source / "cgroup.procs"
        name = self.scenarios[self.source.name]
        if command[2] == "freeze":
            _ = (self.source / "cgroup.freeze").write_text("1")
            if name == "freeze.scope":
                return subprocess.CompletedProcess(command, 1, "", "freeze failed")
            if name == "missing.scope":
                (self.source / "cgroup.events").unlink()
            else:
                frozen = int(name != "unfrozen.scope")
                _ = (self.source / "cgroup.events").write_text(f"frozen {frozen}\n")
            if name == "signal.scope":
                signal.raise_signal(self.interrupt)
            if name == "timeout.scope":
                raise subprocess.TimeoutExpired(command, 2)
            if name == "fork.scope":
                _ = members.write_text("42 43 44")
            if name == "churn.scope":
                _ = members.write_text("43 44")
        elif command[2] == "thaw":
            if name == "slow-thaw.scope":
                raise subprocess.TimeoutExpired(command, 2)
            if name == "thaw.scope":
                return subprocess.CompletedProcess(command, 1, "", "thaw failed")
            _ = (self.source / "cgroup.freeze").write_text("0")
            _ = (self.source / "cgroup.events").write_text("frozen 0")
        elif command[0] == "busctl":
            self.assertEqual((self.source / "cgroup.freeze").read_text(), "1")
            if name == "slow-move.scope":
                raise subprocess.TimeoutExpired(command, 2)
            if name == "partial-timeout.scope":
                _ = members.write_text("43")
                raise subprocess.TimeoutExpired(command, 2)
            index = command.index("PIDFDs")
            count = int(command[index + 2])
            descriptors = tuple(map(int, command[index + 3:index + 3 + count]))
            self.assertEqual(_options["pass_fds"], descriptors)
            self.assertEqual([self.handles[fd] for fd in descriptors], sorted(map(int, members.read_text().split())))
            if name in ("bad.scope", "thaw.scope"):
                return subprocess.CompletedProcess(command, 1, "", "refused")
            if name == "exit.scope":
                _ = members.write_text("")
                return subprocess.CompletedProcess(command, 1, "", "process exited")
        elif command[2] == "start":
            if name == "start.scope":
                return subprocess.CompletedProcess(command, 1, "", "start failed")
            if name != "partial.scope":
                _ = members.write_text("")
        return subprocess.CompletedProcess(command, 0, "", "")

    def test_move_only_running_stop_scopes_in_selected_slice(self) -> None:
        old = self.pane("old.scope", "42\n43\n")
        for name in ("safe.scope", "other.scope"):
            _ = self.pane(name, "99")
        for name in ("other.service", "sub.slice/run-p123-i4.scope"):
            _ = self.scope(name, "99")
        _ = self.pane("empty.scope", "")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(agent_scope.main(["migrate-oom"]), 0)
        timer, freeze, bus, start, thaw, stop = self.writes
        self.assertIn("--unit=agent-oom-thaw-run-p100-i123.timer", timer)
        self.assertEqual(stop[2:], ["stop", "--", "agent-oom-thaw-run-p100-i123.timer"])
        self.assertEqual((freeze[2], thaw[2]), ("freeze", "thaw"))
        self.assertIn("StartTransientUnit", bus)
        self.assertNotIn("Delegate", bus)
        self.assertIn("PIDFDs ah 2", " ".join(bus))
        self.assertIn("Slice s app-agents.slice OOMPolicy s continue", " ".join(bus))
        for limit in agent_scope.agent_memory_properties(runtime=True):
            self.assertIn(limit.replace("=", " t "), " ".join(bus))
        self.assertEqual(start[-1], bus[bus.index("StartTransientUnit") + 2])
        self.assertEqual((old / "cgroup.procs").read_text(), "")

    def test_scope_moves_only_the_named_pane(self) -> None:
        other = self.pane("old.scope", "42")
        target = self.pane("working.scope", "43")
        frozen = self.pane("owned.scope", "44")
        _ = (frozen / "cgroup.events").write_text("frozen 1")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(agent_scope.main(["migrate-oom", "--scope", target.name]), 0)
        self.assertEqual((target / "cgroup.procs").read_text(), "")
        self.assertEqual((other / "cgroup.procs").read_text(), "42")
        self.assertEqual((frozen / "cgroup.events").read_text(), "frozen 1")
        self.assertEqual(sum(command[0] == "busctl" for command in self.writes), 1)

    def test_scope_refuses_unknown_and_non_pane_names(self) -> None:
        pane = self.pane("old.scope", "42")
        custom = self.scope("custom.scope", "43")
        outside = self.pane("other.scope", "44")
        for name in ("run-p999-i123.scope", custom.name, outside.name, "../" + pane.name):
            with self.subTest(name=name), redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(agent_scope.main(["migrate-oom", "--scope", name]), 1)
                self.assertIn(name, errors.getvalue())
                self.assertEqual(self.writes, [])

    def test_scope_refuses_a_busy_lock(self) -> None:
        pane = self.pane("old.scope", "42")
        lock = self.root / "agent-scope-migrate-oom.lock"
        with (file_lock.exclusive(lock, wait=False), redirect_stderr(io.StringIO()) as errors,
              patch.object(agent_scope, "_scopes") as scan):
            self.assertEqual(agent_scope.main(["migrate-oom", "--scope", pane.name]), 1)
        self.assertIn(str(lock), errors.getvalue())
        scan.assert_not_called()
        self.assertEqual(self.writes, [])

    def test_scope_dry_run_lists_only_the_named_pane(self) -> None:
        _ = self.pane("old.scope", "42")
        target = self.pane("working.scope", "43")
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(agent_scope.main(["migrate-oom", "--dry-run", "--scope", target.name]), 0)
        line, = output.getvalue().splitlines()
        self.assertTrue(line.startswith(target.name + "  "))
        self.assertEqual(self.writes, [])

    def test_scope_reports_each_skip_reason(self) -> None:
        for scenario, members, reason in (("empty.scope", "", "no running processes"),
                                          ("safe.scope", "42", "OOMPolicy=continue"),
                                          ("caller.scope", str(os.getpid()), "caller")):
            pane = self.pane(scenario, members)
            with self.subTest(scenario=scenario), redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(agent_scope.main(["migrate-oom", "--scope", pane.name]), 0)
                line, = errors.getvalue().splitlines()
                self.assertIn(pane.name, line)
                self.assertIn("skipped", line)
                self.assertIn(reason, line)
                self.assertEqual(self.writes, [])

    def test_scope_reports_move_failure(self) -> None:
        pane = self.pane("bad.scope", "42")
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(agent_scope.main(["migrate-oom", "--scope", pane.name]), 1)
        self.assertIn(pane.name, errors.getvalue())
        self.assertIn("refused", errors.getvalue())
        self.assertEqual((pane / "cgroup.freeze").read_text(), "0")

    def test_second_command_refuses_before_recovery_in_both_modes(self) -> None:
        pane = self.pane("old.scope", "42")
        lock = self.root / "agent-scope-migrate-oom.lock"

        def check_lock(scope: Path) -> bool:
            self.assertEqual(scope, pane)
            with patch.object(agent_scope, "_scopes") as scan:
                for args in (["migrate-oom"], ["migrate-oom", "--dry-run"]):
                    with redirect_stderr(io.StringIO()) as errors:
                        self.assertEqual(agent_scope.main(args), 1)
                    self.assertEqual(errors.getvalue().splitlines(), [f"agent_scope: another migration holds {lock}"])
                scan.assert_not_called()
            return "frozen 1" in (scope / "cgroup.events").read_text()

        with patch.object(agent_scope, "_frozen", side_effect=check_lock), redirect_stdout(io.StringIO()):
            self.assertEqual(agent_scope.main(["migrate-oom", "--dry-run"]), 0)
            self.assertEqual(agent_scope.main(["migrate-oom"]), 0)
        self.assertEqual((pane / "cgroup.procs").read_text(), "")

    def test_skip_direct_tests_and_other_stop_scopes(self) -> None:
        names = ("claude-direct-test-9a1792af1c0f141ff9e740cdc5048791.scope", "custom.scope",
                 "run-p42.scope", "run-p42-i5-extra.scope", "run-p42-ix.scope")
        scopes = [self.scope(name, "42") for name in names]
        with redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(agent_scope.main(["migrate-oom", "--dry-run"]), 0)
            self.assertEqual(agent_scope.main(["migrate-oom"]), 0)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(errors.getvalue().splitlines(),
                         [f"agent_scope: {name}: skipped non-pane scope" for name in sorted(names)])
        self.assertEqual(self.writes, [])
        for scope in scopes:
            self.assertEqual((scope / "cgroup.procs").read_text(), "42")

    def test_dry_run_lists_candidates_without_writes(self) -> None:
        _ = self.pane("old.scope", "42\n43")
        _ = self.pane("safe.scope", "99")
        proc = self.root / "proc/42"
        proc.mkdir(parents=True)
        _ = (proc / "stat").write_text("42 (zsh) S " + "0 " * 19)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(agent_scope.main(["migrate-oom", "--dry-run"]), 0)
        self.assertEqual(output.getvalue().splitlines(), ["run-p100-i123.scope  Tue 2026-12-08 00:01:02 EST  2  zsh"])
        self.assertEqual(self.writes, [])

    def test_failure_and_incomplete_move_do_not_stop_later_moves(self) -> None:
        bad = self.pane("bad.scope", "12")
        partial = self.pane("partial.scope", "13")
        last = self.pane("working.scope", "14")
        with redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()):
            self.assertEqual(agent_scope.main(["migrate-oom"]), 1)
        self.assertEqual(len(errors.getvalue().splitlines()), 2)
        self.assertIn(bad.name, errors.getvalue())
        self.assertIn(partial.name, errors.getvalue())
        self.assertEqual((last / "cgroup.procs").read_text(), "")

    def test_exit_during_move_leaves_an_empty_scope(self) -> None:
        _ = self.pane("exit.scope", "42\n43")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(agent_scope.main(["migrate-oom"]), 0)
        self.assertEqual(sum(cmd[0] == "busctl" for cmd in self.writes), 1)

    def test_skip_caller_in_both_modes(self) -> None:
        own = self.pane("caller.scope", str(os.getpid()))
        parent = self.pane("parent.scope", "42")
        caller = Path("/user.slice/app-agents.slice") / parent.name / "child"
        for args in (["migrate-oom"], ["migrate-oom", "--dry-run"]):
            with (patch.object(process_stop, "cgroup_path", return_value=caller),
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(agent_scope.main(args), 0)
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(len(errors.getvalue().splitlines()), 2)
            self.assertIn(own.name, errors.getvalue())
            self.assertIn(parent.name, errors.getvalue())
            self.assertEqual(self.writes, [])

    def test_membership_changes_before_freeze_and_during_pidfd_open(self) -> None:
        for name, count in (("fork.scope", 3), ("churn.scope", 2), ("reuse.scope", 1)):
            with self.subTest(name=name), redirect_stdout(io.StringIO()):
                self.writes.clear()
                old = self.pane(name, "42 43")
                self.assertEqual(agent_scope.main(["migrate-oom"]), 0)
                self.assertIn(f"PIDFDs ah {count}", " ".join(self.writes[-4]))
                self.assertEqual((old / "cgroup.procs").read_text(), "")
                self.assertEqual((old / "cgroup.freeze").read_text(), "0")

    def test_thaw_on_each_failure(self) -> None:
        names = ("freeze", "missing", "unfrozen", "denied", "bad", "start", "partial", "thaw")
        scopes = [self.pane(name + ".scope", "42") for name in names]
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(agent_scope.main(["migrate-oom"]), 1)
        self.assertEqual(len(errors.getvalue().splitlines()), len(scopes))
        for scope in scopes:
            self.assertIn(scope.name, errors.getvalue())
            self.assertEqual((scope / "cgroup.freeze").read_text(), "0")

    interrupt: int = signal.SIGTERM

    def test_signal_thaws_before_exit(self) -> None:
        old = self.pane("signal.scope", "42")
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            self.interrupt = sig
            previous = signal.getsignal(sig)
            with self.assertRaises(SystemExit) as raised:
                _ = agent_scope.main(["migrate-oom"])
            self.assertEqual(raised.exception.code, 128 + sig)
            self.assertEqual((old / "cgroup.freeze").read_text(), "0")
            self.assertEqual(self.writes[-1][2], "stop")
            self.assertEqual(signal.getsignal(sig), previous)

    def test_timeouts_fail_and_thaw(self) -> None:
        scopes = [self.pane(name + ".scope", "42") for name in ("timeout", "slow-move", "slow-thaw")]
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(agent_scope.main(["migrate-oom"]), 1)
        self.assertEqual(errors.getvalue().count("timed out"), 3)
        for scope in scopes:
            self.assertEqual((scope / "cgroup.freeze").read_text(), "0")

    def test_partial_timeout_thaws_and_reports_without_another_move(self) -> None:
        old = self.pane("partial-timeout.scope", "42 43")
        with redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(agent_scope.main(["migrate-oom"]), 1)
        self.assertEqual(output.getvalue(), "")
        self.assertIn(old.name, errors.getvalue())
        self.assertIn("timed out", errors.getvalue())
        self.assertEqual(sum(cmd[0] == "busctl" for cmd in self.writes), 1)
        self.assertEqual((old / "cgroup.procs").read_text(), "43")
        self.assertEqual((old / "cgroup.freeze").read_text(), "0")

    def test_recover_frozen_panes_with_and_without_a_timer(self) -> None:
        owned = self.pane("owned.scope", "42")
        absent = self.pane("absent.scope", "43")
        for scope in (owned, absent):
            _ = (scope / "cgroup.events").write_text("frozen 1")
        with redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()):
            self.assertEqual(agent_scope.main(["migrate-oom", "--dry-run"]), 0)
            self.assertEqual(self.writes, [])
            self.assertEqual(errors.getvalue().count("frozen 1"), 2)
            self.assertEqual(agent_scope.main(["migrate-oom"]), 0)
        self.assertEqual(errors.getvalue().count("frozen 1"), 4)
        self.assertEqual(self.writes[0][2:], ["thaw", "--", owned.name])
        self.assertEqual(self.writes[1][2], "stop")
        self.assertEqual(self.writes[2][2:], ["thaw", "--", absent.name])
        self.assertEqual((absent / "cgroup.events").read_text(), "frozen 0")

    def test_expired_timer_window_prevents_freeze(self) -> None:
        _ = self.pane("old.scope", "42")
        with patch.object(time, "monotonic", side_effect=[0, 13]), redirect_stderr(io.StringIO()):
            self.assertEqual(agent_scope.main(["migrate-oom"]), 1)
        self.assertFalse(any(cmd[2] == "freeze" for cmd in self.writes))

    def test_timer_can_thaw_after_command_crash(self) -> None:
        old = self.pane("old.scope", "42")
        with patch.object(agent_scope, "_thaw", side_effect=SystemExit), redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit):
                _ = agent_scope.main(["migrate-oom"])
        timer = self.writes[0]
        self.assertEqual(timer[0], "systemd-run")
        self.assertEqual(self.writes[1][2], "freeze")
        self.assertEqual((old / "cgroup.freeze").read_text(), "1")
        _ = self.systemd(timer[timer.index("--") + 1:], timeout=2)
        self.assertEqual((old / "cgroup.freeze").read_text(), "0")
