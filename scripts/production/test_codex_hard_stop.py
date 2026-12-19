"""Test account selection and the Linux pidfd stop."""
from __future__ import annotations

import ctypes
import errno
import os
import select
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast, override
from unittest import mock

from scripts.accounts import accounts, moves
from scripts.agents import remote
from scripts.herdr import pane_reader
from scripts.lib import agent_program, conf, process_start
from scripts.lib.process_stop import ProcessLifetime
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import codex_hard_stop, staff
from scripts.production.codex_hard_stop_test_support import isolated_hard_stop, write_process
from scripts.whoami import agent_accounts, usage_store


def _codex_stop_settings(root: Path, claim_check_seconds: float = 0.25) -> dict[str, conf.ConfigRead]:
    shutdown = root / "shutdown.conf"
    _ = shutdown.write_text("# whole: 1..\nkill_grace_seconds=2\n")
    accounts = root / "accounts.conf"
    _ = accounts.write_text(f"""\
# range: 0.01..5
move.mac_codex_claim_check_seconds={claim_check_seconds}
# range: 1..
move.admitted_claim_lease_seconds=30
""")
    return {"shutdown": conf.read(shutdown), "accounts": conf.read(accounts)}


class CodexHardStopTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"STAFF_FILE": str(directory / "staff.json")})))
        _ = self.enterContext(mock.patch.object(moves, "store_file", return_value=directory / "moves.jsonl"))
        _ = self.enterContext(mock.patch.object(codex_hard_stop, "start_new_thread", side_effect=self._inline_probe))
        _ = self.enterContext(mock.patch.object(pane_reader, "native_process", side_effect=OSError("no fixture session")))

    @staticmethod
    def _inline_probe(target: Callable[[], None], args: tuple[()]) -> int:
        target(*args)
        return 1

    def test_live_owner_stops_without_a_claim_lock_or_recovery(self) -> None:
        identity = staff.StaffId("01a145de-ed00-7000-8000-000000000001")
        row = staff.StaffRow(identity, "producer", "live-producer", staff.STAFF_ROOT, current_session=identity)
        leader = ProcessLifetime(41, "fixture-start")
        process = codex_hard_stop.AccountStopProcess(
            codex_hard_stop.AccountProcess(leader, "/opt/codex", ("codex",)), leader)
        prepare = codex_hard_stop._owner_stop_signal  # pyright: ignore[reportPrivateUsage]
        for error in (None, staff.StaffUnreadable("fixture staff unreadable"), ValueError("fixture staff invalid")):
            with (self.subTest(error=error),
                  mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,)),
                                    side_effect=error) as read_staff,
                  mock.patch.object(codex_hard_stop, "leader_session",
                                    return_value=codex_hard_stop.RecordedCodexSession(identity)),
                  mock.patch.object(moves, "claim_lock") as claim,
                  mock.patch.object(accounts, "try_quota_member_move") as recover):
                signalled: list[codex_hard_stop.AccountStopProcess] = []
                plan = prepare(Path("/fixture/.codex1"), "codex", (process,), signalled.append)
                self.assertEqual(plan.processes, (process,))
                plan.signal(process)
                self.assertEqual(signalled, [process])
                read_staff.assert_called_once_with()
                claim.assert_not_called()
                recover.assert_not_called()

    def test_daemon_threads_reads_only_a_live_managed_daemon(self) -> None:
        from scripts.message import codex_daemon

        home = Path("/fixture/.codex1")
        threads = [codex_daemon.DaemonSession("thread-1", "/work", "idle"), codex_daemon.DaemonSession("thread-2", "/work", "active")]
        with isolated_hard_stop() as root:
            _ = write_process(root, 41, 1, b"/opt/codex\0app-server\0--managed-daemon", b"CODEX_HOME=" + os.fsencode(home))
            _ = write_process(root, 42, 1, b"/opt/codex\0resume", b"CODEX_HOME=" + os.fsencode(home))
            with mock.patch.object(codex_daemon, "loaded_sessions", return_value=threads) as loaded:
                self.assertEqual(codex_hard_stop.daemon_threads(home, ProcessLifetime(41, "41")),
                                 codex_hard_stop.DaemonThreads(frozenset({"thread-1", "thread-2"})))
                loaded.assert_called_once_with(home / "app-server-control/app-server-control.sock")
                for leader in (ProcessLifetime(42, "42"), ProcessLifetime(41, "40"), ProcessLifetime(43, "43")):
                    with self.subTest(leader=leader):
                        self.assertIs(codex_hard_stop.daemon_threads(home, leader), codex_hard_stop.CodexSessionUnreadable.CURRENT)
                self.assertEqual(loaded.call_count, 1)
            with mock.patch.object(codex_daemon, "loaded_sessions", return_value=codex_daemon.DaemonUnreadable("fixture")):
                self.assertIs(codex_hard_stop.daemon_threads(home, ProcessLifetime(41, "41")), codex_hard_stop.CodexSessionUnreadable.CURRENT)

    def test_stop_reads_one_unowned_claim_per_leader(self) -> None:
        open_leader = ProcessLifetime(41, "fixture-start")
        claimed_leader = ProcessLifetime(42, "fixture-start")
        processes = tuple(codex_hard_stop.AccountStopProcess(
            codex_hard_stop.AccountProcess(ProcessLifetime(pid, "fixture-start"), "/opt/codex", ("codex",)), leader)
            for pid, leader in ((41, open_leader), (42, claimed_leader), (43, open_leader), (44, claimed_leader)))
        prepare = codex_hard_stop._owner_stop_signal  # pyright: ignore[reportPrivateUsage]
        send = codex_hard_stop._signal_matches  # pyright: ignore[reportPrivateUsage]
        signals: list[codex_hard_stop.AccountStopProcess] = []
        home = Path("/fixture/.codex1")
        with (mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              mock.patch.object(codex_hard_stop, "leader_session", side_effect=[
                  codex_hard_stop.RecordedCodexSession("open"), codex_hard_stop.RecordedCodexSession("claimed")
              ]) as identity,
              mock.patch.object(moves, "native_group_claim_lease", side_effect=[
                  moves.NoAdmittedMemberMove.NONE, moves.AdmittedMoveClaimLease(time.time() + 60)
              ]) as claim):
            plan = prepare(home, "codex", processes, signals.append)
            report = send(plan.processes, plan.signal, codex_hard_stop.StopWithoutCleanup.REQUESTED,
                          codex_hard_stop.StopWithoutCleanup.REQUESTED)
        self.assertEqual(identity.call_args_list, [mock.call(home, open_leader), mock.call(home, claimed_leader)])
        self.assertEqual(claim.call_args_list, [mock.call("open"), mock.call("claimed")])
        self.assertEqual(report.killed, (41, 43))
        self.assertEqual([failure.pid for failure in report.failures], [42, 44])

    def test_bad_move_claim_refuses_one_process_and_continues(self) -> None:
        identity = staff.StaffId("01a145de-ed00-7000-8000-000000000001")
        row = staff.StaffRow(identity, "test_producer", "i1716-fixture-producer", staff.STAFF_ROOT,
                             current_session=identity, ownership=staff.RecordedOwnership(1, "codex", "natedev"))
        leader = ProcessLifetime(41, "fixture-start")
        processes = tuple(codex_hard_stop.AccountStopProcess(
            codex_hard_stop.AccountProcess(lifetime, "/opt/codex", ("codex",)), leader)
            for lifetime in (leader, ProcessLifetime(42, "fixture-child")))
        prepare = codex_hard_stop._owner_stop_signal  # pyright: ignore[reportPrivateUsage]
        send = codex_hard_stop._signal_matches  # pyright: ignore[reportPrivateUsage]
        signals: list[codex_hard_stop.AccountStopProcess] = []
        with (mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,))),
              mock.patch.object(staff, "require_current_owner"),
              mock.patch.object(remote, "local_machine", return_value="natedev"),
              mock.patch.object(codex_hard_stop, "leader_session", return_value=codex_hard_stop.RecordedCodexSession(identity)),
              mock.patch.object(accounts, "try_quota_member_move", return_value=False),
              mock.patch.object(accounts, "quota_stop_account", return_value="codex1"),
              mock.patch.object(moves, "member_move_claim", side_effect=[ValueError("invalid claim"),
                                moves.NoAdmittedMemberMove.NONE])):
            plan = prepare(Path("/fixture/.codex1"), "codex", processes, signals.append, recovery=frozenset({leader}))
            report = send(plan.processes, plan.signal, codex_hard_stop.StopWithoutCleanup.REQUESTED,
                          codex_hard_stop.StopWithoutCleanup.REQUESTED)
        self.assertEqual(signals, [processes[1]])
        self.assertEqual(report.killed, (42,))
        self.assertEqual(report.failures, (codex_hard_stop.ProcessStopFailure(41, "cannot kill process: invalid claim"),))

    def test_linux_codex_stop_sends_the_signal_when_a_claim_expires(self) -> None:
        root = self.enterContext(isolated_hard_stop())
        settings = _codex_stop_settings(root)
        leader = ProcessLifetime(41, "fixture-start")
        process = codex_hard_stop.AccountStopProcess(
            codex_hard_stop.AccountProcess(leader, "/opt/codex", ("codex",)), leader)
        prepare = codex_hard_stop._owner_stop_signal  # pyright: ignore[reportPrivateUsage]
        send = codex_hard_stop._signal_matches  # pyright: ignore[reportPrivateUsage]
        stamp = 1_800_000_000
        for retained in (False, True):
            identity = self._move_claim(retain=retained, machine="natedev")
            claim_file, = moves.member_move_claim_folder().glob("native-*")
            os.utime(claim_file, (stamp, stamp))
            recovery = frozenset[ProcessLifetime]() if retained else frozenset({leader})
            for age, expected in ((30, ()), (31, (41,))):
                with (self.subTest(retained=retained, age=age),
                      mock.patch.object(time, "time", return_value=stamp + age),
                      mock.patch.object(conf, "read", side_effect=settings.__getitem__),
                      mock.patch.object(staff, "require_current_owner"),
                      mock.patch.object(staff, "worktree_host", return_value="natedev"),
                      mock.patch.object(remote, "local_machine", return_value="natedev"),
                      mock.patch.object(codex_hard_stop, "leader_session",
                                        return_value=codex_hard_stop.RecordedCodexSession(identity)),
                      mock.patch.object(accounts, "try_quota_member_move", return_value=False),
                      mock.patch.object(accounts, "quota_stop_account", return_value="codex1")):
                    signals: list[codex_hard_stop.AccountStopProcess] = []
                    plan = prepare(Path("/fixture/.codex1"), "codex", (process,), signals.append, recovery=recovery)
                    self.assertEqual(plan.processes, (process,))
                    report = send(plan.processes, plan.signal, codex_hard_stop.StopWithoutCleanup.REQUESTED,
                                  codex_hard_stop.StopWithoutCleanup.REQUESTED)
                    self.assertEqual(tuple(item.member.lifetime.pid for item in signals), expected)
                    self.assertEqual(report.killed, expected)

    def test_claude_stop_ignores_an_unreadable_process_with_an_unrelated_command(self) -> None:
        root = self.enterContext(isolated_hard_stop())
        home = root / ".claude2"
        home.mkdir()
        _ = write_process(root, 41, 1, b"/opt/claude", b"CLAUDE_CONFIG_DIR=" + os.fsencode(home))
        unreadable = write_process(root, 42, 1, b"/usr/sbin/upsmon", b"")
        read_bytes, readlink = Path.read_bytes, os.readlink

        def read_environment(path: Path) -> bytes:
            if path == unreadable:
                raise PermissionError("fixture cannot read the environment")
            return read_bytes(path)

        def read_executable(path: Path) -> str:
            if path == unreadable.with_name("exe"):
                raise PermissionError("fixture cannot read the executable")
            return readlink(path)

        attempted: list[ProcessLifetime] = []
        with (mock.patch.object(Path, "read_bytes", new=read_environment),
              mock.patch.object(os, "readlink", side_effect=read_executable)):
            report = codex_hard_stop.stop(home, root=root, kill=attempted.append, agent="claude")

        self.assertEqual(attempted, [ProcessLifetime(41, "41")])
        self.assertEqual(report.killed, (41,))
        self.assertEqual(report.unverified, ())

    def test_claude_stop_reports_an_unreadable_process_with_claude_evidence(self) -> None:
        root = self.enterContext(isolated_hard_stop())
        home, other = root / ".claude2", root / ".claude3"
        home.mkdir()
        other.mkdir()
        target_home = b"CLAUDE_CONFIG_DIR=" + os.fsencode(home)
        other_home = b"CLAUDE_CONFIG_DIR=" + os.fsencode(other)
        native = str(root / ".local/share/claude/versions/2.1.99")
        for pid, command, environment, executable in (
            (41, b"/opt/claude", b"", ""),
            (42, b"/opt/claude", other_home, ""),
            (43, b"/bin/node\0/opt/@anthropic-ai/claude-code/cli.js", b"", ""),
            (44, b"", b"", ""),
            (45, b"/opt/claude", target_home, ""),
            (46, b"", b"", native),
            (47, os.fsencode(native), b"", ""),
            (48, b"/usr/bin/git", target_home, ""),
            (49, b"", b"", "/usr/bin/node"),
            (50, b"/opt/claude", b"PATH=/usr/bin", ""),
            (51, b"", target_home, "/usr/bin/nodejs"),
            (52, b"", other_home, "/usr/bin/nodejs"),
        ):
            environ = write_process(root, pid, 1, command, environment, executable=executable or "/opt/claude")
            if not executable:
                environ.with_name("exe").unlink()
            if not environment:
                environ.unlink()
            if not command:
                environ.with_name("cmdline").unlink()

        attempted: list[ProcessLifetime] = []
        report = codex_hard_stop.stop(home, root=root, kill=attempted.append, agent="claude")
        self.assertEqual(attempted, [])
        self.assertEqual(report.killed, ())
        self.assertCountEqual([failure.pid for failure in report.unverified], [41, 43, 44, 45, 46, 47, 49, 51])

    def test_claude_stop_reports_a_process_when_the_home_check_fails(self) -> None:
        root = self.enterContext(isolated_hard_stop())
        home = root / ".claude2"
        home.mkdir()
        _ = write_process(root, 41, 1, b"/opt/claude", b"CLAUDE_CONFIG_DIR=" + os.fsencode(home))

        attempted: list[ProcessLifetime] = []
        with mock.patch.object(codex_hard_stop, "_process_home", side_effect=PermissionError("fixture denies home access")):
            report = codex_hard_stop.stop(home, root=root, kill=attempted.append, agent="claude")

        self.assertEqual(attempted, [])
        self.assertEqual(report.unverified, (
            codex_hard_stop.ProcessStopFailure(41, "cannot read process: fixture denies home access"),))

    def test_claude_stop_recognizes_a_node_script_named_claude_when_the_executable_is_unreadable(self) -> None:
        root = self.enterContext(isolated_hard_stop())
        home = root / ".claude2"
        home.mkdir()
        account = b"CLAUDE_CONFIG_DIR=" + os.fsencode(home)
        for pid, command in (
            (41, b"node\0/home/u/.local/bin/claude"),
            (42, b"nodejs\0/home/u/.local/bin/claude"),
            (43, b"node\0/home/u/.local/bin/other"),
        ):
            environ = write_process(root, pid, 1, command, account)
            environ.with_name("exe").unlink()

        attempted: list[ProcessLifetime] = []
        report = codex_hard_stop.stop(home, root=root, kill=attempted.append, agent="claude")

        self.assertEqual(attempted, [])
        self.assertCountEqual([failure.pid for failure in report.unverified], [41, 42])

    def test_claude_stop_ignores_a_process_that_vanishes_during_the_scan(self) -> None:
        root = self.enterContext(isolated_hard_stop())
        home = root / ".claude2"
        home.mkdir()
        environ = write_process(root, 41, 1, b"/opt/claude", b"")
        environ.with_name("cmdline").unlink()
        read_bytes = Path.read_bytes

        def read_environment(path: Path) -> bytes:
            if path == environ:
                _ = path.parent.rename(root / "exited")
            return read_bytes(path)

        attempted: list[ProcessLifetime] = []
        with mock.patch.object(Path, "read_bytes", new=read_environment):
            report = codex_hard_stop.stop(home, root=root, kill=attempted.append, agent="claude")

        self.assertTrue((root / "exited").is_dir())
        self.assertEqual(attempted, [])
        self.assertEqual(report.unverified, ())

    def test_claude_stop_uses_the_config_folder_and_verified_executable(self) -> None:
        root = self.enterContext(isolated_hard_stop())
        home = root / ".claude"
        home.mkdir()
        other = root / ".claude2"
        other.mkdir()
        account = b"CLAUDE_CONFIG_DIR=" + os.fsencode(home)
        default = b"HOME=" + os.fsencode(root)
        native = str(root / ".local/share/claude/versions/2.1.99")
        for pid, command, environment, executable in (
            (41, b"/opt/claude", account, native),
            (42, b"/opt/claude", default, ""),
            (43, b"/bin/node\0/opt/@anthropic-ai/claude-code/cli.js", account, ""),
            (44, b"/opt/claude", b"CLAUDE_CONFIG_DIR=" + os.fsencode(other), ""),
            (45, b"/opt/claude", account, "/bin/bash"),
            (46, b"/opt/codex", account, ""),
            (47, b"/opt/claude", account + b"\0" + account, ""),
            (48, b"/opt/claude", b"CLAUDE_CONFIG_DIR=.claude", ""),
            (49, b"/opt/claude", b"OTHER_" + account, ""),
            (50, b"/opt/claude", account + b"\0CLAUDE_CODE_OAUTH_TOKEN=", ""),
            (51, b"/opt/claude", account + b"\0ANTHROPIC_API_KEY=", ""),
            (52, b"/opt/claude", account + b"\0OTHER_ANTHROPIC_API_KEY=", ""),
            (53, b"/opt/claude", account + b"\0ANTHROPIC_AUTH_TOKEN=", ""),
        ):
            _ = write_process(root, pid, 1, command, environment, executable=executable)
        attempted: list[ProcessLifetime] = []
        report = codex_hard_stop.stop(home, root=root, kill=attempted.append, agent="claude")
        self.assertCountEqual(attempted, [ProcessLifetime(pid, str(pid)) for pid in (41, 42, 43, 52)])
        self.assertCountEqual(report.killed, [41, 42, 43, 52])
        self.assertCountEqual([failure.pid for failure in report.unverified], [47, 48, 50, 51, 53])

    def test_claude_stop_treats_provider_overrides_as_unverified(self) -> None:
        root = self.enterContext(isolated_hard_stop())
        home = root / ".claude"
        home.mkdir()
        account = b"CLAUDE_CONFIG_DIR=" + os.fsencode(home)
        for pid, override in (
            (41, b"CLAUDE_CODE_USE_BEDROCK=1"),
            (42, b"CLAUDE_CODE_USE_VERTEX=0"),
            (43, b"ANTHROPIC_BASE_URL="),
            (44, b"CLAUDE_CODE_USE_FOUNDRY="),
        ):
            _ = write_process(root, pid, 1, b"/opt/claude", account + b"\0" + override)
        attempted: list[ProcessLifetime] = []
        report = codex_hard_stop.stop(home, root=root, kill=attempted.append, agent="claude")
        self.assertEqual(attempted, [])
        self.assertEqual(report.killed, ())
        self.assertCountEqual([failure.pid for failure in report.unverified], [41, 42, 43, 44])

    def test_live_claude_stop_rechecks_authentication_override_after_pinning(self) -> None:
        root = self.enterContext(isolated_hard_stop())
        shutdown = root / "shutdown.conf"
        _ = shutdown.write_text("# whole: 1..\nkill_grace_seconds=2\n")
        _ = self.enterContext(mock.patch.object(conf, "read", return_value=conf.read(shutdown)))
        home = root / ".claude"
        home.mkdir()
        pid = 12001
        account = b"CLAUDE_CONFIG_DIR=" + os.fsencode(home)
        environment = write_process(root, pid, 1, b"/opt/claude", account)

        @contextmanager
        def pin(process: ProcessLifetime) -> Generator[int]:
            self.assertEqual(process, ProcessLifetime(pid, str(pid)))
            _ = environment.write_bytes(account + b"\0ANTHROPIC_AUTH_TOKEN=\0")
            yield 1

        with (mock.patch.object(codex_hard_stop, "pin_process", side_effect=pin),
              mock.patch.object(signal, "pidfd_send_signal", create=True) as send):
            report = codex_hard_stop.stop_live(home, agent="claude")

        send.assert_not_called()
        self.assertEqual(report.killed, ())
        self.assertEqual([failure.pid for failure in report.unverified], [pid])

    def test_mac_stop_checks_the_home_overrides_and_final_identity(self) -> None:
        root = self.enterContext(isolated_hard_stop())
        shutdown = root / "shutdown.conf"
        _ = shutdown.write_text("# whole: 1..\nkill_grace_seconds=2\n")
        home, other = root / ".claude", root / ".claude2"
        home.mkdir()
        other.mkdir()
        account = b"CLAUDE_CONFIG_DIR=" + os.fsencode(home)
        default = b"HOME=" + os.fsencode(root)

        def payload(executable: bytes, env: tuple[bytes, ...],
                    argv: tuple[bytes, ...] = (b"claude", b"CLAUDE_CODE_USE_BEDROCK=1")) -> bytes:
            return len(argv).to_bytes(4, sys.byteorder) + b"\0".join((executable, b"", *argv, *env, b""))

        script = root / "installed/@anthropic-ai/claude-code/cli.js"
        impostor = root / "other/@anthropic-ai/claude-code/cli.js"
        second = root / "second/@anthropic-ai/claude-code/cli.js"
        for entry in (script, second, impostor):
            entry.parent.mkdir(parents=True)
            entry.touch()
        alias = root / "claude"
        alias.symlink_to(script)
        node_args = (b"node", os.fsencode(alias))
        records = {
            12001: payload(b"/opt/claude", (account,)),
            12002: payload(b"/opt/claude", (account,)),
            12003: payload(b"/opt/claude", (b"CLAUDE_CONFIG_DIR=" + os.fsencode(other),)),
            12004: payload(b"/bin/sh", (account,)),
            12005: payload(b"/opt/claude", (account, b"CLAUDE_CODE_USE_BEDROCK=1")),
            12006: payload(b"/opt/claude", (account, b"ANTHROPIC_API_KEY=")),
            12007: payload(b"/opt/claude", (account, account)),
            12008: payload(b"/opt/claude", (default,)),
            12009: payload(b"/opt/claude", (account,)),
            12010: payload(b"/opt/claude", (account,)),
            12011: payload(b"/opt/claude", (account,)),
            12012: payload(b"/opt/claude", (default, default)),
            12013: payload(b"/opt/claude", (default, b"CLAUDE_CONFIG_DIR=")),
            12014: payload(b"/bin/node", (default,), node_args),
            12015: payload(b"/bin/node", (default,), (b"node", os.fsencode(impostor))),
            12016: payload(b"/bin/node", (default,), node_args),
            12017: payload(b"/bin/node", (default,), node_args),
            12018: payload(b"/opt/claude", (default, b"CLAUDE_CODE_USE_FOUNDRY=")),
            12019: payload(b"/bin/node", (default,), (b"node", os.fsencode(second))),
        }
        targets: dict[int, codex_hard_stop.MacSignalTarget | process_start.Gone] = {
            pid: codex_hard_stop.MacSignalTarget(ProcessLifetime(pid, "fixture-start"), pid) for pid in records}
        executables = dict.fromkeys(records, "/opt/claude")
        executables.update({12004: "/bin/sh", 12010: "/bin/sh", 12014: "/bin/node",
                            12015: "/bin/node", 12016: "/bin/sh", 12017: "/bin/node", 12019: "/bin/node"})
        watch, kill, close = mock.Mock(), mock.Mock(), mock.Mock()
        exits = mock.Mock(side_effect=[{12001, 12008, 12013, 12014, 12019}, set()])
        queue = mock.Mock(close=close)
        reader = mock.Mock(pids=mock.Mock(return_value=tuple(records)),
            identity=mock.Mock(side_effect=targets.__getitem__), arguments=mock.Mock(side_effect=records.__getitem__),
            executable=mock.Mock(side_effect=executables.__getitem__),
            exit_queue=mock.Mock(return_value=queue), watch_exit=watch, kill=kill, exits=exits)

        def before_signal(processes: tuple[codex_hard_stop.AccountStopProcess, ...]) -> None:
            verified = (12001, 12002, 12008, 12009, 12011, 12013, 12014, 12017, 12019)
            self.assertEqual(tuple(process.member.lifetime.pid for process in processes), verified)
            self.assertEqual(watch.call_args_list, [mock.call(queue, pid) for pid in verified])
            targets[12002] = codex_hard_stop.MacSignalTarget(ProcessLifetime(12002, "new-start"), 12002)
            executables[12011] = "/bin/sh"
            records[12017] = records[12015]

        with (mock.patch.object(codex_hard_stop, "sys", SimpleNamespace(platform="darwin")),
              mock.patch.object(codex_hard_stop, "MacProcesses", return_value=reader),
              mock.patch.object(agent_program, "verified_claude_scripts",
                                return_value=agent_program.VerifiedClaudeScripts(frozenset({script.resolve(), second.resolve()}))) as resolve,
              mock.patch.object(conf, "read", return_value=conf.read(shutdown))):
            report = codex_hard_stop.stop_live(home, agent="claude", before_signal=before_signal)
            resolve.assert_called_once_with()
            self.assertEqual(report.killed, (12001, 12008, 12009, 12013, 12014, 12019))
            self.assertEqual([failure.pid for failure in report.failures], [12002, 12011, 12017, 12009])
            self.assertEqual([failure.pid for failure in report.unverified], [12005, 12006, 12007, 12018])
            self.assertEqual(report.awaiting_exit, (ProcessLifetime(12009, "fixture-start"),))
            self.assertEqual(codex_hard_stop.unconfirmed_exits(set(report.awaiting_exit)), report.awaiting_exit)
            targets[12009] = process_start.Gone()
            self.assertEqual(codex_hard_stop.unconfirmed_exits(set(report.awaiting_exit)), ())
        self.assertEqual(kill.call_args_list, [mock.call(codex_hard_stop.MacSignalTarget(
            ProcessLifetime(pid, "fixture-start"), pid)) for pid in report.killed])
        close.assert_called_once_with()

    def test_mac_rechecks_the_request_channel_before_each_signal(self) -> None:
        root = self.enterContext(isolated_hard_stop())
        shutdown = root / "shutdown.conf"
        _ = shutdown.write_text("# whole: 1..\nkill_grace_seconds=2\n")
        home = root / ".claude"
        home.mkdir()
        payload = (1).to_bytes(4, sys.byteorder) + b"/opt/claude\0\0claude\0HOME=" + os.fsencode(root) + b"\0"
        pids = (12001, 12002)
        targets = {pid: codex_hard_stop.MacSignalTarget(ProcessLifetime(pid, "fixture"), pid) for pid in pids}
        reader = mock.Mock(pids=mock.Mock(return_value=pids), identity=mock.Mock(side_effect=targets.__getitem__),
                           executable=mock.Mock(return_value="/opt/claude"),
                           arguments=mock.Mock(return_value=payload), exits=mock.Mock(return_value={pids[0]}))
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        os.set_blocking(read, False)
        with os.fdopen(write, "wb") as sender:
            def close_after_signal(_target: codex_hard_stop.MacSignalTarget) -> None:
                sender.close()

            kill = mock.Mock(side_effect=close_after_signal)
            reader.kill = kill
            zero = codex_hard_stop.WeeklyZero("Claude", "fixture-login", datetime(2026, 11, 29, tzinfo=timezone.utc))
            with (mock.patch.object(codex_hard_stop, "sys", SimpleNamespace(platform="darwin")),
                  mock.patch.object(codex_hard_stop, "MacProcesses", return_value=reader),
                  mock.patch.object(usage_store, "store_file", return_value=root / "usage.json"),
                  mock.patch.object(agent_program, "verified_claude_scripts",
                                    return_value=agent_program.VerifiedClaudeScripts(frozenset())),
                  mock.patch.object(conf, "read", return_value=conf.read(shutdown))):
                report = codex_hard_stop.stop_live(home, agent="claude",
                    mac_authorization=codex_hard_stop.MacStopAuthorization(
                        codex_hard_stop.MacStopRequestChannel(read), zero))
        kill.assert_called_once_with(targets[pids[0]])
        self.assertEqual(report.killed, pids[:1])
        self.assertEqual([failure.pid for failure in report.failures], [pids[1]])

    def test_mac_veto_requires_a_valid_fresh_weekly_reading(self) -> None:
        root = self.enterContext(isolated_hard_stop())
        shutdown = root / "shutdown.conf"
        _ = shutdown.write_text("# whole: 1..\nkill_grace_seconds=2\n")
        (root / ".claude").mkdir()
        accounts_settings = root / "accounts.conf"
        stale_after = timedelta(minutes=4)
        _ = accounts_settings.write_text(f"# whole: 1..\nusage_stale_minutes={stale_after // timedelta(minutes=1)}\n")
        now = datetime(2026, 11, 29, 18, tzinfo=timezone.utc)
        second = timedelta(seconds=1)
        observed_at = now - stale_after - 2 * second
        zero = codex_hard_stop.WeeklyZero("Claude", "fixture-login", observed_at)
        request = codex_hard_stop.MacClaudeStopRequest(".claude", zero,
            codex_hard_stop.ClaudeMoveProtection(frozenset()))
        payload = (1).to_bytes(4, sys.byteorder) + b"/opt/claude\0\0claude\0HOME=" + os.fsencode(root) + b"\0"
        pids = (12001, 12002, 12003, 12004, 12005)
        targets = {pid: codex_hard_stop.MacSignalTarget(ProcessLifetime(pid, "fixture"), pid) for pid in pids}

        fresh = usage_store.StoredWindow(left=32, at=(now - stale_after).isoformat(),
                                        resets=(now + timedelta(days=2)).isoformat())
        later: tuple[usage_store.StoredWindow, ...] = (
            {**fresh, "resets": "invalid reset"},
            {**fresh, "at": (now + second).isoformat()},
            {**fresh, "at": (now - stale_after - second).isoformat()},
            fresh,
        )

        def save_newer_reading(target: codex_hard_stop.MacSignalTarget) -> None:
            usage_store.write({zero.login: {"weekly": later[pids.index(target.lifetime.pid)]}})

        kill = mock.Mock(side_effect=save_newer_reading)
        reader = mock.Mock(pids=mock.Mock(return_value=pids), identity=mock.Mock(side_effect=targets.__getitem__),
                           executable=mock.Mock(return_value="/opt/claude"),
                           arguments=mock.Mock(return_value=payload), exits=mock.Mock(return_value=set(pids[:-1])), kill=kill)
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        self.addCleanup(os.close, write)
        with (mock.patch.object(Path, "home", return_value=root),
              mock.patch.object(usage_store, "store_file", return_value=root / "usage.json"),
              mock.patch.object(agent_accounts, "claude_on_disk",
                                return_value=agent_accounts.Report("Claude", email=zero.login)),
              mock.patch.object(codex_hard_stop, "sys", SimpleNamespace(platform="darwin")),
              mock.patch.object(codex_hard_stop, "MacProcesses", return_value=reader),
              mock.patch.object(agent_program, "verified_claude_scripts",
                                return_value=agent_program.VerifiedClaudeScripts(frozenset())),
              mock.patch.object(codex_hard_stop, "datetime", wraps=datetime, now=mock.Mock(return_value=now)),
              mock.patch.object(conf, "read", side_effect={"shutdown": conf.read(shutdown),
                                                          "accounts": conf.read(accounts_settings)}.__getitem__)):
            usage_store.write({zero.login: {"weekly": {**fresh, "left": 0, "at": observed_at.isoformat()}}})
            report = codex_hard_stop.run_mac_claude_stop(
                codex_hard_stop.MacClaudeStopRequest.decode(request.encode()), read)
        self.assertEqual(kill.call_args_list, [mock.call(targets[pid]) for pid in pids[:-1]])
        self.assertEqual(report.killed, pids[:-1])
        self.assertEqual(report.failures, (codex_hard_stop.ProcessStopFailure(pids[-1],
            "cannot kill process: a newer Mac weekly reading shows Claude allowance"),))

    def test_mac_codex_stop_selects_each_tree_whose_nearest_codex_uses_the_account(self) -> None:
        root = self.enterContext(isolated_hard_stop())
        settings = _codex_stop_settings(root)
        home, other = root / ".codex1", root / ".codex2"
        home.mkdir()
        other.mkdir()
        account = b"CODEX_HOME=" + os.fsencode(home)
        elsewhere = b"CODEX_HOME=" + os.fsencode(other)

        def payload(executable: bytes, env: tuple[bytes, ...], argv: tuple[bytes, ...] = (b"codex",)) -> bytes:
            return len(argv).to_bytes(4, sys.byteorder) + b"\0".join((executable, b"", *argv, *env, b""))

        rows: dict[int, tuple[int, str, bytes]] = {
            13001: (1, "/opt/codex", payload(b"/opt/codex", (account,))),
            13002: (13001, "/bin/zsh", payload(b"/bin/zsh", (account,), (b"zsh",))),
            13003: (13002, "/bin/cargo", payload(b"/bin/cargo", (account,), (b"cargo", b"test"))),
            13004: (1, "/opt/codex", payload(b"/opt/codex", (elsewhere,))),
            13005: (13004, "/bin/zsh", payload(b"/bin/zsh", (account,), (b"zsh",))),
            13006: (1, "/opt/codex", payload(b"/opt/codex", (b"HOME=" + os.fsencode(root),))),
            13007: (1, "/bin/zsh", payload(b"/bin/zsh", (account,), (b"zsh",))),
            13008: (13001, "/opt/claude", payload(b"/opt/claude", (account,), (b"claude",))),
            13009: (1, "/opt/codex", payload(b"/opt/codex", (account,))),
            13010: (1, "/opt/codex", payload(b"/opt/codex", (b"CODEX_HOME=relative",))),
            # A short-lived process that exits during the read, and one read before its exec ends.
            13011: (13001, "/usr/sbin/lsof", payload(b"/usr/sbin/lsof", (account,), (b"lsof",))),
            13012: (13004, "/bin/zsh", payload(b"/bin/zsh", (elsewhere,), (b"zsh",))),
        }
        records = {pid: row[2] for pid, row in rows.items()}
        executables = {pid: row[1] for pid, row in rows.items()}
        targets = {pid: codex_hard_stop.MacSignalTarget(ProcessLifetime(pid, "fixture"), pid, parent)
                   for pid, (parent, _, _) in rows.items()}
        failed_reads: set[int] = set()

        def identity(pid: int) -> codex_hard_stop.MacSignalTarget | process_start.Gone:
            return process_start.Gone() if pid == 13011 and pid in failed_reads else targets[pid]

        def arguments(pid: int) -> bytes:
            if pid in (13011, 13012) and pid not in failed_reads:
                failed_reads.add(pid)
                raise OSError(errno.EIO, "kernel process record unavailable")
            return records[pid]

        kill = mock.Mock()
        reader = mock.Mock(pids=mock.Mock(return_value=tuple(rows)), identity=mock.Mock(side_effect=identity),
                           executable=mock.Mock(side_effect=executables.__getitem__),
                           arguments=mock.Mock(side_effect=arguments),
                           exits=mock.Mock(return_value={13001, 13002, 13003}), kill=kill)

        def before_signal(processes: tuple[codex_hard_stop.AccountStopProcess, ...]) -> None:
            self.assertEqual({process.member.lifetime.pid: process.leader.pid for process in processes},
                             {13001: 13001, 13002: 13001, 13003: 13001, 13009: 13009})
            records[13009] = payload(b"/opt/codex", (elsewhere,))

        with (mock.patch.object(codex_hard_stop, "sys", SimpleNamespace(platform="darwin")),
              mock.patch.object(codex_hard_stop, "MacProcesses", return_value=reader),
              mock.patch.object(conf, "read", side_effect=settings.__getitem__)):
            report = codex_hard_stop.stop_live(home, before_signal=before_signal)
        self.assertEqual(report.killed, (13001, 13002, 13003))
        self.assertEqual(report.failures, (codex_hard_stop.ProcessStopFailure(
            13009, "cannot kill process: the macOS process no longer uses the Codex account home"),))
        self.assertEqual([failure.pid for failure in report.unverified], [13010])
        self.assertEqual(kill.call_args_list, [mock.call(targets[pid]) for pid in report.killed])

    def test_mac_codex_stop_matches_main_with_identity_timeout_or_channel_closure(self) -> None:
        root = self.enterContext(isolated_hard_stop())
        home = root / ".codex1"
        home.mkdir()
        settings = _codex_stop_settings(root)
        environment = b"CODEX_HOME=" + os.fsencode(home) + b"\0"
        pids = (31001, 31002, 31003)
        targets = {pid: codex_hard_stop.MacSignalTarget(ProcessLifetime(pid, "fixture"), pid, parent)
                   for pid, parent in zip(pids, (1, 1, 31001), strict=True)}
        executables = {31001: "/opt/codex", 31002: "/opt/codex", 31003: "/bin/child"}
        arguments = {pid: (1).to_bytes(4, sys.byteorder) + os.fsencode(path) + b"\0\0"
                     + os.fsencode(Path(path).name) + b"\0" + environment for pid, path in executables.items()}
        login = "fixture@example.invalid"
        zero = codex_hard_stop.WeeklyZero("Codex", login, datetime(2026, 11, 29, tzinfo=timezone.utc))
        request = codex_hard_stop.MacCodexStopRequest(zero)
        identity = staff.StaffId("01a145de-ed00-7000-8000-000000000001")
        test = staff.StaffRow(identity, "test_producer", "i1716-fixture-producer", staff.STAFF_ROOT,
                              current_session=identity, ownership=staff.RecordedOwnership(1, "codex", "mac"))
        for close_after, expected in ((None, pids), (0, ()), (1, pids[:1])):
            read, write = os.pipe()
            self.addCleanup(os.close, read)
            with self.subTest(close_after=close_after), os.fdopen(write, "wb") as sender:
                def timeout_identity(_pid: int, _agent: str) -> pane_reader.NativeAgentProcess:
                    sender.close()
                    raise subprocess.TimeoutExpired("fixture identity", 0.25)

                def signal_process(target: codex_hard_stop.MacSignalTarget) -> None:
                    if close_after == 1 and target == targets[pids[0]]:
                        sender.close()

                kill = mock.Mock(side_effect=signal_process)
                reader = mock.Mock(pids=mock.Mock(return_value=pids), identity=mock.Mock(side_effect=targets.__getitem__),
                                   executable=mock.Mock(side_effect=executables.__getitem__),
                                   arguments=mock.Mock(side_effect=arguments.__getitem__),
                                   exits=mock.Mock(return_value=set(pids)), kill=kill)
                with (mock.patch.object(codex_hard_stop, "sys", SimpleNamespace(platform="darwin")),
                      mock.patch.object(codex_hard_stop, "MacProcesses", return_value=reader),
                      mock.patch.object(conf, "read", side_effect=settings.__getitem__),
                      mock.patch.object(usage_store, "store_file", return_value=root / "usage.json"),
                      mock.patch.object(agent_accounts, "codex_homes", return_value=[home]),
                      mock.patch.object(agent_accounts, "observe_workers_home", return_value=home),
                      mock.patch.object(agent_accounts, "codex_email_on_disk", return_value=login) as read_login,
                      mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((test,))),
                      mock.patch.object(pane_reader, "native_process", side_effect=timeout_identity) as native):
                    if close_after == 0:
                        sender.close()
                        with self.assertRaisesRegex(PermissionError, "request channel closed"):
                            _ = codex_hard_stop.run_mac_codex_stop(request, read)
                        read_login.assert_not_called()
                    else:
                        report = codex_hard_stop.run_mac_codex_stop(request, read)
                        self.assertEqual(report.killed, expected)
                        self.assertEqual([failure.pid for failure in report.failures], list(pids[len(expected):]))
                        self.assertEqual(read_login.call_args_list, [mock.call(home), mock.call(home)])
                self.assertEqual(kill.call_args_list, [mock.call(targets[pid]) for pid in expected])
                native.assert_not_called()

    def _mac_codex_claim_stop(self, stdin: int, *, read_login: Callable[[Path], str] | None = None,
                              on_signal: Callable[[int], None] | None = None, claim_check_seconds: float = 0.25
                              ) -> tuple[codex_hard_stop.HardStopReport, tuple[int, ...]]:
        root = self.enterContext(isolated_hard_stop())
        home = root / ".codex1"
        home.mkdir()
        settings = _codex_stop_settings(root, claim_check_seconds)
        pids = (31001, 31002, 31003)
        targets = {pid: codex_hard_stop.MacSignalTarget(ProcessLifetime(pid, "fixture"), pid, parent)
                   for pid, parent in zip(pids, (1, 1, 31001), strict=True)}
        executables = {31001: "/opt/codex", 31002: "/opt/codex", 31003: "/bin/child"}
        environment = b"CODEX_HOME=" + os.fsencode(home) + b"\0"
        arguments = {pid: (1).to_bytes(4, sys.byteorder) + os.fsencode(path) + b"\0\0"
                     + os.fsencode(Path(path).name) + b"\0" + environment for pid, path in executables.items()}
        signals: list[int] = []

        def kill(target: codex_hard_stop.MacSignalTarget) -> None:
            pid = target.lifetime.pid
            signals.append(pid)
            if on_signal is not None:
                on_signal(pid)

        reader = mock.Mock(pids=mock.Mock(return_value=pids), identity=mock.Mock(side_effect=targets.__getitem__),
                           executable=mock.Mock(side_effect=executables.__getitem__),
                           arguments=mock.Mock(side_effect=arguments.__getitem__),
                           exits=mock.Mock(return_value=set(pids)), kill=kill)
        login = "fixture@example.invalid"
        request = codex_hard_stop.MacCodexStopRequest(
            codex_hard_stop.WeeklyZero("Codex", login, datetime(2026, 11, 29, tzinfo=timezone.utc)))
        with (mock.patch.object(codex_hard_stop, "sys", SimpleNamespace(platform="darwin")),
              mock.patch.object(codex_hard_stop, "MacProcesses", return_value=reader),
              mock.patch.object(conf, "read", side_effect=settings.__getitem__),
              mock.patch.object(usage_store, "store_file", return_value=root / "usage.json"),
              mock.patch.object(agent_accounts, "codex_homes", return_value=[home]),
              mock.patch.object(agent_accounts, "observe_workers_home", return_value=home),
              mock.patch.object(agent_accounts, "codex_email_on_disk", side_effect=read_login, return_value=login)):
            report = codex_hard_stop.run_mac_codex_stop(request, stdin)
        return report, tuple(signals)

    def _move_claim(self, *, pending: bool = False, retain: bool = False, machine: str = "mac") -> str:
        identity = staff.StaffId("01a145de-ed00-7000-8000-000000000001")
        member = staff.StaffId("01a145de-ed00-7000-8000-000000000002")
        row = staff.StaffRow(member, "test_producer", "i1716-fixture-producer", staff.STAFF_ROOT,
                             current_session=identity, ownership=staff.RecordedOwnership(1, "codex", machine))
        request = moves.MemberMoveRequest("fixture", "revision", "codex2",
                                        moves.NativeGroupMove(member, identity) if retain else moves.ProfileFamilyMove.SWITCH)
        claims = (moves.MemberMoveClaims(1, pending=request) if pending else
                  moves.MemberMoveClaims(1, admitted=moves.MemberMoveClaim(request, 1)))
        write = moves._write_member_move_claims  # pyright: ignore[reportPrivateUsage]
        write(member, claims)
        snapshot = staff.StaffSnapshot(() if retain else (row,))
        _ = self.enterContext(mock.patch.object(staff, "local_snapshot", return_value=snapshot))
        return identity

    def test_mac_codex_stop_sends_the_signal_when_a_claim_expires(self) -> None:
        stamp = 1_800_000_000
        for retained in (False, True):
            identity = self._move_claim(retain=retained)
            claim_file, = moves.member_move_claim_folder().glob("native-*")
            os.utime(claim_file, (stamp, stamp))
            read, write = os.pipe()
            self.addCleanup(os.close, read)
            self.addCleanup(os.close, write)
            native = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "fixture", {})
            for age, expected in ((30, (31002,)), (31, (31001, 31002, 31003))):
                with (self.subTest(retained=retained, age=age),
                      mock.patch.object(time, "time", return_value=stamp + age),
                      mock.patch.object(pane_reader, "native_process", side_effect=[native, OSError("no session")])):
                    report, signals = self._mac_codex_claim_stop(read, claim_check_seconds=5)
                    self.assertEqual(signals, expected)
                    self.assertEqual(report.killed, expected)

    def test_member_move_claim_is_not_held_when_the_lease_key_is_unusable(self) -> None:
        root = self.enterContext(isolated_hard_stop())
        identity = self._move_claim()
        member = staff.StaffId("01a145de-ed00-7000-8000-000000000002")
        missing = root / "missing-lease.conf"
        _ = missing.write_text("# whole: 1..\nkill_grace_seconds=2\n")
        for settings, held in ((_codex_stop_settings(root)["accounts"], True), (conf.read(missing), False)):
            with self.subTest(held=held), mock.patch.object(conf, "read", return_value=settings):
                claim = moves.member_move_claim(member, identity)
                self.assertEqual(isinstance(claim, moves.MemberMoveClaim), held)

    def test_mac_codex_stop_starts_a_fresh_claim_check_after_a_slow_leader(self) -> None:
        identity = self._move_claim()
        now = 10.0

        def native(pid: int, _agent: str) -> pane_reader.NativeAgentProcess:
            nonlocal now
            if pid == 31001:
                now += 0.1875
            return pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "fixture", {})

        read, write = os.pipe()
        self.addCleanup(os.close, read)
        self.addCleanup(os.close, write)
        with (mock.patch.object(time, "monotonic", side_effect=lambda: now),
              mock.patch.object(pane_reader, "native_process", side_effect=native) as read_identity):
            report, signals = self._mac_codex_claim_stop(read, claim_check_seconds=0.125)
        self.assertEqual(signals, (31001, 31003))
        self.assertEqual(report.killed, signals)
        self.assertEqual([failure.pid for failure in report.failures], [31002])
        self.assertEqual(read_identity.call_args_list, [mock.call(31001, "codex"), mock.call(31002, "codex")])

    def test_mac_codex_stop_signals_while_identity_is_still_unavailable(self) -> None:
        _ = self._move_claim()
        queued: list[Callable[[], None]] = []
        read, write = os.pipe()
        self.addCleanup(os.close, read)

        def queue_probe(target: Callable[[], None], args: tuple[()]) -> int:
            self.assertEqual(args, ())
            queued.append(target)
            return len(queued)

        with os.fdopen(write, "wb") as sender:
            def timeout(_pid: int, _agent: str) -> pane_reader.NativeAgentProcess:
                sender.close()
                raise subprocess.TimeoutExpired("fixture identity", 0.25)

            with (mock.patch.object(codex_hard_stop, "start_new_thread", side_effect=queue_probe),
                  mock.patch.object(pane_reader, "native_process", side_effect=timeout) as read_identity):
                report, signals = self._mac_codex_claim_stop(read)
                self.assertEqual(signals, (31001, 31002, 31003))
                self.assertEqual(report.killed, signals)
                self.assertEqual(report.failures, ())
                read_identity.assert_not_called()
                self.assertEqual(len(queued), 2)
                for probe in queued:
                    probe()
                self.assertTrue(sender.closed)

    def test_mac_codex_stop_keeps_one_login_check_per_home_and_keeps_scan_order(self) -> None:
        _ = self._move_claim(pending=True)
        logins = iter(("fixture@example.invalid", "fixture@example.invalid", "changed@example.invalid"))
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        self.addCleanup(os.close, write)
        report, signals = self._mac_codex_claim_stop(read, read_login=lambda _home: next(logins))
        self.assertEqual(signals, (31001, 31002, 31003))
        self.assertEqual(report.killed, signals)
        self.assertEqual(next(logins), "changed@example.invalid")

    def test_mac_codex_stop_withholds_only_for_an_admitted_claim(self) -> None:
        for pending, retain in ((False, False), (False, True), (True, False)):
            with self.subTest(pending=pending, retain=retain):
                identity = self._move_claim(pending=pending, retain=retain)
                read, write = os.pipe()
                self.addCleanup(os.close, read)
                self.addCleanup(os.close, write)
                with mock.patch.object(pane_reader, "native_process", side_effect=[
                    pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "fixture", {}), OSError("no session"),
                ]):
                    report, signals = self._mac_codex_claim_stop(read, claim_check_seconds=5)
                self.assertEqual(signals, (31001, 31002, 31003) if pending else (31002,))
                self.assertEqual(report.killed, signals)
                self.assertEqual([failure.pid for failure in report.failures], [] if pending else [31001, 31003])

    def test_mac_codex_stop_signals_before_claim_file_access(self) -> None:
        _ = self._move_claim()
        claim_directory = moves.member_move_claim_folder()
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        queued: list[Callable[[], None]] = []

        def submit(probe: Callable[[], None], args: tuple[()]) -> int:
            self.assertEqual(args, ())
            queued.append(probe)
            return len(queued)

        with os.fdopen(write, "wb") as lease:
            def claim_folder() -> Path:
                lease.close()
                return claim_directory

            def check_first_signal(pid: int) -> None:
                if pid == 31001:
                    self.assertFalse(lease.closed)

            with (mock.patch.object(codex_hard_stop, "start_new_thread", side_effect=submit),
                  mock.patch.object(moves, "member_move_claim_folder", side_effect=claim_folder) as read_claim_folder):
                report, signals = self._mac_codex_claim_stop(read, on_signal=check_first_signal)
                self.assertEqual(signals, (31001, 31002, 31003))
                self.assertEqual(report.killed, signals)
                self.assertEqual(len(queued), 2)
                read_claim_folder.assert_not_called()
                queued[0]()
                self.assertTrue(lease.closed)

    def test_mac_codex_stop_uses_a_late_claim_for_a_later_signal(self) -> None:
        identity = self._move_claim()
        queued: list[Callable[[], None]] = []
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        self.addCleanup(os.close, write)

        def submit(probe: Callable[[], None], args: tuple[()]) -> int:
            self.assertEqual(args, ())
            queued.append(probe)
            return len(queued)

        def native(pid: int, _agent: str) -> pane_reader.NativeAgentProcess:
            if pid != 31001:
                raise OSError("no fixture session")
            return pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "fixture", {})

        def after_signal(pid: int) -> None:
            if pid == 31001:
                self.assertEqual(len(queued), 2)
                queued[0]()

        with (mock.patch.object(time, "monotonic", return_value=10.0),
              mock.patch.object(codex_hard_stop, "start_new_thread", side_effect=submit),
              mock.patch.object(pane_reader, "native_process", side_effect=native)):
            report, signals = self._mac_codex_claim_stop(read, on_signal=after_signal)
        self.assertEqual(signals, (31001, 31002))
        self.assertEqual(report.killed, signals)
        self.assertEqual([failure.pid for failure in report.failures], [31003])

    def test_mac_codex_stop_sends_signals_after_the_move_releases_its_claim(self) -> None:
        identity = self._move_claim()
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        self.addCleanup(os.close, write)
        login_reads = 0

        def read_login(_home: Path) -> str:
            nonlocal login_reads
            login_reads += 1
            if login_reads == 2:
                claim_file, = moves.member_move_claim_folder().glob("native-*")
                replacement = claim_file.with_suffix(".replacement")
                _ = replacement.write_text('{"generation": 2}')
                _ = replacement.replace(claim_file)
            return "fixture@example.invalid"

        with mock.patch.object(pane_reader, "native_process", side_effect=[
            pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "fixture", {}), OSError("no session"),
        ]):
            report, signals = self._mac_codex_claim_stop(read, read_login=read_login)
        self.assertEqual(signals, (31001, 31002, 31003))
        self.assertEqual(report.killed, signals)
        self.assertEqual(report.failures, ())

    def test_mac_codex_stop_reads_retained_claims_while_the_move_lock_is_busy(self) -> None:
        identity = self._move_claim(retain=True)
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        self.addCleanup(os.close, write)
        now = 10.0

        def native(pid: int, _agent: str) -> pane_reader.NativeAgentProcess:
            if pid == 31001:
                return pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport("other-session"), "fixture", {})
            return pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "fixture", {})

        @contextmanager
        def busy_claim_lock() -> Generator[None]:
            nonlocal now
            now += 1.0
            yield

        with (mock.patch.object(time, "monotonic", side_effect=lambda: now),
              mock.patch.object(moves, "claim_lock", side_effect=busy_claim_lock) as claim_lock,
              mock.patch.object(pane_reader, "native_process", side_effect=native)):
            report, signals = self._mac_codex_claim_stop(read)
        self.assertEqual(signals, (31001, 31003))
        self.assertEqual(report.killed, signals)
        self.assertEqual([failure.pid for failure in report.failures], [31002])
        claim_lock.assert_not_called()

    def test_mac_codex_stop_runs_for_each_home_that_holds_the_login(self) -> None:
        root = self.enterContext(isolated_hard_stop())
        homes = [root / name for name in (".codex", ".codex1", ".codex2", ".codex3")]
        for home in homes[:3]:
            home.mkdir()
        homes[3].symlink_to(homes[1])
        logins = {homes[0]: "other@example.invalid", homes[1]: "Fixture@example.invalid",
                  homes[2]: "fixture@example.invalid", homes[3]: "fixture@example.invalid"}
        zero = codex_hard_stop.WeeklyZero("Codex", "fixture@example.invalid", datetime(2026, 11, 29, tzinfo=timezone.utc))
        request = codex_hard_stop.MacCodexStopRequest.decode(codex_hard_stop.MacCodexStopRequest(zero).encode())
        self.assertEqual(request, codex_hard_stop.MacCodexStopRequest(zero))
        for text in ('{"login": "", "observed_at": "2026-11-29T00:00:00+00:00"}',
                     '{"login": "a", "observed_at": "2026-11-29T00:00:00"}',
                     '{"login": "a", "observed_at": "2026-11-29T00:00:00+00:00", "home": ".codex1"}'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                _ = codex_hard_stop.MacCodexStopRequest.decode(text)
        stopped: list[Path] = []

        def stop_live(home: Path, **options: object) -> codex_hard_stop.HardStopReport:
            stopped.append(home)
            self.assertIsInstance(options["mac_authorization"], codex_hard_stop.MacStopAuthorization)
            check = cast(codex_hard_stop.AccountCleanupStep, options["before_signal"])
            if home == homes[2]:
                logins[home] = "other@example.invalid"
                with self.assertRaisesRegex(PermissionError, "login changed"):
                    check(())
                return codex_hard_stop.HardStopReport((), (codex_hard_stop.ProcessStopFailure(7, "login changed"),))
            check(())
            return codex_hard_stop.HardStopReport((5,), ())

        read, write = os.pipe()
        self.addCleanup(os.close, read)
        self.addCleanup(os.close, write)
        with (mock.patch.object(codex_hard_stop, "sys", SimpleNamespace(platform="darwin")),
              mock.patch.object(agent_accounts, "codex_homes", return_value=homes),
              mock.patch.object(agent_accounts, "codex_email_on_disk", side_effect=logins.__getitem__),
              mock.patch.object(codex_hard_stop, "stop_live", side_effect=stop_live)):
            report = codex_hard_stop.run_mac_codex_stop(request, read)
        self.assertEqual(stopped, homes[1:3])
        self.assertEqual(report.killed, (5,))
        self.assertEqual([failure.pid for failure in report.failures], [7])

    def test_mac_libproc_identity_and_signal_use_the_same_pid_version(self) -> None:
        pid, version = 12001, 75
        record = bytearray(192)
        struct.pack_into("=I", record, 4, 2)
        struct.pack_into("=I", record, 12, pid)
        struct.pack_into("=I", record, 20, os.getuid())
        struct.pack_into("=QQ", record, 120, 10, 234)
        struct.pack_into("=Q", record, 152, 987)
        struct.pack_into("=i", record, 168, version)

        def read_info(process: int, flavor: int, options: ctypes.c_uint64,
                      output: ctypes.c_void_p, size: int) -> int:
            self.assertEqual((process, flavor, options.value, size), (pid, 18, 1, len(record)))
            _ = ctypes.memmove(output, bytes(record), size)
            return size

        def send(token: ctypes.c_void_p, signum: int) -> int:
            words = cast(tuple[int, ...], struct.unpack("=8I", ctypes.string_at(token, 32)))
            self.assertEqual((words[5], words[7], signum), (pid, version, signal.SIGKILL))
            return 0

        def read_path(process: int, output: ctypes.c_void_p, size: int) -> int:
            self.assertEqual(process, pid)
            path = b"/opt/claude"
            self.assertGreater(size, len(path))
            _ = ctypes.memmove(output, path + b"\0", len(path) + 1)
            return len(path)

        signal_call = mock.Mock(side_effect=send)
        with mock.patch.object(ctypes, "CDLL", return_value=mock.Mock(
                proc_pidinfo=read_info, proc_pidpath=read_path, proc_signal_with_audittoken=signal_call)):
            processes = codex_hard_stop.MacProcesses()
            target = processes.identity(pid)
            assert isinstance(target, codex_hard_stop.MacSignalTarget)
            self.assertEqual(target.lifetime, ProcessLifetime(pid, "10.000234/987"))
            self.assertEqual(processes.executable(pid), "/opt/claude")
            processes.kill(target)
        signal_call.assert_called_once()

    def test_mac_stop_rejects_a_full_kernel_argument_buffer(self) -> None:
        pid = 12001
        limit = ctypes.c_int(128)
        payload = (1).to_bytes(4, sys.byteorder) + b"/opt/claude\0\0claude\0"

        def sysctl(query: ctypes.Array[ctypes.c_int], count: int, output: ctypes.c_void_p,
                   size: ctypes.c_void_p, _new: object, _new_size: int) -> int:
            capacity = ctypes.c_size_t.from_buffer_copy(ctypes.string_at(size, ctypes.sizeof(ctypes.c_size_t)))
            if tuple(query[:count]) == (1, 8):
                self.assertEqual(capacity.value, ctypes.sizeof(limit))
                _ = ctypes.memmove(output, ctypes.byref(limit), ctypes.sizeof(limit))
                return 0
            self.assertIn(tuple(query[:count]), ((1, 49, pid), (1, 49, pid + 1)))
            self.assertEqual(capacity.value, limit.value)
            record = payload.ljust(limit.value, b"\0") if query[2] == pid else payload
            _ = ctypes.memmove(output, record, len(record))
            actual = ctypes.c_size_t(len(record))
            _ = ctypes.memmove(size, ctypes.byref(actual), ctypes.sizeof(actual))
            return 0

        with mock.patch.object(ctypes, "CDLL", return_value=mock.Mock(sysctl=sysctl)):
            processes = codex_hard_stop.MacProcesses()
            with self.assertRaisesRegex(OSError, "kernel process record may be truncated"):
                _ = processes.arguments(pid)
            self.assertEqual(processes.arguments(pid + 1), payload)

    def test_stops_only_readable_processes_with_the_matching_home_except_claude(self) -> None:
        root = self.enterContext(isolated_hard_stop())
        home = root / ".codex2"
        remote = root / "remote" / "sub"
        remote.mkdir(parents=True)
        (root / "link").symlink_to(remote, target_is_directory=True)
        home.mkdir()
        (root / ".codex20").mkdir()
        (root / "legacy").mkdir()
        (root / "legacy" / ".codex").symlink_to(home, target_is_directory=True)
        (remote / ".codex").mkdir()
        (remote.parent / home.name).mkdir()
        isolated_root = root / "isolated-root"
        (isolated_root / home.relative_to("/")).mkdir(parents=True)
        account = b"CODEX_HOME=" + os.fsencode(home)
        other = account + b"0"
        # Each row gives the PID, parent, command, and account environment.
        for pid, parent, command, environment in (
            (10, 1, b"/opt/codex\0resume", account),
            (11, 10, b"/usr/bin/python3\0tool.py", account),
            (12, 11, b"/usr/bin/git", b""),
            (13, 1, b"/opt/codex\0app-server", account + b"/"),
            (14, 10, b"/opt/codex\0--no-daemon", other),
            (15, 14, b"/usr/bin/git", b""),
            (16, 10, b"/opt/claude", account),
            (17, 16, b"/usr/bin/git", b""),
            (18, 1, b"/opt/codex\0resume", b"OTHER_" + account),
            (19, 10, b"/opt/codex\0--no-daemon", account),
            (20, 13, b"/usr/bin/git", account),
            (21, 1, b"/usr/bin/python3\0tool.py", account),
            (22, 10, b"/opt/codex\0resume", b""),
            (23, 10, b"/opt/codex\0resume", b"CODEX_HOME=" + os.fsencode(root / "link" / ".." / home.name)),
            (24, 10, b"/opt/codex\0resume", b"CODEX_HOME=.codex2"),
            (25, 1, b"/bin/bash", account),
            (26, 25, b"/usr/bin/git", account),
            (27, 1, b"codex\0resume", account),
            (28, 1, b"/opt/codex", account),
            (29, 12, b"/usr/bin/git", account),
            (30, 1, b"/opt/codex", account),
            (31, 1, b"/opt/codex", b"HOME=" + os.fsencode(root / "legacy")),
            (32, 1, b"/opt/codex", b"HOME=" + os.fsencode(remote)),
            (33, 1, b"/opt/codex", other + b"\0HOME=" + os.fsencode(root / "legacy")),
            (34, 25, b"/usr/bin/git", account),
            (35, 10, b"", other),
            (36, 35, b"/usr/bin/git", account),
            (37, 1, b"/usr/lib/systemd/systemd", other),
            (38, 37, b"/usr/bin/git", account),
            (39, 10, b"/bin/bash", other),
            (40, 39, b"/usr/bin/git", account),
            (41, 1, b"/usr/bin/git", b""),
            (42, 1, b"/usr/bin/git", account),
            (43, 1, b"/opt/codex", other),
        ):
            environ = write_process(root, pid, parent, command, environment,
                                     executable="/bin/bash" if pid in (27, 35) else "")
            if pid == 19:
                environ.unlink()
                environ.mkdir()
            if pid == 41:
                environ.unlink()
                environ.with_name("status").unlink()
            if pid == 43:
                environ.with_name("cmdline").unlink()
            if pid in (28, 30, 34):
                process_root = environ.with_name("root")
                process_root.unlink()
                if pid == 28:
                    process_root.symlink_to(isolated_root, target_is_directory=True)

        attempted: list[int] = []

        def kill(process: ProcessLifetime) -> None:
            attempted.append(process.pid)
            if process.pid == 20:
                raise PermissionError("fixture refused the signal")

        old_readlink = os.readlink

        def readlink(path: Path) -> str:
            if path in (root / "37/exe", root / "39/exe", root / "42/exe"):
                raise PermissionError("fixture cannot read the parent executable")
            return old_readlink(path)

        with mock.patch.object(os, "readlink", side_effect=readlink):
            report = codex_hard_stop.stop(home, root=root, kill=kill)

        self.assertCountEqual(attempted, [10, 11, 13, 20, 29, 31, 36, 40])
        self.assertCountEqual(report.killed, [10, 11, 13, 29, 31, 36, 40])
        unverified = {failure.pid: failure.reason for failure in report.unverified}
        self.assertEqual(set(unverified), {19, 24, 30, 42})
        self.assertIn("fixture cannot read the parent executable", unverified[42])
        self.assertIn("cannot read process", unverified[19])
        self.assertIn("CODEX_HOME is relative", unverified[24])
        self.assertIn("cannot read process", unverified[30])
        self.assertEqual([failure.pid for failure in report.failures], [20])
        self.assertIn("fixture refused the signal", report.failures[0].reason)

    def test_live_stop_refuses_a_pinned_process_after_its_home_changes(self) -> None:
        pid = 12001
        for changed in ("home", "command", "start"):
            with self.subTest(changed=changed), isolated_hard_stop() as root:
                home, other = root / "target", root / "other"
                home.mkdir()
                other.mkdir()
                environ = write_process(root, pid, 1, b"/opt/codex", b"CODEX_HOME=" + os.fsencode(home))

                @contextmanager
                def pin(process: ProcessLifetime) -> Generator[int]:
                    self.assertEqual(process, ProcessLifetime(pid, str(pid)))
                    if changed == "home":
                        _ = environ.write_bytes(b"CODEX_HOME=" + os.fsencode(other) + b"\0")
                    elif changed == "command":
                        executable = environ.with_name("exe")
                        executable.unlink()
                        executable.symlink_to("/bin/bash")
                    else:
                        start = environ.with_name("stat")
                        fields, _, _old_start = start.read_text().rpartition(" ")
                        _ = start.write_text(f"{fields} {pid + 1}\n")
                    yield 1

                with (mock.patch.object(codex_hard_stop, "pin_process", side_effect=pin),
                      mock.patch.object(signal, "pidfd_send_signal", create=True) as send):
                    report = codex_hard_stop.stop_live(home)

                self.assertEqual(report.killed, ())
                self.assertEqual([failure.pid for failure in report.unverified], [pid])
                self.assertIn("no longer matches", report.unverified[0].reason)
                send.assert_not_called()

    def test_pinned_stop_signals_only_the_matching_process_and_checks_its_exit(self) -> None:
        config = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(config / "shutdown.conf", "kill_grace_seconds=5\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(config)})))
        for exit_order in ("one match", "all exit", "one still alive", "linked sessions"):
            with self.subTest(exit_order=exit_order), isolated_hard_stop() as root:
                target, other, child, parent = 12001, 12002, 12003, 12004
                home, other_home = root / "target", root / "other"
                home.mkdir()
                other_home.mkdir()
                session = "65729842-68a2-440e-bf69-4a665691de89"
                command = b"/opt/codex\0resume\0" + session.encode()
                environment = b"CODEX_HOME=" + os.fsencode(home)
                linked = exit_order == "linked sessions"
                pids = (target,) if linked or exit_order == "one match" else (target, child, parent)
                if len(pids) > 1:
                    _ = write_process(root, parent, 1, command, environment)
                    _ = write_process(root, child, target, b"/usr/bin/python3", environment)
                _ = write_process(root, target, 1 if len(pids) == 1 else parent,
                                  command if len(pids) == 1 else b"/usr/bin/git", environment)
                _ = write_process(root, other, 1, b"/opt/codex", b"CODEX_HOME=" + os.fsencode(other_home))
                if linked:
                    shared = other_home / "sessions"
                    shared.mkdir()
                    (home / "sessions").symlink_to(shared, target_is_directory=True)
                    entry = root / str(target)
                    (entry / "fd").mkdir()
                    (entry / "fdinfo").mkdir()
                    (entry / "fd/4").symlink_to(shared / f"rollout-2026-11-29T12-00-00-{session}.jsonl")
                    _ = (entry / "fdinfo/4").write_text("flags:\t02102001\n")
                descriptors = {ProcessLifetime(pid, str(pid)): fd for fd, pid in enumerate(pids, start=7)}
                signals: list[tuple[int, signal.Signals]] = []
                pinned: list[ProcessLifetime] = []
                received: list[tuple[ProcessLifetime, ...]] = []
                now = 0.0
                grace = conf.read("shutdown").whole("kill_grace_seconds")

                def save(processes: tuple[codex_hard_stop.CodexTreeProcess, ...]) -> None:
                    self.assertEqual(signals, [])
                    selected = tuple(process.member.lifetime for process in processes)
                    self.assertCountEqual(selected, descriptors)
                    received.append(selected)
                    if linked:
                        self.assertEqual(codex_hard_stop.leader_session(home, ProcessLifetime(target, str(target))),
                                         codex_hard_stop.RecordedCodexSession(session))

                @contextmanager
                def pin(process: ProcessLifetime) -> Generator[int]:
                    pinned.append(process)
                    yield descriptors[process]

                def signal_process(fd: int, sent: signal.Signals) -> None:
                    self.assertCountEqual(pinned, descriptors)
                    self.assertEqual(len(received), 1)
                    if not signals:
                        # The parent can exit as soon as the first signal is sent.
                        for pid in pids:
                            (root / str(pid) / "environ").unlink()
                    signals.append((fd, sent))

                def after_signals(processes: tuple[ProcessLifetime, ...]) -> None:
                    nonlocal now
                    self.assertEqual(processes, received[0])
                    self.assertCountEqual(signals, [(fd, signal.SIGKILL) for fd in descriptors.values()])
                    now += 2 * grace

                still_alive = ProcessLifetime(child, str(child))
                expires = exit_order == "one still alive"
                pending = (still_alive,) if expires else ()
                ready = [(fd, select.POLLIN) for process, fd in descriptors.items() if process not in pending]
                register, unregister = mock.Mock(), mock.Mock()
                poll = mock.Mock(side_effect=[ready, []])
                observer = mock.Mock(spec=select.poll, register=register, unregister=unregister, poll=poll)
                with (mock.patch.object(codex_hard_stop, "pin_process", side_effect=pin),
                      mock.patch.object(signal, "pidfd_send_signal", side_effect=signal_process, create=True),
                      mock.patch.object(select, "poll", return_value=observer),
                      mock.patch.object(time, "monotonic", side_effect=lambda: now)):
                    report = codex_hard_stop.stop_live(home, before_signal=save, after_signals=after_signals)

                self.assertCountEqual(report.killed, pids)
                self.assertEqual(report.unverified, ())
                self.assertEqual(report.awaiting_exit, pending)
                self.assertEqual([failure.pid for failure in report.failures], [child] if expires else [])
                if expires:
                    self.assertIn("exit not confirmed", report.failures[0].reason)
                self.assertCountEqual(register.call_args_list,
                                      [mock.call(fd, select.POLLIN) for fd in descriptors.values()])
                self.assertCountEqual(unregister.call_args_list, [mock.call(fd) for fd, _ in ready])
                self.assertEqual(poll.call_args_list, [mock.call(grace * 1000)] * (2 if expires else 1))
