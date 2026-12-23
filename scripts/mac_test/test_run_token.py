"""Test the Mac run token: its reader, its signals and its use in the Mac run and cleanup scripts."""
from __future__ import annotations

from contextlib import ExitStack
import ctypes
from io import StringIO
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from typing import cast, override
import unittest
from unittest import mock

from scripts.mac_test import claim_state, eligibility, leftover_alert, offload, run_token, offload_folder_record
from scripts.alerts import switch
from scripts.production import duty_alert, staff
from scripts.message.darwin_test_processes import ProcessIdentityInfo, ProcessStateInfo
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.whoami import account


IDENTITY = claim_state.ClaimIdentity("claim", "episode", "attempt")
TOKEN = run_token.token(IDENTITY)


def process(pid: int, *, token: str = "", command: str = "fixture") -> run_token.Process:
    return run_token.Process(run_token.ProcessIdentity(pid, pid + 1000, 1),
                             frozenset({token}) if token else frozenset(), command)


class EndRunTests(unittest.TestCase):
    def test_kill_leaves_a_path_argument_and_mirror_cwd_alone(self) -> None:
        with tempfile.TemporaryDirectory() as temp, ExitStack() as resources:
            mirror = Path(temp) / "mirror/hana"
            mirror.mkdir(parents=True)
            environment = os.environ.copy()
            _ = environment.pop(run_token.TOKEN_NAME, None)
            user_command = resources.enter_context(subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.buffer.read()", str(mirror / "target/log")],
                stdin=subprocess.PIPE, env=environment))
            user_shell = resources.enter_context(subprocess.Popen(
                ["/bin/sh", "-c", "read -r answer"], cwd=mirror, stdin=subprocess.PIPE, env=environment))
            argv_entry = process(user_command.pid, command=f"tail {mirror}/target/log")
            cwd_entry = process(user_shell.pid, command="sh")
            different = process(14, token=TOKEN + "-later")
            owned = process(15, token=TOKEN, command="cargo test")
            live = {item.identity: item for item in (argv_entry, cwd_entry, different, owned)}
            output: list[str] = []

            def send(identity: run_token.ProcessIdentity, signum: int) -> bool:
                self.assertEqual((identity, signum), (owned.identity, signal.SIGTERM))
                del live[identity]
                return True

            run_token.end_run(TOKEN, read=lambda: run_token.ProcessTable(tuple(live.values())), send=send,
                              pause=lambda _seconds: None, write=output.append)
            self.assertEqual(list(live.values()), [argv_entry, cwd_entry, different])
            self.assertIsNone(user_command.poll())
            self.assertIsNone(user_shell.poll())
            self.assertEqual(output, ["leftover_killed pid=15 command=cargo test"])

    def test_term_then_kill_and_no_signal_to_an_unreadable_process(self) -> None:
        stubborn = process(20, token=TOKEN, command="rustc")
        unreadable = frozenset({21})
        scans = iter((run_token.ProcessTable((stubborn,), unreadable), run_token.ProcessTable((stubborn,), unreadable),
                      run_token.ProcessTable((), unreadable)))
        signals: list[tuple[int, int]] = []
        output: list[str] = []

        def send(identity: run_token.ProcessIdentity, signum: int) -> bool:
            signals.append((identity.pid, signum))
            return True

        run_token.end_run(TOKEN, read=lambda: next(scans), send=send, pause=lambda _seconds: None,
                          write=output.append)
        self.assertEqual(signals, [(20, signal.SIGTERM), (20, signal.SIGKILL)])
        self.assertEqual(output, ["leftover_killed pid=20 command=rustc"])

    def test_a_failed_scan_fails_the_check(self) -> None:
        errors = StringIO()
        with (mock.patch.object(run_token, "mac_processes", side_effect=OSError("fixture scan failed")),
              mock.patch.object(sys, "argv", ["run_token", TOKEN]), mock.patch.object(sys, "stderr", errors)):
            self.assertEqual(run_token.main(), 1)
        self.assertIn("fixture scan failed", errors.getvalue())

    def test_kernel_scan_finds_only_exact_tokens(self) -> None:
        marker = f"MAC_RUN_TOKEN={TOKEN}".encode()
        record_bytes = (2).to_bytes(4, sys.byteorder) + b"/bin/tail\0" + bytes(6) + b"tail\0" + marker + b"\0"

        def info(pid: int, _kind: int, value: ctypes.Structure) -> bool:
            if isinstance(value, ProcessStateInfo):
                value.flags = run_token.PROC_FLAG_LP64
                value.status = run_token.SZOMB if pid == 16 else 1
                value.real_uid = os.getuid() + 1 if pid == 13 else os.getuid()
                value.uid = os.geteuid()
            else:
                assert isinstance(value, ProcessIdentityInfo)
                value.unique_id, value.version = pid + 1000, 1
            return True

        def read_args(pid: int) -> bytes:
            if pid == 14:
                raise PermissionError("fixture denies the environment")
            entries = b"pfz=fixture\0" + marker + b"\0MAC_RUN_TOKEN=other/run\0" if pid == 15 else b""
            return record_bytes + entries + b"pfz=0x0\0stack_guard=0x0\0"

        with (mock.patch.object(run_token, "_user_pids", return_value=[12, 13, 14, 15, 16]),
              mock.patch.object(run_token, "_process_info", side_effect=info),
              mock.patch.object(account, "kern_procargs2", side_effect=read_args) as read):
            observed = run_token.mac_processes()
        self.assertEqual(read.call_args_list, [mock.call(12), mock.call(14), mock.call(15)])
        self.assertEqual(observed.unreadable_pids, frozenset({14}))
        self.assertEqual([item.identity.pid for item in observed.select(TOKEN)], [15])
        self.assertEqual([item.identity.pid for item in observed.select("other/run")], [15])

    def test_an_empty_argv_zero_or_a_full_reply_is_unreadable(self) -> None:
        argv = (2).to_bytes(4, sys.byteorder) + b"/bin/cargo\0" + bytes(5) + b"\0nextest\0"
        empty_argv = argv + f"MAC_RUN_TOKEN={TOKEN}\0".encode()

        def fill_reply(_query: object, _length: int, buffer: ctypes.Array[ctypes.c_char],
                       _size: object, _new: object, _new_length: int) -> int:
            _ = ctypes.memmove(buffer, b"x" * ctypes.sizeof(buffer), ctypes.sizeof(buffer))
            return 0

        def info(_pid: int, _kind: int, value: ctypes.Structure) -> bool:
            if isinstance(value, ProcessStateInfo):
                value.flags = run_token.PROC_FLAG_LP64
                value.status, value.real_uid, value.uid = 1, os.getuid(), os.geteuid()
            return True

        for name, patch in (("empty argv zero", mock.patch.object(account, "kern_procargs2", return_value=empty_argv)),
                            ("full reply", mock.patch.object(ctypes, "CDLL",
                                                             return_value=SimpleNamespace(sysctl=fill_reply)))):
            with (self.subTest(name), patch, mock.patch.object(run_token, "_user_pids", return_value=[20]),
                  mock.patch.object(run_token, "_process_info", side_effect=info)):
                table = run_token.mac_processes()
                self.assertEqual((table.processes, table.unreadable_pids), ((), frozenset({20})))

    def test_token_refuses_ambiguous_components(self) -> None:
        for character in ("/", "=", "\0", " ", "\t", "\n"):
            for identity in (claim_state.ClaimIdentity("claim", character, "attempt"),
                             claim_state.ClaimIdentity("claim", "episode", character)):
                with self.subTest(character=character), self.assertRaises(run_token.InvalidRunToken):
                    _ = run_token.token(identity)


class RunTokenScriptTests(unittest.TestCase):
    root: Path = Path()
    repository: eligibility.KnownRepository = eligibility.KnownRepository("hana")

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, config_environment(self.root))))
        _ = write_config_fixture(self.root / "mac_test.conf")
        _ = write_config_fixture(self.root / "build_targets.conf", "platform.mac=macos\n")

    def request(self) -> offload.OffloadRequest:
        return offload.OffloadRequest(self.root, "hana", "call", offload.NO_RESULT_FILE, (),
                                      owner="verify", holder_session="session", verb="check")

    def test_the_mac_run_exports_the_token_and_puts_the_token_free_sccache_first(self) -> None:
        config = eligibility.read_config(self.root / "mac_test.conf")
        held = offload.offload_fixed_folder.set(offload.HeldOffloadFolder(self.root / "mirror/hana-1"))
        self.addCleanup(offload.offload_fixed_folder.reset, held)
        with mock.patch.object(offload, "remote_cleanup_command", return_value=":"):
            command = offload.remote_test_command(config, self.request(), self.repository, identity=IDENTITY)
            plain = offload.remote_test_command(config, self.request(), self.repository)
        self.assertIn(f"export MAC_RUN_TOKEN={TOKEN} && ", command)
        self.assertIn(f'PATH="{offload.MAC_CARGO_GATE_BIN}:{offload.MAC_RUN_TOKEN_BIN}:$HOME/.cargo/bin:', command)
        self.assertNotIn("MAC_RUN_TOKEN", plain)
        forwarded = offload.OffloadRequest(self.root, "hana", "call", offload.NO_RESULT_FILE, (), owner="verify",
                                           holder_session="session", environment=((run_token.TOKEN_NAME, "x/y"),))
        with self.assertRaisesRegex(ValueError, "sets MAC_RUN_TOKEN from the claim"):
            _ = offload.remote_test_command(config, forwarded, self.repository, identity=IDENTITY)

    def test_the_sccache_wrapper_starts_the_server_without_the_token(self) -> None:
        log = self.root / "calls"
        sccache = self.root / "nix/bin/sccache"
        sccache.parent.mkdir(parents=True)
        _ = sccache.write_text(f'#!/bin/sh\nprintf "%s %s\\n" "${{MAC_RUN_TOKEN-none}}" "$*" >> {log}\n')
        sccache.chmod(0o700)
        wrapper = Path(__file__).with_name("run_token_bin") / "sccache"
        path = f"{wrapper.parent}:{self.root / '.cargo/bin'}:{sccache.parent}:/usr/bin:/bin"
        result = subprocess.run([str(wrapper), "rustc", "-V"], env={"PATH": path, "HOME": str(self.root),
                                "MAC_RUN_TOKEN": TOKEN}, capture_output=True, text=True, timeout=10, check=False)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(log.read_text(), f"none --start-server\n{TOKEN} rustc -V\n")

    def test_the_sccache_wrapper_refuses_when_no_server_starts(self) -> None:
        log = self.root / "calls"
        sccache = self.root / "nix/bin/sccache"
        sccache.parent.mkdir(parents=True)
        _ = sccache.write_text(f'#!/bin/sh\nprintf "%s %s\\n" "${{MAC_RUN_TOKEN-none}}" "$*" >> {log}\n'
                               + 'case "$1" in --start-server|--show-stats) exit 2 ;; esac\n')
        sccache.chmod(0o700)
        wrapper = Path(__file__).with_name("run_token_bin") / "sccache"
        result = subprocess.run([str(wrapper), "rustc", "-V"], env={"PATH": f"{wrapper.parent}:{sccache.parent}:/usr/bin:/bin",
                                "HOME": str(self.root), "MAC_RUN_TOKEN": TOKEN}, capture_output=True, text=True,
                                timeout=10, check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("no sccache server runs", result.stderr)
        self.assertEqual(log.read_text(), "none --start-server\nnone --show-stats\n")

    def test_the_sccache_wrapper_names_a_missing_sccache(self) -> None:
        wrapper = Path(__file__).with_name("run_token_bin") / "sccache"
        result = subprocess.run([str(wrapper), "rustc"], env={"PATH": f"{wrapper.parent}:/usr/bin:/bin"},
                                capture_output=True, text=True, timeout=10, check=False)
        self.assertEqual(result.returncode, 127)
        self.assertIn("no sccache on PATH after", result.stderr)

    def test_the_mac_cleanup_names_each_leftover_it_does_not_signal(self) -> None:
        signal_mode = offload.LeftoverCheckMode.SIGNAL_MIRROR_PROCESSES
        script = offload.leftover_check_script(self.repository, "mac", mode=signal_mode, identity=IDENTITY)
        self.assertIn(offload.LIST_UNENDED, script)
        self.assertLess(script.index(offload.LIST_UNENDED), script.index(offload_folder_record.COUNT_LEFTOVERS))
        observed = offload.leftover_check_script(self.repository, "mac", mode=offload.LeftoverCheckMode.OBSERVE)
        self.assertNotIn(offload.LIST_UNENDED, observed)
        sleeper = subprocess.Popen(["sleep", "30"])
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.kill)
        listed = subprocess.run(["/bin/sh", "-c", f"leftover_pids='{sleeper.pid}\n'\n{offload.LIST_UNENDED}"],
                                capture_output=True, text=True, timeout=10, check=False)
        self.assertEqual(listed.returncode, 0)
        self.assertRegex(listed.stdout, rf"^leftover_unended pid={sleeper.pid} command=\S*sleep 30\n$")

    def test_a_mac_signal_goes_only_through_the_run_token(self) -> None:
        signal_mode = offload.LeftoverCheckMode.SIGNAL_MIRROR_PROCESSES
        script = offload.leftover_check_script(self.repository, "mac", mode=signal_mode, identity=IDENTITY)
        self.assertIn(run_token.kill_command(TOKEN), script)
        self.assertNotIn("kill ", script.replace(run_token.kill_command(TOKEN), ""))
        unknown = offload.leftover_check_script(self.repository, "mac", mode=signal_mode)
        self.assertNotIn("kill", unknown)
        self.assertIn("leftovers=", unknown)
        ambiguous = claim_state.ClaimIdentity("claim", "a/b", "c")
        refused = offload.leftover_check_script(self.repository, "mac", mode=signal_mode, identity=ambiguous)
        result = subprocess.run(["/bin/sh", "-c", refused], capture_output=True, text=True, timeout=10, check=False)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("Mac run token episode cannot contain", result.stderr)


class LeftoverAlertTests(unittest.TestCase):
    root: Path = Path()
    folder: Path = Path()
    sent: list[tuple[str, str, str]] = []
    limits: list[float | None] = []
    failure: str = ""

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, config_environment(self.root))))
        self.sent = []
        self.limits = []
        _ = cast(object, self.enterContext(mock.patch.object(leftover_alert, "send_message", new=self.record)))
        holder = duty_alert.Recipient(staff.StaffId("holder"))
        _ = cast(object, self.enterContext(mock.patch.object(duty_alert, "recipient", return_value=holder)))
        self.folder = self.root / "state"

    def record(self, address: str, sender: str, message: str, *, timeout: float | None = None) -> None:
        self.limits.append(timeout)
        if self.failure:
            raise RuntimeError(self.failure)
        self.sent.append((address, sender, message))

    def test_one_set_of_leftovers_sends_one_alert_to_the_duty_holder(self) -> None:
        lines = ("leftover_unended pid=41 command=sleep 30", "leftover_unended pid=42 command=cargo test")
        leftover_alert.notify(self.folder, "mac", lines, 5.0)
        leftover_alert.notify(self.folder, "mac", tuple(reversed(lines)), 5.0)
        self.assertEqual(len(self.sent), 1)
        address, sender, message = self.sent[0]
        self.assertEqual((address, sender), ("staff:holder", "leftover_alert"))
        self.assertIn("end it by hand.", message)
        self.assertTrue(message.endswith("\n".join(lines)))
        leftover_alert.notify(self.folder, "mac", lines[:1], 5.0)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.limits, [5.0, 5.0])

    def test_no_time_left_sends_nothing_and_a_slow_send_stops_at_the_limit(self) -> None:
        line = ("leftover_unended pid=41 command=sleep 30",)
        error = StringIO()
        with mock.patch("sys.stderr", error):
            leftover_alert.notify(self.folder, "mac", line, 0.0)
        self.assertEqual(self.limits, [])
        self.assertEqual(error.getvalue(), "mac_test leftover alert: no time is left to send the alert\n")
        with mock.patch.object(leftover_alert, "send_message", side_effect=subprocess.TimeoutExpired("send.py", 0.5)):
            with mock.patch("sys.stderr", StringIO()) as slow:
                leftover_alert.notify(self.folder, "mac", line, 0.5)
        self.assertIn("timed out after 0.5 seconds", slow.getvalue())
        self.assertFalse((self.folder / leftover_alert.STATE_NAME).exists())

    def test_a_switched_off_alert_or_no_leftover_sends_nothing(self) -> None:
        leftover_alert.notify(self.folder, "mac", (), 5.0)
        with mock.patch.object(switch, "allowed", return_value=False):
            leftover_alert.notify(self.folder, "mac", ("leftover_unended pid=41 command=sleep 30",), 5.0)
        self.assertEqual(self.sent, [])

    def test_a_failed_send_prints_and_sends_again_at_the_next_check(self) -> None:
        self.failure = "delivery failed"
        line = ("leftover_unended pid=41 command=sleep 30",)
        error = StringIO()
        with mock.patch("sys.stderr", error):
            leftover_alert.notify(self.folder, "mac", line, 5.0)
        self.assertEqual(error.getvalue(), "mac_test leftover alert: delivery failed\n")
        self.failure = ""
        leftover_alert.notify(self.folder, "mac", line, 5.0)
        self.assertEqual(len(self.sent), 1)

if __name__ == "__main__":
    _ = unittest.main()
