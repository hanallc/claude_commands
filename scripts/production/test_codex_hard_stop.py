"""Test account selection and the Linux pidfd stop."""
from __future__ import annotations

import os
import select
import signal
import tempfile
import time
import unittest
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.accounts import accounts, moves
from scripts.agents import remote
from scripts.lib import conf
from scripts.lib.process_stop import ProcessLifetime
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import codex_hard_stop, staff
from scripts.production.codex_hard_stop_test_support import isolated_hard_stop, write_process


def _codex_stop_settings(root: Path) -> dict[str, conf.ConfigRead]:
    shutdown = root / "shutdown.conf"
    _ = shutdown.write_text("# whole: 1..\nkill_grace_seconds=2\n")
    accounts = root / "accounts.conf"
    _ = accounts.write_text("""\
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
            identity = self._move_claim(retain=retained)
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

    def _move_claim(self, *, retain: bool = False) -> str:
        identity = staff.StaffId("01a145de-ed00-7000-8000-000000000001")
        member = staff.StaffId("01a145de-ed00-7000-8000-000000000002")
        row = staff.StaffRow(member, "test_producer", "i1716-fixture-producer", staff.STAFF_ROOT,
                             current_session=identity, ownership=staff.RecordedOwnership(1, "codex", "natedev"))
        request = moves.MemberMoveRequest("fixture", "revision", "codex2",
                                        moves.NativeGroupMove(member, identity) if retain else moves.ProfileFamilyMove.SWITCH)
        claims = moves.MemberMoveClaims(1, admitted=moves.MemberMoveClaim(request, 1))
        write = moves._write_member_move_claims  # pyright: ignore[reportPrivateUsage]
        write(member, claims)
        snapshot = staff.StaffSnapshot(() if retain else (row,))
        _ = self.enterContext(mock.patch.object(staff, "local_snapshot", return_value=snapshot))
        return identity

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
