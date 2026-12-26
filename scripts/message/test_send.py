"""Test message relay and queues."""

from __future__ import annotations

from scripts.herdr import foreground_test_support
from scripts.lib.groups_file_test_support import checked_groups_file, fixture_groups_file
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.lib.checkout_test_support import python_tool_source
import io
import builtins
import errno
import fcntl
import json
import os
import resource
import runpy
import socket
import sqlite3
import subprocess
import shlex
import signal
import selectors
import shutil
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager, nullcontext, redirect_stderr, redirect_stdout, suppress
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from threading import Event
from typing import final, TextIO, cast, override
from unittest import mock
from uuid import uuid4
from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.lib.test_models_registry import write_registry
from scripts.herdr import pane_reader, herdr, herdr_types
from scripts.herdr.place import HerdrPlace
from scripts.lib import file_lock, folder_publication, limit_stops, operation_deadline, peer_reach, session_folder, transcripts
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.socket_test_support import ShortUnixSocket, shared_socket_directory, short_socket_directory, socket_address
from scripts.mac_test.mac_ssh_test_support import hidden_exit_codes, printed
from scripts.message import review_hold, send
from scripts.message import repeat_guard
from scripts.message.relay_identity import publish_relay_identity, relay_session_name
from scripts.lib import conf, names, process_start, models_registry
from scripts.production import fake_unit_host, session_staff, staff, unit_lookup
from scripts.message import send_result
from scripts.message.unit_labels import StaffRowAnomaly
from scripts.message.recipient_test_support import staff_child_command
from scripts.lib.test_names import fixture_names
from scripts.notify import push_texts
from scripts.message import postmaster
from scripts.message.test_review_hold import FakeProducerTimers
from scripts.message import codex_daemon
from scripts.message.codex_test_support import FakeDaemon, receive_frame, reply, write_codex_account
from scripts.message import roster
from scripts.message.roster import roster as read_roster
from scripts.message.codex_daemon import client_attached
from scripts.message import sessions
from scripts.accounts import accounts, role_map
from scripts.agents import remote, shutdown, worker_lifecycle, unit_retirement
from scripts.agents.test_support import ShutdownTestCase
from scripts.lib.test_hang_guard import LauncherHangGuard, TEST_HANG_GUARD_SECS
from scripts.accounts.home_test_support import scratch_accounts_config
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id, isolated_staff_file
from scripts.whoami import usage_store
from scripts.message.send_test_support import (
    INIT, OK, REAL_CHECKED_CONVERSATION, REAL_CURRENT_CLAUDE_RECORD, REAL_RELAY, RELAY_FIXTURE_TARGET,
    SENT_HEADER, STAND_IN, SendFixture, answer, approve_relay_call, call, expected_relay_text,
    fixture_bound_message, guarded_payload, interrupt_replacement, local_options,
    relay_mismatches, relay_transcript, relay_wire, run_bound_fixture, run_relay_guard, stream, without_sent_header,
    write_send_config, setUpModule as setUpModule,
)


class RelayAccountTests(unittest.TestCase):
    session_environment: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.session_environment = {session_folder.ROOT_ENV: str(root / "session")}

    def test_guard_sets_the_approved_input_on_the_first_send_message_call(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            expected = Path(directory) / "expected.json"
            approval = Path(directory) / "approved"
            approved = {"to": RELAY_FIXTURE_TARGET, "message": "body\nSender native id: unavailable",
                        "summary": "Preview"}
            _ = expected.write_text(json.dumps(approved))
            command = [sys.executable, "-I", "-S", "-c", send.RELAY_TOOL_GUARD, str(expected), str(approval)]
            inputs = {"to": "session:other", "message": "body", "summary": "Different", "extra": "keep"}
            for tool, tool_id in (("ListAgents", "t0"), ("SendMessage", "")):
                with self.subTest(tool=tool, tool_id=tool_id):
                    rejected = subprocess.run(
                        command, input=json.dumps({"tool_name": tool, "tool_use_id": tool_id, "tool_input": inputs}),
                        text=True, capture_output=True, check=False)
                    self.assertEqual(rejected.returncode, 2)
                    self.assertFalse(approval.exists())
            for tool_id, status in (("t1", 0), ("t2", 2)):
                with self.subTest(tool_id=tool_id):
                    result = subprocess.run(
                        command, input=json.dumps({"tool_name": "SendMessage", "tool_use_id": tool_id,
                                                   "tool_input": inputs}),
                        text=True, capture_output=True, check=False)
                    self.assertEqual(result.returncode, status, result.stderr)
                    self.assertEqual(approval.read_text(), "t1")
                    if status == 0:
                        self.assertEqual(send.loads(result.stdout), {"hookSpecificOutput": {
                            "hookEventName": "PreToolUse", "permissionDecision": "allow",
                            "updatedInput": {"extra": "keep", **approved},
                        }})
                    else:
                        self.assertEqual(result.stdout, "")

    def private_system_root(self) -> Path:
        """Give the relay sockets a private short root."""
        root = Path(self.enterContext(shared_socket_directory()))
        config = Path(self.enterContext(tempfile.TemporaryDirectory()))
        environment = config_environment(config)
        _ = write_config_fixture(config / "build_folders.conf", f"roots.system={root}\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment)))
        return root

    def test_the_relay_socket_address_stays_short_with_a_long_tmpdir(self) -> None:
        live_root = Path(conf.read(conf.repository_root() / "config/build_folders.conf").text("roots.system")).expanduser()
        root = self.private_system_root()
        with tempfile.TemporaryDirectory() as temporary:
            long_tmpdir = Path(temporary) / ("long-session-" * 8)
            long_tmpdir.mkdir()
            with (mock.patch.dict(os.environ, {"TMPDIR": str(long_tmpdir)}),
                  send._relay_proxy_directory() as directory):  # pyright: ignore[reportPrivateUsage]
                folder = Path(directory)
                self.assertTrue(folder.is_dir())
                _ = socket_address(live_root / folder.relative_to(root), send.RELAY_SOCKET_LEAF)
                self.assertEqual(list(long_tmpdir.iterdir()), [])
            self.assertEqual(list((root / send.RELAY_SOCKET_PARENT).iterdir()), [])

    def test_the_relay_refuses_a_socket_parent_that_is_not_private(self) -> None:
        root = self.private_system_root()
        other = root / "other"
        other.mkdir()
        parent = root / send.RELAY_SOCKET_PARENT
        parent.symlink_to(other)
        with self.assertRaisesRegex(OSError, "must be a real folder of this user"):
            with send._relay_proxy_directory():  # pyright: ignore[reportPrivateUsage]
                self.fail("the relay used a link")
        self.assertEqual(list(other.iterdir()), [])
        parent.unlink()
        parent.mkdir()
        parent.chmod(0o777)
        with self.assertRaisesRegex(OSError, "must be a real folder of this user"):
            with send._relay_proxy_directory():  # pyright: ignore[reportPrivateUsage]
                self.fail("the relay used a folder that others can write")

    def test_killing_the_sender_removes_the_private_relay_socket(self) -> None:
        root = self.private_system_root()
        with short_socket_directory() as directory, socket.socket(socket.AF_UNIX) as listener:
            path = str(Path(directory) / "recipient.sock")
            listener.bind(path)
            listener.listen()
            started = sessions.process_start(os.getpid())
            assert started
            program = """
import os, re, signal, sys
from scripts.message import review_hold, send, send_later

def killed(_command, prompt, _timeout, _environment, _cwd):
    print(re.search(r'uds:([^"]+/delivery.sock)', prompt)[1], flush=True)
    os.kill(os.getpid(), signal.SIGKILL)

send.run = killed
send._validate_attempt_recipient = lambda _attempt: send.SocketAttemptValidated()
message = send.Message("uds:" + sys.argv[1], "fixture", "Preview", "body", None)
attempt = send.ClaudeDeliveryAttempt(send.RelayProcessRecipient(send.machine(), int(sys.argv[2]), sys.argv[3]), int(sys.argv[2]), sys.argv[3], sys.argv[1])
send._bound_relay(message, 2, [], {}, attempt)
"""
            result = subprocess.run([sys.executable, "-B", "-c", program, path, str(os.getpid()), started],
                                    capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
                                    cwd=Path(send.__file__).resolve().parents[2])
            self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
            proxy = Path(result.stdout.strip())
            self.assertEqual(proxy.parent.parent, root / send.RELAY_SOCKET_PARENT)
            self.assertFalse(proxy.parent.exists(), str(proxy))

    def test_recovered_session_without_a_socket_stays_queued(self) -> None:
        address = "uds:/fixture/missing.sock"
        target = send.ConversationRecipient(send.machine(), "recipient")
        attempt = send.ClaudeDeliveryAttempt(target, os.getpid(), "fixture-start", address[4:])
        message = send.Message(address, "fixture", "Preview", "body", None, claude_attempt=attempt)
        with (mock.patch.object(sessions, "read_registry", return_value=sessions.RegistryRead((), ())),
              mock.patch.object(unit_lookup, "checked_conversation", return_value=unit_lookup.ProvedAbsentUnit()),
              mock.patch.object(staff, "snapshot", side_effect=staff.StaffAbsent("staff record is absent")) as membership,
              mock.patch.object(send, "relay", return_value=send.ConfirmedSocketMiss("queued", "ENOENT")) as relay):
            _, result = send.relay_socket(message, 2)
        membership.assert_not_called()
        self.assertEqual(result.outcome, "queued", result.detail)
        self.assertEqual(result.receiver, "session:recipient")
        relay.assert_called_once_with(message, 2)

    def test_a_review_batch_retry_follows_the_staff_member_after_a_clear(self) -> None:
        address = "uds:/fixture/missing.sock"
        target = send.StaffClaudeRecipient(staff.StaffId("member"), send.ConversationRecipient(send.machine(), "before-clear"))
        attempt = send.ClaudeDeliveryAttempt(target, os.getpid(), "fixture-start", address[4:])
        message = send.Message(address, "fixture", "Preview", "body", None, claude_attempt=attempt)
        member = staff.StaffRow(staff.StaffId("member"), "unit", "Member", staff.StaffRoot(),
                                current_session=staff.StaffId("after-clear"), unit_type=staff.UnitDetails("direct"))
        with (mock.patch.object(sessions, "read_registry", return_value=sessions.RegistryRead((), ())),
              mock.patch.object(unit_lookup, "checked_conversation", return_value=unit_lookup.ProvedAbsentUnit()),
              mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((member,))),
              mock.patch.object(send, "relay", return_value=send.ConfirmedSocketMiss("queued", "ENOENT"))):
            kept, result = send.relay_socket(message, 2, review_session="before-clear")
        self.assertEqual(result.outcome, "queued", result.detail)
        self.assertEqual(result.receiver, "session:after-clear")
        # The sender queues the batch to this staff mailbox, which the new session reads.
        self.assertEqual(kept.claude_attempt, attempt)

    def test_routing_refuses_two_live_generations_when_one_environment_is_unreadable(self) -> None:
        from scripts.herdr import pane_reader, herdr

        conversation = fixture_runtime_id("routing-recipient")
        mailbox = send.ConversationRecipient("fixture", conversation)
        message = send.Message(mailbox.address, "fixture", "Preview", "body", None)
        place = HerdrPlace("agents", "w1:p1")
        readable_pid, denied_pid = 998070, 998071
        pids = (readable_pid, denied_pid)
        info = {"process_info": {"foreground_processes": [{"pid": pid, "argv": ["claude"]} for pid in pids]}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            registry_dir = root / "sessions"
            registry_dir.mkdir()
            environment = {**fake_unit_host.environment(root), "NOTIFIER_SESSIONS_DIR": str(registry_dir)}
            for pid in pids:
                fake_unit_host.process(environment, pid, 1, ["claude"], {})
            denied_path = root / "proc" / str(denied_pid) / "environ"
            read_bytes = Path.read_bytes

            def read_process_file(path: Path) -> bytes:
                if path == denied_path:
                    raise PermissionError(13, "Permission denied", str(path))
                return read_bytes(path)

            first = sessions.SessionRecord(pid=readable_pid, sessionId=conversation, procStart="1",
                name="recipient", updatedAt=1, formerNames=[], tmux="", messagingSocketPath=str(root / "recipient.sock"))
            second: sessions.SessionRecord = {**first, "pid": denied_pid, "messagingSocketPath": ""}
            _ = (registry_dir / f"{readable_pid}.json").write_text(json.dumps(first))
            with (mock.patch.dict(os.environ, environment), fake_unit_host.private_process_registry(),
                  mock.patch.object(Path, "read_bytes", read_process_file),
                  mock.patch.object(staff, "runtime_id", return_value=conversation),
                  mock.patch.object(herdr, "live_sessions", return_value=[{"name": place.session}]),
                  mock.patch.object(herdr, "herdr_processes", return_value=[
                      herdr.HerdrProcess(pid, place, {}, "claude", directory) for pid in pids]),
                  mock.patch.object(pane_reader.HerdrReader, "listed", return_value=[{"pane_id": place.pane}]),
                  mock.patch.object(pane_reader.HerdrReader, "result", return_value=info)):
                for second_start, expected in (("2", send.RelayAttempt), ("1", send.ClaudeRoutingFailed)):
                    with self.subTest(second_start=second_start):
                        second["procStart"] = second_start
                        _ = (registry_dir / f"{denied_pid}.json").write_text(json.dumps(second))
                        registry = sessions.read_registry()
                        running = sessions.running_records(registry)
                        self.assertEqual({row["pid"] for row in running},
                                         set(pids) if second_start == "1" else {readable_pid})
                        plan = send.relay_plan(message, registry, running, staff.StaffSnapshot(()), mailbox)
                        self.assertIsInstance(plan, expected)
                        if isinstance(plan, send.ClaudeRoutingFailed):
                            self.assertIn("Permission denied", plan.failure.reason)

    def test_delivery_refuses_an_unbound_socket_and_sends_over_the_checked_connection(self) -> None:
        from scripts.herdr import pane_reader, herdr

        with (short_socket_directory() as directory, socket.socket(socket.AF_UNIX) as listener,
              mock.patch.object(send, "STATE", Path(directory) / "message"),
              mock.patch.object(sessions, "sessions_dir", return_value=Path(directory)),
              mock.patch.object(send, "claude_binary", return_value="/fixture/claude"),
              mock.patch.object(send, "_relay_account", return_value=accounts.LegacyHomeLaunch()),
              mock.patch.object(models_registry, "claude_model", return_value="fixture"),
              mock.patch.object(send, "run") as launch):
            path = str(Path(directory) / "recipient.sock")
            listener.bind(path)
            listener.listen()
            listener.settimeout(2)
            message = send.Message(f"uds:{path}", "test", "Preview", "body", None)
            conversation = fixture_runtime_id("argv-missing-recipient")

            def record(pid: int) -> sessions.SessionRecord:
                started = sessions.process_start(pid)
                assert started is not None
                row = sessions.SessionRecord(pid=pid, sessionId=conversation, procStart=started,
                    name="recipient", updatedAt=1, formerNames=[], tmux="", messagingSocketPath=path)
                _ = (Path(directory) / f"{pid}.json").write_text(json.dumps(row))
                return row

            def checked(pid: int) -> unit_lookup.ProvedLiveUnit:
                row = record(pid)
                return unit_lookup.ProvedLiveUnit(
                    unit_lookup.LiveClaude("recipient", conversation, path, pid),
                    session_staff.ProvedProcessGeneration(pid, row.get("procStart", "")))

            self.assertEqual(send.relay(message, 2).outcome, "failed")
            launch.assert_not_called()

            def bound(pid: int) -> send.Message:
                proved = checked(pid).generation
                assert isinstance(proved, session_staff.ProvedProcessGeneration)
                attempt = send.ClaudeDeliveryAttempt(send.ConversationRecipient(send.machine(), conversation),
                                                    pid, proved.started, path)
                return replace(message, claude_attempt=attempt)

            _, wrong = send.relay_socket(bound(os.getppid()), 2)
            self.assertEqual(wrong.outcome, "failed")
            self.assertIn("peer is not the Claude owner", wrong.detail)
            launch.assert_not_called()
            with listener.accept()[0] as rejected:
                self.assertEqual(rejected.recv(1), b"")

            def relay(command: list[str], prompt: str, _timeout: float,
                      _environment: dict[str, str], _cwd: Path, *,
                      change_report: Callable[[], None] | None = None,
                      expect_no_write: bool = False) -> tuple[int, str, str]:
                destination = cast(str, json.loads(next(line[6:] for line in prompt.splitlines()
                                                       if line.startswith("- to: "))))
                self.assertNotEqual(destination, message.to)
                text = send.agent_text(message, via_relay=True)
                self.assertEqual(approve_relay_call(command, message.to, STAND_IN + " changed", message.summary), 0)
                self.assertEqual(approve_relay_call(command, destination, STAND_IN, message.summary, "t2"), 2)
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(2)
                    client.connect(destination.removeprefix("uds:"))
                    if change_report is not None:
                        change_report()
                    wire = stream({"type": "auth", "token": "fixture"}).encode() + relay_wire(text)
                    client.sendall(wire)
                    client.shutdown(socket.SHUT_WR)
                    if expect_no_write:
                        self.assertEqual(client.recv(1), b"")
                        return 0, stream(INIT, call(STAND_IN + " changed", target=message.to), answer(OK)), ""
                    with listener.accept()[0] as checked:
                        checked.settimeout(2)
                        with checked.makefile("rb") as request:
                            self.assertEqual(request.read(), wire)
                        checked.sendall(b"fixture reply")
                    self.assertEqual(client.recv(40), b"fixture reply")
                return 0, stream(INIT, call(STAND_IN + " changed", target=message.to), answer(OK)), ""

            pid = os.getpid()
            registered = record(pid)
            # Use the real socket PID and keep its arguments absent from the Herdr fixture.
            proc = Path(directory) / "proc"
            proc.mkdir()
            observation = sessions.RegistryObservation(registered, {})
            stale = sessions.RegistryObservation({**registered, "procStart": "different start"}, {})
            invalid = sessions.RegistryObservation({**registered, "sessionId": "invalid-id"}, {})
            place = herdr.HerdrPlace("fixture", "w1:p1")
            other_conversation = fixture_runtime_id("other-pane-conversation")
            other = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(other_conversation),
                                            registered.get("procStart", ""), {})
            registry_path = Path(directory) / f"{pid}.json"
            changed_record: sessions.SessionRecord = {**registered, "sessionId": other_conversation}
            late_refusals: dict[str, tuple[object, str]] = {
                "pane report changed after connection": ({"kind": "id", "value": other_conversation},
                                                         "the Claude pane reports a different conversation"),
                "pane report unreadable after connection": ({"kind": "id", "value": 7},
                                                            "cannot read the Claude pane report before delivery"),
                "pane report has null kind after connection": ({"kind": None, "value": None},
                                                               "cannot read the Claude pane report before delivery"),
                "registry changed during pane read": (None, "registry record does not match"),
            }
            for case, foreground, entries, pane_report, expected in (
                    ("argv missing", pid, (observation,), "", "sent"),
                    ("matching pane report", pid, (observation,), conversation, "sent"),
                    ("legacy pane report without kind", pid, (observation,), "", "sent"),
                    ("start mismatch", pid, (stale,), "", "failed"),
                    ("PID mismatch", os.getppid(), (observation,), "", "failed"),
                    ("two records", pid, (observation, stale), "", "failed"),
                    ("another owner", pid, (observation,), "", "failed"),
                    ("conflicting pane report", pid, (observation,), other_conversation, "failed"),
                    ("unreadable pane report", pid, (observation,), "", "failed"),
                    ("invalid session ID", pid, (invalid,), "", "failed"),
                    ("registry changed before relay", pid, (observation,), "", "failed"),
                    ("pane report changed after connection", pid, (observation,), conversation, "failed"),
                    ("pane report unreadable after connection", pid, (observation,), conversation, "failed"),
                    ("pane report has null kind after connection", pid, (observation,), conversation, "failed"),
                    ("registry changed during pane read", pid, (observation,), conversation, "failed")):
                process = {"name": "claude", "pid": foreground, "argv": ["claude"] if case == "another owner" else []}
                if case == "another owner":
                    foreground_test_support.write_argv(proc, pid, ["claude"])
                else:
                    (proc / str(pid) / "cmdline").unlink(missing_ok=True)
                info = {"process_info": {"foreground_processes": [process]}}
                pane: dict[str, object] = {"pane_id": place.pane}
                if pane_report:
                    pane["agent_session"] = {"kind": "id", "value": pane_report}
                if case == "unreadable pane report":
                    pane["agent_session"] = {"kind": "id"}
                if case == "legacy pane report without kind":
                    pane["agent_session"] = {"value": None}

                def read_pane_and_change_registry(*_args: object, **_kwargs: object) -> list[dict[str, object]]:
                    _ = registry_path.write_text(json.dumps(changed_record))
                    return [pane]

                with (self.subTest(case=case),
                      mock.patch.object(pane_reader, "proc_root", return_value=proc),
                      mock.patch.object(herdr, "live_sessions", return_value=[{"name": place.session}]),
                      mock.patch.object(herdr, "herdr_processes",
                          return_value=[herdr.HerdrProcess(pid, place, {}, "claude", directory)]),
                      mock.patch.object(pane_reader, "native_process", return_value=other),
                      mock.patch.object(pane_reader.HerdrReader, "listed", return_value=[pane]) as read_panes,
                      mock.patch.object(pane_reader.HerdrReader, "result", return_value=info)):
                    launch.reset_mock()
                    late = late_refusals.get(case)
                    change_report = (None if late is None or late[0] is None
                                     else partial(pane.__setitem__, "agent_session", late[0]))
                    launch.side_effect = partial(
                        relay, expect_no_write=late is not None, change_report=change_report)
                    registry = sessions.RegistryRead(entries, ())
                    recipient = entries[0].record["sessionId"]
                    mailbox = send.ConversationRecipient(send.machine(), recipient)
                    _ = registry_path.write_text(json.dumps(entries[0].record))
                    plan = send.relay_plan(replace(message, to=f"session:{recipient}"), registry,
                        sessions.running_records(registry), staff.StaffSnapshot(()), mailbox)
                    if expected == "sent" or case == "registry changed before relay" or late is not None:
                        assert isinstance(plan, send.RelayAttempt), plan
                        if case == "registry changed before relay":
                            _ = registry_path.write_text(json.dumps(stale.record))
                        if case == "registry changed during pane read":
                            read_panes.side_effect = read_pane_and_change_registry
                        result = send.relay(plan.message, 2)
                        self.assertEqual(result.outcome, expected, result.detail)
                        if expected == "sent":
                            launch.assert_called_once()
                        elif late is not None:
                            self.assertIn(late[1], result.detail)
                            launch.assert_called_once()
                            with listener.accept()[0] as rejected:
                                rejected.settimeout(2)
                                self.assertEqual(rejected.recv(1), b"")
                        else:
                            self.assertIn("registry record does not match", result.detail)
                            launch.assert_not_called()
                    else:
                        self.assertIsInstance(plan, send.ClaudeRoutingFailed)
                        launch.assert_not_called()

            launch.side_effect = relay
            connect = unit_lookup.connect_claude_socket

            def high_connection(path: str, pid: int, started: str, *, timeout: float = 0.0
                                ) -> socket.socket | unit_lookup.SocketUnavailable:
                peer = connect(path, pid, started, timeout=timeout)
                if isinstance(peer, unit_lookup.SocketUnavailable):
                    return peer
                with peer:
                    limits = resource.getrlimit(resource.RLIMIT_NOFILE)
                    if limits[1] != resource.RLIM_INFINITY and limits[1] <= 1024:
                        self.skipTest("the process cannot allocate a descriptor above 1023")
                    if limits[0] != resource.RLIM_INFINITY and limits[0] <= 1024:
                        resource.setrlimit(resource.RLIMIT_NOFILE, (1025, limits[1]))
                    try:
                        fd = fcntl.fcntl(peer, fcntl.F_DUPFD_CLOEXEC, 1024)
                    finally:
                        resource.setrlimit(resource.RLIMIT_NOFILE, limits)
                    high = socket.socket(fileno=fd)
                    high.settimeout(timeout)
                    return high

            with mock.patch.object(unit_lookup, "connect_claude_socket", side_effect=high_connection):
                _, result = send.relay_socket(bound(os.getpid()), 2)
                self.assertEqual(result.outcome, "sent", result.detail)

    def test_early_response_cannot_confirm_a_partial_request(self) -> None:
        with (short_socket_directory() as directory, socket.socket(socket.AF_UNIX) as listener,
              socket.socket(socket.AF_UNIX) as client,
              mock.patch.object(send, "STATE", Path(directory) / "message"),
              mock.patch.object(send, "claude_binary", return_value="/fixture/claude"),
              mock.patch.object(send, "_relay_account", return_value=accounts.LegacyHomeLaunch()),
              mock.patch.object(models_registry, "claude_model", return_value="fixture")):
            path = str(Path(directory) / "recipient.sock")
            listener.bind(path)
            listener.listen()
            listener.settimeout(2)
            started = sessions.process_start(os.getpid())
            assert started
            publish_relay_identity(os.getpid(), "fixture", send.STATE / "relay_senders")
            owner = send.RelayProcessRecipient(send.machine(), os.getpid(), started)
            attempt = send.ClaudeDeliveryAttempt(owner, owner.pid, owner.started, path)
            message = send.Message(f"uds:{path}", "fixture", "Preview", "body", None, claude_attempt=attempt)

            def launch(command: list[str], prompt: str, _timeout: float,
                       _environment: dict[str, str], _cwd: Path) -> tuple[int, str, str]:
                target = cast(str, json.loads(next(line[6:] for line in prompt.splitlines()
                                                  if line.startswith("- to: "))))
                text = send.agent_text(message, via_relay=True)
                self.assertEqual(approve_relay_call(command, target, STAND_IN, message.summary), 0)
                partial = stream({"type": "auth", "token": "fixture"}).encode() + relay_wire(text)[:-3]
                client.settimeout(2)
                client.connect(target[4:])
                client.sendall(partial)
                with listener.accept()[0] as peer:
                    peer.sendall(b"early reply")
                    self.assertEqual(client.recv(40), b"early reply")
                    peer.setblocking(False)
                    with self.assertRaises(BlockingIOError):
                        _ = peer.recv(1)
                    return 0, stream(INIT, call(STAND_IN, target=target), answer(OK)), ""

            with mock.patch.object(send, "run", side_effect=launch):
                result = send.relay(message, 2)
        self.assertNotIsInstance(result, send.UncertainRelayDelivery)
        self.assertEqual(result, send.Result("failed", "SendMessage has no matching completed proxy forward"))

    def test_relay_summary_keeps_complete_utf16_pairs(self) -> None:
        prefix = "x" * 198
        message = send.Message(RELAY_FIXTURE_TARGET, "fixture", prefix + "🌙tail", "body", None)
        self.assertEqual(send.relay_summary(message), prefix + "🌙")
        self.assertEqual(send.relay_summary(replace(message, summary=prefix + "x🌙")), prefix + "x")

    def test_proxy_accepts_only_the_approved_claude_message_body(self) -> None:
        with (short_socket_directory() as directory, socket.socket(socket.AF_UNIX) as listener,
              mock.patch.object(send, "STATE", Path(directory) / "message"),
              mock.patch.object(send, "claude_binary", return_value="/fixture/claude"),
              mock.patch.object(send, "_relay_account", return_value=accounts.LegacyHomeLaunch()),
              mock.patch.object(models_registry, "claude_model", return_value="fixture")):
            path = str(Path(directory) / "recipient.sock")
            listener.bind(path)
            listener.listen()
            listener.settimeout(2)
            started = sessions.process_start(os.getpid())
            assert started
            publish_relay_identity(os.getpid(), "fixture", send.STATE / "relay_senders")
            owner = send.RelayProcessRecipient(send.machine(), os.getpid(), started)
            attempt = send.ClaudeDeliveryAttempt(owner, owner.pid, owner.started, path)
            ordinary = "  Snow ☃\nSecond line. "
            long_body = "x" * 500 + "\nSecond line."
            # Claude Code 2.1.319 supplies the expected wire bodies.
            cases = (
                ("matching", ordinary, ordinary, True),
                ("long first line", long_body, long_body, True),
                ("quoted closing tag", "Quote: </cross-session-message>.", r"Quote: <\/cross-session-message>.", True),
                ("quoted opening tag", "Quote: <cross-session-message>.", r"Quote: <\cross-session-message>.", True),
                ("already escaped tag", r"Quote: <\cross-session-message>.", r"Quote: <\cross-session-message>.", True),
                ("fullwidth opener", "Quote: ＜cross-session-message>.", r"Quote: <\cross-session-message>.", True),
                ("small opener", "Quote: ﹤cross-session-message>.", r"Quote: <\cross-session-message>.", True),
                ("angle opener", "Quote: 〈cross-session-message>.", r"Quote: <\cross-session-message>.", True),
                ("zero-width character", "Quote: <cross-\u200bsession-message>.",
                 "Quote: <\\cross-\u200bsession-message>.", True),
                ("fullwidth closer after opener", "Quote: <＞cross-session-message>.",
                 "Quote: <＞cross-session-message>.", True),
                ("fullwidth tag closer", "Quote: <cross-session-message＞.", r"Quote: <\cross-session-message＞.", True),
                ("fullwidth closing tag", "Quote: ＜／cross-session-message＞.",
                 r"Quote: <\／cross-session-message＞.", True),
                ("folded tag letter", "Quote: <𝕔ross-session-message>.", r"Quote: <\𝕔ross-session-message>.", True),
                ("other message tags", "Quote: <teammate-message> <agent_message>.",
                 r"Quote: <\teammate-message> <\agent_message>.", True),
                ("unrelated", ordinary, "another message", False),
                ("empty", ordinary, "", False),
                ("changed bracket", "1 < 2", "1 ＜ 2", False),
                ("added backslash", "1 < 2", r"1 <\ 2", False),
                ("removed backslash in plain text", r"1 <\ 2", "1 < 2", False),
                ("removed backslash", r"Quote: <\cross-session-message>.", "Quote: <cross-session-message>.", False),
                ("doubled backslash", r"Quote: <\cross-session-message>.", r"Quote: <\\cross-session-message>.", False),
                ("extra backslash before fullwidth closer", "Quote: <＞cross-session-message>.",
                 r"Quote: <\＞cross-session-message>.", False),
            )
            for label, original, body, should_deliver in cases:
                with self.subTest(label=label):
                    first, separator, rest = original.partition("\n")
                    message = send.Message(f"uds:{path}", "fixture", first, original, None, claude_attempt=attempt)
                    summary = first[:200]
                    text = send.agent_text(message, via_relay=True)
                    self.assertEqual(without_sent_header(text), first + "\nSender native id: unavailable\nShown sender: fixture" + separator + rest)
                    payload = send.agent_text(replace(message, text=body), via_relay=True) if body else ""
                    wire = stream({"type": "auth", "token": "fixture"}).encode() + relay_wire(payload)

                    def launch(command: list[str], prompt: str, _timeout: float,
                               _environment: dict[str, str], _cwd: Path) -> tuple[int, str, str]:
                        target = cast(str, json.loads(next(line[6:] for line in prompt.splitlines()
                                                          if line.startswith("- to: "))))
                        self.assertIn(f"- summary: {json.dumps(summary)}\n", prompt)
                        self.assertLessEqual(len(target), 300)
                        guard = run_relay_guard(command, target, STAND_IN, summary)
                        self.assertEqual(guard.returncode, 0, guard.stderr)
                        hook = send.as_dict(send.as_dict(send.loads(guard.stdout))["hookSpecificOutput"])
                        self.assertEqual(hook["updatedInput"], {"to": target, "message": text, "summary": summary})
                        with socket.socket(socket.AF_UNIX) as client:
                            client.settimeout(2)
                            client.connect(target[4:])
                            client.sendall(wire)
                            client.shutdown(socket.SHUT_WR)
                            if should_deliver:
                                with listener.accept()[0] as peer:
                                    peer.settimeout(2)
                                    with peer.makefile("rb") as reader:
                                        self.assertEqual(reader.read(), wire)
                            self.assertEqual(client.recv(1), b"")
                        return 0, stream(INIT, call(STAND_IN, target=target, summary=summary), answer(OK)), ""

                    with mock.patch.object(send, "run", side_effect=launch):
                        result = send.relay(message, 2)
                    if should_deliver:
                        self.assertEqual(result.outcome, "sent", result.detail)
                        self.assertIn("verbatim", result.detail)
                        self.assertEqual(relay_mismatches(send.STATE), [])
                    else:
                        with listener.accept()[0] as peer:
                            peer.settimeout(2)
                            self.assertEqual(peer.recv(1), b"")
                        refused = send.RefusedRelayRequest("failed", "the relay request does not match the approved payload")
                        self.assertIsInstance(result, send.RefusedRelayRequest)
                        self.assertEqual(result, refused)

    def test_proxy_forwarding_failure_reaches_the_sender(self) -> None:
        with (short_socket_directory() as directory, socket.socket(socket.AF_UNIX) as listener,
              mock.patch.object(send, "STATE", Path(directory) / "message"),
              mock.patch.object(send, "claude_binary", return_value="/fixture/claude"),
              mock.patch.object(send, "_relay_account", return_value=accounts.LegacyHomeLaunch()),
              mock.patch.object(models_registry, "claude_model", return_value="fixture"),
              mock.patch.object(send, "_forward_relay_socket", side_effect=BrokenPipeError("fixture broken pipe"))):
            path = str(Path(directory) / "recipient.sock")
            listener.bind(path)
            listener.listen()
            started = sessions.process_start(os.getpid())
            assert started
            publish_relay_identity(os.getpid(), "fixture", send.STATE / "relay_senders")
            attempt = send.ClaudeDeliveryAttempt(send.RelayProcessRecipient(send.machine(), os.getpid(), started), os.getpid(), started, path)
            message = send.Message(f"uds:{path}", "fixture", "Preview", "body", None, claude_attempt=attempt)
            with mock.patch.object(send, "run", return_value=(0, stream(INIT, call(STAND_IN), answer(OK)), "")):
                result = send.relay(message, 2)
        self.assertNotIsInstance(result, send.UncertainRelayDelivery)
        self.assertEqual(result, send.Result("failed", "cannot forward through the checked socket: fixture broken pipe"))

    def test_relay_imports_only_its_temporary_checkout(self) -> None:
        repository = Path(send.__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            selected, other, home = (base / name for name in ("selected", "other", "home"))
            home.mkdir()
            record = base / "relay-import.json"
            observer = ("\nimport scripts\n"
                        + "with open(os.environ['RELAY_IMPORT_RECORD'], 'w') as output:\n"
                        + "    json.dump([__file__, list(scripts.__path__), os.environ.get('PYTHONPATH', '')], output)\n")
            for checkout in (selected, other):
                _ = shutil.copytree(repository / "scripts", checkout / "scripts",
                                    ignore=shutil.ignore_patterns("__pycache__"))
                identity = checkout / "scripts/message/relay_identity.py"
                _ = identity.write_text(identity.read_text() + observer)
            _ = (other / "scripts/__init__.py").write_text("")
            fake = base / "fake-claude"
            message = fixture_bound_message("uds:/fixture", "copy-sender", "Copy", "body")
            payload = stream(INIT, call(send.agent_text(message, via_relay=True)), answer(OK))
            _ = fake.write_text(f"#!/bin/sh\nprintf '%s' {shlex.quote(payload)}\n")
            fake.chmod(0o755)
            with (mock.patch.dict(os.environ, {
                    "HOME": str(home), "PYTHONPATH": str(other), "RELAY_IMPORT_RECORD": str(record),
                    "XDG_CACHE_HOME": str(base / "cache"),
                  }),
                  mock.patch.object(send, "__file__", str(selected / "scripts/message/send.py")),
                  mock.patch.object(send, "STATE", base / "state"),
                  mock.patch.object(send, "_bound_relay", side_effect=run_bound_fixture),
                  mock.patch.object(send, "claude_binary", return_value=str(fake)),
                  mock.patch.object(accounts, "account_for_unscoped_launch", return_value=accounts.LegacyHomeLaunch()),
                  mock.patch.object(models_registry, "claude_model", return_value="fixture")):
                result = send.relay(message, TEST_HANG_GUARD_SECS)
            self.assertEqual(result.outcome, "sent", result.detail)
            filename, paths, inherited = cast(tuple[str, list[str], str], json.loads(record.read_text()))
            self.assertEqual(Path(filename), selected / "scripts/message/relay_identity.py")
            self.assertEqual(paths, [str(selected / "scripts")])
            self.assertNotIn(str(other), inherited.split(os.pathsep))
            self.assertNotIn(str(selected), inherited.split(os.pathsep))

    def test_relay_reads_its_cleanup_budget_before_starting_the_process(self) -> None:
        class TimedOutRelay:
            returncode: int = 0

            def __init__(self) -> None:
                self.timeouts: list[float] = []
                self.inputs: list[str | None] = []
                self.signals: list[int] = []

            def communicate(self, stdin: str | None = None, *, timeout: float) -> tuple[str, str]:
                self.inputs.append(stdin)
                self.timeouts.append(timeout)
                if len(self.timeouts) == 1:
                    raise subprocess.TimeoutExpired("relay", timeout)
                return "", ""

            def send_signal(self, sig: int) -> None:
                self.signals.append(sig)

        process = TimedOutRelay()
        started = False

        @contextmanager
        def launch() -> Generator[TimedOutRelay]:
            nonlocal started
            started = True
            yield process

        def read_grace() -> float:
            self.assertFalse(started)
            return 0.5

        with (mock.patch.object(subprocess, "Popen", return_value=launch()),
              mock.patch.object(send, "kill_grace", new=read_grace),
              mock.patch.dict(os.environ, {"SEND_REPEAT_NOTICE_JOB": "1"})):
            self.assertEqual(send.run(["relay"], "body", 1), (None, "", ""))
        self.assertEqual(process.timeouts, [1, 0.5])
        self.assertEqual(process.inputs, ["body", None])
        self.assertEqual(process.signals, [signal.SIGTERM])

    def test_parser_default_timeout_changes_without_a_reload(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory)
            with mock.patch.dict(os.environ, {"CONF_DIR": str(config)}):
                for seconds in (11, 17):
                    _ = (config / "send.conf").write_text(f"# range: 0.001..\ndelivery_timeout={seconds}\nsession_batch_minutes=15\ndirector_batch_bytes=32768\n")
                    self.assertEqual(send.parse(["--to", "user", "--summary", "Title", "--text", "Body", "--no-action"]).timeout,
                                     seconds)

    def test_relay_publishes_its_sender_before_exec_and_keeps_the_socket_owners_pid(self) -> None:
        with short_socket_directory() as directory:
            root = Path(directory)
            executable = root / "fake-claude"
            _ = executable.write_text(
                f"#!{sys.executable}\n"
                + "import os, pathlib, socket, sys\n"
                + "root = pathlib.Path(sys.argv[1])\n"
                + "assert (root / 'relay_senders' / str(os.getpid())).read_text() == 'verify'\n"
                + "from scripts.message.relay_identity import RelayIdentity, live_relay_identity\n"
                + "assert isinstance(live_relay_identity(os.getpid(), root / 'relay_senders'), RelayIdentity)\n"
                + "with socket.socket(socket.AF_UNIX) as listener:\n"
                + "    listener.bind(str(root / (str(os.getpid()) + '.sock')))\n"
                + "    print(os.getpid())\n")
            executable.chmod(0o755)
            completed = subprocess.run([sys.executable, "-c", send.RELAY_EXEC,
                str(root / "relay_senders"), "verify", "session:original", str(executable), str(root)],
                capture_output=True, text=True, check=True)
            self.assertEqual((root / "relay_senders" / completed.stdout.strip()).read_text(), "verify")
            identity = root / "relay_senders" / f"{completed.stdout.strip()}.identity"
            self.assertEqual(json.loads(identity.read_text())["sender_native_id"], "session:original")
            self.assertEqual(list((root / "relay_senders").glob(".*.tmp")), [])

    def test_an_interrupted_relay_record_publish_retries_before_starting_claude(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            argv = ["-c", str(root), "verify", "unavailable", "/fixture/claude", "-p"]
            with mock.patch.object(sys, "argv", argv), mock.patch.object(os, "getpid", return_value=4242), \
                    mock.patch.object(os, "execvpe", side_effect=KeyboardInterrupt) as launch:
                with mock.patch.object(os, "replace", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                    exec(compile(send.RELAY_EXEC, "<relay>", "exec"), {})
                launch.assert_not_called()
                self.assertFalse((root / "4242").exists())
                with self.assertRaises(KeyboardInterrupt):
                    exec(compile(send.RELAY_EXEC, "<relay>", "exec"), {})
                self.assertEqual((root / "4242").read_text(), "verify")
                launch.assert_called_once_with("/fixture/claude", ["/fixture/claude", "-p"], os.environ)
                self.assertFalse((root / ".4242.tmp").exists())

    def test_relay_delivers_captured_sender_display_and_checks_that_payload_verbatim(self) -> None:
        original = "Message from sender-address: Preview\n\nbody"
        displayed = ("Message from sender-address: Preview\nSender native id: unavailable"
                     "\nShown sender: sdlc · roles · worker test\nSent: 01:12 EST\n\nbody")
        at = datetime(2026, 11, 19, 6, 12, tzinfo=timezone.utc)
        changed_message = {
            "time": at.isoformat(), "to": RELAY_FIXTURE_TARGET, "to_truncated": False,
            "text_difference": {"first_difference": 0, "approved_window": STAND_IN, "sent_window": original[:32]},
        }
        other_target = "session:other"

        def transport(message: send.Message, timeout: float, command: list[str], env: dict[str, str],
                      attempt: send.ClaudeDeliveryAttempt) -> send.RelayTransportResponse:
            observed = run_bound_fixture(message, timeout, command, env, attempt)
            if message.message_kind is review_hold.SessionMessageKind.USER_ANNOUNCEMENT:
                return replace(observed, forward=send.RelayRequestNotForwarded())
            return observed

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / ".claude").mkdir()
            _ = write_registry(home / ".claude/config/models.conf")
            _ = (home / ".claude.json").write_text(json.dumps({
                "oauthAccount": {"emailAddress": "fixture@example.invalid"}}))
            gpg = home / "bin/gpg"
            gpg.parent.mkdir()
            _ = gpg.write_text("#!/bin/sh\nprintf '%s\\n' fixture-token\n")
            gpg.chmod(0o700)
            token_file = home / ".config/claude/oauth-token.gpg"
            token_file.parent.mkdir(parents=True)
            private_result: dict[str, object] = {"type": "result", "is_error": False, "result": "private relay output"}
            error_result: dict[str, object] = {"type": "result", "is_error": True,
                                               "result": "API error: 503\n  Service unavailable"}
            stderr = "relay stderr\n"
            for label, code, events, outcome, detail, mismatches in (
                ("approved", 0, stream(INIT, call(STAND_IN), answer(OK)), "sent", "; verbatim;", []),
                ("changed message", 0, stream(INIT, call(original), answer(OK)), "sent",
                 "guard set the approved input", [changed_message]),
                ("changed target", 0, stream(INIT, call(STAND_IN, target=other_target), answer(OK)), "sent",
                 "guard set the approved input", [{"time": at.isoformat(), "to": other_target, "to_truncated": False}]),
                ("changed summary", 0, stream(INIT, call(STAND_IN, summary="Different"), answer(OK)), "sent",
                 "guard set the approved input", [{"time": at.isoformat(), "to": RELAY_FIXTURE_TARGET,
                                                   "to_truncated": False, "summary_changed": True}]),
                ("timeout", None, stream(INIT, call(STAND_IN)), "failed",
                 "relay timed out after 10 s; delivery unconfirmed", []),
                ("timeout with changed message", None, stream(INIT, call(original)), "failed",
                 "relay timed out after 10 s; delivery unconfirmed", [changed_message]),
                ("second call refused", 0,
                 stream(INIT, call(original), answer(OK), call(STAND_IN, "refused"),
                        answer("already approved", "refused", error=True)),
                 "sent", "guard set the approved input; forwarded 1 of 2 SendMessage calls", [changed_message]),
                ("Mac announcement without a call", 1, stream(INIT, private_result), "queued",
                 "relay exit 1: the relay made no SendMessage call", []),
                ("Mac announcement with an error result", 1, stream(INIT, error_result), "queued",
                 "relay exit 1: the relay made no SendMessage call: API error: 503 Service unavailable", []),
                ("Mac announcement login failure", 1,
                 stream(INIT, {"type": "assistant", "error": "authentication_failed"}, private_result),
                 "queued", "Mac relay login failed", []),
                ("Mac announcement login failure with an error result", 1,
                 stream(INIT, {"type": "assistant", "error": "authentication_failed"},
                        {"type": "result", "is_error": True, "result": "Not logged in · Please run /login"}),
                 "queued", "Mac relay login failed", []),
            ):
                state = home / label
                announcement = label.startswith("Mac announcement")
                if announcement:
                    _ = token_file.write_text("fixture ciphertext")
                with (
                    self.subTest(label=label),
                    mock.patch.dict(os.environ, {**self.session_environment,
                                                 "HOME": str(home), "PATH": f"{gpg.parent}{os.pathsep}{os.environ['PATH']}",
                                                 "USER_ZONE": "America/New_York"}, clear=True),
                    mock.patch.object(send, "now", return_value=at),
                    scratch_accounts_config() as config,
                    mock.patch.object(send, "_bound_relay", side_effect=transport),
                    mock.patch.object(send, "claude_binary", return_value="claude"),
                    mock.patch.object(send, "STATE", state),
                    mock.patch.object(send, "run", return_value=(code, events, stderr)) as launch,
                ):
                    _ = write_send_config(config / "send.conf", "")
                    message = fixture_bound_message("uds:/recipient", "sender-address", "Preview", original,
                                                    "sdlc · roles · worker test")
                    if announcement:
                        message = replace(message, message_kind=review_hold.SessionMessageKind.USER_ANNOUNCEMENT)
                    self.assertEqual(send.agent_text(message, via_relay=True), displayed)
                    result = send.relay(message, 10)
                    self.assertEqual(result.outcome, outcome, result.detail)
                    if announcement:
                        self.assertEqual(result.detail, detail)
                    else:
                        self.assertIn(detail, result.detail)
                    raw = state / "relay" / f"{send.file_name(message.to)}.jsonl"
                    if announcement:
                        self.assertFalse(raw.exists())
                    else:
                        self.assertEqual(raw.read_text(), events + stderr)
                    self.assertEqual(relay_mismatches(state), mismatches)
                    if code is None:
                        self.assertIsInstance(result, send.UncertainRelayDelivery)
                    command = cast(list[str], launch.call_args.args[0])
                    self.assertEqual(command[command.index("-n") + 1], "relay/sender-address")
                    self.assertEqual(command[4], "sender-address")
                    prompt = cast(str, launch.call_args.args[1])
                    self.assertNotIn("body", prompt)
                    self.assertIn(f"- message: {json.dumps(STAND_IN)}", prompt)

    def test_relay_prompt_carries_the_stand_in_and_no_message_text(self) -> None:
        body = "line of a long report\n" * 1000
        message = send.Message("uds:/recipient", "shutdown", "Stop", body, None)
        prompt = send.relay_prompt(message)
        self.assertNotIn("line of a long report", prompt)
        self.assertIn(f"- message: {json.dumps(STAND_IN)}", prompt)
        self.assertIn(f"- summary: {json.dumps('Stop')}", prompt)
        self.assertLess(len(prompt), 1000)

    def test_relay_names_a_plain_sender_in_the_payload(self) -> None:
        message = send.Message("uds:/recipient", "shutdown", "Stop", "Stop now.\nKeep the record.", None)
        self.assertIn("Stop now.\nSender native id: unavailable\nShown sender: shutdown\nKeep the record.",
                      without_sent_header(send.agent_text(message, via_relay=True)))

    def test_relay_before_cutover_keeps_home_login_without_requiring_numbered_folders(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / ".claude").mkdir()
            _ = write_registry(home / ".claude/config/models.conf")
            _ = (home / ".claude.json").write_text(json.dumps({
                "oauthAccount": {"emailAddress": "legacy@example.invalid"}}))
            with (mock.patch.dict(os.environ, {**self.session_environment,
                                              "HOME": str(home), "CLAUDE_CODE_SESSION_ID": "caller",
                                              "PATH": os.environ["PATH"],
                                              "CLAUDE_CODE_REMOTE_MEMORY_DIR": "inherited-memory"}, clear=True),
                  scratch_accounts_config() as config,
                  mock.patch.object(send, "_bound_relay", side_effect=run_bound_fixture),
                    mock.patch.object(send, "claude_binary", return_value="claude"),
                  mock.patch.object(send, "STATE", home / "message-state"),
                  mock.patch.object(send, "run", return_value=(0, "", "")) as launch):
                _ = write_send_config(config / "send.conf", "")
                _ = send.relay(fixture_bound_message("uds:/unused", "test", "hello", "body"), 10)
            launch.assert_called_once()
            environment = cast(dict[str, str], launch.call_args.args[3])
            self.assertNotIn("CLAUDE_CONFIG_DIR", environment)
            self.assertNotIn("CLAUDE_CODE_REMOTE_MEMORY_DIR", environment)
            self.assertNotIn("CLAUDE_CODE_SESSION_ID", environment)
            self.assertEqual(list(home.glob(".claude[0-9]*")), [])

    def test_relay_uses_the_current_role_account_without_inheriting_session_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            notes = home / "notes"
            notes.mkdir()
            _ = write_registry(home / ".claude/config/models.conf")
            binaries = home / "bin"
            binaries.mkdir()
            binary = binaries / "claude"
            _ = binary.write_text("#!/bin/sh\nprintf '2.1.319 (Claude Code)\\n'\n")
            binary.chmod(0o755)
            session_root = home / "session"
            session_root.mkdir()
            with mock.patch.dict(os.environ, {"HOME": str(home), "AGENT_NOTES_DIR": str(notes),
                                             "SESSION_TEMP_ROOT": str(session_root), "USER_ZONE": "UTC",
                                             "PATH": str(binaries) + os.pathsep + os.environ["PATH"]}, clear=True):
                _ = write_config_fixture(home / ".claude/config/accounts.conf", "claude_credit_accounts=none")
                _ = (home / ".claude.json").write_text("{}")
                for label in ("claude1", "claude2", "claude3"):
                    _ = (notes / f"{label}.md").write_text(f"---\nlogin: {label}@example.invalid\n---\n")
                    self.assertEqual(accounts.setup(label), [])
                    _ = (accounts.account_dir(label) / ".claude.json").write_text(json.dumps({
                        "oauthAccount": {"emailAddress": f"{label}@example.invalid"}}))
                    catalog = accounts.account_dir(label) / "cache/model-catalog/fixture-cc.json"
                    catalog.parent.mkdir(parents=True)
                    _ = catalog.write_text(json.dumps({"fetchedAt": 1, "catalog": {"config": {
                        "provider_alias_targets": {"sonnet": {"default": f"claude-sonnet-{label}"}},
                        "models": [{"id": f"claude-sonnet-{label}", "min_claude_code_version": "2.1.319"}],
                    }}}))
                groups = fixture_groups_file(home)
                groups.parent.mkdir(parents=True, exist_ok=True)
                selections = {"showrunners": "claude3", "units": "claude2", "producers": "claude2"}
                worker_routes = accounts.accounts_config_file()
                worker_routes.parent.mkdir(parents=True, exist_ok=True)
                now = datetime.now(timezone.utc)
                reset = now + timedelta(days=1)
                worker_route = {"label": "claude2", "until": reset.isoformat()}
                exhausted_home = send.RefusedRelayRequest(
                    "refused", "accounts: claude1 has credit use off and no weekly usage left. "
                    + f"Weekly usage resets at {reset:%Y-%m-%d %H:%M %z}.")
                cases: tuple[tuple[str, staff.Kind, str | send.RefusedRelayRequest,
                                   tuple[role_map.ClaudeGroup, ...], bool], ...] = (
                    ("claude1", "session", "claude3", (), True),
                    ("", "session", "claude3", (), True),
                    ("claude1", "session", "claude1", ("showrunners",), True),
                    ("claude1", "unit", "claude2", (), True),
                    ("claude1", "showrunner", "claude3", (), True),
                    ("claude1", "producer", "claude2", (), True),
                    ("claude1", "worker", "claude2", (), True),
                    ("claude1", "unit", "claude1", ("units",), True),
                    ("claude1", "showrunner", "claude1", ("showrunners",), True),
                    ("claude1", "producer", "claude3", ("producers",), True),
                    ("claude1", "producer", "claude1", ("producers", "showrunners"), True),
                    ("claude1", "worker", "claude3", (), False),
                    ("", "worker", "claude3", (), False),
                    ("claude1", "worker", "claude1", ("showrunners",), False),
                    ("", "unit", exhausted_home, ("units",), True),
                )
                for caller, kind, expected, omitted_groups, claude_worker_route_active in cases:
                    with self.subTest(caller=caller, kind=kind, omitted_groups=omitted_groups,
                                      claude_worker_route_active=claude_worker_route_active):
                        _ = checked_groups_file(groups).write_text(json.dumps({
                            group: label for group, label in selections.items() if group not in omitted_groups
                        }))
                        routes: dict[str, object] = {"workers": "codex1"}
                        if claude_worker_route_active:
                            routes["workers_claude"] = worker_route
                        _ = worker_routes.write_text(json.dumps(routes))
                        if caller:
                            os.environ["CLAUDE_CONFIG_DIR"] = str(accounts.account_dir(caller))
                        else:
                            _ = os.environ.pop("CLAUDE_CONFIG_DIR", None)
                        if isinstance(expected, send.RefusedRelayRequest):
                            login = "claude1@example.invalid"
                            write_text_atomic(home / ".claude.json", json.dumps({"oauthAccount": {"emailAddress": login}}))
                            with usage_store.read_lock():
                                usage_store.write({login: usage_store.StoredUsage(weekly=usage_store.StoredWindow(
                                    left=0, at=now.isoformat(), resets=reset.isoformat()))})
                        os.environ["CLAUDE_CODE_SESSION_ID"] = "caller-session"
                        identity = staff.StaffId("caller-session")
                        member = staff.StaffRow(identity, kind, "fixture", staff.StaffRoot(), current_session=identity)
                        membership = staff.StaffSnapshot(()) if kind == "session" else staff.StaffSnapshot((member,))
                        with (mock.patch.object(send, "_bound_relay", side_effect=run_bound_fixture),
                              staff.supplied_snapshot(membership),
                              mock.patch.object(send, "claude_binary", return_value="claude"),
                              mock.patch.object(send, "STATE", home / "message-state"),
                              mock.patch.object(send, "run", return_value=(0, "", "")) as launch):
                            message = fixture_bound_message("uds:/unused", "test", "hello", "body")
                            result = send.relay(replace(message, stamp=send.ClaudeSender(identity)), 10)
                        if isinstance(expected, send.RefusedRelayRequest):
                            self.assertIsInstance(result, send.RefusedRelayRequest)
                            self.assertEqual(result, expected)
                            launch.assert_not_called()
                            continue
                        environment = cast(dict[str, str], launch.call_args.args[3])
                        self.assertEqual(environment["CLAUDE_CONFIG_DIR"], str(accounts.account_dir(expected)))
                        self.assertEqual(environment["CLAUDE_CODE_REMOTE_MEMORY_DIR"], str(home / ".claude"))
                        self.assertNotIn("CLAUDE_CODE_SESSION_ID", environment)
                        self.assertEqual(environment[session_folder.HELPER_ENV], "1")
                        self.assertNotIn(session_folder.FOLDER_ENV, environment)
                        self.assertFalse(Path(environment["TMPDIR"]).exists())
                        self.assertEqual(list(session_root.iterdir()), [])
                        command = cast(list[str], launch.call_args.args[0])
                        self.assertEqual(command[command.index("--model") + 1], f"claude-sonnet-{expected}")


@final
class SendTests(SendFixture):
    def test_retirement_skips_a_wrong_socket_peer_and_delivers_to_the_next_supervisor(self) -> None:
        _ = self.director_batch()
        conversation = fixture_runtime_id("retiring-director")
        self.session(conversation, "Retiring director", listen=True)
        self.session("parent", "Parent")
        self.session("supervisor", "Supervisor")
        supervisor = replace(self.staff_rows["supervisor"], kind="showrunner", unit_type=staff.NotUnit())
        parent = replace(self.staff_rows["parent"], kind="showrunner", unit_type=staff.NotUnit(),
                         id=staff.StaffId(fixture_runtime_id("retiring-director-parent")),
                         parent=staff.ReportsTo(supervisor.id))
        self.staff_rows.update(parent=parent, supervisor=supervisor)
        worktree = self.root / "retired"
        row = replace(self.staff_rows[conversation], parent=staff.ReportsTo(parent.id),
                      worktree=staff.PresentWorktree(send.machine(), worktree))
        self.staff_rows[conversation] = row
        self.assertEqual(self.send_director("Report for retirement.", recipient=conversation).outcome, "kept")
        key = review_hold.BatchRecipientKey.director(conversation)
        batch = review_hold.reserve_producer_batch(key, send.now().timestamp(), force=True)
        assert isinstance(batch, review_hold.ReservedMessageBatch)
        del self.staff_rows[conversation]
        (self.root / "sessions" / f"{conversation}.json").unlink()
        (self.root / f"{conversation}.sock").unlink()
        parent_record = self.root / "sessions/parent.json"
        record = sessions.read_session(parent_record)
        assert not isinstance(record, sessions.UnreadableSessionRecord)
        other_pid = os.getppid()
        started = sessions.process_start(other_pid)
        assert started is not None
        _ = parent_record.write_text(json.dumps({**record, "pid": other_pid, "procStart": started}))
        token = "fixture-retirement"
        journal = unit_retirement.retirement_journal(row)
        journal.parent.mkdir(parents=True, exist_ok=True)
        _ = journal.write_text(json.dumps({"completed_row": row.to_json(), "cleanup_token": token,
            "session": row.current_session, "worktree": str(worktree), "checkout": str(worktree),
            "branch": "retired", "pane_id": "", "pane_session": ""}))
        claim = staff.RetirementCheckoutClaim(token, send.machine(), worktree, worktree)
        authority = staff.StaffSnapshot(tuple(self.staff_rows.values()), retirement_cleanup={row.id: claim})

        with socket.socket(socket.AF_UNIX) as wrong, socket.socket(socket.AF_UNIX) as valid:
            for connection, name in ((wrong, "parent"), (valid, "supervisor")):
                path = self.root / f"{name}.sock"
                path.unlink()
                connection.bind(str(path))
                connection.listen()
                connection.settimeout(3)

            def launch(command: list[str], prompt: str, *_args: object) -> tuple[int, str, str]:
                destination = cast(str, json.loads(next(line[6:] for line in prompt.splitlines()
                                                       if line.startswith("- to: "))))
                summary = "Grouped messages"
                self.assertEqual(approve_relay_call(command, destination, STAND_IN, summary), 0)
                with socket.socket(socket.AF_UNIX) as client, valid.accept()[0] as peer:
                    client.settimeout(3)
                    peer.settimeout(3)
                    client.connect(destination[4:])
                    client.sendall(relay_wire(expected_relay_text(command)))
                    client.shutdown(socket.SHUT_WR)
                    with peer.makefile("rb") as request:
                        wire = request.read()
                    self.assertEqual(wire.count(b"Report for retirement."), 1)
                    peer.sendall(b"fixture reply")
                    self.assertEqual(client.recv(40), b"fixture reply")
                return 0, stream(INIT, call(STAND_IN, target=destination, summary=summary), answer(OK)), ""

            with (mock.patch.object(staff, "authority_snapshot", return_value=authority),
                  mock.patch.object(send, "relay", REAL_RELAY),
                  mock.patch.object(send, "claude_binary", return_value="/fixture/claude"),
                  mock.patch.object(accounts, "account_for_unscoped_launch", return_value=accounts.LegacyHomeLaunch()),
                  mock.patch.object(models_registry, "claude_model", return_value="fixture"),
                  mock.patch.object(send, "run", side_effect=launch) as invoked):
                timers = FakeProducerTimers(self.root)
                for active in timers.active_callbacks(include_scan=True):
                    timers.stop(active)
                with mock.patch.object(unit_lookup, "_peer_pid", return_value=0):
                    with self.assertRaisesRegex(OSError, "peer PID is unreadable"):
                        send.release_retired_director_groups(row)
                    invoked.assert_not_called()
                self.assertEqual(review_hold.reserved_batch(key), batch)
                automatic, = timers.active_callbacks(include_scan=True)
                self.assertEqual(automatic.callback, ["_retry-director-groups"])
                timers.stop(automatic)
                legacy = self.root / f"{review_hold.director_retry_unit(row.id)}.timer"
                legacy.touch()
                self.assertEqual(shutdown.main(["_recover-director-groups", row.id]), 0)
                self.assertFalse(legacy.exists())
                callback, = timers.active_callbacks(include_scan=True)
                self.assertEqual(callback.callback, ["_retry-director-groups"])
                for _retry in range(2):
                    with redirect_stderr(io.StringIO()) as errors:
                        self.assertEqual(shutdown.main(callback.callback), 0, errors.getvalue())
                    invoked.assert_called_once()
            for _attempt in range(2):
                with wrong.accept()[0] as rejected:
                    rejected.settimeout(3)
                    self.assertEqual(rejected.recv(1), b"")
        self.assertTrue(send.once_accepted(batch.receipt))
        self.assertFalse(review_hold.has_producer_batch(key))

    def test_transient_socket_faults_keep_the_message_until_recovery(self) -> None:
        self.session("recipient", "Recipient")
        row = sessions.addressed("session:recipient", sessions.live_sessions())
        assert row is not None
        for reason in ("the snapshot names a different Claude messaging socket", "the owner has no messaging socket",
                       *(f"cannot check the messaging socket: [Errno {code}] error"
                         for code in (errno.EMFILE, errno.EINTR, errno.EACCES))):
            with (self.subTest(reason=reason), mock.patch.object(send, "relay", REAL_RELAY),
                  mock.patch.object(send, "claude_binary", return_value="/fixture/claude"),
                  mock.patch.object(accounts, "account_for_unscoped_launch", return_value=accounts.LegacyHomeLaunch()),
                  mock.patch.object(models_registry, "claude_model", return_value="fixture"),
                  mock.patch.object(unit_lookup, "current_claude_record", return_value=row),
                  mock.patch.object(unit_lookup, "connect_claude_socket", return_value=unit_lookup.SocketUnavailable(reason)),
                  mock.patch.object(review_hold, "start_kept_delivery") as start):
                result = send.send(local_options(["--to", "session:recipient", "--from", "fixture", "--text", reason]))
                self.assertEqual(result.outcome, "kept", result.detail)
                start.assert_called_once_with("session:recipient")
            send.release_kept(staff.StaffId("session:recipient"), {}, ready=True)
            self.assertEqual(self.relayed.pop().text, reason)

    def test_a_held_session_root_does_not_touch_the_relay(self) -> None:
        self.session("recipient", "Recipient")
        key = folder_publication.PublicationKey(self.root, (session_folder.HOLDS,))
        held = folder_publication.PublicationNameHeld(key)
        args = ["--here", "--to", "session:recipient", "--from", "Sender", "--text", "body",
                "--summary", "Preview", "--review-delivery", "--key"]
        for reply, code, line in ((OK, 0, "SENT:"), ('{"success":false,"message":"Rejected"}', 3, "FAILED:")):
            events = stream(INIT, call(STAND_IN), answer(reply))
            with (self.subTest(line=line), redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors,
                  mock.patch.object(send, "relay", REAL_RELAY),
                  mock.patch.object(send, "claude_binary", return_value="/fixture/claude"),
                  mock.patch.object(accounts, "account_for_unscoped_launch", return_value=accounts.LegacyHomeLaunch()),
                  mock.patch.object(models_registry, "claude_model", return_value="fixture"),
                  mock.patch.object(session_folder, "configured_root", return_value=self.root),
                  mock.patch.object(session_folder, "hold_folder_publication", side_effect=held) as publication,
                  mock.patch.object(send, "_bound_relay", side_effect=run_bound_fixture),
                  mock.patch.object(send, "run", return_value=(0, events, "")) as launch):
                self.assertEqual(send.main([*args, f"review:held-{code}"]), code, output.getvalue() + errors.getvalue())
                publication.assert_not_called()
                self.assertIn("TMPDIR", cast(dict[str, str], launch.call_args.args[3]))
                self.assertIn(line, output.getvalue())
                if code:
                    self.assertIn("Rejected", output.getvalue())
                self.assertNotIn(str(held), errors.getvalue() + output.getvalue())
                raw, = (self.root / "relay").glob("*.jsonl")
                self.assertEqual(raw.read_text(), events)

    def test_registered_send_refuses_a_wrong_peer_without_postmaster(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        self.session("recipient", "Recipient")
        row = sessions.addressed("session:recipient", sessions.live_sessions())
        assert row is not None
        reader = self.staff_rows["id-1"]
        with (mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "relay", REAL_RELAY),
              mock.patch.object(send, "claude_binary", return_value="/fixture/claude"),
              mock.patch.object(accounts, "account_for_unscoped_launch", return_value=accounts.LegacyHomeLaunch()),
              mock.patch.object(models_registry, "claude_model", return_value="fixture"),
              mock.patch.object(unit_lookup, "current_claude_record", return_value=row),
              mock.patch.object(unit_lookup, "connect_claude_socket",
                                return_value=unit_lookup.SocketUnavailable("the messaging socket peer is not the Claude owner")) as peer,
              mock.patch.object(send, "run") as launch,
              mock.patch.object(postmaster, "attempt", return_value=postmaster.Delivered(0.0, True)) as alternate):
            result = send.send(local_options(["--to", "session:recipient", "--from", "fixture", "--text", "body"]))
        self.assertEqual(result.outcome, "kept")
        self.assertIn("the messaging socket peer is not the Claude owner", result.detail)
        self.assertEqual(peer.call_count, 1)
        launch.assert_not_called()
        alternate.assert_not_called()
        self.assertFalse(send.read_queue(send.queue_path("session-recipient")))
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertIn("body", notice["text"])

    def test_recovered_socket_lost_during_connect_queues_for_the_checked_conversation(self) -> None:
        _ = self.enterContext(mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")))
        self.session("recipient", "Recipient")
        original = f"uds:{self.root / 'recipient.sock'}"
        replacement = f"uds:{self.root / 'replacement.sock'}"
        record_file = self.root / "sessions" / "recipient.json"
        record = sessions.read_session(record_file)
        assert not isinstance(record, sessions.UnreadableSessionRecord)
        attempts: list[str] = []

        def relay(message: send.Message, _timeout: float) -> send.Result:
            attempts.append(message.to)
            owner = message.claude_attempt
            assert isinstance(owner, send.ClaudeDeliveryAttempt)
            self.assertEqual(owner.recipient, send.ConversationRecipient(send.machine(), "recipient"))
            if message.to == original:
                record["messagingSocketPath"] = replacement[4:]
                _ = record_file.write_text(json.dumps(record))
            return send.ConfirmedSocketMiss("queued", "cannot connect to the messaging socket: ENOENT")

        with mock.patch.object(send, "relay", side_effect=relay):
            result = send.send(local_options(["--to", original, "--from", "fixture", "--text", "body"]))
        self.assertEqual(attempts, [original, replacement])
        self.assertEqual(result.outcome, "queued", result.detail)
        entry, = send.read_queue(send.queue_for("session:recipient"))
        self.assertEqual(entry["to"], "session:recipient")
        self.assertEqual(self.log()[-1]["to"], "session:recipient")
        self.assertEqual([path.name for path in (self.root / "queue").iterdir()], ["session-recipient.jsonl"])

    def test_raw_socket_rejects_a_conversation_change_during_connect(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        canonical, row = self.canonical_recipient()
        path = Path(row["messagingSocketPath"])
        path.unlink()
        connect = unit_lookup.connect_claude_socket

        def replace_before_connect(path: str, pid: int, started: str, *, timeout: float = 0.0
                                   ) -> socket.socket | unit_lookup.SocketUnavailable:
            _ = canonical.write_text(json.dumps({**row, "sessionId": "replacement"}))
            return connect(path, pid, started, timeout=timeout)

        with (socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
              mock.patch.object(send, "relay", REAL_RELAY),
              mock.patch.object(send, "claude_binary", return_value="/fixture/claude"),
              mock.patch.object(accounts, "account_for_unscoped_launch", return_value=accounts.LegacyHomeLaunch()),
              mock.patch.object(models_registry, "claude_model", return_value="fixture"),
              mock.patch.object(unit_lookup, "current_claude_record", REAL_CURRENT_CLAUDE_RECORD),
              mock.patch.object(unit_lookup, "connect_claude_socket", side_effect=replace_before_connect),
              mock.patch.object(send, "run") as launch):
            listener.bind(str(path))
            listener.listen()
            listener.settimeout(2)
            result = self.send("--to", f"uds:{path}", "--key", "race", "--text", "private body")
            self.assertEqual(result.outcome, "kept")
            self.assertIn("does not match the owner", result.detail)
            with listener.accept()[0] as peer:
                self.assertEqual(peer.recv(1), b"")
            launch.assert_not_called()
        self.assertEqual(self.claims("race"), {})
        self.assertFalse(send.read_queue(send.queue_path("session-recipient")))

    def test_proxy_rechecks_the_registry_before_sending_an_approved_request(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        canonical, row = self.canonical_recipient()
        path = Path(row["messagingSocketPath"])
        path.unlink()

        def launch(command: list[str], prompt: str, _timeout: float, _environment: dict[str, str],
                   _cwd: Path) -> tuple[int, str, str]:
            destination = cast(str, json.loads(next(line[6:] for line in prompt.splitlines()
                                                   if line.startswith("- to: "))))
            payload = guarded_payload(command, destination, "Private")
            _ = canonical.write_text(json.dumps({**row, "sessionId": "replacement"}))
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(3)
                client.connect(destination[4:])
                client.sendall(relay_wire(payload))
                client.shutdown(socket.SHUT_WR)
                self.assertEqual(client.recv(1), b"")
            return 0, stream(INIT, call(STAND_IN, target=destination), answer(OK)), ""

        with (socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
              mock.patch.object(send, "relay", REAL_RELAY),
              mock.patch.object(send, "claude_binary", return_value="/fixture/claude"),
              mock.patch.object(accounts, "account_for_unscoped_launch", return_value=accounts.LegacyHomeLaunch()),
              mock.patch.object(models_registry, "claude_model", return_value="fixture"),
              mock.patch.object(unit_lookup, "current_claude_record", REAL_CURRENT_CLAUDE_RECORD),
              mock.patch.object(send, "run", side_effect=launch)):
            listener.bind(str(path))
            listener.listen()
            listener.settimeout(3)
            result = self.send("--to", f"uds:{path}", "--key", "race", "--summary", "Private", "--text", "Private body.")
            self.assertEqual(result.outcome, "kept")
            self.assertIn("does not match the owner", result.detail)
            with listener.accept()[0] as peer:
                self.assertEqual(peer.recv(1), b"")
        self.assertEqual(self.claims("race"), {})
        self.assertFalse(send.read_queue(send.queue_path("session-recipient")))

    def test_proxy_rechecks_the_fixed_staff_kind_before_forwarding(self) -> None:
        _, row = self.canonical_recipient()
        path = Path(row["messagingSocketPath"])
        path.unlink()
        producer = staff.StaffRow(staff.StaffId("fixed-producer"), "producer", "planner", staff.StaffRoot(),
                                  current_session=staff.StaffId(row["sessionId"]))
        self.staff_rows[producer.id] = producer

        def launch(command: list[str], prompt: str, _timeout: float, _environment: dict[str, str],
                   _cwd: Path) -> tuple[int, str, str]:
            destination = cast(str, json.loads(next(line[6:] for line in prompt.splitlines()
                                                   if line.startswith("- to: "))))
            payload = guarded_payload(command, destination, "Private")
            self.staff_rows[producer.id] = replace(producer, unknown_fields={staff.LEGACY_PRODUCER_MARK: "claude:sonnet:high"})
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(3)
                client.connect(destination[4:])
                client.sendall(relay_wire(payload))
                client.shutdown(socket.SHUT_WR)
                self.assertEqual(client.recv(1), b"")
            return 0, stream(INIT, call(STAND_IN, target=destination), answer(OK)), ""

        with (socket.socket(socket.AF_UNIX) as listener,
              mock.patch.object(send, "relay", REAL_RELAY),
              mock.patch.object(send, "claude_binary", return_value="/fixture/claude"),
              mock.patch.object(accounts, "account_for_unscoped_launch", return_value=accounts.LegacyHomeLaunch()),
              mock.patch.object(models_registry, "claude_model", return_value="fixture"),
              mock.patch.object(unit_lookup, "current_claude_record", REAL_CURRENT_CLAUDE_RECORD),
              mock.patch.object(send, "run", side_effect=launch)):
            listener.bind(str(path))
            listener.listen()
            listener.settimeout(3)
            result = self.send("--to", producer.id, "--recipient-kind", "producer", "--urgent", "--key", "race",
                               "--summary", "Private", "--text", "Private body.")
            self.assertEqual(result, send.Result("failed", "staff ID fixed-producer has no current producer row"))
            with listener.accept()[0] as peer:
                self.assertEqual(peer.recv(1), b"")
        self.assertEqual(self.claims("race"), {})
        self.assertFalse((self.root / "queue").exists())

    def test_once_relay_refuses_a_staff_move_during_lock_acquisition(self) -> None:
        _, row = self.canonical_recipient()
        path = Path(row["messagingSocketPath"])
        path.unlink()
        showrunner = staff.StaffRow(staff.StaffId("fixed-showrunner"), "showrunner", "planner", staff.StaffRoot(),
                                  current_session=staff.StaffId(row["sessionId"]))
        self.staff_rows[showrunner.id] = showrunner
        replacement = replace(showrunner, current_session=staff.StaffId("replacement"))
        key = "race"
        locked = send.locked
        move_on_lock = False

        @contextmanager
        def move_on_relay_lock() -> Generator[None]:
            nonlocal move_on_lock
            if move_on_lock:
                move_on_lock = False
                self.staff_rows[showrunner.id] = replacement
            with locked():
                yield

        def launch(command: list[str], prompt: str, _timeout: float, _environment: dict[str, str],
                   _cwd: Path) -> tuple[int, str, str]:
            nonlocal move_on_lock
            destination = cast(str, json.loads(next(line[6:] for line in prompt.splitlines()
                                                   if line.startswith("- to: "))))
            payload = guarded_payload(command, destination, "Private")
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(3)
                client.connect(destination[4:])
                move_on_lock = True
                client.sendall(relay_wire(payload))
                client.shutdown(socket.SHUT_WR)
            return 0, stream(INIT, call(STAND_IN, target=destination), answer(OK)), ""

        options = local_options(["--to", showrunner.id, "--recipient-kind", "showrunner", "--from", "test",
                                 "--key", key, "--once-per-key", "--summary", "Private", "--text", "Private body."])
        with (socket.socket(socket.AF_UNIX) as listener,
              mock.patch.object(send, "relay", REAL_RELAY),
              mock.patch.object(send, "claude_binary", return_value="/fixture/claude"),
              mock.patch.object(accounts, "account_for_unscoped_launch", return_value=accounts.LegacyHomeLaunch()),
              mock.patch.object(models_registry, "claude_model", return_value="fixture"),
              mock.patch.object(unit_lookup, "current_claude_record", REAL_CURRENT_CLAUDE_RECORD),
              mock.patch.object(send, "locked", move_on_relay_lock),
              mock.patch.object(send, "run", side_effect=launch)):
            listener.bind(str(path))
            listener.listen()
            listener.settimeout(3)
            result = send.send(options)
            with listener.accept()[0] as old_peer:
                old_peer.settimeout(3)
                self.assertEqual(old_peer.recv(1), b"")
        self.assertEqual(self.staff_rows[showrunner.id], replacement)
        self.assertEqual(result, send.Result("failed", send.BEFORE_ACCEPTANCE
                                             + "the session changed for staff ID fixed-showrunner"))
        self.assertEqual(send.pending_deliveries(send.read_key_states().get(key, {"last": {}})), {})
        self.assertEqual(self.claims(key), {})

    def test_raw_socket_queue_keeps_the_recipient_selected_before_replacement(self) -> None:
        _ = self.enterContext(mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")))
        canonical, row = self.canonical_recipient()
        address = f"uds:{row['messagingSocketPath']}"

        def replace_before_queue(message: send.Message, _timeout: float) -> send.Result:
            self.assertEqual(message.to, address)
            _ = canonical.write_text(json.dumps({**row, "sessionId": "replacement"}))
            return send.Result("queued", "relay unavailable")

        with mock.patch.object(send, "relay", side_effect=replace_before_queue) as relay:
            result = self.send("--to", address, "--key", "race", "--text", "private body")
        self.assertEqual(result.outcome, "queued", result.detail)
        relay.assert_called_once()
        queue = send.queue_for("session:recipient")
        entry, = send.read_queue(queue)
        self.assertEqual(entry.get("claude_recipient"), {
            "kind": "conversation", "machine": send.machine(), "conversation": "recipient",
            "generation": {"pid": row["pid"], "started": row.get("procStart"), "socket": address[4:]},
        })
        self.assertEqual(send.pending(address), "")
        self.assertTrue(queue.exists())
        self.assertEqual(set(self.claims("race")), {"session:recipient"})

    def test_pending_checks_the_conversation_again_before_printing_the_queue(self) -> None:
        _ = self.enterContext(mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")))
        canonical, row = self.canonical_recipient()
        address = f"uds:{row['messagingSocketPath']}"
        self.outcome = send.Result("queued", "relay unavailable")
        self.assertEqual(self.send("--to", address, "--key", "race", "--text", "private body").outcome, "queued")

        def replace_before_consumption() -> list[sessions.SessionRecord]:
            _ = canonical.write_text(json.dumps({**row, "sessionId": "replacement"}))
            return [row]

        with (mock.patch.object(sessions, "live_sessions", side_effect=replace_before_consumption),
              mock.patch.object(unit_lookup, "current_claude_record", REAL_CURRENT_CLAUDE_RECORD)):
            self.assertEqual(send.pending(address), "")
        self.assertEqual(self.claims("race").keys(), {"session:recipient"})
        self.assertEqual(send.pending("session:replacement"), "")
        _ = canonical.write_text(json.dumps(row))
        self.assertIn("private body", send.pending("session:recipient"))
        self.assertEqual(send.pending("session:recipient"), "")

    def test_ssh_receiver_keeps_the_selected_conversation_when_staff_moves(self) -> None:
        self.session("original", "Old")
        self.session("replacement", "New")
        self.staff_rows = {"original": staff.StaffRow(
            staff.StaffId("original"), "unit", "Resources", staff.StaffRoot(),
            current_session=staff.StaffId("replacement"))}
        with mock.patch.dict(os.environ, {"SSH_CONNECTION": "fixture"}):
            options = send.parse(["--here", "--to", "session:original", "--from", "fixture",
                "--forwarded-sender-stamp", "unavailable", "--forwarded-conversation", "--forwarded-shown-sender",
                "Fixture", "--no-accounting", "--key", "forwarded", "--text", "private body"])
            self.assertEqual(send.send(options).outcome, "sent")
        self.assertEqual([message.to for message in self.relayed], [f"uds:{self.root / 'original.sock'}"])
        self.assertEqual(set(self.claims("forwarded")), {"session:original"})

    def test_ssh_preserves_native_and_staff_recipients_with_the_same_key(self) -> None:
        self.session("original", "Original")
        self.session("replacement", "Replacement")
        member = staff.StaffRow(staff.StaffId("original"), "unit", "Resources", staff.StaffRoot(),
                                current_session=staff.StaffId("replacement"))
        self.staff_rows = {"original": member}
        self.outcome = send.Result("queued", "relay unavailable")
        entry = replace(self.claude_row("original", "Original"), machine="mac",
                        session=roster.ClaudeSession("original"))
        forwarded: list[list[str]] = []
        peer_registry = sessions.read_registry()
        empty_registry = sessions.RegistryRead((), ())

        def ssh(command: list[str], text: str, _timeout: float) -> tuple[int, str, str]:
            args = shlex.split(command[-1])[2:]
            forwarded.append(args)
            with (mock.patch.dict(os.environ, {"SSH_CONNECTION": "fixture"}),
                  mock.patch.object(send, "machine", return_value="mac"),
                  mock.patch.object(send, "STATE", self.root / "peer-state"),
                  mock.patch.object(sessions, "read_registry", return_value=peer_registry),
                  redirect_stderr(io.StringIO())):
                result = send.send(send.parse([*args, "--text", text]))
            return send.EXIT[result.outcome], result.outcome.upper() + ": " + result.detail, ""

        with (mock.patch.object(send, "run", side_effect=ssh),
              mock.patch.object(sessions, "read_registry", return_value=empty_registry),
              mock.patch.object(roster, "roster", return_value=roster.Roster([], [])),
              mock.patch.object(roster, "peer_roster", return_value=roster.Roster([entry], []))):
            for flags, key in (([], "peer"), (["--machine", "mac"], "explicit")):
                options = ["--key", key, "--repeat-minutes", "30"]
                self.assertEqual(send.send(send.parse([*flags, *options, "--to", "session:original",
                                                       "--text", "Native " + key])).outcome, "queued")
                self.assertEqual(send.send(send.parse(["--machine", "mac", *options, "--to", "staff:original",
                                                       "--text", "Staff " + key])).outcome, "queued")
        self.assertEqual(["--forwarded-conversation" in args for args in forwarded], [True, False, True, False])
        self.assertEqual([args[args.index("--to") + 1] for args in forwarded],
                         ["session:original", "staff:original", "session:original", "staff:original"])
        with (mock.patch.object(send, "machine", return_value="mac"),
              mock.patch.object(send, "STATE", self.root / "peer-state")):
            self.assertEqual([row["text"] for row in send.read_queue(send.queue_path("session-original"))],
                             ["Native peer", "Native explicit"])
            self.assertEqual([row["text"] for row in send.read_queue(send.queue_path("staff:original"))],
                             ["Staff peer", "Staff explicit"])

        self.staff_rows = {"original": replace(member, kind="producer", name="Planner",
                                              unknown_fields={staff.LEGACY_PRODUCER_MARK: "claude:sonnet:high"})}
        self.outcome = send.Result("sent", "ok")
        forwarded.clear()
        self.relayed.clear()
        self.assertEqual(self.send("--to", "session:original", "--text", "Local native").outcome, "sent")
        with (mock.patch.object(send, "run", side_effect=ssh),
              mock.patch.object(sessions, "read_registry", return_value=empty_registry),
              mock.patch.object(roster, "roster", return_value=roster.Roster([], [])),
              mock.patch.object(roster, "peer_roster", return_value=roster.Roster([entry], []))):
            for flags in ([], ["--machine", "mac"]):
                with self.subTest(flags=flags):
                    result = send.send(send.parse([*flags, "--to", "session:original", "--text", "SSH native"]))
                    self.assertEqual(result.outcome, "sent", result.detail)
        self.assertEqual(len(forwarded), 2)
        for args in forwarded:
            self.assertIn("--forwarded-conversation", args)
            self.assertEqual(args[args.index("--to") + 1], "session:original")
        self.assertEqual([message.to for message in self.relayed], [f"uds:{self.root / 'original.sock'}"] * 3)

    def test_staff_and_native_queues_keep_separate_copies_after_staff_moves(self) -> None:
        _ = self.enterContext(mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")))
        self.session("original", "Original")
        member = staff.StaffRow(staff.StaffId("fixed"), "unit", "Resources", staff.StaffRoot(),
                                current_session=staff.StaffId("original"))
        self.staff_rows = {"fixed": member}
        self.outcome = send.Result("queued", "relay unavailable")
        for target, body in (("staff:fixed", "First staff message"), ("session:original", "First native message")):
            self.assertEqual(self.send("--to", target, "--key", "shared", "--text", body).outcome, "queued")
        native_path = send.queue_path("session-original")
        native, = send.read_queue(native_path)
        wrong_native = {**native, "to": "session:another", "stable_recipient": "staff:fixed", "text": "Conflicting record"}
        invalid_native = json.dumps({**native, "claude_recipient": "invalid", "text": "Unreadable record"}) + "\n"
        with native_path.open("a", encoding="utf-8") as queue:
            _ = queue.write(json.dumps(wrong_native) + "\n" + invalid_native)
        self.session("replacement", "Replacement")
        self.staff_rows = {"fixed": replace(member, current_session=staff.StaffId("replacement"))}
        for target, body in (("staff:fixed", "Latest staff message"),
                             (f"uds:{self.root / 'original.sock'}", "Latest native message")):
            self.assertEqual(self.send("--to", target, "--key", "shared", "--text", body).outcome, "queued")
        self.assertEqual(set(self.claims("shared")), {"staff:fixed", "session:original"})
        self.assertEqual([row["text"] for row in send.read_queue(send.queue_path("staff:fixed"))],
                         ["Latest staff message"])
        self.assertEqual([row["text"] for row in send.read_queue(native_path)],
                         ["Conflicting record", "Latest native message"])
        staff_output = send.pending("session:replacement")
        self.assertIn("Latest staff message", staff_output)
        self.assertNotIn("Latest native message", staff_output)
        native_output = send.pending("session:original")
        self.assertIn("Latest native message", native_output)
        self.assertNotIn("Latest staff message", native_output)
        self.assertEqual(send.pending("session:replacement"), "")
        self.assertEqual(send.pending("session:original"), "")
        self.assertEqual(native_path.read_text(), json.dumps(wrong_native) + "\n" + invalid_native)

    def test_socket_drain_preserves_conflicting_and_ambiguous_recipients(self) -> None:
        self.session("original", "Original")
        self.session("replacement", "Replacement")
        self.staff_rows = {"fixed": staff.StaffRow(
            staff.StaffId("fixed"), "unit", "Resources", staff.StaffRoot(),
            current_session=staff.StaffId("replacement"))}
        address = self.relay_record(42, "Resources")
        path = self.socket_queue(address, (send.now(), "Native reply"), conversation="original")
        native, = send.read_queue(path)
        native_with_key = {**native, "key": "shared"}
        conflicted = {**native_with_key, "text": "Conflicting reply", "stable_recipient": "staff:fixed",
                      "claude_recipient": {"kind": "conversation", "machine": send.machine(), "conversation": "original"}}
        ambiguous = {**native_with_key, "text": "Ambiguous reply", "stable_recipient": "staff:fixed"}
        proved_staff = {**native_with_key, "text": "Staff reply", "to": "staff:fixed", "stable_recipient": "staff:fixed",
                        "claude_recipient": {"kind": "staff", "machine": send.machine(), "conversation": "original",
                                             "staff_id": "fixed"}}
        _ = path.write_text("".join(json.dumps(row) + "\n" for row in (native_with_key, conflicted, ambiguous, proved_staff)))
        code, _lines = self.drain()
        self.assertEqual(code, 3)
        self.assertEqual([(message.to, message.text.splitlines()[-1]) for message in self.relayed], [
            (f"uds:{self.root / 'original.sock'}", "Native reply"),
            (f"uds:{self.root / 'replacement.sock'}", "Staff reply"),
        ])
        remaining = send.read_queue(path)
        self.assertEqual([row["text"] for row in remaining], ["Conflicting reply", "Ambiguous reply"])
        before = path.read_bytes()
        self.assertEqual(send.pending("session:replacement"), "")
        self.assertEqual(send.pending("session:original"), "")
        self.assertEqual(path.read_bytes(), before)

    def test_rejected_staff_queue_row_keeps_its_bytes_through_each_rewrite(self) -> None:
        self.staff_member("fixed", "Resources")
        path = send.queue_path("staff:fixed")
        path.parent.mkdir(parents=True)
        at = send.now()
        rejected = {
            "time": at.isoformat(), "from": "fixture", "to": "staff:fixed", "key": "shared",
            "summary": "Private", "text": "Rejected private body", "reason": "queued",
            "claude_recipient": {"kind": "staff", "machine": send.machine(), "conversation": "fixed"},
        }
        malformed = (" " + json.dumps(rejected, ensure_ascii=False) + " \r\n").encode("utf-8")
        unterminated = b'{"text":"unfinished row"'
        original = malformed + unterminated
        _ = path.write_bytes(original)
        mailbox = send.StaffClaudeRecipient(staff.StaffId("fixed"), send.ConversationRecipient(send.machine(), "fixed"))
        send.enqueue(send.Message("staff:fixed", "fixture", "Private", "Valid body", "shared"),
                     "queued", at, mailbox=mailbox)
        self.assertTrue(path.read_bytes().endswith(original))
        self.assertEqual([row["text"] for row in send.read_queue(path)], ["Valid body"])
        drained = send.pending("staff:fixed")
        self.assertIn("Valid body", drained)
        self.assertNotIn("Rejected private body", drained)
        self.assertEqual(path.read_bytes(), original)
        send.enqueue(send.Message("staff:fixed", "fixture", "Private", "Remove this body", "shared"),
                     "queued", at, mailbox=mailbox)
        self.assertEqual(send.remove_queued_key("staff:fixed", "shared", recipient=send.StableRecipient("staff:fixed")), 1)
        self.assertEqual(path.read_bytes(), original)

    def test_staff_send_queues_when_the_registry_is_unreadable(self) -> None:
        self.staff_member("offline", "Offline")
        directory = self.root / "sessions"
        for path, problem in (
            (directory, f"Claude session records: cannot list {directory}"),
            (directory / "unreadable.json",
             roster.UnreadableSessionRecordProblem("Claude session records: cannot read fixture")),
        ):
            with self.subTest(path=path):
                registry = sessions.RegistryRead((), (path,))
                observed = roster.Roster([], [problem])
                body = f"Keep the message for {path.name}."
                options = send.parse(["--to", "staff:offline", "--from", "fixture", "--text", body])
                with (mock.patch.object(sessions, "read_registry", return_value=registry),
                      mock.patch.object(roster, "roster", return_value=observed),
                      mock.patch.object(unit_lookup, "checked_conversation",
                                        return_value=unit_lookup.ProvedAbsentUnit())):
                    result = send.send(options)
                self.assertEqual(result.outcome, "queued", result.detail)
                self.assertEqual(self.relayed, [])
                self.session("offline", "Offline")
                self.assertEqual(send.pending("session:offline").count(body), 1)
                self.assertEqual(send.pending("session:offline"), "")

    def test_staff_send_queues_when_the_new_process_has_no_socket(self) -> None:
        entry = self.claude_row("recipient", "Recipient")
        fixture = self.root / "sessions" / "recipient.json"
        record = sessions.read_session(fixture)
        assert not isinstance(record, sessions.UnreadableSessionRecord)
        _ = fixture.write_text(json.dumps({**record, "messagingSocketPath": ""}))
        observed = roster.Roster([replace(entry, reach=roster.CannotReceiveMessages("no messaging socket"))], [])
        with mock.patch.object(roster, "roster", return_value=observed):
            result = send.send(send.parse(["--to", "Recipient", "--from", "fixture", "--text", "Keep until the socket opens."]))
        self.assertEqual(result.outcome, "queued", result.detail)
        self.assertEqual(self.relayed, [])
        _ = fixture.write_text(json.dumps(record))
        self.assertEqual(send.pending("session:recipient").count("Keep until the socket opens."), 1)
        self.assertEqual(send.pending("session:recipient"), "")

    def test_staff_send_queues_when_the_recipient_restarts_during_lookup(self) -> None:
        self.session("recipient", "Recipient")
        fixture = self.root / "sessions" / "recipient.json"
        replacement = sessions.read_session(fixture)
        assert not isinstance(replacement, sessions.UnreadableSessionRecord)
        fixture.unlink()
        old_process = self.enterContext(subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"], stdin=subprocess.PIPE))
        old_pid = old_process.pid
        old_start = sessions.process_start(old_pid)
        assert old_start is not None
        new_pid = replacement["pid"]
        old_file = fixture.with_name(f"{old_pid}.json")
        new_file = fixture.with_name(f"{new_pid}.json")
        place = HerdrPlace("fixture", "w1:p1")
        new_place = HerdrPlace(place.session, "w1:p2")
        process = herdr.HerdrProcess(old_pid, place, {"CLAUDE_CODE_SESSION_ID": "recipient"}, "claude", "")
        successor = replace(process, pid=new_pid, place=new_place)
        read_liveness = sessions.process_liveness
        proc = self.root / "restart-processes"
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"HERDR_PROC": str(proc)})))

        def read_native(pid: int, *_arguments: object) -> pane_reader.NativeAgentProcess:
            if pid == old_pid:
                old_file.unlink()
                raise pane_reader.NativeRegistryChanging(pane_reader.process_exit_reason(old_pid))
            self.assertEqual(pid, new_pid)
            return pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread("recipient"), replacement.get("procStart", ""), {})

        for change in ("pane closed", "process exited", "new process", "pane closed before scan", "shell", "new pane"):
            with self.subTest(change=change):
                body = f"Restart message for {change}."
                options = local_options(["--to", "Recipient", "--from", "fixture", "--urgent", "--text", body])
                _ = old_file.write_text(json.dumps({**replacement, "pid": old_pid, "procStart": old_start}))

                def scan_processes(*, inherited_marks_only: bool) -> list[herdr.HerdrProcess]:
                    self.assertTrue(inherited_marks_only)
                    if change in ("pane closed before scan", "new pane"):
                        old_file.unlink()
                        if change == "new pane":
                            _ = new_file.write_text(json.dumps(replacement))
                            return [successor]
                        return []
                    return [process]

                def process_liveness(pid: int, recorded_start: str) -> (
                    sessions.LiveSessionProcess | sessions.SessionNotLive | sessions.SessionLivenessUnknown
                ):
                    if pid == old_pid and not old_file.exists():
                        return sessions.SessionNotLive()
                    return read_liveness(pid, recorded_start)

                def list_panes(_kind: str) -> list[dict[str, object]]:
                    if change == "pane closed before scan" or not old_file.exists() and change == "pane closed":
                        return []
                    return [{"pane_id": new_place.pane if change == "new pane" else place.pane,
                             "session_id": "recipient"}]

                def process_info(*arguments: str) -> dict[str, object]:
                    pane = new_place.pane if change == "new pane" else place.pane
                    self.assertEqual(arguments, ("pane", "process-info", "--pane", pane))
                    if change == "pane closed":
                        old_file.unlink()
                        raise herdr_types.HerdrFailure("herdr pane process-info: pane_not_found: pane not found",
                                                       "pane_not_found")
                    if change == "shell":
                        old_file.unlink()
                        foreground_test_support.write_argv(proc, new_pid, ["bash"])
                        return {"process_info": {"shell_pid": new_pid, "foreground_process_group_id": new_pid,
                                                 "foreground_processes": [{"pid": new_pid, "argv": ["bash"]}]}}
                    pid = old_pid
                    if change == "new process":
                        old_file.unlink()
                    if change in ("new process", "new pane"):
                        pid = new_pid
                    foreground_test_support.write_argv(proc, pid, ["claude"])
                    return {"process_info": {"foreground_processes": [{"pid": pid, "argv": ["claude"]}]}}

                with (mock.patch.object(unit_lookup, "checked_conversation", REAL_CHECKED_CONVERSATION),
                      mock.patch.object(pane_reader, "herdr_binary", return_value="fixture"),
                      mock.patch.object(herdr, "live_sessions", return_value=[{"name": place.session}]),
                      mock.patch.object(herdr, "herdr_processes", side_effect=scan_processes),
                      mock.patch.object(sessions, "process_liveness", side_effect=process_liveness),
                      mock.patch.object(pane_reader.HerdrReader, "listed", side_effect=list_panes),
                      mock.patch.object(pane_reader.HerdrReader, "result", side_effect=process_info),
                      mock.patch.object(pane_reader, "native_process", side_effect=read_native)):
                    result = send.send(options)

                self.assertEqual(result.outcome, "queued", result.detail)
                self.assertEqual(self.relayed, [])
                entry, = send.read_queue(send.queue_for("staff:recipient"))
                self.assertEqual(entry["text"], body)
                with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "recipient"}):
                    if change != "new pane":
                        with self.assertRaisesRegex(ValueError, "runs inside a live Claude session"):
                            _ = send.pending(None)
                        _ = new_file.write_text(json.dumps(replacement))
                    self.assertEqual(send.pending(None).count(body), 1)
                    self.assertEqual(send.pending(None), "")
                new_file.unlink(missing_ok=True)

    def test_unknown_owner_with_socket_error_text_never_starts_a_relay(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        canonical, row = self.canonical_recipient()
        address = f"uds:{row['messagingSocketPath']}"
        with (mock.patch.object(unit_lookup, "checked_conversation",
                                return_value=unit_lookup.UnknownUnit("cannot read pane evidence: ENOENT")) as check,
              mock.patch.object(send, "relay") as relay):
            result = self.send("--to", address, "--key", "race", "--text", "private body")
        self.assertIn("cannot read pane evidence: ENOENT", result.detail)
        self.assertEqual(result.outcome, "kept")
        check.assert_called_once()
        relay.assert_not_called()
        self.assertNotIn("race", send.read_key_states())
        self.assertFalse(send.read_queue(send.queue_path("session-recipient")))
        self.assertTrue(canonical.exists())

    def test_postmaster_delivery_prints_sent_logs_elapsed_time_and_never_relays(self) -> None:
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        self.session("sender", "Sender")
        self.postmaster_heartbeat(clock)
        texts: list[str] = []
        self.postmaster_mod(clock, texts)
        original_poll = clock.after_sleep
        def poll() -> None:
            clock.elapsed = 0.125
            original_poll()
        clock.after_sleep = poll
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(send.main(["--here", "--to", "session:recipient", "--from", "Sender", "--summary", "Question", "--text", "body"]), 0)
        self.assertEqual(output.getvalue(), "SENT: postmaster; verbatim; session:recipient\n")
        self.assertEqual(self.relayed, [])
        self.assertEqual(len(texts), 1)
        self.assertRegex(texts[0], r"^Sender: Question\nSender native id: unavailable"
                         + SENT_HEADER + r"\nTag: [a-f0-9]{8}\n\nbody$")
        entry = self.log()[0]
        self.assertEqual((entry["via"], entry["postmaster"], entry["seconds"], entry["text"]), ("postmaster", "delivered", 0.125, "body"))

    def test_twenty_kilobytes_use_the_postmaster_outbox_whole_without_a_model_relay(self) -> None:
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        self.session("sender", "Sender")
        self.postmaster_heartbeat(clock)
        texts: list[str] = []
        self.postmaster_mod(clock, texts)
        body = "Large result: " + "x" * (20_000 - len("Large result: "))
        started = time.perf_counter()
        with mock.patch.object(send, "relay", side_effect=AssertionError("No model relay")) as relay:
            result = send.send(local_options(["--to", "session:recipient", "--from", "Sender",
                "--summary", "Build result", "--text", body]))
        elapsed = time.perf_counter() - started
        self.assertEqual(result, send.Result("sent", "postmaster; verbatim; session:recipient"))
        self.assertEqual(len(texts), 1)
        self.assertEqual(texts[0].split("\n\n", 1)[1].encode(), body.encode())
        self.assertEqual(len(body.encode()), 20_000)
        relay.assert_not_called()
        self.assertLess(elapsed, send.delivery_timeout() / 4)
        self.assertEqual((self.log()[0]["via"], self.log()[0]["postmaster"]), ("postmaster", "delivered"))

    def test_postmaster_shows_sender_job_and_keeps_reply_and_log_identity(self) -> None:
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        self.session("sender", "fixed-sender-address")
        self.postmaster_heartbeat(clock)
        texts: list[str] = []
        self.postmaster_mod(clock, texts)
        sender = roster.RosterEntry(
            machine="fixture", kind="claude", role="worker", name="fixed-sender-address", status="working",
            reach=roster.Messageable("session:sender"), cwd="/fixture",
            showrunner=roster.UnderShowrunner("sdlc", "runner", "session:runner"),
            director=roster.UnderDirector("roles", "director", "session:director"),
            assignment=roster.WorkerAssignment("test", "/fixture/run", "test", "test"),
            session=roster.ClaudeSession("sender"),
        )
        with mock.patch.object(roster, "sender_identity", return_value=roster.ClaudeSession("sender")), \
                mock.patch.object(roster, "roster", return_value=self.recipient_roster([sender], [])):
            result = send.send(local_options(["--to", "session:recipient", "--from", "fixed-sender-address",
                                               "--summary", "Question", "--text", "body"]))
        self.assertEqual(result.outcome, "sent")
        self.assertEqual(len(texts), 1)
        self.assertIn("sdlc · roles · worker test", texts[0])
        self.assertRegex(texts[0], r"^fixed-sender-address: Question\nSender native id: session:sender\n"
                         + r"Shown sender: sdlc · roles · worker test" + SENT_HEADER + r"\nTag: [a-f0-9]{8}\n")
        self.assertIn("body", texts[0])
        logged = self.log()[0]
        self.assertEqual(logged["from"], "fixed-sender-address")
        self.assertEqual(logged["to"], "session:recipient")
        self.assertEqual(self.relayed, [])

    def test_postmaster_hash_mismatch_is_reported_as_not_verbatim(self) -> None:
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        self.postmaster_heartbeat(clock)
        self.postmaster_mod(clock, [], matching=False)
        result = send.send(local_options(["--to", "session:recipient", "--from", "Sender", "--text", "body"]))
        self.assertEqual(result, send.Result("sent", "postmaster; NOT VERBATIM; session:recipient"))
        self.assertEqual(self.relayed, [])

    def test_name_config_rename_changes_new_senders_but_keeps_queued_and_forwarded_display(self) -> None:
        options = local_options(["--to", "session:absent", "--from", "sender-address", "--text", "before rename"])
        with mock.patch.object(roster, "sender_identity", return_value=roster.ClaudeSession("sender")), \
                mock.patch.object(roster, "roster", return_value=self.recipient_roster([self.sender_entry()], [])):
            self.assertEqual(send.send(options).outcome, "queued")
            with mock.patch.object(names, "runtime_names", return_value=fixture_names(worker="builder")):
                newer = local_options(["--to", "session:absent", "--from", "sender-address", "--text", "after rename"])
                self.assertEqual(send.send(newer).outcome, "queued")
        queued = send.read_queue(send.queue_for("session:absent"))
        self.assertEqual([row.get("shown_sender") for row in queued],
                         ["sdlc · roles · worker test", "sdlc · roles · builder test"])
        self.assertEqual([row["from"] for row in queued], ["sender-address", "sender-address"])
        self.session("absent", "Returned recipient")
        with mock.patch.object(names, "runtime_names", side_effect=AssertionError("replay must keep the captured display")):
            replay = send.pending("session:absent")
        self.assertIn("Shown sender: sdlc · roles · worker test", replay)
        self.assertIn("Shown sender: sdlc · roles · builder test", replay)
        received = send.parse(["--here", "--to", "codex:remote-thread", "--from", "sender-address",
                               "--forwarded-shown-sender", "sdlc · roles · worker test", "--summary", "Preview", "--text", "body"])
        with mock.patch.object(names, "runtime_names", side_effect=AssertionError("receiver must not apply its names")), \
                mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.Queued()) as queue, \
                mock.patch.object(roster, "roster", return_value=self.recipient_roster([self.daemon_row("remote-thread")], [])):
            self.assertEqual(send.send(received).outcome, "sent")
        queue.assert_called_once_with(self.daemon_owner(), "remote-thread", mock.ANY, timeout=send.delivery_timeout(), message_id=mock.ANY)
        self.assertEqual(without_sent_header(cast(str, queue.call_args.args[2])),
                         "body\nSender native id: unavailable\nShown sender: sdlc · roles · worker test")

    def test_queued_sender_display_survives_roster_changes_and_legacy_records_use_raw_sender(self) -> None:
        queued_at = datetime(2026, 10, 20, tzinfo=timezone.utc)
        with mock.patch.object(roster, "sender_identity", return_value=roster.ClaudeSession("sender")), \
                mock.patch.object(roster, "roster", return_value=self.recipient_roster([self.sender_entry()], [])) as read_roster:
            for keyed in (False, True):
                options = local_options([
                    "--to", "session:absent", "--from", "sender-address", "--text", "Preview\nbody",
                    *(["--key", "message-key"] if keyed else []),
                ])
                with mock.patch.object(send, "now", return_value=queued_at + timedelta(seconds=int(keyed))):
                    self.assertEqual(send.send(options).outcome, "queued")
            self.assertEqual(read_roster.call_count, 2)
        path = send.queue_for("session:absent")
        queued = send.read_queue(path)
        self.assertEqual([entry["from"] for entry in queued], ["sender-address", "sender-address"])
        self.assertEqual([entry.get("shown_sender") for entry in queued], ["sdlc · roles · worker test"] * 2)
        legacy = dict(queued[0])
        del legacy["shown_sender"]
        legacy["text"] = "legacy body"
        with path.open("a", encoding="utf-8") as target:
            _ = target.write(json.dumps(legacy) + "\n")
        self.session("absent", "Returned recipient")
        with mock.patch.object(roster, "roster", side_effect=AssertionError("replay must not resolve the sender")):
            replay = send.pending("session:absent")
        self.assertEqual(replay.count("Shown sender: sdlc · roles · worker test"), 2)
        self.assertRegex(replay, r"(?:\A|\n\n)Queued message \d+ of 3, from sender-address at "
                         + r"[^\n]+:\nSender native id: session:sender" + SENT_HEADER + r"\nlegacy body(?:\n\n|\Z)")
        self.assertEqual([entry["from"] for entry in self.log()], ["sender-address"] * 5)
        self.assertEqual([entry["kept_event"] for entry in self.log()[2:]], ["delivered"] * 3)

    def test_daemon_payload_shows_sender_without_changing_address_thread_or_log(self) -> None:
        for sender_rows, shown, zone, sent_header in (
            ([self.sender_entry()], "\nShown sender: sdlc · roles · worker test", "America/New_York", "\nSent: 01:12 EST"),
            ([], "", "Asia/Kolkata", "\nSent: 11:42 IST"),
            ([], "", "Invalid/Zone", ""),
        ):
            body = f"Message for {zone}"
            original = f"Message from sender-address: Preview\n\n{body}"
            with (
                self.subTest(zone=zone, shown=bool(shown)),
                mock.patch.dict(os.environ, {"USER_ZONE": zone}),
                mock.patch.object(send, "now", return_value=datetime(2026, 11, 19, 6, 12, tzinfo=timezone.utc)),
                mock.patch.object(roster, "sender_identity", return_value=roster.ClaudeSession("sender")),
                mock.patch.object(roster, "roster", return_value=self.recipient_roster([*sender_rows, self.daemon_row("thread-address")], [])),
                mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.Queued()) as queue,
                redirect_stderr(io.StringIO()) as errors,
            ):
                self.assertEqual(send.send(local_options([
                    "--to", "codex:thread-address", "--from", "sender-address", "--text", original,
                ])).outcome, "sent")
                expected = f"Message from sender-address: Preview\nSender native id: session:sender{shown}{sent_header}\n\n{body}"
                queue.assert_called_once_with(self.daemon_owner(), "thread-address", expected, timeout=send.delivery_timeout(), message_id=mock.ANY)
                if not sent_header:
                    self.assertEqual(len(errors.getvalue().splitlines()), 1)
                    self.assertIn("USER_ZONE", errors.getvalue())
                logged = self.log()[-1]
                self.assertEqual((logged["from"], logged["to"], logged["text"]),
                                 ("sender-address", "codex:thread-address", original))

    def test_relay_fallback_preserves_shown_sender_when_session_address_becomes_socket(self) -> None:
        self.session("recipient", "Recipient")
        with mock.patch.object(roster, "sender_identity", return_value=roster.ClaudeSession("sender")), \
                mock.patch.object(roster, "roster", return_value=self.recipient_roster([self.sender_entry()], [])) as read_roster:
            self.assertEqual(send.send(local_options([
                "--to", "session:recipient", "--from", "sender-address", "--summary", "Preview",
                "--text", "Message from sender-address: Preview\n\nbody",
            ])).outcome, "sent")
        read_roster.assert_called_once()
        relayed = self.relayed[0]
        self.assertEqual(relayed.to, f"uds:{self.root / 'recipient.sock'}")
        self.assertEqual(relayed.sender, "sender-address")
        self.assertEqual("Message from sender-address: Preview\n"
                         + "Sender native id: session:sender\nShown sender: sdlc · roles · worker test\n\nbody",
                         without_sent_header(send.agent_text(relayed, via_relay=True)))
        self.assertEqual(self.log()[0]["from"], "sender-address")

    def test_remote_forwarding_keeps_sending_machine_display_despite_receiver_name_collision(self) -> None:
        original = "Message from sender-address: Preview\n\nbody"
        for sender_rows, display in (
            ([self.sender_entry()], "sdlc · roles · worker test"),
            ([], "sender-address"),
            ([self.sender_entry(), self.sender_entry("ambiguous")], "sender-address"),
        ):
            with self.subTest(display=display, matches=len(sender_rows)):
                self.fresh_repeat_history()
                with (
                    mock.patch.object(roster, "sender_identity", return_value=roster.ClaudeSession("sender")),
                    mock.patch.object(roster, "roster", return_value=self.recipient_roster(sender_rows, [])) as source_read,
                    mock.patch.object(send, "run", return_value=(0, "SENT: forwarded\n", "")) as ssh,
                ):
                    self.assertEqual(send.send(send.parse([
                        "--machine", "mac", "--to", "codex:remote-thread", "--from", "sender-address",
                        "--key", "reply-key", "--text", original,
                    ])).outcome, "sent")
                source_read.assert_called_once()
                command = cast(list[str], ssh.call_args.args[0])
                forwarded = shlex.split(command[-1])
                arguments = forwarded[forwarded.index("--here"):]
                self.assertEqual(arguments[arguments.index("--from") + 1], "sender-address")
                self.assertEqual(arguments[arguments.index("--forwarded-shown-sender") + 1], display)
                self.assertEqual(ssh.call_args.args[1], original)
                with mock.patch.dict(os.environ, {"SSH_CONNECTION": "fixture SSH connection"}):
                    received = send.parse([*arguments, "--text", original])
                with (
                    mock.patch.object(roster, "roster", return_value=self.recipient_roster([self.sender_entry("wrong-host"), self.daemon_row("remote-thread")], [])),
                    mock.patch.object(send, "sender_shown_name", side_effect=AssertionError("receiver must not resolve sender")),
                    mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.Queued()) as queue,
                ):
                    self.assertEqual(send.send(received).outcome, "sent")
                expected = ("Message from sender-address: Preview\nSender native id: session:sender\n\nbody" if display == "sender-address" else
                            "Message from sender-address: Preview\nSender native id: session:sender\nShown sender: sdlc · roles · worker test\n\nbody")
                queue.assert_called_once_with(self.daemon_owner(), "remote-thread", mock.ANY, timeout=send.delivery_timeout(), message_id=mock.ANY)
                self.assertEqual(without_sent_header(cast(str, queue.call_args.args[2])), expected)
                logged = self.log()[-1]
                self.assertEqual((logged["from"], logged["to"], logged["key"], logged["text"]),
                                 ("sender-address", "codex:remote-thread", "reply-key", original))

    def test_forwarded_postmaster_display_does_not_read_receiver_roster_for_sender(self) -> None:
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        self.postmaster_heartbeat(clock)
        texts: list[str] = []
        self.postmaster_mod(clock, texts)
        with mock.patch.object(roster, "roster", side_effect=AssertionError("explicit socket needs no receiver roster")):
            result = send.send(send.parse([
                "--here", "--to", f"uds:{self.root / 'recipient.sock'}", "--from", "sender-address",
                "--forwarded-shown-sender", "sdlc · roles · worker test", "--summary", "Preview", "--text", "body",
            ]))
        self.assertEqual(result.outcome, "sent")
        self.assertRegex(texts[0], r"^sender-address: Preview\nSender native id: unavailable\n"
                         + r"Shown sender: sdlc · roles · worker test" + SENT_HEADER + r"\nTag: [a-f0-9]{8}\n\nbody$")

    def test_forwarded_sender_display_requires_local_delivery_and_nonempty_text(self) -> None:
        for arguments in (["--forwarded-shown-sender", "display"],
                          ["--here", "--forwarded-shown-sender", ""]):
            with self.subTest(arguments=arguments), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                _ = send.parse(["--to", "codex:thread", "--from", "sender-address", "--text", "body", *arguments])

    def test_each_postmaster_miss_relays_once_with_unchanged_message_and_reason(self) -> None:
        self.select_postmaster_fixture()
        self.session("recipient", "Recipient")
        reasons: list[postmaster.PostmasterMiss] = ["absent", "stale", "self", "unclaimed", "outbox-error", "failed", "expired", "relay-only-sender"]
        for reason in reasons:
            with self.subTest(reason=reason):
                self.fresh_repeat_history()
                self.relayed.clear()
                with mock.patch.object(postmaster, "attempt", return_value=postmaster.RelayRequired(reason, 0.0)) as attempt:
                    result = send.send(local_options(["--to", "session:recipient", "--from", "Sender", "--summary", "Question", "--text", "body"]))
                self.assertEqual(result, self.outcome)
                self.assertEqual(self.relayed, [send.Message(f"uds:{self.root / 'recipient.sock'}", "Sender", "Question", "body", None)])
                attempt.assert_called_once()
                self.assertEqual((self.log()[-1]["via"], self.log()[-1]["postmaster"]), ("relay", reason))

    def test_old_postmaster_heartbeat_allows_publication_and_an_expired_receipt_relays_once(self) -> None:
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        self.postmaster_heartbeat(clock, version="0.1.0")
        texts: list[str] = []
        self.postmaster_mod(clock, texts, outcome="expired", include_recipient=False)
        options = local_options(["--to", "session:recipient", "--from", "Sender",
                                 "--key", "old-mod", "--repeat-minutes", "30", "--text", "body"])
        with mock.patch.object(send, "publish_postmaster_entry", wraps=send.publish_postmaster_entry) as publish:
            self.assertEqual(send.send(options).outcome, "sent")
            self.assertEqual(send.send(options).outcome, "skipped")
        publish.assert_called_once()
        self.assertEqual(len(texts), 1)
        self.assertEqual(list((self.root / "postmaster" / "outbox").glob("*.json")), [])
        self.assertEqual(len(self.relayed), 1)
        self.assertEqual((self.log()[-2]["via"], self.log()[-2]["postmaster"]), ("relay", "expired"))

    def test_late_postmaster_receipt_delivers_once_without_a_relay(self) -> None:
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        self.postmaster_heartbeat(clock)
        texts: list[str] = []
        self.postmaster_mod(clock, texts, receipt_delay=5.535)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(send.main(["--here", "--to", "session:recipient", "--from", "Sender", "--text", "body"]), 0)
        self.assertEqual(output.getvalue(), "SENT: postmaster; verbatim; session:recipient\n")
        self.assertEqual(len(texts), 1)
        self.assertEqual(self.relayed, [])
        self.assertEqual(send.pending("session:recipient"), "")
        self.assertEqual(self.log()[-1]["via"], "postmaster")

    def test_successful_relay_never_searches_transcripts(self) -> None:
        self.session("recipient", "Recipient")
        self.outcome = send.Result("sent", "accepted")
        with mock.patch.object(sessions, "transcript_locations") as lookup:
            result = self.send("--to", "session:recipient", "--from", "writer", "--text", "Report.")
        self.assertEqual(result.outcome, "sent")
        lookup.assert_not_called()

    def test_one_user_entry_confirms_only_one_identical_submission(self) -> None:
        self.session("recipient", "Recipient")
        self.outcome = send.UncertainRelayDelivery("failed", "timeout")
        options = local_options(["--to", "session:recipient", "--from", "writer", "--text", "Report."])
        with mock.patch.object(review_hold, "request_kept_delivery"):
            for _ in range(2):
                self.fresh_repeat_history()
                self.assertEqual(send.send(options).outcome, "kept")
        first, second = self.relayed
        self.assertNotEqual(first.delivery_id, second.delivery_id)
        transcript = self.root / "recipient.jsonl"
        at = datetime.now(timezone.utc)
        _ = transcript.write_text(relay_transcript(send.agent_text(first, via_relay=True), at + timedelta(seconds=1)))
        rows = send.read_queue(send.queue_for("session:recipient"))
        with mock.patch.object(sessions, "transcript_locations", return_value=[transcript]):
            received: list[bool | None] = []
            for row in rows:
                assert "initial_receipt" in row
                received.append(send.relay_transcript_received(row["initial_receipt"]))
            self.assertEqual(received, [True, False])

    def test_two_old_receipts_cannot_share_one_transcript_entry(self) -> None:
        self.session("recipient", "Recipient")
        address = staff.StaffId("session:recipient")
        message = send.Message(address, "session:writer", "", "Report.", None)
        at = send.now()
        transcript = self.root / "recipient.jsonl"
        _ = transcript.write_text(relay_transcript(send.agent_text(message, via_relay=True), at + timedelta(seconds=2)))
        for start in (at, at + timedelta(seconds=1)):
            receipt = send.relay_body_receipt(message, "recipient", start.isoformat())
            send.enqueue(message, "timeout", start, recipient=send.StableRecipient(address),
                         kept_after_busy=True, attempted=True, initial_receipt=receipt)
        with (mock.patch.object(sessions, "transcript_locations", return_value=[transcript]),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "send_delay_notice"),
              mock.patch.object(send, "send_kept", return_value=send.Result("sent", "accepted")) as retry):
            self.assertEqual(send.deliver_kept(address), 0)
            self.assertEqual(send.deliver_kept(address), 0)
        self.assertEqual(retry.call_count, 2)

    def test_gone_sender_cannot_block_the_recipient_retry(self) -> None:
        self.session("recipient", "Recipient")
        identity = staff.StaffId("session:recipient")
        reader = self.staff_rows["id-1"]
        self.outcome = send.UncertainRelayDelivery("failed", "timeout")
        options = local_options(["--to", identity, "--from", "session:gone", "--text", "Report."])
        original = send.send

        def refuse_notice(request: send.Options) -> send.Result:
            if request.to == "session:gone":
                return send.Result("refused", "The sender is gone.")
            return original(request)

        with (mock.patch.object(review_hold, "request_kept_delivery"),
              mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(send, "relay_transcript_received", return_value=False),
              mock.patch.object(send, "send", side_effect=refuse_notice)):
            self.assertEqual(send.send(options).outcome, "kept")
            self.outcome = send.Result("sent", "accepted")
            self.assertEqual(send.deliver_kept(identity), 0)
            self.assertEqual(send.deliver_kept(identity), 0)
        self.assertEqual([item.text for item in self.relayed], ["Report."] * 2)
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertIn("Report.", notice["text"])
        self.assertIn("session:gone", notice["text"])

    def test_postmaster_cleanup_preserves_a_late_receipt_until_release(self) -> None:
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        self.postmaster_heartbeat(clock)
        self.postmaster_mod(clock, [], receipt_delay=postmaster.wait_seconds() + postmaster.claim_grace_seconds() + 1)
        root = self.root / "postmaster"
        with (mock.patch.object(review_hold, "request_kept_delivery"),
              mock.patch.object(staff, "require_duty_holder", return_value=self.staff_rows["id-1"])):
            self.assertEqual(self.send("--to", "session:recipient", "--from", "Sender", "--text", "Report.").outcome, "failed")
        clock.elapsed += 2
        clock.after_sleep()
        watch, = (root / "outbox").glob("*.watch")
        identity = staff.StaffId(send.POSTMASTER_CHECK + watch.stem)
        result = root / "results" / (watch.stem + ".json")
        claim = root / "claimed" / result.name
        for path in (watch, result, claim):
            os.utime(path, (clock.time(), clock.time()))
        clock.elapsed += 601
        postmaster.collect_expired_files(root)
        self.assertTrue(watch.exists() and result.exists() and claim.exists())
        self.assertTrue(send.check_postmaster_result(identity))
        self.assertEqual(self.log()[-1]["outcome"], "sent")
        self.assertFalse(watch.exists())
        postmaster.collect_expired_files(root)
        self.assertFalse(result.exists() or claim.exists())

    def test_missing_postmaster_watch_is_not_a_completed_check(self) -> None:
        identity = staff.StaffId(send.POSTMASTER_CHECK + "f" * 32)
        self.assertFalse(send.check_postmaster_result(identity))

    def test_body_receipt_skips_archives_and_stops_at_send_time(self) -> None:
        at = datetime.now(timezone.utc)
        message = send.Message("recipient", "writer", "", "Report.", None, delivery_id="unique")
        receipt = send.relay_body_receipt(message, "recipient", at.isoformat())
        transcript = self.root / "recipient.jsonl"
        body = send.agent_text(message, via_relay=True)
        _ = transcript.write_text(relay_transcript(body, at + timedelta(seconds=2)) + relay_transcript("older", at))
        archive = transcript.with_suffix(".jsonl.zst")
        _ = archive.write_bytes(b"archive")
        with (mock.patch.object(sessions, "transcript_locations", return_value=[archive, transcript]),
              mock.patch.object(transcripts, "open_transcript", side_effect=AssertionError("archive decode"))):
            self.assertFalse(send.relay_transcript_received(receipt))
            tag = uuid4().hex
            group = send.Message("recipient", "send.py", "", f"Reports.\n\nBatch receipt: {tag}", None,
                                 delivery_id=tag, kept_batch_text=True)
            receipt = send.relay_body_receipt(group, "recipient", at.isoformat())
            body = send.agent_text(group, via_relay=True)
            _ = transcript.write_text(relay_transcript(body, at + timedelta(seconds=2)))
            self.assertTrue(send.relay_transcript_received(receipt))

    def test_busy_notice_lock_keeps_the_notice_for_its_sender_without_delaying_delivery(self) -> None:
        self.session("recipient", "Recipient")
        self.session("writer", "Writer")
        identity, writer = staff.StaffId("session:recipient"), staff.StaffId("session:writer")
        options = local_options(["--to", identity, "--from", writer, "--text", "Report."])
        attempt = send.send

        def busy(request: send.Options, **values: staff.StaffSnapshot) -> send.Result:
            if request.sender == "send.py":
                return send.Result("retry", "the lock .lock is busy")
            return attempt(request, **values)

        for case, patch in (("exception", mock.patch.object(send, "send_delay_notice",
                                                            side_effect=review_hold.DirectorReleaseLockBusy())),
                            ("result", mock.patch.object(send, "send", side_effect=busy))):
            with (self.subTest(case=case), mock.patch.object(review_hold, "request_kept_delivery") as wake,
                  mock.patch.object(send, "relay_transcript_received", return_value=False),
                  mock.patch.object(staff, "require_duty_holder", return_value=self.staff_rows["id-1"])):
                self.relayed.clear()
                self.outcome = send.UncertainRelayDelivery("failed", "timeout")
                self.assertEqual(attempt(options).outcome, "kept")
                self.outcome = send.Result("sent", "accepted")
                with patch:
                    self.assertEqual(send.deliver_kept(identity), 0)
                self.assertEqual(len(self.relayed), 2)
                wake.assert_called_with(writer)
                self.assertEqual(send.deliver_kept(writer), 0)
                self.assertIn("The retry succeeded for", self.relayed[-1].text)
                self.assertFalse(send.queue_path("staff:id-1").exists())
                self.assertEqual(send.read_queue(send.queue_path("session-writer")), [])

    def test_move_timeout_accepts_a_late_transcript_without_another_copy(self) -> None:
        self.session("recipient", "Recipient")
        transcript = self.root / "resume.jsonl"
        transcript.touch()
        options = local_options(["--to", "session:recipient", "--from", "shutdown",
                                 "--summary", "account move resume", "--text", "Resume."])
        self.outcome = send.UncertainRelayDelivery("failed", "Failed to send to uds:fixture: timeout")
        identity = staff.StaffId("session:recipient")
        with (mock.patch.object(sessions, "transcript_locations", return_value=[transcript]),
              mock.patch.object(review_hold, "request_kept_delivery") as wake,
              mock.patch.object(send, "send_delay_notice") as notice):
            result = send.send(options._replace(acceptance=send.MovePromptAcceptance()))
            self.assertEqual(result.outcome, "kept")
            wake.assert_called_once_with(identity)
            self.assertEqual(self.log()[-1]["outcome"], "unconfirmed")
            self.assertFalse(str(self.log()[-1]["detail"]).startswith("Failed"))
            self.assertEqual(send.deliver_kept(identity), 3)
            first, = self.relayed
            body = send.agent_text(first, via_relay=True)
            _ = transcript.write_text(relay_transcript(body, send.now() + timedelta(seconds=2)))
            self.assertEqual(send.deliver_kept(identity), 0)
            self.assertEqual(send.deliver_kept(identity), 0)
            notice.assert_not_called()
        self.assertEqual(len(self.relayed), 1)
        self.assertEqual([row["outcome"] for row in self.log()], ["unconfirmed", "measured", "sent"])
        self.assertIn("transcript", str(self.log()[-1]["detail"]))
        self.assertEqual(self.log()[-1]["kept_event"], "delivered")
        self.assertEqual(send.pending(identity), "")

    def test_forwarded_retry_at_the_relay_deadline_counts_toward_three_copies(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "delivery_copy_limit=3")
        self.session("recipient", "Recipient")
        self.session("writer", "Writer")
        identity = staff.StaffId("session:recipient")
        self.outcome = send.UncertainRelayDelivery("failed", "socket timeout")

        def forward(message: send.Message, timeout: float) -> send.Result:
            result = self.relay(message, timeout)
            if message.to.endswith("writer.sock"):
                return send.Result("sent", "accepted")
            timer.return_value = worker_lifecycle.effective_deadline()
            return result

        with (mock.patch.object(review_hold, "request_kept_delivery"),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "relay_transcript_received", return_value=False),
              mock.patch.object(staff, "require_duty_holder", return_value=self.staff_rows["id-1"]),
              redirect_stderr(io.StringIO())):
            self.assertEqual(self.send("--to", identity, "--from", "session:writer", "--text", "Report.").outcome, "kept")
            entry, = send.read_queue(send.queue_for(identity))
            with (mock.patch.object(time, "monotonic", return_value=time.monotonic()) as timer,
                  mock.patch.object(send, "relay", side_effect=forward)):
                send.release_kept(identity, {}, ready=True)
                self.assertEqual(sum(item.text == "Report." for item in self.relayed), 2)
                self.assertEqual(send.delivery_copies([send.kept_attempt_key(entry)], identity), 2)
                for _ in range(4):
                    send.release_kept(identity, {}, ready=True)
                    send.release_kept(staff.StaffId("session:writer"), {}, ready=True)
        self.assertEqual(sum(item.text == "Report." for item in self.relayed), 3)
        self.assertEqual(sum(item.to.endswith("writer.sock") for item in self.relayed), 1)

    def test_retry_uses_its_deadline_and_the_next_release_tells_the_sender(self) -> None:
        self.session("recipient", "Recipient")
        self.session("writer", "Writer")
        identity = staff.StaffId("session:recipient")
        self.outcome = send.UncertainRelayDelivery("failed", "socket timeout")
        original = send.send_kept

        def retry(entry: send.QueuedMessage, receipt: str) -> send.Result:
            result = original(entry, receipt)
            timer.return_value = worker_lifecycle.effective_deadline() - 0.01
            return result

        notice = send.send_delay_notice

        def notify(*args: str, **kwargs: bool) -> None:
            if operation_deadline.remaining() < 1:
                raise TimeoutError("No time for the sender notice.")
            notice(*args, **kwargs)

        with (mock.patch.object(review_hold, "request_kept_delivery"),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "relay_transcript_received", return_value=False),
              mock.patch.object(staff, "require_duty_holder", return_value=self.staff_rows["id-1"]),
              redirect_stderr(io.StringIO())):
            self.assertEqual(self.send("--to", identity, "--from", "session:writer", "--text", "Report.").outcome, "kept")
            with (mock.patch.object(time, "monotonic", return_value=time.monotonic()) as timer,
                  mock.patch.object(send, "send_kept", side_effect=retry),
                  mock.patch.object(send, "send_delay_notice", side_effect=notify)):
                send.release_kept(identity, {})
            self.assertEqual(len(self.relayed), 2)
            queued, = send.read_queue(send.queue_for("session:writer"))
            self.assertTrue((queued["key"] or "").startswith("group-delay:"))
            self.outcome = send.Result("sent", "accepted")
            for _ in range(2):
                send.release_kept(identity, {}, ready=True)
                send.release_kept(staff.StaffId("session:writer"), {}, ready=True)
        self.assertEqual(sum(message.text == "Report." for message in self.relayed), 3)
        self.assertEqual(sum(message.to.endswith("writer.sock") for message in self.relayed), 1)

    def test_scan_timeout_leaves_time_for_the_retry_and_notice(self) -> None:
        self.session("recipient", "Recipient")
        self.session("writer", "Writer")
        transcript = self.root / "recipient.jsonl"
        _ = transcript.write_bytes(b"{}\n" * 50000)
        self.outcome = send.UncertainRelayDelivery("failed", "socket timeout")
        from scripts.production import worker_admission

        def read(_line: bytes) -> None:
            nonlocal elapsed
            elapsed += 0.1

        with (mock.patch.object(review_hold, "request_kept_delivery"),
              mock.patch.object(sessions, "transcript_locations", return_value=[transcript])):
            self.assertEqual(self.send("--to", "session:recipient", "--from", "session:writer", "--text", "Report.").outcome, "kept")
            self.outcome = send.Result("sent", "accepted")
            elapsed = time.monotonic()
            with (mock.patch.object(time, "monotonic", new=lambda: elapsed),
                  mock.patch.object(worker_admission, "transcript_record", side_effect=read) as scan):
                send.release_kept(staff.StaffId("session:recipient"), {})
                self.assertGreater(scan.call_count, 0)
        self.assertEqual(sum(message.text == "Report." for message in self.relayed), 2)
        self.assertEqual(sum(message.to.endswith("writer.sock") for message in self.relayed), 1)

    def test_receipt_marker_survives_interruption_before_worker_start(self) -> None:
        identity = staff.StaffId("session:recipient")
        self.session("recipient", "Recipient")
        self.outcome = send.UncertainRelayDelivery("failed", "socket timeout")
        with (mock.patch.object(review_hold, "request_kept_delivery"),
              mock.patch.object(send, "relay_transcript_received", return_value=False),
              mock.patch.object(send, "send_delay_notice")):
            self.assertEqual(self.send("--to", identity, "--text", "Report.").outcome, "kept")
            self.assertTrue(review_hold.kept_marker(identity).exists())
            self.outcome = send.Result("sent", "accepted")
            send.release_kept(identity, {})
        self.assertEqual(len(self.relayed), 2)
        self.assertFalse(review_hold.kept_marker(identity).exists())

    def test_legacy_worker_cannot_claim_a_receipt_for_director_handoff(self) -> None:
        identity = staff.StaffId("session:recipient")
        self.session("recipient", "Recipient")
        self.outcome = send.UncertainRelayDelivery("failed", "socket timeout")
        with mock.patch.object(review_hold, "request_kept_delivery"):
            self.assertEqual(self.send("--to", identity, "--text", "Report.").outcome, "kept")
        path, = (self.root / "queue").glob("*.jsonl")
        raw = send.as_dict(send.loads(path.read_text()))
        # The old worker requires all six strings before it can claim a row.
        self.assertFalse(all(isinstance(raw.get(k), str) for k in ("time", "from", "to", "summary", "text", "reason")))
        with (mock.patch.object(send, "relay_transcript_received", return_value=False),
              mock.patch.object(send, "delivery_copies", return_value=send.delivery_copy_limit()),
              mock.patch.object(send, "hand_off_kept", return_value=send.DirectorHandoff.ACCEPTED) as handoff,
              redirect_stderr(io.StringIO())):
            _ = send.deliver_kept(identity)
            _ = send.deliver_kept(identity)
            handoff.assert_called_once()
        self.assertEqual(self.log()[-1]["outcome"], "kept")

    def test_ordinary_notice_refusal_ends_the_timer_during_a_hold(self) -> None:
        member = self.staff_rows["recipient"]
        self.session("writer", "Writer")
        owner = send.staff_queue_key(member.id)
        at = send.now()
        send.enqueue(send.Message(owner, "session:writer", "", "Report.", None), "busy", at - timedelta(days=1),
                     recipient=send.StableRecipient(owner), kept_after_busy=True)
        notices = send.restore_kept_notices()
        with (mock.patch.object(send, "current_director_hold", return_value=mock.Mock(spec=review_hold.DirectorPauseHold)),
              mock.patch.object(send, "send", return_value=send.Result("refused", "gone")) as notice,
              mock.patch.object(send, "now", return_value=at) as clock):
            current = at
            for _ in range(10):
                _ = send.deliver_kept(member.id)
                _ = send.next_kept_notice(notices)
                current += timedelta(seconds=review_hold.batch_retry_seconds())
                clock.return_value = current
        notice.assert_called_once()
        self.assertEqual(notices, {})
        self.assertEqual(len(send.read_queue(send.queue_path(owner))), 1)

    def test_unresolved_postmaster_checks_end_with_the_reader(self) -> None:
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        root = self.root / "postmaster"
        for fault in ("missing result", "wrong recipient", "missing watch"):
            with (self.subTest(fault=fault), mock.patch.object(review_hold, "request_kept_delivery"),
                  mock.patch.object(staff, "require_duty_holder", return_value=self.staff_rows["id-1"])):
                self.fresh_repeat_history()
                shutil.rmtree(root, ignore_errors=True)
                self.postmaster_heartbeat(clock)
                self.postmaster_mod(clock, [], receipt_delay=postmaster.wait_seconds() + postmaster.claim_grace_seconds() + 1)
                self.assertEqual(self.send("--to", "session:recipient", "--from", "Sender", "--text", fault).outcome, "failed")
                watch, = (root / "outbox").glob("*.watch")
                identity = staff.StaffId(send.POSTMASTER_CHECK + watch.stem)
                retries: dict[staff.StaffId, float] = {}
                send.release_kept(identity, retries)
                self.assertIn(identity, retries)
                if fault == "missing watch":
                    watch.unlink()
                clock.elapsed += 1000
                if fault == "wrong recipient":
                    clock.after_sleep()
                    result = root / "results" / (watch.stem + ".json")
                    saved = send.as_dict(send.loads(result.read_text()))
                    saved["recipient_pid"] = os.getpid() + 1
                    _ = result.write_text(json.dumps(saved))
                with mock.patch.object(send, "now", return_value=send.now() + timedelta(seconds=1000)):
                    send.release_kept(identity, retries)
                self.assertNotIn(identity, retries)
                self.assertFalse(review_hold.kept_marker(identity).with_suffix(".retry").exists())
                self.assertFalse(watch.exists())
                self.assertEqual(self.log()[-1]["outcome"], "kept")
                self.assertIn(fault, send.pending("staff:id-1"))
                for path in root.glob("*/*.json"):
                    os.utime(path, (clock.time() - 601, clock.time() - 601))
                postmaster.collect_expired_files(root)
                for folder in ("claimed", "results"):
                    self.assertFalse((root / folder / (watch.stem + ".json")).exists())

    def test_missing_receipt_retries_once_and_tells_the_sender(self) -> None:
        self.session("recipient", "Recipient")
        options = local_options(["--to", "session:recipient", "--from", "session:writer",
                                 "--key", "report", "--text", "Read the report."])
        self.outcome = send.UncertainRelayDelivery("failed", "socket timeout")
        identity = staff.StaffId("session:recipient")
        later = send.now() + timedelta(hours=1)
        self.session("writer", "Writer")
        with (mock.patch.object(review_hold, "request_kept_delivery"),
              mock.patch.object(send, "relay_transcript_received", return_value=False),
              mock.patch.object(send, "send_delay_notice", wraps=send.send_delay_notice) as notice):
            self.assertEqual(send.send(options).outcome, "kept")
            self.outcome = send.Result("sent", "recipient accepted the retry")
            with mock.patch.object(send, "now", return_value=later):
                self.assertEqual(send.deliver_kept(identity), 0)
                self.assertEqual(send.deliver_kept(identity), 0)
            notice.assert_called_once()
            self.assertEqual(notice.call_args.args[0], "session:writer")
        self.assertEqual([message.text for message in self.relayed if message.to.endswith("recipient.sock")], ["Read the report."] * 2)
        self.assertIn("retry succeeded", self.relayed[-1].text)
        self.assertEqual(self.log()[-1]["outcome"], "sent")
        self.assertEqual(self.log()[-1]["key"], "report")

    def test_move_retries_stop_after_three_submitted_copies(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "delivery_copy_limit=3")
        self.session("recipient", "Recipient")
        self.session("writer", "Writer")
        options = local_options(["--to", "session:recipient", "--from", "session:writer", "--text", "Resume."])
        self.outcome = send.UncertainRelayDelivery("failed", "socket timeout")
        identity = staff.StaffId("session:recipient")
        later = send.now() + timedelta(hours=1)
        with (mock.patch.object(review_hold, "request_kept_delivery"),
              mock.patch.object(send, "relay_transcript_received", return_value=False),
              mock.patch.object(staff, "require_duty_holder", return_value=self.staff_rows["id-1"]),
              redirect_stderr(io.StringIO())):
            self.assertEqual(send.send(options._replace(acceptance=send.MovePromptAcceptance())).outcome, "kept")
            with mock.patch.object(send, "now", return_value=later):
                for _ in range(5):
                    _ = send.deliver_kept(identity)
        self.assertEqual(sum(item.text == "Resume." for item in self.relayed), 3)
        notices = [item for item in self.relayed if item.to != self.relayed[0].to]
        self.assertEqual(len(notices), 1)
        self.assertTrue(notices[0].to.endswith("writer.sock"))
        self.assertIn("Resume.", send.pending("staff:id-1"))

    def test_socket_timeout_keeps_the_approved_message_until_release(self) -> None:
        self.session("recipient", "Recipient")
        error = "Failed to send to uds:/tmp/delivery.sock: Timed out sending to /tmp/delivery.sock"
        events = stream(INIT, call(STAND_IN), answer(json.dumps({"success": False, "message": error})))
        response = send.RelayTransportResponse(0, events, "", RELAY_FIXTURE_TARGET,
                                               send.RelayRequestForwarded("t1", "hello"))
        for staff_delivery in (False, True):
            result = send.read_relay(response, "hello", staff_delivery=staff_delivery)
            assert isinstance(result, send.UncertainRelayDelivery)
            self.outcome = result
            address = "session:recipient"
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(send.main(["--here", "--to", address, "--from", "Sender", "--text", "hello"]), 0)
            self.assertEqual(output.getvalue(), f"KEPT: {error}; delivery unconfirmed\n")
            entry, = send.read_queue(send.queue_for(address))
            self.assertEqual(entry["text"], "hello")
            self.assertIn("hello", send.pending(address))
            self.assertEqual(send.pending(address), "")

    def test_unconfirmed_repeat_keeps_the_message_for_the_recipient(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        self.session("recipient", "Recipient")
        self.outcome = send.UncertainRelayDelivery("failed", "The proxy forwarded the message.")
        _ = write_config_fixture(self.root / "config/review_links.conf", "delivery_tries=4\n")
        for review in ((), ("--review-delivery",)):
            key = "review:one" if review else "notice:one"
            args = ["--here", "--to", "session:recipient", "--from", "Sender", "--text", "body",
                    "--key", key, "--recipient-key", "stable-recipient", "--repeat-minutes", "60", *review]
            # Reproduce a claim from before the queue handoff.
            with mock.patch.object(send, "_can_keep_transport", return_value=False), redirect_stdout(io.StringIO()):
                self.assertEqual(send.main(args), 5 if review else 3)
            with mock.patch.object(send, "_owner_released", return_value=True), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(send.main(args), 0)
            self.assertTrue(output.getvalue().startswith("KEPT: "), output.getvalue())
            self.assertNotIn("do not resend", output.getvalue())
            self.assertIn("body", send.pending("session:recipient"))
            self.assertEqual(send.pending("session:recipient"), "")
        self.assertEqual(len(self.relayed), 2)

    def test_program_repeat_without_a_recipient_queue_reaches_the_reader(self) -> None:
        self.session("recipient", "Recipient")
        self.outcome = send.UncertainRelayDelivery("failed", "The proxy forwarded the message.")
        reader = self.staff_rows["id-1"]
        args = ["--here", "--to", "session:recipient", "--from", "gate", "--text", "Gate report.",
                "--key", "notice:gate", "--recipient-key", "stable-recipient", "--repeat-minutes", "60"]
        with (mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"}),
              mock.patch.object(send, "_can_keep_transport", return_value=False),
              mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(review_hold, "start_kept_delivery")):
            self.assertEqual(send.send(send.parse(args)).outcome, "failed")
            with mock.patch.object(send, "_owner_released", return_value=True):
                result = send.send(send.parse(args))
            self.assertEqual(result.outcome, "kept", result.detail)
        self.assertEqual(len(self.relayed), 1)
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertIn("Gate report.", notice["text"])

    def test_exhausted_direct_relay_keeps_the_message_for_the_recipient(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        self.session("recipient", "Recipient")
        self.outcome = send.UncertainRelayDelivery("failed", "The proxy forwarded the message.")
        _ = write_config_fixture(self.root / "config/review_links.conf", "delivery_tries=2\n")
        _ = write_config_fixture(self.root / "config/detached_runs.conf", "result_push_retries=2\n")
        address = "session:recipient"
        for key, options, limit in (("review:limit", ["--review-delivery"], 2), ("notice", [], 3)):
            args = ["--here", "--to", address, "--from", "Sender", "--text", key,
                    "--key", key, "--recipient-key", "stable-recipient", "--repeat-minutes", "60", *options]
            with mock.patch.object(send, "_owner_released", return_value=True), mock.patch.object(limit_stops, "record") as stop:
                # Reproduce a claim from before the queue handoff.
                with mock.patch.object(send, "_can_keep_transport", return_value=False):
                    for attempt in range(limit - 1):
                        with redirect_stdout(io.StringIO()):
                            self.assertEqual(send.main(args), 5 if options else 3 if attempt == 0 else 0)
                stop.assert_not_called()
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(send.main(args), 0)
                self.assertTrue(output.getvalue().startswith("KEPT: "), output.getvalue())
                self.assertNotIn("Delivery failed", output.getvalue())
                entry, = send.read_queue(send.queue_for(address))
                self.assertEqual((entry["key"], entry["text"]), (key, key))
                self.assertEqual(stop.call_count, 1 if options else 0)
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(send.main(args), 0)
                if options:
                    stop.assert_called_once_with(limit_stops.ConfigLimit("review_links", "delivery_tries"), limit,
                                                 f"delivery {key} to {address}: no receipt")
                else:
                    stop.assert_not_called()
            self.assertIn(key, send.pending(address))
            self.assertEqual(send.pending(address), "")
        self.assertEqual(len(self.relayed), 2)

    def test_review_key_keeps_an_abandoned_postmaster_send_on_repeat(self) -> None:
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        self.postmaster_heartbeat(clock)
        texts: list[str] = []
        self.postmaster_mod(clock, texts, receipt_delay=0, outcome="abandoned")
        args = ["--here", "--to", "session:recipient", "--from", "Sender", "--text", "body",
                "--key", "review:postmaster", "--recipient-key", "stable-recipient", "--review-delivery"]
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(send.main(args), 5)
        self.assertIn("PENDING: postmaster delivery is unconfirmed", output.getvalue())
        with redirect_stdout(io.StringIO()) as repeat:
            self.assertEqual(send.main(args), 0)
        self.assertTrue(repeat.getvalue().startswith("KEPT: "), repeat.getvalue())
        self.assertIn("body", send.pending("session:recipient"))
        self.assertEqual(len(texts), 1)
        self.assertEqual(self.relayed, [])

    def test_review_key_skips_an_accepted_repeat_and_retries_a_definite_failure(self) -> None:
        self.session("recipient", "Recipient")
        args = ["--here", "--to", "session:recipient", "--from", "Sender", "--text", "body",
                "--key", "review:two", "--recipient-key", "stable-recipient", "--repeat-minutes", "60",
                "--review-delivery"]
        for result, code, header in ((send.Result("failed", "Rejected"), 3, "FAILED:"),
                                     (send.Result("sent", "Accepted"), 0, "SENT:"),
                                     (send.Result("sent", "Ignored"), 0, "SKIPPED:")):
            self.outcome = result
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(send.main(args), code)
            self.assertTrue(output.getvalue().startswith(header), output.getvalue())
        self.assertEqual(len(self.relayed), 2)

    def test_unconfirmed_postmaster_delivery_keeps_the_claim_and_one_reader_notice(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        reader = self.staff_rows["id-1"]
        _ = self.enterContext(mock.patch.object(staff, "require_duty_holder", return_value=reader))
        _ = self.enterContext(mock.patch.object(review_hold, "request_kept_delivery"))
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        self.outcome = send.Result("queued", "relay unavailable")
        for abandoned in (False, True):
            with self.subTest(abandoned=abandoned):
                self.fresh_repeat_history()
                shutil.rmtree(self.root / "postmaster", ignore_errors=True)
                self.postmaster_heartbeat(clock)
                texts: list[str] = []
                self.postmaster_mod(clock, texts,
                    receipt_delay=0 if abandoned else postmaster.wait_seconds() + postmaster.claim_grace_seconds() + 1,
                    outcome="abandoned" if abandoned else "delivered")
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(send.main(["--here", "--to", "session:recipient", "--from", "Sender", "--text", "body"]), 3)
                self.assertEqual(output.getvalue(), "FAILED: postmaster delivery is unconfirmed; "
                    + "the message may already have arrived; do not resend it by hand\n")
                self.assertEqual(len(texts), 1)
                self.assertEqual(self.relayed, [])
                self.assertEqual(send.pending("session:recipient"), "")
                notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
                self.assertIn("unconfirmed", notice["text"])
                self.assertEqual(notice["text"].splitlines()[-1], "body")
                claims = list((self.root / "postmaster" / "claimed").glob("*.json"))
                self.assertEqual(len(claims), 1)
                identity = staff.StaffId(send.POSTMASTER_CHECK + claims[0].stem)
                if not abandoned:
                    self.assertFalse(send.check_postmaster_result(identity))
                    clock.elapsed += postmaster.claim_grace_seconds()
                    clock.after_sleep()
                receipt = self.root / "postmaster" / "results" / claims[0].name
                self.assertEqual(send.as_dict(send.loads(receipt.read_text()))["outcome"], "abandoned" if abandoned else "delivered")
                attempt, saved = self.log()[-2:]
                send.release_kept(identity, {})
                send.release_kept(identity, {})
                if abandoned:
                    self.assertEqual(self.log()[-1], saved)
                else:
                    self.assertEqual(self.log()[-2], saved)
                    self.assertEqual(self.log()[-1]["outcome"], "sent")
                    self.assertIn("confirmed", str(self.log()[-1]["detail"]))
                self.assertEqual((attempt["via"], attempt["postmaster"]), ("postmaster", "claimed-no-result"))
                self.assertEqual((saved["kept_event"], saved["outcome"]), ("reader", "kept"))

    def test_unconfirmed_postmaster_key_blocks_a_second_transport_without_a_repeat_window(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        for recipient in ("session:recipient", "Recipient", f"uds:{self.root / 'recipient.sock'}"):
            with self.subTest(recipient=recipient):
                self.fresh_repeat_history()
                shutil.rmtree(self.root / "postmaster", ignore_errors=True)
                self.postmaster_heartbeat(clock)
                texts: list[str] = []
                self.postmaster_mod(clock, texts, receipt_delay=postmaster.wait_seconds() + postmaster.claim_grace_seconds() + 1)
                options = local_options(["--to", recipient, "--from", "Sender", "--key", recipient, "--text", "body"])
                if recipient.startswith("uds:"):
                    self.staff_rows.clear()
                    options = options._replace(selection=send.RosterLookup("session:recipient"))
                self.assertEqual(send.send(options).outcome, "failed")
                before = (self.root / "keys.json").read_text()
                clock.elapsed += postmaster.wait_seconds() + postmaster.claim_grace_seconds()
                alias = "staff:recipient" if recipient == "Recipient" else f"uds:{self.root / 'recipient.sock'}"
                retry = options._replace(selection=send.RosterLookup(alias))
                self.assertEqual(send.send(retry).outcome, "pending")
                self.assertEqual((self.root / "keys.json").read_text(), before)
                self.assertEqual(len(texts), 1)
                self.assertEqual(self.relayed, [])

    def test_concurrent_postmaster_key_publishes_only_one_entry(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        clock = self.postmaster_clock()
        entry = self.claude_row("recipient", "Recipient")
        self.session("worker", "Postmaster")
        self.staff_rows.clear()
        for transport in ("postmaster", "relay", "relay-alias", "relay-owner-died", "relay-absent",
                          "relay-completed", "relay-claim", "relay-queue", "relay-logical", "relay-address",
                          "relay-retry-failed"):
            with self.subTest(transport=transport):
                self.fresh_repeat_history()
                self.relayed.clear()
                self.outcome = send.Result("queued", "relay unavailable") if transport == "relay-queue" else send.Result("sent", "delivered")
                shutil.rmtree(self.root / "postmaster", ignore_errors=True)
                self.postmaster_heartbeat(clock)
                if transport == "relay-absent":
                    (self.root / "postmaster/heartbeat.json").unlink()
                texts: list[str] = []
                self.postmaster_mod(clock, texts, outcome="delivered" if transport == "postmaster" else "failed")
                mod = clock.after_sleep
                outcomes: list[str] = []
                options = local_options(["--to", "session:recipient",
                    "--from", "Sender", "--key", f"overlap-{transport}", "--text", "body"])
                if transport == "relay-address":
                    options = options._replace(selection=send.RosterLookup(f"uds:{self.root / 'recipient.sock'}"))
                if transport in ("relay-completed", "relay-queue", "relay-logical", "relay-address", "relay-retry-failed"):
                    options = options._replace(repeat_minutes=30)
                reserve = send.reserve_postmaster_claim

                def reserve_after_claim(message: send.Message, at: datetime, limit: float, entry_id: str = "") -> send.ClaimGranted | send.RepeatAccepted | send.RepeatPending:
                    if transport == "relay-claim" and entry_id:
                        states = cast(send.KeyStates, json.loads((self.root / "keys.json").read_text()))
                        self.assertEqual(set(send.pending_deliveries(states[f"overlap-{transport}"])), {"session:recipient"})
                    return reserve(message, at, limit, entry_id)

                def overlap() -> None:
                    if not outcomes:
                        retry = options._replace(selection=send.RosterLookup(f"uds:{self.root / 'recipient.sock'}"))
                        outcomes.append(send.send(retry).outcome)
                        self.assertEqual(len(list((self.root / "postmaster/outbox").glob("*.json"))), 1)
                    mod()

                def fallback(message: send.Message, timeout: float) -> send.Result:
                    if transport == "relay-owner-died":
                        _ = self.relay(message, timeout)
                        raise KeyboardInterrupt
                    address = f"uds:{self.root / 'recipient.sock'}" if transport == "relay-alias" else "session:recipient"
                    retry = options._replace(selection=send.RosterLookup(address))
                    outcomes.append(send.send(retry).outcome)
                    self.assertEqual(len(list((self.root / "postmaster/outbox").glob("*.json"))), 0)
                    return self.relay(message, timeout)

                clock.after_sleep = overlap if transport == "postmaster" else mod
                with (mock.patch.object(roster, "roster", return_value=roster.Roster([entry], [])),
                      mock.patch.object(send, "reserve_postmaster_claim", reserve_after_claim),
                      mock.patch.object(send, "relay", self.relay if transport == "postmaster" else fallback)):
                    if transport == "relay-owner-died":
                        with self.assertRaises(KeyboardInterrupt):
                            _ = send.send(options)
                        retry = options._replace(selection=send.RosterLookup("session:recipient"))
                        with (mock.patch.object(send, "OWN_PROCESS_START", dict[int, process_start.Started]()),
                              mock.patch.object(process_start, "process_start", return_value=process_start.Started("replacement-owner"))):
                            outcomes.append(send.send(retry).outcome)
                    else:
                        self.assertEqual(send.send(options).outcome, "queued" if transport == "relay-queue" else "sent")
                        if transport == "relay-retry-failed":
                            accepted = self.claims("overlap-relay-retry-failed")["session:recipient"]
                            self.outcome = send.Result("failed", "transport refused the retry")
                            retry = options._replace(selection=send.RosterLookup("session:recipient"), repeat_minutes=0)
                            with (mock.patch.object(send, "relay", self.relay),
                                  mock.patch.object(send, "now", return_value=datetime.fromisoformat(accepted) + timedelta(seconds=1))):
                                outcomes.append(send.send(retry).outcome)
                            self.assertEqual(self.claims("overlap-relay-retry-failed")["session:recipient"], accepted)
                            outcomes.append(send.send(retry._replace(repeat_minutes=30)).outcome)
                        if transport in ("relay-completed", "relay-queue", "relay-logical", "relay-address"):
                            retry = options._replace(selection=send.RosterLookup("session:recipient"))
                            if transport == "relay-logical":
                                retry = retry._replace(recipient_identity=send.LogicalRecipientIdentity("another-logical-recipient"))
                            outcomes.append(send.send(retry).outcome)
                        if transport == "relay-address":
                            self.assertEqual(set(self.claims("overlap-relay-address")), {"session:recipient"})
                        if transport == "relay-queue":
                            queued, = send.read_queue(send.queue_for("session:recipient"))
                            self.assertEqual((queued.get("stable_recipient"), queued["key"]),
                                             ("session:recipient", "overlap-relay-queue"))
                if transport == "relay-owner-died":
                    self.assertIn("body", send.pending("session:recipient"))
                    self.assertEqual(send.pending("session:recipient"), "")
                self.assertEqual(outcomes, ["kept"] if transport == "relay-owner-died"
                                 else ["pending", "kept", "skipped"] if transport == "relay-retry-failed"
                                 else ["pending", "skipped"] if transport in ("relay-completed", "relay-queue", "relay-logical", "relay-address") else ["pending"])
                self.assertEqual(len(texts), 0 if transport == "relay-absent" else 2 if transport == "relay-retry-failed" else 1)
                if transport == "postmaster":
                    self.assertEqual(self.relayed, [])
                else:
                    self.assertEqual(len(self.relayed), 2 if transport == "relay-retry-failed" else 1)

    def test_unpublished_postmaster_reservation_waits_for_a_live_owner_and_recovers_a_dead_owner(self) -> None:
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        options = local_options(["--to", "session:recipient", "--from", "Sender", "--key", "unpublished", "--text", "body"])
        identity = send.Message("session:recipient", "Sender", "body", "body", "unpublished")
        for owner_ended in (False, True):
            with self.subTest(owner_ended=owner_ended):
                key = f"unpublished-{owner_ended}"
                options = options._replace(key=key)
                identity = replace(identity, key=key)
                self.fresh_repeat_history()
                self.postmaster_heartbeat(clock)
                texts: list[str] = []
                self.postmaster_mod(clock, texts)
                with (mock.patch.object(send, "OWN_PROCESS_START", dict[int, process_start.Started]()),
                      mock.patch.object(process_start, "process_start", return_value=process_start.Started("original-owner"))):
                    reservation = send.reserve_postmaster_claim(identity, send.now(), options.timeout, postmaster.new_entry_id())
                    self.assertIsInstance(reservation, send.ClaimGranted)
                observed = process_start.Started("replacement-owner" if owner_ended else "original-owner")
                with (mock.patch.object(send, "OWN_PROCESS_START", dict[int, process_start.Started]()),
                      mock.patch.object(process_start, "process_start", return_value=observed)):
                    result = send.send(options)
                self.assertEqual(result.outcome, "sent" if owner_ended else "pending")
                self.assertEqual(len(texts), 1 if owner_ended else 0)
                self.assertEqual(self.relayed, [])

    def test_config_failure_before_postmaster_publication_releases_the_key_for_recovery(self) -> None:
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        self.postmaster_heartbeat(clock)
        texts: list[str] = []
        self.postmaster_mod(clock, texts)
        options = local_options(["--to", "session:recipient", "--from", "Sender", "--key", "configuration", "--text", "body"])
        with mock.patch.object(postmaster, "wait_seconds", side_effect=conf.Unusable("postmaster configuration is unavailable")):
            with self.assertRaisesRegex(conf.Unusable, "postmaster configuration is unavailable"):
                _ = send.send(options)
        self.assertEqual(texts, [])
        self.assertEqual(send.send(options).outcome, "sent")
        self.assertEqual(len(texts), 1)
        self.assertEqual(self.relayed, [])

    def test_replaced_postmaster_reservation_prevents_the_original_senders_relay(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        self.postmaster_heartbeat(clock)
        failed_attempts: list[str] = []
        delivered: list[str] = []
        self.postmaster_mod(clock, failed_attempts, outcome="failed")
        options = ["--here", "--to", "session:recipient", "--from", "Sender", "--key", "replaced", "--text", "body"]
        read_receipt = postmaster.receipt
        retries: list[int] = []

        def retry_before_fallback(state: Path, entry_id: str) -> postmaster.OutboxResult | postmaster.ResultPending:
            result = read_receipt(state, entry_id)
            if not isinstance(result, postmaster.ResultPending) and result["outcome"] == "failed" and not retries:
                retries.append(-1)
                self.postmaster_mod(clock, delivered)
                retries[0] = send.main(options)
            return result

        with mock.patch.object(postmaster, "receipt", retry_before_fallback), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(send.main(options), 0)
        self.assertEqual(retries, [0])
        self.assertIn("a later send took the key", output.getvalue())
        self.assertEqual(len(failed_attempts), 1)
        self.assertEqual(len(delivered), 1)
        self.assertEqual(self.relayed, [])
        self.assertEqual(send.pending("session:recipient"), "")

    def test_postmaster_stage_write_failure_and_publication_interrupt_preserve_one_delivery(self) -> None:
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        for mode, failure in (("F007", OSError), ("interrupt", KeyboardInterrupt), ("resolved", OSError),
                              ("accepted", KeyboardInterrupt), ("postmaster-accepted", KeyboardInterrupt)):
            with self.subTest(mode=mode):
                self.fresh_repeat_history()
                self.relayed.clear()
                shutil.rmtree(self.root / "postmaster", ignore_errors=True)
                self.postmaster_heartbeat(clock)
                texts: list[str] = []
                failed_attempts: list[str] = []
                self.postmaster_mod(clock, failed_attempts if mode == "resolved" else texts,
                                    outcome="failed" if mode == "resolved" else "delivered")
                options = ["--here", "--to", "session:recipient", "--from", "Sender", "--key", mode, "--text", "body"]
                if mode in ("accepted", "postmaster-accepted"):
                    options.extend(["--recipient-key", f"logical-{mode}", "--repeat-minutes", "30"])
                if mode == "accepted":
                    (self.root / "postmaster/heartbeat.json").unlink()
                keys = self.root / "keys.json"
                write_keys = review_hold.write_message_keys
                replace_entry = os.replace

                def fail_stage(directory: Path, records: object) -> None:
                    stage = "resolved" if mode == "resolved" else "publishing"
                    if directory == self.root:
                        stored = cast(send.KeyStates, records)
                        marker = send.pending_deliveries(stored.get(mode, {"last": {}})).get("session:recipient")
                        if marker is not None and "postmaster" in marker and marker["postmaster"]["stage"] == stage:
                            raise OSError("stage write failed")
                    write_keys(directory, records)

                def interrupt_publication(source: str | Path, target: str | Path) -> None:
                    if Path(target).parent == self.root / "postmaster/outbox" and str(target).endswith(".json"):
                        stored = cast(send.KeyStates, json.loads(keys.read_text()))
                        pending = send.pending_deliveries(stored[mode])["session:recipient"]
                        assert "postmaster" in pending
                        self.assertEqual(pending["postmaster"]["stage"], "publishing")
                        replace_entry(source, target)
                        clock.after_sleep()
                        raise KeyboardInterrupt
                    replace_entry(source, target)

                patcher = (mock.patch.object(send, "remove_queued_key", side_effect=KeyboardInterrupt)
                           if mode in ("accepted", "postmaster-accepted")
                           else mock.patch.object(review_hold, "write_message_keys", fail_stage)
                           if mode != "interrupt"
                           else mock.patch.object(os, "replace", interrupt_publication))
                with patcher, self.assertRaises(failure), redirect_stdout(io.StringIO()):
                    _ = send.main(options)
                if mode in ("accepted", "postmaster-accepted"):
                    if mode == "postmaster-accepted":
                        member = self.staff_rows["recipient"]
                        self.session("replacement-recipient", "replacement recipient")
                        _ = self.staff_rows.pop("replacement-recipient", None)
                        self.staff_rows["recipient"] = replace(member, current_session=staff.StaffId("replacement-recipient"))
                    with redirect_stdout(io.StringIO()) as output:
                        self.assertEqual(send.main(options), 0)
                    self.assertIn("SKIPPED:", output.getvalue())
                elif mode != "interrupt":
                    self.assertEqual(texts, [])
                    if mode == "resolved":
                        receipt, = (self.root / "postmaster/results").glob("*.json")
                        self.assertEqual(send.as_dict(send.loads(receipt.read_text()))["outcome"], "failed")
                        self.assertEqual(len(failed_attempts), 1)
                        self.postmaster_mod(clock, texts)
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(send.main(options), 0)
                else:
                    self.assertEqual(len(list((self.root / "postmaster/claimed").glob("*.json"))), 1)
                    self.assertEqual(len(list((self.root / "postmaster/outbox").glob("*.json"))), 1)
                    for folder in ("outbox", "claimed", "results"):
                        shutil.rmtree(self.root / "postmaster" / folder, ignore_errors=True)
                    with (mock.patch.object(send, "OWN_PROCESS_START", dict[int, process_start.Started]()),
                          mock.patch.object(process_start, "process_start", return_value=process_start.Started("replacement-owner")),
                          redirect_stdout(io.StringIO()) as output):
                        self.assertEqual(send.main(options), 0)
                    self.assertTrue(output.getvalue().startswith("KEPT: "), output.getvalue())
                    self.assertIn("body", send.pending("session:recipient"))
                self.assertEqual(len(texts), 0 if mode == "accepted" else 1)
                if mode == "accepted":
                    self.assertEqual(len(self.relayed), 1)
                else:
                    self.assertEqual(self.relayed, [])
                self.assertEqual(send.pending("session:recipient"), "")

    def test_late_postmaster_receipt_resolves_the_key_before_retry(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        cases: list[tuple[postmaster.ModOutcome, bool]] = [
            ("delivered", True), ("failed", True), ("expired", True), ("withdrawn", True),
            ("delivered", False), ("failed", False), ("expired", False), ("withdrawn", False),
        ]
        for outcome, include_recipient in cases:
            with self.subTest(outcome=outcome, include_recipient=include_recipient):
                self.fresh_repeat_history()
                shutil.rmtree(self.root / "postmaster", ignore_errors=True)
                self.postmaster_heartbeat(clock)
                texts: list[str] = []
                self.postmaster_mod(clock, texts,
                    receipt_delay=postmaster.wait_seconds() + postmaster.claim_grace_seconds() + postmaster.poll_seconds(),
                    outcome=outcome, include_recipient=include_recipient)
                key = f"late-{outcome}" if include_recipient else f"late-{outcome}-fieldless"
                options = local_options(["--to", "session:recipient", "--from", "Sender", "--key", key, "--text", "body"])
                self.assertEqual(send.send(options).outcome, "failed")
                clock.elapsed += postmaster.wait_seconds()
                clock.after_sleep()
                self.postmaster_heartbeat(clock)
                watch, = (self.root / "postmaster/outbox").glob("*.watch")
                send.release_kept(staff.StaffId(send.POSTMASTER_CHECK + watch.stem), {})
                if outcome == "delivered":
                    self.assertEqual(self.log()[-1]["outcome"], "sent")
                    self.assertEqual(self.log()[-1]["key"], key)
                self.postmaster_mod(clock, texts)
                result = send.send(options)
                self.assertEqual(result.outcome, "skipped" if outcome == "delivered" else "sent")
                if outcome == "delivered":
                    self.assertIn("postmaster confirmed delivery", result.detail)
                self.assertEqual(len(texts), 1 if outcome == "delivered" else 2)
                self.assertEqual(self.relayed, [])

    def test_staff_retry_resolves_a_legacy_conversation_claim_and_late_receipt(self) -> None:
        self.staff_member("fixed", "Resources")
        self.staff_rows["fixed"] = replace(self.staff_rows["fixed"], current_session=staff.StaffId("recipient"))
        self.session("recipient", "Recipient")
        entry_id = postmaster.new_entry_id()
        at = send.now().isoformat()
        state: send.KeyStates = {"upgrade": {"last": {"session:recipient": at}, "pending": {
            "session:recipient": {"started": at, "limit_seconds": 1.0, "postmaster": {
                "stage": "publishing", "entry_id": entry_id, "owner_pid": os.getpid(), "owner_start": "old"}},
        }}}
        send.write_key_states(state)
        retry = local_options(["--to", "staff:fixed", "--from", "fixture",
                               "--key", "upgrade", "--text", "body"])
        result_path = self.root / "postmaster" / "results" / f"{entry_id}.json"
        result_path.parent.mkdir(parents=True)
        receipt = postmaster.OutboxResult(id=entry_id, outcome="delivered", detail="", sha256="0" * 64,
                                          claimed_ms=1, finished_ms=2)
        with mock.patch.object(postmaster, "attempt") as alternate:
            self.assertEqual(send.send(retry).outcome, "pending")
            _ = result_path.write_text(json.dumps({**receipt, "session_id": "different"}))
            self.assertEqual(send.send(retry).outcome, "pending")
            _ = result_path.write_text(json.dumps(receipt))
            result = send.send(retry)
            self.assertEqual(result.outcome, "skipped")
            self.assertIn("postmaster confirmed delivery", result.detail)
            alternate.assert_not_called()
        self.assertEqual(self.relayed, [])
        self.assertEqual(self.claims("upgrade"), {"session:recipient": at})
        self.assertFalse((self.root / "queue").exists())

    def test_postmaster_wait_and_grace_end_at_the_sender_deadline_without_relay(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        for timeout in (postmaster.wait_seconds() / 2, postmaster.wait_seconds() * 2):
            with self.subTest(timeout=timeout):
                self.postmaster_heartbeat(clock)
                self.postmaster_mod(clock, [], receipt_delay=postmaster.wait_seconds() + postmaster.claim_grace_seconds())
                started = clock.elapsed
                with redirect_stdout(io.StringIO()) as output:
                    code = send.main(["--here", "--to", "session:recipient", "--from", "Sender", "--text", "body",
                                      "--timeout", str(timeout)])
                self.assertEqual(code, 3)
                self.assertIn("the message may already have arrived", output.getvalue())
                self.assertAlmostEqual(clock.elapsed - started, timeout)
                self.assertEqual(self.relayed, [])
                self.assertEqual(send.pending("session:recipient"), "")

    def test_postmaster_self_and_shutdown_use_real_client_then_relay_once(self) -> None:
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        self.postmaster_heartbeat(clock)
        for to, sender, reason in (("session:worker", "Sender", "self"), ("session:recipient", "shutdown", "relay-only-sender")):
            with self.subTest(reason=reason):
                self.fresh_repeat_history()
                self.relayed.clear()
                result = send.send(local_options(["--to", to, "--from", sender, "--text", "body"]))
                self.assertEqual(result, self.outcome)
                self.assertEqual(len(self.relayed), 1)
                self.assertEqual(self.relayed[0].text, "body")
                self.assertEqual((self.log()[-1]["via"], self.log()[-1]["postmaster"]), ("relay", reason))
                self.assertFalse((self.root / "postmaster" / "outbox").exists())

    def test_postmaster_write_error_relays_once(self) -> None:
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        self.postmaster_heartbeat(clock)
        original = os.replace
        def replace(source: str | Path, target: str | Path) -> None:
            if Path(target).parent.name == "outbox":
                raise OSError("outbox is unavailable")
            original(source, target)
        with mock.patch.object(os, "replace", replace):
            result = send.send(local_options(["--to", "session:recipient", "--from", "Sender", "--text", "body"]))
        self.assertEqual(result, self.outcome)
        self.assertEqual(len(self.relayed), 1)
        self.assertEqual(self.log()[-1]["postmaster"], "outbox-error")

    def test_queued_relay_after_postmaster_miss_keeps_session_key(self) -> None:
        self.select_postmaster_fixture()
        self.session("recipient", "Recipient")
        self.outcome = send.Result("queued", "relay unavailable")
        with mock.patch.object(postmaster, "attempt", return_value=postmaster.RelayRequired("failed", 0.0)):
            result = send.send(local_options(["--to", "session:recipient", "--from", "Sender", "--key", "k", "--text", "body"]))
        self.assertEqual(result, self.outcome)
        self.assertEqual(len(self.relayed), 1)
        self.assertEqual([path.name for path in (self.root / "queue").iterdir()], ["session-recipient.jsonl"])
        self.assertEqual((self.log()[-1]["via"], self.log()[-1]["postmaster"]), ("relay", "failed"))

    def test_unwritten_relay_mismatch_refuses_and_releases_the_send_key(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        self.session("recipient", "Recipient")
        events = stream(INIT, call("changed body"), answer(OK))
        result = send.read_relay(
            send.RelayTransportResponse(0, events, "", RELAY_FIXTURE_TARGET, send.RelayRequestNotForwarded()), "body")
        assert isinstance(result, send.RefusedRelayRequest)
        for reason in ("mismatch", "account"):
            with self.subTest(reason=reason), ExitStack() as fixture:
                key = f"notice-{reason}"
                options = local_options(["--to", "session:recipient", "--from", "Sender", "--key", key,
                                         "--repeat-minutes", "30", "--text", key])
                expected = send.RefusedRelayRequest("refused", "SendMessage used a different target or payload")
                if reason == "account":
                    identity = staff.StaffId("fixture-sender")
                    self.staff_rows[identity] = staff.StaffRow(
                        identity, "unit", "sender", staff.StaffRoot(),
                        current_session=identity, unit_type=staff.UnitDetails("direct"))
                    _ = fixture.enter_context(cast(AbstractContextManager[object], mock.patch.dict(os.environ, {
                        "CODEX_THREAD_ID": identity, "CLAUDE_CONFIG_DIR": str(self.root / "unscoped")})))
                    _ = fixture.enter_context(mock.patch.object(send, "claude_binary", return_value="/fixture/claude"))
                    _ = fixture.enter_context(mock.patch.object(send, "_bound_relay",
                        side_effect=AssertionError("A refused account must not start a relay")))
                    expected = send.RefusedRelayRequest("refused", "accounts: caller has no numbered Claude account")
                with mock.patch.object(send, "relay", side_effect=REAL_RELAY if reason == "account" else (result, self.outcome)) as relay:
                    first = send.send(options)
                    self.assertEqual(first.outcome, "kept")
                    self.assertIn(expected.detail, first.detail)
                    self.assertEqual(self.claims(key), {})
                    self.assertFalse(send.read_queue(send.queue_path("session-recipient")))
                    if reason == "account":
                        relay.side_effect = [self.outcome]
                    self.assertEqual(send.send(options).outcome, "sent")
                    self.assertEqual(relay.call_count, 2)

    def test_queued_relay_reports_recipient_that_exits_during_delivery(self) -> None:
        self.session("recipient", "Recipient")
        def relay(message: send.Message, timeout: float) -> send.Result:
            del timeout
            self.relayed.append(message)
            (self.root / "sessions" / "recipient.json").unlink()
            return send.Result("queued", "relay unavailable")
        output = io.StringIO()
        with mock.patch.object(send, "relay", relay), mock.patch.object(
            postmaster, "attempt", return_value=postmaster.RelayRequired("failed", 0.0)
        ), redirect_stdout(output):
            self.assertEqual(send.main(["--here", "--to", "session:recipient", "--from", "Sender", "--text", "body"]), 1)
        self.assertEqual(output.getvalue(), "QUEUED: relay unavailable\n")
        self.assertEqual(len(self.relayed), 1)

    def test_relay_timeout_uses_remaining_postmaster_budget_with_one_second_minimum(self) -> None:
        self.select_postmaster_fixture()
        self.session("recipient", "Recipient")
        for seconds, timeout in ((5.0, 25.0), (35.0, 1.0)):
            with self.subTest(seconds=seconds), mock.patch.object(
                postmaster, "attempt", return_value=postmaster.RelayRequired("failed", seconds)
            ), mock.patch.object(send, "relay", return_value=self.outcome) as relay:
                result = send.send(local_options(["--to", "session:recipient", "--from", "Sender",
                    "--text", "body", "--timeout", "30"]))
                self.assertEqual(result, self.outcome)
                relay.assert_called_once_with(
                    send.Message(f"uds:{self.root / 'recipient.sock'}", "Sender", "body", "body", None), timeout)
                self.assertEqual(self.log()[-1]["postmaster"], "failed")

    def test_live_socket_without_an_identity_keeps_the_reply_without_a_relay(self) -> None:
        _ = self.enterContext(mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")))
        pid = os.getpid()
        path = self.root / "cc-socks" / f"{pid}.sock"
        path.parent.mkdir(exist_ok=True)
        with socket.socket(socket.AF_UNIX) as listener, mock.patch.object(postmaster, "attempt") as attempt:
            listener.bind(str(path))
            listener.listen()
            result = self.send("--to", f"uds:{path}", "--from", "test", "--text", "body", "--timeout", "30")
            self.assertEqual(result.outcome, "kept", result.detail)
            attempt.assert_not_called()
        self.assertEqual(self.relayed, [])
        self.assertEqual(self.log()[-1]["outcome"], "kept")
        held, = (self.root / "unresolved-replies").glob("*.jsonl")
        self.assertEqual(json.loads(held.read_text())["text"], "body")

    def test_earlier_status_a_cannot_confirm_a_second_a_after_status_b(self) -> None:
        start = datetime.now(timezone.utc).replace(second=20, microsecond=500000)
        session = "worker-recipient"
        address = f"session:{session}"
        key = "worker-completion:third"
        first = send.Message(address, "worker", "", "Status A", "worker-completion:first",
                             sent_header=send.sent_line(start))
        second = replace(first, text="Status B", key="worker-completion:second")
        third = replace(first, key=key)
        body = send.agent_text(first, via_relay=True)
        self.assertEqual(body, send.agent_text(third, via_relay=True))
        transcript = self.root / "statuses.jsonl"
        earlier = (relay_transcript(body, start - timedelta(milliseconds=300))
                   + relay_transcript(send.agent_text(second, via_relay=True), start - timedelta(milliseconds=100)))
        receipt = send.relay_body_receipt(third, session, start.isoformat())
        claim = send.RelayAcceptanceUnconfirmed(stage="relay-unconfirmed", entry_id="third", owner_pid=os.getpid(),
                                                owner_start="fixture", transcript_receipt=receipt)
        started = start.replace(microsecond=0).isoformat()
        attempt = send.PendingDelivery(started=started, limit_seconds=send.delivery_timeout(), postmaster=claim)
        with send.key_states() as states:
            states[key] = {"last": {address: started}, "pending": {address: attempt}}
        recover = partial(send.recover_relay_body, third, send.StableRecipient(address), (address,), send.delivery_timeout())
        with mock.patch.object(sessions, "transcript_locations", return_value=[transcript]):
            _ = transcript.write_text(earlier, encoding="utf-8")
            self.assertFalse(recover())
            _ = transcript.write_text(earlier + relay_transcript(body, start), encoding="utf-8")
            self.assertFalse(recover())
            _ = transcript.write_text(earlier + relay_transcript(body, start + timedelta(milliseconds=1)), encoding="utf-8")
            self.assertTrue(recover())

    def test_keyed_relay_retry_depends_on_the_recipient_write(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        for fault, detail in (
            ("setup", "fixture proxy setup error"),
            ("connect", "fixture recipient connect error"),
            ("submit", "cannot start new thread"),
            ("accept", "fixture proxy accept error"),
            ("empty-timeout", "relay timed out after 3 s"),
            ("buffered-timeout", "relay timed out after 3 s"),
            ("confirmed-timeout", "queued there (msg_id m1)"),
            ("forwarded-timeout", "relay timed out after 3 s"),
            ("worker-forwarded-timeout", "relay timed out after 3 s"),
            ("legacy-worker-forwarded-timeout", "relay timed out after 3 s"),
            ("review-rejection-timeout", "recipient rejected the review"),
            ("exit", "relay exit 1: the relay made no SendMessage call: no output"),
            ("proxy", "fixture proxy error"),
            ("command", "fixture relay command error"),
            ("write", "fixture recipient write error"),
            ("write-timeout", "timed out"),
            ("prefix-write", "fixture recipient write error"),
            ("zero-byte-prefix", "fixture recipient write error"),
            ("unkeyed-zero-byte-write", "fixture recipient write error"),
            ("review-zero-byte-write", "fixture recipient write error"),
            ("exit-before-write", "once relay before the socket write"),
            ("exit-after-incomplete-frame", "once relay after an incomplete frame"),
            ("exit-after-final-write-marker", "once relay after saving the final write marker"),
            ("exit-before-batch-write", "batch relay stopped before the final socket write"),
            ("exit-after-batch-acceptance", "batch relay stopped after the recipient saved the receipt"),
            ("exit-before-batch-receipt", "batch relay stopped while the transcript write was pending"),
            ("director-dead-ready", "the group owner died before starting the frame"),
            ("director-dead-ready-offline", "the original director process stopped before the retry"),
            ("exit-dead-ready-offline", "the recipient went offline before the retry"),
            ("director-prefix-deadline", "deadline passed"),
            ("director-cleanup-busy", "deadline passed"),
            ("director-before-final-busy", "deadline passed"),
            ("director-after-final-busy", "deadline passed"),
            ("director-final-deadline", "deadline passed"),
            ("director-prefix-unlocked", "another send can queue during the prefix write"),
            ("director-final-unlocked", "another send can queue during the final write"),
        ):
            with self.subTest(fault=fault), socket.socket(socket.AF_UNIX) as listener:
                self.check_keyed_relay_retry(fault, detail, listener)

    def test_postmaster_waits_for_the_queued_copy_before_reusing_the_key(self) -> None:
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        options = local_options(["--to", "session:recipient", "--from", "Sender", "--key", "k", "--text", "body"])
        self.outcome = send.Result("queued", "relay unavailable")
        self.assertEqual(send.send(options).outcome, "queued")
        self.postmaster_heartbeat(clock)
        self.postmaster_mod(clock, [])
        self.assertEqual(send.send(options), send.QueuedHandoff("skipped", "one copy waits"))
        self.assertEqual(send.pending("session:recipient").count("body"), 1)
        self.assertEqual(send.send(options).outcome, "sent")
        self.assertEqual(send.pending("session:recipient"), "")
        self.assertEqual(len(self.relayed), 1)

    def test_equal_messages_have_different_postmaster_tags(self) -> None:
        clock = self.postmaster_clock()
        self.session("recipient", "Recipient")
        self.session("worker", "Postmaster")
        self.postmaster_heartbeat(clock)
        texts: list[str] = []
        self.postmaster_mod(clock, texts)
        options = local_options(["--to", "session:recipient", "--from", "send.py in hana", "--summary", "Question", "--text", "body"])
        self.assertEqual(send.send(options).outcome, "sent")
        self.assertEqual(send.send(options).outcome, "sent")
        self.assertEqual(len(texts), 2)
        self.assertNotEqual(texts[0], texts[1])
        tags: list[str] = []
        for text in texts:
            preview, native_id, tag, blank, body = without_sent_header(text).split("\n")
            self.assertEqual((preview, native_id, blank, body), ("hana: Question", "Sender native id: unavailable", "", "body"))
            self.assertRegex(tag, r"^Tag: [a-f0-9]{8}$")
            tags.append(tag)
        self.assertNotEqual(tags[0], tags[1])
        self.assertEqual(self.relayed, [])

    def test_live_socket_with_a_different_process_identity_keeps_the_reply(self) -> None:
        _ = self.enterContext(mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")))
        pid = os.getpid()
        address = self.relay_record(pid, "unknown-relay", stale=True)
        directory = send.STATE / "relay_senders"
        publish_relay_identity(pid, "unknown-relay", directory, sender_native_id="session:bogus")
        path = directory / f"{pid}.identity"
        _ = path.write_text(json.dumps({**json.loads(path.read_text()), "started": "previous"}))
        self.assertEqual(self.send("--to", address, "--text", "body").outcome, "kept")
        _ = self.drain()
        Path(address[4:]).unlink()
        _ = self.drain()
        self.assertEqual(self.relayed, [])
        self.assertFalse(send.queue_for("session:bogus").exists())
        self.assertEqual(len(list((self.root / "unresolved-replies").glob("*.jsonl"))), 1)

    def test_absent_session_address_queues_and_logs_queue_without_a_relay(self) -> None:
        with mock.patch.object(postmaster, "attempt", side_effect=AssertionError("no live recipient")):
            for flags in ((), ("--announcement",)):
                with self.subTest(flags=flags):
                    result = send.send(local_options(["--to", "session:gone", "--from", "Sender",
                                                     "--text", "body", *flags]))
                    self.assertEqual(result.outcome, "queued")
                    self.assertTrue({"via", "postmaster", "seconds"}.isdisjoint(self.log()[-1]))
        self.assertEqual(self.relayed, [])

    def test_skipped_message_has_no_claude_route_fields(self) -> None:
        _ = send.acknowledge("route-key")
        self.assertEqual(self.send("--key", "route-key", "--text", "body").outcome, "skipped")
        self.assertTrue({"via", "postmaster", "seconds"}.isdisjoint(self.log()[-1]))
        self.assertEqual(self.relayed, [])

    def test_user_delivery_has_no_claude_route_fields(self) -> None:
        with mock.patch.object(send, "user", return_value=send.Result("sent", "phone")):
            result = send.send(local_options(["--to", "user", "--from", "Sender", "--summary", "Question", "--no-action", "--text", "body"]))
        self.assertEqual(result, send.Result("sent", "phone"))
        self.assertTrue({"via", "postmaster", "seconds"}.isdisjoint(self.log()[-1]))
        self.assertEqual(self.relayed, [])

    def test_a_contender_cannot_use_the_previous_delivery_lock(self) -> None:
        message = send.Message("recipient", "sender", "", "Update", "report")
        with ExitStack() as owner:
            self.assertTrue(owner.enter_context(send.delivery_turn(message)))
            with send.delivery_turn(message) as acquired:
                self.assertFalse(acquired)

            # The contender opens the file before the owner finishes and takes the lock after it finishes.
            flock = fcntl.flock

            def finish_before_lock(stream: TextIO, operation: int) -> None:
                owner.close()
                flock(stream, operation)

            with mock.patch.object(fcntl, "flock", new=finish_before_lock), send.delivery_turn(message) as stale:
                self.assertFalse(stale)
            with send.delivery_turn(message) as successor:
                self.assertTrue(successor)

    def test_repeat_window_is_per_key_and_recipient(self) -> None:
        self.session("other", "other")
        self.assertEqual(self.send("--key", "k", "--repeat-minutes", "30", "--text", "one").outcome, "sent")
        skipped = self.send("--key", "k", "--repeat-minutes", "30", "--text", "two")
        self.assertEqual(skipped.outcome, "skipped")
        self.assertEqual(send.send(local_options(["--to", "other", "--key", "k", "--repeat-minutes", "30",
                                               "--text", "three"])).outcome, "sent")
        later = send.now() + timedelta(minutes=31)
        with mock.patch.object(send, "now", return_value=later):
            self.assertEqual(self.send("--key", "k", "--repeat-minutes", "30", "--text", "four").outcome, "sent")
        self.assertEqual([entry["outcome"] for entry in self.log()], ["sent", "skipped", "sent", "sent"])
        self.assertEqual(set(self.claims("k")), {"staff:bogus", "staff:other"})
        self.assertEqual(self.send("--key", "report", "--recipient-key", "stable-recipient",
                                   "--repeat-minutes", "30", "--text", "Report ready.").outcome, "sent")
        self.assertEqual(list((send.STATE / "delivery-locks").iterdir()), [])

    def test_legacy_direct_relay_reclaims_a_stopped_sender(self) -> None:
        pid = os.getpid()
        started = sessions.process_start(pid)
        assert started is not None
        address = self.relay_record(pid, "fixture", stale=True)
        host = send.machine()
        recipient = f"relay-process:{host}:{pid}:{started}"
        at = send.now().isoformat()
        marker = send.PendingDelivery(started=at, limit_seconds=30,
            postmaster=send.RelayRetryBlocked(stage="relaying", entry_id="legacy", owner_pid=os.getpid(),
                                             owner_start="stopped-sender"),
            recipient=send.SavedRelayProcess(kind="relay-process", machine=host,
                generation=send.QueuedProcessGeneration(pid=pid, started=started, socket=address[4:])))
        states: send.KeyStates = {"notice": {"last": {recipient: at}, "pending": {recipient: marker}}}
        send.write_key_states(states)
        options = local_options(["--to", address, "--key", "notice", "--repeat-minutes", "30",
                                 "--from", "fixture", "--text", "Notice"])
        self.assertEqual(send.send(options).outcome, "sent")
        self.assertEqual(send.send(options).outcome, "skipped")
        self.assertEqual([message.to for message in self.relayed], [address])

    def test_a_legacy_reply_moves_once_when_the_staff_session_returns(self) -> None:
        _ = self.enterContext(mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")))
        address = self.relay_record(42, "verify")
        result = self.send("--to", address, "--from", "survey", "--text", "reply")
        self.assertEqual(result.outcome, "kept", result.detail)
        self.assertEqual(self.relayed, [])
        self.assertFalse((self.root / "queue").exists())
        held, = (self.root / "unresolved-replies").glob("*.jsonl")
        self.session("original", "verify")
        unlink = Path.unlink

        def interrupt(path: Path, missing_ok: bool = False) -> None:
            if path == held:
                raise KeyboardInterrupt
            unlink(path, missing_ok=missing_ok)

        with mock.patch.object(Path, "unlink", interrupt), self.assertRaises(KeyboardInterrupt):
            _ = self.drain()
        self.assertTrue(held.exists())
        self.assertEqual(len(send.read_queue(send.queue_for("session:original"))), 1)
        self.assertEqual(self.drain()[0], 0)
        self.assertIn("session:original", send.restore_kept_notices())
        self.assertFalse(held.exists())
        row, = send.read_queue(send.queue_for("session:original"))
        self.assertEqual((row.get("kept_id"), row["text"]), (held.stem, "reply"))
        self.assertFalse(send.queue_for("session:verify-session").exists())

    def test_a_reply_to_a_relay_socket_finds_the_real_sender_while_another_relay_is_live(self) -> None:
        self.session("sender-session", "natedev-renamed", "natedev")
        self.staff_member("sender-session", "natedev")
        self.session("relay-session", relay_session_name("natedev"), "natedev")
        record_path = self.root / "sessions/relay-session.json"
        record = sessions.read_session(record_path)
        assert not isinstance(record, sessions.UnreadableSessionRecord)
        record["pid"] = os.getppid()
        _ = record_path.write_text(json.dumps(record))
        with mock.patch.object(send, "STATE", self.root / "state/message"):
            _ = self.relay_record(record["pid"], "natedev")
            address = self.relay_record(42, "natedev")
            publish_relay_identity(42, "natedev", send.STATE / "relay_senders", sender_native_id="session:sender-session")
            result = send.send(local_options(["--to", address, "--from", "builds", "--text", "reply"]))
        self.assertEqual(result.outcome, "sent")
        self.assertEqual([(message.to, message.text) for message in self.relayed],
                         [(f"uds:{self.root / 'sender-session.sock'}", "reply")])
        self.assertFalse((self.root / "queue").exists())

    def test_a_missing_relay_socket_uses_the_native_sender_without_a_staff_match(self) -> None:
        self.session("original", "renamed")
        address = self.relay_record(os.getpid(), "verify")
        publish_relay_identity(os.getpid(), "verify", send.STATE / "relay_senders", sender_native_id="session:original")
        result = self.send("--to", address, "--from", "survey", "--text", "reply")
        self.assertEqual(result.outcome, "sent", result.detail)
        self.assertEqual([m.to for m in self.relayed], [f"uds:{self.root / 'original.sock'}"])
        self.assertEqual([row["outcome"] for row in self.log()], ["sent"])

    def test_a_group_reply_needs_the_selected_items_native_address(self) -> None:
        _ = self.enterContext(mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")))
        self.session("one", "verify")
        self.session("two", "second")
        address = self.relay_record(42, "send.py")
        publish_relay_identity(42, "send.py", send.STATE / "relay_senders", sender_native_id="unavailable")
        self.assertEqual(self.send("--to", address, "--from", "survey", "--text", "reply").outcome, "kept")
        self.assertEqual(self.relayed, [])
        at = send.now().timestamp()
        group = review_hold.director_batch_text((
            review_hold.ReviewMessage("second", at + 1, "Answer this item", native_id="session:two"),
            review_hold.ReviewMessage("verify", at, "First item", native_id="session:one"),
        ))
        heading, first, selected = group.split("\n\n")
        self.assertEqual(heading, "Grouped messages")
        self.assertIn("Sender native id: session:one", first)
        self.assertTrue(selected.startswith("2. second\n"))
        self.assertIn("Answer this item", selected)
        target, = [line.strip().removeprefix("Sender native id: ") for line in selected.splitlines()
                   if line.strip().startswith("Sender native id: ")]
        self.assertEqual(self.send("--to", target, "--from", "survey", "--text", "selected").outcome, "sent")
        self.assertEqual([m.to for m in self.relayed], [f"uds:{self.root / 'two.sock'}"])

    def test_worker_start_recovers_both_saved_replies_when_only_one_timer_fires(self) -> None:
        _ = self.enterContext(mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")))
        self.session("ordinary", "Ordinary")
        address = f"uds:{self.root / 'ordinary.sock'}"
        registry = sessions.read_registry()
        incomplete = sessions.RegistryRead(registry.entries, (self.root / "sessions/broken.json",))
        folder = review_hold.release_inbox()
        with mock.patch.object(sessions, "read_registry", return_value=incomplete):
            for text in ("first", "second"):
                result = self.send("--to", address, "--from", "survey", "--text", text)
                self.assertEqual(result.outcome, "kept", result.detail)
            held = {json.loads(path.read_text())["text"]: path for path in (self.root / "unresolved-replies").glob("*.jsonl")}
            self.assertEqual(json.loads(held["first"].read_text())["stable_recipient"], "session:ordinary")
            self.assertEqual(self.relayed, [])
        timers = [cast(list[str], json.loads(line)) for line in (self.root / "producer-timers").read_text().splitlines()
                  if "deliver-kept" in line]
        self.assertEqual(len(timers), 2)
        timer = timers[0]
        with ((folder / "owner").open("a") as lock,
              mock.patch.object(selectors.DefaultSelector, "select", side_effect=[[], []])):
            fcntl.flock(lock, fcntl.LOCK_EX)
            _ = subprocess.run(timer[timer.index("-e") - 1:], check=True, timeout=5)
            self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
        self.assertFalse(held["first"].exists())
        self.assertFalse(held["second"].exists())
        self.assertCountEqual([(m.to, m.text) for m in self.relayed], [(address, "first"), (address, "second")])

    def test_live_relay_refusals_preserve_the_remaining_copies(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "delivery_copy_limit=3")
        address = self.relay_record(os.getpid(), "unregistered", stale=True)
        self.outcome = send.UncertainRelayDelivery("failed", "no receipt")
        with (mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")),
              mock.patch.object(review_hold, "start_kept_delivery")):
            result = self.send("--to", address, "--from", "survey", "--text", "Reply text")
            self.assertEqual(result.outcome, "kept", result.detail)
            held, = (send.STATE / "unresolved-replies").glob("*.jsonl")
            self.outcome = send.RefusedRelayRequest("refused", "No account.")
            for _ in range(4):
                _ = self.drain()
                self.assertEqual(send.read_queue(held)[0].get("prior_copies"), 1)
            self.outcome = send.Result("sent", "confirmed")
            _ = self.drain()
            self.assertFalse(held.exists())
            self.assertEqual(len(self.relayed), 6)

    def test_live_relay_counts_the_initial_uncertain_submission_at_the_copy_limit(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "delivery_copy_limit=3")
        address = self.relay_record(os.getpid(), "unregistered", stale=True)
        self.outcome = send.UncertainRelayDelivery("failed", "no receipt")
        with (mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")),
              mock.patch.object(review_hold, "start_kept_delivery") as start):
            result = self.send("--to", address, "--from", "survey", "--text", "Reply text")
            self.assertEqual(result.outcome, "kept", result.detail)
            held, = (send.STATE / "unresolved-replies").glob("*.jsonl")
            self.assertEqual(send.read_queue(held)[0].get("prior_copies"), 1)
            identity = staff.StaffId(send.RELAY_REPLY_PREFIX + held.stem)
            with send.kept_turn(identity) as acquired:
                self.assertTrue(acquired)
                _ = self.drain()
                self.assertEqual(len(self.relayed), 1)
            _ = self.drain()
            self.assertEqual(send.read_queue(held)[0].get("prior_copies"), 2)
            send.release_kept(identity, {})
            self.assertFalse(held.exists())
            _ = self.drain()
            start.assert_called_once_with("session:survey")
        self.assertEqual(len(self.relayed), 3)
        notice, = send.read_queue(send.queue_for("session:survey"))
        self.assertIn("reached the reply delivery limit", notice["text"])
        self.assertIn("Reply text", notice["text"])
        self.assertTrue((send.STATE / "undelivered-replies" / held.name).exists())

    def test_recovery_delivers_to_a_live_legacy_relay_without_another_address(self) -> None:
        _ = self.enterContext(mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")))
        address = self.relay_record(os.getpid(), "unregistered", stale=True)
        unreadable = sessions.RegistryRead((), (self.root / "sessions/broken.json",))
        with mock.patch.object(sessions, "read_registry", return_value=unreadable):
            result = self.send("--to", address, "--from", "survey", "--text", "Live reply")
        self.assertEqual(result.outcome, "kept")
        held, = (send.STATE / "unresolved-replies").glob("*.jsonl")
        identity = staff.StaffId(send.RELAY_REPLY_PREFIX + held.stem)
        retries: dict[staff.StaffId, float] = {}
        send.release_kept(identity, retries)
        self.assertEqual(retries, {})
        self.assertFalse(held.exists())
        self.assertEqual([(item.to, item.text) for item in self.relayed], [(address, "Live reply")])
        self.assertEqual([row["outcome"] for row in self.log()], ["kept", "sent"])

    def test_relay_reply_timer_retries_until_identity_and_registry_are_readable(self) -> None:
        _ = self.enterContext(mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")))
        self.session("original", "Original")
        address = self.relay_record(os.getpid(), "verify")
        directory = send.STATE / "relay_senders"
        publish_relay_identity(os.getpid(), "verify", directory, sender_native_id="session:original")
        folder = review_hold.release_inbox()
        at = send.now()
        unreadable = sessions.RegistryRead((), (self.root / "sessions/unreadable.json",))
        with ((folder / "owner").open("a") as lock, mock.patch.object(send, "now", return_value=at) as clock,
              mock.patch.object(selectors.DefaultSelector, "select", side_effect=[[], [], [], []])):
            def fire(number: int) -> None:
                timers = [cast(list[str], json.loads(line)) for line in (self.root / "producer-timers").read_text().splitlines()
                          if "deliver-kept" in line]
                self.assertEqual(len(timers), number)
                timer = timers[-1]
                fcntl.flock(lock, fcntl.LOCK_EX)
                _ = subprocess.run(timer[timer.index("-e") - 1:], check=True, timeout=5)
                self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)

            with mock.patch.object(sessions, "read_registry", return_value=unreadable):
                result = self.send("--to", address, "--from", "survey", "--text", "reply")
                self.assertEqual(result.outcome, "kept", result.detail)
                self.assertEqual(self.log()[-1]["outcome"], "kept")
                held, = (self.root / "unresolved-replies").glob("*.jsonl")
                clock.return_value = at + timedelta(minutes=1)
                fire(1)
                self.assertTrue(held.exists())
                self.assertFalse(send.queue_for("session:original").exists())
            saved = directory.rename(directory.with_name("saved"))
            clock.return_value = at + timedelta(minutes=2)
            fire(2)
            self.assertTrue(held.exists())
            self.assertEqual(self.relayed, [])
            _ = saved.rename(directory)
            clock.return_value = at + timedelta(minutes=4)
            fire(3)
        self.assertFalse(held.exists())
        self.assertEqual([(m.to, m.text) for m in self.relayed], [(f"uds:{self.root / 'original.sock'}", "reply")])

    def test_a_dead_relay_discards_the_identity_and_uses_the_current_staff_session(self) -> None:
        self.session("current", "verify")
        self.session("stale", "other")
        pid = 2147483647
        address = self.relay_record(pid, "verify")
        directory = send.STATE / "relay_senders"
        publish_relay_identity(pid, "verify", directory, sender_native_id="session:stale")
        result = self.send("--to", address, "--from", "survey", "--text", "reply")
        self.assertEqual(result.outcome, "sent", result.detail)
        self.assertFalse((directory / f"{pid}.identity").exists())
        self.assertEqual([m.to for m in self.relayed], [f"uds:{self.root / 'current.sock'}"])

    def test_a_reply_without_a_recipient_returns_the_body_once_and_stops(self) -> None:
        address = f"uds:{self.root / 'cc-socks' / '42.sock'}"
        at = send.now()
        body = "Reply title\nFull reply text."
        with (mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")),
              mock.patch.object(send, "now", return_value=at) as clock,
              mock.patch.object(review_hold, "start_kept_delivery") as start):
            result = self.send("--to", address, "--from", "survey", "--text", body)
            self.assertEqual(result.outcome, "kept")
            held, = (send.STATE / "unresolved-replies").glob("*.jsonl")
            identity = staff.StaffId(send.RELAY_REPLY_PREFIX + held.stem)
            retries: dict[staff.StaffId, float] = {}
            clock.return_value = at + timedelta(minutes=14)
            send.release_kept(identity, retries)
            self.assertTrue(held.exists())
            self.assertIn(identity, retries)
            clock.return_value = at + timedelta(minutes=15)
            send.release_kept(identity, retries)
            send.release_kept(identity, retries)
            self.assertFalse(held.exists())
            self.assertEqual(retries, {})
            start.assert_called_once_with("session:survey")
        notice, = send.read_queue(send.queue_for("session:survey"))
        self.assertIn(body, notice["text"])
        self.assertIn("Send this reply again", notice["text"])
        self.assertTrue((send.STATE / "undelivered-replies" / held.name).exists())

    def test_an_interrupted_reply_timer_returns_the_body_to_the_replier(self) -> None:
        address = f"uds:{self.root / 'cc-socks' / '42.sock'}"
        with (mock.patch.object(send, "sender_stamp", return_value=send.CodexSender("survey")),
              mock.patch.object(review_hold, "arm_kept_timer", side_effect=KeyboardInterrupt),
              mock.patch.object(review_hold, "start_kept_delivery") as start, self.assertRaises(KeyboardInterrupt)):
            _ = self.send("--to", address, "--from", "survey", "--text", "Retry this body.")
        start.assert_called_once_with("codex:survey")
        notice, = send.read_queue(send.queue_for("codex:survey"))
        self.assertIn("Retry this body.", notice["text"])
        self.assertFalse(any((send.STATE / "unresolved-replies").glob("*.jsonl")))

    def test_a_live_relay_miss_uses_the_staff_session_before_the_native_address(self) -> None:
        self.session("verify-session", "verify")
        address = self.relay_record(os.getpid(), "verify", stale=True)
        publish_relay_identity(os.getpid(), "verify", send.STATE / "relay_senders", sender_native_id="session:other")
        attempts: list[str] = []
        def relay(message: send.Message, timeout: float) -> send.Result:
            attempts.append(message.to)
            return send.ConfirmedSocketMiss("queued", "ECONNREFUSED") if message.to == address else self.relay(message, timeout)
        with mock.patch.object(send, "relay", relay):
            result = send.send(local_options(["--to", address, "--from", "survey", "--text", "reply"]))
            self.assertEqual(result.outcome, "sent")
            path = self.socket_queue(address, (send.now(), "stuck reply"), conversation="verify-session")
            self.assertEqual(self.drain()[0], 0)
        destination = f"uds:{self.root / 'verify-session.sock'}"
        self.assertEqual(attempts, [address, destination, destination])
        self.assertEqual([message.to for message in self.relayed], [destination, destination])
        self.assertFalse(path.exists())

    def test_a_live_legacy_relay_precedes_the_current_staff_session(self) -> None:
        address = self.relay_record(os.getpid(), "verify", stale=True)
        self.session("other", "verify")
        result = self.send("--to", address, "--from", "survey", "--text", "reply")
        self.assertEqual(result.outcome, "sent", result.detail)
        self.assertEqual([m.to for m in self.relayed], [address])

    def test_busy_director_cannot_keep_a_socket_reply_without_a_notice_address(self) -> None:
        _ = self.director_batch()
        address = f"uds:{self.root / 'recipient.sock'}"
        with (mock.patch.object(send, "sender_stamp", return_value=send.UnavailableSender()),
              mock.patch.object(review_hold, "pause_lock", side_effect=OSError(errno.EBUSY, "busy")) as lock,
              mock.patch.object(review_hold, "start_kept_delivery") as start):
            result = self.send("--to", address, "--from", "unknown", "--text", "Busy reply")
            lock.assert_called()
            self.assertEqual(result.outcome, "kept", result.detail)
            self.assertIn("no address for a delivery notice", result.detail)
            start.assert_called_once()
        archive, = (send.STATE / "undelivered-replies").glob("*.jsonl")
        self.assertEqual(send.read_queue(archive)[0]["text"], "Busy reply")

    def test_offline_reply_waits_for_the_retry_deadline_without_a_timer_service(self) -> None:
        with self.subTest(case="an active result timer lets the next reply start"):
            at = send.now()
            mailboxes: dict[str, staff.StaffId] = {}
            for name in ("mixed", "later"):
                self.session(name, name)
                member = self.staff_rows[name].id
                owner_key = send.staff_queue_key(member)
                mailboxes[send.queue_path(owner_key).name] = member
                send.enqueue(send.Message(owner_key, "fixture", "Reply", name, name, socket_reply=True), "busy", at,
                             recipient=send.StableRecipient(owner_key), kept_after_busy=True)
            markers = send.STATE / "socket-reply-queues"
            first, second = [mailboxes[path.name] for path in markers.glob("*.jsonl")]
            times: dict[staff.StaffId, float] = {}
            with mock.patch.object(send, "now", return_value=at):
                send.queue_run_result(first, "mixed", "Detached run: mixed")
                with mock.patch.object(send, "send_kept", return_value=send.Result("retry", "offline")):
                    send.release_kept(first, times)
                self.assertEqual(times[first], at.timestamp() + 30)

                def active(target: staff.StaffId, due: float) -> bool:
                    return target == first and due == times[first]

                with (mock.patch.object(review_hold, "kept_timer_active", active),
                      mock.patch.object(review_hold, "start_kept_delivery") as start):
                    send.check_reply_timers()
                start.assert_called_once_with(second, timer=True)
            for member in (first, second):
                send._rewrite_queue(send.queue_path(send.staff_queue_key(member)), [])  # pyright: ignore[reportPrivateUsage]
                review_hold.clear_kept_mark(member)

        address = self.relay_record(42, "verify")
        folder = review_hold.release_inbox()
        identity = staff.StaffId("session:original")
        retries: dict[staff.StaffId, float] = {}
        with ((folder / "owner").open("a") as owner,
              mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")),
              mock.patch.object(review_hold, "start_reply_timer_check") as check,
              mock.patch.object(review_hold, "kept_timer_active", return_value=False),
              mock.patch.object(send, "deliver_kept", wraps=send.deliver_kept) as deliver):
            fcntl.flock(owner, fcntl.LOCK_EX)
            self.assertEqual(self.send("--to", address, "--text", "Reply").outcome, "kept")
            self.session("original", "verify")
            _ = self.drain()
            (self.root / "sessions/original.json").unlink()
            (self.root / "original.sock").unlink()
            _ = send.drain_release_requests(folder, retries=retries)
            check.assert_not_called()
            deadline = retries[identity]
            self.assertGreater(deadline, send.now().timestamp())
            send.check_reply_timers()
            _ = send.drain_release_requests(folder, retries=retries)
            send.check_reply_timers()
            retries.clear()
            _ = send.release_waiting_batches(retries)
            _ = send.drain_release_requests(folder, retries=retries)
            deliver.assert_called_once_with(identity)
            self.assertEqual(retries[identity], deadline)

    def test_send_wakes_the_worker_after_a_reply_moves_to_the_session_queue(self) -> None:
        address = self.relay_record(42, "verify")
        with (mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")),
              mock.patch.object(review_hold, "start_kept_delivery") as start):
            self.assertEqual(self.send("--to", address, "--text", "Reply").outcome, "kept")
            self.session("original", "verify")
            _ = self.drain()
            self.assertFalse(any((send.STATE / "unresolved-replies").glob("*.jsonl")))
            start.reset_mock()
            with (mock.patch.object(review_hold, "start_reply_timer_check", side_effect=send.check_reply_timers),
                  mock.patch.object(review_hold, "kept_timer_active", return_value=False)):
                self.assertEqual(self.send("--text", "Next send").outcome, "sent")
            start.assert_called_once_with("session:original", timer=True)

    def test_send_wakes_the_worker_when_a_reply_timer_disappears(self) -> None:
        address = self.relay_record(42, "verify")
        with (mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")),
              mock.patch.object(review_hold, "start_reply_timer_check", side_effect=send.check_reply_timers) as check,
              mock.patch.object(review_hold, "start_kept_delivery") as start):
            self.assertEqual(self.send("--to", address, "--text", "Reply").outcome, "kept")
            check.assert_not_called()
            held, = (send.STATE / "unresolved-replies").glob("*.jsonl")
            self.assertEqual(self.send("--text", "First send").outcome, "sent")
            start.assert_not_called()
            timer, = self.root.glob("message-kept-*.timer")
            timer.unlink()
            self.assertEqual(self.send("--text", "Second send").outcome, "sent")
            start.assert_called_once_with(send.RELAY_REPLY_PREFIX + held.stem, timer=True)

    def test_native_reply_notifies_the_reader_of_each_archive_after_lookup_or_transport_failure(self) -> None:
        thread = self.daemon_row("restart")
        address = self.relay_record(os.getpid(), "verify")
        publish_relay_identity(os.getpid(), "verify", send.STATE / "relay_senders", sender_native_id="codex:restart")
        reader = self.staff_rows["id-1"]
        with (mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(send, "sender_stamp", return_value=send.UnavailableSender()),
              mock.patch.object(roster, "roster", return_value=roster.Roster([], [])) as lookup,
              mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.QueueTimedOut(0.5)) as queue,
              mock.patch.object(review_hold, "start_kept_delivery") as start):
            for body in ("Lookup", "Transport"):
                result = self.send("--to", address, "--from", "unknown", "--text", body)
                self.assertEqual(result.outcome, "kept", result.detail)
                self.assertIn("no address for a delivery notice", result.detail)
                lookup.return_value = self.recipient_roster([thread], [])
            queue.assert_called_once()
            self.assertEqual(start.call_count, 2)
        archives = list((send.STATE / "undelivered-replies").glob("*.jsonl"))
        notices = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertEqual(len(notices), 2)
        for archive in archives:
            self.assertEqual(sum(str(archive) in notice["text"] for notice in notices), 1)
        self.assertCountEqual([send.read_queue(path)[0]["text"] for path in archives], ["Lookup", "Transport"])

    def test_worker_start_ends_an_expired_reply_after_a_lost_timer(self) -> None:
        address = self.relay_record(42, "verify")
        at = send.now()
        with (mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")),
              mock.patch.object(review_hold, "arm_kept_timer", return_value=True),
              mock.patch.object(send, "now", return_value=at) as clock,
              mock.patch.object(send, "restore_kept_notices", return_value={}),
              mock.patch.object(review_hold, "start_kept_delivery") as start):
            result = self.send("--to", address, "--from", "survey", "--text", "Lost timer")
            self.assertEqual(result.outcome, "kept", result.detail)
            held, = (send.STATE / "unresolved-replies").glob("*.jsonl")
            self.assertFalse(held.name.startswith("unarmed-"))
            clock.return_value = at + timedelta(minutes=15)
            _ = send.release_waiting_batches({})
            _ = send.release_waiting_batches({})
            start.assert_called_once_with("session:survey")
        self.assertFalse(held.exists())
        self.assertTrue((send.STATE / "undelivered-replies" / held.name).exists())
        notice, = send.read_queue(send.queue_for("session:survey"))
        self.assertIn("Lost timer", notice["text"])

    def check_socket_reply_without_notice(self, address: str) -> None:
        reader = self.staff_rows["id-1"]
        with (mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(send, "sender_stamp", return_value=send.UnavailableSender()),
              mock.patch.object(review_hold, "start_kept_delivery") as start,
              redirect_stdout(io.StringIO()) as output):
            code = send.main(["--here", "--to", address, "--from", "unknown", "--text", "Full reply."])
        self.assertEqual(code, 0, output.getvalue())
        self.assertTrue(output.getvalue().startswith("KEPT:"), output.getvalue())
        start.assert_called_once_with(reader.id)
        self.assertFalse(any((send.STATE / "unresolved-replies").glob("*.jsonl")))
        archive, = (send.STATE / "undelivered-replies").glob("*.jsonl")
        self.assertEqual(send.read_queue(archive)[0]["text"], "Full reply.")
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertIn(str(archive), notice["text"])

    def test_confirmed_relay_miss_with_a_conversation_requires_a_notice_address(self) -> None:
        self.session("original", "verify")
        address = self.relay_record(os.getpid(), "verify", stale=True)
        self.outcome = send.ConfirmedSocketMiss("queued", "ENOENT")
        offline = send.SessionIdWithoutLiveRecipient(send.ConversationRecipient(send.machine(), "original"))
        with mock.patch.object(send, "_ordinary_claude_delivery_plan", return_value=offline) as replacement:
            self.check_socket_reply_without_notice(address)
        replacement.assert_called_once()
        self.assertEqual([item.to for item in self.relayed], [address])

    def test_socket_reply_to_an_offline_session_requires_a_notice_address(self) -> None:
        self.session("original", "verify")
        offline = send.SessionIdWithoutLiveRecipient(send.ConversationRecipient(send.machine(), "original"))
        with mock.patch.object(send, "relay_plan", return_value=offline) as plan:
            self.check_socket_reply_without_notice(f"uds:{self.root / 'original.sock'}")
        plan.assert_called_once()
        self.assertFalse(self.relayed)

    def test_reply_without_a_notice_address_archives_the_body_and_tells_the_reader(self) -> None:
        self.check_socket_reply_without_notice(self.relay_record(42, "verify"))

    def test_old_and_new_senders_retry_after_an_acceptance_clears(self) -> None:
        self.session("id-1", "recipient")
        base = send.STATE / "keys.json"
        changes = send.STATE / "keys.changes"
        _ = self.enterContext(mock.patch.object(review_hold, "LARGE_KEY_FILE", 512))

        # Row 1a reads both files and writes the full snapshot under the same lock.
        def save_snapshot(records: review_hold.MessageKeyRecords, directory: Path) -> None:
            review_hold.write_message_keys(directory, dict(records))

        for old_sends, field in ((True, "once_accepted"), (False, "notice_failures"), (False, "delay_notice_attempted")):
            with self.subTest(old_sends=old_sends, field=field):
                key = f"install-{field}"
                records: dict[str, object] = {key: {"last": {}, "once_accepted": True},
                                             "padding": {"last": {"p": "x" * 1024}}}
                review_hold.write_message_keys(send.STATE, records)
                review_hold.prepare_message_keys(send.STATE, send.now())
                if old_sends:
                    with send.key_states(require_readable=True) as states:
                        del states[key]["once_accepted"]
                else:
                    with send.key_states(require_readable=True) as states:
                        if field == "notice_failures":
                            states[key]["notice_failures"] = 1
                        else:
                            states[key]["delay_notice_attempted"] = True
                self.assertTrue(changes.exists())
                stored = cast(send.KeyStates, json.loads(base.read_bytes()))
                self.assertTrue(stored[key].get("once_accepted"))
                if not old_sends:
                    with (mock.patch.object(review_hold.MessageKeyRecords, "save", save_snapshot),
                          send.key_states(require_readable=True) as old):
                        del old[key]["once_accepted"]
                        old["unrelated"] = {"last": {}}
                    self.assertFalse(changes.exists())
                    review_hold.prepare_message_keys(send.STATE, send.now())
                with ExitStack() as stack:
                    if old_sends:
                        _ = stack.enter_context(mock.patch.object(review_hold.MessageKeyRecords, "save", save_snapshot))
                    result = send.send(local_options([
                        "--to", "session:id-1", "--from", "test", "--text", key, "--key", key, "--once-per-key",
                    ]))
                self.assertEqual(result.outcome, "sent", result.detail)
                self.assertIn(key, [message.text for message in self.relayed])
                self.assertEqual(changes.exists(), not old_sends)
                self.assertTrue(send.once_accepted(key))

    def test_a_damaged_key_line_stops_no_send_and_gives_one_notice(self) -> None:
        self.session("id-1", "recipient")
        _ = self.enterContext(mock.patch.object(review_hold, "LARGE_KEY_FILE", 512))
        wake = self.enterContext(mock.patch.object(review_hold, "request_kept_delivery", return_value=True))
        review_hold.write_message_keys(send.STATE, {"padding": {"last": {"p": "x" * 1024}}})
        review_hold.prepare_message_keys(send.STATE, send.now())
        _ = (send.STATE / "keys.changes").write_bytes(b"broken\n")
        for key in ("first", "second", "third"):
            self.assertEqual(self.send("--to", "session:id-1", "--from", "test", "--text", key, "--key", key).outcome, "sent")
        self.assertEqual([message.text for message in self.relayed], ["first", "second", "third"])
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(send.PENDING_READER)))
        damaged, = send.STATE.glob(review_hold.DAMAGED_KEYS + "*")
        self.assertIn(str(damaged), notice["text"])
        self.assertEqual(damaged.read_bytes(), b"broken\n")
        wake.assert_called_once_with(send.PENDING_READER)

    def test_a_failed_damage_notice_waits_for_the_next_send(self) -> None:
        self.session("id-1", "recipient")
        _ = self.enterContext(mock.patch.object(review_hold, "request_kept_delivery", return_value=True))
        damaged = send.STATE / review_hold.DAMAGED_KEYS
        damaged.parent.mkdir(parents=True, exist_ok=True)
        _ = damaged.write_bytes(b"broken\n")
        with (mock.patch.object(send, "save_failed_message", side_effect=OSError("no space")),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(self.send("--to", "session:id-1", "--from", "test", "--text", "first").outcome, "sent")
        self.assertIn("no space", errors.getvalue())
        self.assertTrue(damaged.exists())
        self.assertEqual(self.send("--to", "session:id-1", "--from", "test", "--text", "second").outcome, "sent")
        self.assertFalse(damaged.exists())
        _ = damaged.write_bytes(b"broken\n")
        self.assertEqual(self.send("--to", "session:id-1", "--from", "test", "--text", "third").outcome, "sent")
        self.assertEqual(len(send.read_queue(send.queue_path(send.staff_queue_key(send.PENDING_READER)))), 1)

    def test_expired_reply_allows_a_resend_with_the_same_once_key(self) -> None:
        address = self.relay_record(42, "verify")
        key = "retry-expired-reply"
        args = ("--to", address, "--from", "survey", "--text", "Reply", "--key", key, "--once-per-key")
        at = send.now()
        with (mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")),
              mock.patch.object(send, "now", return_value=at) as clock,
              mock.patch.object(review_hold, "start_kept_delivery")):
            self.assertEqual(self.send(*args).outcome, "kept")
            self.assertEqual(self.send(*args).outcome, "skipped")
            held, = (send.STATE / "unresolved-replies").glob("*.jsonl")
            clock.return_value = at + timedelta(minutes=15)
            send.release_kept(staff.StaffId(send.RELAY_REPLY_PREFIX + held.stem), {})
            self.assertFalse(send.once_accepted(key))
            self.assertEqual(self.send(*args).outcome, "kept")
            retry, = (send.STATE / "unresolved-replies").glob("*.jsonl")
            self.assertNotEqual(retry, held)

    def test_expired_reply_releases_its_original_key_after_a_mailbox_change(self) -> None:
        address = self.relay_record(42, "verify")
        key = "reply-once"
        at = send.now()
        with (mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")),
              mock.patch.object(send, "now", return_value=at) as clock,
              mock.patch.object(review_hold, "start_kept_delivery")):
            result = self.send("--to", address, "--from", "survey", "--text", "Reply", "--key", key, "--once-per-key")
            self.assertEqual(result.outcome, "kept", result.detail)
            self.assertTrue(send.once_accepted(key))
            self.session("original", "verify")
            _ = self.drain()
            row, = send.read_queue(send.queue_for("session:original"))
            self.assertEqual(row["to"], "session:original")
            self.assertEqual(row.get("review_recipient"), address)
            self.assertIn(address, send.read_key_states()[key]["last"])
            clock.return_value = at + timedelta(minutes=15)
            self.assertEqual(send.deliver_kept(staff.StaffId("session:original")), 0)
            self.assertFalse(send.once_accepted(key))
            self.assertNotIn(key, send.read_key_states())
            notice, = send.read_queue(send.queue_for("session:survey"))
            self.assertIn("15-minute reply limit", notice["text"])

    def test_release_start_recovers_a_reply_after_the_request_write_fails(self) -> None:
        _ = self.enterContext(mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")))
        address = self.relay_record(42, "verify")
        with (mock.patch.object(review_hold, "arm_kept_timer", return_value=False),
              mock.patch.object(review_hold, "write_text_atomic", side_effect=OSError("request unavailable")),
              redirect_stderr(io.StringIO()) as errors):
            result = self.send("--to", address, "--from", "survey", "--text", "reply")
        self.assertEqual(result.outcome, "kept", result.detail)
        self.assertIn("request unavailable", errors.getvalue())
        self.session("original", "verify")
        with mock.patch.object(review_hold, "start_kept_delivery"):
            _ = send.release_waiting_batches({})
        self.assertEqual([m.text for m in self.relayed], ["reply"])
        self.assertFalse(any((send.STATE / "unresolved-replies").glob("*.jsonl")))

    def test_failed_replacement_keeps_a_reply_until_the_deadline_after_refusals(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "delivery_copy_limit=3")
        self.session("original", "verify")
        address = f"uds:{self.root / 'original.sock'}"
        self.outcome = send.ConfirmedSocketMiss("queued", "ECONNREFUSED")
        failure = send.ClaudeRoutingFailed(unit_lookup.SocketUnavailable("replacement unavailable"))
        with (mock.patch.object(send, "_ordinary_claude_delivery_plan", return_value=failure),
              mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")),
              mock.patch.object(review_hold, "start_kept_delivery")):
            result = self.send("--to", address, "--from", "survey", "--text", "Full reply.")
        self.assertEqual(result.outcome, "kept", result.detail)
        self.assertEqual(self.log()[-1]["outcome"], "kept")
        owner = staff.StaffId("session:original")
        row, = send.read_queue(send.queue_for(owner))
        self.assertTrue(row.get("socket_reply"))
        with (mock.patch.object(send, "send_kept", return_value=send.Result("failed", "refused")) as attempt,
              mock.patch.object(review_hold, "start_kept_delivery") as start):
            self.assertEqual([send.deliver_kept(owner) for _ in range(4)], [3] * 4)
            self.assertEqual(send.delivery_copies([send.kept_attempt_key(row)], owner), 0)
            with mock.patch.object(send, "now", return_value=send.now() + timedelta(minutes=16)):
                self.assertEqual(send.deliver_kept(owner), 0)
            self.assertEqual(attempt.call_count, 4)
            start.assert_called_once_with("session:survey")
        self.assertFalse(send.read_queue(send.queue_for(owner)))
        notice, = send.read_queue(send.queue_for("session:survey"))
        self.assertIn("Full reply.", notice["text"])
        archive, = (send.STATE / "undelivered-replies").glob("*.jsonl")
        self.assertEqual(send.read_queue(archive)[0]["text"], "Full reply.")

    def test_a_recipient_that_exits_after_the_queue_decision_keeps_its_session_key(self) -> None:
        _ = self.enterContext(mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")))
        self.session("recipient", "Recipient")
        address = f"uds:{self.root / 'recipient.sock'}"
        self.outcome = send.Result("queued", "relay timed out")
        enqueue = send.enqueue
        def leave(message: send.Message, reason: str, at: datetime, *,
                  recipient: send.StableRecipient | send.TransportQueueOwner = send.TRANSPORT_QUEUE_OWNER,
                  order: send.QueueOrder | send.LegacyQueueOrder = send.LEGACY_QUEUE_ORDER,
                  membership: staff.StaffSnapshot | None = None,
                  mailbox: send.ClaudeMailbox | send.NoRelayReplyMailbox = send.NO_RELAY_REPLY_MAILBOX,
                  generation: session_staff.ProvedProcessGeneration | send.NoQueuedProcessGeneration = send.NO_QUEUED_PROCESS_GENERATION,
                  kept_after_busy: bool = False, after_stop: bool = False, attempted: bool = False,
                  initial_receipt: send.RelayTranscriptReceipt | None = None) -> None:
            self.assertIsNone(initial_receipt)
            self.assertEqual(message.to, "session:recipient")
            (self.root / "sessions/recipient.json").unlink()
            enqueue(message, reason, at, recipient=recipient, order=order, membership=membership, mailbox=mailbox,
                    generation=generation, kept_after_busy=kept_after_busy, after_stop=after_stop, attempted=attempted)
        with mock.patch.object(send, "enqueue", leave):
            result = send.send(local_options(["--to", address, "--from", "survey", "--text", "reply"]))
        self.assertEqual(result.outcome, "queued")
        self.assertEqual([path.name for path in (self.root / "queue").iterdir()], ["session-recipient.jsonl"])
        self.assertEqual(send.read_queue(send.queue_path("session-recipient"))[0]["text"], "reply")

    def test_enqueue_rejects_an_unregistered_raw_socket_at_the_queue_boundary(self) -> None:
        address = self.relay_record(42, "verify")
        with self.assertRaisesRegex(ValueError, "dead socket.*verify.*message not queued"):
            send.enqueue(send.Message(address, "survey", "reply", "reply", None), "failed", send.now())
        self.assertFalse((self.root / "queue").exists())

    def test_a_registered_socket_that_dies_during_relay_queues_for_its_conversation(self) -> None:
        _ = self.enterContext(mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("survey")))
        self.session("recipient", "Recipient")
        address = f"uds:{self.root / 'recipient.sock'}"
        def relay(message: send.Message, timeout: float) -> send.Result:
            del message, timeout
            (self.root / "sessions/recipient.json").unlink()
            return send.ConfirmedSocketMiss("queued", "ENOENT")
        with mock.patch.object(send, "relay", relay):
            result = send.send(local_options(["--to", address, "--from", "survey", "--text", "reply"]))
        self.assertIsInstance(result, send.ConfirmedSocketMiss)
        self.assertEqual(result.outcome, "queued")
        self.assertIn("ENOENT", result.detail)
        self.assertEqual([path.name for path in (self.root / "queue").iterdir()], ["session-recipient.jsonl"])

    def test_socket_drain_delivers_young_replies_with_their_original_times(self) -> None:
        self.session("verify-session", "verify")
        at = send.now() - timedelta(hours=1)
        known = self.socket_queue(self.relay_record(42, "verify"), (at, "record reply"), conversation="verify-session")
        legacy = self.socket_queue(f"uds:{self.root / 'cc-socks/43.sock'}", (at, "legacy reply"), name="verify", conversation="verify-session")
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(send.main(["drain-sockets"]), 0)
        self.assertEqual([message.text for message in self.relayed],
            [f"Stuck message from {at.isoformat()}:\nrecord reply", f"Stuck message from {at.isoformat()}:\nlegacy reply"])
        self.assertTrue(all(message.to == f"uds:{self.root / 'verify-session.sock'}" for message in self.relayed))
        self.assertEqual(output.getvalue().count("SENT: stuck reply"), 2)
        self.assertFalse(known.exists())
        self.assertFalse(legacy.exists())
        self.assertEqual(self.drain(), (0, []))
        self.assertEqual(len(self.relayed), 2)

    def test_socket_drain_retains_a_legacy_reply_with_only_a_recipient_name(self) -> None:
        self.session("verify-session", "verify")
        address = self.relay_record(42, "verify")
        path = self.socket_queue(address, (send.now(), "private body"), name="verify")
        original = path.read_bytes()
        code, lines = self.drain()
        self.assertEqual(code, 3)
        self.assertEqual(lines, [f"unresolved socket queue {path}: recipient identity is missing; left in place"])
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.relayed, [])

    def test_socket_drain_archives_old_files_and_reports_their_count_and_date_range(self) -> None:
        at = send.now()
        oldest, newest = at - timedelta(days=3), at - timedelta(hours=24)
        first = self.socket_queue("uds:/fixture/cc-socks/42.sock", (oldest, "old reply"), conversation="earlier")
        second = self.socket_queue("uds:/fixture/cc-socks/43.sock", (newest, "another old reply"), conversation="later")
        originals = {path.name: path.read_bytes() for path in (first, second)}
        with mock.patch.object(send, "now", return_value=at):
            code, lines = self.drain()
        self.assertEqual(code, 0)
        self.assertEqual(lines, [f"archiving 2 socket queue files: oldest {oldest.isoformat()}, newest {newest.isoformat()}"])
        self.assertEqual({path.name: path.read_bytes() for path in (self.root / "socket-queue-archive").iterdir()}, originals)
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())
        self.assertEqual(self.drain(), (0, []))

    def test_socket_drain_archives_an_expired_reply_beside_an_ambiguous_row(self) -> None:
        self.session("verify-session", "verify")
        at = send.now()
        age = at - timedelta(hours=25)
        address = self.relay_record(42, "verify")
        path = self.socket_queue(address, (age, "Expired proved reply"), conversation="verify-session")
        proved = path.read_bytes()
        ambiguous = {**send.read_queue(path)[0], "stable_recipient": "", "text": "Expired ambiguous reply"}
        ambiguous_bytes = (" " + json.dumps(ambiguous) + " \r\n").encode()
        with path.open("ab") as queue:
            _ = queue.write(ambiguous_bytes)
        with mock.patch.object(send, "now", return_value=at):
            code, lines = self.drain()
        self.assertEqual(code, 3)
        self.assertTrue(any("archived expired reply" in line for line in lines), lines)
        self.assertEqual(path.read_bytes(), ambiguous_bytes)
        self.assertEqual([item.read_bytes() for item in (self.root / "socket-queue-archive").iterdir()], [proved])
        self.assertEqual(self.relayed, [])

    def test_socket_drain_recovers_an_attempt_after_archiving_an_earlier_row(self) -> None:
        self.session("verify-session", "verify")
        at = send.now()
        path = self.socket_queue(self.relay_record(42, "verify"), (at - timedelta(hours=25), "Expired"),
                                 (at, "Recent"), conversation="verify-session")
        with mock.patch.object(send, "now", return_value=at):
            with interrupt_replacement(path, skip=1), self.assertRaises(KeyboardInterrupt):
                _ = self.drain()
            self.assertEqual([row["text"] for row in send.read_queue(path)], ["Recent"])
            self.assertEqual(self.drain()[0], 3)
        self.assertFalse(path.exists())
        self.assertEqual(self.relayed, [])
        self.assertCountEqual([row["text"] for item in (self.root / "socket-queue-archive").iterdir()
                               for row in send.read_queue(item)], ["Expired", "Recent"])

    def test_socket_recovery_and_daily_counts_ignore_kept_events(self) -> None:
        at = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
        sent = {"time": at.isoformat(), "key": "socket-recovery:sent", "outcome": "sent",
                "via": "relay", "postmaster": "stale"}
        pending = "socket-recovery:pending"
        rows = [sent, {**sent, "kept_event": "removed", "outcome": "skipped"},
                {**sent, "kept_event": "delivered", "key": pending}]
        _ = (self.root / "log.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
        _ = (self.root / "socket-recovery-attempts.jsonl").write_text(json.dumps({"key": pending}) + "\n")
        self.assertEqual(send.socket_reply_outcomes(), {
            sent["key"]: send.SocketReplyOutcome.SENT, pending: send.SocketReplyOutcome.UNCONFIRMED})
        with mock.patch.object(postmaster.time, "time", return_value=at.timestamp()), redirect_stdout(io.StringIO()) as output:
            _ = postmaster.status(self.root)
        self.assertIn("today: via relay=1; postmaster stale=1", output.getvalue().splitlines())

    def test_socket_recovery_reads_a_failed_result_after_a_short_write(self) -> None:
        at = send.now()
        write = os.write
        expected: list[tuple[str | None, str, str]] = []
        for order in ("after", "during"):
            key = f"socket-recovery:{order}"
            send.append_record(self.root / "socket-recovery-attempts.jsonl",
                               send.SocketRecoveryAttempt(key=key, time=at.isoformat()), durable=True)
            message = send.Message("recipient", "fixture", "Reply", "Try again.", key)
            result = send.Result("failed", "Relay unavailable.")
            first = True

            def short_write(descriptor: int, data: bytes) -> int:
                nonlocal first
                if not first:
                    return write(descriptor, data)
                first = False
                count = write(descriptor, data[:7])
                if order == "during":
                    send.log(message, result, at)
                return count

            with mock.patch.object(os, "write", new=short_write), redirect_stderr(io.StringIO()):
                send.log_release_wait("recipient", None, "Request", None, inbox_ns=time.time_ns())
            if order == "after":
                send.log(message, result, at)
            self.assertEqual(send.socket_reply_outcomes()[key], send.SocketReplyOutcome.FAILED)
            expected.extend([(None, "Release inbox wait", "measured"), (key, message.text, "failed")])
            rows: list[tuple[object, object, object]] = []
            for line in (self.root / "log.jsonl").read_text().splitlines(keepends=True):
                self.assertTrue(line.endswith("\n"))
                try:
                    value = cast(object, json.loads(line))
                except json.JSONDecodeError:
                    # Only overlapping writes can leave fragments before the complete rows.
                    self.assertEqual(order, "during")
                    self.assertIsNone(send.loads(line))
                    continue
                self.assertIsInstance(value, dict)
                row = send.as_dict(value)
                rows.append((row["key"], row["summary"], row["outcome"]))
            self.assertCountEqual(rows, expected)

    def test_an_interrupted_socket_drain_retries_without_duplicate_or_lost_messages(self) -> None:
        self.session("verify-session", "verify")
        at = send.now()
        path = self.socket_queue(self.relay_record(42, "verify"), (at, "reply one"), (at, "reply two"), conversation="verify-session")
        with interrupt_replacement(path, skip=1), self.assertRaises(KeyboardInterrupt):
            _ = self.drain()
        self.assertTrue(path.exists())
        self.assertEqual(len(send.read_queue(path)), 2)
        self.assertEqual(len(self.relayed), 1)
        self.assertEqual(self.drain()[0], 0)
        self.assertEqual([message.text for message in self.relayed],
                         [f"Stuck message from {at.isoformat()}:\nreply one", f"Stuck message from {at.isoformat()}:\nreply two"])
        self.assertFalse(path.exists())
        self.assertEqual(self.drain(), (0, []))
        self.assertEqual(len(self.relayed), 2)

    def test_a_socket_reply_stopped_before_its_receipt_is_archived_without_resending(self) -> None:
        self.session("verify-session", "verify")
        at = send.now()
        path = self.socket_queue(self.relay_record(42, "verify"), (at, "reply"), conversation="verify-session")
        with mock.patch.object(send, "log", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            _ = self.drain()
        self.assertEqual(len(self.relayed), 1)
        self.assertFalse((self.root / "log.jsonl").exists())
        attempts = (self.root / "socket-recovery-attempts.jsonl").read_text().splitlines()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(send.as_dict(send.loads(attempts[0]))["key"], send.read_queue(path)[0].get("socket_recovery"))
        code, lines = self.drain()
        self.assertEqual(code, 3)
        self.assertEqual(lines, [f"UNCONFIRMED: stuck reply from {at.isoformat()} to verify may have arrived;"
                                 + " archived, not resent"])
        archived = list((self.root / "socket-queue-archive").glob("*.jsonl"))
        self.assertEqual(len(archived), 1)
        self.assertEqual(send.read_queue(archived[0])[0]["text"], "reply")
        self.assertFalse(path.exists())
        self.assertEqual(self.drain(), (0, []))
        self.assertEqual(len(self.relayed), 1)

    def test_an_interrupted_uncertain_archive_checkpoint_keeps_other_replies_without_copying_the_archive(self) -> None:
        self.session("verify-session", "verify")
        at = send.now()
        path = self.socket_queue(self.relay_record(42, "verify"), (at, "uncertain"), (at, "not attempted"), conversation="verify-session")
        with mock.patch.object(send, "log", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            _ = self.drain()
        with interrupt_replacement(path), self.assertRaises(KeyboardInterrupt):
            _ = self.drain()
        self.assertEqual(len(send.read_queue(path)), 2)
        self.assertEqual(self.drain()[0], 3)
        self.assertEqual([message.text for message in self.relayed],
                         [f"Stuck message from {at.isoformat()}:\nuncertain",
                          f"Stuck message from {at.isoformat()}:\nnot attempted"])
        archived = list((self.root / "socket-queue-archive").glob("*.jsonl"))
        self.assertEqual(len(archived), 1)
        self.assertEqual(send.read_queue(archived[0])[0]["text"], "uncertain")
        self.assertFalse(path.exists())
        self.assertEqual(self.drain(), (0, []))

    def test_an_unconfirmed_reply_is_reported_before_its_queue_checkpoint_completes(self) -> None:
        self.session("verify-session", "verify")
        at = send.now()
        path = self.socket_queue(self.relay_record(42, "verify"), (at, "uncertain"), (at, "next reply"), conversation="verify-session")
        with mock.patch.object(send, "log", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            _ = self.drain()
        output = io.StringIO()
        with redirect_stdout(output), interrupt_replacement(path, after=True), self.assertRaises(KeyboardInterrupt):
            _ = send.main(["drain-sockets"])
        self.assertEqual(output.getvalue(), f"UNCONFIRMED: stuck reply from {at.isoformat()} to verify may have arrived;"
                         + " archived, not resent\n")
        self.assertEqual([entry["text"] for entry in send.read_queue(path)], ["next reply"])
        self.assertEqual(len(list((self.root / "socket-queue-archive").glob("*.jsonl"))), 1)
        self.assertEqual(len(self.relayed), 1)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(send.main(["drain-sockets"]), 0)
        self.assertEqual(output.getvalue(), f"SENT: stuck reply from {at.isoformat()} to verify\n")
        self.assertEqual([message.text for message in self.relayed],
                         [f"Stuck message from {at.isoformat()}:\nuncertain",
                          f"Stuck message from {at.isoformat()}:\nnext reply"])
        self.assertEqual(self.drain(), (0, []))

    def test_a_sent_reply_is_reported_before_its_queue_checkpoint_completes(self) -> None:
        self.session("verify-session", "verify")
        at = send.now()
        path = self.socket_queue(self.relay_record(42, "verify"), (at, "reply one"), (at, "reply two"), conversation="verify-session")
        output = io.StringIO()
        with redirect_stdout(output), interrupt_replacement(path, after=True, skip=1), \
                self.assertRaises(KeyboardInterrupt):
            _ = send.main(["drain-sockets"])
        self.assertEqual(output.getvalue(), f"SENT: stuck reply from {at.isoformat()} to verify\n")
        self.assertEqual([entry["text"] for entry in send.read_queue(path)], ["reply two"])
        self.assertEqual(self.drain(), (0, [f"SENT: stuck reply from {at.isoformat()} to verify"]))
        self.assertEqual(len(self.relayed), 2)
        self.assertEqual(self.drain(), (0, []))

    def test_an_archive_summary_is_reported_before_any_old_file_is_moved(self) -> None:
        at = send.now()
        oldest, newest = at - timedelta(days=3), at - timedelta(hours=24)
        first = self.socket_queue("uds:/fixture/cc-socks/42.sock", (oldest, "old reply"), conversation="earlier")
        second = self.socket_queue("uds:/fixture/cc-socks/43.sock", (newest, "next old reply"), conversation="later")
        output = io.StringIO()
        with redirect_stdout(output), mock.patch.object(send, "now", return_value=at), \
                interrupt_replacement(self.root / "socket-queue-archive" / first.name, after=True), \
                self.assertRaises(KeyboardInterrupt):
            _ = send.main(["drain-sockets"])
        self.assertEqual(output.getvalue(), f"archiving 2 socket queue files: oldest {oldest.isoformat()},"
                         + f" newest {newest.isoformat()}\n")
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())
        with mock.patch.object(send, "now", return_value=at):
            self.assertEqual(self.drain(), (0, [f"archiving 1 socket queue files: oldest {newest.isoformat()},"
                                               + f" newest {newest.isoformat()}"]))
        self.assertEqual(len(list((self.root / "socket-queue-archive").iterdir())), 2)
        self.assertEqual(self.drain(), (0, []))
        self.assertEqual(self.relayed, [])

    def test_a_socket_recovery_attempt_and_receipt_count_as_one_message_result(self) -> None:
        self.session("verify-session", "verify")
        _ = self.socket_queue(self.relay_record(42, "verify"), (send.now(), "reply"), conversation="verify-session")
        self.assertEqual(self.drain()[0], 0)
        attempts = (self.root / "socket-recovery-attempts.jsonl").read_text().splitlines()
        self.assertEqual(len(attempts), 1)
        identity = send.as_dict(send.loads(attempts[0]))["key"]
        self.assertEqual([(entry["key"], entry["outcome"]) for entry in self.log()], [(identity, "sent")])
        self.assertEqual(len(self.relayed), 1)

    def test_an_unfinished_retry_is_uncertain_even_when_its_time_matches_the_failed_attempt(self) -> None:
        self.session("verify-session", "verify")
        at = send.now()
        path = self.socket_queue(self.relay_record(42, "verify"), (at, "reply"), conversation="verify-session")
        with mock.patch.object(send, "now", return_value=at):
            self.outcome = send.Result("queued", "relay unavailable")
            self.assertEqual(self.drain()[0], 3)
            self.outcome = send.Result("sent", "ok")
            with mock.patch.object(send, "log", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                _ = self.drain()
        code, lines = self.drain()
        self.assertEqual(code, 3)
        self.assertEqual(lines, [f"UNCONFIRMED: stuck reply from {at.isoformat()} to verify may have arrived;"
                                 + " archived, not resent"])
        self.assertFalse(path.exists())
        self.assertEqual(len(self.relayed), 2)
        self.assertEqual([entry["outcome"] for entry in self.log()], ["queued"])
        self.assertEqual(self.drain(), (0, []))

    def test_an_interrupted_attempt_write_does_not_start_delivery(self) -> None:
        self.session("verify-session", "verify")
        path = self.socket_queue(self.relay_record(42, "verify"), (send.now(), "reply"), conversation="verify-session")
        with mock.patch.object(os, "fsync", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            _ = self.drain()
        self.assertEqual(self.relayed, [])
        self.assertEqual(self.drain()[0], 3)
        self.assertFalse(path.exists())
        self.assertEqual(self.relayed, [])

    def test_an_unreadable_socket_queue_does_not_stop_the_next_files_delivery(self) -> None:
        self.session("verify-session", "verify")
        first = self.socket_queue(self.relay_record(42, "verify"), (send.now(), "unreadable"), conversation="verify-session")
        _ = first.write_bytes(b"\xff\xfe\n")
        second = self.socket_queue(self.relay_record(43, "verify"), (send.now(), "deliverable"), conversation="verify-session")
        code, lines = self.drain()
        self.assertEqual(code, 3)
        self.assertTrue(any(line.startswith(f"unresolved socket queue {first}: unreadable (")
                            and line.endswith("); left in place") for line in lines))
        self.assertEqual(first.read_bytes(), b"\xff\xfe\n")
        self.assertFalse(second.exists())
        self.assertEqual(len(self.relayed), 1)
        self.assertTrue(self.relayed[0].text.endswith("\ndeliverable"))

    def test_socket_drain_leaves_unresolved_files_in_place_and_names_each_file(self) -> None:
        at = send.now()
        paths = [self.socket_queue(self.relay_record(42, "verify"), (at, "known but offline")),
                 self.socket_queue("uds:/fixture/cc-socks/43.sock", (at, "unknown"))]
        before = [path.read_bytes() for path in paths]
        for _ in range(2):
            code, lines = self.drain()
            self.assertEqual(code, 3)
            for path in paths:
                self.assertTrue(any(str(path) in line for line in lines))
            self.assertEqual([path.read_bytes() for path in paths], before)

    def test_legacy_socket_drain_archives_and_notifies_once_at_the_copy_limit(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "delivery_copy_limit=3")
        self.session("verify-session", "verify")
        path = self.socket_queue(self.relay_record(42, "verify"), (send.now(), "Reply text"), conversation="verify-session")
        _ = path.write_text(json.dumps({**json.loads(path.read_text()), "sender_native_id": "session:survey"}) + "\n")
        self.outcome = send.UncertainRelayDelivery("failed", "no receipt")
        with mock.patch.object(review_hold, "start_kept_delivery") as start:
            for _ in range(2):
                self.assertEqual(self.drain()[0], 0)
                self.assertTrue(path.exists())
                start.assert_not_called()
            self.assertEqual(self.drain()[0], 0)
            self.assertFalse(path.exists())
            self.assertEqual(self.drain(), (0, []))
            start.assert_called_once_with("session:survey")
        self.assertEqual(len(self.relayed), 3)
        archive, = (self.root / "socket-queue-archive").glob("*.jsonl")
        self.assertEqual(send.read_queue(archive)[0]["text"], "Reply text")
        notice, = send.read_queue(send.queue_for("session:survey"))
        self.assertIn("Reply text", notice["text"])

    def test_socket_drain_logs_kept_when_the_replacement_plan_fails(self) -> None:
        self.session("verify-session", "verify")
        path = self.socket_queue(self.relay_record(42, "verify"), (send.now(), "reply"), conversation="verify-session")
        self.outcome = send.ConfirmedSocketMiss("queued", "ECONNREFUSED")
        failure = send.ClaudeRoutingFailed(unit_lookup.SocketUnavailable("replacement unavailable"))
        with mock.patch.object(send, "_ordinary_claude_delivery_plan", return_value=failure) as replacement:
            code, lines = self.drain()
            replacement.assert_called_once()
        self.assertEqual(code, 3)
        self.assertIn("replacement unavailable", lines[0])
        self.assertEqual([row["text"] for row in send.read_queue(path)], ["reply"])
        self.assertEqual([row["outcome"] for row in self.log()], ["kept"])
        self.outcome = send.Result("sent", "ok")
        self.assertEqual(self.drain()[0], 0)
        self.assertFalse(path.exists())
        self.assertEqual([row["outcome"] for row in self.log()], ["kept", "sent"])

    def test_socket_drain_retries_a_failed_delivery_without_an_extra_queued_copy(self) -> None:
        self.session("verify-session", "verify")
        path = self.socket_queue(self.relay_record(42, "verify"), (send.now(), "reply"), conversation="verify-session")
        self.outcome = send.Result("queued", "relay unavailable")
        code, lines = self.drain()
        self.assertEqual(code, 3)
        self.assertIn("relay unavailable", lines[0])
        self.assertTrue(path.exists())
        self.assertEqual(list((self.root / "queue").iterdir()), [path])
        self.assertEqual([entry["outcome"] for entry in self.log()], ["queued"])
        self.outcome = send.Result("sent", "ok")
        self.assertEqual(self.drain()[0], 0)
        self.assertFalse(path.exists())
        self.assertEqual(len(self.relayed), 2)
        self.assertEqual([entry["outcome"] for entry in self.log()], ["queued", "sent"])
        self.assertEqual(len((self.root / "socket-recovery-attempts.jsonl").read_text().splitlines()), 2)
        self.assertEqual(self.drain(), (0, []))
        self.assertEqual(len(self.relayed), 2)

    def test_live_session_id_relays_to_its_socket_and_logs_the_requested_address(self) -> None:
        self.session("id-1", "recipient")

        result = send.send(local_options([
            "--to", "session:id-1", "--from", "test", "--text", "hello by id",
        ]))

        self.assertEqual(result, send.Result("sent", "ok"))
        self.assertEqual(len(self.relayed), 1)
        self.assertEqual(self.relayed[0].to, f"uds:{self.root / 'id-1.sock'}")
        self.assertEqual(self.relayed[0].text, "hello by id")
        self.assertEqual(self.log()[0]["to"], "session:id-1")

    def test_session_id_without_a_live_session_queues_without_relaying(self) -> None:
        result = send.send(local_options([
            "--to", "session:gone", "--from", "test", "--text", "wait for me",
        ]))

        self.assertEqual(result.outcome, "queued")
        self.assertEqual(result.detail, "no live session answers to session:gone, so it is kept under that name")
        self.assertEqual(self.relayed, [])
        self.session("gone", "returned")
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "gone"}):
            self.assertIn("wait for me", send.pending(None))
            self.assertEqual(send.pending(None), "")
        self.session("unowned", "registry-only")
        self.staff_rows.clear()
        targets: tuple[str | send.CodexQueueOwner | None, ...] = (
            "session:unowned", f"uds:{self.root / 'unowned.sock'}", None, send.CodexQueueOwner("unowned"))
        for target in targets:
            with self.subTest(target=target):
                send.enqueue(send.Message("session:unowned", "fixture", "", "Native queue body", None),
                             "unavailable", send.now())
                with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "unowned"}):
                    self.assertEqual(send.pending(target).count("Native queue body"), 1)
                    self.assertEqual(send.pending(target), "")

    def test_incomplete_roster_checks_the_peer_only_for_the_same_member(self) -> None:
        member = self.staff_rows["recipient"]
        observed = roster.Roster([], ["The local roster is incomplete."])
        entry = replace(self.claude_row("recipient", "Other name"), machine="mac",
                        session=roster.ClaudeSession("recipient"))
        with mock.patch.object(roster, "peer_roster", return_value=roster.Roster([entry], [])) as peer:
            route = send.resolve_recipient(member.name, send.LocalThenPeer(), observed, membership=staff.snapshot())
            self.assertIsInstance(route, send.RemoteDelivery)
            _ = send.resolve_recipient(member.name, send.LocalOnly(), observed, membership=staff.snapshot())
            peer.assert_called_once()

    def test_incomplete_roster_keeps_a_staff_message_until_the_next_session(self) -> None:
        self.staff_member("director-id", "sdlc")
        member = self.staff_rows["director-id"]
        observed = roster.Roster([], ["herdr agents:w2C:p3F: pane evidence is unknown"])
        body = "Check the merge."
        with (mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(roster, "peer_roster", return_value=roster.Roster([], [])) as peer,
              redirect_stdout(io.StringIO()) as output):
            code = send.main(["--to", member.name, "--from", "natemerge", "--text", body])
        self.assertEqual(code, 0, output.getvalue())
        self.assertTrue(output.getvalue().startswith("KEPT: "), output.getvalue())
        peer.assert_called_once()
        self.assertEqual(self.relayed, [])
        owner = send.staff_queue_key(member.id)
        entry, = send.read_queue(send.queue_path(owner))
        self.assertEqual((entry["to"], entry["text"]), (owner, body))
        self.session("next-session", "new registry name")
        self.staff_rows = {str(member.id): replace(member, current_session=staff.StaffId("next-session"))}
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "next-session"}):
            self.assertEqual(send.pending(None).count(body), 1)
            self.assertEqual(send.pending(None), "")

    def test_absent_staff_recipient_keeps_its_queue_until_claude_returns(self) -> None:
        member = self.staff_rows["recipient"]
        route = send.resolve_recipient(member.name, send.LocalOnly(), roster.Roster([], []),
                                       membership=staff.snapshot())
        self.assertIsInstance(route, send.QueuedStaffRecipient)
        output = io.StringIO()
        with redirect_stdout(output):
            code = send.main(["--here", "--to", member.name, "--from", "fixture", "--text", "Keep this message."])
        self.assertEqual(code, 1)
        self.assertEqual(output.getvalue(),
                         "QUEUED: no live Claude or Codex session answers to recipient (recipient), so it is kept for it\n")
        queued = send.queue_path(send.staff_queue_key(member.id))
        self.assertIn("Keep this message.", queued.read_text())
        self.assertEqual({path.name for path in (self.root / "queue").iterdir()}, {queued.name})
        self.assertEqual(self.relayed, [])
        self.session("new-recipient", "different registry label")
        self.staff_rows = {str(member.id): replace(member, current_session=staff.StaffId("new-recipient"))}
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "new-recipient"}):
            self.assertIn("Keep this message.", send.pending(None))
            self.assertEqual(send.pending(None), "")
        result = send.send(local_options(["--to", member.name, "--from", "fixture", "--text", "You have returned."]))
        self.assertEqual(result.outcome, "sent", result.detail)
        self.assertEqual([message.text for message in self.relayed], ["You have returned."])

    def test_a_read_message_does_not_wait_after_the_queue_drain(self) -> None:
        member = self.staff_rows["recipient"]
        owner = send.staff_queue_key(member.id)
        body = "Check the build."
        writers = (("accept_sent", send.accept_sent, ()),
                   ("record_acceptance", send.record_acceptance, ("--recipient-key", str(member.id))))
        for name, writer, extra in writers:
            key = "status:" + name
            args = local_options(["--here", "--to", member.name, "--from", "fixture", "--text", body, "--key", key, *extra])

            def drain_first(*values: object, **options: object) -> object:
                self.assertIn(body, send.pending(owner))
                return cast(Callable[..., object], writer)(*values, **options)

            with (self.subTest(writer=name), mock.patch.object(review_hold, "start_kept_delivery"),
                  mock.patch.object(review_hold, "request_kept_delivery")):
                with mock.patch.object(send, name, side_effect=drain_first) as save:
                    self.assertIn(send.send(args).outcome, ("queued", "kept"))
                    save.assert_called_once()
                self.assertFalse(send.copy_waits(send.read_key_states(), key))
                self.assertNotEqual(send.send(args).detail, send_result.ONE_COPY_WAITS)
                self.assertEqual(send.send(args).detail, send_result.ONE_COPY_WAITS)
                self.assertIn(body, send.pending(owner))

    def test_a_copy_that_arrived_at_the_session_does_not_wait_after_the_read(self) -> None:
        member = self.staff_rows["recipient"]
        owner = send.staff_queue_key(member.id)
        at = send.now()
        message = send.Message(owner, "fixture", "Report", "Check the build.", "status:arrived")
        send.enqueue(message, "busy", at, recipient=send.StableRecipient(owner), kept_after_busy=True)
        self.assertTrue(send.copy_waits(send.read_key_states(), "status:arrived"))
        send.record_acceptance(replace(message, to=f"session:{member.current_session}"), at)
        self.assertEqual(send.pending(owner), "")
        self.assertEqual(send.read_queue(send.queue_path(owner)), [])
        self.assertFalse(send.copy_waits(send.read_key_states(), "status:arrived"))

    def test_a_send_while_the_conversation_lock_is_held_past_the_limit_is_delivered_when_the_lock_is_free(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        busy, starts = self.keep_while_busy(member, "Kept while busy.")
        self.assertEqual(busy.outcome, "queued", busy.detail)
        self.assertIn("so it is kept for it", busy.detail)
        # The keeper starts one delivery, and the holder starts one more when it frees the lock.
        self.assertEqual(starts, [member.id, member.id])
        self.assertTrue(review_hold.kept_marker(member.id).exists())
        self.assertEqual(self.relayed, [])
        self.assertEqual(send.deliver_kept(member.id), 0)
        self.assertEqual([message.text for message in self.relayed], ["Kept while busy."])
        self.assertFalse(review_hold.kept_marker(member.id).exists())
        self.assertEqual(self.kept_entries(member), [])
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": str(member.current_session)}):
            self.assertEqual(send.pending(None), "")
        # A second run finds nothing, so the message arrives once.
        self.assertEqual(send.deliver_kept(member.id), 0)
        self.assertEqual(len(self.relayed), 1)
        # The once key left with the message.
        self.assertFalse([key for key in send.read_key_states() if key.startswith("kept:")])

    def test_director_retry_limits_copies_and_checks_the_late_receipt(self) -> None:
        at = self.director_batch()
        self.assertEqual(self.send_director("Original report.").outcome, "kept")
        key = review_hold.BatchRecipientKey.director("recipient")
        self.outcome = send.UncertainRelayDelivery("failed", "The socket timed out.")
        with mock.patch.object(send, "now", return_value=at) as clock:
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "kept")
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "kept")
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "kept")
            self.assertEqual(len(self.relayed), 2)
            self.assertTrue(review_hold.has_producer_batch(key))
            clock.return_value = at + timedelta(seconds=review_hold.batch_retry_seconds())
            with mock.patch.object(send, "director_relay_transcript_received", return_value=True) as scan:
                self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")
                scan.assert_called_once()
            self.assertEqual(len(self.relayed), 2)
            self.assertFalse(review_hold.has_producer_batch(key))

    def test_director_group_records_three_unconfirmed_copies_without_a_push(self) -> None:
        at = self.director_batch()
        _ = write_config_fixture(self.root / "config/send.conf", "delivery_copy_limit=3\nreceipt_scan_max_seconds=30")
        self.assertEqual(self.send_director("Original report.").outcome, "kept")
        key = review_hold.BatchRecipientKey.director("recipient")
        self.outcome = send.UncertainRelayDelivery("failed", "The socket timed out.")
        with (mock.patch.object(send, "now", return_value=at) as clock,
              mock.patch.object(send, "director_relay_transcript_received", return_value=False),
              mock.patch.object(send, "user", return_value=send.Result("sent", "notice")) as notice):
            for step in range(5):
                clock.return_value = at + timedelta(seconds=step * review_hold.batch_retry_seconds())
                result = send.release_director_batch("recipient", force=True)
                self.assertIn(result.outcome, ("kept", "skipped"), result.detail)
            notice.assert_not_called()
        self.assertEqual(len(self.relayed), 3)
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertIn("Original report.", review_hold.uncertain_batch_log(key.state_path).read_text())

    def test_kept_message_stops_after_three_copies_and_reaches_the_director_once(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "delivery_copy_limit=3")
        self.session("recipient", "Recipient")
        self.session("director", "Director")
        member = replace(self.staff_rows["recipient"], parent=staff.ReportsTo(staff.StaffId("director")))
        self.staff_rows["recipient"] = member
        body = "Check this report."
        retries: dict[staff.StaffId, float] = {}
        folder = review_hold.release_inbox()

        def relay(message: send.Message, timeout: float) -> send.Result:
            del timeout
            self.relayed.append(message)
            if message.to.endswith("director.sock"):
                return send.Result("sent", "accepted")
            return send.UncertainRelayDelivery("failed", "The socket timed out.")

        with ((folder / "owner").open("a") as owner, mock.patch.object(send, "relay", side_effect=relay),
              mock.patch.object(send, "relay_transcript_received", return_value=False), redirect_stderr(io.StringIO())):
            fcntl.flock(owner, fcntl.LOCK_EX)
            result = send.send(local_options(["--to", member.name, "--from", "fixture", "--text", body,
                                              "--key", "missing-transcript"]))
            self.assertEqual(result.outcome, "kept")
            _ = send.drain_release_requests(folder, retries=retries)
            for _ in range(3):
                if not retries:
                    break
                with mock.patch.object(send, "now", return_value=datetime.fromtimestamp(retries[member.id], timezone.utc)):
                    send.release_kept(member.id, retries)
            self.assertEqual(retries, {})
            self.assertEqual(send.deliver_kept(member.id), 0)
        self.assertEqual(sum(item.to.endswith("recipient.sock") for item in self.relayed), 3)
        forwarded, = [item for item in self.relayed if item.to.endswith("director.sock")]
        self.assertEqual(forwarded.text.splitlines()[0],
                         "Possibly delivered: Recipient may already have this message (3 sends, receipt not confirmed). "
                         + "Check with Recipient before you act; do not do the work twice.")
        self.assertIn(body, forwarded.text)
        self.assertEqual(self.kept_entries(member), [])

    def test_director_group_survives_transport_failures_without_submitted_copies(self) -> None:
        at = self.director_batch()
        self.assertEqual(self.send_director("Original report.").outcome, "kept")
        key = review_hold.BatchRecipientKey.director("recipient")
        self.outcome = send.RelayNotStarted("failed", "busy")
        with (mock.patch.object(send, "now", return_value=at) as clock,
              mock.patch.object(send, "director_relay_transcript_received", return_value=False)):
            for step in range(5):
                clock.return_value = at + timedelta(seconds=step * review_hold.batch_retry_seconds())
                _ = send.release_director_batch("recipient", force=True)
                self.assertTrue(review_hold.has_producer_batch(key))
            self.outcome = send.Result("sent", "accepted")
            clock.return_value = at + timedelta(seconds=6 * review_hold.batch_retry_seconds())
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "sent")
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertFalse(review_hold.uncertain_batch_log(key.state_path).exists())

    def test_recipient_without_a_director_passes_the_unconfirmed_row_to_the_owner_at_the_limit(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "delivery_copy_limit=2")
        self.session("recipient", "Recipient")
        member = self.staff_rows["recipient"]
        owner = send.staff_queue_key(member.id)
        send.enqueue(send.Message(owner, "fixture", "", "Read this.", None), "busy", send.now(),
                     recipient=send.StableRecipient(owner), kept_after_busy=True)
        self.outcome = send.UncertainRelayDelivery("failed", "The socket timed out.")
        self.staff_member("supervisor", "Supervisor")
        reader = self.staff_rows["supervisor"]
        with (redirect_stderr(io.StringIO()), mock.patch.object(staff, "require_duty_holder", return_value=reader)):
            self.assertEqual(send.deliver_kept(member.id), send.EXIT["failed"])
            self.assertEqual(send.deliver_kept(member.id), 0)
        self.assertEqual(len(self.relayed), 2)
        self.assertFalse(self.kept_entries(member))
        notice, = self.kept_entries(reader)
        self.assertIn("Read this.", notice["text"])

    def test_scan_delivers_to_a_recovered_recipient_before_the_saved_deadline(self) -> None:
        member = self.staff_rows["recipient"]
        owner = send.staff_queue_key(member.id)
        send.enqueue(send.Message(owner, "fixture", "", "Read this.", None), "busy", send.now(),
                     recipient=send.StableRecipient(owner), kept_after_busy=True)
        retries: dict[staff.StaffId, float] = {}
        with redirect_stderr(io.StringIO()):
            send.release_kept(member.id, retries)
        self.session("recipient", "Recipient")
        restored: dict[staff.StaffId, float] = {}
        self.assertGreater(retries[member.id], send.now().timestamp())
        _ = send.release_waiting_batches(restored)
        self.assertEqual(restored, {})
        self.assertEqual([item.text for item in self.relayed], ["Read this."])

    def test_codex_timeout_counts_only_a_submitted_copy(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "delivery_copy_limit=3")
        for submitted in (False, True):
            thread = "thread-after" if submitted else "thread-before"
            identity = staff.StaffId("codex:" + thread)
            with (self.subTest(submitted=submitted),
                  mock.patch.object(roster, "roster", return_value=self.recipient_roster([self.daemon_row(thread)], [])),
                  mock.patch.object(review_hold, "start_kept_delivery") as start,
                  mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.QueueTimedOut(0.5, submitted)) as queue,
                  redirect_stderr(io.StringIO())):
                result = send.send(local_options(["--to", identity, "--from", "fixture", "--text", "Thread report."]))
                self.assertEqual(result.outcome, "kept")
                self.assertTrue(cast(str, queue.call_args.kwargs["message_id"]))
                start.assert_called_once_with(identity)
                row, = send.read_queue(send.queue_path(identity))
                keys = [send.kept_attempt_key(row)]
                self.assertEqual(send.delivery_copies(keys, identity), int(submitted))
                queue.return_value = codex_daemon.QueueTimedOut(0.5)
                for _ in range(4):
                    self.assertEqual(send.deliver_kept(identity), send.EXIT["failed"])
                self.assertEqual(send.delivery_copies(keys, identity), int(submitted))
                self.assertEqual([entry["outcome"] for entry in self.log()[-2:]], ["kept", "measured"])
                queue.return_value = codex_daemon.Queued()
                self.assertEqual(send.deliver_kept(identity), 0)
                self.assertEqual(queue.call_count, 6)
                self.assertEqual(send.pending(identity), "")

    def test_peer_reads_its_saved_count_when_ssh_loses_the_report(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "delivery_copy_limit=3")
        options = local_options(["--to", "session:recipient", "--from", "fixture", "--text", "Peer report."])
        options = options._replace(peer_receipt="lost", forwarded_kept=True)
        with mock.patch.object(send, "send_with_membership",
                               return_value=send.UncertainRelayDelivery("failed", "no receipt")) as submit:
            for count in (1, 2):
                _ = send.send(options)
                self.assertEqual(send.delivery_copies(["peer-copy:lost"], options.to), count)
            for _ in range(2):
                self.assertIsInstance(send.send(options), send.DeliveryLimitReached)
            self.assertEqual(submit.call_count, 3)
        self.assertNotIn("peer-copy:lost", send.read_key_states())
        self.assertEqual(list((self.root / "delivery-locks").glob("*.lock")), [])

    def test_one_hundred_settled_peer_sends_release_their_counters_and_locks(self) -> None:
        options = local_options(["--to", "session:recipient", "--from", "fixture", "--text", "Report."])
        with mock.patch.object(send, "send_with_membership", return_value=send.Result("sent", "accepted")) as submit:
            for _ in range(100):
                attempt = options._replace(peer_receipt=uuid4().hex)
                self.assertEqual(send.send(attempt).outcome, "sent")
                self.assertEqual(send.send(attempt).outcome, "skipped")
            self.assertEqual(submit.call_count, 100)
        self.assertFalse(any(key.startswith("peer-copy:") for key in send.read_key_states()))
        self.assertEqual(list((self.root / "delivery-locks").glob("*.lock")), [])

    def test_unlock_precedes_the_timer_for_staff_and_native_mailboxes(self) -> None:
        self.session("recipient", "Recipient")
        member = self.staff_rows["recipient"]
        folder = review_hold.release_inbox()
        at = send.now()
        with ((folder / "owner").open("a") as lock, mock.patch.object(send, "now", return_value=at)):
            fcntl.flock(lock, fcntl.LOCK_EX)
            for identity, owner in ((member.id, send.staff_queue_key(member.id)),
                                    (staff.StaffId("session:recipient"), "session:recipient")):
                retries: dict[staff.StaffId, float] = {}
                with review_hold.try_pause_lock(member.id) as acquired:
                    self.assertTrue(acquired)
                    send.enqueue(send.Message(owner, "fixture", "", owner, None), "busy", at,
                                 recipient=send.StableRecipient(owner), kept_after_busy=True)
                    _ = review_hold.request_kept_delivery(identity)
                    _ = send.drain_release_requests(folder, retries=retries)
                    self.assertGreater(retries[identity], at.timestamp())
                _ = send.drain_release_requests(folder, retries=retries)
                self.assertEqual(retries, {})
                self.assertEqual(self.relayed[-1].text, owner)
        self.assertEqual(len(self.relayed), 2)

    def test_codex_turn_end_precedes_the_timer(self) -> None:
        address = staff.StaffId("codex:thread-one")
        folder = review_hold.release_inbox()
        at = send.now()
        retries: dict[staff.StaffId, float] = {}
        with ((folder / "owner").open("a") as lock, mock.patch.object(send, "now", return_value=at),
              mock.patch.object(roster, "roster", return_value=self.recipient_roster([self.daemon_row("thread-one")], [])),
              mock.patch.object(codex_daemon, "queue", side_effect=[codex_daemon.QueueTimedOut(1), codex_daemon.Queued()]) as queue,
              mock.patch.object(staff, "local_by_current_session", return_value=None), redirect_stderr(io.StringIO())):
            fcntl.flock(lock, fcntl.LOCK_EX)
            send.enqueue(send.Message(address, "fixture", "", "Ready now.", None), "busy", at,
                         recipient=send.StableRecipient(address), kept_after_busy=True)
            send.release_kept(address, retries)
            self.assertGreater(retries[address], at.timestamp())
            review_hold.wake_kept_at_turn_end(address)
            _ = send.drain_release_requests(folder, retries=retries)
            self.assertEqual(retries, {})
            self.assertEqual(queue.call_count, 2)
            self.assertEqual(send.read_queue(send.queue_path(address)), [])

    def test_repeated_requests_do_not_extend_the_release_worker_lifetime(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf",
                                 "# whole: 1..\nrelease_worker_max_seconds=7\nsession_batch_minutes=15")
        folder = review_hold.release_inbox()
        identity = self.staff_rows["recipient"].id
        request, payload = review_hold.release_request(review_hold.kept_command(identity))
        elapsed = 0.0

        def wake_worker(timeout: float) -> list[bool]:
            nonlocal elapsed
            self.assertLess(elapsed, 7.0)
            self.assertEqual(timeout, 7.0 - elapsed)
            elapsed += min(3.0, timeout)
            write_text_atomic(request, payload)
            with (folder / "wake").open("wb", buffering=0) as pipe:
                _ = pipe.write(b"x")
            return [True]

        with ((folder / "owner").open("a") as lock,
              mock.patch.object(time, "monotonic", side_effect=lambda: elapsed),
              mock.patch.object(selectors.DefaultSelector, "select", side_effect=wake_worker),
              mock.patch.object(send, "deliver_kept", return_value=0) as deliver,
              mock.patch.object(send, "hand_over_release_worker") as successor):
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
            successor.assert_called_once_with(lock.fileno())
            self.assertTrue(request.exists())
            with mock.patch.object(selectors.DefaultSelector, "select", return_value=[]):
                self.assertEqual(send.run_release_worker(folder, lock.fileno(), inherited=True), 0)
        self.assertEqual(elapsed, 7.0)
        self.assertEqual(deliver.call_args_list, [mock.call(identity)] * 3)
        self.assertFalse(request.exists())

    def test_expired_worker_hands_requests_from_the_last_drain_to_a_successor(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf",
                                 "# whole: 1..\nrelease_worker_max_seconds=7\nsession_batch_minutes=15")
        folder = review_hold.release_inbox()
        first = self.staff_rows["recipient"].id
        second = staff.StaffId("next")
        third = staff.StaffId("later")
        at = send.now()
        owner = send.staff_queue_key(first)
        send.enqueue(send.Message(owner, "send.py", "", "Retry later.", None), "busy", at,
                     recipient=send.StableRecipient(owner), kept_after_busy=True)
        request, payload = review_hold.release_request(review_hold.kept_command(second))
        write_text_atomic(request, payload)
        pending, _ = review_hold.release_request(review_hold.kept_command(third))
        elapsed = 0.0
        expired = Event()

        def finish_request(identity: staff.StaffId) -> int:
            nonlocal elapsed
            if identity == first:
                elapsed = 7.0
                expired.set()
                return send.EXIT["failed"]
            if identity == second:
                self.assertTrue(expired.wait(2))
                _ = review_hold.start_kept_delivery(third)
                self.assertTrue(pending.exists())
            else:
                self.assertEqual(identity, third)
            return 0

        def confirm(*_args: object, stdout: int, **_kwargs: object) -> None:
            channel = self.enterContext(socket.fromfd(stdout, socket.AF_UNIX, socket.SOCK_STREAM))
            channel.settimeout(1)
            channel.sendall(b"R")
            channels.append(channel)

        channels: list[socket.socket] = []
        with ((folder / "owner").open("a") as lock, mock.patch.object(send, "now", return_value=at),
              mock.patch.object(time, "monotonic", side_effect=lambda: elapsed),
              mock.patch.object(review_hold, "arm_kept_timer", return_value=True) as arm,
              mock.patch.object(selectors.DefaultSelector, "select", side_effect=[[]]) as select):
            fcntl.flock(lock, fcntl.LOCK_EX)
            with (mock.patch.object(send, "deliver_kept", side_effect=finish_request) as deliver,
                  mock.patch.object(subprocess, "Popen", side_effect=confirm) as launch,
                  mock.patch.object(os, "dup2", side_effect=AssertionError("unexpected fallback"))):
                self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
            self.assertCountEqual(deliver.call_args_list, [mock.call(first), mock.call(second)])
            launch.assert_called_once()
            self.assertEqual(launch.call_args.kwargs["stdin"], lock.fileno())
            self.assertEqual(launch.call_args.args[0][-2:], ["release-worker", "confirm"])
            self.assertEqual(channels[0].recv(1), b"G")
            # The successor can start before the last request logs its wait.
            self.assertEqual([row["outcome"] for row in self.log() if row["summary"] == "Release worker past lifetime"], ["measured"])
            select.assert_not_called()
            self.assertFalse(request.exists())
            self.assertTrue(pending.exists())
            arm.assert_not_called()
            with (mock.patch.object(send, "deliver_kept", return_value=0) as deliver,
                  mock.patch.object(send, "release_waiting_batches", side_effect=AssertionError("duplicate scan")),
                  mock.patch.object(send, "restore_kept_notices", return_value={})):
                self.assertEqual(send.run_release_worker(folder, lock.fileno(), inherited=True), 0)
            deliver.assert_called_once_with(third)
            self.assertFalse(pending.exists())
            arm.assert_called_once_with(first, at.timestamp() + 60)

    def test_successor_starts_at_the_lifetime_while_a_delivery_still_runs(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf",
                                 "# whole: 1..\nrelease_worker_max_seconds=1\nsession_batch_minutes=15")
        folder = review_hold.release_inbox()
        identity = self.staff_rows["recipient"].id
        request, payload = review_hold.release_request(review_hold.kept_command(identity))
        retry, _ = review_hold.release_request([*review_hold.kept_command(identity), "timer"])
        for failures, expected in (([None], ["successor", "delivery ends"]),
                                   ([OSError("no process"), None], ["successor", "delivery ends", "successor"])):
            write_text_atomic(request, payload)
            order: list[str] = []
            handed_over = Event()

            def deliver(_identity: staff.StaffId) -> int:
                self.assertTrue(handed_over.wait(TEST_HANG_GUARD_SECS))
                order.append("delivery ends")
                return send.EXIT["failed"]

            def hand_over(_descriptor: int) -> None:
                order.append("successor")
                handed_over.set()
                if (failure := failures.pop(0)) is not None:
                    raise failure

            with (self.subTest(expected=expected), (folder / "owner").open("a") as lock,
                  mock.patch.object(send, "deliver_kept", side_effect=deliver),
                  mock.patch.object(send, "hand_over_release_worker", side_effect=hand_over),
                  mock.patch.object(review_hold, "arm_kept_timer") as arm, mock.patch.object(os, "execv") as replace_worker):
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
                self.assertEqual(order, expected)
                arm.assert_not_called()
                replace_worker.assert_not_called()
            # The successor sets the time of the next try.
            self.assertTrue(retry.exists())
            retry.unlink()

    def test_two_workers_release_one_recipient_in_turn(self) -> None:
        order: list[str] = []

        def release(name: str, expires: float) -> None:
            task = partial(order.append, name)
            send.run_release_groups({"recipient": [send.ScannedRelease(("mailbox", name), task) if name == "scan" else task]},
                                    wake=reader.fileno(), collect=dict, expires=expires)

        reader, writer = socket.socketpair()
        with reader, writer, ThreadPoolExecutor(1) as pool:
            with send.release_turn("recipient", 0) as acquired:
                self.assertTrue(acquired)
                # A request stays on disk for the next worker. A scanned task has no request.
                release("request", 0)
                release("scan", 0)
                self.assertEqual(order, ["scan"])
                waiting = pool.submit(release, "later", time.monotonic() + TEST_HANG_GUARD_SECS)
                time.sleep(0.1)
                order.append("first worker ends")
            waiting.result(TEST_HANG_GUARD_SECS)
        self.assertEqual(order, ["scan", "first worker ends", "later"])

    def test_a_try_without_a_delivery_logs_its_reason(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        owner = send.staff_queue_key(member.id)
        send.enqueue(send.Message(owner, "send.py", "", "Report.", None), "busy", send.now(),
                     recipient=send.StableRecipient(owner), kept_after_busy=True)
        entry, = send.read_queue(send.queue_path(owner))

        def tries() -> list[tuple[object, object, object]]:
            return [(row["outcome"], row["detail"], row["kept_ids"]) for row in self.log()
                    if row["summary"] == "Delivery try without an arrival"]

        with send.kept_turn(owner):
            self.assertEqual(send.deliver_kept(member.id), 0)
        self.assertEqual(tries(), [("measured", "Another delivery holds the mailbox.", [])])
        with (redirect_stderr(io.StringIO()),
              mock.patch.object(send, "send_kept", return_value=send.Result("retry", "The socket\nis busy."))):
            self.assertEqual(send.deliver_kept(member.id), send.EXIT["failed"])
        self.assertEqual(tries()[1:], [("measured", "retry: The socket is busy.", [entry.get("kept_id")])])
        with (mock.patch.object(send, "deliver_kept_group", side_effect=TimeoutError("limit")),
              self.assertRaises(TimeoutError)):
            _ = send.deliver_kept(member.id)
        self.assertEqual(tries()[2:], [("measured", "TimeoutError: limit", [entry.get("kept_id")])])
        self.assertEqual(send.deliver_kept(member.id), 0)
        self.assertEqual(len(tries()), 3)

    def test_successor_waits_for_a_delayed_parent_or_socket_closure(self) -> None:
        for permission in (b"G", b""):
            with self.subTest(permission=permission), mock.patch.object(socket, "fromfd") as opened:
                blocking, timeout, sendall = mock.Mock(), mock.Mock(), mock.Mock()
                opened.return_value = nullcontext(mock.Mock(setblocking=blocking, settimeout=timeout,
                                                            sendall=sendall, recv=mock.Mock(return_value=permission)))
                self.assertEqual(send.confirm_release_owner(), bool(permission))
                blocking.assert_called_once_with(True)
                timeout.assert_not_called()
                sendall.assert_called_once_with(b"R")

    def test_expiry_between_two_notices_for_one_mailbox_preserves_the_second(self) -> None:
        member = self.staff_rows["recipient"]
        self.session("origin", "Origin")
        owner = send.staff_queue_key(member.id)
        at = send.now()
        for body in ("First.", "Second."):
            message = send.Message(owner, "session:origin", "", body, None)
            send.enqueue(message, "busy", at - timedelta(days=1), recipient=send.StableRecipient(owner), kept_after_busy=True)
        notices = {member.id: 0.0}
        delivered: list[str] = []

        def expire(_address: str, _name: str, text: str, key: str) -> None:
            delivered.append(text)
            send.record_once(key)
            timer.return_value = 7

        with (mock.patch.object(time, "monotonic", return_value=0) as timer,
              mock.patch.object(send, "send_delay_notice", side_effect=expire)):
            self.assertIsNotNone(send.next_kept_notice(notices, until=7))
            self.assertEqual(delivered, ["First."])
            self.assertIsNone(send.next_kept_notice(send.restore_kept_notices()))
        self.assertEqual(delivered, ["First.", "Second."])

    def test_expiry_transfers_overdue_notices_before_the_next_notice_pass(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf",
                                 "# whole: 1..\nrelease_worker_max_seconds=7\nsession_batch_minutes=15")
        folder = review_hold.release_inbox()
        at = send.now()
        notices = {staff.StaffId(name): at.timestamp() + 7 for name in ("first", "second")}

        def expire(timeout: float) -> list[object]:
            self.assertEqual(timeout, 7)
            timer.return_value = 7
            clock.return_value = at + timedelta(seconds=7)
            return []

        with ((folder / "owner").open("a") as lock, mock.patch.object(send, "now", return_value=at) as clock,
              mock.patch.object(time, "monotonic", return_value=0) as timer,
              mock.patch.object(send, "release_waiting_batches", return_value=notices.copy()),
              mock.patch.object(send, "restore_kept_notices", return_value=notices.copy()),
              mock.patch.object(send, "kept_member", return_value=self.staff_rows["recipient"]),
              mock.patch.object(send, "check_kept_notices", return_value=None) as check,
              mock.patch.object(review_hold, "arm_kept_timer") as arm,
              mock.patch.object(send, "hand_over_release_worker") as successor):
            fcntl.flock(lock, fcntl.LOCK_EX)
            with mock.patch.object(selectors.DefaultSelector, "select", side_effect=expire):
                self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
            successor.assert_called_once_with(lock.fileno())
            check.assert_not_called()
            arm.assert_not_called()
            with mock.patch.object(selectors.DefaultSelector, "select", return_value=[]):
                self.assertEqual(send.run_release_worker(folder, lock.fileno(), inherited=True), 0)
            self.assertEqual(check.call_count, 2)

    def test_rejected_scope_replaces_the_worker_with_the_same_lock(self) -> None:
        from scripts.lib import process_stop

        folder = review_hold.release_inbox()
        with ((folder / "owner").open("a") as lock,
              mock.patch.object(process_stop, "own_scope_prefix", return_value=[sys.executable, "-c", "raise SystemExit(1)"]),
              mock.patch.object(os, "dup2") as inherit, mock.patch.object(os, "execv") as replace_worker):
            fcntl.flock(lock, fcntl.LOCK_EX)
            send.replace_release_worker(lock.fileno())
            inherit.assert_called_once_with(lock.fileno(), 0)
            replace_worker.assert_called_once_with(sys.executable, [sys.executable, str(Path(send.__file__).resolve()), "release-worker"])
            self.assertIn("did not confirm", cast(str, self.log()[-1]["detail"]))

    def test_retry_due_at_expiry_passes_to_the_successor_before_another_drain(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf",
                                 "# whole: 1..\nrelease_worker_max_seconds=60\nsession_batch_minutes=15")
        folder = review_hold.release_inbox()
        identity = self.staff_rows["recipient"].id
        request, payload = review_hold.release_request(review_hold.kept_command(identity))
        write_text_atomic(request, payload)
        at = send.now()

        def expire(timeout: float) -> list[object]:
            self.assertEqual(timeout, 60)
            clock.return_value = at + timedelta(seconds=60)
            timer.return_value = 60
            return []

        with ((folder / "owner").open("a") as lock, mock.patch.object(send, "now", return_value=at) as clock,
              mock.patch.object(time, "monotonic", return_value=0) as timer,
              mock.patch.object(review_hold, "arm_kept_timer", return_value=False),
              mock.patch.object(send, "deliver_kept", return_value=send.EXIT["failed"]) as deliver,
              mock.patch.object(send, "drain_release_requests", wraps=send.drain_release_requests) as drain,
              mock.patch.object(selectors.DefaultSelector, "select", side_effect=expire),
              mock.patch.object(send, "hand_over_release_worker") as successor):
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
            successor.assert_called_once_with(lock.fileno())
            deliver.assert_called_once_with(identity)
            drain.assert_called_once()
            retry, _ = review_hold.release_request([*review_hold.kept_command(identity), "timer"])
            self.assertTrue(retry.exists())

    def test_release_worker_keeps_the_retry_after_expiry_when_the_timer_fails(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf",
                                 "# whole: 1..\nrelease_worker_max_seconds=7\nsession_batch_minutes=15")
        folder = review_hold.release_inbox()
        identity = self.staff_rows["recipient"].id
        at = send.now()
        request, payload = review_hold.release_request(review_hold.kept_command(identity))
        write_text_atomic(request, payload)
        elapsed = 0.0

        def deliver_once(member: staff.StaffId) -> int:
            nonlocal elapsed
            self.assertEqual(member, identity)
            if not elapsed:
                elapsed = 7.0
                return send.EXIT["failed"]
            return 0

        with ((folder / "owner").open("a") as lock, mock.patch.object(send, "now", return_value=at) as clock,
              mock.patch.object(time, "monotonic", side_effect=lambda: elapsed),
              mock.patch.object(review_hold, "arm_kept_timer", return_value=False) as arm,
              mock.patch.object(send, "deliver_kept", side_effect=deliver_once) as deliver,
              mock.patch.object(selectors.DefaultSelector, "select", return_value=[]) as select,
              mock.patch.object(send, "hand_over_release_worker") as successor):
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
            successor.assert_called_once_with(lock.fileno())
            select.assert_not_called()
            clock.return_value = at + timedelta(seconds=60)
            self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
        arm.assert_not_called()
        self.assertEqual(deliver.call_count, 2)
        self.assertFalse(review_hold.kept_marker(identity).with_suffix(".retry").exists())

    def test_expired_worker_logs_unarmed_retries_until_timer_handover(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf",
                                 "# whole: 1..\nrelease_worker_max_seconds=7\nsession_batch_minutes=15")
        folder = review_hold.release_inbox()
        identity = self.staff_rows["recipient"].id
        at = send.now()
        owner = send.staff_queue_key(identity)
        send.enqueue(send.Message(owner, "send.py", "", "Retry later.", None), "busy", at,
                     recipient=send.StableRecipient(owner), kept_after_busy=True)
        elapsed = 0.0

        def pending(member: staff.StaffId) -> int:
            self.assertEqual(member, identity)
            return send.EXIT["failed"]

        def arm_timer(member: staff.StaffId, deadline: float) -> bool:
            nonlocal elapsed
            self.assertEqual(member, identity)
            elapsed += 7.0
            return deadline >= at.timestamp() + 420

        with (mock.patch.object(send, "now", return_value=at) as clock,
              mock.patch.object(time, "monotonic", side_effect=lambda: elapsed),
              mock.patch.object(review_hold, "arm_kept_timer", side_effect=arm_timer) as arm,
              mock.patch.object(send, "deliver_kept", side_effect=pending) as deliver,
              mock.patch.object(selectors.DefaultSelector, "select", return_value=[]),
              mock.patch.object(send, "hand_over_release_worker") as successor):
            with (folder / "owner").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                for seconds in (0, 60, 180):
                    clock.return_value = at + timedelta(seconds=seconds)
                    self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
            self.assertEqual(successor.call_count, 2)
            rows = [row for row in self.log() if row["summary"] == "Release worker past lifetime" and row["next_retry"]]
            self.assertEqual([row["next_retry"] for row in rows],
                             [(at + timedelta(seconds=seconds)).isoformat() for seconds in (60, 180)])
            self.assertTrue(all(row["detail"] == "The successor will schedule the delivery retries." for row in rows))
            with (folder / "owner").open("a") as fresh:
                fcntl.flock(fresh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(send.run_release_worker(folder, fresh.fileno()), 0)
            self.assertEqual(deliver.call_count, 3)
            self.assertEqual(arm.call_args_list, [mock.call(identity, at.timestamp() + seconds)
                                                  for seconds in (60, 180, 420, 420)])

    def test_release_worker_arms_the_notice_before_a_later_delivery_retry(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf",
                                 "# whole: 1..\nrelease_worker_max_seconds=60\nsession_batch_minutes=1.5")
        self.session("recipient", "Recipient")
        self.session("id-1", "Sender")
        member = self.staff_rows["recipient"]
        at = send.now()
        owner = send.StableRecipient(send.staff_queue_key(member.id))
        message = send.Message(member.name, "id-1", "", "Late report.", None, stamp=send.ClaudeSender("id-1"))
        send.enqueue(message, "busy", at, recipient=owner, kept_after_busy=True)
        retry = review_hold.kept_marker(member.id).with_suffix(".retry")
        write_text_atomic(retry, f"{at.timestamp() + 240} 240")
        folder = review_hold.release_inbox()

        def expire(timeout: float) -> list[object]:
            self.assertEqual(timeout, 60)
            timer.return_value = 60.0
            clock.return_value = at + timedelta(seconds=60)
            return []

        with ((folder / "owner").open("a") as lock, mock.patch.object(send, "now", return_value=at) as clock,
              mock.patch.object(review_hold, "time", side_effect=lambda: send.now().timestamp())):
            fcntl.flock(lock, fcntl.LOCK_EX)
            with (mock.patch.object(time, "monotonic", return_value=0.0) as timer,
                  mock.patch.object(selectors.DefaultSelector, "select", side_effect=expire)):
                self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
            timers = [cast(list[str], json.loads(line)) for line in (self.root / "producer-timers").read_text().splitlines()
                      if "deliver-kept" in line]
            delivery, notice = timers
            self.assertIn("--on-active=240.000000s", delivery)
            self.assertIn("--on-active=30.000000s", notice)
            self.assertEqual(self.relayed, [])
            clock.return_value = at + timedelta(seconds=90)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _ = subprocess.run(notice[notice.index("-e") - 1:], check=True, timeout=5)
            with mock.patch.object(selectors.DefaultSelector, "select", side_effect=[[]]):
                self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
        delivered, = self.relayed
        self.assertIn("missed the release time", delivered.text)
        self.assertIn("Late report.", delivered.text)
        self.assertEqual(len(self.kept_entries(member)), 1)
        self.assertEqual(retry.read_text(), f"{at.timestamp() + 240} 240")

    def test_release_worker_saves_an_invalid_request_without_another_scan(self) -> None:
        folder = review_hold.release_inbox()
        request = folder / "broken.json"
        write_text_atomic(request, '{"unfinished":')
        with ((folder / "owner").open("a") as lock, redirect_stderr(io.StringIO()) as errors,
              mock.patch.object(selectors.DefaultSelector, "select", side_effect=[[]]),
              mock.patch.object(send, "drain_release_requests", wraps=send.drain_release_requests) as drain):
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
        drain.assert_called_once()
        self.assertFalse(request.exists())
        saved, = folder.glob("broken.*.invalid")
        self.assertEqual(saved.read_text(), '{"unfinished":')
        self.assertEqual(errors.getvalue().count(str(saved)), 1)

    def test_worker_drains_the_next_request_when_one_disappears_before_stat(self) -> None:
        folder = review_hold.release_inbox()
        gone = folder / "gone.json"
        valid = folder / "valid.json"
        identity = self.staff_rows["recipient"].id
        write_text_atomic(gone, "[]")
        write_text_atomic(valid, json.dumps(["deliver-kept", identity]))
        stat = Path.stat

        def remove_before_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if path == gone:
                path.unlink()
            return stat(path, follow_symlinks=follow_symlinks)

        with ((folder / "owner").open("a") as lock, mock.patch.object(Path, "stat", new=remove_before_stat),
              mock.patch.object(send, "deliver_kept", return_value=0) as deliver,
              mock.patch.object(selectors.DefaultSelector, "select", side_effect=[[]])):
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
        self.assertFalse(gone.exists())
        self.assertFalse(valid.exists())
        deliver.assert_called_once_with(identity)

    def test_expired_worker_does_not_repeat_a_denied_unlink(self) -> None:
        folder = review_hold.release_inbox()
        request = folder / "valid.json"
        payload = json.dumps(["deliver-kept", "recipient"])
        write_text_atomic(request, payload)
        elapsed = 0.0
        unlink = Path.unlink

        def deny_request(path: Path, missing_ok: bool = False) -> None:
            nonlocal elapsed
            if path == request:
                self.assertEqual(elapsed, 0.0)
                elapsed = 2 * review_hold.batch_retry_seconds()
                raise PermissionError("unlink denied")
            unlink(path, missing_ok=missing_ok)

        with ((folder / "owner").open("a") as lock, redirect_stderr(io.StringIO()) as errors,
              mock.patch.object(time, "monotonic", side_effect=lambda: elapsed),
              mock.patch.object(Path, "unlink", new=deny_request),
              mock.patch.object(send, "deliver_kept") as deliver,
              mock.patch.object(selectors.DefaultSelector, "select", side_effect=AssertionError("worker expired"))):
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
        deliver.assert_not_called()
        self.assertEqual(request.read_text(), payload)
        self.assertEqual(errors.getvalue().count("unlink denied"), 1)

    def test_failed_request_rename_does_not_repeat_the_drain(self) -> None:
        folder = review_hold.release_inbox()
        request = folder / "broken.json"
        write_text_atomic(request, "{")
        with ((folder / "owner").open("a") as lock, redirect_stderr(io.StringIO()) as errors,
              mock.patch.object(selectors.DefaultSelector, "select", side_effect=[[]]),
              mock.patch.object(Path, "rename", side_effect=PermissionError("rename denied")) as rename):
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
        rename.assert_called_once()
        self.assertEqual(request.read_text(), "{")
        self.assertEqual(errors.getvalue().count("rename denied"), 1)

    def test_release_measurements_do_not_count_as_pending_messages(self) -> None:
        deadline = send.now().timestamp() + 60
        send.log_release_wait("recipient", None, "Request", None, inbox_ns=time.time_ns())
        send.log_release_wait("release worker", None, "Lifetime reached", deadline)
        send.log_release_wait("recipient", "producer-batch:example", "Busy", deadline)
        send.log_release_wait("recipient", None, "Mailbox unavailable", None, summary="Release worker error")
        send.log_release_wait("recipient", None, "Timer unavailable", None, summary="Batch timer failure")
        self.assertEqual([(row["summary"], row["outcome"]) for row in self.log()], [
            ("Release inbox wait", "measured"),
            ("Release worker past lifetime", "measured"),
            ("Deferred batch", "pending"),
            ("Release worker error", "pending"),
            ("Batch timer failure", "pending"),
        ])

    def test_busy_log_keeps_both_writers_rows(self) -> None:
        writer = """
import fcntl, json, sys
if sys.argv[2] == "producer":
    state = open(sys.argv[3], "a")
    fcntl.flock(state, fcntl.LOCK_EX)
with open(sys.argv[1], "a") as log:
    fcntl.flock(log, fcntl.LOCK_EX)
    print(json.dumps({"to": sys.argv[4]}), file=log, flush=True)
    print("locked", flush=True)
    sys.stdin.read()
"""
        path = self.root / "log.jsonl"
        expected: list[str] = []
        for recipient in ("message", "release", "producer"):
            first = f"before {recipient}"
            command = [sys.executable, "-I", "-S", "-c", writer, str(path), recipient, str(self.root / ".lock"), first]
            with (subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child,
                  ExitStack() as cleanup):
                _ = cleanup.callback(child.kill)
                assert child.stdout is not None
                with LauncherHangGuard("message log writer handshake").protect():
                    self.assertEqual(child.stdout.readline(), "locked\n")

                if recipient == "release":
                    send.log_release_wait(recipient, "producer-batch:example", "busy", send.now().timestamp())
                elif recipient == "producer":
                    message = send.Message(recipient, "send.py", "Producer group", "body", "producer-batch:example")
                    with review_hold.producer_release(), review_hold.pause_lock(self.staff_rows["recipient"].id):
                        send.log(message, send.Result("kept", "Delivery remains unconfirmed."), send.now())
                else:
                    message = send.Message(recipient, "fixture", "Preview", "body", None)
                    send.log(message, send.Result("sent", "Delivered."), send.now())
                _ = child.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(child.returncode, 0)
            expected.extend((first, recipient))
            self.assertEqual([row["to"] for row in self.log()], expected)

    def test_unreadable_request_has_one_log_row_and_one_reader_notice_across_workers(self) -> None:
        folder = review_hold.release_inbox()
        member = self.staff_rows["recipient"]
        request, _ = review_hold.release_request(review_hold.kept_command(member.id))
        request.mkdir()
        info = request.stat()
        write_text_atomic(request.with_suffix(".attempts"), f"{(info.st_mtime_ns, info.st_ino)}:broken")
        _ = write_config_fixture(self.root / "config/send.conf", "release_request_attempts=2")
        deferred: dict[Path, send.DeferredRelease] = {}
        owner = send.staff_queue_key(member.id)
        path = send.queue_path(owner)
        path.parent.mkdir(exist_ok=True)
        row = {"to": owner, "stable_recipient": owner, "from": "fixture", "summary": "",
               "time": send.now().isoformat(), "text": "Report.", "kept_after_busy": True,
               "key": None, "reason": "busy"}
        write_text_atomic(path, json.dumps(row) + "\n")
        with (mock.patch.object(send, "release_kept") as release, redirect_stderr(io.StringIO())):
            _ = send.release_waiting_batches({}, respect_deadlines=True)
            release.assert_called_once_with(member.id, {}, ready=False)
            self.assertEqual(send.drain_release_requests(folder, deferred=deferred), set())
            self.assertEqual(send.drain_release_requests(folder, deferred=deferred), set())
            self.assertTrue(request.exists())
        deferred.clear()
        with (mock.patch.object(staff, "authority_snapshot", side_effect=staff.StaffRefused("offline")),
              mock.patch.object(review_hold, "start_kept_delivery") as wake, redirect_stderr(io.StringIO())):
            self.assertEqual(send.drain_release_requests(folder, deferred=deferred), set())
            self.assertEqual(deferred, {})
            self.assertEqual(send.drain_release_requests(folder, deferred=deferred), set())
            wake.assert_called_once_with(send.PENDING_READER)
        saved, = folder.glob("*.invalid")
        pending, = send.read_queue(send.queue_path(send.staff_queue_key(send.PENDING_READER)))
        self.assertIn(str(saved), pending["text"])
        with (mock.patch.object(staff, "require_duty_holder", return_value=member),
              mock.patch.object(review_hold, "start_kept_delivery")):
            self.assertEqual(send.deliver_kept(send.PENDING_READER), 0)
        notices = [item for item in send.read_queue(path) if str(saved) in item["text"]]
        self.assertEqual(len(notices), 1)
        failure, = [item for item in self.log() if item["summary"] == "Release worker error"]
        self.assertEqual(failure["to"], request.name)
        self.assertIn(str(saved), str(failure["detail"]))
        self.assertFalse(request.exists())

    def test_unreadable_pending_reader_request_gets_a_new_wake(self) -> None:
        folder = review_hold.release_inbox()
        request, payload = review_hold.release_request(review_hold.kept_command(send.PENDING_READER))
        request.mkdir()
        _ = write_config_fixture(self.root / "config/send.conf", "release_request_attempts=1")
        with ((folder / "owner").open("a") as lock, redirect_stderr(io.StringIO())):
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(send.drain_release_requests(folder), set())
            self.assertEqual(request.read_text(), payload)
            saved, = folder.glob("*.invalid")
            self.assertTrue(saved.is_dir())
            reader = self.staff_rows["recipient"]
            with mock.patch.object(staff, "require_duty_holder", return_value=reader):
                self.assertEqual(send.drain_release_requests(folder), {send.PENDING_READER})
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertIn(str(saved), notice["text"])
        failure, = [item for item in self.log() if item["summary"] == "Release worker error"]
        self.assertEqual(failure["to"], request.name)

    def test_worker_defers_a_stat_error_and_drains_the_other_request(self) -> None:
        folder = review_hold.release_inbox()
        first = folder / "first.json"
        write_text_atomic(first, '["deliver-kept", "first"]')
        write_text_atomic(folder / "next.json", '["deliver-kept", "next"]')
        deferred: dict[Path, send.DeferredRelease] = {}
        stat = Path.stat

        def deny_first(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if path == first:
                raise PermissionError("stat denied")
            return stat(path, follow_symlinks=follow_symlinks)

        with mock.patch.object(send, "release_kept") as release:
            with mock.patch.object(Path, "stat", new=deny_first), redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(send.drain_release_requests(folder, deferred=deferred), {"next"})
                self.assertEqual(send.drain_release_requests(folder, deferred=deferred), set())
            self.assertEqual(errors.getvalue().count("stat denied"), 1)
            self.assertTrue(first.exists())
            with mock.patch.object(time, "monotonic", return_value=deferred[first].deadline):
                self.assertEqual(send.drain_release_requests(folder, deferred=deferred), {"first"})
            self.assertEqual([call.args[0] for call in release.call_args_list], ["next", "first"])
        self.assertFalse(first.exists())

    def test_worker_takes_a_replacement_before_the_stat_retry_deadline(self) -> None:
        folder = review_hold.release_inbox()
        request = folder / "request.json"
        write_text_atomic(request, '["deliver-kept", "old"]')
        deferred: dict[Path, send.DeferredRelease] = {}
        stat = Path.stat

        def deny_request(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if path == request:
                raise PermissionError("stat denied")
            return stat(path, follow_symlinks=follow_symlinks)

        with mock.patch.object(time, "monotonic", return_value=1.0), mock.patch.object(send, "release_kept") as release:
            with mock.patch.object(Path, "stat", new=deny_request), redirect_stderr(io.StringIO()):
                self.assertEqual(send.drain_release_requests(folder, deferred=deferred), set())
            self.assertIsNone(deferred[request].version)
            self.assertGreater(deferred[request].deadline, time.monotonic())
            write_text_atomic(request, '["deliver-kept", "new"]')
            self.assertEqual(send.drain_release_requests(folder, deferred=deferred), {"new"})
            release.assert_called_once_with("new", None, ready=True)
        self.assertNotIn(request, deferred)
        self.assertFalse(request.exists())

    def test_worker_logs_a_queue_scan_error(self) -> None:
        path = send.queue_path("staff:recipient")
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(path, "[]")
        with mock.patch.object(send, "_read_queue_rows", side_effect=OSError("scan denied")), redirect_stderr(io.StringIO()):
            self.assertEqual(send.restore_kept_notices(), {})
        row, = [item for item in self.log() if item["summary"] == "Release worker error"]
        self.assertEqual(row["to"], path.name)
        self.assertIn("scan denied", str(row["detail"]))

    def test_worker_omits_a_past_retry_time_without_a_receipt(self) -> None:
        send.log_release_wait("release worker", None, "Expired.", send.now().timestamp() - 1)
        self.assertIsNone(self.log()[-1]["next_retry"])

    def test_release_worker_logs_a_mailbox_error_before_retry(self) -> None:
        identity = staff.StaffId("recipient")
        retries: dict[staff.StaffId, float] = {}
        with mock.patch.object(send, "deliver_kept", side_effect=OSError("mailbox unavailable")), redirect_stderr(io.StringIO()) as errors:
            send.release_kept(identity, retries)
        row, = [item for item in self.log() if item["summary"] == "Release worker error"]
        self.assertEqual(row["to"], identity)
        self.assertIn("mailbox unavailable", str(row["detail"]))
        self.assertIn(str(row["detail"]), errors.getvalue())
        self.assertIn(identity, retries)

    def test_worker_retries_a_request_after_a_temporary_stat_error(self) -> None:
        folder = review_hold.release_inbox()
        request = folder / "valid.json"
        identity = self.staff_rows["recipient"].id
        write_text_atomic(request, json.dumps(["deliver-kept", identity]))
        stat = Path.stat
        delay = review_hold.batch_retry_seconds()
        at = send.now()

        def fail_once(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if path == request and cast(datetime, clock.return_value) == at:
                raise PermissionError("cannot read metadata")
            return stat(path, follow_symlinks=follow_symlinks)

        def advance(timeout: float) -> list[object]:
            if select.call_count == 1:
                self.assertEqual(timeout, delay)
                timer.return_value = delay
                clock.return_value = at + timedelta(seconds=delay)
            self.assertLessEqual(select.call_count, 2)
            return []

        with ((folder / "owner").open("a") as lock, mock.patch.object(send, "now", return_value=at) as clock,
              mock.patch.object(time, "monotonic", return_value=0.0) as timer,
              mock.patch.object(Path, "stat", new=fail_once),
              mock.patch.object(send, "deliver_kept", return_value=0) as deliver,
              mock.patch.object(selectors.DefaultSelector, "select", side_effect=advance) as select):
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
        deliver.assert_called_once_with(identity)
        self.assertFalse(request.exists())

    def test_release_worker_retries_an_unreadable_request_after_a_delay(self) -> None:
        folder = review_hold.release_inbox()
        request = folder / "unreadable.json"
        write_text_atomic(request, '["deliver-kept", "recipient"]')
        read = Path.read_text

        def read_request(path: Path, *, encoding: str = "utf-8") -> str:
            if path == request:
                raise PermissionError("cannot read the request")
            return read(path, encoding=encoding)

        deferred: dict[Path, send.DeferredRelease] = {}
        with (mock.patch.object(Path, "read_text", new=read_request),
              mock.patch.object(send, "release_waiting_batches", return_value={}) as scan,
              redirect_stderr(io.StringIO()) as errors):
            for _ in range(2):
                self.assertEqual(send.drain_release_requests(folder, deferred=deferred), set())
        self.assertEqual(errors.getvalue().count("cannot read the request"), 1)
        scan.assert_called_once_with(None, respect_deadlines=True, pending={request}, collect_into=None)
        self.assertEqual(request.read_text(), '["deliver-kept", "recipient"]')
        self.assertFalse(list(folder.glob("*.invalid")))
        with (mock.patch.object(time, "monotonic", return_value=deferred[request].deadline),
              mock.patch.object(send, "release_kept") as release):
            self.assertEqual(send.drain_release_requests(folder, deferred=deferred), {"recipient"})
            release.assert_called_once()
        self.assertFalse(request.exists())

    def test_worker_retries_after_both_the_request_and_the_queue_fail_to_load(self) -> None:
        self.session("recipient", "Recipient")
        member = self.staff_rows["recipient"]
        folder = review_hold.release_inbox()
        request, _ = review_hold.release_request(review_hold.kept_command(member.id))
        queue = send.queue_path(send.staff_queue_key(member.id))
        read = Path.read_text
        blocked: set[Path] = set()
        failures: set[Path] = set()
        at = send.now()
        delay = review_hold.batch_retry_seconds()

        def read_request(path: Path, *, encoding: str = "utf-8", newline: str | None = None) -> str:
            if path in blocked:
                failures.add(path)
                raise PermissionError("cannot read")
            return read(path, encoding=encoding, newline=newline)

        def wake(timeout: float) -> list[object]:
            if select.call_count == 1:
                send.queue_run_result(member.id, "late-result", "Run finished.")
                _ = review_hold.request_kept_delivery(member.id)
                blocked.update((request, queue))
                return [object()]
            if select.call_count == 3:
                return []
            self.assertEqual(select.call_count, 2)
            self.assertEqual(timeout, delay)
            self.assertTrue(request.exists())
            self.assertEqual(failures, {request, queue})
            blocked.clear()
            timer.return_value = delay
            clock.return_value = at + timedelta(seconds=delay)
            return []

        with ((folder / "owner").open("a") as lock, mock.patch.object(Path, "read_text", new=read_request),
              mock.patch.object(send, "now", return_value=at) as clock,
              mock.patch.object(time, "monotonic", return_value=0.0) as timer,
              mock.patch.object(selectors.DefaultSelector, "select", side_effect=wake) as select,
              redirect_stderr(io.StringIO())):
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
        self.assertFalse(request.exists())
        self.assertEqual([item.text for item in self.relayed], ["Run finished."])
        self.assertEqual(self.kept_entries(member), [])

    def test_busy_timer_fires_and_sends_one_copy(self) -> None:
        self.session("recipient", "Recipient")
        self.session("origin", "Origin")
        member = self.staff_rows["recipient"]
        owner = send.staff_queue_key(member.id)
        at = send.now()
        _ = write_config_fixture(self.root / "config/send.conf", "session_batch_minutes=1")
        send.enqueue(send.Message(owner, "session:origin", "", "Timer report.", None), "busy", at,
                     recipient=send.StableRecipient(owner), kept_after_busy=True)
        folder = review_hold.release_inbox()

        def advance(timeout: float) -> list[object]:
            self.assertLessEqual(select.call_count, 3)
            if select.call_count == 1:
                clock.return_value = at + timedelta(seconds=timeout)
            return []

        def accept_notice(address: str, receiver: str, text: str, key: str) -> None:
            self.assertEqual((address, receiver, text), ("session:origin", member.name, "Timer report."))
            send.record_once(key)

        with ((folder / "owner").open("a") as lock, mock.patch.object(send, "now", return_value=at) as clock,
              mock.patch.object(send, "send_delay_notice", side_effect=accept_notice) as notice,
              mock.patch.object(selectors.DefaultSelector, "select", side_effect=advance) as select, redirect_stderr(io.StringIO())):
            fcntl.flock(lock, fcntl.LOCK_EX)
            with mock.patch.object(send, "send_kept", return_value=send.Result("retry", "busy")) as attempt:
                self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
                attempt.assert_called_once()
                notice.assert_called_once()
            timers = [cast(list[str], json.loads(line)) for line in (self.root / "producer-timers").read_text().splitlines()
                      if "deliver-kept" in line]
            timer, = timers
            self.assertFalse(any(arg.startswith("--on-unit-inactive") for arg in timer))
            clock.return_value = at + timedelta(minutes=1)
            fcntl.flock(lock, fcntl.LOCK_EX)
            start = timer.index("-e") - 1
            _ = subprocess.run(timer[start:], check=True, timeout=5)
            self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
        self.assertEqual([item.text for item in self.relayed], ["Timer report."])
        self.assertEqual(self.kept_entries(member), [])

    def test_prefixed_connection_refusal_keeps_the_message(self) -> None:
        self.session("recipient", "Recipient")
        detail = "Error: connect ECONNREFUSED /tmp/delivery.sock"
        events = stream(INIT, call(STAND_IN), answer(json.dumps({"success": False, "message": detail})))
        response = send.RelayTransportResponse(0, events, "", RELAY_FIXTURE_TARGET, send.RelayRequestNotForwarded())
        result = send.read_relay(response, "hello")
        assert isinstance(result, send.RelayNotStarted)
        self.outcome = result
        with mock.patch.object(review_hold, "start_kept_delivery") as start:
            result = send.send(local_options(["--to", "session:recipient", "--from", "fixture", "--text", "hello"]))
        self.assertEqual(result.outcome, "kept")
        start.assert_called_once()

    def test_two_refusals_do_not_block_a_kept_group_or_start_an_immediate_retry(self) -> None:
        _ = write_config_fixture(self.root / "config/send_repeat_guard.conf", "repeat_count=3\n")
        _ = write_config_fixture(self.root / "config/send.conf", "session_batch_minutes=15\ndelivery_copy_limit=3")
        self.session("recipient", "Recipient")
        member = self.staff_rows["recipient"]
        owner = send.staff_queue_key(member.id)
        at = send.now()
        for text in ("First report.", "Second report."):
            send.enqueue(send.Message(owner, "fixture", "", text, None), "busy", at,
                         recipient=send.StableRecipient(owner), kept_after_busy=True)
        keys = [send.kept_attempt_key(item) for item in self.kept_entries(member)]
        retries: dict[staff.StaffId, float] = {}
        refusal = send.RefusedRelayRequest("refused", "claude1 has no credit")
        with (mock.patch.object(send, "now", return_value=at) as clock, redirect_stderr(io.StringIO()),
              mock.patch.object(send, "relay", return_value=refusal) as relay):
            for attempt in (1, 2):
                send.release_kept(member.id, retries)
                send.release_kept(member.id, retries)
                self.assertEqual(relay.call_count, attempt)
                self.assertEqual(send.delivery_copies(keys, owner), 0)
                self.assertGreater(retries[member.id], at.timestamp())
                at = datetime.fromtimestamp(retries[member.id], timezone.utc)
                clock.return_value = at
        with mock.patch.object(send, "now", return_value=at):
            send.release_kept(member.id, retries)
        self.assertEqual(retries, {})
        self.assertEqual(self.kept_entries(member), [])
        delivered, = self.relayed
        self.assertIn("First report.", delivered.text)
        self.assertIn("Second report.", delivered.text)

    def test_a_kept_group_stops_after_three_unconfirmed_submissions(self) -> None:
        _ = write_config_fixture(self.root / "config/send_repeat_guard.conf", "repeat_count=3\n")
        _ = write_config_fixture(self.root / "config/send.conf", "delivery_copy_limit=3")
        self.session("recipient", "Recipient")
        member = self.staff_rows["recipient"]
        owner = send.staff_queue_key(member.id)
        messages = [send.Message(owner, "fixture", "", text, key)
                    for key, text in (("first", "First report."), ("second", "Second report."))]
        for message in messages:
            send.enqueue(message, "busy", send.now(), recipient=send.StableRecipient(owner), kept_after_busy=True)
            assert message.key is not None
            self.assertIsNotNone(send.waiting_copy(message, send.read_key_states()[message.key], (owner,)))
        self.outcome = send.UncertainRelayDelivery("failed", "The socket timed out.")
        with redirect_stderr(io.StringIO()):
            self.assertEqual([send.deliver_kept(member.id) for _ in range(4)], [3, 3, 0, 0])
        self.assertEqual(len(self.relayed), 3)
        rows = self.kept_entries(member)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row.get("delivered_unconfirmed") for row in rows))
        for message in messages:
            assert message.key is not None
            self.assertIsNone(send.waiting_copy(message, send.read_key_states()[message.key], (owner,)))

    def test_ten_busy_timer_releases_cost_no_copies(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "session_batch_minutes=15")
        self.session("recipient", "Recipient")
        member = self.staff_rows["recipient"]
        owner = send.staff_queue_key(member.id)
        send.enqueue(send.Message(owner, "fixture", "", "Wait for me.", None), "busy", send.now(),
                     recipient=send.StableRecipient(owner), kept_after_busy=True)
        retries: dict[staff.StaffId, float] = {}
        at = send.now()
        with (mock.patch.object(send, "now", return_value=at) as clock, redirect_stderr(io.StringIO()),
              mock.patch.object(send, "send_kept", side_effect=[send.Result("failed", "busy")] * 7
                                + [send.Result("retry", "busy"), send.Result("pending", "busy"), OSError("busy")]) as attempt):
            for step in range(10):
                send.release_kept(member.id, retries)
                send.release_kept(member.id, retries)
                self.assertEqual(attempt.call_count, step + 1)
                self.assertEqual(retries[member.id], at.timestamp() + (60, 120, 240)[min(step, 2)])
                at = datetime.fromtimestamp(retries[member.id], timezone.utc)
                clock.return_value = at
        with mock.patch.object(send, "now", return_value=at):
            send.release_kept(member.id, retries)
        self.assertEqual(retries, {})
        self.assertEqual([item.text for item in self.relayed], ["Wait for me."])

    def check_absence_window(self, identity: staff.StaffId) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "session_batch_minutes=15\ndelivery_copy_limit=3")
        retries: dict[staff.StaffId, float] = {}
        start = send.now()
        with (mock.patch.object(send, "now", return_value=start) as clock,
              mock.patch.object(review_hold, "start_kept_delivery"), redirect_stderr(io.StringIO())):
            for minutes in (0, 1, 4, 14):
                clock.return_value = start + timedelta(minutes=minutes)
                send.release_kept(identity, retries, ready=True)
                self.assertIn(identity, retries)
                self.assertTrue(review_hold.kept_marker(identity).exists())
                self.assertEqual(self.relayed, [])
            clock.return_value = start + timedelta(minutes=15)
            send.release_kept(identity, retries, ready=True)
            self.assertFalse(review_hold.kept_marker(identity).exists())
            if identity.startswith("peer:"):
                self.assertEqual(retries, {identity: start.timestamp() + 960})
                return
            self.assertEqual(retries, {})
            send.release_kept(identity, retries, ready=True)
            self.assertEqual(retries, {})

    def test_kept_message_for_a_dead_session_goes_to_the_director_once(self) -> None:
        self.session("director", "Director")
        member = replace(self.staff_rows["recipient"], kind="worker", parent=staff.ReportsTo(staff.StaffId("director")))
        self.staff_rows["recipient"] = member
        owner = staff.StaffId("session:recipient")
        for status in ("stopped; pane 7", "closed"):
            closure = roster.WorkerClosure.CONFIRMED if status == "closed" else roster.WorkerClosure.UNCONFIRMED
            worker = roster.RosterEntry(
                "machine", "claude", "worker", member.name, status, roster.CannotReceiveMessages(status),
                "/worker", roster.NoShowrunner(), roster.UnderDirector("unit", "Director", "session:director"),
                roster.WorkerAssignment("review", "/fixture/run"), session=roster.ClaudeSession("recipient"),
                worker_closure=closure)
            send.enqueue(send.Message(owner, "fixture", "", status, None), "busy", send.now(),
                         recipient=send.StableRecipient(owner), kept_after_busy=True)
            retries: dict[staff.StaffId, float] = {}
            with (mock.patch.object(roster, "roster", return_value=roster.Roster([worker], [])),
                  mock.patch.object(roster, "peer_roster", return_value=roster.Roster([], []))):
                send.release_kept(owner, retries)
                self.assertEqual(retries, {})
                self.assertEqual(send.read_queue(send.queue_for(owner)), [])
                send.release_kept(owner, retries, ready=True)
            forwarded, = self.relayed
            self.relayed.clear()
            self.assertTrue(forwarded.to.endswith("director.sock"))
            self.assertIn(status, forwarded.text)

        self.assertEqual(sum(row.get("kept_event") == "handoff" for row in self.log()), 2)

    def test_removed_worker_and_unit_send_one_copy_to_the_saved_director(self) -> None:
        self.session("director", "Director")
        expected: list[str] = []
        for kind in ("worker", "unit"):
            expected.append(kind)
            member = replace(self.staff_rows["recipient"], kind=kind, parent=staff.ReportsTo(staff.StaffId("director")))
            self.staff_rows["recipient"] = member
            owner = send.staff_queue_key(member.id)
            send.enqueue(send.Message(owner, "fixture", "", kind, None), "busy", send.now(),
                         recipient=send.StableRecipient(owner), kept_after_busy=True)
            del self.staff_rows["recipient"]
            self.check_absence_window(member.id)
            parked = send.read_queue(send.queue_path(owner))
            self.assertEqual([row["text"] for row in parked], expected)
            self.assertFalse(any(send.active_kept(row) for row in parked))
            send.release_kept(staff.StaffId("director"), {})
            send.release_kept(staff.StaffId("director"), {})
            forwarded, = self.relayed
            self.relayed.clear()
            self.assertTrue(forwarded.to.endswith("director.sock"))
            self.assertEqual(forwarded.text.splitlines()[-1], kind)
            self.staff_member("recipient", "Recipient")

    def test_a_notice_without_a_live_sender_goes_to_the_holder(self) -> None:
        self.staff_member("origin", "Origin")
        origin, holder = self.staff_rows["origin"], self.staff_rows["id-1"]
        mailbox = send.queue_path(send.staff_queue_key(holder.id))
        _ = write_config_fixture(self.root / "config/send.conf", "session_batch_minutes=15\ndelivery_copy_limit=3")
        _ = self.enterContext(mock.patch.object(review_hold, "start_kept_delivery"))
        _ = self.enterContext(mock.patch.object(staff, "require_duty_holder", return_value=holder))
        with self.subTest(case="removed before the notice"):
            identity = staff.StaffId("session:retired")
            message = send.Message(identity, "Origin", "", "First report.", None,
                                   stamp=send.ClaudeSender(str(origin.current_session)), implicit_sender=True)
            send.enqueue(message, "busy", send.now(), recipient=send.StableRecipient(identity), kept_after_busy=True)
            entry, = send.read_queue(send.queue_for(identity))
            self.assertEqual(entry.get("sender_staff_id"), origin.id)
            del self.staff_rows["origin"]
            entry["kept_notice_at"] = send.now().timestamp()
            _ = send.report_late_kept(send.ConversationRecipient("natedev", "retired"), [entry])
            late, = send.read_queue(mailbox)
            self.assertIn("The retry deadline passed", late["text"])
            mailbox.unlink()
            entry["kept_id"] = "f" * 32
            send.queue_delivery_notice(entry, staff.snapshot(), "no longer exists")
            absent, = send.read_queue(mailbox)
            self.assertIn("First report.", absent["text"])
            self.assertFalse(send.queue_path("staff:origin").exists())
            mailbox.unlink()
        with self.subTest(case="ended after the notice"):
            second: send.QueuedMessage = {
                "time": "", "turn_order": 0, "to": "session:retired", "from": "session:ended", "key": None,
                "summary": "", "text": "Second report.", "reason": "", "kept_id": "e" * 32}
            send.queue_delivery_notice(second, staff.snapshot(), "no longer exists")
            self.assertFalse(mailbox.exists())
            start = send.now()
            with mock.patch.object(send, "now", return_value=start) as clock:
                for minutes in range(0, 60, 15):
                    clock.return_value = start + timedelta(minutes=minutes)
                    send.release_kept(staff.StaffId("session:ended"), {}, ready=True)
            final, = send.read_queue(mailbox)
            self.assertIn("Second report.", final["text"])
            self.assertEqual(final["key"], "missing-recipient:owner:kept-attempt:" + "e" * 32)
            mailbox.unlink()
        with (self.subTest(case="the late notice is refused"),
              mock.patch.object(roster, "roster", return_value=roster.Roster([], [])),
              mock.patch.object(roster, "peer_roster", return_value=roster.Roster([], []))):
            late_row: send.QueuedMessage = {
                "time": "", "turn_order": 0, "to": "session:retired", "from": "codex:ended", "key": None, "summary": "",
                "text": "Third report.", "reason": "", "kept_id": "d" * 32, "kept_notice_at": send.now().timestamp()}
            _ = send.report_late_kept(send.ConversationRecipient("natedev", "retired"), [late_row])
            refused, = send.read_queue(mailbox)
            self.assertIn("Third report.", refused["text"])
            self.assertTrue(send.read_key_states()["group-delay:" + "d" * 32].get("delay_notice_attempted"))
            mailbox.unlink()
        with (self.subTest(case="no receipt confirms the notice"),
              mock.patch.object(send, "send_kept", return_value=send.UncertainRelayDelivery("failed", "timeout"))):
            unconfirmed: send.QueuedMessage = {
                "time": "", "turn_order": 0, "to": "session:retired", "from": "session:writer", "key": None,
                "summary": "", "text": "Fourth report.", "reason": "", "kept_id": "c" * 32}
            self.session("writer", "Writer")
            send.queue_delivery_notice(unconfirmed, staff.snapshot(), "no longer exists")
            for _ in range(send.delivery_copy_limit()):
                _ = send.deliver_kept(staff.StaffId("session:writer"))
            doubtful, = send.read_queue(mailbox)
            self.assertIn("Fourth report.", doubtful["text"])

    def test_removed_staff_and_retired_session_notify_the_sender_once(self) -> None:
        self.session("origin", "Origin")
        for owner in ("staff:recipient", "session:retired"):
            identity = staff.StaffId(owner.removeprefix("staff:"))
            send.enqueue(send.Message(owner, "session:origin", "", "Old report.", None), "busy", send.now(),
                         recipient=send.StableRecipient(owner), kept_after_busy=True)
            _ = self.staff_rows.pop("recipient", None)
            with mock.patch.object(roster, "peer_roster", return_value=roster.Roster([], [])):
                self.check_absence_window(identity)
            send.release_kept(staff.StaffId("session:origin"), {})
            send.release_kept(staff.StaffId("session:origin"), {})
            notice, = self.relayed
            self.relayed.clear()
            self.assertTrue(notice.to.endswith("origin.sock"))
            self.assertEqual(notice.text, f"not delivered: {owner} no longer exists\nMessage: Old report.")

        self.staff_member("origin", "Origin")
        origin = self.staff_rows["origin"]
        for kept in (True, False):
            with self.subTest(sender="a free name", kept=kept):
                identity = staff.StaffId("session:retired")
                message = send.Message(identity, "send.py in unit", "", f"Probe {kept}.", None,
                                       stamp=send.ClaudeSender(str(origin.current_session)))
                send.enqueue(message, "no live session answers to retired", send.now(),
                             recipient=send.StableRecipient(identity), kept_after_busy=kept)
                _ = send.restore_session_retries(send.queue_for(identity))
                self.check_absence_window(identity)
                send.release_kept(origin.id, {})
                notice, = self.relayed
                self.relayed.clear()
                self.assertEqual(notice.text, f"not delivered: session:retired no longer exists\nMessage: Probe {kept}.")
        entry: send.QueuedMessage = {"time": "", "turn_order": 0, "to": "session:retired", "from": "send.py in unit",
                                     "key": None, "summary": "", "text": "Report.", "reason": "", "sender_staff_id": origin.id}
        self.assertEqual(send.queued_reader(entry, staff.StaffSnapshot((origin,))), "staff:origin")
        self.assertEqual(send.queued_reader({**entry, "from": "nightly job"}, staff.StaffSnapshot((origin,))), "")
        retired = replace(origin, kind="producer", unknown_fields={staff.LEGACY_PRODUCER_MARK: {}})
        self.assertEqual(send.queued_reader(entry, staff.StaffSnapshot((retired,))), "")

        owners = {staff.StaffId(f"session:ended-{i}"): staff.StaffId(f"session:origin-{i}") for i in range(7)}
        start = send.now()
        with (mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(time, "monotonic", new=lambda: 100.0),
              mock.patch.object(review_hold, "monotonic", new=lambda: 100.0),
              mock.patch.object(send, "now", return_value=start) as clock,
              mock.patch.object(roster, "roster", return_value=roster.Roster([], [])) as local,
              mock.patch.object(roster, "peer_roster") as peer):
            groups: send.ReleaseGroups = {}
            for owner, sender in owners.items():
                send.enqueue(send.Message(owner, sender, "", owner, None), "busy", start,
                             recipient=send.StableRecipient(owner), kept_after_busy=True)
                groups[owner] = [partial(send.release_kept, owner, {}, ready=True)]
            for minute, checks in ((0, 0), (1, 1), (8, 2), (16, 3)):
                clock.return_value = start + timedelta(minutes=minute)
                peer.return_value = roster.Roster([], ["peer not reached"] if not checks else [])
                local.reset_mock()
                peer.reset_mock()
                send.run_release_groups(groups)
                self.assertEqual((local.call_count, peer.call_count), (1, 1))
                events = {row["to"]: row["detail"] for row in self.log() if row.get("kept_event") == "absence"}
                for owner, sender in owners.items():
                    self.assertEqual(events[owner], f"ABSENT checks={checks}" if checks else "UNRESOLVED checks=0")
                    item, = send.read_queue(send.queue_for(owner))
                    self.assertEqual(send.active_kept(item), checks < 3)
                    self.assertEqual(len(send.read_queue(send.queue_for(sender))), int(checks == 3))
        for owner, sender in owners.items():
            name = sender.removeprefix("session:")
            self.session(name, name)
            send.release_kept(sender, {})
            notice, = self.relayed
            self.relayed.clear()
            self.assertTrue(notice.to.endswith(f"{name}.sock"))
            self.assertEqual(notice.text, f"not delivered: {owner} no longer exists\nMessage: {owner}")

    def test_unreachable_sender_keeps_one_notice_after_the_timer_limit(self) -> None:
        owner = "staff:recipient"
        send.enqueue(send.Message(owner, "session:origin", "", "Report.", None), "busy", send.now(),
                     recipient=send.StableRecipient(owner), kept_after_busy=True)
        del self.staff_rows["recipient"]
        self.check_absence_window(staff.StaffId("recipient"))
        parked, = send.read_queue(send.queue_path(owner))
        self.assertFalse(send.active_kept(parked))
        identity = staff.StaffId("session:origin")
        retries: dict[staff.StaffId, float] = {}
        with mock.patch.object(roster, "peer_roster", return_value=roster.Roster([], [])):
            for step in range(3):
                send.release_kept(identity, retries, ready=True)
                self.assertEqual(identity in retries, step < 2)
        notice, = send.read_queue(send.queue_for(identity))
        self.assertFalse(send.active_kept(notice))
        self.assertEqual(notice["text"], "not delivered: staff:recipient no longer exists\nMessage: Report.")
        self.assertEqual(self.relayed, [])

    def test_permanent_socket_faults_stop_after_three_tries_and_keep_the_body(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "delivery_copy_limit=3")
        self.session("origin", "Origin")
        self.session("recipient", "Recipient")
        identity = staff.StaffId("session:recipient")
        for reason in ("the owner has no messaging socket", "cannot check the messaging socket: [Errno 13] denied"):
            send.enqueue(send.Message(identity, "session:origin", "", reason, None), "busy", send.now(),
                         recipient=send.StableRecipient(identity), kept_after_busy=True)
            retries: dict[staff.StaffId, float] = {}
            failure = send.ClaudeRoutingFailed(unit_lookup.SocketUnavailable(reason))
            with (mock.patch.object(send, "relay_plan", return_value=failure) as plan,
                  mock.patch.object(review_hold, "start_kept_delivery")):
                for step in range(4):
                    send.release_kept(identity, retries, ready=True)
                    self.assertEqual(identity in retries, step < 2)
                self.assertEqual(plan.call_count, 3)
            send.release_kept(staff.StaffId("session:origin"), {})
            notice, = self.relayed
            self.relayed.clear()
            self.assertEqual(notice.text, "not delivered: session:recipient has no usable messaging socket"
                             + "\nMessage: " + reason)
            self.assertIn(reason, send.pending(identity))

    def test_staff_returns_with_a_new_session_after_the_absence_window(self) -> None:
        self.session("origin", "Origin")
        member = self.staff_rows["recipient"]
        owner = send.staff_queue_key(member.id)
        send.enqueue(send.Message(owner, "session:origin", "", "Saved report.", None), "busy", send.now(),
                     recipient=send.StableRecipient(owner), kept_after_busy=True)
        del self.staff_rows["recipient"]
        self.check_absence_window(member.id)
        send.release_kept(staff.StaffId("session:origin"), {})
        notice, = self.relayed
        self.assertIn("Saved report.", notice.text)
        self.session("replacement", "Replacement")
        del self.staff_rows["replacement"]
        self.staff_rows["recipient"] = replace(member, current_session=staff.StaffId("replacement"))
        self.assertIn("Saved report.", send.pending("session:replacement"))
        self.assertEqual(send.pending("session:replacement"), "")

    def test_staff_account_move_delivers_to_the_new_session(self) -> None:
        member = self.staff_rows["recipient"]
        owner = send.staff_queue_key(member.id)
        send.enqueue(send.Message(owner, "session:origin", "", "Account report.", None), "busy", send.now(),
                     recipient=send.StableRecipient(owner), kept_after_busy=True)
        del self.staff_rows["recipient"]
        retries: dict[staff.StaffId, float] = {}
        send.release_kept(member.id, retries)
        self.assertIn(member.id, retries)
        self.session("replacement", "Replacement")
        del self.staff_rows["replacement"]
        self.staff_rows["recipient"] = replace(member, current_session=staff.StaffId("replacement"))
        send.release_kept(member.id, retries, ready=True)
        self.assertEqual(retries, {})
        message, = self.relayed
        self.assertTrue(message.to.endswith("replacement.sock"))
        self.assertEqual(message.text, "Account report.")

    def test_restart_and_resume_keep_the_original(self) -> None:
        for event in ("restart", "resume"):
            native = event
            if event == "resume":
                self.session(native, event)
                (self.root / f"sessions/{native}.json").unlink()
            identity = staff.StaffId("session:" + native)
            send.enqueue(send.Message(identity, "session:origin", "", event, None), "busy", send.now(),
                         recipient=send.StableRecipient(identity), kept_after_busy=True)
            retries: dict[staff.StaffId, float] = {}
            with mock.patch.object(roster, "peer_roster", return_value=roster.Roster([], [])):
                send.release_kept(identity, retries)
                self.assertIn(identity, retries)
                self.assertEqual(self.relayed, [])
                self.session(native, event)
                send.release_kept(identity, retries, ready=True)
            self.assertEqual(retries, {})
            self.assertEqual([item.text for item in self.relayed], [event])
            self.relayed.clear()

    def test_live_session_blocks_retirement_after_staff_removal(self) -> None:
        self.session("recipient", "Recipient")
        owner = "staff:recipient"
        identity = staff.StaffId("recipient")
        send.enqueue(send.Message(owner, "session:origin", "", "Original.", None), "busy", send.now(),
                     recipient=send.StableRecipient(owner), kept_after_busy=True)
        member = self.staff_rows.pop("recipient")
        retries: dict[staff.StaffId, float] = {}
        start = send.now()
        with mock.patch.object(send, "now", return_value=start) as clock:
            for minutes in (0, 5, 20):
                clock.return_value = start + timedelta(minutes=minutes)
                send.release_kept(identity, retries, ready=True)
                self.assertIn(identity, retries)
        self.staff_rows["recipient"] = member
        send.release_kept(identity, retries, ready=True)
        self.assertEqual(retries, {})
        self.assertEqual([item.text for item in self.relayed], ["Original."])

    def test_incomplete_staff_read_cannot_retire_a_mailbox(self) -> None:
        owner = "staff:recipient"
        identity = staff.StaffId("recipient")
        send.enqueue(send.Message(owner, "session:origin", "", "Original.", None), "busy", send.now(),
                     recipient=send.StableRecipient(owner), kept_after_busy=True)
        unreadable = staff.StaffSnapshot((), completeness=staff.StaffCompleteness.INCOMPLETE)
        retries: dict[staff.StaffId, float] = {}
        start = send.now()
        with (mock.patch.object(staff, "authority_snapshot", return_value=unreadable),
              mock.patch.object(send, "now", return_value=start) as clock):
            for minutes in (0, 5, 20):
                clock.return_value = start + timedelta(minutes=minutes)
                send.release_kept(identity, retries, ready=True)
                self.assertIn(identity, retries)
                self.assertEqual(len(send.read_queue(send.queue_path(owner))), 1)
        self.session("recipient", "Recipient")
        send.release_kept(identity, retries, ready=True)
        self.assertEqual(retries, {})
        self.assertEqual([item.text for item in self.relayed], ["Original."])

    def test_keyed_remote_reply_reports_the_archive_and_keeps_the_peer_receipt(self) -> None:
        native = str(uuid4())
        peer = replace(self.claude_row(native, "Peer"), machine="mac")
        (self.root / f"sessions/{native}.json").unlink()
        del self.staff_rows[native]
        address = self.relay_record(os.getpid(), "verify")
        target = "session:" + native
        publish_relay_identity(os.getpid(), "verify", send.STATE / "relay_senders", sender_native_id=target)
        key = "remote-reply"
        args = ["--to", address, "--from", "unknown", "--text", "Reply.", "--key", key, "--once-per-key"]
        reader = self.staff_rows["id-1"]
        with (mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "sender_stamp", return_value=send.UnavailableSender()),
              mock.patch.object(roster, "peer_roster", return_value=roster.Roster([peer], [])),
              mock.patch.object(send, "run", return_value=(255, "", "connection lost")) as ssh,
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO())):
            self.assertEqual(send.main(args), send.EXIT["pending"], output.getvalue())
            self.assertTrue(output.getvalue().startswith("PENDING:"), output.getvalue())
            archive, = (send.STATE / "undelivered-replies").glob("*.jsonl")
            self.assertIn(str(archive), output.getvalue())
            self.assertEqual(send.read_queue(archive)[0]["text"], "Reply.")
            notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
            self.assertIn(str(archive), notice["text"])
            destination = send.read_key_states()[key].get("once_remote")
            self.assertEqual(destination, {"host": "mac", "recipient": target})
            ssh.assert_called_once()
            with mock.patch.object(send, "remote_once_receipt", return_value=True) as receipt:
                self.assertEqual(send.main(args), 0)
                receipt.assert_called_once_with(destination, key)
            ssh.assert_called_once()
            self.assertTrue(send.once_accepted(key))

    def test_unconfirmed_remote_socket_reply_requires_a_notice_address(self) -> None:
        target = "session:remote"
        options = send.parse(["--machine", "mac", "--to", target, "--from", "unknown", "--text", "Reply."])
        message = send.Message(target, "unknown", "Report", "Reply.", None, socket_reply=True)
        reader = self.staff_rows["id-1"]
        with (mock.patch.object(staff, "require_duty_holder", return_value=reader),
              mock.patch.object(send, "run", return_value=(255, "", "connection lost")) as ssh,
              mock.patch.object(review_hold, "start_kept_delivery") as start):
            result = send.remote(message, "mac", options)
        ssh.assert_called()
        self.assertEqual(result.outcome, "pending", result.detail)
        self.assertIn("no address for a delivery notice", result.detail)
        start.assert_called_once_with(reader.id)
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        archive, = (send.STATE / "undelivered-replies").glob("*.jsonl")
        self.assertIn(str(archive), notice["text"])
        self.assertEqual(send.read_queue(archive)[0]["text"], "Reply.")

    def peer_after_ssh_failure(self, target: str, summary: str = "Report") -> staff.StaffId:
        options = send.parse(["--machine", "mac", "--to", target, "--from", "session:origin", "--text", "Report."])
        with (mock.patch.object(send, "run", return_value=(255, "", "connection refused")),
              mock.patch.object(review_hold, "start_kept_delivery") as start):
            result = send.remote(send.Message(target, "session:origin", summary, "Report.", None), "mac", options)
            self.assertEqual(result.outcome, "kept", result.detail)
            start.assert_called_once()
            identity = cast(staff.StaffId, start.call_args.args[0])
            self.assertTrue(identity.startswith("peer:"))
            return identity

    def peer_command(self, command: list[str], text: str, _timeout: float) -> tuple[int, str, str]:
        args = shlex.split(command[-1])[2:]
        with (mock.patch.dict(os.environ, {"SSH_CONNECTION": "fixture"}),
              mock.patch.object(send, "machine", return_value="mac"),
              mock.patch.object(send, "STATE", self.root / "peer-state"),
              redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
            if args == ["receive-parked"]:
                with mock.patch.object(sys, "stdin", io.StringIO(text)):
                    code = send.main(args)
            else:
                self.assertIn("--forwarded-kept", args)
                code = send.main([*args, "--text", text])
        return code, out.getvalue(), err.getvalue()

    def test_peer_socket_errors_stop_after_three_replies(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "delivery_copy_limit=3")
        self.session("origin", "Origin")
        for reason, summary in (("the owner has no messaging socket", "Report"),
                                ("cannot check the messaging socket: [Errno 13] denied", "")):
            identity = self.peer_after_ssh_failure("session:recipient", summary)
            retries: dict[staff.StaffId, float] = {}
            with (mock.patch.object(send, "run", side_effect=self.peer_command) as ssh,
                  mock.patch.object(unit_lookup, "checked_conversation", return_value=unit_lookup.UnknownUnit(reason)),
                  mock.patch.object(review_hold, "start_kept_delivery")):
                for _ in range(3):
                    send.release_kept(identity, retries, ready=True)
                self.assertEqual(ssh.call_count, 3)
                self.assertFalse(review_hold.kept_marker(identity).exists())
                with mock.patch.object(send, "now", return_value=datetime.fromtimestamp(retries[identity], timezone.utc)):
                    send.release_kept(identity, retries)
                self.assertEqual(retries, {})
                self.assertEqual(ssh.call_count, 4)
            send.release_kept(staff.StaffId("session:origin"), {})
            notice, = self.relayed
            self.relayed.clear()
            self.assertEqual(notice.text, "not delivered: session:recipient has no usable messaging socket"
                             + "\nMessage: " + (summary or "Report.")
                             + f"\nIf the peer refuses the transfer, recover the message from {send.queue_path(identity)}")

    def test_retired_peer_session_sends_one_notice_after_ssh_recovers(self) -> None:
        self.session("origin", "Origin")
        identity = self.peer_after_ssh_failure("session:retired")
        with (mock.patch.object(send, "run", side_effect=self.peer_command) as ssh,
              mock.patch.object(roster, "peer_roster", return_value=roster.Roster([], []))):
            self.check_absence_window(identity)
            self.assertEqual(ssh.call_count, 5)
            with mock.patch.object(send, "now", return_value=send.now() + timedelta(minutes=17)):
                send.release_kept(identity, {})
            self.assertEqual(ssh.call_count, 6)
        self.assertEqual(send.read_queue(send.queue_path(identity)), [])
        send.release_kept(staff.StaffId("session:origin"), {})
        notice, = self.relayed
        self.assertEqual(notice.text, "not delivered: session:retired no longer exists\nMessage: Report"
                         + f"\nIf the peer refuses the transfer, recover the message from {send.queue_path(identity)}")
        self.session("retired", "Resumed")
        self.assertEqual(send.pending("session:retired"), "")
        with mock.patch.object(send, "STATE", self.root / "peer-state"):
            self.assertIn("Report.", send.pending("session:retired"))
            self.assertEqual(send.pending("session:retired"), "")

    def test_incomplete_staff_reads_preserve_the_notice_budget(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "delivery_copy_limit=3")
        self.session("recipient", "Recipient")
        identity = staff.StaffId("recipient")
        owner = send.staff_queue_key(identity)
        notice = send.Message(owner, "send.py", "Notice", "Delivery notice.", "missing-recipient:test", once_per_key=True)
        send.enqueue(notice, "delivery notice", send.now(), recipient=send.StableRecipient(owner), kept_after_busy=True)
        row, = send.read_queue(send.queue_path(owner))
        key = send.kept_attempt_key(row)
        retries: dict[staff.StaffId, float] = {}
        unreadable = staff.StaffSnapshot((), completeness=staff.StaffCompleteness.INCOMPLETE)
        with mock.patch.object(staff, "authority_snapshot", return_value=unreadable):
            for _ in range(4):
                send.release_kept(identity, retries, ready=True)
                self.assertIn(identity, retries)
                self.assertEqual(send.delivery_copies([key], owner), 0)
        send.release_kept(identity, retries, ready=True)
        self.assertEqual(retries, {})
        self.assertEqual([item.text for item in self.relayed], ["Delivery notice."])

    def test_old_staff_entry_parks_and_the_next_entry_gets_its_own_check(self) -> None:
        self.session("origin", "Origin")
        identity = staff.StaffId("recipient")
        owner = send.staff_queue_key(identity)
        send.enqueue(send.Message(owner, "session:origin", "", "Old report.", None), "busy", send.now(),
                     recipient=send.StableRecipient(owner), kept_after_busy=True)
        path = send.queue_path(owner)
        row, = send.read_queue(path)
        del row["recipient_session"]
        _ = path.write_text(json.dumps(row) + "\n")
        send.enqueue(send.Message(owner, "session:origin", "", "New report.", None), "busy", send.now(),
                     recipient=send.StableRecipient(owner), kept_after_busy=True)
        del self.staff_rows["recipient"]
        retries: dict[staff.StaffId, float] = {}
        with mock.patch.object(review_hold, "start_kept_delivery"):
            send.release_kept(identity, retries)
        old, new = send.read_queue(path)
        self.assertFalse(send.active_kept(old))
        self.assertTrue(send.active_kept(new))
        self.assertTrue(review_hold.kept_marker(identity).exists())
        send.release_kept(staff.StaffId("session:origin"), {})
        first, = self.relayed
        self.assertIn("Old report.", first.text)
        self.assertNotIn("no longer exists", first.text)
        self.relayed.clear()
        self.check_absence_window(identity)
        send.release_kept(staff.StaffId("session:origin"), {})
        second, = self.relayed
        self.assertIn("New report.", second.text)
        self.session("recipient", "Recipient")
        self.assertIn("Old report.", send.pending("session:recipient"))
        self.assertEqual(send.pending("session:recipient"), "")

    def test_native_resume_after_the_absence_window_reads_the_body_once(self) -> None:
        self.session("origin", "Origin")
        for owner in ("session:late", "codex:later"):
            identity = staff.StaffId(owner)
            send.enqueue(send.Message(owner, "session:origin", "", "First line.\nSecond line.", None), "busy",
                         send.now(), recipient=send.StableRecipient(owner), kept_after_busy=True)
            with (mock.patch.object(roster, "peer_roster", return_value=roster.Roster([], [])),
                  mock.patch.object(codex_daemon, "daemons", return_value=[])):
                self.check_absence_window(identity)
            send.release_kept(staff.StaffId("session:origin"), {})
            notice, = self.relayed
            self.relayed.clear()
            self.assertEqual(notice.text, f"not delivered: {owner} no longer exists\nMessage: First line.")
            with mock.patch.object(send, "now", return_value=send.now() + timedelta(minutes=20)):
                if owner.startswith("session:"):
                    self.session("late", "Resumed")
                    target: str | send.CodexQueueOwner = owner
                else:
                    target = send.CodexQueueOwner("later")
                self.assertIn("Second line.", send.pending(target))
                self.assertEqual(send.pending(target), "")

            records = [row for row in self.log() if row.get("kept_event") and row["to"] == owner]
            self.assertEqual([row["kept_event"] for row in records], ["absence"] * 5 + ["parked"])
            self.assertEqual([row["detail"] for row in records[:-1]], [f"ABSENT checks={i}" for i in range(1, 6)])

    def test_refused_parked_transfer_stops_and_preserves_the_body(self) -> None:
        self.check_refused_transfer(director=False)

    def test_refused_peer_transfer_notifies_the_saved_director_and_the_sender(self) -> None:
        self.check_refused_transfer(director=True)

    def check_refused_transfer(self, *, director: bool) -> None:
        self.session("origin", "Origin")
        if director:
            self.session("director", "Director")
            self.staff_rows["recipient"] = replace(self.staff_rows["recipient"], kind="worker",
                                                   parent=staff.ReportsTo(staff.StaffId("director")))
        identity = self.peer_after_ssh_failure("session:recipient" if director else "session:retired")
        path = send.queue_path(identity)
        if director:
            del self.staff_rows["recipient"]
        with (mock.patch.object(send, "run", side_effect=self.peer_command),
              mock.patch.object(roster, "peer_roster", return_value=roster.Roster([], []))):
            self.check_absence_window(identity)
        if director:
            send.release_kept(staff.StaffId("director"), {})
            forwarded, = self.relayed
            self.assertTrue(forwarded.to.endswith("director.sock"))
            self.assertIn("Report.", forwarded.text)
        else:
            send.release_kept(staff.StaffId("session:origin"), {})
            notice, = self.relayed
            self.assertIn(str(path), notice.text)

        def refuse(command: list[str], body: str, _timeout: float) -> tuple[int, str, str]:
            self.assertTrue(command[-1].endswith(" receive-parked"))
            with mock.patch.dict(os.environ), redirect_stdout(io.StringIO()) as reply:
                _ = os.environ.pop("SSH_CONNECTION", None)
                code = send.receive_parked_message(body)
            return code, reply.getvalue(), ""

        with (mock.patch.object(send, "run", side_effect=refuse) as ssh,
              mock.patch.object(send, "now", return_value=send.now() + timedelta(minutes=17))):
            send.release_kept(identity, {})
            send.release_kept(identity, {})
            ssh.assert_called_once()
        saved, = send.read_queue(path)
        self.assertFalse(send.parked_peer(saved))
        self.assertEqual(saved["text"], "Report.")
        send.release_kept(staff.StaffId("session:origin"), {})
        self.assertEqual(len(self.relayed), 2 if director else 1)
        notice = self.relayed[-1]
        self.assertTrue(notice.to.endswith("origin.sock"))
        self.assertIn("Message: Report", notice.text)
        self.assertIn(str(path), notice.text)

    def test_removed_peer_staff_parks_once_during_an_ssh_outage(self) -> None:
        self.session("origin", "Origin")
        identity = self.peer_after_ssh_failure("staff:recipient")
        del self.staff_rows["recipient"]
        with (mock.patch.object(send, "run", return_value=(255, "", "connection refused")),
              mock.patch.object(roster, "peer_roster", return_value=roster.Roster([], ["peer not reached"]))):
            self.check_absence_window(identity)
        parked, = send.read_queue(send.queue_path(identity))
        self.assertFalse(send.active_kept(parked))
        send.release_kept(staff.StaffId("session:origin"), {})
        notice, = self.relayed
        self.assertIn("Message: Report", notice.text)
        self.assertNotIn("no longer exists", notice.text)
        self.assertEqual(parked.get("peer_host"), "mac")
        self.session("recipient", "Recipient")
        options = send.parse(["--machine", "mac", "--to", "session:origin", "--from", "fixture", "--text", "Next."])
        lose_reply = True

        def contact(command: list[str], text: str, timeout: float) -> tuple[int, str, str]:
            if command[-1].endswith(" receive-parked"):
                self.assertEqual(timeout, send.delivery_timeout())
                reply = self.peer_command(command, text, timeout)
                return (255, "", "reply lost") if lose_reply else reply
            return 0, "SENT: accepted", ""
        retries: dict[staff.StaffId, float] = {}
        tick = send.now() + timedelta(minutes=17)
        with (mock.patch.object(send, "run", side_effect=contact) as ssh,
              mock.patch.object(send, "now", return_value=tick) as clock):
            message = send.Message("session:origin", "fixture", "", "Next.", None)
            self.assertEqual(send.remote(message, "mac", options).outcome, "sent")
            self.assertEqual(ssh.call_count, 1)
            send.release_kept(identity, retries)
            self.assertEqual(ssh.call_count, 2)
            self.assertEqual(retries, {identity: tick.timestamp() + 120})
            self.assertEqual(send.read_queue(send.queue_path(identity)), [parked])
            with mock.patch.object(send, "STATE", self.root / "peer-state"):
                self.assertIn("Report.", send.pending("session:recipient"))
            lose_reply = False
            clock.return_value = tick + timedelta(seconds=120)
            send.release_kept(identity, retries)
            self.assertEqual(retries, {})
        self.assertEqual(send.read_queue(send.queue_path(identity)), [])
        with mock.patch.object(send, "STATE", self.root / "peer-state"):
            self.assertEqual(send.pending("session:recipient"), "")

    def test_unknown_native_address_waits_for_ssh_and_reaches_the_peer(self) -> None:
        native = str(uuid4())
        peer = replace(self.claude_row(native, "Peer"), machine="mac")
        (self.root / f"sessions/{native}.json").unlink()
        del self.staff_rows[native]
        identity = staff.StaffId("session:" + native)
        start = send.now()
        with (mock.patch.object(roster, "peer_roster", return_value=roster.Roster([], ["peer not reached"])) as lookup,
              mock.patch.object(send, "_peer_has_live_session", return_value=False),
              mock.patch.object(review_hold, "start_kept_delivery"), redirect_stderr(io.StringIO()),
              mock.patch.object(send, "now", return_value=start) as clock,
              mock.patch.object(send, "remote", return_value=send.Result("sent", "accepted")) as remote_send):
            result = send.send(send.parse(["--to", identity, "--from", "session:origin", "--text", "Report."]))
            self.assertEqual(result.outcome, "kept", result.detail)
            retries: dict[staff.StaffId, float] = {}
            for minutes in (0, 4, 20):
                clock.return_value = start + timedelta(minutes=minutes)
                send.release_kept(identity, retries, ready=True)
                self.assertIn(identity, retries)
            lookup.return_value = roster.Roster([peer], [])
            send.release_kept(identity, retries, ready=True)
            remote_send.assert_called_once()
            self.assertEqual(retries, {})
        self.assertEqual(send.read_queue(send.queue_for(identity)), [])

    def test_known_session_waits_for_a_readable_registry(self) -> None:
        identity = staff.StaffId("session:recipient")
        registry = sessions.RegistryRead((), (self.root / "sessions",))
        with (mock.patch.object(sessions, "read_registry", return_value=registry),
              mock.patch.object(roster, "roster", return_value=roster.Roster([], [])),
              mock.patch.object(unit_lookup, "checked_conversation", return_value=unit_lookup.ProvedAbsentUnit()),
              mock.patch.object(review_hold, "start_kept_delivery") as start):
            result = send.send(local_options(["--to", identity, "--from", "fixture", "--text", "Read this."]))
            self.assertEqual(result.outcome, "kept", result.detail)
            start.assert_called_once_with(identity)
        self.session("recipient", "Recipient")
        _ = send.release_waiting_batches({})
        self.assertEqual([item.text for item in self.relayed], ["Read this."])

    def test_session_waits_for_the_peer_roster_before_the_first_copy(self) -> None:
        peer = replace(self.claude_row("recipient", "Recipient"), machine="mac")
        (self.root / "sessions/recipient.json").unlink()
        identity = staff.StaffId("session:recipient")
        with (mock.patch.object(roster, "roster", return_value=roster.Roster([], [])),
              mock.patch.object(roster, "peer_roster", return_value=roster.Roster([], ["peer not reached"])) as lookup,
              mock.patch.object(send, "_peer_has_live_session", return_value=False),
              mock.patch.object(review_hold, "start_kept_delivery") as start,
              mock.patch.object(send, "remote", return_value=send.Result("sent", "accepted")) as remote_send):
            result = send.send(send.parse(["--to", identity, "--from", "fixture", "--text", "Peer report."]))
            self.assertEqual(result.outcome, "kept", result.detail)
            start.assert_called_once_with(identity)
            self.assertEqual(len(send.read_queue(send.queue_for(identity))), 1)
            remote_send.assert_not_called()
            lookup.return_value = roster.Roster([peer], [])
            _ = send.release_waiting_batches({})
            remote_send.assert_called_once()
            self.assertEqual(cast(send.Message, remote_send.call_args.args[0]).text, "Peer report.")
            self.assertEqual(send.read_queue(send.queue_for(identity)), [])

        del self.staff_rows["recipient"]
        for live in (False, True):
            with (self.subTest(live=live),
                  mock.patch.object(review_hold, "start_kept_delivery"),
                  mock.patch.object(roster, "roster", return_value=roster.Roster([], [])),
                  mock.patch.object(roster, "peer_roster", side_effect=[
                      roster.Roster([peer], []), roster.Roster([peer] if live else [], [])]) as lookup,
                  mock.patch.object(send, "remote", return_value=send.Result("sent", "accepted")) as remote_send):
                if not live:
                    send.enqueue(send.Message(identity, "fixture", "", "Check again.", None), "busy", send.now(),
                                 recipient=send.StableRecipient(identity), kept_after_busy=True)
                _ = send.release_waiting_batches({})
                self.assertEqual(lookup.call_count, 2)
                self.assertEqual(remote_send.call_count, int(live))
                self.assertEqual(len(send.read_queue(send.queue_for(identity))), int(not live))

    def test_send_excludes_other_client_warnings(self) -> None:
        other = roster.CodexClientWarning("Another window has no claim.")
        thread = self.warning_target()
        row = self.daemon_row(thread)
        self.session("recipient", "Recipient")
        with (mock.patch.object(roster, "roster", return_value=roster.Roster([row], [], [other])),
              redirect_stderr(io.StringIO()) as errors):
            for address in ("codex:" + thread, "session:recipient"):
                result = send.send(local_options(["--to", address, "--from", "fixture", "--text", address]))
                self.assertEqual(result.outcome, "sent", result.detail)
                self.assertNotIn(other, result.detail)
            self.assertNotIn(other, errors.getvalue())

    def test_unknown_address_with_a_client_warning_is_refused(self) -> None:
        address = "codex:" + fixture_runtime_id("wrong-address")
        warning = roster.CodexClientWarning("Another window has no claim.")
        with (mock.patch.object(roster, "roster", return_value=roster.Roster([], [], [warning])),
              mock.patch.object(review_hold, "start_kept_delivery") as start,
              redirect_stderr(io.StringIO()) as errors):
            result = send.send(local_options(["--to", address, "--from", "fixture", "--text", "Report."]))
            self.assertEqual(result.outcome, "refused", result.detail)
            self.assertNotIn(warning, errors.getvalue())
            start.assert_not_called()

    def test_peer_client_warning_does_not_hide_an_unknown_address(self) -> None:
        address = "codex:" + fixture_runtime_id("wrong-peer-address")
        warning = roster.CodexClientWarning("codex:other. Another window has no claim.")
        snapshot = roster.RosterSnapshot(roster.Roster([], [], [warning]))
        peer = roster.RosterSnapshot.decode_peer(snapshot.encode()).result
        with (mock.patch.object(roster, "peer_roster", return_value=peer),
              redirect_stderr(io.StringIO()) as errors, self.assertRaises(send.RecipientNameMissing)):
            _ = send.resolve_recipient(address, send.LocalThenPeer(), roster.Roster([], []))
        self.assertNotIn(warning, errors.getvalue())

    def test_busy_lock_keeps_a_waiting_codex_message_for_the_recipient(self) -> None:
        thread = fixture_runtime_id("busy-client")
        address = "codex:" + thread
        row = self.daemon_row(thread)
        waiting = replace(row, reach=roster.WaitingForCodexClient(address))
        member = self.staff_rows[thread]
        with (mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(roster, "roster", return_value=roster.Roster([waiting], [])) as read,
              mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.Queued()) as queue):
            for busy, outcome in ((TimeoutError("busy"), "queued"), (BlockingIOError(errno.EAGAIN, "busy"), "kept")):
                with self.subTest(busy=busy):
                    read.return_value = roster.Roster([waiting], [])
                    queue.reset_mock()
                    with mock.patch.object(review_hold, "pause_lock", side_effect=busy):
                        result = send.send(local_options(["--to", address, "--from", "fixture", "--text", "Busy report."]))
                    self.assertEqual(result.outcome, outcome, result.detail)
                    entry, = self.kept_entries(member)
                    self.assertEqual(entry["text"], "Busy report.", result.detail)
                    queue.assert_not_called()
                    read.return_value = roster.Roster([row], [])
                    self.assertEqual(send.deliver_kept(member.id), 0)
                    queue.assert_called_once()
                    self.assertIn("Busy report.", cast(str, queue.call_args.args[2]))
                    self.assertEqual(self.kept_entries(member), [])

    def test_accepted_daemon_message_tells_the_sender_to_avoid_a_duplicate(self) -> None:
        address = "codex:" + self.warning_target()
        result = send.send(local_options(["--to", address, "--from", "fixture", "--text", "Report."]))
        self.assertEqual(result.outcome, "sent", result.detail)
        self.assertIn("accepted", result.detail)
        self.assertIn("Arrival is not sure", result.detail)
        self.assertIn("Do not send it again", result.detail)

    def test_daemon_delivery_checks_the_fixture_process_list(self) -> None:
        thread = fixture_runtime_id("daemon-check")
        _ = self.enterContext(cast(AbstractContextManager[object], mock.patch.dict(
            os.environ, fake_unit_host.environment(self.root))))
        self.daemon_owner().home.mkdir(exist_ok=True)
        fake_unit_host.process(os.environ, 1234, 1, ["codex", "resume", thread],
                               {"CODEX_HOME": str(self.daemon_owner().home)})
        row = self.daemon_row(thread)
        with (mock.patch.object(roster, "roster", return_value=roster.Roster([row], [])),
              mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.Queued()) as queue):
            result = send.send(local_options(["--to", "codex:" + thread, "--from", "fixture", "--text", "Report."]))
            self.assertEqual(result.arrival, codex_daemon.ClientPresence.ATTACHED)
            queue.assert_called_once()

    def test_window_changes_thread_after_resume(self) -> None:
        thread = self.warning_target()
        home = self.daemon_owner().home
        fake_unit_host.process(os.environ, 1234, 1, ["codex", "resume", fixture_runtime_id("first")],
                               {"CODEX_HOME": str(home)})
        with mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.Queued()) as queue:
            result = send.send(local_options(["--to", "codex:" + thread, "--from", "fixture", "--text", "Report."]))
            self.assertEqual(result.outcome, "sent", result.detail)
            queue.assert_called_once()
            self.assertIn("Arrival is not sure", result.detail)
            self.assertIn(thread, result.detail)

    def test_client_account_alias(self) -> None:
        thread = fixture_runtime_id("alias")
        owner = self.daemon_owner()
        owner.socket.parent.mkdir(parents=True, exist_ok=True)
        alias = self.root / "alias"
        alias.symlink_to(owner.home)
        environment = {**fake_unit_host.environment(self.root), "ROSTER_CODEX_SOCKET": str(owner.socket),
                       "ROSTER_RUN_ROOT": str(self.root / "runs")}
        fake_unit_host.process(environment, 1234, 1, ["codex", "resume", thread], {"CODEX_HOME": str(alias)})
        session = codex_daemon.DaemonSession(thread, str(self.root), "idle", user_thread=True)
        with (mock.patch.dict(os.environ, environment),
              mock.patch.object(codex_daemon, "loaded_sessions", return_value=[session])):
            self.assertEqual(client_attached(owner, thread), codex_daemon.ClientPresence.ATTACHED)
            found = read_roster(os.environ, roster.ThisMachine())
            row = next(row for row in found.entries if row.thread == roster.CodexThread(thread))
            self.assertEqual(row.reach, roster.Messageable("codex:" + thread))
            alias.unlink()
            alias.symlink_to(alias)
            self.assertIsInstance(client_attached(owner, thread), codex_daemon.UnknownClient)

    def test_pane_identity_survives_another_client_start_or_exit(self) -> None:
        thread = fixture_runtime_id("pane")
        home = self.daemon_owner().home
        environment = fake_unit_host.environment(self.root)
        fake_unit_host.process(environment, 1234, 1, ["codex", "resume", thread], {"CODEX_HOME": str(home)})
        session = codex_daemon.DaemonSession(thread, str(self.root), "idle", user_thread=True)
        with (mock.patch.dict(os.environ, environment),
              mock.patch.object(codex_daemon, "loaded_sessions", return_value=[session])):
            for starts in (True, False):
                scan = pane_reader.codex_process_scan()
                fake_unit_host.process(environment, 1235, 1, ["codex"] if starts else ["sh"],
                                       {"CODEX_HOME": str(self.root / "other")})
                with self.subTest(starts=starts), pane_reader.use_codex_scan(scan):
                    self.assertEqual(pane_reader._daemon_thread(home, 1234).id, thread)  # pyright: ignore[reportPrivateUsage]

    def test_returning_client_reads_waiting_message_at_session_start(self) -> None:
        thread = self.warning_target()
        home = self.daemon_owner().home
        fake_unit_host.process(os.environ, 1234, 1, ["sh"], {})
        result = send.send(local_options(["--to", "codex:" + thread, "--from", "fixture", "--text", "Saved report."]))
        self.assertEqual(result.outcome, "kept", result.detail)
        fake_unit_host.process(os.environ, 1234, 1, ["codex", "resume", thread], {"CODEX_HOME": str(home)})
        hook = Path(__file__).parents[1] / "hooks/codex-queue-drain.py"
        payload = json.dumps({"hook_event_name": "SessionStart", "session_id": thread})
        with (mock.patch.dict(os.environ, {"CODEX_HOME": str(home)}), mock.patch.object(sys, "stdin", io.StringIO(payload)),
              redirect_stdout(io.StringIO()) as output, mock.patch.object(pane_reader, "codex_process_scan") as scan):
            self.assertEqual(cast(Callable[[], int], runpy.run_path(str(hook))["main"])(), 0)
            scan.assert_not_called()
        self.assertIn("Saved report.", output.getvalue())
        self.assertEqual(send.read_queue(send.queue_for(staff.StaffId("codex:" + thread))), [])

    def test_client_exits_during_daemon_initialization(self) -> None:
        thread = fixture_runtime_id("exit-at-initialize")
        address = f"codex:{thread}"
        environment = fake_unit_host.environment(self.root)
        daemon = self.daemon_owner()
        daemon.socket.parent.mkdir(parents=True, exist_ok=True)
        fake_unit_host.process(environment, 1234, 1, ["codex", "resume", thread], {"CODEX_HOME": str(daemon.home)})
        observed = roster.Roster([self.daemon_row(thread)], [])
        submissions: list[str] = []

        def disconnect(connection: socket.socket) -> None:
            initialize = receive_frame(connection)
            fake_unit_host.process(environment, 1234, 1, ["sh"], {})
            reply(connection, initialize, {})
            self.assertEqual(receive_frame(connection)["method"], "initialized")
            try:
                request = receive_frame(connection)
            except EOFError:
                return
            submissions.append(str(request["method"]))
            reply(connection, request, {})

        with (mock.patch.dict(os.environ, environment), FakeDaemon(daemon.socket, disconnect),
              mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(review_hold, "start_kept_delivery")):
            result = send.send(local_options(["--to", address, "--from", "fixture", "--text", "Thread report."]))
        self.assertEqual(result.outcome, "kept", result.detail)
        self.assertEqual(submissions, [])
        self.assertEqual(len(send.read_queue(send.queue_for(staff.StaffId(address)))), 1)

    def warning_target(self, *, attached: bool = False) -> str:
        self.daemon_owner().home.mkdir(exist_ok=True)
        thread = fixture_runtime_id("uncertain")
        environment = fake_unit_host.environment(self.root)
        fake_unit_host.process(environment, 1234, 1, ["codex", "resume", thread],
                               {"CODEX_HOME": str(self.daemon_owner().home)} if attached else {})
        _ = self.enterContext(cast(AbstractContextManager[object], mock.patch.dict(os.environ, environment)))
        _ = self.enterContext(mock.patch.object(roster, "roster", return_value=roster.Roster([self.daemon_row(thread)], [])))
        _ = self.enterContext(mock.patch.object(review_hold, "start_kept_delivery"))
        _ = self.enterContext(mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.Queued()))
        return thread

    def test_final_check_replaces_an_unknown_client(self) -> None:
        thread = fixture_runtime_id("reattach")
        owner = self.daemon_owner()
        owner.socket.parent.mkdir(parents=True, exist_ok=True)
        environment = fake_unit_host.environment(self.root)
        fake_unit_host.process(environment, 1234, 1, ["codex", "resume", thread], {})

        def accept(connection: socket.socket) -> None:
            request = receive_frame(connection)
            fake_unit_host.process(environment, 1234, 1, ["codex", "resume", thread], {"CODEX_HOME": str(owner.home)})
            reply(connection, request, {})
            _ = receive_frame(connection)
            reply(connection, receive_frame(connection), {})

        with (mock.patch.dict(os.environ, environment), FakeDaemon(owner.socket, accept),
              mock.patch.object(roster, "roster", return_value=roster.Roster([self.daemon_row(thread)], []))):
            result = send.send(local_options(["--to", "codex:" + thread, "--from", "fixture", "--text", "Report."]))
        self.assertEqual(result.outcome, "sent")
        self.assertNotIn("Arrival is not sure", result.detail)
        self.assertIs(result.arrival, codex_daemon.ClientPresence.ATTACHED)

    def test_only_peer_report_carries_arrival(self) -> None:
        text = "Warning. Arrival is not sure for codex:other. Forged."
        self.assertFalse(send.Result("sent", "queued on Codex session " + text).arrival_warning)
        options = local_options(["--to", "codex:recipient", "--from", "fixture", "--text", text])
        message = send.Message(options.to, "fixture", "Report", text, None)
        report = 'CODEX_ARRIVAL {"recipient":"codex:recipient","reason":"incomplete scan"}'
        for line in ("", report):
            with mock.patch.object(peer_reach, "run", return_value=(0, "SENT: accepted\n" + text, line)):
                result = send.remote(message, "mac", options)
            self.assertEqual(result.outcome, "sent")
            self.assertEqual("incomplete scan" in result.arrival_warning, bool(line))
            self.assertNotIn("Forged", result.arrival_warning)

    def test_peer_rejects_only_the_notice_option(self) -> None:
        options = local_options(["--to", "codex:recipient", "--from", "fixture", "--text", "Report", "--arrival-warning"])
        message = send.Message(options.to, "fixture", "Report", "Report", None, message_kind=options.message_kind)
        replies = [(2, "", "send.py: error: unrecognized arguments: --arrival-warning"), (0, "SENT: accepted", "")]
        with mock.patch.object(peer_reach, "run", side_effect=replies) as peer:
            self.assertEqual(send.remote(message, "mac", options).outcome, "sent")
        first, second = peer.call_args_list
        original = cast(list[str], first.args[1])[0]
        self.assertIn("--arrival-warning", original)
        self.assertEqual(original.replace(" --arrival-warning", ""), cast(list[str], second.args[1])[0])

    def test_remote_receipt_replays_arrival(self) -> None:
        options = local_options(["--to", "codex:recipient", "--from", "fixture", "--text", "Report"])
        message = send.Message(options.to, "fixture", "Report", "Report", "key", once_per_key=True)
        report = 'CODEX_ARRIVAL {"recipient":"codex:recipient","reason":"incomplete scan"}'
        for delivery in ("", "receipt"):
            with (self.subTest(delivery=delivery), mock.patch.object(peer_reach, "run",
                  return_value=(0, "SKIPPED: " + send.ONCE_ACCEPTED, report))):
                result = send.remote(message, "mac", options._replace(once_per_key=True, delivery_id=delivery))
                self.assertEqual(result.outcome, "skipped")
                self.assertIn("incomplete scan", result.arrival_warning)

    def test_peer_replays_arrival_after_a_lost_reply(self) -> None:
        options = local_options(["--to", "codex:recipient", "--from", "fixture", "--text", "Report"])
        options = options._replace(peer_receipt="lost", forwarded_kept=True)
        arrival = codex_daemon.UnknownClient("scan incomplete", options.to)
        with mock.patch.object(send, "send_with_membership", return_value=send.Result("sent", "OK", arrival=arrival)) as submit:
            self.assertEqual(send.send(options).outcome, "sent")
            repeated = send.send(options)
            self.assertEqual(repeated.outcome, "skipped")
            submit.assert_called_once()
            self.assertEqual(repeated.arrival, arrival)
            with send.key_states() as states:
                states["peer-results"]["peer_results"] = {"lost": "accepted"}
            self.assertIs(send.send(options).arrival, codex_daemon.ClientPresence.UNCHECKED)

    def test_unknown_client_survives_queue_failure(self) -> None:
        target = send.CodexSessionRecipient("codex:recipient", "recipient", "Recipient", self.daemon_owner())
        message = send.Message(target.address, "fixture", "Report", "Report", None)
        arrival = codex_daemon.UnknownClient("scan incomplete", target.address)
        for failure in (codex_daemon.QueueTimedOut(1, True, arrival), codex_daemon.QueueTimedOut(1, False, arrival),
                        codex_daemon.QueueFailed("refused", arrival)):
            with self.subTest(failure=failure), mock.patch.object(codex_daemon, "queue", return_value=failure):
                result = send.deliver_codex(message, target, 10, selection=send.RosterLookup(target.address))
                self.assertEqual(result.arrival, arrival)

    def test_notice_failure_keeps_the_body_and_arrival(self) -> None:
        arrival = codex_daemon.UnknownClient("incomplete", "codex:absent-from-roster")
        options = local_options(["--to", "codex:absent-from-roster", "--from", "send.py", "--text", "Report"])
        warning = send.arrival_notice(options.to, "receipt", arrival.warning, "Report")
        for kind in (review_hold.SessionMessageKind.ORDINARY, warning.message_kind):
            with (self.subTest(kind=kind), mock.patch.object(send, "_attempt_send",
                  return_value=send.RecipientNotReached("failed", "Offline", arrival=arrival)),
                  mock.patch.object(send, "keep_for_reader", return_value=send.Result("kept", "Saved")) as reader):
                result = send.send_with_membership(options._replace(message_kind=kind))
                self.assertEqual(result.outcome, "kept")
                self.assertEqual(reader.call_args.args[2], "Report")
                self.assertEqual(result.arrival, arrival)

    def test_staff_timeout_keeps_arrival(self) -> None:
        options = local_options(["--to", "codex:recipient", "--from", "fixture", "--text", "Report"])
        arrival = codex_daemon.UnknownClient("incomplete", options.to)
        reservation = mock.Mock(spec=staff.DeliveryReservation, delivery_id="fixture")
        transport = send.StaffTransportAcceptance(reservation, options.acceptance, started=True)
        owner = staff.StaffOwner(self.staff_rows["recipient"], "codex", send.machine(), 1)
        with (mock.patch.object(send, "_staff_delivery_owner", return_value=owner),
              mock.patch.object(staff, "require_current_owner"), mock.patch.object(staff, "delivery_recorded", return_value=False),
              mock.patch.object(staff, "reserve_delivery", return_value=reservation),
              mock.patch.object(send, "StaffTransportAcceptance", return_value=transport),
              mock.patch.object(send, "_send_with_review",
                                return_value=send.UncertainRelayDelivery("failed", "timeout", arrival=arrival))):
            result = send.send_with_membership(options._replace(delivery_id="fixture", no_accounting=True))
        self.assertEqual(result.outcome, "pending")
        self.assertEqual(result.arrival, arrival)

    def test_legacy_senders_and_ordinary_keys(self) -> None:
        for prefix in ("missing-recipient:", "group-delay:", "repeat:"):
            key = prefix + "status"
            for native in ("unavailable", "codex:author"):
                message = send.Message("session:recipient", "send.py", "Status", "Report", key,
                                       stamp=send.read_sender_stamp(native))
                send.enqueue(message, "busy", send.now(), recipient=send.StableRecipient(message.to), kept_after_busy=True)
                row = next(item for item in send.read_queue(send.queue_for(message.to)) if item["key"] == key)
                self.assertEqual(row.get("sender_native_id"), native)
                batch = review_hold.read_review_messages([{"sender": "send.py", "sent": 1, "text": "Report",
                                                           "key": key, "native_id": native}])
                for path, sources in (("queue", send.arrival_sources([row])), ("batch", send.batch_sources(batch))):
                    with (self.subTest(key=key, native=native, path=path),
                          mock.patch.object(send, "queue_arrival_notice") as save):
                        self.assertEqual(send.warn_sources(sources, "session:recipient", "uncertain"), [])
                        self.assertEqual(save.call_count, int(native != "unavailable"))

    def test_delay_notice_uses_the_runtime_sender_and_repeat_guard(self) -> None:
        limits = repeat_guard.configuration()
        assert isinstance(limits, repeat_guard.Limits)
        state = repeat_guard.SenderState("send.py", "fixture", 1)
        with mock.patch.object(send, "send", return_value=send.Result("sent", "OK")) as submit:
            send.send_delay_notice("session:reader", "reader", "Report", "group-delay:first")
            options = cast(send.Options, submit.call_args.args[0])
            with mock.patch.object(send, "sender_stamp", return_value=send.CodexSender("author")):
                stamp = send.origin_stamp(options.sender_origin)
            message = send.Message(options.to, "send.py", "", send.body_text(options), options.key,
                                   stamp=stamp, message_kind=options.message_kind)
            for _ in range(limits.repeat_count):
                _ = repeat_guard.transition(state, repeat_guard.Attempt(
                    message.sender, message.to, message.text, "fixture", 1, send.repeat_guard_protected(message)), limits)
            self.assertTrue(state.notices)
            batch = send.batch_message(message, send.StableRecipient(message.to), send.now(), staff.snapshot(), urgent=False)
            sources = send.batch_sources((batch,))
            self.assertEqual(len(sources), 1)
            source, = sources
            self.assertEqual(source["native"], "codex:author")
            warning = send.arrival_notice(message.to, "receipt", "uncertain", "Report")
            saved = send.batch_message(replace(warning, stamp=stamp), send.StableRecipient(message.to),
                                       send.now(), staff.snapshot(), urgent=False)
            self.assertFalse(send.batch_sources((saved,)))

    def test_failed_warning_keeps_transfer_and_archive_reports(self) -> None:
        warning = replace(send.arrival_notice("session:recipient", "receipt", "uncertain", "Report"),
                          sender="session:author", stamp=send.CodexSender("author"))
        identity = staff.StaffId("peer:" + "a" * 32)
        send.enqueue(warning, "parked", send.now(), recipient=send.StableRecipient(identity),
                     peer_host="mac", kept_after_busy=True)
        path = send.queue_path(identity)
        row, = send.read_queue(path)
        self.assertFalse(send.arrival_sources([row]))
        _ = row.pop("kept_after_busy", None)
        _ = path.write_text(json.dumps(row) + "\n")
        batch = send.batch_message(warning, send.StableRecipient(warning.to), send.now(), staff.snapshot(), urgent=False)
        for route in ("transfer", "archive"):
            with (self.subTest(route=route), mock.patch.object(review_hold, "request_kept_delivery"),
                  mock.patch.object(peer_reach, "run", return_value=(2, "REFUSED parked message", "")),
                  mock.patch.object(send, "enqueue") as enqueue):
                if route == "transfer":
                    self.assertTrue(send.transfer_parked_peer(identity))
                else:
                    send.report_archived_producer_batch(review_hold.BatchRecipientKey("recipient"),
                        review_hold.ReservedMessageBatch("fixture", (batch,), archived=True), "Report")
                report = cast(send.Message, enqueue.call_args.args[0])
                self.assertEqual(report.message_kind, review_hold.SessionMessageKind.ORDINARY)
                self.assertFalse(send.batch_sources((batch,)))

    def test_the_mac_decides_a_parked_transfer_although_ssh_ends_with_zero(self) -> None:
        identity = staff.StaffId("peer:" + "b" * 32)
        send.enqueue(send.Message("session:recipient", "session:author", "", "Report", None), "parked", send.now(),
                     recipient=send.StableRecipient(identity), peer_host="mac", kept_after_busy=True)
        path = send.queue_path(identity)
        parked, = send.read_queue(path)
        _ = parked.pop("kept_after_busy", None)
        _ = path.write_text(json.dumps(parked) + "\n")
        parked, = send.read_queue(path)
        stored = "PARKED " + parked.get("kept_id", "")
        for name, reply, moved in (("failed", printed(1, stored), False), ("no exit code", stored, False),
                                   ("stored", printed(0, stored), True)):
            with (self.subTest(name=name), hidden_exit_codes(),
                  mock.patch.object(send, "run", return_value=(0, reply, ""))):
                self.assertEqual(send.transfer_parked_peer(identity), moved)
                self.assertEqual(send.read_queue(path), [] if moved else [parked])

    def test_default_sender_gets_a_notice(self) -> None:
        thread = self.warning_target()
        native = fixture_runtime_id("author")
        self.staff_member(native, "author")
        target = "staff:" + thread
        message = send.Message(target, "send.py", "Update", "Report", None, stamp=send.CodexSender(native),
                               implicit_sender=True)
        send.enqueue(message, "offline", send.now(), recipient=send.StableRecipient(target), kept_after_busy=True)
        self.assertEqual(send.deliver_kept(staff.StaffId(thread)), 0)
        self.assertEqual(len(send.read_queue(send.queue_path("staff:" + native))), 1)

    def test_direct_client_warning(self) -> None:
        address = "codex:" + self.warning_target()
        result = send.send(local_options(["--to", address, "--from", "fixture", "--text", "Report."]))
        self.assertEqual(result.outcome, "sent")
        self.assertIn("Arrival is not sure", result.detail)
        self.assertIn(address, result.detail)
        self.assertIn("unknown Codex account", result.detail)

    def check_kept_warning(self, names: tuple[str, ...], *, attached: bool = False, notice: bool = False) -> None:
        thread = self.warning_target(attached=attached)
        address = "staff:" + thread
        for name in names:
            self.staff_member(fixture_runtime_id(name), name)
            message = send.Message(address, name, "Update", "Report from " + name, None)
            send.enqueue(message, "offline", send.now(), recipient=send.StableRecipient(address), kept_after_busy=True)
        for _ in range(2):
            self.assertEqual(send.deliver_kept(staff.StaffId(thread)), 0)
        self.assertFalse(send.read_queue(send.queue_path(address)))
        for name in names:
            path = send.queue_path("staff:" + fixture_runtime_id(name))
            rows = send.read_queue(path)
            if attached:
                self.assertFalse(rows)
                continue
            self.assertEqual(len(rows), 1)
            self.assertIn("Arrival is not sure", rows[0]["text"])
            self.assertIn("unknown Codex account", rows[0]["text"])
            self.assertIn(thread, rows[0]["text"])
            if notice:
                sender = fixture_runtime_id(name)
                observed = roster.Roster([self.daemon_row(sender, name)], [])
                with mock.patch.object(roster, "roster", return_value=observed), redirect_stderr(io.StringIO()) as log:
                    self.assertEqual(send.deliver_kept(staff.StaffId(sender)), 0)
                self.assertIn("Arrival is not sure", log.getvalue())
                self.assertFalse(send.read_queue(path))
                self.assertFalse(send.read_queue(send.queue_path(address)))

    def test_kept_client_warning(self) -> None:
        self.check_kept_warning(("builder",))

    def test_batch_client_warning(self) -> None:
        self.check_kept_warning(("builder", "tester"))

    def test_notice_client_warning(self) -> None:
        self.check_kept_warning(("builder",), notice=True)

    def test_proven_client_warning(self) -> None:
        self.check_kept_warning(("builder",), attached=True)

    def test_detached_result_warns_only_the_director(self) -> None:
        thread = self.warning_target()
        director = fixture_runtime_id("director")
        self.staff_member(director, "director")
        self.staff_rows[thread] = replace(self.staff_rows[thread], parent=staff.ReportsTo(staff.StaffId(director)))
        send.queue_run_result(staff.StaffId(thread), "fixture-run", "Run finished.")
        with mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.Queued()) as queue:
            for _ in range(2):
                self.assertEqual(send.deliver_kept(staff.StaffId(thread)), 0)
            queue.assert_called_once()
        rows = send.read_queue(send.queue_path("staff:" + director))
        self.assertEqual(len(rows), 1)
        self.assertIn("Arrival is not sure", rows[0]["text"])

    def test_failed_notice_preserves_delivery(self) -> None:
        thread = self.warning_target()
        self.staff_member(fixture_runtime_id("builder"), "builder")
        address = "staff:" + thread
        send.enqueue(send.Message(address, "builder", "Update", "Report", None), "offline", send.now(),
                     recipient=send.StableRecipient(address), kept_after_busy=True)
        author = send.queue_path("staff:" + fixture_runtime_id("builder"))
        with mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.Queued()) as queue:
            with (mock.patch.object(send, "queue_arrival_notice", side_effect=OSError("disk full")),
                  redirect_stderr(io.StringIO()) as log):
                self.assertEqual(send.deliver_kept(staff.StaffId(thread)), send.EXIT["failed"])
            self.assertIn("disk full", log.getvalue())
            self.assertEqual(len(send.read_queue(send.queue_path(address))), 1)
            for _ in range(2):
                self.assertEqual(send.deliver_kept(staff.StaffId(thread)), 0)
            queue.assert_called_once()
        self.assertFalse(send.read_queue(send.queue_path(address)))
        self.assertEqual(["Arrival is not sure" in row["text"] for row in send.read_queue(author)], [True])

    def test_a_stop_after_acceptance_keeps_the_sender_warning(self) -> None:
        thread = self.warning_target()
        self.staff_member(fixture_runtime_id("builder"), "builder")
        address = "staff:" + thread
        author = send.queue_path("staff:" + fixture_runtime_id("builder"))
        for keys in ((None,), ("build-status",), (None, "test-status")):
            author.unlink(missing_ok=True)
            for key in keys:
                send.enqueue(send.Message(address, "builder", "Update", f"Report {key}", key), "offline", send.now(),
                             recipient=send.StableRecipient(address), kept_after_busy=True)
            with self.subTest(keys=keys), mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.Queued()) as queue:
                with (mock.patch.object(send, "save_arrival_warnings", side_effect=InterruptedError("stopped")),
                      redirect_stderr(io.StringIO()), self.assertRaises(InterruptedError)):
                    _ = send.deliver_kept(staff.StaffId(thread))
                self.assertFalse(send.read_queue(author))
                self.assertEqual(send.deliver_kept(staff.StaffId(thread)), 0)
                queue.assert_called_once()
                self.assertFalse(send.read_queue(send.queue_path(address)))
                self.assertEqual(["Arrival is not sure" in row["text"] for row in send.read_queue(author)], [True] * len(keys))

    def test_a_row_with_an_unsaved_warning_stays_for_the_next_try(self) -> None:
        thread = self.warning_target()
        self.staff_member(fixture_runtime_id("builder"), "builder")
        address = "staff:" + thread
        author = send.queue_path("staff:" + fixture_runtime_id("builder"))
        recipient = send.StableRecipient(address)

        def newer() -> None:
            send.enqueue(send.Message(address, "builder", "Update", "Newer report", "build-status"), "offline",
                         send.now() + timedelta(seconds=1), recipient=recipient, kept_after_busy=True)

        def removed_member() -> None:
            _ = self.staff_rows.pop(thread)

        cases: tuple[tuple[str | None, Callable[[], object], int], ...] = (
            (None, lambda: send.pending("codex:" + thread), 1),
            ("build-status", lambda: send.pending("codex:" + thread), 1),
            ("build-status", lambda: send.remove_queued_key(address, "build-status", recipient=recipient), 1),
            ("build-status", newer, 2),
            (None, removed_member, 1),
        )
        for index, (key, change, sends) in enumerate(cases):
            author.unlink(missing_ok=True)
            send.enqueue(send.Message(address, "builder", "Update", f"Report {index}", key), "offline", send.now(),
                         recipient=recipient, kept_after_busy=True)
            with self.subTest(index=index), mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.Queued()) as queue:
                with (mock.patch.object(send, "queue_arrival_notice", side_effect=OSError("disk full")),
                      redirect_stderr(io.StringIO())):
                    self.assertEqual(send.deliver_kept(staff.StaffId(thread)), send.EXIT["failed"])
                _ = change()
                self.assertEqual(send.read_queue(send.queue_path(address))[0]["text"], f"Report {index}")
                with redirect_stderr(io.StringIO()):
                    for _ in range(2):
                        self.assertEqual(send.deliver_kept(staff.StaffId(thread)), 0)
                self.assertEqual(queue.call_count, sends)
                self.assertFalse(send.read_queue(send.queue_path(address)))
                self.assertEqual(["Arrival is not sure" in row["text"] for row in send.read_queue(author)], [True] * sends)

    def test_the_notice_reader_gets_a_warning_that_its_sender_cannot_get(self) -> None:
        thread = self.warning_target()
        self.staff_member(fixture_runtime_id("builder"), "builder")
        address = "staff:" + thread
        send.enqueue(send.Message(address, "builder", "Update", "Report", None), "offline", send.now(),
                     recipient=send.StableRecipient(address), kept_after_busy=True)
        with (mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.Queued()) as queue,
              mock.patch.object(send, "queue_arrival_notice", side_effect=staff.StaffRefused("no route")),
              mock.patch.object(send, "keep_for_reader", side_effect=[OSError("disk full"), send.Result("kept", "Saved")]) as reader,
              redirect_stderr(io.StringIO())):
            for attempt in range(send.delivery_copy_limit() + 1):
                self.assertEqual(reader.call_count, max(0, attempt - send.delivery_copy_limit() + 1))
                self.assertEqual(len(send.read_queue(send.queue_path(address))), 1)
                code = 0 if attempt == send.delivery_copy_limit() else send.EXIT["failed"]
                self.assertEqual(send.deliver_kept(staff.StaffId(thread)), code)
            queue.assert_called_once()
        self.assertFalse(send.read_queue(send.queue_path(address)))
        self.assertEqual(reader.call_args.args[:2], (address, "builder"))
        self.assertIn("Arrival is not sure", cast(str, reader.call_args.args[2]))

    def test_an_owner_without_a_client_keeps_its_message(self) -> None:
        thread = fixture_runtime_id("owner-client")
        row = self.daemon_row(thread)
        waiting = replace(row, reach=roster.WaitingForCodexClient("codex:" + thread))
        owner = staff.StaffOwner(self.staff_rows[thread], "codex", send.machine(), 1)
        route = send._resolve_owner_route(owner, send.LocalOnly(), roster.Roster([waiting], []))  # pyright: ignore[reportPrivateUsage]
        self.assertIsInstance(route, send.CodexClientAbsent)
        route = send._resolve_owner_route(owner, send.LocalOnly(), roster.Roster([], []))  # pyright: ignore[reportPrivateUsage]
        self.assertNotIsInstance(route, send.CodexClientAbsent)

    def test_shell_changes_do_not_block_absence(self) -> None:
        thread = fixture_runtime_id("busy-host")
        address = f"codex:{thread}"
        environment = fake_unit_host.environment(self.root)
        observed = roster.Roster([self.daemon_row(thread)], [])
        self.daemon_owner().home.mkdir(exist_ok=True)
        fake_unit_host.process(environment, 1234, 1, ["codex", "resume", thread], {"CODEX_HOME": str(self.root)})
        fake_unit_host.process(environment, 1235, 1, ["sh"], {})
        read_environment = pane_reader.process_environment

        def change_process(pid: int) -> dict[str, str]:
            if pid == 1234:
                shutil.rmtree(Path(environment["HERDR_PROC"]) / "1235", ignore_errors=True)
                fake_unit_host.process(environment, 1236, 1, ["sh"], {"CODEX_HOME": str(self.daemon_owner().home)})
            return read_environment(pid)

        with (mock.patch.dict(os.environ, environment),
              mock.patch.object(pane_reader, "process_environment", side_effect=change_process),
              mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.Queued()) as queue):
            result = send.send(local_options(["--to", address, "--from", "fixture", "--text", "Thread report."]))
            self.assertEqual(result.outcome, "kept", result.detail)
            queue.assert_not_called()

    def test_client_exits_after_the_roster_read(self) -> None:
        self.daemon_owner().home.mkdir(exist_ok=True)
        thread = fixture_runtime_id("disconnect")
        address = f"codex:{thread}"
        environment = fake_unit_host.environment(self.root)
        Path(environment["HERDR_PROC"]).mkdir(exist_ok=True)
        observed = roster.Roster([self.daemon_row(thread)], [])
        with (mock.patch.dict(os.environ, environment),
              mock.patch.object(roster, "roster", return_value=observed),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.Queued()) as queue):
            result = send.send(local_options(["--to", address, "--from", "fixture", "--text", "Thread report."]))
            self.assertEqual(result.outcome, "kept", result.detail)
            queue.assert_not_called()
            self.assertEqual(len(send.read_queue(send.queue_for(staff.StaffId(address)))), 1)
            fake_unit_host.process(environment, 1234, 1, ["codex", "resume", thread],
                                   {"CODEX_HOME": str(self.daemon_owner().home)})
            _ = send.release_waiting_batches({})
            queue.assert_called_once()

    def test_known_thread_waits_for_the_codex_daemon_to_restart(self) -> None:
        self.daemon_owner().home.mkdir(exist_ok=True)
        home = self.daemon_owner().home
        environment = {**fake_unit_host.environment(self.root), "ROSTER_RUN_ROOT": str(self.root / "runs"),
                       "ROSTER_CODEX_SOCKET": str(self.daemon_owner().socket)}
        Path(environment["HERDR_PROC"]).mkdir(exist_ok=True)
        for loaded in (True, False):
            thread = fixture_runtime_id(f"restart-{loaded}")
            self.staff_member(thread, thread)
            identity = staff.StaffId(f"codex:{thread}")
            sessions_here = [codex_daemon.DaemonSession(thread, str(self.root), "idle", user_thread=True)]
            with (self.subTest(loaded=loaded), mock.patch.dict(os.environ, environment),
                  mock.patch.object(roster, "roster", read_roster),
                  mock.patch.object(codex_daemon, "loaded_sessions", return_value=sessions_here if loaded else []) as daemon,
                  mock.patch.object(review_hold, "start_kept_delivery") as start,
                  mock.patch.object(codex_daemon, "queue", return_value=codex_daemon.Queued()) as queue):
                result = send.send(local_options(["--to", identity, "--from", "fixture", "--text", "Thread report."]))
                self.assertEqual(result.outcome, "kept", result.detail)
                start.assert_called_once_with(identity)
                self.assertEqual(len(send.read_queue(send.queue_for(identity))), 1)
                queue.assert_not_called()
                daemon.return_value = sessions_here
                fake_unit_host.process(environment, 1234, 1, ["codex", "resume", thread], {"CODEX_HOME": str(home)})
                _ = send.release_waiting_batches({})
                queue.assert_called_once()
                self.assertEqual(queue.call_args.args[1], thread)
                self.assertEqual(send.read_queue(send.queue_for(identity)), [])

        def accept(connection: socket.socket) -> None:
            reply(connection, receive_frame(connection), {})
            self.assertEqual(receive_frame(connection)["method"], "initialized")
            request = receive_frame(connection)
            self.assertEqual(request["method"], "thread/queue/add")
            reply(connection, request, {})

        owner = self.daemon_owner()
        owner.socket.parent.mkdir(exist_ok=True, parents=True)
        for arguments, failure in (
            (["codex"], ""),
            (["codex", "resume", "--last"], ""),
            (["codex"], "process_arguments"),
            (["codex"], "process_environment"),
        ):
            thread = fixture_runtime_id(f"unknown-{arguments}-{failure}")
            self.staff_member(thread, thread)
            session = codex_daemon.DaemonSession(thread, str(self.root), "idle", user_thread=True)
            fake_unit_host.process(environment, 1234, 1, arguments, {"CODEX_HOME": str(home)})
            owner.socket.unlink(missing_ok=True)
            timeout = subprocess.TimeoutExpired("ps", 1)
            with (self.subTest(arguments=arguments, failure=failure), mock.patch.dict(os.environ, environment),
                  mock.patch.object(roster, "roster", read_roster),
                  mock.patch.object(codex_daemon, "loaded_sessions", return_value=[session]),
                  mock.patch.object(review_hold, "start_kept_delivery"),
                  mock.patch.object(pane_reader, failure, side_effect=timeout) if failure else nullcontext(),
                  redirect_stderr(io.StringIO()) as warnings, FakeDaemon(owner.socket, accept)):
                observed = read_roster(os.environ, roster.ThisMachine())
                entry = next(row for row in observed.entries if row.thread == roster.CodexThread(thread))
                self.assertEqual(entry.reach, roster.Messageable(f"codex:{thread}"))
                self.assertTrue(any(isinstance(w, roster.CodexClientWarning) for w in observed.warnings))
                result = send.send(local_options(["--to", f"codex:{thread}", "--from", "fixture", "--text", "Report."]))
                self.assertEqual(result.outcome, "sent", result.detail)
                reason = "timed out" if failure else "no thread claim"
                self.assertIn(reason, warnings.getvalue())
                self.assertIn(f"Arrival is not sure for codex:{thread}", result.detail)
                self.assertIn(reason, result.detail)

    def test_kept_message_uses_the_peer_when_its_roster_recovers(self) -> None:
        peer = replace(self.claude_row("recipient", "Recipient"), machine="mac")
        (self.root / "sessions/recipient.json").unlink()
        member = self.staff_rows["recipient"]
        with (mock.patch.object(roster, "roster", return_value=roster.Roster([], ["Incomplete local roster."])),
              mock.patch.object(roster, "peer_roster", return_value=roster.Roster([], [])) as lookup,
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "remote", return_value=send.Result("sent", "accepted")) as remote_send):
            result = send.send(send.parse(["--to", member.name, "--from", "fixture", "--text", "Peer report."]))
            self.assertEqual(result.outcome, "kept")
            lookup.return_value = roster.Roster([], ["peer not reached"])
            with redirect_stderr(io.StringIO()):
                self.assertEqual(send.deliver_kept(member.id), send.EXIT["failed"])
            row, = self.kept_entries(member)
            self.assertTrue(row.get("kept_after_busy"))
            remote_send.assert_not_called()
            lookup.return_value = roster.Roster([peer], [])
            remote_send.return_value = send.Result("failed", "peer unavailable")
            with redirect_stderr(io.StringIO()):
                self.assertEqual(send.deliver_kept(member.id), send.EXIT["failed"])
            self.assertEqual([row["outcome"] for row in self.log() if row["detail"] == "peer unavailable"], ["kept"])
            remote_send.return_value = send.Result("sent", "accepted")
            self.assertEqual(send.deliver_kept(member.id), 0)
            self.assertEqual(remote_send.call_count, 2)
            self.assertEqual(cast(send.Message, remote_send.call_args.args[0]).text, "Peer report.")
        self.assertEqual(self.kept_entries(member), [])

    def test_release_request_retries_a_timeout_with_the_same_live_recipient(self) -> None:
        _ = self.enterContext(mock.patch.object(send, "send_delay_notice"))
        _ = self.enterContext(mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("fixture")))
        self.session("recipient", "Recipient")
        folder = review_hold.release_inbox()
        socket_address = f"uds:{self.root / 'recipient.sock'}"
        with (folder / "owner").open("a") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX)
            for target in ("recipient", "session:recipient", socket_address):
                for once in (False, True):
                    with self.subTest(target=target, once=once):
                        key = f"timeout-{target}"
                        flags = ["--key", key, "--once-per-key"] if once else []
                        body = f"Retry this message for {target} with once={once}."
                        self.outcome = send.UncertainRelayDelivery("failed", "The socket timed out.")
                        result = send.send(local_options(["--to", target, "--from", "fixture", "--text", body, *flags]))
                        self.assertEqual(result.outcome, "kept", result.detail)
                        native = target != "recipient"
                        path = send.queue_path("session-recipient" if native else "staff:recipient")
                        entry, = send.read_queue(path)
                        self.assertTrue(entry.get("kept_after_busy"))
                        self.relayed.clear()
                        self.outcome = send.Result("sent", "accepted")
                        self.assertEqual(send.drain_release_requests(folder), {"session:recipient" if native else "recipient"})
                        delivered, = self.relayed
                        self.assertEqual((delivered.to, delivered.text), (socket_address, body))
                        self.assertNotEqual(delivered.key, key)
                        self.assertEqual(send.read_queue(path), [])

    def test_release_worker_retries_a_failed_native_delivery_without_another_request(self) -> None:
        self.session("recipient", "Recipient")
        body = "Send this report again."
        folder = review_hold.release_inbox()
        retries: dict[staff.StaffId, float] = {}
        with (folder / "owner").open("a") as owner, redirect_stderr(io.StringIO()):
            fcntl.flock(owner, fcntl.LOCK_EX)
            self.outcome = send.UncertainRelayDelivery("failed", "The socket timed out.")
            result = send.send(local_options(["--to", "session:recipient", "--from", "fixture", "--text", body]))
            self.assertEqual(result.outcome, "kept")
            self.outcome = send.RelayNotStarted("failed", "connect ENOENT")
            _ = send.drain_release_requests(folder, retries=retries)
            identity, = retries
            self.relayed.clear()
            self.outcome = send.Result("sent", "accepted")
            with mock.patch.object(send, "now", return_value=datetime.fromtimestamp(retries[identity], timezone.utc)):
                send.release_kept(identity, retries)
            self.assertEqual(retries, {})
            self.assertEqual([item.text for item in self.relayed], [body])
            self.assertEqual(send.read_queue(send.queue_path("session-recipient")), [])

    def test_session_change_delivers_peer_messages_after_transcript_damage(self) -> None:
        folder = review_hold.release_inbox()
        current = str(uuid4())
        self.session(current, "Reader")
        with isolated_staff_file(self.root / "staff.json", {}), (folder / "owner").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            runner = fixture_member("showrunner", name="runner")
            reader = fixture_member("unit", name="reader", parent=runner.id,
                                    worktree=staff.PresentWorktree("natedev", self.root))
            source = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects/private" / f"{reader.current_session}.jsonl"
            source.parent.mkdir(parents=True)
            with source.open("w") as stream:
                for title, suffix in (("Question", f" · Delivery ID: {uuid4().hex}"),
                                      ("Group", f"\nDetails.\n\nBatch receipt: {uuid4().hex}"),
                                      ("Announcement", ""), ("Read", ""), ("Attached", "")):
                    text = (f'<cross-session-message from-name="relay/Writer">\n{title}\nSender native id: unavailable'
                            f'\nShown sender: Writer\nSent: 09:12 +07{suffix}\n</cross-session-message>')
                    print(json.dumps({"type": "queue-operation", "operation": "enqueue", "content": text}), file=stream)
                    if title == "Question":
                        print('{"type":"queue-operation","operation":"enqueue",', file=stream)
                        print('{"type":"queue-operation","operation":"enqueue","content":"<cross-sess', file=stream)
                        print(json.dumps({"type": "queue-operation", "operation": "dequeue"}), file=stream)
                    if title == "Read":
                        print(json.dumps({"type": "user", "message": {"content": text}}), file=stream)
                    if title == "Attached":
                        print(json.dumps({"type": "attachment", "attachment": {"type": "queued_command",
                                                                              "prompt": text}}), file=stream)
                print('{"type":"queue-operation","operation":"dequeue",', file=stream)
            write_text_atomic(source.with_name(f"{current}.jsonl"), '{"type":"queue-operation","operation":"enqueue",')
            with redirect_stdout(io.StringIO()) as result:
                self.assertEqual(staff.main(["update-current-session", reader.current_session, current, "--json"]), 0)
            self.staff_rows[current] = staff.StaffRow.from_json(cast(object, json.loads(result.getvalue())))
            with redirect_stderr(io.StringIO()) as errors:
                _ = send.drain_release_requests(folder)
            self.assertIn(f"{source}:2", errors.getvalue())
            with self.subTest(case="damaged enqueue"):
                notice, = send.read_queue(send.queue_path(send.staff_queue_key(send.PENDING_READER)))
                self.assertIn(f"{source}:2", notice["text"])
                self.assertIn(f"{source}:3", notice["text"])
            for _ in range(3):
                _ = send.drain_release_requests(folder)
            addresses = {"uds:" + row["messagingSocketPath"]: "session:" + row["sessionId"]
                         for row in sessions.live_sessions()}
            self.assertEqual([(message.summary, addresses[message.to]) for message in self.relayed],
                             [(title, f"session:{current}") for title in ("Question", "Group", "Announcement")])

    def test_release_retries_an_incomplete_search_and_reports_a_missing_transcript(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "release_request_attempts=3")
        self.session("recipient", "Reader")
        member = self.staff_rows["recipient"]
        folder = review_hold.release_inbox()
        with (folder / "owner").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            previous = staff.native_id(str(uuid4()))
            review_hold.request_unread_delivery(member.id, previous)
            source = self.root / ".claude/projects/private" / f"{previous}.jsonl"
            source.parent.mkdir(parents=True)
            source.touch()
            projects = self.root / ".claude2/projects"
            projects.parent.mkdir()
            projects.symlink_to(projects)
            with redirect_stderr(io.StringIO()) as errors:
                pending_path = send.queue_path(send.staff_queue_key(send.PENDING_READER))
                for attempt in range(1, 6):
                    _ = send.drain_release_requests(folder)
                    with self.subTest(attempt=attempt):
                        notices = send.read_queue(pending_path)
                        self.assertEqual(len(notices), int(attempt >= 3))
                        if notices:
                            for value in (previous, member.id, str(projects)):
                                self.assertIn(value, notices[0]["text"])
            if pending_path.is_file():
                _ = pending_path.rename(self.root / "search-notices.jsonl")
            projects.unlink()
            source = projects / "private" / source.name
            source.parent.mkdir(parents=True)
            text = ('<cross-session-message from-name="relay/Writer">\nRecovered\nSender native id: unavailable'
                    f'\nShown sender: Writer\nSent: 09:12 +07 · Delivery ID: {uuid4().hex}\n</cross-session-message>')
            write_text_atomic(source, json.dumps({"type": "queue-operation", "operation": "enqueue", "content": text}))
            _ = send.drain_release_requests(folder)
            _ = send.drain_release_requests(folder)
            with self.subTest(case="incomplete search"):
                self.assertEqual([m.summary for m in self.relayed], ["Recovered"])
            with self.subTest(case="repeated failure"):
                self.assertEqual(errors.getvalue().count(str(projects)), 1)
            missing = staff.native_id(str(uuid4()))
            review_hold.request_unread_delivery(member.id, missing)
            with redirect_stderr(io.StringIO()) as report:
                for _ in range(3):
                    _ = send.drain_release_requests(folder)
            pending = send.read_queue(send.queue_path(send.staff_queue_key(send.PENDING_READER)))
            self.assertEqual([missing in item["text"] for item in pending], [True], report.getvalue())

    def test_authority_forwards_unread_without_the_session_change_reply(self) -> None:
        for received in (False, True):
            with self.subTest(reply=received):
                self.check_forwarded_delivery(received)

    def check_forwarded_delivery(self, received: bool) -> None:
        folder = review_hold.release_inbox()
        current = str(uuid4())
        self.session(current, "Reader")
        with isolated_staff_file(self.root / "staff.json", {}), (folder / "owner").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            reader = fixture_member("producer", name=f"reader{int(received)}",
                                    doc=staff.LiveDoc("mac", self.root / f"{current}.md"))
            previous = reader.current_session
            with redirect_stdout(io.StringIO()) as result:
                self.assertEqual(staff.main(["update-current-session", previous, current, "--json"]), 0)
            self.staff_rows[current] = replace(reader, current_session=staff.native_id(current))
            source = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects/private" / f"{previous}.jsonl"
            source.parent.mkdir(parents=True, exist_ok=True)
            text = '<cross-session-message from-name="relay/Writer">\nForwarded\n</cross-session-message>'
            write_text_atomic(source, json.dumps({"type": "queue-operation", "operation": "enqueue", "content": text}))
            if received:
                with (mock.patch.dict(os.environ, {"SSH_SNAPSHOT": result.getvalue()}),
                      mock.patch.object(remote, "is_staff_host", return_value=False),
                      mock.patch.object(remote, "local_machine", return_value="mac")):
                    changed = staff.update_current_session(previous, staff.native_id(current))
                    self.assertEqual(changed.current_session, current)
            with mock.patch.dict(os.environ, {"SSH_SNAPSHOT": "true"}):
                _ = send.drain_release_requests(folder)
                _ = send.drain_release_requests(folder)
            commands = [cast(list[str], json.loads(line)) for line in (self.root / "ssh.jsonl").read_text().splitlines()]
            command, = [args for args in commands if "request-unread" in args[-1] and previous in args[-1]]
            self.assertEqual(command[-2], "mac")
            with redirect_stdout(io.StringIO()) as reply:
                self.assertEqual(staff.main(shlex.split(command[-1])[2:]), 0)
            self.assertEqual(reply.getvalue().strip(), "true")
            _ = send.drain_release_requests(folder)
            self.assertEqual([item["summary"] for item in send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))],
                             ["Forwarded"])
            _ = send.drain_release_requests(folder)
            self.assertEqual([item.summary for item in self.relayed], ["Forwarded"])
            self.relayed.clear()

    def test_unread_notice_survives_a_failed_counter_or_archive(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "release_request_attempts=3")
        self.session("recipient", "Reader")
        member = self.staff_rows["recipient"]
        folder = review_hold.release_inbox()
        projects = self.root / ".claude2/projects"
        projects.parent.mkdir()
        with (folder / "owner").open("a") as lock, redirect_stderr(io.StringIO()):
            fcntl.flock(lock, fcntl.LOCK_EX)
            for counter in (False, True):
                with self.subTest(counter=counter):
                    previous = staff.native_id(str(uuid4()))
                    source = self.root / ".claude/projects/private" / f"{previous}.jsonl"
                    source.parent.mkdir(parents=True, exist_ok=True)
                    source.touch()
                    projects.symlink_to(projects)
                    review_hold.request_unread_delivery(member.id, previous)
                    request, _ = review_hold.release_request([*review_hold.kept_command(member.id), "--unread", previous])
                    archive = self.root / "undelivered-messages"
                    if counter:
                        request.with_suffix(".warning").mkdir()
                    else:
                        archive.touch()
                    for _ in range(4 if counter else 3):
                        _ = send.drain_release_requests(folder)
                    projects.unlink()
                    if not counter:
                        archive.unlink()
                    _ = send.drain_release_requests(folder)
                    pending = send.read_queue(send.queue_path(send.staff_queue_key(send.PENDING_READER)))
                    self.assertEqual(sum(previous in row["text"] for row in pending), 1)

            wake, _ = review_hold.release_request(review_hold.kept_command(send.PENDING_READER))

            def refuse_notice(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
                if path.parent == folder and path.suffix == ".json":
                    raise OSError("inbox full")
                write_text_atomic(path, text, new_file_mode=new_file_mode)

            sessions_to_report: list[str] = []
            for fault in ("delivery request", "archive and request", "write only", "invalid"):
                with self.subTest(fault=fault), ExitStack() as faults:
                    previous = staff.native_id(str(uuid4()))
                    source = self.root / ".claude/projects/private" / f"{previous}.jsonl"
                    source.touch()
                    sessions_to_report.append(previous)
                    projects.symlink_to(projects)
                    review_hold.request_unread_delivery(member.id, previous)
                    request, _ = review_hold.release_request([*review_hold.kept_command(member.id), "--unread", previous])
                    warning = request.with_suffix(".warning")
                    if fault in ("write only", "invalid"):
                        if fault == "write only":
                            digest = send.text_hash("Previous error")
                            _ = warning.write_text(json.dumps({"last": digest, digest: 1}))
                            warning.chmod(0o200)
                        else:
                            _ = warning.write_text("invalid")
                    else:
                        for _ in range(2):
                            _ = send.drain_release_requests(folder)
                        if fault == "archive and request":
                            _ = faults.enter_context(mock.patch.object(send, "save_failed_message", side_effect=OSError()))
                            _ = faults.enter_context(mock.patch.object(send, "write_atomic", side_effect=refuse_notice))
                        else:
                            wake.unlink(missing_ok=True)
                            _ = faults.enter_context(mock.patch.object(review_hold, "write_text_atomic",
                                                                       side_effect=refuse_notice))
                    _ = send.drain_release_requests(folder)
                    projects.unlink()
                    if fault == "delivery request":
                        _ = send.drain_release_requests(folder)
                        with self.subTest(case="retry after recovery"):
                            self.assertTrue(any(previous in path.read_text() for path in folder.glob("*.json")))
                    faults.close()
                    if fault in ("archive and request", "delivery request"):
                        _ = send.drain_release_requests(folder)
                    pending = send.read_queue(send.queue_path(send.staff_queue_key(send.PENDING_READER)))
                    self.assertTrue(any(previous in row["text"] for row in pending))
                    self.assertEqual(send.loads(wake.read_text()), ["deliver-kept", send.PENDING_READER])
                    _ = send.drain_release_requests(folder)

            self.session("supervisor", "Supervisor")
            holder = replace(self.staff_rows["supervisor"], duties=(staff.Duty.MESSAGE_OWNER_NOTICES,))
            self.staff_rows["supervisor"] = holder
            for _ in send.read_queue(send.queue_path(send.staff_queue_key(send.PENDING_READER))):
                self.assertEqual(send.deliver_kept(send.PENDING_READER), 0)
            delivered = send.read_queue(send.queue_path(send.staff_queue_key(holder.id)))
            for session in sessions_to_report:
                self.assertTrue(any(session in row["text"] for row in delivered), session)

    def test_unread_scan_retries_the_partial_last_record_after_timeout(self) -> None:
        self.session("recipient", "Reader")
        identity = self.staff_rows["recipient"].id
        previous = staff.native_id(str(uuid4()))
        self.session(previous, "Writer")
        folder = review_hold.release_inbox()
        request, _ = review_hold.release_request([*review_hold.kept_command(identity), "--unread", previous])
        source = self.root / ".claude/projects/private" / f"{previous}.jsonl"
        source.parent.mkdir(parents=True)
        text = '<cross-session-message from-name="relay/Writer">\nQuestion\n</cross-session-message>'
        record = json.dumps({"type": "queue-operation", "operation": "enqueue", "content": text})
        split = record.index("cross-session")
        _ = source.write_text("{}\n" + record[:split])
        read = transcripts.transcript_lines

        def interrupted(path: Path) -> Generator[bytes]:
            yield from read(path)
            raise TimeoutError("The scan expired after the partial record.")

        with (folder / "owner").open("a") as lock, redirect_stderr(io.StringIO()):
            fcntl.flock(lock, fcntl.LOCK_EX)
            review_hold.request_unread_delivery(identity, previous)
            with mock.patch.object(transcripts, "transcript_lines", interrupted):
                _ = send.drain_release_requests(folder)
            with source.open("a") as stream:
                _ = stream.write(record[split:])
            _ = send.drain_release_requests(folder)
            queued = send.read_queue(send.queue_path(send.staff_queue_key(identity)))
            self.assertEqual([item["summary"] for item in queued], ["Question"])
            self.assertEqual(send.loads(request.read_text()),
                             ["deliver-kept", identity, "--unread", previous, "--after-exit"])

    def test_unread_failures_with_different_texts_give_one_notice(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "release_request_attempts=3")
        warning = self.root / "request.warning"
        for case, details, expected in (
                ("random names", [f"No space for .request.1.{index}.tmp" for index in range(6)],
                 ["No space for .request.1.2.tmp"]),
                ("same text", ["Busy"] * 6, ["Busy"]),
                ("changed text", ["First", "Second", "Second", "First", "First"], ["Second", "First"])):
            with self.subTest(case=case), redirect_stderr(io.StringIO()):
                warning.unlink(missing_ok=True)
                notices: list[str] = []
                for detail in details:
                    send.record_unread_failure(warning, detail, notices.append)
                self.assertEqual(notices, expected)

    def test_unread_request_reports_an_unreadable_registry_and_still_recovers(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "release_request_attempts=3")
        self.session("recipient", "Reader")
        identity = self.staff_rows["recipient"].id
        folder = review_hold.release_inbox()
        previous = staff.native_id(str(uuid4()))
        source = self.root / ".claude/projects/private" / f"{previous}.jsonl"
        source.parent.mkdir(parents=True)
        registry = self.root / "sessions/unreadable.json"
        _ = registry.write_text("{")
        pending_path = send.queue_path(send.staff_queue_key(send.PENDING_READER))
        with (folder / "owner").open("a") as lock, redirect_stderr(io.StringIO()):
            fcntl.flock(lock, fcntl.LOCK_EX)
            review_hold.request_unread_delivery(identity, previous)
            for attempt in range(1, 6):
                _ = send.drain_release_requests(folder)
                with self.subTest(attempt=attempt):
                    # The first attempt reads the transcript. The next three attempts reach the limit.
                    notices = send.read_queue(pending_path)
                    self.assertEqual(len(notices), int(attempt >= 4))
                    for notice in notices:
                        for value in (previous, identity, str(registry)):
                            self.assertIn(value, notice["text"])
            text = '<cross-session-message from-name="relay/Writer">\nLate\n</cross-session-message>'
            write_text_atomic(source, json.dumps({"type": "queue-operation", "operation": "enqueue", "content": text}))
            registry.unlink()
            _ = send.drain_release_requests(folder)
            self.assertEqual([item["summary"] for item in send.read_queue(send.queue_path(send.staff_queue_key(identity)))],
                             ["Late"])

    def test_unread_scan_reports_no_damage_for_a_record_that_the_writer_completes(self) -> None:
        previous, current = str(uuid4()), str(uuid4())
        source = self.root / ".claude/projects/private" / f"{previous}.jsonl"
        source.parent.mkdir(parents=True)
        text = '<cross-session-message from-name="relay/Writer">\nQuestion\n</cross-session-message>'
        record = json.dumps({"type": "queue-operation", "operation": "enqueue", "content": text}) + "\n"
        split = record.index("cross-session")
        checkpoint = self.root / "position.scan"
        read = transcripts.transcript_lines

        def expired(path: Path) -> Generator[bytes]:
            yield from read(path)
            raise TimeoutError("The scan expired.")

        def completed(_path: Path) -> Generator[bytes]:
            yield from (b"{}\n", record[:split].encode(), record[split:].encode())
            raise TimeoutError("The scan expired.")

        for case, lines in (("timeout after the partial record", expired), ("write during the scan", completed)):
            with self.subTest(case=case), redirect_stderr(io.StringIO()):
                checkpoint.unlink(missing_ok=True)
                _ = source.write_text("{}\n" + record[:split])
                with mock.patch.object(transcripts, "transcript_lines", lines), suppress(TimeoutError):
                    _ = send.unread_peers(previous, current, "staff:reader", [], checkpoint)
                _ = source.write_text("{}\n" + record)
                damage: list[str] = []
                messages = send.unread_peers(previous, current, "staff:reader", damage, checkpoint).messages
                self.assertEqual([message.summary for message in messages], ["Question"])
                self.assertEqual(damage, [])

    def test_unread_scan_waits_for_the_session_end_before_it_reports_a_partial_record(self) -> None:
        self.session("recipient", "Reader")
        identity = self.staff_rows["recipient"].id
        previous = staff.native_id(str(uuid4()))
        self.session(previous, "Writer")
        folder = review_hold.release_inbox()
        source = self.root / ".claude/projects/private" / f"{previous}.jsonl"
        source.parent.mkdir(parents=True)
        _ = source.write_text('{"type":"queue-operation","operation":"enqueue",')
        pending = send.queue_path(send.staff_queue_key(send.PENDING_READER))
        with (folder / "owner").open("a") as lock, redirect_stderr(io.StringIO()):
            fcntl.flock(lock, fcntl.LOCK_EX)
            review_hold.request_unread_delivery(identity, previous)
            _ = send.drain_release_requests(folder)
            self.assertEqual(send.read_queue(pending), [])
            with mock.patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()):
                _ = send.drain_release_requests(folder)
            notice, = send.read_queue(pending)
            self.assertIn(f"{source}:1", notice["text"])

    def test_unread_scan_keeps_the_line_number_after_a_late_newline(self) -> None:
        previous, current = str(uuid4()), str(uuid4())
        source = self.root / ".claude/projects/private" / f"{previous}.jsonl"
        source.parent.mkdir(parents=True)
        _ = source.write_text("{}\n{}")
        checkpoint = self.root / "position.scan"
        read = transcripts.transcript_lines

        def expired(path: Path) -> Generator[bytes]:
            yield from read(path)
            raise TimeoutError("The scan expired.")

        with redirect_stderr(io.StringIO()):
            with mock.patch.object(transcripts, "transcript_lines", expired), self.assertRaises(TimeoutError):
                _ = send.unread_peers(previous, current, "staff:reader", [], checkpoint)
            with source.open("a") as stream:
                _ = stream.write('\n{"type":"queue-operation","operation":"enqueue",\n')
            damage: list[str] = []
            _ = send.unread_peers(previous, current, "staff:reader", damage, checkpoint)
        self.assertEqual(damage, [f"{source}:3: skipped a damaged transcript record."])

    def test_a_checkpoint_with_a_line_number_at_offset_zero_starts_a_new_scan(self) -> None:
        previous, current = str(uuid4()), str(uuid4())
        source = self.root / ".claude/projects/private" / f"{previous}.jsonl"
        source.parent.mkdir(parents=True)
        _ = source.write_text('{}\n{"type":"queue-operation","operation":"enqueue",\n')
        info = source.stat()
        checkpoint = self.root / "position.scan"
        _ = checkpoint.write_text(json.dumps({f"{source}:{info.st_dev}:{info.st_ino}": {
            "offset": 0, "number": 5, "enqueued": {}, "received": [], "damage": [], "late": None}}))
        damage: list[str] = []
        with redirect_stderr(io.StringIO()):
            _ = send.unread_peers(previous, current, "staff:reader", damage, checkpoint)
        self.assertEqual(damage, [f"{source}:2: skipped a damaged transcript record."])

    def test_unread_worker_leaves_a_slow_scan_for_its_successor(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "release_worker_max_seconds=1")
        self.session("recipient", "Reader")
        identity = self.staff_rows["recipient"].id
        previous = staff.native_id(str(uuid4()))
        folder = review_hold.release_inbox()
        source = self.root / ".claude/projects/private" / f"{previous}.jsonl"
        source.parent.mkdir(parents=True)
        source.touch()
        elapsed = 0.0

        def slow_read(path: Path) -> Generator[bytes]:
            nonlocal elapsed
            self.assertEqual(path, source)
            elapsed = 1.0
            yield b'{}'
            self.fail("The worker continued the scan after its lifetime.")

        with ((folder / "owner").open("a") as lock,
              mock.patch.object(time, "monotonic", side_effect=lambda: elapsed),
              mock.patch.object(send, "hand_over_release_worker") as successor):
            fcntl.flock(lock, fcntl.LOCK_EX)
            review_hold.request_unread_delivery(identity, previous)
            with mock.patch.object(transcripts, "transcript_lines", slow_read):
                self.assertEqual(send.run_release_worker(folder, lock.fileno()), 0)
            successor.assert_called_once_with(lock.fileno())
            _ = send.drain_release_requests(folder)
        self.assertFalse(list(folder.glob("*.json")))

        _ = write_config_fixture(self.root / "config/send.conf", "release_request_attempts=1")
        text = '<cross-session-message from-name="relay/Writer">\nLate\n</cross-session-message>'
        # The third try ends directly after the last record, which has no line end. The fourth try reads it again.
        _ = source.write_text('{}\n' * 5 + json.dumps({"type": "queue-operation", "operation": "enqueue", "content": text}))
        read = transcripts.transcript_lines

        def timed_lines(path: Path, *, offset: int = 0) -> Generator[bytes]:
            nonlocal elapsed
            for line in read(path, offset=offset) if offset else read(path):
                elapsed += 1
                yield line

        with ((folder / "owner").open("a") as lock, redirect_stderr(io.StringIO()),
              mock.patch.object(time, "monotonic", side_effect=lambda: elapsed),
              # A busy lock must wait on the same clock.
              mock.patch.object(review_hold, "monotonic", side_effect=lambda: elapsed),
              mock.patch.object(transcripts, "transcript_lines", timed_lines)):
            fcntl.flock(lock, fcntl.LOCK_EX)
            review_hold.request_unread_delivery(identity, previous)
            request, = folder.glob("*.json")
            # Each timeout of an old request counts, also when the scan advances.
            os.utime(request, (0, 0))
            for attempt in range(5):
                _ = send.drain_release_requests(folder, expires=elapsed + 2)
                if attempt == 1:
                    with self.subTest(case="notice before the next timeout"):
                        pending = send.read_queue(send.queue_path(send.staff_queue_key(send.PENDING_READER)))
                        self.assertTrue(any(previous in row["text"] for row in pending))
            with self.subTest(case="progress across timeouts"):
                self.assertEqual([item.summary for item in self.relayed], ["Late"])

    def test_notice_guard_refuses_an_invalid_request_outside_the_fixture(self) -> None:
        from scripts.production.staff_test_support import guard_unread_notices

        case = unittest.TestCase()
        try:
            guard_unread_notices(case, self.root / "narrow")
            with self.assertRaisesRegex(AssertionError, "Unsafe unread notice path"):
                _ = send.save_failed_message("request", "send.py", "Failed", "Check the release request.", "fixture")
        finally:
            self.assertFalse(case.doCleanups(), "The guard must fail cleanup if staff catches the error.")

    def test_archive_failure_keeps_the_notice_retry_and_delivers_intact_messages(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "release_request_attempts=3")
        self.session("recipient", "Reader")
        member = self.staff_rows["recipient"]
        folder = review_hold.release_inbox()
        with (folder / "owner").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            previous = staff.native_id(str(uuid4()))
            review_hold.request_unread_delivery(member.id, previous)
            source = self.root / ".claude/projects/private" / f"{previous}.jsonl"
            source.parent.mkdir(parents=True)
            text = '<cross-session-message from-name="relay/Writer">\nIntact\n</cross-session-message>'
            write_text_atomic(source, '{"type":"queue-operation","operation":"enqueue",\n' +
                              json.dumps({"type": "queue-operation", "operation": "enqueue", "content": text}))
            archive = self.root / "undelivered-messages"
            archive.touch()
            failed: dict[Path, tuple[int, int]] = {}
            deferred: dict[Path, send.DeferredRelease] = {}
            for _ in range(4):
                deferred = {}
                _ = send.drain_release_requests(folder, failed=failed, deferred=deferred)
            with self.subTest(case="intact message"):
                self.assertEqual([item.summary for item in self.relayed], ["Intact"])
            with self.subTest(case="retry"):
                self.assertEqual(len(deferred), 1)
            archive.unlink()
            _ = send.drain_release_requests(folder, failed=failed)
            notice, = send.read_queue(send.queue_path(send.staff_queue_key(send.PENDING_READER)))
            self.assertIn(f"{source}:1", notice["text"])

    def test_unknown_host_checks_local_codex_rollouts_and_reports_a_missing_session(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "release_request_attempts=3")
        folder = review_hold.release_inbox()
        with isolated_staff_file(self.root / "staff.json", {}), (folder / "owner").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            runner = fixture_member("showrunner", name="runner")
            rollout = self.root / ".codex2/archived_sessions" / f"rollout-{runner.current_session}.jsonl"
            rollout.parent.mkdir(parents=True)
            rollout.touch()
            missing = staff.native_id(str(uuid4()))
            row = staff.update_current_session(runner.current_session, missing)
            self.staff_rows["runner"] = row
            _ = send.drain_release_requests(folder)
            rollout.unlink()
            self.staff_rows["runner"] = staff.update_current_session(missing, staff.native_id(str(uuid4())))
            for _ in range(3):
                _ = send.drain_release_requests(folder)
            pending = send.read_queue(send.queue_path(send.staff_queue_key(send.PENDING_READER)))
            self.assertEqual([missing in item["text"] for item in pending], [True])

    def test_session_change_reports_a_request_that_cannot_be_saved(self) -> None:
        folder = review_hold.release_inbox()
        with isolated_staff_file(self.root / "staff.json", {}), (folder / "owner").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            row = fixture_member("producer", name="planner", doc=staff.LiveDoc("natedev", self.root / "plan.md"))
            request, _ = review_hold.release_request([*review_hold.kept_command(row.id), "--unread", row.current_session])
            request.mkdir()
            current = staff.native_id(str(uuid4()))
            self.assertEqual(staff.update_current_session(row.current_session, current).current_session, current)
            notice, = send.read_queue(send.queue_path(send.staff_queue_key(send.PENDING_READER)))
            self.assertIn(row.current_session, notice["text"])
            self.assertIn(str(request), notice["text"])
            holder = replace(self.staff_rows["recipient"], duties=(staff.Duty.MESSAGE_OWNER_NOTICES,))
            self.staff_rows["recipient"] = holder
            self.assertEqual(send.deliver_kept(send.PENDING_READER), 0)
            delivered, = send.read_queue(send.queue_path(send.staff_queue_key(holder.id)))
            self.assertIn(notice["text"], delivered["text"])

    def test_session_change_saves_the_notice_when_the_inbox_refuses_all_writes(self) -> None:
        folder = review_hold.release_inbox()
        with isolated_staff_file(self.root / "staff.json", {}), (folder / "owner").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            row = fixture_member("producer", name="planner", doc=staff.LiveDoc("natedev", self.root / "plan.md"))
            current = staff.native_id(str(uuid4()))
            folder.chmod(0o500)
            try:
                with redirect_stderr(io.StringIO()):
                    changed = staff.update_current_session(row.current_session, current)
            finally:
                folder.chmod(0o700)
            self.assertEqual(changed.current_session, current)
            notice, = send.read_queue(send.queue_path(send.staff_queue_key(send.PENDING_READER)))
            self.assertIn(row.current_session, notice["text"])

    def test_release_reads_late_messages_after_the_previous_process_exits(self) -> None:
        previous = str(uuid4())
        self.session("recipient", "Reader")
        member = self.staff_rows["recipient"]
        folder = review_hold.release_inbox()
        source = self.root / ".claude/projects/private" / f"{previous}.jsonl"
        source.parent.mkdir(parents=True)

        def append(title: str) -> str:
            text = (f'<cross-session-message from-name="relay/Writer">\n{title}\nSender native id: unavailable'
                    f'\nShown sender: Writer\nSent: 09:12 +07 · Delivery ID: {uuid4().hex}\n</cross-session-message>')
            with source.open("a") as stream:
                print(json.dumps({"type": "queue-operation", "operation": "enqueue", "content": text}), file=stream)
            return text

        with (folder / "owner").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            review_hold.request_unread_delivery(member.id, staff.native_id(previous))
            def register(child: subprocess.Popen[bytes]) -> None:
                write_text_atomic(self.root / "sessions" / f"{child.pid}.json", json.dumps({
                    "pid": child.pid, "procStart": sessions.process_start(child.pid), "sessionId": previous,
                    "name": "Old", "updatedAt": 1, "messagingSocketPath": str(self.root / "old.sock")}))

            with subprocess.Popen(["cat"], stdin=subprocess.PIPE) as second:
                with subprocess.Popen(["cat"], stdin=subprocess.PIPE) as first:
                    register(first)
                    early = append("Early")
                    _ = send.drain_release_requests(folder)
                    register(second)
                _ = send.drain_release_requests(folder)
                self.assertEqual([m.summary for m in self.relayed], ["Early"])
                write_text_atomic(source.with_name("recipient.jsonl"),
                                  json.dumps({"type": "user", "message": {"content": early}}))
                _ = append("Late")
                _ = send.drain_release_requests(folder)
                self.assertEqual(send.read_queue(send.queue_path(send.staff_queue_key(member.id))), [])
            _ = send.drain_release_requests(folder)
            _ = send.drain_release_requests(folder)
            self.assertIn("Late", [m.summary for m in self.relayed])

    def test_release_recovers_only_unread_peer_messages_for_the_current_session(self) -> None:
        zone = cast(AbstractContextManager[object], mock.patch.dict(os.environ, {"USER_ZONE": "UTC"}))
        _ = self.enterContext(zone)
        at = "2026-12-18T00:41:15.406Z"
        note = "The previous session did not read this message of Dec 18, 2026, 00:41 UTC. Check that it still applies before you act."

        def recovered(body: str, header_lines: int) -> str:
            """The note replaces the first line, so that the header comes before the original text."""
            first_line, *lines = body.splitlines()[1:-1]
            return "\n".join((note, *lines[:header_lines], first_line, *lines[header_lines:]))

        self.session("recipient", "Recipient")
        member = self.staff_rows["recipient"]
        previous = str(uuid4())
        project = self.root / ".claude/projects/private"
        project.mkdir(parents=True)
        old, current = project / f"{previous}.jsonl", project / f"{member.current_session}.jsonl"

        def peer(text: str) -> str:
            return (f'<cross-session-message from-name="relay/Writer" from-mode="auto">\n{text}\n'
                    f'Sender native id: unavailable\nShown sender: Writer\nSent: 09:12 +07 · Delivery ID: {uuid4().hex}\n'
                    'Details.\n</cross-session-message>')

        consumed, absorbed, popped, first, copied, second, queued = map(
            peer, ("Read", "Absorbed", "Popped", "First", "Copied", "Second", "Queued"))
        legacy_copy = copied.replace("\nSent: 09:12 +07", "")
        with old.open("w") as stream:
            print(json.dumps({"type": "user", "message": {"content": consumed}}), file=stream)
            for operation, content in (("enqueue", consumed), ("dequeue", ""), ("enqueue", first),
                                       ("enqueue", absorbed), ("remove", absorbed), ("enqueue", "Timer"),
                                       ("enqueue", popped), ("popAll", popped), ("enqueue", queued),
                                       ("enqueue", copied), ("enqueue", second)):
                event = {"type": "queue-operation", "operation": operation, "timestamp": at}
                if content:
                    event["content"] = content
                if operation == "remove":
                    event["reason"] = "absorbed_mid_turn"
                print(json.dumps(event), file=stream)
        write_text_atomic(current, json.dumps({"type": "attachment", "attachment": {"type": "queued_command", "prompt": queued}}) + "\n"
                          + json.dumps({"type": "user", "message": {"content": legacy_copy}}) + "\n"
                          + json.dumps({"type": "queue-operation", "operation": "enqueue", "content": queued}))
        folder = review_hold.release_inbox()
        request, payload = review_hold.release_request([*review_hold.kept_command(member.id), "--unread", previous])
        write_text_atomic(request, payload)

        unlink = Path.unlink

        def interrupt(path: Path, missing_ok: bool = False) -> None:
            if path == request:
                raise InterruptedError("The worker stopped before removal.")
            unlink(path, missing_ok=missing_ok)

        with mock.patch.object(review_hold, "start_kept_delivery"):
            with mock.patch.object(Path, "unlink", interrupt):
                _ = send.drain_release_requests(folder)
            mailbox = send.queue_path(send.staff_queue_key(member.id))
            self.assertEqual([item["summary"] for item in send.read_queue(mailbox)], ["First", "Second"])
            self.assertIn(first.splitlines()[4], send.queued_text(send.read_queue(mailbox)))
            self.assertEqual(request.read_text(), payload)
            _ = send.drain_release_requests(folder)
            for _ in range(2):
                _ = send.deliver_kept(member.id)
        self.assertEqual([(message.sender, send.agent_text(message, via_relay=True)) for message in self.relayed],
                         [("Writer", recovered(body, 3)) for body in (first, second)])

        def group(receipt: str) -> str:
            return ('<cross-session-message from-name="relay/send.py" from-mode="auto">\n1. Writer\n'
                    'Sender native id: unavailable\nShown sender: send.py\nSent: 09:12 +07\n'
                    '   Sender native id: session:one\n   First report.\n2. Reader\n'
                    '   Sender native id: session:two\n   Second report.\n\n'
                    f'Batch receipt: {receipt}\n</cross-session-message>')

        batch, duplicate = group(uuid4().hex), group(uuid4().hex)
        write_text_atomic(old, "".join(json.dumps({"type": "queue-operation", "operation": "enqueue", "timestamp": at,
                                                   "content": body}) + "\n" for body in (batch, duplicate)))
        write_text_atomic(current, json.dumps({"type": "user", "message": {"content": duplicate}}))
        write_text_atomic(request, payload)
        with mock.patch.object(review_hold, "start_kept_delivery"):
            _ = send.drain_release_requests(folder)
            pending = send.queued_text(send.read_queue(mailbox))
            group_text = "1. Writer\n" + batch.split("Sent: 09:12 +07\n", 1)[1].rsplit("\n", 1)[0]
            self.assertTrue(pending.endswith(group_text), pending)
            self.assertEqual([line.strip().removeprefix("Sender native id: ") for line in pending.splitlines()
                              if line.strip().startswith("Sender native id: session:")], ["session:one", "session:two"])
            _ = send.deliver_kept(member.id)
        again = send.agent_text(self.relayed[2], via_relay=True)
        self.assertEqual([again, len(self.relayed)], [recovered(batch, 3), 3])
        # The next session also gets the time of the first arrival.
        write_text_atomic(old, json.dumps({
            "type": "queue-operation", "operation": "enqueue", "timestamp": "2026-12-24T06:09:11.000Z",
            "content": f'<cross-session-message from-name="relay/send.py" from-mode="auto">\n{again}\n</cross-session-message>'}))
        write_text_atomic(current, "")
        message, = send.unread_peers(previous, str(member.current_session), "staff:reader", [],
                                      self.root / "again.scan").messages
        self.assertEqual(send.agent_text(message, via_relay=True), again)

    def test_a_restart_of_the_same_session_recovers_the_messages_that_the_stopped_process_lost(self) -> None:
        session = str(uuid4())
        self.session(session, "Recipient")
        identity = self.staff_rows[session].id
        source = self.root / ".claude/projects/private" / f"{session}.jsonl"
        source.parent.mkdir(parents=True, exist_ok=True)
        at = datetime.now(timezone.utc)

        def peer(name: str) -> str:
            return (f'<cross-session-message from-name="relay/Writer">\n{name}\nSender native id: unavailable'
                    f'\nShown sender: Writer\nSent: 09:12 +07 · Delivery ID: {uuid4().hex}\n</cross-session-message>')

        def record(minutes: float, fields: dict[str, object]) -> str:
            stamp = (at + timedelta(minutes=minutes)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            return json.dumps({"timestamp": stamp, **fields}) + "\n"

        def queued(minutes: float, text: str) -> str:
            return record(minutes, {"type": "queue-operation", "operation": "enqueue", "content": text})

        read = peer("Read before the stop")
        damaged = '{"type":"queue-operation","operation":"enqueue","content":"<cross-session-message\n'
        write_text_atomic(source, "".join((
            queued(-95, peer("Lost at an earlier restart")), damaged, queued(-90, read),
            queued(-20, read), record(-19, {"type": "user", "message": {"content": read}}),
            queued(-10, peer("Lost at this restart")),
            queued(5, peer("In the queue of the new process")))))
        # The recovery of the earlier restart saved its message.
        send.save_recovered_until(send.staff_queue_key(identity), session, at - timedelta(minutes=80), {})
        hook = Path(__file__).resolve().parents[1] / "hooks/session-start-review-hold.py"
        main = cast(Callable[[], None], runpy.run_path(str(hook))["main"])
        folder = review_hold.release_inbox()
        with (folder / "owner").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for start in ("compact", "resume"):
                with mock.patch("sys.stdin", io.StringIO(json.dumps({"session_id": session, "source": start}))):
                    main()
                requests = [cast(list[str], json.loads(path.read_text())) for path in folder.glob("*.json")]
                self.assertEqual(sum("--restarted" in request for request in requests), int(start == "resume"))
            _ = send.drain_release_requests(folder)
            _ = send.deliver_kept(identity)
        delivered, = self.relayed
        self.assertTrue(delivered.text.startswith(send.UNREAD_NOTE))
        self.assertIn("Lost at this restart", delivered.text)
        self.assertFalse(any("--unread" in path.read_text() for path in folder.glob("*.json")))
        # The next restart searches only the time after this restart.
        damage: list[str] = []
        lost, = send.unread_peers(session, session, send.staff_queue_key(identity), damage, self.root / "next.scan",
                                  live=True, restarted=at + timedelta(minutes=10)).messages
        self.assertIn("In the queue of the new process", lost.text)
        self.assertEqual(damage, [])

    def restarted_session(self) -> tuple[staff.StaffId, staff.StaffId, Path]:
        session = staff.native_id(str(uuid4()))
        self.session(session, "Recipient")
        source = self.root / ".claude/projects/private" / f"{session}.jsonl"
        source.parent.mkdir(parents=True, exist_ok=True)
        return self.staff_rows[session].id, session, source

    @staticmethod
    def queued_peer(at: datetime, name: str) -> str:
        text = (f'<cross-session-message from-name="relay/Writer">\n{name}\nSender native id: unavailable'
                f'\nShown sender: Writer\nSent: 09:12 +07 · Delivery ID: {uuid4().hex}\n</cross-session-message>')
        return json.dumps({"type": "queue-operation", "operation": "enqueue", "content": text,
                           "timestamp": at.isoformat(timespec="milliseconds").replace("+00:00", "Z")}) + "\n"

    def test_unread_timeouts_give_a_notice_only_without_progress_or_after_the_limit(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf", "release_request_attempts=3\nsession_batch_minutes=15")
        folder = review_hold.release_inbox()
        restarted = datetime.now(timezone.utc)
        pending = send.queue_path(send.staff_queue_key(send.PENDING_READER))
        read = transcripts.transcript_lines

        def expired_after(count: int) -> Callable[..., Generator[bytes]]:
            def lines(path: Path, *, offset: int = 0) -> Generator[bytes]:
                for _, line in zip(range(count), read(path, offset=offset)):
                    yield line
                raise TimeoutError("deadline passed")

            return lines

        def refuse_checkpoint(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if path.suffix == ".scan":
                raise OSError("No space for the checkpoint")
            write_text_atomic(path, text, new_file_mode=new_file_mode)

        begin = send.TranscriptPosition()
        for case, count, age, writer, start, notices in (
                ("progress", 2, 0, write_text_atomic, begin, 0), ("no progress", 0, 0, write_text_atomic, begin, 1),
                ("no progress after a saved position", 0, 0, write_text_atomic,
                 send.TranscriptPosition.after(b"{}\n", 3, 1), 1),
                ("progress in a shorter file", 2, 0, write_text_atomic,
                 send.TranscriptPosition.after(b"{}\n", 9999, 99), 0),
                ("old request", 2, 16 * 60, write_text_atomic, begin, 1),
                ("no checkpoint", 2, 0, refuse_checkpoint, begin, 1)):
            with (self.subTest(case=case), (folder / "owner").open("a") as lock, redirect_stderr(io.StringIO())):
                fcntl.flock(lock, fcntl.LOCK_EX)
                identity, session, source = self.restarted_session()
                _ = source.write_text("{}\n" * 6 + self.queued_peer(restarted - timedelta(minutes=1), f"Lost {case}"))
                info = source.stat()
                send.save_recovered_until(send.staff_queue_key(identity), session, restarted - timedelta(minutes=30),
                                          {f"{source}:{info.st_dev}:{info.st_ino}": start})
                review_hold.request_unread_delivery(identity, session, restarted=restarted.isoformat())
                request, = (path for path in folder.glob("*.json") if "--unread" in path.read_text())
                at = time.time() - age
                os.utime(request, (at, at))
                with (mock.patch.object(transcripts, "transcript_lines", expired_after(count)),
                      mock.patch.object(send, "write_atomic", writer)):
                    _ = send.drain_release_requests(folder)
                    # The first try already shows whether the timeout counts.
                    self.assertEqual(request.with_suffix(".warning").exists(), bool(notices))
                    for _ in range(2):
                        _ = send.drain_release_requests(folder)
                self.assertTrue(request.exists())
                texts = [row["text"] for row in send.read_queue(pending)]
                self.assertEqual(sum(session in text for text in texts), notices)
                for _ in range(2):
                    _ = send.drain_release_requests(folder)
                _ = send.deliver_kept(identity)
                self.assertFalse(request.exists())
                self.assertEqual(sum(f"Lost {case}" in message.text for message in self.relayed), 1)

    def test_the_next_restart_reads_from_the_first_record_that_the_last_recovery_left_out(self) -> None:
        identity, session, source = self.restarted_session()
        folder = review_hold.release_inbox()
        first = datetime.now(timezone.utc)
        second = first + timedelta(minutes=20)
        saved = "{}\n" + self.queued_peer(first - timedelta(minutes=5), "Before the first restart")
        _ = source.write_text(saved + self.queued_peer(first, "Between the restarts") + "{}\n" * 3)
        read = transcripts.transcript_lines
        reads: list[tuple[int, int]] = []

        def recorded(path: Path, *, offset: int = 0) -> Generator[bytes]:
            count = 0
            try:
                for line in read(path, offset=offset):
                    # The first try ends after it read the late record.
                    if not reads and count == 4:
                        raise TimeoutError("deadline passed")
                    count += 1
                    yield line
            finally:
                reads.append((offset, count))

        with ((folder / "owner").open("a") as lock, redirect_stderr(io.StringIO()),
              mock.patch.object(transcripts, "transcript_lines", recorded)):
            fcntl.flock(lock, fcntl.LOCK_EX)
            review_hold.request_unread_delivery(identity, session, restarted=first.isoformat())
            for _ in range(3):
                _ = send.drain_release_requests(folder)
            _ = send.deliver_kept(identity)
            self.assertEqual(reads, [(0, 4), (source.stat().st_size - 6, 2)])
            self.assertEqual([len(self.relayed), "Before the first" in self.relayed[0].text], [1, True])
            with source.open("a") as stream:
                _ = stream.write(self.queued_peer(second - timedelta(minutes=1), "After the first read"))
            reads.append((-1, -1))
            review_hold.request_unread_delivery(identity, session, restarted=second.isoformat())
            for _ in range(3):
                _ = send.drain_release_requests(folder)
            _ = send.deliver_kept(identity)
        self.assertEqual(reads[3:], [(len(saved.encode()), 5)])
        later = "\n".join(message.text for message in self.relayed[1:])
        self.assertEqual([later.count(name) for name in
                          ("Before the first restart", "Between the restarts", "After the first read")], [0, 1, 1])

    def test_damage_at_the_saved_start_position_gives_its_line_number(self) -> None:
        identity, session, source = self.restarted_session()
        owner = send.staff_queue_key(identity)
        at = datetime.now(timezone.utc)
        record = self.queued_peer(at - timedelta(minutes=5), "Saved")
        _ = source.write_text("{}\n" + record)
        size = source.stat().st_size
        search = send.unread_peers(session, session, owner, [], self.root / "first.scan", live=True, restarted=at)
        self.assertEqual(list(search.next_starts.values()), [send.TranscriptPosition.after(record.encode(), size, 2)])
        send.save_recovered_until(owner, session, at, search.next_starts)
        with source.open("a") as stream:
            _ = stream.write('{"type":"queue-operation","operation":"enqueue","content":"<cross-session-message\n')
        damage: list[str] = []
        with redirect_stderr(io.StringIO()):
            again = send.unread_peers(session, session, owner, damage, self.root / "second.scan", live=True,
                                      restarted=at + timedelta(minutes=10))
        self.assertEqual([again.messages, damage], [[], [f"{source}:3: skipped a damaged transcript record."]])

    @staticmethod
    def rewritten(record: str, position: int) -> str:
        """The record is before the position, and a line end is directly before the position."""
        return record.rstrip("\n").ljust(position - 1) + "\n" + "{}\n" * 400

    def test_an_unread_checkpoint_continues_only_in_an_unchanged_file(self) -> None:
        at = datetime.now(timezone.utc)
        read = transcripts.transcript_lines
        filler = "{}\n" * 400
        for case, next_offsets in (("unchanged file", [1200]), ("rewritten file", [0]), ("no late value", [0]),
                                   ("no mark", [0]), ("found record removed", [0]), ("late line end", [1197, 0])):
            with self.subTest(case=case):
                identity, session, source = self.restarted_session()
                owner = send.staff_queue_key(identity)
                lost = self.queued_peer(at - timedelta(minutes=5), "Lost")
                _ = source.write_text(lost + filler if case == "found record removed" else
                                      filler.rstrip("\n") if case == "late line end" else filler + lost)
                checkpoint = self.root / f"{case}.scan"
                offsets: list[int] = []

                def recorded(path: Path, *, offset: int = 0) -> Generator[bytes]:
                    offsets.append(offset)
                    yield from read(path, offset=offset)

                def expired(path: Path, *, offset: int = 0) -> Generator[bytes]:
                    for _, line in zip(range(400), recorded(path, offset=offset)):
                        yield line
                    raise TimeoutError("deadline passed")

                def expired_try() -> None:
                    with (mock.patch.object(transcripts, "transcript_lines", expired),
                          self.assertRaises(send.UnreadScanAdvanced)):
                        _ = send.unread_peers(session, session, owner, [], checkpoint, live=True, restarted=at)

                expired_try()
                match case:
                    case "rewritten file":
                        _ = source.write_text(self.rewritten(lost, len(filler)))
                    case "found record removed":
                        _ = source.write_text(self.rewritten("{}", len(lost + filler) - 3))
                    case "late line end":
                        _ = source.write_text(filler)
                        expired_try()
                        _ = source.write_text(self.rewritten(lost, len(filler)))
                    case "no late value" | "no mark":
                        removed = {"late"} if case == "no late value" else {"tail_size", "tail_hash"}
                        scans = send.as_dict(send.loads(checkpoint.read_text()))
                        _ = checkpoint.write_text(json.dumps({
                            key: {name: value for name, value in send.as_dict(scan).items() if name not in removed}
                            for key, scan in scans.items()}))
                    case _:
                        pass
                with mock.patch.object(transcripts, "transcript_lines", recorded):
                    found = send.unread_peers(session, session, owner, [], checkpoint, live=True, restarted=at).messages
                self.assertEqual(offsets, [0, *next_offsets])
                self.assertEqual(sum("Lost" in message.text for message in found), 1)

    def test_an_unsafe_start_position_gives_a_full_read(self) -> None:
        at = datetime.now(timezone.utc)
        read = transcripts.transcript_lines
        late = self.queued_peer(at + timedelta(minutes=5), "Late")

        for case in ("saved position", "replaced file", "shorter file", "position in a record",
                     "line end before the position", "damaged file", "old form", "damaged offset", "damaged number",
                     "no mark", "empty mark", "damaged mark"):
            with self.subTest(case=case), redirect_stderr(io.StringIO()):
                identity, session, source = self.restarted_session()
                owner = send.staff_queue_key(identity)
                text = "{}\n" * 400 + self.queued_peer(at - timedelta(minutes=5), "Saved") + late
                _ = source.write_text(text)
                checkpoint = self.root / f"{case}.scan"
                search = send.unread_peers(session, session, owner, [], checkpoint, live=True, restarted=at)
                send.save_recovered_until(owner, session, at, search.next_starts)
                recovered = send.queue_path(owner).with_suffix(".recovered")
                saved = send.as_dict(send.loads(recovered.read_text()))
                match case:
                    case "replaced file":
                        write_text_atomic(source, late + text)
                    case "shorter file":
                        _ = source.write_text(late)
                    case "position in a record":
                        # The same inode has a shorter start and a longer end.
                        _ = source.write_text(text[30:] + "{}\n" * 20)
                    case "line end before the position":
                        _ = source.write_text(self.rewritten(late, text.index(late)))
                    case "damaged file":
                        _ = recovered.write_text("{")
                    case "old form":
                        del saved["starts"]
                        _ = recovered.write_text(json.dumps(saved))
                    case "damaged offset" | "damaged number" | "no mark" | "empty mark" | "damaged mark":
                        damage: dict[str, object] = {
                            "damaged offset": {"offset": "1"}, "damaged number": {"offset": 0, "number": 5},
                            "no mark": {"tail_size": None, "tail_hash": None},
                            "empty mark": {"tail_size": 0, "tail_hash": send.text_hash("")},
                            "damaged mark": {"tail_hash": "0" * 64}}
                        saved["starts"] = {key: send.as_dict(start) | send.as_dict(damage[case])
                                           for key, start in send.as_dict(saved["starts"]).items()}
                        _ = recovered.write_text(json.dumps(saved))
                        self.assertEqual([start.number for start in send.saved_recovery(owner, session).starts.values()],
                                         {"damaged number": [0], "damaged mark": [401]}.get(case, []))
                    case _:
                        pass
                offsets: list[int] = []

                def recorded(path: Path, *, offset: int = 0) -> Generator[bytes]:
                    offsets.append(offset)
                    yield from read(path, offset=offset)

                with mock.patch.object(transcripts, "transcript_lines", recorded):
                    found = send.unread_peers(session, session, owner, [], self.root / f"{case}.next.scan", live=True,
                                              restarted=at + timedelta(minutes=10)).messages
                self.assertEqual(offsets, [len(text.encode()) - len(late.encode()) if case == "saved position" else 0])
                self.assertEqual(sum("Late" in message.text for message in found), 1)

    def test_received_prints_a_read_message_again_by_sender_and_time(self) -> None:
        session = str(uuid4())
        source = self.root / ".claude/projects/private" / f"{session}.jsonl"
        source.parent.mkdir(parents=True, exist_ok=True)

        def wire(body: str) -> str:
            return f'<cross-session-message from-name="relay/x">\n{body}\n</cross-session-message>'

        def single(name: str, at: str, text: str) -> str:
            return wire(f"{text}\nSender native id: unavailable\nShown sender: {name}\nSent: {at} +07\nBody of {text}")

        group = wire("Grouped messages\nSender native id: unavailable\nShown sender: send.py\nSent: 13:21 +07\n\n"
                     + "1. familyplan · showrunner\n   Sent: 13:06 +07\n   From familyplan\n\n"
                     + "2. simone\n   Sent: 13:13 +07\n   From simone")
        first = single("simone", "13:06", "Six points")
        write_text_atomic(source, "".join(json.dumps(row | {"timestamp": f"2026-12-2{day}T06:06:30.000Z"}) + "\n"
                                          for day, row in enumerate((
            {"type": "queue-operation", "operation": "enqueue", "content": single("simone", "13:06", "Not read")},
            {"type": "attachment", "attachment": {"type": "queued_command", "prompt": first}},
            {"type": "user", "message": {"content": first}},
            {"type": "user", "message": {"content": single("simone-style", "13:06", "Other sender")}},
            {"type": "user", "message": {"content": [{"type": "text", "text": group}]}})))
            + "".join(json.dumps({"type": "user", "message": {"content": single("simone", at, "No time")}} | extra) + "\n"
                      for at, extra in (("14:01", {}), ("14:02", {"timestamp": "damaged"}))))
        for name, at, expected, day in (
                ("Simone", "13:06", "Body of Six points", "Dec 21, 2026, 06:06 UTC"),
                ("simone", "13:13", "From simone", "Dec 24, 2026, 06:06 UTC"),
                ("familyplan", "13:06", "From familyplan", "Dec 24, 2026, 06:06 UTC"),
                ("simone", "14:01", "Body of No time", "No time"),
                ("simone", "14:02", "Body of No time", "No time"),
                ("simone", "13:21", "", "read no message")):
            with (self.subTest(name=name, at=at),
                  mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": session, "USER_ZONE": "UTC"}),
                  redirect_stdout(io.StringIO()) as output):
                code = send.main(["received", name, at])
            self.assertEqual(code, 0 if expected else send.EXIT["failed"])
            text = output.getvalue()
            self.assertIn(expected, text)
            self.assertIn(day, text)
            self.assertEqual(text.count("Read: "), int(day.startswith("Dec")))
            self.assertEqual(text.count("Sent: "), int(bool(expected)))

    def test_received_shows_the_messages_of_cargo_courier(self) -> None:
        session = str(uuid4())
        source = self.root / ".claude/projects/private" / f"{session}.jsonl"
        source.parent.mkdir(parents=True, exist_ok=True)

        def single(name: str, day: str, first: str, rest: str) -> str:
            return (f'<cross-session-message from="uds:/run/courier/out" from-name="courier">\n{first}\n'
                    f'Sender native id: codex:a-1\nSender: {name}\nReply to: staff:sffffffffff0\n'
                    f'Sent: {day} 01:12 +07\n{rest}\n\n'
                    'Delivery ID: 01920000-0000-7000-8000-000000000009\n</cross-session-message>')

        group = ('<cross-session-message from-name="courier">\nGrouped messages: 2 from tester, reviewer\n\n'
                 '1. tester\n   Sent: 2026-12-25 01:12 +07\n   Sender native id: session:b-2\n'
                 '   Reply to: session:b-2 on laptop\n   From tester\n\n'
                 '2. reviewer\n   Sent: 2026-12-25 01:12 +07\n   Sender native id: codex:c-3\n'
                 '   Reply to: unavailable\n   From reviewer\n\n'
                 'Delivery ID: 01920000-0000-7000-8000-000000000009\n</cross-session-message>')
        old = ('<cross-session-message from-name="relay/x">\nOld\nSender native id: unavailable\nShown sender: simone\n'
               'Sent: 01:12 +07\nBody of Old\n</cross-session-message>')
        write_text_atomic(source, "".join(
            json.dumps({"type": "user", "message": {"content": text}}) + "\n"
            for text in (single("builder", "2026-12-24", "First", "One day"),
                         single("builder", "2026-12-25", "First", "Another day"),
                         single("writer", "2026-12-25", "", "After an empty line"), group, old)))
        for name, expected in (("builder", ("Sent: 2026-12-24 01:12 +07\nOne day", "Sent: 2026-12-25 01:12 +07\nAnother day")),
                               ("writer", ("After an empty line",)), ("tester", ("From tester",)),
                               ("reviewer", ("From reviewer",)), ("simone", ("Body of Old",))):
            with (self.subTest(name=name),
                  mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": session}),
                  redirect_stdout(io.StringIO()) as output):
                self.assertEqual(send.main(["received", name, "01:12"]), 0)
                for text in expected:
                    self.assertIn(text, output.getvalue())
                self.assertEqual(output.getvalue().count("Sent: "), len(expected))

    def test_release_start_delivers_old_kept_rows_without_a_request(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        owner = send.staff_queue_key(member.id)
        path = send.queue_path(owner)
        path.parent.mkdir(exist_ok=True)
        row = {"to": owner, "stable_recipient": owner, "from": "fixture", "summary": "",
               "time": (send.now() - timedelta(days=1)).isoformat(), "text": "Old report.",
               "kept_after_busy": True, "key": None, "reason": "busy"}
        write_text_atomic(path, (json.dumps(row) + "\n") * 2)
        with mock.patch.object(send, "deliver_kept", wraps=send.deliver_kept) as deliver:
            self.assertEqual(send.release_waiting_batches(), {})
            deliver.assert_called_once_with(member.id)
        delivery, = self.relayed
        self.assertEqual(delivery.text.count("Old report."), 2)
        self.assertFalse(path.exists())

    def test_release_start_recovers_a_group_with_a_stopped_timer(self) -> None:
        at = self.producer_batch()
        self.assertEqual(self.send_producer("Saved report.").outcome, "kept")
        timers = FakeProducerTimers(self.root)
        timer, = timers.active_callbacks()
        with mock.patch.object(send, "now", return_value=at + timedelta(minutes=2)):
            _ = send.release_waiting_batches()
            self.assertEqual(self.relayed, [])
            timers.stop(timer)
            _ = send.release_waiting_batches()
        message, = self.relayed
        self.assertIn("Saved report.", self.batch_text(message))

    def test_old_timer_joins_the_worker_and_the_scan_replaces_it(self) -> None:
        _ = self.producer_batch()
        self.assertEqual(self.send_producer("Old timer.").outcome, "kept")
        key = review_hold.BatchRecipientKey("recipient")
        timers = FakeProducerTimers(self.root)
        timer, = timers.active_callbacks()
        old = timer.unit.replace("-worker-", "-")
        self.assertNotEqual(timer.unit, old)
        timers.stop(timer)
        (self.root / f"{old}.timer").touch()
        write_text_atomic(key.state_path, key.state_path.read_text().replace(timer.unit, old))
        inbox = review_hold.release_inbox()
        with file_lock.exclusive(inbox / "owner"), mock.patch.object(subprocess, "Popen") as launch:
            self.assertEqual(send.release_entry(["release-producer-batch", key.value, old]), 0)
            launch.assert_not_called()
            request, = inbox.glob("*.json")
            self.assertEqual(json.loads(request.read_text()), ["release-producer-batch", key.value, old])
        _ = send.release_waiting_batches()
        self.assertFalse((self.root / f"{old}.timer").exists())
        new, = timers.active_callbacks()
        self.assertIn("-worker-", new.unit)
        self.assertIn("-e", new.arguments)
        self.assertEqual(self.relayed, [])

    def test_start_scan_reschedules_a_busy_producer_without_a_second_wait(self) -> None:
        at = self.producer_batch()
        self.assertEqual(self.send_producer("Busy producer.").outcome, "kept")
        timers = FakeProducerTimers(self.root)
        timer, = timers.active_callbacks()
        timers.stop(timer)
        with (review_hold.try_pause_lock(self.staff_rows["recipient"].id) as held,
              mock.patch.object(send, "now", return_value=at + timedelta(seconds=61)),
              self.expire_lock_waits(), mock.patch.object(send, "release_producer_batch") as release):
            self.assertTrue(held)
            _ = send.release_waiting_batches()
            release.assert_not_called()
        retry, = timers.active_callbacks()
        self.run_producer_callback(at + timedelta(seconds=100), retry)
        self.assertIn("Busy producer.", self.batch_text(self.relayed[0]))

    def test_worker_rearms_its_own_timer_for_an_independent_retry(self) -> None:
        at = self.producer_batch()
        self.assertEqual(self.send_producer("Retry this group.").outcome, "kept")
        timers = FakeProducerTimers(self.root)
        timer, = timers.active_callbacks()
        inbox = review_hold.release_inbox()
        with file_lock.exclusive(inbox / "owner"):
            write_text_atomic(inbox / "request.json", json.dumps(timer.callback))
            with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=61)),
                  mock.patch.object(review_hold, "wait_for_release_turn", return_value=False)):
                _ = send.drain_release_requests(inbox, timer.unit)
            retry, = timers.active_callbacks()
            self.assertNotEqual(retry.unit, timer.unit)
            write_text_atomic(inbox / "request.json", json.dumps(retry.callback))
            with mock.patch.object(send, "now", return_value=at + timedelta(minutes=3)):
                _ = send.drain_release_requests(inbox, timer.unit)
        message, = self.relayed
        self.assertIn("Retry this group.", self.batch_text(message))
        self.assertEqual(timers.active_callbacks(), [])

    def test_pending_releases_both_locks_before_output_and_preserves_new_rows(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        address = f"session:{member.current_session}"
        send.enqueue(send.Message(address, "fixture", "", "First row.", None), "offline", send.now())
        with (mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": str(member.current_session)}),
              file_lock.exclusive(send.STATE / ".lock"), mock.patch.object(send, "locked") as blocking):
            self.assertEqual(send.pending(None), "")
            blocking.assert_not_called()

        def output(value: str, *, flush: bool) -> None:
            self.assertTrue(flush)
            self.assertIn("First row.", value)
            with (review_hold.try_pause_lock(member.id) as free,
                  file_lock.exclusive(send.STATE / ".lock", wait=False) as acquired):
                self.assertTrue(free)
                self.assertIs(acquired, file_lock.LockResult.ACQUIRED)
            send.enqueue(send.Message(address, "fixture", "", "New row.", None), "offline", send.now())

        with mock.patch.object(builtins, "print", side_effect=output):
            self.assertIn("First row.", send.pending(member.name, emit=True))
        remaining = send.pending(member.name)
        self.assertIn("New row.", remaining)
        self.assertNotIn("First row.", remaining)

        worker = replace(self.staff_rows["id-1"], kind="worker", parent=staff.ReportsTo(member.id))
        self.staff_rows[worker.id] = worker
        self.session("owner", "owner")
        self.staff_rows["owner"] = replace(self.staff_rows["owner"], duties=(staff.Duty.MESSAGE_OWNER_NOTICES,))
        for emit in (False, True):
            with self.subTest(emit=emit), redirect_stdout(io.StringIO()) as printed:
                body = f"Detached run: stopped-{emit}"
                send.queue_run_result(worker.id, body, body, after_stop=True)
                source = send.queue_path(send.staff_queue_key(worker.id))
                entry, = send.read_queue(source)
                with mock.patch.object(review_hold, "request_kept_delivery", side_effect=review_hold.mark_kept):
                    send.report_result_staff_error(entry, staff.StaffUnreadable("offline"))
                self.assertIn(body, send.pending(member.name, emit=emit))
                self.assertEqual(printed.getvalue().count(body), int(emit))
                self.assertEqual(send.pending(member.name), "")
                self.assertFalse(send.read_queue(source))
                _ = send.deliver_kept(worker.id)
                _ = send.deliver_kept(member.id)
                self.assertFalse(self.relayed)
                self.assertFalse(send.pending("staff:owner"))

    def test_busy_kept_recipient_gets_a_notice_check_without_an_unlock(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        self.session("id-1", "id-1")
        _ = write_config_fixture(self.root / "config/send.conf", "session_batch_minutes=1")
        at = send.now()
        owner = send.StableRecipient(send.staff_queue_key(member.id))
        message = send.Message(member.name, "id-1", "", "Busy report.", None, stamp=send.ClaudeSender("id-1"))
        send.enqueue(message, "busy", at, recipient=owner, kept_after_busy=True)
        folder = review_hold.release_inbox()
        write_text_atomic(folder / "request.json", json.dumps(["deliver-kept", member.id]))
        with (review_hold.try_pause_lock(member.id) as held,
              mock.patch.object(send, "now", return_value=at) as clock):
            self.assertTrue(held)
            notices = {identity: 0.0 for identity in send.drain_release_requests(folder)}
            self.assertEqual(send.next_kept_notice(notices), at.timestamp() + 60)
            self.assertEqual(self.relayed, [])
            clock.return_value = at + timedelta(minutes=1)
            self.assertIsNone(send.next_kept_notice(notices))
            self.assertEqual(send.deliver_kept(member.id), 0)
        notice, = self.relayed
        self.assertIn("Busy report.", notice.text)
        self.assertIn("missed the release time", notice.text)
        self.assertEqual(len(self.kept_entries(member)), 1)

    def test_restarted_worker_restores_the_original_kept_notice_deadline(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        self.session("id-1", "id-1")
        _ = write_config_fixture(self.root / "config/send.conf", "session_batch_minutes=1")
        at = send.now()
        owner = send.StableRecipient(send.staff_queue_key(member.id))
        message = send.Message(member.name, "id-1", "", "Saved before restart.", None, stamp=send.ClaudeSender("id-1"))
        send.enqueue(message, "busy", at, recipient=owner, kept_after_busy=True)
        folder = review_hold.release_inbox()
        request = folder / "request.json"
        write_text_atomic(request, json.dumps(["deliver-kept", member.id]))
        with (review_hold.try_pause_lock(member.id) as held,
              mock.patch.object(send, "now", return_value=at) as clock):
            self.assertTrue(held)
            self.assertEqual(send.drain_release_requests(folder), {member.id})
            self.assertFalse(request.exists())
            # A replacement worker has only the saved row and a different configuration.
            _ = write_config_fixture(self.root / "config/send.conf", "session_batch_minutes=15")
            clock.return_value = at + timedelta(seconds=59)
            restored = send.restore_kept_notices()
            self.assertEqual(send.next_kept_notice(restored), at.timestamp() + 60)
            self.assertEqual(self.relayed, [])
            clock.return_value = at + timedelta(minutes=1)
            self.assertIsNone(send.next_kept_notice(restored))
            self.assertIsNone(send.next_kept_notice(send.restore_kept_notices()))
        notice, = self.relayed
        self.assertIn("Saved before restart.", notice.text)
        self.assertEqual(len(self.kept_entries(member)), 1)

    def test_one_queue_rewrite_for_a_single_row_and_for_old_identical_rows(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        owner = send.staff_queue_key(member.id)
        path = send.queue_path(owner)
        path.parent.mkdir(exist_ok=True)
        rewrite = send._rewrite_queue  # pyright: ignore[reportPrivateUsage]
        for count in (1, 3):
            row: dict[str, object] = {"to": owner, "from": "fixture", "summary": "", "time": send.now().isoformat(),
                   "stable_recipient": owner, "text": f"Report {count}.", "kept_after_busy": True,
                   "key": None, "reason": "busy"}
            if count == 1:
                row["kept_id"] = uuid4().hex
            write_text_atomic(path, (json.dumps(row) + "\n") * count)
            with mock.patch.object(send, "_rewrite_queue", wraps=rewrite) as writes:
                self.assertEqual(send.deliver_kept(member.id), 0)
                self.assertEqual(writes.call_count, 1)
            self.assertFalse(path.exists())
            self.assertEqual(self.relayed[-1].text.count(f"Report {count}."), count)

    def test_release_launches_one_process_for_many_wakes(self) -> None:
        folder = review_hold.release_inbox()
        owners: list[int] = []

        def launch(_command: list[str], *, stdin: int, **_options: object) -> None:
            owners.append(os.dup(stdin))

        try:
            with (mock.patch("scripts.lib.process_stop.own_scope_prefix", return_value=[]),
                  mock.patch.object(subprocess, "Popen", side_effect=launch)):
                for identity in ("recipient", "id-1", "recipient"):
                    _ = review_hold.start_kept_delivery(staff.StaffId(identity))
            self.assertEqual(len(owners), 1)
            marker = self.root / "second-process"
            timer = review_hold.timer_gate(["/bin/sh", "-c", f"touch {marker}"])
            _ = subprocess.run(timer, check=True, timeout=TEST_HANG_GUARD_SECS)
            self.assertFalse(marker.exists())
            self.assertEqual(len(list(folder.glob("*.json"))), 3)
        finally:
            for descriptor in owners:
                os.close(descriptor)

    def test_standalone_release_inherits_only_the_conversation_lock(self) -> None:
        identity = self.staff_rows["recipient"].id
        key = review_hold.BatchRecipientKey.director("recipient")
        sender = self.root / "send.py"
        shared = send.STATE / ".lock"
        pause = review_hold.kept_marker(identity).with_suffix("")
        with shared.open("a") as message_lock:
            os.set_inheritable(message_lock.fileno(), True)
            fcntl.flock(message_lock, fcntl.LOCK_EX)
            _ = sender.write_text(f"""
import os
assert os.path.samefile(0, {str(pause)!r})
try:
    os.fstat({message_lock.fileno()})
except OSError:
    pass
else:
    raise AssertionError("the release inherited the message lock")
os.unlink({str(pause.with_suffix(".releases") / key.value)!r})
""")
            with (mock.patch.object(review_hold, "__file__", str(sender)),
                  mock.patch.object(review_hold, "release_marked_group", None),
                  mock.patch.object(review_hold, "_start_release") as wake):
                with review_hold.try_pause_lock(identity) as held:
                    self.assertTrue(held)
                    with (self.assertRaises(review_hold.DirectorReleaseLockBusy),
                          review_hold.try_director_release_locks(),
                          review_hold.director_release_lock(identity, key, wake_on_unlock=True)):
                        self.fail("The conversation lock was busy.")
                wake.reset_mock()
                with review_hold.pause_lock(identity):
                    self.assertFalse((pause.with_suffix(".releases") / key.value).exists())
                wake.assert_not_called()

    def test_kept_drain_never_waits_for_message_state_under_the_pause_lock(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        _ = self.keep_while_busy(member, "Saved report.")
        acquire = send.locked

        @contextmanager
        def checked() -> Generator[None]:
            with review_hold.try_pause_lock(member.id) as available:
                self.assertTrue(available)
            with acquire():
                yield

        with (mock.patch.object(send, "locked", side_effect=checked),
              mock.patch.object(review_hold, "start_kept_delivery")):
            self.assertEqual(send.deliver_kept(member.id), 0)

    def test_kept_group_releases_the_pause_lock_and_excludes_a_second_drain(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        _ = self.keep_while_busy(member, "First report.", "--key", "first-report")
        _ = self.keep_while_busy(member, "Second report.", "--urgent")

        def relay(message: send.Message, timeout: float) -> send.Result:
            with file_lock.exclusive(send.STATE / ".lock", wait=False) as acquired:
                self.assertIs(acquired, file_lock.LockResult.ACQUIRED)
            with review_hold.try_pause_lock(member.id) as available:
                self.assertTrue(available)
            self.assertEqual(send.deliver_kept(member.id), 0)
            self.assertEqual(send.pending(member.name), "")
            return self.relay(message, timeout)

        rewrite = send._rewrite_queue  # pyright: ignore[reportPrivateUsage]
        with (mock.patch.object(send, "relay", side_effect=relay), mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "_rewrite_queue", wraps=rewrite) as writes):
            self.assertEqual(send.deliver_kept(member.id), 0)
            self.assertEqual(writes.call_count, 1)
        message, = self.relayed
        self.assertTrue(message.urgent)
        self.assertLess(message.text.index("First report."), message.text.index("Second report."))
        self.assertEqual(self.kept_entries(member), [])

    def test_failed_kept_receipt_gets_a_new_receipt_and_drains_once(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        failed = self.failed_kept_receipt(member)
        original = send.read_key_states()[failed]
        with mock.patch.object(review_hold, "start_kept_delivery"):
            self.assertEqual(send.deliver_kept(member.id), 0)
            self.assertEqual(send.deliver_kept(member.id), 0)
        delivered, = self.relayed
        self.assertEqual(delivered.text, "Saved report.")
        self.assertTrue(delivered.key and delivered.key.startswith("kept:"))
        self.assertNotEqual(delivered.key, failed)
        self.assertEqual(self.kept_entries(member), [])
        self.assertEqual(send.read_key_states()[failed], original)

    def test_failed_kept_receipt_does_not_exclude_newer_mail(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        failed = self.failed_kept_receipt(member)
        message = send.Message(member.name, "fixture", "", "Newer report.", None)
        send.enqueue(message, "busy", send.now() + timedelta(minutes=1),
                     recipient=send.StableRecipient(send.staff_queue_key(member.id)), kept_after_busy=True)
        with mock.patch.object(review_hold, "start_kept_delivery"):
            self.assertEqual(send.deliver_kept(member.id), 0)
        delivered, = self.relayed
        self.assertNotEqual(delivered.key, failed)
        self.assertLess(delivered.text.index("Saved report."), delivered.text.index("Newer report."))
        self.assertEqual(self.kept_entries(member), [])
        self.assertIn(failed, send.read_key_states())
        delivered_rows = [row for row in self.log() if row.get("kept_event") == "delivered"]
        self.assertEqual(len({row["kept_id"] for row in delivered_rows}), 2)
        self.assertEqual([row["text"] for row in delivered_rows], ["Saved report.", "Newer report."])

    def test_enqueue_logs_each_replaced_kept_copy_in_both_queues(self) -> None:
        stable = send.StableRecipient("staff:recipient")
        at = send.now()
        for index, target in enumerate(("session:first", "session:first", "session:second")):
            send.enqueue(send.Message(target, "fixture", "", f"Report {index}", "report"), "busy",
                         at + timedelta(seconds=index), recipient=stable, kept_after_busy=True)
        rows = self.log()
        self.assertEqual([(row["text"], row["kept_event"]) for row in rows],
                         [("Report 0", "removed"), ("Report 1", "removed")])
        self.assertEqual(len({row["kept_id"] for row in rows}), 2)
        self.assertEqual(send.read_queue(send.queue_path("session-first")), [])
        current, = send.read_queue(send.queue_path("session-second"))
        self.assertEqual(current["text"], "Report 2")

    def test_removed_kept_copies_log_the_original_keys_once(self) -> None:
        owner = "session:recipient"
        for key in ("first", "second"):
            send.enqueue(send.Message(owner, "fixture", "", "Report.", key), "busy", send.now(),
                         recipient=send.StableRecipient(owner), kept_after_busy=True)
        self.assertEqual(send.remove_queued_key(owner, "first", recipient=send.StableRecipient(owner)), 1)
        self.assertEqual(send.retire(owner, "fixture", "second"), 1)
        self.assertEqual([row["key"] for row in self.log() if row.get("kept_event") == "removed"], ["first", "second"])

    def test_accepted_kept_receipt_overrides_a_failed_attempt(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed):
                receipt = self.failed_kept_receipt(member)
                with send.key_states() as states:
                    if confirmed:
                        states[receipt]["once_confirmed"] = True
                    else:
                        states[receipt]["once_accepted"] = True
                self.assertEqual(send.deliver_kept(member.id), 0)
                self.assertEqual(self.kept_entries(member), [])
                self.assertEqual(self.relayed, [])

        self.assertEqual([row.get("kept_event") for row in self.log()], ["delivered", "delivered"])

    def test_pending_releases_a_failed_receipt_but_preserves_an_uncertain_attempt(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        receipt = self.failed_kept_receipt(member)
        claim = send.RelayAcceptanceUnconfirmed(stage="relay-unconfirmed", entry_id="new",
                                                owner_pid=1, owner_start="1")
        with send.key_states() as states:
            states[receipt].setdefault("pending", {})["other"] = send.PendingDelivery(
                started=send.now().isoformat(), limit_seconds=40, postmaster=claim)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": str(member.current_session)}):
            self.assertEqual(send.pending(None), "")
            _, entries, selected = send.claim_kept(member)
            self.assertEqual(selected, receipt)
            self.assertEqual(len(entries), 1)
            with send.key_states() as states:
                del states[receipt].setdefault("pending", {})["other"]
            self.assertIn("Saved report.", send.pending(None))
            self.assertEqual(send.pending(None), "")
        self.assertIn(receipt, send.read_key_states())

        self.assertEqual([row.get("kept_event") for row in self.log()], ["delivered"])

    def test_failed_kept_group_remains_in_pending_without_a_second_copy(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        _ = self.keep_while_busy(member, "First report.")
        _ = self.keep_while_busy(member, "Second report.")
        self.outcome = send.Result("queued", "busy")
        with mock.patch.object(review_hold, "start_kept_delivery"), redirect_stderr(io.StringIO()):
            self.assertEqual(send.deliver_kept(member.id), send.EXIT["failed"])
            self.assertEqual(len(self.relayed), 1)
            self.assertEqual(len(self.kept_entries(member)), 2)
            self.assertEqual([entry["outcome"] for entry in self.log()[-2:]], ["kept", "measured"])
            with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": str(member.current_session)}):
                pending = send.pending(None)
                self.assertEqual(pending.count("First report."), 1)
                self.assertEqual(pending.count("Second report."), 1)
                self.assertEqual(send.pending(None), "")

    def test_only_the_new_row_gets_a_notice_and_both_rows_arrive(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        self.session("id-1", "id-1")
        _ = write_config_fixture(self.root / "config/send.conf", "session_batch_minutes=1")
        at = send.now()
        owner = send.staff_queue_key(member.id)
        path = send.queue_path(owner)
        path.parent.mkdir(exist_ok=True)
        old: dict[str, object] = {"to": owner, "stable_recipient": owner, "from": "id-1", "sender_native_id": "session:id-1",
               "summary": "", "time": (at - timedelta(days=1)).isoformat(), "text": "Old report.",
               "kept_after_busy": True, "key": None, "reason": "busy"}
        write_text_atomic(path, json.dumps(old) + "\n")
        self.assertNotIn(member.id, send.restore_kept_notices())
        self.assertIsNone(send.check_kept_notices(member))
        message = send.Message(member.name, "id-1", "", "New report.", None, stamp=send.ClaudeSender("id-1"))
        send.enqueue(message, "busy", at, recipient=send.StableRecipient(owner), kept_after_busy=True)
        self.assertEqual(send.restore_kept_notices()[member.id], at.timestamp() + 60)
        self.assertEqual(self.relayed, [])
        with mock.patch.object(send, "now", return_value=at + timedelta(seconds=61)):
            self.assertIsNone(send.check_kept_notices(member))
            self.assertIsNone(send.check_kept_notices(member))
            self.assertEqual(send.deliver_kept(member.id), 0)
        notice, delivery = self.relayed
        self.assertIn("New report.", notice.text)
        self.assertNotIn("Old report.", notice.text)
        self.assertIn("Old report.", delivery.text)
        self.assertIn("New report.", delivery.text)
        self.assertEqual(self.kept_entries(member), [])

    def test_late_kept_rows_each_notify_the_sender_once(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        self.session("id-1", "id-1")
        _ = write_config_fixture(self.root / "config/send.conf", "session_batch_minutes=1\ndelivery_copy_limit=3")
        at = send.now()
        owner = send.StableRecipient(send.staff_queue_key(member.id))
        for text in ("First report.", "Second report."):
            message = send.Message(member.name, "id-1", "", text, None, stamp=send.ClaudeSender("id-1"))
            send.enqueue(message, "busy", at, recipient=owner, kept_after_busy=True)
        with (mock.patch.object(send, "send_kept", return_value=send.Result("failed", "busy")),
              mock.patch.object(review_hold, "start_kept_delivery"), redirect_stderr(io.StringIO())):
            self.assertEqual(send.deliver_kept(member.id), send.EXIT["failed"])
            self.assertEqual(self.relayed, [])
            with mock.patch.object(send, "now", return_value=at + timedelta(minutes=2)):
                self.assertEqual(send.deliver_kept(member.id), send.EXIT["failed"])
                self.assertEqual(send.deliver_kept(member.id), send.EXIT["failed"])
        self.assertEqual(len(self.relayed), 2)
        self.assertIn("First report.", self.relayed[0].text)
        self.assertIn("Second report.", self.relayed[1].text)
        self.assertEqual(len(self.kept_entries(member)), 2)

    def test_an_urgent_kept_message_arrives_as_urgent(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        _ = self.keep_while_busy(member, "Kept and urgent.", "--urgent")
        with mock.patch.object(review_hold, "start_kept_delivery"):
            self.assertEqual(send.deliver_kept(member.id), 0)
        [message] = self.relayed
        self.assertEqual(message.text, "Kept and urgent.")
        self.assertTrue(message.urgent)

    def test_kept_review_honors_the_batch_receipt_under_the_staff_id(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        owner = send.staff_queue_key(member.id)
        at = send.now()
        for minutes in (-15, 15):
            with self.subTest(minutes=minutes):
                key = f"review:owner-{minutes}"
                message = send.Message(member.name, "change_page", "", "New bug I495.", key)
                send.enqueue(message, "busy", at, recipient=send.StableRecipient(owner), kept_after_busy=True)
                saved = review_hold.ReviewMessage(message.sender, at.timestamp(), message.text,
                                                  key=key, key_recipient=member.id)
                send.record_released_acceptances((saved,), owner, (at + timedelta(minutes=minutes)).timestamp())
                with mock.patch.object(repeat_guard, "check", wraps=repeat_guard.check) as guard:
                    self.assertEqual(send.deliver_kept(member.id), 0)
                    self.assertEqual(send.deliver_kept(member.id), 0)
                    guard.assert_not_called()
                self.assertEqual(self.kept_entries(member), [])
                self.assertEqual(self.relayed, [])

    def test_kept_review_still_delivers_after_a_queue_handoff_or_another_owner_receipt(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        key = "review:another-owner"
        at = send.now()
        message = send.Message(member.name, "change_page", "", "New report.", key)
        send.enqueue(message, "busy", at, recipient=send.StableRecipient(send.staff_queue_key(member.id)),
                     kept_after_busy=True)
        send.record_acceptance(replace(message, to=member.id), at, wait=send_result.HandoffWait.QUEUED)
        send.record_acceptance(replace(message, to="another-owner"), at)
        with mock.patch.object(review_hold, "start_kept_delivery"):
            self.assertEqual(send.deliver_kept(member.id), 0)
        self.assertEqual([item.key for item in self.relayed], [key])
        self.assertEqual(self.kept_entries(member), [])

    def test_next_delivery_retries_an_exhausted_direct_relay(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        key = "style-sync:cargo-liner-style"
        args = local_options(["--to", member.name, "--from", "style_sync", "--text", "Update the style.",
                              "--key", key, "--repeat-minutes", "30"])
        _ = write_config_fixture(self.root / "config/detached_runs.conf", "result_push_retries=1\n")
        self.outcome = send.UncertainRelayDelivery("failed", "The socket timed out.")
        with mock.patch.object(send, "_can_keep_transport", return_value=False):
            self.assertEqual(send.send(args).outcome, "failed")
        with mock.patch.object(review_hold, "request_kept_delivery"):
            self.assertEqual(send.send(args).outcome, "kept")
        entry, = self.kept_entries(member)
        self.assertEqual(entry["key"], key)
        self.outcome = send.Result("sent", "accepted")
        with mock.patch.object(review_hold, "start_kept_delivery"):
            self.assertEqual(send.deliver_kept(member.id), 0)
        self.assertEqual([(item.key, item.text) for item in self.relayed], [(key, "Update the style.")] * 2)
        self.assertEqual(self.kept_entries(member), [])

    def test_unconfirmed_worker_completion_retries_before_the_limit(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        key = "worker-completion:archive:done"
        body = "The archive is complete."
        args = local_options(["--to", f"session:{member.current_session}", "--from", "impl3", "--text", body,
                              "--key", key, "--recipient-key", send.staff_queue_key(member.id), "--repeat-minutes", "30"])
        _ = write_config_fixture(self.root / "config/detached_runs.conf", "result_push_retries=3\n")
        self.outcome = send.UncertainRelayDelivery("failed", "The socket timed out.")
        with mock.patch.object(send, "_can_keep_transport", return_value=False):
            self.assertEqual(send.send(args).outcome, "failed")
        with (mock.patch.object(send, "_owner_released", return_value=True),
              mock.patch.object(send, "relay_transcript_received", return_value=False),
              mock.patch.object(review_hold, "request_kept_delivery") as request):
            result = send.send(args)
            self.assertEqual(result.outcome, "kept", result.detail)
            self.assertNotIn("do not resend", result.detail)
            request.assert_called_once_with(member.id)
        entry, = self.kept_entries(member)
        self.assertEqual((entry["key"], entry["text"]), (key, body))
        self.assertEqual(self.log()[-1]["outcome"], "kept")
        self.outcome = send.Result("sent", "accepted")
        with mock.patch.object(review_hold, "start_kept_delivery"):
            self.assertEqual(send.deliver_kept(member.id), 0)
            self.assertEqual(send.deliver_kept(member.id), 0)
        self.assertEqual([item.text for item in self.relayed], [body, body])
        self.assertEqual(self.kept_entries(member), [])

    def test_legacy_kept_worker_notice_uses_a_separate_receipt_after_relay_failure(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        # Reproduce a claim from before the queue handoff.
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        key = "worker-completion:exhausted:done"
        body = "The work is complete."
        owner = send.staff_queue_key(member.id)
        args = local_options(["--to", f"session:{member.current_session}", "--from", "fixture", "--text", body,
                              "--key", key, "--recipient-key", owner, "--repeat-minutes", "30"])
        _ = write_config_fixture(self.root / "config/detached_runs.conf", "result_push_retries=1\n")
        self.outcome = send.UncertainRelayDelivery("failed", "The socket timed out.")
        with (mock.patch.object(send, "_owner_released", return_value=True),
              mock.patch.object(send, "relay_transcript_received", return_value=False)):
            with mock.patch.object(send, "_can_keep_transport", return_value=False):
                self.assertEqual(send.send(args).outcome, "failed")
            with mock.patch.object(review_hold, "start_kept_delivery"):
                self.assertEqual(send.send(args).outcome, "kept")
        self.assertEqual(len(self.relayed), 1)
        self.relayed.clear()
        self.outcome = send.Result("sent", "accepted")
        with mock.patch.object(review_hold, "start_kept_delivery"):
            self.crash_at_the_removal(member)
            self.assertEqual(send.deliver_kept(member.id), 0)
        delivered, = self.relayed
        self.assertEqual(delivered.text, body)
        self.assertTrue(delivered.once_per_key)
        self.assertNotEqual(delivered.key, key)
        self.assertEqual(self.kept_entries(member), [])
        self.assertTrue(any(marker.get("relay_failed") for marker in
                            send.pending_deliveries(send.read_key_states()[key]).values()))

    def test_pause_error_preserves_a_failed_owner_check(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        self.session("recipient", "recipient")
        failure = unit_lookup.ClaudeOwnerMismatch("the socket owner changed")
        for address in ("session:recipient", f"uds:{self.root / 'recipient.sock'}"):
            plan = mock.Mock(return_value=send.ClaudeRoutingFailed(failure))
            errors: list[int] = []

            def check_pause(*_args: object, **_kwargs: object) -> review_hold.NoDirectorPause:
                if plan.called:
                    errors.append(errno.EBADF)
                    raise OSError(errno.EBADF, "Bad file descriptor")
                return review_hold.NoDirectorPause()

            with (self.subTest(address=address),
                  mock.patch.object(send, "relay_plan", plan),
                  mock.patch.object(review_hold, "director_pause", side_effect=check_pause),
                  mock.patch.object(review_hold, "start_kept_delivery") as start):
                result = send.send(local_options(["--to", address, "--from", "fixture", "--text", "Notice."]))
                plan.assert_called_once()
                self.assertEqual(errors, [errno.EBADF])
                self.assertEqual(result.outcome, "kept")
                self.assertIn(failure.reason, result.detail)
                start.assert_called_once()
                self.assertEqual(self.kept_entries(self.staff_rows["recipient"]), [])
                self.assertEqual(self.relayed, [])

    def test_pause_check_with_a_bad_descriptor_keeps_the_socket_notice(self) -> None:
        _ = self.enterContext(mock.patch.object(send, "sender_stamp", return_value=send.ClaudeSender("fixture")))
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        address = f"uds:{self.root / f'{member.current_session}.sock'}"
        options = local_options(["--to", address, "--from", "fixture", "--text", "The work is complete."])
        with (mock.patch.object(review_hold, "start_kept_delivery") as start,
              mock.patch.object(review_hold, "director_pause", side_effect=OSError(errno.EBADF, "Bad file descriptor"))):
            result = send.send(options)
            self.assertEqual(result.outcome, "kept", result.detail)
            start.assert_called_once_with(member.id)
        entry, = self.kept_entries(member)
        self.assertEqual(entry["text"], "The work is complete.")
        self.assertEqual(self.relayed, [])
        self.assertEqual(send.deliver_kept(member.id), 0)
        self.assertEqual([message.text for message in self.relayed], [entry["text"]])
        self.assertEqual(self.kept_entries(member), [])

    def test_a_keyed_notice_retried_during_a_busy_lock_delivers_one_kept_copy(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        args = ("--key", "worker-completion:pass:done", "--recipient-key", send.staff_queue_key(member.id),
                "--repeat-minutes", "30")
        held, release = Event(), Event()

        def hold() -> None:
            with review_hold.pause_lock(member.id):
                held.set()
                _ = release.wait(TEST_HANG_GUARD_SECS)

        notice = local_options(["--to", f"session:{member.current_session}", "--from", "fixture",
                                "--text", "The work is complete.", "--timeout", "0.2", *args])
        with (mock.patch.object(review_hold, "start_kept_delivery"), ThreadPoolExecutor(1) as pool):
            holder = pool.submit(hold)
            try:
                self.assertTrue(held.wait(TEST_HANG_GUARD_SECS))
                self.assertEqual(send.send(notice).outcome, "queued")
                self.assertEqual(send.send(notice).outcome, "skipped")
                entry, = self.kept_entries(member)
                self.assertEqual(entry["key"], notice.key)
                self.assertEqual(self.relayed, [])
            finally:
                release.set()
            holder.result()
            self.assertEqual(send.deliver_kept(member.id), 0)
        self.assertEqual(list((send.STATE / "delivery-locks").iterdir()), [])
        self.assertEqual(send.send(notice).outcome, "skipped")
        self.assertEqual(self.kept_entries(member), [])
        self.assertEqual([message.key for message in self.relayed], [notice.key])

    def test_a_kept_message_arrives_as_a_direct_send_with_one_header(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        for summary in ("", "Short summary"):
            self.relayed.clear()
            # One text for each pass: the repeat guard holds a fourth copy of one text.
            text = f"Same text, summary {summary!r}."
            _ = self.keep_while_busy(member, text, "--summary", summary)
            with mock.patch.object(review_hold, "start_kept_delivery"):
                self.assertEqual(send.deliver_kept(member.id), 0)
            direct = send.send(local_options(["--to", member.name, "--from", "fixture", "--text", text,
                                              "--summary", summary]))
            self.assertEqual(direct.outcome, "sent", direct.detail)
            kept, sent = self.relayed
            self.assertEqual((kept.text, kept.summary, kept.shown_sender, kept.sender, kept.urgent),
                             (sent.text, sent.summary, sent.shown_sender, sent.sender, sent.urgent))

    def test_a_message_kept_during_a_delivery_run_starts_the_next_run_at_the_unlock(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        _ = self.keep_while_busy(member, "First kept.")
        real = send.send_kept
        starts: list[staff.StaffId] = []

        def send_and_keep_another(entry: send.QueuedMessage, receipt: str) -> send.Result:
            # A keeper that writes its mark after the claim loop: its own try fails, as this run holds the lock.
            review_hold.mark_kept(member.id)
            return real(entry, receipt)

        with (mock.patch.object(send, "send_kept", side_effect=send_and_keep_another),
              mock.patch.object(review_hold, "start_kept_delivery", side_effect=starts.append)):
            self.assertEqual(send.deliver_kept(member.id), 0)
        self.assertEqual(starts, [member.id])
        self.assertEqual([message.text for message in self.relayed], ["First kept."])

    def test_a_crash_between_claim_and_send_leaves_the_message_for_pending(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        _ = self.keep_while_busy(member, "Claimed, then a crash.")
        with (mock.patch.object(send, "send_kept", side_effect=RuntimeError("crash")),
              mock.patch.object(review_hold, "start_kept_delivery")):
            with self.assertRaises(RuntimeError):
                _ = send.deliver_kept(member.id)
        [entry] = self.kept_entries(member)
        self.assertIn("kept_receipt", entry)
        self.assertEqual(self.relayed, [])
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": str(member.current_session)}):
            self.assertIn("Claimed, then a crash.", send.pending(None))
            self.assertEqual(send.pending(None), "")

    def test_a_crash_after_the_send_does_not_send_or_show_the_message_again(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        _ = self.keep_while_busy(member, "Sent, then a crash.")
        self.crash_at_the_removal(member)
        self.assertEqual([message.text for message in self.relayed], ["Sent, then a crash."])
        with mock.patch.object(review_hold, "start_kept_delivery"):
            self.assertEqual(send.deliver_kept(member.id), 0)
        self.assertEqual(len(self.relayed), 1)
        self.assertEqual(self.kept_entries(member), [])

    def test_pending_drops_a_sent_message_that_a_crash_left_in_the_queue(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        _ = self.keep_while_busy(member, "Sent before pending.")
        self.crash_at_the_removal(member)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": str(member.current_session)}):
            self.assertEqual(send.pending(None), "")
        self.assertEqual(len(self.relayed), 1)
        self.assertFalse([key for key in send.read_key_states() if key.startswith("kept:")])

    def test_a_kept_message_for_a_paused_director_waits_for_the_pause_transfer(self) -> None:
        member = self.staff_rows["recipient"]
        self.session(str(member.current_session), "recipient")
        _ = self.keep_while_busy(member, "Kept during a pause.")
        hold = cast(review_hold.DirectorPauseHold, mock.create_autospec(review_hold.DirectorPauseHold, instance=True))
        with (mock.patch.object(send, "current_director_hold", return_value=hold),
              mock.patch.object(review_hold, "start_kept_delivery")):
            self.assertEqual(send.deliver_kept(member.id), 0)
        self.assertEqual(self.relayed, [])
        self.assertEqual([entry["text"] for entry in self.kept_entries(member)], ["Kept during a pause."])

    def test_retirement_allows_a_new_keyed_send(self) -> None:
        self.session("id-1", "recipient")
        self.outcome = send.Result("queued", "relay unavailable")
        first = send.send(local_options([
            "--to", "session:id-1", "--from", "shutdown", "--key", "shutdown-owner-id-1",
            "--text", "restart_support first",
        ]))
        self.assertEqual(first.outcome, "queued")
        self.assertEqual(send.retire("session:id-1", "shutdown", "shutdown-owner-id-1"), 1)

        self.outcome = send.Result("sent", "ok")
        delivered = send.send(local_options([
            "--to", "session:id-1", "--from", "shutdown", "--key", "shutdown-owner-id-1",
            "--text", "cancel instead",
        ]))

        self.assertEqual(delivered.outcome, "sent")
        self.assertEqual(send.pending("recipient"), "")

    def test_retirement_by_roster_name_allows_a_new_keyed_send(
        self,
    ) -> None:
        _ = self.staff_rows.pop("recipient")
        self.staff_member("id-1", "recipient")
        self.outcome = send.Result("queued", "relay unavailable")
        queued = send.send(local_options([
            "--to", "recipient", "--from", "shutdown", "--key", "shutdown-owner-id-1",
            "--text", "restart_support first",
        ]))
        self.assertEqual(queued.outcome, "queued")
        self.assertEqual(send.retire("recipient", "shutdown", "shutdown-owner-id-1"), 1)

        self.session("id-1", "recipient")
        recipient = roster.RosterEntry(
            "machine", "claude", "freestanding", "recipient", "running",
            roster.Messageable("session:id-1"), "/work", roster.NoShowrunner(),
            roster.NoDirector(), roster.NotAWorker(),
        )
        self.outcome = send.Result("sent", "ok")
        with mock.patch.object(
            roster, "roster", return_value=self.recipient_roster([recipient], []),
        ):
            delivered = send.send(local_options([
                "--to", "recipient", "--from", "shutdown", "--key", "shutdown-owner-id-1",
                "--text", "cancel instead",
            ]))

        self.assertEqual(delivered.outcome, "sent")
        self.assertEqual(send.pending("recipient"), "")

    def test_retire_removes_only_the_shutdown_messages_for_one_address(self) -> None:
        key = "shutdown-owner-id-1"
        messages = (
            ("session:id-1", "shutdown", key, "keyed restart_support"),
            ("session:id-1", "shutdown", None, "old unkeyed cancel"),
            ("session:id-1", "showrunner", None, "keep same address"),
            ("session:id-2", "shutdown", key, "keep other address"),
        )
        for address, sender, message_key, text in messages:
            argv = ["--to", address, "--from", sender, "--text", text]
            if message_key is not None:
                argv[4:4] = ["--key", message_key]
            self.assertEqual(send.send(local_options(argv)).outcome, "queued")

        output = io.StringIO()
        with redirect_stdout(output):
            code = send.main([
                "retire", "--to", "session:id-1", "--from", "shutdown", "--key", key,
            ])

        self.assertEqual(code, 0)
        self.assertIn("2", output.getvalue())
        self.session("id-1", "one")
        self.session("id-2", "two")
        same_address = send.pending("one")
        self.assertNotIn("restart_support", same_address)
        self.assertNotIn("cancel", same_address)
        self.assertIn("keep same address", same_address)
        self.assertIn("keep other address", send.pending("two"))

        for address in ("session:id-1", f"uds:{self.root / 'id-1.sock'}"):
            with self.subTest(address=address):
                send.enqueue(send.Message("one", "shutdown", "", "obsolete staff notice", key),
                             "offline", send.now())
                self.assertEqual(send.retire(address, "shutdown", key), 0)
                self.assertEqual(send.retire("staff:id-1", "shutdown", key), 1)
                self.assertEqual(send.pending("one"), "")

    def test_retire_to_user_cancels_the_emergency_push_for_the_key(self) -> None:
        cases = (((0, "pushover: cancelled 1\n", ""), 0, "cancelled: the emergency push for prompt-1 stopped"),
                 ((0, "pushover: nothing to cancel\n", ""), 0,
                  "nothing to cancel: no emergency push for prompt-1 is repeating"),
                 ((1, "", "pushover: could not reach Pushover: timed out\n"), 3,
                  "FAILED: the emergency push for prompt-1 may still repeat: pushover: could not reach Pushover: timed out"))
        # A push kept during silence with the key goes too, so it never goes out when silence ends.
        kept = {"source": "stall_watch", "priority": "2", "title": "t", "message": "m", "detail": "", "key": "prompt-1"}
        (self.root / "notify").mkdir()
        _ = (self.root / "notify/silence-kept.jsonl").write_text(json.dumps(kept) + "\n"
                                                                 + json.dumps(kept | {"key": "prompt-2"}) + "\n")
        for (response, expected, line), dropped in zip(cases, ("1 kept push", "0 kept pushes", "0 kept pushes")):
            with (self.subTest(line=line), mock.patch.object(send, "run", return_value=response) as run,
                  redirect_stdout(io.StringIO()) as output):
                code = send.main(["retire", "--to", "user", "--from", "stall_watch", "--key", "prompt-1"])
            self.assertEqual(code, expected)
            self.assertEqual(output.getvalue(), f"retired 0 queued messages\ndropped {dropped}\n{line}\n")
            self.assertEqual(cast(list[str], run.call_args.args[0])[1:],
                             [str(send.USER_CHANNEL), "cancel", "--exact-tag-key", "--source", "stall_watch", "prompt-1"])
        self.assertIn('"key": "prompt-2"', (self.root / "notify/silence-kept.jsonl").read_text())

    def test_registry_argv_key_reaches_the_user_send(self) -> None:
        rendered = push_texts.render("nixos.ups_shutdown")
        options = send.parse(push_texts.user_send_argv(rendered, key="ups-shutdown")[2:])
        self.assertEqual((options.key, options.need), ("ups-shutdown", "blocked"))

    def test_keyed_shutdown_result_survives_restart_retire_and_replaces_older_result(
        self,
    ) -> None:
        address = "session:id-1"
        result_key = "shutdown-result-owner@example.com"
        restart_key = "shutdown-owner@example.com-id-1"
        messages = (
            (result_key, "first stop result"),
            (None, "old unkeyed stop result"),
            (result_key, "latest stop result"),
        )
        for key, text in messages:
            arguments = [
                "--to",
                address,
                "--from",
                "shutdown",
                "--text",
                text,
            ]
            if key is not None:
                arguments[4:4] = ["--key", key]
            self.assertEqual(
                send.send(local_options(arguments)).outcome,
                "queued",
            )

        self.assertEqual(
            send.main(
                [
                    "retire",
                    "--to",
                    address,
                    "--from",
                    "shutdown",
                    "--key",
                    restart_key,
                ]
            ),
            0,
        )

        self.session("id-1", "returned")
        pending = send.pending("returned")
        self.assertNotIn("first stop result", pending)
        self.assertNotIn("old unkeyed stop result", pending)
        self.assertIn("latest stop result", pending)

    def test_unique_claude_roster_name_delivers_to_its_session_address(self) -> None:
        recipient = self.claude_row("id-1", "recipient")

        with mock.patch.object(
            roster, "roster", return_value=self.recipient_roster([recipient], []),
        ):
            result = send.send(local_options([
                "--to", "recipient", "--from", "test", "--text", "hello by name",
            ]))

        self.assertEqual(result, send.Result("sent", "ok"))
        self.assertEqual(len(self.relayed), 1)
        self.assertEqual(self.relayed[0].to, f"uds:{self.root / 'id-1.sock'}")
        self.assertEqual(self.log()[0]["to"], "session:id-1")

    def test_a_claude_name_with_different_case_routes_to_its_session_address(self) -> None:
        recipient = self.claude_row("id-1", "morty")
        with mock.patch.object(roster, "roster", return_value=self.recipient_roster([recipient], [])):
            output = io.StringIO()
            with redirect_stdout(output):
                code = send.main(["--here", "--to", "Morty", "--from", "test", "--text", "hello by name"])
        self.assertEqual(code, 0)
        self.assertTrue(output.getvalue().startswith("SENT:"), output.getvalue())
        self.assertEqual([message.to for message in self.relayed], [f"uds:{self.root / 'id-1.sock'}"])
        self.assertEqual(self.log()[0]["to"], "session:id-1")
        self.assertFalse(send.queue_path("Morty").exists())

    def test_blind_reviewer_by_name_cannot_send_and_names_its_director(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        reviewer = roster.RosterEntry(
            "machine", "codex", "worker", "blind review", "reviewing",
            roster.CannotReceiveMessages("blind reviewer"), "/review",
            roster.UnderShowrunner("production", "runner", "session:runner"),
            roster.UnderDirector("unit", "director", "session:director"),
            roster.WorkerAssignment("review (adversary)", str(self.root / "run")),
        )
        errors = io.StringIO()
        with (
            mock.patch.object(
                roster, "roster", return_value=self.recipient_roster([reviewer], []),
            ),
            mock.patch.object(send, "relay") as claude_send,
            mock.patch.object(codex_daemon, "queue") as daemon_send,
            mock.patch.object(staff, "require_duty_holder", return_value=self.staff_rows["id-1"]),
            mock.patch.object(review_hold, "start_kept_delivery"),
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(errors),
        ):
            code = send.main(["--here",
                "--to", "blind review", "--from", "test", "--text", "hello",
            ])

        self.assertEqual(code, 0)
        self.assertTrue(output.getvalue().startswith("KEPT:"))
        self.assertEqual(
            errors.getvalue(),
            "send.py: blind review cannot take messages (blind reviewer); "
            + "contact its unit director director or wait\n",
        )
        claude_send.assert_not_called()
        daemon_send.assert_not_called()

    def test_nonmessageable_recipient_without_running_director_reaches_the_reader(
        self,
    ) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        worker = roster.RosterEntry(
            "machine", "codex", "worker", "paused worker", "waiting",
            roster.CannotReceiveMessages("worker between turns; no unit director is running"), "/work",
            roster.UnderShowrunner("production", "runner", "session:runner"),
            roster.NoDirector(),
            roster.WorkerAssignment("impl", str(self.root / "run")),
        )
        errors = io.StringIO()
        with (
            mock.patch.object(
                roster, "roster", return_value=self.recipient_roster([worker], []),
            ),
            mock.patch.object(send, "relay") as claude_send,
            mock.patch.object(codex_daemon, "queue") as daemon_send,
            mock.patch.object(send, "enqueue") as enqueue,
            mock.patch.object(staff, "require_duty_holder", return_value=self.staff_rows["id-1"]),
            mock.patch.object(review_hold, "start_kept_delivery"),
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(errors),
        ):
            code = send.main(["--here",
                "--to", "paused worker", "--from", "test", "--text", "hello",
            ])

        self.assertEqual(code, 0)
        self.assertTrue(output.getvalue().startswith("KEPT:"))
        self.assertEqual(
            errors.getvalue(),
            "send.py: paused worker cannot take messages (worker between turns; no unit director is running)\n",
        )
        claude_send.assert_not_called()
        daemon_send.assert_not_called()
        original, notice = [cast(send.Message, attempt.args[0]) for attempt in enqueue.call_args_list]
        self.assertEqual(original.to, send.staff_queue_key(self.staff_rows["unavailable:paused worker:/work"].id))
        self.assertEqual(original.text, "hello")
        self.assertEqual(notice.to, "staff:id-1")

    def test_same_name_for_two_different_sessions_remains_ambiguous(self) -> None:
        entries = [
            roster.RosterEntry("machine", "claude", "freestanding", name, "running",
                               roster.Messageable(address), "/work", roster.NoShowrunner(),
                               roster.NoDirector(), roster.NotAWorker(), registry_name=roster.RegistryName(name))
            for name, address in (("Morty", "session:first"), ("morty", "session:second"))
        ]
        with redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit) as raised:
            _ = send.resolve_recipient("Morty", send.LocalOnly(), roster.Roster(entries, []),
                                       membership=staff.StaffSnapshot(()))
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("Morty matches 2 sessions:", errors.getvalue())
        self.assertIn("session:first", errors.getvalue())
        self.assertIn("session:second", errors.getvalue())

    def test_ambiguous_name_describes_a_recipient_that_cannot_take_messages(self) -> None:
        entries = [
            roster.RosterEntry(
                "machine", "claude", "freestanding", "duplicate", "running",
                roster.Messageable("session:messageable"), "/work", roster.NoShowrunner(),
                roster.NoDirector(), roster.NotAWorker(),
            ),
            roster.RosterEntry(
                "machine", "codex", "worker", "duplicate", "reviewing",
                roster.CannotReceiveMessages("blind reviewer"), "/review",
                roster.UnderShowrunner("production", "runner", "session:runner"),
                roster.UnderDirector("unit", "director", "session:director"),
                roster.WorkerAssignment("review", str(self.root / "run")),
            ),
        ]
        errors = io.StringIO()
        with (
            mock.patch.object(
                roster, "roster", return_value=roster.Roster(entries, []),
            ),
            mock.patch.object(staff, "require_duty_holder", return_value=self.staff_rows["id-1"]),
            mock.patch.object(review_hold, "start_kept_delivery"),
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(errors),
        ):
            code = send.main(["--here",
                "--to", "duplicate", "--from", "session:test", "--text", "hello",
            ])

        self.assertEqual(code, 2)
        self.assertTrue(output.getvalue().startswith("REFUSED:"))
        self.assertIn("no staff row or live session for 'duplicate'", errors.getvalue())
        self.assertEqual(self.relayed, [])

    def test_failed_socket_lookup_prints_recipient_problem_and_omitted_count_once(self) -> None:
        target = f"uds:{self.root / 'missing.sock'}"
        own = f"{target}: session record is unreadable"
        for count in (1, 2):
            unrelated = [f"other-worker-{index}: parent is unavailable" for index in range(count)]
            errors = io.StringIO()
            with self.subTest(count=count), redirect_stderr(errors):
                route = send.resolve_recipient(target, send.LocalOnly(), roster.Roster([], [own, *unrelated]),
                                               membership=staff.snapshot(), records=[])
            self.assertIsInstance(route, send.RecipientLookupFailed)
            self.assertEqual(errors.getvalue().splitlines(), [
                f"send.py: roster: {own}",
                f"send.py: roster problems omitted: {count}; run ~/.claude/scripts/lib/py "
                + "~/.claude/scripts/message/roster.py",
            ])
        self.assertEqual(self.relayed, [])

    def test_failed_lookup_prints_only_recipient_problems_and_omitted_count(self) -> None:
        own = "missing-person: session record is unreadable"
        unrelated = "other-person: worker parent is unavailable"
        for scope in (send.LocalOnly(), send.LocalThenPeer()):
            errors = io.StringIO()
            with (self.subTest(scope=scope), redirect_stderr(errors), self.assertRaises(SystemExit) as stopped):
                _ = send.resolve_recipient("missing-person", scope, roster.Roster([], [own, unrelated]),
                                           membership=staff.snapshot())
            self.assertEqual(stopped.exception.code, 2)
            lines = errors.getvalue().splitlines()
            self.assertIn(f"send.py: roster: {own}", lines)
            self.assertIn("send.py: roster problems omitted: 1; run ~/.claude/scripts/lib/py "
                          + "~/.claude/scripts/message/roster.py", lines)
            self.assertNotIn(unrelated, errors.getvalue())
        self.assertEqual(self.relayed, [])

    def test_typed_anomaly_owner_overrides_a_name_in_its_reason(self) -> None:
        other = staff.StaffRow(staff.StaffId("other-id"), "unit", "other", staff.StaffRoot(),
                               current_session=staff.StaffId("other-session"), unit_type=staff.UnitDetails("direct"))
        anomaly = StaffRowAnomaly(other, "missing-person has no recorded document")
        observed = roster.Roster([], [], [anomaly.diagnostic], (anomaly,))
        errors = io.StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit):
            _ = send.resolve_recipient("missing-person", send.LocalOnly(), observed, membership=staff.snapshot())
        self.assertNotIn(anomaly.diagnostic, errors.getvalue())
        self.assertIn("roster problems omitted: 1", errors.getvalue())
        self.assertEqual(self.relayed, [])

    def test_recipient_staff_anomaly_keeps_its_existing_refusal(self) -> None:
        member = self.staff_rows["recipient"]
        anomaly = StaffRowAnomaly(member, "the production document is not recorded")
        observed = roster.Roster([], ["other-worker: parent is unavailable"],
                                 [anomaly.diagnostic], (anomaly,))
        errors = io.StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit) as stopped:
            _ = send.resolve_recipient("recipient", send.LocalOnly(), observed, membership=staff.snapshot())
        self.assertEqual(stopped.exception.code, 2)
        self.assertEqual(errors.getvalue().splitlines(), [
            f"send.py: {anomaly.diagnostic}",
            f"send.py: roster: warning: {anomaly.diagnostic}",
            "send.py: roster problems omitted: 1; run ~/.claude/scripts/lib/py "
            + "~/.claude/scripts/message/roster.py",
        ])
        self.assertEqual(self.relayed, [])

    def test_recipient_anomaly_refusal_prints_omitted_count_once_without_warning(self) -> None:
        member = self.staff_rows["recipient"]
        anomaly = StaffRowAnomaly(member, "the production document is not recorded")
        observed = roster.Roster([], ["other-worker: parent is unavailable"], [], (anomaly,))
        errors = io.StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit) as stopped:
            _ = send.resolve_recipient("recipient", send.LocalOnly(), observed, membership=staff.snapshot())
        self.assertEqual(stopped.exception.code, 2)
        self.assertEqual(errors.getvalue().splitlines(), [
            f"send.py: {anomaly.diagnostic}",
            "send.py: roster problems omitted: 1; run ~/.claude/scripts/lib/py "
            + "~/.claude/scripts/message/roster.py",
        ])
        self.assertEqual(self.relayed, [])

    def test_peer_lookup_failure_does_not_copy_unrelated_problems_into_its_reason(self) -> None:
        own = "codex:missing-thread: daemon is unavailable"
        unrelated = "other-worker: worker parent is unavailable"
        errors = io.StringIO()
        with (mock.patch.object(roster, "peer_roster", return_value=roster.Roster([], [own, unrelated])),
              redirect_stderr(errors)):
            route = send.resolve_recipient("codex:missing-thread", send.LocalThenPeer(), roster.Roster([], []),
                                           membership=staff.snapshot())
        self.assertEqual(route, send.RecipientLookupFailed("recipient lookup failed for 'codex:missing-thread'"))
        self.assertIn(f"send.py: roster: {own}", errors.getvalue())
        self.assertNotIn(unrelated, errors.getvalue())
        self.assertIn("roster problems omitted: 1", errors.getvalue())
        self.assertEqual(self.relayed, [])

    def test_a_member_of_this_machine_is_answered_here_when_the_peer_is_not_reached(self) -> None:
        here = remote.local_machine()
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        down = roster.Roster([], [roster.PeerNotReachedProblem(f"{remote.other_machine()}: not reached: fixture")])
        for machine, answered_here in ((here, True), (remote.other_machine(), False)):
            with self.subTest(machine=machine):
                row = staff.StaffRow(staff.StaffId("closed-member-id"), "producer", "closed-member", staff.StaffRoot(),
                                     current_session=staff.StaffId("closed-session"),
                                     doc=staff.LiveDoc(machine, folder), worktree=staff.PresentWorktree(machine, folder))
                with mock.patch.object(roster, "peer_roster", return_value=down):
                    found = send.matching_recipients("closed-member", send.LocalThenPeer(), roster.Roster([], []),
                                                     membership=staff.StaffSnapshot((row,)))
                here_answer = isinstance(found, send.RecipientMatches) and isinstance(found.destination, send.LocalOnly)
                self.assertEqual(here_answer, answered_here, found)

    def test_peer_read_supplies_this_machines_staff_document(self) -> None:
        membership = staff.snapshot()
        known = role_map.RoleMap.__new__(role_map.RoleMap)
        with (mock.patch.object(role_map, "read_role_map", return_value=known),
              mock.patch.object(roster, "peer_roster", return_value=roster.Roster([], [])) as peer):
            _ = send.matching_recipients("session:absent", send.LocalThenPeer(), roster.Roster([], []),
                                         membership=membership)
        _environment, authority = cast(tuple[object, object], peer.call_args.args)
        # A supplied document spares the peer its own staff and roster reads on each send.
        assert isinstance(authority, roster.PeerAuthority)
        self.assertIs(authority.membership, membership)
        self.assertIs(authority.accounts, known)

    def test_failed_lookup_with_only_recipient_problems_has_no_omitted_count(self) -> None:
        own = "missing-person: session record is unreadable"
        errors = io.StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit):
            _ = send.resolve_recipient("missing-person", send.LocalOnly(), roster.Roster([], [own]),
                                       membership=staff.snapshot())
        self.assertIn(f"send.py: roster: {own}", errors.getvalue())
        self.assertNotIn("omitted", errors.getvalue())
        self.assertEqual(self.relayed, [])

    def test_unreadable_roster_never_selects_a_missing_staff_recipient(self) -> None:
        unavailable = roster.Roster([], ["cannot read the worker root"])
        for target in ("unknown-claude", "worker:missing/worker"):
            errors = io.StringIO()
            with (mock.patch.object(roster, "roster", return_value=unavailable),
                  mock.patch.object(staff, "require_duty_holder", return_value=self.staff_rows["id-1"]),
                  mock.patch.object(review_hold, "start_kept_delivery"), redirect_stderr(errors)):
                result = send.send(local_options(["--to", target, "--from", "session:test", "--text", "hello"]))
            self.assertEqual(result.outcome, "refused", result.detail)
            self.assertNotIn("cannot read the worker root", errors.getvalue())
            self.assertIn("roster problems omitted: 1; run ~/.claude/scripts/lib/py "
                          + "~/.claude/scripts/message/roster.py", errors.getvalue())
            if target.startswith("worker:"):
                self.assertIn("no roster session has address worker:missing/worker", errors.getvalue())
            else:
                self.assertIn("no staff row or live session for 'unknown-claude'", errors.getvalue())
        self.assertEqual(self.relayed, [])
        self.assertFalse(send.read_queue(send.queue_path("staff:id-1")))


class ReadRelayTests(ShutdownTestCase):
    FORWARDED: send.RelayForward = send.RelayRequestForwarded("t1", "hello")
    state: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = self.enterContext(mock.patch.object(send, "STATE", self.state))

    def read_relay(self, stdout: str, forward: send.RelayForward = FORWARDED
                   ) -> send.CheckedRelayAcceptance | send.Result:
        return send.read_relay(send.RelayTransportResponse(0, stdout, "", RELAY_FIXTURE_TARGET, forward), "hello")

    def test_delivered_verbatim(self) -> None:
        result = self.read_relay(stream(INIT, call(STAND_IN), answer(OK)))
        self.assertEqual(result, send.CheckedRelayAcceptance("t1", "mode auto; verbatim; queued there (msg_id m1)"))
        self.assertEqual(relay_mismatches(self.state), [])

    def test_forwarded_changed_call_is_accepted_and_records_the_difference(self) -> None:
        for text, target, logged_target, truncated, difference in (
            ("hello", RELAY_FIXTURE_TARGET, RELAY_FIXTURE_TARGET, False,
             {"first_difference": 0, "approved_window": STAND_IN, "sent_window": "hello"}),
            ("approved", RELAY_FIXTURE_TARGET, RELAY_FIXTURE_TARGET, False,
             {"first_difference": 8, "approved_window": STAND_IN, "sent_window": "approved"}),
            (STAND_IN, "session:other", "session:other", False, None),
            (STAND_IN, "a" * 257, "a" * 256, True, None),
        ):
            with self.subTest(text=text, target=target):
                result = self.read_relay(stream(INIT, call(text, target=target), answer(OK)))
                self.assertEqual(result, send.CheckedRelayAcceptance(
                    "t1", "mode auto; verbatim; queued there (msg_id m1); guard set the approved input"))
                entry = relay_mismatches(self.state)[-1]
                self.assertEqual((entry["to"], entry["to_truncated"]), (logged_target, truncated))
                self.assertEqual(entry.get("text_difference"), difference)

    def test_changed_call_without_a_forward_is_refused(self) -> None:
        events = stream(INIT, call("changed"), answer(OK))
        result = self.read_relay(events, send.RelayRequestNotForwarded())
        self.assertIsInstance(result, send.RefusedRelayRequest)
        self.assertEqual(result, send.Result("refused", "SendMessage used a different target or payload"))
        self.assertEqual(len(relay_mismatches(self.state)), 1)

    def test_multiple_changed_calls_are_logged_before_the_forward_result(self) -> None:
        events = stream(INIT, call("changed", target="session:first"), call(STAND_IN, "t2", target="session:second"))
        refused = send.RefusedRelayRequest("failed", "the relay tool call has no approval")
        for forward, expected in (
            (send.RelayRequestNotForwarded(), send.RecipientNotReached("failed", "2 SendMessage calls")),
            (refused, refused),
            (send.RelayRequestInterrupted("write interrupted"),
             send.UncertainRelayDelivery("failed", "write interrupted; delivery unconfirmed")),
        ):
            with self.subTest(forward=forward):
                before = len(relay_mismatches(self.state))
                result = self.read_relay(events, forward)
                self.assertIs(type(result), type(expected))
                self.assertEqual(result, expected)
                self.assertEqual([entry["to"] for entry in relay_mismatches(self.state)[before:]],
                                 ["session:first", "session:second"])

    def test_error_result_is_not_delivered(self) -> None:
        no_write = send.RelayRequestNotForwarded()
        result = self.read_relay(stream(INIT, call(STAND_IN), answer("No agent named bogus", error=True)), no_write)
        self.assertEqual(result, send.Result("queued", "No agent named bogus"))
        refused = answer('{"success":false,"message":"No agent named bogus is reachable. Use ListAgents."}')
        result = self.read_relay(stream(INIT, call(STAND_IN), refused), no_write)
        self.assertEqual(result, send.Result("queued", "No agent named bogus is reachable. Use ListAgents."))

    def test_socket_errors_allow_another_relay_attempt(self) -> None:
        for reason in ("connect ECONNREFUSED", "write EPIPE", "connect ENOENT /tmp/relay.sock", "[Errno 2] missing"):
            with self.subTest(reason=reason):
                events = stream(INIT, call(STAND_IN), answer(f"Failed to send to uds:/tmp/relay.sock: {reason}", error=True))
                self.assertIsInstance(self.read_relay(events, send.RelayRequestNotForwarded()), send.RelayNotStarted)

    def test_explicit_denials_do_not_enter_the_transport_queue(self) -> None:
        for reason in ("approval denied", "Failed to send to uds:/tmp/relay.sock: payload rejected"):
            for refused in (answer(reason, error=True), answer(json.dumps({"success": False, "message": reason}))):
                events = stream(INIT, call(STAND_IN), refused)
                with self.subTest(reason=reason, reply=refused):
                    self.assertEqual(self.read_relay(events), send.Result("refused", reason))
                    self.assertIsInstance(self.read_relay(events, send.RelayRequestNotForwarded()), send.RefusedRelayRequest)
                    response = send.RelayTransportResponse(0, events, "", RELAY_FIXTURE_TARGET, self.FORWARDED)
                    self.assertIsInstance(send.read_relay(response, "hello", staff_delivery=True), send.CheckedRelayRejection)

    def test_review_relay_preserves_an_explicit_rejection_after_forwarding(self) -> None:
        refusal = answer('{"success":false,"message":"No agent named bogus is reachable."}')
        events = stream(INIT, call(STAND_IN), refusal)
        observed = send.RelayTransportResponse(0, events, "", RELAY_FIXTURE_TARGET, self.FORWARDED)
        ordinary = send.read_relay(observed, "hello")
        self.assertEqual(ordinary, send.Result("refused", "No agent named bogus is reachable."))
        result = send.read_relay(observed, "hello", review_delivery=True)
        self.assertEqual(result, send.Result("failed", "No agent named bogus is reachable."))

    def test_multiple_calls_with_missing_or_failed_forward_evidence_cannot_confirm_delivery(self) -> None:
        events = stream(INIT, call(STAND_IN), answer("matched two sessions", error=True),
                        call(STAND_IN, "t2"), answer(OK, "t2"))
        for forward, expected in (
            (send.RelayRequestForwarded("t3", "hello"),
             send.UncertainRelayDelivery("failed", "2 SendMessage calls; delivery unconfirmed")),
            (send.RelayRequestNotForwarded(), send.RecipientNotReached("failed", "2 SendMessage calls")),
            (self.FORWARDED, send.Result("refused", "matched two sessions")),
        ):
            with self.subTest(forward=forward):
                result = self.read_relay(events, forward)
                self.assertIs(type(result), type(expected))
                self.assertEqual(result, expected)

    def test_no_call_and_wrong_mode(self) -> None:
        events = stream({"type": "system", "subtype": "init", "permissionMode": "default"},
                        {"type": "result", "result": "I cannot do that"})
        result = self.read_relay(events, send.RelayRequestNotForwarded())
        self.assertEqual(result, send.Result("queued", "the relay made no SendMessage call: I cannot do that"))

    def test_unrelated_or_incomplete_evidence_cannot_confirm_delivery(self) -> None:
        for label, events, forward in (
            ("wrong forward for changed call", stream(INIT, call("hi"), answer(OK)),
             send.RelayRequestForwarded("t2", "hello")),
            ("missing result", stream(INIT, call(STAND_IN)), self.FORWARDED),
            ("wrong result", stream(INIT, call(STAND_IN), answer(OK, "t2")), self.FORWARDED),
            ("implicit result", stream(INIT, call(STAND_IN), answer("queued there")), self.FORWARDED),
            ("missing forward", stream(INIT, call(STAND_IN), answer(OK)), send.RelayRequestNotForwarded()),
            ("wrong forward", stream(INIT, call(STAND_IN), answer(OK)), send.RelayRequestForwarded("t2", "hello")),
            ("wrong forwarded payload", stream(INIT, call(STAND_IN), answer(OK)), send.RelayRequestForwarded("t1", "hi")),
            ("interrupted forward", stream(INIT, call(STAND_IN), answer(OK)), send.RelayRequestInterrupted("write interrupted")),
        ):
            with self.subTest(label=label):
                result = self.read_relay(events, forward)
                self.assertIsInstance(result, send.Result)
                assert isinstance(result, send.Result)
                self.assertEqual(result.outcome, "failed")
                self.assertEqual(isinstance(result, send.UncertainRelayDelivery), label != "missing forward")


class AccountDaemonRoutingTests(unittest.TestCase):
    thread: str = fixture_runtime_id("account-thread")
    members: list[staff.StaffRow] = []
    root: Path = Path()
    homes: tuple[Path, Path] = (Path(), Path())
    queue_contents: dict[Path, bytes] = {}
    queued: list[dict[str, object]] = []

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(shared_socket_directory()))
        self.homes = (self.root / ".codex", self.root / ".codex2")
        notes = self.root / "agents"
        self.queue_contents, self.queued = {}, []
        self.members = [staff.StaffRow(staff.StaffId(self.thread), "unit", "Account window", staff.StaffRoot(),
                                      current_session=staff.StaffId(self.thread), unit_type=staff.UnitDetails("direct"))]
        for home, label in zip(self.homes, ("codex1", "codex2")):
            write_codex_account(home, notes, label)
            (home / "app-server-control").mkdir()
            queue = home / "queue_1.sqlite"
            with closing(sqlite3.connect(queue)) as database, database:
                _ = database.execute("CREATE TABLE sentinel (message TEXT)")
                _ = database.execute("INSERT INTO sentinel VALUES (?)", (label,))
            self.queue_contents[queue] = queue.read_bytes()
        (self.homes[0] / "sessions").mkdir()
        (self.homes[1] / "sessions").symlink_to(self.homes[0] / "sessions", target_is_directory=True)
        (self.root / "claude-sessions").mkdir()
        (self.root / "config").mkdir()
        _ = write_send_config(self.root / "config/send.conf", "")
        binaries = self.root / "bin"
        binaries.mkdir()
        for pid, home in enumerate(self.homes, 1001):
            fake_unit_host.process({"HERDR_PROC": str(self.root / "proc")}, pid, 1,
                                   ["codex", "resume", self.thread], {"CODEX_HOME": str(home)})
        # The fake ps prints an empty process table.
        # On macOS, the start of one process comes from /bin/ps, because process_start reads it with ps.
        ps = binaries / "ps"
        _ = ps.write_text("\n".join((
            "#!/bin/sh",
            *(('[ "$#:$1 $3 $4 $5 $6" = "6:-p -o lstart= -o stat=" ] && exec /bin/ps "$@"',
               '[ "$#:$1 $2 $3" = "4:-o lstart= -p" ] && exec /bin/ps "$@"') if sys.platform == "darwin" else ()),
            "exit 0", "")))
        ps.chmod(0o755)
        for command in ("ssh", "codex", "claude"):
            blocked = binaries / command
            _ = blocked.write_text("#!/bin/sh\necho 'unexpected external tool' >&2\nexit 91\n")
            blocked.chmod(0o755)
        # Without herdr on PATH, installed_tool would find the live herdr in the system profile.
        # This herdr gives the reply of the live herdr for a home with no running session.
        herdr = binaries / "herdr"
        listing = ('{"sessions":[{"default":true,"name":"default","running":false,'
                   + '"session_dir":"%s/.config/herdr","socket_path":"%s/.config/herdr/herdr.sock"}]}')
        _ = herdr.write_text("\n".join((
            "#!/bin/sh",
            f'[ "$*" = "--session default session list --json" ] && printf \'{listing}\\n\' "$HOME" "$HOME" && exit 0',
            "echo 'unexpected external tool' >&2", "exit 91", "")))
        herdr.chmod(0o755)
        for command in ("bash", "dirname"):
            program = shutil.which(command)
            assert program is not None
            (binaries / command).symlink_to(program)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            **interpreter_cache_environment(self.root / "cache"),
            "HOME": str(self.root), "PATH": str(binaries), "AGENT_NOTES_DIR": str(notes),
            "HERDR_PROC": str(self.root / "proc"), "HERDR_PLATFORM": "linux",
            session_folder.ROOT_ENV: str(self.root / "session"),
            "CONF_DIR": str(self.root / "config"),
            "PROCESS_TABLE_PS": shlex.quote(str(ps)), "XDG_STATE_HOME": str(self.root / "state"),
            "NOTIFIER_SESSIONS_DIR": str(self.root / "claude-sessions"),
            "NOTIFIER_STATE_DIR": str(self.root / "notifier"),
            "ROSTER_RUN_ROOT": str(self.root / "runs"),
            "UNIT_HISTORY_DIR": str(self.root / "history"),
        }, clear=True)))

    def serve_loaded_thread(self, connection: socket.socket, *, name: str = "Account window") -> None:
        initialize = receive_frame(connection)
        self.assertEqual(initialize["method"], "initialize")
        reply(connection, initialize, {})
        self.assertEqual(receive_frame(connection)["method"], "initialized")
        while True:
            try:
                request = receive_frame(connection)
            except EOFError:
                return
            method = request["method"]
            params = cast(dict[str, object], request["params"])
            if method == "thread/loaded/list":
                reply(connection, request, {"data": [self.thread]})
            elif method == "thread/read":
                reply(connection, request, {"thread": {
                    "id": self.thread, "name": name, "cwd": str(self.root),
                    "threadSource": "user", "ephemeral": False,
                    "status": {"type": "idle"},
                }})
            elif method == "thread/queue/add":
                self.queued.append(params)
                reply(connection, request, {"queuedSubmission": {"id": "reply"}})
            else:
                self.fail(f"unexpected daemon method: {method}")

    def daemon(self, home: Path, *, name: str = "Account window") -> FakeDaemon:
        self.members = [replace(row, name=name) for row in self.members]
        return FakeDaemon(home / "app-server-control/app-server-control.sock",
                          partial(self.serve_loaded_thread, name=name), repeat=True)

    def command(self, script: str, *arguments: str) -> subprocess.CompletedProcess[str]:
        runner = self.root / "run_with_staff.py"
        _ = runner.write_text(
            "import runpy, sys\n"
            + "from scripts.production import staff\n"
            + "staff.authority_snapshot = staff.snapshot\n"
            + "sys.argv = sys.argv[1:]\n"
            + "runpy.run_path(sys.argv[0], run_name='__main__')\n")
        target = Path(send.__file__).with_name(script)
        return subprocess.run(staff_child_command(runner, self.members, str(target), *arguments),
                              capture_output=True, text=True, check=False, timeout=30)

    def assert_queues_unchanged(self) -> None:
        for queue, before in self.queue_contents.items():
            self.assertEqual(queue.read_bytes(), before, str(queue))

    def assert_daemon_payload(self, words: str) -> None:
        row, = self.queued
        self.assertEqual(row["threadId"], self.thread)
        inputs = cast(list[dict[str, str]], row["input"])
        payload, = inputs
        self.assertEqual({**payload, "text": without_sent_header(payload["text"])},
                         {"type": "text", "text": words + "\nSender native id: unavailable"})

    def test_a_codex_name_with_different_case_reaches_its_loaded_account_daemon(self) -> None:
        with self.daemon(self.homes[1], name="morty"):
            delivered = self.command("send.py", "--here", "--to", "Morty", "--from", "sdlc", "--text", "hello by name")
        self.assertEqual(delivered.returncode, 0, delivered.stdout + delivered.stderr)
        self.assertEqual(delivered.stdout, "SENT: queued on Codex session morty\n")
        self.assert_daemon_payload("hello by name")
        self.assertFalse((self.root / "state/message/queue/Morty.jsonl").exists())
        self.assert_queues_unchanged()

    def test_two_names_for_the_same_thread_reach_one_daemon(self) -> None:
        with self.daemon(self.homes[0], name="Morty"), self.daemon(self.homes[1], name="morty"):
            for target in ("MORTY", "Morty", "morty"):
                with self.subTest(target=target):
                    delivered = self.command("send.py", "--here", "--to", target, "--from", "sdlc", "--text", "hello")
                    self.assertEqual(delivered.returncode, 0, delivered.stdout + delivered.stderr)
                    self.assert_daemon_payload("hello")
                    self.queued.clear()
        self.assertFalse((self.root / "state/message/queue").exists())
        self.assert_queues_unchanged()

    def test_shared_history_routes_a_named_session_through_its_owning_account_daemon(self) -> None:
        with self.daemon(self.homes[1]):
            listed = self.command("roster.py", "--here", "--snapshot")
            self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
            found = roster.RosterSnapshot.decode(listed.stdout).result
            self.assertEqual(found.problems, [])
            self.assertEqual(len(found.entries), 1)
            entry = found.entries[0]
            self.assertEqual(entry.account, roster.AccountLabel("codex2"))
            self.assertEqual(entry.daemon, codex_daemon.CodexDaemon(
                self.homes[1], self.homes[1] / "app-server-control/app-server-control.sock"))
            delivered = self.command("send.py", "--here", "--to", entry.name, "--from", "sdlc", "--text", "named reply")
        self.assertEqual(delivered.returncode, 0, delivered.stderr)
        self.assertEqual(delivered.stdout, "SENT: queued on Codex session Account window\n")
        self.assert_daemon_payload("named reply")
        self.assert_queues_unchanged()

    def test_an_unknown_thread_refuses_the_send_and_names_every_account(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-agent"})))
        delivered = self.command("send.py", "--here", "--to", "codex:unknown-thread", "--from", "sdlc", "--text", "reply")
        self.assertEqual(delivered.returncode, 2, delivered.stderr)
        self.assertTrue(delivered.stdout.startswith("REFUSED:"), delivered.stdout)
        self.assertIn("no live Codex daemon has thread unknown-thread loaded; checked ~/.codex, ~/.codex2", delivered.stdout)
        self.assertEqual(self.queued, [])
        self.assert_queues_unchanged()

    def test_a_thread_loaded_in_two_accounts_receives_one_message(self) -> None:
        with self.daemon(self.homes[0]), self.daemon(self.homes[1]):
            delivered = self.command("send.py", "--here", "--to", f"codex:{self.thread}", "--from", "sdlc", "--text", "reply")
        self.assertEqual(delivered.returncode, 0, delivered.stdout + delivered.stderr)
        self.assert_daemon_payload("reply")
        self.assert_queues_unchanged()

    def test_a_duplicate_thread_prefers_its_owning_daemon(self) -> None:
        with self.daemon(self.homes[1]):
            listed = self.command("roster.py", "--here", "--snapshot")
        entry, = roster.RosterSnapshot.decode(listed.stdout).result.entries
        duplicate = replace(entry, daemon=roster.NotDaemonSession())
        target = send.resolve_recipient(f"codex:{self.thread}", send.LocalOnly(), roster.Roster([duplicate, entry], []),
                                        membership=staff.StaffSnapshot(tuple(self.members)))
        assert isinstance(target, send.CodexSessionRecipient)
        self.assertEqual(target.daemon, entry.daemon)

    def test_a_process_reply_without_a_process_home_reaches_the_loaded_account_socket(self) -> None:
        with self.daemon(self.homes[1]):
            delivered = self.command("send.py", "--to", f"codex:{self.thread}", "--from", "sdlc", "--text", "survey reply")
        self.assertEqual(delivered.returncode, 0, delivered.stderr)
        self.assertEqual(delivered.stdout, "SENT: queued on Codex session Account window\n")
        self.assert_daemon_payload("survey reply")
        self.assert_queues_unchanged()

    def test_a_process_message_to_a_nondefault_account_receives_a_reply_at_the_senders_socket(self) -> None:
        (self.root / ".claude").mkdir()
        _ = write_registry(self.root / ".claude/config/models.conf")
        _ = (self.root / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "sender@example.invalid"}}))
        _ = write_config_fixture(self.root / "config/accounts.conf")
        label = "claude2"
        login = f"{label}@example.invalid"
        write_text_atomic(self.root / "agents" / f"{label}.md", f"---\nlogin: {login}\n---\n")
        self.assertEqual(accounts.setup(label), [])
        claude_home = accounts.account_dir(label)
        write_text_atomic(claude_home / ".claude.json", json.dumps({"oauthAccount": {"emailAddress": login}}))
        write_text_atomic(fixture_groups_file(self.root), json.dumps({"units": label}))
        executable = self.root / ".local/bin/claude"
        executable.parent.mkdir(parents=True)
        _ = executable.write_text(python_tool_source(
            "import json, os, socket, sys\n"
            + "from scripts.message.send_test_support import INIT, OK, STAND_IN, answer, call, guarded_payload, relay_wire, stream\n"
            + f"assert os.environ.get('CLAUDE_CONFIG_DIR') == {str(claude_home)!r}\n"
            + "prompt = sys.stdin.read()\n"
            + "target = json.loads(next(line[6:] for line in prompt.splitlines() if line.startswith('- to: ')))\n"
            + "summary = json.loads(next(line[11:] for line in prompt.splitlines() if line.startswith('- summary: ')))\n"
            + "text = guarded_payload(sys.argv, target, summary)\n"
            + "with socket.socket(socket.AF_UNIX) as connection:\n"
            + "    connection.connect(target.removeprefix('uds:'))\n"
            + "    connection.sendall(relay_wire(text))\n"
            + "    connection.shutdown(socket.SHUT_WR)\n"
            + "print(stream(INIT, call(STAND_IN, target=target), answer(OK)), end='')\n"))
        executable.chmod(0o755)
        question, response = "Can you confirm the survey?", "The survey is confirmed."
        sender_id = fixture_runtime_id("account-daemon-reply-sender")
        with ShortUnixSocket() as sender, self.daemon(self.homes[1]):
            address = f"uds:{sender.bind_socket()}"
            sender.listen(1)
            self.members.append(staff.StaffRow(staff.StaffId(sender_id), "unit", "sdlc", staff.StaffRoot(),
                                               current_session=staff.StaffId(sender_id), unit_type=staff.UnitDetails("direct")))
            sender.settimeout(5)
            with mock.patch.dict(os.environ, {"CLAUDE_CODE_MESSAGING_SOCKET": address}):
                delivered = self.command("send.py", "--to", f"codex:{self.thread}", "--from", "sdlc", "--text", question)
            self.assertEqual(delivered.returncode, 0, delivered.stderr)
            self.assertEqual(delivered.stdout, "SENT: queued on Codex session Account window\n")
            self.assert_daemon_payload(question)
            pid = os.getpid()
            started = sessions.process_start(pid)
            assert started
            host = fake_unit_host.environment(self.root)
            fake_unit_host.write(host, ())
            fake_unit_host.process(host, pid, 1, ("claude",), {}, started=started)
            (self.root / "bin/python3").symlink_to(sys.executable)
            _ = (self.root / "claude-sessions" / f"{pid}.json").write_text(json.dumps({
                "pid": pid, "sessionId": sender_id, "name": "sdlc", "updatedAt": 1,
                "procStart": started, "messagingSocketPath": address.removeprefix("uds:")}))
            with mock.patch.dict(os.environ, {**host, "CODEX_THREAD_ID": self.thread}):
                returned = self.command("send.py", "--to", address, "--from", "Account window", "--text", response)
            self.assertEqual(returned.returncode, 0, returned.stderr)
            self.assertTrue(returned.stdout.startswith("SENT:"), returned.stdout)
            with sender.accept()[0] as connection:
                connection.settimeout(5)
                with connection.makefile("r", encoding="utf-8") as inbox:
                    expected = response + f"\nSender native id: codex:{self.thread}\nShown sender: codex:{self.thread}"
                    wire = cast(dict[str, object], json.loads(inbox.read()))
                    message = cast(dict[str, str], wire["message"])
                    message["content"] = without_sent_header(message["content"])
                    self.assertEqual(wire, cast(dict[str, object], json.loads(relay_wire(expected))))
            sender.setblocking(False)
            with self.assertRaises(BlockingIOError):
                _ = sender.accept()
        self.assert_queues_unchanged()


if __name__ == "__main__":
    _ = unittest.main()
