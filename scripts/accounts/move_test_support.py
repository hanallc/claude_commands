"""Fake stop-and-resume boundaries for account move callers, and one made-up world for whole moves."""
from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import sys
import tempfile
from collections.abc import Callable, Collection, Generator, Mapping
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from types import MappingProxyType
from typing import Literal, Self, cast, override
from unittest.mock import patch
from scripts.accounts import move_faults, moves, refusal_watch
from scripts.agents import restart, stop_resume
from scripts.agents.stop_results import ClaudeStartState
from scripts.herdr import herdr, pane_reader, worker_panes
from scripts.lib.fsync_test_support import fsync_skipped
from scripts.message import send
from scripts.production import showrunners, staff, unit_lookup
from scripts.review_links import accounts_page

# A move imports these on first use. The world imports them with the test module, so a test times only its move.
_MOVE_MODULES = (refusal_watch, restart, worker_panes, send, showrunners, unit_lookup, accounts_page)


_NO_SOURCES: Mapping[str, str] = MappingProxyType({})
_FIXTURE_REFRESH_EXPIRY = datetime(2100, 1, 1, tzinfo=timezone.utc)


def write_claude_move_credentials(directory: Path, *, expires_at: datetime = _FIXTURE_REFRESH_EXPIRY) -> None:
    """Write synthetic sign-in evidence in a fixture account directory."""
    _ = (directory / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
        "refreshToken": "fixture", "refreshTokenExpiresAt": int(expires_at.timestamp() * 1000),
    }}))


@dataclass(frozen=True)
class MoveCall:
    session_id: str
    target: str
    why: str


@dataclass
class FakeSessionMoves:
    moved: Callable[[MoveCall], None] = lambda _call: None
    calls: list[MoveCall] = field(default_factory=list)
    failures: dict[str, str] = field(default_factory=dict)

    batches: list[list[str]] = field(default_factory=list)
    sources: list[dict[str, str]] = field(default_factory=list)

    def __call__(self, sessions: list[str], target: str, *, why: str, cause: moves.MoveCause = "by hand",
                 source_accounts: Mapping[str, str] = _NO_SOURCES, batch_id: str = "",
                 intent: moves.FollowGroupAccount | moves.ExplicitMoveTarget =
                 moves.ExplicitMoveTarget.REQUESTED_ACCOUNT,
                 staff_members: Collection[staff.StaffId] = (), user_command: bool = False) -> list[stop_resume.MoveResult]:
        del cause, batch_id, staff_members, user_command
        self.sources.append(dict(source_accounts))
        self.batches.append(list(sessions))
        return [stop_resume.ClaudeUp(session, "w1:p1", target, start_state=ClaudeStartState.ALREADY_RUNNING)
                if isinstance(intent, moves.FollowGroupAccount) and source_accounts.get(session) == target
                else self.move(session, target, why=why) for session in sessions]

    def move(self, session: str, target: str, *, why: str) -> stop_resume.ClaudeUp | stop_resume.StopFailed:
        call = MoveCall(session, target, why)
        self.calls.append(call)
        if session in self.failures:
            return stop_resume.StopFailed(session, self.failures[session])
        self.moved(call)
        return stop_resume.ClaudeUp(session, "w1:p1", target)


# List 2960: one made-up world for a whole account move. The real refusal watch, session registry
# reader, group move, move batch record and Moves list run. Only the process edge is fake, and
# MoveWorld._build patches all of it in one place.
WORLD_START = datetime(2026, 12, 16, 6, 0, tzinfo=timezone.utc)
WEEKLY_LIMIT_TEXT = "You've hit your weekly limit · resets Dec 21, 12am (America/New_York)"


def make_claude_account(notes: Path, label: str, login: str) -> None:
    """Make a numbered Claude account folder with its login, sign-in evidence and note."""
    from scripts.accounts import accounts
    from scripts.whoami.note_file import note_name
    if errors := accounts.setup(label):
        raise AssertionError(errors)
    _ = (accounts.account_dir(label) / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": login}}))
    write_claude_move_credentials(accounts.account_dir(label))
    _ = (notes / note_name(label)).write_text(f"---\nlogin: {login}\n---\n")


@contextmanager
def world_home(zone: str, login: str) -> Generator[Path]:
    """Make a temporary natedev home with its configuration, folders and login; quiet its output."""
    from scripts.accounts import role_map
    from scripts.accounts.home_test_support import scratch_account_home
    from scripts.agents import pane_record, unit_staff_test_support
    from scripts.agents.test_support import write_machine_config
    from scripts.lint.memory_test_support import copy_config_file_fixture, write_config_fixture
    from scripts.whoami import run_out
    with ExitStack() as stack:
        _ = stack.enter_context(redirect_stdout(io.StringIO()))
        _ = stack.enter_context(redirect_stderr(io.StringIO()))
        home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        _ = stack.enter_context(patch.object(pane_record, "RECORD_DIR", home / "herdr-panes"))
        _ = stack.enter_context(scratch_account_home(home, {
            "PATH": os.defpath, "AGENT_NOTES_DIR": str(home / "notes"),
            "SHUTDOWN_STATE_DIR": str(home / "shutdown"), "XDG_STATE_HOME": str(home / "state"),
            "NOTIFIER_SESSIONS_DIR": str(home / "sessions"), "USER_ZONE": zone,
        }, clear=True))
        configuration = Path(os.environ["CONF_DIR"])
        _ = write_config_fixture(configuration / "agent_notes.conf",
                                 "watchdog.dispatch_seconds=5\nwatchdog.recovery_seconds=240\n"
                                 + "watchdog.pass_dispatch_seconds=30\nwatchdog.result_seconds=300\n")
        write_machine_config(configuration)
        for name in ("send", "postmaster", "codex_daemon", "shutdown", "notify"):
            _ = copy_config_file_fixture(Path(__file__).resolve().parents[2] / "config" / f"{name}.conf",
                                         configuration / f"{name}.conf")
        for folder in ("notes", ".claude", "sessions", "notifier"):
            (home / folder).mkdir()
        _ = (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": login}}))
        _ = stack.enter_context(unit_staff_test_support.isolated_parents())
        _ = stack.enter_context(patch.object(socket, "gethostname", return_value="natedev"))
        _ = stack.enter_context(patch.object(role_map, "is_role_map_host", return_value=True))
        _ = stack.enter_context(patch.object(run_out, "READINGS_LOG", home / "pace.jsonl"))
        yield home


class WorldTime(datetime):
    """One clock for the watch, the move batch and the account readings."""

    at: datetime = WORLD_START

    @classmethod
    @override
    def now(cls, tz: tzinfo | None = None) -> Self:
        return cls.fromtimestamp(cls.at.timestamp(), tz or timezone.utc)


@dataclass
class WorldSession:
    name: str
    session_id: str
    kind: Literal["unit", "showrunner"]
    account: str
    pid: int
    launched: datetime
    stops: bool = True
    starts: bool = True

    @property
    def proc_start(self) -> str:
        return f"world-{self.pid}"

    @property
    def running(self) -> bool:
        """A stopped session keeps pid 0 until a start gives it a new process."""
        return self.pid != 0


class MoveWorld(ExitStack):
    """Made-up accounts and sessions in a temporary home; no real session or account changes."""

    def __init__(self, start: datetime = WORLD_START) -> None:
        super().__init__()
        self.start: datetime = start
        self.home: Path = Path()
        self.sessions: dict[str, WorldSession] = {}
        self.workers: list[staff.StaffRow] = []
        self.openings: dict[str, str] = {}
        self.logins: dict[str, str] = {}
        self._next_pid: int = 40_000
        self._snapshot: staff.StaffSnapshot = staff.StaffSnapshot(())

    @override
    def __enter__(self) -> Self:
        _ = super().__enter__()
        try:
            self._build()
        except BaseException:
            _ = self.__exit__(*sys.exc_info())
            raise
        return self

    # The world: home, configuration, clock and the process edge.
    def _build(self) -> None:
        from scripts.accounts import accounts, role_map
        from scripts.agents import pane_record
        from scripts.message import session_records, sessions as status_sessions
        from scripts.whoami import account

        self.home = self.enter_context(world_home("Asia/Ho_Chi_Minh", "home@example.invalid"))
        _ = self.enter_context(fsync_skipped())
        (self.home / ".claude/projects/world").mkdir(parents=True)
        WorldTime.at = self.start
        for module in self._clocked_modules():
            _ = self.enter_context(patch.object(module, "datetime", WorldTime))
        # The process edge: a made-up pid table stands in for processes and sockets, and the per-member signal and start.
        for module in (session_records, status_sessions):
            _ = self.enter_context(patch.object(module, "process_start", side_effect=self._process_start))
            _ = self.enter_context(patch.object(module, "running_session", side_effect=self._running))
            _ = self.enter_context(patch.object(module, "messaging_socket_exists", side_effect=self._running))
        _ = self.enter_context(patch.object(account, "process_config_dir", side_effect=self._config_dir))
        _ = self.enter_context(patch.object(accounts, "session_started_at", side_effect=self._started_at))
        _ = self.enter_context(patch.object(pane_reader, "run_program", side_effect=self._herdr))
        # The world has no Herdr panes to prove a unit restart from, so it grants that proof, as test_stop_move does.
        _ = self.enter_context(patch.object(stop_resume, "_unit_restart_refusals", return_value={}))
        _ = self.enter_context(patch.object(pane_reader, "native_process", side_effect=self._native_process))
        _ = self.enter_context(patch.object(herdr, "check_native_target", side_effect=self._native_target))
        _ = self.enter_context(patch.object(stop_resume, "_signal_process", side_effect=self.signal))
        _ = self.enter_context(patch.object(stop_resume, "_resume_move", side_effect=self._resume))
        _ = self.enter_context(patch.object(stop_resume, "_send_move_push"))
        _ = self.enter_context(patch.object(move_faults, "send", return_value=True))
        _ = self.enter_context(patch.object(move_faults, "receiver", return_value=""))
        _ = self.enter_context(patch.object(pane_record, "read_strict", return_value={}))
        _ = self.enter_context(patch.object(staff, "local_snapshot", side_effect=self._staff))
        _ = self.enter_context(patch.object(staff, "snapshot", side_effect=self._staff))
        _ = self.enter_context(patch.object(staff, "initial_snapshot", side_effect=self._staff))
        for name in ("run", "Popen"):
            _ = self.enter_context(patch.object(subprocess, name, side_effect=AssertionError("the world runs no process")))
        _ = self.enter_context(patch.object(os, "kill", side_effect=self._kill))
        _ = self.enter_context(patch.object(role_map, "ssh_role_map", side_effect=AssertionError("the world uses no ssh")))
        for name in ("create_connection", "getaddrinfo"):
            _ = self.enter_context(patch.object(socket, name, side_effect=AssertionError("the world uses no network")))

    @staticmethod
    def _clocked_modules() -> tuple[object, ...]:
        from scripts.accounts import accounts, refusal_watch
        return (accounts, refusal_watch, moves, stop_resume)

    # Builders.
    def account(self, label: str, login: str, *, weekly_left: float = 80, weekly_reset_days: float = 3) -> None:
        make_claude_account(self.home / "notes", label, login)
        self.logins[label] = login
        self.reading(label, weekly_left, reset=WorldTime.at + timedelta(days=weekly_reset_days))

    def reading(self, label: str, weekly_left: float, *, reset: datetime, five_left: float = 80) -> None:
        from scripts.whoami import usage_store
        at = WorldTime.at.isoformat()
        saved = usage_store.load()
        saved[usage_store.key("Claude", self.logins[label])] = usage_store.StoredUsage(
            weekly=usage_store.StoredWindow(left=weekly_left, resets=reset.isoformat(), at=at),
            five_hour=usage_store.StoredWindow(left=five_left, resets=(WorldTime.at + timedelta(hours=3)).isoformat(),
                                               at=at))
        usage_store.write(saved)

    def groups(self, *, units: str, showrunners: str) -> None:
        from scripts.lib.groups_file_test_support import checked_groups_file
        path = checked_groups_file(self.home / ".local/state/accounts/groups.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({"units": units, "showrunners": showrunners}))

    def session(self, name: str, account_label: str, *, kind: Literal["unit", "showrunner"] = "unit",
                starting: bool = False) -> WorldSession:
        session = WorldSession(name, f"{name}-0000-4000-8000-world", kind, account_label, self._pid(),
                               WorldTime.at)
        self.sessions[session.session_id] = session
        self._write_record(session, starting=starting)
        return session

    def limit(self, account_label: str, text: str = WEEKLY_LIMIT_TEXT) -> None:
        """Write a refusal line, in the real form, to each live session on the account."""
        for session in self.on(account_label):
            path = self.home / ".claude/projects/world" / f"{session.session_id}.jsonl"
            line = {"type": "assistant", "isApiErrorMessage": True, "error": "rate_limit",
                    "uuid": f"refusal-{session.pid}", "sessionId": session.session_id,
                    "timestamp": WorldTime.at.isoformat().replace("+00:00", "Z"),
                    "message": {"model": "<synthetic>", "content": [{"type": "text", "text": text}]}}
            with path.open("a", encoding="utf-8") as transcript:
                _ = transcript.write(json.dumps(line) + "\n")

    def settle(self) -> None:
        """Write updatedAt in each starting record, as Claude does soon after a start."""
        for session in self.sessions.values():
            if not session.running:
                continue
            path = self.home / "sessions" / f"{session.pid}.json"
            record = cast(dict[str, object], json.loads(path.read_text()))
            if "updatedAt" not in record:
                stamp = int(WorldTime.at.timestamp() * 1000)
                record.update(updatedAt=stamp, statusUpdatedAt=stamp)
                _ = path.write_text(json.dumps(record))

    def read_processes(self, target: str) -> None:
        """Take the processes from the registry records, after another process moved sessions to this account."""
        live = {cast(str, record["sessionId"]): cast(int, record["pid"]) for record in (
            cast(dict[str, object], json.loads(path.read_text())) for path in (self.home / "sessions").glob("*.json"))}
        for session in self.sessions.values():
            pid = live.get(session.session_id, 0)
            if pid and pid != session.pid:
                session.account, session.launched = target, WorldTime.at
                self._next_pid = max(self._next_pid, pid)
            session.pid = pid

    def advance(self, seconds: float) -> None:
        WorldTime.at += timedelta(seconds=seconds)

    def on(self, account_label: str) -> list[WorldSession]:
        return [session for session in self.sessions.values() if session.account == account_label]

    # Actions and reads.
    def move_group(self, group: Literal["units", "showrunners"], target: str) -> object:
        """Move a group as the console or a next-move rule does, through the real group move."""
        from scripts.accounts import accounts
        return accounts.move_group(group, target, why="world move", initiator=moves.MoveInitiator.AUTOMATIC)

    def watch(self) -> list[str]:
        from scripts.accounts import refusal_watch
        return refusal_watch.run(WorldTime.at)

    def move_record(self) -> tuple[moves.MoveProgress, datetime | moves.MoveNotEnded]:
        """The one recorded move batch and its end mark, read as the Moves list reads it."""
        progress = moves.read_move_progress()
        if len(progress) != 1:
            raise AssertionError(f"expected one move batch, found {len(progress)}")
        return progress[0], moves.read_tracked_move(progress[0].batch_id).ended

    def moves_list(self) -> str:
        from zoneinfo import ZoneInfo
        from scripts.review_links import accounts_page
        return accounts_page.moves_board(moves.read_move_progress(), WorldTime.at, ZoneInfo("Asia/Ho_Chi_Minh"),
                                         shown_after_end=timedelta(hours=1))

    # The process edge.
    def _pid(self) -> int:
        self._next_pid += 1
        return self._next_pid

    def _write_record(self, session: WorldSession, *, starting: bool) -> None:
        """Write the registry record in the real form; a starting record has no updatedAt yet."""
        launched = int(session.launched.timestamp() * 1000)
        record: dict[str, object] = {
            "pid": session.pid, "sessionId": session.session_id, "cwd": str(self.home / "checkout"),
            "startedAt": launched, "procStart": session.proc_start, "version": "2.9.0", "peerProtocol": 1,
            "peerFeatures": [], "kind": "interactive", "entrypoint": "cli", "pidDomain": "host",
            "asksForConvertedSkills": None, "messagingSocketPath": str(self.home / "notifier" / f"{session.pid}.sock"),
            "name": session.name, "nameSource": "user", "nameSince": launched, "status": "idle"}
        if not starting:
            record.update(updatedAt=launched, statusUpdatedAt=launched)
        _ = (self.home / "sessions" / f"{session.pid}.json").write_text(json.dumps(record))

    def _staff(self) -> staff.StaffSnapshot:
        """Keep the same staff rows throughout the move."""
        if len(self._snapshot.rows) != len(self.sessions) + len(self.workers):
            self._snapshot = staff.StaffSnapshot(tuple(staff.StaffRow(
                staff.StaffId(session.session_id), session.kind, session.name, staff.StaffRoot(),
                current_session=staff.StaffId(session.session_id),
                unit_type=staff.UnitDetails("direct") if session.kind == "unit" else staff.NotUnit())
                for session in self.sessions.values()) + tuple(self.workers))
        return self._snapshot

    def _by_pid(self, pid: int) -> WorldSession | None:
        return next((session for session in self.sessions.values() if session.running and session.pid == pid), None)

    def _process_start(self, pid: int) -> str:
        session = self._by_pid(pid)
        return session.proc_start if session is not None else ""

    def _running(self, record: Mapping[str, object], **_options: object) -> bool:
        session = self._by_pid(cast(int, record["pid"]))
        return session is not None and session.proc_start == record.get("procStart")

    def _kill(self, pid: int, signal_number: int) -> None:
        """Answer a liveness probe (signal 0) from the pid table; send no real signal."""
        if signal_number != 0:
            raise AssertionError("the world signals no process")
        if self._by_pid(pid) is None:
            raise ProcessLookupError(pid)

    def _config_dir(self, pid: int) -> object:
        from scripts.accounts import accounts
        from scripts.whoami import account
        session = self._by_pid(pid)
        if session is None:
            return account.ProcessEnvironmentUnread("no made-up process")
        return account.ConfiguredClaudeFolder(accounts.account_dir(session.account))

    def _started_at(self, pid: int, identity: str) -> object:
        from scripts.accounts import accounts
        session = self._by_pid(pid)
        if session is None or session.proc_start != identity:
            return accounts.NoRunningSessionStart()
        return session.launched

    @staticmethod
    def _herdr(argv: list[str], *_options: object, **_named: object) -> subprocess.CompletedProcess[str]:
        """The made-up Herdr has no workspaces, tabs or panes."""
        kind, action = (argv[3:5] + ["", ""])[:2]
        if action != "list":
            raise AssertionError(f"the world Herdr has no {kind} {action}")
        return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {f"{kind}s": []}}), "")

    def _native_process(self, pid: int, _kind: str, *_options: object) -> pane_reader.NativeAgentProcess:
        """The Claude runtime of a made-up process names its conversation, as the real environment does."""
        session = self._by_pid(pid)
        if session is None:
            raise ProcessLookupError(pid)
        return pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(session.session_id), session.proc_start, {})

    def _native_target(self, pid: int, kind: str, expected: pane_reader.NativeAgentProcess) -> bool:
        return self._native_process(pid, kind) == expected

    def signal(self, pid: int, number: int) -> None:
        """A stop signal ends the made-up process; a session that does not stop refuses the signal."""
        session = self._by_pid(pid)
        if session is None:
            raise ProcessLookupError(pid)
        if not session.stops:
            raise PermissionError(f"signal {number} to pid {pid}: operation not permitted")
        (self.home / "sessions" / f"{session.pid}.json").unlink()
        session.pid = 0

    def _resume(self, identity: str, target: str, *_options: object) -> stop_resume.ClaudeUp | stop_resume.ResumeFailed:
        """Start one stopped member on the target account, with a starting registry record."""
        session = self.sessions.get(identity)
        if session is None:
            return stop_resume.ResumeFailed(identity, "not a made-up session")
        if not session.starts:
            raise OSError("the made-up launch failed")
        if self.workers:
            record = self._staff()
            row = record.by_current_session(identity)
            assert row is not None
            self.openings[identity] = stop_resume._resume_opening_message(  # pyright: ignore[reportPrivateUsage]
                identity, row, record, "world move", "claude", session.account, target,
                mode=stop_resume.NO_WORKERS, keep_workers=False, paused_director=False,
                pause=row.paused, suppress_opening=False)
        session.pid, session.account, session.launched = self._pid(), target, WorldTime.at
        self._write_record(session, starting=True)
        return stop_resume.ClaudeUp(identity, "w1:p1", target, pid=session.pid)
