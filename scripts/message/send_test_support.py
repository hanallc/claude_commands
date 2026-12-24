"""Shared fixtures for message delivery."""

from __future__ import annotations

from scripts.production import list_records
from scripts.message.test_send_budget import write_configs
from scripts.lint.memory_test_support import write_config_fixture
import io
import errno
import json
import os
import re
import runpy
import socket
import subprocess
import shlex
import shutil
import sys
import time
import unittest
from collections.abc import Callable, Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from threading import Event
from typing import Literal, cast, override
from unittest import mock
from scripts.lib.signal_test_support import install_signal_pid_guard
from scripts.lib import file_lock
from scripts.lib.atomic_file import write_text_atomic
from scripts.hooks import conversation_pause
from scripts.lib.stop_injection_test_support import stop_in_child
from scripts.lib.socket_test_support import shared_socket_directory
from scripts.mac_test.mac_ssh_test_support import real_exit_codes
from scripts.message import escalate, review_hold, send
from scripts.message import failed_lookup
from scripts.message.relay_test_support import write_relay_record
from scripts.lib import names, operation_deadline, process_start, models_registry
from scripts.lib.conf_fixture import write_session_retries_fixture
from scripts.production import fake_unit_host, session_staff, staff, the_list, unit_lookup
from scripts.lib.test_names import fixture_names
from scripts.message import rca
from scripts.notify import pushover, review
from scripts.notify import push_texts
from scripts.message import postmaster
from scripts.message.test_postmaster import MOD_FIXTURE_VERSION, FakeClock, fake_receipt
from scripts.message.test_review_hold import FakeProducerTimers, TimerCallback, use_local_timer
from scripts.message import codex_daemon
from scripts.message.codex_test_support import daemon_session_row
from scripts.message import roster
from scripts.message import sessions
from scripts.accounts import accounts
from scripts.agents.test_support import ShutdownTestCase
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.message.repeat_guard_test_support import install_guard_test_budget, run_guard_in_process
from scripts.production.staff_test_support import duty_holder_fixture, fixture_runtime_id, guard_message_paths, isolated_staff_file


RELAY = send.relay
REQUEST_UNREAD_DELIVERY = review_hold.request_unread_delivery
RELEASE_COMMANDS = frozenset(("release-worker", "deliver-kept", "release-producer-batch"))


def setUpModule() -> None:
    install_signal_pid_guard()
    install_guard_test_budget()
    run_guard_in_process()
    notice_sender = mock.patch.object(failed_lookup, "send_notice")
    _ = notice_sender.start()
    unittest.addModuleCleanup(notice_sender.stop)


@contextmanager
def no_release_worker() -> Generator[None]:
    """Start no detached release worker: it outlives its test and writes in the fixture folder during the removal.

    The request file and the owner lock stay real. A test that replaces subprocess.Popen still sees the launch.
    """
    start = cast(Callable[..., None], subprocess.Popen.__init__)

    def launch(process: subprocess.Popen[bytes], *args: object, **options: object) -> None:
        command = args[0] if args else options.get("args")
        if (options.get("start_new_session") and isinstance(command, list)
                and not RELEASE_COMMANDS.isdisjoint(cast(list[object], command))):
            return
        start(process, *args, **options)

    with mock.patch.object(subprocess.Popen, "__init__", launch):
        yield


def stream(*events: dict[str, object]) -> str:
    return "\n".join(json.dumps(event) for event in events) + "\n"


def relay_wire(text: str) -> bytes:
    content = f'<cross-session-message from-name="fixture" from-mode="prompting">\n{text}\n</cross-session-message>'
    return stream({"msgV": 1, "msg_id": "f78dd2ef-bdf0-4ab0-9b8b-dc46e564afe0", "type": "user",
                   "message": {"role": "user", "content": content}, "priority": "next"}).encode("utf-8")


def relay_transcript(text: str, at: datetime | None = None) -> str:
    content = (
        'Another Claude session sent a message:\n'
        '<cross-session-message from="uds:/fixture.sock" from-name="relay/writer" from-mode="prompting">\n'
        f'{text}\n</cross-session-message>\n\n'
        'This came from another Claude session — not typed by your user, but very likely working on their behalf.'
    )
    return stream({"type": "user", "isMeta": True, "timestamp": (at or datetime.now(timezone.utc)).isoformat(),
                   "origin": {"kind": "peer", "body": text}, "message": {"role": "user", "content": content}})


SENT_HEADER = r"\nSent: \d{2}:\d{2} [^\n]+"


def without_sent_header(text: str) -> str:
    body, count = re.subn(SENT_HEADER, "", text)
    if count != 1:
        raise AssertionError(f"Expected one Sent header in {text!r}")
    return body


@contextmanager
def interrupt_replacement(target: Path, *, after: bool = False, skip: int = 0) -> Generator[None]:
    """Stop before or after one chosen replacement, after skipping earlier writes to that target."""
    replace = os.replace
    matched = 0
    def checkpoint(source: str | Path, destination: str | Path) -> None:
        nonlocal matched
        chosen = Path(destination) == target
        stop = chosen and matched == skip
        if chosen:
            matched += 1
        if stop and not after:
            raise KeyboardInterrupt
        replace(source, destination)
        if stop:
            raise KeyboardInterrupt
    with mock.patch.object(os, "replace", checkpoint):
        yield


INIT: dict[str, object] = {"type": "system", "subtype": "init", "permissionMode": "auto"}


REAL_OPEN_CASE = rca.open_case


REAL_RELAY = send.relay


REAL_CHECKED_CONVERSATION = unit_lookup.checked_conversation


REAL_CURRENT_CLAUDE_RECORD = unit_lookup.current_claude_record


REAL_STAFF_AUTHORITY = staff.authority_snapshot


def write_send_config(path: Path, values: str) -> int:
    """Write the settings that the send fixture uses."""
    write_session_retries_fixture(path.parent)
    for name in ("postmaster", "codex_daemon", "send_repeat_guard", "rca", "machines", "production", "notify",
                 "user_zone", "review_links", "detached_runs"):
        _ = write_config_fixture(path.parent / f"{name}.conf")
    write_configs(path.parent)
    return write_config_fixture(path, values)


def fixture_bound_message(address: str, sender: str, summary: str, text: str, shown_sender: str = "") -> send.Message:
    attempt = send.ClaudeDeliveryAttempt(send.RelayProcessRecipient(send.machine(), os.getpid(), "fixture-start"), os.getpid(),
                                         "fixture-start", address.removeprefix("uds:"))
    return send.Message(address, sender, summary, text, None, shown_sender, claude_attempt=attempt)


def run_bound_fixture(message: send.Message, timeout: float, command: list[str], env: dict[str, str],
                      attempt: send.ClaudeDeliveryAttempt) -> send.RelayTransportResponse:
    del attempt
    target = replace(message, to=RELAY_FIXTURE_TARGET)
    return send.RelayTransportResponse(*send.run(command, send.relay_prompt(target), timeout, env, Path.home()),
                                       target.to, send.RelayRequestForwarded("t1", send.agent_text(target, via_relay=True)))


STAND_IN = send.RELAY_MESSAGE_STAND_IN


def relay_guard_command(command: list[str]) -> list[str]:
    """The guard command that send.py put in the relay's --settings."""
    settings = send.as_dict(send.loads(command[command.index("--settings") + 1]))
    group = send.as_dict(send.as_list(send.as_dict(settings.get("hooks"))["PreToolUse"])[0])
    return shlex.split(send.as_str(send.as_dict(send.as_list(group["hooks"])[0])["command"]))


def run_relay_guard(command: list[str], target: str, text: str, summary: str,
                    tool_id: str = "t1") -> subprocess.CompletedProcess[str]:
    return subprocess.run(relay_guard_command(command), text=True, capture_output=True, check=False,
        input=json.dumps({"tool_name": "SendMessage", "tool_use_id": tool_id,
                          "tool_input": {"to": target, "message": text, "summary": summary}}))


def approve_relay_call(command: list[str], target: str, text: str, summary: str, tool_id: str = "t1") -> int:
    return run_relay_guard(command, target, text, summary, tool_id).returncode


def expected_relay_text(command: list[str]) -> str:
    """Read the approved message that send.py gave the relay guard."""
    expected = Path(relay_guard_command(command)[-2])
    return send.as_str(send.as_dict(send.loads(expected.read_text()))["message"])


def guarded_payload(command: list[str], target: str, summary: str) -> str:
    """Run the guard on a stand-in call, as Claude does, and return the message that Claude then sends."""
    result = run_relay_guard(command, target, STAND_IN, summary)
    assert result.returncode == 0, result.stderr
    output = send.as_dict(send.loads(result.stdout))
    return send.as_str(send.as_dict(send.as_dict(output["hookSpecificOutput"])["updatedInput"])["message"])


RELAY_FIXTURE_TARGET = "uds:/fixture/private/delivery.sock"


def relay_mismatches(state: Path) -> list[dict[str, object]]:
    path = state / "relay_mismatches.jsonl"
    if not path.exists():
        return []
    return [send.as_dict(send.loads(line)) for line in path.read_text().splitlines()]


def call(text: str, tool_id: str = "t1", *, target: str = RELAY_FIXTURE_TARGET,
         summary: str = "Preview") -> dict[str, object]:
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": tool_id, "name": "SendMessage",
         "input": {"to": target, "message": text, "summary": summary}}]}}


def answer(body: str, tool_id: str = "t1", error: bool = False) -> dict[str, object]:
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tool_id, "is_error": error, "content": [{"type": "text", "text": body}]}]}}


OK = '{"success":true,"message":"queued there","msg_id":"m1"}'


def registered_arguments(arguments: list[str]) -> list[str]:
    """Give existing delivery fixtures a registered phone route."""
    if "--to" not in arguments or arguments[arguments.index("--to") + 1] != "user" or "--text-id" in arguments:
        return arguments
    if "--summary" not in arguments or "--text" not in arguments:
        return arguments
    def value(flag: str, default: str = "") -> str:
        return arguments[arguments.index(flag) + 1] if flag in arguments else default
    if "--action" in arguments and "--no-action" not in arguments:
        text_id = "alert.blocked" if value("--need") == "blocked" or value("--priority") == "2" else "alert.decision"
        values = {"sender": value("--from", send.own_session_name() or "test"), "title": value("--summary"),
                  "action": value("--action"), "body": value("--text")}
    elif "--no-action" in arguments and value("--need", "note") == "note":
        text_id = "nate.adhoc"
        values = {"sender": value("--from", send.own_session_name() or "test"), "title": value("--summary"), "description": value("--text")}
    else:
        return arguments
    result: list[str] = []
    index = 0
    while index < len(arguments):
        flag = arguments[index]
        if flag in ("--summary", "--text", "--action"):
            index += 2
        elif flag == "--no-action":
            index += 1
        else:
            result.append(flag)
            index += 1
    if text_id == "alert.decision" and value("--need", "note") == "note" and "--priority" not in arguments:
        result.extend(["--priority", "0"])
    if "--from" not in arguments and send.own_session_name() and "--answerable" not in result:
        result.append("--answerable")
    return [*result, "--text-id", text_id,
            *(item for key, text in values.items() for item in ("--value", f"{key}={text}"))]


def registered_main(arguments: list[str]) -> int:
    return send.main(registered_arguments(arguments))


def local_options(arguments: list[str]) -> send.Options:
    """Keep pre-peer transport cases on the machine their fixtures describe."""
    return send.parse(registered_arguments([*([] if "--machine" in arguments else ["--here"]), *arguments]))


def codex_batch_transcript(home: Path, thread: str, text: str) -> None:
    path = home / "sessions" / f"rollout-fixture-{thread}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    records = (
        {"type": "session_meta", "payload": {"id": thread}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": text}},
    )
    _ = path.write_text("".join(json.dumps(record) + "\n" for record in records))


def daemon_environment(root: Path) -> dict[str, str]:
    """Give the daemon tests a private client. A test can replace its launch arguments."""
    home = root / ".codex2"
    home.mkdir(exist_ok=True)
    environment = {"HERDR_PROC": str(root / "daemon-proc"), "HERDR_PLATFORM": "linux"}
    fake_unit_host.process(environment, 1234, 1, ["codex"], {"CODEX_HOME": str(home)})
    return environment


class RecipientStaffFixture:
    staff_rows: dict[str, staff.StaffRow] = {}

    def staff_member(self, identity: str, name: str) -> None:
        self.staff_rows[identity] = staff.StaffRow(
            staff.StaffId(identity), "unit", name, staff.StaffRoot(), current_session=staff.StaffId(identity), unit_type=staff.UnitDetails("direct"))

    def current_fixture_record(self, pid: int, started: str, conversation: str
                               ) -> sessions.SessionRecord | unit_lookup.SocketUnavailable:
        for entry in sessions.read_registry().entries:
            row = entry.record
            if row["sessionId"] == conversation and row["pid"] == pid and row.get("procStart") == started:
                return row
        return unit_lookup.SocketUnavailable("the current Claude registry record is unreadable")

    def checked_recipient(self, conversation: str, *, probe_address: bool = True,
                          registry: sessions.RegistryRead | None = None,
                          record: staff.StaffSnapshot | None = None) -> unit_lookup.UnitOwner:
        """Supply the owner proof for a test that stubs delivery."""
        del probe_address, record
        rows = sessions.live_sessions() if registry is None else sessions.running_records(registry)
        row = sessions.addressed(f"session:{conversation}", rows)
        if row is None:
            return unit_lookup.ProvedAbsentUnit()
        return unit_lookup.ProvedLiveUnit(
            unit_lookup.LiveClaude(row["name"], conversation, row["messagingSocketPath"], row["pid"]),
            session_staff.ProvedProcessGeneration(row["pid"], row.get("procStart", "")))

    def recipient_roster(self, entries: list[roster.RosterEntry], problems: list[str],
                         warnings: list[str] | None = None) -> roster.Roster:
        registered: list[roster.RosterEntry] = []
        for entry in entries:
            if isinstance(entry.thread, roster.CodexThread):
                identity = entry.thread.thread_id
            elif isinstance(entry.session, roster.ClaudeSession):
                identity = entry.session.session_id
            elif isinstance(entry.reach, roster.Messageable):
                identity = (entry.reach.address.split(":", 1)[1] if entry.reach.address.startswith(("session:", "codex:"))
                            else entry.reach.address)
                entry = replace(entry, session=roster.ClaudeSession(identity))
            else:
                identity = "unavailable:" + entry.name + ":" + entry.cwd
                entry = replace(entry, session=roster.ClaudeSession(identity))
            if identity not in self.staff_rows:
                self.staff_member(identity, entry.name)
            registered.append(entry)
        return roster.Roster(registered, problems, warnings or [])


class SendFixture(RecipientStaffFixture, ShutdownTestCase):

    @contextmanager
    def expire_lock_waits(self) -> Generator[None]:
        acquire = file_lock.exclusive_within

        def acquire_now(path: Path, _seconds: float) -> AbstractContextManager[file_lock.LockResult]:
            return acquire(path, 0)

        with mock.patch.object(file_lock, "exclusive_within", side_effect=acquire_now):
            yield

    def decision_arguments(self, *extra: str) -> list[str]:
        entry = next(entry for entry in push_texts.catalog() if entry.id == "decision.choices")
        return ["--to", "user", "--text-id", entry.id,
                *(item for key, value in entry.examples[0].values.items() for item in ("--value", f"{key}={value}")), *extra]

    def question_file(self, status: str = "open", since: str = "2026-11-03T12:00") -> Path:
        path = self.root / "question-layout.md"
        _ = path.write_text("---\nrecord_type: question\nstatus: " + status
                            + '\nregistration: ' + json.dumps({"since": since}) + '\n---\n')
        return path

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root: Path = Path()
        self.relayed: list[send.Message] = []
        self.outcome: send.Result = send.Result("sent", "ok")
        self.cases: list[rca.Report] = []
        # The fake review approves the draft when the test supplies no verdict.
        self.verdict: review.ReviewOutcome | None = None
        self.reviews: list[tuple[review.Draft, float, str]] = []

    @override
    def setUp(self) -> None:
        _ = self.enterContext(mock.patch.object(names, "load_names", return_value=fixture_names()))
        super().setUp()
        _ = self.enterContext(real_exit_codes())
        self.staff_rows: dict[str, staff.StaffRow] = {}
        def read_membership() -> staff.StaffSnapshot:
            return staff.StaffSnapshot(tuple(self.staff_rows.values()))
        for reader in ("snapshot", "local_snapshot", "authority_snapshot"):
            _ = self.enterContext(mock.patch.object(staff, reader, side_effect=read_membership))
        for identity in ("absent", "gone", "id-1", "id-2", "restarted", "remote-thread", "missing", "recipient"):
            self.staff_member(identity, identity)
        self.root = Path(self.enterContext(shared_socket_directory()))
        # No test opens a real rca.py case: it would write the machine's cases and message its owner.
        _ = self.enterContext(mock.patch.object(rca, "open_case", self.open_case))
        # Use a fake review for the waits clause.
        _ = self.enterContext(mock.patch.object(review, "review", side_effect=self.review))
        for name, value in (("STATE", self.root), ("SESSIONS", self.root / "sessions"), ("relay", self.relay)):
            patcher = mock.patch.object(send, name, value)
            _ = patcher.start()
            self.addCleanup(patcher.stop)
        _ = self.enterContext(mock.patch.object(review_hold, "message_state_directory", return_value=send.STATE))
        binaries = self.root / "bin"
        binaries.mkdir()
        fake_ssh = binaries / "ssh"
        _ = fake_ssh.write_text(
            f"#!{sys.executable}\n"
            + "import base64, gzip, json, os, sys\n"
            + "with open(os.environ['SSH_RECORD'], 'a') as log: log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            + "print(base64.b64encode(gzip.compress(os.environ['SSH_SNAPSHOT'].encode())).decode() if '--gzip' in sys.argv[-1] else os.environ['SSH_SNAPSHOT'])\n",
            encoding="utf-8",
        )
        fake_ssh.chmod(0o755)
        _ = self.enterContext(mock.patch.object(roster, "peer_snapshot", return_value=self.recipient_roster([], [])))
        _ = self.enterContext(use_local_timer())
        FakeProducerTimers(self.root).install(binaries)
        _ = self.enterContext(mock.patch.object(review_hold, "_timer_output", self.timer_output))
        _ = self.enterContext(mock.patch.object(review_hold, "start_reply_timer_check"))
        self.enterContext(no_release_worker())
        _ = self.enterContext(cast(AbstractContextManager[object], mock.patch.dict(os.environ, {
            **daemon_environment(self.root), "HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state"),
            "PATH": f"{binaries}{os.pathsep}{os.environ.get('PATH', '')}",
            "SSH_RECORD": str(self.root / "ssh.jsonl"),
            "SSH_SNAPSHOT": roster.RosterSnapshot(self.recipient_roster([], [])).encode(),
        })))
        # No test reads the machine's own session records, or passes for the session that runs it.
        (self.root / "sessions").mkdir()
        self.enterContext(mock.patch.dict(os.environ, {"NOTIFIER_SESSIONS_DIR": str(self.root / "sessions"),
                                                       "CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": "", "CONF_DIR": str(self.root / "config"), "NOTIFY_STATE_DIR": str(self.root / "notify"), "CLAUDE_PID": ""}))
        _ = self.enterContext(
            mock.patch.object(roster, "roster", return_value=self.recipient_roster([], []))
        )
        (self.root / "config").mkdir()
        _ = write_send_config(self.root / "config/send.conf", "")
        _ = self.enterContext(guard_message_paths(self.root))
        # Send tests exercise the real request in their own guarded inbox.
        _ = self.enterContext(mock.patch.object(review_hold, "request_unread_delivery", REQUEST_UNREAD_DELIVERY))
        _ = self.enterContext(mock.patch.object(staff, "runtime_id", return_value=""))
        _ = self.enterContext(mock.patch.object(unit_lookup, "checked_conversation", side_effect=self.checked_recipient))
        _ = self.enterContext(mock.patch.object(unit_lookup, "current_claude_record", side_effect=self.current_fixture_record))

    def timer_output(self, command: list[str], *, report_failure: bool) -> str | None:
        """Use the same files as FakeProducerTimers so child processes see each change."""
        if command[0] not in ("systemd-run", "systemctl"):
            raise AssertionError(command)
        with (self.root / "producer-timers").open("a", encoding="utf-8") as log:
            _ = log.write(json.dumps(command) + "\n")
        if command[0] == "systemd-run":
            if (self.root / "refuse-producer-timer").exists():
                if report_failure:
                    print("producer batch timer: Fixture cannot start the timer.", file=sys.stderr)
                return None
            name = next(arg.removeprefix("--unit=") for arg in command if arg.startswith("--unit="))
            start = next(i for i, arg in enumerate(command[1:], 1) if not arg.startswith("--"))
            _ = (self.root / f"{name}.timer").write_text(" ".join(command))
            _ = (self.root / f"{name}.service").write_text(" ".join(command[start:]))
            settings = [arg.removeprefix("--setenv=") for arg in command if arg.startswith("--setenv=")]
            _ = (self.root / f"{name}.environment").write_text(" ".join(settings))
            return ""
        unit = self.root / command[-1]
        match command[2]:
            case "is-active":
                return "active\n" if unit.is_file() else None
            case "stop":
                unit.unlink(missing_ok=True)
                return ""
            case "show":
                if unit.suffix == ".timer":
                    return "ActiveState=active" if unit.is_file() else "ActiveState=inactive"
                state = "active" if unit.with_suffix(".running").exists() else "inactive"
                argv = unit.read_text() if unit.is_file() else ""
                timer = self.root / command[-2]
                active = "active" if timer.is_file() else "inactive"
                prefix = f"ActiveState={active}\n\n" if timer.suffix == ".timer" else ""
                environment = unit.with_suffix(".environment")
                settings = environment.read_text() if environment.exists() else ""
                return (f"{prefix}ActiveState={state}\nEnvironment={settings}\n"
                        f"ExecStart={{ path=fixture ; argv[]={argv} ; ignore_errors=no }}\n")
            case _:
                raise AssertionError(command)

    def pause_recipient(self, *, keep_workers: bool = False) -> staff.StaffRow:
        self.session("recipient", "Recipient")
        pause = staff.Paused("2026-11-29T21:59:00-05:00", "operator", "maintenance", keep_workers=keep_workers)
        row = replace(self.staff_rows["recipient"], paused=pause)
        self.staff_rows["recipient"] = row
        return row

    def resume_recipient(self, row: staff.StaffRow) -> send.Options:
        assert isinstance(row.paused, staff.Paused)
        key = row.paused.resume_key(row.id)
        self.staff_rows["recipient"] = replace(row, paused=staff.Active(), resume_pending=staff.ResumePending(key, row.paused))
        return local_options(["--to", "session:recipient", "--from", "shutdown", "--summary", "agents lifecycle",
                              "--key", key, "--once-per-key", "--text", "Continue where you stopped."])

    def continuation_file(self) -> Path:
        notice = next(line for message in reversed(self.relayed) for line in message.text.splitlines()
                      if line.startswith(review_hold.PAUSE_FILE_NOTICE))
        return Path(notice.removeprefix(review_hold.PAUSE_FILE_NOTICE).removesuffix("."))

    def followup_file(self) -> Path:
        notice = self.relayed[-1].text
        self.assertTrue(notice.startswith(review_hold.PAUSE_FOLLOWUP_NOTICE), notice)
        return Path(notice.removeprefix(review_hold.PAUSE_FOLLOWUP_NOTICE).removesuffix("."))

    def paused_message(self, sender: str, body: str, *flags: str) -> Path:
        result = send.send(local_options(["--to", "session:recipient", "--from", sender, "--text", body, *flags]))
        self.assertEqual(result.outcome, "kept", result.detail)
        path = Path(result.detail.split("held in ", 1)[1])
        self.assertIn(body, path.read_text(encoding="utf-8"))
        return path

    def check_interrupted_producer_followup(self, row: staff.StaffRow, at: datetime, callback: TimerCallback) -> None:
        resume = self.resume_recipient(row)
        assert resume.key is not None
        hold = review_hold.director_pause(self.staff_rows["recipient"], directory=send.STATE)
        assert isinstance(hold, review_hold.DirectorPauseHold)
        _ = hold.continuation_notice()
        stop_in_child(lambda: self.run_producer_callback(at + timedelta(seconds=60), callback),
                      os, "replace", argument=1, matches=lambda dest: dest == hold.path)

        def delay_followup(message: send.Message, timeout: float) -> send.Result:
            if message.key == hold.followup_key:
                return send.Result("failed", "fixture delayed the follow-up")
            return self.relay(message, timeout)

        with (mock.patch.object(send, "relay", side_effect=delay_followup),
              mock.patch.object(send, "now", return_value=at + timedelta(seconds=61))):
            self.assertEqual(send.send(resume).outcome, "pending")
        self.run_producer_callback(at + timedelta(seconds=90), callback)
        self.assertEqual([message.key for message in self.relayed], [resume.key])
        self.assertEqual(send.send(resume), send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertEqual([message.key for message in self.relayed], [resume.key, hold.followup_key])
        self.assertEqual(self.followup_file().read_text().count("Report before the interrupted follow-up pause."), 1)

    def daemon_owner(self) -> codex_daemon.CodexDaemon:
        home = self.root / ".codex2"
        return codex_daemon.CodexDaemon(home, home / "app-server-control/app-server-control.sock")

    def daemon_row(self, thread: str, name: str = "") -> roster.RosterEntry:
        self.staff_member(thread, name or thread)
        return daemon_session_row(self.daemon_owner(), thread, name or thread)

    def claude_row(self, session_id: str, name: str) -> roster.RosterEntry:
        self.session(session_id, name)
        return roster.RosterEntry(
            "machine", "claude", "freestanding", name, "running",
            roster.Messageable(f"session:{session_id}"), "/work", roster.NoShowrunner(),
            roster.NoDirector(), roster.NotAWorker(), session=roster.ClaudeSession(session_id),
        )

    def session(self, session_id: str, name: str, *former: str, listen: bool = False) -> None:
        """Record a live Claude session, or its rename: this test process stands in for it."""
        path = self.root / f"{session_id}.sock"
        if not path.exists():
            held = socket.socket(socket.AF_UNIX)
            held.bind(str(path))
            if listen:
                held.listen()
            self.addCleanup(held.close)
        if session_id != "recipient" and name.casefold() == "recipient":
            _ = self.staff_rows.pop("recipient", None)
        self.staff_member(session_id, name)
        _ = (self.root / "sessions" / f"{session_id}.json").write_text(json.dumps({
            "pid": os.getpid(), "sessionId": session_id, "name": name, "formerNames": list(former),
            "procStart": sessions.process_start(os.getpid()),
            "messagingSocketPath": str(path), "updatedAt": 1}))

    def open_case(self, report: rca.Report, at: object = None, *, defer_owner: bool = False) -> str:
        self.assertTrue(defer_owner, "refusal delivery must not wait for the owner")
        del at
        self.cases.append(report)
        return "rca: opened 261023-1"

    def relay(self, message: send.Message, timeout: float) -> send.Result:
        del timeout
        self.relayed.append(message)
        return self.outcome

    def review(self, draft: review.Draft, revision: bool, *, limit: float = 0, text_id: str = "") -> review.ReviewOutcome:
        del revision
        self.reviews.append((draft, limit, text_id))
        return self.verdict or review.Approved(draft)

    def send(self, *args: str) -> send.Result:
        if "bogus" not in self.staff_rows:
            self.session("bogus", "bogus")
        return send.send(local_options(["--to", "bogus", "--from", "test", *args]))

    def producer_batch(self) -> datetime:
        self.session("recipient", "Recipient")
        row = self.staff_rows["recipient"]
        self.staff_rows["recipient"] = replace(row, kind="producer", unit_type=staff.NotUnit())
        _ = write_config_fixture(self.root / "config/send.conf", "producer_batch_minutes=1")
        at = datetime(2026, 11, 30, 7, tzinfo=timezone.utc)
        _ = self.enterContext(mock.patch.object(send, "now", return_value=at))
        _ = self.enterContext(mock.patch.object(review_hold, "time", side_effect=lambda: send.now().timestamp()))
        return at

    def pause_producer(self, since: datetime) -> staff.StaffRow:
        row = self.staff_rows["recipient"]
        paused = replace(row, paused=staff.Paused(since.isoformat(), "operator", "maintenance"))
        self.staff_rows["recipient"] = paused
        return paused

    def send_producer(self, body: str, *flags: str) -> send.Result:
        return send.send(local_options(["--to", "session:recipient", "--from", "fixture", "--text", body, *flags]))

    def release_producer_batch(self, at: datetime) -> None:
        timers = FakeProducerTimers(self.root)
        self.run_producer_callback(at, timers.callbacks()[-1])

    def run_producer_callback(self, at: datetime, timer: TimerCallback, *, expected: int = 0) -> None:
        self.assertEqual(timer.callback, ["release-producer-batch", "recipient", timer.unit])
        output = io.StringIO()
        with mock.patch.object(send, "now", return_value=at), redirect_stdout(output):
            self.assertEqual(send.main(timer.callback), expected, output.getvalue())

    def batch_text(self, message: send.Message) -> str:
        notice = re.search(r'held messages? in ([^\n]+), under "([^"\n]+)"', message.text)
        if notice is None:
            return message.text
        path = Path(notice[1])
        self.assertTrue(path.is_relative_to(self.root), message.text)
        _, found, released = path.read_text(encoding="utf-8").partition(notice[2])
        self.assertTrue(found, message.text)
        section = released.partition("\nReleased at ")[0]
        return message.text + section

    def release_legacy_hold_from_hook(self, session: str, trigger: str) -> None:
        hooks = Path(__file__).resolve().parents[1] / "hooks"
        if trigger == "typed-prompt":
            hook = hooks / "user-prompt-submit-conversation-pause.py"
            payload = {"session_id": session, "prompt": "Read the latest reports."}
        else:
            hook = hooks / "session-start-review-hold.py"
            payload = {"session_id": session, "source": "resume"}
        main = cast(Callable[[], None], runpy.run_path(str(hook))["main"])
        output = io.StringIO()
        with (mock.patch("sys.stdin", io.StringIO(json.dumps(payload))),
              mock.patch.object(staff, "local_by_current_session", return_value=self.staff_rows[session]),
              mock.patch.object(escalate, "typed"),
              mock.patch.object(conversation_pause, "is_showrunner_or_unit_director", return_value=False),
              mock.patch.object(staff, "recover_after_restart"),
              mock.patch.object(review_hold, "_start_release") as launch,
              # The real activity program outlives the hook and writes in the folder that the test removes.
              mock.patch.object(os, "posix_spawnp") as activity,
              redirect_stdout(output)):
            main()
            self.assertEqual(activity.call_count, 1 if trigger == "typed-prompt" else 0)
            launch.assert_called_once()
            command = cast(list[str], launch.call_args.args[0])
            self.assertEqual(command[-2:], ["release-legacy-review", session])
            self.assertEqual(send.main(command[-2:]), 0, output.getvalue())

    def director_batch(self, *, showrunner: bool = False) -> datetime:
        self.session("recipient", "Recipient", listen=True)
        at = self.producer_batch()
        row = self.staff_rows["recipient"]
        self.staff_rows["recipient"] = replace(
            row, kind="showrunner" if showrunner else "unit",
            unit_type=staff.NotUnit() if showrunner else staff.UnitDetails("direct"))
        self.session("fixture", "fixture")
        _ = self.enterContext(mock.patch.object(staff, "runtime_id", return_value="fixture"))
        _ = write_config_fixture(self.root / "config/send.conf", "producer_batch_minutes=1\nsession_batch_minutes=15\ndirector_batch_bytes=32768")
        return at

    def send_director(self, body: str, *flags: str, recipient: str = "recipient") -> send.Result:
        return send.send(local_options(["--to", f"session:{recipient}", "--text", body, *flags]))

    def pending_director_group(self, at: datetime, *, owner_alive: bool = False, ready: bool = False,
                               body: str = "Original report."
                               ) -> tuple[review_hold.BatchRecipientKey, review_hold.ReservedMessageBatch, str]:
        kept = self.send_director(body)
        self.assertEqual(kept.outcome, "kept", kept.detail)
        key = review_hold.BatchRecipientKey.director("recipient")
        batch = review_hold.reserve_producer_batch(key, at.timestamp(), force=True)
        assert isinstance(batch, review_hold.ReservedMessageBatch)
        entry = "0123456789abcdef0123456789abcdef"
        text = f"Batch receipt: {entry}"
        pid = os.getpid() if owner_alive else 98765
        observed_start = process_start.process_start
        live = observed_start(os.getpid())
        assert isinstance(live, process_start.Started)
        owner_start = live.start
        if not owner_alive:
            def process_status(observed: int) -> process_start.ProcessStart:
                return process_start.Gone() if observed == pid else observed_start(observed)

            _ = self.enterContext(mock.patch.object(process_start, "process_start", side_effect=process_status))
        owner = send.PostmasterOwner(entry_id=entry, owner_pid=pid, owner_start=owner_start)
        reservation: send.PostmasterReservation
        submission: send.BatchSubmission
        if ready:
            reservation = send.DirectRelayReady(stage="direct-relay-ready", **owner)
            submission = send.PreparedBatchSubmission(stage="prepared")
        else:
            reservation = send.RelayAcceptanceUnconfirmed(stage="relay-unconfirmed", **owner,
                transcript_receipt={"session": "recipient", "text": text})
            submission = send.SubmittingBatch(stage="submitting", owner_pid=pid, owner_start=owner_start)
        with send.key_states() as states:
            states[batch.receipt] = {
                "last": {"session:recipient": at.isoformat()},
                "batch_submission": submission,
                "pending": {"session:recipient": {
                    "started": at.isoformat(), "limit_seconds": 40, "once_per_key": True,
                    "postmaster": reservation,
                }},
            }
        return key, batch, text

    def set_director_claim_stage(self, batch: review_hold.ReservedMessageBatch, stage: Literal[
            "reserved", "prepared", "submitting", "receipt", "failed", "withdrawn"]) -> None:
        with send.key_states() as states:
            state = states[batch.receipt]
            pending = send.pending_deliveries(state)["session:recipient"]
            assert "postmaster" in pending
            reservation = pending["postmaster"]
            owner = send.PostmasterOwner(entry_id=reservation["entry_id"], owner_pid=reservation["owner_pid"],
                                         owner_start=reservation["owner_start"])
            if stage == "reserved":
                pending["postmaster"] = send.ReservedPostmaster(stage=stage, **owner)
            elif stage in ("failed", "withdrawn"):
                pending["postmaster"] = send.ResolvedPostmaster(stage="resolved", outcome=stage, **owner)
            else:
                relay = send.RelayAcceptanceUnconfirmed(stage="relay-unconfirmed", **owner)
                if stage == "receipt":
                    relay["transcript_receipt"] = {"session": "recipient", "text": f"Batch receipt: {owner['entry_id']}"}
                if stage in ("prepared", "receipt"):
                    state["batch_submission"] = send.PreparedBatchSubmission(stage="prepared", entry_id=owner["entry_id"])
                elif stage == "submitting":
                    state["batch_submission"] = send.SubmittingBatch(stage="submitting", owner_pid=owner["owner_pid"],
                                                                      owner_start=owner["owner_start"])
                pending["postmaster"] = relay

    def check_stopped_director_claim_retries(self, key: review_hold.BatchRecipientKey,
                                            batch: review_hold.ReservedMessageBatch, at: datetime) -> None:
        before = len(self.relayed)
        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=41)),
              redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
            self.assertEqual(result.outcome, "sent", result.detail)
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")
        self.assertFalse(errors.getvalue())
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        self.assertFalse(archive.exists())
        self.assertTrue(send.once_accepted(batch.receipt))
        self.assertFalse(review_hold.has_producer_batch(key))
        delivery, = self.relayed[before:]
        self.assertEqual(delivery.key, batch.receipt)
        self.assertIn("Original report.", delivery.text)

    def queue_director_group_for_a_stopped_director(self) -> tuple[staff.StaffRow, str]:
        at = self.director_batch()
        _, batch, _ = self.pending_director_group(at, ready=True)
        member = self.staff_rows["recipient"]
        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=41)),
              mock.patch.object(review_hold, "start_kept_delivery")):
            result = send.release_director_batch("recipient", stopped=True)
        self.assertEqual(result.outcome, "queued", result.detail)
        return member, batch.receipt

    def check_managed_replay(self, *, timeout: bool) -> None:
        transcript = self.root / "managed.jsonl"
        at = send.now()
        identity = staff.native_id(fixture_runtime_id("kept-director"))
        native = staff.native_id(fixture_runtime_id("kept-director-session"))
        member = staff.StaffRow(identity, "test_showrunner", "kept-director", staff.StaffRoot(), current_session=native)
        self.session(native, member.name)
        path = self.root / f"{native}.sock"
        path.unlink()
        staff_path = self.root / "staff.json"
        _ = write_config_fixture(self.root / "config/staff.conf", "# range: 1..\ndelivery_receipt_days=7\n")
        authors = ("linus", "brain")
        entries = tuple(review_hold.ReviewMessage(name, at.timestamp(), f"Report from {name}.", f"session:{name}")
                        for name in authors)
        mailbox = send.StaffClaudeRecipient(identity, send.ConversationRecipient(send.machine(), native))
        summary = "Grouped messages"
        message = send.Message(send.staff_queue_key(identity), "send.py", summary, review_hold.director_batch_text(entries),
                               "producer-batch:fixture", review_batch=True, once_per_key=True)
        received: list[bytes] = []

        if timeout:
            summary = "Notice"
            message = send.Message(send.staff_queue_key(identity), "writer", summary, "Worker finished.",
                                   "worker-completion:managed:done")

        def launch_replay(command: list[str], prompt: str, *_args: object) -> tuple[int | None, str, str]:
            target = cast(str, json.loads(next(line[6:] for line in prompt.splitlines() if line.startswith("- to: "))))
            payload = guarded_payload(command, target, summary)
            with socket.socket(socket.AF_UNIX) as client, listener.accept()[0] as peer:
                client.settimeout(3)
                peer.settimeout(3)
                client.connect(target[4:])
                client.sendall(relay_wire(payload))
                client.shutdown(socket.SHUT_WR)
                with peer.makefile("rb") as request:
                    received.append(request.read())
                peer.sendall(b"k")
                self.assertEqual(client.recv(1), b"k")
            if timeout:
                _ = transcript.write_text(relay_transcript(payload), encoding="utf-8")
                return None, stream(INIT, call(STAND_IN, target=target, summary=summary)), ""
            events = stream(INIT, call(STAND_IN, target=target, summary=summary),
                            answer('{"success":false,"message":"The recipient rejected the group."}'))
            return 0, events, ""

        with (socket.socket(socket.AF_UNIX) as listener,
              isolated_staff_file(staff_path, {"NOTIFIER_SESSIONS_DIR": str(self.root / "sessions")}),
              mock.patch.object(staff, "snapshot", staff.mirror_authority_snapshot),
              mock.patch.object(staff, "local_snapshot", staff.mirror_authority_snapshot),
              mock.patch.object(staff, "authority_snapshot", staff.mirror_authority_snapshot),
              mock.patch.object(review_hold, "start_kept_delivery"),
              mock.patch.object(send, "relay", new=REAL_RELAY),
              mock.patch.object(send, "claude_binary", return_value="/fixture/claude"),
              mock.patch.object(accounts, "account_for_unscoped_launch", return_value=accounts.LegacyHomeLaunch()),
              mock.patch.object(models_registry, "claude_model", return_value="fixture"),
              mock.patch("scripts.whoami.mac_fallback_token.prepare_child", return_value=False),
              mock.patch.object(send, "run", side_effect=launch_replay)):
            listener.bind(str(path))
            listener.listen()
            listener.settimeout(3)
            write_text_atomic(staff_path, json.dumps({"schema": 2, "rows": [member.to_json()]}))
            _ = staff.publish_owner(member, native, "claude", send.machine(), started_at=at)
            send.enqueue(message, "Director offline", at, mailbox=mailbox, director_group=not timeout, kept_after_busy=True)

            if timeout:
                with redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(send.deliver_kept(identity), send.EXIT["failed"])
                self.assertIn(": pending:", errors.getvalue())
                entry, = self.kept_entries(member)
                self.assertEqual(entry["key"], message.key)
                with mock.patch.object(sessions, "transcript_locations", return_value=[transcript]):
                    self.assertEqual(send.deliver_kept(identity), 0)
                self.assertTrue(staff.delivery_recorded(identity, entry.get("kept_receipt", "")))
                self.assertEqual(self.kept_entries(member), [])
                self.assertEqual(len(received), 1)
                return

            for _attempt in range(2):
                with redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(send.deliver_kept(identity), send.KeptBatchRetry(send.EXIT["failed"]))
                self.assertIn(f": failed: {send.BEFORE_ACCEPTANCE}The recipient rejected the group.", errors.getvalue())
                entry, = self.kept_entries(member)
                receipt = entry.get("kept_receipt", "")
                self.assertTrue(receipt)
                state = send.read_key_states().get(receipt, {"last": {}})
                self.assertEqual(send.pending_deliveries(state), {})
                self.assertNotIn("batch_submission", state)
                self.assertFalse(staff.delivery_recorded(identity, receipt))

        self.assertEqual(len(received), 2)
        for wire in received:
            self.assertNotIn(b"Batch receipt:", wire)
            for name in authors:
                self.assertIn(f"\\n   Sender native id: session:{name}\\n   Report from {name}.".encode(), wire)

    def check_director_claim_expires(self, key: review_hold.BatchRecipientKey,
                                     batch: review_hold.ReservedMessageBatch, at: datetime) -> None:
        before = len(self.relayed)
        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=41)),
              redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
        self.assertEqual(result.outcome, "kept", result.detail)
        self.assertEqual(review_hold.reserved_batch(key), batch)
        self.assertFalse((key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)).exists())
        self.assertEqual(errors.getvalue(), "")
        self.assertFalse(any(entry.get("key") == batch.receipt for entry in self.log()))
        self.assertEqual(self.relayed[before:], [])
        # Each subtest needs a separate reservation.
        review_hold.settle_producer_batch(key, batch, at.timestamp(), review_hold.BatchSettlement.ACCEPTED, schedule=False)

    def check_director_group_with_invalid_submission(self, submission: object) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at, ready=True)
        with send.key_states() as states:
            states[batch.receipt]["batch_submission"] = cast(send.BatchSubmission, submission)
        self.check_director_claim_expires(key, batch, at)

    def check_receipt_query_during_reservation_fault(self, key: review_hold.BatchRecipientKey, receipt: str) -> None:
        keys = send.STATE / "keys.json"
        saved = keys.read_bytes()
        read_text = Path.read_text

        def read(path: Path, encoding: str | None = None, errors: str | None = None,
                 newline: str | None = None) -> str:
            if path == key.state_path:
                raise OSError(errno.EIO, "Reservation read failed")
            return read_text(path, encoding=encoding, errors=errors, newline=newline)

        with (mock.patch.object(Path, "read_text", autospec=True, side_effect=read),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(send.main(["once-receipt", receipt]), send.EXIT["pending"])
        self.assertEqual(output.getvalue().splitlines(), ["PENDING: no durable acceptance receipt"])
        self.assertEqual(keys.read_bytes(), saved)

    def check_director_timer_partial_home_listing(self, *, receipt_found: bool) -> None:
        at = self.director_batch()
        key, batch, receipt = self.pending_director_group(at)
        home = self.root / "receipt-home"
        first, second = (home / name / "projects/original/recipient.jsonl" for name in (".claude2", ".claude3"))
        for source in (first, second):
            source.parent.mkdir(parents=True)
        _ = (first if receipt_found else second).write_text(stream({
            "type": "user", "origin": {"kind": "peer"}, "message": {"role": "user", "content": receipt},
        }))
        address = send.staff_queue_key(self.staff_rows["recipient"].id)
        entry = send.Message(address, "send.py", "Grouped messages", "Original report.", batch.receipt,
                             sent_header="", once_per_key=True, review_batch=True)
        send.enqueue(entry, "Fixture queue entry", at, director_group=True)
        queue = send.queue_path(address)
        keys = send.STATE / "keys.json"
        queued, saved = queue.read_bytes(), keys.read_bytes()
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        review_root = key.state_path.parent.parent
        scandir = os.scandir

        def home_entries(entries: Iterator[os.DirEntry[str]]) -> Iterator[os.DirEntry[str]]:
            yield next(entry for entry in entries if entry.name == ".claude2")
            raise FileNotFoundError(errno.ENOENT, "Fixture open home listing failed")

        @contextmanager
        def scan(path: str | os.PathLike[str]) -> Generator[Iterator[os.DirEntry[str]]]:
            with scandir(path) as entries:
                yield home_entries(entries) if Path(path) == home else entries

        with (mock.patch.dict(os.environ, {"HOME": str(home), "CLAUDE_CONFIG_DIR": ""}),
              mock.patch.object(review_hold, "_review_root", return_value=review_root),
              mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              mock.patch.object(os, "scandir", side_effect=scan),
              redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
        if receipt_found:
            self.assertEqual(result, send.Result("skipped", send.ONCE_ACCEPTED))
            self.assertTrue(send.once_accepted(batch.receipt))
            self.assertFalse(review_hold.has_producer_batch(key))
        else:
            self.assertEqual(result.outcome, "pending", result.detail)
            self.assertIn("Fixture open home listing failed", result.detail)
            self.assertEqual(review_hold.reserved_batch(key), batch)
            self.assertEqual(keys.read_bytes(), saved)
            self.assertEqual(queue.read_bytes(), queued)
            self.assertFalse(any(row.get("key") == batch.receipt for row in self.log()))
        self.assertFalse(archive.exists())
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(self.relayed, [])

    def check_director_timer_transcript_stream_fault(self, fault: Literal["read", "close"]) -> None:
        at = self.director_batch()
        key, batch, receipt = self.pending_director_group(at)
        source = self.root / ".claude2/projects/original/recipient.jsonl"
        source.parent.mkdir(parents=True)
        content = stream({"type": "user", "origin": {"kind": "peer"},
                          "message": {"role": "user", "content": receipt}}).encode()
        _ = source.write_bytes(content)
        resolved = source.resolve(strict=True)
        address = send.staff_queue_key(self.staff_rows["recipient"].id)
        entry = send.Message(address, "send.py", "Grouped messages", "Original report.", batch.receipt,
                             sent_header="", once_per_key=True, review_batch=True)
        send.enqueue(entry, "Fixture queue entry", at, director_group=True)
        queue = send.queue_path(address)
        keys = send.STATE / "keys.json"
        queued, saved = queue.read_bytes(), keys.read_bytes()
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        open_file = Path.open

        class FaultyTranscript(io.BytesIO):
            @override
            def __next__(self) -> bytes:
                if fault == "read":
                    raise FileNotFoundError(errno.ENOENT, "Fixture open transcript read failed")
                return super().__next__()

            @override
            def close(self) -> None:
                if self.closed:
                    return
                super().close()
                if fault == "close":
                    raise OSError(errno.EIO, "Fixture transcript close failed")

        def read(path: Path, mode: str = "r", buffering: int = -1, encoding: str | None = None,
                 errors: str | None = None, newline: str | None = None) -> object:
            if path == resolved and mode == "rb":
                return FaultyTranscript(content)
            return open_file(path, mode, buffering, encoding, errors, newline)

        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              mock.patch.object(Path, "open", autospec=True, side_effect=read),
              redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
        if fault == "read":
            self.assertEqual(result.outcome, "pending", result.detail)
            self.assertIn("Fixture open transcript read failed", result.detail)
            self.assertEqual(keys.read_bytes(), saved)
            self.assertEqual(queue.read_bytes(), queued)
            self.assertEqual(review_hold.reserved_batch(key), batch)
        else:
            self.assertEqual(result, send.Result("skipped", send.ONCE_ACCEPTED))
            self.assertTrue(send.once_accepted(batch.receipt))
            self.assertFalse(review_hold.has_producer_batch(key))
        self.assertFalse(archive.exists())
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(self.relayed, [])

    def check_director_timer_receipt_after_a_home_lookup_error(self, fault: Literal["home", "override"]) -> None:
        at = self.director_batch()
        key, batch, receipt = self.pending_director_group(at)
        config = self.root / ("override" if fault == "home" else ".claude2")
        source = config / "projects/original/recipient.jsonl"
        source.parent.mkdir(parents=True)
        _ = source.write_text(stream({"type": "user", "origin": {"kind": "peer"},
                                      "message": {"role": "user", "content": receipt}}))
        review_root = key.state_path.parent.parent
        override = str(config) if fault == "home" else "~fixture-missing-claude-account/.claude"
        with (mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": override}),
              mock.patch.object(review_hold, "_review_root", return_value=review_root),
              mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              redirect_stderr(io.StringIO()) as errors, ExitStack() as stack):
            if fault == "home":
                _ = stack.enter_context(mock.patch.object(Path, "home", side_effect=RuntimeError("Fixture home lookup failed")))
            result = send.release_director_batch("recipient", force=True)
        self.assertEqual(result, send.Result("skipped", send.ONCE_ACCEPTED))
        self.assertTrue(send.once_accepted(batch.receipt))
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(self.relayed, [])

    def check_director_timer_partial_project_listing(self, *, receipt_found: bool) -> None:
        at = self.director_batch()
        key, batch, receipt = self.pending_director_group(at)
        projects = self.root / ".claude2/projects"
        source = projects / "original/recipient.jsonl"
        source.parent.mkdir(parents=True)
        if receipt_found:
            _ = source.write_text(stream({"type": "user", "origin": {"kind": "peer"},
                                          "message": {"role": "user", "content": receipt}}))
        scandir = os.scandir

        def project_entries(entries: Iterator[os.DirEntry[str]]) -> Iterator[os.DirEntry[str]]:
            yield next(entries)
            if receipt_found:
                raise OSError(errno.EIO, "Fixture project listing failed")
            raise FileNotFoundError(errno.ENOENT, "Fixture open project listing failed")

        @contextmanager
        def list_projects(path: str | os.PathLike[str]) -> Generator[Iterator[os.DirEntry[str]]]:
            with scandir(path) as entries:
                yield project_entries(entries) if Path(path) == projects else entries

        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              mock.patch.object(os, "scandir", side_effect=list_projects),
              redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
        if receipt_found:
            self.assertEqual(result, send.Result("skipped", send.ONCE_ACCEPTED))
            self.assertTrue(send.once_accepted(batch.receipt))
            self.assertFalse(review_hold.has_producer_batch(key))
        else:
            self.assertEqual(result.outcome, "pending", result.detail)
            self.assertIn("Fixture open project listing failed", result.detail)
            self.assertEqual(review_hold.reserved_batch(key), batch)
            self.assertFalse(key.state_path.with_suffix(".undeliverable").exists())
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(self.relayed, [])

    def check_director_timer_transcript_timeout(self, *, receipt_in_second_file: bool) -> None:
        at = self.director_batch()
        key, batch, receipt = self.pending_director_group(at)
        address = send.staff_queue_key(self.staff_rows["recipient"].id)
        entry = send.Message(address, "send.py", "Grouped messages", "Original report.", batch.receipt,
                             sent_header="", once_per_key=True, review_batch=True)
        send.enqueue(entry, "Fixture queue entry", at, director_group=True)
        queue = send.queue_path(address)
        keys = send.STATE / "keys.json"
        queued, saved = queue.read_bytes(), keys.read_bytes()
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        first, second = self.root / ".claude2", self.root / ".claude3"
        unreadable = first / "projects/original/recipient.jsonl"
        readable = second / "projects/original/recipient.jsonl"
        unreadable.parent.mkdir(parents=True)
        unreadable.touch()
        if receipt_in_second_file:
            readable.parent.mkdir(parents=True)
            _ = readable.write_text(stream({"type": "user", "origin": {"kind": "peer"},
                                            "message": {"role": "user", "content": receipt}}))
        open_file = Path.open
        reads: list[Path] = []
        elapsed = 40.0

        def read(path: Path, mode: str = "r", buffering: int = -1, encoding: str | None = None,
                 errors: str | None = None, newline: str | None = None) -> object:
            if path == unreadable:
                reads.append(path)
                self.assertEqual(operation_deadline.remaining(), 40)
                raise TimeoutError(errno.ETIMEDOUT, "Fixture transcript read timed out")
            if path == readable:
                reads.append(path)
            return open_file(path, mode, buffering, encoding, errors, newline)

        with (mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": ""}),
              mock.patch.object(send, "now", side_effect=lambda: at + timedelta(seconds=elapsed)),
              mock.patch.object(time, "monotonic", side_effect=lambda: elapsed),
              mock.patch.object(Path, "open", autospec=True, side_effect=read),
              redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
            if receipt_in_second_file:
                self.assertEqual(result, send.Result("skipped", send.ONCE_ACCEPTED))
                self.assertEqual(reads, [unreadable, readable])
                self.assertTrue(send.once_accepted(batch.receipt))
                self.assertFalse(review_hold.has_producer_batch(key))
                self.assertFalse(archive.exists())
                self.assertEqual(errors.getvalue(), "")
                self.assertEqual(self.relayed, [])
                self.assertFalse(any(entry.get("key") == batch.receipt for entry in self.log()))
                return
            self.assertEqual(result.outcome, "pending", result.detail)
            self.assertIn("Fixture transcript read timed out", result.detail)
            self.assertEqual(reads, [unreadable])
            self.assertEqual(review_hold.reserved_batch(key), batch)
            self.assertEqual(keys.read_bytes(), saved)
            self.assertEqual(queue.read_bytes(), queued)
            self.assertFalse(archive.exists())
            self.assertEqual(errors.getvalue(), "")
            self.assertEqual(self.relayed, [])
            elapsed = 40 + send.delivery_timeout() - 1
            before_expiry = send.release_director_batch("recipient", force=True)
            self.assertEqual(before_expiry.outcome, "pending", before_expiry.detail)
            self.assertEqual(keys.read_bytes(), saved)
            self.assertEqual(queue.read_bytes(), queued)
            self.assertFalse(archive.exists())
            self.assertEqual(errors.getvalue(), "")
            self.assertEqual(self.relayed, [])
            elapsed += 1
            report = send.release_director_batch("recipient", force=True)
            self.assertEqual(send.release_director_batch("recipient", force=True).outcome, "skipped")
        self.assertEqual(reads, [unreadable, unreadable, unreadable])
        self.assertEqual(report.outcome, "kept")
        self.assertFalse(archive.exists())
        self.assertEqual(queue.read_bytes(), queued)
        self.assertFalse(review_hold.has_producer_batch(key))
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(self.relayed, [])
        self.assertTrue(send.once_accepted(batch.receipt))

    def check_director_scan_results(self, *, first_matches: bool, replace_first: bool = False) -> None:
        at = self.director_batch()
        key, batch, text = self.pending_director_group(at)
        with send.key_states() as states:
            pending = states[batch.receipt].setdefault("pending", {})
            first = pending["session:recipient"]
            assert not isinstance(first, str) and "postmaster" in first
            pid = first["postmaster"]["owner_pid"]
            second: send.PendingDelivery = {**first, "started": (at + timedelta(seconds=2)).isoformat(),
                "postmaster": {"stage": "relay-unconfirmed", "entry_id": "f" * 32, "owner_pid": pid,
                               "owner_start": "saved owner lifetime",
                               "transcript_receipt": {"session": "other", "text": "Second receipt."}}}
            if replace_first:
                pending["session:second-due"] = {**first, "postmaster": {
                    "stage": "relay-unconfirmed", "entry_id": "a" * 32, "owner_pid": pid,
                    "owner_start": "saved owner lifetime",
                    "transcript_receipt": {"session": "due", "text": "Due receipt."}}}
            pending["session:third"] = second
        monotonic = time.monotonic
        elapsed = 0.0
        scan_order: list[str] = []

        def scan(receipt: send.RelayTranscriptReceipt) -> bool | TimeoutError:
            nonlocal elapsed
            scan_order.append(receipt["text"])
            if receipt["text"] == text:
                return first_matches
            if receipt["text"] == "Due receipt.":
                with send.key_states() as states:
                    states[batch.receipt].setdefault("pending", {})["session:recipient"] = {
                        **first, "started": (at + timedelta(seconds=3)).isoformat(),
                    }
                return False
            elapsed = 2.0
            return TimeoutError("The scan timed out before its saved limit")

        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              mock.patch.object(send, "director_relay_transcript_received", side_effect=scan),
              mock.patch.object(time, "monotonic", side_effect=lambda: monotonic() + elapsed),
              operation_deadline.within(monotonic() + 1), redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
            with self.assertRaises(TimeoutError):
                operation_deadline.check()
        self.assertEqual(scan_order, [text, "Due receipt.", "Second receipt."] if replace_first
                         else [text, "Second receipt."])
        if first_matches and not replace_first:
            self.assertFalse(review_hold.has_producer_batch(key))
            self.assertEqual(result, send.Result("skipped", send.ONCE_ACCEPTED))
            self.assertTrue(send.once_accepted(batch.receipt))
            self.assertEqual(errors.getvalue(), "")
        else:
            self.assertEqual(result.outcome, "kept", result.detail)
            self.assertEqual(review_hold.reserved_batch(key), batch)
            self.assertEqual(errors.getvalue(), "")

    def check_director_scan_crosses_limit(self, outcome: Literal["match", "miss", "timeout"], *,
                                         end: int = 41) -> None:
        at = self.director_batch()
        self.session("second-sender", "Second sender")
        with mock.patch.object(staff, "runtime_id", return_value="second-sender"):
            self.assertEqual(self.send_director("Second report.").outcome, "kept")
        key, batch, _ = self.pending_director_group(at)
        self.assertEqual(self.send_director("Next report.").outcome, "kept")
        saved_keys = (send.STATE / "keys.json").read_bytes()
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        real_monotonic = time.monotonic
        second = 39

        def scan(_receipt: send.RelayTranscriptReceipt) -> bool | TimeoutError:
            nonlocal second
            second = end
            if outcome == "timeout":
                return TimeoutError("Scan deadline passed")
            return outcome == "match"

        with (mock.patch.object(send, "now", side_effect=lambda: at + timedelta(seconds=second)),
              mock.patch.object(time, "monotonic", side_effect=lambda: real_monotonic() + second - 39),
              mock.patch.object(send, "director_relay_transcript_received", side_effect=scan) as scanned,
              operation_deadline.within(real_monotonic() + 1), redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
            if end == 41:
                with self.assertRaises(TimeoutError):
                    operation_deadline.check()
        scanned.assert_called_once()
        self.assertTrue(review_hold.has_producer_batch(key))
        if outcome == "timeout":
            if end == 41:
                self.assertEqual(result.outcome, "pending")
            self.assertIn("Scan deadline passed", result.detail)
            self.assertEqual(review_hold.reserved_batch(key), batch)
            self.assertEqual((send.STATE / "keys.json").read_bytes(), saved_keys)
            self.assertFalse(archive.exists())
            self.assertEqual(self.relayed, [])
            self.assertEqual(errors.getvalue(), "")
            return
        if outcome == "match":
            self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY, result.detail)
            self.assertEqual(result, send.Result("skipped", send.ONCE_ACCEPTED))
            self.assertTrue(send.once_accepted(batch.receipt))
            self.assertFalse(archive.exists())
            self.assertEqual(self.relayed, [])
            return
        self.assertEqual(result.outcome, "kept", result.detail)
        self.assertEqual(review_hold.reserved_batch(key), batch)
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(self.relayed, [])
        self.assertFalse(archive.exists())

    def check_director_receipt_at_deadline(self, *, late: bool) -> None:
        at = self.director_batch()
        key, batch, receipt = self.pending_director_group(at)
        self.assertEqual(self.send_director("Next report.").outcome, "kept")
        source = self.root / ".claude2/projects/original/recipient.jsonl"
        source.parent.mkdir(parents=True)
        _ = source.write_text(stream({"type": "user", "origin": {"kind": "peer"},
                                      "message": {"role": "user", "content": receipt}}))
        real_monotonic = time.monotonic
        elapsed = 0.0
        match_receipt = send._director_receipt_in_record  # pyright: ignore[reportPrivateUsage]
        check_claim = send.check_once_relay_status

        def match(record: dict[str, object], body: str) -> bool:
            nonlocal elapsed
            found = match_receipt(record, body)
            if found and late:
                elapsed = 41
            return found

        def check(receipt_key: str, scanned: dict[str, tuple[send.PendingDelivery, bool | Exception]], *,
                  require_readable: bool, director_batch: bool,
                  director: tuple[str, staff.StaffId | review_hold.NoDirectorBatchOwner, send.KeyState] | None,
                  receipt_query: bool,
                  retry_misses: dict[str, send.PendingDelivery], director_kind: staff.Kind | None,
                  ) -> send.ClaimGranted | send.RepeatAccepted | send.RepeatPending:
            nonlocal elapsed
            result = check_claim(receipt_key, scanned, require_readable=require_readable,
                                 director_batch=director_batch, director=director,
                                 receipt_query=receipt_query,
                                 retry_misses=retry_misses, director_kind=director_kind)
            if isinstance(result, send.RepeatAccepted) and not late:
                elapsed = 41
            return result

        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              mock.patch.object(time, "monotonic", side_effect=lambda: real_monotonic() + elapsed),
              mock.patch.object(send, "_director_receipt_in_record", side_effect=match),
              mock.patch.object(send, "check_once_relay_status", side_effect=check),
              operation_deadline.within(real_monotonic() + 40), redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
            self.assertEqual(result, send.Result("skipped", send.ONCE_ACCEPTED))
            with self.assertRaises(TimeoutError):
                operation_deadline.check()
        self.assertEqual(elapsed, 41)
        self.assertTrue(send.once_accepted(batch.receipt))
        self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY)
        self.assertFalse(key.state_path.with_suffix(".undeliverable").exists())
        self.assertTrue(review_hold.has_producer_batch(key))
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(self.relayed, [])

    def check_expired_director_recovery(self, receipt: str, address: str, at: datetime) -> None:
        # A clock correction must not reopen a saved expiry.
        queue = send.queue_path(address)
        saved_queue = queue.read_bytes()
        with self.subTest(reader="mailbox"):
            self.assertEqual(send.pending(address), "")
            self.assertEqual([entry["key"] for entry in send.read_queue(queue)], [receipt])
        _ = queue.write_bytes(saved_queue)
        with send.key_states() as states:
            state = states.setdefault(receipt, {"last": {}})
            state.setdefault("pending", {})["session:older"] = {
                "started": at.isoformat(), "limit_seconds": 40, "once_per_key": True,
                "postmaster": {"stage": "publishing", "entry_id": "saved-entry", "owner_pid": os.getpid(),
                               "owner_start": "saved owner lifetime"},
            }
        keys = send.STATE / "keys.json"
        saved_keys = keys.read_bytes()
        with (self.subTest(reader="postmaster"),
              mock.patch.object(postmaster, "receipt", return_value={"outcome": "delivered"}) as postmaster_receipt):
            self.assertIsInstance(send.once_relay_status(receipt), send.RepeatPending)
            postmaster_receipt.assert_not_called()
            self.assertEqual(keys.read_bytes(), saved_keys)
        _ = keys.write_bytes(saved_keys)
        row = self.pause_producer(at)
        hold = review_hold.director_pause(row, directory=send.STATE)
        assert isinstance(hold, review_hold.DirectorPauseHold)
        with self.subTest(reader="pause mailbox"):
            self.assertEqual(send.pending(address), "")
            self.assertFalse(hold.path.exists())
        _ = keys.write_bytes(saved_keys)
        hold.keep_review((review_hold.ReviewMessage("fixture", at.timestamp(), "Saved pause report.",
                                                   key=receipt, once_per_key=True),), at.timestamp())
        self.assertTrue(review_hold.kept_once(receipt))
        with self.subTest(reader="once-receipt"), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(send.main(["once-receipt", receipt]), send.EXIT["pending"])
            self.assertEqual(output.getvalue().splitlines(), ["PENDING: no durable acceptance receipt"])
            self.assertEqual(keys.read_bytes(), saved_keys)

    def check_director_limit_with_malformed_queue(self, *, receipt_found: bool) -> None:
        at = self.director_batch()
        self.session("second-sender", "Second sender")
        with mock.patch.object(staff, "runtime_id", return_value="second-sender"):
            self.assertEqual(self.send_director("Second report.").outcome, "kept")
        key, batch, receipt = self.pending_director_group(at, ready=not receipt_found)
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        queue = send.queue_path(send.staff_queue_key(self.staff_rows["recipient"].id))
        queue.parent.mkdir(parents=True, exist_ok=True)
        _ = queue.write_text("{invalid JSON\n", encoding="utf-8")
        if receipt_found:
            source = self.root / ".claude2/projects/original/recipient.jsonl"
            source.parent.mkdir(parents=True)
            _ = source.write_text(stream({"type": "user", "origin": {"kind": "peer"},
                                          "message": {"role": "user", "content": receipt}}))
        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              operation_deadline.within(time.monotonic() + 2), redirect_stderr(io.StringIO()) as errors):
            result = send.release_director_batch("recipient", force=True)
            if not receipt_found:
                self.assertEqual(result.outcome, "kept", result.detail)
                self.assertFalse(archive.exists())
                self.assertIn("a queue row is unreadable", send.release_director_batch("recipient", force=True).detail)
                self.assertEqual(review_hold.reserved_batch(key), batch)
                queue.unlink()
                result = send.release_director_batch("recipient", force=True)
        self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY, result.detail)
        if receipt_found:
            self.assertEqual(result, send.Result("skipped", send.ONCE_ACCEPTED))
            self.assertTrue(send.once_accepted(batch.receipt))
            self.assertFalse(archive.exists())
            self.assertEqual(self.relayed, [])
            return
        self.assertEqual(result.outcome, "sent", result.detail)
        self.assertEqual(errors.getvalue(), "")
        delivered, = self.relayed
        self.assertEqual(delivered.key, batch.receipt)
        self.assertIn("Second report.", delivered.text)

    def prepare_expired_director_queue(self) -> tuple[datetime, review_hold.BatchRecipientKey,
                                                     review_hold.ReservedMessageBatch, Path, str]:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at)
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        address = send.staff_queue_key(self.staff_rows["recipient"].id)
        expired = send.Message(address, "send.py", "Grouped messages", "Original report.", batch.receipt,
                               sent_header="", once_per_key=True, review_batch=True)

        # Simulate an older release that stopped after it wrote the archive.
        send.enqueue(expired, "Fixture queue entry", at, director_group=True)
        archive.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(archive, json.dumps({**asdict(batch), "reason": "Old limit", "relay_limit_reached": True}))
        with send.key_states() as states:
            state = states[batch.receipt]
            state["director_relay_expired"] = True
            pending = send.pending_deliveries(state)["session:recipient"]
            pending["postmaster"] = send.ResolvedPostmaster(stage="resolved", entry_id="old", owner_pid=98765,
                                                           owner_start="old", outcome="expired")
        return at, key, batch, archive, address

    def check_director_mailbox_archive(self, fault: Literal["read", "lookup", "malformed", "nested", "unrelated"]
                                       ) -> None:
        at, key, batch, archive, address = self.prepare_expired_director_queue()
        with send.key_states() as states:
            _ = states.pop(batch.receipt)
        other_key = "producer-batch:unrelated" if fault == "unrelated" else None
        other = send.Message(address, "fixture", "Other message", "Other message.", other_key, sent_header="",
                             once_per_key=other_key is not None)
        send.enqueue(other, "Fixture queue entry", at, director_group=True)
        unreadable = archive.parent.with_name("director:other.undeliverable")
        if fault == "unrelated":
            unreadable.mkdir()
        read_text = Path.read_text
        scandir = os.scandir

        def read(path: Path, encoding: str | None = None, errors: str | None = None,
                 newline: str | None = None) -> str:
            if fault == "read" and path == archive:
                raise OSError(errno.EIO, "Archive read failed")
            if fault == "unrelated" and path.parent == unreadable:
                raise PermissionError(errno.EACCES, "Archive folder is unreadable")
            return read_text(path, encoding=encoding, errors=errors, newline=newline)

        def scan(path: str | os.PathLike[str]) -> object:
            if fault == "lookup" and Path(path) == archive.parent.parent:
                raise OSError(errno.EIO, "Archive lookup failed")
            return scandir(path)

        if fault == "malformed":
            _ = archive.write_text("{invalid JSON", encoding="utf-8")
        if fault == "nested":
            _ = archive.write_text("[" * 10_000 + "0" + "]" * 10_000, encoding="utf-8")
            self.assertIn("too deeply nested", send.release_director_batch("recipient", force=True).detail)
        with (mock.patch.object(Path, "read_text", autospec=True, side_effect=read),
              mock.patch.object(os, "scandir", side_effect=scan),
              mock.patch.object(cast(object, getattr(Path, "_globber")), "scandir", side_effect=scan)):
            delivered = send.pending(address)
        self.assertIn("Other message.", delivered)
        self.assertNotIn("Original report.", delivered)
        self.assertEqual([entry["key"] for entry in send.read_queue(send.queue_path(address))], [batch.receipt])
        self.assertEqual(review_hold.reserved_batch(key), batch)
        self.assertFalse(send.once_accepted(batch.receipt))

    def assert_director_group_settles_after_report_error(self, fault: AbstractContextManager[object], *,
                                                        log_written: bool, stderr_written: bool = True,
                                                        notice_sent: bool = True) -> None:
        at = self.director_batch()
        key, batch, _ = self.pending_director_group(at, owner_alive=True, ready=True)
        self.assertEqual(self.send_director("Next report.").outcome, "kept")
        timers = FakeProducerTimers(self.root)
        archive = key.state_path.with_suffix(".undeliverable") / send.file_name(batch.receipt)
        with (mock.patch.object(send, "director_batch_receipt", return_value=send.DirectorBatchUndeliverable(
                  "failed", "The original director process has exited.")),
              mock.patch.object(send, "now", return_value=at + timedelta(seconds=40)),
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors, fault):
            self.assertEqual(send.main(timers.active_callbacks()[-1].callback), send.EXIT["failed"], output.getvalue())
        saved = cast(dict[str, object], json.loads(archive.read_bytes()))
        self.assertIn(f"Group {batch.id} is undeliverable.", str(saved["reason"]))
        report = f"{saved['reason']} The undeliverable group is saved in {archive}."
        if stderr_written:
            self.assertIn(report, errors.getvalue().splitlines())
        else:
            self.assertEqual(errors.getvalue(), "")
        reports = [entry["detail"] for entry in self.log() if entry.get("key") == batch.receipt]
        self.assertEqual(reports, [report] if log_written else [])
        if not notice_sent:
            self.assertEqual(review_hold.reserved_batch(key), batch)
            self.assertEqual(self.relayed, [])
            with redirect_stderr(io.StringIO()):
                _ = send.release_director_batch("recipient")
        self.assertIs(review_hold.reserved_batch(key), review_hold.NoReservedMessageBatch.EMPTY)
        notice_keys = [f"{batch.receipt}:undeliverable:staff:fixture"]
        self.assertEqual([message.key for message in self.relayed], notice_keys)
        with (mock.patch.object(send, "now", return_value=at + timedelta(seconds=1000)),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(send.main(timers.active_callbacks()[-1].callback), 0, output.getvalue())
        delivered, = self.relayed[len(notice_keys):]
        self.assertNotEqual(delivered.key, batch.receipt)
        self.assertIn("Next report.", delivered.text)
        self.assertFalse(review_hold.has_producer_batch(key))

    def check_codex_batch_recovery(self, at: datetime, stop: str) -> None:
        daemon = self.daemon_owner()
        original = "recipient"
        entry = daemon_session_row(daemon, original, "Recipient")
        (self.root / "sessions/recipient.json").unlink()
        inbox = self.root / "codex-batch-inbox.json"
        _ = inbox.write_text("[]")
        report = f"Report for {stop}."
        later = "Check the build after the lost reply."
        key = review_hold.BatchRecipientKey(original)

        def queue(_daemon: codex_daemon.CodexDaemon, thread_id: str, text: str, *,
                  timeout: float, message_id: str, before_request: Callable[[], None] | None = None) -> codex_daemon.QueueResult:
            self.assertGreater(timeout, 0)
            if before_request is not None:
                before_request()
            accepted = cast(list[list[str]], json.loads(inbox.read_text()))
            accepted.append([thread_id, message_id, text])
            _ = inbox.write_text(json.dumps(accepted))
            return codex_daemon.Queued()

        def received(path: Path, thread: str, message_id: str, text: str, *, timeout: float) -> codex_daemon.BatchReceipt:
            self.assertEqual(path, daemon.socket)
            self.assertGreater(timeout, 0)
            found = [thread, message_id, text] in cast(list[list[str]], json.loads(inbox.read_text()))
            return codex_daemon.BatchReceipt.RECEIVED if found else codex_daemon.BatchReceipt.ABSENT

        def deliver(body: str, *flags: str) -> send.Result:
            return send.send(local_options(["--to", "codex:recipient", "--from", "fixture", "--text", body, *flags]))

        with (mock.patch.object(roster, "roster", return_value=roster.Roster([entry], [])) as observe,
              mock.patch.object(codex_daemon, "queue", side_effect=queue),
              mock.patch.object(codex_daemon, "batch_received", side_effect=received)):
            self.assertEqual(deliver(report).outcome, "kept")
            callback, = FakeProducerTimers(self.root).active_callbacks()
            release = partial(self.run_producer_callback, at + timedelta(seconds=60), callback)
            thread = original
            if stop == "lost Codex reply":
                stop_in_child(release, codex_daemon, "queue")
                with mock.patch.object(send, "now", return_value=at + timedelta(seconds=75)):
                    self.assertEqual(deliver(later, "--urgent").outcome, "sent")
            else:
                stop_in_child(release, send, "mark_batch_submitting", when="before")
                if stop == "Codex prepared before thread change":
                    thread = "recipient-new-thread"
                    self.staff_rows[original] = replace(self.staff_rows[original], current_session=staff.StaffId(thread))
                    observe.return_value = roster.Roster([daemon_session_row(daemon, thread, "Recipient")], [])
                self.run_producer_callback(at + timedelta(seconds=90), callback)
            self.run_producer_callback(at + timedelta(seconds=120), callback)
        accepted = cast(list[list[str]], json.loads(inbox.read_text()))
        if stop == "lost Codex reply":
            (first_thread, first_id, first), (urgent_thread, urgent_id, urgent) = accepted
            self.assertNotEqual(first_id, urgent_id)
            self.assertEqual(urgent_thread, thread)
            self.assertEqual(urgent.count(later), 1)
            self.assertNotIn("held message in", urgent)
            self.assertFalse(review_hold.uncertain_batch_log(key.state_path).exists())
        else:
            (first_thread, _, first), = accepted
        self.assertEqual(first_thread, thread)
        notice = re.search(r'held message in ([^\n]+), under "([^"\n]+)"', first)
        assert notice is not None
        self.assertEqual(Path(notice[1]).read_text().count(report), 1)

    def codex_batch_receipts(self, receipt: Callable[[], codex_daemon.BatchReceipt], *, confirm_second: bool
                             ) -> tuple[datetime, review_hold.BatchRecipientKey, list[tuple[str, str]]]:
        """Send one producer group whose first queue reply is lost, and answer receipt reads from the callback."""
        at = self.producer_batch()
        owner = self.daemon_owner()
        row = daemon_session_row(owner, "recipient", "Recipient")
        (self.root / "sessions/recipient.json").unlink()
        submitted: list[tuple[str, str]] = []

        def queue(_daemon: codex_daemon.CodexDaemon, _thread: str, text: str, *, timeout: float,
                  message_id: str = "", before_request: Callable[[], None] | None = None) -> codex_daemon.QueueResult:
            self.assertGreater(timeout, 0)
            if before_request is not None:
                before_request()
            submitted.append((message_id, text))
            if before_request is not None and (not confirm_second or len(submitted) == 1):
                return codex_daemon.QueueUnconfirmed("fixture lost the queue reply")
            return codex_daemon.Queued()

        def received(_path: Path, _thread: str, _message_id: str, _text: str, *, timeout: float) -> codex_daemon.BatchReceipt:
            self.assertGreater(timeout, 0)
            return receipt()

        _ = self.enterContext(mock.patch.object(roster, "roster", return_value=roster.Roster([row], [])))
        _ = self.enterContext(mock.patch.object(codex_daemon, "queue", side_effect=queue))
        _ = self.enterContext(mock.patch.object(codex_daemon, "batch_received", side_effect=received))
        result = send.send(local_options(["--to", "codex:recipient", "--text", "Report for the producer."]))
        self.assertEqual(result.outcome, "kept", result.detail)
        return at, review_hold.BatchRecipientKey("recipient"), submitted

    def fresh_repeat_history(self) -> None:
        """Independent transport fault subcases do not share a flood window."""
        shutil.rmtree(self.root / "repeats", ignore_errors=True)

    def log(self) -> list[dict[str, object]]:
        return [send.as_dict(send.loads(line)) for line in (self.root / "log.jsonl").read_text().splitlines()]

    def drain(self) -> tuple[int, list[str]]:
        """Capture checkpoint reports together with the deferred reports that main prints."""
        output = io.StringIO()
        with redirect_stdout(output):
            code, lines = send.drain_socket_queues()
        return code, [*output.getvalue().splitlines(), *lines]

    def postmaster_clock(self) -> FakeClock:
        self.select_postmaster_fixture()
        clock = FakeClock()
        # Subprocess polling must use real time, without ageing the fake heartbeat.
        for module in (postmaster, send):
            _ = self.enterContext(mock.patch.object(module, "time", clock))
        return clock

    def select_postmaster_fixture(self) -> None:
        """Exercise the postmaster protocol independently of Claude socket routing."""
        def select(attempt: send.RelayAttempt, records: list[sessions.SessionRecord],
                   membership: staff.StaffSnapshot) -> postmaster.PostmasterRecipient:
            registered = sessions.addressed(attempt.message.to, records, membership=membership)
            return (postmaster.RecipientNotInRegistry() if registered is None
                    else postmaster.RegisteredClaudeRecipient(registered))

        _ = self.enterContext(mock.patch.object(send, "_postmaster_recipient", side_effect=select))

    def postmaster_heartbeat(self, clock: FakeClock, identity: str = "worker", *, version: str = MOD_FIXTURE_VERSION) -> None:
        path = self.root / "postmaster" / "heartbeat.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps(postmaster.Heartbeat(session_id=identity,
            at_ms=int(clock.time() * 1000), version=version, run="1800000000000-test-worker")))

    def postmaster_mod(self, clock: FakeClock, texts: list[str], *, matching: bool = True,
                       receipt_delay: float = 0, outcome: postmaster.ModOutcome = "delivered",
                       include_recipient: bool = True) -> None:
        pending: dict[Path, tuple[postmaster.OutboxEntry, float]] = {}

        def poll() -> None:
            for path in (self.root / "postmaster" / "outbox").glob("*.json"):
                if path in pending or (self.root / "postmaster" / "results" / path.name).exists():
                    continue
                value = send.as_dict(send.loads(path.read_text()))
                assert postmaster.is_outbox_entry(value)
                texts.append(value["text"])
                pending[path] = (value, clock.elapsed + receipt_delay)
                claim = self.root / "postmaster" / "claimed" / path.name
                claim.parent.mkdir(parents=True, exist_ok=True)
                _ = claim.write_text(json.dumps({"id": path.stem, "claimed_ms": int(clock.time() * 1000), "run": "fake-worker"}))
            for path, (entry, due) in list(pending.items()):
                if clock.elapsed < due:
                    continue
                result = fake_receipt(entry, outcome, int(clock.time() * 1000), matching=matching)
                if not include_recipient:
                    _ = result.pop("session_id")
                    _ = result.pop("recipient_pid")
                    _ = result.pop("recipient_start")
                target = self.root / "postmaster" / "results" / path.name
                target.parent.mkdir(parents=True, exist_ok=True)
                _ = target.write_text(json.dumps(result))
                del pending[path]
        clock.after_sleep = poll

    def canonical_recipient(self) -> tuple[Path, sessions.SessionRecord]:
        self.session("recipient", "Recipient")
        fixture = self.root / "sessions" / "recipient.json"
        row = sessions.read_session(fixture)
        assert not isinstance(row, sessions.UnreadableSessionRecord)
        canonical = fixture.with_name(f"{row['pid']}.json")
        _ = fixture.rename(canonical)
        self.staff_rows.clear()
        return canonical, row

    def sender_entry(self, production: str = "sdlc") -> roster.RosterEntry:
        return roster.RosterEntry(
            machine="fixture", kind="claude", role="worker", name="sender-address", status="working",
            reach=roster.Messageable("session:sender"), cwd="/fixture",
            showrunner=roster.UnderShowrunner(production, "runner", "session:runner"),
            director=roster.UnderDirector("roles", "director", "session:director"),
            assignment=roster.WorkerAssignment("test", "/fixture/run", "test", "test"),
            session=roster.ClaudeSession("sender"),
        )

    def check_keyed_relay_retry(self, fault: str, detail: str, listener: socket.socket) -> None:
        recipient = f"recipient-{fault}"
        self.session(recipient, recipient)
        path = self.root / f"{recipient}.sock"
        path.unlink()
        listener.bind(str(path))
        listener.listen()
        listener.settimeout(3)
        address = f"session:{recipient}"
        review_rejection = fault == "review-rejection-timeout"
        worker_notice = fault in ("worker-forwarded-timeout", "legacy-worker-forwarded-timeout")
        notice_key = f"worker-completion:{fault}:done"
        stopped = fault.startswith("exit-")
        delayed_receipt = fault == "exit-before-batch-receipt"
        director_fault = fault.startswith("director-")
        final_started = fault in ("director-final-deadline", "director-after-final-busy")
        batch_fault = delayed_receipt or fault in ("exit-before-batch-write", "exit-after-batch-acceptance")
        unkeyed = fault == "unkeyed-zero-byte-write"
        reviewed_zero_write = fault == "review-zero-byte-write"
        zero_write = unkeyed or reviewed_zero_write or fault == "zero-byte-prefix"
        arguments = ["--to", address, "--timeout", "3", "--from", "fixture", "--summary", "Notice",
                     "--text", f"Notice for {fault}"]
        if not unkeyed:
            arguments.extend(["--key", notice_key if worker_notice else fault])
            if worker_notice:
                arguments.extend(["--recipient-key", send.staff_queue_key(staff.StaffId(recipient))])
            if review_rejection or reviewed_zero_write:
                arguments.append("--review-delivery")
            if reviewed_zero_write:
                arguments.extend(["--recipient-key", recipient])
            arguments.extend(["--once-per-key"] if stopped or fault in ("prefix-write", "zero-byte-prefix")
                             else ["--repeat-minutes", "30"])
        options = local_options(arguments)
        transcript = self.root / f"{recipient}.jsonl"
        inbox = self.root / f"{recipient}.inbox"
        batch_key = review_hold.BatchRecipientKey(recipient)
        if batch_fault:
            options = options._replace(review_delivery=True,
                producer_release=send.LegacyReviewDelivery(review_hold.ReservedMessageBatch(fault, ()), batch_key))
            _ = transcript.write_text("", encoding="utf-8")
        if delayed_receipt:
            row = self.staff_rows[recipient]
            self.staff_rows[recipient] = replace(row, kind="producer", unit_type=staff.NotUnit())
            _ = review_hold.keep_producer_message(batch_key,
                review_hold.ReviewMessage("fixture", send.now().timestamp(), f"Notice for {fault}"), urgent=True)
            with review_hold.pause_lock(row.id):
                reserved = review_hold.reserve_producer_batch(batch_key, send.now().timestamp())
            assert isinstance(reserved, review_hold.ReservedMessageBatch)
            options = options._replace(key=reserved.receipt, producer_release=reserved)

        def transcript_locations(session: str) -> list[Path]:
            return [transcript] if session == recipient else []

        accepted: list[bytes] = []
        accept, sendall = socket.socket.accept, socket.socket.sendall
        write_started, send_finished = Event(), Event()
        concurrent_address = f"session:concurrent-{fault}"

        def fail_proxy_accept(connection: socket.socket) -> tuple[socket.socket, object]:
            if connection is listener:
                return accept(connection)
            raise OSError(errno.EMFILE, "fixture proxy accept error")

        def interrupt_recipient_write(connection: socket.socket, data: bytes | bytearray, flags: int = 0) -> None:
            if isinstance(data, bytearray):
                if not zero_write:
                    sendall(connection, data[:1], flags)
                if fault == "write-timeout":
                    raise TimeoutError("timed out")
                raise BrokenPipeError("fixture recipient write error")
            sendall(connection, data, flags)

        def launch(command: list[str], prompt: str, _timeout: float, _env: dict[str, str] | None,
                   _cwd: Path | None, *, fault: str = "") -> tuple[int | None, str, str]:
            target = cast(str, json.loads(next(line[6:] for line in prompt.splitlines() if line.startswith("- to: "))))
            summary = cast(str, json.loads(next(line[11:] for line in prompt.splitlines() if line.startswith("- summary: "))))
            text = expected_relay_text(command)
            wire = relay_wire(text)
            with socket.socket(socket.AF_UNIX) as client, listener.accept()[0] as peer:
                if fault != "empty-timeout":
                    client.settimeout(3)
                    client.connect(target[4:])
                if fault not in ("empty-timeout", "accept"):
                    self.assertEqual(approve_relay_call(command, target, STAND_IN, summary), 0)
                    client.sendall(wire[:-3] if fault in ("buffered-timeout", "exit", "command") else wire)
                    client.shutdown(socket.SHUT_WR)
                if fault in ("director-prefix-unlocked", "director-final-unlocked"):
                    self.assertTrue(write_started.wait(3), detail)
                    try:
                        other = send.send(local_options(["--to", concurrent_address, "--key", f"concurrent:{fault}",
                                                         "--once-per-key", "--text", "A concurrent message."]))
                        self.assertEqual(other.outcome, "queued", other.detail)
                    finally:
                        send_finished.set()
                    fault = ""
                if fault in ("director-prefix-deadline", "director-final-deadline", "director-cleanup-busy",
                             "director-before-final-busy", "director-after-final-busy"):
                    self.assertEqual(client.recv(1), b"")
                    peer.settimeout(3)
                    prefix_only = not final_started
                    expected = wire[:-2] if prefix_only else wire
                    with peer.makefile("rb") as request:
                        self.assertEqual(request.read(len(expected)), expected)
                        peer.setblocking(False)
                        self.assertIn(request.read(1), (None, b""))
                    if not prefix_only:
                        accepted.append(expected)
                    return None, "", ""
                if worker_notice or fault in ("", "confirmed-timeout", "forwarded-timeout", "review-rejection-timeout"):
                    peer.settimeout(3)
                    with peer.makefile("rb") as request:
                        accepted.append(request.read())
                    self.assertEqual(accepted[-1], wire)
                    if batch_fault:
                        record = {"type": "user", "message": {"role": "user", "content": text}}
                        store = inbox if delayed_receipt else transcript
                        with store.open("a", encoding="utf-8") as output:
                            _ = output.write(json.dumps(record) + "\n")
                    if worker_notice:
                        _ = transcript.write_text(relay_transcript(text), encoding="utf-8")
                    peer.sendall(b"k")
                    self.assertEqual(client.recv(1), b"k")
                    request_call = call(STAND_IN, target=target, summary=summary)
                    if worker_notice or fault == "forwarded-timeout":
                        return None, stream(INIT, request_call), ""
                    if fault == "review-rejection-timeout":
                        refusal = answer('{"success":false,"message":"recipient rejected the review"}')
                        return None, stream(INIT, request_call, refusal), ""
                    return (None if fault else 0), stream(INIT, request_call, answer(OK)), ""
                if fault not in ("empty-timeout", "accept"):
                    self.assertEqual(client.recv(1), b"")
                if fault in ("write", "write-timeout", "prefix-write"):
                    peer.settimeout(3)
                    self.assertEqual(peer.recv(1), wire[:1])
                else:
                    peer.setblocking(False)
                    with self.assertRaises(BlockingIOError):
                        _ = peer.recv(1)
                if fault == "command":
                    raise OSError("fixture relay command error")
                return (None if fault.endswith("timeout") else 1), "", ""

        queue = send.queue_for(address)
        with (mock.patch.object(send, "relay", new=REAL_RELAY),
              mock.patch.object(send, "claude_binary", return_value="/fixture/claude"),
              mock.patch.object(accounts, "account_for_unscoped_launch", return_value=accounts.LegacyHomeLaunch()),
              mock.patch.object(models_registry, "claude_model", return_value="fixture")):
            if director_fault:
                row = self.staff_rows[recipient]
                self.staff_rows[recipient] = replace(row, kind="unit", unit_type=staff.UnitDetails("direct"))
                sent = send.now()
                body = f"Report for {fault}."
                key = review_hold.BatchRecipientKey.director(recipient)
                started = sessions.process_start(os.getpid())
                assert started is not None
                generation = review_hold.DirectorBatchGeneration(os.getpid(), started)
                _ = review_hold.keep_producer_message(key, review_hold.ReviewMessage("fixture", sent.timestamp(), body),
                    urgent=False, wait=review_hold.BatchWait.DIRECTOR, generation=generation, director_owner=row.id)
                release = partial(send.release_director_batch, recipient)
                with (mock.patch.object(send, "now", return_value=sent + timedelta(minutes=20)),
                      mock.patch.object(send, "run", side_effect=launch)):
                    if fault in ("director-prefix-unlocked", "director-final-unlocked"):
                        def block_recipient_write(connection: socket.socket, data: bytes | bytearray, flags: int = 0) -> None:
                            if isinstance(data, bytearray) and (bytes(data) == b"}\n") == (fault == "director-final-unlocked"):
                                write_started.set()
                                self.assertTrue(send_finished.wait(3), detail)
                            sendall(connection, data, flags)

                        with (mock.patch.object(socket.socket, "sendall", new=block_recipient_write),
                              mock.patch.object(send, "run", side_effect=partial(launch, fault=fault))):
                            first = release()
                        self.assertEqual(first.outcome, "sent", first.detail)
                        self.assertEqual(release().outcome, "skipped")
                        entry, = send.read_queue(send.queue_for(concurrent_address))
                        self.assertEqual(entry["text"], "A concurrent message.")
                        delivered, = accepted
                        self.assertEqual(delivered.count(body.encode()), 1)
                        self.assertEqual(send.read_queue(queue), [])
                        return
                    if fault in ("director-dead-ready", "director-dead-ready-offline"):
                        stop_in_child(release, send, "mark_direct_relay_write", when="before")
                        reservation = review_hold.reserved_batch(key)
                        assert isinstance(reservation, review_hold.ReservedMessageBatch)
                        pending, = send.pending_deliveries(send.read_key_states()[reservation.receipt]).values()
                        assert "postmaster" in pending
                        self.assertEqual(pending["postmaster"]["stage"], "direct-relay-ready")
                    else:
                        real_monotonic = time.monotonic
                        elapsed = 0.0
                        deadline = real_monotonic() + 3.0

                        def monotonic() -> float:
                            return real_monotonic() + elapsed

                        with ExitStack() as locks:
                            holder = (locks.enter_context(subprocess.Popen(
                                [sys.executable, "-c", """
import fcntl
import select
import sys

sys.stdin.buffer.read(1)
with open(sys.argv[1], "a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    print("locked", flush=True)
    select.select([sys.stdin], [], [], 3)
""", str(send.STATE / ".lock")], stdin=subprocess.PIPE, stdout=subprocess.PIPE))
                                      if fault in ("director-cleanup-busy", "director-before-final-busy",
                                                   "director-after-final-busy") else None)

                            def expire_with_lock() -> None:
                                nonlocal elapsed
                                if holder is not None:
                                    assert holder.stdin is not None and holder.stdout is not None
                                    _ = holder.stdin.write(b"1")
                                    holder.stdin.flush()
                                    self.assertEqual(holder.stdout.readline(), b"locked\n")
                                elapsed = 4.0

                            mark_write = send.mark_direct_relay_write

                            def expire_before_final(claim: send.DirectRelayClaim,
                                                    receipt: send.RelayTranscriptReceipt | send.NoRelayTranscriptReceipt,
                                                    start_write: Callable[[], unit_lookup.SocketUnavailable | None], *,
                                                    finish_write: Callable[[], unit_lookup.SocketUnavailable | None] | None
                                                    ) -> unit_lookup.SocketUnavailable | None:
                                assert finish_write is not None

                                def finish() -> unit_lookup.SocketUnavailable | None:
                                    expire_with_lock()
                                    return finish_write()

                                return mark_write(claim, receipt, start_write, finish_write=finish)

                            def expire_during_frame(connection: socket.socket, data: bytes | bytearray,
                                                    flags: int = 0) -> None:
                                sendall(connection, data, flags)
                                if fault in ("director-prefix-deadline", "director-cleanup-busy") and (
                                        data.startswith(b"{") and not data.endswith(b"\n")):
                                    expire_with_lock()
                                if final_started and data == b"}\n":
                                    expire_with_lock()
                                    raise TimeoutError("fixture timeout in the final write")

                            def release_at_deadline() -> None:
                                with (mock.patch.object(time, "monotonic", new=monotonic),
                                      mock.patch.object(socket.socket, "sendall", new=expire_during_frame),
                                      mock.patch.object(send, "run", side_effect=partial(launch, fault=fault)),
                                      mock.patch.object(send, "mark_direct_relay_write", new=(
                                          expire_before_final if fault == "director-before-final-busy" else mark_write)),
                                      operation_deadline.within(deadline)):
                                    first = release()
                                self.assertEqual(first.outcome, "kept", first.detail)
                                self.assertIn(detail, first.detail)
                                if holder is not None:
                                    with file_lock.exclusive(send.STATE / ".lock", wait=False) as acquired:
                                        self.assertIs(acquired, file_lock.LockResult.BUSY)
                                    assert holder.stdin is not None
                                    holder.stdin.close()

                            if fault != "director-cleanup-busy":
                                release_at_deadline()
                            else:
                                assert holder is not None and holder.stdin is not None
                                stop_in_child(release_at_deadline, holder.stdin, "close", when="before")
                        self.assertTrue(review_hold.has_producer_batch(key))
                        reservation = review_hold.reserved_batch(key)
                        assert isinstance(reservation, review_hold.ReservedMessageBatch)
                        claims = send.pending_deliveries(send.read_key_states()[reservation.receipt])
                        if final_started or fault == "director-before-final-busy":
                            pending, = claims.values()
                            assert "postmaster" in pending
                            self.assertEqual(pending["postmaster"]["stage"], "relay-unconfirmed")
                            if fault != "director-final-deadline":
                                owner = pending["postmaster"]
                                self.assertEqual(owner["owner_pid"], os.getpid())
                                observed = process_start.process_start(os.getpid())
                                assert isinstance(observed, process_start.Started)
                                self.assertEqual(observed.start, owner["owner_start"])
                        elif fault == "director-cleanup-busy":
                            pending, = claims.values()
                            assert "postmaster" in pending
                            self.assertEqual(pending["postmaster"]["stage"], "direct-relay-ready")
                        else:
                            self.assertEqual(claims, {})
                    self.assertEqual(send.read_queue(queue), [])
                    if fault == "director-dead-ready-offline":
                        (self.root / "sessions" / f"{recipient}.json").unlink()
                        read_start = process_start.process_start

                        def process_started(pid: int) -> process_start.ProcessStart:
                            return process_start.Gone() if pid == generation.pid else read_start(pid)

                        with (mock.patch.object(process_start, "process_start", new=process_started),
                              mock.patch.object(review_hold, "start_kept_delivery"),
                              mock.patch.object(send, "run") as offline_relay):
                            retried = release()
                            self.assertEqual(retried.outcome, "queued", retried.detail)
                            self.assertEqual(release().outcome, "skipped")
                        offline_relay.assert_not_called()
                        mailbox = send.staff_queue_key(row.id)
                        entry, = send.read_queue(send.queue_path(mailbox))
                        self.assertEqual(entry["to"], mailbox)
                        self.assertEqual(entry["key"], reservation.receipt)
                        self.assertEqual(entry["text"].count(body), 1)
                        self.assertEqual(accepted, [])
                        return
                    if final_started:
                        self.assertEqual(release().outcome, "pending")
                    else:
                        self.assertEqual(accepted, [])
                        retried = release()
                        self.assertEqual(retried.outcome, "sent", retried.detail)
                        self.assertEqual(release().outcome, "skipped")
                delivered, = accepted
                self.assertEqual(delivered.count(body.encode()), 1)
                self.assertEqual(send.read_queue(queue), [])
                return
            if stopped:
                with mock.patch.object(send, "run", side_effect=launch):
                    if fault == "exit-dead-ready-offline":
                        options = local_options(["--to", recipient, "--recipient-kind", "unit", "--key", fault,
                            "--once-per-key", "--from", "fixture", "--text", "Continue where you stopped."])
                        stop_in_child(lambda: send.send(options), send, "mark_direct_relay_write", when="before")
                        pending, = send.pending_deliveries(send.read_key_states()[fault]).values()
                        assert "postmaster" in pending
                        self.assertEqual(pending["postmaster"]["stage"], "direct-relay-ready")
                        (self.root / "sessions" / f"{recipient}.json").unlink()
                        self.assertEqual(send.send(options).outcome, "pending", detail)
                        self.assertEqual(send.read_queue(queue), [])
                        self.assertEqual(accepted, [])
                        return
                    if batch_fault:
                        with mock.patch.object(sessions, "transcript_locations",
                                               side_effect=transcript_locations):
                            checkpoint = "mark_direct_relay_write" if fault == "exit-before-batch-write" else "read_relay"
                            stop_in_child(lambda: send.send(options), send, checkpoint, when="before")
                            if delayed_receipt:
                                transcript.unlink()
                                unconfirmed = send.release_producer_batch(batch_key)
                                self.assertEqual(unconfirmed.outcome, "pending")
                                self.assertEqual(review_hold.reserved_batch(batch_key), options.producer_release)
                                record, = inbox.read_text(encoding="utf-8").splitlines()
                                self.assertIn(f"Notice for {fault}", record)
                                _ = transcript.write_text(record + "\n", encoding="utf-8")
                                self.assertEqual(send.release_producer_batch(batch_key), send.Result("skipped", send.ONCE_ACCEPTED))
                                _ = review_hold.keep_producer_message(batch_key,
                                    review_hold.ReviewMessage("fixture", send.now().timestamp(),
                                                              "URGENT: A later group."), urgent=True)
                                result = send.release_producer_batch(batch_key)
                                self.assertEqual(result.outcome, "sent", result.detail)
                                self.assertEqual(len(accepted), 1)
                                self.assertIn(b"A later group.", accepted[0])
                                self.assertEqual(send.read_queue(queue), [])
                                return
                            retried = send.send(options)
                            self.assertEqual(retried.outcome, "sent" if fault == "exit-before-batch-write" else "skipped",
                                             retried.detail)
                            self.assertEqual(send.send(options), send.Result("skipped", send.ONCE_ACCEPTED))
                        record, = transcript.read_text(encoding="utf-8").splitlines()
                        self.assertIn(f"Notice for {fault}", record)
                        self.assertEqual(send.read_queue(queue), [])
                        return
                    if fault == "exit-after-final-write-marker":
                        stop_in_child(lambda: send.send(options), send, "mark_direct_relay_write")
                        self.assertEqual(send.send(options).outcome, "kept")
                        self.assertEqual(send.send(options).outcome, "skipped")
                        entry, = send.read_queue(queue)
                        self.assertEqual(entry["text"], f"Notice for {fault}")
                        self.assertEqual(accepted, [])
                        return
                    stop_in_child(lambda: send.send(options), socket.socket, "sendall", argument=1,
                                  when="before" if fault == "exit-before-write" else "after",
                                  matches=lambda data: isinstance(data, bytearray))
                    self.assertEqual(send.send(options).outcome, "sent", detail)
                    self.assertEqual(send.send(options), send.Result("skipped", send.ONCE_ACCEPTED))
                self.assertEqual(len(accepted), 1)
                self.assertEqual(send.read_queue(queue), [])
                return
            with ExitStack() as faults:
                _ = faults.enter_context(mock.patch.object(send, "run", side_effect=partial(launch, fault=fault)))
                if fault == "setup":
                    _ = faults.enter_context(mock.patch.object(send, "_relay_proxy_directory",
                                                              side_effect=OSError("fixture proxy setup error")))
                if fault == "connect":
                    _ = faults.enter_context(mock.patch.object(socket.socket, "connect",
                                                              side_effect=OSError(errno.EACCES, detail)))
                if fault == "submit":
                    _ = faults.enter_context(mock.patch.object(ThreadPoolExecutor, "submit",
                                                              side_effect=RuntimeError(detail)))
                if fault == "accept":
                    _ = faults.enter_context(mock.patch.object(socket.socket, "accept", new=fail_proxy_accept))
                if fault == "proxy":
                    _ = faults.enter_context(mock.patch.object(send, "_matched_relay_payload",
                                                              side_effect=OSError("fixture proxy error")))
                if zero_write or fault in ("write", "write-timeout", "prefix-write"):
                    _ = faults.enter_context(mock.patch.object(socket.socket, "sendall", new=interrupt_recipient_write))
                if reviewed_zero_write or worker_notice:
                    # Exercise recovery for claims that predate the queue handoff.
                    _ = faults.enter_context(mock.patch.object(send, "_can_keep_transport", return_value=False))
                if reviewed_zero_write:
                    with redirect_stdout(io.StringIO()) as output:
                        code = registered_main(["--here", *arguments])
                    self.check_console_alert_after_zero_write(recipient, fault, code, output.getvalue())
                    self.assertEqual(code, 5)
                    expected = f"cannot forward through the checked socket: {detail}; delivery unconfirmed"
                    self.assertEqual(output.getvalue(), f"PENDING: {expected}\n")
                    self.assertEqual(send.read_queue(queue), [])
                    with mock.patch.object(send, "run") as blocked:
                        self.assertIsInstance(send.send(options), send.UncertainRelayDelivery)
                    blocked.assert_not_called()
                    return
                first = send.send(options)
            self.assertIn(detail, first.detail)
            if worker_notice:
                self.assertIsInstance(first, send.UncertainRelayDelivery)
                with send.key_states() as states:
                    marker, = send.pending_deliveries(states[notice_key]).values()
                    claim = marker.get("postmaster")
                    assert claim is not None and claim["stage"] == "relay-unconfirmed"
                    assert "transcript_receipt" in claim
                    self.assertIn("body_sha256", claim["transcript_receipt"])
                    self.assertIn("sent_at", claim["transcript_receipt"])
                    if fault.startswith("legacy-"):
                        del claim["transcript_receipt"]
                with (mock.patch.object(sessions, "transcript_locations", side_effect=transcript_locations),
                      mock.patch.object(send, "run") as blocked,
                      mock.patch.object(review_hold, "pause_lock", side_effect=AssertionError("conversation lock wait"))):
                    self.assertEqual(send.send(options).outcome, "skipped")
                    self.assertEqual(send.send(options).outcome, "skipped")
                blocked.assert_not_called()
                self.assertEqual(len(accepted), 1)
                self.assertEqual(send.read_queue(queue), [])
                marker, = send.pending_deliveries(send.read_key_states()[notice_key]).values()
                assert "postmaster" in marker
                self.assertEqual(marker["postmaster"]["stage"], "resolved")
                return
            initial_writes = 1 if review_rejection or fault in ("confirmed-timeout", "forwarded-timeout") else 0
            self.assertEqual(len(accepted), initial_writes)
            if fault == "confirmed-timeout":
                self.assertEqual(first.outcome, "sent")
                self.assertEqual(send.read_queue(queue), [])
                with mock.patch.object(send, "run") as blocked:
                    self.assertEqual(send.send(options).outcome, "skipped")
                blocked.assert_not_called()
                return
            if fault in ("setup", "submit"):
                with listener.accept()[0] as closed:
                    closed.settimeout(3)
                    self.assertEqual(closed.recv(1), b"")
            if not review_rejection and fault != "exit":
                self.assertEqual(first.outcome, "kept", first.detail)
                entry, = send.read_queue(queue)
                self.assertEqual(entry["key"], None if unkeyed else fault)
                self.assertIn(f"Notice for {fault}", send.pending(address))
                self.assertEqual(send.pending(address), "")
                return
            self.assertNotIsInstance(first, send.UncertainRelayDelivery)
            if fault == "exit":
                self.assertIsInstance(first, send.RecordedDeliveryAcceptance)
            elif not review_rejection:
                self.assertIsInstance(first, send.RecipientNotReached)
            retry_at = send.now()
            if fault == "exit":
                self.assertEqual(first.outcome, "queued")
                entry, = send.read_queue(queue)
                self.assertEqual(entry.get("key"), fault)
                retry_at += timedelta(minutes=31)
                with mock.patch.object(send, "now", return_value=retry_at):
                    self.assertEqual(send.send(options), send.QueuedHandoff("skipped", "one copy waits"))
                self.assertEqual(send.pending(address).count("Notice for exit"), 1)
            else:
                self.assertEqual(first.outcome, "failed")
                self.assertEqual(self.claims(fault), {})
            with (mock.patch.object(send, "run", side_effect=launch) as launched,
                  mock.patch.object(send, "now", return_value=retry_at)):
                self.assertEqual(send.send(options).outcome, "sent")
                self.assertEqual(send.send(options).outcome, "skipped")
            launched.assert_called_once()
            self.assertEqual(len(accepted), initial_writes + 1)
            self.assertEqual(send.read_queue(queue), [])

    def check_console_alert_after_zero_write(self, recipient: str, key: str, code: int, output: str) -> None:
        from scripts.review_links import change_page

        status = change_page.DeliveryStatus(self.root)
        path = self.root / "fixture-alert.json"
        alert: change_page.PendingDeliveryAlert = {
            "recipient": self.staff_rows[recipient].id, "key": key, "message": f"Notice for {key}"}
        fields: change_page.StoredDeliveryCloseout = {
            "review_list": str(self.root / "fixture.md"), "row": "C1", "messages": [], "pending_alerts": [alert]}
        status.write_closeout(path, fields)
        result = subprocess.CompletedProcess([], code, output, "")
        with mock.patch.object(subprocess, "run", return_value=result) as run:
            status.send_pending_alerts(path)
        run.assert_called_once()
        saved = cast(change_page.StoredDeliveryCloseout, json.loads(path.read_text(encoding="utf-8")))
        self.assertEqual(saved.get("pending_alerts"), [alert])
        self.assertTrue(status.has_deferred_alerts())

    def claims(self, key: str) -> dict[str, str]:
        states = cast(send.KeyStates, json.loads((self.root / "keys.json").read_text()))
        return states.get(key, {"last": {}})["last"]

    def assert_older_send_preserves_newer_queue(self, older_result: send.Result, *, restart: bool) -> None:
        self.session("recipient", "Recipient")
        member = self.staff_rows["recipient"]
        started = send.now()
        other = send.StableRecipient("staff:other")
        paths = [send.queue_path("session-recipient"), send.queue_path("session-previous")]
        for address in ("session:recipient", "session:previous"):
            for key, body in (("notice", "Other recipient"), ("unrelated", "Unrelated key"), (None, "Unkeyed body")):
                send.enqueue(send.Message(address, "Sender", "", body, key), "unavailable", started, recipient=other)
        preserved = {path: send.read_queue(path) for path in paths}
        options = local_options(["--to", "recipient", "--from", "Sender", "--key", "notice",
                                 "--repeat-minutes", "0", "--text", "Older body"])
        destination = "session:after" if restart else "session:recipient"

        def overlap(message: send.Message, timeout: float) -> send.Result:
            del message, timeout
            if restart:
                self.session("after", "After")
                self.staff_rows = {"recipient": replace(member, current_session=staff.StaffId("after"))}
            # A newer admitted message reaches the queue before this relay completes.
            send.enqueue(send.Message(destination, "Sender", "Newer body", "Newer body", "notice"),
                         "Newer delivery failed.", started, recipient=send.StableRecipient("staff:recipient"),
                         order=send.QueueOrder(200))
            return older_result

        with (mock.patch.object(send, "now", return_value=started),
              mock.patch.object(send, "new_queue_order", return_value=send.QueueOrder(100)),
              mock.patch.object(send, "relay", side_effect=overlap)):
            self.assertEqual(send.send(options).outcome, older_result.outcome)
        queued = [entry for path in (self.root / "queue").glob("*.jsonl") for entry in send.read_queue(path)
                  if entry.get("stable_recipient") == "staff:recipient" and entry["key"] == "notice"]
        self.assertEqual([entry["text"] for entry in queued], ["Newer body"])
        self.assertEqual(queued[0].get("send_order"), 200)
        for path in paths:
            self.assertEqual([entry for entry in send.read_queue(path) if entry.get("stable_recipient") == other.value],
                             preserved[path])
        delivered = send.pending(destination)
        self.assertEqual(delivered.count("Newer body"), 1)
        self.assertNotIn("Older body", delivered)
        self.assertEqual(send.pending(destination), "")
        for path in paths:
            self.assertEqual(send.read_queue(path), preserved[path])

    @staticmethod
    def emergency(*extra: str) -> list[str]:
        return registered_arguments(["--here", "--to", "user", "--from", "hana", "--summary", "GitHub credentials are cold", "--need", "blocked",
                "--clears-when", "true", "--action", "Run github-warmup on natedev", "--text", "The push waits.", *extra])

    def emergency_at(self, at: datetime, *extra: str) -> send.Result:
        with mock.patch.object(send, "now", return_value=at):
            return send.send(send.parse(self.emergency(*extra)))
    # --- --clears-when and clear-check ---

    def emergencies(self) -> list[send.Emergency]:
        with send.locked():
            return send.read_emergencies()

    def keyed(self, key: str) -> bool:
        with send.key_states() as states:
            return key in states

    def clear_check(self, at: datetime | None = None, timeout: float = 0) -> tuple[int, list[str]]:
        with mock.patch.object(send, "now", return_value=at or send.now()):
            return send.clear_check(timeout or send.check_timeout())

    def record(self, check: str, key: str = "github-cold", host: str = "", sent: datetime | None = None) -> None:
        at = sent or send.now()
        send.record_emergency(send.Emergency(key=key, sender="hana", check=check, machine=host or send.machine(),
                                             sent=at.isoformat(), expires=(at + send.emergency_lifetime()).isoformat()))

    def relay_record(self, pid: int, name: str, *, stale: bool = False) -> str:
        write_relay_record(send.STATE, pid, name)
        path = self.root / "cc-socks" / f"{pid}.sock"
        if stale:
            path.parent.mkdir(exist_ok=True)
            with socket.socket(socket.AF_UNIX) as listener:
                listener.bind(str(path))
        return f"uds:{path}"

    def socket_queue(self, address: str, *entries: tuple[datetime, str], name: str = "",
                     conversation: str = "") -> Path:
        path = send.queue_path(address)
        path.parent.mkdir(exist_ok=True)
        values = [{"time": at.isoformat(), "from": "survey", "to": address, "key": None,
                   "summary": "reply", "text": text, "reason": "gone", "to_name": name,
                   **({"stable_recipient": f"session:{conversation}"} if conversation else {})}
                  for at, text in entries]
        _ = path.write_text("".join(json.dumps(value) + "\n" for value in values))
        return path

    def keep_while_busy(self, member: staff.StaffRow, text: str, *extra: str) -> tuple[send.Result, list[staff.StaffId]]:
        """Send while another holder keeps the conversation lock; return the result and the delivery starts."""
        held = Event()
        free = Event()
        starts: list[staff.StaffId] = []

        def hold() -> None:
            with review_hold.pause_lock(member.id):
                held.set()
                _ = free.wait(TEST_HANG_GUARD_SECS)

        with mock.patch.object(review_hold, "start_kept_delivery", side_effect=starts.append):
            with ThreadPoolExecutor(1) as pool:
                holder = pool.submit(hold)
                self.assertTrue(held.wait(TEST_HANG_GUARD_SECS))
                busy = send.send(local_options(["--to", member.name, "--from", "fixture", "--text", text,
                                                "--timeout", "0.2", *extra]))
                self.assertEqual(starts, [member.id])
                free.set()
                holder.result()
        return busy, starts

    def kept_entries(self, member: staff.StaffRow) -> list[send.QueuedMessage]:
        owner = send.staff_queue_key(member.id)
        return [row.message for path in sorted(send.queue_path(owner).parent.glob("*.jsonl"))
                for row in send._read_queue_rows(path)  # pyright: ignore[reportPrivateUsage]
                if isinstance(row, send.ReadableQueueRow) and row.message.get("stable_recipient") == owner]

    def crash_at_the_removal(self, member: staff.StaffRow) -> None:
        """Run deliver-kept and stop it after the send, before it removes the entry."""
        with (mock.patch.object(send, "_rewrite_queue", side_effect=RuntimeError("crash")),
              mock.patch.object(review_hold, "start_kept_delivery")):
            with self.assertRaises(RuntimeError):
                _ = send.deliver_kept(member.id)
        self.assertEqual(len(self.relayed), 1)
        self.assertEqual(len(self.kept_entries(member)), 1)

    def failed_kept_receipt(self, member: staff.StaffRow) -> str:
        owner = send.staff_queue_key(member.id)
        at = send.now()
        message = send.Message(member.name, "fixture", "", "Saved report.", None)
        send.enqueue(message, "busy", at, recipient=send.StableRecipient(owner), kept_after_busy=True)
        _, entries, receipt = send.claim_kept(member)
        self.assertEqual(len(entries), 1)
        failed = send.ResolvedPostmaster(stage="resolved", outcome="failed", entry_id="old",
                                         owner_pid=1, owner_start="1")
        attempt = send.PendingDelivery(started=at.isoformat(), limit_seconds=40, once_per_key=True,
                                       relay_failed=True, relay_tries=4, postmaster=failed)
        with send.key_states() as states:
            states[receipt] = {"last": {owner: at.isoformat()}, "pending": {owner: attempt}}
        return receipt

    def closed_codex_row(self, status: str = "closed") -> roster.RosterEntry:
        daemon = daemon_session_row(self.daemon_owner(), "thread-one", "worker")
        return replace(daemon, role="worker", status=status, reach=roster.CannotReceiveMessages(status),
                       daemon=roster.NotDaemonSession())

    def template_notice_holder(self) -> staff.StaffRow:
        holder = duty_holder_fixture(staff.Duty.TEMPLATE_FIX_NOTICES, "template notice holder")
        _ = self.enterContext(mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((holder,))))
        return holder

    def mac_locked_main(self, sender: str = "hana", *extra: str,
                        clears_when: str = "true") -> tuple[int, str, mock.MagicMock]:
        arguments = ["--to", "user", "--text-id", "mac.locked", "--value", f"sender={sender}",
                     "--value", "waiting=One unit's phase waits for 2 shots", "--clears-when", clears_when, *extra]
        with (mock.patch.object(send, "send", return_value=send.Result("sent", "to the user")) as sent,
              redirect_stdout(output := io.StringIO()), redirect_stderr(io.StringIO())):
            code = send.main(arguments)
        return code, output.getvalue(), sent

    def mac_in_use(self) -> tuple[Path, Path, Path]:
        """Give the Mac state folder, mac_test.conf and build_targets.conf of a Mac in use."""
        state = self.root / "mac-state"
        state.mkdir(exist_ok=True)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"MAC_TEST_STATE_DIR": str(state)})))
        mac_test_conf, build_targets_conf = self.root / "config/mac_test.conf", self.root / "config/build_targets.conf"
        _ = write_config_fixture(mac_test_conf)
        _ = write_config_fixture(build_targets_conf, "enabled.mac=on\n")
        (state / "block.json").unlink(missing_ok=True)
        return state, mac_test_conf, build_targets_conf

    def write_mac_block(self, state: Path, holder: str) -> None:
        from scripts.mac_test import mac_test

        since = datetime.fromtimestamp(1000, timezone.utc)
        block = mac_test.block_record(mac_test.ActiveMacBlock(
            holder, "nate closes the Mac", since, since + timedelta(hours=1), mac_test.HolderQueue(holder),
            mac_test.NO_SHOWRUNNER, "off_before", mac_test.FREE_MESSAGE_NOT_NEEDED))
        _ = (state / "block.json").write_text(json.dumps(block))

    def assert_mac_locked_sent(self, sender: str = "hana", *extra: str) -> None:
        code, output, sent = self.mac_locked_main(sender, *extra)
        self.assertEqual(code, 0)
        self.assertIn("SENT: to the user", output)
        sent.assert_called_once()

    def assert_mac_locked_not_sent(self, sender: str = "hana") -> None:
        code, output, sent = self.mac_locked_main(sender)
        self.assertEqual(code, 0)
        self.assertIn("SKIPPED: the Mac is off on purpose", output)
        sent.assert_not_called()

    def writer_session(self, *, named: bool = True) -> None:
        record = {"sessionId": "writer-id", "name": "Build writer" if named else ""}
        _ = (self.root / "sessions/123.json").write_text(json.dumps(record))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CLAUDE_PID": "123"})))

    def user_arguments(self, *extra: str) -> list[str]:
        return ["--to", "user", "--summary", "Build stopped", "--action", "Choose in natedev terminal.",
                "--text", "Choose whether to retry.", *extra]

    def failure_marker(self) -> Path:
        return self.root / "notify/failed/writer-id.json"

    def auto_mode_arguments(self, *extra: str, commands: tuple[str, ...] = ("assign.sh --role implement --to modules-impl",
                            "review.sh --to modules-test"), **changed: str) -> list[str]:
        values = {"session": "modules", "machine": "natedev", "waits": "The P542 build waits for them"} | changed
        return ["--to", "user", "--text-id", "auto_mode.refused",
                *(item for key, value in values.items() for item in ("--value", f"{key}={value}")),
                *(item for command in commands for item in ("--value", f"command={command}")), *extra]

    def needs_go_arguments(self, *extra: str, **changed: str) -> list[str]:
        values = {"session": "trunk", "item": "412"} | changed
        return ["--to", "user", "--text-id", "session.needs_go",
                *(item for key, value in values.items() for item in ("--value", f"{key}={value}")), *extra]

    def needs_go_item(self) -> list_records.ListItem:
        keeper = staff.StaffId("01a00000-0000-7000-8000-0000000000f4")
        self.staff_rows[keeper] = staff.StaffRow(keeper, "producer", "morty", staff.StaffRoot(), current_session=keeper)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.root / "showrunner")})))
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "console.conf", f"page.list.owner={keeper}\n")
        return the_list.add(keeper, "Check the phase files", owner=list_records.UnassignedOwner.NATE, source="morty",
                            changes={}, number=412)

    def add_needs_go_ask(self, item: list_records.ListItem, *, what: str = "remove arrange_jacks/ from phases/130/files; 140 owns it",
                         kind: list_records.AskKind = list_records.AskKind.GO, target: str = "recipient") -> list_records.Ask:
        return the_list.add_ask(item.producer, item.id, kind=kind, target=staff.StaffId(target), what=what,
                                why="The phases share a folder.", config=False, requester=item.producer, source="morty")

    def go_channel(self, post: pushover.Post) -> Callable[[list[str], str, float], tuple[int, str, str]]:
        """Run the same Pushover entry point as the sender subprocess."""
        def channel(command: list[str], _text: str, _timeout: float) -> tuple[int, str, str]:
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                status = pushover.send(command[2:], self.root / "no-push-keys", post)
            return status, output.getvalue(), errors.getvalue()
        return channel

    def paid_credits_arguments(self, *extra: str) -> list[str]:
        values = {"account": "codex2", "machine": "natedev", "credits": "25,345", "refill": "Tue 10-27 02:33 EDT",
                  "next_reset": "Sat 10-24 16:40 EDT"}
        return ["--to", "user", "--text-id", "quota.paid_credits",
                *(item for key, value in values.items() for item in ("--value", f"{key}={value}")), *extra]
