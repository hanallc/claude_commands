"""Test account selection and the Linux pidfd stop."""
from __future__ import annotations

import ctypes
import os
import select
import signal
import struct
import sys
import time
import unittest
from collections.abc import Generator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import cast
from unittest import mock

from scripts.lib import conf, process_start
from scripts.lib.process_stop import ProcessLifetime
from scripts.production import codex_hard_stop
from scripts.production.codex_hard_stop_test_support import isolated_hard_stop, write_process


class CodexHardStopTests(unittest.TestCase):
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
        ):
            _ = write_process(root, pid, 1, b"/opt/claude", account + b"\0" + override)
        attempted: list[ProcessLifetime] = []
        report = codex_hard_stop.stop(home, root=root, kill=attempted.append, agent="claude")
        self.assertEqual(attempted, [])
        self.assertEqual(report.killed, ())
        self.assertCountEqual([failure.pid for failure in report.unverified], [41, 42, 43])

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

        def payload(executable: bytes, env: tuple[bytes, ...]) -> bytes:
            argv = (b"claude", b"CLAUDE_CODE_USE_BEDROCK=1")
            return len(argv).to_bytes(4, sys.byteorder) + b"\0".join((executable, b"", *argv, *env, b""))

        records = {
            12001: payload(b"/opt/claude", (account,)),
            12002: payload(b"/opt/claude", (account,)),
            12003: payload(b"/opt/claude", (b"CLAUDE_CONFIG_DIR=" + os.fsencode(other),)),
            12004: payload(b"/bin/sh", (account,)),
            12005: payload(b"/opt/claude", (account, b"CLAUDE_CODE_USE_BEDROCK=1")),
            12006: payload(b"/opt/claude", (account, b"ANTHROPIC_API_KEY=")),
            12007: payload(b"/opt/claude", (account, account)),
            12008: payload(b"/opt/claude", (b"HOME=" + os.fsencode(root),)),
            12009: payload(b"/opt/claude", (account,)),
        }
        targets: dict[int, codex_hard_stop.MacSignalTarget | process_start.Gone] = {
            pid: codex_hard_stop.MacSignalTarget(ProcessLifetime(pid, "fixture-start"), pid) for pid in records}
        watch, kill, close = mock.Mock(), mock.Mock(), mock.Mock()
        exits = mock.Mock(side_effect=[{12001}, set()])
        queue = mock.Mock(close=close)
        reader = mock.Mock(pids=mock.Mock(return_value=tuple(records)),
            identity=mock.Mock(side_effect=targets.__getitem__), arguments=mock.Mock(side_effect=records.__getitem__),
            exit_queue=mock.Mock(return_value=queue), watch_exit=watch, kill=kill, exits=exits)

        def before_signal(processes: tuple[codex_hard_stop.AccountStopProcess, ...]) -> None:
            self.assertEqual([process.member.lifetime.pid for process in processes], [12001, 12002, 12009])
            self.assertEqual(watch.call_args_list, [mock.call(queue, pid) for pid in (12001, 12002, 12009)])
            targets[12002] = codex_hard_stop.MacSignalTarget(ProcessLifetime(12002, "new-start"), 12002)

        with (mock.patch.object(codex_hard_stop, "sys", SimpleNamespace(platform="darwin")),
              mock.patch.object(codex_hard_stop, "MacClaudeProcesses", return_value=reader),
              mock.patch.object(conf, "read", return_value=conf.read(shutdown))):
            report = codex_hard_stop.stop_live(home, agent="claude", before_signal=before_signal)
            self.assertEqual(report.killed, (12001, 12009))
            self.assertEqual([failure.pid for failure in report.failures], [12002, 12009])
            self.assertEqual([failure.pid for failure in report.unverified], [12005, 12006, 12007])
            self.assertEqual(report.awaiting_exit, (ProcessLifetime(12009, "fixture-start"),))
            self.assertEqual(codex_hard_stop.unconfirmed_exits(set(report.awaiting_exit)), report.awaiting_exit)
            targets[12009] = process_start.Gone()
            self.assertEqual(codex_hard_stop.unconfirmed_exits(set(report.awaiting_exit)), ())
        self.assertEqual(kill.call_args_list, [mock.call(codex_hard_stop.MacSignalTarget(
            ProcessLifetime(pid, "fixture-start"), pid)) for pid in (12001, 12009)])
        close.assert_called_once_with()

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

        signal_call = mock.Mock(side_effect=send)
        with mock.patch.object(ctypes, "CDLL", return_value=mock.Mock(
                proc_pidinfo=read_info, proc_signal_with_audittoken=signal_call)):
            processes = codex_hard_stop.MacClaudeProcesses()
            target = processes.identity(pid)
            assert isinstance(target, codex_hard_stop.MacSignalTarget)
            self.assertEqual(target.lifetime, ProcessLifetime(pid, "10.000234/987"))
            processes.kill(target)
        signal_call.assert_called_once()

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
        ):
            environ = write_process(root, pid, parent, command, environment,
                                     executable="/bin/bash" if pid == 27 else "")
            if pid == 19:
                environ.unlink()
                environ.mkdir()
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

        report = codex_hard_stop.stop(home, root=root, kill=kill)

        self.assertCountEqual(attempted, [10, 11, 13, 20, 29, 31])
        self.assertCountEqual(report.killed, [10, 11, 13, 29, 31])
        unverified = {failure.pid: failure.reason for failure in report.unverified}
        self.assertEqual(set(unverified), {19, 24, 30})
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
        for exit_order in ("one match", "all exit", "one still alive"):
            with self.subTest(exit_order=exit_order), isolated_hard_stop() as root:
                target, other, child, parent = 12001, 12002, 12003, 12004
                home, other_home = root / "target", root / "other"
                home.mkdir()
                other_home.mkdir()
                session = "65729842-68a2-440e-bf69-4a665691de89"
                command = b"/opt/codex\0resume\0" + session.encode()
                environment = b"CODEX_HOME=" + os.fsencode(home)
                pids = (target,) if exit_order == "one match" else (target, child, parent)
                if len(pids) > 1:
                    _ = write_process(root, parent, 1, command, environment)
                    _ = write_process(root, child, target, b"/usr/bin/python3", environment)
                _ = write_process(root, target, 1 if len(pids) == 1 else parent,
                                  command if len(pids) == 1 else b"/usr/bin/git", environment)
                _ = write_process(root, other, 1, b"/opt/codex", b"CODEX_HOME=" + os.fsencode(other_home))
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

                def after_signals(processes: tuple[codex_hard_stop.CodexTreeProcess, ...]) -> None:
                    nonlocal now
                    self.assertEqual(tuple(process.member.lifetime for process in processes), received[0])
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
