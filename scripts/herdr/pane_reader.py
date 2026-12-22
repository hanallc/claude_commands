"""Read Herdr panes and process placement."""

from __future__ import annotations

import errno
import json
import ctypes
import os
import re
import socket
import shlex
import stat
import subprocess
import math
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from threading import RLock
from functools import cache, cached_property
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence, Set
from typing import TYPE_CHECKING, ClassVar, Literal, NamedTuple, NotRequired, TypedDict, cast, final
from scripts.herdr import message_proof as _message_proof
from scripts.agents import worker_lifecycle
from scripts.lib import installed_tools, operation_deadline
from scripts.lib.agent_program import is_claude_process, is_codex_process
from scripts.lib.agent_scope import agents_slice
from scripts.lib import legacy_identity
from scripts.lib import process_start, process_stat
from scripts.message import sessions as runtime_sessions
from scripts.production import staff
from scripts.lib.process_failure import failure_detail
from scripts.herdr.place import HerdrPlace
from scripts.herdr.herdr_types import HerdrFailure, HerdrMissing

if TYPE_CHECKING:
    from scripts.message import codex_daemon


_PLATFORM = sys.platform


@dataclass(frozen=True)
class ScanAtUse:
    """The layout operation reads current pane evidence."""


SCAN_AT_USE = ScanAtUse()


def platform() -> str:
    """The platform herdr reads processes as: HERDR_PLATFORM names the one a test's fake process tree was built for."""
    return os.environ.get("HERDR_PLATFORM", _PLATFORM)


class NativeRegistryUnavailable(ValueError):
    """The process has no native registry identity."""


class NativeRegistryChanging(NativeRegistryUnavailable):
    """The process exited or its PID belongs to a new process."""


class NativeRegistryMissing(NativeRegistryUnavailable):
    """The live process has no registry record."""

    def __init__(self, pid: int) -> None:
        super().__init__(f"pid {pid}: native registry identity is unavailable")
        self.pid: int = pid


class ClaudeEnvironmentUnavailable(HerdrFailure):
    """The Mac could not read the Claude process environment."""

    def __init__(self, pid: int, error: Exception) -> None:
        super().__init__(str(error), error.code if isinstance(error, HerdrFailure) else "")
        self.pid: int = pid


class DarwinProcessGone(HerdrFailure):
    """An empty failed ps read was confirmed by the pid no longer existing."""


class _CodexForegroundProcessGone(HerdrFailure):
    """A process in the foreground report exited during the ancestry check."""

    def __init__(self, owner_pid: int, reason: str) -> None:
        super().__init__(reason)
        self.owner_pid: int = owner_pid


class AgentBlocked(HerdrFailure):
    """An agent requires user input; nothing is sent in response."""


class HerdrCommandNotStarted(HerdrFailure):
    """The transport command did not start."""


@dataclass(frozen=True)
class NotInHerdr:
    """The process has no herdr placement."""


@dataclass(frozen=True)
class UnprovedHerdrPlacement:
    """The available evidence does not establish the process placement."""

    reason: str


type ProcessPlacement = HerdrPlace | NotInHerdr | UnprovedHerdrPlacement


@dataclass(frozen=True)
class NoPane:
    label: str


@dataclass(frozen=True)
class PaneNotRead:
    """The caller has not read the pane row."""


PANE_NOT_READ = PaneNotRead()


class PaneIdentity(TypedDict):
    pane_id: str
    terminal_id: NotRequired[str]
    tab_id: NotRequired[str]
    focused: NotRequired[bool]
    label: NotRequired[str | None]
    workspace_id: str
    session_id: str | None


def json_object(value: object, context: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise HerdrFailure(f"{context}: expected a JSON object")
    return cast(dict[str, object], value)


def decode_object(text: str, context: str) -> dict[str, object]:
    try:
        value = cast(object, json.loads(text))
    except ValueError as error:
        raise HerdrFailure(f"{context}: invalid JSON") from error
    return json_object(value, context)


def json_text(value: object, context: str) -> str:
    if not isinstance(value, str):
        raise HerdrFailure(f"{context}: expected text")
    return value


def json_items(value: object, context: str) -> list[object]:
    if not isinstance(value, list):
        raise HerdrFailure(f"{context}: expected a JSON list")
    return cast(list[object], value)


def child_environment(environment: dict[str, str]) -> dict[str, str]:
    """Remove retired identity hints and NO_COLOR from child processes."""
    return {key: value for key, value in legacy_identity.without_legacy_identity(staff.child_environment(environment)).items()
            if key != "NO_COLOR"}


def unmarked_environment() -> dict[str, str]:
    """Remove legacy labels and NO_COLOR from inherited child environments."""
    return child_environment(dict(os.environ))


class HerdrLaunchRefused(HerdrCommandNotStarted):
    """The deadline passed before Herdr started the command."""


PROGRAM_TIMEOUT_SECONDS = 10.0


MOVE_SOCKET_TIMEOUT_SECONDS = 0.5


def run_program(argv: list[str], timeout: float = PROGRAM_TIMEOUT_SECONDS, *,
                environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    prompt_transport = argv[3:5] == ["agent", "prompt"]
    deadline = worker_lifecycle.effective_deadline(time.monotonic() + timeout)
    try:
        remaining = operation_deadline.remaining(timeout)
    except TimeoutError as error:
        raise HerdrLaunchRefused(f"{argv[0]}: {error}") from error
    try:
        env = unmarked_environment() if environment is None else child_environment(environment)
        if not prompt_transport:
            try:
                return subprocess.run(argv, capture_output=True, text=True, check=False, timeout=remaining, env=env)
            except UnicodeDecodeError as error:
                raise HerdrFailure("the Herdr reply cannot be decoded") from error
        process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    except Exception as error:
        if prompt_transport or isinstance(error, OSError):
            raise HerdrCommandNotStarted(f"{argv[0]}: {error}") from error
        raise
    with process:
        try:
            stdout, stderr = process.communicate(timeout=max(0.0, deadline - time.monotonic()))
        except BaseException as error:
            process.kill()
            if isinstance(error, UnicodeDecodeError):
                raise HerdrFailure("the Herdr prompt reply cannot be decoded") from error
            raise
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def require_success(result: subprocess.CompletedProcess[str], context: str) -> None:
    if result.returncode == 0:
        return
    code = ""
    detail = failure_detail(result)
    for text in (result.stderr, result.stdout):
        try:
            error = json_object(decode_object(text, context).get("error"), context)
            code = json_text(error.get("code"), context)
            detail = json_text(error.get("message"), context)
            break
        except HerdrFailure:
            continue
    message = f"{context}: {code + ': ' if code else ''}{' '.join(detail.splitlines())}"
    if code == "agent_blocked":
        raise AgentBlocked(message, code)
    raise HerdrFailure(message, code)


def herdr_binary() -> str:
    if configured := os.environ.get("HERDR_BIN"):
        return configured
    # A system unit, such as the build admission alert, has no profile folder in its PATH.
    if (found := installed_tools.installed_tool("herdr")) is None:
        raise HerdrMissing("herdr is not installed")
    return str(found)


class PaneSessionsStarting(Enum):
    CODEX_IDENTITY = "Codex has no current session identity"
    AGENT_ARGUMENTS = "a new agent process has no readable arguments"
    CLAUDE_REGISTRY = "a new Claude process has no registry record"
    CLAUDE_ENVIRONMENT = "a new Claude process has no readable environment"


@dataclass(frozen=True)
class PaneSessionsChanging:
    """The pane or its agent changed during the scan."""

    reason: str = "starting or exiting"


@dataclass(frozen=True)
class PaneSessionsUnknown:
    """The process evidence cannot establish the pane's current sessions."""

    reason: str


@dataclass(frozen=True)
class PaneProcessNotFound:
    """The process query did not find the listed pane."""

    reason: str


PaneSessions = frozenset[str] | PaneSessionsStarting | PaneSessionsChanging | PaneSessionsUnknown | PaneProcessNotFound


@dataclass
class PaneEvidenceRun:
    """Share decoded pane evidence and printed reasons within one run."""

    sessions: dict[tuple[str, str, str], PaneSessions] = field(default_factory=dict)
    shell_processes: dict[tuple[str, str, str], int] = field(default_factory=dict)
    reported: set[tuple[str, str, str]] = field(default_factory=set)
    lock: RLock = field(default_factory=RLock)


current_pane_evidence: ContextVar[PaneEvidenceRun | ScanAtUse] = ContextVar(
    "pane_evidence_run", default=SCAN_AT_USE)


@dataclass
class PaneObservations:
    """Share read-only pane evidence until the report scope closes."""
    replies: dict[tuple[str, tuple[str, ...]], dict[str, object]] = field(default_factory=dict)
    process_batches: set[str] = field(default_factory=set)
    linux_process_states: dict[int, ForegroundProcessState | UnreadableLinuxProcessState] = field(default_factory=dict)

    bulk_placement: HerdrProcessPlacements | None = None
    pid_placements: dict[int, ProcessPlacement] = field(default_factory=dict)

    def clear(self) -> None:
        """Discard the evidence that an action can change."""
        self.replies.clear()
        self.process_batches.clear()
        self.linux_process_states.clear()
        self.bulk_placement = None
        self.pid_placements.clear()

    @property
    def process_places(self) -> HerdrProcessPlacements:
        if self.bulk_placement is None:
            pids = placement_pids.get()
            self.bulk_placement = herdr_places() if pids is None else herdr_places(pids, include_unplaced=True)
        return self.bulk_placement


pane_observations: ContextVar[PaneObservations | None] = ContextVar("pane_observations", default=None)


placement_pids: ContextVar[frozenset[int] | None] = ContextVar("placement_pids", default=None)


class MovePaneReads(PaneObservations):
    """Pane replies shared within one move preparation pass."""


class PaneProcessInfoRead(dict[str, object]):
    """Process information with a reader for the same pane."""

    def __init__(self, info: dict[str, object], read_again: Callable[[], dict[str, object]]) -> None:
        super().__init__(info)
        self.read_again: Callable[[], dict[str, object]] = read_again


class HerdrReader:
    def __init__(self, session: str) -> None:
        self.binary: str = herdr_binary()
        self.session: str = session

    def argv(self, *arguments: str) -> list[str]:
        """The outside-pane targeting form verified with herdr 0.9.0."""
        return [self.binary, "--session", self.session, *arguments]

    def run(self, *arguments: str, deadline: float = math.inf) -> str:
        """Run within the caller's monotonic deadline, retaining the usual 10 s cap."""
        deadline = worker_lifecycle.effective_deadline(deadline)
        if deadline <= time.monotonic():
            raise HerdrLaunchRefused("deadline passed")
        context = f"herdr {' '.join(arguments[:2])}"
        if "--pane" in arguments:
            target = arguments.index("--pane") + 1
            if target < len(arguments):
                context += f" --pane {arguments[target]}"
        elif len(arguments) > 2 and arguments[0] in ("pane", "agent") and not arguments[2].startswith("-"):
            context += f" {arguments[2]}"
        try:
            result = run_program(self.argv(*arguments), timeout=min(PROGRAM_TIMEOUT_SECONDS, max(0.0, deadline - time.monotonic())))
        except subprocess.TimeoutExpired as error:
            raise HerdrFailure(f"{context}: no answer after {error.timeout:g} s") from error
        require_success(result, context)
        return result.stdout

    def result(self, *arguments: str, deadline: float = math.inf) -> dict[str, object]:
        observed = pane_observations.get()
        key = (self.session, arguments)
        shared = observed is not None and arguments[:2] in (
            ("pane", "list"), ("tab", "list"), ("workspace", "list"),
            ("agent", "list"), ("pane", "process-info"))
        if isinstance(observed, MovePaneReads):
            if key not in observed.replies and not os.environ.get("HERDR_BIN"):
                self._read_move_pane_reply(observed, arguments, deadline)
        elif (observed is not None and arguments[:2] == ("pane", "process-info")
                and worker_lifecycle.effective_deadline(deadline) == math.inf):
            if placement_pids.get() is None:
                self._process_info_batch(observed)
            elif (key not in observed.replies and arguments[2:3] == ("--pane",)
                  and len(arguments) == 4 and not os.environ.get("HERDR_BIN")):
                try:
                    observed.replies[key] = self.socket_request("pane.process_info", pane_id=arguments[3])
                except (OSError, HerdrFailure, ValueError):
                    pass
        if (observed is not None and not isinstance(observed, MovePaneReads)
                and key not in observed.replies and deadline == math.inf
                and len(arguments) == 2 and arguments in (("pane", "list"), ("agent", "list"))
                and not os.environ.get("HERDR_BIN")):
            kind = arguments[0]
            try:
                reply = self.socket_request(f"{kind}.list")
                _ = json_items(reply.get(f"{kind}s"), f"herdr {kind} list")
            except (OSError, HerdrFailure, ValueError):
                pass
            else:
                observed.replies[key] = reply
        if shared and observed is not None and key in observed.replies:
            reply = observed.replies[key]
        else:
            output = self.run(*arguments) if deadline == math.inf else self.run(*arguments, deadline=deadline)
            reply = json_object(decode_object(output, "herdr response").get("result"), "herdr result")
            if shared and observed is not None:
                observed.replies[key] = reply
        if arguments[:3] == ("pane", "process-info", "--pane") and len(arguments) == 4:
            info = reply.get("process_info")
            if isinstance(info, dict):
                return {**reply, "process_info": self._pane_process_info(cast(dict[str, object], info),
                                                                        arguments[3], deadline)}
        return reply

    def _read_move_pane_reply(self, observed: MovePaneReads, arguments: tuple[str, ...], deadline: float) -> None:
        try:
            socket_deadline = time.monotonic() + MOVE_SOCKET_TIMEOUT_SECONDS
            with operation_deadline.within(min(deadline, socket_deadline)):
                if arguments == ("pane", "list"):
                    reply = self.socket_request("pane.list")
                    _ = json_items(reply.get("panes"), "herdr pane list")
                elif len(arguments) == 4 and arguments[:3] == ("pane", "process-info", "--pane"):
                    reply = self.socket_request("pane.process_info", pane_id=arguments[3])
                    _ = json_object(reply.get("process_info"), "move pane process info")
                else:
                    return
        except (OSError, ValueError, HerdrFailure, subprocess.SubprocessError):
            return
        observed.replies[self.session, arguments] = reply

    def _pane_process_info(self, info: dict[str, object], pane: str, deadline: float) -> PaneProcessInfoRead:
        def read_again() -> dict[str, object]:
            arguments = ("pane", "process-info", "--pane", pane)
            observed = pane_observations.get()
            if observed is not None:
                _ = observed.replies.pop((self.session, arguments), None)
                observed.linux_process_states.clear()
            reply = self.result(*arguments, **({"deadline": deadline} if deadline != math.inf else {}))
            return json_object(reply.get("process_info"), "fresh pane process info")

        return PaneProcessInfoRead(info, read_again)

    def read_shell_process_batch(self, observed: PaneObservations) -> None:
        """Read process info when placement needs retained pane shells."""
        self._process_info_batch(observed)

    def _process_info_batch(self, observed: PaneObservations) -> None:
        """Read all pane processes in one report batch without CLI subprocesses."""
        if self.session in observed.process_batches:
            return
        observed.process_batches.add(self.session)
        panes = self.listed("pane")
        run = current_pane_evidence.get()
        if isinstance(run, PaneEvidenceRun):
            with run.lock:
                panes = [pane for pane in panes if self._pane_evidence_key(pane) not in run.sessions]
        ids = [json_text(pane.get("pane_id"), "pane id") for pane in panes]
        missing = [pane for pane in ids if (self.session, ("pane", "process-info", "--pane", pane)) not in observed.replies]
        for pane in missing:
            try:
                reply = self.socket_request("pane.process_info", pane_id=pane)
            except (OSError, HerdrFailure):
                continue
            if reply:
                observed.replies[self.session, ("pane", "process-info", "--pane", pane)] = reply

    def socket_request(self, method: str, **params: object) -> dict[str, object]:
        """Send one request to this session's socket."""
        return session_socket_request(self.session, method, **params)

    def listed(self, kind: str, *arguments: str, deadline: float = math.inf) -> list[dict[str, object]]:
        return [json_object(item, f"herdr {kind}").copy() for item in json_items(
            self.result(kind, "list", *arguments, **({"deadline": deadline} if deadline != math.inf else {})).get(f"{kind}s"), f"herdr {kind} list")]

    def pane_row(self, pane: str) -> PaneIdentity | NoPane:
        return next((row for row in self.panes() if row["pane_id"] == pane), NoPane(pane))

    def panes(self) -> list[PaneIdentity]:
        panes: list[PaneIdentity] = []
        for pane in self.listed("pane"):
            label = pane.get("label")
            if label is not None and not isinstance(label, str):
                print(f"herdr {self.session}: pane label is unreadable; pane id used", file=sys.stderr)
                label = None
            session_id = pane_session(pane) or None
            entry: PaneIdentity = {"pane_id": json_text(pane.get("pane_id"), "herdr pane id"), "label": label,
                                  "terminal_id": json_text(pane.get("terminal_id", ""), "herdr terminal id"),
                                  "workspace_id": json_text(pane.get("workspace_id"), "herdr pane workspace id"),
                                  "session_id": session_id}
            if "tab_id" in pane:
                entry["tab_id"] = json_text(pane["tab_id"], "herdr pane tab id")
            if isinstance(focused := pane.get("focused"), bool):
                entry["focused"] = focused
            panes.append(entry)
        return panes

    def _pane_evidence_key(self, pane: dict[str, object]) -> tuple[str, str, str]:
        terminal = pane.get("terminal_id")
        return self.session, str(pane.get("pane_id", "")), terminal if isinstance(terminal, str) else ""


def pane_process_ids(info: dict[str, object], context: str) -> tuple[int, int]:
    values = (info.get("shell_pid"), info.get("foreground_process_group_id"))
    if any(isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 for pid in values):
        raise HerdrFailure(f"{context}: expected positive process ids")
    return cast(tuple[int, int], values)


def pane_session(row: Mapping[str, object]) -> str:
    """Read the native session recorded in a pane's metadata."""
    report = row.get("agent_session")
    session = cast(dict[str, object], report).get("value") if isinstance(report, dict) else row.get("session_id")
    if session is not None and not isinstance(session, str):
        print("herdr: pane session is unreadable", file=sys.stderr)
    return session if isinstance(session, str) else ""


class CodexTerminalInputUnavailable(HerdrFailure):
    """A foreground child can hold the pane terminal."""


class CodexTerminalInput(Enum):
    UNCHECKED = "unchecked"
    AVAILABLE = "available"


@dataclass(frozen=True)
class ForegroundProcessState:
    parent: int
    exited: bool


@dataclass(frozen=True)
class UnreadableLinuxProcessState:
    error: OSError | ValueError | IndexError


@dataclass(frozen=True)
class CodexForegroundDescendant:
    pid: int
    program: str
    exited: bool


@dataclass(frozen=True)
class ProvedCodexForeground:
    kind: ClassVar[Literal["codex"]] = "codex"
    pid: int
    arguments: list[str]
    cwd: object
    descendants: tuple[CodexForegroundDescendant, ...]
    terminal_input: CodexTerminalInput | CodexTerminalInputUnavailable = CodexTerminalInput.UNCHECKED


@dataclass(frozen=True)
class ClaudeNativeIdentityUnread:
    """The foreground proof did not need a read of the native identity."""


@dataclass(frozen=True)
class ProvedClaudeForeground:
    kind: ClassVar[Literal["claude"]] = "claude"
    pid: int
    arguments: list[str]
    cwd: object
    native: NativeAgentProcess | ClaudeNativeIdentityUnread = field(default_factory=ClaudeNativeIdentityUnread)


type ForegroundPaneAgent = ProvedCodexForeground | ProvedClaudeForeground


@dataclass(frozen=True)
class UnprovedForegroundOwner:
    kind: Literal["codex", "claude"]
    reason: str


@dataclass(frozen=True)
class ForegroundWithoutArgv(UnprovedForegroundOwner):
    pid: int
    agent_named: bool = True
    owner_pid: int | None = None


@dataclass(frozen=True)
class ClaudeForegroundWithoutArgv(ForegroundWithoutArgv):
    """One foreground Claude PID has no readable arguments."""


@dataclass(frozen=True)
class NoForegroundAgent:
    pass


@dataclass(frozen=True)
class ObservedEmpty:
    place: HerdrPlace
    shell_pid: int


@dataclass(frozen=True)
class UnknownPaneOwner:
    place: HerdrPlace
    reason: str


@dataclass(frozen=True)
class ClaudePaneWithoutArgv(UnknownPaneOwner):
    """The pane reports one foreground Claude PID without arguments."""

    pid: int


@dataclass(frozen=True)
class NonAgentForegroundProcess:
    pid: int
    command: str


@dataclass(frozen=True)
class PaneWithNonAgentForeground(UnknownPaneOwner):
    shell_pid: int
    processes: tuple[NonAgentForegroundProcess, ...]


@dataclass(frozen=True)
class PaneShellNotProvedIdle(UnknownPaneOwner):
    """The pane has a shell PID but no proof that the shell is idle."""

    shell_pid: int


def foreground_processes(info: dict[str, object]) -> list[dict[str, object]]:
    return [json_object(value, "native foreground process")
            for value in json_items(info.get("foreground_processes"), "native foreground processes")]


def _foreground_pid(process: dict[str, object]) -> int:
    pid = process.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        raise HerdrFailure("native process pid is unavailable")
    return pid


def _linux_thread_group(status: Path) -> int:
    try:
        fields = status.read_bytes().splitlines()
    except OSError as error:
        raise HerdrFailure("foreground thread group is unavailable") from error
    for line in fields:
        field, _, value = line.partition(b":")
        if field == b"Tgid":
            number = value.strip()
            if number.isdigit():
                group = int(number)
                if group > 0:
                    return group
            break
    raise HerdrFailure("foreground thread group is unavailable")


def _linux_codex_thread_rows(codex: Sequence[tuple[dict[str, object], list[str]]]) -> list[dict[str, object]]:
    root = proc_root()
    rows = {_foreground_pid(process): process for process, _ in codex}
    if len(rows) != len(codex):
        raise HerdrFailure("foreground Codex PID appears twice")
    groups: dict[int, int] = {}
    for pid in rows:
        try:
            groups[pid] = _linux_thread_group(root / str(pid) / "status")
        except HerdrFailure as error:
            others = [other for other in rows if other != pid]
            if not (root / str(pid)).exists() and len(others) == 1:
                raise _CodexForegroundProcessGone(others[0], "a foreground Codex process exited") from error
            raise
    threads: list[dict[str, object]] = []
    for tid, leader in groups.items():
        if tid == leader:
            continue
        if groups.get(leader) != leader:
            raise HerdrFailure("foreground Codex thread group leader is unproved")
        if _linux_thread_group(root / str(leader) / "task" / str(tid) / "status") != leader:
            raise HerdrFailure("foreground Codex thread group changed")
        threads.append(rows[tid])
    return threads


def _linux_codex_fork_children(codex: Sequence[tuple[dict[str, object], list[str]]]) -> set[int]:
    root = proc_root()
    arguments_by_pid = {_foreground_pid(process): arguments for process, arguments in codex}
    children: set[int] = set()
    for pid, arguments in arguments_by_pid.items():
        try:
            state = _linux_process_state(pid, fresh=True)
        except (FileNotFoundError, ProcessLookupError) as error:
            others = [other for other in arguments_by_pid if other != pid]
            if len(others) == 1:
                raise _CodexForegroundProcessGone(others[0], "a foreground Codex process exited") from error
            continue
        except (OSError, ValueError, IndexError):
            continue
        if state.parent == pid or arguments_by_pid.get(state.parent) != arguments:
            continue
        if state.exited:
            children.add(pid)
            continue
        try:
            child = root / str(pid)
            parent = root / str(state.parent)
            command = b"\0".join(os.fsencode(argument) for argument in arguments) + b"\0"
            if (child / "cmdline").read_bytes() != command:
                # The fork ran exec after the pane report; a fresh report shows its new program.
                raise _CodexForegroundProcessGone(state.parent, "a forked Codex child ran exec")
            if (child / "exe").samefile(parent / "exe") and (parent / "cmdline").read_bytes() == command:
                children.add(pid)
        except (FileNotFoundError, ProcessLookupError) as error:
            raise _CodexForegroundProcessGone(state.parent, "a forked Codex child exited") from error
        except (OSError, ValueError, IndexError):
            continue
    return children


def _codex_foreground(foreground: list[dict[str, object]], process: dict[str, object],
                      arguments: list[str], missing_argv: list[MissingForegroundArguments], *,
                      for_input: bool) -> ProvedCodexForeground | ForegroundWithoutArgv:
    pid = _foreground_pid(process)
    darwin = platform() == "darwin"
    proved = {pid}
    states: dict[int, ForegroundProcessState] = {}
    descendants: list[CodexForegroundDescendant] = []
    unreadable_node: int | None = None
    unreadable_reason = "a foreground Node process has no arguments"
    for child in foreground:
        if child is process:
            continue
        program = foreground_program(child)
        current = 0
        try:
            current = _foreground_pid(child)
            child_pid = current
            path: set[int] = set()
            while current > 1 and current not in proved and current not in path:
                path.add(current)
                if darwin:
                    info = darwin_process_bsd_info(current, include_zombies=True)
                    state = ForegroundProcessState(info.pbi_ppid, info.pbi_status == DARWIN_SZOMB)
                else:
                    state = _linux_process_state(current, fresh=for_input)
                states[current] = state
                current = state.parent
        except (HerdrFailure, OSError, ValueError, IndexError, AttributeError) as error:
            if isinstance(error, (FileNotFoundError, ProcessLookupError)) and any(
                    item.get("pid") == current for item in foreground):
                programs = ", ".join(foreground_program(item) for item in foreground)
                raise _CodexForegroundProcessGone(
                    pid, f"foreground process ancestry is unavailable. Foreground programs are {programs}") from error
            raise HerdrFailure("foreground process ancestry is unavailable") from error
        if child_pid == pid:
            raise HerdrFailure("foreground Codex PID appears twice")
        if current not in proved:
            raise HerdrFailure("foreground process is outside the Codex process tree")
        proved.update(path)
        exited = states[child_pid].exited
        if not exited and program in ("node", "nodejs"):
            for missing in missing_argv:
                if missing.process is not child:
                    continue
                reason = missing.reason("a foreground Node process has no arguments")
                if unreadable_node is not None or sum(row.get("pid") == child_pid for row in foreground) != 1:
                    raise HerdrFailure(reason)
                unreadable_node, unreadable_reason = child_pid, reason
        descendants.append(CodexForegroundDescendant(child_pid, program, exited))
    if unreadable_node is not None:
        programs = ", ".join(foreground_program(row) for row in foreground)
        return ForegroundWithoutArgv("codex", f"{unreadable_reason}. Foreground programs are {programs}",
                                     unreadable_node, agent_named=False, owner_pid=pid)
    return ProvedCodexForeground(pid, arguments, process.get("cwd"), tuple(descendants))


def foreground_pane_owner(info: dict[str, object], *, for_input: bool = False
                          ) -> ForegroundPaneAgent | NoForegroundAgent | UnprovedForegroundOwner:
    """Prove the pane owner. Check for Codex terminal holders when input is pending."""
    return _foreground_pane_owner(info, for_input=for_input, message_owner=_message_proof.StrictOwnerProof.REQUIRED)


def _foreground_pane_owner(info: dict[str, object], *, for_input: bool, message_owner: _message_proof.MessageOwnerProof,
                           observed: list[_ForegroundObservation] | None = None,
                           ) -> ForegroundPaneAgent | NoForegroundAgent | UnprovedForegroundOwner:
    try:
        return _prove_foreground_owner(info, for_input=for_input, message_owner=message_owner, observed=observed)
    except _CodexForegroundProcessGone as error:
        if isinstance(info, PaneProcessInfoRead):
            try:
                fresh = info.read_again()
                if pane_process_ids(fresh, "fresh pane process info") == pane_process_ids(info, "pane process info"):
                    owner = _prove_foreground_owner(fresh, for_input=for_input, message_owner=message_owner)
                    if isinstance(owner, ProvedCodexForeground) and owner.pid == error.owner_pid:
                        return owner
                    if isinstance(owner, UnprovedForegroundOwner) and owner.kind == "codex":
                        return owner
            except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
                pass
        return UnprovedForegroundOwner("codex", str(error))


def _prove_foreground_owner(info: dict[str, object], *, for_input: bool, message_owner: _message_proof.MessageOwnerProof,
                            observed: list[_ForegroundObservation] | None = None,
                            ) -> ForegroundPaneAgent | NoForegroundAgent | UnprovedForegroundOwner:
    foreground = foreground_processes(info)
    claude: list[tuple[dict[str, object], list[str]]] = []
    codex: list[tuple[dict[str, object], list[str]]] = []
    claude_without_argv: list[MissingForegroundArguments] = []
    codex_without_argv: list[MissingForegroundArguments] = []
    for process in foreground:
        arguments = foreground_arguments(process)
        if observed is not None:
            observed.append((process, arguments))
        if isinstance(arguments, MissingForegroundArguments):
            program = foreground_program(process)
            if program == "claude":
                claude_without_argv.append(arguments)
            elif program in {"codex", "node", "nodejs"}:
                codex_without_argv.append(arguments)
        elif is_codex_process(arguments):
            codex.append((process, arguments))
        elif is_claude_process(arguments):
            claude.append((process, arguments))
    if codex_without_argv and not codex:
        programs = ", ".join(foreground_program(process) for process in foreground)
        missing = codex_without_argv[0]
        reason = f"{missing.reason()}. Foreground programs are {programs}"
        process = missing.process
        pid = process.get("pid")
        if (len(codex_without_argv) == 1 and isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
                and sum(item.get("pid") == pid for item in foreground) == 1):
            return ForegroundWithoutArgv("codex", reason, pid, agent_named=foreground_program(process) == "codex")
        return UnprovedForegroundOwner("codex", reason)
    if codex:
        try:
            if platform() == "linux" and len(codex) > 1:
                # A Linux task can have the leader's arguments and a different name.
                threads = _linux_codex_thread_rows(codex)
                codex = [(process, args) for process, args in codex if process not in threads]
                foreground = [process for process in foreground if process not in threads]
                if len(codex) > 1:
                    fork_children = _linux_codex_fork_children(codex)
                    codex = [(process, args) for process, args in codex if _foreground_pid(process) not in fork_children]
            if len(codex) != 1:
                raise HerdrFailure(f"expected one foreground codex process, found {len(codex)}")
            process, arguments = codex[0]
            unreadable = [missing for missing in codex_without_argv if foreground_program(missing.process) == "codex"]
            if unreadable:
                reason = unreadable[0].reason("another foreground Codex process has no arguments")
                missing_pid = _foreground_pid(unreadable[0].process)
                if len(unreadable) == 1 and sum(row.get("pid") == missing_pid for row in foreground) == 1:
                    programs = ", ".join(foreground_program(row) for row in foreground)
                    return ForegroundWithoutArgv("codex", f"{reason}. Foreground programs are {programs}",
                                                 missing_pid, agent_named=False, owner_pid=_foreground_pid(process))
                raise HerdrFailure(reason)
            owner = _codex_foreground(foreground, process, arguments, codex_without_argv, for_input=for_input)
        except _CodexForegroundProcessGone:
            raise
        except HerdrFailure as error:
            programs = ", ".join(foreground_program(process) for process in foreground)
            return UnprovedForegroundOwner("codex", f"{error}. Foreground programs are {programs}")
        if not for_input or isinstance(owner, ForegroundWithoutArgv):
            return owner
        if owner.descendants:
            shell_pid, _ = pane_process_ids(info, "target process info")
            try:
                _require_codex_terminal_input(shell_pid, owner)
            except CodexTerminalInputUnavailable as error:
                return replace(owner, terminal_input=error)
        return replace(owner, terminal_input=CodexTerminalInput.AVAILABLE)
    if claude:
        try:
            candidates = [ProvedClaudeForeground(_foreground_pid(process), arguments, process.get("cwd"))
                          for process, arguments in claude]
            if len(candidates) == 1:
                return candidates[0]
            registered: list[ProvedClaudeForeground] = []
            denied: _ProcessEnvironmentDenied | None = None
            for candidate in candidates:
                try:
                    native = native_process(candidate.pid, "claude")
                except (NativeRegistryChanging, NativeRegistryMissing):
                    continue
                except _ProcessEnvironmentDenied as error:
                    if for_input or isinstance(message_owner, _message_proof.StrictOwnerProof):
                        raise
                    denied = error
                    continue
                registered.append(replace(candidate, native=native))
            if len(registered) == 1:
                owner = registered[0]
                if denied is None:
                    return owner
                if isinstance(owner.native, NativeAgentProcess) and message_owner == _message_proof.ProvedMessageOwner(
                        conversation=owner.native.current_identity, pid=owner.pid, start=owner.native.started):
                    return owner
                raise denied
            if denied is not None and not registered:
                raise denied
        except (HerdrFailure, OSError, ValueError) as error:
            return UnprovedForegroundOwner("claude", str(error))
        return UnprovedForegroundOwner("claude", f"expected one foreground claude process, found {len(claude)}")
    if claude_without_argv:
        missing = claude_without_argv[0]
        reason = missing.reason()
        if len(claude_without_argv) == 1:
            try:
                pid = _foreground_pid(missing.process)
            except HerdrFailure:
                return UnprovedForegroundOwner("claude", reason)
            if sum(process.get("pid") == pid for process in foreground) == 1:
                return ClaudeForegroundWithoutArgv("claude", reason, pid)
        return UnprovedForegroundOwner("claude", reason)
    return NoForegroundAgent()


def pane_foreground(place: HerdrPlace, info: dict[str, object]) -> ForegroundPaneAgent | ObservedEmpty | UnknownPaneOwner:
    """Read the foreground evidence before comparing it with a requested owner."""
    try:
        observed: list[_ForegroundObservation] = []
        owner = _foreground_pane_owner(info, for_input=False, message_owner=_message_proof.message_owner.get(),
                                       observed=observed)
        if isinstance(owner, ClaudeForegroundWithoutArgv):
            return ClaudePaneWithoutArgv(place, owner.reason, owner.pid)
        if isinstance(owner, UnprovedForegroundOwner):
            return UnknownPaneOwner(place, owner.reason)
        if not isinstance(owner, NoForegroundAgent):
            return owner
        shell, group = pane_process_ids(info, "empty pane")
        shell_programs = {"sh", "bash", "zsh", "dash", "fish", "ksh", "ash", "csh", "tcsh", "nu", "xonsh", "elvish"}
        processes = tuple(NonAgentForegroundProcess(_foreground_pid(process), foreground_program(process, arguments))
                          for process, arguments in observed)
        holders = tuple(process for process in processes
                        if process.pid != shell or process.command.lstrip("-") not in shell_programs)
        if group == shell and len(processes) == 1 and not holders:
            return ObservedEmpty(place, shell)
        if holders:
            return PaneWithNonAgentForeground(place, "no foreground agent", shell, holders)
        return PaneShellNotProvedIdle(place, "no foreground agent", shell)
    except HerdrFailure as error:
        return UnknownPaneOwner(place, str(error))


def _read_codex_pane_process(pid: int, pane: Mapping[str, object]) -> NativeAgentProcess:
    reported = pane_session(pane)
    try:
        observed = native_process(pid, "codex", reported)
    except CodexPaneStarting as error:
        report = pane.get("agent_session")
        value = cast(dict[str, object], report).get("value") if isinstance(report, dict) else pane.get("session_id")
        if (report is not None and not isinstance(report, dict)) or (value is not None and value != ""):
            raise HerdrFailure("Codex launch identity is unavailable") from error
        raise
    except (OSError, ValueError) as error:
        raise HerdrFailure(str(error)) from error
    if "pane_id" in pane and not reported and isinstance(observed.identity, LaunchArgument):
        return replace(observed, identity=UnreportedResume(observed.identity.id))
    return observed


def read_foreground_pane_owner(owner: ForegroundPaneAgent, pane: Mapping[str, object]) -> NativeAgentProcess:
    """Read the native identity of the proved pane owner."""
    if isinstance(owner, ProvedCodexForeground):
        return _read_codex_pane_process(owner.pid, pane)
    if isinstance(owner.native, NativeAgentProcess):
        return owner.native
    try:
        return native_process(owner.pid, owner.kind)
    except (OSError, ValueError) as error:
        raise HerdrFailure(str(error)) from error


def foreground_program(process: dict[str, object], arguments: _ForegroundArguments | None = None) -> str:
    name = process.get("name")
    if isinstance(name, str) and name:
        return Path(name).name or "unknown"
    if arguments is None:
        arguments = foreground_arguments(process)
    return Path(arguments[0]).name if isinstance(arguments, list) else "unknown"


@dataclass(frozen=True)
class StdinCharacterDevice:
    number: int


class NonTerminalStdin(Enum):
    PROVED = "proved"


def _stdin_device(pid: int, *, darwin: bool) -> StdinCharacterDevice | NonTerminalStdin:
    if not darwin:
        stdin = (proc_root() / str(pid) / "fd" / "0").stat()
        return (StdinCharacterDevice(stdin.st_rdev) if stat.S_ISCHR(stdin.st_mode)
                else NonTerminalStdin.PROVED)
    result = run_program([os.environ.get("HERDR_LSOF", "lsof"), "-nP", "-a",
                          "-p", str(pid), "-d", "0", "-Fftr"])
    require_success(result, "foreground stdin")
    fields = result.stdout.splitlines()
    if fields[:2] == [f"p{pid}", "f0"]:
        if len(fields) == 4:
            raw_device, file_type = sorted(fields[2:])
            if file_type == "tCHR" and raw_device.startswith("r0x"):
                return StdinCharacterDevice(int(raw_device[1:], 16))
        if len(fields) == 3 and fields[2] in {"tPIPE", "tFIFO", "tREG", "tDIR", "tunix", "tIPv4", "tIPv6"}:
            return NonTerminalStdin.PROVED
    raise HerdrFailure("foreground stdin is unavailable")


def _require_codex_terminal_input(shell_pid: int, foreground: ProvedCodexForeground) -> None:
    """Prove that no foreground descendant uses the pane terminal for stdin."""
    darwin = platform() == "darwin"

    @cache
    def pane_terminal() -> int:
        if darwin:
            terminal = darwin_process_bsd_info(shell_pid).e_tdev
            if terminal == 0xFFFFFFFF:
                raise HerdrFailure("pane terminal is unavailable")
            return terminal
        terminal = int(linux_process_stat(shell_pid)[4]) & 0xFFFFFFFF
        if not terminal:
            raise HerdrFailure("pane terminal is unavailable")
        return terminal

    for descendant in foreground.descendants:
        if descendant.exited:
            continue
        try:
            stdin = _stdin_device(descendant.pid, darwin=darwin)
            if isinstance(stdin, NonTerminalStdin):
                continue
            # /dev/tty refers to the process's controlling terminal.
            held = stdin.number == pane_terminal() or stdin.number == Path("/dev/tty").stat().st_rdev
        except (HerdrFailure, OSError, ValueError, IndexError, AttributeError, subprocess.SubprocessError) as error:
            raise CodexTerminalInputUnavailable(
                f"anomaly: terminal may be held by {descendant.program} because its stdin is unavailable") from error
        if held:
            raise CodexTerminalInputUnavailable(f"anomaly: terminal held by {descendant.program}")


def server_unit(name: str) -> str:
    return "herdr-" + name + ".service"


def proc_root() -> Path:
    return Path(os.environ.get("HERDR_PROC", "/proc"))


def read_process_environment(process: Path) -> dict[str, str]:
    return dict(entry.split("=", 1) for entry in process.joinpath("environ").read_bytes().decode(errors="replace").split("\0") if "=" in entry)


@dataclass(frozen=True)
class EnvironmentThread:
    """The native Claude runtime identifies its current session."""

    id: str


@dataclass(frozen=True)
class LaunchArgument:
    """A resume argument identifies a launch, without current conversation proof."""

    id: str


@dataclass(frozen=True)
class PaneSessionReport:
    """One foreground Codex process owns the reported pane session."""

    id: str


@dataclass(frozen=True)
class UnreportedResume:
    """A resumed Codex with no report yet is named by its resume argument."""

    id: str


@dataclass(frozen=True)
class StartingCodexPane:
    """A fresh interactive Codex launch has no conversation report yet."""

    pid: int


@dataclass(frozen=True)
class CodexLaunchIdentityUnknown:
    """The launch evidence cannot identify a conversation or prove a fresh launch."""

    reason: str


@dataclass(frozen=True)
class CodexWrapperPending(CodexLaunchIdentityUnknown):
    """The Codex pane still exposes a wrapper with no conversation identity."""


class CodexPaneStarting(BlockingIOError):
    """A caller needs a conversation while a proved fresh Codex pane starts."""

    def __init__(self, state: StartingCodexPane) -> None:
        self.reason: str = f"pid {state.pid}: Codex launch identity is unavailable"
        super().__init__(f"{self.reason}; pane is starting")
        self.state: StartingCodexPane = state


@dataclass(frozen=True)
class NativeAgentProcess:
    """Conversation evidence from one process with a stable start time."""

    identity: EnvironmentThread | LaunchArgument | PaneSessionReport | UnreportedResume | codex_daemon.DaemonThread
    started: str
    environment: dict[str, str]

    @property
    def current_identity(self) -> str:
        if isinstance(self.identity, LaunchArgument):
            raise ValueError("launch argument does not prove the current conversation")
        return self.identity.id


def process_exit_reason(pid: int) -> str:
    return f"pid {pid}: process exited"


def _process_birth(pid: int) -> str:
    # A pane process can exit after Herdr lists it.
    if platform() == "darwin":
        try:
            started = darwin_process_identity(pid).started
        except DarwinProcessGone as error:
            raise NativeRegistryChanging(process_exit_reason(pid)) from error
    else:
        started = runtime_sessions.process_start(pid)
    if not started:
        if platform() != "darwin" and not Path(f"/proc/{pid}").exists():
            raise NativeRegistryChanging(process_exit_reason(pid))
        raise ValueError(f"pid {pid}: process start is unavailable")
    return started


class CodexSessionPending(ValueError):
    """A fresh Codex process or its wrapper has no session report yet."""


def codex_resume_thread(pid: int) -> str:
    """Read the Codex thread from its resume arguments."""
    launch = _codex_launch_argument(pid)
    if isinstance(launch, LaunchArgument):
        return launch.id
    if isinstance(launch, (StartingCodexPane, CodexWrapperPending)):
        raise CodexSessionPending(f"pid {pid}: Codex launch identity is unavailable")
    raise ValueError(launch.reason)


_CODEX_VALUE_OPTIONS = {"-c", "--config", "--enable", "--disable", "-m", "--model",
                        "-C", "--cd", "-p", "--profile", "-s", "--sandbox", "-a", "--ask-for-approval",
                        "--local-provider", "-i", "--image", "--add-dir", "--remote", "--remote-auth-token-env"}


_CODEX_SHORT_VALUE_OPTIONS = {"-c", "-m", "-C", "-p", "-s", "-a", "-i"}


def codex_option(argument: str, remaining: Iterator[str], *,
                 extra_value_options: Sequence[str] = ()) -> tuple[str, str]:
    """Read one Codex argument. Accept separated and attached option values."""
    name, separator, value = argument.partition("=")
    if name in _CODEX_VALUE_OPTIONS or name in extra_value_options:
        return name, value if separator else next(remaining, "")
    if len(argument) > 2 and argument[:2] in _CODEX_SHORT_VALUE_OPTIONS:
        return argument[:2], argument[2:].removeprefix("=")
    return argument, ""


@dataclass(frozen=True)
class UnreadableCwd:
    detail: str


def darwin_process_cwds(pids: Sequence[int]) -> dict[int, str | UnreadableCwd]:
    """Read candidate working directories with one lsof call; retain failures for each pid."""
    if not pids:
        return {}
    command = [os.environ.get("HERDR_LSOF", "lsof"), "-a", "-p",
               ",".join(str(pid) for pid in pids), "-d", "cwd", "-Fpn"]
    try:
        result = run_program(command)
    except (HerdrFailure, subprocess.TimeoutExpired) as error:
        return {pid: UnreadableCwd(str(error)) for pid in pids}
    directories: dict[int, list[str]] = {pid: [] for pid in pids}
    current_pid = 0
    for field in result.stdout.splitlines():
        if field.startswith("p"):
            current_pid = int(field[1:]) if field[1:].isdecimal() else 0
        elif field.startswith("n/") and current_pid in directories:
            directories[current_pid].append(field[1:])
    failure = subprocess.CompletedProcess(command, result.returncode, "", result.stderr)
    working_directories: dict[int, str | UnreadableCwd] = {}
    for pid, paths in directories.items():
        if len(paths) == 1:
            working_directories[pid] = paths[0]
            continue
        try:
            require_success(failure, f"process {pid} cwd")
        except HerdrFailure as error:
            working_directories[pid] = UnreadableCwd(str(error))
        else:
            working_directories[pid] = UnreadableCwd(f"process {pid}: expected one cwd, found {len(paths)}")
    return working_directories


def _client_arguments(arguments: list[str]) -> bool:
    return _daemon_client(arguments) or "--no-daemon" in arguments and is_codex_process(arguments)


@dataclass
class CodexProcessScan:
    root: Path
    candidates: list[tuple[int, list[str]]]
    paths: list[Path]
    unknown: list[tuple[int, str] | str]
    starts: dict[int, str]
    start_problems: list[str]
    daemons: dict[Path, list[codex_daemon.DaemonSession] | codex_daemon.DaemonUnreadable] = field(default_factory=dict)

    @cached_property
    def client_arguments(self) -> dict[int, list[str]]:
        return {pid: args for pid, args in self.candidates if _client_arguments(args)}

    @cached_property
    def verified_homes(self) -> tuple[dict[int, Path], list[str]]:
        """Check both included and excluded processes after the account reads."""
        homes: dict[int, Path] = {}
        problems = [str(problem) for problem in self.unknown] + self.start_problems
        if problems:
            return {}, problems
        for pid, arguments in self.client_arguments.items():
            operation_deadline.check()
            try:
                environment = (darwin_process_environment(pid, expected=arguments) if platform() == "darwin"
                               else process_environment(pid))
                location = _client_home(environment)
            except (OSError, HerdrFailure, ValueError, subprocess.TimeoutExpired) as error:
                problems.append(f"process {pid}: {error}")
                continue
            if location:
                homes[pid] = Path(location)
            else:
                problems.append(f"process {pid}: unknown Codex account")
        if problems:
            return {}, problems
        confirmed = codex_process_scan(confirm=True)
        if confirmed.unknown or confirmed.start_problems:
            return {}, [str(problem) for problem in confirmed.unknown] + confirmed.start_problems
        if self.starts != confirmed.starts or self.client_arguments != confirmed.client_arguments:
            return {}, ["process generation or arguments changed during the Codex scan"]
        operation_deadline.check()
        return homes, []

    @cached_property
    def client_claims(self) -> tuple[dict[Path, dict[int, str]], list[str]]:
        clients: dict[Path, dict[int, str]] = {}
        homes, problems = self.verified_homes
        if problems:
            return {}, problems
        for pid, arguments in self.client_arguments.items():
            operation_deadline.check()
            if "--no-daemon" not in arguments:
                launch = _launch_argument(pid, arguments)
                clients.setdefault(homes[pid], {})[pid] = launch.id if isinstance(launch, LaunchArgument) else ""
        return clients, problems


def codex_process_scan(*, confirm: bool = False) -> CodexProcessScan:
    candidates: list[tuple[int, list[str]]] = []
    starts: dict[int, str] = {}
    start_problems: list[str] = []
    unknown: list[tuple[int, str] | str] = []
    process_root = proc_root()
    process_paths: list[Path] = []
    try:
        operation_deadline.check()
        if platform() == "darwin":
            for process in darwin_processes(complete=True, with_start=True):
                operation_deadline.check()
                if isinstance(process.arguments, UnreadableProcessArguments):
                    unknown.append((process.pid, "Codex argv unknown"))
                else:
                    arguments = list(process.arguments.argv)
                    if _client_arguments(arguments):
                        starts[process.pid] = process.started
                    candidates.append((process.pid, arguments))
        else:
            process_paths = list(process_root.iterdir())
            for path in process_paths:
                operation_deadline.check()
                if not path.name.isdecimal():
                    continue
                pid = int(path.name)
                try:
                    if path.stat().st_uid != os.getuid():
                        continue
                    if confirm:
                        arguments = process_arguments(path)
                        identity = process_start.proc_table_start(pid, process_root)
                    else:
                        identity = process_start.proc_table_start(pid, process_root)
                        arguments = process_arguments(path)
                    candidates.append((pid, arguments))
                    if not _client_arguments(arguments):
                        continue
                    if isinstance(identity, (process_start.Started, process_start.Zombie)):
                        starts[pid] = identity.start
                    else:
                        reason = identity.reason if isinstance(identity, process_start.Unreadable) else "process exited"
                        start_problems.append(f"process {pid}: {reason}")
                except (FileNotFoundError, ProcessLookupError):
                    # A missing cmdline in a present process still blocks proof.
                    try:
                        _ = path.stat()
                    except (FileNotFoundError, ProcessLookupError):
                        continue
                    unknown.append((pid, "process argv unknown"))
                except OSError:
                    unknown.append((pid, "process argv unknown"))
    except (HerdrFailure, OSError, ValueError, subprocess.TimeoutExpired) as error:
        unknown.append(f"Codex process list unknown: {error}")
    return CodexProcessScan(process_root, candidates, process_paths, unknown, starts, start_problems)


_codex_scan: ContextVar[CodexProcessScan | None] = ContextVar("_codex_scan", default=None)


@contextmanager
def use_codex_scan(scan: CodexProcessScan) -> Generator[None]:
    token = _codex_scan.set(scan)
    try:
        yield
    finally:
        _codex_scan.reset(token)


class CodexAttachment(Enum):
    ATTACHED = "attached"
    ABSENT = "absent"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class AccountClients:
    claims: frozenset[str]
    complete: bool

    def attachment(self, thread: str) -> CodexAttachment:
        if thread in self.claims:
            return CodexAttachment.ATTACHED
        return CodexAttachment.ABSENT if self.complete else CodexAttachment.UNKNOWN


def account_clients(home: Path, clients: Mapping[int, str], errors: list[str],
                    warn: Callable[[str], None]) -> AccountClients:
    """Only a complete scan with explicit claims can exclude a thread."""
    if errors:
        warn("Cannot check Codex clients: " + ", ".join(errors))
    claims = frozenset(clients.values())
    if "" in claims:
        warn(f"A Codex client in {home} has no thread claim")
    return AccountClients(claims.difference({""}), not errors and "" not in claims)


def standalone_hook_client(scan: CodexProcessScan, home: Path, thread: str) -> bool:
    """A standalone client resumes this thread or starts the hook itself."""
    homes, problems = scan.verified_homes
    if problems:
        return False

    standalone: list[int] = []
    unclaimed = 0
    for pid, arguments in scan.client_arguments.items():
        operation_deadline.check()
        if "--no-daemon" in arguments and homes.get(pid) == home:
            launch = _launch_argument(pid, arguments)
            if isinstance(launch, LaunchArgument) and launch.id == thread:
                return True
            standalone.append(pid)
            if not unclaimed and not isinstance(launch, LaunchArgument):
                unclaimed = pid
    if not standalone:
        return False
    budget = process_start.ProcessReadDeadline(worker_lifecycle.effective_deadline())
    chain = process_start.running_ancestor_starts(strict=True, budget=budget)
    for pid in standalone:
        if pid in chain:
            if chain[pid] != scan.starts[pid]:
                raise ValueError(f"process {pid}: ancestor generation changed")
            return True
    if unclaimed:
        raise ValueError(f"process {unclaimed}: standalone Codex client has no thread claim")
    return False


def _client_cwd(pid: int) -> str:
    if platform() == "darwin":
        folder = darwin_process_cwds([pid])[pid]
        if isinstance(folder, UnreadableCwd):
            raise ValueError(folder.detail)
        return folder
    return os.readlink(proc_root() / str(pid) / "cwd")


def _codex_arguments(pid: int) -> list[str]:
    if platform() == "darwin":
        process = next((process for process in darwin_processes() if process.pid == pid), None)
        if process is None or isinstance(process.arguments, UnreadableProcessArguments):
            return []
        return list(process.arguments.argv)
    return process_arguments(proc_root() / str(pid))


def _codex_launch_argument(pid: int) -> LaunchArgument | StartingCodexPane | CodexLaunchIdentityUnknown:
    """Classify the launch arguments without requiring a conversation identity."""
    return _launch_argument(pid, _codex_arguments(pid))


_CODEX_NONINTERACTIVE = {"exec", "e", "review", "login", "logout", "mcp", "mcp-server", "app-server",
                         "app", "completion", "sandbox", "debug", "apply", "a", "cloud", "features", "help"}


def _launch_argument(pid: int, arguments: list[str]) -> LaunchArgument | StartingCodexPane | CodexLaunchIdentityUnknown:
    unavailable = f"pid {pid}: Codex launch identity is unavailable"
    unknown = CodexLaunchIdentityUnknown(f"{unavailable}: arguments unreadable")
    if is_codex_process(arguments):
        options = iter(arguments[2:] if Path(arguments[0]).name in {"node", "nodejs"} else arguments[1:])
        fresh = True
        for argument in options:
            option, option_value = codex_option(argument, options)
            if option in _CODEX_VALUE_OPTIONS:
                if not option_value or option_value.startswith("-"):
                    fresh = False
                    unknown = CodexLaunchIdentityUnknown(f"{unavailable}: missing or invalid option value")
                if option in {"-c", "--config"} and "=" not in option_value:
                    fresh = False
                    unknown = CodexLaunchIdentityUnknown(f"{unavailable}: invalid configuration value")
            elif option == "--":
                return StartingCodexPane(pid) if fresh else unknown
            elif not option.startswith("-"):
                if option == "resume":
                    try:
                        return LaunchArgument(staff.native_id(next(options, "")))
                    except staff.StaffRefused:
                        return CodexLaunchIdentityUnknown(f"{unavailable}: bad resume id")
                if option == "fork":
                    return StartingCodexPane(pid)
                if option in _CODEX_NONINTERACTIVE:
                    return CodexLaunchIdentityUnknown(f"{unavailable}: unsupported subcommand")
                return StartingCodexPane(pid) if fresh else unknown
            elif option in {"--no-daemon", "--no-alt-screen", "--full-auto", "--search", "--oss",
                            "--dangerously-bypass-approvals-and-sandbox"}:
                continue
            else:
                fresh = False
                unknown = CodexLaunchIdentityUnknown(f"{unavailable}: unknown option")
        else:
            if fresh:
                return StartingCodexPane(pid)
    else:
        return CodexWrapperPending(unavailable)
    return unknown


def _client_home(environment: Mapping[str, str]) -> str:
    home = environment.get("HOME", "")
    return environment.get("CODEX_HOME") or (str(Path(home) / ".codex") if home else "")


def _daemon_client(arguments: list[str]) -> bool:
    if not is_codex_process(arguments) or "--no-daemon" in arguments:
        return False
    options = iter(arguments[2:] if Path(arguments[0]).name in {"node", "nodejs"} else arguments[1:])
    for argument in options:
        option, _ = codex_option(argument, options)
        if option == "--":
            break
        if not option.startswith("-"):
            return option not in _CODEX_NONINTERACTIVE
    return True


def _daemon_thread(home: Path, pid: int) -> codex_daemon.DaemonThread:
    from scripts.message import codex_daemon

    scan = _codex_scan.get() or codex_process_scan()
    by_home, problems = scan.client_claims
    clients = by_home.get(home, {})
    if problems:
        sessions = codex_daemon.DaemonUnreadable(", ".join(problems))
    else:
        if home not in scan.daemons:
            scan.daemons[home] = codex_daemon.loaded_sessions(home / "app-server-control/app-server-control.sock")
        sessions = scan.daemons[home]
    return codex_daemon.prove_thread(home, pid, clients, sessions, lambda: _client_cwd(pid))


def codex_launch_identity(pid: int, reported: str) -> LaunchArgument | PaneSessionReport | StartingCodexPane | CodexLaunchIdentityUnknown:
    """Distinguish a known identity, a fresh launch, and incomplete launch evidence."""
    launch = _codex_launch_argument(pid)
    if isinstance(launch, LaunchArgument):
        return PaneSessionReport(reported) if reported == launch.id else launch
    return PaneSessionReport(reported) if reported else launch


def codex_pane_process(pid: int, place: HerdrPlace) -> NativeAgentProcess:
    """Read the report owned by this pane's proved foreground Codex process."""
    client = HerdrReader(place.session)
    info = json_object(client.result("pane", "process-info", "--pane", place.pane).get("process_info"),
                       "Codex pane process info")
    owner = foreground_pane_owner(info)
    if isinstance(owner, ProvedCodexForeground) and owner.pid == pid:
        pane = client.pane_row(place.pane)
        if not isinstance(pane, NoPane):
            try:
                return read_foreground_pane_owner(owner, pane)
            except CodexPaneStarting:
                raise
            except HerdrFailure as error:
                if isinstance(error.__cause__, CodexSessionPending):
                    raise error.__cause__
                raise ValueError(str(error)) from error
    return native_process(pid, "codex", "")


type RuntimeIdentities = dict[tuple[int, str], str]


runtime_identities: ContextVar[RuntimeIdentities | None] = ContextVar("runtime_identities", default=None)


def _runtime_id(pid: int, started: str) -> str:
    identities = runtime_identities.get()
    if identities is None:
        return staff.runtime_id(pid)
    key = (pid, started)
    if key in identities:
        return identities[key]
    identity = staff.runtime_id(pid)
    if not identity or runtime_sessions.process_start(pid) != started:
        return ""
    identities[key] = identity
    return identity


def observed_process_placement(pid: int) -> ProcessPlacement:
    observed = pane_observations.get()
    if observed is None:
        return herdr_place_of(pid)
    place = observed.process_places.get(pid)
    if place is not None:
        return place
    if pid not in observed.pid_placements:
        observed.pid_placements[pid] = herdr_place_of(pid)
    return observed.pid_placements[pid]


def native_process(pid: int, kind: str, reported: str | PaneNotRead = PANE_NOT_READ) -> NativeAgentProcess:
    """Bind the current identity and account to one unchanged process."""
    if kind == "codex" and isinstance(reported, PaneNotRead):
        place = observed_process_placement(pid)
        if isinstance(place, HerdrPlace):
            return codex_pane_process(pid, place)
        if isinstance(place, UnprovedHerdrPlacement):
            raise ValueError(place.reason)
        reported = ""
    started = _process_birth(pid)
    try:
        environment = process_environment(pid)
    except (HerdrFailure, OSError, subprocess.SubprocessError) as error:
        if kind != "claude" or platform() != "darwin" or isinstance(error, (DarwinProcessGone, ProcessLookupError)):
            raise
        raise ClaudeEnvironmentUnavailable(pid, error) from error
    if kind == "codex":
        home = _client_home(environment)
        if home and _daemon_client(_codex_arguments(pid)):
            identity = _daemon_thread(Path(home), pid)
        else:
            identity = codex_launch_identity(pid, reported if isinstance(reported, str) else "")
    elif kind == "claude":
        try:
            current = _runtime_id(pid, started)
        except staff.StaffRefused as error:
            raise ValueError(f"pid {pid}: native registry identity is invalid") from error
        if not current:
            _check_native_generation(pid, started)
            if not (runtime_sessions.sessions_dir() / f"{pid}.json").exists():
                raise NativeRegistryMissing(pid)
            raise NativeRegistryUnavailable(f"pid {pid}: native registry identity is unavailable")
        identity = EnvironmentThread(current)
    else:
        raise ValueError(f"pid {pid}: unknown agent kind {kind}")
    _check_native_generation(pid, started)
    if isinstance(identity, StartingCodexPane):
        raise CodexPaneStarting(identity)
    if isinstance(identity, CodexWrapperPending):
        raise CodexSessionPending(identity.reason)
    if isinstance(identity, CodexLaunchIdentityUnknown):
        raise ValueError(identity.reason)
    return NativeAgentProcess(identity, started, environment)


def _check_native_generation(pid: int, started: str) -> None:
    if _process_birth(pid) != started:
        raise NativeRegistryChanging(f"pid {pid}: native process start changed")


class _ProcessEnvironmentDenied(PermissionError):
    """The Linux process environment cannot be read."""


def process_environment(pid: int) -> dict[str, str]:
    """Read a process even outside herdr; a failed observation remains an error."""
    if platform() == "darwin":
        return darwin_process_environment(pid)
    try:
        return read_process_environment(proc_root() / str(pid))
    except PermissionError as error:
        raise _ProcessEnvironmentDenied(error.errno, error.strerror, cast(object, error.filename)) from error


def process_arguments(process: Path) -> list[str]:
    return [value for value in process.joinpath("cmdline").read_bytes().decode(errors="replace").split("\0") if value]


def _reported_foreground_arguments(process: dict[str, object]) -> list[str]:
    arguments = process.get("argv")
    if not isinstance(arguments, list):
        return []
    return [json_text(value, "foreground process argument") for value in cast(list[object], arguments)]


@dataclass(frozen=True)
class MissingForegroundArguments:
    process: dict[str, object]
    proc_detail: str = ""

    def reason(self, message: str = "agent argv is unavailable") -> str:
        return f"{message}: {self.proc_detail}" if self.proc_detail else message


type _ForegroundArguments = list[str] | MissingForegroundArguments


type _ForegroundObservation = tuple[dict[str, object], _ForegroundArguments]


def foreground_arguments(process: dict[str, object]) -> _ForegroundArguments:
    """Read Linux arguments only if the process start stays the same."""
    if platform() != "linux":
        return _reported_foreground_arguments(process) or MissingForegroundArguments(process)
    try:
        pid = _foreground_pid(process)
    except HerdrFailure:
        return MissingForegroundArguments(process)
    try:
        root = proc_root()
        start = int(process_stat.process_fields(pid, root)[19])
        raw = (root / str(pid) / "cmdline").read_bytes()
        end = int(process_stat.process_fields(pid, root)[19])
    except OSError as error:
        name = errno.errorcode.get(error.errno or 0, "failed")
        return MissingForegroundArguments(process, f"/proc read {name}")
    except (ValueError, IndexError):
        return MissingForegroundArguments(process, "/proc start time is unavailable")
    if start != end:
        return MissingForegroundArguments(process, "/proc start time changed")
    fields = raw.removesuffix(b"\0").split(b"\0")
    if not fields[0]:
        return MissingForegroundArguments(process, "/proc cmdline is empty")
    return [os.fsdecode(field) for field in fields]


@final
class _DarwinProcessBSDInfo(ctypes.Structure):
    # Mac probe, 2026-11-03: PROC_PIDTBSDINFO returns 136 bytes.
    # The pid is at offset 12. Start seconds and microseconds are at offsets 120 and 128.
    # The spawned process matched ps lstart and the probe's wall-clock interval.
    _fields_ = [
        ("pbi_flags", ctypes.c_uint32), ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32), ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32), ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32), ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32), ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32), ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16), ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32), ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32), ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32), ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64), ("pbi_start_tvusec", ctypes.c_uint64),
    ]
    pbi_status: int = 0
    pbi_pid: int = 0
    pbi_ppid: int = 0
    pbi_pgid: int = 0
    e_tdev: int = 0
    pbi_start_tvsec: int = 0
    pbi_start_tvusec: int = 0


DARWIN_SZOMB = 5


def darwin_process_bsd_info(pid: int, *, include_zombies: bool = False) -> _DarwinProcessBSDInfo:
    library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    read = cast(Callable[[int, int, int, object, int], int], ctypes.CFUNCTYPE(
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
        ctypes.c_void_p, ctypes.c_int)(("proc_pidinfo", library)))
    info = _DarwinProcessBSDInfo()
    size = ctypes.sizeof(info)
    # A nonzero PROC_PIDTBSDINFO argument includes zombies.
    count = read(pid, 3, int(include_zombies), ctypes.byref(info), size)
    if count != size or info.pbi_pid != pid:
        raise HerdrFailure(f"process {pid}: libproc returned no process information")
    return info


@dataclass(frozen=True)
class ProcessReadDeadline:
    at: float

    def remaining(self) -> float:
        remaining = self.at - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired("process observation", 0)
        return remaining


def session_socket(name: str) -> Path:
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "herdr"
    session_directory = config if name == "default" else config / "sessions" / name
    return session_directory / "herdr.sock"


def session_socket_request(session: str, method: str, **params: object) -> dict[str, object]:
    """Send a socket request within the operation deadline and the transport limit."""
    with (operation_deadline.within(time.monotonic() + PROGRAM_TIMEOUT_SECONDS),
          socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream):
        address = str(session_socket(session))
        request = (json.dumps({"id": "herdr-tabs", "method": method, "params": params}) + "\n").encode()
        stream.settimeout(operation_deadline.remaining())
        stream.connect(address)
        stream.settimeout(operation_deadline.remaining())
        stream.sendall(request)
        reply = bytearray()
        while True:
            stream.settimeout(operation_deadline.remaining())
            chunk = stream.recv(65536)
            reply.extend(chunk)
            if not chunk or b"\n" in chunk:
                break
        operation_deadline.check()
    response = decode_object(reply.partition(b"\n")[0].decode(), f"herdr {method}")
    if "error" in response:
        error = json_object(response["error"], f"herdr {method} error")
        raise HerdrFailure(json_text(error.get("message"), "socket error"))
    return json_object(response.get("result"), f"herdr {method} result")


class DarwinProcessIdentity(NamedTuple):
    """Registry-compatible birth time and controlling-terminal presence (0 or 1)."""

    started: str
    terminal: int


def darwin_process_identity(pid: int) -> DarwinProcessIdentity:
    result = run_program([os.environ.get("HERDR_PS", "ps"), "-o", "lstart=,tty=", "-p", str(pid)],
                         timeout=5, environment={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    if result.returncode != 0 and not result.stdout.strip() and not result.stderr.strip():
        # ps prints nothing and fails only when no process has this pid.
        raise DarwinProcessGone(f"process {pid}: exited")
    require_success(result, f"process {pid} identity")
    fields = result.stdout.strip().rsplit(maxsplit=1)
    if len(fields) != 2 or not re.fullmatch(
            r"[A-Z][a-z]{2} [A-Z][a-z]{2} +[0-9]{1,2} [0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4}", fields[0]):
        raise HerdrFailure(f"process {pid}: cannot read start time and controlling terminal")
    return DarwinProcessIdentity(fields[0], 0 if fields[1] in {"??", "?", "-"} else 1)


def require_darwin_process_read(result: subprocess.CompletedProcess[str], pid: int, context: str) -> None:
    if result.returncode != 0 and not result.stdout and not result.stderr:
        try:
            os.kill(pid, 0)
        except ProcessLookupError as error:
            raise DarwinProcessGone(f"process {pid}: exited") from error
        except OSError:
            pass
    require_success(result, context)


def darwin_process_environment(pid: int, *, expected: Sequence[str] = ()) -> dict[str, str]:
    """Read only the environment following a stable, separately read argv."""
    ps = os.environ.get("HERDR_PS", "ps")
    command = run_program([ps, "-o", "command=", "-p", str(pid)], timeout=5)
    require_darwin_process_read(command, pid, f"process {pid} command")
    arguments = command.stdout.rstrip("\r\n").lstrip()
    if expected:
        observed = UserProcess(pid, 0, expected[0], UnparsedProcessArguments(arguments)).arguments
        if not isinstance(observed, ReadProcessArguments) or observed.argv != tuple(expected):
            raise HerdrFailure(f"process {pid}: arguments changed before the account read")
    if arguments.startswith("(") and arguments.endswith(")"):
        raise HerdrFailure(f"process {pid}: arguments are unreadable")
    expanded = run_program([ps, "eww", "-o", "command=", "-p", str(pid)], timeout=5)
    require_darwin_process_read(expanded, pid, f"process {pid} environment")
    confirmed = run_program([ps, "-o", "command=", "-p", str(pid)], timeout=5)
    require_darwin_process_read(confirmed, pid, f"process {pid} command confirmation")
    text = expanded.stdout.rstrip("\r\n").lstrip()
    if not arguments or confirmed.stdout != command.stdout or not text.startswith(arguments):
        raise HerdrFailure(f"process {pid}: environment does not follow stable command")
    environment_text = text[len(arguments):]
    if environment_text and not environment_text[0].isspace():
        raise HerdrFailure(f"process {pid}: environment does not follow command boundary")
    # ps cannot distinguish " KEY=" inside a value; splitting it errs toward refusing a server.
    entries = list(re.finditer(r"(?:^|\s)([A-Za-z_][A-Za-z0-9_]*)=", environment_text))
    return {entry[1]: environment_text[entry.end():entries[index + 1].start() if index + 1 < len(entries)
                                     else len(environment_text)].rstrip()
            for index, entry in enumerate(entries)}


@dataclass(frozen=True)
class _BoundUnixSocket:
    pid: int
    path: Path


def darwin_bound_sockets(*, timeout: float = 10.0) -> list[_BoundUnixSocket]:
    # Darwin lsof reports a bound Unix sun_path; unbound client endpoints have
    # arrow names. TCP state fields are not emitted for these Unix sockets.
    result = run_program([os.environ.get("HERDR_LSOF", "lsof"), "-n", "-P", "-a", "-U",
                          "-u", str(os.getuid()), "-F", "pfn"], timeout=timeout)
    # lsof exits 1 with no output when no files match.
    if result.returncode == 1 and not result.stdout and not result.stderr:
        return []
    require_success(result, "herdr listening sockets")
    sockets: list[_BoundUnixSocket] = []
    pid = 0
    path = ""
    for field in [*result.stdout.splitlines(), "f"]:
        if field.startswith(("p", "f")):
            if pid > 0 and path.startswith("/"):
                sockets.append(_BoundUnixSocket(pid, Path(path)))
            path = ""
        if field.startswith("p"):
            pid = int(field[1:]) if field[1:].isdecimal() else 0
        elif field.startswith("n"):
            path = field[1:]
    return sockets


class _PaneListStatus(Enum):
    READABLE = "readable"
    UNREADABLE = "unreadable"


class LivePanePlaces:
    """One server read, with retained shell identities for panes whose ids changed."""

    def __init__(self, session: str) -> None:
        self.session: str = session
        self.panes: dict[str, PaneIdentity] = {}
        self.pane_list_status: _PaneListStatus = _PaneListStatus.UNREADABLE
        try:
            self.panes = {pane["pane_id"]: pane for pane in HerdrReader(session).panes()}
        except (HerdrFailure, OSError, ValueError):
            pass
        else:
            self.pane_list_status = _PaneListStatus.READABLE
        self.shell_places: dict[int, HerdrPlace] = {}
        self.shells_read: bool = False
        self.shells_complete: bool = True

    def shells(self) -> dict[int, HerdrPlace]:
        if self.pane_list_status is _PaneListStatus.UNREADABLE:
            return {}
        if not self.shells_read:
            self.shells_read = True
            client = HerdrReader(self.session)
            observed = pane_observations.get()
            if (observed is not None and placement_pids.get() is not None
                    and worker_lifecycle.effective_deadline(math.inf) == math.inf):
                client.read_shell_process_batch(observed)
            for pane in self.panes:
                try:
                    info = json_object(client.result("pane", "process-info", "--pane", pane)
                                       .get("process_info"), "herdr pane process info")
                except HerdrFailure:
                    self.shells_complete = False
                    continue
                shell = info.get("shell_pid")
                if isinstance(shell, int) and not isinstance(shell, bool) and shell > 0:
                    self.shell_places[shell] = HerdrPlace(self.session, pane)
                else:
                    self.shells_complete = False
        return self.shell_places

    def place(self, pid: int, environment: dict[str, str], parent: Callable[[int], int]) -> HerdrPlace | NotInHerdr:
        launch_pane = environment.get("HERDR_PANE_ID", "")
        if not launch_pane or environment.get("TMUX_PANE"):
            return NotInHerdr()
        placement = self.process_placement(pid, launch_pane, parent)
        if isinstance(placement, UnprovedHerdrPlacement):
            return (HerdrPlace(self.session, launch_pane) if self.pane_list_status is _PaneListStatus.UNREADABLE
                    else NotInHerdr())
        return placement

    def process_placement(self, pid: int, launch_pane: str, parent: Callable[[int], int]) -> ProcessPlacement:
        if self.pane_list_status is _PaneListStatus.UNREADABLE:
            return UnprovedHerdrPlacement(f"cannot read panes for herdr session {self.session}")
        if launch_pane in self.panes:
            return HerdrPlace(self.session, self.panes[launch_pane]["pane_id"])
        shells = self.shells()
        seen: set[int] = set()
        while pid > 1 and pid not in seen:
            if pid in shells:
                return shells[pid]
            seen.add(pid)
            try:
                pid = parent(pid)
            except (OSError, ValueError, LookupError):
                return UnprovedHerdrPlacement(f"cannot read ancestry of process {pid}")
        if pid in seen or not self.shells_complete:
            return UnprovedHerdrPlacement(f"cannot establish pane ancestry in herdr session {self.session}")
        return NotInHerdr()


live_pane_reader: ContextVar[Callable[[str], LivePanePlaces]] = ContextVar(
    "herdr_live_pane_reader", default=LivePanePlaces)


@dataclass
class PanePlacementSnapshot:
    """Cache pane placement for one report."""

    parent: Callable[[str], LivePanePlaces]
    places: dict[str, LivePanePlaces] = field(default_factory=dict)

    def __call__(self, session: str) -> LivePanePlaces:
        if session not in self.places:
            self.places[session] = self.parent(session)
        return self.places[session]

    def clear(self) -> None:
        self.places.clear()
        if isinstance(self.parent, PanePlacementSnapshot):
            self.parent.clear()


@contextmanager
def pane_snapshot() -> Generator[Callable[[str], list[PaneIdentity]]]:
    """Share live panes and retained shells; yield the pane reader for report display."""
    reader = PanePlacementSnapshot(live_pane_reader.get())
    token = live_pane_reader.set(reader)
    try:
        yield lambda session: [pane.copy() for pane in reader(session).panes.values()]
    finally:
        live_pane_reader.reset(token)


def linux_process_parent(pid: int) -> int:
    """Read the parent pid from the Linux process root."""
    return _linux_process_state(pid).parent


def _linux_process_state(pid: int, *, fresh: bool = False) -> ForegroundProcessState:
    observed = None if fresh or process_action_at_read.get() else pane_observations.get()
    state = observed.linux_process_states.get(pid) if observed is not None else None
    if state is None:
        try:
            fields = linux_process_stat(pid)
            state = ForegroundProcessState(int(fields[1]), fields[0] == "Z")
        except (OSError, ValueError, IndexError) as error:
            state = UnreadableLinuxProcessState(error)
        if observed is not None:
            observed.linux_process_states[pid] = state
    if isinstance(state, UnreadableLinuxProcessState):
        raise state.error.with_traceback(None)
    return state


def linux_process_stat(pid: int) -> list[str]:
    fields = (proc_root() / str(pid) / "stat").read_text()
    return fields[fields.rindex(")") + 1:].split()


def herdr_place_of(pid: int) -> ProcessPlacement:
    """Read the placement of a process without dropping an unreadable result."""
    return process_placement(pid)


@pane_snapshot()
def process_placement(pid: int, *, environment: Mapping[str, str] | None = None) -> ProcessPlacement:
    """Distinguish verified placement, a non-pane process, and unreadable placement."""
    try:
        if environment is None:
            environment = process_environment(pid)
        if (not environment.get("HERDR_PANE_ID")) or environment.get("TMUX_PANE"):
            return _placement_in_session(pid, environment, "", linux_process_parent)
        if platform() == "darwin":
            processes = {process.pid: process for process in darwin_processes()}
            session = darwin_process_sessions(processes, darwin_bound_sockets()).get(pid)
            if session is not None:
                return _placement_in_session(pid, environment, session, lambda item: processes[item].parent)
        else:
            candidates = [path for path in proc_root().iterdir() if path.name.isdecimal()]
            session = process_sessions(candidates, live_server_processes(candidates)).get(pid)
            if session is not None:
                return _placement_in_session(pid, environment, session, linux_process_parent)
    except (HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
        return UnprovedHerdrPlacement(f"cannot read the placement of process {pid}")
    return UnprovedHerdrPlacement(f"cannot establish the herdr session of process {pid}")


@dataclass(frozen=True)
class HerdrProcessPlacements:
    """Placement evidence for processes associated with a Herdr server."""

    placements: dict[int, ProcessPlacement]
    scan_failures: tuple[str, ...] = ()

    def get(self, pid: int) -> ProcessPlacement | None:
        """Return cached evidence. A missing entry requires a PID read."""
        return self.placements.get(pid)


@pane_snapshot()
def herdr_places(pids: Set[int] | None = None, *, include_unplaced: bool = False) -> HerdrProcessPlacements:
    """Share one process scan and limit placement reads to the selected PIDs."""
    if pids is not None and not pids:
        return HerdrProcessPlacements({})
    failures: list[str] = []
    servers: dict[int, str] = {}
    placements: dict[int, ProcessPlacement] = {}
    environments: dict[int, dict[str, str]] = {}
    if pids is not None and include_unplaced:
        for pid in pids:
            try:
                environment = process_environment(pid)
            except (OSError, HerdrFailure, ValueError, subprocess.SubprocessError):
                continue
            if not environment.get("HERDR_PANE_ID") or environment.get("TMUX_PANE"):
                placements[pid] = _placement_in_session(pid, environment, "", linux_process_parent)
            else:
                environments[pid] = environment
        pids = pids - placements.keys()
        if not pids:
            return HerdrProcessPlacements(placements)
    try:
        if platform() == "darwin":
            processes = {process.pid: process for process in darwin_processes()}
            sessions = darwin_process_sessions(processes, darwin_bound_sockets(), failures=failures, pids=pids)

            def parent(pid: int) -> int:
                return processes[pid].parent
        else:
            candidates = [path for path in proc_root().iterdir() if path.name.isdecimal()]
            servers = live_server_processes(candidates, failures=failures)
            sessions = process_sessions(candidates, servers, failures=failures, pids=pids)
            parent = linux_process_parent
    except (OSError, HerdrFailure, ValueError, subprocess.SubprocessError) as error:
        return HerdrProcessPlacements(placements, (str(error),))
    for pid, session in sessions.items():
        if pid in servers or (pids is not None and pid not in pids):
            continue
        try:
            environment = environments.get(pid)
            if environment is None:
                environment = process_environment(pid)
        except (OSError, HerdrFailure, ValueError, subprocess.SubprocessError):
            placements[pid] = UnprovedHerdrPlacement(f"cannot read the placement of process {pid}")
            continue
        placements[pid] = _placement_in_session(pid, environment, session, parent)
    return HerdrProcessPlacements(placements, tuple(failures))


def _placement_in_session(pid: int, environment: Mapping[str, str], session: str,
                          parent: Callable[[int], int]) -> ProcessPlacement:
    if environment.get("TMUX_PANE"):
        return NotInHerdr()
    pane = environment.get("HERDR_PANE_ID", "")
    if pane:
        return live_pane_reader.get()(session).process_placement(pid, pane, parent)
    if any(environment.get(key) for key in ("HERDR_ENV", "HERDR_SESSION", "HERDR_SOCKET_PATH")):
        return UnprovedHerdrPlacement(f"process {pid} has herdr markers but no pane id")
    return NotInHerdr()


def live_server_processes(candidates: list[Path], *, failures: list[str] | None = None) -> dict[int, str]:
    """Identify servers by listening socket ownership, independent of argv."""
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "herdr"
    try:
        lines = proc_root().joinpath("net", "unix").read_text().splitlines()
    except OSError as error:
        if failures is not None:
            failures.append(f"cannot read herdr sockets: {error}")
        return {}
    listeners: dict[str, str] = {}
    for line in lines:
        fields = line.split(maxsplit=7)
        if len(fields) != 8 or fields[3] != "00010000":
            continue
        path = Path(fields[7])
        if path == config / "herdr.sock":
            listeners[fields[6]] = "default"
        elif path.name == "herdr.sock" and path.parent.parent == config / "sessions":
            listeners[fields[6]] = path.parent.name
    if not listeners:
        return {}
    holders: dict[str, set[int]] = {}
    uid = os.getuid()
    for process in candidates:
        try:
            if process.stat().st_uid != uid:
                continue
            with os.scandir(process / "fd") as descriptors:
                for descriptor in descriptors:
                    try:
                        link = os.readlink(descriptor.path)
                    except OSError:
                        continue
                    if link.startswith("socket:[") and link.endswith("]"):
                        inode = link[8:-1]
                        if inode in listeners:
                            holders.setdefault(inode, set()).add(int(process.name))
        except OSError:
            continue
    if failures is not None:
        failures.extend(f"cannot establish a socket owner for herdr session {session}"
                        for inode, session in listeners.items() if len(holders.get(inode, ())) != 1)
    return {next(iter(pids)): listeners[inode] for inode, pids in holders.items() if len(pids) == 1}


def systemd_cgroups(process: Path) -> list[tuple[str, Path]]:
    """Read systemd memberships; callers decide whether a read error is uncertainty."""
    lines = process.joinpath("cgroup").read_text().splitlines()
    groups: list[tuple[str, Path]] = []
    for line in lines:
        fields = line.split(":", 2)
        if len(fields) == 3 and fields[1] in ("", "name=systemd") and fields[2].startswith("/"):
            groups.append((fields[0], Path(fields[2])))
    return groups


def _systemd_cgroups(process: Path) -> list[tuple[str, Path]]:
    """Discovery outside a stop tolerates processes disappearing during a scan."""
    try:
        return systemd_cgroups(process)
    except OSError:
        return []


def _pane_shell_pids(session: str) -> list[int]:
    """Read the shell identities retained in the live server's PTY runtimes."""
    return list(live_pane_reader.get()(session).shells())


def pane_scopes(groups: list[tuple[str, Path]], slice_name: str) -> list[tuple[str, Path]]:
    """Return the populated pane scopes in the configured agent slice."""
    return [(hierarchy, scope) for hierarchy, path in groups
            for scope in (path, *path.parents) if scope.parent.name == slice_name]


def _add_scope_owners(owners: dict[tuple[str, Path], set[str]], pids: Sequence[int],
                      sessions: dict[int, str], slice_name: str) -> None:
    """Record the session of each matched process in its pane scope."""
    for pid in pids:
        for scope in pane_scopes(_systemd_cgroups(proc_root() / str(pid)), slice_name):
            owners.setdefault(scope, set()).add(sessions[pid])


@dataclass
class LinuxProcessScan:
    parents: dict[int, int] = field(default_factory=dict)
    terminals: dict[int, int | str] = field(default_factory=dict)
    starts: dict[int, str] = field(default_factory=dict)

    def read_parent(self, pid: int) -> int:
        fields = linux_process_stat(pid)
        parent = int(fields[1])
        self.parents[pid] = parent
        if len(fields) > 19 and fields[19].isdecimal():
            self.starts[pid] = fields[19]
        if len(fields) > 4 and re.fullmatch(r"-?[0-9]+", fields[4]):
            self.terminals[pid] = int(fields[4])
        return parent

    def check_start(self, pid: int) -> None:
        # Check again after the metadata reads: a reused PID or a new parent makes the evidence unknown.
        try:
            fields = linux_process_stat(pid)
            if pid in self.starts and fields[19] == self.starts[pid] and int(fields[1]) == self.parents.get(pid):
                return
        except (OSError, ValueError, IndexError):
            pass
        _ = self.parents.pop(pid, None)
        _ = self.terminals.pop(pid, None)


def process_sessions(candidates: list[Path], servers: dict[int, str], *,
                      failures: list[str] | None = None, scan: LinuxProcessScan | None = None,
                      pids: Set[int] | None = None) -> dict[int, str]:
    """Associate descendants and handoff survivors with socket-owned sessions."""
    if not servers:
        return {}
    read_slice = cache(agents_slice)
    unit_groups: dict[tuple[str, Path], str] = {}
    shared_groups: dict[tuple[str, Path], set[str]] = {}
    for pid, session in servers.items():
        try:
            unit = server_unit(session)
        except ValueError:
            continue
        for hierarchy, path in _systemd_cgroups(proc_root() / str(pid)):
            if unit in path.parts:
                root = Path(*path.parts[:path.parts.index(unit) + 1])
                unit_groups[hierarchy, root] = session
            else:
                shared_groups.setdefault((hierarchy, path), set()).add(session)
    children: dict[int, list[Path]] = {}
    present: set[int] = set()
    read_parent = linux_process_parent if scan is None else scan.read_parent
    for process in candidates:
        pid = int(process.name)
        try:
            parent = read_parent(pid)
            children.setdefault(parent, []).append(process)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, IndexError) as error:
            if failures is not None:
                failures.append(f"cannot read the parent of process {process.name}: {error}")
        if pids is not None and pid in pids:
            present.add(pid)
    descendants = [(process, session) for pid, session in servers.items() for process in children.get(pid, [])]
    sessions = dict(servers)
    while descendants:
        process, session = descendants.pop()
        pid = int(process.name)
        if pid in sessions:
            continue
        sessions[pid] = session
        descendants.extend((child, session) for child in children.get(pid, []))
    if (unit_groups or shared_groups) and (pids is None or not present <= sessions.keys()):
        # Handoff transfers PTYs without reparenting their processes to the
        # replacement. setsid leaves their dedicated service cgroup unchanged.
        shared_sessions: set[str] = set()
        # A pane shell in its own scope is not in the unit's cgroup. After a
        # handoff, its scope is the only membership that it keeps.
        loose: dict[int, list[tuple[str, Path]]] = {}
        for process in candidates:
            pid = int(process.name)
            if pid in sessions:
                continue
            try:
                if process.stat().st_uid != os.getuid():
                    continue
                groups = systemd_cgroups(process)
            except FileNotFoundError:
                present.discard(pid)
                continue
            except OSError:
                continue
            for hierarchy, path in groups:
                shared_sessions.update(shared_groups.get((hierarchy, path), set()))
                for ancestor in (path, *path.parents):
                    session = unit_groups.get((hierarchy, ancestor), "")
                    if session:
                        sessions[pid] = session
                        break
                if pid in sessions:
                    break
            if pid not in sessions and (scopes := pane_scopes(groups, read_slice())):
                loose[pid] = scopes
        if pids is not None and present <= sessions.keys():
            return {pid: sessions[pid] for pid in present if pid not in servers}
        # A pane scope holds one pane's processes, as the unit's cgroup held
        # them before. Only a scope that no matched process explains needs the
        # unit servers' pane shells.
        owners: dict[tuple[str, Path], set[str]] = {}
        if loose:
            _add_scope_owners(owners, [pid for pid in sessions if pid not in servers], sessions, read_slice())
            if any(not any(scope in owners for scope in scopes) for scopes in loose.values()):
                shared_sessions.update(unit_groups.values())
        walked = set(sessions)
        # Handoff retains child_pid in each imported PTY runtime. Unlike a
        # shared cgroup or HERDR_SESSION, this identifies the actual pane shell.
        for session in shared_sessions:
            for shell in _pane_shell_pids(session):
                descendants = [(proc_root() / str(shell), session)]
                while descendants:
                    process, owner = descendants.pop()
                    pid = int(process.name)
                    if pid in sessions:
                        continue
                    sessions[pid] = owner
                    descendants.extend((child, owner) for child in children.get(pid, []))
        if loose:
            _add_scope_owners(owners, [pid for pid in sessions if pid not in walked], sessions, read_slice())
            for pid, scopes in loose.items():
                found = {session for scope in scopes for session in owners.get(scope, set())}
                # A scope with two owners holds a server started inside a pane; it names neither.
                if pid not in sessions and len(found) == 1:
                    sessions[pid] = found.pop()
    return {pid: session for pid, session in sessions.items() if pid not in servers}


@dataclass(frozen=True)
class ReadProcessArguments:
    """The executable and parsed argument remainder from a readable command line."""

    argv: tuple[str, ...]


@dataclass(frozen=True)
class UnreadableProcessArguments:
    reason: str


@dataclass(frozen=True)
class UnparsedProcessArguments:
    """Retain a command line until the caller selects its process."""

    command: str


@dataclass(frozen=True)
class UserProcess:
    pid: int
    parent: int
    executable: str
    argument_state: UnparsedProcessArguments | ReadProcessArguments | UnreadableProcessArguments
    terminal: int | str | None = None
    started: str = ""

    @cached_property
    def arguments(self) -> ReadProcessArguments | UnreadableProcessArguments:
        if not isinstance(self.argument_state, UnparsedProcessArguments):
            return self.argument_state
        command = self.argument_state.command
        if command == self.executable or command.startswith(self.executable + " "):
            try:
                return ReadProcessArguments((self.executable, *shlex.split(command[len(self.executable):])))
            except ValueError:
                pass
        return UnreadableProcessArguments(f"process {self.pid}: arguments are unreadable or changed")


def darwin_processes(*, complete: bool = False, with_terminal: bool = False, with_start: bool = False,
                      timeout: float | ProcessReadDeadline = PROGRAM_TIMEOUT_SECONDS) -> list[UserProcess]:
    result = run_program([os.environ.get("HERDR_PS", "ps"), "-U", str(os.getuid()),
                          "-o", "pid=,ppid=,uid=,tdev=,comm=" if with_terminal else "pid=,ppid=,uid=,comm="],
                         timeout=timeout.remaining() if isinstance(timeout, ProcessReadDeadline) else timeout)
    require_success(result, "user processes")
    # Both fields can contain spaces. Separate batched columns retain an unambiguous
    # executable boundary and keep unreadable or changed argv as an explicit state.
    columns = "pid=,ppid=,lstart=,command=" if with_start else "pid=,command="
    command = [os.environ.get("HERDR_PS", "ps"), "-U", str(os.getuid()), "-o", columns]
    seconds = timeout.remaining() if isinstance(timeout, ProcessReadDeadline) else timeout
    command_result = (run_program(command, timeout=seconds, environment={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
                      if with_start else run_program(command, timeout=seconds))
    require_success(command_result, "user process arguments")
    commands: dict[int, str] = {}
    starts: dict[int, str] = {}
    for line in command_result.stdout.splitlines():
        if with_start:
            operation_deadline.check()
        fields = line.split(maxsplit=1)
        if len(fields) == 2 and fields[0].isdecimal():
            pid = int(fields[0])
            if with_start:
                match = re.fullmatch(
                    r"(\d+) +([A-Z][a-z]{2} [A-Z][a-z]{2} +[0-9]{1,2} \d\d:\d\d:\d\d \d{4}) +(.+)", fields[1])
                if not match:
                    raise HerdrFailure(f"process {pid}: unreadable start or command")
                parent, started, arguments = match.groups()
                if int(parent) == os.getpid() and arguments == " ".join(command):
                    continue
                starts[pid], commands[pid] = started, arguments
            else:
                commands[pid] = fields[1]
        elif complete and line.strip():
            raise HerdrFailure("user process arguments are incomplete")
    processes: list[UserProcess] = []
    last = 4 if with_terminal else 3
    for line in result.stdout.splitlines():
        if with_start:
            operation_deadline.check()
        fields = line.split(maxsplit=last)
        if len(fields) != last + 1 or not all(field.isdecimal() for field in fields[:3]):
            if complete and line.strip():
                raise HerdrFailure("user process descendants are incomplete")
            continue
        pid, parent, uid = map(int, fields[:3])
        if uid != os.getuid() or pid <= 0:
            continue
        executable = fields[last].rstrip()
        # Each listing can include its own short-lived ps child.
        if with_start and parent == os.getpid() and Path(executable).name == Path(command[0]).name:
            continue
        terminal: int | str | None = None
        if with_terminal:
            if fields[3] == "??":
                terminal = 0
            elif re.fullmatch(r"[0-9]+/[0-9]+", fields[3]):
                terminal = fields[3]
        if pid not in commands:
            try:
                current = run_program([os.environ.get("HERDR_PS", "ps"), "-o", "command=", "-p", str(pid)],
                                      timeout=timeout.remaining() if isinstance(timeout, ProcessReadDeadline) else timeout)
                require_darwin_process_read(current, pid, f"process {pid} command")
            except DarwinProcessGone:
                if with_start and Path(executable).name in {"codex", "node", "nodejs"}:
                    raise
                continue
            except subprocess.TimeoutExpired:
                if complete or isinstance(timeout, ProcessReadDeadline):
                    raise
                continue
            except HerdrFailure:
                pass
        processes.append(UserProcess(pid, parent, executable, UnparsedProcessArguments(commands.get(pid, "")),
                                      terminal, starts.get(pid, "")))
    if complete:
        listed = {process.pid for process in processes}
        if listed - commands.keys():
            raise HerdrFailure("user process descendants changed or are incomplete")
        for pid in commands.keys() - listed:
            # Only the second listing saw this process. Reject possible clients and unreadable commands.
            command_text = commands[pid]
            if (not with_start or not command_text.strip()
                    or re.search(r"(?:^|/|\()codex(?:\.js)?(?:\)|\s|$)", command_text)
                    or _client_arguments(command_text.split())):
                raise HerdrFailure("user process descendants changed or are incomplete")
    return processes


def darwin_process_sessions(by_pid: dict[int, UserProcess], listeners: list[_BoundUnixSocket], *,
                             failures: list[str] | None = None, pids: Set[int] | None = None) -> dict[int, str]:
    config = session_socket("default").parent
    holders: dict[str, set[int]] = {}
    for listener in listeners:
        if listener.path == config / "herdr.sock":
            session = "default"
        elif listener.path.name == "herdr.sock" and listener.path.parent.parent == config / "sessions":
            session = listener.path.parent.name
        else:
            continue
        holders.setdefault(session, set()).add(listener.pid)
    if failures is not None:
        failures.extend(f"cannot establish a socket owner for herdr session {session}"
                        for session, pids in holders.items() if len(pids) > 1)
    servers = {pid: session for session, pids in holders.items() if len(pids) == 1
               for pid in pids if pid in by_pid}
    children: dict[int, list[int]] = {}
    for process in by_pid.values():
        children.setdefault(process.parent, []).append(process.pid)
    sessions: dict[int, str] = {}

    def add_descendants(pending: list[int], session: str) -> None:
        while pending:
            pid = pending.pop()
            if pid in sessions or pid not in by_pid or pid in servers:
                continue
            sessions[pid] = session
            pending.extend(children.get(pid, []))

    for server, session in servers.items():
        pending = list(children.get(server, []))
        if pids is None:
            pending.extend(_pane_shell_pids(session))
        add_descendants(pending, session)
    if pids is not None:
        # A live handoff preserves pane shell PIDs after reparenting.
        present = pids & by_pid.keys()
        for session in servers.values():
            if present <= sessions.keys():
                break
            add_descendants(_pane_shell_pids(session), session)
    return sessions


process_action_at_read: ContextVar[bool] = ContextVar("herdr_process_action", default=False)
