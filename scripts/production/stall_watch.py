#!/usr/bin/env python3
"""Bump idle unit directors and notify their showrunners once per stretch.

Watch unit and showrunner panes for permission prompts.
Notify the parent showrunner after prompt_alert_seconds.
Send a phone alert after the grace period and open an RCA case.
Retire the alert when the prompt ends. Staff ids identify files and alert keys.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import fcntl
import hashlib
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as clock
from enum import Enum
from itertools import takewhile
from pathlib import Path
from socket import gethostname
from textwrap import dedent
from typing import TYPE_CHECKING, NamedTuple, NotRequired, TypedDict, cast
from zoneinfo import ZoneInfo
from uuid import uuid4


from scripts.agents import detached_runs, remote
from scripts.agents.staff_record import OWNER_MACHINE
from scripts.alerts import switch
from scripts.build_targets.target_config import pinned_target_names
from scripts.build_targets.targets import (
    ConfigError, Held, LocalTarget, StateUnreadable, local_hold_states, read_targets, ssh_target_state,
)
from scripts.copies import shell_syntax
from scripts.lib import conf as tunables
from scripts.lib import operation_deadline
from scripts.message import session_send
from scripts.message.send_result import ConfirmedSendOutcome, handoff_wait, repeat_guard_held, send_outcome
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.process_failure import failure_detail
from scripts.lib.process_group import send_process_group
from scripts.lib.user_zone import user_zone

from scripts.production import duty_alert, showrunners, staff, session_staff
from scripts.production import checkpoint_store, stranded_checkpoints, unit_lookup
from scripts.production.delegate import DELEGATE_ASK_RULES, DELEGATE_PREFIXES, ask_prefixes, ask_rules
from scripts.production.development_roles import is_test_kind
from scripts.production.production_doc import Refusal as ProductionRefusal, read_production
from scripts.production.session_pane import HerdrFailure, agent_status, read_place
from scripts.production.stall_watch_config import PROMPT_ALERT_SOURCE, finite_timestamp, stall_watch_state_dir
from scripts.production.stall_watch_config import watch_config as watch_config
from scripts.whoami import account, usage_store
from scripts.worktree.worktree_records import resolve_saved_path

from scripts.hooks import context_usage  # noqa: E402
from scripts.notify import push_texts  # noqa: E402
from scripts.message import rca  # noqa: E402
from scripts.lib.transcripts import TranscriptEntry as TranscriptEntry  # noqa: E402
from scripts.lib.transcripts import blocks_of, claude_helper_transcripts, transcript_entry, transcript_fields  # noqa: E402
from scripts.message import sessions  # noqa: E402

from scripts.herdr import pane_reader, herdr, worker_panes  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Iterator

STATE_DIR = stall_watch_state_dir()
PROJECTS_DIR = Path(os.environ.get("STALL_WATCH_PROJECTS_DIR") or Path.home() / ".claude/projects")
SESSIONS = Path(os.environ.get("STALL_WATCH_SESSIONS") or Path(__file__).resolve().parent.parent / "message/sessions.py")
SEND = session_send.sender_override("STALL_WATCH_SEND")
PS = os.environ.get("STALL_WATCH_PS") or "ps"
WAITING_KINDS = ("done", "blocked", "gate", "decision")
COMPACTION_WAKE_KIND = "blocked"
HOLDING_KIND = "holding"
BUILD_HOLD_WAIT = re.compile(
    r"\bwait(?:s|ing)?\s+(?:for|on)\s+(?:\w+(?:[.-]\w+)*\s+){0,3}"
    + r"hold\s+(?:releases?|ends|to\s+(?:end|lift))\b",
    re.IGNORECASE,
)
TURN_END = re.compile(rf"^\s*(?:[●⏺]\s+)?(?P<status>(?:— )?(?P<kind>{'|'.join((*WAITING_KINDS, HOLDING_KIND))}):.*)$",
                      re.MULTILINE)
# A time a holding line names: a date, with or without its year, is optional, and UTC or GMT marks a time
# not in the production's zone.
HOLD_TIME = re.compile(r"\b(?:(?:(?P<year>\d{4})-)?(?P<month>\d{2})-(?P<day>\d{2})[ T])?"
                       + r"(?P<hour>\d{1,2}):(?P<minute>\d{2})\b(?:\s+(?P<utc>UTC|GMT)\b)?")
WORK = {"zsh", "bash", "sh", "review.sh", "verify.sh"}
BLOCKED = herdr.AgentStatus.BLOCKED
# herdr states of a session that is not in a turn.
AT_REST = (herdr.AgentStatus.IDLE, herdr.AgentStatus.DONE)
PROMPT_TEXT_ID = "stall_watch.permission_prompt"
TOP_PRIORITY_PREFIXES = ask_prefixes("the_list.py", "top-priority", "--id")
TOP_PRIORITY_ASK_RULES = ask_rules(TOP_PRIORITY_PREFIXES)
ENV_COMMANDS = ("env", "/bin/env", "/usr/bin/env")
ENV_DIRECTORY = ("-C", "--chdir")
SHELL_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
TOP_PRIORITY_RULE_REASON = re.compile(
    r"Rule (?P<rule>Bash\(.*\)) from (?:user settings|shared project settings|project local settings) "
    + r"(?:overrides auto mode\.|says to ask\.)(?: /permissions to (?:let auto mode decide|update rules))?"
)
TOP_PRIORITY_TEXT_ID = "stall_watch.top_priority_refused"
TOP_PRIORITY_REFUSAL = (
    "stall-watch refused your top priority change ({command}). An agent can change a top priority item only "
    "while nate is present to answer the permission prompt. Do not run it again by yourself. "
    "Run it again only on the order of nate, when he is present. Go on with your other work."
)
DELEGATE_TEXT_ID = "stall_watch.delegate_refused"
DELEGATE_REFUSAL = (
    "stall-watch refused your delegate call to {target} ({command}). nate did not answer the permission prompt. "
    "Do not run it again by yourself. Run it again only when nate asks again. "
    "Go on with your other work."
)
# The Permission prompt and Idle director rows on the Alerts page (scripts/alerts/registry.py).
PROMPT_ALERT = 37
IDLE_ALERT = 38
# The prompt alert's sender, which its retire names too.
SENDER = PROMPT_ALERT_SOURCE
# The question of a Claude Code permission prompt: "Do you want to make this edit to panes.py?"
PROMPT_QUESTION = re.compile(r"Do you want to (?P<ask>[^?\n]{1,160})\?")
# The first answer under the question, with the cursor mark when it is selected: "❯ 1. Yes".
PROMPT_OPTION = re.compile(r"^❯?\s*1\.\s*Yes\b")
PROMPT_NO = re.compile(r"^❯?\s*\d+\.\s*No\b")
CODEX_PERMISSION_QUESTION = re.compile(
    r"Would you like to (?:run the following command|make the following edits|grant these permissions"
    + r"|send input to (?:the existing terminal|terminal .+))\?"
    + r'|Do you want to approve network access to ".+"\?'
)
CODEX_PROMPT_YES = re.compile(r"\bYes, (?:proceed|just this once|and allow|grant)\b")
CODEX_PROMPT_NO = re.compile(r"\bNo, (?:continue without|and tell Codex|and block this host)\b")
PERMISSION_OPTION = re.compile(r"^\s*[❯›]?\s*\d+\.\s+(?=\S)")
# The last line of a dialog: key hints split at "·", such as "tab to amend · esc to cancel".
# The order, the capitals and the other hints change between versions. A narrow pane cuts a hint: "tab t…".
FOOTER_HINT = re.compile(r"(?:Press )?\S+(?: \S)? (?:to|for) \S.*|\S.*…", re.IGNORECASE)
FOOTER_CANCEL = re.compile(
    r"\[Esc\] Cancel|Esc to cancel|(?:Press )?Enter to (?:confirm|select)(?: or Esc to cancel)?", re.IGNORECASE)
CREDENTIAL_PROMPT = re.compile(
    r"(?:\[sudo\]\s*)?(?:(?:[^\s:]+['’]s\s+)?(?:password|passphrase)|(?:github |api |access |auth )?token)"
    + r"(?:\s+for\s+[^\n:]+)?\s*:\s*.*"
    + r"|(?:please\s+)?(?:enter|paste|provide|type)\s+(?:(?:a|an|the|your|github|api|access|auth)\s+)*"
    + r"(?:password|passphrase|token)(?:\s+(?:for|to)\s+[^\n:]+)?\s*(?:[:?]\s*.*|[*•]*)",
    re.IGNORECASE,
)
PROMPT_REFUSED_TEXT = "stall-watch refused an unanswered permission prompt. Continue with your other work."
# "make this edit to panes.py" reads as "edit panes.py".
EDIT_ASK = re.compile(r"make (?:this|these) edits? to (?P<file>.+)")
BASH_PROMPT_TITLE = "Bash command"
BASH_PROMPT_QUESTION = "Do you want to proceed?"
FITTED_BASH_TITLES = ("Run command", "Run command · unsandboxed")
BASH_PROMPT_TITLES = (BASH_PROMPT_TITLE, "Bash command (unsandboxed)", *FITTED_BASH_TITLES)
# Claude Code 2.1.357 shows the command between two dotted rules, with a bar before each row.
COMMAND_RULE = re.compile(r"\s*╌{3,}\s*")
COMMAND_ROW = re.compile(r"\s*[│┃](?: (?P<text>.*))?")
FITTED_BASH_FRAME = re.compile(r"^\s*[│┃] ?(.*?) *[│┃]\s*$")
# Claude Code's auto-mode banner on a prompt it denies by itself when a countdown ends, so no one has to answer:
# "⚠ Claude Code will automatically deny this request in 0:41, to avoid blocking progress on an unattended session."
AUTO_DENY_BANNER = re.compile(r"^⚠\ufe0f? Claude Code will automatically (?:deny|block) this request in \d+:\d{2}\b")
AUTO_DENY_BANNER_TAILS = (
    ", to avoid blocking progress on an unattended session.",
    ", to avoid holding up an unattended session",
)
# A permission prompt fits in the pane's bottom 40 lines.
PROMPT_LINES = 40
# A request that reads "{unit} asks to go on with its work" when neither the transcript nor the screen names one.
UNKNOWN_REQUEST = "go on with its work"
# A Bash request shows its command cut to 89 characters and "…", as send.py and rca.py cut a refused command.
COMMAND_LENGTH = 90
# The longest part of an unknown last line that a skip reason names.
UNREAD_LINE_LENGTH = 120
# notifier.sh copies each output line with this mark to the instance's fire.log.
FIRE_LOG_MARK = "fire-log: "
UNREAD_LAST_LINE = "the last line of the prompt is unknown"
ESCAPE_ALREADY_SENT = "Escape already sent"
REFUSAL_ALREADY_RECORDED = "refusal already recorded"
FRAME = " \t│┃|╭╮╰╯─"
# The last line of a Claude pane can be a border that holds the name of the session: "──────── unit-one ─".
NAMED_BORDER = re.compile(r"\s*─{3,} [^─]*[^─\s] ─\s*")
# Claude Code's warning under a command that reaches a path outside the session's folders:
# "<path>, which is outside the allowed working directories".
OUTSIDE_WARNING = ", which is outside the allowed working directories"
OUTSIDE_TARGET = re.compile(r"(\S+)" + re.escape(OUTSIDE_WARNING))
# A path with a folder, shown on the phone by its file name: "/tmp/claude/saved.txt" reads as "saved.txt".
LONG_PATH = re.compile(r"(?<![\w.~/])(?:~|\.{1,2})?/[^\s,;:'\"()]*")
# The first line of a Bash prompt's description is a sentence: "Read lines 5 to the end of a saved output".
SENTENCE_START = re.compile(r"[A-Z][a-z]+ ")
# Claude Code describes a command that has no description with this text.
DEFAULT_DESCRIPTION = re.compile(r"run shell command\.?", re.IGNORECASE)
# A wrapped description goes on in lowercase words, with none of a command's shell characters.
SENTENCE_REST = re.compile(r"[a-z0-9][^|;&<>$'\"=/`]*")
COMMAND_BREAK = re.compile(r"\n|;|&&|\|\||\|")
# What a command does to the file outside the session's folders; any other program is "use".
OUTSIDE_VERBS = {"rm": "delete", "cp": "copy", "mv": "move"}
# Claude Code keeps a large tool output in the session's tool-results folder.
SAVED_OUTPUT_FOLDER = "tool-results"
# A file tool's request: its verb and the input that names its file.
FILE_TOOLS = {"Edit": ("edit", "file_path"), "MultiEdit": ("edit", "file_path"),
              "NotebookEdit": ("edit", "notebook_path"), "Write": ("write", "file_path")}


class Process(NamedTuple):
    pid: int
    parent: int
    command: str


class Stretch(TypedDict):
    pane_hash: str
    since: float
    bump_sent: bool
    tell_sent: bool
    reported_status: str
    login_since: NotRequired[float]
    login_pid: NotRequired[int]


class PaneInspection(NamedTuple):
    production_name: str
    configured: showrunners.Showrunner
    zone: ZoneInfo
    peers: tuple[str, ...]
    name: str
    unit: unit_lookup.LabeledSession
    agent: unit_lookup.LiveClaude | unit_lookup.ClaudeNotRunning | LiveCodexInspection
    row: staff.StaffRow


class LiveCodexInspection(NamedTuple):
    name: str
    session_id: str
    pid: int


class PromptInspection(NamedTuple):
    row: staff.StaffRow
    place: unit_lookup.Place
    # The live Claude process, or 0 when the session runs another agent.
    pid: int
    claude: bool = True


class PaneWorkersUnread(NamedTuple):
    """The cycle has not needed worker activity yet."""


class BusyPaneWorkerParents(NamedTuple):
    """The directors with busy pane workers in this cycle."""

    ids: frozenset[staff.StaffId]


class NextDialog(TypedDict):
    screen: str
    created: float
    since: float


class PromptWait(TypedDict):
    session_id: str
    created: float
    key: str
    since: float
    alerted: bool
    # The pending tool call the prompt holds, or empty when the transcript names none.
    tool: str
    # The prompt is gone after its alert went out: the alert is retired before the unit gets a new one.
    retiring: bool
    screen: NotRequired[str]
    next_dialog: NotRequired[NextDialog]
    escaped: NotRequired[bool]
    last_skip: NotRequired[str]
    last_skip_at: NotRequired[float]
    last_screen: NotRequired[str]
    # The first failed refusal of a producer or worker question.
    refusal_failed_at: NotRequired[float]
    # Successful owner delivery stops repeats; escalation uses the prompt start.
    told: NotRequired[float]
    # Delivered alert whose case must still open, even after the prompt and alert are gone.
    case_pending: NotRequired[rca.Report]


class Delivery(NamedTuple):
    state_path: Path
    kind: str
    command: list[str]
    # The prompt alert's facts: once the alert is sent, rca.py opens a case to fix why the prompt came up.
    report: rca.Report | None = None


class PromptCancellation(NamedTuple):
    request: Path
    session_id: str
    at: float


class CancellationBatch(NamedTuple):
    deliveries: list[Delivery]
    requests: list[PromptCancellation]


class CurrentPrompt(NamedTuple):
    value: PromptWait


class LegacyPrompt(NamedTuple):
    value: PromptWait


class InvalidPrompt(NamedTuple):
    reason: str
    key: str
    # Unreadable content might be a current record on the next pass.
    unreadable: bool


class MissingPrompt(NamedTuple):
    pass


# A pass is single-threaded; every consumer shares its diagnostic ledger.
PROMPT_WARNINGS: set[Path] = set()


def prompt_warning(path: Path, reason: str) -> None:
    if path not in PROMPT_WARNINGS:
        PROMPT_WARNINGS.add(path)
        print(f"stall-watch: prompt {path}: {reason}", file=sys.stderr)


class SessionLoginLifetime(TypedDict):
    sessionId: str
    startedAt: int


class PendingTool(NamedTuple):
    """A tool call in the session's transcript with no result yet, and the time the session made it."""
    id: str
    name: str
    input: dict[str, object]
    started: float
    transcript: Path | None = None
    approval_id: str = ""

    @property
    def prompt_id(self) -> str:
        return self.approval_id or self.id


class PermissionRead(NamedTuple):
    """The dialog's text, or why a dialog that shows its question and its Yes option cannot be read."""
    screen: tuple[str, ...]
    unread: str = ""


class DialogProof(TypedDict):
    mux: str
    pane: str
    screen: str


class TopPriorityAttempt(TypedDict):
    session: str
    agent: str
    tool: str
    command: str
    transcript: str
    refused: bool
    result_seen: bool
    caller_sent: bool
    push_sent: bool
    delegate_to: NotRequired[str]
    escaped: bool
    dialog: NotRequired[DialogProof]
    unanswered: NotRequired[bool]
    # The last reason in fire.log. A reason that is not logged changes only last_skip.
    last_logged: NotRequired[str]
    last_skip: NotRequired[str]
    last_skip_at: NotRequired[float]
    last_screen: NotRequired[str]


class TopPriorityResult(Enum):
    REFUSED = "refused"
    UNANSWERED = "unanswered"
    CLASSIFIER = "classifier"
    OTHER = "other"


class ProcessRows(list[Process]):
    """A successful process snapshot, including a proven empty snapshot."""


class ProcessSnapshotFailure(NamedTuple):
    reason: str


class CommandFailure(NamedTuple):
    reason: str


def finish_process(process: subprocess.Popen[str], work_deadline: float,
                   cleanup_deadline: float) -> subprocess.CompletedProcess[str] | CommandFailure:
    """Bound both pipe reads and reaping; kill only the group this watcher started."""
    try:
        out, err = process.communicate(timeout=max(0, work_deadline - time.monotonic()))
        return subprocess.CompletedProcess(process.args, process.returncode, out, err)
    except subprocess.TimeoutExpired:
        try:
            send_process_group(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            _ = process.communicate(timeout=max(0, cleanup_deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            # An inherited pipe must never turn cleanup into an unbounded read.
            for pipe in (process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()
            try:
                _ = process.wait(timeout=max(0, cleanup_deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
        return CommandFailure("timeout")


def processes(*, deadline: float, limits: SenderLimits | None = None) -> ProcessRows | ProcessSnapshotFailure:
    """Unknown liveness is a failure, never an empty process table."""
    try:
        cleanup = (sender_configuration().limits if limits is None else limits).cleanup_seconds
        process = subprocess.Popen([PS, "-eo", "pid=,ppid=,args="], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, start_new_session=True)
        result = finish_process(process, deadline - cleanup, deadline)
    except (OSError, ValueError) as error:
        return ProcessSnapshotFailure(str(error))
    if isinstance(result, CommandFailure):
        return ProcessSnapshotFailure(result.reason)
    if result.returncode != 0:
        return ProcessSnapshotFailure(f"ps exited {result.returncode}: {failure_detail(result)}")
    rows = ProcessRows()
    for line in result.stdout.splitlines():
        match = re.match(r"\s*(\d+)\s+(\d+)\s+(.*)", line)
        if match:
            rows.append(Process(int(match.group(1)), int(match.group(2)), match.group(3)))
    return rows


def descendants(root: int, rows: list[Process]) -> list[Process]:
    """Read each descendant PID once, even when the snapshot has a cycle."""
    children: dict[int, list[Process]] = {}
    for row in rows:
        children.setdefault(row.parent, []).append(row)
    found: list[Process] = []
    queue = [root]
    visited = {root}
    for parent in queue:
        for child in children.get(parent, []):
            if child.pid in visited:
                continue
            visited.add(child.pid)
            found.append(child)
            queue.append(child.pid)
    return found


def process_session(pid: int) -> str:
    """Read the native session identity inherited by a process."""
    if sys.platform == "darwin":
        # The Mac has no /proc; herdr reads the environment from ps.
        try:
            values = pane_reader.darwin_process_environment(pid)
        except (HerdrFailure, subprocess.SubprocessError, OSError):
            return ""
    else:
        try:
            environment = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        except OSError:
            return ""
        values = dict(item.decode(errors="replace").split("=", 1) for item in environment
                      if item.startswith((b"CODEX_THREAD_ID=", b"CLAUDE_CODE_SESSION_ID=")))
    return values.get("CODEX_THREAD_ID", "") or values.get("CLAUDE_CODE_SESSION_ID", "")


def work_running(pid: int, rows: list[Process], session_id: str = "") -> bool:
    """Find work through descendants or a shared native session identity."""
    for row in descendants(pid, rows):
        if row.command.endswith(" <defunct>"):
            continue
        word = row.command.split(" ", 1)[0]
        if Path(word).name in WORK:
            return True
    if not session_id:
        return False
    parents = {row.pid: row.parent for row in rows}
    ancestors: set[int] = set()
    current = pid
    while current in parents and current not in ancestors:
        ancestors.add(current)
        current = parents[current]
    helpers = {row.pid for row in rows if row.parent == pid}
    helpers.update(child.pid for helper in tuple(helpers) for child in descendants(helper, rows))
    for row in rows:
        if row.pid in ancestors or row.pid in helpers or row.command.endswith(" <defunct>"):
            continue
        if process_session(row.pid) == session_id:
            return True
    return False


def read_busy_pane_worker_parents(parents: tuple[staff.StaffRow, ...], record: staff.StaffSnapshot) -> BusyPaneWorkerParents:
    """Read worker activity for all directors once per cycle."""
    if not any(record.find(kind="worker", parent=parent.id) for parent in parents):
        return BusyPaneWorkerParents(frozenset())
    try:
        observations = worker_panes.observe_parents(parents, record)
    except (OSError, ValueError, HerdrFailure, subprocess.SubprocessError) as error:
        print(f"stall-watch: pane workers: {' '.join(str(error).splitlines())}", file=sys.stderr)
        return BusyPaneWorkerParents(frozenset())
    return BusyPaneWorkerParents(frozenset(
        parent for parent, workers in observations.items()
        if any(worker_panes.worker_state(observed) == "busy" for observed in workers)))


def has_live_detached_run(parent: staff.StaffRow, run: unit_lookup.HeldRun,
                          record: staff.StaffSnapshot) -> bool:
    """Check detached work for the director and its workers in the unfinished run."""
    owners = (parent, *record.find(kind="worker", parent=parent.id))
    directory = run.folder / detached_runs.DETACHED_RUNS_DIR
    try:
        return bool(detached_runs.live_runs_for_owners(
            directory, frozenset(owner.name for owner in owners), frozenset(owner.id for owner in owners)))
    except (OSError, ValueError) as error:
        print(f"stall-watch: detached runs: {parent.name}: {' '.join(str(error).splitlines())}", file=sys.stderr)
    return False


def latest_transcript_activity(session_id: str) -> float:
    latest = 0.0
    for transcript in PROJECTS_DIR.glob(f"*/{session_id}.jsonl"):
        latest = max(latest, transcript.stat().st_mtime)
    for directory in PROJECTS_DIR.glob(f"*/{session_id}/subagents"):
        for path in directory.rglob("*"):
            if path.is_file():
                latest = max(latest, path.stat().st_mtime)
    return latest


class LoginVerdict(Enum):
    """The current login evidence can establish a limit, clear it, or remain unknown."""

    LIMITED = "limited"
    CLEAR = "clear"
    UNKNOWN = "unknown"


def login_limited(pid: int, session_id: str, pattern: re.Pattern[str]) -> LoginVerdict:
    """Use the current process's latest assistant error, independent of pane scrollback."""
    try:
        transcript = sessions.latest_transcript(session_id, PROJECTS_DIR)
        if transcript is None:
            return LoginVerdict.CLEAR
        for line in lines_from_end(transcript):
            if b'"assistant"' not in line:
                continue
            entry = transcript_entry(line)
            if entry.get("type") != "assistant":
                continue
            text = "\n".join(block.get("text", "") for block in blocks_of(entry) if block.get("type") == "text")
            if not entry.get("isApiErrorMessage") or not pattern.search(text):
                return LoginVerdict.CLEAR
            try:
                failed_at = datetime.fromisoformat(entry.get("timestamp", "")).timestamp()
            except (ValueError, KeyError, OverflowError):
                return LoginVerdict.LIMITED
            break
        else:
            return LoginVerdict.CLEAR
    except OSError:
        return LoginVerdict.UNKNOWN
    started = claude_started(pid, session_id)
    if started is not None and started > failed_at:
        return LoginVerdict.CLEAR
    try:
        folder = account.process_config_dir(pid)
        if not isinstance(folder, account.ConfiguredClaudeFolder):
            return LoginVerdict.LIMITED
        stored = usage_store.load()
        login = stored.directory_logins[usage_store.directory_key("Claude", str(folder.path))]
        usage = stored[login]
        if "weekly" not in usage:
            return LoginVerdict.LIMITED
        read_at = datetime.fromisoformat(usage["weekly"]["at"])
        return (LoginVerdict.CLEAR if read_at.tzinfo is not None and read_at.timestamp() > failed_at
                else LoginVerdict.LIMITED)
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return LoginVerdict.LIMITED


def context_near_compaction(session_id: str, pid: int) -> bool:
    """Wake at the context hook's shared handoff threshold using its bounded tail reading."""
    try:
        transcript = sessions.latest_transcript(session_id, PROJECTS_DIR)
        if transcript is None:
            return False
        reading = context_usage.latest_reading(transcript, tunables.read("context_usage"))
    except OSError:
        return False
    if reading is None:
        return False
    window = context_usage.auto_compact_window(reading["model"], pid=pid)
    return (window is not None
            and context_usage.estimate_tokens(reading, 0) >= context_usage.handoff_threshold(window))


def lines_from_end(path: Path, block: int = 1 << 20) -> Iterator[bytes]:
    """The file's lines, last first, read a block at a time from its end."""
    with path.open("rb") as file:
        end = file.seek(0, os.SEEK_END)
        rest = b""
        while end > 0:
            start = max(0, end - block)
            _ = file.seek(start)
            lines = (file.read(end - start) + rest).split(b"\n")
            rest = lines.pop(0) if start > 0 else b""
            yield from reversed(lines)
            end = start


def transcript_turn_end(session_id: str) -> re.Match[str] | None:
    """Read the turn-end line from the session's latest assistant text.

    Read the transcript before the pane, which can show stale text after resume or compaction.
    Use the pane when the transcript has no usable turn-end line.
    If the stripped text is only "—", skip that turn and its tool calls to read the previous assistant text.
    A user prompt ends this skip; a tool result does not.
    Otherwise, a tool call after the text means the turn continued, so return no turn-end line.
    """
    try:
        transcript = sessions.latest_transcript(session_id, PROJECTS_DIR)
        if transcript is None:
            return None
        skipping_peer_turn = False
        for line in lines_from_end(transcript):
            if b'"assistant"' not in line and (not skipping_peer_turn or b'"user"' not in line):
                continue
            entry = transcript_entry(line)
            blocks = blocks_of(entry)
            if entry.get("type") == "user":
                if not any(block.get("type") == "tool_result" for block in blocks):
                    skipping_peer_turn = False
                continue
            if entry.get("type") != "assistant":
                continue
            if not skipping_peer_turn and any(block.get("type") == "tool_use" for block in blocks):
                return None
            text = "\n".join(block.get("text", "") for block in blocks if block.get("type") == "text")
            if text.strip() == "—":
                skipping_peer_turn = True
                continue
            if text:
                turns = list(TURN_END.finditer(text))
                return turns[-1] if turns else None
    except OSError:
        return None
    return None


def pending_tool(session_id: str) -> PendingTool | None:
    """The newest unanswered tool call in the session's transcript or in one of its helpers' transcripts.

    A helper (subagent) writes to <session id>/subagents/agent-*.jsonl, and its prompt shows in the
    session's pane, so its call is the one the prompt holds when it is the newest.
    """
    try:
        paths = [path for path in claude_helper_transcripts(PROJECTS_DIR, session_id) if path.suffix == ".jsonl"]
        main = sessions.latest_transcript(session_id, PROJECTS_DIR)
    except OSError:
        return None
    calls = [call for path in ([main] if main else []) + paths if (call := transcript_pending(path)) is not None]
    return max(calls, key=lambda call: call.started, default=None)


def codex_pending_tool(session_id: str, path: Path | None = None) -> PendingTool | None:
    """Prefer an approval ID when present. Use Codex's tool call ID otherwise."""
    from scripts.agents.catch_up import NoSavedTranscript, find_transcript

    try:
        path = path or find_transcript(f"codex:{session_id}")
        for line in lines_from_end(path):
            operation_deadline.check()
            record = transcript_fields(line) or {}
            data = record.get("payload")
            if not isinstance(data, dict):
                continue
            fields = cast(dict[str, object], data)
            kind = fields.get("type")
            if kind in ("exec_command_end", "patch_apply_end", "function_call_output", "custom_tool_call_output",
                        "turn_complete", "task_complete", "turn_aborted", "user_message"):
                return None
            if record.get("type") == "event_msg" and kind in (
                "exec_approval_request", "apply_patch_approval_request", "request_permissions"
            ):
                tool, approval = fields.get("call_id"), fields.get("approval_id")
            elif record.get("type") == "response_item" and kind in ("function_call", "custom_tool_call"):
                tool, approval = fields.get("call_id"), None
            else:
                continue
            stamp = record.get("timestamp")
            if isinstance(tool, str) and tool and isinstance(stamp, str):
                return PendingTool(tool, "Codex approval", {}, datetime.fromisoformat(stamp).timestamp(), path,
                                   approval if isinstance(approval, str) else "")
    except (OSError, ValueError, NoSavedTranscript):
        pass
    return None


def claude_started(pid: int, session_id: str) -> float | None:
    """When the session's live Claude process started, from its session record; None when the record does not say."""
    try:
        record = cast(SessionLoginLifetime, json.loads((sessions.sessions_dir() / f"{pid}.json").read_text()))
        return record["startedAt"] / 1000 if record["sessionId"] == session_id else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def own_call_waits(session_id: str, pid: int) -> bool:
    """Whether the session's own transcript ends with a tool call that the live Claude process made and has no result.

    A helper's call is left out: a helper in the background runs its tools while the session is idle.
    A call made before the live process started belongs to a process that ended, so no prompt holds it
    (rca 261211-1: a restart stopped a session at a call, and its resumed process sat idle at the composer).
    """
    try:
        main = sessions.latest_transcript(session_id, PROJECTS_DIR)
    except OSError:
        return False
    call = transcript_pending(main) if main is not None else None
    if call is None:
        return False
    started = claude_started(pid, session_id)
    return started is None or call.started >= started


def prompt_waits_offscreen(state: herdr.AgentStatus, session_id: str, pid: int, *, claude: bool = True) -> bool:
    """A scrolled pane can appear idle while its session waits at a tool call.

    A pane at the usage limit menu also reads as blocked, but that menu is no permission prompt.
    """
    if state == BLOCKED:
        return not (claude and at_usage_limit(session_id))
    return claude and state in AT_REST and own_call_waits(session_id, pid)


def at_usage_limit(session_id: str) -> bool:
    """Whether the session's newest exchange is a usage limit refusal, so its pane shows the limit menu."""
    from scripts.accounts import refusal_watch

    try:
        main = sessions.latest_transcript(session_id, PROJECTS_DIR)
        for line in lines_from_end(main) if main is not None else ():
            if b'"user"' not in line and b'"assistant"' not in line:
                continue
            entry = transcript_entry(line)
            if entry.get("type") in ("user", "assistant"):
                return refusal_watch.claude_refusal_shape(entry)
    except OSError:
        return False
    return False


def transcript_pending(transcript: Path) -> PendingTool | None:
    """The tool call that ends the transcript and has no result yet.

    A permission prompt holds the call from the moment the session makes it, so the call's time is
    when the prompt came up, also when herdr sees the prompt later.
    """
    try:
        answered: set[str] = set()
        for line in lines_from_end(transcript):
            if b'"tool_result"' not in line and b'"assistant"' not in line:
                continue
            entry = transcript_entry(line)
            if entry.get("type") == "user":
                answered.update(block.get("tool_use_id", "") for block in blocks_of(entry)
                                if block.get("type") == "tool_result")
                continue
            if entry.get("type") != "assistant":
                continue
            calls = [block for block in blocks_of(entry) if block.get("type") == "tool_use"]
            if not calls or calls[-1].get("id", "") in answered:
                return None
            call = calls[-1]
            try:
                started = datetime.fromisoformat(entry.get("timestamp", "").replace("Z", "+00:00")).timestamp()
            except ValueError:
                return None
            arguments = call.get("input")
            return PendingTool(call.get("id", ""), call.get("name", ""),
                               arguments if isinstance(arguments, dict) else {}, started, transcript)
    except OSError:
        return None
    return None


def hold_days(match: re.Match[str], today: date) -> list[date]:
    """The days a hold's time can fall on: the one it names, or each near today when it names no year or no date."""
    if not match["day"]:
        return [today + timedelta(days=offset) for offset in (-1, 0, 1)]
    years = [int(match["year"])] if match["year"] else [today.year + offset for offset in (-1, 0, 1)]
    days: list[date] = []
    for year in years:
        try:
            days.append(date(year, int(match["month"]), int(match["day"])))
        except ValueError:
            continue
    return days


def stated_hold_end(line: str, now: float, zone: ZoneInfo) -> float | None:
    """The latest time a holding line names, so a hold that states when it ends is not bumped before then.

    A time without a date, or a date without a year, is the occurrence nearest now: "until 01:00" read at
    23:00 is tomorrow, "since 23:50" read at 00:10 is yesterday, and "10-22 11:47" is the nearest 22 October.
    """
    instants: list[float] = []
    for match in HOLD_TIME.finditer(line):
        hour, minute = int(match["hour"]), int(match["minute"])
        if hour > 23 or minute > 59:
            continue
        place = ZoneInfo("UTC") if match["utc"] else zone
        candidates = [datetime.combine(day, clock(hour, minute), place).timestamp()
                      for day in hold_days(match, datetime.fromtimestamp(now, place).date())]
        if candidates:
            instants.append(min(candidates, key=lambda instant: abs(instant - now)))
    return max(instants, default=None)


class WatchedUnit(NamedTuple):
    production_name: str
    name: str
    stretch_path: Path
    prompt_path: Path
    prompt_key: str


class WatchedShowrunner(NamedTuple):
    staff_id: staff.StaffId
    production_name: str
    name: str
    prompt_path: Path
    prompt_key: str


class PromptRecipient(NamedTuple):
    address: str


class NoPromptRecipient(NamedTuple):
    """No parent showrunner is available to receive the notice."""


def prompt_key(member: staff.StaffId) -> str:
    """Give each host a separate key for the same staff member."""
    return f"stall-watch:prompt:{member}:host:{machine_name()}"


def watched_staff_unit(production_name: str, unit: str, row: staff.StaffRow) -> WatchedUnit:
    prompt = STATE_DIR / f"{row.id}.prompt.json"
    stretch = STATE_DIR / f"{row.id}.json"
    if is_test_kind(row.kind) and isinstance(row.ownership, staff.RecordedOwnership):
        stretch = STATE_DIR / f"{row.id}.{row.ownership.generation}.json"
    return WatchedUnit(production_name, unit, stretch, prompt, prompt_key(row.id))


def prompt_alert_seconds() -> float:
    return tunables.read("production").number("prompt_alert_seconds")


def name_spans(text: str, name: str) -> list[tuple[int, int]]:
    """Names exclude word and hyphen neighbors; sentence periods remain boundaries."""
    pattern = r"(?<![\w-])(?<!\w\.)" + re.escape(name) + r"(?![\w-]|\.\w)"
    return [match.span() for match in re.finditer(pattern, text, re.IGNORECASE)] if name else []


def names_outside(text: str, pattern: str, peers: Iterable[str], own_names: tuple[str, ...],
                  *, at_start: bool = False) -> bool:
    """An outside occurrence must extend beyond every complete own-name span."""
    own_spans = [span for own in own_names for span in name_spans(text, own)]
    candidates = [match.span() for match in re.finditer(pattern, text, re.IGNORECASE)]
    candidates.extend(span for peer in peers for span in name_spans(text, peer))
    return any((not at_start or start == 0) and not any(
        own_start <= start and end <= own_end for own_start, own_end in own_spans)
        for start, end in candidates)


def status_defers_bump(status: str, peers: Iterable[str], own_names: tuple[str, ...]) -> bool:
    """Explicit pauses and waits on another owner outrank a context-compaction wake."""
    fields = watch_config(status_defaults=True)
    if re.search(fields["paused_status_pattern"].strip(), status, re.IGNORECASE):
        return True
    waiting = re.search(fields["external_wait_pattern"].strip(), status, re.IGNORECASE)
    if waiting is None:
        return False
    owner = waiting.groupdict().get("owner")
    if owner is None or not owner.strip():
        raise ValueError("external_wait_pattern must capture a nonempty owner")
    owner = owner.strip()
    return names_outside(owner, fields["external_owner_pattern"].strip(), peers, own_names, at_start=True)


class BuildHolds(NamedTuple):
    configured_targets: frozenset[str]
    held_targets: frozenset[str]
    local_hold_live: bool = False

    def status_waits_on_hold(self, status: str) -> bool:
        any_hold = self.local_hold_live or bool(self.held_targets)
        if not any_hold or BUILD_HOLD_WAIT.search(status) is None:
            return False
        named = {target for target in self.configured_targets if name_spans(status, target)}
        return not named or bool(named & self.held_targets)


def read_build_holds() -> BuildHolds:
    local_hold_live = False
    for state in local_hold_states():
        if isinstance(state, StateUnreadable):
            print(f"stall-watch: local build hold state unreadable: {state.reason}", file=sys.stderr)
        elif isinstance(state, Held):
            local_hold_live = True
    try:
        configuration = tunables.read("build_targets")
        targets = read_targets(configuration=configuration)
        pinned = pinned_target_names(configuration)
    except ConfigError as error:
        print(f"stall-watch: build targets unreadable: {error}", file=sys.stderr)
        return BuildHolds(frozenset(), frozenset(), local_hold_live)
    held_targets = {target.name for target in targets if isinstance(target, LocalTarget) and local_hold_live}
    for target in targets:
        if isinstance(target, LocalTarget) or target.platform != "macos":
            continue
        state = ssh_target_state(target)
        if isinstance(state, StateUnreadable):
            print(f"stall-watch: {target.name}: build hold state unreadable: {state.reason}", file=sys.stderr)
        elif isinstance(state, Held):
            held_targets.add(target.name)
    known_targets = frozenset(target.name for target in targets).union(pinned)
    return BuildHolds(known_targets, frozenset(held_targets), local_hold_live)


def holding_names_outside(status: str, peers: Iterable[str], own_names: tuple[str, ...]) -> bool:
    """A holding line must name an outside party, anywhere in the line."""
    pattern = watch_config(status_defaults=True)["holding_party_pattern"].strip()
    return names_outside(status, pattern, peers, own_names)


def prompt_grace_seconds() -> float:
    """Read the person-edited grace each tick; missing or invalid settings are reported by the caller."""
    try:
        return tunables.read("stall_watch").value("prompt_grace_seconds", nonnegative_seconds)
    except tunables.Unusable as error:
        raise ValueError(f"invalid prompt_grace_seconds: {error}") from error


def nonnegative_seconds(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value < 0:
        raise ValueError("expected a finite nonnegative number")
    return value


def delivery_reserve_seconds() -> float:
    """Leave the configured part of the pass for alert delivery."""
    try:
        return tunables.read("stall_watch").value("delivery_reserve_seconds", nonnegative_seconds)
    except tunables.Unusable as error:
        print(f"stall-watch: invalid delivery reserve: {error}; using zero reserve", file=sys.stderr)
        return 0.0


class SenderLimits(NamedTuple):
    batch_seconds: float
    cleanup_seconds: float


class SenderConfiguration(NamedTuple):
    limits: SenderLimits
    exit_code: int


def positive_sender_seconds(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("expected a finite positive number")
    return value


def sender_limit(settings: tunables.ConfigRead, key: str) -> tunables.UsableLiveValue[float] | tunables.RecoveredValue[float]:
    limit = settings.origin(key, positive_sender_seconds)
    if isinstance(limit, tunables.UnavailableValue):
        raise tunables.Unusable(f"{limit.reason}; no usable committed value")
    return limit


def sender_configuration() -> SenderConfiguration:
    """A bad override must not suppress pending work; retain failure in the pass result."""
    settings = tunables.read("stall_watch")
    batch = sender_limit(settings, "sender_batch_seconds")
    cleanup = sender_limit(settings, "sender_cleanup_seconds")
    recovered = [limit.reason for limit in (batch, cleanup) if isinstance(limit, tunables.RecoveredValue)]
    if recovered:
        print(f"stall-watch: sender config: {', '.join(recovered)}; using recovered values", file=sys.stderr)
    return SenderConfiguration(SenderLimits(batch.value, cleanup.value), int(bool(recovered)))


def inspection_key(item: PaneInspection | PromptInspection) -> tuple[str, str]:
    # A slash cannot occur in a unit name. It marks the showrunner's turn in its production.
    if isinstance(item, PromptInspection):
        return item.row.name, "/"
    return item.production_name, item.name


def inspection_order(work: list[PaneInspection | PromptInspection]) -> list[PaneInspection | PromptInspection]:
    """Start after the last pass's first attempt, even when that read exhausted its budget."""
    work = sorted(work, key=inspection_key)
    cursor = ("", "")
    try:
        value = cast(object, json.loads((STATE_DIR / "inspection.cursor").read_text(encoding="utf-8")))
        if not isinstance(value, dict):
            raise ValueError("expected a production and unit")
        fields = cast(dict[str, object], value)
        production_name, unit = fields.get("name"), fields.get("unit")
        if not isinstance(production_name, str) or not production_name or not isinstance(unit, str) or not unit:
            raise ValueError("expected a production and unit")
        cursor = (production_name, unit)
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as error:
        print(f"stall-watch: inspection cursor: {error}; starting at the first unit", file=sys.stderr)
    first = next((index for index, item in enumerate(work) if inspection_key(item) > cursor), 0)
    return work[first:] + work[:first]


def retire_session_prompt(session_id: str) -> None:
    """Publish a cancellation request without taking the watcher lock or sending a message."""
    request = STATE_DIR / f"cancel-{uuid4().hex}.prompt.cancel.json"
    with suppress(FileNotFoundError):
        write_text_atomic(request, json.dumps({"session_id": session_id, "at": time.time()}) + "\n", make_folder=False)


def matching_prompts(cancellation: PromptCancellation) -> tuple[list[tuple[Path, PromptWait]], bool]:
    """Return independently identified matches and any unresolved ownership obligation."""
    matches: list[tuple[Path, PromptWait]] = []
    unresolved = False
    for path in sorted(STATE_DIR.glob("*.prompt.json")):
        record = prompt_record(path)
        if isinstance(record, (InvalidPrompt, LegacyPrompt)):
            unresolved = True
        elif isinstance(record, CurrentPrompt):
            prompt = record.value
            if prompt["session_id"] == cancellation.session_id and prompt["created"] <= cancellation.at:
                matches.append((path, prompt))
    return matches, unresolved


def cancellation_requests() -> CancellationBatch:
    """Isolate every request's failures and retain it until all its old prompts are retired."""
    pending: dict[Path, Delivery] = {}
    requests: list[PromptCancellation] = []
    for request in sorted(STATE_DIR.glob("*.prompt.cancel.json")):
        try:
            raw = cast(object, json.loads(request.read_text(encoding="utf-8")))
            if not isinstance(raw, dict):
                raise ValueError("expected an object")
            data = cast(dict[str, object], raw)
            session_id, at = data.get("session_id"), data.get("at")
            if (not isinstance(session_id, str) or not session_id
                    or not isinstance(at, (int, float)) or isinstance(at, bool)):
                raise ValueError("expected a session_id and finite at")
            cancellation = PromptCancellation(request, session_id, float(at))
            if not math.isfinite(cancellation.at):
                raise ValueError("expected a finite at")
            matches, unresolved = matching_prompts(cancellation)
            if not matches and not unresolved:
                request.unlink()
                continue
            for path, prompt in matches:
                prompt["retiring"] = True
                if (next_dialog := prompt.get("next_dialog")) is not None and next_dialog["created"] <= cancellation.at:
                    del prompt["next_dialog"]
                save_prompt(path, prompt)
                pending[path] = retire_key(path, prompt["key"])
            requests.append(cancellation)
        except Exception as error:
            print(f"stall-watch: cancellation {request}: {error}; retained for retry", file=sys.stderr)
    return CancellationBatch(list(pending.values()), requests)


def finish_cancellations(requests: list[PromptCancellation]) -> None:
    """Remove a request only after delivery removed every matching prompt generation."""
    for cancellation in requests:
        try:
            matches, unresolved = matching_prompts(cancellation)
            if not matches and not unresolved:
                cancellation.request.unlink(missing_ok=True)
        except Exception as error:
            print(f"stall-watch: cancellation {cancellation.request}: {error}; retained for retry", file=sys.stderr)


def retire_key(path: Path, key: str) -> Delivery:
    return Delivery(path, "retire", push_texts.user_retire_argv(SENDER, key, send_script=SEND))


def end_prompt(watch: WatchedUnit | WatchedShowrunner, *, absent_at: float = math.inf) -> Delivery | None:
    """Retire the alert or remove the prompt state when the prompt ends."""
    path = watch.prompt_path
    record = prompt_record(path)
    if isinstance(record, InvalidPrompt):
        return retire_key(path, record.key) if record.key else None
    saved = record.value if isinstance(record, (CurrentPrompt, LegacyPrompt)) else None
    # An earlier pane scan cannot prove that a new prompt has ended.
    if saved is not None and saved["created"] > absent_at:
        return None
    if saved is None or not saved["alerted"]:
        path.unlink(missing_ok=True)
        return None
    saved["retiring"] = True
    _ = saved.pop("next_dialog", None)
    save_prompt(path, saved)
    return retire_key(path, saved["key"])


def prompt_record(path: Path) -> CurrentPrompt | LegacyPrompt | InvalidPrompt | MissingPrompt:
    """Read and classify prompt state for observation, cancellation and case retries alike."""
    key = ""
    try:
        raw = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return MissingPrompt()
    except OSError as error:
        prompt_warning(path, f"{error}; unreadable state retained for retry")
        return InvalidPrompt(str(error), key, True)
    except (UnicodeError, ValueError) as error:
        prompt_warning(path, f"{error}; removing undecodable state with no recoverable key")
        return InvalidPrompt(str(error), key, False)
    try:
        if not isinstance(raw, dict):
            raise ValueError("expected a JSON object")
        old = cast(dict[str, object], raw)
        report = old.get("case_pending")
        report_fields = cast(dict[str, object], report) if isinstance(report, dict) else {}
        candidate = old.get("key", report_fields.get("key", ""))
        if isinstance(candidate, str):
            key = candidate
        session_id = old.get("session_id", "")
        if not isinstance(session_id, str) or not isinstance(candidate, str):
            raise ValueError("expected string session_id and key")
        since = finite_timestamp(old["since"])
        created = finite_timestamp(old.get("created", path.stat().st_mtime))
        if not isinstance(old["alerted"], bool) or not isinstance(old.get("retiring", False), bool):
            raise ValueError("expected boolean alerted and retiring")
        tool = old.get("tool", "")
        if not isinstance(tool, str):
            raise ValueError("expected string tool")
        prompt = PromptWait(session_id=session_id, created=created, key=key, since=since,
                            alerted=old["alerted"] is True, tool=tool, retiring=old.get("retiring") is True)
        if "told" in old:
            prompt["told"] = finite_timestamp(old["told"])
        if "refusal_failed_at" in old:
            prompt["refusal_failed_at"] = finite_timestamp(old["refusal_failed_at"])
        if isinstance(screen := old.get("screen"), str):
            prompt["screen"] = screen
        if prompt["retiring"] and isinstance(next_dialog := old.get("next_dialog"), dict):
            fields = cast(dict[str, object], next_dialog)
            if isinstance(next_screen := fields.get("screen"), str):
                prompt["next_dialog"] = NextDialog(screen=next_screen, created=finite_timestamp(fields.get("created")),
                                                   since=finite_timestamp(fields.get("since")))
        if old.get("escaped") is True:
            prompt["escaped"] = True
        if isinstance(reason := old.get("last_skip"), str):
            prompt["last_skip"] = reason
            prompt["last_skip_at"] = finite_timestamp(old.get("last_skip_at", since))
        if isinstance(excerpt := old.get("last_screen"), str):
            prompt["last_screen"] = excerpt
        if report is not None:
            if not isinstance(report, dict):
                raise ValueError("expected a case_pending object")
            fields = cast(dict[str, object], report)
            names = ("session", "machine", "kind", "transcript", "production", "stopped", "waits", "source", "key")
            if any(not isinstance(fields.get(name), str) for name in names):
                raise ValueError("expected string case_pending fields")
            showrunner_id = fields.get("showrunner_id", "")
            if not isinstance(showrunner_id, str):
                raise ValueError("expected string case_pending showrunner_id")
            commands = fields.get("commands")
            if not isinstance(commands, list) or any(not isinstance(item, str) for item in cast(list[object], commands)):
                raise ValueError("expected case_pending commands")
            if fields["kind"] not in ("prompt", "auto_mode"):
                raise ValueError("expected a case_pending kind")
            prompt["case_pending"] = rca.Report(
                session=str(fields["session"]), machine=str(fields["machine"]), kind=fields["kind"],
                commands=tuple(cast(list[str], commands)), transcript=str(fields["transcript"]),
                production=str(fields["production"]), stopped=str(fields["stopped"]), waits=str(fields["waits"]),
                source=str(fields["source"]), key=str(fields["key"]), showrunner_id=showrunner_id,
                prompt_created=finite_timestamp(fields.get("prompt_created", 0)))
        if not session_id or not key or "created" not in old:
            prompt_warning(path, "legacy ownership; migrating identified state or retiring its known alert key")
            return LegacyPrompt(prompt)
        return CurrentPrompt(prompt)
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as error:
        prompt_warning(path, f"{error}; retiring its known alert key or removing unusable state")
        return InvalidPrompt(str(error), key, False)


def saved_prompt(path: Path) -> PromptWait | None:
    record = prompt_record(path)
    return record.value if isinstance(record, (CurrentPrompt, LegacyPrompt)) else None


def reconcile_prompts() -> list[Delivery]:
    """Migrate recoverable legacy ownership; retire orphan keys even without live unit discovery."""
    pending: list[Delivery] = []
    for path in sorted(STATE_DIR.glob("*.prompt.json")):
        try:
            record = prompt_record(path)
            if isinstance(record, LegacyPrompt):
                prompt = record.value
                if prompt["session_id"] and prompt["key"]:
                    save_prompt(path, prompt)
                elif prompt["key"]:
                    pending.append(retire_key(path, prompt["key"]))
                else:
                    # There is no recoverable address for an external alert.
                    path.unlink(missing_ok=True)
            elif isinstance(record, InvalidPrompt) and not record.unreadable:
                if record.key:
                    pending.append(retire_key(path, record.key))
                else:
                    path.unlink(missing_ok=True)
        except OSError as error:
            prompt_warning(path, f"{error}; reconciliation retained for retry")
    return pending


def read_prompt(path: Path, now: float, session_id: str, key: str, observed_at: float, pending: PendingTool | None = None,
                *, screen: str = "", claude: bool = True) -> PromptWait:
    """Read the saved wait for the current prompt or start a new wait.

    Use the time of a pending tool call when the transcript records it.
    A different call starts a new prompt.
    Retire the previous alert before starting a new wait.
    """
    saved = saved_prompt(path)
    changed_screen = bool(saved and screen and saved.get("screen", screen) != screen)
    fallback = not claude and pending is not None and not pending.approval_id
    changed_attempt = bool(fallback and changed_screen and pending and saved
                           and saved["session_id"] == session_id and saved["tool"] == pending.id)
    if saved is not None:
        # Adopt older state during observation; cancellation itself never resolves missing ownership.
        saved["key"] = saved["key"] or key
        if not saved["session_id"]:
            saved["session_id"] = session_id
        if saved["alerted"] and pending is not None and screen:
            next_dialog = saved.get("next_dialog")
            if saved["session_id"] != session_id or saved["tool"] != pending.prompt_id or not fallback:
                _ = saved.pop("next_dialog", None)
            elif changed_attempt or next_dialog is not None:
                if next_dialog is None or next_dialog["screen"] != screen:
                    saved["next_dialog"] = NextDialog(screen=screen, created=observed_at, since=now)
        if saved["session_id"] != session_id or (changed_screen and (pending is None or fallback)):
            if saved["alerted"]:
                saved["retiring"] = True
            else:
                saved = None
    if saved is not None and saved["retiring"]:
        return saved
    if pending is None:
        prompt = saved or PromptWait(session_id=session_id, created=observed_at, key=key,
                                     since=now, alerted=False, tool="", retiring=False)
        if screen:
            prompt["screen"] = screen
        return prompt
    if saved is not None and (saved["tool"] == pending.prompt_id or not saved["tool"] and not saved.get("escaped")):
        if not fallback or saved["tool"] != pending.prompt_id:
            saved["since"] = min(saved["since"], pending.started)
        saved["tool"] = pending.prompt_id
        if screen:
            saved["screen"] = screen
        return saved
    if saved is not None and saved["alerted"]:
        saved["retiring"] = True
        return saved
    prompt = PromptWait(session_id=session_id, created=observed_at, key=key,
                        since=now if changed_attempt else min(now, pending.started),
                        alerted=False, tool=pending.prompt_id, retiring=False)
    if screen:
        prompt["screen"] = screen
    return prompt


def save_prompt(path: Path, prompt: PromptWait) -> None:
    record: dict[str, object] = {**prompt}
    if "case_pending" in prompt:
        record["case_pending"] = prompt["case_pending"]._asdict()
    write_text_atomic(path, json.dumps(record) + "\n")


def bash_permission_layout(lines: list[str]) -> tuple[int, int, str] | None:
    """Find the command body and the label for the pane check."""
    title = next((i for i in reversed(range(len(lines))) if lines[i] in BASH_PROMPT_TITLES), -1)
    if title < 0:
        return None
    choice = next((i for i in reversed(range(title + 1, len(lines))) if PROMPT_OPTION.match(lines[i])), -1)
    if choice < 0:
        return None
    asked = next((i for i in reversed(range(title + 1, choice)) if PROMPT_QUESTION.fullmatch(lines[i])), -1)
    if lines[title] in FITTED_BASH_TITLES:
        return (title + 1, choice, lines[title]) if asked < 0 else None
    return (title + 1, asked, BASH_PROMPT_QUESTION) if asked >= 0 and lines[asked] == BASH_PROMPT_QUESTION else None


def prompt_on_screen(pane: str) -> bool:
    """Find a permission prompt and its first answer near the pane's bottom."""
    lines = [line.strip(FRAME) for line in pane.splitlines()[-PROMPT_LINES:]]
    asked = next((index for index, line in enumerate(lines) if PROMPT_QUESTION.search(line)), None)
    return (asked is not None and any(PROMPT_OPTION.match(line) for line in lines[asked + 1:])
            or bash_permission_layout(lines) is not None)


def credential_prompt(pane: str, *, start: int | None = None) -> bool:
    lines = prompt_lines(pane)
    if start is None:
        start = max(permission_start(lines, claude=True), permission_start(lines, claude=False), 0)
    return any(CREDENTIAL_PROMPT.fullmatch(line.lstrip("❯›> ")) for line in lines[start:])


def prompt_lines(pane: str) -> list[str]:
    return [line.strip(FRAME) for line in herdr.plain_screen(pane).splitlines()[-PROMPT_LINES:]]


def permission_start(lines: list[str], *, claude: bool) -> int:
    bash = bash_permission_layout(lines) if claude else None
    if bash is not None:
        return bash[0] - 1
    question = PROMPT_QUESTION if claude else CODEX_PERMISSION_QUESTION
    start = next((i for i in reversed(range(len(lines))) if question.fullmatch(lines[i])), -1)
    if claude and start >= 0:
        return next((i for i in reversed(range(start)) if lines[i] in (
            "Edit file", "Create file", "Write file", "Read file"
        )), start)
    return start


def permission_footer(text: str) -> bool:
    """Whether the text is a dialog's last line: key hints only, and one of them cancels or confirms."""
    hints = [hint.strip() for hint in text.split("·")]
    return (any(FOOTER_CANCEL.fullmatch(hint) for hint in hints)
            and all(FOOTER_CANCEL.fullmatch(hint) or FOOTER_HINT.fullmatch(hint) for hint in hints))


def footer_length(lines: list[str], *, wrapped: bool) -> int:
    """How many of the first lines hold the dialog's last line, which a narrow pane can wrap; 0 for another text."""
    if permission_footer(lines[0]):
        return 1
    if not wrapped:
        return 0
    block = list(takewhile(bool, lines))
    return len(block) if permission_footer(" ".join(block)) else 0


def unread_choices(lines: list[str], *, below_options: bool) -> str:
    """Why the lines from an unknown one on are no part of a dialog.

    The line itself is named only when it ends the pane below the options: an option can hold command text.
    """
    if below_options and not any(lines[1:]):
        return f"{UNREAD_LAST_LINE}: {lines[0][:UNREAD_LINE_LENGTH]}"
    return "unknown text stands below the prompt" if below_options else "the options of the prompt are unknown"


def permission_screen(pane: str, *, claude: bool) -> tuple[str, ...]:
    return read_permission(pane, claude=claude).screen


def read_permission(pane: str, *, claude: bool) -> PermissionRead:
    """Identify the permission dialog in the last input region."""
    physical = herdr.plain_screen(pane).splitlines()[-PROMPT_LINES:]
    lines = [line.strip(FRAME) for line in physical]
    start = permission_start(lines, claude=claude)
    if start < 0 or credential_prompt(pane, start=start):
        return PermissionRead(())
    yes = PROMPT_OPTION if claude else CODEX_PROMPT_YES
    no = PROMPT_NO if claude else CODEX_PROMPT_NO
    choice = next((i for i in range(start + 1, len(lines)) if PERMISSION_OPTION.match(lines[i])
                   and yes.search(lines[i])), -1)
    if choice < 0:
        return PermissionRead(())
    last = max(index for index, raw in enumerate(physical) if raw.strip())
    if claude and NAMED_BORDER.fullmatch(physical[last]):
        lines[last] = ""
    options: list[str] = []
    indent: int | None = None
    footer = False
    footer_end = choice
    for index, (raw, line) in enumerate(zip(physical[choice:], lines[choice:], strict=True), choice):
        raw = re.sub(r"^(\s*)[│┃|]", r"\1 ", raw)
        if index < footer_end:
            continue
        if line and (length := footer_length(lines[index:], wrapped=indent is None and bool(options))):
            footer = True
            footer_end = index + length
        elif not line:
            indent = None
            footer |= raw.lstrip().startswith("╰")
        elif footer:
            return PermissionRead((), "unknown text stands below the prompt")
        elif option := PERMISSION_OPTION.match(raw):
            options.append(line.lstrip("❯› "))
            indent = option.end()
        elif indent is not None and len(raw) - len(raw.lstrip()) >= indent and not line.startswith(("❯", "›", ">")):
            options[-1] += " " + line
        else:
            return PermissionRead((), unread_choices(lines[index:], below_options=indent is None))
    if not any(no.search(option) for option in options[1:]):
        return PermissionRead((), "the prompt shows no No option")
    body = tuple(line for line in lines[start:choice] if line and not AUTO_DENY_BANNER.match(line)
                 and line not in {tail.strip() for tail in AUTO_DENY_BANNER_TAILS})
    return PermissionRead(body if claude else (*body, *options))


def dialog_signature(screen: tuple[str, ...]) -> str:
    return hashlib.sha256("\n".join(screen).encode()).hexdigest()


def visible_permission(client: herdr.Herdr, pane: str, deadline: float) -> str:
    return client.run("pane", "read", pane, "--source", "visible", "--format", "ansi", deadline=deadline)


def departed_dialog(proof: DialogProof, *, claude: bool, deadline: float) -> bool:
    visible = visible_permission(herdr.Herdr(proof["mux"]), proof["pane"], deadline)
    return (bool(herdr.plain_screen(visible).strip()) and not credential_prompt(visible)
            and dialog_signature(permission_screen(visible, claude=claude)) != proof["screen"])


def auto_denied(pane: str) -> bool:
    """Whether the permission prompt at the pane's bottom shows the auto-deny banner."""
    return any(AUTO_DENY_BANNER.match(line.strip(FRAME)) for line in pane.splitlines()[-PROMPT_LINES:])


def file_name(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1] or path


def short_path(found: re.Match[str]) -> str:
    path = found.group(0)
    # "/tmp" alone names a top folder; "/tmp/x" and "~/x" read as "x".
    return path if path.count("/") == 1 and path.startswith("/") else file_name(path)


def short_paths(text: str) -> str:
    """The text with each path that has a folder shown by its file name, so it fits a phone screen."""
    return LONG_PATH.sub(short_path, text)


def described(description: str) -> str:
    """A Bash description worded to follow "run a shell command to": "Write X; read Y." reads "write X and read Y"."""
    text = " ".join(description.split()).rstrip(".").replace("; ", " and ")
    if text[:1].isupper() and text[1:2].islower():
        text = text[:1].lower() + text[1:]
    return f"run a shell command to {text}"


def until_secret(rows: list[str]) -> str:
    """The rows of a command on one line, up to the first value that redact() hides."""
    from scripts.aws_target.admin_secrets import redact
    rows = [" ".join(row.split()) for row in rows]
    text = " ".join(rows)
    # A row can end inside a word or between two words, so find the first secret in both texts.
    befores = [before for joined in (text, "".join(rows))
               for before, hidden, _ in (redact(joined).partition("[redacted]"),) if hidden]
    if not befores:
        return text
    count = min(len(before.replace(" ", "")) for before in befores)
    return re.sub(rf"((?: *[^ ]){{{count}}} *).*", r"\1[redacted]", text, count=1)


def has_secret(rows: list[str]) -> bool:
    return until_secret(rows).endswith("[redacted]")


def command_request(rows: list[str]) -> str:
    """The rows of a shell command worded to follow "asks to", up to the first secret and cut at COMMAND_LENGTH."""
    shown = short_paths(until_secret(rows))
    return "run " + (shown if len(shown) <= COMMAND_LENGTH else shown[:COMMAND_LENGTH - 1] + "…")


def program_words(segment: str) -> list[str]:
    """A command segment's words from its program on, past any leading variable settings."""
    words = segment.split()
    return words[next((index for index, word in enumerate(words) if "=" not in word), len(words)):]


def tool_request(pending: PendingTool) -> str | None:
    """What a pending Bash, edit or write call asks to do, read from its transcript entry."""
    arguments = pending.input
    if pending.name == "Bash":
        # The command itself, never its description: the user decides on what runs.
        command = arguments.get("command")
        if not isinstance(command, str) or not command.strip():
            return "run a shell command"
        return command_request(command.split("\n"))
    if pending.name not in FILE_TOOLS:
        return None
    verb, key = FILE_TOOLS[pending.name]
    path = arguments.get(key)
    return f"{verb} {' '.join(file_name(path).split())}" if isinstance(path, str) else None


def script_description(pending: PendingTool) -> str:
    """The description of a code mode script. A Poll call waits for the newest REPL call before it."""
    arguments = pending.input
    nothing: dict[str, object] = {}
    if pending.name == "Poll" and pending.transcript is not None:
        with suppress(OSError):
            arguments = next((block.get("input", nothing) for line in lines_from_end(pending.transcript) if b'"REPL"' in line
                              for block in reversed(blocks_of(transcript_entry(line))) if block.get("name") == "REPL"), nothing)
    description = arguments.get("description")
    return " ".join(description.split()).rstrip(".") if isinstance(description, str) else ""


def bash_paragraphs(above: list[str]) -> list[list[str]] | None:
    """The paragraphs of the Bash prompt above the question, without its warning; None for another prompt."""
    above = [line for line in above if not AUTO_DENY_BANNER.match(line)]
    if BASH_PROMPT_TITLE not in above:
        return None
    paragraphs: list[list[str]] = [[]]
    for line in above[len(above) - above[::-1].index(BASH_PROMPT_TITLE):]:
        if line:
            paragraphs[-1].append(line)
        elif paragraphs[-1]:
            paragraphs.append([])
    return [paragraph for paragraph in paragraphs if paragraph and OUTSIDE_WARNING not in " ".join(paragraph)]


def screen_request(above: list[str], ask: str) -> str:
    """What the prompt on screen asks to do, read from its question, or from the Bash prompt above it."""
    edit = EDIT_ASK.fullmatch(ask)
    if edit is not None:
        return f"edit {edit['file']}"
    if ask != "proceed":
        return ask
    paragraphs = bash_paragraphs(above)
    if paragraphs is None:
        return UNKNOWN_REQUEST
    # The description is the sentence among the command lines; a wrapped one goes on in the lines after it.
    for paragraph in paragraphs:
        start = next((number for number, line in enumerate(paragraph) if SENTENCE_START.match(line)), None)
        if start is None:
            continue
        sentence = [paragraph[start]]
        for line in paragraph[start + 1:]:
            if not SENTENCE_REST.fullmatch(line):
                break
            sentence.append(line)
        return described(" ".join(sentence))
    return "run a shell command"


def outside_request(above: list[str], command: str) -> str | None:
    """A command the prompt's warning flags, named by what it does to the file outside the session's folders.

    That file is why the prompt asks, so it is what the user decides on.
    """
    found = OUTSIDE_TARGET.search(" ".join(above))
    if found is None:
        return None
    path = found.group(1)
    name = file_name(path)
    segment = next((part for part in COMMAND_BREAK.split(command) if name in part), "")
    words = program_words(segment)
    verb = OUTSIDE_VERBS.get(file_name(words[0]), "use") if words else "use"
    kind = "its saved tool output " if file_name(path.rsplit("/", 1)[0]) == SAVED_OUTPUT_FOLDER else ""
    return f"{verb} {kind}{name}, which is outside its allowed folders"


def screen_command(pane: str) -> list[str]:
    """The command rows of the Bash prompt on screen; none when it shows no command."""
    lines = herdr.plain_screen(pane).splitlines()[-PROMPT_LINES:]
    layout = bash_permission_layout([line.strip(FRAME) for line in lines])
    if layout is None:
        return []
    body = lines[layout[0]:layout[1]]
    if (ruled := ruled_command(body)) is not None:
        return [] if "\0" in ruled else [row for row in ruled.split("\n") if row.strip()]
    rows = list(takewhile(bool, "\n".join(line.strip(" \t│┃") for line in body).strip().split("\n")))
    if rows and DEFAULT_DESCRIPTION.fullmatch(rows[0]):
        rows = rows[1:]
    # A row with a part of a secret can look like a description, so all rows stay.
    if has_secret(rows):
        return rows
    if rows and SENTENCE_START.match(rows[0]):
        rows = rows[1 + len(list(takewhile(SENTENCE_REST.fullmatch, rows[1:]))):] or rows[1:]
    return list(takewhile(lambda row: not (
        SENTENCE_START.match(row) or DEFAULT_DESCRIPTION.fullmatch(row) or AUTO_DENY_BANNER.match(row)), rows))


def prompt_request(pane: str, pending: PendingTool | None = None) -> str:
    """What the permission prompt asks to do, worded to follow "asks to".

    The pending tool call in the transcript names the request best; the prompt at the pane's bottom is
    read when there is none, and for a REPL or Poll call. A long path shows as its file name. A command shows up to
    its first secret and is cut at COMMAND_LENGTH.
    """
    lines = [line.strip(FRAME) for line in pane.splitlines()[-PROMPT_LINES:]]
    asked = [(index, found) for index, line in enumerate(lines) if (found := PROMPT_QUESTION.search(line))]
    above = lines[:asked[-1][0]] if asked else []
    paragraphs = bash_paragraphs(above)
    hidden = paragraphs is not None and has_secret([line for paragraph in paragraphs for line in paragraph])
    if pending is None and paragraphs is not None and not hidden:
        outside = outside_request(above, " ".join(line for paragraph in paragraphs for line in paragraph))
    else:
        outside = None
    request = until_secret([outside]) if outside else (tool_request(pending) if pending is not None else None)
    if request is None:
        ask = asked[-1][1]["ask"].strip() if asked else "proceed"
        request = "run a shell command" if hidden and ask == "proceed" else screen_request(above, until_secret([ask]))
        script = pending if pending is not None and pending.name in ("REPL", "Poll") and ask == "proceed" else None
        unnamed = request in ("run a shell command", UNKNOWN_REQUEST) or DEFAULT_DESCRIPTION.match(request.removeprefix("run a shell command to "))
        if (script or unnamed) and (command := screen_command(pane)):
            request = command_request(command)
        elif script and (description := script_description(script)):
            request = f"run a script: {until_secret([description])}"
    return short_paths(request)


def machine_name() -> str:
    return gethostname().split(".", 1)[0]


def prompt_report(watch: WatchedUnit | WatchedShowrunner, prompt: PromptWait, pending: PendingTool | None) -> rca.Report:
    """Record the prompt request, wait time, sender, and key for the RCA case."""
    command = pending.input.get("command") if pending is not None else None
    if pending is None:
        commands: tuple[str, ...] = ()
    else:
        commands = (command,) if pending.name == "Bash" and isinstance(command, str) else (pending.name,)
    try:
        transcript = sessions.latest_transcript(prompt["session_id"], PROJECTS_DIR)
    except OSError:
        transcript = None
    return rca.Report(watch.name, machine_name(), "prompt", commands, str(transcript or ""), watch.production_name,
                      stopped=datetime.fromtimestamp(prompt["since"], ZoneInfo("UTC")).isoformat(), source=SENDER,
                      key=prompt["key"], showrunner_id=watch.staff_id if isinstance(watch, WatchedShowrunner) else "",
                      prompt_created=prompt["created"])


def prompt_alert(watch: WatchedUnit | WatchedShowrunner, pane: str, prompt: PromptWait, zone: ZoneInfo,
                 pending: PendingTool | None) -> Delivery:
    rendered = push_texts.render(PROMPT_TEXT_ID, unit=watch.name, machine=machine_name(),
                                 since=datetime.fromtimestamp(prompt["since"], zone).strftime("%H:%M %Z"),
                                 request=prompt_request(pane, pending))
    # end_prompt() retires the alert when its prompt is gone.
    command = push_texts.user_send_argv(rendered, sender=SENDER, key=prompt["key"], self_clearing=True,
                                       send_script=SEND)
    return Delivery(watch.prompt_path, "alert", command, prompt_report(watch, prompt, pending))


def prompt_owner(watch: WatchedUnit | WatchedShowrunner, recipient: PromptRecipient, pane: str, prompt: PromptWait,
                 pending: PendingTool | None) -> Delivery:
    """Tell the owner which prompt needs a response."""
    request = prompt_request(pane, pending)
    if isinstance(watch, WatchedShowrunner):
        text = f"Showrunner {watch.name} waits at a permission prompt on {machine_name()}. It asks to {request}."
    else:
        text = f"{watch.name} on {machine_name()} waits at a permission prompt: {request}."
    key = f"{watch.prompt_key}:owner:{prompt['tool'] or prompt['since']}"
    return Delivery(watch.prompt_path, "prompt-owner", session_send.send_argv(
        "--to", recipient.address, "--from", SENDER, "--key", key, "--text", text, send_script=SEND, urgent=False))


def ask_commands(call: PendingTool | None, prefixes: tuple[tuple[str, ...], ...]
                 ) -> Iterator[tuple[str, tuple[shell_syntax.Word, ...]]]:
    """Return the full Bash command and the arguments after each matching prefix."""
    if call is None or call.name != "Bash":
        return
    command = call.input.get("command")
    if not isinstance(command, str):
        return
    try:
        program = shell_syntax.parse(command)
    except ValueError:
        return
    for words in simple_command_words(program):
        for prefix in prefixes:
            if len(words) > len(prefix) and all(
                word.keyword(expected) for word, expected in zip(words, prefix, strict=False)
            ):
                yield command, words[len(prefix):]


def simple_command_words(program: shell_syntax.Program) -> Iterator[tuple[shell_syntax.Word, ...]]:
    for part in program.commands:
        if isinstance(part, shell_syntax.SimpleCommand):
            yield without_environment(part.words)
        elif part.kind in ("alternatives", "branch"):
            yield from simple_command_words(part.body)


def without_environment(words: tuple[shell_syntax.Word, ...]) -> tuple[shell_syntax.Word, ...]:
    while words:
        first = words[0]
        if first.segments and isinstance(segment := first.segments[0], shell_syntax.Literal) and (
            not segment.quoted and SHELL_ASSIGNMENT.match(segment.text)
        ):
            words = words[1:]
        elif any(first.keyword(env) for env in ENV_COMMANDS):
            words = words[1:]
            if len(words) >= 2 and any(words[0].keyword(option) for option in ENV_DIRECTORY):
                words = words[2:]
        else:
            break
    return words


def top_priority_command(call: PendingTool | None) -> str | None:
    match = next(ask_commands(call, TOP_PRIORITY_PREFIXES), None)
    return match[0] if match else None


def delegate_command(call: PendingTool | None) -> tuple[str, str] | None:
    for command, arguments in ask_commands(call, DELEGATE_PREFIXES):
        if len(arguments) != 4 or not arguments[0].keyword("--to") or not arguments[2].keyword("--words"):
            continue
        target = arguments[1].literal()
        if isinstance(target, shell_syntax.LiteralWord) and target.text.strip():
            return command, target.text
    return None


def ruled_command(lines: list[str]) -> str | None:
    """The rows of the command that stands between two dotted rules; None for another layout.

    Claude Code breaks a long command at the pane's width, so the line breaks and the spaces there prove nothing.
    """
    rules = [i for i, line in enumerate(lines) if COMMAND_RULE.fullmatch(line)]
    if len(rules) < 2:
        return None
    rows = [COMMAND_ROW.fullmatch(line) for line in lines[rules[0] + 1:rules[-1]]]
    return "\n".join(row["text"] or "" if row is not None else "\0" for row in rows)


def top_priority_screen(pane: str, command: str, *, has_description: bool) -> bool:
    """Compare the Bash command field with the pending call."""
    if credential_prompt(pane):
        return False

    lines = herdr.plain_screen(pane).split("\n")[-PROMPT_LINES:]
    labels = [line.strip(FRAME) for line in lines]
    layout = bash_permission_layout(labels)
    if layout is None:
        return False
    start, end, anchor = layout
    if (shown := ruled_command(lines[start:end])) is not None:
        return "".join(shown.split()) == "".join(command.split())
    for i in reversed(range(start, end)):
        if banner := AUTO_DENY_BANNER.match(labels[i]):
            tail = " ".join([labels[i][banner.end():], *labels[i + 1:end]]).strip()
            if tail in AUTO_DENY_BANNER_TAILS:
                end = i
        elif labels[i].startswith("Rule "):
            reason = TOP_PRIORITY_RULE_REASON.fullmatch(" ".join(filter(None, labels[i:end])))
            if reason is not None and reason["rule"] in (
                *TOP_PRIORITY_ASK_RULES, *DELEGATE_ASK_RULES, "Bash(*the_list.py top-priority*--id*)"
            ):
                end = i

    # Claude displays the description in faint text and the command in normal text.
    normal = herdr.screen_without_faint(pane).split("\n")[-PROMPT_LINES:]
    body: list[str | None] = []
    for full, visible in zip(lines[start:end], normal[start:end], strict=True):
        if anchor in FITTED_BASH_TITLES:
            full = FITTED_BASH_FRAME.sub(r"\1", full)
            visible = FITTED_BASH_FRAME.sub(r"\1", visible)
        full = re.sub(r"^\s*[│┃] ", "", full)
        visible = re.sub(r"^\s*[│┃] ", "", visible)
        if full.strip() and not visible.strip():
            body.append(None)
            continue
        if full != visible:
            return False
        body.append(visible)
    command_rows = [i for i, line in enumerate(body) if line and line.strip()]
    if not command_rows or (has_description and None not in body):
        return False
    field = body[command_rows[0]:command_rows[-1] + 1]
    return None not in field and dedent("\n".join(line or "" for line in field)) == command.strip("\n")


def read_top_priority_attempt(path: Path) -> TopPriorityAttempt:
    raw = cast(object, json.loads(path.read_text(encoding="utf-8")))
    match raw:
        case {"session": str(), "agent": str(), "tool": str(), "command": str(), "transcript": str(),
              "refused": bool(), "result_seen": bool(), "caller_sent": bool(), "push_sent": bool()}:
            attempt = cast(TopPriorityAttempt, raw)
            if attempt.get("escaped") is not True or not attempt.get("dialog"):
                attempt["escaped"] = False
                if not attempt.get("unanswered"):
                    attempt["refused"] = attempt["result_seen"] = False
            return attempt
        case _:
            raise ValueError("invalid top priority attempt")


def save_top_priority_attempt(path: Path, attempt: TopPriorityAttempt) -> None:
    write_text_atomic(path, json.dumps(attempt) + "\n", new_file_mode=0o600)


def log_decision(agent: str, subject: str, decision: str) -> None:
    """Keep one decision on a permission prompt: notifier.sh copies a marked line to the watcher's fire.log."""
    print(f"{FIRE_LOG_MARK}{agent}: {subject}: {decision}", file=sys.stderr)


def log_skip(agent: str, subject: str, reason: str, last: str) -> None:
    """Log each new reason that keeps a prompt open."""
    if reason != last:
        log_decision(agent, subject, f"not refused: {reason}")


def save_top_priority_skip(path: Path, attempt: TopPriorityAttempt, reason: str, now: float,
                           *, screen: tuple[str, ...] = (), logged: bool = True) -> None:
    reason = " ".join(reason.splitlines())
    subject = "delegate" if attempt.get("delegate_to") else "top priority"
    print(f"stall-watch: {attempt['agent']}: {subject} prompt: {reason}", file=sys.stderr)
    # A sent Escape and a refusal have their own lines, so later checks add none.
    if logged and not (attempt["escaped"] or attempt["refused"]):
        log_skip(attempt["agent"], f"{subject} prompt", reason, attempt.get("last_logged", ""))
        attempt["last_logged"] = reason
    attempt["last_skip"] = reason
    attempt["last_skip_at"] = now
    if screen:
        attempt["last_screen"] = "\n".join(screen)
    else:
        _ = attempt.pop("last_screen", None)
    save_top_priority_attempt(path, attempt)


def watch_top_priority_prompt(agent: str, place: unit_lookup.Place, pane: str, session: str, pid: int,
                              call: PendingTool, command: str, now: float, delay: float, deadline: float,
                              *, blocked: bool = True, inspection_error: str = "", delegate_to: str = "") -> None:
    """Save the call, then refuse it only while the named pane still shows its prompt.

    When blocked is false, the watcher found no prompt or could not look, so fire.log gets no reason.
    """
    if not call.id or call.transcript is None or pid <= 0:
        return
    identity = hashlib.sha256(f"{session}\0{call.id}".encode()).hexdigest()
    folder = STATE_DIR / "top-priority"
    path = folder / f"{identity}.json"
    try:
        attempt = read_top_priority_attempt(path)
    except FileNotFoundError:
        attempt = TopPriorityAttempt(session=session, agent=agent, tool=call.id, command=command,
                                     transcript=str(call.transcript), refused=False, result_seen=False,
                                     caller_sent=False, push_sent=False, escaped=False)
        if delegate_to:
            attempt["delegate_to"] = delegate_to
        folder.mkdir(exist_ok=True)
        save_top_priority_attempt(path, attempt)
    started = claude_started(pid, session)
    if credential_prompt(pane):
        save_top_priority_skip(path, attempt, "pane shows a credential prompt", now)
        return
    if started is not None and call.started < started:
        save_top_priority_skip(path, attempt, "call started before the current Claude process", now, logged=blocked)
        return
    if attempt["refused"] or attempt["escaped"]:
        save_top_priority_skip(path, attempt, REFUSAL_ALREADY_RECORDED if attempt["refused"] else ESCAPE_ALREADY_SENT, now)
        return
    if inspection_error:
        save_top_priority_skip(path, attempt, inspection_error, now, logged=blocked)
        return
    if time.monotonic() >= deadline:
        save_top_priority_skip(path, attempt, "pane inspection deadline exhausted", now, logged=blocked)
        return
    if not blocked:
        save_top_priority_skip(path, attempt, "producer pane is not blocked", now, logged=False)
        return
    if now - call.started < delay:
        save_top_priority_skip(path, attempt, "stall delay has not elapsed", now,
                               screen=permission_screen(pane, claude=True), logged=False)
        return
    labels = [line.strip(FRAME) for line in pane.splitlines()[-PROMPT_LINES:]]
    layout = bash_permission_layout(labels)
    if layout is None:
        save_top_priority_skip(path, attempt, "Bash prompt layout missing", now)
        return
    screen, unread = read_permission(pane, claude=True)
    if not screen:
        save_top_priority_skip(path, attempt, "Bash prompt choices missing" + (f": {unread}" if unread else ""), now)
        return

    failure = ""
    visible_screen: tuple[str, ...] = ()
    client = herdr.Herdr(place.session)

    def confirm() -> bool:
        nonlocal failure, visible_screen
        if pending_tool(session) != call:
            failure = "the pending Bash call changed"
            return False
        recent = read_place(place, PROMPT_LINES, joined=False, deadline=deadline)
        fresh = read_place(place, PROMPT_LINES, joined=True, ansi=True, deadline=deadline)
        visible = visible_permission(client, place.pane, deadline)
        for sample in (visible, recent, fresh):
            if credential_prompt(sample):
                failure = "pane shows a credential prompt"
                return False
        visible_screen = permission_screen(visible, claude=True)
        description = call.input.get("description")
        if (visible_screen and visible_screen == permission_screen(recent, claude=True)
                and permission_screen(fresh, claude=True) == screen and top_priority_screen(
            fresh, command, has_description=isinstance(description, str) and bool(description.strip())
        )):
            return True
        failure = "the screen does not match the pending Bash call"
        return False

    try:
        with operation_deadline.within(deadline):
            client.send_keys(place.pane, "Escape", target=session, expected_text=layout[2], confirm=confirm)
    except (OSError, ValueError, HerdrFailure, subprocess.SubprocessError) as error:
        reason = f"{error}: {failure}" if failure else str(error)
        save_top_priority_skip(path, attempt, reason, now)
        return
    dialog = DialogProof(mux=place.session, pane=place.pane, screen=dialog_signature(visible_screen))
    save_top_priority_attempt(path, {**attempt, "escaped": True, "dialog": dialog})
    log_decision(agent, "delegate prompt" if delegate_to else "top priority prompt", "Escape sent")


def top_priority_result(attempt: TopPriorityAttempt) -> TopPriorityResult | None:
    """Read the matching result and distinguish refusals without an answer."""
    return claude_permission_result(Path(attempt["transcript"]), attempt["tool"])


def claude_permission_result(path: Path, tool: str) -> TopPriorityResult | None:
    for line in lines_from_end(path):
        operation_deadline.check()
        if b'"tool_result"' not in line and b'"tool_use"' not in line:
            continue
        fields = transcript_fields(line)
        if fields is None:
            continue
        entry = cast(TranscriptEntry, cast(object, fields))
        for block in blocks_of(entry):
            if entry.get("type") == "assistant" and block.get("type") == "tool_use" and block.get("id") == tool:
                return None
            if (entry.get("type") != "user" or block.get("type") != "tool_result"
                    or block.get("tool_use_id") != tool):
                continue
            if block.get("is_error") is not True or fields.get("toolDenialAfterRun") is True:
                return TopPriorityResult.OTHER
            body = block.get("content")
            reason = body.removeprefix("<tool_use_error>").strip().lower() if isinstance(body, str) else ""
            denial = entry.get("toolDenialKind")
            if denial == "automode-blocked" or reason.startswith(rca.CLASSIFIER_REFUSAL.lower()):
                return TopPriorityResult.CLASSIFIER
            decision = fields.get("permissionDecision")
            if ((isinstance(decision, dict) and cast(dict[str, object], decision).get("source") == "user_reject")
                    or fields.get("userFeedback") or fields.get("toolDenialFromHost") is True
                    or fields.get("interruptedByShutdown") is True):
                return TopPriorityResult.OTHER
            unanswered = fields.get("toolDenialUnanswered")
            if (unanswered is True or unanswered == "stream-closed"
                    or reason.startswith(("permission request timed out", "the permission request timed out"))):
                return TopPriorityResult.OTHER if denial == "user-rejected" else TopPriorityResult.UNANSWERED
            if denial == "user-rejected" and fields.get("toolDenialBeforeRun") is True:
                return TopPriorityResult.REFUSED
            return TopPriorityResult.OTHER
    return None


def codex_permission_result(path: Path, tool: str, approval: str) -> TopPriorityResult | None:
    """Require a structured decline. Codex output text alone does not prove refusal."""
    declined = False
    request_seen = False
    for line in lines_from_end(path):
        operation_deadline.check()
        record = transcript_fields(line) or {}
        data = record.get("payload")
        if not isinstance(data, dict):
            continue
        fields = cast(dict[str, object], data)
        kind = fields.get("type")
        if kind == "item_completed" and isinstance(item := fields.get("item"), dict):
            body = cast(dict[str, object], item)
            if body.get("id") == tool and body.get("type") in ("command_execution", "file_change"):
                if body.get("status") != "declined" or body.get("exit_code") not in (None, -1):
                    return TopPriorityResult.OTHER
                declined = True
        if fields.get("call_id") != tool:
            continue
        if kind in ("exec_command_begin", "patch_apply_begin"):
            return TopPriorityResult.OTHER
        if kind in ("exec_command_end", "patch_apply_end"):
            if fields.get("status") != "declined" or fields.get("success") is True:
                return TopPriorityResult.OTHER
            declined = True
        if kind in ("exec_approval_request", "apply_patch_approval_request", "request_permissions") and not request_seen:
            request_seen = True
            if approval and fields.get("approval_id") != approval:
                return TopPriorityResult.OTHER
            if not declined:
                return None
        if kind in ("function_call", "custom_tool_call"):
            return TopPriorityResult.REFUSED if declined and (request_seen or not approval) else None
    return None


def delegate_delivery_recorded(attempt: TopPriorityAttempt) -> bool:
    from scripts.production.delegate import recorded_delivery

    for line in lines_from_end(Path(attempt["transcript"])):
        operation_deadline.check()
        if b'"tool_use"' not in line:
            continue
        entry = transcript_entry(line)
        if entry.get("type") == "assistant" and any(
            block.get("type") == "tool_use" and block.get("id") == attempt["tool"] for block in blocks_of(entry)
        ):
            started = datetime.fromisoformat(entry.get("timestamp", ""))
            if started.utcoffset() is not None:
                return recorded_delivery(attempt["session"], started)
            break
    raise ValueError("cannot confirm the delegate call start")


def queue_top_priority_deliveries(pending: list[Delivery], deadline: float) -> None:
    for path in sorted((STATE_DIR / "top-priority").glob("*.json")):
        if time.monotonic() >= deadline:
            return
        try:
            attempt = read_top_priority_attempt(path)
            delegate_to = attempt.get("delegate_to", "")
            subject = "delegate" if delegate_to else "top priority"
            delivered = attempt["caller_sent"] and attempt["push_sent"]
            if delivered and attempt["result_seen"]:
                path.unlink()
                continue
            if not attempt["result_seen"]:
                try:
                    with operation_deadline.within(deadline):
                        result = top_priority_result(attempt)
                except FileNotFoundError:
                    result = None
                if result is None:
                    continue
                unanswered_priority = not delegate_to and result is TopPriorityResult.UNANSWERED
                watcher_refusal = attempt["escaped"] and "dialog" in attempt and result is TopPriorityResult.REFUSED
                if delivered or not (unanswered_priority or watcher_refusal):
                    if not delivered:
                        log_decision(attempt["agent"], f"{subject} prompt", f"no refusal notice: {result.value}")
                    path.unlink()
                    continue
                if "dialog" in attempt and not departed_dialog(attempt["dialog"], claude=True, deadline=deadline):
                    continue
                attempt["unanswered"] = result is TopPriorityResult.UNANSWERED
                attempt["result_seen"] = True
                attempt["refused"] = True
                save_top_priority_attempt(path, attempt)
                log_decision(attempt["agent"], f"{subject} prompt", "refused" if watcher_refusal
                             else "refused by Claude Code: no answer came")
            if delegate_to:
                with operation_deadline.within(deadline):
                    if delegate_delivery_recorded(attempt):
                        path.unlink()
                        continue
            key = f"stall-watch:{subject.replace(' ', '-')}:{path.stem}"
            if not attempt["caller_sent"]:
                text = (DELEGATE_REFUSAL.format(command=attempt["command"], target=delegate_to) if delegate_to
                        else TOP_PRIORITY_REFUSAL.format(command=attempt["command"]))
                if attempt.get("unanswered"):
                    text = text.replace("stall-watch refused your", "Claude Code refused your unanswered", 1)
                command = session_send.send_argv("--to", f"session:{attempt['session']}", "--from", SENDER,
                                                 "--key", key, "--text", text, send_script=SEND, urgent=True)
                pending.append(Delivery(path, "top-priority-caller", command))
            if not attempt["push_sent"]:
                rendered = (push_texts.render(DELEGATE_TEXT_ID, producer=attempt["agent"], agent=delegate_to)
                            if delegate_to else push_texts.render(TOP_PRIORITY_TEXT_ID, agent=attempt["agent"]))
                command = push_texts.user_send_argv(rendered, sender=SENDER, key=key, send_script=SEND)
                pending.append(Delivery(path, "top-priority-push", command))
        except (OSError, ValueError, HerdrFailure, subprocess.SubprocessError) as error:
            print(f"stall-watch: top priority attempt {path}: {error}", file=sys.stderr)


def check_top_priority_prompt(name: str, place: unit_lookup.Place, pane: str, session: str, pid: int,
                              call: PendingTool | None, now: float, delay: float, deadline: float,
                              *, blocked: bool = True, inspection_error: str = "", producer: bool = False) -> bool:
    if call is None:
        return False
    delegate = delegate_command(call) if producer else None
    command, delegate_to = delegate if delegate is not None else (top_priority_command(call), "")
    if command is None:
        return False
    try:
        watch_top_priority_prompt(name, place, pane, session, pid, call, command, now, delay, deadline,
                                  blocked=blocked, inspection_error=inspection_error, delegate_to=delegate_to)
    except (OSError, ValueError) as error:
        subject = "delegate" if delegate_to else "top priority"
        print(f"stall-watch: {name}: {subject} attempt: {error}", file=sys.stderr)
    return True


def save_prompt_skip(watch: WatchedUnit | WatchedShowrunner, prompt: PromptWait, reason: str, now: float,
                     *, screen: tuple[str, ...] = ()) -> None:
    reason = " ".join(reason.splitlines())
    print(f"stall-watch: {watch.name}: permission refusal: {reason}", file=sys.stderr)
    # A sent Escape has its own line, so later checks add none.
    if not prompt.get("escaped"):
        log_skip(watch.name, "permission prompt", reason, prompt.get("last_skip", ""))
    prompt["last_skip"] = reason
    prompt["last_skip_at"] = now
    if screen:
        prompt["last_screen"] = "\n".join(screen)
    else:
        _ = prompt.pop("last_screen", None)
    save_prompt(watch.prompt_path, prompt)


def record_credential_skip(watch: WatchedUnit | WatchedShowrunner, place: unit_lookup.Place, pane: str,
                           session: str, pid: int, now: float, observed_at: float, deadline: float, *,
                           claude: bool, producer: bool = False) -> None:
    call = pending_tool(session) if claude else codex_pending_tool(session)
    if not check_top_priority_prompt(watch.name, place, pane, session, pid, call, now, 0, deadline, producer=producer):
        prompt = read_prompt(watch.prompt_path, now, session, watch.prompt_key, observed_at, call, claude=claude)
        save_prompt_skip(watch, prompt, "pane shows a credential prompt", now)


def queue_prompt(watch: WatchedUnit | WatchedShowrunner, recipient: PromptRecipient | NoPromptRecipient,
                 pane: str, session_id: str, observed_at: float, now: float, zone: ZoneInfo,
                 alert_seconds: float, grace: float, pending: list[Delivery], *,
                 place: unit_lookup.Place, pid: int, deadline: float, claude: bool = True,
                 alerts: bool = True, producer: bool = False) -> None:
    if credential_prompt(pane):
        record_credential_skip(watch, place, pane, session_id, pid, now, observed_at, deadline,
                               claude=claude, producer=producer)
        return
    call = pending_tool(session_id) if claude else codex_pending_tool(session_id)
    if check_top_priority_prompt(watch.name, place, pane, session_id, pid, call, now, alert_seconds + grace,
                                 deadline, producer=producer):
        if (retire := end_prompt(watch)) is not None:
            pending.append(retire)
        return
    # Claude normally clears prompts with a countdown before the stall delay.
    automatic = auto_denied(pane)
    if automatic and not permission_screen(pane, claude=claude):
        if (retire := end_prompt(watch)) is not None:
            pending.append(retire)
        return
    screen, unread = read_permission(pane, claude=claude)
    signature = dialog_signature(screen) if screen else ""
    prompt = read_prompt(watch.prompt_path, now, session_id, watch.prompt_key, observed_at, call, screen=signature,
                         claude=claude)
    if prompt["retiring"]:
        save_prompt(watch.prompt_path, prompt)
        pending.append(retire_key(watch.prompt_path, prompt["key"]))
        return
    if prompt.get("escaped"):
        save_prompt_skip(watch, prompt, ESCAPE_ALREADY_SENT, now, screen=screen)
        return
    save_prompt(watch.prompt_path, prompt)
    started = claude_started(pid, session_id) if claude and call is not None and screen else None
    since = max(prompt["since"], started) if started is not None else prompt["since"]
    call_still_pending = call is not None or not prompt["tool"]
    if now - since >= alert_seconds + grace:
        if not call_still_pending:
            save_prompt_skip(watch, prompt, "the call of the prompt is no longer pending", now)
        elif not screen:
            save_prompt_skip(watch, prompt, unread or "the pane shows no complete permission prompt", now)
        elif refuse_permission_prompt(watch, prompt, screen, place, call, now, claude=claude, deadline=deadline):
            return
    if alerts and not automatic and now - prompt["since"] >= alert_seconds and switch.allowed(PROMPT_ALERT):
        if isinstance(recipient, PromptRecipient) and "told" not in prompt:
            pending.append(prompt_owner(watch, recipient, pane, prompt, call))
        if not prompt["alerted"] and now - prompt["since"] >= alert_seconds + grace:
            pending.append(prompt_alert(watch, pane, prompt, zone, call))


def refuse_permission_prompt(watch: WatchedUnit | WatchedShowrunner, prompt: PromptWait, screen: tuple[str, ...],
                             place: unit_lookup.Place, call: PendingTool | None, now: float,
                             *, claude: bool, deadline: float) -> bool:
    session_id = prompt["session_id"]
    client = herdr.Herdr(place.session)
    failure = ""
    visible_screen: tuple[str, ...] = ()

    def confirm() -> bool:
        nonlocal failure, visible_screen
        current = pending_tool(session_id) if claude else codex_pending_tool(session_id, call.transcript if call else None)
        if current != call:
            return False
        recent = read_place(place, PROMPT_LINES, joined=False, deadline=deadline)
        fresh = read_place(place, PROMPT_LINES, joined=True, ansi=True, deadline=deadline)
        visible = visible_permission(client, place.pane, deadline)
        for sample in (visible, recent, fresh):
            if credential_prompt(sample):
                failure = "pane shows a credential prompt"
                return False
        visible_screen = permission_screen(visible, claude=claude)
        return (bool(visible_screen) and visible_screen == permission_screen(recent, claude=claude)
                and screen == permission_screen(fresh, claude=claude))

    try:
        with operation_deadline.within(deadline):
            client.send_keys(place.pane, "Escape", target=session_id, confirm=confirm)
    except (OSError, ValueError, HerdrFailure, subprocess.SubprocessError) as error:
        save_prompt_skip(watch, prompt, f"{error}: {failure}" if failure else str(error), now)
        return False
    prompt["escaped"] = True
    # A dialog that stays after Escape waits a new prompt_alert_seconds.
    _ = prompt.pop("refusal_failed_at", None)
    save_prompt(watch.prompt_path, prompt)
    log_decision(watch.name, "permission prompt", "Escape sent")
    if call is not None and call.id and call.transcript is not None:
        identity = hashlib.sha256(f"{session_id}\0{prompt['created']}\0{prompt['tool']}".encode()).hexdigest()
        address = f"{'session' if claude else 'codex'}:{session_id}"
        dialog = DialogProof(mux=place.session, pane=place.pane, screen=dialog_signature(visible_screen))
        notice = {"address": address, "tool": call.id, "transcript": str(call.transcript),
                  "approval": call.approval_id, "dialog": dialog, "agent": watch.name}
        path = STATE_DIR / f"{identity}.refusal.json"
        write_text_atomic(path, json.dumps(notice) + "\n", new_file_mode=0o600)
    return True


def refused_agent(notice: object) -> str:
    match notice:
        case {"agent": str(agent)}:
            return agent
        case _:
            return "unnamed agent"


def queue_permission_refusals(pending: list[Delivery], deadline: float) -> None:
    for path in sorted(STATE_DIR.glob("*.refusal.json")):
        if time.monotonic() >= deadline:
            return
        try:
            raw = cast(object, json.loads(path.read_text(encoding="utf-8")))
            match raw:
                case {"address": str(address), "tool": str(tool), "transcript": str(transcript), "approval": str(approval),
                      "dialog": {"mux": str(mux), "pane": str(pane), "screen": str(screen)}}:
                    dialog = DialogProof(mux=mux, pane=pane, screen=screen)
                case _:
                    path.unlink()
                    continue
            claude = address.startswith("session:")
            with operation_deadline.within(deadline):
                result = (claude_permission_result(Path(transcript), tool) if claude else
                          codex_permission_result(Path(transcript), tool, approval))
            if result is None:
                continue
            if result is not TopPriorityResult.REFUSED:
                path.unlink()
                log_decision(refused_agent(raw), "permission prompt", f"no refusal notice: {result.value}")
                continue
            if not departed_dialog(dialog, claude=claude, deadline=deadline):
                continue
            command = session_send.send_argv("--to", address, "--from", SENDER,
                                             "--key", f"stall-watch:refused:{path.stem}", "--once-per-key",
                                             "--text", PROMPT_REFUSED_TEXT, send_script=SEND, urgent=False)
            pending.append(Delivery(path, "permission-refused", command))
        except (OSError, ValueError, HerdrFailure, subprocess.SubprocessError) as error:
            print(f"stall-watch: permission refusal {path}: {error}", file=sys.stderr)


def saved_stretch(path: Path) -> Stretch:
    old = cast(Stretch, json.loads(path.read_text(encoding="utf-8")))
    _ = old.setdefault("reported_status", "")
    return old


def read_stretch(path: Path, pane_hash: str, now: float, restart_age_seconds: float | None) -> Stretch:
    try:
        # The unit can work while the watch misses it.
        if restart_age_seconds is not None and now - path.stat().st_mtime > restart_age_seconds:
            return Stretch(pane_hash=pane_hash, since=now, bump_sent=False, tell_sent=False, reported_status="")
        old = saved_stretch(path)
        if (old["pane_hash"] == pane_hash or old["bump_sent"] or old["tell_sent"]
                or old.get("reported_status") or "login_since" in old):
            return old
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return Stretch(pane_hash=pane_hash, since=now, bump_sent=False, tell_sent=False,
                   reported_status="")


def save_stretch(path: Path, stretch: Stretch) -> None:
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    _ = temporary.write_text(json.dumps(stretch) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    identity, separator, generation = path.stem.rpartition(".")
    if separator and generation.isascii() and generation.isdecimal():
        for previous in path.parent.glob(f"{identity}.*.json"):
            _, _, old_generation = previous.stem.rpartition(".")
            if old_generation.isascii() and old_generation.isdecimal() and int(old_generation) < int(generation):
                try:
                    previous.unlink(missing_ok=True)
                except OSError as error:
                    print(f"stall-watch: cannot remove old stretch {previous}: {error}", file=sys.stderr)


def _send_address(route: str) -> str:
    """Add the address prefix to a socket path. A staff or Codex address already has its prefix."""
    return route if route.startswith(("staff:", "codex:")) else f"uds:{route}"


def delivery(path: Path, kind: str, route: str, key: str, text: str, *, generation: int = 0) -> Delivery:
    address = _send_address(route)
    qualification = ("--owner-generation", str(generation)) if generation else ()
    receipt = ("--delivery-id", key) if address.startswith("staff:") else ()
    return Delivery(path, kind, session_send.send_argv("--to", address, "--from", "stall-watch",
                                 "--key", key, "--text", text, *qualification, *receipt, send_script=SEND, urgent=False))


def _showrunner_route(configured: showrunners.Showrunner, record: staff.StaffSnapshot) -> str:
    """Return the socket, or the staff or Codex address, that receives messages for the showrunner."""
    address = configured.get("address", "")
    route = configured["socket"] or address
    row = record.by_id(staff.StaffId(address.removeprefix("staff:"))) if address.startswith("staff:") else None
    if row is None:
        try:
            row = staff.showrunner_owner(configured["name"], record)
        except ValueError:
            return route
    if is_test_kind(row.kind):
        match staff.resolve_owner(record, row.id):
            case staff.StaffOwner():
                return f"staff:{row.id}"
            case staff.LegacyOwner():
                pass
            case _:
                return ""
    return route


def notice_handed_off(result: subprocess.CompletedProcess[str]) -> bool:
    """A queued, kept or repeat-held notice reaches the session later, so the stretch sends it once."""
    reply = send_outcome(result.returncode, result.stdout)
    return isinstance(reply, ConfirmedSendOutcome) and (handoff_wait(reply.header) is not None
                                                       or repeat_guard_held(reply.header))


def send_all(pending: list[Delivery], now: float, *, deadline: float = math.inf,
             limits: SenderLimits | None = None) -> None:
    """Start every relay and alert retire in its own group, with bounded batch and cleanup waits.

    After the batch, each prompt alert that went out opens its rca.py case. A retire that fails keeps
    its prompt state, so the next tick tries it again and sends no new alert.
    """
    if limits is None:
        limits = sender_configuration().limits
    batch_deadline = min(time.monotonic() + limits.batch_seconds, deadline - limits.cleanup_seconds)
    cleanup_deadline = min(deadline, batch_deadline + limits.cleanup_seconds)
    started: list[tuple[Delivery, subprocess.Popen[str]]] = []
    for item in pending:
        try:
            started.append((item, subprocess.Popen(item.command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                                   text=True, start_new_session=True)))
        except OSError as error:
            print(f"stall-watch: {item.kind}: {error}", file=sys.stderr)
    for item, process in started:
        result = finish_process(process, batch_deadline, cleanup_deadline)
        if isinstance(result, CommandFailure):
            print(f"stall-watch: {item.kind}: send {result.reason}", file=sys.stderr)
            continue
        if item.kind in ("top-priority-caller", "top-priority-push"):
            outcome = send_outcome(result.returncode, result.stdout)
            handed_off = (item.kind == "top-priority-caller" and isinstance(outcome, ConfirmedSendOutcome)
                          and handoff_wait(outcome.header) is not None)
            if result.returncode == 0 or handed_off:
                try:
                    attempt = read_top_priority_attempt(item.state_path)
                    if item.kind == "top-priority-caller":
                        attempt["caller_sent"] = True
                    else:
                        attempt["push_sent"] = True
                    save_top_priority_attempt(item.state_path, attempt)
                except (OSError, ValueError) as error:
                    print(f"stall-watch: {item.kind}: save delivery: {error}", file=sys.stderr)
                continue
        if result.returncode != 0 and not (item.kind in ("bump", "tell") and notice_handed_off(result)):
            print(f"stall-watch: {item.kind}: {failure_detail(result)}", file=sys.stderr)
            continue
        if item.kind == "permission-refused":
            try:
                agent = refused_agent(cast(object, json.loads(item.state_path.read_text(encoding="utf-8"))))
                item.state_path.unlink(missing_ok=True)
                log_decision(agent, "permission prompt", "refused: the session has the notice")
            except (OSError, ValueError) as error:
                print(f"stall-watch: permission refusal {item.state_path}: {error}", file=sys.stderr)
            continue
        if item.kind == "retire":
            prompt = saved_prompt(item.state_path)
            next_dialog = prompt.pop("next_dialog", None) if prompt is not None else None
            if prompt is not None and "case_pending" in prompt:
                # Move the saved report atomically so new prompts never wait for an old case.
                case_id = hashlib.sha256(json.dumps(prompt["case_pending"]._asdict(), sort_keys=True).encode()).hexdigest()
                case_path = STATE_DIR / f"{case_id}.case.json"
                if next_dialog is None:
                    _ = item.state_path.replace(case_path)
                else:
                    save_prompt(case_path, prompt)
            elif next_dialog is None:
                item.state_path.unlink(missing_ok=True)
            if prompt is not None and next_dialog is not None:
                save_prompt(item.state_path, PromptWait(session_id=prompt["session_id"], key=prompt["key"],
                                                       tool=prompt["tool"], alerted=False, retiring=False,
                                                       **next_dialog))
            continue
        if item.kind == "alert":
            prompt = saved_prompt(item.state_path)
            if prompt is None:
                continue
            prompt["alerted"] = True
            if item.report is not None:
                prompt["case_pending"] = item.report
            save_prompt(item.state_path, prompt)
            continue
        if item.kind == "prompt-owner":
            prompt = saved_prompt(item.state_path)
            if prompt is None:
                continue
            prompt["told"] = now
            save_prompt(item.state_path, prompt)
            continue
        stretch = cast(Stretch, json.loads(item.state_path.read_text(encoding="utf-8")))
        if item.kind == "bump":
            stretch["bump_sent"] = True
        else:
            stretch["tell_sent"] = True
        save_stretch(item.state_path, stretch)
    retry_cases(now, deadline=deadline)


def retry_cases(now: float, *, deadline: float = math.inf) -> None:
    """Finish case creation independently of whether its prompt or sent alert still exists."""
    for path in [*STATE_DIR.glob("*.prompt.json"), *STATE_DIR.glob("*.case.json")]:
        prompt = saved_prompt(path)
        if prompt is None or "case_pending" not in prompt:
            continue
        result = rca.open_case(prompt["case_pending"], datetime.fromtimestamp(now, ZoneInfo("UTC")), defer_owner=True, deadline=deadline)
        print(result)
        if result.startswith(("rca: opened ", "rca: joined ")):
            del prompt["case_pending"]
            if path.name.endswith(".case.json"):
                path.unlink(missing_ok=True)
            else:
                save_prompt(path, prompt)


def pane_budget_left(name: str, deadline: float) -> bool:
    """Expired inspection never changes a unit's saved prompt or idle stretch."""
    if time.monotonic() < deadline:
        return True
    print(f"stall-watch: {name}: pane inspection deadline exhausted; state retained", file=sys.stderr)
    return False


@dataclass
class InspectionReport:
    """The decision printed for one attempted pane inspection."""

    decision: str = "inspection incomplete"


@contextmanager
def inspection_report(production_name: str, name: str) -> Generator[InspectionReport, None, None]:
    """Write one log line without entering a delivery path."""
    report = InspectionReport()
    try:
        yield report
    finally:
        print(f"inspected {production_name}/{name}: {report.decision}")


def watched_showrunner(row: staff.StaffRow, record: staff.StaffSnapshot) -> WatchedShowrunner:
    parent = record.parent_of(row)
    return WatchedShowrunner(row.id, parent.name if parent is not None else row.name, row.name,
                             STATE_DIR / f"{row.id}.prompt.json", prompt_key(row.id))


def registered_prompt_work(record: staff.StaffSnapshot, observed: session_staff.SessionLabelObservations,
                           pending: list[Delivery], deadline: float, *,
                           inspected_units: set[staff.StaffId], scan_started: float) -> list[PromptInspection]:
    work: list[PromptInspection] = []
    for row in record.rows:
        if row.kind not in ("showrunner", "test_showrunner", "producer", "test_producer",
                            "worker", "test_worker", "unit", "test_unit") or row.awaits_legacy_removal:
            continue
        if row.id in inspected_units:
            continue
        if is_test_kind(row.kind) and isinstance(row.ownership, staff.RecordedOwnership):
            ownership = staff.resolve_owner(record, row.id)
            if isinstance(ownership, (staff.OwnerFenced, staff.OwnerUnproved)):
                continue
            if isinstance(ownership, staff.StaffOwner) and (
                    staff.worktree_host(ownership.host) == staff.worktree_host(machine_name())):
                owner = observed.checked_conversation(ownership.native_session)
                if isinstance(owner, session_staff.ProvedLiveUnit) and isinstance(owner.owner, session_staff.LabeledSession):
                    if (ownership.family == "claude") != isinstance(owner.owner.claude, unit_lookup.LiveClaude):
                        continue
            else:
                owner = session_staff.ProvedAbsentUnit()
        else:
            owner = observed.checked_conversation(row.current_session)
        if isinstance(owner, session_staff.ProvedLiveUnit) and isinstance(owner.owner, session_staff.LabeledSession):
            claude = owner.owner.claude
            work.append(PromptInspection(row, owner.owner.place,
                                         claude.pid if isinstance(claude, unit_lookup.LiveClaude) else 0,
                                         isinstance(claude, unit_lookup.LiveClaude)))
        elif not isinstance(owner, session_staff.UnknownUnit) and time.monotonic() < deadline:
            watch = watched_showrunner(row, record)
            try:
                if watch.prompt_path.exists() and not any(item.state_path == watch.prompt_path for item in pending):
                    if (retire := end_prompt(watch, absent_at=scan_started)) is not None:
                        pending.append(retire)
            except OSError as error:
                print(f"stall-watch: showrunner {row.name}: retire prompt: {error}", file=sys.stderr)
    return work


def refusal_failure_recipient(row: staff.StaffRow, record: staff.StaffSnapshot) -> duty_alert.Recipient:
    """Choose who hears that the watcher cannot refuse the question of this producer or worker."""
    if row.kind == "worker":
        if (parent := record.parent_of(row)) is None:
            raise tunables.Unusable("the worker has no staff parent")
        return duty_alert.Recipient(parent.id)
    duty = staff.Duty.MISSING_AGENT_QUESTIONS
    recipient = duty_alert.recipient(duty, record)
    # An agent that waits at its own prompt cannot answer.
    if recipient.staff_id == row.id:
        recipient = duty_alert.Recipient(duty_alert.default_owner(duty, record))
    if recipient.staff_id == row.id:
        raise tunables.Unusable("the default owner is the producer that waits")
    return recipient


def queue_refusal_failure(row: staff.StaffRow, watch: WatchedUnit | WatchedShowrunner, record: staff.StaffSnapshot,
                          now: float, zone: ZoneInfo, alert_seconds: float, pending: list[Delivery]) -> None:
    """Send one notice when the refusal of a question still fails alert_seconds after its first failure."""
    prompt = saved_prompt(watch.prompt_path)
    # A skip saved in this pass means that the refusal failed in this pass.
    if prompt is None or prompt.get("last_skip_at") != now or "told" in prompt:
        return
    if "refusal_failed_at" not in prompt:
        prompt["refusal_failed_at"] = now
        save_prompt(watch.prompt_path, prompt)
    if now - prompt["refusal_failed_at"] < alert_seconds or not switch.allowed(PROMPT_ALERT):
        return
    try:
        recipient = refusal_failure_recipient(row, record)
    except (OSError, ValueError) as error:
        print(f"stall-watch: {watch.name}: no recipient for the failed refusal: {error}", file=sys.stderr)
        return
    reason = prompt.get("last_skip", "")
    # The unknown line itself can hold command text.
    reason = UNREAD_LAST_LINE if reason.startswith(UNREAD_LAST_LINE) else reason
    since = datetime.fromtimestamp(prompt["since"], zone).strftime("%H:%M %Z")
    text = recipient.message(f"{watch.name} on {machine_name()} waits at a permission prompt since {since}. "
                             + f"stall-watch could not refuse the prompt. Reason: {reason}.")
    pending.append(Delivery(watch.prompt_path, "prompt-owner", session_send.send_argv(
        "--to", recipient.address, "--from", SENDER, "--key", f"{watch.prompt_key}:owner:{prompt['created']}",
        "--once-per-key", "--text", text, send_script=SEND, urgent=False)))


def watch_registered_prompt(inspection: PromptInspection, watch: WatchedUnit | WatchedShowrunner,
                            record: staff.StaffSnapshot, now: float, deadline: float,
                            alert_seconds: float, grace: float, pending: list[Delivery]) -> None:
    row = inspection.row
    observed_at = time.time()
    producer = row.kind in ("producer", "test_producer")
    pane = ""
    inspection_error = ""
    try:
        pane = read_place(inspection.place, 400, joined=True, deadline=deadline).strip()
        if time.monotonic() >= deadline:
            if not producer:
                _ = pane_budget_left(row.name, deadline)
                return
            state = herdr.AgentStatus.UNKNOWN
        else:
            visible = prompt_on_screen(pane) if inspection.claude else permission_screen(pane, claude=False)
            state = BLOCKED if visible else agent_status(inspection.place, deadline=deadline)
    except (OSError, HerdrFailure) as error:
        if not producer:
            print(f"stall-watch: {row.name}: {error}", file=sys.stderr)
            return
        inspection_error = f"pane inspection failed: {error}"
        state = herdr.AgentStatus.UNKNOWN
    if credential_prompt(pane):
        record_credential_skip(watch, inspection.place, pane, row.current_session, inspection.pid, now,
                               observed_at, deadline, claude=inspection.claude, producer=producer)
        return
    blocked = prompt_waits_offscreen(state, row.current_session, inspection.pid, claude=inspection.claude)
    if producer and not blocked:
        call = pending_tool(row.current_session) if inspection.claude else None
        handled = check_top_priority_prompt(row.name, inspection.place, pane, row.current_session, inspection.pid,
                                            call, now, alert_seconds + grace, deadline, blocked=False,
                                            inspection_error=inspection_error, producer=True)
        if not handled and inspection_error:
            print(f"stall-watch: {row.name}: {inspection_error}", file=sys.stderr)
    if not pane_budget_left(row.name, deadline):
        return
    if not blocked:
        if row.kind in ("showrunner", "test_showrunner"):
            print(f"inspected {row.kind.removeprefix('test_')} {row.name}: no permission prompt")
        if state != herdr.AgentStatus.UNKNOWN and (retire := end_prompt(watch)) is not None:
            pending.append(retire)
        return
    print(f"inspected {row.kind.removeprefix('test_')} {row.name}: permission prompt")
    alerts = row.kind in ("showrunner", "test_showrunner")
    try:
        zone = user_zone()
    except (OSError, ValueError) as error:
        print(f"stall-watch: {row.name}: {error}", file=sys.stderr)
        zone = ZoneInfo("UTC")
        alerts = False
    parent = record.parent_of(row)
    recipient: PromptRecipient | NoPromptRecipient = NoPromptRecipient()
    if alerts and parent is not None and parent.kind == "showrunner":
        if (not is_test_kind(parent.kind) or isinstance(parent.ownership, staff.LegacyOwnership)
                or isinstance(staff.resolve_owner(record, parent.id), staff.StaffOwner)):
            recipient = PromptRecipient(f"staff:{parent.id}")
    queue_prompt(watch, recipient, pane, row.current_session, observed_at, now, zone, alert_seconds, grace,
                 pending, claude=inspection.claude, place=inspection.place, pid=inspection.pid, deadline=deadline,
                 alerts=alerts, producer=producer)
    if row.kind in ("producer", "worker"):
        queue_refusal_failure(row, watch, record, now, zone, alert_seconds, pending)


class CheckpointRecipient(NamedTuple):
    route: str
    zone: ZoneInfo


def checkpoint_routes(deadline: float) -> dict[staff.StaffId, CheckpointRecipient]:
    record = staff.snapshot()
    runners = showrunners.registered_showrunners(deadline=deadline, membership=record)
    identities = {row.name: row.id for row in record.find(kind="showrunner")}
    recipients: dict[staff.StaffId, CheckpointRecipient] = {}
    for configured in runners:
        identity = identities.get(configured["name"])
        route = _showrunner_route(configured, record)
        if identity is None or not route:
            continue
        try:
            recipients[identity] = CheckpointRecipient(route, ZoneInfo(configured["zone"]))
        except (KeyError, ValueError):
            continue
    return recipients


def checkpoint_diagnostic(reason: str) -> None:
    print("stall-watch: checkpoint: " + " ".join(reason.split()), file=sys.stderr)


def checkpoint_cursor(record: checkpoint_store.Checkpoint) -> str:
    return checkpoint_store.checkpoint_path(STATE_DIR, record.unit_id, record.phase, record.commit).name


def checkpoint_rotation(cursor: Path) -> str:
    try:
        return cursor.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except (OSError, ValueError) as error:
        checkpoint_diagnostic(str(error))
        return ""


def checkpoint_gate_observation(record: checkpoint_store.Checkpoint, gate: detached_runs.GateActivity,
                                now: float) -> checkpoint_store.Checkpoint:
    since = record.time if record.gate_seen is None else max(record.time, record.gate_seen)
    if gate.live:
        return record._replace(gate_seen=max(since, now), gate_active=True, seen_tick=None)
    finish = gate.finished_at
    if record.gate_active and (finish is None or finish < now):
        finish = now
    if finish is not None and finish > since:
        return record._replace(gate_seen=finish, gate_active=False, seen_tick=None)
    return record._replace(gate_active=False)


def checkpoint_deliveries(now: float, stall_minutes: float, *, deadline: float) -> list[checkpoint_store.Checkpoint]:
    """Find overdue checkpoints that main and the merge line do not hold."""
    from scripts.production.update_registration import STALL_WATCH_INTERVAL_MINUTES

    tick = int(now // (STALL_WATCH_INTERVAL_MINUTES * 60))
    records, problems = checkpoint_store.read_all(STATE_DIR)
    for problem in problems:
        checkpoint_diagnostic(problem)
    cursor = STATE_DIR / "checkpoint.cursor"
    work: list[checkpoint_store.Checkpoint] = []
    deliveries: list[checkpoint_store.Checkpoint] = []
    gates: dict[str, detached_runs.GateActivity] = {}
    previous = checkpoint_rotation(cursor)
    first = next((index for index, record in enumerate(records) if checkpoint_cursor(record) > previous), 0)
    for record in records[first:] + records[:first]:
        if time.monotonic() >= deadline:
            break
        try:
            if record.reported is not None:
                work.append(record)
                continue
            if now - record.time <= stall_minutes * 60:
                continue
            if record.unit_id not in gates:
                try:
                    gates[record.unit_id] = detached_runs.unit_gate_activity(staff.StaffId(record.unit_id))
                except Exception as error:
                    checkpoint_diagnostic(str(error))
                    gates[record.unit_id] = detached_runs.GateActivity()
            checked = checkpoint_gate_observation(record, gates[record.unit_id], now)
            if checked != record and not checkpoint_store.update(STATE_DIR, record, checked):
                continue
            record = checked
            if stranded_checkpoints.overdue(record, now, stall_minutes) and record.seen_tick != tick:
                observed = record._replace(seen_tick=tick)
                if checkpoint_store.update(STATE_DIR, record, observed) and record.seen_tick == tick - 1:
                    work.append(observed)
        except (*checkpoint_store.CHECKPOINT_ERRORS, staff.StaffRefused) as error:
            checkpoint_diagnostic(str(error))
    if not work:
        return []
    try:
        line = stranded_checkpoints.merge_rows()
    except (*checkpoint_store.CHECKPOINT_ERRORS, TypeError) as error:
        checkpoint_diagnostic(str(error))
        return []
    if line.unknown_land:
        checkpoint_diagnostic("an active land has no verified destination")
        return []
    if line.problem:
        checkpoint_diagnostic(line.problem)
    queue = line.rows
    if queue is None:
        return []
    try:
        members = staff.snapshot()
    except (*checkpoint_store.CHECKPOINT_ERRORS, staff.StaffRefused, TypeError) as error:
        checkpoint_diagnostic(str(error))
        return []
    repositories: dict[Path, tuple[staff.StaffRow, ...]] = {}
    branches: dict[staff.StaffId, str] = {}

    def merge_branches(checkpoint: checkpoint_store.Checkpoint, until: float) -> tuple[str, ...]:
        owners = checkpoint_production_owners(checkpoint, members, repositories, until, all_matches=True)
        names: list[str] = []
        for owner in owners:
            if owner.id not in branches:
                try:
                    name = read_production(owner, record=members).merge_branch
                except TimeoutError:
                    raise
                except (ProductionRefusal, staff.StaffRefused, OSError, ValueError, RuntimeError):
                    continue
                branches[owner.id] = name.removeprefix("refs/heads/")
            if branch := branches[owner.id]:
                names.append(branch)
        return tuple(dict.fromkeys(names))

    evidence = stranded_checkpoints.MergeEvidence(
        queue, line.deferred_repositories,
        lambda name: resolve_saved_path(read_production(name, record=members).checkout), checkpoint_diagnostic)
    closures: list[checkpoint_store.Checkpoint] = []
    scope_unavailable = False
    per_record_seconds = (deadline - time.monotonic()) / 2
    for record in work:
        began = time.monotonic()
        if began >= deadline:
            break
        record_deadline = min(began + per_record_seconds, deadline)
        commit = record.commit
        try:
            write_text_atomic(cursor, checkpoint_cursor(record) + "\n")
            repo = resolve_saved_path(record.repository)
            if evidence.fetched_main.get(repo) is False or evidence.deferred(repo, record_deadline):
                continue
            carried = record.reported is None and evidence.carried(
                repo, commit, record_deadline, merge_branches=lambda: merge_branches(record, record_deadline))
            on_main = stranded_checkpoints.contains(repo, commit, stranded_checkpoints.MAIN_REF, record_deadline)
            # Unknown repository scope prevents closure. Main proves ancestry.
            if queue and on_main and record.reported is not None:
                _ = evidence.carried(repo, commit, record_deadline, on_main=True)
            if on_main:
                closures.append(record)
            elif record.reported is None and not carried:
                deliveries.append(record)
        except (TimeoutError, subprocess.TimeoutExpired):
            continue
        except stranded_checkpoints.CheckpointScopeUnavailable as error:
            if not scope_unavailable:
                checkpoint_diagnostic(str(error))
            scope_unavailable = True
        except (*checkpoint_store.CHECKPOINT_ERRORS, RuntimeError, TypeError) as error:
            checkpoint_diagnostic(f"{record.phase} {commit}: {error}")
    if scope_unavailable:
        return []
    for record in closures:
        try:
            _ = checkpoint_store.update(STATE_DIR, record, None)
        except checkpoint_store.CHECKPOINT_ERRORS as error:
            checkpoint_diagnostic(str(error))
    return deliveries


def checkpoint_message(lines: list[str], limit: int, *, commit: str) -> str:
    heading = "Finished work is not on main and not in the line."
    text = heading + "\n" + "\n".join(lines)
    if len(text.encode()) <= limit:
        return text
    first = lines[0].rsplit(" from ", 1)[0]
    rest = f"\n{len(lines) - 1} more checkpoints." if len(lines) > 1 else ""
    text = f"{heading}\n{first}.{rest}"
    if len(text.encode()) <= limit:
        return text
    text = f"{first}.{rest}"
    if len(text.encode()) <= limit:
        return text
    short = f"Checkpoint {commit[:9]}"
    text = short + (f" +{len(lines) - 1} more." if len(lines) > 1 else ".")
    if len(text.encode()) <= limit:
        return text
    text = f"Checkpoints: {len(lines)}"
    return text if len(text.encode()) <= limit else ""


def checkpoint_send_accepted(result: subprocess.CompletedProcess[str]) -> bool:
    """The report needs no second send: it was sent, or the sender holds it."""
    from scripts.message.send import is_once_accepted_skip

    reply = send_outcome(result.returncode, result.stdout)
    if not isinstance(reply, ConfirmedSendOutcome):
        return False
    header = reply.header
    return (header.outcome in ("sent", "kept") or handoff_wait(header) is not None
            or header.outcome == "skipped" and is_once_accepted_skip(header.detail))


def checkpoint_production_owners(checkpoint: checkpoint_store.Checkpoint, members: staff.StaffSnapshot,
                                 repositories: dict[Path, tuple[staff.StaffRow, ...]],
                                 deadline: float, *, all_matches: bool = False) -> tuple[staff.StaffRow, ...]:
    repository = resolve_saved_path(checkpoint.repository)
    if repository in repositories:
        return repositories[repository]
    source = stranded_checkpoints.repository_identity(repository, deadline)
    same_checkout: list[staff.StaffRow] = []
    same_origin: list[staff.StaffRow] = []
    for runner in staff.active(members, "showrunner"):
        try:
            checkout = resolve_saved_path(read_production(runner, record=members).checkout)
            target = stranded_checkpoints.repository_identity(checkout, deadline)
        except TimeoutError:
            raise
        except (ProductionRefusal, staff.StaffRefused, OSError, ValueError, RuntimeError):
            continue
        if source.common_dir == target.common_dir:
            same_checkout.append(runner)
        elif stranded_checkpoints.same_repository(source, target):
            same_origin.append(runner)
    # Check all merge destinations. Prefer the local checkout for notice delivery.
    owners = tuple(same_checkout + same_origin if all_matches else same_checkout or same_origin)
    repositories[repository] = owners
    return owners


def send_checkpoints(pending: list[checkpoint_store.Checkpoint], recipients: dict[staff.StaffId, CheckpointRecipient],
                     now: float, *, deadline: float) -> None:
    if not pending:
        return
    staff_rows = staff.snapshot()
    groups: dict[staff.StaffId, list[tuple[checkpoint_store.Checkpoint, str]]] = {}
    repositories: dict[Path, tuple[staff.StaffRow, ...]] = {}
    awaiting: dict[checkpoint_store.Checkpoint, set[staff.StaffId]] = {}
    missing_routes: dict[checkpoint_store.Checkpoint, str] = {}
    shared: set[checkpoint_store.Checkpoint] = set()
    for checkpoint in pending:
        try:
            unit = staff_rows.by_id(staff.StaffId(checkpoint.unit_id))
            name = unit.name if unit is not None else checkpoint.unit_id
            parent = stranded_checkpoints.checkpoint_showrunner(unit, staff_rows)
            owners = ((parent,) if parent is not None else
                      checkpoint_production_owners(checkpoint, staff_rows, repositories, deadline))
            if not owners:
                checkpoint_diagnostic(f"{name}: no showrunner for {checkpoint.repository}")
                continue
            routed = [owner for owner in owners if owner.id in recipients]
            missing = ", ".join(owner.name for owner in owners if owner.id not in recipients)
            if not routed:
                checkpoint_diagnostic(f"{name}: no route to {missing}")
                continue
            if missing:
                missing_routes[checkpoint] = f"{name}: no route to {missing}"
            awaiting[checkpoint] = {owner.id for owner in routed}
            if len(owners) > 1:
                shared.add(checkpoint)
            for owner in routed:
                recipient = recipients[owner.id]
                when = datetime.fromtimestamp(checkpoint.time, recipient.zone).strftime("%Y-%m-%d %H:%M %Z")
                groups.setdefault(owner.id, []).append(
                    (checkpoint, f"{name} phase {checkpoint.phase}: checkpoint {checkpoint.commit} from {when}."))
        except (*checkpoint_store.CHECKPOINT_ERRORS, RuntimeError, subprocess.TimeoutExpired) as error:
            checkpoint_diagnostic(str(error))
    if not groups:
        return
    settings = tunables.read("send")
    limit = settings.whole("director_batch_bytes")
    send_seconds = settings.value("delivery_timeout", positive_sender_seconds)
    cursor = STATE_DIR / "checkpoint-send.cursor"
    previous = checkpoint_rotation(cursor)
    identities = sorted(groups)
    first = next((index for index, identity in enumerate(identities) if identity > previous), 0)
    for index, identity in enumerate(identities[first:] + identities[:first]):
        if time.monotonic() >= deadline:
            break
        if index == 0:
            write_text_atomic(cursor, identity + "\n")
        items = groups[identity]
        recipient = recipients[identity]
        text = checkpoint_message([line for _, line in items], limit, commit=items[0][0].commit)
        if not text:
            checkpoint_diagnostic("the message limit cannot fit the first checkpoint")
            continue
        names = sorted(checkpoint_cursor(checkpoint) for checkpoint, _ in items)
        if any(checkpoint in shared for checkpoint, _ in items):
            names.insert(0, identity)
        digest = hashlib.sha256("\n".join(names).encode()).hexdigest()
        key = f"stall-watch:checkpoint:group:{digest}"
        command = session_send.send_argv("--to", _send_address(recipient.route), "--from", "stall-watch", "--key", key,
                                         "--once-per-key", "--text", text, send_script=SEND, urgent=False)
        try:
            if not all(checkpoint_store.update(STATE_DIR, checkpoint, checkpoint) for checkpoint, _ in items):
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                continue
            result = subprocess.run(command, capture_output=True, text=True, check=False,
                                    timeout=min(send_seconds, remaining))
        except (*checkpoint_store.CHECKPOINT_ERRORS, subprocess.TimeoutExpired) as error:
            checkpoint_diagnostic(str(error))
            continue
        if not checkpoint_send_accepted(result):
            checkpoint_diagnostic(f"send: {failure_detail(result)}")
            continue
        for checkpoint, _ in items:
            awaiting[checkpoint].discard(identity)
            if awaiting[checkpoint]:
                continue
            try:
                if checkpoint_store.update(STATE_DIR, checkpoint, checkpoint._replace(reported=now)):
                    if checkpoint in missing_routes:
                        checkpoint_diagnostic(missing_routes[checkpoint])
            except checkpoint_store.CHECKPOINT_ERRORS as error:
                checkpoint_diagnostic(str(error))


def start_checkpoint_pass(now: float, *, inspection_deadline: float,
                          deadline: float) -> subprocess.Popen[str] | None:
    if time.monotonic() >= inspection_deadline:
        return None
    request = json.dumps({"now": now, "inspection_deadline": inspection_deadline,
                          "deadline": deadline}, allow_nan=False)
    return subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "checkpoint-pass", request],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)


def checkpoint_process_error(process: subprocess.Popen[str], deadline: float, error: Exception) -> None:
    try:
        try:
            send_process_group(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        _ = process.wait(timeout=max(0, deadline - time.monotonic()))
    except (OSError, subprocess.TimeoutExpired) as cleanup_error:
        checkpoint_diagnostic(f"{error}. Cleanup failed: {cleanup_error}")
    else:
        checkpoint_diagnostic(str(error))


def finish_checkpoint_pass(process: subprocess.Popen[str], work_deadline: float, deadline: float) -> None:
    try:
        result = finish_process(process, work_deadline, deadline)
    except Exception as error:
        checkpoint_process_error(process, deadline, error)
        return
    if isinstance(result, CommandFailure):
        checkpoint_diagnostic(result.reason)
    elif result.returncode:
        checkpoint_diagnostic(result.stderr.strip() or f"checkpoint pass exited {result.returncode}")
    elif result.stderr:
        print(result.stderr, file=sys.stderr, end="")


def run_checkpoint_pass(now: float, *,
                        inspection_deadline: float, deadline: float, cleanup_seconds: float) -> None:
    """Stop the checkpoint process group at its deadline."""
    work_deadline = deadline - cleanup_seconds
    try:
        process = start_checkpoint_pass(now, inspection_deadline=min(inspection_deadline, work_deadline),
                                        deadline=work_deadline)
    except Exception as error:
        checkpoint_diagnostic(str(error))
        return
    if process is not None:
        finish_checkpoint_pass(process, work_deadline, deadline)


def checkpoint_pass(payload: str) -> None:
    try:
        stall_minutes = showrunners.load_settings()["stall_minutes"]
        request = cast(dict[str, object], json.loads(payload))
        now = finite_timestamp(request["now"])
        pending = checkpoint_deliveries(now, finite_timestamp(stall_minutes),
                                        deadline=finite_timestamp(request["inspection_deadline"]))
        if pending:
            deadline = finite_timestamp(request["deadline"])
            if (began := time.monotonic()) < deadline:
                recipients = checkpoint_routes((began + deadline) / 2)
                send_checkpoints(pending, recipients, now, deadline=deadline)
    except Exception as error:
        checkpoint_diagnostic(str(error))


def tick(now: float, *, deadline: float = math.inf) -> int:
    with pane_reader.pane_snapshot() as read_panes:
        return _watch_pass(now, deadline=deadline, read_panes=read_panes)


def checkpoint_tick(now: float, *, deadline: float) -> None:
    try:
        if remote.local_machine() != OWNER_MACHINE:
            return
        from scripts.production.update_registration import STALL_WATCH_INTERVAL_MINUTES

        began = time.monotonic()
        end = min(deadline, began + STALL_WATCH_INTERVAL_MINUTES * 60)
        if end > began:
            cleanup = sender_limit(tunables.read("stall_watch"), "sender_cleanup_seconds").value
            run_checkpoint_pass(now, inspection_deadline=(began + end - cleanup) / 2,
                                deadline=end, cleanup_seconds=cleanup)
    except Exception as error:
        checkpoint_diagnostic(str(error))


def _watch_pass(now: float, *, deadline: float, read_panes: Callable[[str], list[pane_reader.PaneIdentity]]) -> int:
    scan_started = time.time()
    deadline = min(deadline, time.monotonic() + 110)
    PROMPT_WARNINGS.clear()
    pending = reconcile_prompts()
    cancellations = cancellation_requests()
    pending.extend(cancellations.deliveries)
    settings = showrunners.load_settings()
    alert_seconds = prompt_alert_seconds()
    try:
        grace = prompt_grace_seconds()
    except (OSError, ValueError) as error:
        print(f"stall-watch: using zero prompt grace: {error}", file=sys.stderr)
        grace = 0
    inspection_deadline = deadline - delivery_reserve_seconds()
    sender = sender_configuration()
    rows = processes(deadline=inspection_deadline, limits=sender.limits)
    snapshot_failed = isinstance(rows, ProcessSnapshotFailure)
    if isinstance(rows, ProcessSnapshotFailure):
        print(f"stall-watch: process snapshot: {rows.reason}", file=sys.stderr)
    runners = showrunners.ShowrunnerDiscovery()
    record = staff.StaffSnapshot(())
    work: list[PaneInspection | PromptInspection] = []
    observed: session_staff.SessionLabelObservations | None = None
    try:
        record = staff.snapshot()
        for row in record.find(kind="test_unit"):
            owner = staff.resolve_owner(record, row.id)
            if isinstance(owner, staff.OwnerStopped):
                watch = watched_staff_unit("", row.name, row)
                if not any(item.state_path == watch.prompt_path for item in pending):
                    if (retire := end_prompt(watch, absent_at=scan_started)) is not None:
                        pending.append(retire)
        observed = unit_lookup.observed_session_labels(record=record)
        sessions = session_staff.group_labeled_sessions(observed, record=record)
    except (OSError, UnicodeError) as error:
        print(f"stall-watch: units: their run state is unknown: {error}", file=sys.stderr)
    else:
        showrunner_names = tuple(member.name for member in record.find(kind="showrunner")
                                 if not isinstance(member.worktree, staff.RemovedWorktree))
        sibling_names_by_parent: dict[staff.ReportsTo | staff.StaffRoot, dict[staff.StaffId, str]] = {}
        runners = showrunners.registered_showrunners(deadline=inspection_deadline, membership=record)
        for configured in runners:
            # A showrunner that is not running has no one to tell: its units are not watched.
            showrunner_route = _showrunner_route(configured, record)
            if not showrunner_route:
                continue
            try:
                zone = ZoneInfo(configured["zone"])
            except (KeyError, ValueError):
                print(f"stall-watch: invalid zone for {configured['name']}: {configured['zone']}", file=sys.stderr)
                continue
            try:
                production_name = configured["name"]
                for name in sessions.status_units(production_name):
                    match sessions.checked_unit(production_name, name):
                        case unit_lookup.UnknownUnit(reason=reason):
                            print(f"stall-watch: {name}: {reason}", file=sys.stderr)
                            continue
                        case unit_lookup.ProvedLiveUnit(owner=unit_lookup.LabeledSession(
                                claude=unit_lookup.LiveClaude() as agent) as unit):
                            pass
                        case unit_lookup.ProvedLiveUnit(owner=unit_lookup.LabeledSession(
                                identity=session_staff.LiveSession(id=thread),
                                process=session_staff.ProvedCodexPaneProcess(pid=pid)) as unit):
                            if record.by_current_session(thread) is None:
                                continue
                            agent = LiveCodexInspection(name, thread, pid)
                        case unit_lookup.ProvedAbsentUnit(pane=unit_lookup.LabeledSession(
                                claude=unit_lookup.ClaudeNotRunning() as agent,
                                empty=pane_reader.ObservedEmpty()) as unit):
                            pass
                        case _:
                            continue
                    if isinstance(unit.identity, session_staff.NoSession):
                        raise staff.StaffUnreadable(f"{name}: native runtime identity is unavailable")
                    row = unit_lookup.unit_row(name, record, reference=unit.identity)
                    ownership = staff.resolve_owner(record, row.id) if is_test_kind(row.kind) else staff.LegacyOwner(row)
                    if isinstance(ownership, staff.StaffOwner):
                        if staff.worktree_host(ownership.host) != staff.worktree_host(machine_name()):
                            continue
                        if isinstance(agent, (unit_lookup.LiveClaude, LiveCodexInspection)) and (
                                agent.session_id != ownership.native_session
                                or (ownership.family == "claude") != isinstance(agent, unit_lookup.LiveClaude)):
                            continue
                    elif isinstance(ownership, staff.OwnerStopped):
                        continue
                    elif not isinstance(ownership, staff.LegacyOwner):
                        print(f"stall-watch: {name}: {ownership.reason}", file=sys.stderr)
                        continue
                    if row.parent not in sibling_names_by_parent:
                        sibling_names_by_parent[row.parent] = {
                            member.id: member.name for member in record.rows
                            if member.kind == "unit" and member.parent == row.parent
                            and not isinstance(member.worktree, staff.RemovedWorktree)}
                    peers = (*showrunner_names,
                             *(sibling_name for sibling_id, sibling_name in sibling_names_by_parent[row.parent].items()
                               if sibling_id != row.id), configured["session"], production_name)
                    work.append(PaneInspection(production_name, configured, zone, peers, name, unit, agent, row))
            except (OSError, UnicodeError, ValueError) as error:
                print(f"stall-watch: {configured['name']}: its units are not watched: {error}", file=sys.stderr)
                continue
    pane_worker_parents = tuple(item.row for item in work if isinstance(item, PaneInspection))
    if observed is not None and not snapshot_failed:
        work.extend(registered_prompt_work(record, observed, pending, inspection_deadline,
                                           scan_started=scan_started,
                                           inspected_units={row.id for row in pane_worker_parents}))
    idle_settings = tunables.read("stall_watch")
    age = idle_settings.origin("idle.restart_age_seconds", nonnegative_seconds)
    bumps = idle_settings.origin("idle.bumps_per_pass", tunables.positive_whole)
    faults = [item.reason for item in (age, bumps) if not isinstance(item, tunables.UsableLiveValue)]
    if faults:
        print(f"stall-watch: invalid idle settings: {', '.join(faults)}", file=sys.stderr)
    idle_bumps = 0
    runs = unit_lookup.HeldRunLookup(record=record)
    busy_pane_workers: PaneWorkersUnread | BusyPaneWorkerParents = PaneWorkersUnread()
    inspection_started = False
    labels_by_session: dict[str, dict[str, str]] = {}
    build_holds = read_build_holds() if pane_worker_parents else BuildHolds(frozenset(), frozenset())
    for inspection in inspection_order(work):
        if isinstance(rows, ProcessSnapshotFailure):
            continue
        if isinstance(inspection, PromptInspection):
            watch = watched_showrunner(inspection.row, record)
            if any(item.state_path == watch.prompt_path for item in pending):
                continue
            if isinstance(prompt_record(watch.prompt_path), InvalidPrompt):
                continue
            if not pane_budget_left(watch.name, inspection_deadline):
                continue
            if not inspection_started:
                production, slot = inspection_key(inspection)
                write_text_atomic(STATE_DIR / "inspection.cursor", json.dumps({"name": production, "unit": slot}) + "\n")
                inspection_started = True
            try:
                watch_registered_prompt(inspection, watch, record, now, inspection_deadline, alert_seconds, grace, pending)
            except OSError as error:
                print(f"stall-watch: showrunner {watch.name}: prompt state: {error}", file=sys.stderr)
            continue
        production_name, configured, zone, peers, name, unit, agent, row = inspection
        showrunner_route = _showrunner_route(configured, record)
        watch = watched_staff_unit(production_name, name, row)
        if any(item.state_path == watch.prompt_path for item in pending):
            continue
        if not pane_budget_left(name, inspection_deadline):
            continue
        # The shared lookup follows recorded director changes, not stale worktree paths.
        run = runs.unfinished_held_run(row.current_session)
        if not pane_budget_left(name, inspection_deadline):
            continue
        if isinstance(agent, unit_lookup.ClaudeNotRunning):
            if isinstance(run, unit_lookup.NoUnfinishedRun):
                watch.stretch_path.unlink(missing_ok=True)
            if (retire := end_prompt(watch, absent_at=scan_started)) is not None:
                pending.append(retire)
            continue
        if isinstance(run, (unit_lookup.NoUnfinishedRun, unit_lookup.HeldRunUnknown)):
            if isinstance(run, unit_lookup.HeldRunUnknown):
                print(f"inspected {production_name}/{name}: run unknown: {run.path}: {run.reason}")
            else:
                watch.stretch_path.unlink(missing_ok=True)
            if not isinstance(prompt_record(watch.prompt_path), InvalidPrompt):
                try:
                    watch_registered_prompt(PromptInspection(row, unit.place, agent.pid,
                                                             isinstance(agent, unit_lookup.LiveClaude)),
                                            watch, record, now, inspection_deadline, alert_seconds, grace, pending)
                except OSError as error:
                    print(f"stall-watch: {name}: prompt state: {error}", file=sys.stderr)
            continue
        observed_at = time.time()
        path = watch.stretch_path
        if isinstance(prompt_record(watch.prompt_path), InvalidPrompt):
            continue
        if not pane_budget_left(name, inspection_deadline):
            continue
        if not inspection_started:
            # Progress belongs to the attempted read, independent of its alert state or outcome.
            write_text_atomic(STATE_DIR / "inspection.cursor", json.dumps({"name": production_name, "unit": name}) + "\n")
            inspection_started = True
        with inspection_report(production_name, name) as report:
            if unit.place.session not in labels_by_session:
                # Discovery already read these panes. A missing label must not prevent prompt checks.
                panes = read_panes(unit.place.session)
                labels_by_session[unit.place.session] = {pane["pane_id"]: pane.get("label") or "" for pane in panes}
                if not panes:
                    print(f"stall-watch: {unit.place.session}: pane labels unavailable", file=sys.stderr)
            labels = labels_by_session[unit.place.session]
            try:
                pane = read_place(unit.place, 400, joined=True, deadline=inspection_deadline).strip()
            except (OSError, HerdrFailure) as error:
                print(f"stall-watch: {name}: {error}", file=sys.stderr)
                continue
            pid, session_id = agent.pid, agent.session_id
            claude = isinstance(agent, unit_lookup.LiveClaude)
            if credential_prompt(pane):
                report.decision = "credential prompt"
                record_credential_skip(watch, unit.place, pane, session_id, pid, now,
                                       observed_at, inspection_deadline, claude=claude)
                continue
            ownership = staff.resolve_owner(record, row.id) if is_test_kind(row.kind) else staff.LegacyOwner(row)
            generation = ownership.generation if isinstance(ownership, staff.StaffOwner) else 0
            unit_route = (f"staff:{row.id}" if generation else agent.socket if isinstance(agent, unit_lookup.LiveClaude)
                          else f"codex:{session_id}")
            if not pane_budget_left(name, inspection_deadline):
                continue
            state = herdr.AgentStatus.UNKNOWN
            try:
                state = agent_status(unit.place, deadline=inspection_deadline)
            except (OSError, HerdrFailure) as error:
                print(f"stall-watch: {name}: its herdr state is unknown: {error}", file=sys.stderr)
                if time.monotonic() >= inspection_deadline:
                    continue
            # herdr's state can miss a prompt for hours while the pane shows it: the screen decides too.
            visible = prompt_on_screen(pane) if claude else bool(permission_screen(pane, claude=False))
            blocked = visible or prompt_waits_offscreen(state, session_id, pid, claude=claude)
            if not pane_budget_left(name, inspection_deadline):
                continue
            if blocked:
                report.decision = "permission prompt"
                # It waits on the user, not on itself: the idle clock starts again after the prompt.
                save_stretch(path, Stretch(pane_hash=hashlib.sha256(pane.encode()).hexdigest(), since=now,
                                           bump_sent=False, tell_sent=False, reported_status=""))
                queue_prompt(watch, PromptRecipient(_send_address(showrunner_route)), pane, session_id, observed_at, now, zone,
                             alert_seconds, grace, pending, claude=claude, place=unit.place, pid=pid,
                             deadline=inspection_deadline)
                continue
            if state != herdr.AgentStatus.UNKNOWN and (retire := end_prompt(watch)) is not None:
                pending.append(retire)
            pane_hash = hashlib.sha256(pane.encode()).hexdigest()
            stretch = read_stretch(path, pane_hash, now, age.value if isinstance(age, tunables.UsableLiveValue) else None)
            turns = list(TURN_END.finditer(pane))
            try:
                login_limit = (login_limited(pid, session_id, re.compile(
                    watch_config(status_defaults=True)["login_limit_pattern"].strip(), re.IGNORECASE))
                    if claude else LoginVerdict.CLEAR)
            except (OSError, UnicodeError, KeyError, ValueError, re.error) as error:
                print(f"stall-watch: {name}: no bump: invalid status rule: {error}", file=sys.stderr)
                continue
            if login_limit is LoginVerdict.UNKNOWN:
                continue
            if login_limit is LoginVerdict.LIMITED:
                report.decision = "login limit"
                if "login_since" not in stretch or stretch.get("login_pid", pid) != pid:
                    stretch = Stretch(pane_hash=pane_hash, since=now, bump_sent=False, tell_sent=False,
                                      reported_status="", login_since=now)
                stretch["login_pid"] = pid
                stretch["since"] = now
                save_stretch(path, stretch)
                if not stretch["tell_sent"]:
                    text = f"{name}: the Claude login reached its time limit and needs /login."
                    login_since = stretch.get("login_since", now)
                    key = f"stall-watch:{path.stem}:login:{int(login_since)}:tell"
                    pending.append(delivery(path, "tell", showrunner_route, key, text))
                continue
            if not isinstance(age, tunables.UsableLiveValue) or not isinstance(bumps, tunables.UsableLiveValue):
                report.decision = "invalid idle settings"
                continue
            if "login_since" in stretch:
                stretch = Stretch(pane_hash=pane_hash, since=now, bump_sent=False, tell_sent=False,
                                  reported_status="")
            if isinstance(row.paused, staff.Paused):
                # A paused unit waits for its resume: it gets no bump, and its showrunner gets no idle notice.
                save_stretch(path, Stretch(pane_hash=pane_hash, since=now, bump_sent=False, tell_sent=False,
                                           reported_status=""))
                report.decision = "paused"
                continue
            # A resumed or compacted pane can retain an older turn. The session's last
            # assistant text is authoritative when it supplies a turn-end status.
            turn = (transcript_turn_end(session_id) if claude else None) or (turns[-1] if turns else None)
            last = turn.group("status").strip() if turn else "none on screen"
            own_names = (name, unit.unit, agent.name, labels.get(unit.place.pane, ""), f"session:{session_id}")
            try:
                deferred = bool(turn) and status_defers_bump(last, peers, own_names)
                holding = (turn is not None and turn.group("kind") == HOLDING_KIND
                           and (holding_names_outside(last, peers, own_names)
                                or build_holds.status_waits_on_hold(last)))
            except (OSError, UnicodeError, KeyError, ValueError, re.error, IndexError) as error:
                print(f"stall-watch: {name}: no bump: invalid status rule: {error}", file=sys.stderr)
                continue
            # A hold that states when it ends waits like a gate until then; the idle clock starts after it.
            held_until = (stated_hold_end(turn.group(0), now, zone)
                          if turn and turn.group("kind") == HOLDING_KIND else None)
            if deferred or (turn and (turn.group("kind") in WAITING_KINDS or (held_until is not None and held_until > now))
                            and not (turn.group("kind") == COMPACTION_WAKE_KIND and context_near_compaction(session_id, pid))):
                stretch = Stretch(pane_hash=hashlib.sha256(pane.encode()).hexdigest(), since=now,
                                  bump_sent=False, tell_sent=False, reported_status="")
                save_stretch(path, stretch)
                report.decision = "waiting"
                continue
            running_work = work_running(pid, rows, session_id)
            if not running_work:
                if isinstance(busy_pane_workers, PaneWorkersUnread):
                    busy_pane_workers = read_busy_pane_worker_parents(pane_worker_parents, record)
                running_work = row.id in busy_pane_workers.ids
            if not running_work:
                running_work = has_live_detached_run(row, run, record)
            if running_work or (stretch["reported_status"] and last != stretch["reported_status"]):
                stretch = Stretch(pane_hash=hashlib.sha256(pane.encode()).hexdigest(), since=now,
                                  bump_sent=False, tell_sent=False, reported_status="")
            elif claude and not stretch["reported_status"]:
                stretch["since"] = max(stretch["since"], min(latest_transcript_activity(session_id), now))
            save_stretch(path, stretch)
            since = stretch["since"]
            if now - since < settings["stall_minutes"] * 60 or running_work:
                report.decision = "running" if running_work else "fresh"
                continue
            since_text = datetime.fromtimestamp(since, zone).strftime("%H:%M %Z")
            key = f"stall-watch:{path.stem}:{int(since)}"
            if not stretch["reported_status"]:
                stretch["reported_status"] = last
                save_stretch(path, stretch)
            report.decision = "holding" if holding else "idle already bumped"
            if not switch.allowed(IDLE_ALERT):
                report.decision = "idle alert switched off"
                continue
            if not holding and unit_route and not stretch["bump_sent"]:
                if idle_bumps >= bumps.value:
                    report.decision = "idle bump waits for the next pass"
                    continue
                idle_bumps += 1
                report.decision = "idle bump requested"
                text = (f"stall-watch: you have been idle since {since_text} with nothing running. "
                        + "Continue your run. If you wait for someone, name that person in your status line. "
                        + "Do not reply to stall-watch.")
                pending.append(delivery(path, "bump", unit_route, f"{key}:bump", text, generation=generation))
            if not holding and unit_route and not stretch["tell_sent"] and showrunner_route:
                text = f"{name} idle since {since_text}, nothing running; bumped. Last status: {last}"
                pending.append(delivery(path, "tell", showrunner_route, f"{key}:tell", text))
    queue_top_priority_deliveries(pending, inspection_deadline)
    queue_permission_refusals(pending, inspection_deadline)
    send_all(pending, now, deadline=deadline, limits=sender.limits)
    finish_cancellations(cancellations.requests)
    return max(runners.exit_code, int(snapshot_failed), sender.exit_code)


def migrate_staff_ids() -> int:
    """Move known files to their staff ID paths and preserve saved alert keys."""
    record = staff.snapshot()
    targets: dict[str, Path] = {}
    for row in record.find(kind="unit"):
        parent = record.by_id(row.parent.id) if isinstance(row.parent, staff.ReportsTo) else None
        if parent is None:
            continue
        watch = watched_staff_unit(parent.name, row.name, row)
        digest = hashlib.sha256(f"{parent.name}\0{row.name}".encode()).hexdigest()
        legacy_stretch = STATE_DIR / f"{row.id}.json"
        targets.update({
            watch.stretch_path.name: watch.stretch_path,
            legacy_stretch.name: legacy_stretch,
            f"{digest}.json": legacy_stretch,
            watch.prompt_path.name: watch.prompt_path,
            f"{digest}.prompt.json": watch.prompt_path,
        })
    for row in record.find(kind="showrunner"):
        watch = watched_showrunner(row, record)
        targets[watch.prompt_path.name] = watch.prompt_path
    result = 0
    for source in sorted(STATE_DIR.glob("*.json")):
        if source.name.endswith(".case.json"):
            continue
        target = targets.get(source.name)
        if target is None:
            identity, separator, generation = source.stem.rpartition(".")
            if (separator and generation.isascii() and generation.isdecimal()
                    and f"{identity}.json" in targets):
                continue
            print(f"stall-watch: unmatched file: {source}", file=sys.stderr)
            result = 1
            continue
        if source != target:
            if target.exists():
                raise ValueError(f"{source}: destination exists: {target}")
            _ = source.replace(target)
        if target.name.endswith(".prompt.json") and saved_prompt(target) is None:
            raise ValueError(f"{target}: no prompt record")
    return result


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "checkpoint-pass":
        checkpoint_pass(sys.argv[2])
        return 0
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (STATE_DIR / "lock").open("a+", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        if sys.argv[1:] == ["migrate-staff-ids"]:
            return migrate_staff_ids()
        began = time.monotonic()
        now = float(os.environ.get("STALL_WATCH_NOW_EPOCH") or time.time())
        exit_code = tick(now, deadline=began + 110)
        rca.remind(datetime.fromtimestamp(now, ZoneInfo("UTC")), deadline=began + 110)
        # Leave time for the notifier's 120-second watchdog.
        checkpoint_tick(now, deadline=began + 118)
    return exit_code


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError) as error:
        print(f"stall-watch: {error}", file=sys.stderr)
        raise SystemExit(1) from error
