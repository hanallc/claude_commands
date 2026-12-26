#!/usr/bin/env python3
"""Run named herdr sessions without choosing accounts or answering dialogs.

Process discovery resolves launch pane keys against the live panes of listening herdr servers
and members of those servers' dedicated systemd units, including handoff survivors.
In shared scopes, the server's preserved pane shell PIDs recover orphaned trees.
Live-checked with herdr 0.9.0 in throwaway session herdr-libcheck: panes set
HERDR_BIN_PATH, HERDR_ENV=1, HERDR_PANE_ID, HERDR_SESSION, HERDR_SOCKET_PATH,
HERDR_TAB_ID, and HERDR_WORKSPACE_ID. Listening socket ownership identifies the
session; ancestry and dedicated unit membership associate pane processes with it.
On Darwin, ps supplies user processes and their environments; lsof identifies
the bound session socket and process working directories. Servers detach directly.
All caller-supplied timeouts are integer milliseconds.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import base64
import fcntl
import secrets
import struct
import json
import hashlib
import os
import re
import signal
import socket
import shlex

import subprocess
import tempfile
import math
import sys
import time
from contextlib import contextmanager, nullcontext, suppress
from contextvars import ContextVar
from threading import BoundedSemaphore, Lock
from functools import cache, cached_property
from importlib import import_module
from dataclasses import dataclass, field, replace
from enum import Enum, StrEnum
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence, Set
from typing import BinaryIO, ClassVar, TYPE_CHECKING, Literal, NamedTuple, Never, NotRequired, TextIO, TypedDict, Protocol, cast, final, overload, override
from scripts.production.development_roles import base_kind, is_test_kind
from scripts.herdr import pane_launch, pane_starts
from scripts.agents import member_launch, worker_lifecycle
from scripts.lib import claude_flags, conf, models_registry, operation_deadline, script_prompts, session_folder
from scripts.lib.agent_program import is_agent_process, is_claude_process as is_claude_process, is_codex_process as is_codex_process
from scripts.lib import agent_scope
from scripts.lib.agent_scope import agent_scope_command, agent_scope_prefix
from scripts.lib import legacy_identity
from scripts.lib import process_start, process_stop
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.relaunch_command import RELAUNCH_SCRIPT, WAIT_SCRIPT, is_relaunch_wait, relaunch_command
from scripts.lib.script_envelope import script_prompt
from scripts.lib.transcripts import claude_transcript_candidates
from scripts.message import sessions as runtime_sessions
from scripts.production import staff
from scripts.lib.python_startup.sitecustomize import startup_pythonpath
from scripts.lib import nix_env as nix_env
from scripts.herdr.place import HerdrPlace as HerdrPlace
from scripts.herdr.pane_launch import RecordedLabels, StaffLabelsRead
from scripts.herdr.herdr_types import NATIVE_ID_MARKS, HerdrFailure
from scripts.herdr import pane_reader

if TYPE_CHECKING:
    from scripts.production.session_labels import StaffLabels

# herdr refuses a longer `agent start --timeout`.
_AGENT_START_TIMEOUT_MAXIMUM_MS = 300_000
PANE_POLL_SECONDS = 0.1
_STARTUP_QUERY_SECONDS = 0.5
START_RETRY_MAX_SECONDS = 1.0
NO_ENVIRONMENT_REMOVALS: frozenset[str] = frozenset()
SHARED_SESSION = "agents"


class RebootLockBusy(HerdrFailure):
    def __init__(self) -> None:
        super().__init__("A reboot is running; wait for it to end.", "reboot_in_progress")


@dataclass
class _HeldRebootLock:
    handle: TextIO
    exclusive: bool
    users: int = 1


_reboot_locks: dict[tuple[int, Path], _HeldRebootLock] = {}
_reboot_locks_guard = Lock()


def reboot_state_directory() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state")))
    return state / "agents" / "reboot"


def reboot_lock_path() -> Path:
    """Use the directory of the server that agents reboot stops."""
    return pane_reader.session_socket(SHARED_SESSION).with_name("reboot.lock")


@contextmanager
def reboot_lock(*, exclusive: bool = False) -> Generator[None]:
    """Hold the lock without waiting. Share the descriptor within the process."""
    path = reboot_lock_path().resolve()
    key = os.getpid(), path
    with _reboot_locks_guard:
        held = _reboot_locks.get(key)
        if held is None:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = path.open("a")
            try:
                mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
                fcntl.flock(handle, mode | fcntl.LOCK_NB)
            except BaseException as error:
                handle.close()
                if isinstance(error, BlockingIOError):
                    raise RebootLockBusy() from error
                raise
            held = _HeldRebootLock(handle, exclusive)
            _reboot_locks[key] = held
        else:
            if exclusive and not held.exclusive:
                raise RebootLockBusy()
            held.users += 1
    try:
        yield
    finally:
        with _reboot_locks_guard:
            held.users -= 1
            if not held.users:
                del _reboot_locks[key]
                held.handle.close()


@dataclass(frozen=True)
class ReadStaffAtUse:
    """A standalone tab operation reads the current staff record."""


@dataclass(frozen=True)
class RestoreStaff:
    """The restore operation shares its staff record and session labels."""

    record: staff.StaffSnapshot
    labels: StaffLabels | StaffLabelsRead


_READ_STAFF_AT_USE = ReadStaffAtUse()
_RESTORE_STAFF: ContextVar[RestoreStaff | ReadStaffAtUse] = ContextVar(
    "restore_staff", default=_READ_STAFF_AT_USE)


@contextmanager
def restore_staff(record: staff.StaffSnapshot, *, labels: StaffLabels | StaffLabelsRead = StaffLabelsRead.UNAVAILABLE) -> Generator[None]:
    """Share the restore snapshot with every tab operation in this context."""
    token = _RESTORE_STAFF.set(RestoreStaff(record, labels))
    try:
        yield
    finally:
        _RESTORE_STAFF.reset(token)


def _tab_staff() -> staff.StaffSnapshot:
    record = _RESTORE_STAFF.get()
    try:
        return staff.initial_snapshot() if isinstance(record, ReadStaffAtUse) else record.record
    except (OSError, ValueError) as error:
        print(f"herdr: staff layout data is unknown: {error}", file=sys.stderr)
        return staff.StaffSnapshot(())


# The transient server unit gets CPU first and keeps its memory out of swap under the pane load.
_SERVER_PROPERTIES = ("-p", "CPUWeight=1000", "-p", "MemoryLow=1G", "-p", "MemorySwapMax=0")
# The pane shell wrapper. herdr runs $SHELL for a pane; this puts the real shell in its own scope.
# The scope runs in place of the wrapper, so the pane's shell pid does not change (the scope is run-p<pid>).
# SHELL is the real shell again, so a tool that reads SHELL does not start a scope on each command.
_PANE_SHELL_SCRIPT = """#!/bin/sh
real=${HERDR_PANE_SHELL:-/bin/sh}
unset HERDR_PANE_SHELL
SHELL=$real; export SHELL
exec @SCOPE_PREFIX@ "$real" "$@"
"""


class SessionTaken(HerdrFailure):
    """A new session cannot own a server or systemd unit already in use."""

    def __init__(self, name: str) -> None:
        super().__init__(f"herdr session {name} is already taken", "session_taken")
        self.name: str = name


@dataclass
class TrackedPromptSubmission:
    """Check readiness and record whether the prompt may have sent input."""

    check: Callable[[], None]
    may_have_submitted: bool = field(default=False, init=False)

    def __call__(self) -> None:
        self.check()


class _WrongNativeTarget(HerdrFailure):
    def __init__(self, reason: str, sessions: frozenset[str]) -> None:
        super().__init__(reason, "wrong_target")
        self.sessions: frozenset[str] = sessions


class AgentExited(HerdrFailure):
    """The submitted agent returned to its shell before startup completed."""

    def __init__(self, session: str, pane: str) -> None:
        super().__init__(f"herdr {session}:{pane}: agent process exited before startup completed", "agent_exited")


@dataclass(frozen=True)
class ServerCreated:
    """This attempt started the server and may clean up its failed agent."""


@dataclass(frozen=True)
class ServerAdopted:
    """The server was already running and belongs to an earlier launch."""


@dataclass(frozen=True)
class DesktopSession:
    """The caller belongs to the Mac desktop's Aqua security session."""


@dataclass(frozen=True)
class NonDesktopSession:
    """The caller cannot start a server with desktop keychain access."""


@dataclass(frozen=True)
class SessionKindUnreadable:
    reason: str


@dataclass(frozen=True)
class NotMacSession:
    """Security-session routing is unnecessary on this platform."""


SecuritySession = DesktopSession | NonDesktopSession | SessionKindUnreadable | NotMacSession


@dataclass(frozen=True)
class SessionKindNotRead:
    """A command boundary still needs to determine its security session."""


_SESSION_KIND_NOT_READ = SessionKindNotRead()
MAC_DESKTOP_REQUIRED = "the Mac desktop is locked or signed out: unlock it and restart"
MAC_DESKTOP_TERMINAL_REQUIRED = "herdr must start from the Mac desktop: run this from a Mac terminal"


class MacDesktopUnavailable(HerdrFailure):
    def __init__(self) -> None:
        super().__init__(MAC_DESKTOP_REQUIRED, "mac_desktop_unavailable")


@dataclass(frozen=True)
class WindowServerCreated:
    """A desktop window started this server; the user owns its cleanup."""


def security_session() -> SecuritySession:
    """Read the command's security context once; a failed query grants no access."""
    if pane_reader.platform() != "darwin":
        return NotMacSession()
    try:
        result = pane_reader.run_program([os.environ.get("LAUNCHCTL", "launchctl"), "managername"])
    except (OSError, subprocess.SubprocessError, HerdrFailure) as error:
        return SessionKindUnreadable(str(error))
    if result.returncode:
        return SessionKindUnreadable(result.stderr.strip() or "launchctl managername failed")
    return DesktopSession() if result.stdout.strip() == "Aqua" else NonDesktopSession()


class AgentNotReady(HerdrFailure):
    """Startup stopped before interactive readiness, with its visible screen."""

    def __init__(self, screen: str) -> None:
        super().__init__(screen, "agent_not_ready")
        self.screen: str = screen


@dataclass(frozen=True)
class SessionTranscript:
    config_dir: Path
    session_id: str


@dataclass(frozen=True)
class UnspecifiedPromptTranscript:
    """The caller has not identified the conversation that must receive the prompt."""


@dataclass(frozen=True)
class PromptScreenNotRead:
    """No visible screen has been read for this submission."""


@dataclass(frozen=True)
class PromptInputReady:
    """The destination session can accept its opening prompt."""

    screen: str | PromptScreenNotRead = PromptScreenNotRead()
    idle: bool = False
    codex: bool = False


@dataclass(frozen=True)
class PromptInputNotReady:
    reason: str
    screen: str | PromptScreenNotRead = PromptScreenNotRead()


@dataclass(frozen=True)
class PromptInputTimedOut:
    """The destination did not become ready before the launch deadline."""

    screen: str | PromptScreenNotRead = PromptScreenNotRead()


@dataclass(frozen=True)
class PromptRecipientProcess:
    pid: int
    started_at: str


@dataclass(frozen=True)
class PromptRecipientUnavailable:
    reason: str


@dataclass(frozen=True)
class ClaimedPromptRecipient:
    terminal: str
    process: PromptRecipientProcess
    generation: AgentProcessIdentity


@dataclass(frozen=True)
class PromptSubmitted:
    at: datetime
    process: PromptRecipientProcess | PromptRecipientUnavailable = PromptRecipientUnavailable("prompt recipient was not identified")
    publication_error: str | None = None
    state: ClassVar[Literal["confirmed"]] = "confirmed"


@dataclass(frozen=True)
class PromptNotSubmitted:
    reason: str
    agent_started: bool = field(default=False, kw_only=True)
    screen: str | PromptScreenNotRead = PromptScreenNotRead()
    state: Literal["not_sent", "unknown"] = "unknown"
    publication_error: str | None = None


@dataclass(frozen=True)
class AgentNotStarted(PromptNotSubmitted):
    """The start command failed, and no agent runs in the pane."""

    state: Literal["not_sent", "unknown"] = "not_sent"


@dataclass(frozen=True)
class ClaudeStartupUnconfirmed(PromptNotSubmitted):
    """Claude startup is unconfirmed. Keep the pane for inspection."""

    state: Literal["not_sent", "unknown"] = "not_sent"


@dataclass(frozen=True)
class RetainedAgentStart(PromptNotSubmitted):
    """The start command reached this terminal before readiness expired."""

    terminal: str = field(kw_only=True)
    state: Literal["not_sent", "unknown"] = "not_sent"


class RetainedStartupDeadline(HerdrFailure):
    def __init__(self, reason: str, terminal: str) -> None:
        super().__init__(reason, "agent_not_ready")
        self.terminal: str = terminal


@dataclass(frozen=True)
class ClaudeTrustNotWritten(AgentNotStarted):
    """The launch cannot start because the target account trust write failed."""


@dataclass(frozen=True)
class PromptSubmissionNotRequired:
    """The launch intentionally leaves the session without an opening prompt."""


PromptSubmitOutcome = PromptSubmitted | PromptNotSubmitted


def _no_staff_publication(transcript: SessionTranscript) -> None:
    del transcript


@dataclass(frozen=True)
class OpeningPrompt:
    text: str
    transcript: SessionTranscript | UnspecifiedPromptTranscript = UnspecifiedPromptTranscript()
    before_prompt: Callable[[SessionTranscript], object] = _no_staff_publication
    cursor: TranscriptCursor | UnspecifiedPromptTranscript = UnspecifiedPromptTranscript()
    may_type: bool = True
    other_transcripts: tuple[TranscriptCursor, ...] = ()
    resend_once: bool = False
    codex: bool = False
    terminal: str = ""
    claimed_recipient: ClaimedPromptRecipient | None = None
    before_type: Callable[[], None] | None = None

    def prepare_for_launch(self, since: datetime) -> OpeningPrompt:
        """Keep a supplied cursor or position a new cursor before the agent starts."""
        if isinstance(self.cursor, TranscriptCursor) or not isinstance(self.transcript, SessionTranscript):
            return self
        cursor = TranscriptCursor(self.transcript, since)
        cursor.skip_existing_turns()
        return replace(self, cursor=cursor)

    def transcript_cursors(self, since: datetime) -> dict[str, TranscriptCursor]:
        cursor = self.cursor
        if not isinstance(cursor, TranscriptCursor) and isinstance(self.transcript, SessionTranscript):
            cursor = TranscriptCursor(self.transcript, since)
        readers = (cursor, *self.other_transcripts) if isinstance(cursor, TranscriptCursor) else self.other_transcripts
        return {reader.transcript.session_id: reader for reader in readers}

    def unconfirmed_state(self, typed: bool = False) -> Literal["not_sent", "unknown"]:
        return "not_sent" if self.may_type and not typed else "unknown"


@dataclass(frozen=True)
class NoOpeningPrompt:
    """Leave the ready agent waiting for the user to type."""


def _without_prompt_transport(opening: OpeningPrompt | NoOpeningPrompt, since: datetime,
                              failure: PromptNotSubmitted) -> PromptSubmitOutcome:
    if not isinstance(opening, OpeningPrompt):
        return failure
    receipt = _opening_receipt(script_prompt(opening.text), opening.transcript_cursors(since).values())
    return receipt[1] if isinstance(receipt, tuple) else replace(failure, state=opening.unconfirmed_state())


@dataclass(frozen=True)
class TranscriptReadable:
    """Every matching transcript file was read successfully."""


@dataclass(frozen=True)
class TranscriptUnreadable:
    """A matching transcript file could not be read; absence of a turn is unproven."""


def complete_transcript_offset(stream: BinaryIO) -> int:
    """Find the byte after the last complete transcript record."""
    position = stream.seek(0, os.SEEK_END)
    while position:
        start = max(0, position - 4096)
        _ = stream.seek(start)
        chunk = stream.read(position - start)
        newline = chunk.rfind(b"\n")
        if newline >= 0:
            return start + newline + 1
        position = start
    return 0


def complete_transcript_lines_from_end(stream: BinaryIO) -> Generator[bytes]:
    """Read complete transcript lines in reverse order."""
    end = complete_transcript_offset(stream)
    pending: bytes | None = None
    while end:
        start = max(0, end - 65536)
        _ = stream.seek(start)
        block = stream.read(end - start)
        lines = (block[:-1] if pending is None else block + pending).split(b"\n")
        if start:
            pending = lines.pop(0)
        yield from reversed(lines)
        end = start


@dataclass
class TranscriptProjectListing:
    revision: tuple[int, int, int, int]
    paths: tuple[Path, ...]


def queued_prompt(row: dict[str, object], session: str, text: str) -> bool:
    """Match an exact enqueue in the target transcript."""
    return (row.get("type") == "queue-operation" and row.get("operation") == "enqueue"
            and row.get("sessionId", session) == session and not row.get("isSidechain")
            and not row.get("isMeta") and row.get("content") == text)


@dataclass
class TranscriptCursor:
    """The complete new turns seen by one submission, with per-file byte positions."""

    transcript: SessionTranscript
    since: datetime
    offsets: dict[Path, int] = field(default_factory=dict)
    sizes: dict[Path, int] = field(default_factory=dict)
    current_paths: tuple[Path, ...] = field(default=(), init=False)
    turns: dict[Path, list[tuple[datetime, dict[str, object]]]] = field(default_factory=dict)
    readability: TranscriptReadable | TranscriptUnreadable = field(default_factory=TranscriptReadable)
    project_listing: TranscriptProjectListing | None = field(default=None, init=False)

    def _paths(self) -> Iterable[Path]:
        try:
            projects = (self.transcript.config_dir / "projects").stat()
            revision = (projects.st_dev, projects.st_ino, projects.st_mtime_ns, projects.st_ctime_ns)
            listing = self.project_listing
            if listing is None or listing.revision != revision:
                paths = tuple(claude_transcript_candidates(self.transcript.config_dir, self.transcript.session_id))
                listing = TranscriptProjectListing(revision, paths)
                self.project_listing = listing
            yield from listing.paths
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            self.readability = TranscriptUnreadable()

    def skip_existing_turns(self) -> None:
        """Skip complete rows before launch without parsing historical JSON."""
        for path in self._paths():
            try:
                with path.open("rb") as stream:
                    size = stream.seek(0, os.SEEK_END)
                    self.offsets[path] = complete_transcript_offset(stream)
                    self.sizes[path] = size
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                self.readability = TranscriptUnreadable()

    def read_turns(self) -> list[tuple[datetime, dict[str, object]]]:
        self.readability = TranscriptReadable()
        paths: list[Path] = []
        for path in self._paths():
            try:
                with path.open("rb") as stream:
                    paths.append(path)
                    offset = self.offsets.get(path, 0)
                    size = os.fstat(stream.fileno()).st_size
                    if size < self.sizes.get(path, 0):
                        offset = 0
                        self.turns[path] = []
                    self.sizes[path] = size
                    self.offsets[path] = offset
                    _ = stream.seek(offset)
                    while line := stream.readline():
                        # Leave partial UTF-8 and partial JSON unread until the writer
                        # completes this row. Offsets always fall after a newline.
                        if not line.endswith(b"\n"):
                            break
                        self.offsets[path] = stream.tell()
                        try:
                            value = cast(object, json.loads(line))
                            if not isinstance(value, dict):
                                continue
                            row = cast(dict[str, object], value)
                            stamp = row.get("timestamp")
                            if not isinstance(stamp, str):
                                continue
                            at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                            if at.tzinfo is not None and at > self.since:
                                self.turns.setdefault(path, []).append((at, row))
                        except (ValueError, TypeError, UnicodeError):
                            continue
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                self.readability = TranscriptUnreadable()
        self.current_paths = tuple(paths)
        return [turn for turns in self.turns.values() for turn in turns]

    def submitted_prompt(self, text: str, *, exact: bool = False, accept_queue: bool = False) -> PromptSubmitOutcome:
        for at, row in self.read_turns():
            if accept_queue and queued_prompt(row, self.transcript.session_id, text):
                return PromptSubmitted(at)
            if row.get("type") == "user" and not row.get("isMeta", False):
                recorded = turn_text(row)
                matches = text == recorded if exact else prompt_matches(text, recorded)
                if matches:
                    return PromptSubmitted(at)
        return PromptNotSubmitted("no matching non-meta user turn after launch")

    def allows_resend(self) -> bool:
        """Allow a caller to authorize one send when the transcript has a known gap."""
        return False

    def command_rejections(self, text: str) -> int:
        """How many times Claude answered this prompt's slash command with `Unknown command` since launch."""
        command = _slash_command(text)
        if not command:
            return 0
        rejected = re.compile(rf"Unknown command: {re.escape(command)}(?![\w:-])")
        return sum(1 for _, row in self.read_turns()
                   if row.get("type") == "system" and rejected.match(turn_text(row)))


def _add_transcript_cursors(readers: dict[str, TranscriptCursor], reference: TranscriptCursor, ids: Iterable[str]) -> None:
    for identity in set(ids) - readers.keys():
        readers[identity] = TranscriptCursor(SessionTranscript(reference.transcript.config_dir, identity), reference.since)


def _slash_command(text: str) -> str:
    """The `/name` a prompt starts with, or "" for a plain prompt."""
    return text.split(maxsplit=1)[0] if text.startswith("/") and len(text) > 1 else ""


def turn_text(row: dict[str, object]) -> str:
    message = row.get("message", row)
    if not isinstance(message, dict):
        return ""
    content: object = cast(dict[str, object], message).get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts: list[str] = []
        for value in cast(list[object], content):
            if isinstance(value, dict):
                block = cast(dict[str, object], value)
                text = block.get("text")
                if block.get("type") == "text" and isinstance(text, str):
                    texts.append(text)
        return "\n".join(texts)
    return ""


def prompt_matches(text: str, recorded_text: str) -> bool:
    if text in recorded_text:
        return True
    if text.startswith("/"):
        command, *arguments = text.split(maxsplit=1)
        return (f"<command-name>{command}</command-name>" in recorded_text
                and (not arguments or f"<command-args>{arguments[0].strip()}</command-args>" in recorded_text))
    return False


def submitted_prompt(transcript: SessionTranscript, text: str, launched_at: datetime) -> PromptSubmitOutcome:
    return TranscriptCursor(transcript, launched_at).submitted_prompt(text)


def _opening_receipt(text: str, readers: Iterable[TranscriptCursor], *, session: str = "",
                     recipient: PromptRecipientProcess | PromptRecipientUnavailable | None = None,
                     observe_recipient: Callable[[str], PromptRecipientProcess | PromptRecipientUnavailable] | None = None,
                     ) -> tuple[str, PromptSubmitted] | TranscriptReadable | TranscriptUnreadable:
    found = unreadable = False
    known_readers = (reader for reader in readers if reader.transcript.session_id)
    for reader in known_readers:
        native = reader.transcript.session_id
        found = True
        proof = reader.submitted_prompt(text)
        if text.strip() and isinstance(proof, PromptSubmitted):
            observe = observe_recipient or prompt_recipient_process
            if recipient is None:
                recipient = observe(native)
            elif native != session or (isinstance(recipient, PromptRecipientProcess)
                                        and observe(session) != recipient):
                recipient = PromptRecipientUnavailable("prompt recipient changed during submission")
            return native, replace(proof, process=recipient)
        unreadable |= isinstance(reader.readability, TranscriptUnreadable)
    return TranscriptReadable() if found and not unreadable else TranscriptUnreadable()


def _prepare_prompt(pane: str, text: str) -> str:
    text = script_prompt(text)
    script_prompts.record(pane, text)
    return text


_PRINTABLE_KEY_NAMES = {
    "space": " ", "minus": "-", "comma": ",", "period": ".", "slash": "/",
    "backslash": "\\", "quote": "'", "double_quote": '"', "double-quote": '"',
    "semicolon": ";", "colon": ":", "percent": "%", "ampersand": "&",
    "backtick": "`", "plus": "+",
}


def _printable_key(key: str) -> str:
    key = key.strip()
    if key == "+":
        return key
    if key.endswith("++"):
        key = key[:-1] + "plus"
    parts = [part.strip() for part in key.split("+")]
    characters = [part for part in parts if part.lower() != "shift"]
    if len(characters) != 1:
        return ""
    name = characters[0]
    char = _PRINTABLE_KEY_NAMES.get(name.lower(), name)
    if len(char) != 1 or not char.isprintable():
        return ""
    return char.upper() if len(parts) > 1 and char.isascii() else char


@dataclass(frozen=True)
class ComposerInput:
    text: str

    @staticmethod
    def _pattern(text: str) -> str:
        # A line break can split a word or replace a space.
        return r"\s+".join(r"\n?".join(re.escape(char) for char in word) for word in text.split())

    def contains(self, text: str) -> bool:
        pattern = self._pattern(text)
        return bool(pattern) and re.search(pattern, self.text) is not None

    def matches(self, text: str) -> bool:
        pattern = self._pattern(text)
        return bool(pattern) and re.fullmatch(pattern, self.text.strip()) is not None


@dataclass(frozen=True)
class NoComposer:
    """The visible screen has no current input box."""


@dataclass(frozen=True)
class ComposerRegion:
    end: int
    input: ComposerInput


class _OpeningComposer(Enum):
    EMPTY = "empty"
    DRAFT = "matching draft"


# The pane lines a report shows when an agent does not take input.
VISIBLE_SCREEN_LINES = 40

_SGR = re.compile(r"\x1b\[([0-9;:]*)m")
_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_CODEX_PLACEHOLDERS = ("Ask Codex to do anything", "Ask a follow-up question")


def _codex_placeholder(text: str) -> bool:
    if not text.endswith("…"):
        return text in _CODEX_PLACEHOLDERS
    prefix = text[:-1]
    return bool(prefix) and any(len(prefix) < len(hint) and hint.startswith(prefix) for hint in _CODEX_PLACEHOLDERS)


def plain_screen(screen: str) -> str:
    return _ESCAPE.sub("", screen)


def _sgr_commands(parameters: str) -> Iterator[str]:
    """Keep color arguments separate from commands such as faint and reverse video."""
    values = parameters.split(";")
    index = 0
    while index < len(values):
        value = values[index]
        index += 1
        if value in {"38", "48", "58"}:
            mode = values[index] if index < len(values) else ""
            size = {"5": 2, "2": 4}.get(mode, 0)
            arguments = values[index:index + size]
            index += size
            if not size or len(arguments) != size or not all(
                    part.isdecimal() and len(part) <= 3 and int(part) <= 255 for part in arguments[1:]):
                yield "unknown"
                continue
        yield value


def _faint_after(parameters: str, faint: bool) -> bool:
    for value in _sgr_commands(parameters):
        if value in {"", "0", "22"}:
            faint = False
        elif value == "2":
            faint = True
    return faint


def _safe_zsh_prefix(lines: list[str], mark_start: int) -> bool:
    """Accept spaces, or text with no background below an empty Codex input box. A color can span lines."""
    if not _SGR.sub("", lines[-1][:mark_start]).strip(" "):
        return True
    box = max((row for row, line in enumerate(lines) if plain_screen(line).startswith("›")), default=len(lines))
    background = reverse = colored_above = False
    box_text = ""
    for row, line in enumerate(lines):
        position = 0
        # The final reset lets the same loop check the last cells of each row.
        for match in _SGR.finditer(line + "\x1b[0m"):
            cells = line[position:match.start()]
            if "\x1b" in cells or "\x9b" in cells:
                return False
            if row == len(lines) - 2 and cells and background:
                colored_above = True
            if row >= box and background:
                box_text += cells.strip(" ")
            if row == len(lines) - 1 and position < mark_start and cells.strip(" ") and (background or reverse):
                return False
            if match.start() == len(line):
                break
            for value in _sgr_commands(match.group(1)):
                if value in {"", "0"}:
                    background = reverse = False
                elif value in {"7", "27"}:
                    reverse = value == "7"
                elif re.fullmatch(r"4[0-9]|10[0-7]", value):
                    background = value != "49"
                elif not re.fullmatch(r"[1-689]|2[1-59]|3[0-9]|5[89]|9[0-7]", value):
                    return False
            position = match.end()
    # The box text is the prompt marker of Codex. More text is a draft.
    return colored_above and box_text == "›"


def screen_without_faint(screen: str) -> str:
    """Remove escape codes and faint text. Keep the line breaks."""
    kept: list[str] = []
    faint, position = False, 0
    for match in _SGR.finditer(screen):
        segment = _ESCAPE.sub("", screen[position:match.start()])
        kept.append("".join(char for char in segment if char in "\r\n") if faint else segment)
        faint = _faint_after(match.group(1), faint)
        position = match.end()
    segment = _ESCAPE.sub("", screen[position:])
    kept.append("".join(char for char in segment if char in "\r\n") if faint else segment)
    return "".join(kept)


def _composer_region(screen: str, *, codex: bool = False,
                     test_kind: Callable[[], bool] | None = None) -> ComposerRegion | NoComposer:
    """Parse the final live composer, excluding old input and its footer.

    An ANSI screen (`--format ansi`) lets faint placeholder text such as `Try "fix lint errors"` read as empty.
    """
    lines = plain_screen(screen).splitlines()
    typed = screen_without_faint(screen).splitlines()
    if codex:
        prompt = re.compile(r"^ {0,2}[›»](?:[ \xa0]|$)")
        for index in range(len(lines) - 1, -1, -1):
            if marker := prompt.match(lines[index]):
                end = index + 1
                while end < len(lines) and lines[end].strip() and lines[end].startswith("   "):
                    end += 1
                if test_kind is not None:
                    extended = end
                    for cursor in range(end, len(lines)):
                        if lines[cursor].strip():
                            if not lines[cursor].startswith("   "):
                                break
                            extended = cursor + 1
                    if extended > end and test_kind():
                        end = extended
                if (index >= len(typed) or not prompt.match(typed[index])
                        or any(line.rstrip().endswith(("↑", "↓")) for line in lines[index:end])
                        or any(line.strip() and not line.startswith("  ") for line in lines[end:])):
                    break
                # Codex can render only the ellipsis in normal intensity.
                if end == index + 1:
                    visible = lines[index][marker.end():].rstrip()
                    if _codex_placeholder(visible):
                        return ComposerRegion(end, ComposerInput(""))
                    if visible == "…":
                        return ComposerRegion(end, ComposerInput(visible))
                draft = "\n".join((typed[index][marker.end():], *typed[index + 1:end])).rstrip("\xa0")
                return ComposerRegion(end, ComposerInput(draft))
        return NoComposer()
    closing_borders = [i for i, line in enumerate(lines) if re.fullmatch(r"\s*[─━-]{3,}\s*", line)]
    if not closing_borders:
        return NoComposer()
    closing = closing_borders[-1]
    # A rule-like input row is not a top border. The actual marker is at column 0.
    top_borders = [i for i, line in enumerate(lines[:closing])
                   if re.fullmatch(r"\s*[─━-]{3,}(?:\s+.+\s+[─━-]+)?\s*", line)
                   and re.match(r"^[❯>]", lines[i + 1])]
    if not top_borders:
        return NoComposer()
    # Column-zero output below the last box makes that box scrollback.
    if any(line.strip() and not line[0].isspace() for line in lines[closing + 1:]):
        return NoComposer()
    start = top_borders[-1]
    region = typed[start + 1:closing]
    if not region:
        return NoComposer()
    region[0] = re.sub(r"^[❯>][ \xa0]?", "", region[0])
    return ComposerRegion(closing + 1, ComposerInput("\n".join(region).rstrip("\xa0")))


def _composer_input(region: ComposerRegion | NoComposer) -> ComposerInput | NoComposer:
    if isinstance(region, NoComposer):
        return region
    return ComposerInput("\n".join(line.strip() for line in region.input.text.split("\n")))


def _test_session_kind(session: str) -> bool:
    if not session:
        return False
    try:
        member = staff.local_by_current_session(session)
    except (OSError, ValueError):
        return False
    return member is not None and is_test_kind(member.kind)


def _pane_composer_region(client: Herdr, pane: str, screen: str, *, codex: bool,
                          owner_kind: staff.Kind | None = None, target: str = "") -> ComposerRegion | NoComposer:
    def test_kind() -> bool:
        if target:
            return _test_session_kind(target)
        try:
            if codex:
                return _test_session_kind(client.native_session(pane, "codex", pane_reader.PROGRAM_TIMEOUT_SECONDS))
            row = client.pane_row(pane)
        except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
            return False
        return not isinstance(row, pane_reader.NoPane) and _test_session_kind(pane_reader.pane_session(row))

    if owner_kind is None:
        return _composer_region(screen, codex=codex, test_kind=test_kind)
    return _composer_region(screen, codex=codex, test_kind=(lambda: True) if is_test_kind(owner_kind) else None)


def prompt_recipient_process(session_id: str) -> PromptRecipientProcess | PromptRecipientUnavailable:
    """Identify the process receiving input, including before its socket opens."""
    from scripts.message import sessions

    try:
        identities = {PromptRecipientProcess(row["pid"], row.get("procStart", ""))
                      for row in sessions.running_sessions() if row["sessionId"] == session_id}
    except (OSError, ValueError) as error:
        return PromptRecipientUnavailable(str(error))
    if len(identities) != 1:
        return PromptRecipientUnavailable("prompt recipient is missing or ambiguous")
    process = identities.pop()
    if not process.started_at:
        return PromptRecipientUnavailable("prompt recipient start is unrecorded")
    return process


def encode_prompt_outcome(outcome: PromptSubmitOutcome) -> str:
    fields = {"publication_error": outcome.publication_error} if outcome.publication_error is not None else {}
    if isinstance(outcome, PromptNotSubmitted):
        return json.dumps({**fields, "kind": "not submitted", "reason": outcome.reason,
                           **({"state": outcome.state} if outcome.state == "not_sent" else {}),
                           **({"agent_started": True} if outcome.agent_started else {}),
                           **({"screen": outcome.screen} if isinstance(outcome.screen, str) else {})})
    process = outcome.process
    return json.dumps({**fields, "kind": "submitted", "at": outcome.at.isoformat(),
                       "process": {"pid": process.pid, "started_at": process.started_at}
                       if isinstance(process, PromptRecipientProcess) else {}})


def decode_prompt_outcome(text: str) -> PromptSubmitOutcome:
    try:
        value = cast(object, json.loads(text))
        if isinstance(value, dict):
            row = cast(dict[str, object], value)
            error = row.get("publication_error")
            publication_error = error if isinstance(error, str) else None
            if row.get("kind") == "submitted" and isinstance(row.get("at"), str):
                at = datetime.fromisoformat(cast(str, row["at"]))
                if at.tzinfo is not None:
                    process = row.get("process")
                    if isinstance(process, dict):
                        fields = cast(dict[str, object], process)
                        pid, started_at = fields.get("pid"), fields.get("started_at")
                        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and isinstance(started_at, str) and started_at:
                            return PromptSubmitted(at, PromptRecipientProcess(pid, started_at), publication_error)
                    return PromptSubmitted(at, publication_error=publication_error)
            if row.get("kind") == "not submitted" and isinstance(row.get("reason"), str):
                screen = row.get("screen")
                return PromptNotSubmitted(cast(str, row["reason"]),
                                          screen if isinstance(screen, str) else PromptScreenNotRead(),
                                          "not_sent" if row.get("state") == "not_sent"
                                          else "unknown", publication_error,
                                          agent_started=row.get("agent_started") is True)
    except (ValueError, TypeError):
        pass
    return PromptNotSubmitted("launcher supplied no valid submit proof")


@dataclass(frozen=True)
class ClientsAttached:
    count: int


@dataclass(frozen=True)
class NoClientAttached:
    """No interactive herdr client is attached to this session."""


@dataclass(frozen=True)
class ClientsUnreadable:
    detail: str


class AgentStatus(StrEnum):
    WORKING = "working"
    IDLE = "idle"
    DONE = "done"
    BLOCKED = "blocked"
    UNKNOWN = "unknown"
    # Older servers can report these lifecycle states.
    STARTING = "starting"
    RUNNING = "running"
    EXITED = "exited"
    STOPPED = "stopped"
    DEAD = "dead"
    NONE = "none"

    @property
    def idle(self) -> bool:
        return self in {AgentStatus.IDLE, AgentStatus.DONE}

    @classmethod
    def decode(cls, value: object) -> AgentStatus:
        text = pane_reader.json_text(value, "herdr agent status")
        try:
            return cls(text)
        except ValueError:
            return cls.UNKNOWN


@dataclass(frozen=True)
class ObservedAgentState:
    status: AgentStatus


@dataclass(frozen=True)
class WaitTimedOut:
    """The CLI or its subprocess exhausted the wait deadline."""


UnreadableCwd = pane_reader.UnreadableCwd


class PaneShellAncestry(Enum):
    DESCENDANT = "descendant"
    OUTSIDE = "outside"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ProcessAncestry:
    """Use parent PIDs and terminals from the scan that supplied the placement."""

    parents: Mapping[int, int] = field(default_factory=dict[int, int])
    terminals: Mapping[int, int | str] = field(default_factory=dict[int, int | str])

    def is_detached_from_shell(self, pid: int, shell_pid: int) -> bool:
        terminal = self.terminals.get(pid)
        shell_terminal = self.terminals.get(shell_pid)
        return (terminal is not None and shell_terminal is not None
                and (terminal == 0 or terminal != shell_terminal)
                and self.relative_to_shell(pid, shell_pid) is PaneShellAncestry.OUTSIDE)

    def relative_to_shell(self, pid: int, shell_pid: int) -> PaneShellAncestry:
        seen: set[int] = set()
        while pid > 1 and pid not in seen:
            if pid == shell_pid:
                return PaneShellAncestry.DESCENDANT
            seen.add(pid)
            parent = self.parents.get(pid)
            if parent is None:
                return PaneShellAncestry.UNKNOWN
            pid = parent
        return PaneShellAncestry.OUTSIDE if pid in (0, 1) else PaneShellAncestry.UNKNOWN


@dataclass(frozen=True)
class HerdrProcess:
    pid: int
    place: HerdrPlace
    marks: dict[str, str]
    command: str
    working_directory: str | UnreadableCwd
    ancestry: ProcessAncestry = field(default_factory=ProcessAncestry, compare=False, repr=False)
    runs_agent: bool = field(default=False, compare=False, repr=False)

    @property
    def cwd(self) -> str:
        """Display a known directory; placement uses the independent place."""
        return self.working_directory if isinstance(self.working_directory, str) else ""


@dataclass(frozen=True)
class Trusted:
    """This account accepted one of the folder's exact repository trust keys."""

    folder: Path
    account_file: Path
    project_key: Path


@dataclass(frozen=True)
class Untrusted:
    """None of the folder's own, repository-root or main-checkout keys is accepted."""

    folder: Path
    account_file: Path
    keys_tried: tuple[Path, ...]


@dataclass(frozen=True)
class UnreadableTrustFile:
    """Trust cannot be established from this account file; its contents stay private."""

    folder: Path
    account_file: Path
    error_class: str

    @override
    def __str__(self) -> str:
        return f"cannot read {self.account_file} to check Claude trust ({self.error_class})"


class ClaudeTrustEntry(TypedDict):
    hasTrustDialogAccepted: bool


class ClaudeTrustConfiguration(TypedDict):
    projects: dict[str, ClaudeTrustEntry]


@dataclass(frozen=True)
class SeveralPanes:
    label: str
    count: int


@dataclass(frozen=True)
class UnknownPane:
    pane: str
    tab: str
    reason: str
    starting: bool = False
    changing: bool = False
    codex_identity_pending: bool = False


@dataclass(frozen=True)
class RowPaneScan:
    found: dict[staff.StaffId, list[dict[str, object]]]
    unknown: list[UnknownPane]


@dataclass(frozen=True)
class TabSession:
    """A labelled pane and its last known conversation, including after the agent exits."""

    pane_id: str
    label: str
    workspace: str
    session_id: str | None


@dataclass(frozen=True)
class PaneAtShell:
    """The pane's foreground process group is its original shell."""


@dataclass(frozen=True)
class PaneRunning:
    commands: tuple[str, ...]


class OwnPaneNotAtShell(HerdrFailure):
    """A restart refused: the session's own pane did not reach the shell in time."""

    def __init__(self, name: str, session: str, pane: str, seconds: float) -> None:
        super().__init__(f"{name}: restart refused: own pane {pane} is not at the shell after {seconds:g} s; "
                         + f"session {session} stays stopped; when that pane is at the shell, run: agents resume {name}")


@dataclass(frozen=True)
class ProcessGenerationUnavailable:
    """The process start time cannot prove its generation."""

    reason: str


@dataclass(frozen=True)
class AgentProcessIdentity:
    pid: int
    # Linux uses clock ticks. Darwin uses UTC epoch microseconds from libproc.
    start_ticks: int | ProcessGenerationUnavailable


@dataclass(frozen=True)
class AgentProcessPresent:
    """An identified agent process is still alive, including after exec."""

    identities: tuple[AgentProcessIdentity, ...] = ()


@dataclass(frozen=True)
class PaneProcessesUnreadable:
    """The pane's current processes cannot establish startup or exit."""


@dataclass(frozen=True)
class PaneShell:
    pid: int


@dataclass(frozen=True)
class PaneShellUnknown:
    """The pane shell is unknown."""


@dataclass(frozen=True)
class PaneStartupObservation:
    shell: PaneShell
    activity: AgentProcessPresent | PaneAtShell | PaneRunning


class SessionEntry(TypedDict):
    name: str
    running: bool
    default: bool
    session_dir: str
    socket_path: str


class SessionListResult(TypedDict):
    sessions: list[SessionEntry]


class PaneListResult(TypedDict):
    panes: list[pane_reader.PaneIdentity]


class PaneForegroundProcess(TypedDict):
    pid: int
    name: str
    argv: list[str]


class PaneProcessInfo(TypedDict):
    shell_pid: NotRequired[int]
    foreground_process_group_id: NotRequired[int]
    foreground_processes: NotRequired[list[PaneForegroundProcess]]


class PaneProcessInfoResult(TypedDict):
    process_info: PaneProcessInfo


@dataclass(frozen=True)
class ReportedAgentSession:
    """The agent reports its current native session id."""

    session_id: str


@dataclass(frozen=True)
class NoReportedAgentSession:
    """The agent has no reported native session id."""


class AgentOccupant(TypedDict):
    pane_id: str
    agent: NotRequired[str | None]
    agent_status: AgentStatus
    agent_session: ReportedAgentSession | NoReportedAgentSession


class AgentListResult(TypedDict):
    agents: list[AgentOccupant]


class CreatedWorkspace(TypedDict):
    root_pane: pane_reader.PaneIdentity
    workspace: NotRequired[WorkspaceIdentity]
    tab: NotRequired[TabIdentity]


class WorkspaceIdentity(TypedDict):
    workspace_id: str
    label: NotRequired[str | None]


class TabIdentity(TypedDict):
    tab_id: str


class _StartupShellEvidence(Enum):
    UNTOUCHED = "untouched startup shell"
    PRESERVE = "activity or incomplete startup evidence"


@dataclass(frozen=True)
class _WorkspaceStartupState:
    workspace_id: str
    evidence: _StartupShellEvidence


@dataclass(frozen=True)
class _PaneStartupState:
    pane_id: str
    evidence: _StartupShellEvidence


class AgentLifecycle(TypedDict):
    agent_status: AgentStatus


class AgentWaitResult(TypedDict):
    agent: AgentLifecycle


class WorkerReadiness(TypedDict):
    agent_status: AgentStatus
    interactive_ready: bool
    codex: NotRequired[Literal[True]]


class AgentGetResult(TypedDict):
    agent: WorkerReadiness


class HerdrError(TypedDict):
    code: str
    message: str


class HerdrRefusal(TypedDict):
    error: HerdrError


def _pane_environment(environment: dict[str, str]) -> dict[str, str]:
    """The pane's terminal owns TERM and COLORTERM."""
    pane = {key: value for key, value in pane_reader.child_environment(environment).items() if key not in ("TERM", "COLORTERM")}
    if identity := environment.get("STAFF_ID"):
        pane["STAFF_ID"] = identity
    pane["HERDR_AGENT_PANE"] = "1"
    return pane


def own_pane_columns(timeout: float) -> int | None:
    """Return the width in columns of the pane that runs this process, or None when herdr cannot tell in time."""
    pane = os.environ.get("HERDR_PANE_ID")
    path = os.environ.get("HERDR_SOCKET_PATH")
    if not pane or not path:
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(timeout)
            stream.connect(path)
            stream.sendall((json.dumps({"id": "pane-columns", "method": "pane.layout",
                                        "params": {"pane_id": pane}}) + "\n").encode())
            with stream.makefile("r", encoding="utf-8") as reply:
                response = pane_reader.decode_object(reply.readline(), "herdr pane.layout")
        layout = pane_reader.json_object(pane_reader.json_object(response.get("result"), "herdr pane.layout").get("layout"), "herdr pane.layout")
        for item in pane_reader.json_items(layout.get("panes"), "herdr pane.layout"):
            row = pane_reader.json_object(item, "herdr pane")
            width = pane_reader.json_object(row.get("rect"), "herdr pane rect").get("width")
            if row.get("pane_id") == pane and isinstance(width, int):
                return width
    except (OSError, HerdrFailure):
        return None
    return None


# A tab or workspace gone from the shared session keeps its saved place this long, so a restart
# puts it back where it was. A production retired for longer than this loses its place.
LAYOUT_KEEP_SECONDS = 14 * 24 * 3600
# A fresh server gets back each workspace seen this long before the last save: a restart cut short
# by a second reboot still has the places of the sessions it did not reach.
LAYOUT_RESTORE_SECONDS = 24 * 3600
# The title of the shell tab a restart opens to hold a saved workspace's place until its first
# session's tab arrives. herdr 0.9.5 cannot move a workspace, so creation order is the only order.
LAYOUT_PLACEHOLDER = "restoring"
_NO_LAYOUT_EXCLUSIONS: frozenset[str] = frozenset()


class SavedName(TypedDict):
    name: str
    seen: float


class SavedMemberTab(TypedDict):
    staff_id: str
    seen: float
    sort_after_rename: NotRequired[bool]


@dataclass(frozen=True)
class UnownedTab:
    """The tab has a display title and no native staff owner."""

    title: str


class SavedSpace(TypedDict):
    name: str
    seen: float
    tabs: list[SavedMemberTab]


class SavedLayout(TypedDict):
    at: float
    workspaces: list[SavedSpace]


class WorkspacesKeptForSplitTabs(NamedTuple):
    labels: list[str]


class _LiveSpace(NamedTuple):
    workspace_id: str
    label: str
    tabs: list[str]


def _tab_members(record: staff.StaffSnapshot, scan: RowPaneScan) -> dict[str, staff.StaffRow]:
    owners: dict[str, staff.StaffRow] = {}
    for row_id, matches in scan.found.items():
        member = record.rows_by_id[row_id]
        for pane in matches:
            tab = pane_reader.json_text(pane.get("tab_id"), "herdr pane tab id")
            if tab not in owners or base_kind(owners[tab].kind) == "worker":
                owners[tab] = member
    return owners


def layout_path(session: str) -> Path:
    """The shared session's saved workspace and tab order, under the state directory."""
    state = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    from urllib.parse import quote

    return Path(state) / "herdr" / f"layout-{quote(session, safe='')}.json"


def saved_layout(session: str) -> SavedLayout:
    """The last saved layout; an absent or unreadable file is an empty one."""
    try:
        data = cast(object, json.loads(layout_path(session).read_text(encoding="utf-8")))
        root = pane_reader.json_object(data, "herdr layout")
        at = root.get("at")
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            raise HerdrFailure("herdr layout at: expected a number")
        spaces: list[SavedSpace] = []
        for item in pane_reader.json_items(root.get("workspaces"), "herdr layout workspaces"):
            space = pane_reader.json_object(item, "herdr layout workspace")
            spaces.append(SavedSpace(name=pane_reader.json_text(space.get("name"), "herdr layout workspace name"),
                                     seen=_seen(space.get("seen")),
                                     tabs=[_saved_member_tab(tab) for tab in pane_reader.json_items(space.get("tabs"), "herdr layout tabs")]))
        return SavedLayout(at=float(at), workspaces=spaces)
    except (OSError, ValueError, HerdrFailure):
        return SavedLayout(at=0.0, workspaces=[])


def _seen(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HerdrFailure("herdr layout seen: expected a number")
    return float(value)


def _saved_member_tab(value: object) -> SavedMemberTab:
    item = pane_reader.json_object(value, "herdr layout tab")
    result = SavedMemberTab(staff_id=pane_reader.json_text(item.get("staff_id"), "herdr layout staff row"), seen=_seen(item.get("seen")))
    if item.get("sort_after_rename") is True:
        result["sort_after_rename"] = True
    return result


def merged_order(saved: list[SavedName], live: list[str], now: float, *, expire: bool = True) -> list[SavedName]:
    """Live names in live order, seen now; a saved name not live stays after the saved name before it.

    With expire, a saved name unseen for longer than LAYOUT_KEEP_SECONDS is dropped.
    """
    known = {entry["name"]: entry for entry in saved}
    result: list[SavedName] = []
    for name in live:
        entry = known[name].copy() if name in known else SavedName(name=name, seen=now)
        entry["seen"] = now
        result.append(entry)
    placed = set(live)
    for index, entry in enumerate(saved):
        if entry["name"] in placed or (expire and now - entry["seen"] > LAYOUT_KEEP_SECONDS):
            continue
        before = next((earlier["name"] for earlier in reversed(saved[:index]) if earlier["name"] in placed), None)
        at = 0 if before is None else next(place for place, item in enumerate(result) if item["name"] == before) + 1
        result.insert(at, entry.copy())
        placed.add(entry["name"])
    return result


def _write_layout(session: str, layout: SavedLayout) -> None:
    """The one writer of a session's saved layout: a staged file renamed over the old one."""
    path = layout_path(session)
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    _ = staged.write_text(json.dumps(layout, indent=1) + "\n", encoding="utf-8")
    _ = staged.replace(path)


def _bind_row_tab(saved: SavedLayout, workspace: str, row_id: str,
                  target: SavedMemberTab | None = None, index: int = 0, *,
                  record: staff.StaffSnapshot | ReadStaffAtUse = _READ_STAFF_AT_USE) -> bool:
    membership = _tab_staff() if isinstance(record, ReadStaffAtUse) else record
    member = membership.by_member_reference(row_id)
    if member is not None:
        workspace = row_workspace(member, membership, workspace)
    space = next((space for space in saved["workspaces"] if space["name"] == workspace),
                 SavedSpace(name=workspace, seen=time.time(), tabs=[]))
    bindings = [(previous, position, tab) for previous in saved["workspaces"]
                for position, tab in enumerate(previous["tabs"])
                if tab["staff_id"] == row_id]
    if target is None:
        if len(bindings) == 1 and bindings[0][0] is space:
            return False
        target = bindings[0][2].copy() if bindings else SavedMemberTab(staff_id=row_id, seen=time.time())
        entries = [*space["tabs"], target]
        keys = [entry["staff_id"] for entry in entries]
        units = {row.id for row in staff.active(membership, "unit")}
        owner = membership.parent_of(member) if member is not None else None
        if owner is not None and base_kind(owner.kind) == "unit":
            owner = membership.parent_of(owner)
        first = owner.id if owner is not None else ""
        index = tab_order(first, keys, space["tabs"], units, record=membership).index(len(keys) - 1)
    index = next((position for previous, position, _ in bindings if previous is space), index)
    for previous, _, tab in bindings:
        previous["tabs"].remove(tab)
    target["staff_id"] = row_id
    space["tabs"].insert(index, target)
    if space not in saved["workspaces"]:
        saved["workspaces"].append(space)
    return True


def _member_layout(saved: SavedLayout, record: staff.StaffSnapshot) -> SavedLayout:
    """Group saved member positions through their current staff parents."""
    spaces: dict[str, SavedSpace] = {}
    for space in saved["workspaces"]:
        for tab in space["tabs"]:
            member = record.by_id(staff.StaffId(tab["staff_id"]))
            name = row_workspace(member, record, space["name"]) if member is not None else space["name"]
            group = spaces.setdefault(name, SavedSpace(name=name, seen=space["seen"], tabs=[]))
            group["seen"] = max(group["seen"], space["seen"])
            group["tabs"].append(tab.copy())
    return SavedLayout(at=saved["at"], workspaces=list(spaces.values()))


def _merged_member_tabs(saved: list[SavedMemberTab], live: list[str], now: float, *, expire: bool) -> list[SavedMemberTab]:
    known = {tab["staff_id"]: tab for tab in saved}
    ordered = merged_order([SavedName(name=tab["staff_id"], seen=tab["seen"]) for tab in saved], live, now, expire=expire)
    tabs: list[SavedMemberTab] = []
    for entry in ordered:
        tab = known[entry["name"]].copy() if entry["name"] in known else SavedMemberTab(staff_id=entry["name"], seen=entry["seen"])
        tab["seen"] = entry["seen"]
        tabs.append(tab)
    return tabs


def merged_layout(saved: SavedLayout, live: list[_LiveSpace], now: float, *, expire: bool = True,
                  record: staff.StaffSnapshot | ReadStaffAtUse = _READ_STAFF_AT_USE) -> SavedLayout:
    """Merge the live layout into the saved layout and preserve absent entries until they expire."""
    if expire:
        saved = _member_layout(saved, _tab_staff() if isinstance(record, ReadStaffAtUse) else record)
    tabs = {space["name"]: space["tabs"] for space in saved["workspaces"]}
    live_tabs = {space.label: space.tabs for space in live}
    order = merged_order([SavedName(name=space["name"], seen=space["seen"]) for space in saved["workspaces"]],
                         [space.label for space in live], now, expire=expire)
    return SavedLayout(at=now, workspaces=[
        SavedSpace(name=entry["name"], seen=entry["seen"],
                   tabs=_merged_member_tabs(tabs.get(entry["name"], []), live_tabs.get(entry["name"], []), now, expire=expire))
        for entry in order])


def tab_order(first_member: str, tab_references: list[str], saved: list[SavedMemberTab], unit_ids: Set[str],
              *, record: staff.StaffSnapshot | ReadStaffAtUse = _READ_STAFF_AT_USE) -> list[int]:
    """Order fixed member references and native tab references without display text.

    Saved references keep their positions. Current staff names set the alphabetical order.
    The selected showrunner stays first. Unowned tabs retain their native references.
    """
    membership = _tab_staff() if isinstance(record, ReadStaffAtUse) else record
    first_reference = first_member
    if tab_references and not saved and first_member not in tab_references:
        first_reference = tab_references[0]

    def rule(reference: str) -> tuple[bool, bool, str]:
        member = membership.by_member_reference(reference)
        return (reference != first_reference, reference not in unit_ids, member.name if member is not None else reference)

    places = {entry["staff_id"]: place for place, entry in enumerate(saved)}
    order = sorted((index for index, reference in enumerate(tab_references) if reference in places), key=lambda index: places[tab_references[index]])
    for index in sorted((index for index, reference in enumerate(tab_references) if reference not in places), key=lambda index: rule(tab_references[index])):
        # Keep the selected first tab before new members.
        start = 0 if tab_references[index] == first_member or not order else 1
        at = next((place + 1 for place in range(len(order) - 1, start - 1, -1)
                   if rule(tab_references[order[place]]) <= rule(tab_references[index])), start)
        order.insert(at, index)
    return order


class _LayoutLock:
    """One launcher at a time changes the shared session's workspaces and tab order."""

    def __init__(self, session: str) -> None:
        self.path: Path = layout_path(session).with_suffix(".lock")
        self.handle: int = -1

    def __enter__(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.handle = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
            worker_lifecycle.acquire_flock(self.handle)
        except TimeoutError:
            if self.handle >= 0:
                os.close(self.handle)
                self.handle = -1
            raise
        except OSError as error:
            print(f"herdr: layout lock is unavailable: {self.path}: {error}", file=sys.stderr)

    def __exit__(self, *_: object) -> None:
        if self.handle >= 0:
            os.close(self.handle)


@dataclass(frozen=True)
class SubmitUnproved:
    """Submit without waiting for a turn state."""


@dataclass(frozen=True)
class SubmitStarts:
    timeout_ms: int


SUBMIT_UNPROVED = SubmitUnproved()

# Linux refuses one command argument of 128 KiB. Herdr reads a socket request below 1 MiB.
_ARGUMENT_BYTES = 128 * 1024
_SOCKET_TEXT_BYTES = 1024 * 1024 - 4096


class RestorePaneEvidenceRun(pane_reader.PaneEvidenceRun):
    """Retain classified uncertainty for the duration of a worker restore."""


@contextmanager
def pane_evidence_run() -> Generator[None]:
    """Retain the first pane evidence until the run ends or its target changes."""
    if isinstance(pane_reader.current_pane_evidence.get(), pane_reader.PaneEvidenceRun):
        yield
        return
    token = pane_reader.current_pane_evidence.set(pane_reader.PaneEvidenceRun())
    try:
        yield
    finally:
        pane_reader.current_pane_evidence.reset(token)


@contextmanager
def restore_pane_evidence_run() -> Generator[None]:
    """Keep restore evidence in its own scope."""
    token = pane_reader.current_pane_evidence.set(RestorePaneEvidenceRun())
    try:
        yield
    finally:
        pane_reader.current_pane_evidence.reset(token)


def refresh_restore_pane_evidence() -> None:
    """Keep only classified uncertainty for identified terminals until restore ends."""
    run = pane_reader.current_pane_evidence.get()
    if isinstance(run, RestorePaneEvidenceRun):
        with run.lock:
            for key, evidence in tuple(run.sessions.items()):
                if not key[2] or not isinstance(evidence, pane_reader.PaneSessionsUnknown):
                    del run.sessions[key]
            run.shell_processes.clear()


@dataclass(frozen=True)
class RestartPanePoll:
    began: float
    refresh_after: float
    panes: dict[str, dict[str, object]]
    publications: dict[str, pane_launch.PaneLaunch]
    failure: str = ""


@final
class RestartStartupBatch:
    """Share startup reads and limit the number of histories that load together."""

    def __init__(self, limit: int, record: Callable[[str, str, float], None]) -> None:
        self.record = record
        self.admission = BoundedSemaphore(limit)
        self.poll_lock = Lock()
        self.polls: dict[str, RestartPanePoll] = {}
        self.retained_loads: dict[tuple[str, str, str], RestartNativeLoad] = {}

    @contextmanager
    def use(self) -> Generator[None]:
        token = _restart_startup_batch.set(self)
        try:
            yield
        finally:
            _restart_startup_batch.reset(token)

    @contextmanager
    def admit(self) -> Generator[RestartNativeLoad]:
        remaining = operation_deadline.remaining()
        if not self.admission.acquire(timeout=None if math.isinf(remaining) else remaining):
            raise TimeoutError("The restart launch deadline elapsed")
        load = RestartNativeLoad(self)
        token = _restart_native_load.set(load)
        try:
            yield load
        finally:
            load.release()
            _restart_native_load.reset(token)

    def poll(self, client: Herdr) -> RestartPanePoll:
        deadline = time.monotonic() + operation_deadline.remaining(_STARTUP_QUERY_SECONDS)
        if not self.poll_lock.acquire(timeout=max(0, deadline - time.monotonic())):
            raise TimeoutError("The shared startup read is in progress")
        try:
            now = time.monotonic()
            poll = self.polls.get(client.session)
            if poll is not None and now < poll.refresh_after:
                return poll
            # A report from before a launch cannot prove that launch.
            try:
                with operation_deadline.within(deadline):
                    panes = {pane_id: row for row in client.listed("pane", deadline=deadline)
                             if isinstance(pane_id := row.get("pane_id"), str)}
                publications = pane_launch.read(pane_launch.record_directory() / f"{client.session}.json")
            except (OSError, ValueError, HerdrFailure, subprocess.SubprocessError) as error:
                poll = RestartPanePoll(now, time.monotonic() + PANE_POLL_SECONDS, {}, {}, str(error))
            else:
                poll = RestartPanePoll(now, time.monotonic() + PANE_POLL_SECONDS, panes, publications)
            self.polls[client.session] = poll
            return poll
        finally:
            self.poll_lock.release()


@final
class RestartNativeLoad:
    """Hold one admission until the native history loads or launch exits."""

    def __init__(self, batch: RestartStartupBatch) -> None:
        self.batch = batch
        self.identity: str = ""
        self.member: str = ""
        self.began: float = math.inf
        self.sent_at: datetime = datetime.max.replace(tzinfo=timezone.utc)
        self.steps: set[str] = set()
        self.admitted = True

    def submitted(self) -> None:
        self.began = time.monotonic()
        self.sent_at = datetime.now(timezone.utc)

    def release(self) -> None:
        if self.admitted:
            self.admitted = False
            self.batch.admission.release()

    def record(self, step: str, seconds: float) -> None:
        if self.identity and step not in self.steps:
            self.steps.add(step)
            self.batch.record(self.identity, step, seconds)

    def observe(self, client: Herdr, pane: str, kind: str) -> dict[str, object]:
        poll = self.batch.poll(client)
        if poll.failure:
            raise TimeoutError(poll.failure)
        if poll.began < self.began:
            return {}
        row = poll.panes.get(pane, {})
        if row.get("agent") == kind:
            self.record("native load observed", poll.began - self.began)
        launch = poll.publications.get(pane)
        if launch is not None and pane_launch.reference_id(launch) in (self.identity, self.member):
            with suppress(ValueError, TypeError):
                published = datetime.fromisoformat(launch["written_at"])
                if published >= self.sent_at:
                    self.record("hook publication", (published - self.sent_at).total_seconds())
                    self.release()
        return row

    def composer_ready(self) -> None:
        self.record("first valid composer", time.monotonic() - self.began)
        self.release()


_restart_startup_batch: ContextVar[RestartStartupBatch | None] = ContextVar("restart_startup_batch", default=None)
_restart_native_load: ContextVar[RestartNativeLoad | None] = ContextVar("restart_native_load", default=None)


@contextmanager
def observed_move_panes(reads: pane_reader.MovePaneReads) -> Generator[None]:
    token = pane_reader.pane_observations.set(reads)
    try:
        with observed_process_candidates(frozenset()):
            yield
    finally:
        pane_reader.pane_observations.reset(token)


@contextmanager
def observed_process_candidates(pids: frozenset[int]) -> Generator[None]:
    """Limit the shared placement scan to the processes this reader needs."""
    token = pane_reader.placement_pids.set(pids)
    try:
        yield
    finally:
        pane_reader.placement_pids.reset(token)


_reported_target_retentions: ContextVar[set[tuple[HerdrPlace | pane_reader.NotInHerdr, str | AgentProcessIdentity, str]]] = (
    ContextVar("reported_target_retentions"))


@contextmanager
def _target_check_retries() -> Generator[None]:
    """Share retention notices until the target check stops retrying."""
    if _reported_target_retentions.get(None) is not None:
        yield
        return
    token = _reported_target_retentions.set(set())
    try:
        yield
    finally:
        _reported_target_retentions.reset(token)


@contextmanager
def observation_snapshot(*, fresh_panes: tuple[HerdrPlace, ...] = ()) -> Generator[None]:
    """Read each pane, process, and layout once for a status pass."""
    if pane_reader.pane_observations.get() is not None:
        yield
        return
    token = pane_reader.pane_observations.set(pane_reader.PaneObservations(fresh_panes=fresh_panes))
    try:
        with pane_evidence_run(), process_snapshot():
            yield
    finally:
        pane_reader.pane_observations.reset(token)


def forget_pane_evidence(session: str, pane: str) -> None:
    """Require fresh scan evidence after a target read or process change."""
    run = pane_reader.current_pane_evidence.get()
    if isinstance(run, pane_reader.PaneEvidenceRun):
        with run.lock:
            for key in tuple(run.sessions):
                if key[:2] == (session, pane):
                    del run.sessions[key]
                    _ = run.shell_processes.pop(key, None)
    observed = pane_reader.pane_observations.get()
    if observed is not None:
        _ = observed.replies.pop((session, ("pane", "list")), None)
        _ = observed.replies.pop((session, ("pane", "process-info", "--pane", pane)), None)
        observed.linux_process_states.clear()
        observed.bulk_placement = None
        observed.pid_placements.clear()


class CodexArgumentsSource(Enum):
    FOREGROUND = "arguments from the selected foreground process"


class LaunchPublicationTiming(Enum):
    ON_START = "publish on start"
    AFTER_FORK_CHECKS = "publish after fork checks"


@dataclass(frozen=True)
class ClaudePaneLaunch:
    """The member and terminal for a Claude launch in a pane."""

    member: session_folder.Member | session_folder.FolderOwner
    terminal: str = ""


class ClaudePaneData(Enum):
    LOOK_UP_MEMBER = "look up the member when starting Claude"


class ClaudePaneOptions(TypedDict, total=False):
    claude_pane: ClaudePaneLaunch


class RegularPaneStart(Enum):
    CURRENT = "use the pane's launch path"


class AgentLaunchCommand(list[str]):
    """A shell command that prepares or starts an agent."""


def _pane_end_command(session: str, pane: str, terminal: str) -> list[str]:
    """The command that closes a worker pane after its agent process ends (List 2966)."""
    python = Path(agent_scope.__file__).resolve().with_name("py")
    return [str(python), str(Path(__file__).resolve().with_name("pane_end.py")),
            "--session", session, "--pane", pane, "--terminal", terminal]


def _agent_scope_helper(*arguments: str) -> list[str]:
    helper = Path(agent_scope.__file__).resolve()
    return [str(helper.with_name("py")), str(helper), *arguments]


# The end of the text that zsh keeps when the pane encodes Ctrl-G in an extended key mode.
DAMAGED_CTRL_G = ("3;5u", "103~")


def _continuation_prompt(screen: str) -> bool:
    line = screen.rstrip().rpartition("\n")[2].strip()
    return re.fullmatch(r"(?:[a-z]+ )*[a-z]*>", line) is not None


class Herdr(pane_reader.HerdrReader):
    def __init__(self, session: str) -> None:
        super().__init__(session)
        self.restore_placeholders: set[str] = set()
        self.created_workspaces: dict[str, str] = {}

    def label_pane(self, pane: str, text: str) -> None:
        """Keep the pane label independent of its agent lifecycle."""
        _ = self.run("pane", "rename", pane, text)

    def _terminal_title(self, pane: str, deadline: float) -> str:
        row = self.result("pane", "get", pane, deadline=deadline)
        title = pane_reader.json_object(row.get("pane"), "pane get").get("terminal_title")
        return title if isinstance(title, str) else ""

    def _wait_for_title(self, pane: str, marker: str, deadline: float) -> bool:
        while time.monotonic() < deadline:
            try:
                if self._terminal_title(pane, deadline) == marker:
                    return True
            except (HerdrFailure, OSError, subprocess.SubprocessError):
                # A failed read gives no proof that Herdr processed the reset.
                pass
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(PANE_POLL_SECONDS, remaining))
        return False

    def _reset_keyboard(self, pane: str, deadline: float) -> bool:
        """The title confirms that Herdr read the reset before it encodes Ctrl-G."""
        try:
            device = pane_reader.shell_terminal(self, pane, deadline)
            if device is None:
                return True
            title = self._terminal_title(pane, deadline)
            marker = secrets.token_hex(16)
            reset = f"\x1b[<99u\x1b[>4;0m\x1b]2;{marker}\x07".encode()
            restore = b"\x1b]2;" + "".join(filter(str.isprintable, title)).encode() + b"\x07"
            fd = os.open(device, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
            try:
                if os.write(fd, reset) != len(reset):
                    raise OSError("incomplete keyboard reset")
                confirmed = self._wait_for_title(pane, marker, deadline)
                if os.write(fd, restore) != len(restore):
                    raise OSError("incomplete title restore")
                return confirmed
            finally:
                os.close(fd)
        except (OSError, HerdrFailure, subprocess.SubprocessError) as error:
            detail = " ".join(str(error).splitlines())
            print(f"herdr {self.session}:{pane}: cannot reset the shell keyboard: {detail}", file=sys.stderr)
            return True

    def _clear_shell_input(self, pane: str, deadline: float) -> None:
        # Ctrl-G clears unfinished input even before zsh shows a continuation prompt.
        failure = "Herdr did not confirm the keyboard reset of the pane in time"
        try:
            send_ctrl_g = True
            while time.monotonic() < deadline:
                if send_ctrl_g:
                    if not self._reset_keyboard(pane, deadline) or time.monotonic() >= deadline:
                        break
                    self._send_keys(pane, "ctrl+g")
                    failure = "no clean shell prompt after Ctrl-G"
                screen = self.read(pane, 1, joined=True, ansi=False, deadline=deadline)
                send_ctrl_g = screen.rstrip().endswith(DAMAGED_CTRL_G)
                if not send_ctrl_g and not _continuation_prompt(screen):
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(PANE_POLL_SECONDS, remaining))
        except HerdrFailure as error:
            raise HerdrFailure(f"{self.session}:{pane}: cannot clear the unfinished command: {error}") from error
        raise HerdrFailure(f"{self.session}:{pane}: {failure}")

    @_target_check_retries()
    def run_in_pane(self, pane: str, command: list[str], *, terminal: str = "", exit_marker: str = "") -> None:
        """Run a command only when the selected pane contains its empty shell.

        An agent start (one with an exit marker) also starts the pane close check when the agent ends.
        The check runs in the background, so the pane shell stays in the foreground.
        """
        deadline = time.monotonic() + operation_deadline.remaining(pane_reader.PROGRAM_TIMEOUT_SECONDS)
        while True:
            try:
                if check_target("", action="keys", place=HerdrPlace(self.session, pane), terminal=terminal,
                                pane_info=self.pane_row(pane), client=self):
                    break
                failure = HerdrFailure(f"{pane}: would send keys to an unproved target instead of the selected shell")
            except HerdrFailure as error:
                if error.code != "wrong_target":
                    raise
                failure = error
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise failure
            time.sleep(min(PANE_POLL_SECONDS, remaining))
        self._clear_shell_input(pane, deadline)
        line = shlex.join(command)
        if exit_marker:
            # Split the marker so the echo of the command cannot match it.
            prefix, suffix = shlex.quote(exit_marker[:10]), shlex.quote(exit_marker[10:])
            line = rf"if {line}; then :; fi; printf '\n%s%s\n' {prefix} {suffix}"
            ended = shlex.join(_pane_end_command(self.session, pane, terminal))
            # The helper must leave the worktree before retirement checks for processes there.
            line += f"; (cd / && {ended} >/dev/null 2>&1 </dev/null &)"
        if isinstance(command, AgentLaunchCommand) and pane_reader.platform() == "linux":
            apply = shlex.join(_agent_scope_helper("apply-current"))
            line = f"{apply} || :; {line}"
        if isinstance(command, AgentLaunchCommand) and command[0] != ".":
            # Keep the quoted resume environment out of the terminal input.
            script_file = _launch_script_file(line)
            try:
                _ = self.run("pane", "run", pane, shlex.join([".", str(script_file)]))
            except BaseException:
                script_file.unlink(missing_ok=True)
                raise
        else:
            _ = self.run("pane", "run", pane, line)


    def pane_session_report(self, pane: str, *, deadline: float) -> ReportedAgentSession | NoReportedAgentSession:
        rows = [row for row in self.listed("pane", deadline=deadline) if row.get("pane_id") == pane]
        if len(rows) != 1:
            raise HerdrFailure(f"{self.session}:{pane}: expected one pane report, found {len(rows)}")
        return checked_pane_session(rows[0])


    def tab_sessions(self) -> list[TabSession]:
        """Read pane conversations and retain their display names."""
        panes = self.panes()
        spaces = {pane_reader.json_text(space.get("workspace_id"), "herdr workspace id"):
                  "" if space.get("label") is None else pane_reader.json_text(space["label"], "herdr workspace label")
                  for space in self.listed("workspace")}
        return [TabSession(pane["pane_id"], pane.get("label") or "", spaces.get(pane["workspace_id"], ""), pane["session_id"])
                for pane in panes]

    def pane_activity(self, pane: str) -> PaneAtShell | PaneRunning:
        """Check whether the pane is at its shell. Include program names for diagnostics."""
        forget_pane_evidence(self.session, pane)
        context = f"herdr session {self.session} pane {pane} process info"
        info = pane_reader.json_object(self.result("pane", "process-info", "--pane", pane).get("process_info"), context)
        shell, foreground = pane_reader.pane_process_ids(info, context)
        commands = tuple(
            pane_reader.json_text(pane_reader.json_object(process, context).get("name"), context)
            for process in pane_reader.json_items(info.get("foreground_processes"), context)
        )
        return PaneAtShell() if foreground == shell else PaneRunning(commands)

    def pane_id(self, reference: str) -> str:
        """Resolve a staff member through its current session, or keep an explicit pane id."""
        if re.fullmatch(r"w[0-9]+:p[0-9]+", reference):
            return reference
        membership = _tab_staff()
        owner = membership.by_member_reference(reference) or membership.by_path(reference)
        target = owner.current_session if owner is not None else reference
        rows = self.panes()
        if any(row["pane_id"] == reference for row in rows):
            return reference
        matches = [row["pane_id"] for row in rows if row["session_id"] == target]
        if len(matches) != 1:
            raise HerdrFailure(f"session {target}: pane is unavailable or ambiguous")
        return matches[0]

    @overload
    def open_tab(self, space: str, title: str, cwd: str, environment: dict[str, str], *,
                 member: str = "") -> str: ...

    @overload
    def open_tab(self, space: str, title: str, cwd: str, environment: dict[str, str], *,
                 member: str = "", after_pane: str) -> PlacedForkTab: ...

    @pane_evidence_run()
    def open_tab(self, space: str, title: str, cwd: str, environment: dict[str, str], *,
                 member: str = "", after_pane: str | None = None) -> str | PlacedForkTab:
        """Open a named tab and pane in an existing or new workspace."""
        options = ["--label", title, "--cwd", cwd]
        for key, value in _pane_environment(environment).items():
            options.extend(["--env", f"{key}={value}"])
        with _LayoutLock(self.session):
            saved = saved_layout(self.session)
            position = 0
            move_new_tab = False
            if after_pane is not None:
                source = self.pane_row(after_pane)
                if isinstance(source, pane_reader.NoPane):
                    raise HerdrFailure(f"{after_pane}: source pane is unavailable")
                workspace = source["workspace_id"]
                tabs = self.listed("tab", "--workspace", workspace)
                position = next((index for index, tab in enumerate(tabs, 1)
                                 if tab.get("tab_id") == source.get("tab_id")), 0)
                if not position:
                    raise HerdrFailure(f"{after_pane}: source tab is unavailable")
                move_new_tab = position < len(tabs)
            else:
                workspace = self._workspace_named(space)
                if workspace is None and self._place_saved_workspaces(saved, frozenset({space})):
                    workspace = self._workspace_named(space)
            if workspace is not None:
                result = self.result("tab", "create", "--workspace", workspace, *options, "--no-focus")
            else:
                options[1] = space
                result = self.result("workspace", "create", *options, "--no-focus")
                created = pane_reader.json_object(result.get("workspace"), "created workspace")
                self.created_workspaces[space] = pane_reader.json_text(created.get("workspace_id"), "workspace id")
                tab = pane_reader.json_text(pane_reader.json_object(result.get("tab"), "herdr workspace tab").get("tab_id"), "herdr tab id")
                _ = self.run("tab", "rename", tab, title)
            root_pane = pane_reader.json_object(result.get("root_pane"), "herdr tab root pane")
            pane = pane_reader.json_text(root_pane.get("pane_id"), "herdr tab root pane id")
            terminal = ""
            if after_pane is not None:
                if pane == after_pane:
                    raise HerdrFailure(f"{pane}: the fork did not open a separate pane", "wrong_target")
                forget_pane_evidence(self.session, pane)
                terminal = self.command_terminal(pane)
            try:
                _ = self.run("pane", "rename", pane, title)
                if move_new_tab:
                    tab = pane_reader.json_text(pane_reader.json_object(result.get("tab"), "created tab").get("tab_id"), "tab id")
                    _ = self.socket_request("tab.move", tab_id=tab, insert_index=position)
            except (HerdrFailure, OSError, subprocess.SubprocessError):
                if terminal:
                    forget_pane_evidence(self.session, pane)
                    try:
                        closed = self.close_terminal_pane(pane, terminal)
                    except (HerdrFailure, OSError, subprocess.SubprocessError) as error:
                        print(f"herdr {self.session}:{pane}: fork terminal closure is unconfirmed ({error})", file=sys.stderr)
                    else:
                        if not closed:
                            print(f"herdr {self.session}:{pane}: fork terminal closure is unconfirmed", file=sys.stderr)
                raise
            if after_pane is not None:
                return PlacedForkTab(pane, terminal)
            if workspace is not None:
                _ = self._close_placeholders(workspace)
                try:
                    pane = self.order_tabs(workspace, saved, opening_members=((pane, member),) if member else ()).get(pane, pane)
                except (HerdrFailure, OSError, ValueError) as error:
                    print(f"herdr {self.session}: tab order unchanged: {error}", file=sys.stderr)
            self.save_layout()
            return pane

    def _workspace_named(self, space: str, *, record: staff.StaffSnapshot | ReadStaffAtUse = _READ_STAFF_AT_USE,
                         exclude: frozenset[str] = _NO_LAYOUT_EXCLUSIONS,
                         evidence: pane_launch.NativePaneEvidence | pane_launch.ReadNativePanes = pane_launch.ReadNativePanes.CURRENT) -> str | None:
        membership = _tab_staff() if isinstance(record, ReadStaffAtUse) else record
        candidates = self._workspace_candidates(membership, exclude=exclude, evidence=evidence)
        if space in candidates:
            return candidates[space]
        created = self.created_workspaces.get(space)
        if created is not None and any(item.get("workspace_id") == created for item in self.listed("workspace")):
            return created
        producer_space = conf.read_or_repository("staff").text("producer_workspace")
        if space == producer_space:
            return next((pane_reader.json_text(item.get("workspace_id"), "herdr workspace id")
                         for item in self.listed("workspace") if item.get("label") == space), None)
        return None

    @pane_evidence_run()
    def _workspace_candidates(self, membership: staff.StaffSnapshot, *,
                              exclude: frozenset[str] = _NO_LAYOUT_EXCLUSIONS,
                              evidence: pane_launch.NativePaneEvidence | pane_launch.ReadNativePanes = pane_launch.ReadNativePanes.CURRENT) -> dict[str, str]:
        """Read workspace placement once from native owners, retained shells, and marked shells."""
        if isinstance(evidence, pane_launch.ReadNativePanes):
            panes = self.listed("pane")
            scan = self.scan_row_panes(membership, panes)
        else:
            panes = [dict(pane) for pane in evidence.panes]
            scan = evidence.scan
        candidates: dict[str, str] = {}
        for row_id, matches in scan.found.items():
            if row_id in exclude:
                continue
            member = membership.rows_by_id[row_id]
            _ = candidates.setdefault(row_workspace(member, membership, member.name),
                                  pane_reader.json_text(matches[0].get("workspace_id"), "herdr workspace id"))
        run = cast(pane_reader.PaneEvidenceRun, pane_reader.current_pane_evidence.get())
        for pane in panes:
            key = self._pane_evidence_key(pane)
            with run.lock:
                pid = run.shell_processes.get(key)
            if pid is None:
                continue
            try:
                environment = pane_reader.process_environment(pid)
            except (OSError, ValueError, subprocess.SubprocessError):
                continue
            member = membership.by_member_reference(environment.get("CLAUDE_CODE_SESSION_ID", ""))
            member = member or membership.by_member_reference(environment.get("CODEX_THREAD_ID", ""))
            if member is not None and member.id not in exclude:
                _ = candidates.setdefault(row_workspace(member, membership, member.name),
                                      pane_reader.json_text(pane.get("workspace_id"), "herdr workspace id"))
        if panes:
            entries = pane_launch.read(pane_launch.record_directory() / f"{self.session}.json")
            references = {reference.id for entry in entries.values()
                          if isinstance(reference := pane_launch.launch_reference(entry, membership), pane_launch.StaffLaunchReference)}
            for identity in references - exclude:
                member = membership.by_id(identity)
                if member is None:
                    continue
                space = row_workspace(member, membership, member.name)
                matches = pane_launch.reference_panes(pane_launch.StaffLaunchReference(identity), membership, self, entries,
                    evidence=pane_launch.NativePaneEvidence(panes, scan))
                for pane in matches:
                    # The new tab does not exist yet. These panes belong to earlier launches.
                    try:
                        activity = self.pane_activity(pane_reader.json_text(pane.get("pane_id"), "pane id"))
                    except HerdrFailure as error:
                        if error.code == "pane_not_found":
                            continue
                        raise
                    if isinstance(activity, PaneAtShell):
                        _ = candidates.setdefault(space, pane_reader.json_text(pane.get("workspace_id"), "herdr workspace id"))
        return candidates

    def _place_saved_workspaces(self, saved: SavedLayout, selected: frozenset[str]) -> bool:
        """Create only workspaces this restore uses, in their saved order."""
        membership = _tab_staff()
        saved = _member_layout(saved, membership)
        wanted = [space["name"] for space in saved["workspaces"]
                  if space["name"] in selected and space["seen"] >= saved["at"] - LAYOUT_RESTORE_SECONDS]
        candidates = self._workspace_candidates(membership) if wanted else {}
        wanted = [name for name in wanted if name not in candidates and name not in self.created_workspaces]
        if not wanted:
            return False
        for name in wanted:
            _ = self._create_workspace(name)
        return True

    def _create_workspace(self, name: str) -> str:
        result = self.result("workspace", "create", "--label", name, "--cwd", str(Path.home()), "--no-focus")
        tab = pane_reader.json_text(pane_reader.json_object(result.get("tab"), "workspace tab").get("tab_id"), "tab id")
        pane = pane_reader.json_text(pane_reader.json_object(result.get("root_pane"), "workspace pane").get("pane_id"), "pane id")
        _ = self.run("tab", "rename", tab, LAYOUT_PLACEHOLDER)
        _ = self.run("pane", "rename", pane, LAYOUT_PLACEHOLDER)
        self.restore_placeholders.add(pane)
        workspace = pane_reader.json_text(pane_reader.json_object(result.get("workspace"), "created workspace").get("workspace_id"), "workspace id")
        self.created_workspaces[name] = workspace
        return workspace

    def prepare_restore_workspaces(self, selected: frozenset[str]) -> None:
        """Reserve this run's saved workspace positions before any launch."""
        with _LayoutLock(self.session):
            _ = self._place_saved_workspaces(saved_layout(self.session), selected)

    def _close_placeholders(self, workspace: str) -> bool:
        if not self.restore_placeholders:
            return False
        tabs = self.listed("tab", "--workspace", workspace)
        changed = False
        for tab in tabs:
            if tab.get("pane_count") != 1:
                continue
            ident = pane_reader.json_text(tab.get("tab_id"), "herdr tab id")
            owned = [pane for pane in self.listed("pane") if pane.get("tab_id") == ident]
            if len(owned) != 1 or owned[0].get("pane_id") not in self.restore_placeholders:
                continue
            try:
                safe = check_target("", action="close", place=HerdrPlace(
                    self.session, pane_reader.json_text(owned[0].get("pane_id"), "herdr pane id")), client=self)
            except HerdrFailure as error:
                print(f"herdr {self.session}: placeholder retained: {error}", file=sys.stderr)
                continue
            if not safe:
                continue
            # Keep the current tab membership before the close.
            current = self.listed("tab", "--workspace", workspace)
            if not any(tab.get("tab_id") == ident and tab.get("pane_count") == 1 for tab in current):
                continue
            if len(current) == 1:
                _ = self.run("workspace", "close", workspace)
            else:
                _ = self.run("tab", "close", ident)
            self.restore_placeholders.discard(pane_reader.json_text(owned[0].get("pane_id"), "herdr pane id"))
            changed = True
        return changed

    def close_restore_placeholders(self) -> None:
        """Remove unfilled shell placeholders even when their launches failed."""
        with _LayoutLock(self.session):
            for space in self.live_layout():
                _ = self._close_placeholders(space.workspace_id)

    def live_layout(self) -> list[_LiveSpace]:
        """The session's workspaces in order, each with its tab titles in order, placeholders left out."""
        workspaces, tabs = self.listed("workspace"), self.listed("tab")
        spaces: list[_LiveSpace] = []
        for workspace in workspaces:
            ident = pane_reader.json_text(workspace.get("workspace_id"), "herdr workspace id")
            label = workspace.get("label")
            titles = [pane_reader.json_text(tab.get("label"), "herdr tab label") for tab in tabs if tab.get("workspace_id") == ident]
            if isinstance(label, str) and label:
                spaces.append(_LiveSpace(ident, label, titles))
        return spaces

    def save_layout(self, *, record: staff.StaffSnapshot | ReadStaffAtUse = _READ_STAFF_AT_USE,
                    scan: RowPaneScan | pane_reader.ScanAtUse = pane_reader.SCAN_AT_USE) -> None:
        """Save the layout and report a read or write failure on stderr."""
        try:
            self.record_layout(record=record, scan=scan)
        except (HerdrFailure, OSError) as error:
            print(f"herdr {self.session}: layout not saved: {error}", file=sys.stderr)

    @pane_evidence_run()
    def record_layout(self, *, record: staff.StaffSnapshot | ReadStaffAtUse = _READ_STAFF_AT_USE,
                      scan: RowPaneScan | pane_reader.ScanAtUse = pane_reader.SCAN_AT_USE) -> None:
        """Save staff row ids in the native tab order."""
        record = _tab_staff() if isinstance(record, ReadStaffAtUse) else record
        spaces = self.listed("workspace")
        tabs = self.listed("tab")
        scan = self.scan_row_panes(record, self.listed("pane")) if isinstance(scan, pane_reader.ScanAtUse) else scan
        owners = _tab_members(record, scan)
        saved = saved_layout(self.session)
        retained = {tab["staff_id"]: space["name"] for space in saved["workspaces"] for tab in space["tabs"]}
        groups: dict[str, _LiveSpace] = {}
        for space in spaces:
            workspace = pane_reader.json_text(space.get("workspace_id"), "herdr workspace id")
            for tab in tabs:
                member = owners.get(pane_reader.json_text(tab.get("tab_id"), "herdr tab id"))
                if tab.get("workspace_id") != workspace or member is None:
                    continue
                name = (retained[member.id] if scan.unknown and member.id in retained else
                        row_workspace(member, record, str(space.get("label", member.name))))
                group = groups.setdefault(name, _LiveSpace(workspace, name, []))
                if member.id not in group.tabs:
                    group.tabs.append(member.id)
        live = list(groups.values())
        if live:
            if not scan.unknown:
                for space in saved["workspaces"]:
                    space["tabs"] = [item for item in space["tabs"] if record.by_id(staff.StaffId(item["staff_id"])) is not None]
            _write_layout(self.session, merged_layout(saved, live, time.time(), expire=not scan.unknown, record=record))

    def pane_tab(self, pane: str) -> tuple[str, int, SavedMemberTab | UnownedTab]:
        """Read the native member and the current tab position."""
        panes = self.listed("pane")
        selected = next((item for item in panes if item.get("pane_id") == pane), dict[str, object]())
        tabs = [item for item in self.listed("tab") if item.get("workspace_id") == selected.get("workspace_id")]
        index, target = next(((index, item) for index, item in enumerate(tabs, 1)
                              if item.get("tab_id") == selected.get("tab_id")), (0, dict[str, object]()))
        workspace = next((space.get("label") for space in self.listed("workspace")
                          if space.get("workspace_id") == selected.get("workspace_id")), None)
        record = _tab_staff()
        owner = (_tab_members(record, self.scan_row_panes(record, panes)).get(str(target.get("tab_id", "")))
                 if record.rows else None)
        member = (SavedMemberTab(staff_id=owner.id, seen=time.time()) if owner is not None
                  else UnownedTab(pane_reader.json_text(target.get("label"), "herdr tab label")))
        return pane_reader.json_text(workspace, "herdr workspace label"), index, member

    @pane_evidence_run()
    def remember_row_tab(self, row_id: str, pane: str) -> None:
        """Save the position of a tab whose native process proves the member."""
        with _LayoutLock(self.session):
            workspace, index, target = self.pane_tab(pane)
            if isinstance(target, UnownedTab) or target["staff_id"] != row_id:
                return
            self.record_layout()
            saved = saved_layout(self.session)
            _ = _bind_row_tab(saved, workspace, row_id, target, max(0, index - 1))
            _write_layout(self.session, saved)

    def saved_row_tab(self, row_id: str, title: str, fallback_workspace: str,
                      *, record: staff.StaffSnapshot | ReadStaffAtUse = _READ_STAFF_AT_USE) -> NewTab | ExistingPane:
        """Reuse the member's own pane once it is at the shell; open a tab only when it has none."""
        record = _tab_staff() if isinstance(record, ReadStaffAtUse) else record
        member = record.by_id(staff.StaffId(row_id))
        if member is None:
            return NewTab(fallback_workspace, title)
        own = self._own_pane(member, record)
        if own is None:
            return NewTab(row_workspace(member, record, fallback_workspace), title)
        return self._own_pane_at_shell(member, own)

    def _own_pane(self, member: staff.StaffRow, record: staff.StaffSnapshot) -> dict[str, object] | None:
        """The pane that runs the member, else the newest pane launched for it that no other member runs in."""
        panes = self.listed("pane")
        scan = self.scan_row_panes(record, panes)
        entries = pane_launch.read(pane_launch.record_directory() / f"{self.session}.json")
        reference = pane_launch.StaffLaunchReference(member.id)
        own = pane_launch.reference_panes(reference, record, self, entries, evidence=pane_launch.NativePaneEvidence(panes, scan))
        if own:
            return own[0]
        others = [pane for owner, found in scan.found.items() if owner != member.id for pane in found]
        launched = [pane for pane in panes if pane not in others
                    and (entry := entries.get(str(pane.get("pane_id")))) is not None
                    and pane_launch.launch_reference(entry, record) == reference]
        return max(launched, key=lambda pane: entries[str(pane.get("pane_id"))]["written_at"], default=None)

    def _own_pane_at_shell(self, member: staff.StaffRow, pane: dict[str, object]) -> ExistingPane:
        """Wait for the own pane to reach the shell; refuse the start when the time passes first."""
        identity = pane_reader.json_text(pane.get("pane_id"), "pane id")
        if not isinstance(self.pane_activity(identity), PaneAtShell):
            limit = conf.read("shutdown").number("own_pane_shell_seconds")
            if isinstance(self._shell_within(identity, limit), PaneRunning):
                raise OwnPaneNotAtShell(member.name, str(member.current_session), identity, limit)
        return ExistingPane(identity, pane_reader.json_text(pane.get("terminal_id"), "terminal id"))

    def wait_for_shell_after_stop(self, pane: str) -> None:
        """Wait for the wrapper to release the foreground before the close checks the target."""
        settings = conf.read("shutdown")
        seconds = worker_lifecycle.stop_budget(float(settings.text("stop_grace_seconds")),
                                               float(settings.text("kill_grace_seconds")), daemon_client=False)
        try:
            activity = self._shell_within(pane, seconds)
        except HerdrFailure as error:
            if error.code == "pane_not_found":
                return
            raise
        if isinstance(activity, PaneRunning):
            programs = ", ".join(activity.commands) or "unknown program"
            raise HerdrFailure(f"pane {pane} still has foreground work after the stop: {programs}")

    def _shell_within(self, pane: str, seconds: float) -> PaneAtShell | PaneRunning:
        """Return the last observation when the shell takes the foreground or the time expires."""
        end = time.monotonic() + operation_deadline.remaining(seconds)
        while isinstance(activity := self.pane_activity(pane), PaneRunning):
            remaining = end - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(PANE_POLL_SECONDS, remaining))
        return activity

    def producer_row_tab(self, row_id: str, title: str, workspace: str,
                         *, record: staff.StaffSnapshot | ReadStaffAtUse = _READ_STAFF_AT_USE) -> NewTab | ExistingPane:
        """Reuse a producer's shell only in its own tab in the configured workspace."""
        membership = _tab_staff() if isinstance(record, ReadStaffAtUse) else record
        member = membership.by_id(staff.StaffId(row_id))
        own = self._own_pane(member, membership) if member is not None else None
        if member is None or own is None or not self._producer_place(own, workspace):
            return NewTab(workspace, title)
        destination = self._own_pane_at_shell(member, own)
        if self.producer_pane(destination.pane, row_id, workspace, record=membership):
            return destination
        return NewTab(workspace, title)

    def _producer_place(self, pane: dict[str, object], workspace: str) -> bool:
        """The pane is alone in its tab, and the tab is in the producer workspace."""
        panes = self.listed("pane")
        tab = next((tab for tab in self.listed("tab") if tab.get("tab_id") == pane.get("tab_id")), None)
        return (tab is not None and sum(item.get("tab_id") == tab.get("tab_id") for item in panes) == 1
                and any(space.get("label") == workspace and space.get("workspace_id") == tab.get("workspace_id")
                        for space in self.listed("workspace")))

    def producer_pane(self, pane_id: str, row_id: str, workspace: str,
                      *, record: staff.StaffSnapshot | ReadStaffAtUse = _READ_STAFF_AT_USE) -> bool:
        """Accept a producer's recorded shell in its actual tab and configured workspace."""
        record = _tab_staff() if isinstance(record, ReadStaffAtUse) else record
        owner = record.by_id(staff.StaffId(row_id))
        if owner is None or base_kind(owner.kind) != "producer":
            return False
        panes = self.listed("pane")
        own = next((pane for pane in panes if pane.get("pane_id") == pane_id), None)
        if own is None or not isinstance(self.pane_activity(pane_id), PaneAtShell):
            return False
        if not self._producer_place(own, workspace):
            return False
        entries = pane_launch.read(pane_launch.record_directory() / f"{self.session}.json")
        scan = self.scan_row_panes(record, panes)
        matches = pane_launch.reference_panes(pane_launch.StaffLaunchReference(owner.id), record, self, entries,
                                             evidence=pane_launch.NativePaneEvidence(panes, scan))
        if not any(pane.get("pane_id") == pane_id for pane in matches):
            return False
        launch = entries.get(pane_id)
        if launch is not None and record.by_member_reference(pane_launch.reference_id(launch)) != owner:
            return False
        return True

    def _retitle(self, row: dict[str, object], title: str, *, tab: bool) -> bool:
        changed = row.get("label") != title
        if changed:
            _ = self.run("pane", "rename", pane_reader.json_text(row.get("pane_id"), "pane id"), title)
        if tab:
            ident = pane_reader.json_text(row.get("tab_id"), "tab id")
            shown = next((item.get("label") for item in self.listed("tab") if item.get("tab_id") == ident), None)
            if shown != title:
                _ = self.run("tab", "rename", ident, title)
                changed = True
        return changed

    def mark_tab_rename(self, identity: staff.StaffId) -> None:
        """Retain a rename request before the staff name or display labels change."""
        with _LayoutLock(self.session):
            saved = saved_layout(self.session)
            record = _tab_staff()
            changed = False
            for space in saved["workspaces"]:
                for entry in space["tabs"]:
                    member = record.by_member_reference(entry["staff_id"])
                    if member is not None and member.id == identity and not entry.get("sort_after_rename"):
                        entry["sort_after_rename"] = True
                        changed = True
            if changed:
                _write_layout(self.session, saved)

    @pane_evidence_run()
    def retitle(self, pane: str, title: str, *, tab: bool = True) -> bool:
        """Set the pane title and, when requested, its tab title."""
        with _LayoutLock(self.session):
            row = next((row for row in self.listed("pane") if row.get("pane_id") == pane), None)
            if row is None:
                return False
            saved = saved_layout(self.session)
            reorder = False
            owner: staff.StaffRow | None = None
            if tab and (pending := {entry["staff_id"] for space in saved["workspaces"] for entry in space["tabs"]
                                    if entry.get("sort_after_rename")}):
                record = _tab_staff()
                scan = self.scan_row_panes(record, self.listed("pane"))
                owner = _tab_members(record, scan).get(str(row.get("tab_id", "")))
                reorder = owner is not None and owner.id in pending
            changed = self._retitle(row, title, tab=tab)
            if not changed and not reorder:
                return False
            if tab:
                _ = self.order_tabs(pane_reader.json_text(row.get("workspace_id"), "workspace id"), saved)
            if reorder:
                self.record_layout()
                saved = saved_layout(self.session)
                for space in saved["workspaces"]:
                    for entry in space["tabs"]:
                        if owner is not None and entry["staff_id"] == owner.id:
                            _ = entry.pop("sort_after_rename", False)
                _write_layout(self.session, saved)
            else:
                self.save_layout()
            return True

    def _closed_pane_ids(self, missing: set[str]) -> set[str]:
        if not missing:
            return set()
        observed = pane_reader.pane_observations.get()
        if observed is not None:
            _ = observed.replies.pop((self.session, ("pane", "list")), None)
        try:
            return missing - {pane_reader.json_text(row.get("pane_id"), "pane id") for row in self.listed("pane")}
        except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
            return set()


    def _retry_row_pane_session(self, pane: dict[str, object], info: pane_reader.PaneProcessInfoRead,
                                missing: _PaneArgvUnavailable
                                ) -> ClaudePaneSession | CodexPaneSession | pane_reader.PaneSessionsStarting | pane_reader.PaneSessionsChanging:
        shell, foreground = pane_reader.pane_process_ids(info, "native pane processes")
        before = _foreground_start(missing.pid, shell, foreground)
        fresh = info.read_again()
        if (pane_reader.pane_process_ids(fresh, "fresh pane processes") != (shell, foreground)
                or all(process.get("pid") != missing.pid for process in pane_reader.foreground_processes(fresh))):
            return pane_reader.PaneSessionsChanging()
        after = _foreground_start(missing.pid, shell, foreground)
        if isinstance(before, _ForegroundStartUnavailable) or isinstance(after, _ForegroundStartUnavailable):
            raise missing
        if after.generation != before.generation:
            return pane_reader.PaneSessionsChanging()
        try:
            observed = _pane_session(fresh, pane)
        except pane_reader.CodexPaneStarting as error:
            if error.state.pid != missing.owner_pid:
                return pane_reader.PaneSessionsChanging()
            raise
        except _PaneArgvUnavailable as error:
            if (error.pid, error.owner_pid) != (missing.pid, missing.owner_pid):
                return pane_reader.PaneSessionsChanging()
            if error.agent_named and self._within_pane_start(pane, error.kind, error.pid, after):
                return pane_reader.PaneSessionsStarting.AGENT_ARGUMENTS
            raise
        if isinstance(observed, pane_reader.NoForegroundAgent) or observed.pid != missing.owner_pid:
            return pane_reader.PaneSessionsChanging()
        return observed

    def _within_pane_start(self, pane: Mapping[str, object], kind: str, pid: int,
                           start: _ForegroundStart) -> bool:
        limit = _pane_agent_start_limit(pid, self.session, pane.get("terminal_id"), kind)
        return 0 <= start.age_seconds < limit

    def codex_pane_starting(self, pane: str, pid: int) -> bool | None:
        """Check the start limit. Return None if the process age is unknown."""
        try:
            row = self.pane_row(pane)
            if isinstance(row, pane_reader.NoPane):
                return None
            info = pane_reader.json_object(self.result("pane", "process-info", "--pane", pane).get("process_info"),
                               "Codex pane process info")
            shell, foreground = pane_reader.pane_process_ids(info, "Codex pane process info")
            if not any(process.get("pid") == pid for process in pane_reader.foreground_processes(info)):
                return None
            start = _foreground_start(pid, shell, foreground)
            if isinstance(start, _ForegroundStartUnavailable) or not 0 <= start.age_seconds < math.inf:
                return None
            return self._within_pane_start(row, "codex", pid, start)
        except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
            return None

    def _row_pane_sessions(self, pane: dict[str, object], run: pane_reader.PaneEvidenceRun) -> pane_reader.PaneSessions:
        key = self._pane_evidence_key(pane)
        with run.lock:
            if key in run.sessions:
                return run.sessions[key]
            try:
                identity = pane_reader.json_text(pane.get("pane_id"), "pane id")
                arguments = ("pane", "process-info", "--pane", identity)
                info = pane_reader.json_object(self.result(*arguments).get("process_info"), "native pane processes")
                shell, foreground = pane_reader.pane_process_ids(info, "native pane processes")
                try:
                    try:
                        observed = _pane_session(info, pane)
                    except _PaneArgvUnavailable as error:
                        reader = self._pane_process_info(info, identity, math.inf)
                        observed = self._retry_row_pane_session(pane, reader, error)
                except pane_reader.CodexPaneStarting:
                    observed = pane_reader.PaneSessionsStarting.CODEX_IDENTITY
                except HerdrFailure as error:
                    missing = error if isinstance(error, pane_reader.ClaudeEnvironmentUnavailable) else error.__cause__
                    if not isinstance(missing, (pane_reader.NativeRegistryMissing, pane_reader.ClaudeEnvironmentUnavailable)):
                        raise
                    start = _foreground_start(missing.pid, shell, foreground)
                    if not isinstance(start, _ForegroundStart) or not self._within_pane_start(
                            pane, "claude", missing.pid, start):
                        raise
                    observed = (pane_reader.PaneSessionsStarting.CLAUDE_REGISTRY if isinstance(missing, pane_reader.NativeRegistryMissing)
                                else pane_reader.PaneSessionsStarting.CLAUDE_ENVIRONMENT)
                if isinstance(observed, (pane_reader.PaneSessionsStarting, pane_reader.PaneSessionsChanging)):
                    if (snapshot := pane_reader.pane_observations.get()) is not None:
                        _ = snapshot.replies.pop((self.session, arguments), None)
                    return observed
                sessions: pane_reader.PaneSessions = (frozenset() if isinstance(observed, pane_reader.NoForegroundAgent)
                                          else frozenset({observed.session_id}))
                if not sessions and foreground == shell:
                    run.shell_processes[key] = shell
            except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
                if isinstance(error, HerdrFailure) and error.code == "pane_not_found":
                    sessions = pane_reader.PaneProcessNotFound(str(error))
                elif isinstance(error.__cause__, pane_reader.NativeRegistryChanging):
                    sessions = pane_reader.PaneSessionsChanging()
                else:
                    sessions = pane_reader.PaneSessionsUnknown(str(error))
            run.sessions[key] = sessions
            return sessions

    @pane_evidence_run()
    def scan_row_panes(self, record: staff.StaffSnapshot,
                       panes: list[dict[str, object]], *,
                       launches: Mapping[str, pane_launch.PaneLaunch] | None = None) -> RowPaneScan:
        """Match native sessions and report each incomplete observation once."""
        found: dict[staff.StaffId, list[dict[str, object]]] = {}
        unknown: list[UnknownPane] = []
        run = cast(pane_reader.PaneEvidenceRun, pane_reader.current_pane_evidence.get())
        observations = [(pane, self._row_pane_sessions(pane, run)) for pane in panes]
        closed = self._closed_pane_ids({str(pane.get("pane_id", "")) for pane, sessions in observations
                                       if isinstance(sessions, pane_reader.PaneProcessNotFound)})
        for pane, sessions in observations:
            if isinstance(sessions, pane_reader.PaneProcessNotFound):
                key = self._pane_evidence_key(pane)
                if key[1] in closed:
                    sessions = pane_reader.PaneSessionsChanging("pane closed during scan")
                else:
                    uncertain = pane_reader.PaneSessionsUnknown(sessions.reason)
                    if isinstance(run, RestorePaneEvidenceRun):
                        with run.lock:
                            if run.sessions.get(key) is sessions:
                                run.sessions[key] = uncertain
                    sessions = uncertain
            if isinstance(sessions, (pane_reader.PaneSessionsStarting, pane_reader.PaneSessionsChanging, pane_reader.PaneSessionsUnknown)):
                reason = "starting" if isinstance(sessions, pane_reader.PaneSessionsStarting) else sessions.reason
                unread = UnknownPane(str(pane.get("pane_id", "")), str(pane.get("tab_id", "")), reason,
                                     starting=isinstance(sessions, pane_reader.PaneSessionsStarting),
                                     changing=isinstance(sessions, pane_reader.PaneSessionsChanging),
                                     codex_identity_pending=sessions is pane_reader.PaneSessionsStarting.CODEX_IDENTITY)
                unknown.append(unread)
            else:
                for identity in sessions:
                    if (row := record.by_current_session(identity)) is not None:
                        found.setdefault(row.id, []).append(pane)
        if not isinstance(run, RestorePaneEvidenceRun):
            self.report_unknown_panes(record, unknown, run, launches=launches)
        return RowPaneScan(found, unknown)

    def report_unknown_panes(self, record: staff.StaffSnapshot, unknown: list[UnknownPane],
                             run: pane_reader.PaneEvidenceRun, *,
                             launches: Mapping[str, pane_launch.PaneLaunch] | None = None) -> None:
        """Report each persistent problem once. Restore selects the parent tabs first."""
        for unread in unknown:
            if unread.starting or unread.changing:
                continue
            if launches is None:
                try:
                    launches = pane_launch.read_strict(pane_launch.record_directory() / f"{self.session}.json")
                except (OSError, ValueError):
                    launches = {}
            launch = launches.get(unread.pane)
            member = launch.get("staff_id", "") if launch is not None else ""
            if member and member not in record.rows_by_id:
                continue
            notice = (self.session, unread.pane, unread.reason)
            with run.lock:
                if notice in run.reported:
                    continue
                print(f"herdr {self.session}:{unread.pane} tab {unread.tab}: pane evidence is unknown: "
                      + f"{' '.join(unread.reason.splitlines())}; row placement retained", file=sys.stderr)
                run.reported.add(notice)

    @pane_evidence_run()
    def retitle_row(self, row_id: str, *, known: ExistingPane | pane_reader.PaneNotRead = pane_reader.PANE_NOT_READ) -> bool:
        """Set each proved pane's title from its row."""
        record = _tab_staff()
        row = record.by_id(staff.StaffId(row_id))
        if row is None:
            raise HerdrFailure(f"no staff row {row_id!r}")
        title = row.name
        if base_kind(row.kind) == "worker":
            agent_name = cast(Callable[[staff.StaffRow, str], str], import_module("scripts.herdr.worker_panes").agent_name)
            title = agent_name(record.rows_by_id[cast(staff.ReportsTo, row.parent).id], row.name)
        with _LayoutLock(self.session):
            panes = self.listed("pane")
            scan = self.scan_row_panes(record, panes)
            matches = scan.found.get(row.id, [])
            if isinstance(known, ExistingPane):
                saved = next((pane for pane in panes if pane.get("pane_id") == known.pane), None)
                if saved is None or not known.terminal or saved.get("terminal_id") != known.terminal:
                    raise HerdrFailure(f"{known.pane}: the saved terminal changed or is absent")
                if saved not in matches and str(saved.get("label")).startswith(f"{row.name} profile "):
                    matches = [*matches, saved]
            changed = any([self._retitle(pane, title, tab=base_kind(row.kind) != "worker") for pane in matches])
            if changed:
                if base_kind(row.kind) != "worker":
                    for workspace in dict.fromkeys(pane_reader.json_text(pane.get("workspace_id"), "workspace id") for pane in matches):
                        _ = self.order_tabs(workspace, saved_layout(self.session), record=record)
                self.save_layout(record=record, scan=scan)
            return changed

    @pane_evidence_run()
    def move_row_tabs(self, row_id: str, *, record: staff.StaffSnapshot | ReadStaffAtUse = _READ_STAFF_AT_USE) -> bool:
        """Move member tabs and saved bindings into the parent's workspace."""
        record = _tab_staff() if isinstance(record, ReadStaffAtUse) else record
        row = record.by_id(staff.StaffId(row_id))
        parent = record.parent_of(row) if row is not None else None
        if row is None or parent is None:
            raise HerdrFailure(f"staff row {row_id!r} has no parent workspace")
        with _LayoutLock(self.session):
            saved = saved_layout(self.session)
            panes = self.listed("pane")
            scan = self.scan_row_panes(record, panes)
            spaces = self.listed("workspace") if panes else []
            moving = frozenset(member.id for member in (row, *record.find(parent=row.id)))
            workspace = (self._workspace_named(parent.name, record=record, exclude=moving,
                evidence=pane_launch.NativePaneEvidence(panes, scan)) or "") if panes else ""
            focused_space = next((item.get("workspace_id") for item in spaces if item.get("focused") is True), "")
            focused = next((pane_reader.json_text(pane.get("pane_id"), "pane id") for pane in panes
                            if pane.get("focused") is True and pane.get("workspace_id") == focused_space), "")
            changed, bound, placed = bool(scan.unknown), False, False
            visited: set[str] = set()
            try:
                for member in (row, *record.find(parent=row.id)):
                    matches = scan.found.get(member.id, [])
                    for pane in matches:
                        tab = pane_reader.json_text(pane.get("tab_id"), "tab id")
                        if tab in visited:
                            continue
                        visited.add(tab)
                        if pane.get("workspace_id") != workspace:
                            changed = True
                            if not workspace:
                                workspace = self._create_workspace(parent.name)
                            try:
                                moved = self._move_row_tab(pane, workspace, member.name, panes)
                                focused = moved.get(focused, focused)
                                placed = bool(moved) or placed
                            except (HerdrFailure, OSError, ValueError) as error:
                                print(f"herdr {member.id}: tab move is pending: {error}", file=sys.stderr)
                        else:
                            placed = True
                            changed = self._retitle(pane, member.name, tab=True) or changed
                    bound = _bind_row_tab(saved, parent.name, member.id, record=record) or bound
                if bound:
                    _write_layout(self.session, saved)
                if placed:
                    ordered = self.order_tabs(workspace, saved, record=record)
                    focused = ordered.get(focused, focused)
                    changed = bool(ordered) or changed
                    changed = self._close_placeholders(workspace) or changed
            finally:
                if focused:
                    try:
                        current = next((pane for pane in self.listed("pane") if pane.get("pane_id") == focused), None)
                        if current is not None:
                            destination = pane_reader.json_text(current.get("workspace_id"), "workspace id")
                            active = any(space.get("workspace_id") == destination and space.get("focused") is True
                                         for space in self.listed("workspace"))
                            if not active:
                                self.focus_workspace(destination)
                            if not active or current.get("focused") is not True:
                                _ = self.run("tab", "focus", pane_reader.json_text(current.get("tab_id"), "tab id"))
                    except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
                        detail = str(error).replace("\n", " ")
                        print(f"herdr {self.session}: focus restore failed: {detail}; tab move result retained", file=sys.stderr)
            return changed or bound

    def _move_row_tab(self, selected: dict[str, object], workspace: str, title: str,
                      panes: list[dict[str, object]]) -> dict[str, str]:
        """Replay the exported split tree without creating terminals."""
        tab = pane_reader.json_text(selected.get("tab_id"), "tab id")
        layout = pane_reader.json_object(self.socket_request("layout.export", tab_id=tab).get("layout"), "exported layout")
        if layout.get("zoomed") is True:
            print(f"herdr {tab}: tab is zoomed; unzoom it and run again", file=sys.stderr)
            return {}
        plan: list[tuple[str, str, str, str]] = []
        leaves: list[str] = []
        def visit(value: object) -> str:
            node = pane_reader.json_object(value, "layout node")
            if node.get("type") == "pane":
                pane = pane_reader.json_text(node.get("pane_id"), "layout pane id")
                leaves.append(pane)
                return pane
            direction, ratio = node.get("direction"), node.get("ratio")
            if (node.get("type") != "split" or direction not in ("right", "down")
                    or isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not 0 < ratio < 1):
                raise HerdrFailure("tab split tree is invalid")
            position = len(plan)
            first, second = visit(node.get("first")), visit(node.get("second"))
            plan.insert(position, (second, first, str(direction), str(ratio)))
            return first
        first = visit(layout.get("root"))
        members = {pane_reader.json_text(pane.get("pane_id"), "pane id") for pane in panes if pane.get("tab_id") == tab}
        if len(leaves) != len(set(leaves)) or set(leaves) != members:
            raise HerdrFailure("tab split tree does not match its panes")
        moved: dict[str, str] = {}
        try:
            result = self._move_pane(first, "--new-tab", "--workspace", workspace)
            new_tab = pane_reader.json_text(pane_reader.json_object(result.get("created_tab"), "moved tab").get("tab_id"), "tab id")
            moved[first] = pane_reader.json_text(pane_reader.json_object(result.get("pane"), "moved pane").get("pane_id"), "pane id")
            for pane, anchor, direction, ratio in plan:
                result = self._move_pane(pane, "--tab", new_tab, "--split", direction,
                    "--target-pane", moved[anchor], "--ratio", ratio, "--no-focus")
                moved[pane] = pane_reader.json_text(pane_reader.json_object(result.get("pane"), "moved pane").get("pane_id"), "pane id")
            _ = self.run("tab", "rename", new_tab, title)
        except (HerdrFailure, OSError, ValueError) as error:
            if not moved:
                raise
            left = ", ".join(pane for pane in leaves if pane not in moved) or "none"
            print(f"herdr {tab}: split was lost; panes left behind: {left}; {error}", file=sys.stderr)
        return moved

    def _move_pane(self, pane: str, *arguments: str) -> dict[str, object]:
        result = pane_reader.json_object(self.result("pane", "move", pane, *arguments).get("move_result"), "pane move")
        changed = result.get("changed")
        if changed is None:
            key, flag = ("workspace_id", "--workspace") if "--workspace" in arguments else ("tab_id", "--tab")
            destination = arguments[arguments.index(flag) + 1]
            moved = pane_reader.json_object(result.get("pane"), "moved pane").get("pane_id")
            changed = any(row.get("pane_id") == moved and row.get(key) == destination for row in self.listed("pane"))
        if changed is not True:
            raise HerdrFailure(f"pane {pane} did not move: {result.get('reason', 'unknown reason')}")
        return result

    def order_tabs(self, workspace: str, saved: SavedLayout,
                   *, record: staff.StaffSnapshot | ReadStaffAtUse = _READ_STAFF_AT_USE,
                   opening_members: Sequence[tuple[str, str]] = ()) -> dict[str, str]:
        """Order existing tabs and return the unchanged pane ids of moved tabs."""
        tabs = self.listed("tab", "--workspace", workspace)
        if len(tabs) < 2:
            return {}
        panes = self.listed("pane")
        panes_of: dict[str, list[str]] = {}
        for pane in panes:
            tab = pane_reader.json_text(pane.get("tab_id"), "herdr pane tab id")
            panes_of.setdefault(tab, []).append(pane_reader.json_text(pane.get("pane_id"), "herdr pane id"))
        membership = _tab_staff() if isinstance(record, ReadStaffAtUse) else record
        scan = self.scan_row_panes(membership, panes)
        owners = _tab_members(membership, scan)
        for pane_id, member_id in opening_members:
            member = membership.by_id(staff.StaffId(member_id))
            pane = next((pane for pane in panes if pane.get("pane_id") == pane_id), None)
            if member is not None and pane is not None:
                owners[pane_reader.json_text(pane.get("tab_id"), "herdr pane tab id")] = member
        keys = [owners[tab_id].id if tab_id in owners else tab_id
                for tab in tabs if (tab_id := pane_reader.json_text(tab.get("tab_id"), "herdr tab id"))]
        units = {row.id for row in staff.active(membership, "unit")}
        parents = {row.parent.id for row in owners.values() if row.id in units and isinstance(row.parent, staff.ReportsTo)}
        first = next((key for key in keys if key in parents), "")
        if not first:
            first = next((key for key in keys if (member := membership.by_id(staff.StaffId(key))) is not None
                          and member.kind == "showrunner"), "")
        stored = [entry for space in saved["workspaces"] for entry in space["tabs"] if entry["staff_id"] in keys
                  and not entry.get("sort_after_rename")]
        order = tab_order(first, keys, stored, units, record=membership)
        current = list(range(len(tabs)))
        moved: dict[str, str] = {}
        for position, index in enumerate(order):
            previous = current.index(index)
            if previous == position:
                continue
            tab = pane_reader.json_text(tabs[index].get("tab_id"), "tab id")
            _ = self.socket_request("tab.move", tab_id=tab, insert_index=position)
            current.insert(position, current.pop(previous))
            moved.update((pane, pane) for pane in panes_of.get(tab, []))
        return moved

    @pane_evidence_run()
    def sort_tabs(self) -> WorkspacesKeptForSplitTabs:
        """Sort every workspace and preserve its panes and splits."""
        with _LayoutLock(self.session):
            membership = _tab_staff()
            for space in self.live_layout():
                _ = self.order_tabs(space.workspace_id, SavedLayout(at=0.0, workspaces=[]), record=membership)
            self.save_layout(record=membership)
        return WorkspacesKeptForSplitTabs([])

    def close_tab_of(self, pane: str) -> None:
        """Close only the selected shell for outside callers."""
        _ = self.close_pane(pane, target="")

    def check_empty_shell_pane(self, row: pane_reader.PaneIdentity, info: dict[str, object], *, terminal: str) -> None:
        """Require the same terminal, an idle shell and an empty prompt."""
        pane = row["pane_id"]
        if not terminal or row.get("terminal_id") != terminal:
            raise HerdrFailure("the terminal changed or has no ID")
        foreground = pane_reader.pane_foreground(HerdrPlace(self.session, pane), info)
        if isinstance(foreground, pane_reader.PaneWithNonAgentForeground):
            programs = ", ".join(f"{process.command} (process {process.pid})" for process in foreground.processes)
            raise HerdrFailure(f"a program runs in the foreground: {programs}")
        if isinstance(foreground, pane_reader.UnknownPaneOwner):
            raise HerdrFailure(f"the foreground process is unknown: {foreground.reason}")
        if not isinstance(foreground, pane_reader.ObservedEmpty):
            raise HerdrFailure("an agent runs in the tab")
        children = _startup_processes(PaneShell(foreground.shell_pid), "claude", set())
        if isinstance(children, PaneProcessesUnreadable):
            raise HerdrFailure("the shell's child processes are unknown")
        if isinstance(children, AgentProcessPresent):
            raise HerdrFailure("an agent runs in the tab")
        if isinstance(children, PaneRunning):
            raise HerdrFailure("the shell has a background job")
        try:
            screen = self.read(pane, 10, joined=True, ansi=True)
        except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
            raise HerdrFailure(f"cannot read the screen: {error}") from error
        empty = re.compile(r"[^>%$#❯]*(?<!\s)[%$#❯]")
        if empty.fullmatch(plain_screen(screen).rstrip().split("\n")[-1]):
            return
        # Before the bold reverse zsh mark, accept spaces or status text without a background.
        # Status text also needs an empty Codex input box, with a background on the row above.
        lines = screen.rstrip("\r\n ").split("\n")
        mark = re.search(r"\x1b\[1m\x1b\[7m%\x1b\[0m +", lines[-1])
        if (mark and empty.fullmatch(plain_screen(lines[-1][mark.end():]))
                and _safe_zsh_prefix(lines, mark.start())):
            return
        raise HerdrFailure("the last line is not an empty prompt; it can hold unsent text")

    def require_empty_shell_close(self, pane: str, *, terminal: str) -> None:
        """Raise a failure if the saved terminal stays open."""
        row = self.pane_row(pane)
        if isinstance(row, pane_reader.NoPane):
            if self._pane_closed(pane, terminal):
                return
            raise HerdrFailure("the terminal moved")
        forget_pane_evidence(self.session, pane)
        info = pane_reader.json_object(self.result("pane", "process-info", "--pane", pane).get("process_info"),
                                       "pane process info")
        self.check_empty_shell_pane(row, info, terminal=terminal)
        if not self.close_tab_confirmed(pane, terminal=terminal):
            raise HerdrFailure("Herdr could not confirm closure")

    def close_empty_shell_pane(self, pane: str, *, terminal: str) -> bool:
        """Close only the saved terminal at an empty shell prompt."""
        try:
            self.require_empty_shell_close(pane, terminal=terminal)
            return True
        except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"anomaly: {self.session}:{pane}: pane retained: {error}", file=sys.stderr)
            return False

    def close_tab_confirmed(self, pane: str, *, target: str = "", terminal: str = "") -> bool:
        """Return true only after the selected pane and terminal are absent."""
        row = self.pane_row(pane)
        if isinstance(row, pane_reader.NoPane):
            return self._pane_closed(pane, terminal)
        terminal = terminal or row.get("terminal_id", "")
        if not check_target(target, action="close", place=HerdrPlace(self.session, pane),
                            terminal=terminal, pane_info=row, client=self):
            return False
        return self._close_pane(pane) and self._pane_closed(pane, terminal)

    def close_terminal_pane(self, pane: str, terminal: str) -> bool:
        """Close the matching terminal and confirm its removal without a process check."""
        if not terminal:
            return False
        row = self.pane_row(pane)
        if isinstance(row, pane_reader.NoPane):
            return self._pane_closed(pane, terminal)
        if row.get("terminal_id") != terminal:
            return False
        return self._close_pane(pane) and self._pane_closed(pane, terminal)

    def _pane_closed(self, pane: str, terminal: str) -> bool:
        if any(row["pane_id"] == pane or terminal and row.get("terminal_id") == terminal for row in self.panes()):
            print(f"herdr {self.session}:{pane}: closure is pending; record retained", file=sys.stderr)
            return False
        return True

    def close_retained_pane(self, pane: str, *, terminal: str = "", target: str = "") -> bool:
        """Close the selected session and retire its record after closure."""
        path = pane_launch.record_directory() / f"{self.session}.json"
        try:
            original = pane_launch.read_valid_entries(path).get(pane)
        except (OSError, ValueError) as error:
            print(f"herdr {self.session}:{pane}: legacy record is unknown: {error}", file=sys.stderr)
            original = None
        rows = self.listed("pane")
        selected = next((row for row in rows if row.get("pane_id") == pane), None)
        if selected is not None:
            observed = pane_reader.json_text(selected.get("terminal_id", ""), "herdr terminal id")
            if not observed or terminal and terminal != observed:
                raise HerdrFailure(f"{pane}: terminal identity changed; would close another terminal", "wrong_target")
            terminal = observed
        if not target and original is not None:
            if "staff_id" in original:
                owner = staff.initial_snapshot().by_id(staff.StaffId(original["staff_id"]))
                if owner is not None:
                    target = str(owner.current_session)
            else:
                target = original["session_id"]
        if not self.close_tab_confirmed(pane, target=target, terminal=terminal):
            return False
        if original is not None:
            try:
                pane_launch.retire_launch(path, original["pane_id"], original)
            except (OSError, ValueError) as error:
                print(f"herdr {self.session}:{pane}: legacy record retained: {error}", file=sys.stderr)
        return True

    def focus_tab_of(self, pane: str) -> None:
        """Show the tab holding `pane`, and its workspace, in the session's attached clients."""
        for row in self.listed("pane"):
            if row.get("pane_id") == pane:
                self.focus_workspace(pane_reader.json_text(row.get("workspace_id"), "herdr pane workspace id"))
                _ = self.run("tab", "focus", pane_reader.json_text(row.get("tab_id"), "herdr pane tab id"))
                return
        raise HerdrFailure(f"herdr pane {pane} is not open in session {self.session}")

    def focus_workspace(self, workspace_id: str) -> None:
        """Show a workspace in the session's attached clients."""
        _ = self.run("workspace", "focus", workspace_id)

    def close_startup_workspaces(self, restored_workspace: str) -> None:
        """Remove only untouched home shells left by this restore's attach window."""
        candidates = [_workspace_startup_state(item) for item in self.listed("workspace")]
        for candidate in candidates:
            if candidate.workspace_id == restored_workspace:
                continue
            # A previous close can take long enough for another shell to receive input.
            workspaces = [_workspace_startup_state(item) for item in self.listed("workspace")]
            raw_panes = self.listed("pane")
            panes = [_pane_startup_state(item) for item in raw_panes]
            if any(workspace.workspace_id == candidate.workspace_id and _untouched_startup_shell(workspace, panes)
                   for workspace in workspaces):
                members = [pane_reader.json_object(item, "herdr pane") for item in raw_panes
                           if pane_reader.json_object(item, "herdr pane").get("workspace_id") == candidate.workspace_id]
                if not members:
                    print(f"herdr {self.session}: workspace {candidate.workspace_id} has unknown panes; workspace retained", file=sys.stderr)
                    continue
                try:
                    if all(check_target("", action="close",
                                        place=HerdrPlace(self.session, pane_reader.json_text(pane.get("pane_id"), "herdr pane id")),
                                        pane_info=cast(pane_reader.PaneIdentity, cast(object, pane)), client=self) for pane in members):
                        _ = self.run("workspace", "close", candidate.workspace_id)
                except HerdrFailure as error:
                    print(f"herdr {self.session}: workspace {candidate.workspace_id} retained: {error}", file=sys.stderr)

    def foreground_launch(self, pane: str, kind: Literal["claude", "codex"]) -> ForegroundLaunch:
        """Read the command and environment of the current native session."""
        info = pane_reader.json_object(self.result("pane", "process-info", "--pane", pane).get("process_info"),
                           "producer process info")
        row = self.pane_row(pane)
        if isinstance(row, pane_reader.NoPane):
            raise HerdrFailure("producer pane is unavailable")
        owner = _require_foreground_kind(pane_reader.foreground_pane_owner(info), kind)
        observed = pane_reader.read_foreground_pane_owner(owner, row)
        folder = pane_reader.json_text(owner.cwd, "producer folder")
        if (not Path(folder).is_absolute() or observed.environment.get("HERDR_PANE_ID") != pane
                or observed.environment.get("HERDR_SESSION", "default") != self.session):
            raise HerdrFailure("producer process does not match its pane")
        current = self.native_pane_process(pane, kind, pane_reader.PROGRAM_TIMEOUT_SECONDS, pane_row=row)
        if current != observed:
            raise HerdrFailure("producer process changed before admission")
        return ForegroundLaunch(observed, owner.pid, folder, owner.arguments)

    def producer_admission_launch(self, pane: str, kind: Literal["claude", "codex"]) -> pane_launch.CurrentLaunch:
        """Read the native identity and launch evidence before producer admission."""
        observed = self.foreground_launch(pane, kind)
        environment = observed.process.environment
        entry = pane_launch.launch(pane, observed.process.current_identity, observed.cwd, environment,
                                   observed.arguments, kind=kind)
        entry["config_dir"] = environment.get("CODEX_HOME" if kind == "codex" else "CLAUDE_CONFIG_DIR") or str(
            Path.home() / (".codex" if kind == "codex" else ".claude"))
        entry.update(pid=observed.pid, proc_start=observed.process.started)
        return entry

    def codex_launch(self, pane: str,
                     arguments: Sequence[str] | CodexArgumentsSource = CodexArgumentsSource.FOREGROUND) -> pane_launch.CurrentLaunch:
        """Read one Codex launch from its exact foreground process."""
        forget_pane_evidence(self.session, pane)
        info = pane_reader.json_object(self.result("pane", "process-info", "--pane", pane).get("process_info"),
                           "Codex launch process info")
        return self._codex_launch(pane, info, arguments)

    def _codex_launch(self, pane: str, info: dict[str, object],
                      arguments: Sequence[str] | CodexArgumentsSource) -> pane_launch.CurrentLaunch:
        owner = pane_reader.foreground_pane_owner(info)
        if not isinstance(owner, pane_reader.ProvedCodexForeground):
            reason = f": {owner.reason}" if isinstance(owner, pane_reader.UnprovedForegroundOwner) else ""
            raise ValueError(f"Codex launch has no unique foreground process{reason}")
        argv = owner.arguments
        if isinstance(arguments, CodexArgumentsSource):
            arguments = argv[2:] if Path(argv[0]).name in {"node", "nodejs"} else argv[1:]
        row = self.pane_row(pane)
        report = "" if isinstance(row, pane_reader.NoPane) else pane_reader.pane_session(row)
        observed = pane_reader.native_process(owner.pid, "codex", report)
        session_id, started, environment = observed.identity.id, observed.started, observed.environment
        cwd = pane_reader.json_text(owner.cwd, "Codex launch cwd")
        if not Path(cwd).is_absolute():
            raise ValueError("Codex launch working folder is unavailable")
        command = member_launch.codex_command(arguments, environment=legacy_identity.without_legacy_identity(environment))
        entry = pane_launch.launch(pane, session_id, cwd, command.environment, command.argv, kind="codex")
        entry["pid"], entry["proc_start"] = owner.pid, started
        return entry

    def start_agent(self, name: str, pane: str, kind: str, agent_arguments: list[str],
                    opening: OpeningPrompt | NoOpeningPrompt, timeout_ms: int, *,
                    publication: LaunchPublicationTiming = LaunchPublicationTiming.ON_START,
                    claude_pane: ClaudePaneLaunch | ClaudePaneData = ClaudePaneData.LOOK_UP_MEMBER,
                    codex_switch_terminal: str = "",
                    restart_pane: ScopedRestartPane | RegularPaneStart = RegularPaneStart.CURRENT,
                    ) -> PromptSubmitOutcome | PromptSubmissionNotRequired:
        """Start once, then prove the opening prompt arrived as this session's user turn."""
        with reboot_lock():
            return self._start_agent(name, pane, kind, agent_arguments, opening, timeout_ms, publication, claude_pane,
                                     codex_switch_terminal=codex_switch_terminal, restart_pane=restart_pane)

    def _claude_pane_member(self, name: str, arguments: list[str]) -> session_folder.Member | session_folder.FolderOwner:
        flags = claude_flags.parse_claude_flags(arguments[:arguments.index("--")] if "--" in arguments else arguments)
        reference = flags.value(claude_flags.RESUME_FLAGS | {"--session-id"})
        membership = _tab_staff()
        owner = membership.resolve_member_reference(reference) if reference else membership.resolve_member_reference(name)
        if not isinstance(owner, staff.StaffRow) and reference:
            owner = membership.resolve_member_reference(name)
        return (session_folder.member_for(owner, membership) if isinstance(owner, staff.StaffRow)
                else session_folder.FolderOwner.UNSTAFFED)

    def _pane_holds_name(self, agent_name: str, pane: str, terminal: str) -> bool:
        """Return if Herdr keeps the name for this terminal. Refuse a different holder."""
        try:
            with operation_deadline.within(time.monotonic() + _STARTUP_QUERY_SECONDS):
                agent = pane_reader.json_object(self.result("agent", "get", agent_name).get("agent"), "herdr agent get")
        except HerdrFailure as error:
            if error.code != "agent_not_found":
                raise
            return False
        agent_terminal = agent.get("terminal_id")
        if (agent.get("pane_id") != pane if agent_terminal is None else agent_terminal != terminal):
            raise HerdrFailure(f"{agent_name}: agent name is taken", "agent_name_taken")
        return True

    def _start_claude(self, name: str, pane: str, arguments: list[str],
                      source: ClaudePaneLaunch | ClaudePaneData, deadline: float, *, program: str,
                      restart_pane: ScopedRestartPane | RegularPaneStart = RegularPaneStart.CURRENT) -> None:
        """Start Claude in the pane and observe its composer or command exit."""
        with operation_deadline.within(deadline):
            member = source.member if isinstance(source, ClaudePaneLaunch) else self._claude_pane_member(name, arguments)
            terminal = source.terminal if isinstance(source, ClaudePaneLaunch) else ""
            agent_name = _agent_name(name)
            with operation_deadline.within(time.monotonic() + _STARTUP_QUERY_SECONDS):
                terminal = terminal or self.command_terminal(pane)
            _ = self._pane_holds_name(agent_name, pane, terminal)
            member_args = ["--member", member.id, member.name] if isinstance(member, session_folder.Member) else []
            helper = str(Path(nix_env.__file__).resolve())
            # A new pane can close before the caller sees the launch error.
            with tempfile.TemporaryDirectory(prefix="herdr-claude-") as directory:
                failure = Path(directory) / "trust-error"
                command = [helper, "exec-claude", "--prepared", "--trust-error", str(failure),
                           *member_args, "--", program, *arguments]
                try:
                    self._start_in_shell(name, pane, "claude", terminal, command, deadline, restart_pane)
                except (HerdrFailure, OSError, subprocess.SubprocessError) as error:
                    if failure.is_file():
                        raise HerdrFailure(failure.read_text(), "claude_trust") from error
                    raise

    def _start_in_shell(self, name: str, pane: str, kind: Literal["claude", "codex"], terminal: str,
                        command: list[str], deadline: float,
                        restart_pane: ScopedRestartPane | RegularPaneStart) -> None:
        with operation_deadline.within(deadline):
            agent_name = _agent_name(name)
            label = "Claude" if kind == "claude" else "Codex"
            marker = "herdr-exit-" + secrets.token_hex(8)
            if isinstance(restart_pane, ScopedRestartPane):
                command = restart_pane.command(command)
            load = _restart_native_load.get()
            if load is not None:
                load.submitted()
            self.run_in_pane(pane, command, terminal=terminal, exit_marker=marker)
            claude_seen = False
            while True:
                condition = f"Herdr has not reported {label}"
                try:
                    agent = load.observe(self, pane, kind) if load is not None else {}
                    if kind == "claude" and agent.get("agent") == kind:
                        claude_seen = True
                    status = AgentStatus.decode(agent.get("agent_status", "unknown"))
                    if load is None or status in (AgentStatus.EXITED, AgentStatus.STOPPED, AgentStatus.DEAD):
                        self._check_start_exit(pane, marker)
                    if load is None:
                        with operation_deadline.within(time.monotonic() + _STARTUP_QUERY_SECONDS):
                            agent = pane_reader.json_object(self.result("agent", "get", pane).get("agent"), "herdr agent get")
                            if kind == "claude" and agent.get("agent") == kind:
                                claude_seen = True
                            forget_pane_evidence(self.session, pane)
                            row = self.pane_row(pane)
                            if isinstance(row, pane_reader.NoPane) or row.get("terminal_id") != terminal:
                                raise HerdrFailure(f"{pane}: the terminal changed", "wrong_target")
                    elif (load.identity and (status is AgentStatus.UNKNOWN or agent.get("agent") is None)
                          and self._restart_identity(pane, kind, agent, load.identity)):
                        with operation_deadline.within(time.monotonic() + _STARTUP_QUERY_SECONDS):
                            agent = pane_reader.json_object(self.result("agent", "get", pane).get("agent"), "herdr agent get")
                        if agent.get("agent") == kind:
                            load.record("native load observed", time.monotonic() - load.began)
                    if agent and agent.get("terminal_id", terminal) != terminal:
                        raise HerdrFailure(f"{pane}: the terminal changed", "wrong_target")
                    if agent.get("agent") == kind:
                        claude_seen = kind == "claude"
                        status = AgentStatus.decode(agent.get("agent_status"))
                        condition = f"{label} reports {status.value}"
                        if status == AgentStatus.BLOCKED:
                            raise HerdrFailure(f"{name}: {label} is blocked during startup", "agent_not_ready")
                        if status.idle and (load is None or agent.get("interactive_ready", True) is True):
                            with operation_deadline.within(time.monotonic() + _STARTUP_QUERY_SECONDS):
                                ready = isinstance(self.composer(pane, codex=True) if kind == "codex"
                                                   else self.composer(pane), ComposerInput)
                            if ready:
                                if load is not None:
                                    if self.command_terminal(pane) != terminal:
                                        raise HerdrFailure(f"{pane}: the terminal changed", "wrong_target")
                                    load.composer_ready()
                                with operation_deadline.within(time.monotonic() + _STARTUP_QUERY_SECONDS):
                                    if isinstance(restart_pane, ScopedRestartPane):
                                        restart_pane.observe_start()
                                        self.check_command_target(pane, terminal, target=restart_pane.identity,
                                                                  codex=kind == "codex")
                                    _ = self.run("agent", "rename", pane, agent_name)
                                return
                            condition = f"{label} has no visible composer"
                except HerdrFailure as error:
                    if error.code != "agent_not_found" and not isinstance(error.__cause__, subprocess.TimeoutExpired):
                        if (claude_seen and not isinstance(error, AgentExited)
                                and error.code not in {"agent_not_ready", "wrong_target", "claude_trust"}):
                            raise HerdrFailure(str(error), "agent_not_ready") from error
                        raise
                    condition = str(error)
                except TimeoutError:
                    condition = "The startup query timed out"
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RetainedStartupDeadline(f"{name}: {condition}", terminal)
                time.sleep(min(PANE_POLL_SECONDS, remaining))

    def _check_start_exit(self, pane: str, marker: str) -> None:
        with operation_deadline.within(time.monotonic() + _STARTUP_QUERY_SECONDS):
            screen = self.run("pane", "read", pane, "--source", "recent", "--lines", "100")
        if any(line.strip() == marker for line in screen.splitlines()):
            raise AgentExited(self.session, pane)

    def _start_agent(self, name: str, pane: str, kind: str, agent_arguments: list[str],
                     opening: OpeningPrompt | NoOpeningPrompt, timeout_ms: int, publication: LaunchPublicationTiming,
                     claude_pane: ClaudePaneLaunch | ClaudePaneData, *, codex_switch_terminal: str = "",
                     restart_pane: ScopedRestartPane | RegularPaneStart = RegularPaneStart.CURRENT,
                     ) -> PromptSubmitOutcome | PromptSubmissionNotRequired:
        forget_pane_evidence(self.session, pane)
        _check_agent_arguments(kind, agent_arguments)
        _timeout(timeout_ms)
        launched_at = datetime.now(timezone.utc)
        deadline = time.monotonic() + operation_deadline.remaining(timeout_ms / 1000)
        attempt_timeout_ms = min(timeout_ms, _AGENT_START_TIMEOUT_MAXIMUM_MS)
        resuming = "--resume" in agent_arguments or kind == "codex" and "resume" in agent_arguments
        if isinstance(opening, OpeningPrompt):
            opening = opening.prepare_for_launch(launched_at)
        try:
            if kind == "claude":
                try:
                    program = nix_env.caller_claude_program("claude")
                except OSError as error:
                    return AgentNotStarted(str(error))
                try:
                    if isinstance(restart_pane, ScopedRestartPane):
                        self._start_claude(name, pane, agent_arguments, claude_pane, deadline,
                                           program=program, restart_pane=restart_pane)
                    else:
                        self._start_claude(name, pane, agent_arguments, claude_pane, deadline, program=program)
                except (TimeoutError, pane_reader.HerdrLaunchRefused) as error:
                    raise HerdrFailure(f"{name}: Claude did not become ready before the deadline", "agent_not_ready") from error
            elif isinstance(restart_pane, ScopedRestartPane) and kind == "codex":
                command = member_launch.codex_command(agent_arguments, operation="interactive")
                self._start_in_shell(name, pane, "codex", restart_pane.terminal, command.argv, deadline, restart_pane)
            else:
                if kind == "codex":
                    command = member_launch.codex_command(agent_arguments, operation="interactive")
                    kind, agent_arguments = command.program, command.arguments
                agent_name = _agent_name(name)
                while True:
                    if codex_switch_terminal:
                        forget_pane_evidence(self.session, pane)
                        if self.command_terminal(pane) != codex_switch_terminal:
                            raise HerdrFailure(f"{pane}: the switch terminal changed", "wrong_target")
                    try:
                        # Herdr keeps the name of the stopped agent until it sees the shell.
                        if codex_switch_terminal and (
                                self._pane_holds_name(agent_name, pane, codex_switch_terminal)
                                or deadline <= time.monotonic()):
                            raise HerdrFailure(f"{agent_name}: the name was not free before the start deadline",
                                               "agent_pane_busy")
                        result = self.start_command(
                            self.argv("agent", "start", agent_name, "--kind", kind, "--pane", pane,
                                      "--timeout", str(attempt_timeout_ms), "--", *agent_arguments),
                            kind, pane, max(0, deadline - time.monotonic()),
                        )
                        pane_reader.require_success(result, f"start agent {name}")
                    except HerdrFailure as error:
                        if error.code != "agent_pane_busy" or deadline <= time.monotonic():
                            raise
                        time.sleep(operation_deadline.remaining(min(PANE_POLL_SECONDS, deadline - time.monotonic())))
                        attempt_timeout_ms = min(int((deadline - time.monotonic()) * 1000),
                                                 _AGENT_START_TIMEOUT_MAXIMUM_MS)
                        continue
                    break
                if (load := _restart_native_load.get()) is not None and kind == "codex":
                    load.record("native load observed", time.monotonic() - load.began)
                    load.release()
                    with suppress(HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
                        row = load.observe(self, pane, kind)
                        if (row.get("agent") == "codex"
                                and AgentStatus.decode(row.get("agent_status", "unknown")).idle
                                and row.get("interactive_ready", True) is True
                                and isinstance(self.composer(pane, codex=True), ComposerInput)):
                            load.composer_ready()
        except HerdrFailure as error:
            if error.code == "claude_trust":
                print(error, file=sys.stderr)
                return ClaudeTrustNotWritten(str(error))
            if codex_switch_terminal and error.code == "wrong_target":
                raise
            screen = ""
            if error.code == "agent_not_ready":
                try:
                    with operation_deadline.within(min(deadline, time.monotonic() + _STARTUP_QUERY_SECONDS)):
                        screen = self.run("pane", "read", pane, "--source", "visible")
                except (HerdrFailure, OSError, subprocess.SubprocessError) as screen_error:
                    screen = f"visible screen is unavailable: {screen_error}"
            if publication is LaunchPublicationTiming.ON_START:
                print(f"herdr {name}:{pane}: {error}; session retained", file=sys.stderr)
            if screen:
                print(screen, file=sys.stderr)
            if isinstance(error, RetainedStartupDeadline):
                failure = RetainedAgentStart(str(error), terminal=error.terminal)
            elif kind == "claude" and error.code in {"agent_not_ready", "wrong_target"}:
                failure = ClaudeStartupUnconfirmed(str(error))
            else:
                failure = AgentNotStarted(str(error))
            return _without_prompt_transport(opening, launched_at, failure)
        if kind == "codex" and publication is LaunchPublicationTiming.ON_START:
            try:
                entry = self.codex_launch(pane, agent_arguments)
                entry["name"] = name
                directory = pane_launch.record_directory()
                pane_launch.write(directory / f"{self.session}.json", entry, sources=tuple(directory.glob("*.json")))
            except (pane_reader.CodexPaneStarting, pane_reader.CodexSessionPending) as error:
                reason = "pane is starting"
                if isinstance(error, pane_reader.CodexPaneStarting):
                    if self.codex_pane_starting(pane, error.state.pid) is False:
                        reason = error.reason
                        print(f"herdr {name}:{pane}: {reason}; pane retained", file=sys.stderr)
                elif isinstance(opening, OpeningPrompt):
                    print(f"herdr {name}:{pane}: pane is starting; pane retained", file=sys.stderr)
                return (_without_prompt_transport(opening, launched_at, PromptNotSubmitted(f"{reason}; prompt retained", agent_started=True))
                        if isinstance(opening, OpeningPrompt) else PromptSubmissionNotRequired())
            except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"anomaly: herdr {name}:{pane}: legacy launch publication is unavailable: {error}; launch continues", file=sys.stderr)
        if isinstance(opening, OpeningPrompt):
            try:
                if isinstance(opening.transcript, SessionTranscript):
                    assert isinstance(opening.cursor, TranscriptCursor)
                    with operation_deadline.within(deadline):
                        submitted = self._started_target(name, pane, kind, deadline, opening, opening.cursor)
                else:
                    submitted = self.submit_opening_prompt(pane, opening, launched_at,
                        max(0, int((deadline - time.monotonic()) * 1000)))
            except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
                # The caller keeps the terminal after a timeout and adopts the late session.
                if (isinstance(error, (AgentExited, subprocess.TimeoutExpired))
                        or publication is LaunchPublicationTiming.AFTER_FORK_CHECKS):
                    raise
                if isinstance(error, HerdrFailure) and error.code == "wrong_target" and (codex_switch_terminal or not resuming):
                    raise
                print(f"herdr {name}:{pane}: start incomplete: {error}; pane retained", file=sys.stderr)
                return _without_prompt_transport(opening, launched_at, PromptNotSubmitted(str(error), agent_started=True))
            return replace(submitted, agent_started=True) if isinstance(submitted, PromptNotSubmitted) else submitted
        return PromptSubmissionNotRequired()

    @_target_check_retries()
    def _started_target(self, name: str, pane: str, kind: str, deadline: float,
                        opening: OpeningPrompt, cursor: TranscriptCursor) -> PromptSubmitOutcome:
        """Retry the native identity and pane checks while the agent starts."""
        text = script_prompt(opening.text)
        requested = current = cursor.transcript.session_id
        readers = opening.transcript_cursors(cursor.since)
        gate_sessions: frozenset[str] = frozenset()

        def publish(target: TranscriptCursor, proof: PromptSubmitted | None = None) -> PromptSubmitOutcome:
            opening_now = replace(opening, transcript=target.transcript, cursor=target,
                                  other_transcripts=tuple(reader for reader in readers.values() if reader is not target))
            try:
                _ = opening.before_prompt(target.transcript)
            except Exception as error:
                print(f"herdr {target.transcript.session_id}: staff publication failed: {error}", file=sys.stderr)
                result = proof or _without_prompt_transport(opening_now, cursor.since,
                    PromptNotSubmitted(f"staff publication failed: {error}"))
                return replace(result, publication_error=str(error))
            return proof or self.submit_opening_prompt(pane, opening_now, cursor.since,
                                                       max(0, int((deadline - time.monotonic()) * 1000)))

        pause = PANE_POLL_SECONDS
        while True:
            try:
                current = self.native_session(pane, kind, max(0.1, deadline - time.monotonic())) or current
            except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
                unavailable = f"native session is unavailable: {error}"
                reason = "native session is unavailable; pane retained"
            else:
                _add_transcript_cursors(readers, cursor, (current,))
                unavailable = ""
                reason = "prompt target is unknown; session retained"
                try:
                    ready = not requested or check_target(current, action="keys", place=HerdrPlace(self.session, pane))
                except HerdrFailure as error:
                    if isinstance(error, _WrongNativeTarget):
                        _add_transcript_cursors(readers, cursor, gate_sessions := error.sessions)
                    reason = str(error)
                    break
                if ready:
                    return publish(readers[current])
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(pause, remaining))
            pause = min(pause * 2, START_RETRY_MAX_SECONDS)
        result = _opening_receipt(text, readers.values())
        if isinstance(result, tuple):
            native, proof = result
            return publish(readers[native if native in gate_sessions else current], proof)
        if unavailable:
            print(f"herdr {name}:{pane}: {unavailable}; pane retained", file=sys.stderr)
        return PromptNotSubmitted(reason, state=opening.unconfirmed_state())

    def start_command(self, argv: list[str], kind: str, pane: str,
                      timeout: float) -> subprocess.CompletedProcess[str]:
        """Observe a submitted agent while its CLI waits for interactive readiness."""
        deadline = time.monotonic() + operation_deadline.remaining(timeout)
        operation_deadline.check()
        seen_agent = False
        next_observation = time.monotonic()
        load = _restart_native_load.get()
        if load is not None:
            load.submitted()
        try:
            process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                       env=pane_reader.unmarked_environment())
        except OSError as error:
            raise HerdrFailure(f"{argv[0]}: {error}") from error
        def stopped(reason: BaseException) -> Never:
            process.kill()
            _ = process.communicate()
            raise reason

        with process:
            try:
                while True:
                    # A completed CLI result wins over a deadline or concurrent exit.
                    if process.poll() is not None:
                        stdout, stderr = process.communicate()
                        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(argv, timeout)
                    try:
                        stdout, stderr = process.communicate(timeout=min(0.05, remaining))
                        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
                    except subprocess.TimeoutExpired:
                        pass
                    now = time.monotonic()
                    if now < next_observation or now >= deadline:
                        continue
                    next_observation = now + (PANE_POLL_SECONDS if load is not None else _STARTUP_QUERY_SECONDS)
                    try:
                        if load is not None:
                            report = load.observe(self, pane, kind)
                            if report.get("agent_status") not in ("exited", "stopped", "dead"):
                                seen_agent = seen_agent or report.get("agent") == kind
                                continue
                        observed = self.startup_processes(pane, kind, min(_STARTUP_QUERY_SECONDS, deadline - now)).activity
                    except (HerdrFailure, subprocess.TimeoutExpired, TimeoutError):
                        continue
                    seen_agent = seen_agent or isinstance(observed, AgentProcessPresent)
                    if seen_agent and isinstance(observed, PaneAtShell):
                        if process.poll() is not None:
                            stdout, stderr = process.communicate()
                            return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
                        raise AgentExited(self.session, pane)
            except BaseException as error:
                # Only the waiting CLI is ours; this never signals the pane's process.
                stopped(error)

    def startup_processes(self, pane: str, kind: str, timeout: float) -> PaneStartupObservation:
        forget_pane_evidence(self.session, pane)
        result = pane_reader.run_program(self.argv("pane", "process-info", "--pane", pane), timeout=timeout)
        pane_reader.require_success(result, "startup pane processes")
        payload = pane_reader.json_object(pane_reader.decode_object(result.stdout, "startup pane processes").get("result"), "startup pane result")
        info = pane_reader.json_object(payload.get("process_info"), "startup pane process info")
        shell, foreground = pane_reader.pane_process_ids(info, "startup pane process info")
        processes = pane_reader.foreground_processes(info)
        if foreground == shell:
            activity = PaneAtShell()
        else:
            names: list[object] = []
            for process in processes:
                arguments = pane_reader.foreground_arguments(process)
                if isinstance(arguments, pane_reader.MissingForegroundArguments):
                    continue
                if is_agent_process(arguments, kind):
                    activity = AgentProcessPresent()
                    break
                names.append(process.get("name"))
            else:
                activity = PaneRunning(tuple(pane_reader.json_text(name, "startup process name") for name in names))
        return PaneStartupObservation(PaneShell(shell), activity)

    def native_session(self, pane: str, kind: str, timeout: float, *,
                       pane_row: Mapping[str, object] | pane_reader.PaneNotRead = pane_reader.PANE_NOT_READ) -> str:
        """Prove the backend identity from the exact foreground process."""
        try:
            return self.native_pane_process(pane, kind, timeout, pane_row=pane_row).current_identity
        except ValueError as error:
            raise HerdrFailure(str(error)) from error

    def pane_codex_pid(self, pane: str) -> int:
        """Return the proved foreground Codex PID, or zero when proof is unavailable."""
        info = pane_reader.json_object(self.result("pane", "process-info", "--pane", pane).get("process_info"),
                           "pane process info")
        owner = pane_reader.foreground_pane_owner(info)
        return owner.pid if isinstance(owner, pane_reader.ProvedCodexForeground) else 0

    def native_pane_process(self, pane: str, kind: str, timeout: float, *,
                            pane_row: Mapping[str, object] | pane_reader.PaneNotRead = pane_reader.PANE_NOT_READ) -> pane_reader.NativeAgentProcess:
        """Read the identity and launch environment from one proved foreground process."""
        deadline = time.monotonic() + timeout
        forget_pane_evidence(self.session, pane)
        result = pane_reader.run_program(self.argv("pane", "process-info", "--pane", pane), timeout=timeout)
        pane_reader.require_success(result, "native pane processes")
        payload = pane_reader.json_object(pane_reader.decode_object(result.stdout, "native pane processes").get("result"), "native pane result")
        info = pane_reader.json_object(payload.get("process_info"), "native pane process info")
        owner = _require_foreground_kind(pane_reader.foreground_pane_owner(self._pane_process_info(info, pane, deadline)), kind)
        if isinstance(owner, pane_reader.ProvedCodexForeground) and isinstance(pane_row, pane_reader.PaneNotRead):
            try:
                row = self.pane_row(pane)
                if not isinstance(row, pane_reader.NoPane):
                    pane_row = row
            except HerdrFailure:
                pass
        return pane_reader.read_foreground_pane_owner(owner, {} if isinstance(pane_row, pane_reader.PaneNotRead) else pane_row)

    def pane_agent_process(self, pane: str, terminal: str) -> AgentProcessIdentity:
        """Read the foreground agent identity, then confirm its terminal."""
        forget_pane_evidence(self.session, pane)
        info = pane_reader.json_object(self.result("pane", "process-info", "--pane", pane).get("process_info"),
                           "pane process info")
        owner = pane_reader.foreground_pane_owner(info)
        if isinstance(owner, pane_reader.UnprovedForegroundOwner):
            raise HerdrFailure(f"{pane}: {owner.reason}")
        if isinstance(owner, pane_reader.NoForegroundAgent):
            raise HerdrFailure(f"{pane}: expected one foreground agent process")
        process = agent_process_identity(owner.pid)
        if process is None:
            raise HerdrFailure(f"{pane}: process {owner.pid}: exited")
        row = self.pane_row(pane)
        if isinstance(row, pane_reader.NoPane) or row.get("terminal_id") != terminal:
            raise HerdrFailure(f"{pane}: terminal changed before process selection", "wrong_target")
        return process

    def readiness(self, pane: str) -> WorkerReadiness:
        agent = pane_reader.json_object(self.result("agent", "get", pane).get("agent"), "herdr agent get")
        status = AgentStatus.decode(agent.get("agent_status"))
        ready = agent.get("interactive_ready", True)
        if not isinstance(ready, bool):
            print(f"herdr {self.session}:{pane}: readiness is unknown", file=sys.stderr)
            ready = False
        observation: WorkerReadiness = {"agent_status": status, "interactive_ready": ready}
        if agent.get("agent") == "codex":
            observation["codex"] = True
        return observation

    def prompt_input_state(self, pane: str, *, codex: bool = False) -> PromptInputReady | PromptInputNotReady:
        try:
            observation = self.readiness(pane)
        except (OSError, subprocess.SubprocessError, HerdrFailure):
            return PromptInputNotReady("destination session is still loading")
        status = observation["agent_status"]
        if not observation["interactive_ready"] or not (status == AgentStatus.WORKING or status.idle):
            return PromptInputNotReady("destination session is still loading")
        codex = codex or observation.get("codex", False)
        raw = self._visible_screen(pane)
        screen = plain_screen(raw)
        composer = _composer_input(_pane_composer_region(self, pane, raw, codex=codex))
        if isinstance(composer, ComposerInput):
            if composer.text.strip():
                return PromptInputNotReady("destination composer holds a draft", screen)
            return PromptInputReady(screen, status.idle, codex)
        return PromptInputNotReady("destination has no empty composer", screen)

    def wait_for_prompt_input(self, pane: str, timeout_ms: int, *, codex: bool = False
                              ) -> PromptInputReady | PromptInputTimedOut:
        deadline = time.monotonic() + operation_deadline.remaining(timeout_ms / 1000)
        screen: str | PromptScreenNotRead = PromptScreenNotRead()
        while time.monotonic() < deadline:
            with operation_deadline.within(deadline):
                state = self.prompt_input_state(pane, codex=True) if codex else self.prompt_input_state(pane)
            if isinstance(state.screen, str):
                screen = state.screen
            if isinstance(state, PromptInputReady):
                return state
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(PANE_POLL_SECONDS, remaining))
        return PromptInputTimedOut(screen)

    def _restart_identity(self, pane: str, kind: str, row: Mapping[str, object], target: str) -> bool:
        if kind != "codex":
            return pane_reader.pane_session(row) == target
        try:
            return self.native_session(pane, kind, operation_deadline.remaining(_STARTUP_QUERY_SECONDS),
                                       pane_row=row) == target
        except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
            return False

    def adopt_restart(self, pane: str, start: RetainedAgentStart, target: str, kind: str,
                      opening: OpeningPrompt | NoOpeningPrompt, launched_at: datetime, deadline: float,
                      *, name: str) -> PromptSubmitOutcome | PromptSubmissionNotRequired:
        """Prove the retained terminal and its native conversation before using it."""
        last = start.reason
        batch = _restart_startup_batch.get()
        load = batch.retained_loads.pop((self.session, pane, start.terminal), None) if batch is not None else None
        while time.monotonic() < deadline:
            try:
                with operation_deadline.within(min(deadline, time.monotonic() + _STARTUP_QUERY_SECONDS)):
                    poll = batch.poll(self) if batch is not None else None
                    row = (load.observe(self, pane, kind) if load is not None else
                           poll.panes.get(pane, {}) if poll is not None else {})
                    if row.get("terminal_id", start.terminal) != start.terminal:
                        raise HerdrFailure(f"{pane}: the terminal changed", "wrong_target")
                    status = AgentStatus.decode(row.get("agent_status", "unknown"))
                    legacy_ready = (poll is not None and (status is AgentStatus.UNKNOWN or row.get("agent") is None)
                                    and self._restart_identity(pane, kind, row, target))
                    if poll is None or legacy_ready or (row.get("agent") == kind and status.idle
                                                       and row.get("interactive_ready", True) is True):
                        forget_pane_evidence(self.session, pane)
                        self.check_command_target(pane, start.terminal, target=target, codex=kind == "codex")
                        start = replace(start, agent_started=True)
                        ready = self.prompt_input_state(pane)
                        if isinstance(ready, PromptInputReady) and ready.idle:
                            if load is not None:
                                load.composer_ready()
                            _ = self.run("agent", "rename", pane, _agent_name(name))
                            break
                        last = ready.reason if isinstance(ready, PromptInputNotReady) else "The session is busy"
                    elif poll.failure:
                        last = poll.failure
            except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
                last = str(error)
                if isinstance(error, HerdrFailure) and error.code == "wrong_target":
                    return replace(start, reason=last)
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(PANE_POLL_SECONDS, remaining))
        else:
            return replace(start, reason=last)
        if isinstance(opening, NoOpeningPrompt):
            return PromptSubmissionNotRequired()
        if not isinstance(opening.transcript, SessionTranscript):
            return replace(start, reason="The opening prompt transcript is unknown")
        try:
            with operation_deadline.within(deadline):
                self.check_command_target(pane, start.terminal, target=target, codex=kind == "codex")
                _ = opening.before_prompt(opening.transcript)
                submitted = self.submit_opening_prompt(pane, replace(opening, terminal=start.terminal), launched_at,
                                                       max(0, int((deadline - time.monotonic()) * 1000)))
                return replace(submitted, agent_started=True) if isinstance(submitted, PromptNotSubmitted) else submitted
        except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
            return replace(start, reason=str(error))

    def composer(self, pane: str, *, codex: bool = False) -> ComposerInput | NoComposer:
        """Read the visible input region."""
        return _composer_input(_pane_composer_region(self, pane, self._visible_screen(pane), codex=codex))

    def _visible_screen(self, pane: str) -> str:
        return self.run("pane", "read", pane, "--source", "visible", "--format", "ansi")

    def command_terminal(self, pane: str) -> str:
        row = self.pane_row(pane)
        if isinstance(row, pane_reader.NoPane) or not (terminal := row.get("terminal_id")):
            raise HerdrFailure(f"{pane}: the terminal is unknown")
        return terminal

    def check_command_target(self, pane: str, terminal: str, *, target: str, codex: bool) -> None:
        """Verify the native conversation and terminal."""
        kind = "codex" if codex else "claude"
        if self.native_session(pane, kind, operation_deadline.remaining(pane_reader.PROGRAM_TIMEOUT_SECONDS)) != target:
            raise HerdrFailure(f"{pane}: the conversation changed", "wrong_target")
        if self.command_terminal(pane) != terminal:
            raise HerdrFailure(f"{pane}: the terminal changed", "wrong_target")

    def footer(self, pane: str, *, codex: bool, owner_kind: staff.Kind | None = None,
               target: str = "") -> tuple[str, ...]:
        """Read the footer from the active terminal screen."""
        if pane_reader.pane_observations.get() is not None and not os.environ.get("HERDR_BIN"):
            try:
                reply = self.socket_request("pane.read", pane_id=pane, source="detection")
                screen = pane_reader.json_text(pane_reader.json_object(reply.get("read"), "pane read").get("text"), "pane read text")
            except (OSError, HerdrFailure, ValueError):
                screen = self.run("pane", "read", pane, "--source", "detection")
        else:
            screen = self.run("pane", "read", pane, "--source", "detection")
        composer = _pane_composer_region(self, pane, screen, codex=codex, owner_kind=owner_kind, target=target)
        return tuple(screen.splitlines()[composer.end:]) if isinstance(composer, ComposerRegion) else ()

    def command_footer(self, pane: str, terminal: str, *, target: str, codex: bool,
                       owner_kind: staff.Kind | None = None) -> tuple[str, ...]:
        """Read the footer from the active terminal screen for the verified conversation."""
        footer = self.footer(pane, codex=codex, owner_kind=owner_kind, target=target)
        try:
            self.check_command_target(pane, terminal, target=target, codex=codex)
        except subprocess.TimeoutExpired:
            operation_deadline.check()
            raise
        return footer

    def _check_empty_command_composer(self, pane: str, *, codex: bool) -> None:
        region = _pane_composer_region(self, pane, self._visible_screen(pane), codex=codex)
        if isinstance(region, NoComposer):
            raise HerdrFailure(f"{pane}: the native composer is unknown", "wrong_target")
        if region.input.text:
            raise HerdrFailure("has unsent text", "wrong_target")

    def idle_command(self, pane: str, terminal: str, text: str, *, target: str, codex: bool,
                     allow_working: bool = False) -> None:
        """Submit to an empty composer."""
        record = (script_prompts.prepare_record(pane, text, deadline=worker_lifecycle.effective_deadline())
                  if script_prompts.needs_record(text) else None)
        if record is not None:
            record.publish()
        sent = False
        try:
            ready = self.readiness(pane)
            status = ready["agent_status"]
            if not ready["interactive_ready"] or not (status.idle or allow_working and status == AgentStatus.WORKING):
                if allow_working:
                    raise HerdrFailure(f"{pane}: the pane is not ready for input", "wrong_target")
                raise HerdrFailure(f"{pane}: the pane is not idle", "wrong_target")
            if not codex or allow_working:
                self._check_empty_command_composer(pane, codex=codex)
            self.check_command_target(pane, terminal, target=target, codex=codex)
            self._check_empty_command_composer(pane, codex=codex)
            sent = True
            self._prompt(pane, text)
        except pane_reader.HerdrCommandNotStarted:
            sent = False
            raise
        finally:
            if record is not None:
                if sent:
                    record.trim()
                else:
                    record.path.unlink(missing_ok=True)

    def _wait_for_submit(self, receipt: Callable[[], PromptSubmitted | TranscriptReadable | TranscriptUnreadable],
                         deadline: float) -> PromptSubmitted | None:
        while True:
            result = receipt()
            if isinstance(result, PromptSubmitted):
                return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(PANE_POLL_SECONDS, remaining))

    def _codex_prompt_recipient(self, pane: str, target: str) -> PromptRecipientProcess | PromptRecipientUnavailable:
        """Prove the recipient from the native Codex process in the pane."""
        try:
            row = self.pane_row(pane)
            if isinstance(row, pane_reader.NoPane):
                return PromptRecipientUnavailable("the pane is absent")
            forget_pane_evidence(self.session, pane)
            info = pane_reader.json_object(self.result("pane", "process-info", "--pane", pane).get("process_info"),
                               "prompt recipient process info")
            observed = _pane_session(info, row, for_opening=True)
            if isinstance(observed, CodexPaneSession) and observed.session_id == target:
                return PromptRecipientProcess(observed.pid, observed.started)
        except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
            return PromptRecipientUnavailable(str(error))
        return PromptRecipientUnavailable("the Codex recipient is unproved")

    @_target_check_retries()
    def submit_opening_prompt(self, pane: str, opening: OpeningPrompt, launched_at: datetime,
                              timeout_ms: int) -> PromptSubmitOutcome:
        text = script_prompt(opening.text)
        readers = opening.transcript_cursors(launched_at)
        cursor = next(iter(readers.values()), None)
        screen: str | PromptScreenNotRead = PromptScreenNotRead()
        typed = False
        draft_pending = not opening.may_type
        claimed = opening.claimed_recipient
        recipient: PromptRecipientProcess | PromptRecipientUnavailable = (
            claimed.process if claimed is not None else _TARGET_RECIPIENT_UNKNOWN)
        terminal = claimed.terminal if claimed is not None else opening.terminal
        place = HerdrPlace(self.session, pane)
        session = cursor.transcript.session_id if cursor is not None else ""
        codex = opening.codex

        def observe_recipient(target: str) -> PromptRecipientProcess | PromptRecipientUnavailable:
            return self._codex_prompt_recipient(pane, target) if codex else prompt_recipient_process(target)

        def receipt() -> PromptSubmitted | TranscriptReadable | TranscriptUnreadable:
            result = _opening_receipt(text, readers.values(), session=session, recipient=recipient,
                                      observe_recipient=observe_recipient)
            return result[1] if isinstance(result, tuple) else result

        elapsed = "opening prompt deadline elapsed"

        def failure(reason: str = elapsed, *, check_readability: bool = False) -> PromptSubmitOutcome:
            result = receipt()
            if isinstance(result, PromptSubmitted):
                return result
            if isinstance(result, TranscriptUnreadable) and (check_readability or reason == elapsed):
                reason = elapsed + ": transcript unreadable"
            if codex and isinstance(recipient, PromptRecipientUnavailable) and recipient is not _TARGET_RECIPIENT_UNKNOWN:
                reason += f". Recipient check failed: {recipient.reason}"
            if typed and reason.startswith(elapsed):
                reason += ": sent once, not confirmed"
            if not opening.may_type:
                reason += "; sent once, not confirmed"
            if typed:
                reason += "; prompt transport attempts: 1"
            visible = "\n".join(screen.splitlines()[-VISIBLE_SCREEN_LINES:]) if isinstance(screen, str) else screen
            outcome = PromptNotSubmitted(reason, visible, opening.unconfirmed_state(typed))
            return outcome if opening.may_type else _resume_prompt_failure(outcome, pane)

        def require_claim() -> None:
            if claimed is not None and self.pane_agent_process(pane, terminal) != claimed.generation:
                raise HerdrFailure(f"recipient changed; would send input to another process in session {session}",
                                   "wrong_target")

        def attempt(action: _OpeningComposer) -> PromptSubmitted | bool:
            nonlocal terminal, recipient, typed, draft_pending
            with operation_deadline.within(deadline):
                record = (script_prompts.prepare_record(pane, text, deadline=deadline)
                          if action is _OpeningComposer.EMPTY and script_prompts.needs_record(text) else None)
                result = receipt()
                if isinstance(result, PromptSubmitted):
                    return result
                if isinstance(result, TranscriptUnreadable) and not opening.resend_once:
                    return False
                composer = self.composer(pane, codex=True) if codex else self.composer(pane)
                if opening.resend_once and (isinstance(composer, NoComposer) or composer.text.strip()):
                    raise HerdrFailure("check that the destination pane is idle and its input is empty", "wrong_target")
                if isinstance(composer, NoComposer):
                    return False
                if not composer.text.strip():
                    draft_pending = False
                    if action is _OpeningComposer.DRAFT:
                        return False
                elif not composer.contains(text):
                    raise HerdrFailure(f"would overwrite unsaved input in session {session}", "wrong_target")
                elif action is _OpeningComposer.EMPTY or not composer.matches(text):
                    return False
                row = self.pane_row(pane)
                if not isinstance(row, pane_reader.NoPane):
                    terminal = terminal or row.get("terminal_id", "")
                if isinstance(recipient, PromptRecipientUnavailable):
                    recipient = observe_recipient(session)
                if not check_target(session, action=action, place=place, terminal=terminal,
                                    recipient=recipient, pane_info=row, client=self):
                    return False
                if opening.resend_once:
                    result = receipt()
                    if isinstance(result, PromptSubmitted):
                        return result
                    if cursor is None or not cursor.allows_resend():
                        raise HerdrFailure("the transcript does not permit a resend", "wrong_target")
                if action is _OpeningComposer.DRAFT:
                    require_claim()
                    self._send_keys(pane, "Enter")
                    return True
                if opening.before_type is not None:
                    opening.before_type()
                require_claim()
                if record is not None:
                    record.publish()
                typed = draft_pending = True
                try:
                    self._prompt(pane, text)
                except pane_reader.HerdrCommandNotStarted:
                    typed = False
                    if record is not None:
                        record.path.unlink(missing_ok=True)
                    raise
                except HerdrFailure as error:
                    if error.code != "agent_prompt_stalled":
                        raise
                finally:
                    if typed and record is not None:
                        record.trim()
                return True

        if timeout_ms <= 0 or not text.strip():
            return failure("opening prompt deadline elapsed or text is empty")
        try:
            deadline = time.monotonic() + operation_deadline.remaining(timeout_ms / 1000)
        except TimeoutError:
            return failure()
        try:
            if opening.may_type:
                ready = (self.wait_for_prompt_input(pane, timeout_ms, codex=True) if codex
                         else self.wait_for_prompt_input(pane, timeout_ms))
                screen = ready.screen
                if isinstance(ready, PromptInputTimedOut):
                    return failure("destination never became ready for input", check_readability=True)
                codex = codex or ready.codex
                if opening.resend_once and not ready.idle:
                    return failure("check that the destination pane is idle and its input is empty")
            if cursor is None:
                return failure("caller did not identify the transcript; submit is unproven")
            if claimed is None:
                with operation_deadline.within(deadline):
                    row = self.pane_row(pane)
                    if not isinstance(row, pane_reader.NoPane):
                        terminal = terminal or row.get("terminal_id", "")
                    recipient = observe_recipient(session)
            pause = PANE_POLL_SECONDS
            while opening.may_type and not typed:
                if time.monotonic() >= deadline:
                    return failure("prompt target is unknown; session retained", check_readability=True)
                result = attempt(_OpeningComposer.EMPTY)
                if isinstance(result, PromptSubmitted):
                    return result
                if result:
                    break
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(pause, remaining))
                    pause = min(pause * 2, START_RETRY_MAX_SECONDS)

            if opening.resend_once:
                return self._wait_for_submit(receipt, deadline) or failure()

            enters = 0
            while True:
                if not opening.may_type and enters == 0 and not draft_pending:
                    return failure("no matching draft in the retained pane")
                result = self._wait_for_submit(receipt, min(deadline, time.monotonic() + 5))
                if result is not None:
                    return result
                if not codex and cursor.command_rejections(text):
                    return failure(f"Claude answered Unknown command: {_slash_command(text)}")
                with operation_deadline.within(deadline):
                    raw = self._visible_screen(pane)
                screen = plain_screen(raw)
                composer = _composer_input(_pane_composer_region(self, pane, raw, codex=codex))
                if isinstance(composer, ComposerInput) and not composer.text.strip():
                    draft_pending = False
                if time.monotonic() >= deadline:
                    return failure()
                if isinstance(composer, NoComposer):
                    continue
                if composer.text.strip() and not composer.matches(text):
                    return failure("destination input contains other text")
                if not draft_pending:
                    continue
                if enters == 3:
                    return failure("no user turn after three Enter retries")
                result = attempt(_OpeningComposer.DRAFT)
                if isinstance(result, PromptSubmitted):
                    return result
                enters += int(result)
        except (OSError, subprocess.SubprocessError, HerdrFailure, UnicodeDecodeError) as error:
            if cursor is not None and isinstance(error, _WrongNativeTarget):
                _add_transcript_cursors(readers, cursor, error.sessions)
            return failure() if typed and time.monotonic() >= deadline else failure(str(error))

    def prompt(self, pane: str, text: str, *, target: str,
               proof: SubmitUnproved | SubmitStarts = SUBMIT_UNPROVED,
               on_submission: Callable[[], object] = lambda: None) -> None:
        """Send input only to the selected session."""
        if not target:
            raise HerdrFailure(f"{pane}: would send keys without a named target session")
        row = self.pane_row(pane)
        if not check_target(target, action="keys", place=HerdrPlace(self.session, pane), text=text,
                            pane_info=row, client=self):
            raise HerdrFailure(f"{pane}: would send keys to an unproved target instead of session {target}")
        _ = on_submission()
        prepared = _prepare_prompt(pane, text)
        transport_started = True
        try:
            self._prompt(pane, prepared, proof=proof)
        except pane_reader.HerdrCommandNotStarted:
            transport_started = False
            raise
        finally:
            if isinstance(on_submission, TrackedPromptSubmission):
                on_submission.may_have_submitted = transport_started

    def prompt_terminal(self, pane: str, terminal: str, text: str) -> None:
        """Send input to the selected pane terminal."""
        row = self.pane_row(pane)
        if isinstance(row, pane_reader.NoPane) or row.get("terminal_id") != terminal:
            raise HerdrFailure(f"{pane}: terminal changed before prompt")
        self._prompt(pane, _prepare_prompt(pane, text))

    def _prompt(self, pane: str, text: str, *,
                proof: SubmitUnproved | SubmitStarts = SUBMIT_UNPROVED) -> None:
        if len(text.encode()) >= _ARGUMENT_BYTES:
            self._prompt_by_socket(pane, text, proof)
            return
        arguments = ["agent", "prompt", pane, text]
        if isinstance(proof, SubmitStarts):
            arguments += ["--wait", "--until", "working", "--until", "blocked", "--timeout", str(proof.timeout_ms)]
        _ = self.run(*arguments)

    def _prompt_by_socket(self, pane: str, text: str, proof: SubmitUnproved | SubmitStarts) -> None:
        """Send a text that is too long for a command argument. Herdr types it whole and presses Enter once."""
        if len(json.dumps(text)) > _SOCKET_TEXT_BYTES:
            raise pane_reader.HerdrCommandNotStarted(f"{pane}: the message is longer than herdr accepts")
        wait = {"until": ["working", "blocked"], "timeout_ms": proof.timeout_ms} if isinstance(proof, SubmitStarts) else None
        _ = self.socket_request("agent.prompt", target=pane, text=text, wait=wait)

    def quit_agent(self, pane: str, terminal: str, target: str, timeout: float) -> None:
        """Quit the selected conversation and wait for its shell or pane closure."""
        deadline = time.monotonic() + timeout
        row = self.pane_row(pane)
        if isinstance(row, pane_reader.NoPane) or row.get("terminal_id") != terminal:
            raise HerdrFailure(f"{pane}: terminal changed before quit")
        self.prompt(pane, "/quit", target=target)
        while True:
            if isinstance(self.pane_row(pane), pane_reader.NoPane):
                return
            try:
                if isinstance(self.pane_activity(pane), PaneAtShell):
                    return
            except HerdrFailure as error:
                if error.code == "pane_not_found":
                    return
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HerdrFailure(f"{pane}: agent did not return to its shell")
            time.sleep(min(PANE_POLL_SECONDS, remaining))

    def wait_turn_end(self, pane: str, timeout_ms: int) -> ObservedAgentState | WaitTimedOut:
        _timeout(timeout_ms)
        try:
            result = pane_reader.run_program(self.argv("agent", "wait", pane, "--until", "done", "--until", "idle",
                                           "--timeout", str(timeout_ms)), timeout=timeout_ms / 1000 + 10)
        except subprocess.TimeoutExpired:
            return WaitTimedOut()
        try:
            pane_reader.require_success(result, "herdr agent wait")
        except HerdrFailure as error:
            if error.code == "timeout":
                return WaitTimedOut()
            raise
        payload = pane_reader.json_object(pane_reader.decode_object(result.stdout, "herdr agent wait").get("result"), "herdr wait result")
        agent = pane_reader.json_object(payload.get("agent"), "herdr agent state")
        status = AgentStatus.decode(agent.get("agent_status"))
        if status == AgentStatus.BLOCKED:
            raise pane_reader.AgentBlocked(f"herdr {self.session}:{pane}: agent needs input")
        return ObservedAgentState(status)

    def read(self, pane: str, lines: int, *, joined: bool, ansi: bool, deadline: float = math.inf) -> str:
        arguments = ["pane", "read", pane, "--source", "recent-unwrapped" if joined else "recent",
                     "--lines", str(lines)]
        if ansi:
            arguments.extend(["--format", "ansi"])
        return self.run(*arguments, deadline=deadline)

    def send_keys(self, pane: str, *keys: str, target: str, expected_text: str = "",
                  confirm: Callable[[], bool] | None = None) -> None:
        if not target:
            raise HerdrFailure(f"{pane}: would send keys without a named target session")
        row = self.pane_row(pane)
        if not check_target(target, action="keys", place=HerdrPlace(self.session, pane),
                            pane_info=row, client=self, text=expected_text):
            raise HerdrFailure(f"{pane}: would send keys to an unproved target instead of session {target}")
        if confirm is not None and not confirm():
            raise HerdrFailure(f"{pane}: the permission prompt changed before the key press")
        characters = tuple(_printable_key(key) for key in keys)
        text = ""
        for char in characters:
            if char:
                text += char
            elif text:
                script_prompts.record(pane, text)
                text = ""
        if text:
            script_prompts.record(pane, text)
        if any(characters):
            script_prompts.mark_keys(pane)
        self._send_keys(pane, *keys)

    def answer_question(self, pane: str, text: str, *, target: str) -> None:
        """Answer a Codex question through the selected session's input box."""
        if not target:
            raise HerdrFailure(f"{pane}: would send keys without a named target session")
        for index, key in enumerate(("shift+left", "enter", "enter")):
            expected = "" if index == 0 else text
            if not check_target(target, action="keys", place=HerdrPlace(self.session, pane), text=expected,
                                pane_info=self.pane_row(pane), client=self):
                raise HerdrFailure(f"{pane}: would send keys to an unproved target instead of session {target}")
            try:
                self._send_keys(pane, key)
            except pane_reader.HerdrCommandNotStarted as error:
                if index == 0:
                    raise
                raise HerdrFailure(f"{pane}: the answer may be partly typed: {error}") from error
            if index == 0:
                script_prompts.record(pane, text)
                try:
                    _ = self.run("pane", "send-text", pane, text)
                except pane_reader.HerdrCommandNotStarted as error:
                    raise HerdrFailure(f"{pane}: the answer selection key was sent: {error}") from error

    def _send_keys(self, pane: str, *keys: str) -> None:
        _ = self.run("pane", "send-keys", pane, *keys)

    def close_pane(self, pane: str, *, target: str) -> bool:
        """Close only the pane that runs the selected session, or its empty shell."""
        if not check_target(target, action="close", place=HerdrPlace(self.session, pane),
                            pane_info=self.pane_row(pane), client=self):
            return False
        return self._close_pane(pane)

    def _close_pane(self, pane: str) -> bool:
        try:
            _ = self.run("pane", "close", pane)
        except HerdrFailure as error:
            if error.code != "pane_not_found":
                print(f"herdr {self.session}:{pane}: closure is incomplete: {error}", file=sys.stderr)
                return False
        return True

    def agents(self, *, deadline: float = math.inf) -> list[AgentOccupant]:
        agents: list[AgentOccupant] = []
        for agent in self.listed("agent", deadline=deadline):
            kind = agent.get("agent")
            if kind is not None and not isinstance(kind, str):
                raise HerdrFailure("herdr agent kind: expected text or null")
            session: ReportedAgentSession | NoReportedAgentSession = NoReportedAgentSession()
            if "agent_session" in agent:
                report = pane_reader.json_object(agent["agent_session"], "herdr agent session")
                if pane_reader.json_text(report.get("kind"), "herdr agent session kind") == "id":
                    session = ReportedAgentSession(pane_reader.json_text(report.get("value"), "herdr agent session id"))
            agents.append({
                "pane_id": pane_reader.json_text(agent.get("pane_id"), "herdr agent pane id"),
                "agent": kind,
                "agent_status": AgentStatus.decode(agent.get("agent_status")),
                "agent_session": session,
            })
        return agents


def checked_pane_session(row: Mapping[str, object]) -> ReportedAgentSession | NoReportedAgentSession:
    """Read the pane report and reject malformed session metadata."""
    report = row.get("agent_session")
    if report is None:
        session = row.get("session_id")
    else:
        fields = pane_reader.json_object(report, "herdr pane session report")
        kind, session = fields.get("kind"), fields.get("value")
        if kind == "pending" and session is None:
            return NoReportedAgentSession()
        if kind == "id" and isinstance(session, str) and session:
            return ReportedAgentSession(session)
        if "kind" in fields or "value" not in fields:
            raise HerdrFailure("herdr pane session report is unreadable")
    if session is None or session == "":
        return NoReportedAgentSession()
    return ReportedAgentSession(pane_reader.json_text(session, "herdr pane session report"))


@dataclass(frozen=True)
class ForegroundLaunch:
    process: pane_reader.NativeAgentProcess
    pid: int
    cwd: str
    arguments: list[str]


@dataclass(frozen=True)
class ProvedMatch[Owner]:
    owner: Owner


@dataclass(frozen=True)
class ProvedOtherOwner:
    owner: pane_reader.ForegroundPaneAgent


type CheckedPane[Owner] = ProvedMatch[Owner] | ProvedOtherOwner | pane_reader.ObservedEmpty | pane_reader.UnknownPaneOwner


def _require_foreground_kind(owner: pane_reader.ForegroundPaneAgent | pane_reader.NoForegroundAgent | pane_reader.UnprovedForegroundOwner,
                             kind: str) -> pane_reader.ForegroundPaneAgent:
    if isinstance(owner, pane_reader.UnprovedForegroundOwner):
        raise HerdrFailure(owner.reason)
    if isinstance(owner, pane_reader.NoForegroundAgent) or owner.kind != kind:
        raise HerdrFailure(f"expected one foreground {kind} process, found 0")
    return owner


def codex_without_session(info: dict[str, object]) -> bool:
    """Check foreground ownership before recovering a Codex session."""
    return isinstance(pane_reader.foreground_pane_owner(info), pane_reader.ProvedCodexForeground)


def pane_native_process(info: dict[str, object], kind: str,
                         pane: Mapping[str, object]) -> pane_reader.NativeAgentProcess:
    owner = _require_foreground_kind(pane_reader.foreground_pane_owner(info), kind)
    return pane_reader.read_foreground_pane_owner(owner, pane)


def foreground_pane_conversation(
    info: object, pane: Mapping[str, object],
) -> pane_launch.ProvedPaneConversation | pane_launch.NoForegroundConversation:
    """Read the native conversation of the proved foreground owner."""
    owner = pane_reader.foreground_pane_owner(pane_reader.json_object(info, "foreground conversation process info"))
    if isinstance(owner, pane_reader.UnprovedForegroundOwner):
        raise HerdrFailure(owner.reason)
    if isinstance(owner, pane_reader.NoForegroundAgent):
        return pane_launch.NoForegroundConversation.FOUND
    native = pane_reader.read_foreground_pane_owner(owner, pane)
    return pane_launch.ProvedPaneConversation(native.current_identity, owner.kind, owner.pid)


@dataclass(frozen=True)
class ClaudePaneSession:
    session_id: str
    pid: int


@dataclass(frozen=True)
class CodexPaneSession:
    session_id: str
    pid: int
    started: str
    terminal_input: pane_reader.CodexTerminalInput | pane_reader.CodexTerminalInputUnavailable


class _PaneArgvUnavailable(HerdrFailure):
    """Herdr reports one possible foreground agent without arguments."""

    def __init__(self, owner: pane_reader.ForegroundWithoutArgv) -> None:
        super().__init__(owner.reason)
        self.kind: str = owner.kind
        self.pid: int = owner.pid
        self.agent_named: bool = owner.agent_named
        self.owner_pid: int = owner.pid if owner.owner_pid is None else owner.owner_pid


@dataclass(frozen=True)
class _ForegroundStart:
    generation: int
    age_seconds: float


class _ForegroundStartUnavailable(Enum):
    CURRENT = "foreground process start is unavailable"


def _foreground_start(pid: int, shell: int, foreground: int) -> _ForegroundStart | _ForegroundStartUnavailable:
    """Read the start time and age of a live process in the foreground group."""
    if pid == shell or foreground == shell:
        return _ForegroundStartUnavailable.CURRENT
    try:
        if pane_reader.platform() == "darwin":
            info = pane_reader.darwin_process_bsd_info(pid)
            if info.pbi_pgid != foreground or not info.pbi_start_tvsec:
                return _ForegroundStartUnavailable.CURRENT
            started = info.pbi_start_tvsec * 1_000_000 + info.pbi_start_tvusec
            return _ForegroundStart(started, time.time() - started / 1_000_000)
        else:
            fields = pane_reader.linux_process_stat(pid)
            started = int(fields[19])
            if fields[0] in {"Z", "X", "x"} or int(fields[2]) != foreground or started <= 0:
                return _ForegroundStartUnavailable.CURRENT
            uptime = float((pane_reader.proc_root() / "uptime").read_text().split(maxsplit=1)[0])
            return _ForegroundStart(started, uptime - started / os.sysconf("SC_CLK_TCK"))
    except (HerdrFailure, OSError, ValueError, IndexError):
        return _ForegroundStartUnavailable.CURRENT


def _worker_start_marker(session: str, terminal: str, kind: str) -> Path:
    key = hashlib.sha256(f"{session}\0{terminal}\0{kind}".encode()).hexdigest()
    return pane_launch.record_directory() / "starting" / key


@contextmanager
def _record_worker_start(session: str, terminal: str, kind: str, timeout_ms: int) -> Generator[None]:
    """Publish the active worker launch for scans in other processes."""
    prefix = _worker_start_marker(session, terminal, kind)
    marker: Path | None = None
    pid = os.getpid()
    owner = process_start.process_start(pid)
    try:
        if isinstance(owner, process_start.Started):
            prefix.parent.mkdir(parents=True, exist_ok=True)
            _ = _active_worker_start(session, terminal, kind)
            with tempfile.NamedTemporaryFile(dir=prefix.parent, prefix=f"{prefix.name}.{pid}.", delete=False) as output:
                marker = Path(output.name)
                started = time.time()
                deadline = started + operation_deadline.remaining(timeout_ms / 1000)
                _ = output.write(f"{started} {deadline} {owner.start}".encode())
    except OSError:
        pass
    try:
        yield
    finally:
        if marker is not None:
            with suppress(OSError):
                marker.unlink(missing_ok=True)


def _active_worker_start(session: str, terminal: object, kind: str) -> bool:
    if not isinstance(terminal, str) or not terminal:
        return False
    prefix = _worker_start_marker(session, terminal, kind)
    now = time.time()
    active = False
    for marker in prefix.parent.glob(prefix.name + ".*"):
        try:
            launcher, separator, _ = marker.name.removeprefix(prefix.name + ".").partition(".")
            owner = (process_start.process_start(int(launcher))
                     if separator and launcher.isascii() and launcher.isdecimal() else None)
            if isinstance(owner, (process_start.Gone, process_start.Zombie)):
                marker.unlink(missing_ok=True)
                continue
            start_text, deadline_text, *birth = marker.read_text().split(maxsplit=2)
            started, deadline = float(start_text), float(deadline_text)
            if now >= deadline or (isinstance(owner, process_start.Started) and birth and owner.start != birth[0]):
                marker.unlink(missing_ok=True)
            elif isinstance(owner, process_start.Started) and birth and started <= now < deadline:
                active = True
        except (OSError, ValueError):
            continue
    return active


def _pane_agent_start_limit(pid: int, session: str, terminal: object, kind: str) -> float:
    active_start = _active_worker_start(session, terminal, kind)
    try:
        environment = pane_reader.process_environment(pid)
    except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
        worker = active_start
    else:
        worker = bool(environment.get("HERDR_AGENT_PANE") == "1" and environment.get("UNIT_TEAM_ROLE"))
    if worker:
        return conf.read("direct").number("pane_agent_start_seconds")
    return conf.read("shutdown").number("start_seconds")


@dataclass(frozen=True)
class _ClaudeParentIdentities:
    claude: AgentProcessIdentity
    parent: AgentProcessIdentity


def _claude_parent_identities(leader: int, claude_pid: int) -> _ClaudeParentIdentities:
    """Read the live identities of Claude and its parent in the foreground group."""
    if pane_reader.platform() == "darwin":
        child = pane_reader.darwin_process_bsd_info(claude_pid)
        if child.pbi_ppid != leader or child.pbi_pgid != leader or child.pbi_status == pane_reader.DARWIN_SZOMB:
            raise HerdrFailure("Claude is outside the parent's foreground group")
        parent = pane_reader.darwin_process_bsd_info(leader)
        if parent.pbi_pgid != leader or parent.pbi_status == pane_reader.DARWIN_SZOMB:
            raise HerdrFailure("Claude's parent does not lead the foreground group")
        if any(info.pbi_start_tvsec <= 0 or not 0 <= info.pbi_start_tvusec < 1_000_000 for info in (child, parent)):
            raise HerdrFailure("process start time is unavailable")
        child_start = child.pbi_start_tvsec * 1_000_000 + child.pbi_start_tvusec
        parent_start = parent.pbi_start_tvsec * 1_000_000 + parent.pbi_start_tvusec
    else:
        child_stat = pane_reader.linux_process_stat(claude_pid)
        if child_stat[0] in {"Z", "X", "x"} or int(child_stat[1]) != leader or int(child_stat[2]) != leader:
            raise HerdrFailure("Claude is outside the parent's foreground group")
        parent_stat = pane_reader.linux_process_stat(leader)
        if parent_stat[0] in {"Z", "X", "x"} or int(parent_stat[2]) != leader:
            raise HerdrFailure("Claude's parent does not lead the foreground group")
        child_start, parent_start = int(child_stat[19]), int(parent_stat[19])
        if child_start <= 0 or parent_start <= 0:
            raise HerdrFailure("process start time is unavailable")
    return _ClaudeParentIdentities(AgentProcessIdentity(claude_pid, child_start), AgentProcessIdentity(leader, parent_start))


@dataclass(frozen=True, repr=False)
class _RelaunchParentCommand:
    executable: Path
    argv: tuple[str, ...]


def _read_relaunch_parent_command(pid: int) -> _RelaunchParentCommand:
    if pane_reader.platform() == "darwin":
        from scripts.whoami.account import kern_procargs2, procargs2_parts

        command = procargs2_parts(kern_procargs2(pid), lambda _name: False)
        return _RelaunchParentCommand(command.executable, command.arguments)
    process = pane_reader.proc_root() / str(pid)
    executable = (process / "exe").readlink()
    raw = (process / "cmdline").read_bytes()
    if not raw.endswith(b"\0"):
        raise HerdrFailure("parent arguments are unavailable")
    return _RelaunchParentCommand(executable, tuple(os.fsdecode(arg) for arg in raw[:-1].split(b"\0")))


def _relaunch_leads_opening_group(leader: int, claude_pid: int) -> bool:
    """Check the direct parent and its command across fresh process reads."""
    try:
        identities = _claude_parent_identities(leader, claude_pid)
        command = _read_relaunch_parent_command(leader)
        argv = relaunch_command(command.argv)
        if len(argv) < 3 or argv[2] != "run":
            return False
        waits = is_relaunch_wait(command.argv)
        program = r"bash" if waits else r"python(?:3(?:\.\d+)?)?"
        if re.fullmatch(program, command.executable.name, re.IGNORECASE) is None:
            return False
        approved = [(argv[1], RELAUNCH_SCRIPT), *([(command.argv[2], WAIT_SCRIPT)] if waits else [])]
        if any(not Path(script).is_absolute() or Path(script).resolve() != expected
               for script, expected in approved):
            return False
        if identities != _claude_parent_identities(leader, claude_pid):
            return False
        # An exec can change the command without changing the process start time.
        return command == _read_relaunch_parent_command(leader)
    except (HerdrFailure, OSError, ValueError, IndexError, RuntimeError):
        return False


def _pane_session(info: dict[str, object], pane: Mapping[str, object], *,
                  for_input: bool = False, for_opening: bool = False) -> ClaudePaneSession | CodexPaneSession | pane_reader.NoForegroundAgent:
    owner = pane_reader.foreground_pane_owner(info, for_input=for_input)
    if isinstance(owner, pane_reader.ForegroundWithoutArgv):
        raise _PaneArgvUnavailable(owner)
    if isinstance(owner, pane_reader.UnprovedForegroundOwner):
        raise HerdrFailure(owner.reason)
    if isinstance(owner, pane_reader.NoForegroundAgent):
        return owner
    if for_opening:
        _, leader = pane_reader.pane_process_ids(info, "opening process info")
        if owner.pid != leader and not (isinstance(owner, pane_reader.ProvedClaudeForeground)
                                       and _relaunch_leads_opening_group(leader, owner.pid)):
            raise HerdrFailure("registered process does not lead the foreground group")
    if isinstance(owner, pane_reader.ProvedCodexForeground):
        try:
            session = pane_reader.read_foreground_pane_owner(owner, pane)
            return CodexPaneSession(session.current_identity, owner.pid, session.started, owner.terminal_input)
        except (HerdrFailure, ValueError) as error:
            if isinstance(error.__cause__, pane_reader.NativeRegistryChanging):
                raise
            programs = ", ".join(pane_reader.foreground_program(process) for process in pane_reader.foreground_processes(info))
            raise HerdrFailure(f"{error}. Foreground programs are {programs}") from error
    return ClaudePaneSession(pane_reader.read_foreground_pane_owner(owner, pane).current_identity, owner.pid)


_TARGET_PLACE_UNKNOWN = pane_reader.NotInHerdr()
_TARGET_SHELL_UNKNOWN = PaneShellUnknown()
_TARGET_PANE_UNKNOWN = pane_reader.NoPane("")
_TARGET_RECIPIENT_UNKNOWN = PromptRecipientUnavailable("recipient was not recorded")


class CodexInputOccupied(HerdrFailure):
    """The Codex input box contains a different draft."""


def check_target(target: str | AgentProcessIdentity, *, action: Literal["signal", "keys", "close"] | _OpeningComposer,
                 place: HerdrPlace | pane_reader.NotInHerdr = _TARGET_PLACE_UNKNOWN,
                 shell: PaneShell | PaneShellUnknown = _TARGET_SHELL_UNKNOWN,
                 terminal: str = "", text: str = "",
                 pane_info: pane_reader.PaneIdentity | pane_reader.NoPane = _TARGET_PANE_UNKNOWN,
                 recipient: PromptRecipientProcess | PromptRecipientUnavailable = _TARGET_RECIPIENT_UNKNOWN,
                 client: Herdr | pane_reader.NotInHerdr = _TARGET_PLACE_UNKNOWN) -> bool:
    """Protect the selected session before a signal, input, or pane closure.

    Unknown evidence preserves the resource without stopping independent actions.
    """
    opening = isinstance(action, _OpeningComposer)
    keys = opening or action == "keys"
    verb = "send keys to" if keys else action
    name = f"pid {target.pid}" if isinstance(target, AgentProcessIdentity) else target or "shell"

    def retain(reason: str) -> bool:
        reported = _reported_target_retentions.get(None)
        key = (place, target, reason)
        if reported is None or key not in reported:
            label = f"{place.session}:{place.pane}" if opening and isinstance(place, HerdrPlace) else name
            print(f"herdr {label}: {reason}", file=sys.stderr)
            if reported is not None:
                reported.add(key)
        return False

    if isinstance(target, AgentProcessIdentity):
        if isinstance(shell, PaneShell) and target.pid == shell.pid:
            raise HerdrFailure(f"would {verb} the shell: agent identity matches the shell for session {name}", "wrong_target")
        if isinstance(target.start_ticks, ProcessGenerationUnavailable):
            return retain("process generation is unknown; process retained")
        try:
            current = _startup_process_reader(pane_reader.PROGRAM_TIMEOUT_SECONDS).identity(target.pid)
        except (_StartupProcessGone, FileNotFoundError, ProcessLookupError):
            return False
        except (HerdrFailure, OSError, ValueError, IndexError, subprocess.SubprocessError) as error:
            return retain(f"process identity is unknown: {error}; process retained")
        if isinstance(current.start_ticks, ProcessGenerationUnavailable):
            return retain("process generation is unknown; process retained")
        if current != target:
            raise HerdrFailure(f"would {verb} a reused process that does not run session {name}", "wrong_target")
        return True
    if isinstance(place, pane_reader.NotInHerdr):
        return retain("pane is unknown; target retained")
    client = Herdr(place.session) if isinstance(client, pane_reader.NotInHerdr) else client
    try:
        row = client.pane_row(place.pane) if pane_info is _TARGET_PANE_UNKNOWN else pane_info
        if isinstance(row, pane_reader.NoPane):
            return retain(f"pane {place.pane} is absent")
        actual_terminal = row.get("terminal_id", "")
        if not actual_terminal:
            return retain("terminal is unknown; target retained")
        if terminal and actual_terminal != terminal:
            raise HerdrFailure(f"terminal identity changed; would {verb} another terminal instead of session {name}", "wrong_target")
        forget_pane_evidence(place.session, place.pane)
        info = pane_reader.json_object(client.result("pane", "process-info", "--pane", place.pane).get("process_info"),
                           "target process info")
        shell_pid, foreground = pane_reader.pane_process_ids(info, "target process info")
        if foreground == shell_pid:
            descendants = _startup_processes(PaneShell(shell_pid), "claude", set())
            if isinstance(descendants, PaneRunning) and not descendants.commands:
                return retain("foreground process is unknown; pane retained")
            if isinstance(descendants, (AgentProcessPresent, PaneRunning)):
                commands = ", ".join(descendants.commands) if isinstance(descendants, PaneRunning) else "claude"
                raise HerdrFailure(f"pane runs other work: {commands}; would {verb} other live work instead of session {name}", "wrong_target")
            if isinstance(descendants, PaneProcessesUnreadable):
                return retain("descendants are unknown; pane retained")
            return not keys or not target
        if not target:
            raise HerdrFailure(f"would {verb} a pane with other live work instead of the selected shell", "wrong_target")
        observed = _pane_session(info, row, for_input=keys, for_opening=opening)
        if isinstance(observed, pane_reader.NoForegroundAgent):
            return retain("native session is unknown; target retained")
        if observed.session_id != target:
            raise _WrongNativeTarget(f"would {verb} a process that does not run session {target}",
                                     frozenset({observed.session_id}))
        if opening:
            if isinstance(recipient, PromptRecipientUnavailable):
                return retain("recipient is unknown; input retained")
            if recipient.pid != observed.pid:
                if isinstance(observed, CodexPaneSession) and _test_session_kind(observed.session_id):
                    current = client.pane_agent_process(place.pane, actual_terminal)
                    if current.pid == observed.pid and isinstance(current.start_ticks, int):
                        raise HerdrFailure(f"recipient changed; would {verb} another process in session {target}",
                                           "wrong_target")
                return retain("recorded recipient does not match the foreground agent; input retained")
        if keys:
            if isinstance(recipient, PromptRecipientProcess):
                current_recipient = (PromptRecipientProcess(observed.pid, observed.started)
                                     if opening and isinstance(observed, CodexPaneSession)
                                     else prompt_recipient_process(target))
                if isinstance(current_recipient, PromptRecipientUnavailable):
                    return retain("recipient is unknown; input retained")
                if current_recipient != recipient:
                    raise HerdrFailure(f"recipient changed; would {verb} another process in session {target}", "wrong_target")
            if isinstance(observed, CodexPaneSession) and isinstance(observed.terminal_input, pane_reader.CodexTerminalInputUnavailable):
                raise observed.terminal_input
            if opening:
                readiness = client.readiness(place.pane)
                return readiness["interactive_ready"] and readiness["agent_status"].idle
            composer = (client.composer(place.pane, codex=True) if isinstance(observed, CodexPaneSession)
                        else client.composer(place.pane))
            if isinstance(composer, ComposerInput) and composer.text.strip() and not composer.contains(text):
                detail = f"would overwrite unsaved input in session {target}"
                if isinstance(observed, CodexPaneSession) and _test_session_kind(observed.session_id):
                    raise CodexInputOccupied(detail, "wrong_target")
                raise HerdrFailure(detail, "wrong_target")
        return True
    except pane_reader.CodexPaneStarting:
        return retain("pane is starting; target retained")
    except pane_reader.CodexTerminalInputUnavailable:
        raise
    except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
        if isinstance(error, HerdrFailure) and error.code == "wrong_target":
            raise
        return retain(f"target evidence is unknown: {error}; target retained")


def claude_trust(folder: Path, claude_json: Path) -> Trusted | Untrusted | UnreadableTrustFile:
    """Check exact folder, repository-root and main-checkout keys, never ancestors."""
    folder = folder.resolve()
    try:
        raw = cast(object, json.loads(claude_json.read_text(encoding="utf-8")))
        if not isinstance(raw, dict):
            raise ValueError()
        projects = cast(dict[str, object], raw).get("projects", {})
        if not isinstance(projects, dict):
            raise ValueError()
        configuration: ClaudeTrustConfiguration = {"projects": {
            key: {"hasTrustDialogAccepted": isinstance(entry, dict)
                  and cast(dict[str, object], entry).get("hasTrustDialogAccepted") is True}
            for key, entry in cast(dict[str, object], projects).items()
        }}
    except (OSError, UnicodeError, ValueError) as error:
        return UnreadableTrustFile(folder, claude_json, type(error).__name__)
    keys = claude_trust_keys(folder)
    for key in keys:
        if configuration["projects"].get(str(key), {"hasTrustDialogAccepted": False})["hasTrustDialogAccepted"]:
            return Trusted(folder, claude_json, key)
    return Untrusted(folder, claude_json, keys)


def claude_trust_keys(folder: Path) -> tuple[Path, ...]:
    """The exact folder, repository root, and main checkout that can grant trust."""
    folder = folder.resolve()
    return tuple(dict.fromkeys((folder, repository_root(folder), repository_trust_key(folder))))


def _write_claude_trust(folder: Path, target: Path, project_key: Path) -> Trusted | UnreadableTrustFile:
    """Lock the account file through its read and atomic trust update."""
    from scripts.lib import file_lock

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with file_lock.claude_config_lock(target):
            try:
                raw = cast(object, json.loads(target.read_text(encoding="utf-8")))
            except FileNotFoundError:
                raw = {}
            if not isinstance(raw, dict):
                raise ValueError()
            settings = cast(dict[str, object], raw)
            projects = settings.setdefault("projects", {})
            if not isinstance(projects, dict):
                raise ValueError()
            entry = cast(dict[str, object], projects).setdefault(str(project_key), {})
            if not isinstance(entry, dict):
                raise ValueError()
            cast(dict[str, object], entry)["hasTrustDialogAccepted"] = True
            if target.exists():
                target.chmod(0o600)
            write_text_atomic(target, json.dumps(settings, indent=2), new_file_mode=0o600)
    except file_lock.ClaudeLockRefused:
        raise
    except (OSError, UnicodeError, ValueError) as error:
        return UnreadableTrustFile(folder, target, type(error).__name__)
    return Trusted(folder, target, project_key)


@dataclass(frozen=True)
class ClaudeTrustFile:
    """The settings file selected by the launch environment."""

    path: Path


def trust_claude_launch(folder: Path, config_dir: Path | ClaudeTrustFile) -> None:
    """Write trust before either Claude launch path starts a process."""
    from scripts.whoami.agent_accounts import claude_config_file

    target = config_dir.path if isinstance(config_dir, ClaudeTrustFile) else claude_config_file(config_dir)
    try:
        folder = folder.resolve()
        result = _write_claude_trust(folder, target, repository_trust_key(folder))
    except (OSError, subprocess.SubprocessError, HerdrFailure) as error:
        reason = f"{folder}: trust anomaly: {target}: {error}"
    else:
        if isinstance(result, Trusted):
            return
        reason = f"{folder}: trust anomaly: {target}: {result.error_class}"
    reason = " ".join(reason.splitlines())
    raise HerdrFailure(reason, "claude_trust")


def repository_root(directory: Path) -> Path:
    return _repository_key(directory, "--show-toplevel")


def repository_trust_key(directory: Path) -> Path:
    return _repository_key(directory, "--git-common-dir")


def _repository_key(directory: Path, flag: str) -> Path:
    # Trust belongs to the requested directory, independent of inherited Git
    # repository overrides and the caller's global or system configuration.
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
    result = pane_reader.run_program(["git", "-C", str(directory), "rev-parse", "--path-format=absolute", flag],
                         environment=environment)
    if result.returncode != 0:
        return directory
    found = result.stdout.strip()
    if not found or not Path(found).is_absolute():
        print(f"herdr {directory}: repository path is unknown", file=sys.stderr)
        return directory
    path = Path(found)
    return path.parent if flag == "--git-common-dir" else path


def live_sessions() -> list[SessionEntry]:
    response = pane_reader.decode_object(Herdr("default").run("session", "list", "--json"), "herdr session list")
    payload = pane_reader.json_object(response["result"], "herdr session result") if "result" in response else response
    sessions: list[SessionEntry] = []
    for item in pane_reader.json_items(payload.get("sessions"), "herdr sessions"):
        entry = pane_reader.json_object(item, "herdr session")
        running, default = entry.get("running"), entry.get("default")
        if not isinstance(running, bool) or not isinstance(default, bool):
            raise HerdrFailure("herdr session: running and default must be booleans")
        session: SessionEntry = {
            "name": pane_reader.json_text(entry.get("name"), "herdr session name"),
            "running": running,
            "default": default,
            "session_dir": pane_reader.json_text(entry.get("session_dir"), "herdr session directory"),
            "socket_path": pane_reader.json_text(entry.get("socket_path"), "herdr session socket"),
        }
        if running:
            sessions.append(session)
    return sessions


def generated_session_name(text: str, suffix: str = "") -> str:
    tail = "-" + suffix if suffix else ""
    tail = re.sub(r"[^A-Za-z0-9_.-]", "-", tail)[:63]
    base = re.sub(r"[^A-Za-z0-9_.-]", "-", text)[:64 - len(tail)] or "-"
    if base in (".", ".."):
        base = "-"
    return base + tail


def _timeout(timeout_ms: object) -> None:
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms < 0:
        raise HerdrFailure("timeout must be a nonnegative integer in milliseconds")


def server_answering(status: subprocess.CompletedProcess[str]) -> bool:
    return status.returncode == 0 and "status: running" in status.stdout.splitlines()


def _workspace_startup_state(value: object) -> _WorkspaceStartupState:
    workspace = pane_reader.json_object(value, "herdr workspace")
    workspace_id = pane_reader.json_text(workspace.get("workspace_id"), "herdr workspace id")
    tab_count, pane_count = workspace.get("tab_count"), workspace.get("pane_count")
    untouched = (workspace.get("label") == "~" and type(tab_count) is int and tab_count == 1
                 and type(pane_count) is int and pane_count == 1 and workspace.get("agent_status") == "unknown")
    return _WorkspaceStartupState(workspace_id,
        _StartupShellEvidence.UNTOUCHED if untouched else _StartupShellEvidence.PRESERVE)


def _pane_startup_state(value: object) -> _PaneStartupState:
    pane = pane_reader.json_object(value, "herdr pane")
    pane_id = pane_reader.json_text(pane.get("pane_id"), "herdr pane id")
    revision, scroll = pane.get("revision"), pane.get("scroll")
    scrollback = (pane_reader.json_object(cast(object, scroll), "herdr pane scroll").get("max_offset_from_bottom")
                  if isinstance(scroll, dict) else None)
    untouched = (pane.get("agent") is None and pane.get("agent_status") == "unknown"
                 and pane.get("cwd") == str(Path.home()) and pane.get("foreground_cwd") == str(Path.home())
                 and type(revision) is int and revision == 0 and type(scrollback) is int and scrollback == 0)
    return _PaneStartupState(pane_id,
        _StartupShellEvidence.UNTOUCHED if untouched else _StartupShellEvidence.PRESERVE)


def _untouched_startup_shell(workspace: _WorkspaceStartupState, panes: list[_PaneStartupState]) -> bool:
    """Missing evidence preserves the workspace rather than risking live work."""
    members = [pane for pane in panes if pane.pane_id.split(":", 1)[0] == workspace.workspace_id]
    return (workspace.evidence is _StartupShellEvidence.UNTOUCHED and len(members) == 1
            and members[0].evidence is _StartupShellEvidence.UNTOUCHED)


def keeps_restored_layout(session: str) -> bool:
    """Keep restored panes regardless of the server name."""
    del session
    return True


def _server_unit_active(name: str) -> bool:
    return pane_reader.run_program([
        os.environ.get("SYSTEMCTL", "systemctl"), "--user", "is-active", pane_reader.server_unit(name),
    ]).returncode == 0


def _installed_server_unit(name: str) -> bool:
    """True when a unit file defines the server's unit (the boot unit); a transient unit does not count."""
    shown = pane_reader.run_program([
        os.environ.get("SYSTEMCTL", "systemctl"), "--user", "show", "-p", "FragmentPath", "--value", pane_reader.server_unit(name),
    ])
    path = shown.stdout.strip()
    return shown.returncode == 0 and bool(path) and "/transient/" not in path


def _pane_shell_path() -> Path:
    """The pane shell wrapper. One path for every worktree, because a running server keeps it in SHELL."""
    state = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(state) / "herdr" / "pane-shell"


def _pane_shell() -> str:
    """The shell that panes run: the caller's SHELL when it is an executable file, else /bin/sh.

    A systemd-run service gets the user manager's environment, not the caller's, so the value goes to it explicitly.
    """
    shell = os.environ.get("SHELL", "")
    if (shell and Path(shell).is_absolute() and os.path.isfile(shell) and os.access(shell, os.X_OK)
            and Path(shell).resolve() != _pane_shell_path().resolve()):
        return shell
    return "/bin/sh"


def refresh_pane_shell() -> str:
    """Rewrite an existing pane shell wrapper when the agent scope settings changed (List 890).

    New panes then take the new settings without a server restart. Open panes keep their scope.
    Return the failure reason, or an empty string.
    """
    path = _pane_shell_path()
    try:
        current = path.read_text(encoding="utf-8")
        expected = _PANE_SHELL_SCRIPT.replace("@SCOPE_PREFIX@", shlex.join(agent_scope_command()))
    except FileNotFoundError:
        return ""
    except (OSError, conf.Unusable) as error:
        return str(error)
    return "" if current == expected else _pane_scopes_unavailable()


def _pane_scopes_unavailable() -> str:
    """Probe a scope and write the wrapper. Return the failure reason, or an empty string."""
    prefix, unavailable = agent_scope_prefix()
    if unavailable:
        return unavailable
    path = _pane_shell_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        staged = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        _ = staged.write_text(_PANE_SHELL_SCRIPT.replace("@SCOPE_PREFIX@", shlex.join(prefix)), encoding="utf-8")
        # The mode is set before the replace: a server that runs now never finds a wrapper it cannot run.
        staged.chmod(0o755)
        _ = staged.replace(path)
    except OSError as error:
        return f"cannot write {path}: {error}"
    return ""


def _submit_server(client: Herdr) -> subprocess.CompletedProcess[str]:
    # The shared session's server has a boot unit; a transient unit of its name cannot start beside it.
    if client.session == shared_session() and _installed_server_unit(client.session):
        return pane_reader.run_program([os.environ.get("SYSTEMCTL", "systemctl"), "--user", "start", pane_reader.server_unit(client.session)])
    # Each pane shell uses the configured agent slice. The unit holds only the server.
    unavailable = " ".join(_pane_scopes_unavailable().splitlines())
    if unavailable:
        print(f"herdr {client.session}: pane scopes unavailable, panes stay in the server unit: {unavailable}",
              file=sys.stderr)
    shell = [] if unavailable else [f"--setenv=SHELL={_pane_shell_path()}", f"--setenv=HERDR_PANE_SHELL={_pane_shell()}"]
    return pane_reader.run_program([
        os.environ.get("SYSTEMD_RUN", "systemd-run"), "--user", f"--unit={pane_reader.server_unit(client.session)}",
        "--collect", *_SERVER_PROPERTIES, *shell, *client.argv("server"),
    ])


def _server_start_failure(name: str) -> HerdrFailure:
    message = f"herdr server for {name} did not start"
    log = pane_reader.session_socket(name).with_name("herdr-server.log")
    if log.exists():
        message += f"; see {log}"
    return HerdrFailure(message)


def _start_darwin_server(client: Herdr, timeout_ms: int, *, session_kind: SecuritySession) -> ServerCreated | ServerAdopted:
    from scripts.lib.detached import DiscardOutput, ExplicitEnvironment, DetachedChildExited, DetachedStartFailure, start_detached

    deadline = time.monotonic() + operation_deadline.remaining(min(10.0, timeout_ms / 1000))
    try:
        if server_answering(pane_reader.run_program(client.argv("status", "server"),
                                        timeout=max(0.001, deadline - time.monotonic()))):
            return ServerAdopted()
    except subprocess.TimeoutExpired:
        pass
    if time.monotonic() >= deadline:
        print(f"herdr {client.session}: server start is pending", file=sys.stderr)
        return ServerAdopted()
    if not isinstance(session_kind, DesktopSession):
        print(f"herdr {client.session}: desktop context is unknown; opening a desktop window", file=sys.stderr)
        _ = restore_server(client.session, timeout_ms, session_kind=session_kind)
        return ServerAdopted()
    holders: set[int] = set()

    def ready() -> bool:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            if server_answering(pane_reader.run_program(client.argv("status", "server"), timeout=remaining)):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                holders.update(listener.pid for listener in pane_reader.darwin_bound_sockets(timeout=remaining)
                               if listener.path == pane_reader.session_socket(client.session))
                return bool(holders)
        except subprocess.TimeoutExpired:
            pass
        return False

    operation_deadline.check()
    try:
        pid = start_detached(client.argv("server"), ready=ready, within=deadline - time.monotonic(),
                             output=DiscardOutput(), environment=ExplicitEnvironment(pane_reader.unmarked_environment()))
    except DetachedChildExited as error:
        if holders and holders != {error.pid}:
            return ServerAdopted()
        raise _server_start_failure(client.session) from error
    except (DetachedStartFailure, HerdrFailure) as error:
        raise _server_start_failure(client.session) from error
    if holders != {pid}:
        try:
            identity = _startup_process_reader(pane_reader.PROGRAM_TIMEOUT_SECONDS).identity(pid)
            if check_target(identity, action="signal"):
                operation_deadline.check()
                os.kill(pid, signal.SIGTERM)
        except (_StartupProcessGone, ProcessLookupError, FileNotFoundError):
            pass
        except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"herdr {client.session}: child {pid} retained: {error}", file=sys.stderr)
        return ServerAdopted()
    return ServerCreated()


@reboot_lock()
def start_server(name: str, timeout_ms: int, *,
                 session_kind: SecuritySession | SessionKindNotRead = _SESSION_KIND_NOT_READ) -> ServerCreated | ServerAdopted:
    _timeout(timeout_ms)
    herdr = Herdr(name)
    if pane_reader.platform() == "darwin":
        return _start_darwin_server(herdr, timeout_ms,
            session_kind=security_session() if isinstance(session_kind, SessionKindNotRead) else session_kind)
    deadline = time.monotonic() + operation_deadline.remaining(timeout_ms / 1000)
    try:
        if server_answering(pane_reader.run_program(herdr.argv("status", "server"), timeout=max(0.001, timeout_ms / 1000))):
            return ServerAdopted()
    except subprocess.TimeoutExpired:
        pass
    pane_reader.require_success(_submit_server(herdr), f"start {pane_reader.server_unit(name)}")
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print(f"herdr {name}: server is pending after {timeout_ms} ms", file=sys.stderr)
            return ServerCreated()
        try:
            if server_answering(pane_reader.run_program(herdr.argv("status", "server"), timeout=max(0.001, remaining))):
                if _server_unit_active(name):
                    return ServerCreated()
                return ServerAdopted()
        except subprocess.TimeoutExpired:
            pass
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(PANE_POLL_SECONDS, remaining))


@reboot_lock()
def restore_server(name: str, timeout_ms: int, *,
                   session_kind: SecuritySession) -> ServerCreated | ServerAdopted | WindowServerCreated:
    """Start in Aqua directly, or let a desktop attach window bootstrap its server."""
    _timeout(timeout_ms)
    if pane_reader.platform() != "darwin" or isinstance(session_kind, DesktopSession):
        if pane_reader.platform() == "darwin":
            return start_server(name, timeout_ms, session_kind=session_kind)
        return start_server(name, timeout_ms)
    client = Herdr(name)
    deadline = time.monotonic() + min(15.0, timeout_ms / 1000)
    try:
        if server_answering(pane_reader.run_program(client.argv("status", "server"),
                                        timeout=max(0.001, deadline - time.monotonic()))):
            return ServerAdopted()
        # An existing listener that has not answered yet is also another launch's.
        if any(item.path == pane_reader.session_socket(name) for item in pane_reader.darwin_bound_sockets(
                timeout=max(0.001, deadline - time.monotonic()))):
            print(f"herdr {name}: existing listener is pending; listener retained", file=sys.stderr)
            return ServerAdopted()
    except (OSError, subprocess.SubprocessError, HerdrFailure) as error:
        print(f"herdr {name}: listener evidence is unknown: {error}", file=sys.stderr)
    try:
        pane_reader.require_success(pane_reader.run_program([
            os.environ.get("SHUTDOWN_OPEN", "open"), "-na", "/Applications/Nix Apps/Ghostty.app",
            "--args", "-e", pane_reader.herdr_binary(), "session", "attach", name,
        ], timeout=max(0.001, deadline - time.monotonic())), "open Mac desktop window")
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            if server_answering(pane_reader.run_program(client.argv("status", "server"), timeout=max(0.001, remaining))):
                return WindowServerCreated()
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(PANE_POLL_SECONDS, remaining))
    except (OSError, subprocess.SubprocessError, HerdrFailure) as error:
        print(f"herdr {name}: desktop start is incomplete: {error}", file=sys.stderr)
    print(f"herdr {name}: desktop server is pending", file=sys.stderr)
    return WindowServerCreated()


def shared_session(*, dependencies: Callable[[Path], None] | None = None) -> str:
    """The one herdr session every Claude session lives in, one workspace per production and one tab
    per Claude session: `agents`, or the name in `herdr/shared-session` under the config directory.

    """
    path = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "herdr" / "shared-session"
    if dependencies is not None:
        dependencies(path)
    try:
        name = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return SHARED_SESSION
    return name


def row_workspace(row: staff.StaffRow | staff.StaffRoot, record: staff.StaffSnapshot, name: str) -> str:
    """Select the configured producer workspace or the owner's workspace."""
    if isinstance(row, staff.StaffRow) and base_kind(row.kind) == "producer":
        return conf.read_or_repository("staff").text("producer_workspace")
    while isinstance(row, staff.StaffRow):
        if base_kind(row.kind) == "showrunner":
            return row.name
        row = record.parent_of(row) or staff.STAFF_ROOT
    return name or shared_session()


def attach_hint(space: str, tab: str) -> str:
    """Where the user finds one Claude session: its tab in a workspace of the shared session."""
    return f"herdr session attach {shared_session()}, workspace {space}, tab {tab}"


class TabMemberArgument(TypedDict, total=False):
    member: str


def open_tab(name: str, space: str, title: str, cwd: str, environment: dict[str, str], *, member: str = "") -> str:
    member_argument: TabMemberArgument = {"member": member} if member else {}
    return Herdr(name).open_tab(space, title, cwd, environment, **member_argument)


def save_shared_layout(running: set[str]) -> None:
    """Save the layout and refresh the Accounts observation during Herdr upkeep."""
    name = shared_session()
    if name in running:
        client = Herdr(name)
        with _LayoutLock(name):
            client.save_layout()
    _record_accounts_page_observation()


def _record_accounts_page_observation() -> None:
    """Publish account and session facts outside the layout lock."""
    record = cast(Callable[[], None], import_module("scripts.accounts.accounts").record_accounts_page_observation)
    with operation_deadline.within(time.monotonic() + pane_reader.PROGRAM_TIMEOUT_SECONDS):
        record()


def reload_agent_rules(name: str) -> bool:
    """Return whether session `name` reloaded its detection rules; report a failure on stderr."""
    try:
        _ = Herdr(name).run("server", "reload-agent-manifests")
    except HerdrFailure as error:
        print(f"herdr {name}: detection rules not reloaded: {error}", file=sys.stderr)
        return False
    return True


def close_agent(session: str, pane: str) -> None:
    """Close the selected tab, or stop its separate server."""
    if session != shared_session():
        stop_session(session)
        return
    client = Herdr(session)
    path = pane_launch.record_directory() / f"{session}.json"
    if pane in pane_launch.read_valid_entries(path):
        _ = client.close_retained_pane(pane)
        return
    rows = client.listed("pane")
    selected = next((row for row in rows if row.get("pane_id") == pane), None)
    if selected is None:
        return
    tab = pane_reader.json_text(selected.get("tab_id"), "herdr pane tab id")
    if any(row.get("tab_id") == tab and row.get("pane_id") != pane for row in rows):
        raise HerdrFailure(f"{pane}: would close another pane in tab {tab}", "wrong_target")
    target = ""
    terminal = pane_reader.json_text(selected.get("terminal_id", ""), "herdr terminal id")
    pane_info: pane_reader.PaneIdentity = {
        "pane_id": pane, "terminal_id": terminal, "session_id": target or None,
        "workspace_id": pane_reader.json_text(selected.get("workspace_id", ""), "herdr workspace id"),
    }
    if not check_target(target, action="close", place=HerdrPlace(session, pane),
                        terminal=terminal, pane_info=pane_info, client=client):
        return
    _ = client.run("tab", "close", tab)
    remaining = pane_reader.json_items(client.result("pane", "list").get("panes"), "herdr pane list")
    if any((row := pane_reader.json_object(item, "herdr pane")).get("pane_id") == pane
           or terminal and row.get("terminal_id") == terminal for item in remaining):
        raise HerdrFailure(f"{pane}: tab closure is not confirmed")


def repair_retained_launches(record: staff.StaffSnapshot, directory: Path, *,
                             member: staff.StaffId | None = None, dry_run: bool = False) -> list[str]:
    """Repair legacy records for outside callers using current native sessions."""
    groups: dict[staff.StaffId, list[pane_launch.LaunchPublication]] = {}
    notes: list[str] = []
    for path in sorted(directory.glob("*.json")):
        try:
            entries = pane_launch.read_valid_entries(path)
        except (OSError, ValueError) as error:
            notes.append(f"{path}: legacy records are unknown: {error}")
            continue
        for entry in entries.values():
            owner = record.by_member_reference(pane_launch.reference_id(entry))
            if owner is not None and (member is None or owner.id == member):
                groups.setdefault(owner.id, []).append(pane_launch.LaunchPublication(path, entry))
    for identity, publications in groups.items():
        owner = record.by_id(identity)
        if owner is None or len(publications) < 2:
            continue
        proved: list[pane_launch.LaunchPublication] = []
        for publication in publications:
            try:
                client = Herdr(publication.path.stem)
                if not any(row["pane_id"] == publication.entry["pane_id"] for row in client.panes()):
                    continue
                if client.native_session(publication.entry["pane_id"],
                                         pane_launch.agent_kind(publication.entry), pane_reader.PROGRAM_TIMEOUT_SECONDS) == owner.current_session:
                    proved.append(publication)
            except (HerdrFailure, OSError, ValueError):
                continue
        if len(proved) != 1:
            notes.append(f"{owner.name}: current pane is unknown or duplicated; legacy records retained")
            continue
        winner = proved[0]
        for publication in publications:
            if publication == winner:
                continue
            pane = publication.entry["pane_id"]
            client = Herdr(publication.path.stem)
            try:
                selected = next((row for row in client.panes() if row["pane_id"] == pane), None)
                if Herdr(winner.path.stem).native_session(
                        winner.entry["pane_id"], pane_launch.agent_kind(winner.entry),
                        pane_reader.PROGRAM_TIMEOUT_SECONDS) != owner.current_session:
                    notes.append(f"{owner.name}: current session changed; legacy pane {pane} retained")
                    continue
                if not dry_run:
                    if selected is not None and not client.close_tab_confirmed(
                            pane, terminal=selected.get("terminal_id", "")):
                        notes.append(f"{owner.name}: legacy pane {pane} closure is pending; record retained")
                        continue
                    pane_launch.retire_launch(publication.path, pane, publication.entry)
                notes.append(f"{client.session}:{pane}: stale launch retired" if not dry_run
                             else f"{client.session}:{pane}: would retire stale launch")
            except (HerdrFailure, OSError, ValueError) as error:
                if isinstance(error, HerdrFailure) and error.code == "wrong_target":
                    raise
                notes.append(f"{owner.name}: legacy pane {pane} retained: {error}")
    return notes


def stop_session(name: str) -> None:
    """Stop the selected server and its service, while preserving other sessions."""
    if name == shared_session():
        raise HerdrFailure(f"would stop other sessions in herdr session {name}; close one tab instead", "wrong_target")
    client = Herdr(name)
    try:
        result = pane_reader.run_program(client.argv("server", "stop"))
        pane_reader.require_success(result, f"stop herdr session {name}")
    finally:
        if pane_reader.platform() != "darwin":
            if _server_unit_active(name):
                pane_reader.require_success(pane_reader.run_program([os.environ.get("SYSTEMCTL", "systemctl"), "--user", "stop", pane_reader.server_unit(name)]),
                                f"stop {pane_reader.server_unit(name)}")


def exited_process_pid(reason: str) -> int | None:
    """Return the PID from an exact process exit reason."""
    match = re.fullmatch(r"pid ([1-9][0-9]{0,9}): process exited", reason)
    return int(match[1]) if match else None


@contextmanager
def observe_runtime_identities(identities: pane_reader.RuntimeIdentities) -> Generator[None]:
    """Share Claude registry proofs during move preparation."""
    token = pane_reader.runtime_identities.set(identities)
    try:
        yield
    finally:
        pane_reader.runtime_identities.reset(token)


def check_native_target(pid: int, kind: str, expected: pane_reader.NativeAgentProcess) -> bool:
    """Check the current conversation and process generation before a signal."""
    try:
        target = _startup_process_reader(pane_reader.PROGRAM_TIMEOUT_SECONDS).identity(pid)
    except (_StartupProcessGone, FileNotFoundError) as error:
        raise ProcessLookupError(f"process {pid}: exited") from error
    place = pane_reader.herdr_place_of(pid)
    if isinstance(place, HerdrPlace):
        forget_pane_evidence(place.session, place.pane)
    try:
        observed = pane_reader.native_process(pid, kind)
    except pane_reader.CodexPaneStarting:
        return False
    if observed != expected:
        return False
    return check_target(target, action="signal")


def _process_display_name(pid: int) -> str:
    """Use the tab or registry name when available; otherwise use the pid."""
    try:
        place = pane_reader.observed_process_placement(pid)
        if isinstance(place, HerdrPlace):
            tab = Herdr(place.session).pane_tab(place.pane)[2]
            record = _tab_staff()
            owner = record.by_id(staff.StaffId(tab["staff_id"])) if not isinstance(tab, UnownedTab) else None
            name = (owner.name if owner is not None else tab.title if isinstance(tab, UnownedTab) else "").strip()
            if name:
                return name
    except (HerdrFailure, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        pass
    try:
        for record in runtime_sessions.running_sessions():
            if record["pid"] == pid and record["name"].strip():
                return record["name"]
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        pass
    return f"pid {pid}"


def codex_managed_daemon(arguments: list[str]) -> bool:
    """Identify the shared daemon and its helpers, which hold no thread."""
    if not is_codex_process(arguments):
        return False
    index = 2 if Path(arguments[0]).name in {"node", "nodejs"} else 1
    commands = arguments[index:]
    if "app-server" not in commands:
        return False
    server = commands.index("app-server")
    return "--managed-daemon" in commands or commands[server + 1:server + 2] == ["daemon"]


def codex_has_launch_marker(arguments: list[str], marker: str) -> bool:
    if not is_codex_process(arguments):
        return False
    options = iter(arguments[2:] if Path(arguments[0]).name in {"node", "nodejs"} else arguments[1:])
    for argument in options:
        if argument == "--":
            break
        option, value = pane_reader.codex_option(argument, options)
        if option in ("-c", "--config") and value.partition("=")[0] == marker.partition("=")[0]:
            return True
    return False


def codex_processes_for_launch(marker: str) -> tuple[AgentProcessIdentity, ...]:
    """Find a Codex start by its saved argument, even after its terminal closes."""
    def candidates() -> Iterator[tuple[int, list[str]]]:
        if pane_reader.platform() == "darwin":
            for process in pane_reader.darwin_processes(complete=True):
                if isinstance(process.arguments, pane_reader.ReadProcessArguments):
                    yield process.pid, list(process.arguments.argv)
                elif Path(process.executable).name in {"codex", "node", "nodejs"}:
                    raise HerdrFailure(process.arguments.reason)
            return
        for path in pane_reader.proc_root().iterdir():
            if not path.name.isdecimal():
                continue
            try:
                if path.stat().st_uid == os.getuid():
                    yield int(path.name), pane_reader.process_arguments(path)
            except (FileNotFoundError, ProcessLookupError):
                continue

    found: list[AgentProcessIdentity] = []
    for pid, arguments in candidates():
        if not codex_has_launch_marker(arguments, marker):
            continue
        before = agent_process_identity(pid)
        if before is None:
            continue
        try:
            matches = codex_has_launch_marker(_startup_process_reader().arguments(pid), marker)
        except (FileNotFoundError, ProcessLookupError, _StartupProcessGone):
            continue
        if matches and agent_process_identity(pid) == before:
            found.append(before)
    return tuple(found)


@dataclass(frozen=True)
class LiveConversation:
    """The target conversation runs in these processes or a hosted thread."""

    kind: Literal["claude", "codex"]
    pids: tuple[int, ...]


@dataclass(frozen=True)
class StoppedConversation:
    """A complete read found no live target conversation."""


@dataclass(frozen=True)
class UnknownConversation:
    """Incomplete evidence cannot prove that the target conversation stopped."""

    reason: str
    shared_codex: bool = False


def conversation_note(observed: UnknownConversation) -> None:
    print(f"anomaly: {' '.join(observed.reason.splitlines())}; not blocking", file=sys.stderr)


@dataclass(frozen=True)
class CodexConversations:
    """One pass shares these live Codex threads and incomplete process reads."""

    live: Mapping[str, tuple[int, ...]]
    unknown: tuple[str, ...]


@final
class LoadedThreadRpc:
    """Read native loaded-thread replies within one deadline."""

    def __init__(self, port: int, deadline: float) -> None:
        self.deadline: float = deadline
        self.connection: socket.socket = socket.create_connection(("127.0.0.1", port), timeout=self.remaining())
        self.buffer: bytearray = bytearray()
        self.counter: int = 0
        try:
            key = base64.b64encode(secrets.token_bytes(16)).decode()
            self.connection.sendall((f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n").encode())
            while b"\r\n\r\n" not in self.buffer:
                self.receive()
            header, _, rest = self.buffer.partition(b"\r\n\r\n")
            if b" 101 " not in header.split(b"\r\n")[0]:
                raise ValueError("server refused the websocket handshake")
            self.buffer = bytearray(rest)
            _ = self.call("initialize", {"clientInfo": {"name": "staff-observe", "version": "1.0"},
                                         "capabilities": {"experimentalApi": True}})
        except BaseException:
            self.connection.close()
            raise

    def remaining(self) -> float:
        if time.monotonic() >= worker_lifecycle.effective_deadline():
            raise worker_lifecycle.OperationDeadlineExpired("shutdown incomplete: RPC operation deadline expired")
        remaining = min(self.deadline, worker_lifecycle.effective_deadline()) - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("loaded-thread observation timed out")
        return remaining

    def receive(self) -> None:
        self.connection.settimeout(self.remaining())
        data = self.connection.recv(262144)
        if not data:
            raise ConnectionError("server closed the connection")
        self.buffer.extend(data)

    def take(self, size: int) -> bytes:
        while len(self.buffer) < size:
            self.receive()
        data = bytes(self.buffer[:size])
        del self.buffer[:size]
        return data

    def call(self, method: str, params: dict[str, object], timeout: float = math.inf) -> dict[str, object]:
        deadline = self.deadline
        self.deadline = min(deadline, time.monotonic() + timeout)
        try:
            self.counter += 1
            data = json.dumps({"jsonrpc": "2.0", "id": self.counter, "method": method, "params": params}).encode()
            mask = secrets.token_bytes(4)
            length = len(data)
            header = bytes((0x81, 0x80 | length)) if length < 126 else (
                bytes((0x81, 0xFE)) + struct.pack(">H", length) if length < 65536
                else bytes((0x81, 0xFF)) + struct.pack(">Q", length))
            self.connection.settimeout(self.remaining())
            self.connection.sendall(header + mask + bytes(byte ^ mask[index % 4] for index, byte in enumerate(data)))
            while True:
                header = self.take(2)
                length = header[1] & 0x7F
                if length in (126, 127):
                    length = int.from_bytes(self.take(2 if length == 126 else 8), "big")
                payload = self.take(length)
                if header[0] & 0x0F == 8:
                    raise ConnectionError("server sent close")
                if header[0] & 0x0F not in (1, 2):
                    continue
                message = cast(object, json.loads(payload))
                if not isinstance(message, dict):
                    continue
                reply = cast(dict[str, object], message)
                if reply.get("id") != self.counter:
                    continue
                return reply
        finally:
            self.deadline = deadline


class LoadedThreadClient(Protocol):
    def call(self, method: str, params: dict[str, object], timeout: float = ...) -> Mapping[str, object]: ...


def loaded_threads(client: LoadedThreadClient, deadline: float) -> set[str]:
    """Read every loaded-thread page before the supplied deadline."""
    threads: set[str] = set()
    cursor = ""
    seen: set[str] = set()
    while time.monotonic() < deadline:
        response = client.call("thread/loaded/list", {"cursor": cursor} if cursor else {},
                               timeout=max(0.01, deadline - time.monotonic()))
        if response.get("error"):
            raise ValueError(f"thread/loaded/list failed: {response['error']}")
        result = response.get("result")
        listed = cast(dict[str, object], result) if isinstance(result, dict) else {}
        data = listed.get("data")
        if not isinstance(data, list):
            raise ValueError("server returned no loaded-thread list")
        for item in cast(list[object], data):
            if not isinstance(item, str) or not item:
                raise ValueError("server returned an invalid loaded-thread id")
            threads.add(item)
        next_cursor = listed.get("nextCursor")
        if next_cursor is None or next_cursor == "":
            return threads
        if not isinstance(next_cursor, str) or next_cursor in seen:
            raise ValueError("server returned an invalid loaded-thread cursor")
        cursor = next_cursor
        seen.add(cursor)
    if time.monotonic() >= worker_lifecycle.effective_deadline():
        raise worker_lifecycle.OperationDeadlineExpired("shutdown incomplete: RPC operation deadline expired")
    raise ValueError("loaded-thread list timed out")


_shared_codex_scans: ContextVar[list[pane_reader.CodexProcessScan] | None] = ContextVar("_shared_codex_scans", default=None)


@contextmanager
def share_codex_scan() -> Generator[None]:
    """Read the Codex processes and daemons once for a group of checks that change nothing."""
    token = _shared_codex_scans.set([])
    try:
        yield
    finally:
        _shared_codex_scans.reset(token)


@observation_snapshot()
def codex_conversations(*, wanted: str = "") -> CodexConversations:
    from scripts.message import codex_daemon

    shared = _shared_codex_scans.get()
    if shared:
        scan = shared[0]
    else:
        scan = pane_reader.codex_process_scan()
        scan.daemons.update((read.owner.home, read.sessions) for read in codex_daemon.read_daemons(os.environ))
        if shared is not None:
            shared.append(scan)
    with pane_reader.use_codex_scan(scan):
        return _codex_conversations(scan, wanted)


def _codex_conversations(scan: pane_reader.CodexProcessScan, wanted: str) -> CodexConversations:
    from scripts.message import codex_daemon

    if wanted in scan.live:
        return CodexConversations(scan.live, ())
    candidates = scan.candidates
    unknown: list[tuple[int, str] | str] = []
    process_root = scan.root
    process_paths = scan.paths

    @cache
    def pane_servers() -> dict[int, str]:
        return pane_reader.live_server_processes(process_paths)

    def add_unknown(pid: int, reason: str) -> None:
        """Count terminal foreground groups; failed process reads retain uncertainty."""
        try:
            if pane_reader.platform() == "darwin":
                result = pane_reader.run_program([os.environ.get("HERDR_PS", "ps"), "-o", "pgid=,tpgid=", "-p", str(pid)],
                                     timeout=pane_reader.PROGRAM_TIMEOUT_SECONDS)
                pane_reader.require_success(result, "Codex terminal process group")
                group, foreground = map(int, result.stdout.split())
                if foreground <= 0 or group != foreground:
                    return
            else:
                stat = (process_root / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
                group, foreground = int(stat[2]), int(stat[5])
                if foreground <= 0 or group != foreground:
                    return
                leader = (process_root / stat[3] / "stat").read_text().rsplit(")", 1)[1].split()
                if int(leader[1]) not in pane_servers():
                    return
        except (OSError, ValueError, IndexError, HerdrFailure, subprocess.SubprocessError):
            pass
        unknown.append((pid, reason))

    @cache
    def launch_records(session: str) -> dict[str, pane_launch.PaneLaunch]:
        return pane_launch.read_valid_entries(pane_launch.record_directory() / f"{session}.json", record=_tab_staff())

    def runs_another_row(pid: int, launched: str = "") -> bool:
        """A pane launch record that names another staff row proves the pane runs that row's thread."""
        if not wanted or launched == wanted:
            return False
        try:
            place = pane_reader.observed_process_placement(pid)
            if not isinstance(place, HerdrPlace):
                return False
            entry = launch_records(place.session).get(place.pane)
            if entry is None or entry.get("session_id") == wanted:
                return False
            record = _tab_staff()
            reference = pane_launch.launch_reference(entry, record)
            owner = record.by_id(reference.id) if isinstance(reference, pane_launch.StaffLaunchReference) else None
        except (HerdrFailure, OSError, ValueError):
            return False
        return owner is not None and wanted not in (owner.id, owner.current_session)

    for problem in scan.unknown:
        if isinstance(problem, str):
            unknown.append(problem)
        else:
            add_unknown(*problem)
    live: dict[str, tuple[int, ...]] = {}
    daemon_reads = scan.daemons
    for home, observed in daemon_reads.items():
        if isinstance(observed, codex_daemon.DaemonUnreadable):
            unknown.append(f"{home} (Codex daemon unknown: {observed.reason})")
        else:
            for session in observed:
                _ = live.setdefault(session.thread_id, ())
    for pid, arguments in candidates:
        if not is_codex_process(arguments) or codex_managed_daemon(arguments):
            continue
        environment: dict[str, str] | None = None
        try:
            environment = pane_reader.process_environment(pid)
            observed = pane_reader.native_process(pid, "codex")
            if isinstance(observed.identity, pane_reader.LaunchArgument):
                # A sibling launch with no thread report yet does not block this row's proof.
                if not runs_another_row(pid, observed.identity.id):
                    add_unknown(pid, "Codex thread unknown")
            else:
                identity = observed.current_identity
                live[identity] = (*live.get(identity, ()), pid)
        except ProcessLookupError:
            continue
        except (HerdrFailure, OSError, ValueError) as error:
            observations = pane_reader.pane_observations.get()
            if (isinstance(error, pane_reader.CodexPaneStarting) and observations is not None
                    and isinstance(observations.process_places.get(pid), HerdrPlace)):
                continue
            if environment is not None:
                if "--no-daemon" not in arguments:
                    home = Path(environment.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()
                    if home in daemon_reads:
                        # A failed daemon read already has one note for its account.
                        continue
            if not runs_another_row(pid):
                add_unknown(pid, "Codex thread unknown")
    scan.live.update(live)
    if wanted in live:
        return CodexConversations(live, ())

    def exited(pid: int) -> bool:
        # Only the candidate's own process record can prove its exit.
        if pane_reader.platform() == "darwin":
            try:
                _ = pane_reader.darwin_process_identity(pid)
            except pane_reader.DarwinProcessGone:
                return True
            except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
                return False
        else:
            try:
                _ = (process_root / str(pid) / "stat").stat()
            except (FileNotFoundError, ProcessLookupError):
                return True
            except OSError:
                return False
        return False

    return CodexConversations(live, tuple(
        entry if isinstance(entry, str) else f"{_process_display_name(entry[0])} ({entry[1]})"
        for entry in unknown if isinstance(entry, str) or not exited(entry[0])))


def read_conversation(identity: str, kind: str = "", *,
                      codex: CodexConversations | None = None) -> LiveConversation | StoppedConversation | UnknownConversation:
    """Read one current conversation across the native runtimes and hosted threads."""
    unknown: list[str] = []
    shared_codex = False
    if kind != "codex":
        try:
            observed = runtime_sessions.session_liveness(identity)
            if isinstance(observed, runtime_sessions.LiveSessionProcess):
                return LiveConversation("claude", (observed.pid,))
            if isinstance(observed, runtime_sessions.SessionLivenessUnknown):
                match = re.search(r"(?:pid )?(\d+)(?:\.json|$)", observed.reason)
                name = _process_display_name(int(match[1])) if match else identity
                unknown.append(f"{name} (Claude session unknown: {observed.reason})")
        except (HerdrFailure, OSError, ValueError) as error:
            unknown.append(f"{identity} (Claude session unknown: {error})")
    if kind != "claude":
        codex = codex_conversations(wanted=identity) if codex is None else codex
        if identity in codex.live:
            return LiveConversation("codex", codex.live[identity])
        shared_codex = not unknown and bool(codex.unknown)
        unknown.extend(codex.unknown)
    if unknown:
        first = " ".join(unknown[0].splitlines())
        return UnknownConversation(f"{identity} is not proved live or stopped: {len(unknown)} processes unknown, first: {first}",
                                   shared_codex=shared_codex)
    return StoppedConversation()


def codex_notes(codex: CodexConversations) -> None:
    """Print each shared reason from the snapshot once."""
    for reason in dict.fromkeys(codex.unknown):
        conversation_note(UnknownConversation(reason))


def running_codex_threads(*, thread_host: Callable[[list[str]], bool],
                          codex: CodexConversations | None = None) -> set[str]:
    """Read proved current threads, including app-server threads and excluding the shared daemon."""
    # Keep the keyword for external callers; host processes no longer exclude their threads.
    _ = thread_host
    codex = codex_conversations() if codex is None else codex
    codex_notes(codex)
    return set(codex.live)


class _StartupProcessGone(Exception):
    """The process has exited or is absent from the process snapshot."""


def _darwin_process_generation(pid: int) -> int | ProcessGenerationUnavailable:
    """Read the kernel start time without reading process environment values."""
    try:
        info = pane_reader.darwin_process_bsd_info(pid)
    except (OSError, AttributeError) as error:
        return ProcessGenerationUnavailable(f"process {pid}: libproc start time: {error}")
    except HerdrFailure:
        return ProcessGenerationUnavailable(f"process {pid}: libproc start time is unavailable")
    if not 0 <= info.pbi_start_tvusec < 1_000_000:
        return ProcessGenerationUnavailable(f"process {pid}: libproc start time is unavailable")
    return info.pbi_start_tvsec * 1_000_000 + info.pbi_start_tvusec


class _LinuxStartupProcesses:
    """Read startup facts from Linux process files."""

    def __init__(self) -> None:
        self.root: Path = pane_reader.proc_root()

    def identity(self, pid: int) -> AgentProcessIdentity:
        stat = (self.root / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        if stat[0] == "Z":
            raise _StartupProcessGone(f"process {pid}: exited")
        return AgentProcessIdentity(pid, int(stat[19]))

    def arguments(self, pid: int) -> list[str]:
        return pane_reader.process_arguments(self.root / str(pid))

    def children(self, pid: int) -> Iterable[int]:
        # Each thread has its own child list.
        for task in sorted((self.root / str(pid) / "task").iterdir(), key=lambda task: int(task.name)):
            for child in (task / "children").read_text().split():
                yield int(child)

    def foreground(self, pid: int) -> int:
        stat = (self.root / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        return int(stat[5])


class _DarwinStartupProcesses:
    """Share process tables within one startup observation."""

    def __init__(self, timeout: float | pane_reader.ProcessReadDeadline) -> None:
        self.deadline: pane_reader.ProcessReadDeadline = (timeout if isinstance(timeout, pane_reader.ProcessReadDeadline)
                                               else pane_reader.ProcessReadDeadline(time.monotonic() + timeout))
        result = pane_reader.run_program([os.environ.get("HERDR_PS", "ps"), "-axo", "pid=,ppid=,state=,lstart="],
                             timeout=self.deadline.remaining(),
                             environment={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
        pane_reader.require_success(result, "startup process identities")
        self.states: dict[int, str] = {}
        self.children_by_parent: dict[int, list[int]] = {}
        for line in result.stdout.splitlines():
            fields = line.split(maxsplit=3)
            if len(fields) != 4 or not all(field.isdecimal() for field in fields[:2]):
                raise HerdrFailure("startup process identities are unreadable")
            pid = int(fields[0])
            if pid <= 0 or pid in self.states:
                raise HerdrFailure("startup process identities are ambiguous")
            self.states[pid] = fields[2]
            self.children_by_parent.setdefault(int(fields[1]), []).append(pid)
        if not self.states:
            raise HerdrFailure("startup process identities are empty")

    def identity(self, pid: int) -> AgentProcessIdentity:
        _ = self.deadline.remaining()
        if pid not in self.states or self.states[pid].startswith("Z"):
            raise _StartupProcessGone(f"process {pid}: exited")
        generation = _darwin_process_generation(pid)
        _ = self.deadline.remaining()
        return AgentProcessIdentity(pid, generation)

    @cached_property
    def processes(self) -> dict[int, pane_reader.UserProcess]:
        return {process.pid: process for process in pane_reader.darwin_processes(timeout=self.deadline)}

    def arguments(self, pid: int) -> list[str]:
        if pid not in self.processes:
            result = pane_reader.run_program([os.environ.get("HERDR_PS", "ps"), "-o", "command=", "-p", str(pid)],
                                 timeout=self.deadline.remaining())
            try:
                pane_reader.require_darwin_process_read(result, pid, f"startup process {pid} command")
            except pane_reader.DarwinProcessGone as error:
                raise _StartupProcessGone(str(error)) from error
            return result.stdout.split()
        arguments = self.processes[pid].arguments
        if isinstance(arguments, pane_reader.UnreadableProcessArguments):
            raise HerdrFailure(arguments.reason)
        return list(arguments.argv)

    def children(self, pid: int) -> Iterable[int]:
        return self.children_by_parent.get(pid, [])

    def foreground(self, pid: int) -> int:
        result = pane_reader.run_program([os.environ.get("HERDR_PS", "ps"), "-o", "tpgid=", "-p", str(pid)],
                             timeout=self.deadline.remaining())
        pane_reader.require_darwin_process_read(result, pid, f"startup shell {pid} foreground")
        return int(result.stdout.strip())


def _startup_process_reader(timeout: float | pane_reader.ProcessReadDeadline = pane_reader.PROGRAM_TIMEOUT_SECONDS) -> _LinuxStartupProcesses | _DarwinStartupProcesses:
    return _DarwinStartupProcesses(timeout) if pane_reader.platform() == "darwin" else _LinuxStartupProcesses()


def agent_process_identity(pid: int) -> AgentProcessIdentity | None:
    """Read the saved process identity format on Linux and macOS."""
    try:
        return _startup_process_reader(operation_deadline.remaining(pane_reader.PROGRAM_TIMEOUT_SECONDS)).identity(pid)
    except (FileNotFoundError, ProcessLookupError, _StartupProcessGone):
        return None


def local_process_generation_matches(process: AgentProcessIdentity) -> bool:
    """Check one PID without reading Herdr or scanning process placement."""
    return (isinstance(process.start_ticks, int)
            and staff.UnitProcess(process.pid, process.start_ticks).matches_here())


def _track_startup_identity(tracked: set[AgentProcessIdentity], identity: AgentProcessIdentity) -> None:
    """Keep strong generation evidence when a later read is weak."""
    if (isinstance(identity.start_ticks, ProcessGenerationUnavailable)
            and any(value.pid == identity.pid and isinstance(value.start_ticks, int) for value in tracked)):
        return
    tracked.difference_update(value for value in tuple(tracked) if value.pid == identity.pid)
    tracked.add(identity)


def _startup_processes(shell: PaneShell, kind: str, tracked: set[AgentProcessIdentity],
                       timeout: float | pane_reader.ProcessReadDeadline = pane_reader.PROGRAM_TIMEOUT_SECONDS) -> AgentProcessPresent | PaneAtShell | PaneRunning | PaneProcessesUnreadable:
    """Keep identified processes across exec and parent changes; inspect every thread."""
    try:
        reader = _startup_process_reader(timeout)
    except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
        return PaneProcessesUnreadable()
    commands: list[str] = []
    pending: list[tuple[int, bool]] = [(shell.pid, False)]
    live: dict[int, AgentProcessIdentity] = {}
    unreadable = False
    for identity in tuple(tracked):
        try:
            current = reader.identity(identity.pid)
            if isinstance(current.start_ticks, ProcessGenerationUnavailable):
                live[identity.pid] = current
                pending.append((identity.pid, True))
            elif current != identity:
                tracked.remove(identity)
            else:
                live[identity.pid] = identity
                pending.append((identity.pid, True))
        except (_StartupProcessGone, FileNotFoundError):
            tracked.remove(identity)
        except subprocess.TimeoutExpired:
            return PaneProcessesUnreadable()
        except (HerdrFailure, OSError, ValueError, IndexError, subprocess.SubprocessError):
            unreadable = True
    visited: set[int] = set()
    while pending:
        pid, belongs_to_agent = pending.pop()
        if pid in visited:
            continue
        visited.add(pid)
        try:
            if pid != shell.pid:
                identity = reader.identity(pid)
                previous = live.pop(pid, None)
                if previous is not None and previous != identity:
                    if isinstance(previous.start_ticks, ProcessGenerationUnavailable):
                        # A later read cannot remove this observation's weak evidence.
                        identity = previous
                    elif not isinstance(identity.start_ticks, ProcessGenerationUnavailable):
                        tracked.discard(previous)
                        # A new generation must prove that it is an agent.
                        belongs_to_agent = False
                if not belongs_to_agent:
                    arguments = reader.arguments(pid)
                    belongs_to_agent = is_agent_process(arguments, kind)
                    if not belongs_to_agent:
                        commands.append(arguments[0] if arguments else str(pid))
                if belongs_to_agent:
                    _track_startup_identity(tracked, identity)
                    live[pid] = identity
            for child in reader.children(pid):
                pending.append((child, belongs_to_agent))
        except _StartupProcessGone:
            continue
        except subprocess.TimeoutExpired:
            return PaneProcessesUnreadable()
        except (HerdrFailure, OSError, ValueError, IndexError, subprocess.SubprocessError):
            unreadable = True
    if live:
        return AgentProcessPresent(tuple(live.values()))
    if unreadable:
        return PaneProcessesUnreadable()
    try:
        # Read foreground ownership after walking the tree, not before launch.
        foreground = reader.foreground(shell.pid)
    except (HerdrFailure, OSError, ValueError, IndexError, subprocess.SubprocessError):
        return PaneProcessesUnreadable()
    if not commands and foreground == shell.pid:
        return PaneAtShell()
    return PaneRunning(tuple(commands))


def _herdr_command(arguments: list[str], default_session: str) -> tuple[str, list[str]]:
    if not arguments or Path(arguments[0]).name != "herdr":
        return "", []
    session = default_session
    index = 1
    while index < len(arguments) and arguments[index].startswith("-"):
        option = arguments[index]
        if option == "--":
            index += 1
            break
        if option in ("--session", "--remote", "--remote-keybindings"):
            if index + 1 >= len(arguments):
                return "", []
            if option == "--session":
                session = arguments[index + 1]
            index += 2
        elif option.startswith("--session="):
            session = option.split("=", 1)[1]
            index += 1
        elif option in ("--help", "-h", "--version", "-V"):
            return "", []
        else:
            index += 1
    return session, arguments[index:]


def attached_clients(name: str) -> ClientsAttached | NoClientAttached | ClientsUnreadable:
    if pane_reader.platform() == "darwin":
        return _darwin_attached_clients(name)
    try:
        processes = list(pane_reader.proc_root().iterdir())
    except OSError as error:
        return ClientsUnreadable(str(error))
    count = 0
    for process in processes:
        if not process.name.isdecimal():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            arguments = pane_reader.process_arguments(process)
            session, command = _herdr_command(arguments, "default")
            if session and not command:
                environment = pane_reader.read_process_environment(process)
                session, command = _herdr_command(arguments, environment.get("HERDR_SESSION") or "default")
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError as error:
            return ClientsUnreadable(str(error))
        if (session == name and command in ([], ["client"])) or command == ["session", "attach", name]:
            count += 1
    return ClientsAttached(count) if count else NoClientAttached()


def darwin_open_files(pid: int) -> list[Path]:
    result = pane_reader.run_program([os.environ.get("HERDR_LSOF", "lsof"), "-a", "-p", str(pid), "-Fn"])
    if result.returncode == 1 and not result.stdout and not result.stderr:
        return []
    pane_reader.require_success(result, f"process {pid} open files")
    return [Path(field[1:]) for field in result.stdout.splitlines() if field.startswith("n/")]


def server_environment(name: str) -> dict[str, str]:
    """Read the environment of the process holding this session's listener."""
    context = f"herdr session {name} server environment"
    socket_path = str(pane_reader.session_socket(name))
    if pane_reader.platform() == "darwin":
        try:
            holders = {listener.pid for listener in pane_reader.darwin_bound_sockets() if str(listener.path) == socket_path}
            if len(holders) != 1:
                raise HerdrFailure(f"expected one listening socket holder, found {len(holders)}")
            return pane_reader.darwin_process_environment(holders.pop())
        except (HerdrFailure, subprocess.TimeoutExpired) as error:
            raise HerdrFailure(f"{context}: {error}") from error
    try:
        sockets = pane_reader.proc_root().joinpath("net", "unix").read_text().splitlines()
    except (OSError, UnicodeError) as error:
        raise HerdrFailure(f"{context}: cannot read listening sockets") from error
    listening_inodes: list[str] = []
    for line in sockets:
        fields = line.split(maxsplit=7)
        if (len(fields) == 8 and fields[7] == socket_path
                and fields[3] == "00010000" and fields[6].isdecimal()):
            listening_inodes.append(fields[6])
    if len(listening_inodes) != 1:
        raise HerdrFailure(f"{context}: expected one listening socket, found {len(listening_inodes)}")
    listener = f"socket:[{listening_inodes[0]}]"
    try:
        candidates = list(pane_reader.proc_root().iterdir())
    except OSError as error:
        raise HerdrFailure(f"{context}: cannot read process directory") from error
    matches: list[Path] = []
    for process in candidates:
        if not process.name.isdecimal():
            continue
        try:
            descriptors = list(process.joinpath("fd").iterdir())
        except OSError:
            continue
        for descriptor in descriptors:
            try:
                if os.readlink(descriptor) == listener:
                    matches.append(process)
                    break
            except OSError:
                continue
    if len(matches) != 1:
        raise HerdrFailure(f"{context}: expected one listening socket holder, found {len(matches)}")
    try:
        return pane_reader.read_process_environment(matches[0])
    except OSError as error:
        raise HerdrFailure(f"{context}: cannot read process environment") from error


def _darwin_attached_clients(name: str) -> ClientsAttached | NoClientAttached | ClientsUnreadable:
    try:
        processes = pane_reader.darwin_processes()
    except (HerdrFailure, subprocess.TimeoutExpired, OSError) as error:
        return ClientsUnreadable(str(error))
    count = 0
    for process in processes:
        if Path(process.executable).name != "herdr":
            continue
        if isinstance(process.arguments, pane_reader.UnreadableProcessArguments):
            return ClientsUnreadable(process.arguments.reason)
        arguments = list(process.arguments.argv)
        session, command = _herdr_command(arguments, "default")
        if session and not command:
            try:
                environment = pane_reader.darwin_process_environment(process.pid)
            except pane_reader.DarwinProcessGone:
                continue
            except (HerdrFailure, subprocess.TimeoutExpired, OSError) as error:
                return ClientsUnreadable(str(error))
            session, command = _herdr_command(arguments, environment.get("HERDR_SESSION") or "default")
        if (session == name and command in ([], ["client"])) or command == ["session", "attach", name]:
            count += 1
    return ClientsAttached(count) if count else NoClientAttached()


_darwin_process_cwds = pane_reader.darwin_process_cwds


def _darwin_herdr_processes(*, inherited_marks_only: bool = False) -> list[HerdrProcess]:
    try:
        by_pid = {process.pid: process for process in pane_reader.darwin_processes(with_terminal=True)}
        listeners = pane_reader.darwin_bound_sockets()
    except (HerdrFailure, subprocess.TimeoutExpired):
        return []
    sessions = pane_reader.darwin_process_sessions(by_pid, listeners)
    ancestry = ProcessAncestry({pid: process.parent for pid, process in by_pid.items()},
                              {pid: process.terminal for pid, process in by_pid.items()
                               if process.terminal is not None})
    processes: list[HerdrProcess] = []
    working_directories = _darwin_process_cwds(sorted(sessions))
    for pid, session in sessions.items():
        try:
            arguments = by_pid[pid].arguments
            if isinstance(arguments, pane_reader.UnreadableProcessArguments):
                continue
            environment = pane_reader.darwin_process_environment(pid)
            place = pane_reader.live_pane_reader.get()(session).place(
                pid, environment, lambda ident: by_pid[ident].parent if ident in by_pid else 0)
            if isinstance(place, pane_reader.NotInHerdr):
                continue
            marks = (_inherited_process_marks(environment) if inherited_marks_only
                     else _process_marks(pid, environment, list(arguments.argv), place))
            processes.append(HerdrProcess(pid, place, marks,
                                          Path(by_pid[pid].executable).name, working_directories[pid], ancestry,
                                          runs_agent=is_claude_process(arguments.argv) or is_codex_process(arguments.argv)))
        except (HerdrFailure, subprocess.TimeoutExpired):
            continue
    return processes


def _inherited_process_marks(environment: Mapping[str, str]) -> dict[str, str]:
    return {key: environment[key] for key in NATIVE_ID_MARKS if key in environment}


def _process_marks(pid: int, environment: dict[str, str], arguments: list[str], place: HerdrPlace) -> dict[str, str]:
    """Project proved agent identities for reports; retain membership when proof is unavailable."""
    marks = _inherited_process_marks(environment)
    kind = "codex" if is_codex_process(arguments) else "claude" if is_claude_process(arguments) else ""
    if kind:
        try:
            observed = pane_reader.codex_pane_process(pid, place) if kind == "codex" else pane_reader.native_process(pid, kind)
            marks["CODEX_THREAD_ID" if kind == "codex" else "CLAUDE_CODE_SESSION_ID"] = observed.current_identity
        except pane_reader.CodexPaneStarting:
            _ = marks.pop("CODEX_THREAD_ID", None)
            return marks
        except (HerdrFailure, OSError, ValueError):
            return marks
    return marks


@dataclass(frozen=True)
class UnitTab:
    """A tab's unit identity and its current staff parent."""

    row: staff.StaffRow
    parent: staff.StaffRow


@dataclass(frozen=True)
class OtherTab:
    """The native session does not identify a current unit."""


class UnitTabClassifier:
    """Classify units through their current native sessions and staff parents."""

    def __init__(self, record: staff.StaffSnapshot) -> None:
        from scripts.production import staff

        parents = {row.id: row for row in staff.active(record, "showrunner")}
        self.units: dict[str, UnitTab] = {
            row.current_session: UnitTab(row, parents[row.parent.id])
            for row in staff.active(record, "unit")
            if isinstance(row.parent, staff.ReportsTo) and row.parent.id in parents
        }

    def classify(self, owner: pane_launch.ProvedPaneConversation) -> UnitTab | OtherTab:
        return self.units.get(owner.identity, OtherTab())


@observation_snapshot()
@pane_reader.pane_snapshot()
def _scan_herdr_processes(*, inherited_marks_only: bool = False) -> list[HerdrProcess]:
    if pane_reader.platform() == "darwin":
        return _darwin_herdr_processes(inherited_marks_only=True) if inherited_marks_only else _darwin_herdr_processes()
    processes: list[HerdrProcess] = []
    try:
        candidates = [path for path in pane_reader.proc_root().iterdir() if path.name.isdecimal()]
    except OSError:
        return processes
    scan = pane_reader.LinuxProcessScan()
    sessions = pane_reader.process_sessions(candidates, pane_reader.live_server_processes(candidates), scan=scan)
    ancestry = ProcessAncestry(scan.parents, scan.terminals)
    for pid, session in sessions.items():
        process = pane_reader.proc_root() / str(pid)
        try:
            if process.stat().st_uid != os.getuid():
                continue
            environment = pane_reader.read_process_environment(process)
            place = pane_reader.live_pane_reader.get()(session).place(pid, environment, pane_reader.linux_process_parent)
            if isinstance(place, pane_reader.NotInHerdr):
                continue
            arguments = pane_reader.process_arguments(process)
            if not arguments:
                continue
            # Placement and marks remain evidence when a moved/deleted worktree
            # makes cwd unreadable, just as on Darwin.
            cwd: str | UnreadableCwd
            try:
                cwd = str(process.joinpath("cwd").resolve(strict=True))
            except (OSError, ValueError, RuntimeError) as error:
                cwd = UnreadableCwd(str(error))
            marks = (_inherited_process_marks(environment) if inherited_marks_only
                     else _process_marks(pid, environment, arguments, place))
            scan.check_start(pid)
            processes.append(HerdrProcess(pid, place, marks, Path(arguments[0]).name, cwd, ancestry,
                                          runs_agent=is_claude_process(arguments) or is_codex_process(arguments)))
        except (OSError, ValueError, RuntimeError):
            continue
    return processes


def _read_current_processes(inherited_marks_only: bool) -> list[HerdrProcess]:
    return _scan_herdr_processes(inherited_marks_only=True) if inherited_marks_only else _scan_herdr_processes()


@dataclass
class _ProcessSnapshot:
    """A report-only reader whose lifetime ends for all copied contexts at once."""
    parent: Callable[[bool], list[HerdrProcess]]
    active: bool = True
    saved: Callable[[bool], list[HerdrProcess]] = field(init=False)

    def __post_init__(self) -> None:
        self.saved = cache(self.parent)

    def __call__(self, inherited_marks_only: bool) -> list[HerdrProcess]:
        reader: Callable[[bool], list[HerdrProcess]] = self
        while isinstance(reader, _ProcessSnapshot):
            if not reader.active:
                return _read_current_processes(inherited_marks_only)
            reader = reader.parent
        return self.saved(inherited_marks_only)


# Only report reads may share a snapshot. Action decisions always scan afresh.
_process_reader: ContextVar[Callable[[bool], list[HerdrProcess]]] = ContextVar(
    "herdr_process_reader", default=_read_current_processes)


@contextmanager
def process_snapshot() -> Generator[None]:
    """Share one successful report scan while this scope is open.

    Errors propagate and are retried. Closed ancestors also close descendants.
    Nested report scopes share their parent's scan; action scopes never cache.
    """
    if pane_reader.process_action_at_read.get():
        yield
        return
    reader = _ProcessSnapshot(_process_reader.get())
    token = _process_reader.set(reader)
    try:
        yield
    finally:
        reader.active = False
        _process_reader.reset(token)


@contextmanager
def process_action() -> Generator[None]:
    """Read fresh for an action decision and retire reports from before it.

    Enter before classifying owners or members for placement, moves or recovery.
    Callers that only report can keep their shared scan until an action is needed.
    """
    reader = _process_reader.get()
    while isinstance(reader, _ProcessSnapshot):
        reader.active = False
        reader = reader.parent
    token = _process_reader.set(_read_current_processes)
    action = pane_reader.process_action_at_read.set(True)
    outer_observations = pane_reader.pane_observations.get()
    outer_panes = pane_reader.live_pane_reader.get()
    outer_evidence = pane_reader.current_pane_evidence.get()
    observations = pane_reader.pane_observations.set(None)
    panes = pane_reader.live_pane_reader.set(pane_reader.LivePanePlaces)
    evidence = pane_reader.current_pane_evidence.set(pane_reader.SCAN_AT_USE)
    try:
        yield
    finally:
        if outer_observations is not None:
            outer_observations.clear()
        if isinstance(outer_panes, pane_reader.PanePlacementSnapshot):
            outer_panes.clear()
        if isinstance(outer_evidence, pane_reader.PaneEvidenceRun):
            with outer_evidence.lock:
                outer_evidence.sessions.clear()
                outer_evidence.shell_processes.clear()
        pane_reader.current_pane_evidence.reset(evidence)
        pane_reader.live_pane_reader.reset(panes)
        pane_reader.pane_observations.reset(observations)
        pane_reader.process_action_at_read.reset(action)
        _process_reader.reset(token)


def herdr_processes(*, membership: StaffLabels | StaffLabelsRead = StaffLabelsRead.PENDING,
                    inherited_marks_only: bool = False) -> list[HerdrProcess]:
    """Read process placement. Inherited marks can only identify possible members."""
    processes = _process_reader.get()(inherited_marks_only)
    if inherited_marks_only:
        return processes
    labels = RecordedLabels(membership)
    return [replace(row, marks=labels.resolve(row.pid, row.marks)) for row in processes]


def _check_agent_arguments(kind: str, agent_arguments: list[str]) -> None:
    if agent_arguments and agent_arguments[0] == kind:
        del agent_arguments[0]


def _agent_name(name: str) -> str:
    mapped = re.sub(r"[^a-z0-9_-]", "-", name.lower())
    if not mapped or not "a" <= mapped[0] <= "z":
        mapped = "a-" + mapped
    if len(mapped) <= 32:
        return mapped
    return mapped[:23] + "-" + hashlib.sha256(mapped.encode()).hexdigest()[:8]


@dataclass(frozen=True)
class AgentLaunched:
    pane: str
    outcome: PromptSubmitOutcome | PromptSubmissionNotRequired


@dataclass(frozen=True)
class ForkLaunched(AgentLaunched):
    """The terminal opened for this fork."""

    terminal: str


@dataclass(frozen=True)
class PreparedAgentEnvironment:
    """An environment already proved for the exact directory to be opened."""

    directory: Path
    env: dict[str, str]
    unset_environment: frozenset[str] = NO_ENVIRONMENT_REMOVALS
    model_configuration: models_registry.LaunchModelConfiguration | models_registry.FreshLaunchConfiguration = (
        models_registry.FRESH_LAUNCH_CONFIGURATION
    )
    claude_home: pane_launch.ImplicitClaudeHome | pane_launch.SelectedClaudeAccount = pane_launch.SelectedClaudeAccount.USE_SELECTION


@dataclass(frozen=True)
class NewTab:
    space: str
    title: str


@dataclass(frozen=True)
class ForkTab:
    source_pane: str
    title: str


@dataclass(frozen=True)
class PlacedForkTab:
    """The pane and terminal verified during fork tab placement."""

    pane: str
    terminal: str


@dataclass(frozen=True)
class SplitPane:
    of_pane: str
    direction: Literal["right", "down"]
    ratio: float
    label: str

@dataclass(frozen=True)
class ExistingPane:
    pane: str
    terminal: str


@dataclass(frozen=True)
class IdleRestartSource:
    client: Herdr
    pane: str
    terminal: str
    identity: str
    kind: Literal["claude", "codex"]
    pid: int
    started: str
    end_observations: Callable[[], None]

    def check_idle(self) -> None:
        """Read the composer and current state on the selected terminal."""
        forget_pane_evidence(self.client.session, self.pane)
        self.client.check_command_target(self.pane, self.terminal, target=self.identity, codex=self.kind == "codex")
        composer = self.client.composer(self.pane, codex=True) if self.kind == "codex" else self.client.composer(self.pane)
        readiness = self.client.readiness(self.pane)
        status = readiness["agent_status"]
        if status in (AgentStatus.WORKING, AgentStatus.RUNNING, AgentStatus.BLOCKED):
            raise IdleRestartBecameBusy(f"The agent reports {status.value}")
        if not status.idle or not readiness["interactive_ready"] or isinstance(composer, NoComposer):
            raise OSError("The idle composer is unproved")
        if composer.text.strip():
            raise IdleRestartBecameBusy("The composer has unsent text")


class IdleRestartBecameBusy(Exception):
    """A fresh pane read shows work or unsent input."""


@dataclass(frozen=True)
class ScopedRestartPane(ExistingPane):
    """Resume one conversation in its terminal with current agent scope limits."""

    identity: str
    why: str
    observe_start: Callable[[], None]

    @classmethod
    def for_agent(cls, pane: str, terminal: str, identity: str, why: str,
                  observe_start: Callable[[], None] = lambda: None) -> ScopedRestartPane:
        if pane_reader.platform() != "linux":
            raise OSError("This machine has no agent scope limits")
        return cls(pane, terminal, identity, why, observe_start)

    def command(self, agent: list[str]) -> list[str]:
        line = f"Restarting this session. {self.why}"
        return ["/bin/sh", "-c", 'printf "%s\n" "$1"; shift; exec "$@"',
                "restart-one", line, *_agent_scope_helper("run", "--"), *agent]


@dataclass(frozen=True)
class ProfileSwitchPaneLaunch(ExistingPane):
    """Keep the saved pane and terminal through startup."""


class ConfiguredAccountEnvironment(Protocol):
    @property
    def ACCOUNT_LAUNCH_VARIABLES(self) -> frozenset[str]: ...

    def configured_launch_environment(self, launch: member_launch.ConfiguredLaunch) -> dict[str, str]: ...


def launch_agent(name: str, space: str, title: str, cwd: str, environment: dict[str, str],
                 kind: str, agent_arguments: list[str], opening: OpeningPrompt | NoOpeningPrompt,
                 timeout_ms: int, *, agent: str, unset_environment: frozenset[str] = NO_ENVIRONMENT_REMOVALS,
                 reported_unknown: str = "",
                 configured: member_launch.ConfiguredLaunch | member_launch.LaunchWithoutStaff = member_launch.LAUNCH_WITHOUT_STAFF
                 ) -> AgentLaunched | nix_env.Refused:
    """Prove the start environment before creating a pane or starting an agent.

    herdr owns the executable selected by --kind. The pane carries the loaded
    environment, so its canonical executable inherits it, including on resume.
    Caller account choices and session labels take precedence over inherited ones.
    """
    _check_agent_arguments(kind, agent_arguments)
    session_id = next((agent_arguments[index + 1] for index, argument in enumerate(agent_arguments[:-1])
                       if argument in {"--resume", "--session-id", "resume"}), "")
    prepared = prepare_session_environment(session_id, cwd, environment, unset_environment)
    if isinstance(prepared, nix_env.Refused):
        return prepared
    return launch_prepared_agent(name, NewTab(space, title), prepared, kind, agent_arguments, opening, timeout_ms,
                                 agent=agent, reported_unknown=reported_unknown, configured=configured)


def agent_base_environment(environment: dict[str, str], unset_environment: frozenset[str]) -> dict[str, str]:
    """Keep the target account's choices while dropping the launcher's identity."""
    base_env = dict(os.environ)
    for key in tuple(base_env):
        # scripts/lib/unit_env.sh and unit_runs.environ map every PLAN_DELEGATE_ alias to UNIT_.
        if (key.startswith(("HERDR_", "CODEX_", "UNIT_", "PLAN_DELEGATE_", "SHOWRUNNER_", "CLAUDE_", "STAFF_"))
                or key in {"ANTHROPIC_API_KEY", "SHELL", "TMUX", "TMUX_PANE"}):
            del base_env[key]
    base_env.update(environment)
    for key in ("STAFF_ID", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", process_stop.DETACHED_SLICE_ENV):
        _ = base_env.pop(key, None)
    for key in unset_environment:
        _ = base_env.pop(key, None)
    return pane_reader.child_environment(base_env)


def prepare_agent_environment(cwd: str, environment: dict[str, str],
                              unset_environment: frozenset[str] = NO_ENVIRONMENT_REMOVALS) -> PreparedAgentEnvironment | nix_env.Refused:
    """Load the shell before Herdr starts the agent."""
    directory = Path(cwd).resolve()
    loaded = nix_env.ensure(directory, agent_base_environment(environment, unset_environment))
    if isinstance(loaded, nix_env.Refused):
        if not directory.is_dir():
            # An agent never starts in a missing folder; the caller reports the refusal.
            return loaded
        print(f"herdr {cwd}: environment is unavailable: {loaded}", file=sys.stderr)
        launch_environment = agent_base_environment(environment, unset_environment)
    else:
        launch_environment = {key: value for key, value in loaded.env.items()
                              if key not in unset_environment
                              and key not in {"STAFF_ID", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"}}
    berth_key = pane_launch.BERTH_SESSION_ENV
    if berth_key in environment and berth_key not in unset_environment:
        launch_environment[berth_key] = environment[berth_key]
    if environment.get(pane_launch.BERTH_BOUND_ENV) == "1":
        for key in (pane_launch.BERTH_BOUND_ENV, "UNIT_RUN_DIR"):
            if key in environment and key not in unset_environment:
                launch_environment[key] = environment[key]
    return PreparedAgentEnvironment(directory, launch_environment,
                                    unset_environment | (os.environ.keys() - launch_environment.keys()))


def prepare_session_environment(session_id: str, cwd: str, environment: dict[str, str],
                                unset_variables: frozenset[str]) -> PreparedAgentEnvironment | nix_env.Refused:
    """Load the shell and keep the session launch interface for callers."""
    del session_id
    return prepare_agent_environment(cwd, environment, unset_variables)


class AgentNameSource(Enum):
    MEMBER_REFERENCE = "member_reference"


class CodexLaunchRead(Enum):
    CURRENT = "read Codex at launch"


class LaunchClientSource(Enum):
    NEW = "create a client for this launch"


def _launch_script_file(script: str) -> Path:
    """Write the launch script to a private file that removes itself when the shell sources it."""
    descriptor, name = tempfile.mkstemp(prefix="herdr-launch-", suffix=".sh")
    path = Path(name)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        _ = handle.write(f"rm -f -- {shlex.quote(name)}\n{script}\n")
    return path


def agent_alias_script(kind: str, environment: Mapping[str, str]) -> str:
    """Clear the agent alias, and for Codex an inherited session folder, before the shell starts the agent."""
    script = f"unalias {kind} 2>/dev/null; "
    if kind == "codex":
        marker = session_folder.FOLDER_ENV
        script += f'if [ -n "${{{marker}:-}}" ]; then unset TMPDIR {marker}; '
        if "TMPDIR" in environment:
            script += f'export TMPDIR={shlex.quote(environment["TMPDIR"])}; '
        script += "fi; "
    return script


def codex_environment(prepared: PreparedAgentEnvironment) -> PreparedAgentEnvironment:
    """A Codex agent never uses a Claude session folder: drop the folder TMPDIR and its marker."""
    environment = dict(prepared.env)
    inherited = (os.environ.get(session_folder.FOLDER_ENV)
                 and environment.get("TMPDIR") == os.environ.get("TMPDIR"))
    if not (environment.get(session_folder.FOLDER_ENV) or inherited):
        return prepared
    _ = environment.pop("TMPDIR", None)
    _ = environment.pop(session_folder.FOLDER_ENV, None)
    return replace(prepared, env=environment,
                   unset_environment=prepared.unset_environment | {"TMPDIR", session_folder.FOLDER_ENV})


def _resume_prompt_failure(outcome: PromptNotSubmitted, pane: str) -> PromptNotSubmitted:
    if outcome.state == "not_sent":
        advice = "The resume prompt was not sent. Check the retained pane and send the resume prompt by hand."
    else:
        advice = "Herdr could not confirm the resume prompt. Check the retained pane and send the prompt by hand if absent."
    return replace(outcome, reason=f"{outcome.reason}; {advice} Pane: {pane}.")


def launch_prepared_agent(name: str, destination: NewTab | ForkTab | SplitPane | ExistingPane, prepared: PreparedAgentEnvironment,
                          kind: str, agent_arguments: list[str], opening: OpeningPrompt | NoOpeningPrompt,
                          timeout_ms: int, *, agent: str, reported_unknown: str = "",
                          agent_name: str | AgentNameSource = AgentNameSource.MEMBER_REFERENCE,
                          codex: CodexConversations | CodexLaunchRead = CodexLaunchRead.CURRENT,
                          client: Herdr | LaunchClientSource = LaunchClientSource.NEW,
                          configured: member_launch.ConfiguredLaunch | member_launch.LaunchWithoutStaff = member_launch.LAUNCH_WITHOUT_STAFF,
                          retain_start: bool = False,
                          ) -> AgentLaunched:
    """Launch the prepared environment. Use agent for staff lookup and agent_name for the server name."""
    batch = _restart_startup_batch.get()
    with reboot_lock(), (batch.admit() if batch is not None else nullcontext()) as load:
        environment = {**prepared.env, "PYTHONPATH": startup_pythonpath(prepared.env.get("PYTHONPATH", ""))}
        prepared = replace(prepared, env=environment, unset_environment=prepared.unset_environment - {"PYTHONPATH"})
        if kind == "codex":
            prepared = codex_environment(prepared)
        launched = _launch_prepared_agent(name, destination, prepared, kind, agent_arguments, opening, timeout_ms,
                                          agent=agent, reported_unknown=reported_unknown, agent_name=agent_name,
                                          codex=codex, client=client, configured=configured, retain_start=retain_start)
        if load is not None and isinstance(launched.outcome, RetainedAgentStart):
            load.batch.retained_loads[name, launched.pane, launched.outcome.terminal] = load
        return launched


def open_split(client: Herdr, destination: SplitPane, directory: Path, environment: dict[str, str]) -> str:
    """Open an empty shell beside another pane."""
    if not 0 < destination.ratio < 1 or destination.direction not in {"right", "down"}:
        print(f"herdr {client.session}: split direction or ratio adjusted to backend limits", file=sys.stderr)
    options = ["pane", "split", destination.of_pane, "--direction",
               destination.direction if destination.direction in {"right", "down"} else "right",
               "--ratio", str(min(0.99, max(0.01, destination.ratio))), "--cwd", str(directory), "--no-focus"]
    for key, value in _pane_environment(environment).items():
        options.extend(["--env", f"{key}={value}"])
    split = pane_reader.json_object(client.result(*options).get("pane"), "herdr split pane")
    return pane_reader.json_text(split.get("pane_id"), "herdr split pane id")


def _launch_prepared_agent(name: str, destination: NewTab | ForkTab | SplitPane | ExistingPane, prepared: PreparedAgentEnvironment,
                           kind: str, agent_arguments: list[str], opening: OpeningPrompt | NoOpeningPrompt,
                           timeout_ms: int, *, agent: str, reported_unknown: str,
                           agent_name: str | AgentNameSource, codex: CodexConversations | CodexLaunchRead,
                           client: Herdr | LaunchClientSource,
                           configured: member_launch.ConfiguredLaunch | member_launch.LaunchWithoutStaff,
                           retain_start: bool = False) -> AgentLaunched:
    launched_at = datetime.now(timezone.utc)
    _check_agent_arguments(kind, agent_arguments)
    session_id = ("" if isinstance(destination, ForkTab) else
                  next((agent_arguments[index + 1] for index, argument in enumerate(agent_arguments[:-1])
                        if argument in {"--resume", "--session-id", "resume"}), ""))
    resuming = "--resume" in agent_arguments or kind == "codex" and "resume" in agent_arguments
    resuming_with_prompt = isinstance(opening, OpeningPrompt) and resuming
    reuse_client = not isinstance(client, LaunchClientSource)
    client = Herdr(name) if isinstance(client, LaunchClientSource) else client
    member = ""
    folder_member: session_folder.Member | session_folder.FolderOwner = session_folder.FolderOwner.UNSTAFFED
    if not isinstance(destination, ForkTab):
        try:
            membership = _tab_staff()
            owner = membership.by_member_reference(session_id or agent) or membership.by_path(agent)
            if owner is not None:
                session_id = owner.current_session
            elif isinstance(destination, ProfileSwitchPaneLaunch):
                # Staff has no session yet for the new Claude destination of a profile switch.
                owner = membership.by_member_reference(agent)
            if owner is not None:
                member = owner.id
                folder_member = session_folder.member_for(owner, membership)
                if (owner.kind == "session" and kind == "claude" and "--resume" in agent_arguments
                        and not prepared.env.get("CLAUDE_CONFIG_DIR")):
                    # A direct Herdr resume can use the main home after a numbered account.
                    dialog = "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG"
                    prepared = replace(prepared, env={**prepared.env, dialog: "1"},
                                       unset_environment=prepared.unset_environment - {dialog})
                if (owner.kind != "session" and kind in ("claude", "codex")
                        and isinstance(configured, member_launch.LaunchWithoutStaff)):
                    configured = member_launch.configured_launch(owner.id, worker_family=kind,
                                                                 resume_family=kind if resuming else "assigned")
            observed = (read_conversation(session_id, kind,
                        **({"codex": codex} if isinstance(codex, CodexConversations) else {}))
                        if session_id else StoppedConversation())
        except member_launch.LaunchConfigurationRefused as error:
            return AgentLaunched("", _without_prompt_transport(opening, launched_at, AgentNotStarted(str(error))))
        except (HerdrFailure, OSError, ValueError) as error:
            print(f"herdr {session_id}: live session evidence is unknown: {error}", file=sys.stderr)
        else:
            if isinstance(observed, LiveConversation):
                raise HerdrFailure(f"would start a second copy of running session {session_id}", "already_running")
            if isinstance(observed, UnknownConversation) and not reported_unknown:
                conversation_note(observed)
    if isinstance(configured, member_launch.ConfiguredLaunch):
        accounts = cast(ConfiguredAccountEnvironment, cast(object, import_module("scripts.accounts.accounts")))

        if configured.account.tool != kind:
            return AgentLaunched("", _without_prompt_transport(opening, launched_at,
                AgentNotStarted(f"{agent}: configured launch uses {configured.account.tool}")))
        try:
            selected = accounts.configured_launch_environment(configured)
        except (OSError, ValueError) as error:
            return AgentLaunched("", _without_prompt_transport(opening, launched_at, AgentNotStarted(str(error))))
        env = {key: value for key, value in prepared.env.items() if key not in accounts.ACCOUNT_LAUNCH_VARIABLES}
        env.update(selected)
        if kind == "codex" and member:
            env["STAFF_ID"] = member
        unset = (prepared.unset_environment | accounts.ACCOUNT_LAUNCH_VARIABLES) - env.keys()
        prepared = replace(prepared, env=env, unset_environment=frozenset(unset),
                           claude_home=pane_launch.SelectedClaudeAccount.USE_SELECTION)
        if kind == "codex":
            agent_arguments = member_launch.codex_command(agent_arguments, operation="interactive", settings=configured).arguments
        else:
            agent_arguments = [*configured.arguments(), *member_launch.without_settings("claude", agent_arguments)]
        if isinstance(opening, OpeningPrompt) and isinstance(opening.transcript, SessionTranscript) and kind == "claude":
            opening = replace(opening, transcript=replace(opening.transcript, config_dir=Path(selected["CLAUDE_CONFIG_DIR"])))
    if kind == "claude":
        configuration = prepared.model_configuration
        if not isinstance(configuration, models_registry.UnreadableLaunchModelConfiguration):
            model_environment = (configuration.environment(prepared.env)
                                 if isinstance(configuration, models_registry.LaunchModelConfiguration) else prepared.env)
            agent_arguments = models_registry.claude_arguments(agent_arguments, model_environment)
        if isinstance(destination, ForkTab):
            prepared = replace(prepared, env={**prepared.env, pane_launch.CLAUDE_FORK_NAME_ENV: destination.title})
    terminal = ""
    if (load := _restart_native_load.get()) is not None:
        load.identity = session_id
        load.member = member
    if isinstance(destination, ForkTab):
        placed = client.open_tab("", destination.title, str(prepared.directory), prepared.env,
                                 after_pane=destination.source_pane)
        pane, terminal = placed.pane, placed.terminal
    elif isinstance(destination, NewTab):
        member_argument: TabMemberArgument = {"member": member} if member else {}
        pane = (client.open_tab(destination.space, destination.title, str(prepared.directory), prepared.env,
                               **member_argument) if reuse_client else
                open_tab(name, destination.space, destination.title, str(prepared.directory), prepared.env,
                         **member_argument))
    elif isinstance(destination, SplitPane):
        pane = open_split(client, destination, prepared.directory, prepared.env)
    elif isinstance(destination, (ProfileSwitchPaneLaunch, ScopedRestartPane)):
        pane, terminal = destination.pane, destination.terminal
    else:
        panes = client.panes()
        moved = next((row for row in panes if destination.terminal
                      and row.get("terminal_id") == destination.terminal), None)
        pane = moved["pane_id"] if moved is not None else destination.pane
        terminal = destination.terminal
    try:
        if isinstance(destination, SplitPane):
            client.label_pane(pane, destination.label)
        with suppress(OSError):
            # The pane sweep closes a pane that this launch opened when no launch record follows (List 3003).
            if isinstance(destination, (NewTab, ForkTab, SplitPane)):
                pane_starts.record(name, pane, agent_name if isinstance(agent_name, str) else agent, timeout_ms / 1000)
            else:
                pane_starts.forget(name, pane)
        script = agent_alias_script(kind, prepared.env)
        if isinstance(destination, (ExistingPane, ForkTab)) or isinstance(prepared.claude_home, pane_launch.ImplicitClaudeHome):
            # Set the environment in the selected shell before the agent starts.
            environment = _pane_environment(prepared.env)
            exports = shlex.join([f"{key}={value}" for key, value in environment.items()
                                  if not key.startswith("HERDR_") or key == "HERDR_AGENT_PANE"])
            removals = (prepared.unset_environment | {
                "STAFF_ID", "CLAUDE_CONFIG_DIR", "CODEX_HOME",
                "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY",
                pane_launch.CLAUDE_FORK_NAME_ENV, process_stop.DETACHED_SLICE_ENV,
            }) - {"TERM", "COLORTERM"}
            script += ("for legacy_label in $(env); do case $legacy_label in SHOWRUNNER_*=*) "
                      'unset "${legacy_label%%=*}";; esac; done; '
                      f"cd -- {shlex.quote(str(prepared.directory))} && "
                      f"unset {shlex.join(sorted(key for key in removals if not key.startswith('HERDR_') and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key)))} && export {exports}")
        script_file = _launch_script_file(script)
        try:
            # A typed line has a tty length limit; a full environment is longer, so the shell sources a file.
            client.run_in_pane(pane, AgentLaunchCommand([".", str(script_file)]), terminal=terminal)
        except BaseException:
            script_file.unlink(missing_ok=True)
            raise
        server_name = agent_name if isinstance(agent_name, str) else agent
        forget_pane_evidence(name, pane)
        restart_terminal = ""
        try:
            launch_options: ClaudePaneOptions = (
                {"claude_pane": ClaudePaneLaunch(folder_member, terminal)}
                if kind == "claude" else {})
            if isinstance(destination, ScopedRestartPane):
                restart_terminal = terminal
                if client.command_terminal(pane) != terminal:
                    raise HerdrFailure(f"{pane}: the restart terminal changed", "wrong_target")
                outcome = client.start_agent(server_name, pane, kind, agent_arguments, opening, timeout_ms,
                                             restart_pane=destination, **launch_options)
            elif isinstance(destination, ForkTab):
                if client.command_terminal(pane) != terminal:
                    raise HerdrFailure(f"{pane}: the fork terminal changed", "wrong_target")
                outcome = client.start_agent(server_name, pane, kind, agent_arguments, opening, timeout_ms,
                                             publication=LaunchPublicationTiming.AFTER_FORK_CHECKS, **launch_options)
            elif isinstance(destination, ProfileSwitchPaneLaunch) and kind == "codex":
                outcome = client.start_agent(server_name, pane, kind, agent_arguments, opening, timeout_ms,
                                             codex_switch_terminal=terminal)
            else:
                launch_terminal = terminal
                worker = bool(prepared.env.get("UNIT_TEAM_ROLE"))
                if (worker or retain_start) and not launch_terminal:
                    with suppress(HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
                        launch_terminal = client.command_terminal(pane)
                if retain_start:
                    restart_terminal = launch_terminal
                with (_record_worker_start(name, launch_terminal, kind, timeout_ms)
                      if worker and launch_terminal else nullcontext()):
                    outcome = start_agent(name, pane, kind, agent_arguments, opening, timeout_ms,
                                          agent=server_name, **launch_options)
                if restart_terminal and isinstance(outcome, AgentNotStarted):
                    with suppress(HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
                        activity = client.startup_processes(pane, kind, _STARTUP_QUERY_SECONDS).activity
                        if isinstance(activity, AgentProcessPresent) and client.command_terminal(pane) == restart_terminal:
                            outcome = RetainedAgentStart(outcome.reason, terminal=restart_terminal)
        except subprocess.TimeoutExpired as error:
            if not restart_terminal:
                raise
            outcome = RetainedAgentStart(f"{kind} start timed out: {error.timeout:.3f} s", terminal=restart_terminal)
        finally:
            # The script removes itself when the shell reads it. A start can fail before the shell reads it (List 3003).
            forget_pane_evidence(name, pane)
    except (HerdrFailure, OSError, subprocess.SubprocessError) as error:
        if isinstance(destination, ForkTab):
            reason = "start timed out" if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)) else str(error)
            failure = (ClaudeStartupUnconfirmed(reason) if kind == "claude"
                       and isinstance(error, HerdrFailure) and error.code == "wrong_target" else AgentNotStarted(reason))
        else:
            if isinstance(error, HerdrFailure) and error.code == "wrong_target" and not resuming_with_prompt:
                raise
            print(f"herdr {name}:{pane}: start incomplete: {error}; pane retained", file=sys.stderr)
            failure = AgentNotStarted(str(error)) if isinstance(error, AgentExited) else PromptNotSubmitted(str(error))
        outcome = _without_prompt_transport(opening, launched_at, failure)
    failure_reason = ("Claude trust write failed" if isinstance(outcome, ClaudeTrustNotWritten)
                      else outcome.reason if isinstance(outcome, PromptNotSubmitted) else "")
    if isinstance(destination, ForkTab):
        if isinstance(outcome, PromptNotSubmitted) and not isinstance(outcome, (ClaudeStartupUnconfirmed, RetainedAgentStart)):
            if client.close_terminal_pane(pane, terminal):
                print(f"herdr {name}:{pane}: fork pane closed after start failed ({failure_reason})", file=sys.stderr)
            else:
                print(f"herdr {name}:{pane}: fork terminal closure is unconfirmed ({failure_reason})", file=sys.stderr)
        return ForkLaunched(pane, outcome, terminal)
    if (isinstance(outcome, AgentNotStarted) and outcome.state == "not_sent"
            and not isinstance(destination, ExistingPane)):
        try:
            if isinstance(destination, NewTab):
                close_agent(name, pane)
                closed = True
            else:
                closed = client.close_retained_pane(pane)
        except HerdrFailure as error:
            print(f"herdr {name}:{pane}: agent start failed: {failure_reason}; pane retained ({error})", file=sys.stderr)
        else:
            status = "pane closed" if closed else "pane retained"
            print(f"herdr {name}:{pane}: agent start failed: {failure_reason}; {status}", file=sys.stderr)
    if (resuming_with_prompt and isinstance(outcome, PromptNotSubmitted)
            and (isinstance(destination, ExistingPane) or not isinstance(outcome, AgentNotStarted))):
        outcome = _resume_prompt_failure(outcome, pane)
    return AgentLaunched(pane, outcome)


def start_agent(name: str, pane: str, kind: str, agent_arguments: list[str],
                opening: OpeningPrompt | NoOpeningPrompt, timeout_ms: int, *, agent: str,
                claude_pane: ClaudePaneLaunch | ClaudePaneData = ClaudePaneData.LOOK_UP_MEMBER,
                ) -> PromptSubmitOutcome | PromptSubmissionNotRequired:
    """Start the agent named `agent` in the named session.

    `agent` is the full agent name, which can include the production prefix.
    """
    _check_agent_arguments(kind, agent_arguments)
    return Herdr(name).start_agent(agent, pane, kind=kind, agent_arguments=agent_arguments,
                                  opening=opening, timeout_ms=timeout_ms, claude_pane=claude_pane)
