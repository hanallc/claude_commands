#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Build and inspect Claude and Codex account directories; select Claude roles."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import bisect
import ctypes
import errno
import fcntl
import io
import json
import math
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor
from collections import Counter
from contextvars import Context, ContextVar, copy_context
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, timezone, tzinfo
from enum import Enum, StrEnum, auto
from functools import cache, cached_property, partial
from pathlib import Path
from threading import Event, Lock, Thread
from time import time_ns
from types import TracebackType
from typing import override, TYPE_CHECKING, Literal, NotRequired, Protocol, TypedDict, TextIO, cast, get_args, overload
from importlib import import_module
from uuid import uuid4


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPOSITORY_ROOT / "scripts"
# Direct CLI and imported callers share the picker's domain variants.
_ = sys.modules.setdefault("scripts.accounts.accounts", sys.modules[__name__])

from scripts.accounts import account_colors
from scripts.accounts.account_colors import AccountColor, ROLE_COLOR_KEYS, account_color
from scripts.production.development_roles import base_kind
from scripts.whoami import account  # noqa: E402
from scripts.herdr import herdr_types  # noqa: E402
from scripts.whoami.account import ResolvedHistoryLabel as ResolvedHistoryLabel, HistoricalAccountUnresolved as HistoricalAccountUnresolved  # noqa: E402
from scripts.lib import atomic_file, boot_identity, claude_flags, conf, file_lock, machines, models_registry, operation_deadline, peer_reach, process_start, registry_rows, session_folder, session_footer  # noqa: E402
from scripts.lib.agent_program import resolve_program as resolve_program
from scripts.lib.process_failure import failure_detail
from scripts.lib.probe_session import PROBE_ENV  # noqa: E402
from scripts.lib.user_zone import user_zone
from scripts.whoami import agent_accounts  # noqa: E402
from scripts.whoami import note_file, run_out  # noqa: E402
from scripts.whoami import usage_store  # noqa: E402
from scripts.accounts import refusals, status_note  # noqa: E402
from scripts.accounts import claude_login as claude_login_cli  # noqa: E402
from scripts.accounts import moves, worker_names, role_map, session_state  # noqa: E402
from scripts.accounts.refusals import (  # noqa: E402
    KnownReset as KnownReset, NoResetKnown as NoResetKnown,
    ReadingWindow as ReadingWindow, NoWindow as NoWindow, FreshReading as FreshReading,
    StaleReading as StaleReading, NoReading as NoReading,
)

from scripts.accounts import next_moves
from scripts.agents import codex_status_line, member_launch, remote, stop_results, worker_lifecycle
from scripts.message import send_result, session_send
from scripts.accounts.role_map import (  # noqa: E402
    RoleMap as RoleMap, RoleMapChange as RoleMapChange,
    StoredGroupSelection as StoredGroupSelection, StoredGroupSelections as StoredGroupSelections,
    TransitionReason as TransitionReason, RecordedTransitionReason as RecordedTransitionReason,
    UnavailableTransitionReason as UnavailableTransitionReason,
)

if TYPE_CHECKING:
    from scripts.agents.inventory import ListedSession, Session
    from scripts.herdr import herdr
    from scripts.production import staff


MoveAlerts = Literal["user", "none"]


@dataclass(frozen=True)
class ReadCurrentAccountSettings:
    """The caller has not read account settings for this pass."""


CURRENT_ACCOUNT_SETTINGS = ReadCurrentAccountSettings()


def read_account_settings(
    configured: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS,
) -> conf.ConfigRead:
    """Share the caller's settings or read them for this pass."""
    return conf.read("accounts") if isinstance(configured, ReadCurrentAccountSettings) else configured


def github_unlock_notice_days() -> int:
    return read_account_settings().whole("github_unlock_notice_days")


# Shared means Claude Code reads the entry as user content or cross-session
# state. Everything not listed here stays private to one account.
SHARED = (
    "settings.json",
    "CLAUDE.md",
    "keybindings.json",
    "history.jsonl",
    "commands",
    "skills",
    "agents",
    "output-styles",
    "plugins",
    "projects",
    "sessions",
    "plans",
    "todos",
    "tasks",
    "teams",
    "file-history",
    "shell-snapshots",
    "session-env",
    "paste-cache",
    "uploads",
)

CODEX_SHARED = (
    "config.toml",
    "hooks.json",
    "AGENTS.md",
    "skills",
    "rules",
    "plugins",
    "sessions",
    "archived_sessions",
    "session_index.jsonl",
    "history.jsonl",
    "models_cache.json",
)
CODEX_PRIVATE_NAMES = frozenset({
    "auth.json", "app-server-control", "app-server-daemon", "installation_id",
    "cache", "tmp", ".tmp", "version.json", "shell_snapshots", "packages", "log",
    ".sandbox_migration", ".sqlite-maintenance.lock", "thread-writer-locks",
    "tui-luna-reserve", "tui-thread-reference-capabilities",
    *(f"{database}.sqlite{suffix}"
      for database in ("state_5", "thread_history_1", "goals_1", "logs_2", "queue_1", "memories_1")
      for suffix in ("", "-wal", "-shm")),
})

ALWAYS_LINKED = frozenset({
    "commands", "skills", "agents", "output-styles", "plugins", "projects", "sessions",
    "plans", "todos", "tasks", "teams", "file-history", "shell-snapshots", "session-env",
    "paste-cache", "uploads",
})
CODEX_ALWAYS_LINKED = frozenset({"skills", "rules", "plugins", "sessions", "archived_sessions"})
# Keep these links before the first append creates their shared targets.
CODEX_WRITE_THROUGH = frozenset({"session_index.jsonl", "history.jsonl"})
NO_WRITE_THROUGH_FILES = frozenset[str]()
AT_FDCWD = -100  # Linux: resolve relative paths from the current directory.
RENAME_NOREPLACE = 1  # Linux renameat2: refuse an existing destination.
RENAME_EXCL = 4  # macOS renamex_np: refuse an existing destination.
TOP_LEVEL_SEED_KEYS = (
    "hasCompletedOnboarding",
    "lastOnboardingVersion",
    "installMethod",
    "autoUpdates",
    "shiftEnterKeyBindingInstalled",
    "mcpServers",
    "remoteDialogSeen",
    "hasUsedRemoteControl",
    "hasSeenAutoModeEntryWarning",
    "hasSeenAutoModeOutsideReadPrompt",
    "hasResetAutoModeOptInForDefaultOffer",
)
PROJECT_SEED_KEYS = (
    "hasTrustDialogAccepted",
    "allowedTools",
    "enabledMcpjsonServers",
    "disabledMcpjsonServers",
    "mcpServers",
    "hasClaudeMdExternalIncludesApproved",
    "hasClaudeMdExternalIncludesWarningShown",
)
KNOWN_PRIVATE_NAMES = frozenset(
    {
        ".credentials.json",
        ".claude.json",
        "account-label",
        "daemon",
        "jobs",
        "backups",
        "cache",
        "feedback",
        "telemetry",
        ".last-cleanup",
    }
)
IDENTITY_ENTRIES = (".credentials.json", ".claude.json", "account-label")
IDENTITY_ENTRIES_NOT_SEEDED = (".credentials.json", "account-label")
# What the Codex account does in a production.
CODEX_ROLE = "workers"
# A table cell with nothing to show: the folder has no login, or is not set up.
NO_VALUE = "—"
TABLE_HEADINGS = (
    "Folder", "Label", "Role", "Weekly left", "Weekly resets",
    "On credits", "Credits left", "Read", "Login ends",
)


class ProjectSeed(TypedDict, total=False):
    hasTrustDialogAccepted: bool
    allowedTools: list[str]
    enabledMcpjsonServers: list[str]
    disabledMcpjsonServers: list[str]
    mcpServers: dict[str, object]
    hasClaudeMdExternalIncludesApproved: bool
    hasClaudeMdExternalIncludesWarningShown: bool


class ClaudeConfigSeed(TypedDict, total=False):
    hasCompletedOnboarding: bool
    lastOnboardingVersion: str
    installMethod: str
    autoUpdates: bool
    shiftEnterKeyBindingInstalled: bool
    mcpServers: dict[str, object]
    remoteDialogSeen: bool
    hasUsedRemoteControl: bool
    hasSeenAutoModeEntryWarning: bool
    hasSeenAutoModeOutsideReadPrompt: bool
    hasResetAutoModeOptInForDefaultOffer: bool
    projects: dict[str, ProjectSeed]


class AccountsConfiguration(TypedDict, total=False):
    unit: str
    workers: str


class LegacyRoleChange(TypedDict):
    at: str
    role: str
    label: str


class RoleChange(LegacyRoleChange):
    account_label: str


HistoricalRoleChange = LegacyRoleChange | RoleChange


@dataclass(frozen=True)
class NamedAccount:
    """A Claude login selected by its numbered note and launch directory."""

    label: str
    dir: Path


@dataclass(frozen=True)
class CodexWorkersAccount:
    """The workers role may select any Codex home by its numbered account."""

    label: str
    home: Path


ClaudeLaunchAccount = NamedAccount
AccountSelection = ClaudeLaunchAccount | CodexWorkersAccount


@dataclass(frozen=True)
class NoObservedStateCause:
    """No direct directory or identity fault explains the account state."""


@dataclass(frozen=True)
class ObservedStateCause:
    """The inspection's direct diagnostic and its complete cause identity."""

    diagnostic: str
    key: ProblemCauseKey


NO_OBSERVED_STATE_CAUSE = NoObservedStateCause()


@dataclass(frozen=True)
class AccountDirectoryReady:
    """A safe directory logged in as the account its note names."""

    login: str
    problems: tuple[str, ...] = ()
    state_source: ObservedStateCause | NoObservedStateCause = field(default_factory=NoObservedStateCause)
    note_source: ObservedStateCause | NoObservedStateCause = field(default_factory=NoObservedStateCause)


@dataclass(frozen=True)
class AccountDirectoryLoggedOut:
    """A safe directory that can start Claude to log in."""

    problems: tuple[str, ...]
    state_source: ObservedStateCause | NoObservedStateCause = field(default_factory=NoObservedStateCause)
    note_source: ObservedStateCause | NoObservedStateCause = field(default_factory=NoObservedStateCause)


@dataclass(frozen=True)
class AccountDirectoryWrongLogin:
    """A readable directory logged in as a different account."""

    login: str
    problems: tuple[str, ...]
    state_source: ObservedStateCause | NoObservedStateCause = field(default_factory=NoObservedStateCause)
    note_source: ObservedStateCause | NoObservedStateCause = field(default_factory=NoObservedStateCause)


@dataclass(frozen=True)
class AccountDirectoryNotSetUp:
    """The named directory does not exist yet."""

    problems: tuple[str, ...]
    state_source: ObservedStateCause | NoObservedStateCause = field(default_factory=NoObservedStateCause)
    note_source: ObservedStateCause | NoObservedStateCause = field(default_factory=NoObservedStateCause)


@dataclass(frozen=True)
class AccountDirectoryBrokenLinks:
    """Directory or identity isolation, or a shared link, needs repair."""

    problems: tuple[str, ...]
    state_source: ObservedStateCause | NoObservedStateCause = field(default_factory=NoObservedStateCause)
    note_source: ObservedStateCause | NoObservedStateCause = field(default_factory=NoObservedStateCause)


@dataclass(frozen=True)
class AccountDirectoryUnreadable:
    """Identity or required account-note data cannot establish readiness."""

    problems: tuple[str, ...]
    state_source: ObservedStateCause | NoObservedStateCause = field(default_factory=NoObservedStateCause)
    note_source: ObservedStateCause | NoObservedStateCause = field(default_factory=NoObservedStateCause)


AccountDirectoryReadiness = (
    AccountDirectoryReady | AccountDirectoryLoggedOut | AccountDirectoryWrongLogin
    | AccountDirectoryNotSetUp | AccountDirectoryBrokenLinks | AccountDirectoryUnreadable
)


@dataclass(frozen=True)
class ClaudeDirectoryLogin:
    """The login read from a directory's valid identity configuration."""

    login: str


@dataclass(frozen=True)
class ClaudeDirectoryLoggedOut:
    """No login is stored in the missing or valid identity configuration."""


@dataclass(frozen=True)
class UnreadableClaudeDirectoryIdentity:
    """Existing identity data is inaccessible or malformed."""

    problem: str
    cause_kind: Literal["access", "identity"] = "access"


ClaudeDirectoryIdentity = ClaudeDirectoryLogin | ClaudeDirectoryLoggedOut | UnreadableClaudeDirectoryIdentity


@dataclass(frozen=True)
class ExpectedAccountLogin:
    """The login declared by the requested label's note."""

    login: str


@dataclass(frozen=True)
class MissingAccountNote:
    """The requested label has no account note."""

    problem: str


@dataclass(frozen=True)
class UnreadableAccountNote:
    """The existing label note cannot establish its expected login."""

    problem: str
    read_failed: bool = False


AccountNote = ExpectedAccountLogin | MissingAccountNote | UnreadableAccountNote


class QuotaReading(TypedDict):
    account: str
    at: str
    remaining: float
    credits: NotRequired[float]


@dataclass(frozen=True)
class WeeklyQuotaObservation:
    """One account's remaining weekly allowance at an observed time."""

    at: datetime
    remaining: float


@dataclass(frozen=True)
class UnitRoleAssignment:
    """The quota note identity that served unit directors from this time."""

    at: datetime
    label: str


@dataclass(frozen=True)
class AccountRoleBurn:
    """Measured spend while an account served the named roles."""

    label: str
    roles: tuple[agent_accounts.ClaudeRole, ...]
    points: float
    observed_days: float

    @property
    def points_per_day(self) -> float:
        return self.points / self.observed_days


class AccountsError(ValueError):
    """A launch refusal can retain its observed cause for status."""

    def __init__(self, message: str, *, source: ObservedStateCause | NoObservedStateCause = NO_OBSERVED_STATE_CAUSE) -> None:
        super().__init__(message)
        self.source: ObservedStateCause | NoObservedStateCause = source


class ProfileQuotaUnavailable(AccountsError):
    """The destination lost quota before launch."""


class AccountNoteReadFailed(AccountsError):
    """The file read failed before the note could be checked."""


class GroupMoveBusy(AccountsError):
    def __init__(self) -> None:
        super().__init__(moves.GROUP_MOVE_BUSY_REASON)


class GroupHeldByQuotaCheck(AccountsError):
    """The role map host refuses a forwarded move by hand while its quota check holds the group."""

    def __init__(self) -> None:
        super().__init__(moves.QUOTA_CHECK_HOLDS_REASON)


class GroupMoveTargetRefused(AccountsError):
    """The move target failed a check before the selection changed."""


class GroupMoveUnconfirmed(AccountsError):
    """The authority did not confirm the selection request."""


class WorkerMovesStartFailed(AccountsError):
    """The detached worker runner did not start; its request remains pending."""


@dataclass(frozen=True)
class AccountStatus:
    """The user-visible state of one default or named account directory."""

    folder: str
    config_dir: Path
    is_named_account: bool
    # False for a label that has an account note and no folder yet.
    is_set_up: bool
    account_is_safe_to_inspect: bool
    label: str
    # The login stored in the folder. Empty when none is stored or it cannot be read.
    login: str
    role: str
    problems: tuple[str, ...]
    unclassified: tuple[str, ...]
    mcp_differences: McpServerDifferences
    state_source: ObservedStateCause | NoObservedStateCause = field(default_factory=NoObservedStateCause)
    note_source: ObservedStateCause | NoObservedStateCause = field(default_factory=NoObservedStateCause)
    mcp_baseline_problems: tuple[UnreadableMcpConfiguration, ...] = ()


@dataclass(frozen=True)
class CodexStatus:
    """One Codex home or a noted account whose home is not set up."""

    folder: str
    home: Path
    is_set_up: bool
    account_is_safe_to_inspect: bool
    label: str
    # The login the home is signed in with. Empty when it has none, and for an account no home holds.
    login: str
    role: str
    problems: tuple[str, ...]
    unclassified: tuple[str, ...]
    startup: agent_accounts.CodexStartupStatus = field(default_factory=agent_accounts.NoCodexStartupFailure)

    note_source: ObservedStateCause | NoObservedStateCause = field(default_factory=NoObservedStateCause)
    state_source: ObservedStateCause | NoObservedStateCause = field(default_factory=NoObservedStateCause)
    homes_with_same_login: tuple[Path, ...] = ()

class CommandLine(argparse.Namespace):
    decoder_revision: bool = False
    next_action: str = ""
    group: next_moves.NextMoveGroup = "units"
    percent: float = 0
    measure: next_moves.QuotaMeasure = next_moves.QuotaMeasure.ALL_MODELS
    hold_mode: next_moves.HoldMode = next_moves.FixedHold(0)
    fallback_targets: list[str] = []
    next_expect: list[str] = []
    next_remove_group: next_moves.NextMoveRemoveGroup = "units"
    next_remove_key: str = ""
    next_position: next_moves.GroupPosition = next_moves.GroupPosition(1)
    next_destination: next_moves.GroupPosition = next_moves.GroupPosition(1)
    insertion: next_moves.AppendToGroup | next_moves.InsertAt = next_moves.AppendToGroup()
    replace_first: bool = False
    entries: str = ""
    action: str = ""
    label: str = ""
    role: str = ""
    since: str = ""
    until: str = ""
    dry_run: bool = False
    follow_role: bool = False
    cause: moves.MoveCause | None = None
    user_command: bool = False
    alerts: MoveAlerts = "user"
    claude_args: list[str] = []
    probe: bool = False
    bare: bool = False
    session: str = ""
    source: str = ""
    target: str = ""
    explain: bool = False
    why: str = ""
    detail: bool = False
    as_json: bool = False
    stored: bool = False
    change: str = ""
    test_route_action: Literal["preview", "submit"] = "preview"
    test_claude: str = ""
    test_codex: str = ""
    check_move_capacity: bool = False
    reuse_move_selection: str | None = None
    hold_swap: bool = False
    resume_swap: bool = False
    server: str = ""
    direction: McpDirection = "off"
    move_log: Path = Path()
    batch: str = ""
    selection_id: str = ""


class SwapDirectorOwner(TypedDict):
    kind: Literal["director"]
    session_id: str


class SwapNoDirector(TypedDict):
    kind: Literal["no director"]


class SwapUnitSession(TypedDict):
    kind: Literal["unit"]
    session_id: str
    name: str


class SwapWorkerSession(TypedDict):
    kind: Literal["worker"]
    session_id: str
    name: str
    owner: SwapDirectorOwner | SwapNoDirector


class SwapOtherSession(TypedDict):
    kind: Literal["showrunner", "top-level"]
    session_id: str
    name: str


SwapSession = SwapUnitSession | SwapWorkerSession | SwapOtherSession


class SwapUnattributedSession(TypedDict):
    name: str
    pid: int
    reason: str


class SwapInventory(TypedDict):
    """The account inventory fields needed to prove every session can move."""

    machine: str
    login: str
    label: str
    sessions: list[SwapSession]
    unattributed: list[SwapUnattributedSession]


@dataclass(frozen=True)
class SwapDryRun:
    """Validated commands, with neither a role write nor a shutdown started."""

    role_command: tuple[str, ...]
    down_command: tuple[str, ...]


@dataclass(frozen=True)
class SwapStarted:
    """The new role is selected and shutdown accepted the restart request."""

    old_label: str
    target_label: str
    stdout: str
    stderr: str


@dataclass(frozen=True)
class SwapRolledBack:
    """Shutdown refused before stopping sessions and the old role is restored."""

    old_label: str
    stdout: str
    stderr: str
    returncode: int


SwapOutcome = SwapDryRun | SwapStarted | SwapRolledBack


@dataclass(frozen=True)
class WorkersSwapDryRun:
    """The target is ready; these run notices describe the proposed move."""

    lines: tuple[str, ...]


@dataclass(frozen=True)
class WorkersSwapStarted:
    """Each worker has a completed, pending or failed move outcome."""

    outcomes: tuple[SessionMoveOutcome, ...]

    @property
    def lines(self) -> tuple[str, ...]:
        return tuple(move_result_line(result) for result in self.outcomes)

    @property
    def returncode(self) -> int:
        return _move_output(self.outcomes, ())[2]


WorkersSwapOutcome = WorkersSwapDryRun | WorkersSwapStarted


@dataclass(frozen=True)
class SelectableCodexAccount:
    """The selected home and its last read quota key."""

    home: Path
    login: str
    label: str


def accounts_home() -> Path:
    """The account root selected from HOME for this call."""
    return Path.home()


def _accounts_state_dir() -> Path:
    return accounts_home() / ".local/state/accounts"


def main_config_dir() -> Path:
    return accounts_home() / ".claude"


def accounts_config_file() -> Path:
    return worker_names.accounts_config_file()


def roles_history_file() -> Path:
    return accounts_home() / ".local" / "state" / "accounts" / "roles.jsonl"


def _label_is(label: str, tool: str) -> bool:
    parsed = note_file.parse_account_label(label)
    return isinstance(parsed, note_file.NumberedAccountLabel) and parsed.tool == tool


def account_dir(label: str) -> Path:
    parsed = note_file.parse_account_label(label)
    if not isinstance(parsed, note_file.NumberedAccountLabel) or parsed.tool != "claude":
        raise AccountsError(f"accounts: {label} is not a claudeN label")
    return accounts_home() / f".claude{parsed.number}"


def claude_config_label(config_dir: Path) -> str:
    """The launch folder's account label, retaining legacy and custom folder names.

    This names a folder without reading its login or validating it as a numbered account.
    """
    return config_dir.name.removeprefix(".")


def codex_setup_home(label: str) -> Path:
    parsed = note_file.parse_account_label(label)
    if not isinstance(parsed, note_file.NumberedAccountLabel) or parsed.tool != "codex":
        raise AccountsError(f"accounts: {label} is not a codexN label")
    return accounts_home() / f".codex{parsed.number}"


def _codex_account_home(label: str) -> Path:
    try:
        return agent_accounts.codex_account_home(label).home
    except ValueError as error:
        raise AccountsError(str(error)) from error


def _is_expected_link(path: Path, target: Path) -> bool:
    try:
        return path.is_symlink() and os.readlink(path) == str(target)
    except OSError:
        return False


def _real_entry_problem(path: Path, shared_home: str = "~/.claude") -> str:
    return (
        f"accounts: {path} is a real file; move it aside or merge it into {shared_home}"
    )


def _move_shared_entry(source: Path, destination: Path) -> None:
    """Move shared content atomically without ever replacing another entry."""
    library = ctypes.CDLL(None, use_errno=True)
    try:
        if sys.platform.startswith("linux"):
            rename = cast(Callable[[int, bytes, int, bytes, int], int], library.renameat2)
            result = rename(AT_FDCWD, os.fsencode(source), AT_FDCWD, os.fsencode(destination), RENAME_NOREPLACE)
        else:
            rename_exclusive = cast(Callable[[bytes, bytes, int], int], library.renamex_np)
            result = rename_exclusive(os.fsencode(source), os.fsencode(destination), RENAME_EXCL)
    except AttributeError as error:
        raise OSError(errno.ENOSYS, "atomic no-replace moves are unavailable") from error
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(destination))


def _shared_clash_problem(path: Path, target: Path, names: Sequence[str]) -> str:
    return (f"accounts: repair {path}: resolve clashing entries {', '.join(sorted(names))} "
            + f"with {target}, then rerun")


def _folder_merge_problem(path: Path, target: Path) -> str:
    if not target.is_dir():
        return f"accounts: repair {path}: move its contents into a shared folder at {target}, then rerun"
    clashes = [entry.name for entry in path.iterdir() if os.path.lexists(target / entry.name)]
    return _shared_clash_problem(path, target, clashes) if clashes else ""


def _shared_move_problem(path: Path, target: Path, error: OSError) -> str:
    if error.errno in {errno.EINVAL, errno.ENOSYS, errno.ENOTSUP}:
        return (f"accounts: repair {path}: atomic no-replace moves to {target} are unavailable; "
                + "move the entries without replacing shared content, then rerun")
    return f"accounts: repair {path}: could not move into {target}: {error}; then rerun"


def _repair_link(path: Path, target: Path, shared_home: str = "~/.claude") -> list[str]:
    try:
        if path.is_symlink():
            if _is_expected_link(path, target):
                return []
            path.unlink()
        elif path.exists():
            if not os.path.lexists(target):
                try:
                    _move_shared_entry(path, target)
                except OSError as error:
                    if _is_expected_link(path, target):
                        return []
                    return [_shared_clash_problem(path, target, (path.name,)) if isinstance(error, FileExistsError)
                            else _shared_move_problem(path, target, error)]
                path.symlink_to(target, target_is_directory=target.is_dir())
                print(f"accounts: moved {path} into {target} and linked it", file=sys.stderr)
                return []
            if not path.is_dir():
                return [_real_entry_problem(path, shared_home)]
            entries = sorted(path.iterdir())
            if entries:
                problem = _folder_merge_problem(path, target)
                if problem:
                    return [problem]
                moved: list[str] = []
                for entry in entries:
                    try:
                        _move_shared_entry(entry, target / entry.name)
                    except OSError as error:
                        if _is_expected_link(path, target):
                            return []
                        problem = (_shared_clash_problem(path, target, (entry.name,))
                                   if isinstance(error, FileExistsError)
                                   else _shared_move_problem(path, target, error))
                        if moved:
                            remaining = ", ".join(item.name for item in entries if item.name not in moved)
                            problem += (f"; already moved {', '.join(moved)} into {target}; "
                                        + f"remaining in {path}: {remaining}; rerun to finish")
                        return [problem]
                    moved.append(entry.name)
                path.rmdir()
                path.symlink_to(target, target_is_directory=True)
                print(f"accounts: merged {path} into {target} and linked it", file=sys.stderr)
                return []
            path.rmdir()
        path.symlink_to(target, target_is_directory=target.is_dir())
        return []
    except OSError:
        if _is_expected_link(path, target):
            return []
        raise


def _shared_repair_problems(
    destination: Path, source_dir: Path, shared: tuple[str, ...], folders: frozenset[str],
    *, write_through: frozenset[str] = NO_WRITE_THROUGH_FILES,
) -> list[str]:
    """Judge shared entries without performing any of their possible repairs."""
    if destination == source_dir:
        return []
    if not source_dir.is_dir():
        return _shared_link_problems(destination, source_dir, shared, folders, write_through=write_through)
    problems: list[str] = []
    for name in shared:
        path, target = destination / name, source_dir / name
        try:
            if target.is_symlink() and not target.exists():
                problems.extend(_shared_link_problems(destination, source_dir, (name,), frozenset()))
                continue
            if path.is_symlink():
                if (not os.path.lexists(target) and name not in folders
                        and not _is_expected_link(path, target)):
                    problems.extend(_shared_link_problems(destination, source_dir, (name,), frozenset()))
                continue
            if not path.exists() or not os.path.lexists(target):
                continue
            if not path.is_dir():
                problems.append(_real_entry_problem(path, f"~/{source_dir.name}"))
            elif any(path.iterdir()):
                problem = _folder_merge_problem(path, target)
                if problem:
                    problems.append(problem)
        except OSError as error:
            problems.append(f"accounts: could not inspect {path}: {error}")
    return problems


def _repair_shared_links(
    destination: Path, source_dir: Path, shared: tuple[str, ...], folders: frozenset[str],
    *, write_through: frozenset[str] = NO_WRITE_THROUGH_FILES,
) -> list[str]:
    """Repair entries inside an existing shared home; never create an empty shared file."""
    if (destination == source_dir or destination.is_symlink() or not destination.is_dir()
            or not source_dir.is_dir()):
        return []
    problems: list[str] = []
    for name in shared:
        target = source_dir / name
        path = destination / name
        try:
            if not os.path.lexists(target):
                if path.exists() and not path.is_symlink():
                    problems.extend(_repair_link(path, target, f"~/{source_dir.name}"))
                    continue
                if name in folders:
                    target.mkdir(mode=0o700, exist_ok=True)
                    target.chmod(0o700)
                elif name not in write_through:
                    if _is_expected_link(path, target):
                        try:
                            path.unlink()
                        except OSError:
                            if os.path.lexists(path):
                                raise
                    continue
            problems.extend(_repair_link(path, target, f"~/{source_dir.name}"))
        except OSError as error:
            if not _is_expected_link(path, target):
                problems.append(f"accounts: could not link {path}: {error}")
    return problems


def _identity_link_problems(
    config_dir: Path,
    entries: tuple[str, ...] = IDENTITY_ENTRIES,
) -> list[str]:
    return [
        f"accounts: {path} is a link; identity stays in each account dir"
        for name in entries
        if (path := config_dir / name).is_symlink()
    ]


def read_json_object(path: Path | io.StringIO) -> dict[str, object]:
    decoded = cast(object, json.loads(path.read_text(encoding="utf-8") if isinstance(path, Path) else path.read()))
    if not isinstance(decoded, dict):
        raise ValueError("expected a JSON object")
    return cast(dict[str, object], decoded)


def _trusted_folders(folders: str) -> tuple[str, ...]:
    """Resolve the configured project paths for this machine."""
    if not folders:
        return ()
    result: list[str] = []
    for folder in folders.split(":"):
        path = Path(folder).expanduser()
        if path.is_absolute():
            result.append(str(path))
        else:
            print("accounts: anomaly: trust folder is not an absolute path", file=sys.stderr)
    return tuple(dict.fromkeys(result))


def with_trusted_folders(source: dict[str, object], folders: tuple[str, ...]) -> dict[str, object]:
    """Change only the configured projects' trust bit; seed and repair share it."""
    if not folders:
        return source
    raw_projects = source.get("projects", {})
    if not isinstance(raw_projects, dict):
        raise ValueError("projects must be an object")
    projects = dict(cast(dict[str, object], raw_projects))
    for folder in folders:
        raw_project = projects.get(folder, {})
        if not isinstance(raw_project, dict):
            raise ValueError("configured trust project must be an object")
        projects[folder] = {**cast(dict[str, object], raw_project), "hasTrustDialogAccepted": True}
    return {**source, "projects": projects}


def without_project_entries(source: dict[str, object], folders: tuple[str, ...]) -> dict[str, object]:
    """Remove project entries for the exact folder keys. Preserve all other entries and settings."""
    if not folders:
        return source
    raw_projects = source.get("projects", {})
    if not isinstance(raw_projects, dict):
        raise ValueError("projects must be an object")
    projects = cast(dict[str, object], raw_projects)
    remaining = {folder: project for folder, project in projects.items() if folder not in folders}
    return {**source, "projects": remaining} if len(remaining) != len(projects) else source


@contextmanager
def _account_home_lock(home: Path) -> Generator[None]:
    """Serialize account-file publication with setup's directory flock."""
    directory = os.open(home, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        yield
    finally:
        os.close(directory)


@dataclass(frozen=True)
class TrustConfiguration:
    """Configured folders for one trust or seed operation."""

    folders: tuple[str, ...]


def trust_configuration() -> TrustConfiguration:
    """Read and validate all trust settings before any home mutation or lock."""
    try:
        folders = conf.read("accounts").value("trust.folders", str, allow_blank=True)
    except conf.Unusable as error:
        raise AccountsError(f"accounts: {error}") from error
    return TrustConfiguration(_trusted_folders(folders))


def _change_trust_file(home: Path, path: Path,
                       change: Callable[[dict[str, object]], dict[str, object]]) -> bool:
    with _account_home_lock(home), file_lock.claude_config_lock(path):
        while True:
            before_mode = stat.S_IMODE(path.stat().st_mode)
            before = path.read_bytes()
            original = read_json_object(io.StringIO(before.decode("utf-8")))
            updated = change(original)
            if updated == original:
                return False
            published = json.dumps(updated, indent=2, ensure_ascii=False) + "\n"
            with atomic_file.prepared_replacement(path, published, mode=before_mode) as temporary:
                if path.read_bytes() != before or stat.S_IMODE(path.stat().st_mode) != before_mode:
                    continue
                os.replace(temporary, path)
                atomic_file.sync_folder(path.parent)
                if path.read_bytes() == published.encode("utf-8"):
                    return True
                # Preserve changes from writers that do not use the lock.


def _trust_file(home: Path, path: Path, configuration: TrustConfiguration) -> bool:
    return _change_trust_file(home, path, lambda source: with_trusted_folders(source, configuration.folders))


@dataclass(frozen=True)
class AccountTrustFile:
    """The trust file and account home used for locked publication."""

    label: str
    home: Path
    path: Path


def _account_trust_files() -> list[AccountTrustFile]:
    homes = [NamedAccount("~/.claude", main_config_dir()), *_existing_named_accounts()]
    return [AccountTrustFile(home.label, home.dir,
                            accounts_home() / ".claude.json" if home.dir == main_config_dir()
                            else home.dir / ".claude.json") for home in homes]


def source_has_claude_trust(source: Path) -> bool:
    """Return whether any account trusts the source through the shared Claude trust check."""
    from scripts.herdr import herdr

    try:
        files = _account_trust_files()
    except (OSError, ValueError) as error:
        print(f"accounts: anomaly: cannot list trust files ({type(error).__name__})", file=sys.stderr)
        return False
    for account_file in files:
        try:
            if isinstance(herdr.claude_trust(source, account_file.path), herdr.Trusted):
                return True
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as error:
            print(f"accounts: anomaly: {account_file.path}: cannot check trust ({type(error).__name__})", file=sys.stderr)
    return False


@dataclass(frozen=True)
class FolderTrustComplete:
    """Every existing account file has the requested folder trust state."""


@dataclass(frozen=True)
class FolderTrustFailed:
    """One or more account files could not receive the requested folder trust state."""

    reasons: tuple[str, ...]

    def report(self) -> None:
        for reason in self.reasons:
            print(reason, file=sys.stderr)


def set_claude_folder_trust(folder: Path, *, trusted: bool) -> FolderTrustComplete | FolderTrustFailed:
    """Set folder trust in each existing account file and return all failures."""
    try:
        key = str(folder.resolve())
        files = _account_trust_files()
    except (OSError, ValueError) as error:
        return FolderTrustFailed((f"accounts: anomaly: cannot prepare folder trust ({type(error).__name__}): {error}",))
    change = with_trusted_folders if trusted else without_project_entries
    failures: list[str] = []
    for account_file in files:
        try:
            _ = account_file.path.stat()
            _ = _change_trust_file(account_file.home, account_file.path, lambda source: change(source, (key,)))
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as error:
            failures.append(f"accounts: anomaly: {account_file.path}: cannot change trust ({type(error).__name__}): {error}")
    return FolderTrustFailed(tuple(failures)) if failures else FolderTrustComplete()


def trust_accounts() -> int:
    """Apply configured trust to each home independently without inspecting identity."""
    configuration = trust_configuration()
    failures = False
    for account_file in _account_trust_files():
        try:
            changed = _trust_file(account_file.home, account_file.path, configuration)
            state = "updated" if changed else "unchanged"
            print(f"{account_file.label}: trust {state}")
        except (OSError, ValueError) as error:
            print(f"{account_file.label}: trust failed: {error}", file=sys.stderr)
            failures = True
    return int(failures)


def _filtered_seed(source: dict[str, object], folders: tuple[str, ...]) -> ClaudeConfigSeed:
    seed: dict[str, object] = {
        key: source[key] for key in TOP_LEVEL_SEED_KEYS if key in source
    }
    raw_projects = source.get("projects")
    if isinstance(raw_projects, dict):
        projects: dict[str, ProjectSeed] = {}
        for project_path, raw_project in cast(
            dict[object, object], cast(object, raw_projects)
        ).items():
            if not isinstance(project_path, str) or not isinstance(raw_project, dict):
                continue
            project = cast(dict[str, object], cast(object, raw_project))
            filtered: dict[str, object] = {
                key: project[key] for key in PROJECT_SEED_KEYS if key in project
            }
            projects[project_path] = cast(ProjectSeed, cast(object, filtered))
        seed["projects"] = projects
    return cast(ClaudeConfigSeed, cast(object, with_trusted_folders(seed, folders)))


def _seed_config(destination: Path, configuration: TrustConfiguration) -> list[str]:
    source = accounts_home() / ".claude.json"
    try:
        with _account_home_lock(destination.parent):
            atomic_file.remove_dead_temporary_files(destination)
            if destination.exists():
                existing = destination.lstat()
                if not stat.S_ISREG(existing.st_mode) or existing.st_size:
                    return []
                destination.unlink()
            seed = _filtered_seed(read_json_object(source), configuration.folders)
            _ = atomic_file.create_text_atomic(destination, json.dumps(seed, indent=2, sort_keys=True) + "\n")
    except (OSError, ValueError, TypeError) as error:
        return [f"accounts: could not seed {destination} from {source}: {error}"]
    return []


def setup(label: str) -> list[str]:
    """Build or repair one named account, returning every refusal or failure."""
    label = note_file.canonical_label(label)
    if _label_is(label, "codex"):
        return _setup_codex_home(label)
    configuration = trust_configuration()
    destination = account_dir(label)
    problems: list[str] = []
    try:
        destination.mkdir(mode=0o700, parents=True, exist_ok=True)
        destination.chmod(0o700)
    except OSError as error:
        return [f"accounts: could not create {destination}: {error}"]

    problems.extend(
        _identity_link_problems(destination, IDENTITY_ENTRIES_NOT_SEEDED)
    )
    problems.extend(_repair_shared_links(
        destination, main_config_dir().absolute(), SHARED, ALWAYS_LINKED,
    ))

    problems.extend(_seed_config(destination / ".claude.json", configuration))
    return problems


def _link_problems(destination: Path) -> list[str]:
    return _shared_link_problems(destination, main_config_dir().absolute(), SHARED, ALWAYS_LINKED)


def _shared_link_problems(
    destination: Path, source_dir: Path, shared: tuple[str, ...], required: frozenset[str],
    *, write_through: frozenset[str] = NO_WRITE_THROUGH_FILES,
) -> list[str]:
    problems: list[str] = []
    for name in shared:
        target = source_dir / name
        path = destination / name
        if name in required and not os.path.lexists(target) and (
                not os.path.lexists(path) or _is_expected_link(path, target)):
            continue
        if name not in required and not os.path.lexists(target) and not os.path.lexists(path):
            continue
        if path.is_symlink():
            if not _is_expected_link(path, target):
                try:
                    actual = os.readlink(path)
                except OSError:
                    actual = "unreadable"
                problems.append(
                    f"accounts: {path} points to {actual}, not {target}"
                )
            elif not path.exists() and not (name in write_through and not os.path.lexists(target)):
                problems.append(f"accounts: {path} is broken")
        elif path.exists():
            problems.append(_real_entry_problem(path, f"~/{source_dir.name}"))
        else:
            problems.append(f"accounts: {path} is missing")
    return problems


def _directory_identity(config_dir: Path) -> ClaudeDirectoryIdentity:
    path = agent_accounts.claude_config_file(config_dir)
    try:
        values = read_json_object(path)
    except FileNotFoundError:
        return ClaudeDirectoryLoggedOut()
    except (OSError, ValueError, UnicodeError) as error:
        return UnreadableClaudeDirectoryIdentity(f"accounts: could not read {path}: {error}")
    oauth = values.get("oauthAccount")
    if oauth is None:
        return ClaudeDirectoryLoggedOut()
    if isinstance(oauth, dict):
        login = cast(dict[str, object], oauth).get("emailAddress")
        if isinstance(login, str) and login.strip():
            return ClaudeDirectoryLogin(login)
    return UnreadableClaudeDirectoryIdentity(f"accounts: {path} has an invalid oauthAccount identity", "identity")


_account_notes_directory = note_file.notes_dir


def _account_note(label: str) -> AccountNote:
    label = note_file.canonical_label(label)
    path = note_file.note_path(label)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return MissingAccountNote(f"accounts: {label} has no account note at {path}")
    except OSError as error:
        return UnreadableAccountNote(f"accounts: could not read {path}: {error}", read_failed=True)
    except UnicodeError as error:
        return UnreadableAccountNote(f"accounts: could not read {path}: {error}")
    close = text.find("\n---", 3)
    if text.startswith("---\n") and close != -1:
        parsed = note_file.parse_account_label(label)
        assert isinstance(parsed, note_file.NumberedAccountLabel)
        login = note_file.Note(path, parsed.tool, text, 4, close, parsed.label).get("login")
        if isinstance(login, str) and login.strip() and login not in {"null", "~"}:
            return ExpectedAccountLogin(login)
    return UnreadableAccountNote(f"accounts: {path} has no readable login in its frontmatter")


def _note_source(label: str, expected: MissingAccountNote | UnreadableAccountNote) -> ObservedStateCause:
    return ObservedStateCause(expected.problem, ProblemCauseKey(
        "note" if isinstance(expected, MissingAccountNote) else "unreadable note",
        CauseAccount(label), CauseFile(str(note_file.note_path(label)))))


def _private_identity_problems(destination: Path) -> list[str]:
    problems: list[str] = []
    for name in (".credentials.json", "account-label"):
        path = destination / name
        if path.is_symlink():
            continue
        try:
            if name == ".credentials.json":
                _ = read_json_object(path)
            else:
                _ = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except (OSError, ValueError, UnicodeError) as error:
            problems.append(f"accounts: could not read {path}: {error}")
    return problems


def account_directory_readiness(label: str) -> AccountDirectoryReadiness:
    """Read launch safety and login matching once, retaining every diagnostic."""
    label = note_file.canonical_label(label)
    selected = NamedAccount(label, account_dir(label))
    expected = _account_note(label)
    return replace(_inspect_account_directory(selected, expected), note_source=(
        _note_source(label, expected) if isinstance(expected, (MissingAccountNote, UnreadableAccountNote))
        else NO_OBSERVED_STATE_CAUSE))


def _observed_state_cause(selected: NamedAccount, kind: ProblemKind, path: Path,
                          diagnostic: str) -> ObservedStateCause:
    return ObservedStateCause(diagnostic, ProblemCauseKey(kind, CauseAccount(selected.label), CauseFile(str(path))))


def _inspect_account_directory(
    selected: NamedAccount, expected: AccountNote, *, allow_shared_repair: bool = False,
) -> AccountDirectoryReadiness:
    label = selected.label
    destination = selected.dir
    if destination.is_symlink():
        diagnostic = f"accounts: {destination} is a link; an account dir must be a real directory"
        return AccountDirectoryBrokenLinks((diagnostic,), _observed_state_cause(selected, "access", destination, diagnostic))
    try:
        metadata = destination.stat()
        if not stat.S_ISDIR(metadata.st_mode):
            diagnostic = f"accounts: {destination} is not a directory"
            return AccountDirectoryBrokenLinks((diagnostic,), _observed_state_cause(selected, "access", destination, diagnostic))
    except FileNotFoundError:
        diagnostic = f"accounts: {destination} is missing"
        return AccountDirectoryNotSetUp((diagnostic,), _observed_state_cause(selected, "access", destination, diagnostic))
    except OSError as error:
        diagnostic = f"accounts: could not inspect {destination}: {error}"
        return AccountDirectoryUnreadable((diagnostic,), _observed_state_cause(selected, "access", destination, diagnostic))
    identity_problems = _identity_link_problems(destination)
    shared_problems = (_shared_repair_problems(destination, main_config_dir().absolute(), SHARED, ALWAYS_LINKED)
                       if allow_shared_repair else _link_problems(destination))
    links = [*identity_problems, *shared_problems]
    private_problems = _private_identity_problems(destination)
    problems = [*links, *private_problems]
    # Do not follow an unsafe identity link, even while collecting diagnostics.
    if (destination / ".claude.json").is_symlink():
        if not isinstance(expected, ExpectedAccountLogin):
            problems.append(expected.problem)
        path = destination / ".claude.json"
        diagnostic = f"accounts: {path} is a link; identity stays in each account dir"
        return AccountDirectoryBrokenLinks(tuple(problems), _observed_state_cause(selected, "access", path, diagnostic))
    state_source: ObservedStateCause | NoObservedStateCause = NO_OBSERVED_STATE_CAUSE
    identity = _directory_identity(destination)
    if isinstance(identity, UnreadableClaudeDirectoryIdentity):
        problems.append(identity.problem)
        state_source = _observed_state_cause(selected, identity.cause_kind,
            agent_accounts.claude_config_file(destination), identity.problem)
    if isinstance(expected, UnreadableAccountNote):
        problems.append(expected.problem)
    if isinstance(identity, ClaudeDirectoryLoggedOut):
        diagnostic = f"accounts: {destination} is not logged in"
        problems.append(diagnostic)
        state_source = _observed_state_cause(selected, "signed out", destination, diagnostic)
    if isinstance(expected, MissingAccountNote):
        problems.append(expected.problem)
    wrong_login = False
    if isinstance(identity, ClaudeDirectoryLogin) and isinstance(expected, ExpectedAccountLogin):
        wrong_login = identity.login.casefold() != expected.login.casefold()
        if wrong_login:
            problems.append(
                f"accounts: ~/.claude{_label_number(label)} holds a different login from {label}; "
                + claude_login_cli.step(label)
            )
    if links:
        return AccountDirectoryBrokenLinks(tuple(problems), state_source)
    if (
        isinstance(identity, UnreadableClaudeDirectoryIdentity)
        or isinstance(expected, UnreadableAccountNote)
        or private_problems
        or isinstance(identity, ClaudeDirectoryLogin) and isinstance(expected, MissingAccountNote)
    ):
        return AccountDirectoryUnreadable(tuple(problems), state_source)
    if isinstance(identity, ClaudeDirectoryLoggedOut):
        return AccountDirectoryLoggedOut(tuple(problems), state_source)
    if wrong_login:
        return AccountDirectoryWrongLogin(identity.login, tuple(problems))
    return AccountDirectoryReady(identity.login)


def check(label: str) -> list[str]:
    """Return every reason a numbered account is not fit to launch."""
    label = note_file.canonical_label(label)
    refuse_default(label)
    if _label_is(label, "codex"):
        return _check_codex_home(label, accounts_home() / ".codex")
    parsed = numbered_account_label(label, "claude")
    expected = _account_note(parsed.label)
    directory = account_dir(parsed.label)
    return list(_inspect_account_directory(NamedAccount(label, directory), expected).problems)


def _setup_codex_home(label: str) -> list[str]:
    destination = codex_setup_home(label)
    expected = _account_note(label)
    if not isinstance(expected, ExpectedAccountLogin):
        return [expected.problem]
    for home in _codex_identity_homes(accounts_home() / ".codex"):
        if home != destination and _codex_home_login(home).casefold() == expected.login.casefold():
            return [
                f"accounts: cannot set up {label}: {_codex_folder(home)} already holds its login; "
                + "two homes on one login break token refresh"
            ]
    problems = _link_codex_home(label)
    if not problems:
        prepared = _prepare_codex_home(label)
        if isinstance(prepared, agent_accounts.CodexHomePreparationFailed):
            problems.append(f"accounts: {prepared.problem}")
    return problems


def _prepare_codex_home(label: str) -> agent_accounts.CodexHomePreparation:
    destination = codex_setup_home(label)
    print(
        f"Wait for {label} ({_codex_folder(destination)}) to finish its shared session index "
        + "and answer initialize; an interrupted index can hold startup for 15 minutes, "
        + f"then indexing must finish; limit {agent_accounts.CODEX_HOME_PREPARATION_SECONDS / 60:g} minutes.",
        flush=True,
    )
    import asyncio  # Only a live Codex read needs it; a launch starts faster without it.
    return asyncio.run(agent_accounts.prepare_codex_home(destination))


def _link_codex_home(label: str) -> list[str]:
    """Prepare private storage and shared links without starting a Codex process."""
    destination = codex_setup_home(label)
    try:
        destination.mkdir(mode=0o700, parents=True, exist_ok=True)
        destination.chmod(0o700)
    except OSError as error:
        return [f"accounts: could not create {destination}: {error}"]
    problems = _repair_shared_links(
        destination, (accounts_home() / ".codex").absolute(), CODEX_SHARED, CODEX_ALWAYS_LINKED,
        write_through=CODEX_WRITE_THROUGH,
    )
    return problems


def _codex_private_link_problems(home: Path) -> list[str]:
    return [
        f"accounts: {home / name} is a link; sign-in and home state stay in each account home"
        for name in sorted(CODEX_PRIVATE_NAMES) if (home / name).is_symlink()
    ]


def _codex_home_login(home: Path) -> str:
    """Read a home identity without following a linked home or sign-in file."""
    if home.is_symlink() or (home / "auth.json").is_symlink():
        return ""
    return agent_accounts.codex_email_on_disk(home) or ""


def _codex_identity_homes(workers_home: Path) -> list[Path]:
    """Check every listed home and any other home this process knows about."""
    homes = agent_accounts.codex_homes(workers_home)
    process_home = agent_accounts.codex_home()
    if process_home not in homes:
        homes.append(process_home)
    return homes


def _codex_folder(home: Path) -> str:
    return f"~/{home.relative_to(accounts_home())}" if home.is_relative_to(accounts_home()) else str(home)


def _check_codex_home(
    label: str, workers_home: Path, *, allow_shared_repair: bool = False,
) -> list[str]:
    return list(_inspect_codex_home(label, _codex_account_home(label), workers_home,
        allow_shared_repair=allow_shared_repair).problems)


@dataclass(frozen=True)
class CodexHomeInspection:
    """Home checks and the observed fault that explains its account state."""

    problems: tuple[str, ...]
    state_source: ObservedStateCause | NoObservedStateCause = field(default_factory=NoObservedStateCause)


def _inspect_codex_home(label: str, destination: Path, workers_home: Path, *, allow_shared_repair: bool = False) -> CodexHomeInspection:
    folder = _codex_folder(destination)
    if destination.is_symlink():
        diagnostic = f"accounts: {folder} is a link; an account home must be a real directory"
        return CodexHomeInspection((diagnostic,), ObservedStateCause(diagnostic,
            ProblemCauseKey("access", CauseAccount(label), CauseFile(str(destination)))))
    if not destination.exists():
        diagnostic = f"accounts: {folder} is missing"
        return CodexHomeInspection((diagnostic,), ObservedStateCause(diagnostic,
            ProblemCauseKey("access", CauseAccount(label), CauseFile(str(destination)))))
    if not destination.is_dir():
        diagnostic = f"accounts: {folder} is not a directory"
        return CodexHomeInspection((diagnostic,), ObservedStateCause(diagnostic,
            ProblemCauseKey("access", CauseAccount(label), CauseFile(str(destination)))))
    problems = (_check_default_codex_home(workers_home) if destination == accounts_home() / ".codex"
                else _shared_repair_problems(destination, (accounts_home() / ".codex").absolute(), CODEX_SHARED, CODEX_ALWAYS_LINKED,
                                            write_through=CODEX_WRITE_THROUGH)
                if allow_shared_repair
                else _shared_link_problems(destination, (accounts_home() / ".codex").absolute(),
                                           CODEX_SHARED, CODEX_ALWAYS_LINKED, write_through=CODEX_WRITE_THROUGH))
    problems.extend(_codex_private_link_problems(destination))
    if destination != accounts_home() / ".codex":
        try:
            with os.scandir(destination):
                pass
        except OSError as error:
            problems.append(f"accounts: could not inspect {destination}: {error}")
    expected = _account_note(label)
    if not isinstance(expected, ExpectedAccountLogin):
        problems.append(expected.problem)
    login = _codex_home_login(destination)
    if not login:
        problems.append(f"accounts: {folder} is not logged in")
    elif isinstance(expected, ExpectedAccountLogin) and login.casefold() != expected.login.casefold():
        problems.append(f"accounts: {folder} is logged in as {login}, not {label}")
    if login:
        for home in _codex_identity_homes(workers_home):
            if home != destination and _codex_home_login(home).casefold() == login.casefold():
                problems.append(f"accounts: {folder} and {_codex_folder(home)} are logged in as {login}; two homes on one login break token refresh")
    return CodexHomeInspection(tuple(problems))


def _check_default_codex_home(workers_home: Path) -> list[str]:
    home = accounts_home() / ".codex"
    if home.is_symlink():
        return ["accounts: ~/.codex is a link; use a real home"]
    if not home.is_dir():
        return ["accounts: ~/.codex is not a directory; set up ~/.codex first"]
    login = _codex_home_login(home)
    if not login:
        return ["accounts: ~/.codex has no readable sign-in; sign in there before swapping"]
    return [
        f"accounts: ~/.codex and {_codex_folder(other)} hold {login}; keep each login in one home"
        for other in _codex_identity_homes(workers_home)
        if other != home and _codex_home_login(other).casefold() == login.casefold()
    ]


@dataclass(frozen=True)
class PreparedAccount:
    """Account launch variables to apply to a caller's own environment."""
    variables: dict[str, str]
    remove: frozenset[str]


@dataclass(frozen=True)
class AccountRefused:
    """The account cannot start the requested launch."""
    reason: str


_CLAUDE_WEEKLY_CREDIT_REASON = " has credit use off and no weekly usage left. Weekly usage resets at "
_CLAUDE_WEEKLY_CREDIT_LINE = re.compile(
    rb"accounts: claude[1-9][0-9]*" + re.escape(_CLAUDE_WEEKLY_CREDIT_REASON.encode("ascii"))
    + rb"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2} [+-][0-9]{4}\.",
)


def prepared_account(label: str, *, resume: bool) -> PreparedAccount | AccountRefused:
    """Repair and prepare a numbered account for an actual launch."""
    return _prepared_account(label, datetime.now(timezone.utc), resume=resume, repair=True)


def prepared_account_preview(label: str, *, resume: bool) -> PreparedAccount | AccountRefused:
    """Judge a launch after possible repairs without changing the account."""
    return _prepared_account(label, datetime.now(timezone.utc), resume=resume, repair=False)


def check_claude_launch_credit(home: Path | agent_accounts.ClaudeConfigHome, now: datetime) -> None:
    """Refuse a launch when the home maps to an exhausted numbered account."""
    identity = account_identity(home)
    if not isinstance(identity, agent_accounts.NumberedAccount):
        return
    with conf.diagnostics(report=False):
        credits = agent_accounts.claude_credits_setting(identity.label, report_invalid=False)
        if not isinstance(credits, agent_accounts.CreditsOff):
            return
        try:
            reading = refusals.stored_reading("claude", identity.login, now)
        except conf.Unusable:
            return
    reset = refusals.claude_weekly_credit_block(credits, reading, now)
    if isinstance(reset, KnownReset):
        reset_at = reset.at.astimezone(user_zone()).strftime("%Y-%m-%d %H:%M %z")
        raise AccountsError(f"accounts: {identity.label}{_CLAUDE_WEEKLY_CREDIT_REASON}{reset_at}.")


def _prepared_account(
    label: str, now: datetime, *, resume: bool, repair: bool, checks_credit: bool = True,
) -> PreparedAccount | AccountRefused:
    del resume
    label = note_file.canonical_label(label)
    try:
        refuse_default(label)
        if label in ("unit", "showrunner", "units", "showrunners"):
            selected = role_account("unit" if label in ("unit", "units") else "showrunner")
        else:
            parsed = numbered_account_label(label, "claude")
            selected = NamedAccount(parsed.label, account_dir(parsed.label))
        if checks_credit:
            check_claude_launch_credit(selected.dir, now)
    except AccountsError as error:
        return AccountRefused(str(error))
    if repair:
        for problem in _repair_shared_links(selected.dir, main_config_dir().absolute(), SHARED, ALWAYS_LINKED):
            account_anomaly(problem)
    return PreparedAccount(account.named_account_environment(selected.dir), frozenset({"CLAUDE_CODE_OAUTH_TOKEN"}))


def account_anomaly(reason: str) -> None:
    """Report an anomaly without stopping the operation."""
    print("accounts: anomaly: " + reason.removeprefix("accounts: ").splitlines()[0], file=sys.stderr)


class LaunchShellEnvironment(Protocol):
    @property
    def env(self) -> Mapping[str, str]: ...


class LaunchShellRefusal(Protocol):
    @property
    def reason(self) -> str: ...


class NixShellLoader(Protocol):
    Loaded: type[LaunchShellEnvironment]
    NoEnvrc: type[LaunchShellEnvironment]
    Refused: type[LaunchShellRefusal]

    def ensure(self, directory: Path, base_env: Mapping[str, str]) -> LaunchShellEnvironment | LaunchShellRefusal: ...


class LaunchShellError(AccountsError):
    """The folder's shell could not be loaded for this launch."""


def launch_shell_environment(directory: Path) -> dict[str, str]:
    """Load the shared helper only when an account is about to launch."""
    try:
        loader = cast(NixShellLoader, cast(object, import_module("scripts.lib.nix_env")))
    except ImportError as error:
        raise LaunchShellError("accounts: nix shell helper unavailable (scripts/lib/nix_env.py); update the shared scripts") from error
    base_env = dict(os.environ)
    result = loader.ensure(directory, base_env)
    if isinstance(result, loader.Refused):
        account_anomaly(result.reason)
        return base_env
    if isinstance(result, (loader.Loaded, loader.NoEnvrc)):
        environment = dict(result.env)
        # The folder's shell must not change the launcher's account home.
        if "HOME" in base_env:
            environment["HOME"] = base_env["HOME"]
        else:
            _ = environment.pop("HOME", None)
        return environment
    account_anomaly("nix shell helper returned an unsupported result")
    return base_env


def _update_codex(options: list[str], *, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> int:
    """Update both shared installs and report one result for each machine."""
    account_config = read_account_settings(account_config)
    environment = launch_shell_environment(Path.cwd())
    environment["CODEX_HOME"] = str(accounts_home() / ".codex")
    machine = remote.local_machine()
    local_ok = False
    try:
        program = resolve_program("codex", environment=environment)
        updated = subprocess.run([program, "update", *options], env=environment, check=False)
        if updated.returncode:
            print(f"{machine}: update failed (exit {updated.returncode})", flush=True)
        else:
            version = subprocess.run([program, "--version"], env=environment,
                capture_output=True, text=True, timeout=account_config.whole("codex_version_timeout_seconds"), check=False)
            local_ok = version.returncode == 0 and bool(version.stdout.strip())
            detail = version.stdout.strip().splitlines()[-1] if local_ok else f"version read failed (exit {version.returncode})"
            print(f"{machine}: {detail}", flush=True)
    except subprocess.TimeoutExpired:
        print(f"{machine}: version read timed out", flush=True)
    except OSError:
        print(f"{machine}: codex could not start", flush=True)

    machine = remote.other_machine()
    command = 'CODEX_HOME="$HOME/.codex" "$HOME/.local/bin/codex" update >&2 && "$HOME/.local/bin/codex" --version'
    try:
        updated = peer_reach.confirmed_process(machine, ("ssh", "-o", "BatchMode=yes", machine), command, lambda argv: subprocess.run(
            argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=account_config.whole("codex_update_timeout_seconds"), check=False))
    except (subprocess.TimeoutExpired, OSError):
        print(f"{machine}: unreachable; run codex update there")
        return 1
    if updated.returncode == peer_reach.SSH_NOT_CONNECTED:
        reason = "the update result is not known" if peer_reach.NO_EXIT_CODE in updated.stderr else "unreachable"
        print(f"{machine}: {reason}; run codex update there")
        return 1
    if updated.returncode:
        print(f"{machine}: update failed (exit {updated.returncode})")
        return 1
    if not updated.stdout.strip():
        print(f"{machine}: version read failed")
        return 1
    print(f"{machine}: {updated.stdout.strip().splitlines()[-1]}")
    return 0 if local_ok else 1


def _exec_codex_account(label: str, arguments: list[str], *, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> int:
    """Launch Codex on a checked account, including the stored workers selection."""
    account_config = read_account_settings(account_config)
    if arguments[:1] == ["update"]:
        return _update_codex(arguments[1:], account_config=account_config)
    override = os.environ.get("CODEX_BIN", "")
    program = _launch_program("codex", os.environ, override=override) if override else ""
    environment = launch_shell_environment(Path.cwd())
    if isinstance(_launch_member("codex", arguments, environment), member_launch.LaunchWithoutStaff):
        selected_label = role_account("workers").label if label == "workers" else label
        target = check_codex_target(selected_label, accounts_home() / ".codex")
        environment = member_launch.codex_command(environment=environment, codex_home=target.home).environment
    else:
        environment[LAUNCH_ACCOUNT_REQUEST] = label
    return _exec_agent("codex", program or _launch_program("codex", environment), arguments, models_registry.agent_environment(environment))


@dataclass(frozen=True)
class LoginRenewed:
    """A probe ran and usage no longer reports an expired login."""


@dataclass(frozen=True)
class LoginRenewalFailed:
    detail: str


@dataclass(frozen=True)
class LoginProbeExpired(LoginRenewalFailed):
    login: str
    previous_end: agent_accounts.LoginEndKnown | agent_accounts.LoginEndUnknown = field(
        default_factory=agent_accounts.LoginEndUnknown)
    detail: str = field(default="login expired", init=False)


@dataclass(frozen=True)
class LoginProbeExpiryRetired:
    """A later login end supersedes the probe expiry."""


LoginProbeResult = LoginRenewed | LoginRenewalFailed
LoginRenewalResult = LoginProbeResult | LoginProbeExpiryRetired


@dataclass(frozen=True)
class LoginRenewalAttempt:
    at: datetime
    result: LoginRenewalResult


def login_renewal_record(attempt: LoginRenewalAttempt) -> dict[str, str]:
    """Encode one probe result for login_renewals.json."""
    if isinstance(attempt.result, LoginRenewed):
        return {"at": attempt.at.isoformat(), "outcome": "renewed", "detail": ""}
    if isinstance(attempt.result, LoginProbeExpiryRetired):
        return {"at": attempt.at.isoformat(), "outcome": "expiry_retired", "detail": ""}
    if isinstance(attempt.result, LoginProbeExpired):
        record = {"at": attempt.at.isoformat(), "outcome": "login_expired", "detail": attempt.result.detail,
                  "login": attempt.result.login}
        if (previous_end := agent_accounts.login_end_iso(attempt.result.previous_end)) is not None:
            record["previous_end"] = previous_end
        return record
    return {"at": attempt.at.isoformat(), "outcome": "failed", "detail": attempt.result.detail}


def login_renewals_file() -> Path:
    return accounts_home() / ".local" / "state" / "accounts" / "login_renewals.json"


def login_renewal_attempts() -> dict[str, LoginRenewalAttempt]:
    """Read local probe results. Discard damaged state so the next attempt replaces it."""
    try:
        raw = cast(object, json.loads(login_renewals_file().read_text()))
        if not isinstance(raw, dict):
            return {}
        attempts: dict[str, LoginRenewalAttempt] = {}
        for label, value in cast(dict[str, object], raw).items():
            if not isinstance(value, dict):
                return {}
            item = cast(dict[str, object], value)
            at, outcome, detail = item.get("at"), item.get("outcome"), item.get("detail")
            if not isinstance(at, str) or not isinstance(outcome, str) or not isinstance(detail, str):
                return {}
            stamp = datetime.fromisoformat(at)
            if stamp.tzinfo is None:
                return {}
            if outcome == "refused":
                # An older version refused this probe, so no probe ran.
                continue
            result: LoginRenewalResult
            if outcome == "renewed":
                result = LoginRenewed()
            elif outcome == "expiry_retired":
                result = LoginProbeExpiryRetired()
            elif outcome == "login_expired":
                login = item.get("login")
                if not isinstance(login, str) or not login:
                    return {}
                result = LoginProbeExpired(login, agent_accounts.login_end_from_iso(item.get("previous_end")))
            elif outcome == "failed":
                result = LoginRenewalFailed(detail)
            else:
                return {}
            attempts[label] = LoginRenewalAttempt(stamp, result)
        return attempts
    except (OSError, ValueError):
        return {}


def _reset_after_attempt(previous: LoginRenewalAttempt, reset: datetime | NoResetKnown, now: datetime) -> bool:
    return isinstance(reset, datetime) and previous.at < reset <= now


def next_login_renewal(previous: LoginRenewalAttempt | None, reset: datetime | NoResetKnown,
                       now: datetime, interval: timedelta) -> datetime:
    """A weekly reset permits a new attempt before the interval ends."""
    if previous is None or _reset_after_attempt(previous, reset, now):
        return now
    return max(now, previous.at + interval)


def save_login_renewal_attempt(label: str, attempt: LoginRenewalAttempt, *,
                               replaces: LoginRenewalAttempt | None = None) -> None:
    """Save one attempt without overwriting another writer's update."""
    path = login_renewals_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_suffix(".lock")):
        attempts = login_renewal_attempts()
        current = attempts.get(label)
        if replaces is not None and current != replaces:
            return
        if current is not None and current.at > attempt.at:
            return
        attempts[label] = attempt
        recorded = {name: login_renewal_record(item) for name, item in attempts.items()}
        atomic_file.write_locked_atomic(path, json.dumps(recorded, sort_keys=True) + "\n", mode=0o600)


class ClaudeLoginExpiry(Enum):
    UNPROVEN = auto()
    STORED_END = auto()
    PROBE = auto()


CLAUDE_LOGIN_TOKEN_UNAVAILABLE = (agent_accounts.UsageReadOutcome.STALE_TOKEN,
                                  agent_accounts.UsageReadOutcome.NO_LOGIN_TOKEN)


def claude_login_expiry(label: str, login: str, end: agent_accounts.LoginEndKnown | agent_accounts.LoginEndUnknown,
                        outcome: agent_accounts.UsageReadOutcome, attempt: LoginRenewalAttempt | None,
                        now: datetime, *, retire_probe: bool = False) -> ClaudeLoginExpiry:
    """Check the saved login end and explicit expiry reports for this login."""
    probe = attempt.result if attempt is not None and isinstance(attempt.result, LoginProbeExpired) else None
    if probe is not None and probe.login.casefold() != login.casefold():
        probe = None
    if (attempt is not None and probe is not None and isinstance(end, agent_accounts.LoginEndKnown)
            and end.at > now and (isinstance(probe.previous_end, agent_accounts.LoginEndUnknown)
                                  or end.at > probe.previous_end.at)):
        if retire_probe:
            try:
                save_login_renewal_attempt(label, LoginRenewalAttempt(attempt.at, LoginProbeExpiryRetired()),
                                           replaces=attempt)
            except OSError as error:
                print(f"accounts: could not retire the login probe for {label}: {error}", file=sys.stderr)
        probe = None
    if isinstance(end, agent_accounts.LoginEndKnown) and end.at <= now:
        return ClaudeLoginExpiry.STORED_END
    if outcome in CLAUDE_LOGIN_TOKEN_UNAVAILABLE and probe is not None:
        return ClaudeLoginExpiry.PROBE
    return ClaudeLoginExpiry.UNPROVEN


# A read is held or rate limited only after its check that the login token is current.
CLAUDE_LOGIN_TOKEN_CURRENT = (agent_accounts.UsageReadOutcome.OK, agent_accounts.UsageReadOutcome.HELD,
                              agent_accounts.UsageReadOutcome.RATE_LIMITED_429)


def renew_login(label: str, *, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> LoginProbeResult:
    """Run a quiet probe, then keep its new usage reading. Never expose probe output."""
    account_config = read_account_settings(account_config)
    parsed = numbered_account_label(label, "claude")
    expected = _require_claude_account_note(parsed.label)
    directory = account_dir(parsed.label)
    saved = usage_store.load().get(usage_store.key("Claude", expected.login), {})
    previous_end = agent_accounts.login_end_from_iso(saved.get("login_ends_at"))
    timeout_seconds = account_config.whole("login_probe_timeout_seconds")
    try:
        with session_folder.helper_launch(os.environ) as environment:
            probe = subprocess.run([str(SCRIPTS / "lib" / "py"), str(SCRIPTS / "accounts" / "accounts.py"),
                "exec", "--probe", label, "-p", "hello"], cwd=account_config.text("login_probe_directory"),
                # Claude Code on the Mac does not use TMPDIR for its own files.
                env={**environment, "CLAUDE_CODE_TMPDIR": environment["TMPDIR"]},
                stdin=subprocess.DEVNULL, timeout=timeout_seconds, capture_output=True)
    except subprocess.TimeoutExpired:
        return LoginRenewalFailed(f"timed out after {timeout_seconds:g} s")
    except OSError:
        return LoginRenewalFailed("probe could not start")
    if probe.returncode != 0:
        if claude_login_cli.reports_expiry(probe.stdout) or claude_login_cli.reports_expiry(probe.stderr):
            return LoginProbeExpired(expected.login, previous_end)
        if probe.returncode == 2:
            try:
                _ = resolve_program("claude")
            except FileNotFoundError as error:
                return LoginRenewalFailed(str(error))
    # A probe can renew the token and still end with an error status, as at the weekly limit.
    failed = LoginRenewalFailed(f"probe exited with status {probe.returncode}")
    try:
        report = agent_accounts.claude_live(directory)
        usage_store.save([report], datetime.now(timezone.utc))
    except (OSError, ValueError, RuntimeError):
        return LoginRenewalFailed("usage could not be read") if probe.returncode == 0 else failed
    if probe.returncode != 0:
        return LoginRenewed() if report.usage_read_outcome in CLAUDE_LOGIN_TOKEN_CURRENT else failed
    if (report.usage_read_outcome in CLAUDE_LOGIN_TOKEN_UNAVAILABLE
            or isinstance(report.weekly_read_skip, agent_accounts.StaleTokenSkip)):
        return LoginRenewalFailed("usage still shows no login token"
            if report.usage_read_outcome == agent_accounts.UsageReadOutcome.NO_LOGIN_TOKEN
            else "usage still shows an expired login")
    return LoginRenewed()


_CLAUDE_LOGIN_TOKEN_VARIABLES = (
    "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
    "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR",
)


def exec_account(label: str, arguments: list[str], *, probe: bool = False, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> int:
    """Replace this process with the selected Claude or Codex account."""
    account_config = read_account_settings(account_config)
    label = note_file.canonical_label(label)
    if label == "workers" or _label_is(label, "codex"):
        if probe:
            raise AccountsError("accounts: --probe is only supported for Claude accounts")
        return _exec_codex_account(label, arguments, account_config=account_config)
    starts_session = session_folder.claude_starts_session(arguments)
    if probe or isinstance(_launch_member("claude", arguments, os.environ), member_launch.LaunchWithoutStaff):
        if label == "claude":
            if starts_session:
                check_claude_launch_credit(main_config_dir(), datetime.now(timezone.utc))
            prepared = PreparedAccount({}, frozenset({
                "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_REMOTE_MEMORY_DIR", "CLAUDE_CODE_OAUTH_TOKEN",
            }))
        else:
            # A login renewal must start its probe at the weekly limit. Only that start renews the token.
            prepared = prepare_claude_launch(label, resume="--resume" in arguments,
                                             checks_credit=starts_session and not probe)
    else:
        prepared = PreparedAccount({LAUNCH_ACCOUNT_REQUEST: label}, frozenset())
    environment = launch_shell_environment(Path.cwd())
    for name in prepared.remove:
        _ = environment.pop(name, None)
    environment.update(prepared.variables)
    for name in tuple(environment):
        if name.startswith("SHOWRUNNER_"):
            _ = environment.pop(name, None)
    if probe:
        from scripts.herdr.herdr_types import NATIVE_ID_MARKS

        environment[PROBE_ENV] = "1"
        for name in NATIVE_ID_MARKS:
            _ = environment.pop(name, None)
    program = _launch_program("claude", environment)
    if arguments == [claude_login_cli.COMMAND]:
        for name in _CLAUDE_LOGIN_TOKEN_VARIABLES:
            _ = environment.pop(name, None)
        return _exec_program("claude", program, ["auth", claude_login_cli.COMMAND],
                             models_registry.agent_environment(environment))
    if sys.stdin.isatty() and "RELAUNCH_SUPERVISED" not in environment:
        _ = environment.pop(models_registry.OPERATION_ENVIRONMENT[1], None)
        environment["RELAUNCH_AGENT_TOOL"] = "claude"
        return _exec_relaunch(program, arguments, environment)
    if LAUNCH_ACCOUNT_REQUEST not in environment:
        arguments = models_registry.claude_arguments(arguments, environment)
    return _exec_agent("claude", program, arguments, models_registry.agent_environment(environment))


def _exec_bare(tool: Literal["claude", "codex"], arguments: list[str]) -> int:
    override = os.environ.get(f"{tool.upper()}_BIN", "")
    program = _launch_program(tool, os.environ, override=override) if override else ""
    environment = launch_shell_environment(Path.cwd())
    for name in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_REMOTE_MEMORY_DIR", "CODEX_HOME",
                 "STAFF_ID", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
        if name in os.environ:
            environment[name] = os.environ[name]
        else:
            _ = environment.pop(name, None)
    if (tool == "claude" and session_folder.claude_starts_session(arguments)
            and isinstance(_launch_member(tool, arguments, environment), member_launch.LaunchWithoutStaff)
            and not any(name in environment for name in agent_accounts.CLAUDE_ACCOUNT_OVERRIDE_NAMES)):
        configured = environment.get("CLAUDE_CONFIG_DIR")
        home = (agent_accounts.ClaudeConfigHome(Path(configured).absolute(), agent_accounts.ClaudeConfigLayout.EXPLICIT)
                if configured else agent_accounts.claude_home_for_directory(main_config_dir()))
        check_claude_launch_credit(home, datetime.now(timezone.utc))
    return _exec_agent(tool, program or _launch_program(tool, environment), arguments, models_registry.agent_environment(environment))


def _launch_program(tool: Literal["claude", "codex"], environment: Mapping[str, str], *, override: str = "") -> str:
    try:
        return resolve_program(tool, environment=environment, override=override)
    except OSError as error:
        raise AccountsError(f"accounts: could not start {tool}: {error}") from error


def _exec_agent(tool: Literal["claude", "codex"], program: str, arguments: list[str],
                environment: dict[str, str]) -> int:
    return _exec_program(tool, program, arguments, environment)


def _exec_relaunch(program: str, arguments: list[str], environment: dict[str, str]) -> int:
    launcher = str(SCRIPTS / "lib" / "py")
    try:
        os.execvpe(launcher, [launcher, str(SCRIPTS / "lib" / "relaunch.py"), "run", "--", program, *arguments], environment)
    except OSError as error:
        raise AccountsError(f"accounts: could not start relaunch: {error}") from error


LAUNCH_ACCOUNT_REQUEST = "ACCOUNTS_LAUNCH_ACCOUNT_REQUEST"
ACCOUNT_LAUNCH_VARIABLES = frozenset({
    *account.NAMED_ACCOUNT_VARIABLES, *agent_accounts.CLAUDE_ACCOUNT_OVERRIDE_NAMES, "CODEX_HOME",
})


def _launch_member(tool: member_launch.Family, arguments: Sequence[str],
                   environment: Mapping[str, str]) -> staff.StaffRow | member_launch.LaunchWithoutStaff:
    if (environment.get(PROBE_ENV) == "1" or
            tool == "claude" and not session_folder.claude_starts_session(arguments) or
            tool == "codex" and (arguments[:1] in (["update"], ["login"], ["logout"], ["mcp"])
                                 or "--version" in arguments or "--help" in arguments)):
        return member_launch.LaunchWithoutStaff()
    return member_launch.launch_member(tool, arguments, environment, Path.cwd(), remote.local_machine())


def exec_prepared_agent(tool: member_launch.Family, program: str, arguments: list[str],
                        environment: dict[str, str], *,
                        member: session_folder.Member | session_folder.FolderOwner = session_folder.FolderOwner.LOOK_UP_SESSION,
                        prepared_pane: bool = False) -> int:
    """Exec an agent with a prepared environment from a pane or supervisor."""
    return _exec_program(tool, program, arguments, environment, member=member, prepared_pane=prepared_pane)


@dataclass(frozen=True)
class BackgroundClaudeWorker:
    """A worker launch whose caller holds the session folder."""

    role: staff.KnownWorkerRole | staff.WorkerRoleUnknown
    kind: member_launch.WorkerStaffKind


class AgentLaunchIdentity(Enum):
    RESOLVE_FROM_REQUEST = "resolve staff from the launch request"


def prepared_worker_exec_command(role: staff.KnownWorkerRole | staff.WorkerRoleUnknown,
                                 program: str, arguments: list[str], *,
                                 kind: member_launch.WorkerStaffKind) -> list[str]:
    """Run the Accounts gate in the worker child."""
    from scripts.production import staff

    return [sys.executable, str(Path(__file__).resolve()), "exec-prepared-worker",
            role.value if isinstance(role, staff.KnownWorkerRole) else "",
            kind, program, *arguments]


def configured_launch_environment(launch: member_launch.ConfiguredLaunch) -> dict[str, str]:
    """Set the account variables for a configured staff start."""
    if isinstance(launch.bound_home, Path):
        if launch.account.tool == "claude":
            return account.named_account_environment(launch.bound_home)
        return member_launch.codex_command(codex_home=launch.bound_home).environment
    label = launch.account.label
    if launch.account.tool == "claude":
        return account.named_account_environment(claude_account_dir(label))
    return member_launch.codex_command(codex_home=_codex_move_target(label).home).environment


def configured_launch_account(launch: member_launch.ConfiguredLaunch) -> AccountSelection:
    """Resolve the configured account to its local launch home."""
    label = launch.account.label
    if launch.account.tool == "claude":
        return NamedAccount(label, launch.bound_home if isinstance(launch.bound_home, Path) else claude_account_dir(label))
    return CodexWorkersAccount(label, launch.bound_home if isinstance(launch.bound_home, Path) else _codex_move_target(label).home)


def _exec_program(tool: Literal["claude", "codex"], program: str, arguments: list[str],
                  environment: dict[str, str], *,
                  member: session_folder.Member | session_folder.FolderOwner = session_folder.FolderOwner.LOOK_UP_SESSION,
                  prepared_pane: bool = False,
                  source: AgentLaunchIdentity | BackgroundClaudeWorker = AgentLaunchIdentity.RESOLVE_FROM_REQUEST,
                  ) -> int:
    from scripts.production import development_roles, staff

    held_folder = ""

    def publication_held(line: str) -> None:
        nonlocal held_folder
        held_folder = line
        _record_folder_warning(LaunchWarningKind.SESSION_FOLDER_HELD)

    try:
        environment = environment.copy()
        codex_settings: member_launch.ConfiguredLaunch | member_launch.LaunchWithoutStaff = member_launch.LAUNCH_WITHOUT_STAFF
        requested_account = environment.pop(LAUNCH_ACCOUNT_REQUEST, "")
        kept_launch = member_launch.take_kept_launch(environment)
        identity = {**environment, "STAFF_ID": member.id} if isinstance(member, session_folder.Member) else environment
        configured: member_launch.ConfiguredLaunch | member_launch.LaunchWithoutStaff = member_launch.LAUNCH_WITHOUT_STAFF
        row: staff.StaffRow | member_launch.LaunchWithoutStaff = member_launch.LAUNCH_WITHOUT_STAFF
        intent = member_launch.bound_unit_launch(environment)
        configuration: models_registry.LaunchModelConfiguration | models_registry.FreshLaunchConfiguration = (
            models_registry.FRESH_LAUNCH_CONFIGURATION)
        name = ""
        if isinstance(source, BackgroundClaudeWorker) and isinstance(source.role, staff.KnownWorkerRole):
            worker_id = staff.StaffId(environment.get("STAFF_ID", ""))
            worker = worker_id if worker_id else member_launch.LAUNCH_WITHOUT_STAFF
            name = claude_flags.parse_claude_flags(arguments).value(frozenset({"--name", "-n"})) if source.kind == "test_worker" else ""
            configuration = models_registry.current_launch_snapshot()
            configured = member_launch.worker_launch(source.role.value, "claude", member=worker, name=name,
                                                     kind=source.kind, configuration=configuration)
            name = source.role.value
        elif isinstance(source, BackgroundClaudeWorker) and source.kind == "test_worker":
            label = moves.test_member_account("showrunners").label
            selected = prepare_claude_launch(label, resume=False)
            environment = {key: value for key, value in environment.items() if key not in ACCOUNT_LAUNCH_VARIABLES}
            environment.update(selected.variables)
        elif isinstance(intent, member_launch.UnitLaunchIntent):
            _ = environment.pop(member_launch.UNIT_LAUNCH_INTENT_ENV, None)
            row = _launch_member(tool, arguments, identity)
            record = staff.authority_snapshot()
            test_launch = validate_unit_launch_account(
                intent, record=record, member=row if isinstance(row, staff.StaffRow) else None)
            if isinstance(row, member_launch.LaunchWithoutStaff):
                owner = models_registry.prospective_unit_owner(intent.name, intent.parent_id, intent.intent_id, record)
                configured = intent.launch()
            else:
                owner = models_registry.resolve_profile_owner("unit", row.id, record)
                configured = member_launch.configured_launch(row.id, worker_family=tool, intent=intent)
            if test_launch and (
                    not isinstance(owner, (models_registry.EnrolledProfileOwner, models_registry.ProspectiveUnitOwner))
                    or owner.enrollment_revision != intent.enrollment_revision):
                raise AccountsError(f"{intent.name}: enrollment changed after the launch intent")
            if Path.cwd().resolve() != intent.checkout.resolve():
                raise AccountsError(f"{intent.name}: launch intent belongs to {intent.checkout}")
            name = intent.name
        else:
            row = _launch_member(tool, arguments, identity)
            if not isinstance(row, member_launch.LaunchWithoutStaff):
                from scripts.herdr import pane_launch

                if (base_kind(row.kind) == "producer" and development_roles.is_test_kind(row.kind)
                        and pane_launch.producer_launch_request_key(row.id) in environment
                        and environment.get(models_registry.OPERATION_ENVIRONMENT[0])):
                    configuration = models_registry.launch_snapshot(environment)
                    configured = member_launch.configured_launch(row.id, worker_family=tool, configuration=configuration)
                elif kept_launch is not None and kept_launch.account.tool == tool and base_kind(row.kind) in ("unit", "showrunner"):
                    configured = kept_launch
                elif (session := member_launch.session_reference(tool, arguments)) and (
                        tool == "codex" or session == row.current_session
                        or claude_flags.parse_claude_flags(arguments).value(claude_flags.RESUME_FLAGS)):
                    # A new --session-id uses the program of the role. A resume can name a session that the row does not.
                    configured = member_launch.configured_launch(
                        row.id, worker_family=tool, resume_family=tool,
                        saved_settings=member_launch.SavedLaunchOf(staff.StaffId(session)))
                else:
                    configured = member_launch.configured_launch(row.id, worker_family=tool)
                name = row.name
        if isinstance(source, BackgroundClaudeWorker):
            _ = environment.pop("STAFF_ID", None)
            _ = environment.pop("MODELS_CONFIG_FILE", None)
        if isinstance(configured, member_launch.ConfiguredLaunch):
            if configured.account.tool != tool:
                raise AccountsError(f"{name}: configured launch uses {configured.account.tool}; restart the member")
            label = configured.account.label
            if tool == "claude":
                configured_env = prepare_claude_launch(label, resume=bool(member_launch.session_reference(tool, arguments))).variables
            elif isinstance(configured.bound_home, Path):
                configured_env = member_launch.codex_command(codex_home=configured.bound_home).environment
            else:
                selected = check_codex_target(label, accounts_home() / ".codex")
                configured_env = member_launch.codex_command(codex_home=selected.home).environment
            kept = member_launch.without_settings(tool, arguments)
            previous = [key for key in ACCOUNT_LAUNCH_VARIABLES if key in environment
                        and environment[key] != configured_env.get(key)]
            if arguments != kept or previous or requested_account and requested_account != label:
                print(f"{name}: configured {label}, {configured.model}, {configured.effort}. "
                      + "Use /set_model, then restart to change the model or effort.", file=sys.stderr)
            environment = {key: value for key, value in environment.items() if key not in ACCOUNT_LAUNCH_VARIABLES}
            environment.update(configured_env)
            _ = environment.pop("STAFF_ID", None)
            # The Codex hooks find a producer, showrunner or unit by these variables. A worker keeps its environment.
            if tool == "codex" and isinstance(row, staff.StaffRow) and base_kind(row.kind) != "worker":
                environment["STAFF_ID"] = row.id
                environment["HERDR_AGENT_PANE"] = "1"
            if isinstance(source, BackgroundClaudeWorker):
                separator = kept.index("--") if "--" in kept else len(kept)
                catalog = configuration.environment(environment) if isinstance(
                    configuration, models_registry.LaunchModelConfiguration) else environment
                options = models_registry.claude_arguments(configured.arguments(), catalog)
                arguments = [*kept[:separator], *options, *kept[separator:]]
            elif tool == "claude":
                arguments = [*configured.arguments(), *kept]
            else:
                codex_settings = configured
        with ExitStack() as scope:
            if (tool == "claude" and not isinstance(source, BackgroundClaudeWorker)
                    and session_folder.HELPER_ENV not in environment
                    and session_folder.claude_starts_session(arguments)):
                launch = session_folder.claude_launch(arguments)
                environment = scope.enter_context(session_folder.prepare_launch(
                    launch, environment, Path.cwd(), member=member,
                    on_publication_held=publication_held, on_error=_record_folder_error))
                arguments = launch.arguments
                if (prepared_pane or member != session_folder.FolderOwner.LOOK_UP_SESSION
                        or isinstance(configured, member_launch.ConfiguredLaunch)
                        or environment.get("RELAUNCH_PROMPT_DELIVERY") == "pane"):
                    from scripts.herdr import herdr

                    home = Path(environment.get("CLAUDE_CONFIG_DIR") or environment.get("HOME") or Path.home())
                    try:
                        herdr.trust_claude_launch(Path.cwd(), herdr.ClaudeTrustFile(home / ".claude.json"))
                    except herdr_types.HerdrFailure as error:
                        raise AccountsError(str(error)) from error
            if tool == "codex":
                codex_home = Path(environment.get("CODEX_HOME") or Path.home() / ".codex")
                arguments = [*codex_status_line.options(Path.cwd(), codex_home), *arguments]
                command = member_launch.codex_command(arguments, program=program, settings=codex_settings,
                    operation="interactive",
                    environment=environment)
                program, argv, environment = command.program, command.argv, command.environment
            else:
                argv = [program, *arguments]
            os.execvpe(program, argv, environment)
    except (OSError, member_launch.LaunchConfigurationRefused) as error:
        if held_folder:
            print(f"session folder: {held_folder}", file=sys.stderr)
        raise AccountsError(f"accounts: could not start {tool}: {' '.join(str(error).splitlines())}") from error


def _validate_role(role: str) -> None:
    if role not in {"unit", "showrunner", "producer", "workers"}:
        raise AccountsError(f"accounts: {role} is not a role; only unit, showrunner, producer and workers are supported")


def read_role_map(*, fresh: bool = False) -> RoleMap:
    try:
        return role_map.read_role_map(fresh=fresh)
    except role_map.RoleMapUnavailable as error:
        raise AccountsError(str(error)) from error


def read_authoritative_role_map() -> RoleMap:
    """Read the account selection for a preview or a new launch."""
    try:
        return role_map.read_authoritative_role_map()
    except role_map.RoleMapUnavailable as error:
        raise AccountsError(str(error)) from error


def profile_preview_account(routes: RoleMap, family: member_launch.Family, group: ClaudeGroup, *,
                            requested: str = "", claude_worker: bool = False,
                            test_role: bool = False) -> note_file.NumberedAccountLabel:
    """Select a numbered account from the supplied authority response."""
    if test_role:
        try:
            return routes.test.account(family, requested=requested)
        except role_map.RoleAccountUnavailable as error:
            raise AccountsError(str(error)) from error
    if family == "codex":
        label = routes.workers
    elif (claude_worker and isinstance(routes.workers_claude, role_map.NamedWorkersClaudeAccount)
          and datetime.now(timezone.utc) < routes.workers_claude.until):
        label = routes.workers_claude.label
    else:
        selected = group_label(_group_accounts(routes.groups), group)
        label = selected if isinstance(selected, str) else ""
    account = note_file.parse_account_label(label)
    if not isinstance(account, note_file.NumberedAccountLabel) or account.tool != family:
        source = "workers" if family == "codex" else group
        raise AccountsError(f"{source}: no numbered {family} account")
    if requested and note_file.parse_account_label(requested) != account:
        raise AccountsError(f"{requested}: the selected {family} account is {account.label}")
    return account


def role_accounts(routes: RoleMap) -> dict[str, dict[str, str]]:
    """Give the account that each group uses for each program.

    Claude workers without their own account use the account of the showrunners.
    """
    selected: dict[str, dict[str, str]] = {}
    for group in (*CLAUDE_GROUPS, "workers"):
        labels = selected[group] = {}
        for family in ("claude", "codex"):
            try:
                labels[family] = profile_preview_account(routes, family, "showrunners" if group == "workers" else group,
                                                         claude_worker=group == "workers").label
            except AccountsError:
                continue
    return selected


class ProfileMoveController(Protocol):
    def preview_move(self, scope: moves.ProfileMoveScope, target: moves.ProfileMoveTarget,
                     request_id: str, *, pilot: bool = False, scheduled: bool = False) -> moves.ModelPreview: ...

    def apply_move(self, preview_id: str, request_id: str, *, scope: moves.ProfileMoveScope,
                   target: moves.ProfileMoveTarget, digest: bool = False, family: str = "",
                   pilot: bool = False, admission: AbstractContextManager[None] | None = None) -> moves.ProfileMoveResult: ...


def preview_move(scope: moves.ProfileMoveScope, target: moves.ProfileMoveTarget,
                 request_id: str, *, pilot: bool = False, scheduled: bool = False) -> moves.ModelPreview:
    """Use the operator profile controller for an Accounts preview."""
    controller = cast(ProfileMoveController, cast(object, import_module("scripts.agents.set_model")))
    return controller.preview_move(scope, target, request_id, pilot=pilot, scheduled=scheduled)


def apply_move(preview_id: str, request_id: str, *, scope: moves.ProfileMoveScope,
               target: moves.ProfileMoveTarget, digest: bool = False, family: str = "",
               pilot: bool = False, admission: AbstractContextManager[None] | None = None) -> moves.ProfileMoveResult:
    """Submit the same bound request as the operator interface."""
    controller = cast(ProfileMoveController, cast(object, import_module("scripts.agents.set_model")))
    return controller.apply_move(preview_id, request_id, scope=scope, target=target, digest=digest,
                                 family=family, pilot=pilot, admission=admission)


def replay_paused_profile(member: staff.StaffId, group: role_map.Role,
                          publication: moves.PausedProfilePublication) -> None:
    """Finish publication from a local receipt for the current registry."""
    saved = next((receipt for receipt in moves.profile_submissions()
                  if receipt.operation_id == publication.operation and not receipt.result), None)
    registry = models_registry.registry_path().resolve()
    if saved is None or not saved.registry or Path(saved.registry).resolve() != registry:
        raise ValueError(moves.PAUSED_PROFILE_PUBLICATION_PENDING)
    scope, target = saved.request_target()
    pilot = (publication.action is moves.MemberPinAction.PROFILE if publication.action is not None
             else saved.pilot if saved.pilot is not None else moves.is_profile_pilot_registry(registry))
    key = moves.PROFILE_PILOT_REGISTRY_ENV
    previous = os.environ.get(key)
    try:
        if pilot:
            os.environ[key] = str(registry)
        _ = apply_move(saved.preview_id, saved.request_id, scope=scope, target=target, pilot=pilot)
    finally:
        if previous is None:
            _ = os.environ.pop(key, None)
        else:
            os.environ[key] = previous
    if moves.paused_profile_operation(member, group):
        raise ValueError(moves.PAUSED_PROFILE_PUBLICATION_PENDING)


def queued_profile_due(entry: next_moves.ProfileNextMove, now: datetime, rows: Iterable[StatusRow],
                       *, stale_after: timedelta) -> bool:
    trigger = entry.trigger
    if isinstance(trigger, next_moves.TargetReset):
        return now >= trigger.at
    row = next((row for row in rows if row.label == trigger.source), None)
    if row is None:
        return False
    if trigger.measure is next_moves.QuotaMeasure.FABLE:
        observation = row.fable_observation_time
        return (isinstance(observation, FableObservationTime) and timedelta(0) <= now - observation.at <= stale_after
                and isinstance(observation.reset, datetime) and now < observation.reset
                and isinstance(row.fable_left_percent, (int, float)) and row.fable_left_percent <= trigger.percent)
    return (isinstance(row.read_at, datetime) and timedelta(0) <= now - row.read_at <= stale_after
            and isinstance(row.resets_at, datetime) and now < row.resets_at
            and isinstance(row.weekly_left_percent, (int, float)) and row.weekly_left_percent <= trigger.percent)


def profile_account_reset(row: StatusRow, now: datetime) -> datetime | None:
    """Find the next saved weekly reset for a profile destination."""
    reset = row.resets_at if isinstance(row.resets_at, datetime) else row.stored_weekly_reset
    return reset if isinstance(reset, datetime) and now < reset else None


def _profile_reset_usage_ready(entry: next_moves.ProfileNextMove, reset: datetime, *, fable: bool) -> bool:
    reading = read_status(source=RefreshResetUsage(entry.target.account, reset, fable), include_upcoming_move_lines=False)
    row = next((row for row in reading.rows if row.label == entry.target.account), None)
    if (row is None or not isinstance(row.read_at, datetime) or row.read_at < reset
            or not isinstance(row.weekly_left_percent, (int, float))):
        return False
    weekly_reset = row.resets_at if isinstance(row.resets_at, datetime) else row.stored_weekly_reset
    if isinstance(weekly_reset, datetime) and weekly_reset <= reading.checked_at:
        return False
    if not fable:
        return True
    window = row.fable_observation_time
    return (isinstance(window, FableObservationTime) and window.at >= reset
            and (not isinstance(window.reset, datetime) or window.reset > reading.checked_at)
            and isinstance(row.fable_left_percent, (int, float)))


def _apply_queued_profile_move(entry: next_moves.ProfileNextMove) -> bool:
    """Resume a recorded submission or make a fresh preview at the trigger."""
    if entry.scope.member and not moves.is_profile_pilot_registry(entry.registry):
        raise ValueError("Use the configured pilot registry to run this move.")
    request = entry.controller_request
    saved = moves.profile_submission_for_request(request)
    if saved is None:
        configuration = models_registry.preview_snapshot()
        settings = models_registry.requested_model(entry.target.model, entry.target.effort, configuration)
        _ = scheduled_profile_destination(entry.target.account, settings.kind)
        known = refusals.registry_families(models_registry.parse_registry(configuration.text))
        if isinstance(entry.trigger, next_moves.TargetReset):
            fable = settings.kind == "claude" and refusals.model_family(settings.model, known) == refusals.FABLE_FAMILY
            if not _profile_reset_usage_ready(entry, entry.trigger.at, fable=fable):
                print(f"{entry.target.account}: waiting for quota after the reset", file=sys.stderr)
                return False
        no_capacity = no_capacity_refusal(entry.target.account, settings.model)
        capacity = profile_account_capacity(settings.kind, settings.model, known, datetime.now(timezone.utc))
        if not any(choice.label == entry.target.account for choice in capacity.choices):
            print(no_capacity, file=sys.stderr)
            return False
        preview = preview_move(entry.scope, entry.target, request, pilot=True)
        if preview["reason"] == no_capacity:
            print(no_capacity, file=sys.stderr)
            return False
        if not preview["eligible"] or preview["profile"]["family"] != entry.family:
            raise ValueError(preview["reason"] or "The queued profile is unavailable.")
        preview_id = preview["preview_id"]
    else:
        preview_id = saved.preview_id
    try:
        result = apply_move(preview_id, request, scope=entry.scope, target=entry.target,
                            family=entry.family, pilot=True, admission=next_moves.profile_queue_admission(entry))
    except ProfileQuotaUnavailable as error:
        print(str(error), file=sys.stderr)
        return False
    except moves.StaleProfilePreview as error:
        if saved is not None:
            raise
        print(str(error), file=sys.stderr)
        return False
    saved = moves.profile_submission_for_request(request)
    # A role move can continue the open move of an earlier request. This request then has no receipt.
    if saved.result if saved is not None else result.report.get("status") != "pending":
        return True
    reason = next((member["reason"] for member in result.report.get("members", ())
                   if member["status"] == "pending" and member["reason"]), result.report["reason"])
    if reason:
        print(reason, file=sys.stderr)
    return False


def _run_queued_profile_move(entry: next_moves.ProfileNextMove) -> subprocess.CompletedProcess[str]:
    if entry.registry_host == role_map.ROLE_MAP_HOST:
        return _run_profile_with_registry(entry)
    return run_profile_on_registry_host(entry.registry_host, "next-profile-run", entry.controller_request)


def run_profile_on_registry_host(host: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    seconds = conf.read("accounts").whole("role_map_timeout_seconds")
    command = "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py " + shlex.join(arguments)
    ssh = ("ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={seconds}", "-o", f"ServerAliveInterval={seconds}",
           "-o", "ServerAliveCountMax=1", host)
    return peer_reach.confirmed_process(host, ssh, command, lambda argv: subprocess.run(
        argv, stdin=subprocess.DEVNULL, text=True, capture_output=True, check=False))


def _run_profile_with_registry(entry: next_moves.ProfileNextMove) -> subprocess.CompletedProcess[str]:
    # The child selects the pilot registry without changing the watcher's configuration.
    environment = {**os.environ, "MODELS_CONFIG_FILE": str(entry.registry),
                   moves.PROFILE_PILOT_REGISTRY_ENV: str(entry.registry)}
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "accounts/accounts.py"), "run-queued-profile", entry.controller_request],
        env=environment, text=True, capture_output=True, check=False)


def _queued_profile_receipt(entry: next_moves.ProfileNextMove) -> Path:
    return next_moves.next_moves_file().with_suffix(".profile-receipts") / entry.controller_request


def _queued_profile_completed(entry: next_moves.ProfileNextMove) -> bool:
    if entry.registry_host == role_map.ROLE_MAP_HOST:
        receipt = moves.profile_submission_for_request(entry.controller_request)
        if receipt is not None and receipt.result:
            return True
    return _queued_profile_receipt(entry).is_file()


def _complete_queued_profiles(entries: tuple[next_moves.ProfileNextMove, ...]) -> list[str]:
    completed = {entry.controller_request for entry in entries if _queued_profile_completed(entry)}
    if not completed:
        return []
    lines: list[str] = []
    with next_moves.next_moves_lock():
        for entry in next_moves.read_profile_next_moves():
            if entry.controller_request in completed:
                next_moves.update_profile_next_move(entry, replace(entry, outcome="completed", reason=""))
                _queued_profile_receipt(entry).unlink(missing_ok=True)
                lines.append(f"{entry.scope.role}: ran profile move to {entry.target.account}")
    return lines


def _launch_queued_profile_moves(identities: tuple[str, ...]) -> None:
    command = [sys.executable, str(SCRIPTS / "accounts/accounts.py"), "run-queued-profiles", *identities]
    if shutil.which("systemd-run") is None:
        _ = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        return
    unit = "accounts-queued-profile-moves"
    if subprocess.run(["systemctl", "--user", "is-active", "--quiet", unit], check=False).returncode == 0:
        return
    started = subprocess.run(["systemd-run", "--user", "--collect", "--quiet", f"--unit={unit}", *command],
                             capture_output=True, text=True, check=False)
    if started.returncode:
        raise OSError(started.stderr.strip() or f"systemd-run exited with status {started.returncode}")


def run_queued_profile_moves(now: datetime, *, dry_run: bool = False, detached: bool = False,
                             account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS
                             ) -> list[str]:
    """Check receipts and select due profile entries."""
    entries = next_moves.read_profile_next_moves()
    lines = [] if dry_run else _complete_queued_profiles(entries)
    if lines:
        entries = next_moves.read_profile_next_moves()
    if not entries:
        return lines
    account_config = read_account_settings(account_config)
    stale_after = timedelta(minutes=account_config.whole("usage_stale_minutes"))
    admitted = {entry.controller_request for entry in entries if next_moves.profile_move_admitted(entry)}
    pending = [entry for entry in entries if entry.controller_request not in admitted]
    rows: tuple[StatusRow, ...] = ()
    if any(isinstance(entry.trigger, next_moves.ProfilePercent) for entry in pending):
        rows = read_status(source=StoredUsageOnly(), include_upcoming_move_lines=False, account_config=account_config).rows
    due = tuple(entry.controller_request for entry in entries if entry.controller_request in admitted
                or queued_profile_due(entry, now, rows, stale_after=stale_after))
    if dry_run:
        return [f"{entry.scope.role}: would run profile move to {entry.target.account}" for entry in entries
                if entry.controller_request in due]
    if not due:
        return lines
    if detached:
        try:
            _launch_queued_profile_moves(due)
        except OSError as error:
            lines.append(f"Profile move queue: {error}")
        return lines
    lines.extend(_run_due_profile_moves(due))
    lines.extend(_complete_queued_profiles(entries))
    return lines


def _run_due_profile_moves(identities: tuple[str, ...]) -> list[str]:
    """Run the selected moves with one worker on the queue host."""
    if not role_map.is_role_map_host():
        return []
    lines: list[str] = []
    with next_moves.profile_moves_run_lock() as locked:
        if locked is file_lock.LockResult.BUSY:
            return []
        for identity in identities:
            entry = next_moves.find_profile_next_move(next_moves.read_profile_next_moves(), identity)
            if entry is None or _queued_profile_completed(entry):
                continue
            try:
                result = _run_queued_profile_move(entry)
            except OSError as error:
                result = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr=str(error))
            reason = (next((line.strip() for line in reversed(result.stderr.splitlines()) if line.strip()), "")
                      if result.returncode else "")
            with next_moves.next_moves_lock():
                current = next_moves.find_profile_next_move(next_moves.read_profile_next_moves(), entry.controller_request)
                if current is None:
                    continue
                if result.returncode == 0:
                    if not _queued_profile_completed(current):
                        receipt = _queued_profile_receipt(current)
                        receipt.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                        receipt.touch(mode=0o600, exist_ok=True)
                    if current.reason:
                        next_moves.update_profile_next_move(current, replace(current, reason=""))
                    continue
                if result.returncode == 3 and not next_moves.profile_move_admitted(current):
                    next_moves.update_profile_next_move(current, replace(current, outcome="refused", reason=reason))
                elif reason != current.reason:
                    next_moves.update_profile_next_move(current, replace(current, reason=reason))
            lines.append(f"{entry.scope.role}: {reason or 'The profile move is pending.'}")
    return lines


OTHER_ACCOUNT_STEP = "To see the accounts, run `agents status`. Then move again with a different account."


def no_capacity_refusal(label: str, model: str) -> str:
    """Name the account that cannot run the model and the next step."""
    return f"{label}: no capacity for {model}. {OTHER_ACCOUNT_STEP}"


def check_profile_switch_account(family: member_launch.Family, label: str, *, completed: bool = False) -> AccountSelection:
    """Read the destination home. Check capacity only before a move."""
    if completed:
        if family == "codex":
            return CodexWorkersAccount(label, _codex_account_home(label))
        return NamedAccount(label, claude_account_dir(label))
    now = datetime.now(timezone.utc)
    if family == "codex":
        _ = numbered_account_label(label, "codex")
        selected = check_codex_target(label, accounts_home() / ".codex", repair=False)
        blocked = _codex_target_credit_block(selected.label, now)
        if isinstance(blocked, CreditsOffTarget):
            raise ProfileQuotaUnavailable(f"{label}: no quota is left and credits are off. {OTHER_ACCOUNT_STEP}")
        return CodexWorkersAccount(selected.label, selected.home)
    _ = numbered_account_label(label, "claude")
    ready = check_move_target(label, now, repair=False, profile_move=True)
    if isinstance(ready, MoveTargetNoteReadFailed):
        raise AccountNoteReadFailed(ready.reason)
    if isinstance(ready, MoveRefused):
        raise (ProfileQuotaUnavailable if ready.quota else AccountsError)(ready.reason)
    return ready.destination


def quota_recovery_target(row: staff.StaffRow, record: staff.StaffSnapshot, family: member_launch.Family,
                          source: str, now: datetime) -> PickedAccount | NoAccountWithRoom:
    """Use the member's family, pin and model to select capacity."""
    from scripts.production import development_roles

    group = moves.member_group(row)
    role = role_map.member_account_role(group, family)
    test_role = development_roles.is_test_kind(row.kind)
    codex_worker = family == "codex" and base_kind(row.kind) == "worker"
    pin = moves.member_pin(row.id, role, test_member=test_role)
    if isinstance(pin, note_file.NumberedAccountLabel):
        if pin.label == source or (codex_worker and not test_role
                                   and not moves.member_move_revision(role, member=row.id, target=pin.label, test_member=False)):
            return NoAccountWithRoom(NoResetKnown(), ())
        _ = check_profile_switch_account(family, pin.label)
        only = pin.label
    else:
        scheduled = next_moves.has_same_family_move(next_moves.read_next_moves(), role, family)
        routes = read_role_map(fresh=True) if scheduled or codex_worker else None
        selected = (routes.workers if family == "codex" else group_label(_group_accounts(routes.groups), group)
                    ) if routes is not None else ""
        if source == selected and scheduled:
            return NoAccountWithRoom(NoResetKnown(), ())
        only = ""
        if codex_worker:
            if (not isinstance(selected, str) or not _label_is(selected, "codex") or selected == source
                    or not moves.member_move_revision(role, member=row.id, target=selected, test_member=False)):
                return NoAccountWithRoom(NoResetKnown(), ())
            only = selected
    model_family = refusals.UNKNOWN_FAMILY
    if family == "claude":
        configured = member_launch.staff_launch_settings(row, record, models_registry.launch_snapshot(), worker_family=family,
                                                         resume_family=family)
        model_family = refusals.model_family(configured.model, refusals.claude_families())
    candidate = pick(family, now, exclude=frozenset({source}), prefer_weekly_room=True, family=model_family, only=only)
    if isinstance(candidate, PickedAccount) and not account_quota_available(family, candidate.label, candidate.dir, now):
        return NoAccountWithRoom(NoResetKnown(), candidate.reasons)
    return candidate


def try_quota_member_move(owner: staff.StaffOwner, record: staff.StaffSnapshot,
                          home: Path | agent_accounts.ClaudeConfigHome, now: datetime) -> bool:
    """Try same-family recovery for the owner of a verified quota stop process."""
    from scripts.production import staff
    from scripts.whoami import quota_state

    row, family = owner.row, owner.family
    if base_kind(row.kind) == "worker" and family == "codex" and quota_state.no_worker_mode():
        return False
    if isinstance(moves.member_move_claim(row.id, owner.native_session), moves.MemberMoveClaim):
        return True
    source = quota_stop_account(family, home, now)
    if not source:
        return False
    staff.require_current_owner(owner)
    target = quota_recovery_target(row, record, family, source, now)
    if not isinstance(target, PickedAccount):
        return False
    outcome = move_profile_account(row, record, target.label, "", source, idle_account=IdleWorkerAccount.LEAVE)
    return isinstance(outcome, (stop_results.ClaudeUp, stop_results.MoveHandedOff,
                               stop_results.ResumePending, SessionIdlePaneClosed, stop_results.WorkerKeptStopped))


def account_quota_available(family: member_launch.Family, label: str, home: Path, now: datetime) -> bool:
    """Prove that the account has fresh usable capacity."""
    if family == "codex":
        login = _codex_home_login(home)
        reading = refusals.stored_reading("codex", login, now) if login else NoReading()
        return isinstance(reading, FreshReading) and _codex_reading_can_work(
            reading, now, agent_accounts.codex_credits_setting(label))
    identity = account_identity(home)
    if not isinstance(identity, agent_accounts.NumberedAccount) or identity.label != label:
        return False
    reading = refusals.stored_reading("claude", identity.login, now)
    return isinstance(reading, FreshReading) and reading.weekly.left > 0 and (
        not isinstance(reading.five_hour, ReadingWindow) or reading.five_hour.left > 0)


@dataclass(frozen=True)
class ExhaustedAccount:
    """The account has 0% of its weekly usage left and uses no paid credits."""
    label: str
    reset: datetime

    @property
    def until(self) -> str:
        return self.reset.astimezone(user_zone()).strftime("%a %Y-%m-%d %H:%M %Z")

    @property
    def reason(self) -> str:
        return f"{self.label} has 0% left until {self.until}"


class AccountHasQuota:
    """No reading proves that the weekly usage is used up."""


def quota_stop_account(family: member_launch.Family, home: Path | agent_accounts.ClaudeConfigHome,
                       now: datetime) -> str:
    """Return the numbered account when the quota reading permits a stop."""
    exhausted = _exhausted_home(family, home, now)
    return exhausted.label if isinstance(exhausted, ExhaustedAccount) else ""


def _exhausted_home(family: member_launch.Family, home: Path | agent_accounts.ClaudeConfigHome,
                    now: datetime) -> ExhaustedAccount | AccountHasQuota:
    if family == "claude":
        identity = account_identity(home)
        if isinstance(identity, agent_accounts.NumberedAccount):
            reset = refusals.claude_weekly_credit_block(
                agent_accounts.claude_credits_setting(identity.label),
                refusals.stored_reading("claude", identity.login, now), now)
            if isinstance(reset, KnownReset):
                return ExhaustedAccount(identity.label, reset.at)
    elif isinstance(home, Path) and isinstance(identity := agent_accounts.codex_account(home), agent_accounts.KnownCodexAccount):
        reading = refusals.stored_reading("codex", identity.login, now)
        if (isinstance(agent_accounts.codex_credits_setting(identity.label), agent_accounts.CreditsOff)
                and isinstance(reading, (FreshReading, StaleReading)) and isinstance(reading.weekly, ReadingWindow)
                and reading.weekly.left == 0 and isinstance(reading.weekly.reset, KnownReset) and now < reading.weekly.reset.at):
            return ExhaustedAccount(identity.label, reading.weekly.reset.at)
    return AccountHasQuota()


def exhausted_account(label: str, now: datetime) -> ExhaustedAccount | AccountHasQuota:
    """Read the weekly usage of a numbered account. An unreadable reading proves nothing."""
    parsed = note_file.parse_account_label(label)
    if not isinstance(parsed, note_file.NumberedAccountLabel):
        return AccountHasQuota()
    try:
        home = account_dir(label) if parsed.tool == "claude" else _codex_account_home(label)
        return _exhausted_home(parsed.tool, home, now)
    except (OSError, ValueError) as error:
        account_anomaly(f"{label}: could not read the weekly usage: {error}")
        return AccountHasQuota()


def exhausted_start_account(member: staff.StaffId, now: datetime, *,
                            worker_family: member_launch.Family | Literal["assigned"] = "assigned"
                            ) -> ExhaustedAccount | AccountHasQuota:
    """Read the weekly usage of the account that an automatic start of this member uses."""
    try:
        launch = member_launch.configured_launch(member, worker_family=worker_family)
    except member_launch.LaunchConfigurationRefused as error:
        account_anomaly(f"could not read the start account: {error}")
        return AccountHasQuota()
    return exhausted_account(launch.account.label, now)


def select_unit_codex_account(requested: str = "", *, test_role: bool = False) -> SelectableCodexAccount:
    """Check the authoritative Codex account."""
    if requested:
        _ = numbered_account_label(requested, "codex")
    label = profile_preview_account(read_authoritative_role_map(), "codex", "units", requested=requested,
                                    test_role=test_role)
    return checked_codex_account(label.label)


def checked_codex_account(label: str) -> SelectableCodexAccount:
    """Check the local home and login of a Codex account."""
    selected = check_codex_target(label, accounts_home() / ".codex", repair=False)
    problems = check(label)
    if problems:
        raise AccountsError(f"unit account {label}: {problems[0]}")
    return selected


def validate_unit_launch_account(intent: member_launch.UnitLaunchIntent, *,
                                 record: staff.StaffSnapshot | None = None,
                                 member: staff.StaffRow | None = None) -> bool:
    """Check that the account still permits this launch. Return whether a test member starts."""
    from scripts.production import development_roles, staff

    label = intent.account.label
    if member is None:
        record = staff.initial_snapshot() if record is None else record
        parent_id = staff.StaffId(intent.parent_id)
        member = next((row for row in record.rows if base_kind(row.kind) == "unit"
                       and row.parent == staff.ReportsTo(parent_id) and row.name == intent.name), None)
        if member is None:
            member = record.by_id(parent_id)
    test_role = member is not None and development_roles.is_test_kind(member.kind)
    if intent.account.tool == "codex":
        # A live start keeps its saved account when the workers account changes.
        selected_codex = select_unit_codex_account(label, test_role=True) if test_role else checked_codex_account(label)
        home, login = selected_codex.home, selected_codex.login
    else:
        selected = profile_preview_account(read_authoritative_role_map(), "claude", "units", requested=label,
                                           test_role=test_role)
        home = claude_account_dir(selected.label)
        problems = check(label)
        if problems:
            raise AccountsError(f"unit account {label}: {problems[0]}")
        login = claude_login(home)
    if home.resolve() != intent.home.resolve() or not login or login.casefold() != intent.login.casefold():
        raise AccountsError(f"{intent.name}: the launch home or login for {label} changed")
    return test_role


def write_role_map(change: RoleMapChange | role_map.WorkersClaudeRouteChange | role_map.TestAccountRouteChange, *,
                   completion: bool = False) -> None:
    try:
        if isinstance(change, RoleMapChange) and change.role != "workers" and role_map.is_role_map_host():
            group = change.role
            with moves.group_admission_lock(group):
                if moves.group_stop_request(group, change.move_id, change.move_id) is not None:
                    raise AccountsError(moves.USER_STOP_REASON)
                groups = read_role_map(fresh=True).groups
                if completion and moves.completion_paused(group, groups):
                    raise moves.GroupAdmissionClosed(moves.USER_STOP_REASON)
                if re.fullmatch(r"[a-f0-9]{32}", change.move_id):
                    moves.save_selection_progress(group, change.move_id, groups, _previous_group_account(groups, group))
                with moves.group_signal_fence(group, exclusive=True):
                    role_map.write_role_map(change, resolve_legacy_group_source=_legacy_group_source)
        else:
            role_map.write_role_map(change, resolve_legacy_group_source=_legacy_group_source)
    except role_map.RoleMapWriteRefused as error:
        raise AccountsError(str(error)) from error


def _previous_group_account(groups: StoredGroupSelections, group: ClaudeGroup) -> str:
    source = group_label(_group_accounts(groups), group)
    if isinstance(source, str) and source in ("default", "~/.claude"):
        legacy = _legacy_group_source(role_map.effective_claude_group(groups, group), source)
        if isinstance(legacy, note_file.NumberedAccountLabel):
            return legacy.label
    return source if isinstance(source, str) else ""


def group_completion_paused(group: ClaudeGroup) -> bool:
    """Check the restored selection on the role-map host."""
    if not role_map.is_role_map_host():
        return role_map.ssh_role_map(("group-completion-paused", group)).strip() == "yes"
    return moves.has_group_stops(group) and moves.completion_paused(group, read_role_map(fresh=True).groups)


def _remote_group_stop(arguments: tuple[str, ...]) -> moves.GroupStopRequest | None:
    raw = cast(object, json.loads(role_map.ssh_role_map(arguments)))
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError("invalid remote group stop")
    source, revision, requested, restored_account = cast(list[object], raw)
    if (not isinstance(source, str) or not isinstance(revision, str) or not isinstance(requested, str)
            or restored_account is not None and not isinstance(restored_account, str)):
        raise ValueError("invalid remote group stop")
    return moves.GroupStopRequest(source, revision, datetime.fromisoformat(requested), restored_account)


def _move_machine() -> str:
    return socket.gethostname().split(".", 1)[0]


def register_group_batch(group: ClaudeGroup, progress: moves.MoveProgress) -> None:
    if role_map.is_role_map_host():
        return
    record = moves.read_tracked_move(progress.batch_id)
    payload = _encode_local_group_batch(record)
    response = role_map.ssh_role_map(("group-move-register", group, progress.batch_id, progress.selection_id, payload))
    if response.strip() == "stopped":
        raise moves.GroupAdmissionClosed(moves.USER_STOP_REASON)


def _encode_local_group_batch(record: moves.TrackedMove) -> str:
    return moves.encode_move_progress(replace(record, progress=replace(record.progress, machine=_move_machine())))


_renewing_group_batches: ContextVar[frozenset[str]] = ContextVar("renewing_group_batches", default=frozenset())


@contextmanager
def keep_group_batch_registered(group: ClaudeGroup, batch_id: str) -> Generator[None]:
    """Renew the Mac batch while this process owns its local record."""
    renewing = _renewing_group_batches.get()
    if role_map.is_role_map_host() or batch_id in renewing:
        yield
        return
    settings = conf.read("accounts")
    interval = min(moves.remote_group_registration_lifetime() / 2, settings.whole("role_map_timeout_seconds"))
    end = Event()

    def renew() -> None:
        while not end.wait(interval):
            try:
                with moves.group_admission_lock(group):
                    if end.is_set():
                        return
                    try:
                        record = moves.read_tracked_move(batch_id)
                    except FileNotFoundError:
                        continue
                    if record.owner.pid != os.getpid() or isinstance(record.ended, datetime):
                        return
                    register_group_batch(group, record.progress)
            except moves.GroupAdmissionClosed:
                pass
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"{group}: could not renew the Mac move: {error}", file=sys.stderr)

    thread = Thread(target=renew, daemon=True)
    thread.start()
    token = _renewing_group_batches.set(renewing | {batch_id})
    try:
        yield
    finally:
        end.set()
        _renewing_group_batches.reset(token)


def group_batch_stop_requested(group: ClaudeGroup, batch_id: str, selection: str) -> bool:
    if role_map.is_role_map_host():
        return moves.group_stop_request(group, batch_id, selection) is not None
    return role_map.ssh_role_map(("group-move-stopped", group, batch_id, selection)).strip() == "yes"


def _stopped_group_request(group: ClaudeGroup, progress: moves.MoveProgress) -> moves.GroupStopRequest | None:
    _ = _recover_group_stop(group)
    stop = moves.group_stop_request(group, progress.batch_id, progress.selection_id)
    if stop is None:
        return None
    previous = progress.previous_selection or moves.read_previous_selection(group, progress.selection_id)
    return replace(stop, source=previous.source) if previous is not None else stop


def finish_group_batch(group: ClaudeGroup, record: moves.TrackedMove, *, startup: moves.HandMoveWait | None = None) -> None:
    """Close the batch under the local admission lock."""
    progress = record.progress
    ended = replace(record, ended=record.updated)
    local = role_map.is_role_map_host()
    arguments = (group, progress.batch_id, progress.selection_id)
    if local:
        stop = _stopped_group_request(group, progress)
    else:
        stop = _remote_group_stop(("group-move-close", *arguments, _encode_local_group_batch(ended)))
    if stop is not None:
        ended = moves.stopped_group_batch_result(record, stop)
        if not local:
            _ = role_map.ssh_role_map(("group-move-report", *arguments, _encode_local_group_batch(ended)))
    elif startup is not None:
        if local:
            moves.retain_selection_history(progress)
        startup.discard_startup()
        return
    moves.write_move_progress(ended)


def recover_local_group_batches(group: ClaudeGroup) -> None:
    """Finish Mac batches whose owners died and report their results to the host."""
    if role_map.is_role_map_host():
        return
    for batch in moves.tracked_group_batches(group):
        if isinstance(batch.ended, datetime) or moves.group_batch_live(batch):
            continue
        with moves.group_admission_lock(group):
            try:
                record = moves.read_tracked_move(batch.progress.batch_id)
            except FileNotFoundError:
                continue
            if isinstance(record.ended, moves.MoveNotEnded) and not moves.group_batch_live(record):
                finish_group_batch(group, replace(record, progress=moves.visible_move_progress(record)))


def _check_group_admission(group: ClaudeGroup, batch_id: str, selection_id: str) -> None:
    if moves.group_stop_request(group, batch_id, selection_id) is not None:
        raise moves.GroupAdmissionClosed(moves.USER_STOP_REASON)
    if selection_id or moves.has_group_stops(group):
        groups = read_role_map(fresh=True).groups
        if (selection_id and moves.completion_selection_id(groups, group) != selection_id
                or moves.completion_paused(group, groups)):
            raise moves.GroupAdmissionClosed("The group selection changed before the stop.")


def check_remote_group_admission(intent: moves.SelectedGroupMove, batch_id: str) -> None:
    """Read the group decision from the authority without holding a filesystem lock."""
    response = role_map.ssh_role_map(("group-move-check", intent.group, batch_id, intent.selection_id)).strip()
    if response:
        raise moves.GroupAdmissionClosed(response)


@contextmanager
def group_member_admission(intent: moves.SelectedGroupMove, batch_id: str, *,
                           on_lock: Callable[[], None] = lambda: None) -> Generator[None]:
    """Check admission with the member's row locked."""
    selection = intent.selection_id
    if role_map.is_role_map_host():
        with moves.group_signal_fence(intent.group):
            on_lock()
            _check_group_admission(intent.group, batch_id, selection)
            yield
        return
    with moves.group_signal_fence(intent.group):
        on_lock()
        check_remote_group_admission(intent, batch_id)
        yield


def _restore_group_selection(group: ClaudeGroup, restore: moves.PendingGroupRestore) -> tuple[str, str]:
    """Restore the prior selection while this move owns the current selection."""
    path = role_map.groups_file()
    with role_map.group_map_write_lock():
        current = read_role_map(fresh=True).groups
        _mark_stopped_group_history(group, {restore.selection})
        if moves.selection_id(current, group) != restore.selection:
            revision = moves.group_revision(current, group)
            if revision != restore.revision:
                return "", ""
            account = group_label(_group_accounts(current), group)
            return revision, account if isinstance(account, str) else ""
        fields = cast(object, json.loads(path.read_text(encoding="utf-8")))
        if not isinstance(fields, dict):
            raise ValueError("invalid group selections")
        groups = cast(dict[str, object], fields)
        previous = restore.previous
        if isinstance(previous, moves.PreviousExplicitSelection):
            groups[group] = previous.entry
            current[group] = previous.entry
        else:
            _ = groups.pop(group, None)
            if group in current:
                del current[group]
        revision = moves.group_revision(current, group)
        if revision != restore.revision:
            moves.update_pending_restore_revision(group, revision)
        atomic_file.write_locked_atomic(path, json.dumps(groups, sort_keys=True) + "\n", mode=0o600)
        account = group_label(_group_accounts(current), group)
        return revision, account if isinstance(account, str) else ""


def _mark_stopped_group_history(group: ClaudeGroup, selections: set[str]) -> None:
    """Keep stopped selections out of account resolution."""
    if not selections:
        return
    path = roles_history_file()
    with worker_names.roles_lock():
        try:
            lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        except FileNotFoundError:
            return
        changed = False
        for index, line in enumerate(lines):
            try:
                decoded = cast(object, json.loads(line))
            except ValueError:
                continue
            if not isinstance(decoded, dict):
                continue
            row = cast(dict[str, object], decoded)
            identity = row.get("move_id")
            if (row.get("group") == group and isinstance(identity, str) and identity in selections
                    and row.get("stopped") is not True):
                row["stopped"] = True
                lines[index] = json.dumps(row, sort_keys=True) + "\n"
                changed = True
        if changed:
            atomic_file.write_locked_atomic(path, "".join(lines), mode=0o600)


def _recover_group_stop(group: ClaudeGroup) -> bool:
    restore = moves.pending_group_restore(group)
    if restore is None:
        return False
    revision, account = _restore_group_selection(group, restore)
    if revision:
        moves.mark_stopped_batches_restored(group, restore, account)
    moves.finish_group_restore(group, revision, account)
    return bool(revision)


def _stop_move_lines(progress: moves.MoveProgress, source: str, *, draining: bool = False) -> str:
    rows = tuple(row for row in progress.members if row.kind is not moves.MoveMemberKind.REQUEST
                 and not isinstance(row.state, moves.MemberAlreadyOnTarget))
    moved = progress.moved_count
    unfinished = tuple(row for row in rows if not isinstance(row.state, moves.MemberMoved))
    lines: list[str] = []
    resuming = 0
    admissions = (moves.group_member_admissions(progress.batch_id, members=moves.group_move_members(progress))
                  if draining else {})
    for row in unfinished:
        state = row.state
        account = row.account_if_skipped(source)
        if isinstance(state, moves.MemberMoveFailed) and state.stopped:
            detail = "needs recovery."
        elif draining and isinstance(state, moves.MemberMoving) and (
                state.stopped or row.member.reference in admissions):
            detail = "still resuming."
            resuming += 1
        elif account:
            detail = f"not moved, stays on {account}."
        else:
            detail = "not moved."
        lines.append(f"{row.member.name}: {detail}")
    target = progress.target if isinstance(progress.target, str) else "unknown account"
    action = "Stop requested for" if draining else "Stopped"
    summary = f"{action} {progress.group} -> {target}: {moved} of {len(rows)} moved, {len(unfinished) - resuming} not moved"
    summary += f", {resuming} still resuming." if resuming else "."
    if source and unfinished and all(line.endswith(f"stays on {source}.") for line in lines):
        summary += f" The {len(unfinished)} stay on {source}."
    lines.append(summary)
    return "\n".join(lines)


def _drain_stopped_batches(group: ClaudeGroup, local: set[str], remote: set[str], deadline: float) -> list[str]:
    results = dict.fromkeys(sorted(local | remote), "")
    while True:
        for batch in results:
            if results[batch]:
                continue
            try:
                record = moves.read_tracked_move(batch)
            except FileNotFoundError:
                continue
            if isinstance(record.ended, moves.MoveNotEnded) and batch in local and not moves.group_batch_live(record):
                with moves.group_admission_lock(group):
                    try:
                        record = moves.read_tracked_move(batch)
                    except FileNotFoundError:
                        continue
                    if isinstance(record.ended, moves.MoveNotEnded) and not moves.group_batch_live(record):
                        finish_group_batch(group, record)
                        record = moves.read_tracked_move(batch)
            if isinstance(record.ended, datetime):
                progress = record.progress
                source = progress.stopped.source if progress.stopped is not None else ""
                results[batch] = _stop_move_lines(progress, source)
        remaining = deadline - time.monotonic()
        if all(results.values()) or remaining <= 0:
            break
        time.sleep(min(remaining, file_lock.LOCK_RETRY_SECONDS))
    for batch in local:
        if not results[batch]:
            try:
                progress = moves.read_tracked_move(batch).progress
            except FileNotFoundError:
                continue
            previous = progress.previous_selection or moves.read_previous_selection(group, progress.selection_id)
            results[batch] = _stop_move_lines(progress, previous.source if previous is not None else "", draining=True)
    lines = [line for line in results.values() if line]
    if any(not results[batch] for batch in remote):
        lines.append("Result for the Mac batch comes on the Moves page.")
    return lines


def stop_group_move(group: ClaudeGroup) -> str:
    """Stop admissions and let admitted members finish their resume."""
    if not role_map.is_role_map_host():
        settings = conf.read("accounts")
        limit = settings.whole("group_stop_drain_seconds") + settings.whole("role_map_timeout_seconds")
        code, result = remote.run_remote(["_stop-move", group], limit={"kind": "time limit", "seconds": limit})
        if code:
            raise AccountsError(result or "The host did not return a stop result.")
        return result
    with moves.group_admission_lock(group):
        recovered = _recover_group_stop(group)
        now = datetime.now(timezone.utc)
        running: list[moves.MoveProgress] = []
        lines: list[str] = []
        mac_recovery: set[str] = set()
        for record in moves.open_group_batches(group):
            progress = record.progress
            if progress.machine:
                prior = moves.group_stop_request(group, progress.batch_id, progress.selection_id)
                if prior is not None:
                    mac_recovery.add(progress.machine)
                elif record.remote_expires is None or record.remote_expires <= now:
                    lines.append(f"Ignored expired Mac batch {progress.batch_id}.")
                    continue
            running.append(progress)
        if not running:
            if recovered:
                lines.append("The previous selection was restored.")
            if lines:
                return "\n".join(lines)
            raise AccountsError(f"No {group} move is running.")
        groups = read_role_map(fresh=True).groups
        current = moves.selection_id(groups, group)
        selections = {progress.selection_id for progress in running if progress.selection_id}
        previous = next((progress.previous_selection for progress in running
                         if progress.selection_id == current and progress.previous_selection is not None), None)
        if previous is None and current in selections:
            previous = moves.read_previous_selection(group, current)
        restore = None
        if previous is not None and current in selections:
            after = groups.copy()
            if isinstance(previous, moves.PreviousExplicitSelection):
                after[group] = previous.entry
            elif group in after:
                del after[group]
            restore = moves.PendingGroupRestore(current, previous, moves.group_revision(after, group))
        revision = moves.group_revision(groups, group)
        paused = restore is None and any(progress.staged_revision == revision
                    or progress.selection_id == moves.completion_selection_id(groups, group) for progress in running)
        local = {progress.batch_id for progress in running if not progress.machine}
        remote_batch_ids = {progress.batch_id for progress in running if progress.machine}
        with moves.group_signal_fence(group, exclusive=True):
            moves.request_group_stop(group, local | remote_batch_ids, selections, restore=restore, now=now,
                                     paused_revision=revision if paused else "")
        _mark_stopped_group_history(group, selections if restore is None else selections - {restore.selection})
        _ = _recover_group_stop(group)
    deadline = time.monotonic() + conf.read("accounts").whole("group_stop_drain_seconds")
    for machine in sorted(mac_recovery):
        route = machines.machine_alias(machine)
        if isinstance(route, machines.MachineAlias):
            try:
                _ = role_map.ssh_role_map(("group-move-recover", group), machine=route.alias)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"{group}: could not recover the Mac move: {error}", file=sys.stderr)
    lines.extend(_drain_stopped_batches(group, local, remote_batch_ids, deadline))
    return "\n".join(lines)


def codex_helper_home() -> Path:
    """Use the test account for helpers that a test session starts."""
    from scripts.production import development_roles, staff

    session = staff.caller_identity()
    if not session:
        return agent_accounts.workers_home()
    try:
        caller = staff.by_current_session(session)
    except staff.StaffAbsent:
        caller = None
    except staff.StaffUnreachable:
        try:
            caller = staff.local_by_current_session(session)
        except staff.StaffAbsent:
            caller = None
    if caller is None or not development_roles.is_test_kind(caller.kind):
        return agent_accounts.workers_home()
    label = read_authoritative_role_map().test.account("codex").label
    selected = agent_accounts.codex_account_home(label)
    if not isinstance(selected, agent_accounts.CodexHomeHoldingLogin):
        raise AccountsError(f"accounts: no signed-in home for the Codex test account {label}")
    return selected.home


def _workers_home() -> Path:
    """Convert an unreadable workers role into the account tool's error."""
    try:
        return agent_accounts.workers_home()
    except (OSError, ValueError) as error:
        source: ObservedStateCause | NoObservedStateCause = NO_OBSERVED_STATE_CAUSE
        label = read_role_map().workers
        if label and _label_is(label, "codex"):
            selected = agent_accounts.codex_account_home(label)
            kind: ProblemKind = "signed out" if selected.home.is_dir() else "access"
            source = ObservedStateCause(str(error), ProblemCauseKey(kind, CauseAccount(label), CauseFile(str(selected.home))))
        raise AccountsError(str(error), source=source) from error


@overload
def role_account(role: Literal["unit", "showrunner", "producer"]) -> ClaudeLaunchAccount: ...


@overload
def role_account(role: Literal["workers"]) -> CodexWorkersAccount: ...


@overload
def role_account(role: str) -> AccountSelection: ...


def role_account(role: str) -> AccountSelection:
    """Resolve a launch role to its numbered account."""
    _validate_role(role)
    if role == "workers":
        home = _workers_home()
        label = agent_accounts.codex_home_role_label(home)
        return CodexWorkersAccount(label, home)
    return group_account("units" if role == "unit" else "producers" if role == "producer" else "showrunners")


def group_account(group: ClaudeGroup) -> ClaudeLaunchAccount:
    """Resolve a Claude group to the numbered account selected for it."""
    selected = group_label(group_accounts(), group)
    if isinstance(selected, GroupNotConfigured):
        raise AccountsError("accounts: " + group_configuration_line(group))
    return NamedAccount(selected, claude_account_dir(selected))


def _claude_role_selection(group: ClaudeGroup, label: str, *,
                           observed: AccountStatus | MissingPageAccount | None = None) -> NamedAccount:
    directory = account_dir(label)
    if observed is None:
        set_up = directory.is_dir()
        signed_in = set_up and account.claude_account(directory) is not None
    else:
        set_up = isinstance(observed, AccountStatus) and observed.is_set_up
        signed_in = isinstance(observed, AccountStatus) and bool(observed.login)
    state = "not set up" if not set_up else "not logged in" if not signed_in else ""
    if state:
        step = (f"run accounts.py setup {label}" if state == "not set up"
                else f"run CLAUDE_CONFIG_DIR={shlex.quote(str(directory))} claude and /login")
        inspection = account_directory_readiness(label) if observed is None else observed
        source = inspection.state_source if not isinstance(inspection, MissingPageAccount) else NO_OBSERVED_STATE_CAUSE
        if isinstance(source, NoObservedStateCause):
            kind: ProblemKind = "access" if state == "not set up" else "signed out"
            problems = () if isinstance(inspection, MissingPageAccount) else inspection.problems
            source = _observed_state_cause(NamedAccount(label, directory), kind, directory, str(problems[0]) if problems else state)
        raise AccountsError(f"accounts: {group} is on {label}, which is {state} on this machine; {step}", source=source)
    if observed is None:
        return NamedAccount(label, claude_account_dir(label))
    if isinstance(observed, AccountStatus) and isinstance(observed.note_source, ObservedStateCause):
        raise AccountsError(observed.note_source.diagnostic, source=observed.note_source)
    return NamedAccount(label, directory)


def prepare_claude_launch(label: str, *, resume: bool, checks_credit: bool = True) -> PreparedAccount:
    """Prepare the account or report its refusal."""
    if checks_credit:
        prepared = prepared_account(label, resume=resume)
    else:
        prepared = _prepared_account(label, datetime.now(timezone.utc), resume=resume, repair=True,
                                     checks_credit=False)
    if isinstance(prepared, AccountRefused):
        raise AccountsError(prepared.reason)
    return prepared


def account_for_group_launch(role: Literal["unit", "showrunner"], *, resume: bool,
                             target: str = "", config_dir: str = "", source_fallback: bool = False,
                             prepare: bool = True, test_role: bool = False) -> ClaudeLaunchAccount:
    """Resolve the group account or the source account of a moved unit."""
    if source_fallback:
        if role != "unit" or not resume or not target or config_dir:
            raise AccountsError("a source fallback needs a unit restore and its source account")
        selected = NamedAccount(target, claude_account_dir(target))
    elif test_role:
        group = "units" if role == "unit" else "showrunners"
        label = profile_preview_account(read_authoritative_role_map(), "claude", group,
                                        requested=target, test_role=True).label
        selected = NamedAccount(label, claude_account_dir(label))
    else:
        selected = role_account(role)
    label = selected.label
    directory = selected.dir
    group = "units" if role == "unit" else "showrunners"
    if target and config_dir:
        raise AccountsError("give only one of --account and --config-dir")
    requested = claude_account_dir(target) if target else Path(config_dir).expanduser() if config_dir else directory
    if requested.resolve() != directory.resolve():
        raise AccountsError(f"accounts: {group} account is {label}; --account and --config-dir must name {label}")
    if prepare:
        _ = prepare_claude_launch(label, resume=resume)
    return selected


@dataclass(frozen=True)
class LegacyHomeLaunch:
    """This machine still launches unscoped Claude with no account setting."""


@role_map.role_map_command
def account_for_unscoped_launch(environment: Mapping[str, str], *, workers: bool = False,
                                prepare: bool = True) -> ClaudeLaunchAccount | LegacyHomeLaunch:
    """Use a named workers route, else retain the caller or showrunners choice."""
    if workers:
        target = read_role_map().workers_claude
        if isinstance(target, role_map.NamedWorkersClaudeAccount) and datetime.now(timezone.utc) < target.until:
            selected = claude_workers_account(target.label)
            if prepare:
                _ = prepare_claude_launch(target.label, resume=True)
            return selected
    configured = environment.get("CLAUDE_CONFIG_DIR", "")
    if not configured:
        if account.claude_account(main_config_dir()) is not None:
            return LegacyHomeLaunch()
        return account_for_group_launch("showrunner", resume=False, prepare=prepare)
    identity = account_identity(agent_accounts.ClaudeConfigHome(
        Path(configured).expanduser(), agent_accounts.ClaudeConfigLayout.EXPLICIT))
    if not isinstance(identity, agent_accounts.NumberedAccount):
        raise AccountsError("accounts: caller has no numbered Claude account")
    directory = claude_account_dir(identity.label)
    if prepare:
        _ = prepare_claude_launch(identity.label, resume=False)
    return NamedAccount(identity.label, directory)


def account_prefix(selected: AccountSelection) -> str:
    """Return the shell assignment for an already selected account."""
    if isinstance(selected, CodexWorkersAccount):
        return f"CODEX_HOME={shlex.quote(str(selected.home))}"
    return account.named_account_prefix(selected.dir)


def trust_command(folder: Path, selected: ClaudeLaunchAccount) -> str:
    """The command the user runs to accept trust, then type /exit in Claude."""
    prefix = account_prefix(selected).strip()
    return f"cd {shlex.quote(str(folder))} && {prefix} claude"


def launch_prefix(role: str) -> str:
    """Return the shell assignment needed before launching this role."""
    return account_prefix(role_account(role))


def multiple_accounts_configured() -> bool:
    """Whether account configuration or a named account opts into role displays."""
    return bool(_existing_named_accounts())


def checked_named_accounts() -> list[NamedAccount]:
    """Every existing named account fit for a live reading or launch."""
    return [named for named in _existing_named_accounts()
            if isinstance(_inspect_account_directory(
                named, _account_note(named.label), allow_shared_repair=True,
            ), AccountDirectoryReady)]


def account_identity(config_dir: Path | agent_accounts.ClaudeConfigHome, *,
                     read: Callable[[Path], account.Account | None] | None = None) -> agent_accounts.AccountIdentity:
    """Distinguish a numbered destination from an unnoted or unreadable login."""
    if isinstance(config_dir, Path):
        directory = config_dir
        identity = (read or account.claude_account)(directory)
    else:
        directory = config_dir.directory
        login = agent_accounts.claude_on_disk(config_dir).email
        identity = account.Account("claude", login, account.label_for("claude", login)) if login is not None else None
    if identity is None:
        return agent_accounts.UnreadableIdentity(directory, "the home's sign-in cannot be read")
    parsed = note_file.parse_account_label(identity.label)
    if not isinstance(parsed, note_file.NumberedAccountLabel) or parsed.tool != "claude":
        return agent_accounts.UnnotedLogin(directory, identity.login)
    return agent_accounts.NumberedAccount(parsed.label, directory, identity.login)


def home_account_label(tool: Literal["claude", "codex"]) -> str:
    """Read a home's current number, retaining its folder only for legacy display."""
    home = accounts_home() / f".{tool}"
    if tool == "claude":
        identity = account_identity(home)
        return identity.label if isinstance(identity, agent_accounts.NumberedAccount) else "~/.claude"
    return agent_accounts.codex_home_role_label(home)


def _account_note_template(tool: Literal["claude", "codex"]) -> str:
    return _codex_folder(note_file.notes_dir() / f"{tool}N.md")


def unnoted_home_line(home: Path, login: str) -> str:
    tool = "codex" if home.name.startswith(".codex") else "claude"
    return (f"~/{home.name} — no account note, not selectable: "
            f"add {_account_note_template(tool)} with login: {login}")


def refuse_default(label: str) -> None:
    """Reject the old alias before a destination matcher can interpret it."""
    if label != "default":
        return
    labels: list[str] = []
    for tool in ("claude", "codex"):
        label = home_account_label(tool)
        if label == f"~/.{tool}":
            home = accounts_home() / f".{tool}"
            login = (_codex_home_login(home) if tool == "codex" else
                     identity.login if isinstance(identity := account_identity(home), agent_accounts.UnnotedLogin) else "unreadable")
            labels.append(unnoted_home_line(home, login))
        else:
            labels.append(f"~/.{tool} is {label}")
    raise AccountsError("accounts: name the account by number (" + "; ".join(labels) + ")")


def numbered_account_label(label: str, tool: Literal["claude", "codex"]) -> note_file.NumberedAccountLabel:
    """Validate a supplied account number before any destination is inspected."""
    refuse_default(label)
    parsed = note_file.parse_account_label(label)
    if not isinstance(parsed, note_file.NumberedAccountLabel) or parsed.tool != tool:
        raise AccountsError(f"accounts: {label!r} is not a numbered {tool} account; use {tool}N")
    return parsed


def _require_claude_account_note(label: str) -> ExpectedAccountLogin:
    expected = _account_note(label)
    if not isinstance(expected, ExpectedAccountLogin):
        raise AccountsError(expected.problem, source=_note_source(label, expected))
    return expected


def claude_account_dir(label: str) -> Path:
    """Resolve a numbered Claude note to the directory holding that login."""
    parsed = numbered_account_label(label, "claude")
    expected = _account_note(parsed.label)
    if not isinstance(expected, ExpectedAccountLogin):
        failure = AccountNoteReadFailed if isinstance(expected, UnreadableAccountNote) and expected.read_failed else AccountsError
        raise failure(expected.problem, source=_note_source(parsed.label, expected))
    return account_dir(parsed.label)


def claude_workers_account(label: str) -> NamedAccount:
    """Resolve a queued workers destination without changing its folder."""
    return NamedAccount(label, claude_account_dir(label))


def claude_login(directory: Path) -> str:
    """Read a quota key without making it a launch requirement."""
    identity = account_identity(directory)
    if isinstance(identity, (agent_accounts.NumberedAccount, agent_accounts.UnnotedLogin)):
        return identity.login
    account_anomaly(f"{directory}: {identity.reason}")
    return ""


def claude_account_selection() -> agent_accounts.ClaudeAccountsInUse:
    """Freeze the readable accounts and the accounts of live sessions."""
    from scripts.message import sessions

    read = cache(account.claude_account)
    default = account_identity(main_config_dir(), read=read)
    home_state = (account.LegacyHomeLogin(account.Account("claude", default.login,
                  default.label if isinstance(default, agent_accounts.NumberedAccount) else default.login))
                  if isinstance(default, (agent_accounts.NumberedAccount, agent_accounts.UnnotedLogin))
                  else account.ConfigOnlyHome())
    named_accounts: list[agent_accounts.CheckedNamedClaudeAccount] = []
    for named in checked_named_accounts():
        identity = account_identity(named.dir, read=read)
        if isinstance(identity, agent_accounts.NumberedAccount):
            named_accounts.append(agent_accounts.CheckedNamedClaudeAccount(note_file.canonical_label(named.label), named.dir, identity))
    live_logins: set[str] = set()
    live_directories: dict[Path, None] = {}
    for session in sessions.live_sessions():
        identity = account.account_of(session["pid"], home_state=home_state, read=read)
        setting = account.process_account_directory(account.process_config_dir(session["pid"]), home_state=home_state)
        directory = setting.path if isinstance(setting, account.ConfiguredClaudeFolder) else None
        if identity is not None:
            live_logins.add(identity.login.casefold())
        if directory is not None:
            live_directories[directory] = None
    return agent_accounts.ClaudeAccountsInUse(
        default, bool(named_accounts) or len(live_logins) > 1, tuple(named_accounts),
        frozenset(live_logins), tuple(live_directories),
    )


UNIT_ROLE_GONE = "unit launches use the configured units account; select and move the group with accounts.py move units <claudeN>"


@dataclass(frozen=True)
class KeepAccount:
    label: str


@dataclass(frozen=True)
class NoKeep:
    pass


_NO_KEEP = NoKeep()
_NO_EXCLUSIONS: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ConfiguredReadingAge:
    """Read the usage age from configuration for this selection."""


_CONFIGURED_READING_AGE = ConfiguredReadingAge()


@dataclass(frozen=True)
class EarliestReset:
    at: datetime


@dataclass(frozen=True)
class PickReason:
    label: str
    weekly: ReadingWindow | NoWindow
    five_hour: ReadingWindow | NoWindow
    status: str
    has_room: bool = False
    fable: ReadingWindow | NoWindow = field(default_factory=NoWindow)


@dataclass(frozen=True)
class PickedAccount:
    label: str
    dir: Path
    weekly_left: float
    weekly_reset: KnownReset | NoResetKnown
    reasons: tuple[PickReason, ...] = ()


@dataclass(frozen=True)
class NoAccountWithRoom:
    earliest_reset: EarliestReset | NoResetKnown
    reasons: tuple[PickReason, ...]


def _codex_reading_can_work(reading: FreshReading, now: datetime, credits: agent_accounts.CodexCreditsSetting) -> bool:
    """Use Codex's shared allowance and credit rule through its report boundary."""
    def quota(window: ReadingWindow, label: str) -> agent_accounts.Quota:
        return agent_accounts.Quota(label=label, used_percent=100 - window.left,
            resets_at=window.reset.at if isinstance(window.reset, KnownReset) else None)
    report = agent_accounts.Report(tool="Codex", email="stored reading",
        quotas=[quota(reading.weekly, "Weekly")],
        five_hour=quota(reading.five_hour, "5-hour") if isinstance(reading.five_hour, ReadingWindow) else None,
        credit_balance=reading.credits or None)
    return isinstance(agent_accounts.codex_can_work(report, now, credits), agent_accounts.CodexWorkAvailable)


FABLE_WEEKLY_UNREADABLE = "cannot read the Fable weekly window"


def fable_weekly_reading(reading: FreshReading | StaleReading | refusals.NoReading, now: datetime,
                         stale_after: timedelta) -> ReadingWindow | NoWindow:
    """Use the saved Fable window while the reading and reset are current."""
    if not isinstance(reading, FreshReading) or not isinstance(window := reading.weekly_fable, ReadingWindow):
        return NoWindow()
    if (not 0 <= window.left <= 100 or not timedelta(0) <= now - window.at <= stale_after
            or isinstance(window.reset, KnownReset) and window.reset.at <= now):
        return NoWindow()
    return window


def pick(tool: Literal["claude", "codex"], now: datetime, *, exclude: frozenset[str] = _NO_EXCLUSIONS, keep: KeepAccount | NoKeep = _NO_KEEP, prefer_weekly_room: bool = False,
         reading_age_minutes: int | ConfiguredReadingAge = _CONFIGURED_READING_AGE, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS,
         family: refusals.ModelFamily | refusals.UnknownFamily = refusals.UNKNOWN_FAMILY,
         require_fable_weekly: bool = False, only: str = "") -> PickedAccount | NoAccountWithRoom:
    """Keep a working account, otherwise spend the weekly allowance resetting soonest.

    A refusal for another model family leaves the account a candidate; an unknown family honors every refusal.
    """
    needs_fable = tool == "claude" and (require_fable_weekly or family == refusals.FABLE_FAMILY)
    exclude = frozenset(numbered_account_label(label, tool).label for label in exclude)
    keep = KeepAccount(numbered_account_label(keep.label, tool).label) if isinstance(keep, KeepAccount) else keep
    candidates: list[tuple[str, Path, str]] = []
    if tool == "claude":
        directories = [(note_file.canonical_label(item.label), item.dir) for item in checked_named_accounts()]
        for label, directory in directories:
            try:
                if claude_account_dir(label) != directory:
                    continue
            except AccountsError:
                continue
            identity = account_identity(directory)
            if isinstance(identity, agent_accounts.NumberedAccount) and identity.label == label:
                candidates.append((label, directory, identity.login))
    else:
        for home in agent_accounts.codex_homes(accounts_home() / ".codex"):
            label = agent_accounts.codex_home_role_label(home)
            if not _label_is(label, "codex"):
                continue
            elif _codex_account_home(label) != home:
                # A duplicate login must not reintroduce an excluded home or change the swap destination.
                continue
            problems = _check_codex_home(label, accounts_home() / ".codex", allow_shared_repair=True)
            # Duplicate homes are one picker candidate; safety checks still reject other defects.
            if any("two homes on one login" not in problem and "keep each login in one home" not in problem for problem in problems):
                continue
            login = _codex_home_login(home)
            if login:
                candidates.append((label, home, login))
    seen: set[str] = set()
    reasons: list[PickReason] = []
    available: list[PickedAccount] = []
    allowance_available: set[str] = set()
    fallback: list[PickedAccount] = []
    any_fresh = False
    resets: list[datetime] = []
    try:
        held_refusals = refusals.load()
        refusal_problem = ""
    except refusals.RefusalsError as error:
        held_refusals = {}
        refusal_problem = str(error)
    stale_minutes = (read_account_settings(account_config).whole("usage_stale_minutes")
                     if isinstance(reading_age_minutes, ConfiguredReadingAge) else reading_age_minutes)
    stale_after = timedelta(minutes=stale_minutes)
    for label, directory, login in candidates:
        excluded = (any(agent_accounts.codex_home_matches_label(directory, omitted) for omitted in exclude)
                    if tool == "codex" else label in exclude)
        if excluded or (only and label != only) or login.casefold() in seen:
            continue
        seen.add(login.casefold())
        reading = refusals.stored_reading_with_age(tool, login, now, stale_after)
        any_fresh = any_fresh or isinstance(reading, FreshReading)
        weekly: ReadingWindow | NoWindow = reading.weekly if isinstance(reading, (FreshReading, StaleReading)) else NoWindow()
        five: ReadingWindow | NoWindow = reading.five_hour if isinstance(reading, (FreshReading, StaleReading)) else NoWindow()
        fable = fable_weekly_reading(reading, now, stale_after) if needs_fable else NoWindow()
        for window in (weekly, five, fable):
            if isinstance(window, ReadingWindow) and isinstance(window.reset, KnownReset) and window.reset.at > now:
                resets.append(window.reset.at)
        resets.extend(held.reset.at for held in refusals.applicable(held_refusals, tool, login, family)
                      if isinstance(held.reset, KnownReset) and held.reset.at > now)
        refusal = refusals.blocking(held_refusals, tool, login, family, reading, now)
        if refusal_problem:
            reason = refusal_problem
        elif refusal is not None:
            reason = "refused at " + refusal.at.astimezone(user_zone()).strftime("%Y-%m-%d %H:%M %Z")
        elif needs_fable and isinstance(fable, NoWindow):
            reason = FABLE_WEEKLY_UNREADABLE
        elif needs_fable and isinstance(weekly, ReadingWindow) and isinstance(weekly.reset, KnownReset) and weekly.reset.at <= now:
            reason = "no room"
        elif tool == "claude" and isinstance(reading, FreshReading) and any(
            isinstance(window, ReadingWindow) and window.left <= 0 for window in (weekly, five, fable)
        ):
            reason = "no room"
        elif tool == "claude":
            reason = "has room" if isinstance(reading, FreshReading) else f"has room; no reading in the last {stale_minutes} minutes"
            candidate = PickedAccount(label, directory, weekly.left if isinstance(weekly, ReadingWindow) and isinstance(reading, FreshReading) else 0,
                weekly.reset if isinstance(weekly, ReadingWindow) and isinstance(reading, FreshReading) else NoResetKnown())
            available.append(candidate)
            if not isinstance(reading, FreshReading):
                fallback.append(candidate)
        elif not isinstance(reading, FreshReading):
            reason = f"no reading in the last {stale_minutes} minutes"
            fallback.append(PickedAccount(
                label, directory, weekly.left if isinstance(weekly, ReadingWindow) else 0,
                weekly.reset if isinstance(weekly, ReadingWindow) else NoResetKnown(),
            ))
        elif tool == "codex" and not _codex_reading_can_work(reading, now, agent_accounts.codex_credits_setting(label)):
            reason = "no room"
        else:
            reason = "has room"
            available.append(PickedAccount(label, directory, reading.weekly.left, reading.weekly.reset))
            if tool == "codex" and _codex_reading_can_work(reading, now, agent_accounts.CreditsOff()):
                allowance_available.add(label)
        reasons.append(PickReason(label, weekly, five, reason, bool(available and available[-1].label == label), fable))
    if not any_fresh:
        default_label = home_account_label(tool) if tool == "codex" else (fallback[0].label if fallback else "")
        preferred = keep.label if isinstance(keep, KeepAccount) else default_label
        choices = [item for label in dict.fromkeys((preferred, default_label))
                   for item in fallback if (agent_accounts.codex_home_matches_label(item.dir, label)
                                            if tool == "codex" else item.label == label)]
        if choices:
            chosen = choices[0]
            status = f"no fresh readings on this machine; using {chosen.label}"
            return replace(chosen, reasons=tuple(
                replace(reason, status=status) if reason.label == chosen.label else reason
                for reason in reasons
            ))
    if not available:
        return NoAccountWithRoom(EarliestReset(min(resets)) if resets else NoResetKnown(), tuple(reasons))
    def order(item: PickedAccount) -> tuple[bool, bool, datetime, float, str]:
        kept = isinstance(keep, KeepAccount) and (agent_accounts.codex_home_matches_label(item.dir, keep.label)
                                                 if tool == "codex" else keep.label == item.label)
        return (tool == "codex" and prefer_weekly_room and item.label not in allowance_available,
                not kept,
                item.weekly_reset.at if isinstance(item.weekly_reset, KnownReset) else datetime.max.replace(tzinfo=timezone.utc),
                -item.weekly_left, item.label)
    chosen = min(available, key=order)
    return replace(chosen, reasons=tuple(replace(reason, status="picked") if reason.label == chosen.label else reason for reason in reasons))


@dataclass(frozen=True)
class ProfileAccountCapacity:
    picked: str
    choices: tuple[PickReason, ...]


def profile_account_capacity(tool: member_launch.Family, model: str, model_families: frozenset[str],
                             now: datetime) -> ProfileAccountCapacity:
    """List ready accounts and keep the account that the picker selects."""
    family = refusals.model_family(model, model_families) if tool == "claude" else refusals.UNKNOWN_FAMILY
    result = pick(tool, now, family=family)
    picked = result.label if isinstance(result, PickedAccount) else ""
    choices = tuple(reason for reason in result.reasons if reason.has_room or reason.label == picked)
    return ProfileAccountCapacity(picked, choices)


def scheduled_profile_destination(label: str, family: member_launch.Family) -> str:
    """Use the account queue's destination checks without a quota check."""
    _ = numbered_account_label(label, family)
    validate_workers_move_target(label)
    return label


def codex_destination_uses_credits(chosen: PickedAccount, now: datetime) -> bool:
    """A destination needs paid credits when either included window cannot serve work."""
    for reason in chosen.reasons:
        if reason.label == chosen.label:
            if not isinstance(reason.weekly, ReadingWindow):
                return True
            return not _codex_reading_can_work(
                FreshReading(reason.weekly, reason.five_hour, "0"), now, agent_accounts.CreditsOff())
    return chosen.weekly_left <= 0


ClaudeGroup = role_map.ClaudeGroup
CLAUDE_GROUPS = role_map.CLAUDE_GROUPS


@dataclass(frozen=True)
class GroupNotConfigured:
    """No account was explicitly selected for this group."""

    @override
    def __str__(self) -> str:
        return "not configured"


GROUP_NOT_CONFIGURED = GroupNotConfigured()


@dataclass(frozen=True)
class AccountDecisionNow:
    """Use the current time for this account decision."""


ACCOUNT_DECISION_NOW = AccountDecisionNow()


class GroupAccounts(TypedDict, total=False):
    units: str
    showrunners: str
    producers: str


@dataclass(frozen=True)
class HandOrigin:
    """The user requested this move, independently of stored quota refusals."""


HAND_ORIGIN = HandOrigin()


@dataclass(frozen=True)
class RefusalOrigin:
    window: role_map.RecordedRefusalWindow
    reset: KnownReset | NoResetKnown = field(default_factory=NoResetKnown)


@dataclass(frozen=True)
class AutoOrigin:
    """A configured automatic group-move rule requested this transition."""


MoveOrigin = RefusalOrigin | HandOrigin | AutoOrigin


class MoveOriginFields(TypedDict):
    cause: Literal["refusal", "by hand", "auto"]
    window: role_map.RecordedRefusalWindow
    reset: NotRequired[str]


def move_origin_fields(origin: MoveOrigin) -> MoveOriginFields:
    fields = MoveOriginFields(cause="by hand", window="unknown")
    if isinstance(origin, AutoOrigin):
        fields["cause"] = "auto"
    if isinstance(origin, RefusalOrigin):
        fields["cause"] = "refusal"
        fields["window"] = origin.window
        if isinstance(origin.reset, KnownReset):
            fields["reset"] = origin.reset.at.isoformat()
    return fields


@dataclass(frozen=True)
class GroupTransition:
    move_id: str
    origin: MoveOrigin
    why: TransitionReason = field(default_factory=UnavailableTransitionReason)
    at: datetime | None = None


@dataclass(frozen=True)
class NoGroupTransition:
    """A legacy selection has no recorded transition."""


@dataclass(frozen=True)
class EarliestWeeklyReset:
    """Spend the allowance with the earliest weekly renewal first."""


@dataclass(frozen=True)
class MostWeeklyQuotaLeft:
    """Select the account with the most weekly quota left."""


@dataclass(frozen=True)
class GroupNoRoom:
    """Keep the group's selected account because every destination refused."""
    outcome: NoAccountWithRoom


@dataclass(frozen=True)
class GroupPlacement:
    group: ClaudeGroup | Literal["workers"]
    label: str | GroupNotConfigured
    dir: Path | GroupNotConfigured
    reason: EarliestWeeklyReset | MostWeeklyQuotaLeft | GroupNoRoom
    reasons: tuple[PickReason, ...] = ()


def groups_file() -> Path:
    return role_map.groups_file()


def _stored_groups() -> StoredGroupSelections:
    return read_role_map().groups


def group_transition(group: ClaudeGroup) -> GroupTransition | NoGroupTransition:
    selection = cast(str | StoredGroupSelection | NoGroupTransition,
                     _stored_groups().get(group, NoGroupTransition()))
    if not isinstance(selection, dict):
        return NoGroupTransition()
    origin: MoveOrigin = HandOrigin()
    if selection["cause"] == "refusal":
        reset = KnownReset(datetime.fromisoformat(selection["reset"])) if "reset" in selection else NoResetKnown()
        origin = RefusalOrigin(selection["window"], reset)
    elif selection["cause"] == "auto":
        origin = AutoOrigin()
    at = datetime.fromisoformat(selection["at"]) if "at" in selection else None
    return GroupTransition(selection["move_id"], origin, role_map.selection_reason(selection), at)


def session_group(session: Session | ListedSession) -> ClaudeGroup | Literal["ungrouped"]:
    kind = session["kind"] if isinstance(session, dict) else session.kind
    if kind == "unit":
        return "units"
    if kind == "showrunner":
        return "showrunners"
    if kind == "producer":
        return "producers"
    return "ungrouped"


@dataclass(frozen=True)
class LiveGroupMember:
    """A current staff member and the account of its live process."""

    session_id: str
    name: str
    group: ClaudeGroup
    config_dir: Path
    staff_id: str = ""


def live_group_members() -> dict[ClaudeGroup, list[LiveGroupMember]]:
    """Read group membership and live accounts without board activity."""
    return _read_local_role_sessions(GroupAccounts(), include_workers=False, include_activity=False).members


@dataclass(frozen=True)
class InvalidProducerSettings:
    """The producers have no usable launch settings for this operation."""


@dataclass
class _MoveSettings:
    producer: models_registry.LaunchSettings | InvalidProducerSettings | None = None
    configuration: models_registry.LaunchModelConfiguration | None = None
    configuration_failed: bool = False
    failed_staff_ids: set[staff.StaffId] = field(default_factory=set)


_scoped_settings: ContextVar[_MoveSettings] = ContextVar("scoped_settings")


@contextmanager
def settings_report_scope() -> Generator[None]:
    """Report each settings error once per operation."""
    try:
        _ = _scoped_settings.get()
    except LookupError:
        token = _scoped_settings.set(_MoveSettings())
        try:
            yield
        finally:
            _scoped_settings.reset(token)
    else:
        yield


def producer_settings(row: staff.StaffRow | None = None) -> models_registry.LaunchSettings | InvalidProducerSettings:
    """Cache only the default profile. Resolve each named producer separately."""
    resolved = _scoped_settings.get(None) if row is None else None
    if resolved is not None and resolved.producer is not None:
        return resolved.producer
    try:
        settings: models_registry.LaunchSettings | InvalidProducerSettings = (
            models_registry.producer_launch_settings() if row is None else
            models_registry.producer_launch_settings(name=row.name, staff_id=row.id, kind=row.kind))
    except ValueError as error:
        account_anomaly(f"producers: {error}" if row is None else f"producer {row.name}: {error}")
        settings = InvalidProducerSettings()
    if resolved is not None:
        resolved.producer = settings
    return settings


def eligible_producers(membership: staff.StaffSnapshot, family: str) -> tuple[staff.StaffRow, ...]:
    """Select active, unpaused, local producers of the requested family."""
    from scripts.production import staff

    return _eligible_session_rows(membership, staff.active(membership, "producer"), family)


def _eligible_session_rows(membership: staff.StaffSnapshot, rows: Sequence[staff.StaffRow],
                           family: str) -> tuple[staff.StaffRow, ...]:
    """Select local sessions by owner, then by account home, then by launch settings."""
    from scripts.herdr import pane_launch
    from scripts.production import staff

    machine = _session_counts_machine()
    scope = _scoped_settings.get(None) or _MoveSettings()
    result: list[staff.StaffRow] = []
    for row in rows:
        if isinstance(row.paused, staff.Paused):
            continue
        owner = staff.resolve_owner(membership, row.id)
        if isinstance(owner, (staff.StaffOwner, staff.OwnerStopped)):
            recorded = owner.owner if isinstance(owner, staff.OwnerStopped) else owner
            if recorded.family == family and staff.worktree_host(recorded.host) == staff.worktree_host(machine):
                result.append(row)
        elif (isinstance(owner, staff.LegacyOwner)
                and (not isinstance(row.doc, staff.LiveDoc) or row.doc.machine == machine)
                and (not isinstance(row.worktree, staff.PresentWorktree) or row.worktree.machine == machine)):
            if base_kind(row.kind) == "producer":
                settings = producer_settings(row)
            elif (program := models_registry.member_family(row)) != "assigned":
                if program == family:
                    result.append(row)
                continue
            else:
                if scope.configuration_failed or row.id in scope.failed_staff_ids:
                    continue
                try:
                    if scope.configuration is None:
                        scope.configuration = models_registry.current_launch_snapshot()
                    settings = member_launch.staff_launch_settings(row, membership, scope.configuration)
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    if scope.configuration is None:
                        scope.configuration_failed = True
                        account_anomaly(f"showrunners and units: {error}")
                    else:
                        scope.failed_staff_ids.add(row.id)
                        account_anomaly(f"{row.name} ({row.current_session}): {error}")
                    continue
                if settings.kind == family:
                    try:
                        if pane_launch.current_kind(row) == "claude":
                            continue
                    except ValueError:
                        pass  # Use the launch settings when the current family is unknown.
            if isinstance(settings, models_registry.LaunchSettings) and settings.kind == family:
                result.append(row)
    return tuple(result)


def producer_upkeep_members() -> tuple[staff.StaffRow, ...]:
    """Select admitted local producers without a pause request."""
    from scripts.production import staff

    try:
        membership = staff.local_snapshot()
    except staff.StaffAbsent:
        return ()
    return tuple(row for row in (*eligible_producers(membership, "claude"), *eligible_producers(membership, "codex"))
                 if not isinstance(owner := staff.resolve_owner(membership, row.id), staff.StaffOwner)
                 or _producer_recovery_keeps_family(owner))


def _producer_recovery_keeps_family(owner: staff.StaffOwner) -> bool:
    try:
        current = models_registry.producer_launch_settings(name=owner.row.name, staff_id=owner.staff_id)
    except ValueError:
        return False
    return current.kind == owner.family


@dataclass(frozen=True)
class LiveStaffMoveMember:
    row: staff.StaffRow
    session: LiveGroupMember


@dataclass(frozen=True)
class GroupMoveMembers:
    live: tuple[LiveStaffMoveMember, ...]
    without_live_account: tuple[staff.StaffRow, ...]
    claude_registry_unreadable: bool
    running_sessions: frozenset[str]
    busy: frozenset[staff.StaffId] = frozenset()
    inactive: tuple[staff.StaffRow, ...] = ()
    staff_unreadable: bool = False


@settings_report_scope()
def group_move_members(group: ClaudeGroup) -> GroupMoveMembers:
    """Use staff rows for membership and the registry for live accounts."""
    from scripts.production import staff

    staff_unreadable = False
    try:
        membership = staff.local_snapshot()
    except staff.StaffUnreadable:
        membership = staff.StaffSnapshot(())
        staff_unreadable = True
    rows = (eligible_producers(membership, "claude") if group == "producers"
            else membership.find(kind="unit" if group == "units" else "showrunner"))
    candidates: dict[str, staff.StaffRow] = {row.current_session: row for row in rows}
    # Read the row locks before the registry can observe a stopped member.
    busy = frozenset(row.id for row in candidates.values()
                     if not isinstance(staff.row_activity(row.id), staff.RowAvailable))
    observed = _read_local_role_sessions(GroupAccounts(), include_workers=False, include_activity=False)
    live = tuple(LiveStaffMoveMember(owner, replace(member, name=owner.name)) for member in observed.members[group]
                 if (owner := candidates.get(member.session_id)) is not None)
    running = observed.running_claude_sessions.union(member.session_id for member in observed.members[group])
    verified = {member.session.session_id for member in live}
    unresolved: list[staff.StaffRow] = []
    inactive: list[staff.StaffRow] = []
    for identity, row in candidates.items():
        if identity in verified:
            continue
        if identity in running or (group == "producers" and not observed.claude_registry_unreadable):
            unresolved.append(row)
        elif row.id in busy or not isinstance(staff.row_activity(row.id), staff.RowAvailable):
            unresolved.append(row)
        else:
            inactive.append(row)
    return GroupMoveMembers(live, tuple(unresolved), observed.claude_registry_unreadable, running, busy,
                            tuple(inactive), staff_unreadable or observed.staff_unreadable)


def session_account_label(session: ListedSession | LiveGroupMember) -> str:
    return claude_config_label(session.config_dir)


def account_labels_for_logins(logins: frozenset[str]) -> frozenset[str]:
    """Exclude the numbered accounts matching these live logins."""
    labels: set[str] = set()
    for directory in (item.dir for item in checked_named_accounts()):
        identity = account_identity(directory)
        if isinstance(identity, agent_accounts.NumberedAccount) and identity.login.casefold() in logins:
            labels.add(identity.label)
    return frozenset(labels)


def placement(group: ClaudeGroup | Literal["workers"], now: datetime, *, exclude: frozenset[str] = _NO_EXCLUSIONS,
              reading_age_minutes: int | ConfiguredReadingAge = _CONFIGURED_READING_AGE, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS,
              family: refusals.ModelFamily | refusals.UnknownFamily = refusals.UNKNOWN_FAMILY) -> GroupPlacement:
    """Rank Claude accounts with room for a group's model family using the picker's reading rules."""
    stale_minutes = (read_account_settings(account_config).whole("usage_stale_minutes")
                     if isinstance(reading_age_minutes, ConfiguredReadingAge) else reading_age_minutes)
    stale_after = timedelta(minutes=stale_minutes)
    chosen = pick("claude", now, exclude=exclude, keep=NoKeep(), reading_age_minutes=stale_minutes, account_config=account_config,
                  family=family, require_fable_weekly=refusals.FABLE_FAMILY in group_model_families(group))
    if isinstance(chosen, NoAccountWithRoom):
        routes = read_role_map()
        if group == "workers":
            route = routes.workers_claude
            label = route.label if isinstance(route, role_map.NamedWorkersClaudeAccount) else GROUP_NOT_CONFIGURED
        else:
            label = group_label(_group_accounts(routes.groups), group)
        directory = claude_account_dir(label) if isinstance(label, str) and _label_is(label, "claude") else GROUP_NOT_CONFIGURED
        return GroupPlacement(group, label, directory, GroupNoRoom(chosen), chosen.reasons)
    eligible: list[PickedAccount] = []
    for reason in chosen.reasons:
        if not reason.status.startswith("has room") and reason.status != "picked" and not reason.status.startswith("no fresh readings"):
            continue
        directory = claude_account_dir(reason.label)
        identity = account_identity(directory)
        if not isinstance(identity, agent_accounts.NumberedAccount):
            continue
        reading = refusals.stored_reading_with_age("claude", identity.login, now, stale_after)
        weekly = reading.weekly if isinstance(reading, FreshReading) else NoWindow()
        eligible.append(PickedAccount(reason.label, directory, weekly.left if isinstance(weekly, ReadingWindow) else 0,
            weekly.reset if isinstance(weekly, ReadingWindow) else NoResetKnown()))
    if not eligible:
        eligible = [chosen]
    def order(candidate: PickedAccount) -> tuple[datetime, float, str]:
        reset = candidate.weekly_reset.at if isinstance(candidate.weekly_reset, KnownReset) else datetime.max.replace(tzinfo=timezone.utc)
        return (reset, -candidate.weekly_left, f"{_label_number(candidate.label):020d}")
    if group in ("units", "workers"):
        selected = min(eligible, key=order)
        reason = EarliestWeeklyReset()
    else:
        selected = min(eligible, key=lambda item: (-item.weekly_left, *order(item)))
        reason = MostWeeklyQuotaLeft()
    return GroupPlacement(group, selected.label, selected.dir, reason, chosen.reasons)


def group_family(group: ClaudeGroup | Literal["workers"]) -> refusals.ModelFamily | refusals.UnknownFamily:
    """Read the group's model family from the staff model setting in the model registry.

    An unreadable setting gives an unknown family.
    """
    families = group_model_families(group)
    return next(iter(families)) if len(families) == 1 else refusals.UNKNOWN_FAMILY


def group_model_families(group: ClaudeGroup | Literal["workers"]) -> frozenset[refusals.ModelFamily | refusals.UnknownFamily]:
    """Read every Claude model family the group launches."""
    try:
        # Resolve the registry from this call's HOME, as a launch does.
        text = models_registry.registry_text(models_registry.registry_path(os.environ))
        sections = registry_rows.parse_registry(text)
        roles = registry_rows.role_values(text)
    except registry_rows.ObsoleteRoleSection:
        raise
    except (OSError, ValueError):
        return frozenset()
    known = refusals.registry_families(sections)
    role = {"units": "unit", "showrunners": "showrunner", "producers": "producer", "workers": "worker"}[group]
    families: set[refusals.ModelFamily | refusals.UnknownFamily] = set()
    for (section, key), value in roles.items():
        if section != "roles" or not key.startswith(role + ".") or not key.endswith(".model"):
            continue
        try:
            profiles = models_registry.parse_role_profiles(value)
        except ValueError:
            families.add(refusals.UNKNOWN_FAMILY)
        else:
            # A worker can run on its Claude profile while the default profile is Codex.
            profile = (next((item for item in profiles if item.family == "claude"), profiles[0])
                       if group == "workers" else profiles[0])
            if profile.family == "claude":
                families.add(refusals.model_family(profile.model, known))
    if ("roles", f"{role}.model") not in roles:
        families.add(refusals.UNKNOWN_FAMILY)
    return frozenset(families)


def _hand_move_producer_settings(configuration: models_registry.LaunchModelConfiguration
                                 ) -> Generator[models_registry.LaunchSettings]:
    """Read the resume settings for each producer in the move."""
    from scripts.production import staff

    names: tuple[str, ...] = ()
    try:
        with settings_report_scope():
            members = eligible_producers(staff.local_snapshot(), "claude")
        names = tuple(dict.fromkeys(row.name for row in members))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    for name in names or ("",):
        try:
            yield models_registry.producer_launch_settings(name=name, configuration=configuration)
        except (OSError, ValueError, subprocess.SubprocessError):
            continue


def hand_move_model_families(group: ClaudeGroup) -> frozenset[refusals.ModelFamily | refusals.UnknownFamily]:
    """Read the Claude model families the group will use after the move."""
    try:
        if group == "producers":
            configuration = models_registry.launch_snapshot()
            settings = _hand_move_producer_settings(configuration)
        else:
            configuration = models_registry.current_launch_snapshot()
            role = "unit" if group == "units" else "showrunner"
            settings = (member_launch.director_launch_settings(role, configuration),)
        sections = registry_rows.parse_registry(configuration.text)
    except (OSError, ValueError, subprocess.SubprocessError):
        return frozenset()
    aliases = sections.get("claude.families", {})
    known = refusals.registry_families(sections)
    return frozenset(refusals.model_family(aliases.get(profile.model, profile.model), known)
                     for profile in settings if profile.kind == "claude")


def hand_move_capacity_refusal(group: ClaudeGroup, target: str, weekly_empty: bool,
                               empty_families: frozenset[refusals.ModelFamily],
                               role_families: frozenset[refusals.ModelFamily | refusals.UnknownFamily]
                               ) -> MoveRefused | None:
    if weekly_empty:
        return MoveRefused(f"{target} has 0% left this week. The {group} cannot move to it now.")
    for family in sorted(empty_families, key=lambda item: item.name):
        if family in role_families:
            name = family.name.capitalize()
            return MoveRefused(f"{target} has no {name} capacity left (0%). The {group} run on {name} and cannot move to it now.")
    return None


def _stored_window_empty(window: usage_store.StoredWindow | None, now: datetime) -> bool:
    if window is None or window["left"] != 0:
        return False
    if not window["resets"]:
        return True
    try:
        reset = datetime.fromisoformat(window["resets"])
    except ValueError:
        return False
    return reset.tzinfo is not None and reset > now


def stored_hand_move_capacity_refusal(group: ClaudeGroup, target: str, directory: Path) -> MoveRefused | None:
    """Read the saved windows for the destination's current sign-in."""
    identity = account_identity(directory)
    if not isinstance(identity, (agent_accounts.NumberedAccount, agent_accounts.UnnotedLogin)):
        return None
    usage = usage_store.load().get(usage_store.key("Claude", identity.login), {})
    now = datetime.now(timezone.utc)
    weekly_empty = _stored_window_empty(usage.get("weekly"), now)
    empty_families: frozenset[refusals.ModelFamily] = (
        frozenset({refusals.FABLE_FAMILY}) if _stored_window_empty(usage.get("weekly_fable"), now) else frozenset())
    families: frozenset[refusals.ModelFamily | refusals.UnknownFamily] = (
        hand_move_model_families(group) if empty_families and not weekly_empty else frozenset())
    return hand_move_capacity_refusal(group, target, weekly_empty, empty_families, families)


def group_label(groups: GroupAccounts, group: ClaudeGroup) -> str | GroupNotConfigured:
    """Use the showrunners account until the producers group has a selection."""
    label = groups.get(role_map.effective_claude_group(groups, group), GROUP_NOT_CONFIGURED)
    return note_file.canonical_label(label) if isinstance(label, str) else label


def current_move_account(group: ClaudeGroup) -> str:
    """Read the current group account before stopping a member."""
    reading = role_map.read_role_map(fresh=True)
    if not isinstance(reading.provenance, role_map.CurrentRoleMap):
        raise AccountsError("the current group account is unavailable")
    target = group_label(_group_accounts(reading.groups), group)
    if not isinstance(target, str) or not _label_is(target, "claude"):
        raise AccountsError(group_configuration_line(group))
    return target


def group_configuration_line(group: ClaudeGroup) -> str:
    return f"{group}: not configured — accounts.py move {group} <claudeN>"


def group_status_line(groups: GroupAccounts) -> str:
    return ", ".join(f"{group}: {group_label(groups, group)}" for group in CLAUDE_GROUPS)


def group_note_labels() -> dict[ClaudeGroup, str]:
    """The note labels for the effective Claude group accounts."""
    groups = group_accounts()
    labels: dict[ClaudeGroup, str] = {}
    for group in CLAUDE_GROUPS:
        selected = group_label(groups, group)
        if isinstance(selected, GroupNotConfigured):
            continue
        if _label_is(selected, "claude"):
            labels[group] = selected
    return labels


def group_accounts(*, fresh: bool = False) -> GroupAccounts:
    """Read only explicit group selections."""
    return _group_accounts(read_role_map(fresh=fresh).groups)


def _group_accounts(stored: StoredGroupSelections) -> GroupAccounts:
    result = GroupAccounts()
    for group in CLAUDE_GROUPS:
        selection = cast(str | StoredGroupSelection | GroupNotConfigured, stored.get(group, GROUP_NOT_CONFIGURED))
        if isinstance(selection, GroupNotConfigured):
            continue
        label = selection["label"] if isinstance(selection, dict) else selection
        resolved = _resolve_group_selection_label(group, label)
        result[group] = resolved.label if isinstance(resolved, ResolvedHistoryLabel) else "home account unresolved"
    return result


def _legacy_group_source(group: ClaudeGroup, label: str) -> role_map.SelectionSource:
    resolved = _resolve_group_selection_label(group, label)
    if isinstance(resolved, ResolvedHistoryLabel):
        source = note_file.parse_account_label(resolved.label)
        if isinstance(source, note_file.NumberedAccountLabel) and source.tool == "claude":
            return source
    return role_map.UnrecordedSelectionSource()


def _resolve_group_selection_label(group: ClaudeGroup, label: str) -> ResolvedHistoryLabel | HistoricalAccountUnresolved:
    """Resolve the selected Claude account from the last assignment."""
    stamp = ""
    login = ""
    evidence_label = label
    if label in ("default", "~/.claude"):
        try:
            for line in roles_history_file().read_text(encoding="utf-8").splitlines():
                decoded = cast(object, json.loads(line))
                if not isinstance(decoded, dict):
                    continue
                row = cast(dict[str, object], decoded)
                if row.get("group") != group and not (group == "units" and row.get("role") == "unit"):
                    continue
                if row.get("stopped") is True:
                    continue
                # Use evidence only from the last assignment.
                stamp = ""
                login = ""
                evidence_label = label
                if row.get("label") != label:
                    continue
                at, held_login = row.get("at"), row.get("login")
                if isinstance(at, str):
                    stamp = at
                if isinstance(held_login, str):
                    login = held_login
                recorded_label = row.get("account_label")
                if isinstance(recorded_label, str) and _label_is(recorded_label, "claude"):
                    evidence_label = recorded_label
        except (OSError, ValueError):
            pass
    return resolve_history_label(evidence_label, stamp, login=login)


@dataclass(frozen=True)
class GroupSelectionClaim:
    group: ClaudeGroup
    completion: bool = False


@dataclass(frozen=True)
class AcquireGroupSelectionClaim:
    """The caller needs a claim for the selection write."""


ACQUIRE_GROUP_SELECTION_CLAIM = AcquireGroupSelectionClaim()


@contextmanager
def claim_group_selection(group: ClaudeGroup, holder: moves.GroupLockHolder = moves.GroupLockHolder.MOVE,
                          wait: moves.HandMoveWait | moves.ForwardedHandMove | None = None
                          ) -> Generator[GroupSelectionClaim]:
    with moves.group_move_lock(group, holder, wait) as claim:
        if claim is file_lock.LockResult.BUSY:
            raise GroupMoveBusy()
        yield GroupSelectionClaim(group)


def _reusable_group_transition(group: ClaudeGroup, label: str) -> GroupTransition | None:
    routes = read_role_map(fresh=True)
    with role_map.supplied_role_map(routes):
        transition = group_transition(group)
        current = group_label(group_accounts(), group)
    if (isinstance(transition, GroupTransition) and current == label
            and not group_completion_paused(group) and not moves.group_has_member_pins(group)):
        return transition
    return None


def set_group_account(group: ClaudeGroup, label: str, *, why: str,
                      now: datetime | AccountDecisionNow = ACCOUNT_DECISION_NOW,
                      origin: MoveOrigin = HAND_ORIGIN, move_id: str = "",
                      keep_claim: ExitStack | None = None, reuse_current: bool = False,
                      prepare: Callable[[], None] | None = None,
                      held_claim: GroupSelectionClaim | AcquireGroupSelectionClaim = ACQUIRE_GROUP_SELECTION_CLAIM,
                      hand_wait: moves.HandMoveWait | None = None) -> GroupTransition:
    """Claim the selection and keep its startup record if the caller supplies a scope.

    A move by hand gives hand_wait: it waits for a task that holds the claim when no other move runs.
    """
    from uuid import uuid4

    with ExitStack() as selection:
        if hand_wait is not None:
            _ = selection.enter_context(keep_group_batch_registered(group, hand_wait.batch_id))
            _ = selection.push(partial(_finish_group_startup, hand_wait))
        local = role_map.is_role_map_host()
        if isinstance(held_claim, GroupSelectionClaim):
            if held_claim.group != group:
                raise AccountsError("accounts: the claim belongs to another group")
        elif local:
            _ = selection.enter_context(claim_group_selection(group, wait=hand_wait))
        if prepare is not None:
            prepare()
        label = numbered_account_label(label, "claude").label
        if local:
            _ = claude_account_dir(label)
        at = now if isinstance(now, datetime) else datetime.now(timezone.utc)
        fields = move_origin_fields(origin)
        decision = move_id or (hand_wait.batch_id if hand_wait is not None else uuid4().hex)
        change = RoleMapChange(group, label, why, at.isoformat(), decision,
                               fields["cause"], fields["window"], fields.get("reset", ""))
        if reuse_current and (transition := _reusable_group_transition(group, label)) is not None:
            if hand_wait is not None:
                if not local and hand_wait.initiator is moves.MoveInitiator.CONSOLE:
                    _write_group_selection(change, hand_wait, completion=False, reuse_selection=transition.move_id)
                _stage_group_startup(hand_wait, transition.move_id, fields["cause"])
            if keep_claim is not None:
                _ = keep_claim.enter_context(selection.pop_all())
            return transition
        if hand_wait is not None:
            _stage_group_startup(hand_wait, decision, fields["cause"])
        _write_group_selection(change, hand_wait,
            completion=isinstance(held_claim, GroupSelectionClaim) and held_claim.completion)
        if keep_claim is not None:
            _ = keep_claim.enter_context(selection.pop_all())
        return GroupTransition(decision, origin, RecordedTransitionReason(why), at)


def stage_group_completion(startup: moves.HandMoveWait, transition: GroupTransition, scope: ExitStack) -> None:
    """Publish the owner before the watcher releases the selection lock."""
    _stage_group_startup(startup, transition.move_id, move_origin_fields(transition.origin)["cause"])
    _ = scope.push(partial(_finish_group_startup, startup))


def _stage_group_startup(startup: moves.HandMoveWait, selection_id: str, cause: moves.MoveCause) -> None:
    with moves.group_admission_lock(startup.group):
        local = role_map.is_role_map_host()
        if local and moves.group_stop_request(startup.group, startup.batch_id, selection_id) is not None:
            raise moves.GroupAdmissionClosed(moves.USER_STOP_REASON)
        groups = read_role_map(fresh=True).groups
        previous = (moves.read_previous_selection(startup.group, selection_id) if local else None)
        if previous is None and selection_id == startup.batch_id:
            source = _previous_group_account(groups, startup.group)
            previous = moves.previous_group_selection(startup.group, groups, source)
        progress = startup.stage(selection_id, cause=cause, previous=previous,
                                 revision=moves.group_revision(groups, startup.group))
        if not local:
            register_group_batch(startup.group, progress)


def _write_group_selection(change: RoleMapChange, hand_wait: moves.HandMoveWait | None, *,
                           completion: bool, reuse_selection: str | None = None) -> None:
    """Write or confirm the selection after the quota check releases its claim."""
    waiting = False
    while True:
        try:
            if (hand_wait is not None and hand_wait.initiator is moves.MoveInitiator.CONSOLE
                    and not role_map.is_role_map_host()):
                options = ("--check-move-capacity",)
                if reuse_selection is not None:
                    options = (*options, "--reuse-move-selection", reuse_selection)
                try:
                    refusal = role_map.forward_role_map_write(change, *options).strip()
                except role_map.RoleMapWriteRefused as error:
                    if isinstance(error.__cause__, subprocess.TimeoutExpired):
                        raise _unconfirmed_group_selection(change, hand_wait.group) from error
                    raise
                if refusal:
                    raise GroupMoveTargetRefused(refusal)
            elif completion:
                write_role_map(change, completion=True)
            else:
                write_role_map(change)
            return
        except (AccountsError, role_map.RoleMapWriteRefused) as error:
            failure = error if isinstance(error, role_map.RoleMapWriteRefused) else error.__cause__
            remote_error = failure.__cause__ if isinstance(failure, role_map.RoleMapWriteRefused) else None
            reason = str(remote_error) if isinstance(remote_error, role_map.RemoteCommandRefused) else ""
            if reason == moves.USER_STOP_REASON or str(error) == moves.USER_STOP_REASON:
                raise moves.GroupAdmissionClosed(moves.USER_STOP_REASON) from error
            if reason == moves.QUOTA_CHECK_HOLDS_REASON and hand_wait is not None:
                if not waiting:
                    holder = moves.GroupLockHolder.QUOTA_CHECK.value
                    with moves.group_admission_lock(hand_wait.group):
                        progress = hand_wait.stage(change.move_id, holder=holder)
                        register_group_batch(hand_wait.group, progress)
                    print(f"{hand_wait.group}: waits for {holder} to end.", file=sys.stderr, flush=True)
                    waiting = True
                time.sleep(conf.read("accounts").number("role_map_busy_retry_seconds"))
                continue
            if reason in (moves.GROUP_MOVE_BUSY_REASON, moves.QUOTA_CHECK_HOLDS_REASON):
                raise GroupMoveBusy() from error
            if isinstance(error, role_map.RoleMapWriteRefused):
                raise GroupMoveTargetRefused(str(error)) from error
            raise


def _unconfirmed_group_selection(change: RoleMapChange, group: ClaudeGroup) -> GroupMoveUnconfirmed:
    message = f"The {group} move to {change.label} is unconfirmed."
    try:
        routes = read_authoritative_role_map()
    except AccountsError:
        return GroupMoveUnconfirmed(f"{message} Could not read the selection on {role_map.ROLE_MAP_HOST}.")
    selection_id = moves.selection_id(routes.groups, group)
    if selection_id == change.move_id:
        return GroupMoveUnconfirmed(f"{message} {role_map.ROLE_MAP_HOST} recorded the selection. Member moves did not start.")
    return GroupMoveUnconfirmed(f"{message} Check the current selection in Accounts before you retry.")


def placement_report(now: datetime | AccountDecisionNow = ACCOUNT_DECISION_NOW, *, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> str:
    account_config = read_account_settings(account_config)
    at = now if isinstance(now, datetime) else datetime.now(timezone.utc)
    groups = group_accounts()
    room = pick("claude", at, keep=NoKeep(), account_config=account_config)
    lines = [group_status_line(groups)]
    lines.extend(_pick_explanation(reason) for reason in room.reasons)
    for group in CLAUDE_GROUPS:
        configured = group_label(groups, group)
        if isinstance(configured, GroupNotConfigured):
            lines.append(group_configuration_line(group))
            continue
        if not _label_is(configured, "claude"):
            continue
        excluded = frozenset({configured})
        directory = claude_account_dir(configured)
        identity = account_identity(directory)
        if isinstance(identity, agent_accounts.NumberedAccount):
            excluded |= account_labels_for_logins(frozenset({identity.login.casefold()}))
        chosen = placement(group, at, exclude=excluded, account_config=account_config, family=group_family(group))
        reason_text = (no_room_line("claude", chosen.reason.outcome) if isinstance(chosen.reason, GroupNoRoom) else
                       "soonest weekly reset" if isinstance(chosen.reason, EarliestWeeklyReset) else "most weekly left")
        lines.append(f"{group} on refusal: {chosen.label}; {reason_text}")
    return "\n".join(lines)


def no_room_line(tool: str, outcome: NoAccountWithRoom) -> str:
    reset = outcome.earliest_reset
    time = reset.at.astimezone(user_zone()).strftime("%a %Y-%m-%d %H:%M %Z") if isinstance(reset, EarliestReset) else "unknown"
    return f"no {tool} account has room; the earliest reset is {time}"


def _pick_explanation(reason: PickReason) -> str:
    weekly = f"{reason.weekly.left:g}%" if isinstance(reason.weekly, ReadingWindow) else "unavailable"
    reset = (reason.weekly.reset.at.astimezone(user_zone()).strftime("%a %Y-%m-%d %H:%M %Z")
             if isinstance(reason.weekly, ReadingWindow) and isinstance(reason.weekly.reset, KnownReset) else "unknown")
    five = f"{reason.five_hour.left:g}%" if isinstance(reason.five_hour, ReadingWindow) else "no window"
    return f"{reason.label}: weekly {weekly}, resets {reset}, 5-hour {five}; {reason.status}"


def readings_file() -> Path:
    """The quota readings log, resolved from this call's HOME."""
    return accounts_home() / ".local" / "state" / "agent-notes" / "readings.jsonl"


def _iso_time(text: str, place: str) -> datetime:
    try:
        at = datetime.fromisoformat(text)
    except ValueError as error:
        raise AccountsError(f"accounts: {place} must be an ISO timestamp") from error
    if at.tzinfo is None:
        # Command-line and historical wall times use the user's zone.
        at = at.replace(tzinfo=user_zone())
    return at.astimezone(timezone.utc)


def _quota_observations() -> dict[str, list[WeeklyQuotaObservation]]:
    path = readings_file()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as error:
        raise AccountsError(f"accounts: could not read {path}: {error}") from error
    observations: dict[str, dict[datetime, WeeklyQuotaObservation]] = {}
    for line in lines:
        try:
            decoded = cast(object, json.loads(line))
            if not isinstance(decoded, dict):
                continue
            values = cast(dict[str, object], decoded)
            label, stamp, left = values.get("account"), values.get("at"), values.get("remaining")
            if (
                not isinstance(label, str) or not isinstance(stamp, str)
                or isinstance(left, bool) or not isinstance(left, (int, float))
                or not math.isfinite(left) or not 0 <= left <= 100
            ):
                continue
            login = values.get("login", "")
            resolved = resolve_history_label(label, stamp, login=login if isinstance(login, str) else "")
            label = resolved.label if isinstance(resolved, ResolvedHistoryLabel) else "home account unresolved"
            wire: QuotaReading = {"account": label, "at": stamp, "remaining": float(left)}
            at = datetime.fromisoformat(wire["at"])
            if at.tzinfo is None:
                continue
            at = at.astimezone(timezone.utc)
            observations.setdefault(label, {})[at] = WeeklyQuotaObservation(at, wire["remaining"])
        except (ValueError, TypeError):
            continue
    return {
        label: sorted(found.values(), key=lambda observation: observation.at)
        for label, found in observations.items()
    }


def resolve_history_label(label: str, at: str, *, login: str = "") -> ResolvedHistoryLabel | HistoricalAccountUnresolved:
    """Resolve a historical home from its own login or a dated cutover only."""
    parsed = note_file.parse_account_label(label)
    if isinstance(parsed, note_file.NumberedAccountLabel):
        return ResolvedHistoryLabel(parsed.label)
    tool: Literal["claude", "codex"] = "codex" if label in ("~/.codex", str(accounts_home() / ".codex")) else "claude"
    if label not in ("default", f"~/.{tool}", str(accounts_home() / f".{tool}")):
        return HistoricalAccountUnresolved()
    if login:
        parsed = note_file.parse_account_label(account.label_for(tool, login))
        if isinstance(parsed, note_file.NumberedAccountLabel) and parsed.tool == tool:
            return ResolvedHistoryLabel(parsed.label)
    try:
        rows = worker_names.read_accounts_document().get("home_cutovers", [])
        stamp = datetime.fromisoformat(at)
        if stamp.tzinfo is None or not isinstance(rows, list):
            return HistoricalAccountUnresolved()
        evidence: list[tuple[datetime, str]] = []
        for item in cast(list[object], rows):
            if not isinstance(item, dict):
                continue
            row = cast(dict[str, object], item)
            boundary, number = row.get("at"), row.get("label")
            if not isinstance(boundary, str) or not isinstance(number, str):
                continue
            end = datetime.fromisoformat(boundary)
            parsed = note_file.parse_account_label(number)
            if (end.tzinfo is not None and stamp < end
                    and (not login or row.get("login") == login)
                    and isinstance(parsed, note_file.NumberedAccountLabel) and parsed.tool == tool):
                evidence.append((end, parsed.label))
        if evidence:
            return ResolvedHistoryLabel(min(evidence)[1])
    except (OSError, ValueError, TypeError):
        pass
    return HistoricalAccountUnresolved()


def _unit_role_history() -> list[UnitRoleAssignment]:
    path = roles_history_file()
    try:
        lines = worker_names.role_history_lines(path)
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError) as error:
        raise AccountsError(f"accounts: could not read {path}: {error}") from error
    history: list[UnitRoleAssignment] = []
    for index, line in enumerate(lines, 1):
        try:
            decoded = cast(object, json.loads(line))
            if not isinstance(decoded, dict):
                raise ValueError("expected a JSON object")
            values = cast(dict[str, object], decoded)
            if values.get("group") in CLAUDE_GROUPS:
                continue
            role = values.get("role")
            if role not in {"unit", "workers"}:
                raise ValueError("invalid role")
            label, stamp = values.get("label"), values.get("at")
            if not isinstance(label, str) or not isinstance(stamp, str):
                raise ValueError("invalid label or timestamp")
            _ = _iso_time(stamp, "role time")
            if role == "workers":
                continue
            evidence = values.get("account_label", label)
            if not isinstance(evidence, str):
                raise ValueError("invalid account_label")
            login = values.get("login", "")
            resolved = resolve_history_label(evidence, stamp, login=login if isinstance(login, str) else "")
            account_label = resolved.label if isinstance(resolved, ResolvedHistoryLabel) else "home account unresolved"
            wire = LegacyRoleChange(at=stamp, role="unit", label=label)
            history.append(UnitRoleAssignment(_iso_time(wire["at"], "role time"), note_file.canonical_label(account_label)))
        except (ValueError, TypeError) as error:
            raise AccountsError(f"accounts: {path}:{index}: invalid role change: {error}") from error
    return sorted(history, key=lambda assignment: assignment.at)


# Fixed account roles ended when account selection moved to available room.
UNIT_ROLE_ENDED_AT = datetime(2026, 10, 13, tzinfo=timezone.utc)


def _historical_roles(
    label: str, at: datetime, history: list[UnitRoleAssignment],
) -> tuple[agent_accounts.ClaudeRole, ...]:
    if at >= UNIT_ROLE_ENDED_AT:
        return ()
    home = resolve_history_label("default", at.isoformat())
    default_label = home.label if isinstance(home, ResolvedHistoryLabel) else ""
    unit_label = default_label
    for assignment in history:
        if assignment.at > at:
            break
        unit_label = assignment.label
    roles: list[agent_accounts.ClaudeRole] = []
    if label == default_label:
        roles.append("showrunners")
    if label == unit_label:
        roles.append("unit directors")
    return tuple(roles)


def burn(since: datetime, until: datetime) -> list[AccountRoleBurn]:
    """Spend per observed day, split at refills, window edges, and role changes.

    Deltas between observations are spread uniformly within their interval.
    A rise in remaining allowance starts a new span: no spend or observed time
    is inferred across that refill. One observation alone gives no rate.
    """
    if since.tzinfo is None or until.tzinfo is None or until <= since:
        raise AccountsError("accounts: burn requires an increasing, timezone-aware window")
    history = _unit_role_history()
    totals: dict[tuple[str, tuple[agent_accounts.ClaudeRole, ...]], tuple[float, float]] = {}
    for label, observations in _quota_observations().items():
        for before, after in zip(observations, observations[1:]):
            start, end = max(before.at, since), min(after.at, until)
            if start >= end or after.remaining > before.remaining:
                continue
            seconds = (after.at - before.at).total_seconds()
            rate = (before.remaining - after.remaining) / seconds
            boundaries = [start, *(assignment.at for assignment in history if start < assignment.at < end), end]
            if start < UNIT_ROLE_ENDED_AT < end:
                boundaries.append(UNIT_ROLE_ENDED_AT)
            boundaries.sort()
            for left, right in zip(boundaries, boundaries[1:]):
                span = (right - left).total_seconds()
                if span <= 0:
                    continue
                roles = _historical_roles(label, left, history)
                key = (label, roles)
                points, observed_seconds = totals.get(key, (0.0, 0.0))
                totals[key] = (points + rate * span, observed_seconds + span)
    return [
        AccountRoleBurn(label, roles, points, seconds / 86400)
        for (label, roles), (points, seconds) in sorted(totals.items())
    ]


def _claude_login_command(directory: Path) -> str:
    """Reach this home directly without a shell alias or an inherited token."""
    return f"env -u CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CONFIG_DIR={shlex.quote(str(directory))} claude"


def _write_role(role: str, label: str, *, why: str = "by hand",
                cause: Literal["by hand", "refusal", "auto", "credits off"] = "by hand") -> None:
    _validate_role(role)
    if role != "workers":
        raise AccountsError(UNIT_ROLE_GONE)
    write_role_map(RoleMapChange("workers", note_file.canonical_label(label), why,
                               datetime.now(timezone.utc).isoformat(), cause=cause))


def set_role(role: str, label: str) -> None:
    """Atomically select a readable account and preserve its note identity."""
    label = note_file.canonical_label(label)
    _validate_role(role)
    refuse_default(label)
    if role == "workers":
        if not role_map.is_role_map_host():
            _write_role(role, numbered_account_label(label, "codex").label)
            return
        target = check_codex_target(label, accounts_home() / ".codex", repair=False)
        _ = _write_role(role, target.label if _label_is(target.label, "codex") else label)
        return
    raise AccountsError(UNIT_ROLE_GONE)


@dataclass(frozen=True)
class MoveRefused:
    reason: str
    quota_summary: str = field(default="", compare=False)
    quota: bool = field(default=False, compare=False, repr=False)


class MoveTargetNoteReadFailed(MoveRefused):
    """The account note could not be read during the move check."""


@dataclass(frozen=True)
class SessionMoveRefused:
    session_id: str
    reason: str
    returncode: int = 1
    failure_kind: moves.MoveFailureKind = field(default=moves.MoveFailureKind.OTHER, kw_only=True, compare=False)
    # The old session of a worker after a start that failed: its account, or stopped if it does not run.
    # An unconfirmed move, or a move with nothing to move, is also stopped if the worker is paused or exited.
    runs_on: str = field(default="", kw_only=True, compare=False)
    stopped: bool = field(default=False, kw_only=True, compare=False)


class UnconfirmedMove(StrEnum):
    """The worker has the target account, and a repeat of the move confirms its last step."""

    CONTINUATION = "continuation unconfirmed"
    COMPLETION = "move completion unconfirmed"


@dataclass(frozen=True)
class IdleWorkerPaneClose:
    """An idle worker can keep its conversation without a pane."""

    source: str = ""


class IdleWorkerAccount(Enum):
    """What a move does for a worker that has no task."""

    SAVE = "save the selected account for its next task"
    LEAVE = "leave the worker unchanged"


@dataclass(frozen=True)
class KeepWorkerStopped:
    """A paused or exited worker keeps its task and its session. Its next resume uses the target account."""

    source: str
    live: bool


@dataclass(frozen=True)
class SessionIdlePaneClosed:
    session_id: str


SessionMoveOutcome = (stop_results.ClaudeUp | stop_results.MoveHandedOff | stop_results.ResumePending | moves.MoveWaitingForRow
                      | SessionMoveRefused | SessionIdlePaneClosed | stop_results.WorkerKeptStopped)


class WorkerResumePreview(Protocol):
    """The source account and pane reason for a worker that can resume."""

    @property
    def source(self) -> str: ...

    @property
    def kept_open_reason(self) -> str: ...

    @property
    def detached_context(self) -> str: ...


@dataclass(frozen=True)
class WorkerMoveSelection:
    selected: tuple[staff.StaffRow, ...]
    empty: tuple[staff.StaffRow, ...]
    # The primary run of each worker that the selection read. A preview uses it again.
    runs: Mapping[staff.StaffId, Path] = field(default_factory=lambda: {}, compare=False)


class PaneMoves(Protocol):
    def select_workers(self, rows: tuple[staff.StaffRow, ...], record: staff.StaffSnapshot) -> WorkerMoveSelection: ...

    def move_worker(self, row: staff.StaffRow, record: staff.StaffSnapshot, target: str,
                    why: str, run: Path, *, operation: str = "", restart: bool = False,
                    intent: moves.ExplicitMoveTarget = moves.ExplicitMoveTarget.REQUESTED_ACCOUNT,
                    idle_account: IdleWorkerAccount = IdleWorkerAccount.SAVE) -> SessionMoveOutcome: ...

    def run_for_worker(self, row: staff.StaffRow, record: staff.StaffSnapshot) -> Path: ...

    def preview_worker(self, row: staff.StaffRow, record: staff.StaffSnapshot, target: str,
                       why: str, run: Path, *, restart: bool = False,
                       idle_account: IdleWorkerAccount = IdleWorkerAccount.LEAVE
                       ) -> WorkerResumePreview | IdleWorkerPaneClose | KeepWorkerStopped | SessionMoveRefused | stop_results.ClaudeUp: ...


class AccountWorkerActivity(Protocol):
    @property
    def row(self) -> staff.StaffRow: ...


class AccountOpenWorkerActivity(AccountWorkerActivity, Protocol):
    @property
    def pane(self) -> str: ...

    @property
    def status(self) -> str: ...


class AccountPaneReader(Protocol):
    OpenWorker: type[AccountOpenWorkerActivity]

    def observe_parents(self, parents: Sequence[staff.StaffRow], record: staff.StaffSnapshot
                        ) -> dict[staff.StaffId, list[AccountWorkerActivity]]: ...

    def worker_state(self, observed: AccountWorkerActivity) -> Literal["idle", "busy", "unknown"]: ...

    def kept_settings(self, settings: models_registry.LaunchSettings,
                      arguments: Sequence[str]) -> models_registry.LaunchSettings: ...


class SessionBatchMove(Protocol):
    def __call__(self, sessions: list[str], target: str, *, why: str, cause: moves.MoveCause,
                 source_accounts: Mapping[str, str],
                 intent: moves.FollowGroupAccount | moves.ExplicitMoveTarget =
                 moves.ExplicitMoveTarget.REQUESTED_ACCOUNT,
                 staff_members: Collection[staff.StaffId] = (),
                 user_command: bool = False,
                 refused_members: Mapping[str, str] = ...,
                 initiator: moves.MoveInitiator = moves.MoveInitiator.HAND,
                 operation: str = "",
                 restart: bool = False,
                 ) -> list[stop_results.MoveResult]: ...


def move_profile_account(row: staff.StaffRow, record: staff.StaffSnapshot, target: str, operation: str,
                         source: str, *, idle_account: IdleWorkerAccount = IdleWorkerAccount.SAVE) -> SessionMoveOutcome:
    """Move one selected member through the existing hand move."""
    from scripts.production import development_roles

    account = note_file.parse_account_label(target)
    if not isinstance(account, note_file.NumberedAccountLabel):
        return SessionMoveRefused(row.id, f"{target}: expected a numbered account")
    if development_roles.is_test_kind(row.kind):
        try:
            group = role_map.member_account_role(moves.member_group(row), account.tool)
            _ = moves.test_member_account(group, requested=target)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return SessionMoveRefused(row.id, str(error))
    reason = "account move by hand"
    if base_kind(row.kind) == "worker":
        pane_moves = cast(PaneMoves, cast(object, import_module("scripts.accounts.pane_moves")))
        return pane_moves.move_worker(row, record, target, reason, pane_moves.run_for_worker(row, record), operation=operation,
                                      idle_account=idle_account)
    revision = ""
    previous = moves.FollowMemberGroup()
    if account.tool == "codex" and not development_roles.is_test_kind(row.kind):
        previous = moves.member_pin(row.id, "workers", test_member=False)
        revision = moves.member_move_revision("workers", member=row.id, test_member=False)
        if not revision or not moves.pin_member(row.id, "workers", target, test_member=False,
                                                action=moves.MemberPinAction.PROFILE, expected_revision=revision):
            return SessionMoveRefused(row.id, "the destination account changed")
    batch = cast(SessionBatchMove, import_module("scripts.agents.stop_resume").move_sessions)
    accepted = False
    try:
        result, = batch([row.id], target, why=reason, cause="by hand", source_accounts={row.id: source},
                        staff_members=(row.id,), user_command=True, operation=operation)
        if isinstance(result, (stop_results.ClaudeUp, stop_results.MoveHandedOff, stop_results.ResumePending, moves.MoveWaitingForRow)):
            accepted = True
            return result
    finally:
        if revision and not accepted:
            if isinstance(previous, note_file.NumberedAccountLabel):
                prior, action = previous.label, moves.MemberPinAction.ROLLBACK
            else:
                prior, action = target, moves.MemberPinAction.UNPIN
            _ = moves.pin_member(row.id, "workers", prior, test_member=False, expected_revision=revision, action=action)
    if isinstance(result, stop_results.SessionNotFound):
        return SessionMoveRefused(row.id, "no saved session was found")
    return SessionMoveRefused(row.id, result.reason)


def move_sessions(ids: tuple[str, ...], target: str, *, why: str, cause: moves.MoveCause = "by hand", live: Sequence[ListedSession] | None = None, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS,
                  intent: moves.FollowGroupAccount | moves.ExplicitMoveTarget =
                  moves.ExplicitMoveTarget.REQUESTED_ACCOUNT,
                  staff_members: tuple[staff.StaffRow, ...] = (), user_command: bool = False,
                  check_target: bool = True,
                  initiator: moves.MoveInitiator = moves.MoveInitiator.HAND,
                  restart: bool = False) -> tuple[SessionMoveOutcome, ...]:
    """Stop and resume each selected local owner through the shared move API.

    Only a user command sets user_command. It has priority over an automatic move.
    At move.stuck_seconds, both moves send SIGTERM to the confirmed holder, even if the job still makes progress.
    They send SIGKILL if the job still holds the row after the grace period.
    By the placeholder (x) default, a newer user command also wins over an older one.
    check_target is False for a session already on the target, which skips the quota check.
    With restart, a live session on the target account stops and resumes too.
    """
    preparation = moves.current_move_preparation.get() or moves.MovePreparation(time.monotonic())

    account_config = read_account_settings(account_config)
    if TYPE_CHECKING:
        from scripts.agents import inventory
    else:
        inventory = import_module("scripts.agents.inventory")

    selected = list(dict.fromkeys(ids))
    if not selected:
        return ()
    batch = cast(SessionBatchMove, import_module("scripts.agents.stop_resume").move_sessions)
    if initiator is not moves.MoveInitiator.HAND:
        batch = partial(batch, initiator=initiator)
    if restart:
        batch = partial(batch, restart=True)
    staff_ids = frozenset(row.id for row in staff_members)
    if isinstance(intent, moves.ExplicitMoveTarget) and check_target:
        checked = check_move_target(target, datetime.now(timezone.utc), account_config=account_config)
        if isinstance(checked, MoveRefused):
            with moves.use_move_preparation(preparation):
                _ = batch(selected, target, why=why, cause=cause, source_accounts={}, intent=intent,
                          staff_members=staff_ids, user_command=user_command,
                          refused_members=dict.fromkeys(selected, checked.reason))
            return tuple(SessionMoveRefused(identity, checked.reason) for identity in selected)
        target = checked.destination.label
    live = inventory.listing() if live is None else live
    refused: dict[str, SessionMoveRefused] = {}
    eligible: list[str] = []
    sources: dict[str, str] = {}
    conversations = {str(row.id): row.current_session for row in staff_members}
    for identity in selected:
        conversation = conversations.get(identity, identity)
        matches = [item for item in live if item.session_id == conversation]
        if len(matches) > 1:
            refused[identity] = SessionMoveRefused(identity, "session has several live processes")
        else:
            eligible.append(identity)
            if matches:
                sources[identity] = claude_config_label(matches[0].config_dir)
    outcomes: dict[str, SessionMoveOutcome] = dict(refused)
    with moves.use_move_preparation(preparation):
        if refused:
            results = batch(selected, target, why=why, cause=cause, source_accounts=sources, intent=intent,
                            staff_members=staff_ids, user_command=user_command,
                            refused_members={identity: result.reason for identity, result in refused.items()})
        elif staff_members:
            results = batch(eligible, target, why=why, cause=cause, source_accounts=sources,
                            intent=intent, staff_members=staff_ids, user_command=user_command)
        elif isinstance(intent, moves.FollowGroupAccount):
            results = batch(eligible, target, why=why, cause=cause, source_accounts=sources, intent=intent,
                            user_command=user_command)
        else:
            results = batch(eligible, target, why=why, cause=cause, source_accounts=sources, user_command=user_command)
    for identity, result in zip(selected if refused else eligible, results):
        if identity in refused:
            continue
        if isinstance(result, stop_results.SessionNotFound):
            if isinstance(intent, moves.FollowGroupAccount) or cause != "by hand" or restart:
                outcomes[identity] = SessionMoveRefused(identity, "no saved session was found")
            else:
                account_anomaly(f"{identity}: no saved session was found")
        elif isinstance(result, (stop_results.ClaudeUp, stop_results.MoveHandedOff, stop_results.ResumePending, moves.MoveWaitingForRow,
                                 stop_results.WorkerKeptStopped)):
            outcomes[identity] = result
        else:
            outcomes[identity] = SessionMoveRefused(identity, result.reason)
    return tuple(outcomes[identity] for identity in selected if identity in outcomes)


def move_result_line(result: SessionMoveOutcome) -> str:
    if isinstance(result, SessionIdlePaneClosed):
        return f"{result.session_id}: idle pane closed; the next assign starts it"
    if isinstance(result, stop_results.WorkerKeptStopped):
        return f"{result.session_id}: not started: {result.reason}"
    if isinstance(result, SessionMoveRefused):
        return f"{result.session_id}: not moved: {result.reason}"
    if isinstance(result, stop_results.ResumePending):
        return f"{result.session_id}: stopped, resume pending on {result.account}: {next(iter(result.reason.splitlines()), 'unknown error')}"
    if isinstance(result, moves.MoveInProgress):
        line = f"{result.session_id}: move to {result.account} already in progress"
        return f"{line}. Run again: {result.command}" if result.command else line
    if isinstance(result, moves.MoveWaitingForRow):
        line = f"{result.session_id}: move pending: {result.reason}"
        return f"{line}. Run again: {result.command}" if result.command else line
    if isinstance(result, stop_results.MoveHandedOff):
        return f"{result.session_id}: moving now"
    return stop_results.claude_up_line(result)


# A reason can start with one of these commands. A command keeps its small letters.
_COMMAND_NAMES = frozenset(("agents", "git", "herdr", "ssh"))
# An error text can start with the name of its command. The row does not show this prefix.
_COMMAND_PREFIX = re.compile(r"^(?:(?:accounts|next): )+")
# A first word with a digit, a colon or a different sign can be a name, for example codex1, alpha: or w1:p1.
# "anomaly:" and "unconfirmed:" are words, not names.
_PLAIN_FIRST_WORD = re.compile(r"[a-z]+(?=[ ,]|$)|(?:anomaly|unconfirmed)(?=:)")


def move_reason_sentence(reason: str) -> str:
    """Start the reason with a capital and end it with a period. A name such as codex1 keeps its first letter."""
    text = _COMMAND_PREFIX.sub("", reason.strip())
    first = _PLAIN_FIRST_WORD.match(text)
    if first is not None and first[0] not in _COMMAND_NAMES:
        text = text[0].upper() + text[1:]
    return text if not text or text.endswith((".", "?", "!", "…")) else f"{text}."


def move_result_short_reason(result: SessionMoveOutcome) -> str:
    """Tell the row of the session why its move waits. The line of the result also has the session ID and the command."""
    if isinstance(result, SessionMoveRefused):
        return move_reason_sentence(result.reason)
    if isinstance(result, stop_results.WorkerKeptStopped):
        # The next sentence names the command.
        return move_reason_sentence(result.reason.partition(". ")[0])
    if isinstance(result, stop_results.ResumePending):
        return f"The session stopped and waits to start on {result.account}."
    if isinstance(result, moves.MoveInProgress):
        return f"A move to {result.account} already runs."
    if isinstance(result, moves.MoveWaitingForRow):
        return "Another operation uses this session now."
    if isinstance(result, stop_results.MoveHandedOff):
        return "The move runs now."
    if isinstance(result, SessionIdlePaneClosed):
        return "The next task starts the session."
    return f"The session runs on {result.account}."


@dataclass(frozen=True)
class MoveStarted:
    session_id: str
    target: str
    stdout: str
    stderr: str
    returncode: int


@dataclass(frozen=True)
class MoveStartFailed:
    session_id: str
    target: str
    stdout: str
    stderr: str
    returncode: int


@dataclass(frozen=True)
class GroupMoveStartFailed:
    session_ids: tuple[str, ...]
    target: str
    stdout: str
    stderr: str
    returncode: int
    outcomes: tuple[SessionMoveOutcome, ...] = field(default=(), kw_only=True)


@dataclass(frozen=True)
class GroupMoveDryRun:
    session_ids: tuple[str, ...]
    lines: tuple[str, ...]


@dataclass(frozen=True)
class GroupMoveStarted:
    session_ids: tuple[str, ...]
    target: str
    stdout: str
    stderr: str
    returncode: int
    outcomes: tuple[SessionMoveOutcome, ...] = field(default=(), kw_only=True)


@dataclass(frozen=True)
class FollowWorkersRole:
    """Move Codex workers to the current workers role."""


@dataclass(frozen=True)
class FixedClaudeWorkersTarget:
    """Move Claude workers to this account without reading the workers role."""

    label: str


def select_claude_workers_account(account: str, why: str, *, clear_pins: bool) -> None:
    """Serialize a role Save with command moves. The page restarts workers after this lock closes."""
    with _worker_moves_run():
        _write_claude_workers_account(account, why, clear_pins=clear_pins)


def _write_claude_workers_account(account: str, why: str, *, clear_pins: bool) -> None:
    """The caller holds the run lock. Save the route before clearing any pins."""
    role_map.write_role_map(role_map.WorkersClaudeRouteChange(
        role_map.claude_workers_route(account), why, datetime.now(timezone.utc).isoformat()))
    if clear_pins:
        moves.clear_claude_worker_pins()


def move_workers(target: str, *, dry_run: bool = False, why: str = "by hand",
                 follow_role: bool = False, cause: moves.MoveCause = "by hand", user_command: bool = False,
                 account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS
                 ) -> GroupMoveStarted | GroupMoveStartFailed | GroupMoveDryRun | MoveRefused:
    """Follow the Codex workers role or move Claude workers to the requested account."""
    target = note_file.canonical_label(target)
    if not follow_role or dry_run:
        if _label_is(target, "codex"):
            if role := _workers_role_refusal(target):
                return role
            _ = _codex_move_target(target)
        else:
            checked = check_move_target(target, datetime.now(timezone.utc), repair=False, account_config=account_config)
            if isinstance(checked, MoveRefused):
                return checked
    if not dry_run:
        destination = FollowWorkersRole() if _label_is(target, "codex") else FixedClaudeWorkersTarget(target)
        return _run_worker_moves(destination, why, target=target, cause=cause, user_command=user_command)
    return _preview_worker_moves(target, why)


@settings_report_scope()
def restart_workers(restart: Mapping[staff.StaffId, str], target: str, *, why: str) -> dict[staff.StaffId, SessionMoveOutcome]:
    """Move these sessions to the target account. No other session moves.

    A worker with an operation starts again with its role settings, on the same account too.
    A repeat with the same operation continues that restart.
    """
    from scripts.production import staff

    pane_moves = cast(PaneMoves, cast(object, import_module("scripts.accounts.pane_moves")))
    record = staff.local_snapshot()
    rows = [row for row in record.rows if row.id in restart]

    def move(row: staff.StaffRow) -> SessionMoveOutcome:
        try:
            return _move_worker_row(pane_moves, row, record, target, why, cause="by hand", user_command=True,
                                    restart=restart[row.id], intent=moves.ExplicitMoveTarget.GROUP_ACCOUNT)
        except Exception as error:
            return SessionMoveRefused(row.id, " ".join(str(error).splitlines()) or type(error).__name__)

    workers = [row for row in rows if row.kind == "worker"]
    sessions = [row for row in rows if row.kind != "worker"]
    with _worker_moves_run():
        outcomes = move_in_parallel(workers, move)
        # Session moves use the caller's lock and reporting context.
        outcomes += [move(row) for row in sessions]
    return dict(zip((row.id for row in (*workers, *sessions)), outcomes, strict=True))


def move_in_parallel[Outcome](workers: list[staff.StaffRow], move: Callable[[staff.StaffRow], Outcome]) -> list[Outcome]:
    if len(workers) < 2:
        return [move(row) for row in workers]
    with ThreadPoolExecutor(max_workers=conf.read("shutdown").whole("restart.start_parallel")) as pool:
        jobs = [pool.submit(copy_context().run, move, row) for row in workers]
        return [job.result() for job in jobs]


def _workers_move_rows(record: staff.StaffSnapshot, family: str) -> tuple[staff.StaffRow, ...]:
    """Select workers and the Codex sessions that share their account."""
    from scripts.production import session_staff, staff

    def worker_matches(row: staff.StaffRow) -> bool:
        owner = staff.resolve_owner(record, row.id)
        if isinstance(owner, staff.OwnerFenced):
            # A switch ended the old session, so the worker is in the group of each program until its move ends the switch.
            return moves.has_open_family_switch(row.id)
        if isinstance(owner, (staff.StaffOwner, staff.OwnerStopped)):
            return (owner.owner if isinstance(owner, staff.OwnerStopped) else owner).family == family
        return isinstance(owner, staff.LegacyOwner) and (
            not row.current_session or session_staff.worker_family(record, row.id) == family)

    sessions: set[staff.StaffId] = set()
    if family == "codex":
        directors = staff.active(record, "showrunner") + staff.active(record, "unit")
        sessions.update(row.id for row in _eligible_session_rows(record, directors, family))
        sessions.update(row.id for row in eligible_producers(record, family))
    return tuple(row for row in record.rows
                 if (row.kind == "worker" and worker_matches(row)) or row.id in sessions)


@settings_report_scope()
def _preview_worker_moves(target: str, why: str) -> GroupMoveDryRun:
    """Preview workers after the caller checks the destination."""
    from scripts.production import staff
    pane_moves = cast(PaneMoves, cast(object, import_module("scripts.accounts.pane_moves")))
    record = staff.local_snapshot()
    family = "codex" if _label_is(target, "codex") else "claude"
    rows = _workers_move_rows(record, family)
    identities = tuple(str(row.id) for row in rows)

    lines: list[str] = []
    selection = pane_moves.select_workers(rows, record)
    nothing = len(selection.empty)
    for row in selection.selected:
        if preview := _worker_move_preview(pane_moves, row, record, target, why):
            lines.append(f"{row.name} ({row.id}): {preview}")
        else:
            nothing += 1
    if nothing:
        next_task = f" now; their next task starts on {target}" if family == "claude" else ""
        lines.append(f"{nothing} workers: nothing to move{next_task}")
    return GroupMoveDryRun(identities, tuple(lines))


def _worker_move_preview(pane_moves: PaneMoves, row: staff.StaffRow, record: staff.StaffSnapshot, target: str, why: str) -> str:
    """Describe the move of one row. The text is empty when there is nothing to move."""
    from scripts.production import staff

    if base_kind(row.kind) != "worker":
        return f"would stop and resume the same conversation on {target}"
    if moves.has_open_family_switch(row.id):
        if staff.is_paused_or_exited(row):
            return f"would not start; its switch between Claude and Codex stays open; `agents resume {row.id}` starts it"
        return f"would end its open switch between Claude and Codex, then move to {target}"
    try:
        run = pane_moves.run_for_worker(row, record)
        decision = pane_moves.preview_worker(row, record, target, why, run)
    except (OSError, ValueError, AccountsError, staff.StaffRefused, herdr_types.HerdrFailure) as error:
        decision = SessionMoveRefused(row.id, str(error).replace("\n", " "))
    if isinstance(decision, stop_results.ClaudeUp) or isinstance(decision, SessionMoveRefused) and decision.returncode == 0:
        return ""
    if isinstance(decision, IdleWorkerPaneClose):
        return f"would close its idle pane; the next assign starts it on {target}"
    if isinstance(decision, KeepWorkerStopped):
        stays = "would stop its session and keep it stopped" if decision.live else "would stay stopped"
        return f"{stays}; `agents resume {row.id}` starts it on {target}"
    if isinstance(decision, SessionMoveRefused):
        return f"not moved: {decision.reason}"
    preview = f"would stop and resume the same conversation on {target} in its worker pane"
    if decision.detached_context:
        preview += "; " + decision.detached_context.replace("\n", " ")
    return f"kept open: {decision.kept_open_reason}; {preview}" if decision.kept_open_reason else preview


def workers_to_restart(record: staff.StaffSnapshot, target: str, restart: frozenset[staff.StaffId], *,
                       same_account: bool = False) -> tuple[staff.StaffRow, ...]:
    """Select the sessions that stop and resume when these workers restart and all workers use the target.

    With the same account, only the workers that restart are checked."""
    from scripts.herdr import herdr
    from scripts.production import staff

    pane_moves = cast(PaneMoves, cast(object, import_module("scripts.accounts.pane_moves")))
    family = "codex" if _label_is(target, "codex") else "claude"

    def resumes(row: staff.StaffRow, runs: Mapping[staff.StaffId, Path]) -> bool:
        if base_kind(row.kind) != "worker":
            return isinstance(row.home, staff.SessionHome) and codex_home_label(row.home.path) != target
        try:
            run = runs[row.id] if row.id in runs else pane_moves.run_for_worker(row, record)
            decision = pane_moves.preview_worker(row, record, target, "", run, restart=row.id in restart)
        except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure):
            return False
        return not isinstance(decision, (IdleWorkerPaneClose, KeepWorkerStopped, SessionMoveRefused, stop_results.ClaudeUp))

    # One pane, process and run read serves every worker. The Accounts page waits for this answer.
    with herdr.observation_snapshot(), herdr.share_codex_scan(), models_registry.share_resolver_results():
        rows = tuple(row for row in _workers_move_rows(record, family) if not same_account or row.id in restart)
        selection = pane_moves.select_workers(rows, record)
        return tuple(row for row in selection.selected if resumes(row, selection.runs))


def _move_worker_row(pane_moves: PaneMoves, row: staff.StaffRow, record: staff.StaffSnapshot,
                     target: str, why: str, *, cause: moves.MoveCause, user_command: bool,
                     restart: str = "", intent: moves.ExplicitMoveTarget = moves.ExplicitMoveTarget.REQUESTED_ACCOUNT
                     ) -> SessionMoveOutcome:
    from scripts.production import staff

    try:
        kind = base_kind(row.kind)
        if kind != "worker":
            if (kind == "producer" and not user_command
                    and isinstance(owner := staff.resolve_owner(record, row.id), staff.StaffOwner)
                    and not _producer_recovery_keeps_family(owner)):
                return SessionMoveRefused(row.id, "a family change requires an operator", 0)
            batch = cast(SessionBatchMove, import_module("scripts.agents.stop_resume").move_sessions)
            outcomes = batch([str(row.current_session)], target, why=why, cause=cause, source_accounts={},
                             intent=moves.ExplicitMoveTarget.GROUP_ACCOUNT, user_command=user_command)
            if not outcomes:
                return SessionMoveRefused(row.current_session, "the session is outside the live group", 0)
            result, = outcomes
            if isinstance(result, stop_results.SessionNotFound):
                return SessionMoveRefused(row.current_session, "no saved session was found")
            if isinstance(result, (stop_results.ClaudeUp, stop_results.MoveHandedOff, stop_results.ResumePending, moves.MoveWaitingForRow)):
                return result
            return SessionMoveRefused(row.current_session, result.reason)
        run = pane_moves.run_for_worker(row, record)
        return pane_moves.move_worker(row, record, target, why, run, operation=restart, restart=bool(restart), intent=intent)
    except (OSError, ValueError, AccountsError, staff.StaffRefused, herdr_types.HerdrFailure) as error:
        return SessionMoveRefused(row.id, str(error).replace("\n", " "))


def _current_workers_target() -> str:
    """Read the authority without reusing the command's earlier observation."""
    return Context().run(read_role_map).workers


def _workers_role_refusal(target: str) -> MoveRefused | None:
    selected = _current_workers_target()
    return None if target == selected else MoveRefused(
        f"workers role is {selected}; run accounts.py swap workers {target} to select it")


def _resolve_worker_move_target(destination: FollowWorkersRole | FixedClaudeWorkersTarget) -> str:
    return _current_workers_target() if isinstance(destination, FollowWorkersRole) else destination.label


@dataclass(frozen=True)
class TargetCanWork:
    """The target account can take workers."""


@dataclass(frozen=True)
class CreditsOffTarget:
    """The target may not spend credits and has no included usage left."""

    reason: str


def _codex_target_credit_block(label: str, now: datetime) -> TargetCanWork | CreditsOffTarget:
    """A worker move never sends work to an account that may not spend credits and has no included usage."""
    if not isinstance(agent_accounts.codex_credits_setting(label), agent_accounts.CreditsOff):
        return TargetCanWork()
    try:
        login = _codex_home_login(_codex_account_home(label))
    except AccountsError:
        return TargetCanWork()
    reading = refusals.stored_reading("codex", login, now) if login else NoReading()
    if not isinstance(reading, (FreshReading, StaleReading)) or not isinstance(reading.weekly, ReadingWindow):
        return TargetCanWork()
    if _codex_reading_can_work(FreshReading(reading.weekly, reading.five_hour, "0"), now, agent_accounts.CreditsOff()):
        return TargetCanWork()
    return CreditsOffTarget(f"{label}: it may not spend credits and its included usage is gone; the worker stays")


def _worker_account(row: staff.StaffRow) -> str:
    """Name the account in the staff row. An empty name means that the row has no account folder."""
    from scripts.production import staff

    if not isinstance(row.home, staff.SessionHome):
        return ""
    label = codex_home_label if isinstance(staff.backend(row), staff.CodexBackend) else claude_config_label
    return label(row.home.path)


def refused_move_state(refused: SessionMoveRefused, target: str, started: datetime) -> moves.MemberMoved | moves.MemberMoveFailed:
    """Give the state of a worker whose move ended with a refusal. The move can still have saved the target account."""
    ended = datetime.now(timezone.utc)
    elapsed = max(timedelta(), ended - started)
    destination = moves.move_destination(target)
    if refused.reason in tuple(UnconfirmedMove):
        stopped_state = moves.worker_hold_state(refused.session_id) if refused.stopped else ""
        return moves.MemberMoved(ended, elapsed, target=destination, kept_stopped=refused.stopped, stopped_state=stopped_state)
    kind, reason = refused.failure_kind, moves.move_failure_reason(refused.reason)
    if refused.runs_on:
        return moves.MemberRetainedOnAccount(ended, elapsed, reason, destination, failure_kind=kind, account=refused.runs_on)
    return moves.MemberMoveFailed(ended, elapsed, reason, destination, stopped=refused.stopped, failure_kind=kind)


def worker_stopped_state(result: stop_results.WorkerKeptStopped) -> str:
    if isinstance(result.saved_account, stop_results.NoWorkToStart):
        return "no task"
    return moves.worker_hold_state(result.session_id)


def worker_needs_move_row(reference: str, target: str, result: stop_results.WorkerKeptStopped) -> bool:
    """Keep a live failure or a success that no older row records."""
    if isinstance(result.saved_account, stop_results.NoAccountSaved):
        return isinstance(result.running_account, str)
    settled = moves.settle_worker_move(reference, target, result)
    return not settled and isinstance(result.running_account, str)


def retry_without_start_state(outcome: stop_results.WorkerKeptStopped | SessionIdlePaneClosed | SessionMoveRefused, target: str,
                              started: datetime) -> moves.MemberAlreadyOnTarget | moves.MemberMoveFailed:
    """Give the state of a retry that started nothing. It replaces the failed row of the first move."""
    ended = datetime.now(timezone.utc)
    elapsed = max(timedelta(), ended - started)
    match outcome:
        case stop_results.WorkerKeptStopped(running_account=str(account), reason=reason):
            unsaved = isinstance(outcome.saved_account, stop_results.NoAccountSaved)
            if not unsaved and account == target:
                return moves.MemberAlreadyOnTarget(ended, elapsed, target)
            return moves.MemberRetainedOnAccount(ended, elapsed, moves.move_failure_reason(reason),
                                                 moves.move_destination(target), account=account, account_unsaved=unsaved)
        case (stop_results.WorkerKeptStopped(saved_account=stop_results.NoAccountSaved(), reason=reason)
              | SessionMoveRefused(stopped=True, reason=reason)):
            return moves.MemberMoveFailed(ended, elapsed, moves.move_failure_reason(reason), moves.move_destination(target),
                                          account_unsaved=True)
        case stop_results.WorkerKeptStopped(running_account=stop_results.WorkerSessionState.UNKNOWN, reason=reason):
            return moves.MemberMoveFailed(ended, elapsed, moves.move_failure_reason(reason), moves.move_destination(target))
        case stop_results.WorkerKeptStopped() | SessionIdlePaneClosed() | SessionMoveRefused():
            # The worker is paused or exited, or it has no work. Its next resume or assign starts it, so the failed row
            # needs no more attention.
            state = worker_stopped_state(outcome) if isinstance(outcome, stop_results.WorkerKeptStopped) else "no task"
            return moves.MemberAlreadyOnTarget(ended, elapsed, target, kept_stopped=True, stopped_state=state)


def _worker_move_state(row: staff.StaffRow, outcome: SessionMoveOutcome, target: str,
                       started: datetime) -> moves.MoveMemberState | None:
    """Give the state for the Moves window. None means that the worker had nothing to move.

    The row is from before the move. An open change that ends on the target can move the worker before the last step.
    """
    ended = datetime.now(timezone.utc)
    elapsed = max(timedelta(), ended - started)
    destination = moves.move_destination(target)
    kind = moves.MoveFailureKind.OTHER
    match outcome:
        case stop_results.ClaudeUp():
            if (outcome.start_state is stop_results.ClaudeStartState.ALREADY_RUNNING
                    and _worker_account(row) in ("", outcome.account)):
                return moves.MemberAlreadyOnTarget(ended, elapsed, outcome.account)
            return moves.MemberMoved(ended, elapsed, target=moves.move_destination(outcome.account))
        case SessionIdlePaneClosed() | stop_results.WorkerKeptStopped() | SessionMoveRefused(returncode=0):
            return None
        case SessionMoveRefused():
            return refused_move_state(outcome, target, started)
        case moves.MoveWaitingForRow():
            kind = moves.MoveFailureKind.ROW_HELD
        case _:
            pass
    return moves.MemberMoveFailed(ended, elapsed, moves.move_failure_reason(move_result_line(outcome)), destination,
                                  failure_kind=kind)


class _WorkerMoveProgress:
    """Save the state of each worker in a move for the Moves window."""

    def __init__(self, record: staff.StaffSnapshot, target: str, why: str, cause: moves.MoveCause, *,
                 retry_of: str = "", scope: moves.MoveScope = moves.MoveScope.GROUP) -> None:
        from scripts.production import staff

        initiator: moves.HandMoveSession | moves.MoveInitiator = moves.MoveInitiator.HAND
        if retry_of or why == moves.WORKERS_MOVE_BY_CONSOLE:
            initiator = moves.MoveInitiator.CONSOLE
        elif cause != "by hand" or why.startswith(moves.WORKERS_MOVE_BY_QUEUE):
            initiator = moves.MoveInitiator.AUTOMATIC
        elif caller := staff.caller_identity():
            row = record.by_current_session(caller)
            initiator = moves.HandMoveSession(record.qualified_name(row) if row is not None else "unnamed")
        now = datetime.now(timezone.utc)
        self._lock: Lock = Lock()
        self._saved: bool = False
        self._tracked: moves.TrackedMove = moves.TrackedMove(moves.MoveProgress(
            uuid4().hex, "workers", moves.move_destination(target), moves.move_display_reason(cause, why), initiator, now, (),
            cause=cause, retry_of=retry_of, scope=scope), moves.own_claim_owner(), now)

    def queue(self, rows: Sequence[staff.StaffRow], record: staff.StaffSnapshot) -> None:
        """Add the workers that wait for their move."""
        with self._lock:
            members = {row.member.reference: row for row in self._tracked.progress.members}
            for row in rows:
                queued = moves.MoveMemberProgress(moves.MoveMember(row.id, record.qualified_name(row)), moves.MoveQueued(),
                                                  moves.MoveMemberKind.STAFF)
                members[row.id] = replace(members.get(row.id, queued), state=queued.state)
            self._save(tuple(members.values()), self._tracked.progress.target)

    def start(self, row: staff.StaffRow, target: str) -> None:
        destination = moves.move_destination(target)
        self._set(row, moves.MemberMoving(datetime.now(timezone.utc), destination), destination)

    def finish(self, row: staff.StaffRow, target: str, outcome: SessionMoveOutcome) -> None:
        member = next((item for item in self._tracked.progress.members if item.member.reference == row.id), None)
        if member is not None:
            started = member.state.started if isinstance(member.state, moves.MemberMoving) else self._tracked.progress.started
            state = _worker_move_state(row, outcome, target, started)
            if state is None and isinstance(outcome, (stop_results.WorkerKeptStopped, SessionIdlePaneClosed, SessionMoveRefused)):
                if self._tracked.progress.retry_of or (isinstance(outcome, stop_results.WorkerKeptStopped)
                                                      and worker_needs_move_row(row.id, target, outcome)):
                    state = retry_without_start_state(outcome, target, started)
            self._set(row, state, moves.move_destination(target))

    def end(self) -> None:
        """Close the record. A move that found nothing to move leaves no record."""
        with self._lock:
            progress = self._tracked.progress
            if not self._saved:
                return
            try:
                if progress.members:
                    ended = replace(self._tracked, updated=datetime.now(timezone.utc))
                    moves.finish_move_progress(replace(ended, progress=moves.ended_move_progress(ended)) if progress.active else ended)
                else:
                    moves.remove_move_progress(progress.batch_id)
            except (OSError, ValueError, RecursionError) as error:
                self._report(error)

    def _set(self, row: staff.StaffRow, state: moves.MoveMemberState | None, target: moves.MoveDestination) -> None:
        with self._lock:
            members: list[moves.MoveMemberProgress] = []
            for item in self._tracked.progress.members:
                if item.member.reference != row.id:
                    members.append(item)
                elif state is not None:
                    members.append(replace(item, state=state))
            self._save(tuple(members), target)

    def _save(self, members: tuple[moves.MoveMemberProgress, ...], target: moves.MoveDestination) -> None:
        self._tracked = replace(self._tracked, updated=datetime.now(timezone.utc),
                                progress=replace(self._tracked.progress, members=members, target=target))
        if not members and not self._saved:
            return
        try:
            if members:
                moves.write_move_progress(self._tracked)
            else:
                # No reader accepts a record without members.
                moves.remove_move_progress(self._tracked.progress.batch_id)
            self._saved = bool(members)
        except (OSError, ValueError, RecursionError) as error:
            self._report(error)

    @staticmethod
    def _report(error: Exception) -> None:
        print(f"accounts: could not write move progress ({type(error).__name__})", file=sys.stderr)


def raised_worker_move(member: staff.StaffId, error: Exception) -> SessionMoveRefused:
    return SessionMoveRefused(member, " ".join(str(error).splitlines()) or type(error).__name__)


@settings_report_scope()
def _run_worker_moves(destination: FollowWorkersRole | FixedClaudeWorkersTarget, why: str, *, target: str,
                      cause: moves.MoveCause, user_command: bool) -> GroupMoveStarted | GroupMoveStartFailed:
    from scripts.production import staff

    pane_moves = cast(PaneMoves, cast(object, import_module("scripts.accounts.pane_moves")))
    results: dict[staff.StaffId, SessionMoveOutcome] = {}
    attempted: dict[staff.StaffId, str] = {}
    family = "codex" if isinstance(destination, FollowWorkersRole) else "claude"
    with _worker_moves_run(), ExitStack() as record_end:
        if isinstance(destination, FixedClaudeWorkersTarget):
            _write_claude_workers_account(destination.label, why, clear_pins=True)
        else:
            with _workers_move_lock("schedule"):
                if isinstance(_read_pending_worker_moves(), NoPendingWorkerMoves):
                    _queue_worker_moves(_resolve_worker_move_target(destination))
        record = staff.local_snapshot()
        selection = pane_moves.select_workers(_workers_move_rows(record, family), record)
        pending_rows = list(selection.selected)
        # A Codex session in this group has the record of its own session move.
        progress = _WorkerMoveProgress(record, target, why, cause)
        _ = record_end.callback(progress.end)
        while True:
            progress.queue([row for row in pending_rows if row.kind == "worker"], record)
            for row in selection.empty:
                if row.id not in attempted:
                    results[row.id] = SessionMoveRefused(row.id, "nothing to move", 0)

            deadline = worker_lifecycle.effective_deadline()
            progress_lock = Lock()
            output = worker_lifecycle.stop_progress.get() or sys.stdout

            class MoveProgress(io.StringIO):
                """Send each stop notice as soon as the worker flushes it."""

                @override
                def flush(self) -> None:
                    if lines := self.getvalue():
                        with progress_lock:
                            print(lines, end="", file=output, flush=True)
                        _ = self.seek(0)
                        _ = self.truncate()

            def attempt(row: staff.StaffRow) -> tuple[str, SessionMoveOutcome]:
                destination_label = target
                try:
                    with operation_deadline.within(deadline), worker_lifecycle.show_stop_progress(MoveProgress()):
                        destination_label = _resolve_worker_move_target(destination)
                        progress.start(row, destination_label)
                        if family == "codex":
                            block = _codex_target_credit_block(destination_label, datetime.now(timezone.utc))
                            if isinstance(block, CreditsOffTarget):
                                return destination_label, SessionMoveRefused(
                                    row.id, block.reason, failure_kind=moves.MoveFailureKind.NO_USAGE)
                        return destination_label, _move_worker_row(
                            pane_moves, row, record, destination_label, why, cause=cause, user_command=user_command,
                            intent=moves.ExplicitMoveTarget.GROUP_ACCOUNT)
                except Exception as error:
                    return destination_label, raised_worker_move(row.id, error)

            def move(row: staff.StaffRow) -> tuple[str, SessionMoveOutcome]:
                destination_label, outcome = attempt(row)
                progress.finish(row, destination_label, outcome)
                return destination_label, outcome

            # Session moves and test roles use the caller's lock and reporting context.
            workers = [row for row in pending_rows if row.kind == "worker"]
            if len(workers) > 1:
                for row, (destination_label, outcome) in zip(workers, move_in_parallel(workers, move), strict=True):
                    attempted[row.id], results[row.id] = destination_label, outcome
                pending_rows = [row for row in pending_rows if row.kind != "worker"]
            for row in pending_rows:
                attempted[row.id], results[row.id] = move(row)
            with _workers_move_lock("schedule") if isinstance(destination, FollowWorkersRole) else nullcontext():
                target = _resolve_worker_move_target(destination)
                record = staff.local_snapshot()
                selection = pane_moves.select_workers(_workers_move_rows(record, family), record)
                pending_rows = [row for row in selection.selected if attempted.get(row.id) != target]
                if pending_rows or any(row.id not in results for row in selection.empty):
                    continue
                if isinstance(destination, FollowWorkersRole):
                    pending = _read_pending_worker_moves()
                    if isinstance(pending, PendingWorkerMoves):
                        _complete_worker_move_requests(pending.requests, target,
                                                       _codex_target_credit_block(target, datetime.now(timezone.utc)),
                                                       tuple(results.values()))
                        _workers_move_file().unlink()
                break
    outcomes = tuple(results.values())
    stdout, stderr, code = _move_output(outcomes, ())
    finished = GroupMoveStartFailed if code else GroupMoveStarted
    return finished(tuple(str(identity) for identity in results), target, stdout, stderr, code, outcomes=outcomes)



def _move_target_sign_in_refusal(destination: NamedAccount) -> MoveRefused:
    return MoveRefused(f"accounts: {destination.label} has no sign-in on this machine; sign in first. "
                       + f"Run {_claude_login_command(destination.dir)}, then /login")


def _check_move_target_directory(destination: NamedAccount) -> NamedAccount | MoveRefused:
    """Require a real directory and regular files for local sign-in."""
    unavailable = MoveRefused(f"accounts: {destination.label} has no usable account directory")
    try:
        if not stat.S_ISDIR(destination.dir.lstat().st_mode):
            return unavailable
    except OSError:
        return unavailable
    config = agent_accounts.claude_config_file(destination.dir)
    credentials = destination.dir / ".credentials.json"
    for path in (config, credentials):
        try:
            if stat.S_ISREG(path.lstat().st_mode):
                continue
        except FileNotFoundError:
            if path == credentials:
                continue  # The credential reader can use the keychain.
        except OSError:
            pass
        return _move_target_sign_in_refusal(destination)
    return destination


def _move_target(target: str, now: datetime, *, repair: bool = True) -> NamedAccount | MoveRefused:
    target = note_file.canonical_label(target)
    try:
        refuse_default(target)
        prepared = _prepared_account(target, now, resume=True, repair=repair)
        if isinstance(prepared, AccountRefused):
            line = prepared.reason.partition("\n")[0]
            summary = f"{target} has 0% weekly usage left." if _CLAUDE_WEEKLY_CREDIT_LINE.fullmatch(line.encode()) else ""
            return MoveRefused(line, quota_summary=summary)
        destination = NamedAccount(target, claude_account_dir(target))
    except AccountsError as error:
        refusal = MoveTargetNoteReadFailed if isinstance(error, AccountNoteReadFailed) else MoveRefused
        return refusal(str(error).partition("\n")[0])
    return _check_move_target_directory(destination)


@dataclass(frozen=True)
class MoveTargetReady:
    destination: NamedAccount
    notices: tuple[str, ...] = ()


@dataclass(frozen=True)
class MoveDryRun:
    session_id: str
    lines: tuple[str, ...]


@dataclass(frozen=True)
class MoveTargetTokensMissing:
    """The destination credential store has no usable sign-in token."""


def _move_target_login_end(directory: Path) -> agent_accounts.LoginEndKnown | agent_accounts.LoginEndUnknown | MoveTargetTokensMissing:
    credentials = cast(object, agent_accounts.claude_credentials(directory))
    if not isinstance(credentials, dict):
        return MoveTargetTokensMissing()
    oauth = cast(dict[str, object], credentials).get("claudeAiOauth")
    if not isinstance(oauth, dict):
        return MoveTargetTokensMissing()
    fields = cast(dict[str, object], oauth)
    refresh = fields.get("refreshToken")
    access = fields.get("accessToken")
    if isinstance(refresh, str) and refresh:
        expires = fields.get("refreshTokenExpiresAt")
    elif isinstance(access, str) and access:
        expires = fields.get("expiresAt")
    else:
        return MoveTargetTokensMissing()
    if not isinstance(expires, int) or isinstance(expires, bool):
        return agent_accounts.LoginEndUnknown()
    try:
        return agent_accounts.LoginEndKnown(datetime.fromtimestamp(expires / 1000, timezone.utc))
    except (OverflowError, OSError, ValueError):
        return agent_accounts.LoginEndUnknown()


@dataclass(frozen=True)
class MoveTargetSignedIn:
    identity: agent_accounts.NumberedAccount
    login_end: agent_accounts.LoginEndKnown


def move_target_sign_in(destination: NamedAccount, now: datetime, *,
                        profile_move: bool = False) -> MoveTargetSignedIn | MoveRefused:
    """Check the local identity and the available token's expiry."""
    checked = _check_move_target_directory(destination)
    if isinstance(checked, MoveRefused):
        return checked
    refusal = _move_target_sign_in_refusal(destination)
    if profile_move:
        expected = _account_note(destination.label)
        if isinstance(expected, UnreadableAccountNote) and expected.read_failed:
            return MoveTargetNoteReadFailed(expected.problem.partition("\n")[0])
    identity = account_identity(destination.dir)
    if not isinstance(identity, agent_accounts.NumberedAccount) or identity.label != destination.label:
        return refusal
    try:
        login_end = _move_target_login_end(destination.dir)
    except (agent_accounts.ClaudeCredentialsUnavailable, ValueError):
        return refusal
    if isinstance(login_end, MoveTargetTokensMissing):
        return refusal
    if isinstance(login_end, agent_accounts.LoginEndUnknown):
        return MoveRefused(f"{refusal.reason}. Login end date is unknown.")
    return MoveTargetSignedIn(identity, login_end) if login_end.at > now else refusal


def claude_move_usage_refusal(label: str, reading: FreshReading, now: datetime) -> MoveRefused | TargetCanWork:
    """Give the same usage refusal to manual and queued moves."""
    block = refusals.claude_move_usage_block(agent_accounts.claude_credits_setting(label), reading, now)
    if isinstance(block, refusals.NoClaudeMoveUsageBlock):
        return TargetCanWork()
    reset = (block.reset.at.astimezone(user_zone()).strftime("%a %-I:%M %p")
             if isinstance(block.reset, KnownReset) else "unknown")
    return MoveRefused(f"accounts: {label} is out of usage ({block.window_name} {block.left:g}% left, resets {reset})",
                       f"{label} has {block.left:g}% {block.window_name} usage left.", quota=True)


def check_move_target(target: str, now: datetime, *, repair: bool = True, profile_move: bool = False,
                      account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> MoveTargetReady | MoveRefused:
    """Check the destination without changing a group or starting a shutdown."""
    account_config = read_account_settings(account_config)
    destination = _move_target(target, now, repair=repair)
    if isinstance(destination, MoveRefused):
        return destination
    sign_in = move_target_sign_in(destination, now, profile_move=profile_move)
    if isinstance(sign_in, MoveRefused):
        return sign_in
    reading = refusals.stored_reading("claude", sign_in.identity.login, now)
    if isinstance(reading, FreshReading):
        usage = claude_move_usage_refusal(destination.label, reading, now)
        if isinstance(usage, MoveRefused):
            chosen = pick("claude", now, exclude=frozenset({destination.label}), keep=NoKeep(), account_config=account_config)
            room = f"{chosen.label} has room" if isinstance(chosen, PickedAccount) else no_room_line("claude", chosen)
            return replace(usage, reason=f"{usage.reason}; {room}")
        return MoveTargetReady(destination, ())
    windows = ((reading.weekly, reading.five_hour) if isinstance(reading, StaleReading) else ())
    times = [window.at for window in windows if isinstance(window, ReadingWindow)]
    age = f"last {max(0, int((now - max(times)).total_seconds() // 60))} minutes ago" if times else "last reading unknown"
    return MoveTargetReady(destination, (f"no fresh usage reading for {destination.label} ({age})",))


def detached_move_context(identity: str) -> str:
    """Find a worker's live runs by staff id, session id, or name."""
    from scripts.production import staff

    try:
        record = staff.local_snapshot()
    except staff.StaffAbsent:
        return ""
    row = record.by_member_reference(identity)
    if row is None:
        matches = [member for member in record.find() if member.name == identity]
        if len(matches) != 1:
            return ""
        row = matches[0]
    if base_kind(row.kind) != "worker":
        return ""
    pane_moves = cast(PaneMoves, cast(object, import_module("scripts.accounts.pane_moves")))
    context = cast(Callable[[Path, str], str], import_module("scripts.agents.detached_runs").resume_context)
    run = pane_moves.run_for_worker(row, record)
    return context(run / "detached_runs", row.name)


def move_preview_line(member: ListedSession | LiveGroupMember, target: str) -> str:
    line = f"{member.name}: {member.session_id} · stop, then resume on {target} (from {session_account_label(member)})"
    context = (detached_move_context(member.session_id)
               if not isinstance(member, LiveGroupMember) and member.kind == "worker" else "")
    return line + ("; " + context.replace("\n", " ") if context else "")


def _move_output(results: tuple[SessionMoveOutcome, ...],
                 notices: tuple[str, ...], *, names: Mapping[str, str] | None = None) -> tuple[str, str, int]:
    stdout = "" if results else "".join(line + "\n" for line in notices)
    stderr = ""
    for result in results:
        display = replace(result, session_id=names.get(result.session_id, "unknown member")) if names is not None else result
        line = move_result_line(display) + ("; " + "; ".join(notices) if notices else "") + "\n"
        if isinstance(result, (SessionMoveRefused, stop_results.ResumePending, moves.MoveWaitingForRow)):
            stderr += line
        else:
            stdout += line
    return stdout, stderr, max((item.returncode if isinstance(item, SessionMoveRefused) else
                               int(isinstance(item, (stop_results.ResumePending, moves.MoveWaitingForRow))) for item in results), default=0)


def _record_hand_refusal(member: str, target: str, refusal: MoveRefused, *, dry_run: bool,
                         group: ClaudeGroup | Literal["single"] = "single", ambiguous: bool = False,
                         initiator: moves.MoveInitiator = moves.MoveInitiator.HAND) -> MoveRefused:
    if not dry_run and group != "single" and initiator is moves.MoveInitiator.CONSOLE:
        moves.record_console_group_refusal(group, target, refusal.reason)
    elif not dry_run:
        intent = moves.ExplicitMoveTarget.REQUESTED_ACCOUNT if group == "single" else moves.FollowGroupAccount(group)
        record = cast(Callable[[str, str, str, moves.FollowGroupAccount | moves.ExplicitMoveTarget, bool], None],
                      import_module("scripts.agents.stop_resume").record_refused_hand_move)
        record(member, target, refusal.reason, intent, ambiguous or group != "single")
    return refusal


def _finish_group_startup(startup: moves.HandMoveWait, _type: type[BaseException] | None = None,
                          error: BaseException | None = None, _traceback: TracebackType | None = None) -> None:
    group, batch_id = startup.group, startup.batch_id
    with moves.group_admission_lock(group):
        try:
            record = moves.read_tracked_move(batch_id)
        except FileNotFoundError:
            return
        progress = record.progress
        if (not isinstance(record.ended, moves.MoveNotEnded)
                or not all(row.kind is moves.MoveMemberKind.REQUEST for row in progress.members)):
            return
        try:
            finish_group_batch(group, record, startup=startup)
        except (OSError, ValueError, subprocess.SubprocessError) as failure:
            if not isinstance(error, GroupMoveUnconfirmed):
                raise
            print(f"{group}: could not close the move batch: {failure}", file=sys.stderr)


def _test_pin_cleanup_log(selection_id: str) -> Path:
    return moves.store_file().parent / "test-pin-expiry" / f"{moves.native_row_key(selection_id)}.log"


def _test_pin_cleanup_failure(selection_id: str, arguments: list[str], error: Exception) -> str:
    """Save a diagnostic only after test pin cleanup fails."""
    retry = shlex.join(["accounts", *arguments])
    message = f"Test pin cleanup pending: {error}. Retry with {retry}."
    path = _test_pin_cleanup_log(selection_id)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as output:
            _ = output.write(message + "\n")
    except OSError:
        pass
    return message


def _start_test_group_pin_cleanup(group: ClaudeGroup, selection_id: str, members: tuple[staff.StaffId, ...], *,
                                  before: int) -> str:
    """Start cleanup outside the lifetime of the group command."""
    command = ["expire-test-group-pins", group, selection_id]
    arguments = ["--stale", "--before", str(before), *members]
    try:
        child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), *command, "--record-failure", *arguments],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
                                 start_new_session=True)
    except OSError as error:
        return _test_pin_cleanup_failure(selection_id, [*command, *arguments], error)
    Thread(target=child.wait, daemon=True).start()
    return ""


@role_map.role_map_command
def move_group(group: ClaudeGroup, target: str, *, dry_run: bool = False, why: str = "", alerts: MoveAlerts = "user",
               account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS,
               initiator: moves.MoveInitiator = moves.MoveInitiator.HAND
               ) -> GroupMoveStarted | GroupMoveStartFailed | GroupMoveDryRun | MoveRefused:
    """Select the group after target checks, then stop and resume each owner."""
    preparation = moves.MovePreparation(time.monotonic())
    account_config = read_account_settings(account_config)
    del alerts
    target = note_file.canonical_label(target)
    now = datetime.now(timezone.utc)
    target_notices: tuple[str, ...] = ()

    def prepare_target() -> None:
        nonlocal target_notices
        if not dry_run and initiator is moves.MoveInitiator.CONSOLE:
            refusal = stored_hand_move_capacity_refusal(group, target, claude_account_dir(target))
            if refusal is not None:
                raise GroupMoveTargetRefused(refusal.reason)
        checked = check_move_target(target, now, repair=not dry_run, account_config=account_config)
        if isinstance(checked, MoveRefused):
            raise GroupMoveTargetRefused(checked.reason)
        target_notices = checked.notices

    with ExitStack() as claim:
        reason = why or f"{group} moved by hand"
        batch_id = uuid4().hex
        startup = moves.HandMoveWait(group, target, initiator, batch_id)
        intent = moves.FollowGroupAccount(group)
        try:
            if dry_run:
                prepare_target()
            else:
                transition = set_group_account(group, target, why=reason, keep_claim=claim, reuse_current=True,
                    move_id=batch_id, prepare=prepare_target, hand_wait=startup)
                preparation = preparation.admitted()
                selection_id = cast(object, transition.move_id)
                if isinstance(selection_id, str) and selection_id:
                    intent = moves.SelectedGroupMove(group, selection_id, batch_id)
        except moves.GroupAdmissionClosed as error:
            return MoveRefused(str(error))
        except GroupMoveUnconfirmed as error:
            return GroupMoveStartFailed((), target, "", f"{error}\n", 1)
        except (GroupMoveBusy, GroupMoveTargetRefused, role_map.RoleMapWriteRefused) as error:
            return _record_hand_refusal(group, target, MoveRefused(str(error)), dry_run=dry_run,
                                        group=group, initiator=initiator)
        except (OSError, subprocess.SubprocessError):
            if initiator is not moves.MoveInitiator.CONSOLE or role_map.is_role_map_host():
                raise
            refusal = MoveRefused(f"Could not confirm the {group} move to {target} on {role_map.ROLE_MAP_HOST}.")
            return _record_hand_refusal(group, target, refusal, dry_run=dry_run, group=group, initiator=initiator)
        with moves.use_move_preparation(preparation):
            result = _run_group_move(group, target, reason, intent, account_config, initiator, target_notices,
                                     dry_run=dry_run)
    if isinstance(intent, moves.SelectedGroupMove) and isinstance(result, GroupMoveExecution):
        cleanup = _group_move_pin_cleanup(intent, result.test_members, now)
        if cleanup:
            return replace(result.result, stderr="\n".join(filter(None, (result.result.stderr, cleanup))))
    return result.result if isinstance(result, GroupMoveExecution) else result


def _group_move_pin_cleanup(intent: moves.SelectedGroupMove, members: tuple[staff.StaffId, ...],
                            now: datetime) -> str:
    if not members:
        return ""
    return _start_test_group_pin_cleanup(intent.group, intent.selection_id, members,
                                         before=int(now.timestamp() * 1_000_000_000))


@dataclass(frozen=True)
class GroupMoveExecution:
    result: GroupMoveStarted | GroupMoveStartFailed
    unfinished: tuple[staff.StaffId, ...]
    test_members: tuple[staff.StaffId, ...]
    notices: tuple[str, ...]
    discovery_pending: bool
    handed_off: tuple[staff.StaffId, ...]


def _run_group_move(
    group: ClaudeGroup, target: str, reason: str, intent: moves.FollowGroupAccount,
    account_config: conf.ConfigRead, initiator: moves.MoveInitiator, target_notices: tuple[str, ...], *,
    dry_run: bool = False, pending: tuple[staff.StaffId, ...] | None = None,
    before_move: Callable[[tuple[staff.StaffId, ...], bool], None] | None = None,
) -> GroupMoveExecution | GroupMoveDryRun:
    from scripts.production import development_roles, staff

    preparation = moves.current_move_preparation.get() or moves.MovePreparation(time.monotonic())
    discovery_started = time.monotonic()
    members = group_move_members(group)
    preparation = replace(preparation, step_times={
        **preparation.step_times, moves.MoveStep.MEMBER_DISCOVERY: time.monotonic() - discovery_started})
    stopped = members.without_live_account
    selected = [member for member in members.live if not session_on_account(member.session, target)
                or (not dry_run and member.row.id in members.busy)]
    selected_rows = (*(member.row for member in selected), *stopped)
    ids = tuple(row.current_session for row in selected_rows)
    discovery_pending = members.claude_registry_unreadable or (before_move is not None and members.staff_unreadable)
    if members.claude_registry_unreadable:
        notices = (f"{group}: member list is incomplete because the Claude session registry is unreadable",)
    else:
        notices = (f"{group}: no live session moves",) if not ids and before_move is None else ()
    if before_move is not None and members.staff_unreadable:
        notices += (f"{group}: member list is incomplete because the staff record is unreadable",)
    notices += tuple(f"{row.name}: saved account is unknown; resume on {target}"
                     for row in stopped if (pending is None or row.id in pending)
                     and not isinstance(row.home, staff.SessionHome))
    if group == "showrunners" and not discovery_pending:
        if TYPE_CHECKING:
            from scripts.agents import inventory
        else:
            inventory = import_module("scripts.agents.inventory")
        notices += tuple(
            f"{runner.name}: no session runs under the id its update timer names; "
            + f"in any Claude session on {socket.gethostname().split('.', 1)[0]}, inside that showrunner's own session: ~/.claude/scripts/lib/py ~/.claude/scripts/production/update_registration.py register --production {shlex.quote(runner.name)}"
            for runner in inventory.showrunner_registrations().entries if runner.session_id not in members.running_sessions)
    if dry_run:
        return GroupMoveDryRun(ids, (*target_notices, f"{group}: would select {target}",
            *(move_preview_line(item.session, target) for item in selected),
            *(f"{row.name}: {row.current_session} · resume on {target} (from {claude_config_label(row.home.path)})"
              for row in stopped if isinstance(row.home, staff.SessionHome)), *notices))
    rows = (*(member.row for member in members.live), *stopped)
    if pending is not None:
        available = {row.id: row for row in (*rows, *members.inactive)}
        rows = tuple(available[identity] for identity in pending if identity in available)
        ids = tuple(row.current_session for row in rows)
    if before_move is not None:
        before_move(tuple(row.id for row in rows) if pending is None else pending, discovery_pending)
    with moves.use_move_preparation(preparation):
        outcomes = move_sessions(tuple(row.id for row in rows), target, why=reason, account_config=account_config,
                                 intent=intent, staff_members=rows, user_command=True, initiator=initiator) if rows else ()
    reported = [(row, result) for row, result in zip(rows, outcomes)
                if not isinstance(result, stop_results.ClaudeUp)
                or result.start_state != stop_results.ClaudeStartState.ALREADY_RUNNING]
    ids = tuple(dict.fromkeys((*ids, *(row.current_session for row, _ in reported))))
    names = {result.session_id: row.name for row, result in reported}
    results = tuple(result for _, result in reported)
    output_notices = (*target_notices, *notices) if before_move is None else ()
    stdout, stderr, code = _move_output(results, output_notices, names=names)
    outcome = GroupMoveStartFailed if code else GroupMoveStarted
    result = outcome(ids, target, stdout, stderr, code, outcomes=results)
    finished = {row.id for row, result in zip(rows, outcomes) if isinstance(result, stop_results.ClaudeUp)}
    attempted = tuple(row.id for row in rows) if pending is None else pending
    unfinished = tuple(identity for identity in attempted if identity not in finished)
    cleanup_rows = (*rows, *members.inactive) if pending is None else rows
    test_members = tuple(row.id for row in cleanup_rows if development_roles.is_test_kind(row.kind))
    handed_off = tuple(row.id for row, outcome in zip(rows, outcomes)
                       if isinstance(outcome, stop_results.MoveHandedOff) and not isinstance(outcome, moves.MoveInProgress))
    return GroupMoveExecution(result, unfinished, test_members, notices, discovery_pending, handed_off)


@dataclass(frozen=True)
class SwapDiscoveryPending:
    """The registry has not supplied a complete member list."""


@dataclass(frozen=True)
class SwapMembersPending:
    members: tuple[str, ...]


@dataclass(frozen=True)
class SwapLegComplete:
    """The member list is complete and no member needs a move."""


SwapLegState = SwapDiscoveryPending | SwapMembersPending | SwapLegComplete


@dataclass(frozen=True)
class SwapBatchNotStarted:
    """The leg has no batch to recover."""


@dataclass(frozen=True)
class SwapBatchStarted:
    id: str


@dataclass(frozen=True)
class RoleSwapLeg:
    group: ClaudeGroup
    source: str
    target: str
    revision: str
    selection: str
    reason: str
    state: SwapLegState = field(default_factory=SwapDiscoveryPending)
    batch: SwapBatchNotStarted | SwapBatchStarted = field(default_factory=SwapBatchNotStarted)

    def change(self, now: datetime) -> RoleMapChange:
        return RoleMapChange(self.group, self.target, self.reason, now.isoformat(), self.selection)

    def document(self) -> dict[str, object]:
        fields = cast(dict[str, object], asdict(self))
        del fields["state"]
        fields["batch"] = self.batch.id if isinstance(self.batch, SwapBatchStarted) else ""
        fields["pending"] = (self.state.members if isinstance(self.state, SwapMembersPending)
                             else () if isinstance(self.state, SwapLegComplete) else None)
        return fields


RoleSwap = tuple[RoleSwapLeg, RoleSwapLeg]


def _read_role_swap(path: Path) -> RoleSwap | None:
    try:
        raw = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return None
    return _decode_role_swap(raw)


def _decode_role_swap(raw: object) -> RoleSwap:
    if isinstance(raw, list):
        match cast(list[object], raw):
            case [first, second]:
                return _decode_role_swap_leg(first), _decode_role_swap_leg(second)
            case _:
                pass
    raise ValueError("The saved role swap is invalid.")


def _decode_role_swap_leg(raw: object) -> RoleSwapLeg:
    if isinstance(raw, dict):
        match cast(dict[str, object], raw):
            case {"group": str(name), "source": str(source), "target": str(target),
                  "revision": str(revision), "selection": str(selection), "reason": str(reason),
                  "pending": pending, "batch": str(batch)} if (group := moves.claude_move_group(name)) is not None:
                if batch and not re.fullmatch(r"[a-f0-9]{32}", batch):
                    raise ValueError("The saved role swap batch is invalid.")
                saved_batch = SwapBatchStarted(batch) if batch else SwapBatchNotStarted()
                if pending is None:
                    return RoleSwapLeg(group, source, target, revision, selection, reason, batch=saved_batch)
                if isinstance(pending, list) and all(isinstance(row, str) for row in cast(list[object], pending)):
                    state = SwapMembersPending(tuple(cast(list[str], pending))) if pending else SwapLegComplete()
                    return RoleSwapLeg(group, source, target, revision, selection, reason, state, saved_batch)
            case _:
                pass
    raise ValueError("The saved role swap is invalid.")


def _role_swap_current(plan: RoleSwap, groups: StoredGroupSelections) -> bool:
    return all(moves.selection_id(groups, leg.group) == leg.selection for leg in plan)


def _claim_swap_role(scope: ExitStack, group: ClaudeGroup, wait: moves.HandMoveWait | moves.ForwardedHandMove) -> None:
    try:
        _ = scope.enter_context(claim_group_selection(group, wait=wait))
    except GroupMoveBusy as error:
        raise GroupMoveTargetRefused(f"a move for {group} is already in progress.") from error


def _claim_swap_roles(waits: Sequence[moves.HandMoveWait], claims: Mapping[ClaudeGroup, ExitStack]) -> None:
    while True:
        with ExitStack() as attempt:
            scopes: dict[ClaudeGroup, ExitStack] = {wait.group: attempt.enter_context(ExitStack()) for wait in waits}
            for wait in waits:
                try:
                    _ = scopes[wait.group].enter_context(claim_group_selection(wait.group))
                except GroupMoveBusy:
                    attempt.close()
                    # Wait on this role alone. Its wait record closes before the next attempt.
                    with ExitStack() as waiting:
                        _claim_swap_role(waiting, wait.group, wait)
                    break
            else:
                for group, scope in scopes.items():
                    _ = claims[group].enter_context(scope.pop_all())
                return


def _publish_role_swap(plan: RoleSwap, now: datetime, *, resume: bool = False,
                       registrations: tuple[str, str] | None = None,
                       initiator: moves.MoveInitiator = moves.MoveInitiator.HAND,
                       first_claim: str = "") -> bool:
    """Save both selections with the role claims held on the host."""
    first, second = plan
    with ExitStack() as admission:
        ordered = sorted(plan, key=lambda item: item.group)
        for leg in ordered:
            _ = admission.enter_context(moves.group_admission_lock(leg.group))
        if first_claim:
            path = _swap_hold_path(ordered[0].group)
            if (file_lock.probe_existing_exclusive(path) is not file_lock.LockAvailability.HELD
                    or path.read_text(encoding="ascii") != first_claim):
                raise AccountsError("The first role lock for the swap was released.")
        groups = read_role_map(fresh=True).groups
        current = _role_swap_current(plan, groups)
        if current:
            if not role_map.recover_role_swap_history(((first.group, first.selection), (second.group, second.selection))):
                return False
        else:
            if resume or any(moves.group_revision(groups, leg.group) != leg.revision for leg in plan):
                return False
            sources = tuple(_previous_group_account(groups, leg.group) for leg in plan)
            if sources != (first.source, second.source) or sources != (second.target, first.target):
                return False
        for index, leg in enumerate(plan):
            if not current:
                moves.save_selection_progress(leg.group, leg.selection, groups, leg.source)
            if isinstance(leg.state, SwapLegComplete) or not isinstance(leg.batch, SwapBatchStarted):
                continue
            batch_id = leg.batch.id
            if moves.group_stop_request(leg.group, batch_id, leg.selection) is not None:
                raise moves.GroupAdmissionClosed(moves.USER_STOP_REASON)
            if registrations is None:
                previous = moves.read_previous_selection(leg.group, leg.selection)
                startup = moves.HandMoveWait(leg.group, leg.target, initiator, batch_id)
                _ = startup.stage(leg.selection, previous=previous, revision=moves.group_revision(groups, leg.group))
            else:
                moves.register_remote_group_batch(leg.group, batch_id, leg.selection, registrations[index])
        if not current:
            for leg in ordered:
                _ = admission.enter_context(moves.group_signal_fence(leg.group, exclusive=True))
            role_map.write_role_swap((first.change(now), second.change(now)), resolve_legacy_group_source=_legacy_group_source)
    return True


def _swap_hold_path(group: ClaudeGroup) -> Path:
    return moves.store_file().parent / f"swap-hold-{group}.lock"


def _hold_swap_role(group: ClaudeGroup, batch: str, ticket: str) -> None:
    with ExitStack() as claim:
        _claim_swap_role(claim, group, moves.ForwardedHandMove(batch))
        try:
            with moves.group_admission_lock(group):
                path = _swap_hold_path(group)
                lock = file_lock.take_exclusive(path)
                if not isinstance(lock, file_lock.ExclusiveLock):
                    raise AccountsError(f"The swap lock for {group} is already held.")
                _ = claim.callback(lock.release)
                os.ftruncate(lock.descriptor, 0)
                _ = os.pwrite(lock.descriptor, ticket.encode("ascii"), 0)
            print("held", flush=True)
            _ = sys.stdin.buffer.read(1)
        finally:
            # A selector that verified this claim must finish before the lock can close.
            with moves.group_admission_lock(group):
                claim.close()


def _forwarded_swap_wait(leg: RoleSwapLeg) -> moves.ForwardedHandMove:
    return moves.ForwardedHandMove(leg.batch.id if isinstance(leg.batch, SwapBatchStarted) else "")


def _accept_role_swap(options: CommandLine) -> int:
    if not role_map.is_role_map_host():
        raise AccountsError(f"accounts: role map belongs on {role_map.ROLE_MAP_HOST}")
    try:
        raw = cast(object, json.loads(options.change))
        if not isinstance(raw, list):
            raise ValueError("The role swap request is invalid.")
        arguments = cast(list[object], raw)
        if options.action == "role-swap-hold":
            match arguments:
                case [str(name), str(batch), str(ticket)] if ((group := moves.claude_move_group(name)) is not None
                        and (not batch or re.fullmatch(r"[a-f0-9]{32}", batch)) and re.fullmatch(r"[a-f0-9]{32}", ticket)):
                    _hold_swap_role(group, batch, ticket)
                    return 0
                case _:
                    raise ValueError("The role swap request is invalid.")
        if options.action == "role-swap-plan":
            match arguments:
                case [str(first_name), str(second_name), str(why)]:
                    first = moves.claude_move_group(first_name)
                    second = moves.claude_move_group(second_name)
                    if first is not None and second is not None and first != second:
                        plan = _new_role_swap(first, second, role_map.read_authoritative_role_map().groups, why)
                        print(json.dumps([leg.document() for leg in plan]))
                        return 0
                case _:
                    pass
            raise ValueError("The role swap request is invalid.")
        registrations = None
        first_claim = ""
        match arguments:
            case [str(stamp), first_leg, second_leg, str(first_batch), str(second_batch), str(ticket)] if (
                    options.hold_swap and re.fullmatch(r"[a-f0-9]{32}", ticket)):
                registrations = first_batch, second_batch
                first_claim = ticket
            case [str(stamp), first_leg, second_leg] if not options.hold_swap:
                pass
            case _:
                raise ValueError("The role swap request is invalid.")
        plan = _decode_role_swap_leg(first_leg), _decode_role_swap_leg(second_leg)
        now = datetime.fromisoformat(stamp)
        if (now.tzinfo is None or plan[0].group == plan[1].group
                or any(not _label_is(leg.target, "claude") or not re.fullmatch(r"[a-f0-9]{32}", leg.selection)
                       for leg in plan)):
            raise ValueError("The role swap request is invalid.")
        with ExitStack() as claims:
            ordered = sorted(plan, key=lambda item: item.group)
            for leg in ordered[-1:] if first_claim else ordered:
                _claim_swap_role(claims, leg.group, _forwarded_swap_wait(leg))
            selected = _publish_role_swap(plan, now, resume=options.resume_swap, registrations=registrations,
                                          first_claim=first_claim)
            print("selected" if selected else "changed", flush=True)
            if selected and options.hold_swap:
                _ = sys.stdin.buffer.read(1)
    except moves.QuotaCheckHolds:
        raise GroupHeldByQuotaCheck() from None
    except (OSError, ValueError) as error:
        raise AccountsError(str(error)) from error
    return 0


def _request_role_swap(plan: RoleSwap, now: datetime, claims: Mapping[ClaudeGroup, ExitStack], registrations: list[str], *,
                       account_config: conf.ConfigRead, resume: bool) -> bool:
    first, second = sorted(plan, key=lambda leg: leg.group)
    waiting = False
    while True:
        ticket = uuid4().hex
        first_request = json.dumps([first.group, _forwarded_swap_wait(first).batch_id, ticket])
        request = [now.isoformat(), *(leg.document() for leg in plan), *registrations, ticket]
        arguments = ("role-swap-select", json.dumps(request), "--hold-swap")
        if resume:
            arguments = (*arguments, "--resume-swap")
        try:
            with ExitStack() as first_hold, ExitStack() as second_hold:
                held = first_hold.enter_context(role_map.hold_role_map_command(("role-swap-hold", first_request)))
                if held != "held":
                    raise AccountsError("The role map host did not confirm the first role lock.")
                response = second_hold.enter_context(role_map.hold_role_map_command(arguments))
                if response == "changed":
                    return False
                if response != "selected":
                    raise AccountsError("The role map host did not confirm the swap.")
                _ = claims[first.group].enter_context(first_hold.pop_all())
                _ = claims[second.group].enter_context(second_hold.pop_all())
                return True
        except role_map.RemoteCommandRefused as error:
            if str(error) != moves.QUOTA_CHECK_HOLDS_REASON:
                raise
            if not waiting:
                print("Swap waits for the quota check to end.", file=sys.stderr, flush=True)
                waiting = True
            time.sleep(account_config.number("role_map_busy_retry_seconds"))


def _next_role_swap_batch(leg: RoleSwapLeg) -> RoleSwapLeg:
    if isinstance(leg.state, SwapLegComplete):
        return leg
    batch_id = leg.selection if isinstance(leg.batch, SwapBatchNotStarted) else uuid4().hex
    return replace(leg, batch=SwapBatchStarted(batch_id))


def _select_role_swap(plan: RoleSwap, now: datetime, claims: Mapping[ClaudeGroup, ExitStack], *, local: bool,
                      initiator: moves.MoveInitiator, account_config: conf.ConfigRead,
                      resume: bool = False) -> RoleSwap | None:
    plan = _next_role_swap_batch(plan[0]), _next_role_swap_batch(plan[1])
    startups: list[moves.HandMoveWait] = []
    registrations: list[str] = []
    with ExitStack() as attempts, ExitStack() as unconfirmed:
        role_claims: dict[ClaudeGroup, ExitStack] = {leg.group: attempts.enter_context(ExitStack()) for leg in plan}
        for leg in plan:
            if isinstance(leg.state, SwapLegComplete) or not isinstance(leg.batch, SwapBatchStarted):
                registrations.append("")
                continue
            startup = moves.HandMoveWait(leg.group, leg.target, initiator, leg.batch.id)
            startups.append(startup)
            if local:
                _ = role_claims[leg.group].callback(_finish_group_startup, startup)
            else:
                _ = unconfirmed.callback(startup.discard_startup)
                _ = startup.stage(leg.selection, revision=leg.revision)
                registrations.append(_encode_local_group_batch(moves.read_tracked_move(startup.batch_id)))
        selected = (_publish_role_swap(plan, now, resume=resume, initiator=initiator) if local else
                    _request_role_swap(plan, now, role_claims, registrations, account_config=account_config, resume=resume))
        if not selected:
            return None
        _ = unconfirmed.pop_all()
        if not local:
            for startup in startups:
                _ = role_claims[startup.group].callback(_finish_group_startup, startup)
        for group, scope in role_claims.items():
            _ = claims[group].enter_context(scope.pop_all())
        return plan


def _save_role_swap(path: Path, plan: RoleSwap) -> None:
    atomic_file.write_text_atomic(path, json.dumps([leg.document() for leg in plan]), new_file_mode=0o600)


def _new_role_swap(first: ClaudeGroup, second: ClaudeGroup, groups: StoredGroupSelections, why: str) -> RoleSwap:
    first_source = _previous_group_account(groups, first)
    second_source = _previous_group_account(groups, second)
    if not _label_is(first_source, "claude"):
        raise GroupMoveTargetRefused(group_configuration_line(first))
    if not _label_is(second_source, "claude"):
        raise GroupMoveTargetRefused(group_configuration_line(second))
    reason = why or f"{first} and {second} swapped by hand"
    return (RoleSwapLeg(first, first_source, second_source, moves.group_revision(groups, first), uuid4().hex, reason),
            RoleSwapLeg(second, second_source, first_source, moves.group_revision(groups, second), uuid4().hex, reason))


def _swap_target(leg: RoleSwapLeg, now: datetime, dry_run: bool, account_config: conf.ConfigRead) -> MoveTargetReady:
    target = check_move_target(leg.target, now, repair=not dry_run, account_config=account_config)
    if isinstance(target, MoveRefused):
        raise GroupMoveTargetRefused(target.quota_summary or target.reason)
    return target


def _settle_role_swap_leg(leg: RoleSwapLeg) -> RoleSwapLeg:
    if isinstance(leg.state, SwapLegComplete) or isinstance(leg.batch, SwapBatchNotStarted):
        return leg
    try:
        record = moves.read_tracked_move(leg.batch.id)
    except FileNotFoundError:
        return leg
    if record.progress.active and moves.group_batch_live(record):
        raise GroupMoveTargetRefused(f"a move for {leg.group} is already in progress.")
    if isinstance(leg.state, SwapDiscoveryPending):
        return leg
    done = {row.member.reference for row in record.progress.members
            if isinstance(row.state, (moves.MemberAlreadyOnTarget, moves.MemberMoved))}
    pending = tuple(identity for identity in leg.state.members if identity not in done)
    return replace(leg, state=SwapMembersPending(pending) if pending else SwapLegComplete())


def _run_role_swap(path: Path, plan: RoleSwap, now: datetime, notices: dict[ClaudeGroup, tuple[str, ...]],
                   account_config: conf.ConfigRead, initiator: moves.MoveInitiator, claims: Mapping[ClaudeGroup, ExitStack],
                   preparation: moves.MovePreparation) -> int:
    from scripts.production import staff

    progress = list(plan)
    progress_lock = Lock()
    handed_off = False
    active: set[ClaudeGroup] = set()
    _save_role_swap(path, plan)

    def save_state(index: int, leg: RoleSwapLeg) -> None:
        with progress_lock:
            progress[index] = leg
            if all(isinstance(item.state, SwapLegComplete) for item in progress):
                path.unlink(missing_ok=True)
            else:
                _save_role_swap(path, (progress[0], progress[1]))

    def run_leg(index: int) -> None:
        nonlocal handed_off
        leg = plan[index]
        claim = claims[leg.group]
        try:
            if isinstance(leg.state, SwapLegComplete):
                return
            assert isinstance(leg.batch, SwapBatchStarted)
            batch_id = leg.batch.id
            startup = moves.HandMoveWait(leg.group, leg.target, initiator, batch_id)
            _ = claim.enter_context(keep_group_batch_registered(leg.group, batch_id))
            if group_batch_stop_requested(leg.group, batch_id, leg.selection):
                raise moves.GroupAdmissionClosed(moves.USER_STOP_REASON)
            groups = role_map.read_authoritative_role_map().groups
            if moves.selection_id(groups, leg.group) != leg.selection:
                raise moves.GroupAdmissionClosed("The group selection changed before the stop.")
            checked = notices[leg.group] if leg.group in notices else _swap_target(leg, now, False, account_config).notices
            intent = moves.SelectedGroupMove(leg.group, leg.selection, batch_id)
            pending = tuple(map(staff.StaffId, leg.state.members)) if isinstance(leg.state, SwapMembersPending) else None

            def remember(rows: tuple[staff.StaffId, ...], incomplete_discovery: bool) -> None:
                state = (SwapMembersPending(rows) if rows and (pending is not None or not incomplete_discovery)
                         else SwapDiscoveryPending())
                save_state(index, replace(leg, state=state))

            with moves.use_move_preparation(preparation):
                result = _run_group_move(leg.group, leg.target, leg.reason, intent, account_config, initiator, (),
                                         pending=pending, before_move=remember)
            assert isinstance(result, GroupMoveExecution)
            _finish_group_startup(startup)
            if result.discovery_pending and pending is None:
                state = SwapDiscoveryPending()
            else:
                state = SwapMembersPending(result.unfinished) if result.unfinished else SwapLegComplete()
            save_state(index, replace(leg, state=state))
            _ = sys.stderr.write(result.result.stderr)
            if result.handed_off:
                with progress_lock:
                    handed_off = True
                    if not isinstance(state, SwapDiscoveryPending) and set(result.unfinished) <= set(result.handed_off):
                        active.add(leg.group)
                _ = sys.stdout.write(result.result.stdout)
            for notice in (*checked, *result.notices):
                print(notice, file=sys.stderr)
            cleanup = _group_move_pin_cleanup(intent, result.test_members, now)
            if cleanup:
                print(cleanup, file=sys.stderr)
        except (AccountsError, OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"{leg.group}: {error}", file=sys.stderr)
        finally:
            claim.close()

    caller_group = None
    if caller := os.environ.get("CLAUDE_CODE_SESSION_ID"):
        try:
            row = staff.local_snapshot().by_current_session(caller)
        except staff.StaffUnreadable:
            row = None
        if row is not None and row.kind in ("unit", "showrunner", "producer"):
            caller_group = moves.member_group(row)
    caller_leg = next((index for index, leg in enumerate(plan) if leg.group == caller_group
                       and not isinstance(leg.state, SwapLegComplete)), None)
    if caller_leg is None:
        with ThreadPoolExecutor(max_workers=len(plan)) as pool:
            jobs = [pool.submit(copy_context().run, run_leg, index) for index in range(len(plan))]
            for job in jobs:
                job.result()
    else:
        detach = cast(Callable[[], AbstractContextManager[None]],
                      import_module("scripts.agents.stop_resume").detached_moves)
        # Start the other role outside the caller's process before the move can stop the caller.
        with detach():
            run_leg(1 - caller_leg)
        run_leg(caller_leg)

    incomplete = {leg.group for leg in progress if not isinstance(leg.state, SwapLegComplete)}
    try:
        final_groups = role_map.read_authoritative_role_map().groups
    except role_map.RoleMapUnavailable as error:
        final_groups = None
        if incomplete - active:
            print(error, file=sys.stderr)
    for leg in progress:
        if isinstance(leg.state, SwapLegComplete):
            print(f"{leg.group}: moved from {leg.source} to {leg.target}.", flush=True)
        elif final_groups is not None and moves.selection_id(final_groups, leg.group) != leg.selection:
            selected = group_label(_group_accounts(final_groups), leg.group)
            selection = f"selected {selected}" if isinstance(selected, str) else "no account selected"
            print(f"{leg.group}: {selection}. The swap target was {leg.target}.", file=sys.stderr)
            incomplete.add(leg.group)
            active.discard(leg.group)
        elif leg.group in active:
            print(f"{leg.group}: selected {leg.target}. The move is active.", flush=True)
        else:
            print(f"{leg.group}: selected {leg.target}. The move is incomplete.", file=sys.stderr)
    if incomplete - active:
        if final_groups is not None and _role_swap_current(plan, final_groups):
            retry = f"Run agents move {plan[0].group} {plan[1].group} to retry."
            if handed_off:
                print("Wait for the active move to finish. " + retry, file=sys.stderr)
            else:
                print("Both selections remain. " + retry, file=sys.stderr)
        return 1
    return 0


def _swap_roles(first: ClaudeGroup, second: ClaudeGroup, *, dry_run: bool, why: str,
                account_config: conf.ConfigRead, initiator: moves.MoveInitiator) -> int:
    preparation = moves.MovePreparation(time.monotonic())
    ordered = sorted((first, second))
    path = moves.store_file().parent / ("swap-" + "-".join(ordered) + ".json")
    local = role_map.is_role_map_host()
    attempted: RoleSwap | None = None
    try:
        with ExitStack() as first_claim, ExitStack() as second_claim:
            claims: dict[ClaudeGroup, ExitStack] = {first: first_claim, second: second_claim}
            groups = role_map.read_authoritative_role_map().groups
            if not dry_run:
                waits = tuple(moves.HandMoveWait(group, _previous_group_account(groups, other), initiator)
                              for group, other in zip(ordered, reversed(ordered)))
                _claim_swap_roles(waits, claims)
                groups = role_map.read_authoritative_role_map().groups
                saved = _read_role_swap(path)
                if saved is not None and _role_swap_current(saved, groups):
                    attempted = saved
                    settled = _settle_role_swap_leg(saved[0]), _settle_role_swap_leg(saved[1])
                    if all(isinstance(leg.state, SwapLegComplete) for leg in settled):
                        path.unlink(missing_ok=True)
                    else:
                        now = datetime.now(timezone.utc)
                        selected = _select_role_swap(settled, now, claims, local=local, initiator=initiator,
                                                     account_config=account_config, resume=True)
                        if selected is not None:
                            return _run_role_swap(path, selected, now, {}, account_config, initiator, claims,
                                                  preparation.admitted())
                        groups = role_map.read_authoritative_role_map().groups
                    attempted = None
            while True:
                now = datetime.now(timezone.utc)
                if local:
                    plan = _new_role_swap(first, second, groups, why)
                else:
                    response = role_map.ssh_role_map(("role-swap-plan", json.dumps([first, second, why])))
                    plan = _decode_role_swap(cast(object, json.loads(response)))
                notices: dict[ClaudeGroup, tuple[str, ...]] = {
                    leg.group: _swap_target(leg, now, dry_run, account_config).notices for leg in plan}
                if dry_run:
                    for leg in plan:
                        preview = _run_group_move(leg.group, leg.target, leg.reason, moves.FollowGroupAccount(leg.group),
                                                  account_config, initiator, notices[leg.group], dry_run=True)
                        assert isinstance(preview, GroupMoveDryRun)
                        print("\n".join(preview.lines))
                    return 0
                _save_role_swap(path, plan)
                attempted = plan
                selected = _select_role_swap(plan, now, claims, local=local, initiator=initiator, account_config=account_config)
                if selected is not None:
                    return _run_role_swap(path, selected, now, notices, account_config, initiator, claims,
                                          preparation.admitted())
                attempted = None
                groups = role_map.read_authoritative_role_map().groups
    except (AccountsError, OSError, ValueError, subprocess.SubprocessError) as error:
        if attempted is not None:
            try:
                groups = role_map.read_authoritative_role_map().groups
            except role_map.RoleMapUnavailable as unavailable:
                print(f"Swap unconfirmed: {unavailable}", file=sys.stderr)
                return 1
            if _role_swap_current(attempted, groups):
                print(f"Both selections remain. The move is incomplete: {error}", file=sys.stderr)
                print(f"Run agents move {first} {second} to retry.", file=sys.stderr)
                return 1
            if any(moves.selection_id(groups, leg.group) == leg.selection for leg in attempted):
                print("Swap unconfirmed: one of the saved selections is no longer current.", file=sys.stderr)
                return 1
        if not dry_run and isinstance(error, role_map.RoleMapUnavailable):
            print(f"Swap unconfirmed: {error}", file=sys.stderr)
            return 1
        print(f"Swap refused: {error}", file=sys.stderr)
        return 1


def session_on_account(session: ListedSession | LiveGroupMember, label: str) -> bool:
    if _label_is(label, "codex"):
        return agent_accounts.codex_home_matches_label(session.config_dir, label)
    return _label_is(label, "claude") and session.config_dir == claude_account_dir(label)


@overload
def move(session: str, target: str, *, dry_run: Literal[False] = False, why: str = "", alerts: MoveAlerts = "user", account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> MoveStarted | MoveStartFailed | MoveRefused: ...


@overload
def move(session: str, target: str, *, dry_run: Literal[True], why: str = "", alerts: MoveAlerts = "user", account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> MoveDryRun | MoveRefused: ...


@overload
def move(session: str, target: str, *, dry_run: bool, why: str = "", alerts: MoveAlerts = "user", account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> MoveStarted | MoveStartFailed | MoveDryRun | MoveRefused: ...


def move(session: str, target: str, *, dry_run: bool = False, why: str = "", alerts: MoveAlerts = "user", account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> MoveStarted | MoveStartFailed | MoveDryRun | MoveRefused:
    """Skip an owner on the target; check quota before moving another owner."""
    from scripts.production import development_roles, staff

    account_config = read_account_settings(account_config)
    del alerts
    target = note_file.canonical_label(target)
    if TYPE_CHECKING:
        from scripts.agents import inventory
    else:
        inventory = import_module("scripts.agents.inventory")
    try:
        refuse_default(target)
        worker = pane_move_worker(session, target)
        if worker is not None:
            session = worker.id
            return _move_pane_worker(worker, target, dry_run=dry_run, why=why, account_config=account_config)
        try:
            live = inventory.listing()
        except (inventory.InvalidInventory, OSError, ValueError):
            checked = check_move_target(target, datetime.now(timezone.utc), repair=not dry_run, account_config=account_config)
            if isinstance(checked, MoveRefused):
                return _record_hand_refusal(session, target, checked, dry_run=dry_run)
            raise
        matches = [item for item in live if item.session_id == session]
        if not matches:
            matches = [item for item in live if item.name == session]
        if len(matches) == 1 and matches[0].kind not in ("top-level", "session") and development_roles.is_test_kind(matches[0].kind):
            _ = moves.test_member_account("units", requested=target)
        on_target = False
        if len(matches) == 1 and session_account_label(matches[0]) == target:
            owner = matches[0]
            if dry_run:
                return MoveDryRun(owner.session_id, (f"{owner.name}: already on {target}",))
            session = owner.session_id
            pin_owner: staff.StaffRow | None = None
            try:
                with staff.session_operation(session, native_key=moves.native_row_key(session)):
                    live = inventory.listing()
                    matches = [item for item in live if item.session_id == session]
                    if len(matches) == 1 and session_account_label(matches[0]) == target:
                        member = staff.initial_snapshot().by_current_session(session)
                        if member is not None and member.kind != "session":
                            pin_owner = member
                            _ = moves.supersede_group_member_move(member.id, session)
                            saved = moves.read_latest_request(session)
                            if isinstance(saved, moves.LatestMoveRequest):
                                moves.remove_latest_request(session, saved.request_id)
                        else:
                            with moves.claim_lock():
                                moves.latest_request_path(session).unlink(missing_ok=True)
                            return MoveStarted(session, target, f"{matches[0].name}: already on {target}\n", "", 0)
                if pin_owner is not None:
                    _ = moves.pin_member(pin_owner.id, moves.member_group(pin_owner), target,
                                         test_member=development_roles.is_test_kind(pin_owner.kind))
                    return MoveStarted(session, target, f"{matches[0].name}: already on {target}\n", "", 0)
            except staff.StaffRefused:
                # Another operation holds the row: the move below waits while the row is held.
                # The session is on the target, so it skips the quota check, the same as on a free row.
                on_target = True
        identities = {item.session_id for item in matches}
        refused_member = next(iter(identities)) if len(identities) == 1 else session
        ambiguous = len(identities) > 1
        notices: tuple[str, ...] = ()
        if not on_target:
            checked = check_move_target(target, datetime.now(timezone.utc), repair=not dry_run, account_config=account_config)
            if isinstance(checked, MoveRefused):
                return _record_hand_refusal(refused_member, target, checked, dry_run=dry_run, ambiguous=ambiguous)
            notices = checked.notices
        if not matches:
            if dry_run:
                context = detached_move_context(session)
                line = f"{session}: would resume on {target} if its saved tab is local"
                return MoveDryRun(session, (line + ("; " + context.replace("\n", " ") if context else ""),))
            results = move_sessions((session,), target, why=why or "finish account move", live=live, account_config=account_config,
                                    user_command=True)
            stdout, stderr, code = _move_output(results, ())
            outcome = MoveStartFailed if code else MoveStarted
            return outcome(session, target, stdout, stderr, code)
        if len(matches) != 1:
            refusal = MoveRefused(f"{session} names multiple live sessions: " + ", ".join(item.session_id for item in matches))
            return _record_hand_refusal(refused_member, target, refusal, dry_run=dry_run, ambiguous=ambiguous)
        owner = matches[0]
        group = session_group(owner)
        return_notice = (f"{owner.name} would keep {target} until the next move of {group}",) if group != "ungrouped" else ()
        reason = why or f"{session_account_label(owner)} is out of usage"
        if dry_run:
            return MoveDryRun(owner.session_id, (*notices, move_preview_line(owner, target), *return_notice))
        # Only the user's move command calls move.
        results = move_sessions((owner.session_id,), target, why=reason, live=live, account_config=account_config,
                                user_command=True, check_target=not on_target)
        stdout, stderr, code = _move_output(results, notices)
        outcome = MoveStartFailed if code else MoveStarted
        return outcome(owner.session_id, target, stdout, stderr, code)
    except (AccountsError, inventory.InvalidInventory, OSError, ValueError) as error:
        return _record_hand_refusal(session, target, MoveRefused(str(error)), dry_run=dry_run)


def pane_move_worker(session: str, target: str) -> staff.StaffRow | None:
    """Find a worker that only the pane move can move.

    Its target is a Codex account, its change of program is open, or it is paused or exited."""
    from scripts.production import staff

    try:
        record = staff.local_snapshot()
    except staff.StaffAbsent:
        return None
    member = record.by_member_reference(session)
    rows = [member] if member is not None else [row for row in record.rows if row.name == session]
    workers = [row for row in rows if base_kind(row.kind) == "worker"
               and (_label_is(target, "codex") or moves.has_open_family_switch(row.id) or staff.must_stay_stopped(row))]
    if workers and len(rows) > 1:
        raise AccountsError(f"{session} names multiple members: " + ", ".join(row.id for row in rows))
    return workers[0] if workers else None


def _check_worker_program(row: staff.StaffRow, record: staff.StaffSnapshot, target: str) -> None:
    """An account move keeps the program of a worker, except when it finishes an open change of program."""
    from scripts.production import session_staff

    family = "codex" if session_staff.worker_family(record, row.id) == "codex" else "claude"
    if not _label_is(target, family) and not moves.has_open_family_switch(row.id):
        raise AccountsError(f"{row.name} runs {family.capitalize()}. Use agents set-model to change its program.")


def _check_pane_worker_target(row: staff.StaffRow, record: staff.StaffSnapshot, target: str, *, repair: bool,
                              account_config: conf.ConfigRead) -> tuple[str, ...] | SessionMoveRefused:
    """Check the account for the move of one worker and give the notices of the check."""
    from scripts.production import development_roles

    now = datetime.now(timezone.utc)
    try:
        _check_worker_program(row, record, target)
        if not _label_is(target, "codex"):
            checked = check_move_target(target, now, repair=repair, account_config=account_config)
            if isinstance(checked, MoveRefused):
                kind = moves.MoveFailureKind.NO_USAGE if checked.quota else moves.MoveFailureKind.OTHER
                return SessionMoveRefused(row.id, checked.reason, failure_kind=kind)
            return checked.notices
        if not development_roles.is_test_kind(row.kind) and (role := _workers_role_refusal(target)):
            return SessionMoveRefused(row.id, role.reason)
        _ = _codex_move_target(target)
        credit = _codex_target_credit_block(target, now)
    except (AccountsError, OSError, ValueError) as error:
        return SessionMoveRefused(row.id, str(error))
    if isinstance(credit, CreditsOffTarget):
        return SessionMoveRefused(row.id, credit.reason, failure_kind=moves.MoveFailureKind.NO_USAGE)
    return ()


@dataclass(frozen=True)
class PaneWorkerMove:
    """The result of the move of one worker, and the notices of its account check."""

    row: staff.StaffRow
    outcome: SessionMoveOutcome
    notices: tuple[str, ...]


def _check_and_move_worker(row: staff.StaffRow, record: staff.StaffSnapshot, target: str, *, why: str,
                           account_config: conf.ConfigRead) -> PaneWorkerMove | SessionMoveRefused:
    """Check the account and move one worker. The caller keeps the progress record."""
    from scripts.production import staff

    checked = _check_pane_worker_target(row, record, target, repair=True, account_config=account_config)
    if isinstance(checked, SessionMoveRefused):
        return checked
    pane_moves = cast(PaneMoves, cast(object, import_module("scripts.accounts.pane_moves")))
    with _worker_moves_run():
        # Another move can change the worker while this move waits for the lock.
        record = staff.local_snapshot()
        current = record.by_id(row.id)
        if current is None:
            raise AccountsError(f"{row.name}: the worker row is unavailable")
        _check_worker_program(current, record, target)
        outcome = _move_worker_row(pane_moves, current, record, target, why or "by hand", cause="by hand", user_command=True)
    return PaneWorkerMove(current, outcome, checked)


@settings_report_scope()
def _move_pane_worker(row: staff.StaffRow, target: str, *, dry_run: bool, why: str, account_config: conf.ConfigRead,
                      retry_of: str = "") -> MoveStarted | MoveStartFailed | MoveDryRun | MoveRefused:
    """Move one worker as a move of all workers does. retry_of names the move that its Retry button continues."""
    from scripts.production import staff

    record = staff.local_snapshot()
    if dry_run:
        checked = _check_pane_worker_target(row, record, target, repair=False, account_config=account_config)
        if isinstance(checked, SessionMoveRefused):
            return MoveRefused(checked.reason)
        pane_moves = cast(PaneMoves, cast(object, import_module("scripts.accounts.pane_moves")))
        preview = _worker_move_preview(pane_moves, row, record, target, why) or "nothing to move"
        return MoveDryRun(row.id, (*checked, f"{row.name}: {preview}"))
    progress = _WorkerMoveProgress(record, target, why, "by hand", retry_of=retry_of, scope=moves.MoveScope.MEMBER)
    with ExitStack() as record_end:
        _ = record_end.callback(progress.end)
        progress.queue([row], record)
        progress.start(row, target)
        try:
            moved = _check_and_move_worker(row, record, target, why=why, account_config=account_config)
            if isinstance(moved, SessionMoveRefused):
                progress.finish(row, target, moved)
                return MoveRefused(moved.reason)
        except Exception as error:
            progress.finish(row, target, raised_worker_move(row.id, error))
            if isinstance(error, (OSError, ValueError)):
                # move() writes a second record for these errors.
                return MoveRefused(str(error))
            raise
        progress.finish(moved.row, target, moved.outcome)
    stdout, stderr, code = _move_output((moved.outcome,), moved.notices)
    return (MoveStartFailed if code else MoveStarted)(row.id, target, stdout, stderr, code)


@settings_report_scope()
def move_held_worker(member: staff.StaffId, target: str, *, why: str) -> SessionMoveOutcome:
    """Move a worker that paused or exited after a session move started. The record of the session move shows its progress."""
    from scripts.production import staff

    try:
        row = pane_move_worker(member, target)
        if row is None:
            return SessionMoveRefused(member, "the worker changed during the move; run the move again")
        moved = _check_and_move_worker(row, staff.local_snapshot(), target, why=why,
                                       account_config=read_account_settings(CURRENT_ACCOUNT_SETTINGS))
    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        return raised_worker_move(member, error)
    return moved.outcome if isinstance(moved, PaneWorkerMove) else moved


def _codex_move_target(label: str) -> SelectableCodexAccount:
    """Validate the account without preparing a worker restart."""
    label = note_file.canonical_label(label)
    refuse_default(label)
    home = _codex_account_home(label)
    expected = _account_note(label)
    if not isinstance(expected, ExpectedAccountLogin):
        failure = AccountNoteReadFailed if isinstance(expected, UnreadableAccountNote) and expected.read_failed else AccountsError
        raise failure(expected.problem)
    return SelectableCodexAccount(home, _codex_home_login(home), label)


def check_codex_target(label: str, workers_home: Path, *, repair: bool = True) -> SelectableCodexAccount:
    del workers_home
    target = _codex_move_target(label)
    problems = (_repair_shared_links if repair else _shared_repair_problems)(
        target.home, (accounts_home() / ".codex").absolute(), CODEX_SHARED, CODEX_ALWAYS_LINKED,
        write_through=CODEX_WRITE_THROUGH,
    )
    for problem in problems:
        account_anomaly(problem)
    return target


def codex_home_label(home: Path) -> str:
    """The account's note label, or its folder when the login has no note."""
    return agent_accounts.codex_home_role_label(home)


WorkerMoves = Literal["wait", "detach", "none"]


@dataclass(frozen=True)
class PendingWorkerMoves:
    """Accepted group requests await the end of a detached workers move."""

    requests: tuple[str, ...]


@dataclass(frozen=True)
class NoPendingWorkerMoves:
    """No detached workers move needs a retry."""


@dataclass(frozen=True)
class KeepWorkersRole:
    """Restart pending moves without changing the selected account."""


KEEP_WORKERS_ROLE = KeepWorkersRole()


class WorkerMovesDocument(TypedDict):
    requests: list[str]


def _workers_move_file() -> Path:
    return moves.store_file().with_name("workers_move.json")


def _workers_move_lock_path(purpose: Literal["run", "schedule"]) -> Path:
    return _workers_move_file().with_suffix(f".{purpose}.lock")


_worker_moves_run_lock: ContextVar[ExitStack | None] = ContextVar("worker_moves_run_lock", default=None)


@contextmanager
def _worker_moves_run() -> Generator[None]:
    with ExitStack() as stack:
        _ = stack.enter_context(_workers_move_lock("run"))
        token = _worker_moves_run_lock.set(stack)
        try:
            yield
        finally:
            _worker_moves_run_lock.reset(token)


@contextmanager
def worker_moves_remote_checks() -> Generator[None]:
    """Release the group run lock during a remote account check."""
    stack = _worker_moves_run_lock.get()
    if stack is None or role_map.is_role_map_host():
        yield
        return
    stack.close()
    token = _worker_moves_run_lock.set(None)
    try:
        yield
    finally:
        _ = stack.enter_context(_workers_move_lock("run"))
        _worker_moves_run_lock.reset(token)


@contextmanager
def hold_workers_move_for_stop() -> Generator[file_lock.LockResult]:
    """Reserve the workers move run lock without waiting."""
    with _workers_move_lock("run", wait=False) as held:
        yield held


@contextmanager
def _workers_move_lock(purpose: Literal["run", "schedule"], *, wait: bool = True) -> Generator[file_lock.LockResult]:
    path = _workers_move_lock_path(purpose)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file_lock.exclusive(path, wait=wait) as held:
        yield held


def _pending_workers_requests(
    journal: Sequence[moves.MoveEntry] | moves.ReadCurrentMoveJournal = moves.READ_CURRENT_MOVE_JOURNAL,
) -> dict[str, moves.RecordedMoveRequest]:
    pending: dict[str, moves.RecordedMoveRequest] = {}
    entries = moves.read_moves() if isinstance(journal, moves.ReadCurrentMoveJournal) else journal
    for entry in entries:
        if entry["subject"] != "workers":
            continue
        if entry["kind"] == "requested":
            pending[entry["move_id"]] = entry
        elif entry["move_id"] in pending:
            del pending[entry["move_id"]]
    return pending


def _read_pending_worker_moves() -> PendingWorkerMoves | NoPendingWorkerMoves:
    try:
        raw = cast(object, json.loads(_workers_move_file().read_text(encoding="utf-8")))
    except FileNotFoundError:
        return NoPendingWorkerMoves()
    if not isinstance(raw, dict):
        raise AccountsError("accounts: invalid pending workers move")
    requests = cast(dict[str, object], raw).get("requests")
    if not isinstance(requests, list) or not all(isinstance(value, str) for value in cast(list[object], requests)):
        raise AccountsError("accounts: invalid pending workers move requests")
    return PendingWorkerMoves(tuple(cast(list[str], requests)))


def _queue_worker_moves(
    label: str, journal: Sequence[moves.MoveEntry] | moves.ReadCurrentMoveJournal = moves.READ_CURRENT_MOVE_JOURNAL,
) -> None:
    requests = tuple(_pending_workers_requests(journal).values())
    saved = _read_pending_worker_moves()
    # Keep saved requests even when this pass has an older journal snapshot.
    accepted = list(saved.requests) if isinstance(saved, PendingWorkerMoves) else []
    boundary = next((index + 1 for index in range(len(requests) - 1, -1, -1)
                     if requests[index]["to"] == label), len(requests))
    accepted.extend(request["move_id"] for request in requests[:boundary] if request["move_id"] not in accepted)
    document = WorkerMovesDocument(requests=accepted)
    atomic_file.write_text_atomic(_workers_move_file(), json.dumps(document) + "\n", new_file_mode=0o600)


def unmoved_members(outcomes: Sequence[SessionMoveOutcome]) -> dict[str, str]:
    """Name the members that a group move did not move, with the reason."""
    from scripts.production import staff

    members = {outcome.session_id: outcome.reason for outcome in outcomes
               if isinstance(outcome, (stop_results.ResumePending, moves.MoveWaitingForRow))
               or isinstance(outcome, SessionMoveRefused) and outcome.returncode != 0}
    if not members:
        return {}
    try:
        record = staff.local_snapshot()
        return {record.qualified_name(row) if (row := record.by_member_reference(member)) else member: reason
                for member, reason in members.items()}
    except (OSError, ValueError, staff.StaffRefused, RecursionError):
        return members


def _complete_worker_move_requests(requests: tuple[str, ...], target: str,
                                   block: TargetCanWork | CreditsOffTarget, outcomes: Sequence[SessionMoveOutcome]) -> None:
    pending = _pending_workers_requests()
    home = str(_codex_account_home(target) if _label_is(target, "codex") else claude_account_dir(target))
    for identity in requests:
        request = pending.get(identity)
        if request is None:
            continue
        common = moves.MoveCommon(at=datetime.now(timezone.utc).isoformat(), tool=request["tool"],
                                  subject="workers", move_id=identity)
        if isinstance(block, CreditsOffTarget):
            moves.append_move(moves.FailedMove(**common, kind="failed", reason=block.reason))
        elif request["to"] == target:
            confirmed = moves.ConfirmedMove(**common, kind="confirmed", home=home)
            # An unconfirmed worker already runs on the target account.
            if unmoved := unmoved_members([outcome for outcome in outcomes if not (
                    isinstance(outcome, SessionMoveRefused) and outcome.reason in UnconfirmedMove)]):
                confirmed["unmoved"] = unmoved
            moves.append_move(confirmed)
        else:
            moves.append_move(moves.FailedMove(**common, kind="failed", reason=f"superseded by {target}"))


def _launch_worker_moves(label: str, why: str, *, cause: moves.MoveCause, user_command: bool) -> None:
    command = [str(SCRIPTS / "lib/py"), str(SCRIPTS / "accounts/accounts.py"), "move", "workers", label,
               "--follow-role", "--why", why, "--cause", cause, *(("--user-command",) if user_command else ())]
    try:
        if shutil.which("systemd-run") is None:
            _ = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
            return
        unit = "accounts-workers-move"
        if subprocess.run(["systemctl", "--user", "is-active", "--quiet", unit], check=False).returncode == 0:
            return
        started = subprocess.run(["systemd-run", "--user", "--collect", "--quiet", f"--unit={unit}", *command],
                                 capture_output=True, text=True, check=False)
    except OSError as error:
        raise WorkerMovesStartFailed(f"accounts: could not start the workers move: {error}") from error
    if started.returncode:
        raise WorkerMovesStartFailed(f"accounts: could not start the workers move: {started.stderr.strip()}")


def _start_worker_moves(
    label: str, why: str, *, cause: moves.MoveCause, user_command: bool,
    change: RoleMapChange | KeepWorkersRole = KEEP_WORKERS_ROLE,
    journal: Sequence[moves.MoveEntry] | moves.ReadCurrentMoveJournal = moves.READ_CURRENT_MOVE_JOURNAL,
) -> None:
    """Write the role and pending work under the final-check lock, then start one detached move."""
    with _workers_move_lock("schedule"):
        if isinstance(change, RoleMapChange):
            write_role_map(change)
        _queue_worker_moves(label, journal)
        _launch_worker_moves(label, why, cause=cause, user_command=user_command)


def resume_worker_moves(
    journal: Sequence[moves.MoveEntry] | moves.ReadCurrentMoveJournal = moves.READ_CURRENT_MOVE_JOURNAL,
) -> None:
    """Restart an unfinished handoff without replacing its role selection."""
    with _workers_move_lock("schedule"):
        pending = _read_pending_worker_moves()
        entries = moves.read_moves() if isinstance(journal, moves.ReadCurrentMoveJournal) else journal
        requests = _pending_workers_requests(entries)
        if isinstance(pending, NoPendingWorkerMoves) and not requests:
            return
        target = _current_workers_target()
        if isinstance(pending, NoPendingWorkerMoves):
            if not any(request["to"] == target for request in requests.values()):
                return
            _queue_worker_moves(target, entries)
        why = next((request["why"] for request in reversed(tuple(requests.values())) if request["to"] == target),
                   "retry workers move")
        # This replay is automatic: it never waits for a busy row.
        _launch_worker_moves(target, why, cause="auto", user_command=False)


def _swap_workers(label: str, *, dry_run: bool, why: str = "by hand",
                  cause: Literal["by hand", "refusal", "auto", "credits off"] = "by hand",
                  user_command: bool = False, included_only: bool = False, worker_moves: WorkerMoves = "wait",
                  worker_move_journal: Sequence[moves.MoveEntry] | moves.ReadCurrentMoveJournal = moves.READ_CURRENT_MOVE_JOURNAL,
                  ) -> WorkersSwapOutcome:
    """Check the live allowance before changing the workers account."""
    refuse_default(label)
    try:
        workers_home = _workers_home()
    except AccountsError:
        # An explicit swap can configure an unset/unavailable local workers role;
        # reading the authoritative map must still succeed before it proceeds.
        _ = read_role_map()
        workers_home = accounts_home() / ".codex"
    target = check_codex_target(label, workers_home, repair=not dry_run)
    account_label, target_home = target.label, target.home
    report = _codex_live(target_home)
    if report.problem:
        account_anomaly(f"{account_label} ({_codex_folder(target_home)}): {report.problem}")
    credits = agent_accounts.CreditsOff() if included_only else agent_accounts.codex_credits_setting(account_label)
    readiness = agent_accounts.codex_can_work(report, datetime.now(timezone.utc), credits)
    if isinstance(readiness, agent_accounts.CodexWorkExhausted):
        if included_only:
            raise AccountsError(f"accounts: {account_label} ({_codex_folder(target_home)}) has no included usage left; choose another account or wait for reset")
        reason = "and set not to use credits" if isinstance(credits, agent_accounts.CreditsOff) else "with no credits"
        raise AccountsError(f"accounts: {account_label} ({_codex_folder(target_home)}) is used up {reason}; choose another account or wait for reset")
    if isinstance(readiness, agent_accounts.CodexWorkUnknown):
        if not report.problem:
            account_anomaly(f"{account_label} ({_codex_folder(target_home)}): {readiness.problem}")
    if dry_run:
        preview = _preview_worker_moves(account_label, why)
        return WorkersSwapDryRun(preview.lines)
    try:
        if worker_moves == "detach":
            change = RoleMapChange("workers", account_label, why, datetime.now(timezone.utc).isoformat(), cause=cause)
            _start_worker_moves(account_label, why, cause=cause, user_command=user_command, change=change,
                                journal=worker_move_journal)
            return WorkersSwapStarted(())
        _ = _write_role("workers", account_label if _label_is(account_label, "codex") else label, why=why, cause=cause)
    except OSError as error:
        raise AccountsError(f"accounts: could not move the workers role: {error}") from error
    if worker_moves == "none":
        return WorkersSwapStarted(())
    moved = move_workers(account_label, why=why, follow_role=True, cause=cause, user_command=user_command)
    if isinstance(moved, MoveRefused):
        raise AccountsError(moved.reason)
    assert not isinstance(moved, GroupMoveDryRun)
    return WorkersSwapStarted(moved.outcomes)


def swap(role: str, label: str, *, dry_run: bool = False, why: str = "by hand",
         cause: Literal["by hand", "refusal", "auto", "credits off"] = "by hand",
         user_command: bool = False, included_only: bool = False, worker_moves: WorkerMoves = "wait",
         worker_move_journal: Sequence[moves.MoveEntry] | moves.ReadCurrentMoveJournal = moves.READ_CURRENT_MOVE_JOURNAL,
         ) -> SwapOutcome | WorkersSwapOutcome:
    """Move workers; included_only requires room without paid credits at the live check.

    "detach" writes the role, then moves the workers in their own process and returns at once.
    "none" writes the role only: the caller moves the workers.
    Only the user's swap command sets user_command.
    """
    _validate_role(role)
    if role == "workers":
        return _swap_workers(label, dry_run=dry_run, why=why, cause=cause, user_command=user_command,
                             included_only=included_only,
                             worker_moves=worker_moves, worker_move_journal=worker_move_journal)
    raise AccountsError(UNIT_ROLE_GONE)


def _is_known_private(name: str) -> bool:
    return (
        name in KNOWN_PRIVATE_NAMES
        or name.startswith("daemon-auth-")
        or name.startswith(".oauth_refresh.lock")
        or name.startswith(".claude.json.tmp.")
        or name.startswith(".claude.json.mcp-backup-")
        # Earlier code left this file in the account folder.
        or name == ".mcp-repair.lock"
        or name == ".claude.json.lock"
    )


def sweep_claude_temp_files(now: datetime, *, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> None:
    """Remove old regular temporary files without following links."""
    account_config = read_account_settings(account_config)
    home = accounts_home()
    folders = [home]
    stale_before = (now - timedelta(days=account_config.whole("temporary_file_age_days"))).timestamp()
    for folder in folders:
        try:
            descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            continue
        try:
            with os.scandir(descriptor) as entries:
                for entry in entries:
                    try:
                        if (folder == home and re.fullmatch(r"\.claude[1-9][0-9]*", entry.name)
                                and entry.is_dir(follow_symlinks=False)):
                            folders.append(folder / entry.name)
                        if not entry.name.startswith(".claude.json.tmp."):
                            continue
                        metadata = os.lstat(entry.name, dir_fd=descriptor)
                        if stat.S_ISREG(metadata.st_mode) and metadata.st_mtime < stale_before:
                            os.unlink(entry.name, dir_fd=descriptor)
                    except OSError:
                        continue
        except OSError:
            continue
        finally:
            try:
                os.close(descriptor)
            except OSError:
                pass


def _unclassified(config_dir: Path) -> tuple[str, ...]:
    try:
        names = (
            entry.name
            for entry in config_dir.iterdir()
            if entry.name not in SHARED
            and not _is_known_private(entry.name)
        )
        return tuple(sorted(names))
    except OSError:
        return ()


@dataclass(frozen=True)
class UnreadableMcpConfiguration:
    """No comparison can be made from this configuration."""

    path: Path
    reason: str


@dataclass(frozen=True)
class MissingMcpFile:
    """Claude has not created a configuration file yet."""


@dataclass(frozen=True)
class ExistingMcpFile:
    """The original text and permissions to preserve during a repair."""

    text: str
    mode: int


@dataclass(frozen=True)
class ReadMcpConfiguration:
    names: frozenset[str]
    file: ExistingMcpFile | MissingMcpFile
    global_names: frozenset[str] = frozenset()
    projects: tuple[ProjectMcpServers, ...] = ()
    global_definitions: dict[str, object] = field(default_factory=dict)
    configuration: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class ProjectMcpServers:
    """The effective servers for sessions launched in this project."""

    path: str
    names: frozenset[str]
    definitions: dict[str, object] = field(default_factory=dict)


McpDirection = Literal["off", "on"]


@dataclass(frozen=True)
class McpServerDifference:
    """The scopes where one server changes in one direction."""

    server: str
    direction: McpDirection
    projects: tuple[str, ...]


@dataclass(frozen=True)
class McpServerDifferences:
    entries: tuple[McpServerDifference, ...] = ()


@dataclass(frozen=True)
class McpConfigurationInspection:
    """The comparison and faults from inspecting both configurations safely."""

    differences: McpServerDifferences
    account_is_safe_to_inspect: bool
    baseline_problems: tuple[UnreadableMcpConfiguration, ...]
    account_problems: tuple[UnreadableMcpConfiguration, ...]
    baseline: ReadMcpConfiguration | UnreadableMcpConfiguration
    account: ReadMcpConfiguration | UnreadableMcpConfiguration


def _mcp_server_names(config_file: Path, project: Path) -> ReadMcpConfiguration | UnreadableMcpConfiguration:
    try:
        with config_file.open(encoding="utf-8") as stream:
            source = ExistingMcpFile(stream.read(), stat.S_IMODE(os.fstat(stream.fileno()).st_mode))
        configuration = read_json_object(io.StringIO(source.text))
    except FileNotFoundError:
        # Claude can start without a configuration file.
        return ReadMcpConfiguration(frozenset(), MissingMcpFile())
    except (OSError, ValueError, TypeError) as error:
        return UnreadableMcpConfiguration(config_file, str(error))
    return _mcp_configuration(configuration, project, source)


def _mcp_configuration(configuration: dict[str, object], project: Path,
                       source: ExistingMcpFile | MissingMcpFile) -> ReadMcpConfiguration:
    """Resolve effective server definitions once for readers and repairs."""
    def definitions(servers: object) -> dict[str, object]:
        return {name: value for name, value in cast(dict[object, object], servers).items()
                if isinstance(name, str)} if isinstance(servers, dict) else {}
    global_definitions = definitions(configuration.get("mcpServers", {}))
    global_names = frozenset(global_definitions)
    raw_projects = configuration.get("projects", {})
    projects: list[ProjectMcpServers] = []
    if isinstance(raw_projects, dict):
        for path, local in cast(dict[object, object], raw_projects).items():
            if not isinstance(path, str) or not isinstance(local, dict):
                continue
            values = cast(dict[str, object], local)
            local_definitions = definitions(values.get("mcpServers", {}))
            active = set(global_names) | local_definitions.keys()
            disabled = values.get("disabledMcpServers", [])
            if isinstance(disabled, list):
                active.difference_update(name for name in cast(list[object], disabled) if isinstance(name, str))
            projects.append(ProjectMcpServers(path, frozenset(active), local_definitions))
    home_names = next((scope.names for scope in projects if scope.path == str(project.resolve())), global_names)
    return ReadMcpConfiguration(home_names, source, global_names, tuple(projects), global_definitions, configuration)


def _mcp_differences(baseline: ReadMcpConfiguration | UnreadableMcpConfiguration,
                     current: ReadMcpConfiguration | UnreadableMcpConfiguration, directory: Path) -> McpServerDifferences:
    if not isinstance(baseline, ReadMcpConfiguration) or not isinstance(current, ReadMcpConfiguration):
        return McpServerDifferences()
    baseline_projects = {scope.path: scope.names for scope in baseline.projects}
    current_projects = {scope.path: scope.names for scope in current.projects}
    homes = {str(main_config_dir().resolve()), str(directory.resolve())}
    comparisons = [("~", baseline.names, current.names), *((path, baseline_projects.get(path, baseline.global_names),
        current_projects.get(path, current.global_names)) for path in sorted(baseline_projects.keys() | current_projects.keys())
        if path not in homes)]
    projects: dict[tuple[str, McpDirection], list[str]] = {}
    for path, before, after in comparisons:
        for server in before - after:
            projects.setdefault((server, "off"), []).append(path)
        for server in after - before:
            projects.setdefault((server, "on"), []).append(path)
    return McpServerDifferences(tuple(McpServerDifference(server, direction, tuple(paths))
        for (server, direction), paths in sorted(projects.items())))


def _inspect_mcp_configuration(directory: Path) -> McpConfigurationInspection:
    baseline = _mcp_server_names(agent_accounts.claude_config_file(main_config_dir()), main_config_dir())
    config_file = directory / ".claude.json"
    account_is_safe_to_inspect = True
    current = _mcp_server_names(config_file, main_config_dir())
    return McpConfigurationInspection(
        _mcp_differences(baseline, current, directory), account_is_safe_to_inspect,
        (baseline,) if isinstance(baseline, UnreadableMcpConfiguration) else (),
        (current,) if account_is_safe_to_inspect and isinstance(current, UnreadableMcpConfiguration) else (),
        baseline, current,
    )


def mcp_projects(label: str, server: str, direction: McpDirection) -> tuple[str, ...]:
    """Read the differing scopes without changing either configuration."""
    directory = account_dir(label)
    inspection = _inspect_mcp_configuration(directory)
    for configuration in (*inspection.baseline_problems, *inspection.account_problems):
        raise AccountsError(f"accounts: cannot read MCP configuration {configuration.path}: {configuration.reason}")
    return next((entry.projects for entry in inspection.differences.entries
                 if entry.server == server and entry.direction == direction), ())


def mcp_repair(label: str, server: str) -> None:
    """Match one server's effective project settings to the shared baseline."""
    directory = account_dir(label)
    config_file = directory / ".claude.json"
    with file_lock.claude_config_lock(config_file):
        inspection = _inspect_mcp_configuration(directory)
        for fault in (*inspection.baseline_problems, *inspection.account_problems):
            raise AccountsError(f"accounts: cannot read MCP configuration {fault.path}: {fault.reason}")
        baseline, current = inspection.baseline, inspection.account
        if not isinstance(baseline, ReadMcpConfiguration) or not isinstance(current, ReadMcpConfiguration):
            return
        source = current.file
        differences = [entry for entry in inspection.differences.entries if entry.server == server]
        if not differences:
            return
        configuration = current.configuration
        raw_globals = configuration.get("mcpServers", {})
        if not isinstance(raw_globals, dict):
            raise AccountsError("accounts: MCP servers must be an object; no configuration changed")
        global_servers = dict(cast(dict[str, object], raw_globals))
        if server in baseline.global_definitions:
            global_servers[server] = baseline.global_definitions[server]
        else:
            _ = global_servers.pop(server, None)
        configuration["mcpServers"] = global_servers
        current = _mcp_configuration(configuration, main_config_dir(), source)
        differences = [entry for entry in _mcp_differences(baseline, current, directory).entries
                       if entry.server == server]
        raw_projects = configuration.setdefault("projects", {})
        if not isinstance(raw_projects, dict):
            raise AccountsError("accounts: MCP projects must be an object; no configuration changed")
        projects = cast(dict[str, object], raw_projects)
        for entry in differences:
            for scope in entry.projects:
                project = str(main_config_dir().resolve()) if scope == "~" else scope
                raw_local = projects.setdefault(project, {})
                if not isinstance(raw_local, dict):
                    raise AccountsError("accounts: MCP project must be an object; no configuration changed")
                local = cast(dict[str, object], raw_local)
                raw_disabled = local.get("disabledMcpServers", [])
                raw_servers = local.get("mcpServers", {})
                if not isinstance(raw_disabled, list) or not isinstance(raw_servers, dict):
                    raise AccountsError("accounts: invalid MCP project settings; no configuration changed")
                disabled = [name for name in cast(list[object], raw_disabled) if name != server]
                servers = dict(cast(dict[str, object], raw_servers))
                if entry.direction == "off":
                    definitions = dict(baseline.global_definitions)
                    for baseline_project in baseline.projects:
                        if baseline_project.path == project:
                            definitions.update(baseline_project.definitions)
                    servers[server] = definitions[server]
                else:
                    disabled.append(server)
                    _ = servers.pop(server, None)
                local["disabledMcpServers"] = disabled
                local["mcpServers"] = servers
        repaired = json.dumps(configuration, indent=2) + "\n"
        if isinstance(source, MissingMcpFile):
            if not atomic_file.create_text_atomic(config_file, repaired):
                raise AccountsError("accounts: MCP configuration changed during repair; rerun the command")
            return
        if config_file.read_text(encoding="utf-8") != source.text:
            raise AccountsError("accounts: MCP configuration changed during repair; rerun the command")
        backup = config_file.with_name(config_file.name + ".mcp-backup-"
            + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"))
        if not atomic_file.create_text_atomic(backup, source.text):
            raise AccountsError("accounts: MCP backup already exists; no configuration changed")
        backup.chmod(source.mode)
        atomic_file.write_text_atomic(config_file, repaired)


def _existing_named_accounts() -> list[NamedAccount]:
    try:
        children = accounts_home().iterdir()
    except OSError:
        return []
    accounts: list[NamedAccount] = []
    for child in children:
        label = claude_config_label(child)
        if child.name.startswith(".") and re.fullmatch(r"claude[1-9][0-9]*", label):
            accounts.append(NamedAccount(label, child))
    return sorted(accounts, key=lambda account: _label_number(account.label))


def _status_for(config_dir: Path, folder: str, named: NamedAccount, problems: list[str],
                state_source: ObservedStateCause | NoObservedStateCause = NO_OBSERVED_STATE_CAUSE,
                note_source: ObservedStateCause | NoObservedStateCause = NO_OBSERVED_STATE_CAUSE) -> AccountStatus:
    mcp = _inspect_mcp_configuration(config_dir)
    # A named folder keeps its own label whatever login it holds; `problems` names a mismatch.
    label = named.label
    login = ""
    if mcp.account_is_safe_to_inspect:
        identity = account_identity(config_dir)
        if isinstance(identity, (agent_accounts.NumberedAccount, agent_accounts.UnnotedLogin)):
            login = identity.login
            if isinstance(identity, agent_accounts.UnnotedLogin):
                problems.append(unnoted_home_line(config_dir, identity.login))
        unclassified = _unclassified(config_dir)
    else:
        unclassified = ()
    return AccountStatus(
        folder=folder,
        config_dir=config_dir,
        is_named_account=True,
        is_set_up=True,
        account_is_safe_to_inspect=mcp.account_is_safe_to_inspect,
        label=label,
        login=login,
        role="",
        problems=tuple(problems),
        unclassified=unclassified,
        mcp_differences=mcp.differences,
        state_source=state_source,
        note_source=note_source,
        mcp_baseline_problems=mcp.baseline_problems,
    )


def _label_number(label: str) -> int:
    parsed = note_file.parse_account_label(label)
    if not isinstance(parsed, note_file.NumberedAccountLabel):
        raise AccountsError(f"accounts: {label} is not a numbered account label")
    return parsed.number


def _noted_labels() -> set[str]:
    """Every `claudeN` label that has an account note, with or without a folder."""
    return {
        note.label for note in note_file.read_notes() if note.tool == "claude"
    }


def claude_status_labels() -> frozenset[str]:
    """List the Claude labels on the Accounts page without checking sign-in."""
    return frozenset(_noted_labels() | {named.label for named in _existing_named_accounts()})


def account_statuses() -> list[AccountStatus]:
    """Inspect numbered folders and show noted accounts not yet set up."""
    statuses: list[AccountStatus] = []
    on_disk = {named.label: named for named in _existing_named_accounts()}
    for label in sorted({*on_disk, *_noted_labels()}, key=_label_number):
        folder = f"~/.claude{_label_number(label)}"
        named = on_disk.get(label)
        if named is not None:
            inspection = account_directory_readiness(label)
            statuses.append(_status_for(named.dir, folder, named, list(inspection.problems), inspection.state_source, inspection.note_source))
            continue
        statuses.append(AccountStatus(
            folder=folder,
            config_dir=account_dir(label),
            is_named_account=True,
            is_set_up=False,
            account_is_safe_to_inspect=True,
            label=label,
            login="",
            role=NO_VALUE,
            problems=(),
            unclassified=(),
            mcp_differences=McpServerDifferences(),
        ))
    return statuses


@dataclass(frozen=True)
class StoredClaudeLoginDate:
    label: str
    at: datetime


def _stored_claude_login_end(usage: usage_store.StoredUsage | None) -> agent_accounts.LoginEndKnown | agent_accounts.LoginEndUnknown:
    return agent_accounts.login_end_from_iso(usage.get("login_ends_at") if usage is not None else None)


def read_stored_claude_login_dates() -> tuple[StoredClaudeLoginDate, ...]:
    """Read dates for the current logins in numbered Claude folders."""
    stored = usage_store.load()
    dates: list[StoredClaudeLoginDate] = []
    for named in _existing_named_accounts():
        login = agent_accounts.claude_on_disk(named.dir).email
        if login and isinstance(end := _stored_claude_login_end(stored.get(usage_store.key("Claude", login))),
                                agent_accounts.LoginEndKnown):
            dates.append(StoredClaudeLoginDate(named.label, end.at))
    return tuple(dates)


def codex_statuses(workers_home: Path) -> list[CodexStatus]:
    """Every listed home, then unheld noted accounts whose home is not listed."""
    statuses: list[CodexStatus] = []
    homes = agent_accounts.codex_homes(workers_home)
    workers_login = _codex_home_login(workers_home).casefold()
    for home in homes:
        folder = _codex_folder(home)
        safe = not home.is_symlink() and not (home / "auth.json").is_symlink()
        login = _codex_home_login(home)
        if home == accounts_home() / ".codex" and not login:
            continue
        label = codex_home_label(home)
        match = re.fullmatch(r"\.codex([1-9][0-9]*)", home.name) if home.parent == accounts_home() else None
        inspection = (_inspect_codex_home(label, home, workers_home) if _label_is(label, "codex")
            else CodexHomeInspection(tuple(_check_default_codex_home(workers_home))) if home == accounts_home() / ".codex"
            else CodexHomeInspection(()))
        problems = list(inspection.problems)
        if login and not _label_is(label, "codex"):
            problems.append(unnoted_home_line(home, login))
        state_source = inspection.state_source
        if match and not login:
            intended = note_file.NumberedAccountLabel("codex", int(match.group(1))).label
            expected = _account_note(intended)
            hint = intended if isinstance(expected, ExpectedAccountLogin) else label
            diagnostic = f"accounts: sign in as {hint} at {folder}"
            problems.append(diagnostic)
            if isinstance(state_source, NoObservedStateCause):
                state_source = ObservedStateCause(diagnostic, ProblemCauseKey("signed out", CauseAccount(intended), CauseFile(str(home))))
        unclassified: tuple[str, ...] = ()
        if match and safe:
            try:
                unclassified = tuple(sorted(entry.name for entry in home.iterdir()
                    if entry.name not in CODEX_SHARED and entry.name not in CODEX_PRIVATE_NAMES))
            except OSError as error:
                problem = f"accounts: could not inspect {home}: {error}"
                if problem not in problems:
                    problems.append(problem)
        expected = _account_note(label) if _label_is(label, "codex") else ExpectedAccountLogin(login)
        note_source = _note_source(label, expected) if isinstance(expected, (MissingAccountNote, UnreadableAccountNote)) else NO_OBSERVED_STATE_CAUSE
        statuses.append(CodexStatus(
            folder, home, True, safe, NO_VALUE if label == login else label, login,
            CODEX_ROLE if home == workers_home or login and login.casefold() == workers_login else "spare", tuple(problems), unclassified, note_source=note_source, state_source=state_source,
        ))
    by_login: dict[str, int] = {}
    unique: list[CodexStatus] = []
    for status in statuses:
        key = status.login.casefold()
        if key and key in by_login:
            index = by_login[key]
            previous = unique[index]
            preferred = min((previous, status), key=lambda row: (
                row.home.name != f".{row.label}", row.home.name == ".codex", str(row.home)))
            unique[index] = replace(preferred,
                problems=tuple(dict.fromkeys((*previous.problems, *status.problems))),
                unclassified=tuple(sorted(set(previous.unclassified) | set(status.unclassified))),
                homes_with_same_login=tuple(sorted({previous.home, status.home, *previous.homes_with_same_login})))
        else:
            if key:
                by_login[key] = len(unique)
            unique.append(status)
    statuses = unique
    held_logins = set(by_login)
    noted = sorted(
        (note.label for note in note_file.read_notes() if note.tool == "codex"),
        key=lambda stem: _label_number(stem),
    )
    for label in noted:
        home = _codex_account_home(label)
        expected = _account_note(label)
        if home in homes or (
            isinstance(expected, ExpectedAccountLogin) and expected.login.casefold() in held_logins
        ):
            continue
        inspection = (_inspect_codex_home(label, home, workers_home)
            if os.path.lexists(home) else CodexHomeInspection(()))
        statuses.append(CodexStatus(
            f"~/{home.name}", home, False, not home.is_symlink(), label, "", NO_VALUE, inspection.problems, (),
            state_source=inspection.state_source,
        ))
    return statuses


def _codex_live(home: Path) -> agent_accounts.Report:
    import asyncio  # Only a live Codex read needs it; a launch starts faster without it.
    return asyncio.run(agent_accounts.codex_live(home))


def _stored_time(text: str) -> datetime | None:
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return None
    return value if value.tzinfo is not None else None


def _read_at(usage: usage_store.StoredUsage | None) -> datetime | None:
    """When the oldest of a login's stored windows was read. None when it has no weekly window."""
    if usage is None or "weekly" not in usage:
        return None
    windows = [usage["weekly"], *([usage["five_hour"]] if "five_hour" in usage else [])]
    times = [_stored_time(window["at"]) for window in windows]
    return None if None in times else min(time for time in times if time is not None)


def _is_stale(usage: usage_store.StoredUsage | None, now: datetime, *, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> bool:
    account_config = read_account_settings(account_config)
    read = _read_at(usage)
    return read is None or now - read > timedelta(minutes=account_config.whole("usage_stale_minutes"))


@dataclass(frozen=True)
class RefreshStaleUsage:
    """Refresh signed-in accounts whose last good usage reading is stale."""


@dataclass(frozen=True)
class StoredUsageOnly:
    """Observe saved usage and roles without starting processes or networking."""


@dataclass(frozen=True)
class AccountsPageUsage(StoredUsageOnly):
    """Read account and session observations from Herdr upkeep."""

    legacy_claude_home: agent_accounts.ClaudeConfigHome | None = None


@dataclass(frozen=True)
class RefreshResetUsage:
    """Refresh the destination if its quota predates the reset."""

    label: str
    reset: datetime
    fable: bool


UsageSource = RefreshStaleUsage | StoredUsageOnly | RefreshResetUsage
REFRESH_STALE_USAGE = RefreshStaleUsage()


def _stored_usage(
    statuses: list[AccountStatus], codex: list[CodexStatus], now: datetime,
    source: UsageSource = REFRESH_STALE_USAGE, *, problems: list[StatusProblem], represented_stderr: set[str],
 account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> dict[str, usage_store.StoredUsage]:
    """Each login's stored readings. A login with none read lately is read live first, all at once."""
    account_config = read_account_settings(account_config)
    stored = usage_store.load()
    if isinstance(source, StoredUsageOnly):
        return stored

    def needs_refresh(label: str, usage: usage_store.StoredUsage | None) -> bool:
        if isinstance(source, RefreshResetUsage):
            if label != source.label:
                return False
            read = _read_at(usage)
            if read is None or read < source.reset:
                return True
            weekly = usage.get("weekly") if usage is not None else None
            if weekly is None or not _is_current(weekly, now):
                return True
            if source.fable:
                window = usage.get("weekly_fable") if usage is not None else None
                observed = _stored_time(window["at"]) if window is not None else None
                if window is None or observed is None or observed < source.reset or not _is_current(window, now):
                    return True
        return _is_stale(usage, now, account_config=account_config)

    stale = [
        status.config_dir for status in statuses
        if status.login and needs_refresh(status.label, stored.get(usage_store.key("Claude", status.login)))
    ]
    stale_codex = [status.home for status in codex
                   if status.login and (needs_refresh(status.label, stored.get(usage_store.key("Codex", status.login)))
                       or isinstance(source, RefreshStaleUsage)
                       and _credit_reading(stored.get(usage_store.key("Codex", status.login),
                           usage_store.StoredUsage()), now, account_config=account_config).in_use == "stale")]
    if stale or stale_codex:
        with ThreadPoolExecutor() as pool:
            reads: list[tuple[Future[agent_accounts.Report],
                              agent_accounts.ClaudeDirectorySource | agent_accounts.CodexHomeSource, str]] = [
                     (pool.submit(agent_accounts.claude_live, status.config_dir),
                      agent_accounts.ClaudeDirectorySource(status.config_dir), status.login)
                     for status in statuses if status.config_dir in stale]
            reads.extend((pool.submit(_codex_live, status.home),
                          agent_accounts.CodexHomeSource(status.home), status.login)
                         for status in codex if status.home in stale_codex)
            reports: list[agent_accounts.Report] = []
            for read, directory, login in reads:
                report = replace(read.result(), source=directory,
                    last_known_login=agent_accounts.KnownUsageLogin(login))
                reports.append(report)
                for warning in report.store_warnings:
                    _observe_status_problem(_usage_store_problem(report, warning, [*statuses, *codex], now),
                                            (agent_accounts.usage_store_warning_line(warning),))
        for report in reports:
            startup = report.codex_startup
            if isinstance(startup, agent_accounts.CodexStartupFailure):
                for index, status in enumerate(codex):
                    if status.home == startup.home:
                        codex[index] = replace(status, startup=startup, problems=(*status.problems, startup.problem))
        pending_warnings = [(report, warning) for report in reports for warning in report.store_warnings]
        for report, warning in pending_warnings:
            _observe_status_problem(_usage_store_problem(report, warning, [*statuses, *codex], now),
                                    (agent_accounts.usage_store_warning_line(warning),))
        represented_stderr.update(agent_accounts.usage_store_warning_line(warning) for _, warning in pending_warnings)
        try:
            usage_store.save(reports, now)
        except (OSError, ValueError) as error:
            # Retain the failure before recovery work, which can also fail.
            failed_saves = [
                (report, agent_accounts.UsageSaveFailed("; ".join(dict.fromkeys([
                    *(warning.reason for warning in report.store_warnings if isinstance(warning, agent_accounts.UsageSaveFailed)),
                    str(error)])))) for report in reports]
            for report, warning in failed_saves:
                _observe_status_problem(_usage_store_problem(report, warning, [*statuses, *codex], now),
                    included_raw=tuple(agent_accounts.usage_store_warning_line(prior) for prior in report.store_warnings
                                       if isinstance(prior, agent_accounts.UsageSaveFailed)))
            _ = usage_store.merge(stored, reports, now)
            pending_warnings = [(report, warning) for report, warning in pending_warnings
                                if isinstance(warning, agent_accounts.UsageClaimFailed)] + failed_saves
        else:
            diagnostics = _status_diagnostics.get()
            if isinstance(diagnostics, StatusDiagnostics):
                for report in reports:
                    diagnostics.recover_save(report)
            # A read failure after this point must not claim the good save failed.
            stored = usage_store.load()
            # The final save recovers a failed per-read save, but cannot restore a missed hold.
            pending_warnings = [(report, warning) for report, warning in pending_warnings
                                if isinstance(warning, agent_accounts.UsageClaimFailed)]
        for report, warning in pending_warnings:
            problem = _usage_store_problem(report, warning, [*statuses, *codex], now)
            problems.append(problem)
            _observe_status_problem(problem, (agent_accounts.usage_store_warning_line(warning),))
    return stored


def _usage_store_problem(report: agent_accounts.Report, warning: agent_accounts.UsageStoreWarning,
                         statuses: list[AccountStatus | CodexStatus], at: datetime) -> StatusProblem:
    directory = report.source
    subject = next((_status_subject(status) for status in statuses
        if (isinstance(directory, agent_accounts.ClaudeDirectorySource) and isinstance(status, AccountStatus)
            and status.config_dir == directory.directory)
        or (isinstance(directory, agent_accounts.CodexHomeSource) and isinstance(status, CodexStatus)
            and status.home == directory.home)), report.tool)
    claim_failed = isinstance(warning, agent_accounts.UsageClaimFailed)
    return StatusProblem(subject,
        "usage store read continued without a hold" if claim_failed else "usage store reading not saved",
        ProblemCause("usage claim" if claim_failed else "usage save",
            f"{warning.reason}; read at {at.astimezone(user_zone()):%Y-%m-%d %H:%M %Z}",
            CauseFile(str(directory.directory if isinstance(directory, agent_accounts.ClaudeDirectorySource)
                          else directory.home if isinstance(directory, agent_accounts.CodexHomeSource)
                          else usage_store.store_file()))),
        ProblemStep("check the usage store file and its permissions; run accounts.py status again"))


def _is_current(window: usage_store.StoredWindow, now: datetime) -> bool:
    """Whether a stored window still describes now. One that has ended says nothing about the one after it."""
    if not window["resets"]:
        return True
    resets = _stored_time(window["resets"])
    return resets is not None and resets > now


@dataclass(frozen=True)
class StatusUnavailable:
    """No usable value; cell retains the table's reason or dash."""
    cell: str = NO_VALUE


@dataclass(frozen=True)
class WeeklyNotReadSince:
    """The last reading predates a weekly reset; it cannot describe this week's allowance."""

    read_at: datetime
    reason: agent_accounts.StaleTokenSkip | agent_accounts.NoWeeklyReadSkip


@dataclass(frozen=True)
class NoRoleCount:
    """A spare account has no role membership to count."""


@dataclass(frozen=True)
class UnknownRoleCounts:
    """An unreadable Claude session registry prevents a complete count."""


@dataclass(frozen=True)
class RoleSessionCounts:
    """Distinct members of one role, grouped by activity."""

    busy: int
    idle: int
    paused: int
    exited: int

    @property
    def total(self) -> int:
        return self.busy + self.idle + self.paused + self.exited


class RoleSessionCountsDocument(TypedDict):
    busy: int
    idle: int
    paused: int
    exited: int
    total: int


class UnknownRoleCountsDocument(TypedDict):
    state: Literal["unknown"]
    reason: Literal["Claude session registry unreadable"]


class AccountSessionDocument(TypedDict):
    session: str
    state: session_state.SessionState


@dataclass(frozen=True)
class NamedSession:
    """The local session's name, activity, and code mode."""

    name: str
    state: session_state.SessionState
    in_code_mode: bool = False


MODEL_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")
MODEL_ROLES = ("producers", "showrunners", "units", "workers")
DOCUMENT_ROLES = ("designer", "reviewer")


def effort_rank(effort: str) -> int:
    """Place an effort from least to most, with an unknown effort at the end."""
    return MODEL_EFFORTS.index(effort) if effort in MODEL_EFFORTS else len(MODEL_EFFORTS)


@dataclass(frozen=True)
class ObservedSessionModel:
    """A full model ID and effort from the live session or its launch."""

    model: str
    effort: str


@dataclass(frozen=True)
class SessionModelUnknown:
    """The session lacks a full model ID or a known effort."""


class CodexBeforeFirstTurn(SessionModelUnknown):
    """The verified rollout has no profile from this process yet."""


@dataclass(frozen=True)
class SavedSessionExit:
    """The staff row holds the exit of a session with no process."""


CountedSessionModel = ObservedSessionModel | SavedSessionExit
SessionModel = CountedSessionModel | SessionModelUnknown


@dataclass
class ModelSessionNames:
    """Names of the local sessions in a model count."""

    names: list[str] = field(default_factory=list)

    def extend(self, other: ModelSessionNames) -> None:
        self.names.extend(other.names)

    def display_lines(self) -> tuple[str, ...]:
        return tuple(sorted(self.names, key=lambda name: (name.casefold(), name)))


@dataclass(frozen=True)
class WeeklyQuota:
    """A weekly percentage and its reset, when the provider supplies one."""

    left: float
    resets_at: datetime | StatusUnavailable


def stored_weekly_quotas(now: datetime, *, source: AccountsPageUsage | None = None) -> dict[str, WeeklyQuota]:
    """Read weekly quota for current sign-ins without counting sessions or refreshing usage."""
    usage = usage_store.load()
    if not usage:
        return {}
    account_config = read_account_settings(CURRENT_ACCOUNT_SETTINGS)
    if source is not None:
        saved = _read_accounts_page_observation()
        claude, codex = saved.claude, saved.codex
    else:
        with role_map.stored_role_map():
            claude = account_statuses()
            try:
                workers_home = _status_workers_account().home
            except AccountsError:
                workers_home = accounts_home() / ".codex"
            codex = codex_statuses(workers_home)
    return weekly_quotas(
        _status_row(status, usage.get(usage_store.key(tool, status.login)), now, (), account_config=account_config)
        for tool, statuses in (("Claude", claude), ("Codex", codex)) for status in statuses
    )


class CodexWeeklyFreshness(Enum):
    """Whether the status read found a fresh Codex weekly window."""

    FRESH = auto()
    NO_FRESH_WINDOW = auto()


@dataclass(frozen=True)
class FableObservationTime:
    """The time and reset of the cached Fable percent."""

    at: datetime
    reset: datetime | note_file.NoResetKnown


@dataclass(frozen=True)
class NoRunningSessionStart:
    """No live session on this account has a known start time."""


@dataclass(frozen=True)
class StatusRow:
    """One account's values, shared by the table and JSON renderers."""
    label: str
    tool: Literal["claude", "codex"]
    folder: str
    login: str
    roles: tuple[str, ...]
    weekly_left_percent: float | StatusUnavailable | WeeklyNotReadSince
    resets_at: datetime | StatusUnavailable
    credits: float | Literal["unlimited"] | StatusUnavailable
    on_credits: str
    use_credits: bool
    read_at: datetime | StatusUnavailable
    read_outcome: agent_accounts.UsageReadOutcome
    attempted_at: datetime | StatusUnavailable
    usage_read_pending: bool = field(default=False, kw_only=True)
    role_counts: tuple[RoleSessionCounts | NoRoleCount | UnknownRoleCounts, ...] = ()
    role_counts_by_machine: dict[str, dict[str, RoleSessionCountsDocument]] = field(default_factory=dict)
    selected_roles: tuple[str, ...] = ()
    sessions: tuple[AccountSessionDocument, ...] = ()
    login_ends_at: agent_accounts.LoginEndKnown | agent_accounts.LoginEndUnknown = field(default_factory=agent_accounts.LoginEndUnknown)
    models_by_role: dict[str, Counter[CountedSessionModel]] = field(default_factory=dict)
    inherited_roles: tuple[ClaudeGroup, ...] = ()
    model_names_by_role: dict[str, dict[SessionModel, ModelSessionNames]] = field(default_factory=dict)
    # The read fills this field only for local sessions and only with include_models=True.
    named_sessions_by_role: dict[str, tuple[NamedSession, ...]] = field(default_factory=dict)
    fable_left_percent: float | StatusUnavailable = field(default_factory=StatusUnavailable)
    limit_reset_count: int | StatusUnavailable = field(default_factory=StatusUnavailable)
    fable_reset_count: int | StatusUnavailable = field(default_factory=StatusUnavailable, kw_only=True)
    codex_work_readiness: agent_accounts.CodexWorkReadiness = field(
        default_factory=lambda: agent_accounts.CodexWorkUnknown("no stored Codex reading"))
    has_running_claude_session: bool = False
    codex_weekly_freshness: CodexWeeklyFreshness = CodexWeeklyFreshness.NO_FRESH_WINDOW
    stored_weekly_reset: datetime | NoResetKnown = field(default_factory=NoResetKnown)
    credit_read_at: datetime | StatusUnavailable = field(default_factory=StatusUnavailable)
    claude_credits: agent_accounts.ClaudeCreditUsage | agent_accounts.NoClaudeCreditReading = field(
        default_factory=agent_accounts.NoClaudeCreditReading)
    claude_credit_use: agent_accounts.CreditUseSetting = field(default_factory=agent_accounts.CreditsOff)
    claude_credit_read_at: datetime | StatusUnavailable = field(default_factory=StatusUnavailable)
    fable_observation_time: FableObservationTime | StatusUnavailable = field(default_factory=StatusUnavailable)
    running_since: datetime | NoRunningSessionStart = field(default_factory=NoRunningSessionStart)
    codex_homes_with_same_login: tuple[Path, ...] = ()


def weekly_quotas(rows: Iterable[StatusRow]) -> dict[str, WeeklyQuota]:
    return {row.label: WeeklyQuota(row.weekly_left_percent, row.resets_at)
            for row in rows if isinstance(row.weekly_left_percent, (int, float))}


@dataclass(frozen=True)
class FirstNextMoveEntries:
    """Each group maps to its first queued entry."""
    entries: dict[next_moves.NextMoveGroup, next_moves.NextMove] = field(default_factory=dict)


@dataclass(frozen=True)
class NextMovesUnavailable:
    """The local next moves could not be read."""
    reason: str = "Next moves have not been read."


@dataclass(frozen=True)
class UpcomingMoves:
    """One read supplies the upcoming list and each group's first entry."""
    lines: tuple[str, ...]
    first: FirstNextMoveEntries | NextMovesUnavailable


@dataclass(frozen=True)
class LocalSessionsNotObserved:
    """This status reading has no local session observation."""


@dataclass(frozen=True)
class StatusReading:
    rows: tuple[StatusRow, ...]
    notes: tuple[str, ...]
    detail_lines: tuple[str, ...]
    zone: tzinfo
    checked_at: datetime
    represented_stderr: tuple[str, ...] = ()
    session_inputs: tuple[str, ...] = ()
    upcoming_moves: tuple[str, ...] = ()
    first_next_moves: FirstNextMoveEntries | NextMovesUnavailable = field(default_factory=NextMovesUnavailable)
    claude_registry_unreadable: bool = False
    live_claude_accounts: frozenset[tuple[str, str]] = frozenset()
    # These notes tell nate what to do by hand.
    hand_steps: tuple[str, ...] = ()
    local_sessions: LocalRoleSessions | LocalSessionsNotObserved = field(default_factory=LocalSessionsNotObserved)
    legacy_workers_target: str | None = None
    test_routes: role_map.TestAccounts | role_map.MalformedTestAccounts = field(default_factory=role_map.TestAccounts)
    # The account that each group uses for each program.
    role_accounts: Mapping[str, Mapping[str, str]] = field(default_factory=dict[str, Mapping[str, str]])


@dataclass(frozen=True)
class RecordedRoleSelection:
    role: role_map.Role
    account: note_file.NumberedAccountLabel
    at: datetime
    source: note_file.NumberedAccountLabel | run_out.UnknownMoveSource
    move_id: str
    stopped: bool


def _role_selections(lines: Sequence[str]) -> tuple[RecordedRoleSelection, ...]:
    selections: list[RecordedRoleSelection] = []
    for line in lines:
        try:
            decoded = worker_names.journal_entry(cast(object, json.loads(line)))
            if not isinstance(decoded, dict):
                continue
            fields = cast(dict[str, object], decoded)
            role = fields.get("group", fields.get("role"))
            if role == "unit":
                role = "units"
            if not isinstance(role, str) or role not in (*CLAUDE_GROUPS, CODEX_ROLE):
                continue
            label = fields.get("account_label", fields.get("label"))
            stamp = fields.get("at")
            if not isinstance(label, str) or not isinstance(stamp, str):
                continue
            account = note_file.parse_account_label(label)
            at = datetime.fromisoformat(stamp)
        except ValueError:
            continue
        if isinstance(account, note_file.NumberedAccountLabel) and at.tzinfo is not None:
            source_field = fields.get("source_account")
            source = note_file.parse_account_label(source_field) if isinstance(source_field, str) else run_out.UnknownMoveSource()
            if not isinstance(source, note_file.NumberedAccountLabel) or source.tool != account.tool:
                source = run_out.UnknownMoveSource()
                cause, reason = fields.get("cause"), fields.get("why")
                if isinstance(cause, str) and isinstance(reason, str):
                    named = role_map.named_move_source(role, cause, reason)
                    if isinstance(named, note_file.NumberedAccountLabel) and named.tool == account.tool and named != account:
                        source = named
            move_id = fields.get("move_id")
            selections.append(RecordedRoleSelection(role, account, at, source,
                move_id if isinstance(move_id, str) else "", fields.get("stopped") is True))
    # Stable sorting keeps journal order when selections have the same time.
    return tuple(sorted(selections, key=lambda selection: selection.at))


def _recorded_move_source(
    selection: RecordedRoleSelection, history: Sequence[moves.MoveProgress],
) -> note_file.NumberedAccountLabel | run_out.UnknownMoveSource:
    """Use the first valid source from a matching batch in the selection window."""
    for move in history:
        if move.group == selection.role and move.target == selection.account.label and selection.at <= move.started:
            source = role_map.named_move_source(selection.role, move.cause, move.reason)
            if isinstance(source, note_file.NumberedAccountLabel) and source != selection.account:
                return source
    return run_out.UnknownMoveSource()


def _inherited_move_source(
    arrival: RecordedRoleSelection, selections: Sequence[RecordedRoleSelection],
) -> note_file.NumberedAccountLabel | run_out.UnknownMoveSource:
    if arrival.role not in CLAUDE_GROUPS:
        return run_out.UnknownMoveSource()
    groups = GroupAccounts()
    for selection in selections:
        if selection is arrival:
            break
        if selection.role in CLAUDE_GROUPS and selection.role != arrival.role:
            groups[selection.role] = selection.account.label
    inherited = group_label(groups, arrival.role)
    if isinstance(inherited, str):
        account = note_file.parse_account_label(inherited)
        if isinstance(account, note_file.NumberedAccountLabel):
            return account
    return run_out.UnknownMoveSource()


def _role_arrivals(history: Sequence[moves.MoveProgress], selections: Sequence[RecordedRoleSelection],
                   now: datetime, report_delay: timedelta) -> tuple[run_out.RoleArrival, ...]:
    """Use account changes in the role history as arrivals."""
    by_role: dict[str, list[RecordedRoleSelection]] = {}
    for selection in selections:
        if selection.at <= now:
            by_role.setdefault(selection.role, []).append(selection)

    batches = sorted((move for move in history if move.started <= now), key=lambda move: move.started)
    starts = [move.started for move in batches]
    restart_until: dict[tuple[str, str, str], datetime] = {}
    for move in batches:
        if not isinstance(move.target, str):
            continue
        key = (move.selection_id or move.batch_id, move.group, move.target)
        ended = now if move.active else max(
            (member.state.ended for member in move.members if isinstance(member.state, moves.MemberMoved)), default=None)
        if ended is not None:
            until = ended + report_delay
            restart_until[key] = max(restart_until.get(key, until), until)
    arrivals: list[run_out.RoleArrival] = []
    for role, role_selections in by_role.items():
        for index, arrival in enumerate(role_selections):
            destination = arrival.account
            if index and role_selections[index - 1].account == destination:
                continue
            source = arrival.source
            if isinstance(source, run_out.UnknownMoveSource):
                first = bisect.bisect_left(starts, arrival.at)
                end = (bisect.bisect_left(starts, role_selections[index + 1].at)
                       if index + 1 < len(role_selections) else len(batches))
                source = _recorded_move_source(arrival, batches[first:end])
            if isinstance(source, run_out.UnknownMoveSource):
                source = role_selections[index - 1].account if index else _inherited_move_source(arrival, selections)
            if source != destination:
                until = restart_until.get((arrival.move_id, role, destination.label))
                arrivals.append(run_out.RoleArrival(role, source, destination, arrival.at, until))
    return tuple(arrivals)


def read_role_selections() -> tuple[RecordedRoleSelection, ...]:
    """Read the role journal without migrating it."""
    path = roles_history_file()
    try:
        with path.open(encoding="utf-8") as source:
            fcntl.flock(source.fileno(), fcntl.LOCK_SH)
            recovery = path.with_name(f".{path.name}.workers")
            try:
                lines = recovery.read_text(encoding="utf-8").splitlines()
            except FileNotFoundError:
                lines = source.readlines()
    except FileNotFoundError:
        return ()
    return _role_selections(lines)


def read_role_arrivals(history: Sequence[moves.MoveProgress], now: datetime, *,
                       account_config: conf.ConfigRead) -> tuple[run_out.RoleArrival, ...]:
    """Read all role changes so later moves do not hide earlier departures."""
    try:
        selections = read_role_selections()
    except (OSError, UnicodeError):
        return ()
    report_delay = timedelta(minutes=account_config.whole("rate.restart_usage_report_delay_minutes"))
    return _role_arrivals(history, [selection for selection in selections if not selection.stopped], now, report_delay)


def weekly_rate_reading(row: StatusRow) -> tuple[run_out.Reading | run_out.WeeklyReadingUnavailable, datetime | note_file.NoResetKnown]:
    reset = row.resets_at if isinstance(row.resets_at, datetime) else note_file.NoResetKnown()
    current = (run_out.Reading(row.read_at, 100 - row.weekly_left_percent)
               if isinstance(row.read_at, datetime) and isinstance(row.weekly_left_percent, (int, float))
               else run_out.WeeklyReadingUnavailable())
    return current, reset


@dataclass(frozen=True)
class AccountUsageRateInputs:
    """The status and history used to calculate rates at one time."""

    now: datetime
    lookback: timedelta
    last_rise_reach: timedelta
    rows: Mapping[str, StatusRow]
    history: run_out.AccountReadingHistory
    arrivals: Mapping[str, tuple[run_out.RoleArrival, ...]]
    departures: Mapping[str, datetime]


@dataclass(frozen=True)
class ReadStoredAccountUsageRates:
    """The caller has no status or history for this calculation."""


READ_STORED_ACCOUNT_USAGE_RATES = ReadStoredAccountUsageRates()


class RateHistorySource(Enum):
    FULL = auto()
    PAGE = auto()


def read_account_usage_rate_inputs(rows: Sequence[StatusRow], now: datetime, *,
                                   account_config: conf.ConfigRead,
                                   role_arrivals: Sequence[run_out.RoleArrival],
                                   history_source: RateHistorySource = RateHistorySource.FULL) -> AccountUsageRateInputs:
    latest: dict[str, run_out.RoleArrival] = {}
    departures: dict[str, datetime] = {}
    restarts: dict[str, datetime] = {}
    for arrival in role_arrivals:
        if arrival.at > now:
            continue
        if arrival.restart_until is not None:
            label = arrival.destination.label
            restarts[label] = max(restarts.get(label, arrival.restart_until), arrival.restart_until)
        if isinstance(arrival.source, note_file.NumberedAccountLabel) and arrival.source != arrival.destination:
            label = arrival.source.label
            if label not in departures or departures[label] < arrival.at:
                departures[label] = arrival.at
        if arrival.role not in latest or latest[arrival.role].at <= arrival.at:
            latest[arrival.role] = arrival
    arrivals = {
        row.label: tuple(arrival for role in row.selected_roles if (arrival := latest.get(role)) is not None
                         and arrival.destination.label == row.label)
        for row in rows
    }
    lookback = timedelta(minutes=account_config.whole("rate.lookback_minutes"))
    reach = timedelta(minutes=account_config.whole("rate.last_rise_reach_minutes"))
    if history_source is RateHistorySource.PAGE:
        history = run_out.read_page_history(run_out.READINGS_LOG, run_out.page_history_start(now, lookback, reach))
    else:
        history = run_out.read_account_history(run_out.READINGS_LOG)
    # Exclude restart costs from source rates and the search for the last rise too.
    weekly = history.weekly.copy()
    for label, until in restarts.items():
        if label in weekly and until >= run_out.page_history_start(now, lookback, reach):
            weekly[label] = [reading for reading in weekly[label] if reading.at >= until]
    history = replace(history, weekly=weekly)
    return AccountUsageRateInputs(now, lookback, reach, {row.label: row for row in rows}, history, arrivals, departures)


def _stored_claude_rate_rows(now: datetime, account_config: conf.ConfigRead,
                            arrivals: Sequence[run_out.RoleArrival]) -> tuple[StatusRow, ...]:
    usage = usage_store.load()
    directories: dict[ClaudeGroup, Path] = {}
    if arrivals:
        try:
            with role_map.stored_role_map():
                groups = group_accounts()
        except role_map.RoleMapUnavailable:
            groups = GroupAccounts()
        directories = _claude_role_directories(groups, report_problem=lambda _: None)
    return tuple(
        replace(_status_row(status, usage.get(usage_store.key("Claude", status.login)), now, (),
                            account_config=account_config),
                selected_roles=tuple(group for group, directory in directories.items() if status.config_dir == directory))
        for status in account_statuses()
    )


def account_usage_rate(label: str, now: datetime, *, account_config: conf.ConfigRead,
                       inputs: AccountUsageRateInputs | ReadStoredAccountUsageRates = READ_STORED_ACCOUNT_USAGE_RATES,
                       ) -> run_out.PageUsageRate:
    """Calculate the rate for an account from its weekly reading and role history."""
    if isinstance(inputs, ReadStoredAccountUsageRates):
        arrivals = read_role_arrivals(moves.read_move_progress(), now, account_config=account_config)
        rows = _stored_claude_rate_rows(now, account_config, arrivals)
        inputs = read_account_usage_rate_inputs(rows, now, account_config=account_config, role_arrivals=arrivals)
    row = inputs.rows.get(label)
    if row is None:
        return run_out.NoUsageRate()
    current, reset = weekly_rate_reading(row)
    if isinstance(reset, note_file.NoResetKnown) and isinstance(row.stored_weekly_reset, datetime):
        reset = row.stored_weekly_reset
    return run_out.page_usage_rate(label, current, inputs.now, lookback=inputs.lookback,
                                   last_rise_reach=inputs.last_rise_reach, histories=inputs.history.weekly,
                                   current_reset=reset, arrivals=inputs.arrivals[label],
                                   departure=inputs.departures.get(label))


class StatusAccountDocument(TypedDict):
    label: str
    color: NotRequired[str]
    tool: Literal["claude", "codex"]
    roles: list[str]
    selected_roles: list[str]
    role_counts: list[RoleSessionCountsDocument | UnknownRoleCountsDocument | None]
    sessions: list[AccountSessionDocument]
    role_counts_by_machine: dict[str, dict[str, RoleSessionCountsDocument]]
    weekly_left_percent: float | None
    resets_at: str | None
    login_ends_at: str | None
    credits: float | Literal["unlimited"] | None
    use_credits: bool
    read_at: str | None
    read_ok: bool
    credits_in_use: bool


BoardTone = Literal["default", "success", "error", "warning", "inactive"]


class BoardSpan(TypedDict):
    """One styled piece of a board cell; the console Accounts page draws it as it is."""
    text: str
    tone: BoardTone
    kind: Literal["fact", "bold"]
    color: NotRequired[str]
    # The statusline.conf key of a valid color; the console Accounts page offers a swatch for it.
    color_key: NotRequired[str]


class BoardColumn(TypedDict):
    key: str
    heading: str
    align: Literal["left", "right"]


class BoardGroup(TypedDict):
    """The group whose next move this account line can set."""
    account: str
    group: role_map.Role


class BoardRow(TypedDict):
    """The cells of one table line."""
    cells: dict[str, list[BoardSpan]]
    group: NotRequired[BoardGroup]


class Board(TypedDict):
    """The rows hold the reset text for one local day; a reader draws them again from stale_at, an ISO UTC time."""
    columns: list[BoardColumn]
    rows: list[BoardRow]
    stale_at: str


class StatusDocument(TypedDict):
    upcoming_moves: list[str]
    session_inputs: list[str]
    accounts: list[StatusAccountDocument]
    board: Board
    problems: list[str]


def _reading_is_old(read_at: datetime, now: datetime, *, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> bool:
    """Use one age limit for usage and credits; future readings are fresh."""
    account_config = read_account_settings(account_config)
    return now - read_at > timedelta(minutes=account_config.whole("usage_stale_minutes"))


@dataclass(frozen=True)
class StoredCreditStatus:
    in_use: str
    balance: float | Literal["unlimited"] | StatusUnavailable
    observed_at: datetime | StatusUnavailable = field(default_factory=StatusUnavailable)


def _credit_reading(
    usage: usage_store.StoredUsage, now: datetime,
 *, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> StoredCreditStatus:
    account_config = read_account_settings(account_config)
    credits = usage.get("credits")
    if credits is None:
        return StoredCreditStatus("unavailable", StatusUnavailable("unavailable"))
    read_at = _stored_time(credits["at"])
    if read_at is None:
        return StoredCreditStatus("unavailable", StatusUnavailable("unavailable"))
    if _reading_is_old(read_at, now, account_config=account_config):
        return StoredCreditStatus("stale", StatusUnavailable(f"stale since {read_at:%Y-%m-%d %H:%M %Z}"))
    balance = credits["balance"]
    try:
        amount = math.inf if balance == "unlimited" else float(balance)
    except ValueError:
        return StoredCreditStatus("unavailable", StatusUnavailable("unavailable"))
    if math.isnan(amount):
        return StoredCreditStatus("unavailable", StatusUnavailable("unavailable"))
    left: float | Literal["unlimited"] = "unlimited" if math.isinf(amount) else amount
    windows = [window for window in (usage.get("five_hour"), usage.get("weekly")) if window is not None]
    current = [window for window in windows if _is_current(window, now)]
    if any(window["left"] <= 0 for window in current):
        return StoredCreditStatus("yes" if amount > 0 else "no", left, read_at)
    in_use = "no" if "weekly" in usage and len(current) == len(windows) else "unavailable"
    return StoredCreditStatus(in_use, left, read_at)


@dataclass(frozen=True)
class ObservedClaudeCreditUsage:
    usage: agent_accounts.ClaudeCreditUsage
    at: datetime


def _claude_credit_reading(usage: usage_store.StoredUsage, now: datetime, *, account_config: conf.ConfigRead
                           ) -> ObservedClaudeCreditUsage | agent_accounts.NoClaudeCreditReading:
    credits = usage.get("claude_credits")
    if credits is not None and (at := _stored_time(credits["at"])) is not None:
        if not _reading_is_old(at, now, account_config=account_config):
            return ObservedClaudeCreditUsage(usage_store.stored_claude_credit_usage(credits), at)
    return agent_accounts.NoClaudeCreditReading()


@dataclass(frozen=True)
class CodexUsageAssessment:
    """Work readiness and weekly freshness from the same saved usage."""

    work_readiness: agent_accounts.CodexWorkReadiness
    weekly_freshness: CodexWeeklyFreshness


def _assess_stored_codex_usage(usage: usage_store.StoredUsage, now: datetime,
                               credits_setting: agent_accounts.CodexCreditsSetting, *,
                               account_config: conf.ConfigRead) -> CodexUsageAssessment:
    stale_after = timedelta(minutes=account_config.whole("usage_stale_minutes"))

    def is_fresh(at: str) -> bool:
        observed = _stored_time(at)
        return observed is not None and timedelta(0) <= now - observed <= stale_after

    def quota(label: str, window: usage_store.StoredWindow) -> agent_accounts.Quota:
        if is_fresh(window["at"]) and _is_current(window, now):
            return agent_accounts.Quota(label, 100 - window["left"], _stored_time(window["resets"]))
        return agent_accounts.Quota(label, None, None)

    weekly = quota("Weekly", usage["weekly"]) if "weekly" in usage else None
    weekly_freshness = (CodexWeeklyFreshness.FRESH if weekly is not None and weekly.used_percent is not None
                        else CodexWeeklyFreshness.NO_FRESH_WINDOW)
    report = agent_accounts.Report("Codex",
        quotas=[weekly] if weekly is not None else [],
        five_hour=quota("5-hour", usage["five_hour"]) if "five_hour" in usage else None,
        credit_balance=usage["credits"]["balance"] if "credits" in usage and is_fresh(usage["credits"]["at"]) else None)
    return CodexUsageAssessment(agent_accounts.codex_can_work(report, now, credits_setting), weekly_freshness)


def _status_row(
    status: AccountStatus | CodexStatus, usage: usage_store.StoredUsage | None, now: datetime,
    roles: tuple[str, ...],
 *, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> StatusRow:
    account_config = read_account_settings(account_config)
    tool = "codex" if isinstance(status, CodexStatus) else "claude"
    weekly: float | StatusUnavailable | WeeklyNotReadSince = StatusUnavailable()
    resets: datetime | StatusUnavailable = StatusUnavailable()
    stored_weekly_reset: datetime | NoResetKnown = NoResetKnown()
    credits = StoredCreditStatus(NO_VALUE, StatusUnavailable())
    claude_reading: ObservedClaudeCreditUsage | agent_accounts.NoClaudeCreditReading = agent_accounts.NoClaudeCreditReading()
    read_at: datetime | StatusUnavailable = StatusUnavailable()
    fable_left: float | StatusUnavailable = StatusUnavailable()
    limit_reset_count: int | StatusUnavailable = StatusUnavailable()
    fable_reset_count: int | StatusUnavailable = StatusUnavailable()
    fable_time: FableObservationTime | StatusUnavailable = StatusUnavailable()
    codex_readiness: agent_accounts.CodexWorkReadiness = agent_accounts.CodexWorkUnknown("no stored Codex reading")
    codex_weekly_freshness = CodexWeeklyFreshness.NO_FRESH_WINDOW
    credits_setting = agent_accounts.codex_credits_setting(status.label) if tool == "codex" else agent_accounts.CreditsOff()
    claude_credit_use = (agent_accounts.claude_credits_setting(status.label) if tool == "claude" else agent_accounts.CreditsOff())
    login = status.login if status.is_set_up and status.account_is_safe_to_inspect else ""
    if login:
        read_at = _read_at(usage) or StatusUnavailable()
        held = usage or usage_store.StoredUsage()
        window = held.get("weekly")
        if tool == "claude":
            shared = refusals.newer_shared_claude_weekly(status.label, login, window, now)
            if isinstance(shared, refusals.SharedClaudeWeeklyReading):
                window = shared.window
                read_at = _stored_time(window["at"]) or StatusUnavailable()
        if window is not None:
            stored_weekly_reset = _stored_time(window["resets"]) or NoResetKnown()
        if isinstance(status, CodexStatus) and isinstance(status.startup, agent_accounts.CodexStartupFailure):
            weekly = StatusUnavailable(status.startup.setup_command)
        else:
            if window is not None and _is_current(window, now):
                weekly = window["left"]
                resets = stored_weekly_reset if isinstance(stored_weekly_reset, datetime) else StatusUnavailable()
            else:
                weekly = StatusUnavailable("unavailable")
                resets = StatusUnavailable("unavailable")
            if isinstance(read_at, datetime) and isinstance(stored_weekly_reset, datetime) and stored_weekly_reset <= now:
                weekly = WeeklyNotReadSince(read_at, usage_store.weekly_read_skip(held))
            if tool == "codex":
                credits = _credit_reading(held, now, account_config=account_config)
                codex_usage = _assess_stored_codex_usage(held, now, credits_setting, account_config=account_config)
                codex_readiness = codex_usage.work_readiness
                codex_weekly_freshness = codex_usage.weekly_freshness
            else:
                claude_reading = _claude_credit_reading(held, now, account_config=account_config)
                limit_reset_count = held.get("weekly_reset_count", StatusUnavailable())
                fable_reset_count = held.get("fable_reset_count", StatusUnavailable())
                if (fable := held.get("weekly_fable")) is not None and 0 <= fable["left"] <= 100 and _is_current(fable, now):
                    fable_left = fable["left"]
                    if (at := _stored_time(fable["at"])) is not None:
                        fable_time = FableObservationTime(at, _stored_time(fable["resets"]) or note_file.NoResetKnown())
    return StatusRow(status.label, tool, status.folder, login, roles,
        weekly, resets, credits.balance, credits.in_use,
        isinstance(credits_setting, agent_accounts.CreditsOn),
        read_at, usage_store.latest_read_outcome(usage or usage_store.StoredUsage()) if login
        else agent_accounts.UsageReadOutcome.OK,
        _stored_time((usage or {}).get("attempted_at", "")) or StatusUnavailable(),
        usage_read_pending=bool(tool == "claude" and usage and "attempted_at" in usage and "attempt_outcome" not in usage),
        login_ends_at=_stored_claude_login_end(usage)
        if login and tool == "claude" else agent_accounts.LoginEndUnknown(),
        fable_left_percent=fable_left, limit_reset_count=limit_reset_count, fable_reset_count=fable_reset_count,
        codex_work_readiness=codex_readiness,
        codex_weekly_freshness=codex_weekly_freshness, stored_weekly_reset=stored_weekly_reset,
        credit_read_at=credits.observed_at, claude_credit_use=claude_credit_use,
        claude_credits=claude_reading.usage if isinstance(claude_reading, ObservedClaudeCreditUsage) else claude_reading,
        claude_credit_read_at=claude_reading.at if isinstance(claude_reading, ObservedClaudeCreditUsage) else StatusUnavailable(),
        fable_observation_time=fable_time,
        codex_homes_with_same_login=status.homes_with_same_login if isinstance(status, CodexStatus) else ())


def _codex_limit_reset_count(label: str) -> int | StatusUnavailable:
    if _label_is(label, "codex"):
        note = note_file.read_note(note_file.note_path(label))
        if isinstance(note, note_file.Note):
            count = note.get("limit_reset_count") or ""
            if count.isascii() and count.isdecimal():
                try:
                    return int(count)
                except ValueError:
                    pass
    return StatusUnavailable()


def weekly_unread_text(row: StatusRow, weekly: WeeklyNotReadSince, zone: tzinfo, now: datetime,
                       *, account_config: conf.ConfigRead) -> str:
    """Explain why the last reading cannot show this week's quota."""
    prefix = f"not read since {weekly.read_at.astimezone(zone):%H:%M}: "
    outcome = row.read_outcome
    if row.tool == "claude" and outcome in CLAUDE_LOGIN_TOKEN_UNAVAILABLE:
        attempt = login_renewal_attempts().get(row.label)
        expiry = claude_login_expiry(row.label, row.login, row.login_ends_at, outcome, attempt, now)
        if expiry is not ClaudeLoginExpiry.UNPROVEN:
            reason = "login expired"
        elif (attempt is not None and not _reset_after_attempt(attempt, row.stored_weekly_reset, now)
              and isinstance(attempt.result, LoginRenewalFailed)):
            reason = "login failed"
        else:
            reason = "login renewal due"
        interval = timedelta(minutes=account_config.whole("login_renewal_interval_minutes"))
        due = next_login_renewal(attempt, row.stored_weekly_reset, now, interval)
        retry = "now" if due <= now else due.astimezone(zone).strftime("%H:%M")
        return f"{prefix}{reason}, next try {retry}"
    match outcome:
        case agent_accounts.UsageReadOutcome.OK | agent_accounts.UsageReadOutcome.HELD:
            return prefix + "next read is due"
        case agent_accounts.UsageReadOutcome.RATE_LIMITED_429:
            return prefix + "too many reads"
        case agent_accounts.UsageReadOutcome.REFUSED_401:
            return prefix + "login refused"
        case agent_accounts.UsageReadOutcome.ERROR:
            return prefix + "read failed"
        case _:
            return prefix + "login unavailable"


def _status_row_cells(row: StatusRow, zone: tzinfo, checked_at: datetime, *, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> tuple[str, ...]:
    account_config = read_account_settings(account_config)
    weekly = row.weekly_left_percent
    reset = row.resets_at
    credits = row.credits
    read = row.read_at
    role_cell = _role_count_text(row, row.roles[0]) if row.roles else NO_VALUE if row.tool == "codex" else ""
    if isinstance(weekly, WeeklyNotReadSince):
        weekly_cell = weekly_unread_text(row, weekly, zone, checked_at, account_config=account_config)
    else:
        weekly_cell = weekly.cell if isinstance(weekly, StatusUnavailable) else f"{weekly:.0f}%"
    failed = row.read_outcome != agent_accounts.UsageReadOutcome.OK
    if isinstance(read, StatusUnavailable):
        read_cell = read.cell
    else:
        local = read.astimezone(zone)
        date_format = "%m-%d %H:%M %Z" if (failed or checked_at - read > timedelta(minutes=account_config.whole("usage_stale_minutes"))) and local.date() != checked_at.astimezone(zone).date() else "%H:%M %Z"
        read_cell = local.strftime(date_format)
    if failed:
        read_cell += "*"
    return (row.folder, row.label, role_cell,
        weekly_cell,
        reset.cell if isinstance(reset, StatusUnavailable) else reset.astimezone(zone).strftime("%a %m-%d %H:%M %Z"),
        row.on_credits,
        credits.cell if isinstance(credits, StatusUnavailable) else credits if isinstance(credits, str) else f"{credits:,.0f}",
        read_cell,
        row.login_ends_at.at.astimezone(zone).strftime("%a %m-%d %H:%M %Z")
        if row.tool == "claude" and isinstance(row.login_ends_at, agent_accounts.LoginEndKnown) else NO_VALUE)


COUNT_COLUMNS = ("busy", "idle", "paused", "exited", "total")
ACCOUNT_BOARD_DESCENDING_SORTS = (*COUNT_COLUMNS, "credits", "enabled")
ACCOUNT_ROLE_ORDER = ("units", "showrunners", "workers", "producers", "spare", "")
BOARD_COLUMNS: tuple[BoardColumn, ...] = (
    BoardColumn(key="dot", heading="", align="left"), BoardColumn(key="label", heading="account", align="left"),
    BoardColumn(key="left", heading="left", align="right"), BoardColumn(key="roles", heading="role", align="left"),
    *(BoardColumn(key=key, heading=key, align="right") for key in COUNT_COLUMNS),
    BoardColumn(key="resets", heading="resets", align="right"), BoardColumn(key="credits", heading="credits", align="right"),
    BoardColumn(key="enabled", heading="enabled", align="left"),
)


def _span(text: str, tone: BoardTone = "default", kind: Literal["fact", "bold"] = "fact") -> BoardSpan:
    return BoardSpan(text=text, tone=tone, kind=kind)


def _colored_span(text: str, key: str, colors: dict[str, str], kind: Literal["fact", "bold"] = "fact") -> BoardSpan:
    span = _span(text, kind=kind)
    if key in colors:
        span["color"] = colors[key]
        if isinstance(account_color(colors[key]), AccountColor):
            span["color_key"] = key
    return span


def account_label_span(label: str, colors: dict[str, str]) -> BoardSpan:
    """Use the configured account label color on both boards."""
    return _colored_span(label, f"account.{label}", colors, kind="bold")


def board_role_span(role: str, colors: dict[str, str]) -> BoardSpan:
    key = ROLE_COLOR_KEYS.get(role)
    return _colored_span(role, key, colors) if key else _span(role)


def _role_spans(role: str, selected: bool, colors: dict[str, str]) -> list[BoardSpan]:
    return [board_role_span(role, colors), *([_span(" ✓")] if role and selected else [])]


def _read_ok(row: StatusRow, reading: StatusReading, *, account_config: conf.ConfigRead) -> bool:
    if isinstance(row.weekly_left_percent, WeeklyNotReadSince):
        return False
    return (isinstance(row.read_at, datetime) and not _reading_is_old(row.read_at, reading.checked_at, account_config=account_config)
            and row.on_credits != "stale"
            and row.read_outcome in (agent_accounts.UsageReadOutcome.OK, agent_accounts.UsageReadOutcome.HELD))


def compact_account_time(at: datetime, zone: tzinfo, now: datetime) -> str:
    """Show the time today, the weekday and time within six days, or the day and month."""
    local = at.astimezone(zone)
    days = abs((local.date() - now.astimezone(zone).date()).days)
    if days > 6:
        return f"{local.day} {local:%b}"
    return f"{local:%H:%M}" if days == 0 else f"{local:%a %H:%M}"


def _count_cells(count: RoleSessionCounts | NoRoleCount | UnknownRoleCounts | None) -> dict[str, str]:
    if isinstance(count, UnknownRoleCounts):
        return {key: "unknown" if key == "total" else "" for key in COUNT_COLUMNS}
    if not isinstance(count, RoleSessionCounts):
        return {key: "" for key in COUNT_COLUMNS}
    return {"busy": str(count.busy), "idle": str(count.idle), "paused": str(count.paused),
            "exited": str(count.exited), "total": str(count.total)}


QUOTA_GREEN_PERCENT = 25


class InvalidQuotaThresholds(ValueError):
    """The warning threshold must exceed the urgent threshold."""


@dataclass(frozen=True, kw_only=True)
class QuotaThresholds:
    warning: int
    urgent: int

    @property
    def green_at(self) -> int:
        return min(100, max(QUOTA_GREEN_PERCENT, self.warning + 1))


def quota_thresholds(review_config: conf.ConfigRead) -> QuotaThresholds:
    warning = review_config.whole("accounts_quota_warning_percent")
    urgent = review_config.whole("accounts_quota_urgent_percent")
    if warning <= urgent:
        raise InvalidQuotaThresholds("accounts_quota_warning_percent must be greater than accounts_quota_urgent_percent.")
    return QuotaThresholds(warning=warning, urgent=urgent)


def quota_tone_thresholds(review_config: conf.ConfigRead) -> QuotaThresholds | conf.UnavailableValue:
    """Keep the readings visible if the thresholds are unavailable."""
    try:
        return quota_thresholds(review_config)
    except (InvalidQuotaThresholds, conf.Unusable) as error:
        return conf.UnavailableValue(str(error))


def weekly_left_tone(left: float, thresholds: QuotaThresholds | conf.UnavailableValue) -> BoardTone:
    """Color a known weekly percent left."""
    if isinstance(thresholds, conf.UnavailableValue):
        return "default"
    if left < thresholds.urgent:
        return "error"
    if left <= thresholds.warning or left < thresholds.green_at:
        return "warning"
    return "success"


def _account_board_rows(row: StatusRow, reading: StatusReading, *, account_config: conf.ConfigRead,
                        colors: dict[str, str], thresholds: QuotaThresholds | conf.UnavailableValue) -> list[BoardRow]:
    weekly = row.weekly_left_percent
    known = not isinstance(weekly, (StatusUnavailable, WeeklyNotReadSince))
    tone: BoardTone = weekly_left_tone(weekly, thresholds) if known else "default"
    left = f"{round(weekly)}%" if known else "—"
    reset = (compact_account_time(next_moves.reset_minute(row.resets_at), reading.zone, reading.checked_at)
             if isinstance(row.resets_at, datetime) else "")
    balance = ("" if isinstance(row.credits, StatusUnavailable) else "unlimited" if row.credits == "unlimited"
               else f"{row.credits:,.0f}")
    dot: BoardTone = "success" if _read_ok(row, reading, account_config=account_config) else "error"
    roles = list(row.roles) or [""]
    lines: list[BoardRow] = []
    for index, role in sorted(enumerate(roles), key=lambda item: (
            ACCOUNT_ROLE_ORDER.index(item[1]) if item[1] in ACCOUNT_ROLE_ORDER else len(ACCOUNT_ROLE_ORDER))):
        counts = _count_cells(row.role_counts[index] if index < len(row.role_counts) else None)
        cells = {"dot": [_span("●", dot)], "label": [account_label_span(row.label, colors)],
                 "left": [_span(left, tone)], "roles": _role_spans(role, role in row.selected_roles, colors),
                 **{key: [_span(value)] for key, value in counts.items()},
                 "resets": [_span(reset)], "credits": [_span(balance)],
                 "enabled": [_span("yes" if row.use_credits else "")]}
        if role in row.inherited_roles:
            cells["roles"].append(_span(" (inherited)"))
        line = BoardRow(cells=cells)
        if role in row.selected_roles and (role == "workers" or (row.tool == "claude" and role in CLAUDE_GROUPS)):
            line["group"] = BoardGroup(account=row.label, group=role)
        lines.append(line)
    return lines


def account_details_in_row_order(rows: list[BoardRow]) -> list[BoardRow]:
    """Show account details on the first row of each consecutive account run."""
    result: list[BoardRow] = []
    previous = ""
    for row in rows:
        label = "".join(span["text"] for span in row["cells"]["label"])
        cells = dict(row["cells"])
        if label and label == previous:
            for key in ("dot", "label", "left", "resets", "credits", "enabled"):
                cells[key] = []
        result.append({**row, "cells": cells})
        previous = label
    return result


class AccountRowPlacement(TypedDict):
    """The source row index and account detail visibility for one sorted row."""
    index: int
    details: bool


@dataclass(frozen=True)
class BoardNextMoveTarget:
    """The first target for the group on this row."""

    label: str
    at_reset: next_moves.TargetReset | next_moves.NoTargetReset = next_moves.NO_TARGET_RESET


def account_board_next_move(
    row: BoardRow, first: FirstNextMoveEntries | NextMovesUnavailable,
) -> BoardNextMoveTarget | NextMovesUnavailable | Literal["unselected", "none"]:
    """Find the next move state shared by rendering and sorting."""
    editable = row.get("group")
    if editable is None:
        return "unselected"
    if isinstance(first, NextMovesUnavailable):
        return first
    group = editable["group"]
    if entry := first.entries.get(group):
        return BoardNextMoveTarget(next_moves.target_label(entry),
                                   entry.at_reset if isinstance(entry, next_moves.ClaudeGroupMove) else next_moves.NO_TARGET_RESET)
    return "none"


def account_board_sort_orders(reading: StatusReading, board: Board) -> dict[str, list[AccountRowPlacement]]:
    """Prepare both directions of each page sort from the complete account rows."""
    facts = {row.label: row for row in reading.rows}
    complete: list[BoardRow] = []
    labels: list[str] = []
    details: dict[str, list[BoardSpan]] = {}
    label = ""
    for row in board["rows"][:-1]:
        cells = row["cells"]
        if cells["label"]:
            label = "".join(span["text"] for span in cells["label"])
            details = {key: cells[key] for key in ("dot", "label", "left", "resets", "credits", "enabled")}
        labels.append(label)
        complete.append({**row, "cells": {**cells, **details}})

    roles = [spans[0]["text"] if (spans := row["cells"]["roles"]) else "" for row in complete]
    ranks = {role: rank for rank, role in enumerate(ACCOUNT_ROLE_ORDER)}
    account_names = [label.casefold() for label in labels]

    def value(index: int, column: str) -> float | str | datetime | StatusUnavailable:
        fact = facts[labels[index]]
        if column == "left":
            quota = fact.weekly_left_percent
            return quota if isinstance(quota, (float, int)) else StatusUnavailable()
        if column == "role":
            return roles[index] or StatusUnavailable()
        if column == "next":
            move = account_board_next_move(complete[index], reading.first_next_moves)
            return move.label.casefold() if isinstance(move, BoardNextMoveTarget) else StatusUnavailable()
        if column in COUNT_COLUMNS:
            count = complete[index]["cells"][column][0]["text"]
            return -int(count) if count.isdecimal() else StatusUnavailable()
        if column == "resets":
            reset = fact.resets_at
            return reset.astimezone(timezone.utc) if isinstance(reset, datetime) else reset
        if column == "credits":
            credits = fact.credits
            if isinstance(credits, StatusUnavailable):
                return credits
            return -math.inf if credits == "unlimited" else -credits
        if column == "enabled":
            return -1 if fact.use_credits else StatusUnavailable()
        return account_names[index]

    orders: dict[str, list[AccountRowPlacement]] = {}
    columns = [column["heading"] for column in board["columns"] if column["heading"]]
    for column in (*columns, "next"):
        present: dict[int, float | str | datetime] = {}
        absent: list[int] = []
        for index in range(len(complete)):
            sort_value = value(index, column)
            if isinstance(sort_value, StatusUnavailable):
                absent.append(index)
            else:
                present[index] = sort_value
        ties = [(account, ranks.get(role, len(ranks)) if column in ("account", "left") else 0)
                for account, role in zip(account_names, roles)]
        for reverse in (False, True):
            indices = sorted(present, key=lambda index: (present[index], ties[index]), reverse=reverse)
            indices += sorted(absent, key=lambda index: ties[index], reverse=reverse)
            ordered = account_details_in_row_order([complete[index] for index in indices])
            orders[column + ("-reverse" if reverse else "")] = [
                AccountRowPlacement(index=index, details=bool(row["cells"]["label"]))
                for index, row in zip(indices, ordered)]
    return orders


def status_board(reading: StatusReading, *, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS,
                 include_empty_total: bool = False, colors: dict[str, str] | None = None,
                 thresholds: QuotaThresholds | conf.UnavailableValue | None = None) -> Board:
    """The accounts board: one line per role of each account, then the total line."""
    account_config = read_account_settings(account_config)
    return _status_board(reading, account_config=account_config, colors=account_colors.role_colors() if colors is None else colors,
                         include_empty_total=include_empty_total, thresholds=thresholds)


MODEL_COUNT_COLUMNS = (*MODEL_ROLES, "total")
MODEL_COLUMNS: tuple[BoardColumn, ...] = (
    BoardColumn(key="model", heading="model", align="left"),
    BoardColumn(key="effort", heading="effort", align="left"),
    *(BoardColumn(key=key, heading=key, align="right") for key in MODEL_COUNT_COLUMNS),
)


@dataclass(frozen=True)
class ModelsBoard:
    rows: list[ModelsBoardRow]
    orders: dict[str, list[AccountRowPlacement]]


class ModelsBoardRow(BoardRow):
    model_name: str
    effort: str
    session_names: dict[str, tuple[str, ...]]


def models_board(reading: StatusReading, colors: dict[str, str]) -> ModelsBoard:
    """Group the accounts table's session counts by model, effort and role."""
    observed_roles = {role for row in reading.rows for role in row.roles}
    model_roles = (*MODEL_ROLES, *(role for role in DOCUMENT_ROLES if role in observed_roles))
    count_columns = (*model_roles, "total")
    grouped: dict[SessionModel, Counter[str]] = {}
    grouped_names: dict[SessionModel, dict[str, ModelSessionNames]] = {}
    total: Counter[str] = Counter()
    total_names: dict[str, ModelSessionNames] = {}
    unknown_roles: set[str] = set(MODEL_ROLES) if reading.claude_registry_unreadable else set()
    for row in reading.rows:
        for role, activity in zip(row.roles, row.role_counts):
            if isinstance(activity, UnknownRoleCounts):
                unknown_roles.add(role)
            if not isinstance(activity, RoleSessionCounts):
                continue
            known = row.models_by_role.get(role, Counter[CountedSessionModel]())
            total[role] += activity.total
            for model, count in known.items():
                grouped.setdefault(model, Counter())[role] += count
            if missing := activity.total - known.total():
                grouped.setdefault(SessionModelUnknown(), Counter())[role] += missing
            for model, names in row.model_names_by_role.get(role, {}).items():
                grouped_names.setdefault(model, {}).setdefault(role, ModelSessionNames()).extend(names)
                total_names.setdefault(role, ModelSessionNames()).extend(names)

    def model_name(model: SessionModel) -> str:
        if isinstance(model, ObservedSessionModel):
            return model.model
        return "exited" if isinstance(model, SavedSessionExit) else "unknown"

    def model_order(model: SessionModel, *, reverse: bool = False) -> tuple[bool, str]:
        """Keep the rows without a model last in both directions."""
        return isinstance(model, ObservedSessionModel) == reverse, model_name(model)

    def effort_order(model: SessionModel) -> int:
        return effort_rank(model.effort if isinstance(model, ObservedSessionModel) else "")

    def count_cells(counts: Counter[str]) -> dict[str, list[BoardSpan]]:
        values = {key: counts[key] for key in model_roles}
        values["total"] = counts.total()
        return {key: [_span(str(count), "default" if count else "inactive")] for key, count in values.items()}

    def names_by_column(names: Mapping[str, ModelSessionNames], unreadable: set[str]) -> dict[str, tuple[str, ...]]:
        combined = ModelSessionNames()
        columns: dict[str, tuple[str, ...]] = {}
        for role in model_roles:
            if role not in unreadable and role in names:
                columns[role] = names[role].display_lines()
                combined.extend(names[role])
        if not unreadable and (lines := combined.display_lines()):
            columns["total"] = lines
        return columns

    models = sorted(grouped, key=lambda model: (model_order(model), effort_order(model)))
    hosts: frozenset[str] = conf.known_host_names() if models else frozenset()
    rows: list[ModelsBoardRow] = []
    previous = ""
    for model in models:
        name = model_name(model)
        effort = model.effort if isinstance(model, ObservedSessionModel) else "-"
        key = f"model.{name}"
        if isinstance(model, ObservedSessionModel) and not conf.host_suffix(key, hosts):
            label = _colored_span(name, key, colors, kind="bold")
            label["color_key"] = key
        else:
            label = _span(name, kind="bold")
        rows.append(ModelsBoardRow(cells={
            "model": [label] if name != previous else [],
            "effort": [_span(effort)],
            **count_cells(grouped[model]),
        }, model_name=name, effort=effort,
            session_names=names_by_column(grouped_names.get(model, {}), set())))
        previous = name
    totals = count_cells(total)
    if unknown_roles:
        totals.update({key: [_span("unknown")] for key in count_columns
                       if key == "total" or key in unknown_roles})
    rows.append(ModelsBoardRow(cells={"model": [_span("total", kind="bold")], "effort": [], **totals},
                               model_name="total", effort="", session_names=names_by_column(total_names, unknown_roles)))

    orders: dict[str, list[AccountRowPlacement]] = {}
    for key in ("model", "effort", *count_columns):
        for reverse in (False, True):
            def sort_value(index: int) -> tuple[bool, str] | int:
                model = models[index]
                if key == "model":
                    return model_order(model, reverse=reverse)
                if key == "effort":
                    return -1 if reverse and not isinstance(model, ObservedSessionModel) else effort_order(model)
                return grouped[model].total() if key == "total" else grouped[model][key]

            indexes = sorted(range(len(models)), key=sort_value, reverse=reverse != (key in count_columns))
            previous = ""
            placements: list[AccountRowPlacement] = []
            for index in indexes:
                name = model_name(models[index])
                placements.append(AccountRowPlacement(index=index, details=name != previous))
                previous = name
            orders[key + ("-reverse" if reverse else "")] = placements
    return ModelsBoard(rows, orders)


def _status_board(reading: StatusReading, *, account_config: conf.ConfigRead, colors: dict[str, str],
                  include_empty_total: bool = False,
                  thresholds: QuotaThresholds | conf.UnavailableValue | None = None) -> Board:
    rows = sorted(reading.rows, key=lambda row: row.label.casefold())
    # The reset text changes at the next local midnight.
    today = reading.checked_at.astimezone(reading.zone).date()
    stale_at = datetime.combine(today + timedelta(days=1), datetime.min.time(), reading.zone).astimezone(timezone.utc).isoformat()
    if not rows and not include_empty_total:
        return Board(columns=list(BOARD_COLUMNS), rows=[], stale_at=stale_at)
    if thresholds is None:
        thresholds = quota_tone_thresholds(conf.read_or_repository("review_links"))
    lines = account_details_in_row_order([
        line for row in rows for line in _account_board_rows(row, reading, account_config=account_config, colors=colors,
                                                             thresholds=thresholds)])
    role_counts = [count for row in rows for count in row.role_counts]
    known = [count for count in role_counts if isinstance(count, RoleSessionCounts)]
    unknown = reading.claude_registry_unreadable or any(isinstance(count, UnknownRoleCounts) for count in role_counts)
    total = _count_cells(UnknownRoleCounts() if unknown
        else RoleSessionCounts(busy=sum(count.busy for count in known), idle=sum(count.idle for count in known),
            paused=sum(count.paused for count in known), exited=sum(count.exited for count in known)))
    empty: list[BoardSpan] = []
    lines.append(BoardRow(cells={"dot": empty, "label": [_span("total", kind="bold")], "left": empty, "roles": empty,
                                 **{key: [_span(value)] for key, value in total.items()},
                                 "resets": empty, "credits": empty, "enabled": empty}))
    return Board(columns=list(BOARD_COLUMNS), rows=lines, stale_at=stale_at)


def render_status_json(reading: StatusReading, *, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> str:
    account_config = read_account_settings(account_config)
    colors = account_colors.role_colors()
    accounts: list[StatusAccountDocument] = []
    for row in reading.rows:
        item = StatusAccountDocument(label=row.label, tool=row.tool, roles=list(row.roles), selected_roles=list(row.selected_roles),
            role_counts=[RoleSessionCountsDocument(busy=count.busy,
                idle=count.idle, paused=count.paused, exited=count.exited, total=count.total)
                if isinstance(count, RoleSessionCounts) else
                UnknownRoleCountsDocument(state="unknown", reason="Claude session registry unreadable")
                if isinstance(count, UnknownRoleCounts) else None for count in
                (row.role_counts or tuple(NoRoleCount() for _role in row.roles))],
            sessions=list(row.sessions),
            role_counts_by_machine=row.role_counts_by_machine,
            weekly_left_percent=None if isinstance(row.weekly_left_percent, (StatusUnavailable, WeeklyNotReadSince)) else row.weekly_left_percent,
            resets_at=None if isinstance(row.resets_at, StatusUnavailable) else row.resets_at.astimezone(timezone.utc).isoformat(),
            login_ends_at=agent_accounts.login_end_iso(row.login_ends_at) if row.tool == "claude" else None,
            credits=None if isinstance(row.credits, StatusUnavailable) else row.credits,
            use_credits=row.use_credits,
            read_at=None if isinstance(row.read_at, StatusUnavailable) else row.read_at.astimezone(timezone.utc).isoformat(),
            read_ok=_read_ok(row, reading, account_config=account_config),
            credits_in_use=row.on_credits == "yes")
        if (key := f"account.{row.label}") in colors:
            item["color"] = colors[key]
        accounts.append(item)
    return json.dumps(StatusDocument(upcoming_moves=list(reading.upcoming_moves), session_inputs=list(reading.session_inputs), accounts=accounts,
                                     board=_status_board(reading, account_config=account_config, colors=colors), problems=[note.removeprefix("* ") for note in reading.notes]))


ProblemKind = Literal["warning", "usage claim", "usage save", "startup", "usage", "credits", "legacy", "unnoted", "test login", "access", "identity", "signed out", "wrong login", "unreadable note", "note", "state", "check", "role", "unclassified", "mcp servers"]


@dataclass(frozen=True)
class NoSeparateCause:
    """The fault itself states all that is known about its cause."""


@dataclass(frozen=True)
class NoCauseFile:
    """The cause does not name one file."""


@dataclass(frozen=True)
class CauseFile:
    path: str


NO_CAUSE_FILE = NoCauseFile()


@dataclass(frozen=True)
class DuplicateLoginHomes:
    """The two homes that share one sign-in, in a stable order."""

    homes: tuple[str, str]


@dataclass(frozen=True)
class UsageServiceFailure:
    """A service result belongs to its login, not to an identity file."""

    tool: str
    login: str
    outcome: agent_accounts.UsageReadOutcome


@dataclass(frozen=True)
class NoCauseAccount:
    """The cause does not name a numbered account."""


@dataclass(frozen=True)
class CauseAccount:
    label: str


@dataclass(frozen=True)
class OwnProblemCause:
    """This diagnostic describes its cause directly."""


@dataclass(frozen=True)
class McpServerCause:
    """One server and direction remain independent of other MCP faults."""

    server: str
    direction: McpDirection


@dataclass(frozen=True)
class ProblemCauseKey:
    """One cause on one account or home, shared by its symptoms."""

    kind: ProblemKind
    account: CauseAccount | NoCauseAccount
    location: CauseFile | DuplicateLoginHomes | UsageServiceFailure | McpServerCause | NoCauseFile


@dataclass(frozen=True)
class ProblemCause:
    kind: ProblemKind
    explanation: str
    location: CauseFile | DuplicateLoginHomes | UsageServiceFailure | McpServerCause | NoCauseFile = NoCauseFile()
    account: CauseAccount | NoCauseAccount = NoCauseAccount()
    key: ProblemCauseKey | OwnProblemCause = OwnProblemCause()


@dataclass(frozen=True)
class NoUserStep:
    """No separate user action is known or needed."""


@dataclass(frozen=True)
class ProblemStep:
    instruction: str


@dataclass(frozen=True)
class StatusProblem:
    """One subject, fault, cause and repair, before either status renderer."""

    subject: str
    wrong: str
    cause: ProblemCause | NoSeparateCause
    step: ProblemStep | NoUserStep
    footnote: bool = False
    origin: Literal["diagnostic", "account state", "role"] = "diagnostic"
    state_source: ObservedStateCause | NoObservedStateCause = field(default_factory=NoObservedStateCause)
    affected_roles: tuple[str, ...] = ()
    login_state_unknown: bool = False
    usage_failure: status_note.UsageFailure = status_note.UsageAlertRule.HOLD_ONLY


HAND_STEP_KINDS: frozenset[ProblemKind] = frozenset(
    ("signed out", "wrong login", "identity", "access", "note", "unnoted", "unreadable note"))


def is_hand_step(problem: StatusProblem) -> bool:
    """Tell whether only nate can repair the problem: a login, a sign-in, a home or an account note."""
    return isinstance(problem.cause, ProblemCause) and problem.cause.kind in HAND_STEP_KINDS


def render_status_problem(problem: StatusProblem) -> str:
    if isinstance(problem.cause, ProblemCause) and isinstance(problem.cause.location, McpServerCause):
        line = f"{problem.subject} {problem.wrong}"
        return line + ": " + problem.step.instruction if isinstance(problem.step, ProblemStep) else line
    parts = [f"{problem.subject}: {problem.wrong}"]
    if isinstance(problem.cause, ProblemCause):
        parts.append(problem.cause.explanation)
    if problem.affected_roles:
        parts.append("affected roles: " + ", ".join(problem.affected_roles))
    if isinstance(problem.step, ProblemStep):
        parts.append(problem.step.instruction)
    return ("* " if problem.footnote else "") + "; ".join(parts)


def is_test_login(login: str) -> bool:
    """Recognize reserved test domains, including their subdomains."""
    _, separator, domain = login.rpartition("@")
    domain = domain.casefold().rstrip(".")
    return bool(separator) and any(domain == reserved or domain.endswith("." + reserved)
        for reserved in ("invalid", "test", "example", "localhost", "example.com", "example.net", "example.org"))


NO_STARTUP_FAILURE = agent_accounts.NoCodexStartupFailure()


def _renewed_after_read_attempt(attempt: LoginRenewalAttempt | None, row: StatusRow) -> bool:
    """The stored token failure is older than a successful renewal."""
    return (attempt is not None and isinstance(attempt.result, LoginRenewed)
            and (isinstance(row.attempted_at, StatusUnavailable) or attempt.at > row.attempted_at))


def _read_failure_problem(row: StatusRow, zone: tzinfo,
                          startup: agent_accounts.CodexStartupStatus = NO_STARTUP_FAILURE, *, now: datetime, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> list[StatusProblem]:
    account_config = read_account_settings(account_config)
    def stamp(at: datetime) -> str:
        local = at.astimezone(zone)
        return local.strftime("%H:%M" if local.date() == now.astimezone(zone).date() else "%m-%d %H:%M")

    previous = (f"this shows the reading from {stamp(row.read_at)}"
                if isinstance(row.read_at, datetime) else "no reading is stored yet")
    last_attempt = (f"last read attempted at {stamp(row.attempted_at)}"
                    if isinstance(row.attempted_at, datetime) else "the attempt time is not recorded")
    failed_probe = ""
    end = row.login_ends_at
    attempt = (login_renewal_attempts().get(row.label) if row.tool == "claude" and (
        row.read_outcome in CLAUDE_LOGIN_TOKEN_UNAVAILABLE or isinstance(end, agent_accounts.LoginEndKnown)) else None)
    expiry = claude_login_expiry(row.label, row.login, end, row.read_outcome, attempt, now, retire_probe=True)
    read_outcome = row.read_outcome
    if read_outcome in CLAUDE_LOGIN_TOKEN_UNAVAILABLE and _renewed_after_read_attempt(attempt, row):
        # The token is good. The next usage read replaces the stored failure.
        read_outcome = agent_accounts.UsageReadOutcome.HELD
    match read_outcome:
        case agent_accounts.UsageReadOutcome.STALE_TOKEN | agent_accounts.UsageReadOutcome.NO_LOGIN_TOKEN:
            cause = ("no login token" if read_outcome == agent_accounts.UsageReadOutcome.NO_LOGIN_TOKEN
                     else "login token expired")
            if expiry is ClaudeLoginExpiry.PROBE:
                cause, step = "the probe reports an expired login", ""
            elif (attempt is not None and isinstance(attempt.result, LoginRenewalFailed)
                    and not isinstance(attempt.result, LoginProbeExpired)):
                failed_probe = f"a probe session at {attempt.at.astimezone(zone):%H:%M} failed"
                cause, step = f"{failed_probe}; login state unknown", ""
            else:
                step = "start a session on it"
        case agent_accounts.UsageReadOutcome.REFUSED_401:
            cause = "the usage service did not accept this login"
            step = "start a session on it to check it"
        case agent_accounts.UsageReadOutcome.RATE_LIMITED_429:
            cause, step = f"the usage service is busy; {previous}", last_attempt
        case agent_accounts.UsageReadOutcome.CREDENTIALS_UNAVAILABLE:
            cause, step = "login credentials unavailable in this session", "refresh from a logged-in desktop session"
        case agent_accounts.UsageReadOutcome.OK | agent_accounts.UsageReadOutcome.HELD:
            cause, step = "", ""
        case _:
            cause, step = f"the usage read failed; {previous}", last_attempt
    subject = row.label if _label_is(row.label, "claude") or _label_is(row.label, "codex") else row.folder
    reading_problems: list[StatusProblem] = []
    if row.on_credits == "stale" and isinstance(row.credits, StatusUnavailable):
        reading_problems.append(StatusProblem(subject, "credits reading is old",
            ProblemCause("credits", row.credits.cell), ProblemStep("run accounts.py status to refresh usage"), True))
    if isinstance(startup, agent_accounts.CodexStartupFailure):
        reading_problems.append(StatusProblem(subject, "usage unavailable",
            ProblemCause("startup", f"Codex did not start at {agent_accounts.codex_home_display(startup.home)}; {previous}"),
            ProblemStep(f"run {startup.setup_command} and try again" + (f"; {step}" if step else "")), True))
        if read_outcome in (agent_accounts.UsageReadOutcome.ERROR, agent_accounts.UsageReadOutcome.OK,
                              agent_accounts.UsageReadOutcome.HELD):
            return reading_problems
    if row.tool == "claude" and _label_is(row.label, "claude") and expiry is not ClaudeLoginExpiry.UNPROVEN:
        if expiry is ClaudeLoginExpiry.STORED_END and isinstance(end, agent_accounts.LoginEndKnown):
            cause = f"login ended at {stamp(end.at)}"
        if failed_probe:
            cause += f"; {failed_probe}"
        return [*reading_problems, StatusProblem(subject, "usage unavailable", ProblemCause("signed out", cause),
            ProblemStep(claude_login_cli.step(row.label)), True)]
    if read_outcome in (agent_accounts.UsageReadOutcome.OK, agent_accounts.UsageReadOutcome.HELD):
        if isinstance(row.read_at, datetime) and _reading_is_old(row.read_at, now, account_config=account_config):
            reading_problems.append(StatusProblem(subject, "usage reading is old",
                ProblemCause("usage", f"last good read at {stamp(row.read_at)}"),
                ProblemStep("run accounts.py status to refresh usage"), True))
        return reading_problems
    failure: status_note.UsageFailure = status_note.UsageAlertRule.HOLD_ONLY
    if isinstance(row.attempted_at, datetime) and read_outcome in (
            agent_accounts.UsageReadOutcome.RATE_LIMITED_429, agent_accounts.UsageReadOutcome.REFUSED_401,
            agent_accounts.UsageReadOutcome.ERROR):
        # A claim changes the attempt time before it replaces the previous result.
        failure = status_note.UsageAlertRule.READ_IN_PROGRESS if row.usage_read_pending else row.attempted_at
    return [*reading_problems, StatusProblem(subject, "usage unavailable", ProblemCause("usage", cause),
        ProblemStep(step) if step else NoUserStep(), True,
        login_state_unknown=bool(failed_probe) and _label_is(row.label, "claude"), usage_failure=failure)]


def render_status_table(reading: StatusReading, *, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> str:
    account_config = read_account_settings(account_config)
    rows: list[tuple[str, ...]] = []
    for row in reading.rows:
        cells = _status_row_cells(row, reading.zone, reading.checked_at, account_config=account_config)
        rows.append(cells)
        rows.extend(tuple(_role_count_text(row, role) if index == 2 else "" for index in range(len(cells))) for role in row.roles[1:])
    colors = conf.read_or_repository("statusline").values() if sys.stdout.isatty() else {}
    return "\n".join([_render_table(rows, colors=colors), "",
        *reading.upcoming_moves, *(("",) if reading.upcoming_moves else ()), *reading.notes, *reading.detail_lines])


def _render_table(rows: list[tuple[str, ...]], *, colors: dict[str, str]) -> str:
    """A Markdown table, padded so it also reads as plain text."""
    widths = [max(len(line[column]) for line in (TABLE_HEADINGS, *rows)) for column in range(len(TABLE_HEADINGS))]

    def rendered(cells: tuple[str, ...], *, account: bool = False) -> str:
        padded = [cell.ljust(width) for cell, width in zip(cells, widths)]
        if account and cells[1]:
            span = account_label_span(cells[1], colors)
            color = account_color(span.get("color", ""))
            if isinstance(color, AccountColor):
                padded[1] = color.escape + cells[1] + "\x1b[0m" + " " * (widths[1] - len(cells[1]))
        return "| " + " | ".join(padded) + " |"

    return "\n".join([
        rendered(TABLE_HEADINGS),
        rendered(tuple("-" * width for width in widths)),
        *(rendered(row, account=True) for row in rows),
    ])


def _status_subject(status: AccountStatus | CodexStatus) -> str:
    return status.label if _label_is(status.label, "codex") or _label_is(status.label, "claude") else status.folder


def _status_steps(status: AccountStatus | CodexStatus) -> tuple[str, str]:
    setup = f"run accounts.py setup {status.label}"
    login = (f"run CODEX_HOME={shlex.quote(str(status.home))} codex login" if isinstance(status, CodexStatus)
             else f"run CLAUDE_CONFIG_DIR={shlex.quote(str(status.config_dir))} claude and /login")
    return setup, login


def _codex_login_command(home: Path) -> str:
    return f"env CODEX_HOME={shlex.quote(str(home))} codex login"


def status_check_problem(text: str, subject: str, *, setup: str, login: str,
                          access_paths: tuple[str, ...] = (), note_paths: tuple[str, ...] = ()) -> StatusProblem:
    """Convert command diagnostics at the status boundary; launches keep their words."""
    text = text.removeprefix("accounts: ")
    primary, separator, tail = text.partition("; ")
    step = ProblemStep(tail if separator else setup)
    if primary.startswith("cannot read role map from "):
        return StatusProblem("role map", "unavailable", ProblemCause("role", text),
            ProblemStep("restore access to natedev or its saved role map; run accounts.py status --stored"))
    for marker in (" has no account", " has no mapped account"):
        if primary.endswith(marker):
            role = primary.split(marker, 1)[0]
            return StatusProblem(role, "not configured", ProblemCause("role", "the role map selects no account"), step)
    if " is on " in primary and " on this machine" in primary:
        return StatusProblem(primary.split(" is on ", 1)[0], "cannot launch on this machine",
            ProblemCause("role", primary), step)
    read = re.fullmatch(r"could not (read|inspect) (.+?): (.+)", text, re.DOTALL)
    if read is not None:
        path = read[2]
        kind: ProblemKind = "unreadable note" if path in note_paths else "access" if path in access_paths else "check"
        return StatusProblem(subject, f"cannot {read[1]} {path}", ProblemCause(kind, read[3], CauseFile(path),
            CauseAccount(Path(path).stem) if path in note_paths else NoCauseAccount()),
            ProblemStep(f"check the file and its permissions; {setup}"))
    for path in access_paths:
        if primary == f"{path} is missing":
            return StatusProblem(subject, "not set up", ProblemCause("access", f"{path} is missing"), ProblemStep(setup))
        if primary in (f"{path} is not logged in", f"{path} has no readable sign-in"):
            return StatusProblem(subject, "not logged in", ProblemCause("signed out", f"{path} has no readable sign-in"), ProblemStep(login))
        if primary in (f"{path} is not a directory", f"{path} is a link"):
            return StatusProblem(subject, f"cannot use {path}", ProblemCause("access", primary),
                ProblemStep(f"use a real private directory; {setup}"))
    if " has an invalid oauthAccount identity" in primary:
        return StatusProblem(subject, "invalid sign-in", ProblemCause("identity", primary), ProblemStep(login))
    if " has no readable login in its frontmatter" in primary:
        path = primary.split(" has no readable login", 1)[0]
        return StatusProblem(subject, "not selectable", ProblemCause("unreadable note", primary,
            CauseFile(path), CauseAccount(Path(path).stem) if path in note_paths else NoCauseAccount()),
            ProblemStep("set login: in the account note, then " + setup))
    if " has no account note at " in primary:
        return StatusProblem(subject, "not selectable", ProblemCause("note", primary,
            account=CauseAccount(primary.split(" ", 1)[0])),
            ProblemStep("add the account note with its login, then " + setup))
    if primary.startswith("sign in as "):
        hint, _, folder = primary.removeprefix("sign in as ").rpartition(" at ")
        instruction = (primary if _label_is(hint, "codex") or _label_is(hint, "claude")
                       else f"sign in at {folder}; {login}")
        return StatusProblem(subject, "not logged in", ProblemCause("signed out", "the home has no readable sign-in"),
            ProblemStep(instruction))
    if " holds a different login from " in primary:
        return StatusProblem(subject, "wrong sign-in", ProblemCause("wrong login", primary), step)
    if " is logged in as " in primary:
        return StatusProblem(subject, "wrong sign-in", ProblemCause("wrong login", primary.split(" is logged in as ", 1)[0] + f" holds a different login from {subject}"),
            step if separator else ProblemStep(login))
    if " are logged in as " in primary or " hold " in primary:
        homes = primary.split(" are logged in as ", 1)[0].split(" hold ", 1)[0].split(" and ", 1)
        cause = " and ".join(homes) + f" store {subject}'s login; two homes on one login break token refresh"
        location = DuplicateLoginHomes((min(homes), max(homes))) if len(homes) == 2 else NoCauseFile()
        return StatusProblem(subject, "login is stored in two homes", ProblemCause("identity", cause, location),
            ProblemStep(tail if tail.startswith("keep ") else "keep each login in one home"))
    if primary.endswith(" is a link"):
        return StatusProblem(subject, "private file is linked", ProblemCause("check", text, CauseFile(primary.removesuffix(" is a link"))),
            ProblemStep("use a private file in this home; " + setup))
    if primary.startswith(subject + " "):
        primary = primary[len(subject) + 1:]
    return StatusProblem(subject, primary, NoSeparateCause(), step)


def _account_state_problems(status: AccountStatus | CodexStatus) -> list[StatusProblem]:
    if status.is_set_up and status.account_is_safe_to_inspect and status.login:
        return []
    setup, login = _status_steps(status)
    if not status.is_set_up:
        wrong, kind, cause, step = "not set up", "access", "no folder holds this account", setup
    elif not status.account_is_safe_to_inspect:
        wrong, kind, cause, step = "folder unavailable", "access", "its folder could not be read", setup
    else:
        wrong, kind, cause, step = "not logged in", "signed out", "no readable sign-in is stored", login
    return [StatusProblem(_status_subject(status), wrong, ProblemCause(cast(ProblemKind, kind), cause), ProblemStep(step), True, origin="account state",
        state_source=status.state_source)]


def _status_problems(status: AccountStatus | CodexStatus, *, detail: bool, zone: tzinfo) -> list[StatusProblem]:
    subject = _status_subject(status)
    directory = status.home if isinstance(status, CodexStatus) else status.config_dir
    identity = directory / "auth.json" if isinstance(status, CodexStatus) else agent_accounts.claude_config_file(directory)
    test_signin = status.account_is_safe_to_inspect and is_test_login(status.login)
    setup, login_step = _status_steps(status)
    unnoted = unnoted_home_line(directory, status.login)
    source = status.state_source
    note_source = status.note_source
    problems: list[StatusProblem] = []
    for text in status.problems:
        if text == unnoted or (isinstance(status, CodexStatus)
                and isinstance(status.startup, agent_accounts.CodexStartupFailure) and text == status.startup.problem):
            continue
        problem = status_check_problem(text, subject, setup=setup, login=login_step,
        access_paths=(str(directory), status.folder, str(identity)),
        note_paths=(str(note_file.note_path(status.label)),) if _label_is(status.label, "claude") or _label_is(status.label, "codex") else ())
        if isinstance(source, ObservedStateCause) and text == source.diagnostic and isinstance(problem.cause, ProblemCause):
            problem = replace(problem, cause=replace(problem.cause, key=source.key))
        if isinstance(note_source, ObservedStateCause) and text == note_source.diagnostic and isinstance(problem.cause, ProblemCause):
            problem = replace(problem, cause=replace(problem.cause, key=note_source.key))
        problems.append(problem)
    if status.login and not test_signin:
        problems = [replace(problem, step=ProblemStep(f"repair the account note for {subject} with its login; {setup}"))
                    if isinstance(problem.cause, ProblemCause) and problem.cause.kind == "unreadable note"
                    else replace(problem, step=ProblemStep(
                        f"add {_account_note_template('codex' if isinstance(status, CodexStatus) else 'claude')} with the login for {subject}; {setup}"))
                    if isinstance(problem.cause, ProblemCause) and problem.cause.kind == "note"
                    else problem for problem in problems]
    if unnoted in status.problems and not test_signin:
        tool = "codex" if isinstance(status, CodexStatus) else "claude"
        instruction = f"add {_account_note_template(tool)} with the login for {subject}"
        problems.append(StatusProblem(subject, "not selectable", ProblemCause("unnoted", "this login has no account note"),
            ProblemStep(instruction), state_source=note_source))
    if test_signin:
        # A test sign-in causes note advice, but not independent file faults.
        problems = [replace(problem, step=ProblemStep(problem.step.instruction.removesuffix("; " + setup)))
                    if isinstance(problem.step, ProblemStep) else problem
                    for problem in problems if not (isinstance(problem.cause, ProblemCause)
                        and problem.cause.kind in ("note", "unreadable note", "unnoted", "wrong login"))]
        problems.insert(0, test_login_problem(subject, identity, zone))
    else:
        problems.extend(_account_state_problems(status))
    if detail and status.unclassified:
        problems.append(StatusProblem(subject, "unclassified entries", ProblemCause("unclassified", ", ".join(status.unclassified)),
            ProblemStep(f"check these entries in {status.folder}; keep private files in this home")))
    if isinstance(status, AccountStatus):
        for difference in status.mcp_differences.entries:
            count = len(difference.projects)
            scopes = "project" if count == 1 else "projects"
            arguments = (status.label, difference.server)
            command = ("~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py mcp-repair "
                       + shlex.join(("--", *arguments) if any(value.startswith("-") for value in arguments) else arguments))
            problems.append(StatusProblem(subject,
                f"turns {difference.server} {difference.direction} in {count} {scopes} where ~/.claude does not",
                ProblemCause("mcp servers", ", ".join(difference.projects),
                    McpServerCause(difference.server, difference.direction)), ProblemStep(command)))
    bound: list[StatusProblem] = []
    for problem in problems:
        if isinstance(problem.cause, ProblemCause):
            kind: ProblemKind = problem.cause.kind
            problem = replace(problem, cause=replace(problem.cause,
                account=_status_cause_account(status), key=problem.cause.key if isinstance(problem.cause.key, ProblemCauseKey)
                else _status_cause_key(status, kind, problem.cause.location)))
        bound.append(problem)
    if isinstance(status, AccountStatus):
        for unreadable in status.mcp_baseline_problems:
            bound.append(StatusProblem("~/.claude", "cannot read MCP configuration",
                ProblemCause("mcp servers", f"{_codex_folder(unreadable.path)}: {unreadable.reason}", CauseFile(str(unreadable.path)),
                    key=ProblemCauseKey("mcp servers", NoCauseAccount(), CauseFile(str(unreadable.path)))),
                ProblemStep(f"check {_codex_folder(unreadable.path)} and its permissions")))
    return bound


def _status_cause_account(status: AccountStatus | CodexStatus) -> CauseAccount | NoCauseAccount:
    return CauseAccount(status.label) if _label_is(status.label, "claude") or _label_is(status.label, "codex") else NoCauseAccount()


def _status_cause_key(status: AccountStatus | CodexStatus, kind: ProblemKind,
                      specific: CauseFile | DuplicateLoginHomes | UsageServiceFailure | McpServerCause | NoCauseFile = NO_CAUSE_FILE) -> ProblemCauseKey:
    if not isinstance(specific, NoCauseFile):
        return ProblemCauseKey(kind, NoCauseAccount() if isinstance(specific, DuplicateLoginHomes)
                               else _status_cause_account(status), specific)
    location = (str(note_file.note_path(status.label)) if kind in ("note", "unreadable note", "unnoted")
                and isinstance(_status_cause_account(status), CauseAccount) else status.folder)
    return ProblemCauseKey(kind, _status_cause_account(status), CauseFile(str(Path(location).expanduser().absolute())))


def test_login_problem(subject: str, identity: Path, zone: tzinfo) -> StatusProblem:
    file = _codex_folder(identity)
    try:
        stamp = datetime.fromtimestamp(identity.stat().st_mtime, timezone.utc).astimezone(zone)
        written = f"at {stamp:%Y-%m-%d %H:%M %Z}"
    except OSError:
        written = "at an unknown time (the file time could not be read)"
    return StatusProblem(subject, "test sign-in is stored", ProblemCause("test login", f"a test wrote {file} {written}", CauseFile(file),
        CauseAccount(subject) if _label_is(subject, "claude") or _label_is(subject, "codex") else NoCauseAccount()),
        ProblemStep(f"delete {file}"))


def _problem_cause_key(problem: StatusProblem) -> ProblemCauseKey | NoSeparateCause:
    if not isinstance(problem.cause, ProblemCause):
        return NoSeparateCause()
    if isinstance(problem.cause.key, ProblemCauseKey):
        key = problem.cause.key
        if isinstance(key.location, CauseFile):
            return replace(key, location=CauseFile(str(Path(key.location.path).expanduser().absolute())))
        return key
    account = problem.cause.account
    if isinstance(account, NoCauseAccount) and isinstance(problem.cause.location, NoCauseFile):
        account = CauseAccount(problem.subject)
    location = problem.cause.location
    if isinstance(location, CauseFile):
        location = CauseFile(str(Path(location.path).expanduser().absolute()))
    if isinstance(location, DuplicateLoginHomes):
        account = NoCauseAccount()
    return ProblemCauseKey(problem.cause.kind, account, location)


def merge_status_problems(problems: list[StatusProblem]) -> list[StatusProblem]:
    """Merge only diagnostics with the same typed cause and owner."""
    groups: dict[ProblemCauseKey, list[StatusProblem]] = {}
    observation_order: list[StatusProblem | ProblemCauseKey] = []
    result: list[StatusProblem] = []
    direct_causes = {_problem_cause_key(problem) for problem in problems if isinstance(problem.state_source, NoObservedStateCause)}
    roles_by_cause: dict[ProblemCauseKey, list[str]] = {}
    steps_by_cause: dict[ProblemCauseKey, list[str]] = {}
    for problem in problems:
        if isinstance(problem.state_source, ObservedStateCause):
            roles_by_cause.setdefault(problem.state_source.key, []).extend(problem.affected_roles)
            if problem.affected_roles and isinstance(problem.step, ProblemStep):
                steps_by_cause.setdefault(problem.state_source.key, []).append(problem.step.instruction)
    for problem in problems:
        if isinstance(problem.state_source, ObservedStateCause) and problem.state_source.key in direct_causes:
            continue
        own_key = _problem_cause_key(problem)
        if isinstance(own_key, ProblemCauseKey) and own_key in roles_by_cause:
            problem = replace(problem, affected_roles=tuple(dict.fromkeys(roles_by_cause[own_key])))
            if isinstance(problem.step, ProblemStep):
                instruction = problem.step.instruction
                for step in dict.fromkeys(steps_by_cause.get(own_key, [])):
                    if step not in instruction:
                        instruction += "; " + step
                problem = replace(problem, step=ProblemStep(instruction))
        key = _problem_cause_key(problem)
        if isinstance(key, NoSeparateCause) or (problem.origin == "account state"
                and isinstance(problem.state_source, NoObservedStateCause)):
            observation_order.append(problem)
        else:
            if key not in groups:
                groups[key] = []
                observation_order.append(key)
            groups[key].append(problem)
    priority: tuple[ProblemKind, ...] = ("warning", "usage claim", "usage save", "test login", "startup", "unreadable note", "wrong login",
        "identity", "access", "signed out", "unnoted", "note", "legacy", "usage", "credits", "state", "check", "role", "unclassified", "mcp servers")
    for observed in observation_order:
        if isinstance(observed, StatusProblem):
            result.append(observed)
            continue
        related = groups[observed]
        def rank(problem: StatusProblem) -> tuple[int, int]:
            assert isinstance(problem.cause, ProblemCause)
            return (priority.index(problem.cause.kind), {"diagnostic": 0, "role": 1, "account state": 2}[problem.origin])
        chosen = min(related, key=lambda item: (rank(item), render_status_problem(item)))
        assert isinstance(chosen.cause, ProblemCause)
        if chosen.cause.kind == "signed out":
            steps = list(dict.fromkeys(problem.step.instruction for problem in related
                if problem.origin == "diagnostic" and isinstance(problem.step, ProblemStep)))
            if steps:
                chosen = replace(chosen, step=ProblemStep("; ".join(steps)))
        if any(problem.footnote and problem.origin != "account state" for problem in related):
            chosen = replace(chosen, footnote=True)
        result.append(chosen)
    # The same diagnostic can come from two inventory rows for one account.
    unique: dict[str, StatusProblem] = {}
    for problem in result:
        _ = unique.setdefault(render_status_problem(problem), problem)
    return list(unique.values())


def _usage_problem_identity(problem: StatusProblem, row: StatusRow, status: AccountStatus | CodexStatus) -> StatusProblem:
    """Only the producer's startup observation identifies a home fault."""
    assert isinstance(problem.cause, ProblemCause)
    key = (ProblemCauseKey("usage", _status_cause_account(status), UsageServiceFailure(row.tool, row.login, row.read_outcome))
           if problem.cause.kind == "usage" else _status_cause_key(status, problem.cause.kind))
    return replace(problem, cause=replace(problem.cause, key=key))


def _role_problem(error: AccountsError | str, note_paths: tuple[str, ...]) -> StatusProblem:
    problem = status_check_problem(str(error), "roles", setup="check the role map on natedev",
        login="check the selected account", note_paths=note_paths)
    source = error.source if isinstance(error, AccountsError) else NO_OBSERVED_STATE_CAUSE
    return replace(problem, origin="role", state_source=source,
        affected_roles=(problem.subject,) if isinstance(source, ObservedStateCause) and problem.subject != "roles" else ())


def _test_signin_role_advice(problem: StatusProblem, test_accounts: set[CauseAccount | NoCauseAccount]) -> bool:
    """A test sign-in must not receive account-note repair advice."""
    return (problem.origin == "role" and isinstance(problem.cause, ProblemCause)
            and problem.cause.account in test_accounts
            and problem.cause.kind in ("note", "unreadable note", "unnoted", "wrong login"))


def _status_workers_account() -> CodexWorkersAccount:
    selected_workers = role_account("workers")
    label = read_role_map().workers
    if not label:
        raise AccountsError("accounts: workers has no mapped account; run accounts.py set-role workers <codexN>")
    selected = agent_accounts.codex_account_home(label)
    if not isinstance(selected, agent_accounts.CodexHomeHoldingLogin):
        kind: ProblemKind = "signed out" if selected.home.is_dir() else "access"
        state = "not logged in" if selected.home.is_dir() else "not set up"
        step = (f"CODEX_HOME={shlex.quote(str(selected.home))} codex login" if selected.home.is_dir()
                else f"run accounts.py setup {label}")
        diagnostic = f"accounts: workers is on {label}, which is {state} on this machine; {step}"
        raise AccountsError(diagnostic, source=ObservedStateCause(diagnostic,
            ProblemCauseKey(kind, CauseAccount(label), CauseFile(str(selected.home)))))
    return selected_workers


def codex_status_labels() -> frozenset[str]:
    """List the labels that the stored status board shows for Codex."""
    with role_map.stored_role_map():
        try:
            workers_home = _status_workers_account().home
        except AccountsError:
            workers_home = accounts_home() / ".codex"
        return frozenset(status.label for status in codex_statuses(workers_home))


@dataclass(frozen=True)
class MissingPageAccount:
    """The local observation has no row for the selected account."""


def _claude_role_directories(groups: GroupAccounts, *,
                             report_problem: Callable[[AccountsError | str], None],
                             observed: Mapping[str, AccountStatus] | None = None) -> dict[ClaudeGroup, Path]:
    directories: dict[ClaudeGroup, Path] = {}
    for group in CLAUDE_GROUPS:
        if group == "producers" and group not in groups:
            if "showrunners" in directories:
                directories[group] = directories["showrunners"]
            continue
        label = group_label(groups, group)
        if isinstance(label, GroupNotConfigured):
            report_problem(f"accounts: {group} has no account; run accounts.py move {group} <claudeN>")
        elif _label_is(label, "claude"):
            try:
                saved = None if observed is None else observed.get(label, MissingPageAccount())
                directories[group] = _claude_role_selection(group, label, observed=saved).dir
            except AccountsError as error:
                report_problem(error)
    return directories


def default_worker_profiles() -> tuple[models_registry.RoleProfile, ...]:
    text = models_registry.registry_text()
    profiles = registry_rows.role_values(text).get(("roles", "worker.model"))
    return models_registry.parse_role_profiles(profiles) if profiles is not None else ()


def default_worker_family() -> str:
    """The first profile sets the default program for workers."""
    profiles = default_worker_profiles()
    return profiles[0].family if profiles else ""


def _read_status(source: UsageSource, *, detail: bool, include_models: bool = False,
                 account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> StatusReading:
    """One table row per account folder, then one line for each thing wrong in a folder.

    With `detail`, also unknown entries, each live session, the Codex workers and recent moves.
    """
    account_config = read_account_settings(account_config)
    zone = user_zone()
    saved = _read_accounts_page_observation() if isinstance(source, AccountsPageUsage) else None
    statuses = list(saved.claude) if saved is not None else account_statuses()
    claude_problems = [_status_problems(status, detail=detail, zone=zone) for status in statuses]
    for diagnostics in claude_problems:
        for problem in diagnostics:
            _observe_status_problem(problem)
    role_problems: list[AccountsError | str] = []
    try:
        selected_workers = saved.workers_account() if saved is not None else _status_workers_account()
    except AccountsError as error:
        role_problems.append(error)
        _observe_status_problem(_role_problem(error, tuple(str(note_file.note_path(status.label)) for status in statuses)))
        selected_workers = CodexWorkersAccount("", accounts_home() / ".codex")
    codex = saved.codex_statuses(selected_workers) if saved is not None else codex_statuses(selected_workers.home)
    if not selected_workers.label:
        codex = [replace(status, role="spare") if status.role == CODEX_ROLE else status for status in codex]
    codex_problems = [_status_problems(status, detail=detail, zone=zone) for status in codex]
    for diagnostics in codex_problems:
        for problem in diagnostics:
            _observe_status_problem(problem)
    now = datetime.now(timezone.utc)
    store_problems: list[StatusProblem] = []
    represented_stderr: set[str] = set()
    usage = _stored_usage(statuses, codex, now, source, problems=store_problems, represented_stderr=represented_stderr, account_config=account_config)
    usage_rows: list[StatusRow] = []
    for status in [*statuses, *codex]:
        tool = "Codex" if isinstance(status, CodexStatus) else "Claude"
        row = _status_row(status, usage.get(usage_store.key(tool, status.login)), now, (), account_config=account_config)
        usage_rows.append(row)
        for problem in _read_failure_problem(row, zone, status.startup if isinstance(status, CodexStatus) else NO_STARTUP_FAILURE, now=now, account_config=account_config):
            _observe_status_problem(_usage_problem_identity(problem, row, status))
    workers_claude_label = ""
    test_routes: role_map.TestAccounts | role_map.MalformedTestAccounts = role_map.TestAccounts()
    accounts_by_role: dict[str, dict[str, str]] = {}
    try:
        groups = group_accounts()
        routes = read_role_map()
        accounts_by_role = role_accounts(routes)
        test_routes = routes.test
        workers_claude = routes.workers_claude
        if (isinstance(workers_claude, role_map.NamedWorkersClaudeAccount) and now < workers_claude.until
                and any(status.label == workers_claude.label for status in statuses)):
            try:
                family = default_worker_family()
            except (OSError, ValueError):
                # Keep the named route when the registry is unavailable.
                family = ""
            if family != "codex":
                workers_claude_label = workers_claude.label
    except AccountsError as error:
        if isinstance(source, RefreshStaleUsage):
            raise
        if str(error) not in role_problems:
            role_problems.append(error)
            _observe_status_problem(_role_problem(error, tuple(str(note_file.note_path(status.label)) for status in [*statuses, *codex])))
        groups = GroupAccounts()
        codex = [replace(status, role=NO_VALUE) for status in codex]

    def report_role_problem(problem: AccountsError | str) -> None:
        role_problems.append(problem)
        paths = tuple(str(note_file.note_path(status.label)) for status in statuses) if isinstance(problem, AccountsError) else ()
        _observe_status_problem(_role_problem(problem, paths))

    group_directories = _claude_role_directories(groups, report_problem=report_role_problem,
        observed={status.label: status for status in statuses} if saved is not None else None)
    all_statuses: list[AccountStatus | CodexStatus] = [*statuses, *codex]
    rows = tuple(
        replace(row, roles=(("spare" if workers_claude_label else status.role),)
                if status.role in (CODEX_ROLE, "spare") else (),
                limit_reset_count=_codex_limit_reset_count(status.label))
        if isinstance(status, CodexStatus)
        else replace(row, roles=tuple(group for group, directory in group_directories.items()
                                      if status.config_dir == directory)
                     + (("workers",) if status.label == workers_claude_label else ()))
        for row, status in zip(usage_rows, all_statuses, strict=True)
    )
    local_sessions = saved.sessions if saved is not None else _read_local_role_sessions(
        groups, include_models=include_models, include_session_starts=include_models)
    rows, session_inputs = _count_role_sessions(rows, local_sessions, include_test=isinstance(source, AccountsPageUsage))
    if "producers" not in groups:
        rows = tuple(replace(row, inherited_roles=("producers",)) if "producers" in row.selected_roles else row
                     for row in rows)
    diagnostics = [problem for local in (*claude_problems, *codex_problems) for problem in local]
    problems: list[StatusProblem] = list(store_problems)
    problems.extend(_map_provenance_problem(role_map.observed_map_provenance()))
    for row, status in zip(rows, all_statuses):
        for problem in _read_failure_problem(row, zone, status.startup if isinstance(status, CodexStatus) else NO_STARTUP_FAILURE, now=now, account_config=account_config):
            problems.append(_usage_problem_identity(problem, row, status))
    note_paths = tuple(str(note_file.note_path(status.label)) for status in all_statuses
                       if isinstance(_status_cause_account(status), CauseAccount))
    test_accounts = {_status_cause_account(status) for status in all_statuses if is_test_login(status.login)}
    for error in role_problems:
        problem = _role_problem(error, note_paths)
        if _test_signin_role_advice(problem, test_accounts):
            continue
        problems.append(problem)
    main_login = _default_claude_login() if saved is None else saved.default_claude_login
    if is_test_login(main_login):
        problems.append(test_login_problem("~/.claude", agent_accounts.claude_config_file(main_config_dir()), zone))
    codex_home = accounts_home() / ".codex"
    codex_login = _codex_home_login(codex_home) if saved is None else saved.default_codex_login
    if codex_login:
        home_status = next((status for status in codex if status.home == codex_home), None)
        subject = next((_status_subject(status) for status in codex
                        if status.login.casefold() == codex_login.casefold()), "~/.codex")
        if home_status is None and is_test_login(codex_login):
            problems.append(test_login_problem(subject, codex_home / "auth.json", zone))
    problems.extend(diagnostics)
    for problem in problems:
        _observe_status_problem(problem)
    merged = merge_status_problems(problems)
    notes: list[str] = [status_note.StatusNote(render_status_problem(problem),
        login_state_unknown=problem.login_state_unknown, usage_failure=problem.usage_failure) for problem in merged]
    hand_steps = tuple(render_status_problem(problem) for problem in merged if is_hand_step(problem))
    if local_sessions.claude_registry_unreadable:
        rows = tuple(
            replace(row, models_by_role={}, model_names_by_role={}, role_counts_by_machine={_session_counts_machine(): {}},
                    role_counts=tuple(NoRoleCount() if role == "spare" else UnknownRoleCounts() for role in row.roles))
            if row.tool == "claude" else row for row in rows)
        notes.append(f"{_session_counts_machine()}: Claude session registry unreadable. Claude session counts are unknown.")
    notes.extend(local_sessions.native_account_problems)
    if saved is not None and not saved.available:
        missing_note = "The saved Accounts observation is unavailable."
        notes.append(missing_note)
        hand_steps = (*hand_steps, missing_note)
    detail_lines: tuple[str, ...] = ()
    if detail:
        journal = moves.read_journal()
        live_lines = ((*local_sessions.session_lines, *_workers_status_lines(now, selected_workers, local_sessions.continuation_lines, account_config=account_config))
                      if isinstance(source, RefreshStaleUsage) else ())
        detail_lines = (*(f"{row.label}: {_role_count_text(row, role)}" for row in rows for role in row.roles if role != "spare"), *live_lines,
            *_move_status_lines(moves.account_moves(journal), zone, account_config=account_config), *_routing_status_lines(journal, zone))
    return StatusReading(rows, tuple(notes), detail_lines, zone, now, tuple(represented_stderr), session_inputs,
                         claude_registry_unreadable=local_sessions.claude_registry_unreadable,
                         live_claude_accounts=local_sessions.live_claude_accounts, hand_steps=hand_steps,
                         local_sessions=local_sessions, test_routes=test_routes, role_accounts=accounts_by_role,
                         legacy_workers_target=(saved.legacy_workers_target(source.legacy_claude_home, group_directories)
                             if isinstance(source, AccountsPageUsage) and saved is not None else None))


@dataclass
class StatusDiagnostics:
    """The command owns diagnostics until its output has been delivered."""

    problems: list[StatusProblem] = field(default_factory=list)
    raw: list[str] = field(default_factory=list)
    counterparts: dict[str, tuple[str, ...]] = field(default_factory=dict)
    included_raw: dict[str, tuple[str, ...]] = field(default_factory=dict)
    delivered: set[str] = field(default_factory=set)
    recovered: set[str] = field(default_factory=set)

    def observe(self, problem: StatusProblem, raw: tuple[str, ...] = (), *, included_raw: tuple[str, ...] = ()) -> None:
        if isinstance(problem.cause, ProblemCause) and problem.cause.kind in ("usage claim", "usage save"):
            prior = next((item for item in self.problems if _problem_cause_key(item) == _problem_cause_key(problem)
                          and item.subject == problem.subject), None)
            if prior is not None:
                self.problems.remove(prior)
        if problem not in self.problems:
            self.problems.append(problem)
        if raw:
            self.counterparts[render_status_problem(problem)] = tuple(dict.fromkeys(raw))
        if included_raw:
            self.included_raw[render_status_problem(problem)] = tuple(dict.fromkeys(included_raw))

    def recover_save(self, report: agent_accounts.Report) -> None:
        self.recovered.update(agent_accounts.usage_store_warning_line(warning)
            for warning in report.store_warnings if isinstance(warning, agent_accounts.UsageSaveFailed))
        self.problems[:] = [problem for problem in self.problems if not (
            isinstance(problem.cause, ProblemCause) and problem.cause.kind == "usage save"
            and render_status_problem(problem) in self.counterparts
            and any(line in self.recovered for line in self.counterparts[render_status_problem(problem)]))]

    def retain_raw(self, text: str, *, delivered: bool) -> None:
        lines = [line for line in text.splitlines() if line.strip()]
        self.raw.extend(lines)
        if delivered:
            self.delivered.update(lines)

    def replay(self, *, final_error: str = "") -> None:
        represented = set(self.recovered)
        if final_error:
            represented.add(final_error)
        test_accounts = {problem.cause.account for problem in self.problems
                         if isinstance(problem.cause, ProblemCause) and problem.cause.kind == "test login"}
        problems = [problem for problem in self.problems if not _test_signin_role_advice(problem, test_accounts)]
        for problem in merge_status_problems(problems):
            line = render_status_problem(problem)
            counterparts = self.counterparts.get(line, ())
            if line != final_error and not any(raw in self.delivered for raw in counterparts):
                print(line, file=sys.stderr)
            represented.update(counterparts)
            represented.update(self.included_raw.get(line, ()))
        for line in dict.fromkeys(self.raw):
            if line not in represented and line not in self.delivered:
                print(line, file=sys.stderr)


@dataclass(frozen=True)
class NoStatusDiagnostics:
    """No status command is collecting observations."""


_status_diagnostics: ContextVar[StatusDiagnostics | NoStatusDiagnostics] = ContextVar(
    "status_diagnostics", default=NoStatusDiagnostics())


def _observe_status_problem(problem: StatusProblem, raw: tuple[str, ...] = (), *, included_raw: tuple[str, ...] = ()) -> None:
    diagnostics = _status_diagnostics.get()
    if isinstance(diagnostics, StatusDiagnostics):
        diagnostics.observe(problem, raw, included_raw=included_raw)


def _map_provenance_problem(provenance: role_map.RoleMapProvenance) -> list[StatusProblem]:
    if not isinstance(provenance, role_map.CachedAfterFetchFailure):
        return []
    stamp = provenance.at.astimezone(user_zone()).strftime("%Y-%m-%d %H:%M %Z")
    cause = f"natedev fetch failed: {provenance.failure}"
    return [StatusProblem("role map", "using saved assignments",
        ProblemCause("role", f"map saved at {stamp}; {cause}", CauseFile(str(role_map.role_map_cache_file()))),
        ProblemStep("restore access to natedev; run accounts.py status again"))]


def _observe_map_provenance(provenance: role_map.RoleMapProvenance) -> None:
    for problem in _map_provenance_problem(provenance):
        _observe_status_problem(problem, (role_map.cached_map_warning(provenance),)
            if isinstance(provenance, role_map.CachedAfterFetchFailure) else ())


class DiagnosticStream(io.StringIO):
    """Capture complete diagnostics while preserving terminal delivery."""

    def __init__(self, terminal: TextIO) -> None:
        super().__init__()
        self.terminal: TextIO = terminal

    @override
    def write(self, text: str) -> int:
        if self.terminal.isatty():
            _ = self.terminal.write(text)
        return super().write(text)

    @override
    def isatty(self) -> bool:
        return self.terminal.isatty()


_QUERY_LIMIT_SECONDS = r"[0-9]+(?:\.[0-9]+)?(?:e[+-][0-9]+)?"
_PANE_QUERY_LIMIT = re.compile(rf"herdr pane (list|process-info)(?: --pane \S+)?: no answer after ({_QUERY_LIMIT_SECONDS}) s")
_PANE_SCAN_TIMEOUT_REASON = re.compile(
    r"(?:The Herdr pane scan|The Herdr pane list query|A Herdr pane process query) reached its time limit of"
    + r" [0-9]+\.[0-9]{3} s\. Elapsed scan time was [0-9]+\.[0-9]{3} s\."
)


@dataclass(frozen=True)
class _PaneScanTiming:
    started: float
    deadline: float

    def timeout_reason(self, reason: str) -> str:
        if reason == "deadline passed" and math.isfinite(self.deadline):
            limit = max(0.0, self.deadline - self.started)
            step = "The Herdr pane scan"
        elif (match := _PANE_QUERY_LIMIT.fullmatch(reason)) is not None:
            limit = float(match[2])
            if not math.isfinite(limit):
                return ""
            step = "The Herdr pane list query" if match[1] == "list" else "A Herdr pane process query"
        else:
            return ""
        elapsed = time.monotonic() - self.started
        return f"{step} reached its time limit of {limit:.3f} s. Elapsed scan time was {elapsed:.3f} s."


class LaunchWarningKind(Enum):
    ROW_PANE_STARTING = (r"herdr (?P<location>[^:\s]+:\S+): pane is starting", "pane is starting")
    ROW_PANE_EVIDENCE_UNKNOWN = (
        r"herdr (?P<location>[^:\s]+:\S*) tab \S*: pane evidence is unknown: (?P<reason>.*); row placement retained",
        "pane evidence is unknown; row placement retained",
    )
    WORKER_PANE_EVIDENCE_INCOMPLETE = (
        r"anomaly: [^:\r\n]+: (?:pane evidence is incomplete; absence is unproved"
        + rf"|(?P<reason>deadline passed|herdr pane list: no answer after {_QUERY_LIMIT_SECONDS} s))"
        + r"; correct the evidence and retry",
        "pane evidence is incomplete; absence is unproved; correct the evidence and retry",
    )

    SESSION_FOLDER_HELD = ("session folder: publication name held", "session folder: publication name held")
    SESSION_FOLDER_ERROR = ("session folder: preparation failed", "session folder: preparation failed")

    def __init__(self, pattern: str, message: str) -> None:
        self.pattern = re.compile(pattern)
        self.message = message

    def example(self, location: str) -> str:
        if re.fullmatch(r"[A-Za-z0-9_.-]+:w[0-9]+:p[A-Za-z0-9]+", location):
            return f"herdr {location}: {self.message}"
        return self.message

    def stored_example(self, line: str) -> str:
        match = self.pattern.fullmatch(line)
        location = (match.groupdict().get("location", "") if match else
                    line.removeprefix("herdr ").removesuffix(f": {self.message}"))
        return self.example(location)

    def local_reason(self, value: object) -> str:
        if not isinstance(value, str):
            return ""
        if self is LaunchWarningKind.SESSION_FOLDER_ERROR:
            return value if value in errno.errorcode.values() or value in {
                "lock or selection timeout", "lock busy", "invalid folder or session", "file operation failed",
            } else ""
        # Error text can contain local data. Keep only fixed reasons from the pane scan.
        if self is not LaunchWarningKind.ROW_PANE_STARTING and _PANE_SCAN_TIMEOUT_REASON.fullmatch(value):
            return value
        if self is not LaunchWarningKind.ROW_PANE_EVIDENCE_UNKNOWN:
            return ""
        reason = value.partition(". Foreground programs are ")[0]
        if reason in {
            "agent argv is unavailable",
            "another foreground Codex process has no arguments",
            "Codex launch identity is unavailable",
            "foreground process ancestry is unavailable",
            "foreground process is outside the Codex process tree",
            "foreground thread group is unavailable",
        }:
            return reason
        return ""


@dataclass(frozen=True)
class LaunchWarningReportKey:
    day: str
    kind: LaunchWarningKind
    legacy: bool = False

    def delivery_key(self) -> str:
        prefix = "accounts-launch-warning" if self.legacy else "accounts-launch-warning-utc"
        return f"{prefix}:{self.kind.name}:{self.day}"


@dataclass(frozen=True)
class DailyLaunchWarning:
    first_line: str
    first_seen: datetime
    last_seen: datetime
    read_count: int
    reported: bool = False
    reason: str = ""

    def include_capture(self, example: str, reason: str, seen_at: datetime, *, first_in_read: bool) -> DailyLaunchWarning:
        prior_timeout = _PANE_SCAN_TIMEOUT_REASON.fullmatch(self.reason) is not None
        timeout = _PANE_SCAN_TIMEOUT_REASON.fullmatch(reason) is not None
        use_reason = bool(reason) and (timeout if prior_timeout != timeout else not self.reason or seen_at < self.first_seen)
        return replace(self, first_line=example if seen_at < self.first_seen else self.first_line,
                       reason=reason if use_reason else self.reason,
                       first_seen=min(self.first_seen, seen_at), last_seen=max(self.last_seen, seen_at),
                       read_count=self.read_count + int(first_in_read))


@dataclass
class LaunchWarningRecord:
    day: date
    warnings: dict[LaunchWarningReportKey, DailyLaunchWarning] = field(default_factory=dict)


@dataclass(frozen=True)
class LaunchWarningReport:
    key: LaunchWarningReportKey
    text: str


def _launch_warning_now() -> datetime:
    return datetime.now(timezone.utc)


class LaunchWarningStream(DiagnosticStream):
    """Save each launch warning when the stream captures it."""

    def __init__(self, terminal: TextIO) -> None:
        super().__init__(terminal)
        self.launch_lines: set[str] = set()
        self._record_path: Path = _launch_warning_record()
        self._counted: set[LaunchWarningReportKey] = set()
        self._record_errors: list[OSError] = []
        self._partial: str = ""
        self._pane_scan: _PaneScanTiming | None = None

    @contextmanager
    def pane_scan(self) -> Generator[None]:
        previous = self._pane_scan
        self._pane_scan = _PaneScanTiming(time.monotonic(), worker_lifecycle.effective_deadline())
        try:
            yield
        finally:
            self._pane_scan = previous

    @override
    def write(self, text: str) -> int:
        *lines, self._partial = (self._partial + text).split("\n")
        for line in lines:
            self._observe(line.removesuffix("\r"))
        return super().write(text)

    def finish(self, *, report: bool = True) -> None:
        if self._partial:
            self._observe(self._partial.removesuffix("\r"))
        for error in self._record_errors:
            _launch_warning_error("could not record observations", error)
        if report:
            _retry_launch_warning_reports(self._record_path)

    def _observe(self, line: str) -> None:
        for kind in LaunchWarningKind:
            match = kind.pattern.fullmatch(line)
            if match is None:
                continue
            fields = match.groupdict()
            raw_reason = fields.get("reason") or ""
            timing = self._pane_scan.timeout_reason(raw_reason) if self._pane_scan is not None and raw_reason else ""
            if kind is LaunchWarningKind.WORKER_PANE_EVIDENCE_INCOMPLETE and raw_reason and not timing:
                continue
            seen_at = _launch_warning_now()
            if kind is not LaunchWarningKind.WORKER_PANE_EVIDENCE_INCOMPLETE or not raw_reason:
                self.launch_lines.add(line)
            reason = timing or kind.local_reason(raw_reason)
            example = kind.example(fields.get("location", ""))
            try:
                _record_launch_warning(self._record_path, kind, example, reason, seen_at, self._counted)
            except OSError as error:
                self._record_errors.append(error)
            return


def _record_folder_warning(kind: LaunchWarningKind, reason: str = "") -> None:
    try:
        _record_launch_warning(_launch_warning_record(), kind, kind.message, reason, _launch_warning_now(), set())
    except OSError as error:
        _launch_warning_error("could not record the session folder warning", error)


def _record_folder_error(error: OSError | ValueError) -> None:
    # Paths and process arguments can contain private data.
    if isinstance(error, TimeoutError):
        reason = "lock or selection timeout"
    elif isinstance(error, BlockingIOError):
        reason = "lock busy"
    elif isinstance(error, ValueError):
        reason = "invalid folder or session"
    else:
        reason = errno.errorcode.get(error.errno or 0, "file operation failed")
    _record_folder_warning(LaunchWarningKind.SESSION_FOLDER_ERROR, reason)


def _launch_warning_record() -> Path:
    return _accounts_state_dir() / "launch_warnings.json"


def _load_launch_warning_record(path: Path, day: date) -> LaunchWarningRecord:
    try:
        raw = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return LaunchWarningRecord(day)
    if not isinstance(raw, dict):
        raise ValueError("expected a launch warning record")
    fields = cast(dict[str, object], raw)
    schema = fields.get("schema", 1)
    if type(schema) is not int or schema not in (1, 2, 3):
        raise ValueError("unknown launch warning record schema")
    stored_day, past = fields.get("day"), fields.get("pending", {})
    if not isinstance(stored_day, str) or not isinstance(past, dict):
        raise ValueError("expected a day and pending launch warnings")
    legacy = schema < 3
    record = LaunchWarningRecord(day if legacy else date.fromisoformat(stored_day))
    days = {(key, legacy): value for key, value in cast(dict[str, object], past).items()}
    if not legacy:
        if any(date.fromisoformat(key) >= record.day for key, _ in days):
            raise ValueError("expected pending launch warnings from earlier days")
        legacy_days = fields.get("legacy", {})
        if not isinstance(legacy_days, dict):
            raise ValueError("expected legacy launch warnings")
        days.update(((key, True), value) for key, value in cast(dict[str, object], legacy_days).items())
    days[stored_day, legacy] = fields.get("warnings")
    sanitized = False
    for (observed_day, legacy_day), warnings in days.items():
        if not isinstance(warnings, dict):
            raise ValueError("expected launch warnings for the day")
        for name, value in cast(dict[str, object], warnings).items():
            if name == "CODEX_PANE_STARTING":
                sanitized = True
                continue
            kind = LaunchWarningKind[name]
            if not isinstance(value, dict):
                raise ValueError("expected a launch warning observation")
            observation = cast(dict[str, object], value)
            line, first, last, count, reported = (observation.get(key) for key in
                ("first_line", "first_seen", "last_seen", "read_count", "reported"))
            if not (isinstance(line, str) and isinstance(first, str) and isinstance(last, str)
                    and isinstance(count, int) and not isinstance(count, bool) and count > 0 and isinstance(reported, bool)):
                raise ValueError("invalid launch warning observation")
            first_seen = _stored_time(first)
            last_seen = _stored_time(last)
            if first_seen is None or last_seen is None or first_seen > last_seen:
                raise ValueError("invalid launch warning times")
            if not legacy_day and any(stamp.utcoffset() != timedelta(0) or stamp.date().isoformat() != observed_day
                                      for stamp in (first_seen, last_seen)):
                raise ValueError("launch warning time does not match its UTC day")
            example = kind.stored_example(line)
            saved_reason = observation.get("reason", "")
            reason = kind.local_reason(saved_reason)
            sanitized |= example != line or reason != saved_reason
            record.warnings[LaunchWarningReportKey(observed_day, kind, legacy_day)] = DailyLaunchWarning(
                example, first_seen, last_seen, count, reported, reason)
    if sanitized:
        _save_launch_warning_record(path, record)
    return record


def _save_launch_warning_record(path: Path, record: LaunchWarningRecord) -> None:
    days: dict[str, dict[str, object]] = {}
    legacy: dict[str, dict[str, object]] = {}
    for key, item in record.warnings.items():
        entry: dict[str, object] = {
            "first_line": item.first_line, "first_seen": item.first_seen.isoformat(), "last_seen": item.last_seen.isoformat(),
            "read_count": item.read_count, "reported": item.reported,
        }
        if item.reason:
            entry["reason"] = item.reason
        group = legacy if key.legacy else days
        group.setdefault(key.day, {})[key.kind.name] = entry
    day = record.day.isoformat()
    current = days.pop(day, {})
    data: dict[str, object] = {"schema": 3, "day": day, "warnings": current}
    if days:
        data["pending"] = days
    if legacy:
        data["legacy"] = legacy
    atomic_file.write_text_atomic(path, json.dumps(data) + "\n", new_file_mode=0o600)


def _launch_warning_error(action: str, error: Exception) -> None:
    print(f"accounts: launch warnings: {action}: {' '.join(str(error).splitlines())}", file=sys.stderr)


def _send_launch_warning(report: LaunchWarningReport) -> None:
    from scripts.production import duty_alert, staff

    recipient = duty_alert.recipient(staff.Duty.ACCOUNT_LAUNCH_WARNINGS)
    result = subprocess.run(session_send.send_argv("--to", recipient.address, "--from", "accounts",
                                                   "--key", report.key.delivery_key(), "--once-per-key",
                                                   "--text", recipient.message(report.text),
                                                   urgent=False),
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
    outcome = send_result.send_outcome(result.returncode, result.stdout)
    if isinstance(outcome, send_result.ConfirmedSendOutcome):
        header = outcome.header
        if header.outcome in ("sent", "skipped", "queued") or (
                header.outcome == "kept" and header.detail.startswith("durable acceptance. ")):
            return
    raise OSError(failure_detail(result))


def _launch_warning_report(key: LaunchWarningReportKey, item: DailyLaunchWarning) -> LaunchWarningReport:
    name = key.kind.name.lower().replace("_", " ")
    stamp = item.first_seen.astimezone(user_zone()).strftime("%Y-%m-%d %H:%M:%S %Z")
    if key.kind in (LaunchWarningKind.SESSION_FOLDER_HELD, LaunchWarningKind.SESSION_FOLDER_ERROR):
        detail = f" ({item.reason})" if item.reason else ""
        return LaunchWarningReport(key, f"Claude launch without a session folder. {key.kind.message}{detail}. "
                                   + f"First seen {stamp}. Count {item.read_count}.")
    reads = "read" if item.read_count == 1 else "reads"
    timing = f"{item.reason} " if _PANE_SCAN_TIMEOUT_REASON.fullmatch(item.reason) else ""
    return LaunchWarningReport(key,
        "Track this Accounts page launch warning (item 483): "
        + f"{name} seen; example: {item.first_line}; first seen {stamp}. "
        + timing
        + f"Observed in {item.read_count} status {reads}. The page shows no launch warning. "
        + "The record ~/.local/state/accounts/launch_warnings.json has the first time and the count for each kind.")


def _deliver_launch_warnings(path: Path) -> int:
    """Send pending reports under the inherited sender lock."""
    lock = path.with_suffix(".lock")
    failed = False
    try:
        day = _launch_warning_now().astimezone(timezone.utc).date()
        with file_lock.exclusive(lock):
            record = _load_launch_warning_record(path, day)
            pending = [key for key, item in record.warnings.items() if not item.reported]
        for key in pending:
            with file_lock.exclusive(lock):
                record = _load_launch_warning_record(path, day)
                item = record.warnings.get(key)
                if item is None or item.reported:
                    continue
            try:
                _send_launch_warning(_launch_warning_report(key, item))
            except (OSError, OverflowError, ValueError, subprocess.SubprocessError) as error:
                _launch_warning_error("could not send report", error)
                failed = True
                continue
            with file_lock.exclusive(lock):
                record = _load_launch_warning_record(path, day)
                if (item := record.warnings.get(key)) is not None:
                    if key.legacy or key.day == record.day.isoformat():
                        record.warnings[key] = replace(item, reported=True)
                    else:
                        del record.warnings[key]
                    _save_launch_warning_record(path, record)
    except (OSError, ValueError, KeyError) as error:
        _launch_warning_error("could not send report", error)
        failed = True
    return int(failed)


def _start_launch_warning_report(path: Path) -> None:
    claim = file_lock.take_exclusive(path.with_suffix(".sender.lock"))
    if not isinstance(claim, file_lock.ExclusiveLock):
        return
    with closing(claim), os.fdopen(os.open(path.with_suffix(".log"),
            os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "ab") as log:
        child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "launch-warning-report", str(path)],
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                 pass_fds=(claim.descriptor,), start_new_session=True)
    Thread(target=child.wait, daemon=True).start()


def _load_current_launch_warning_record(path: Path, day: date) -> tuple[LaunchWarningRecord, bool]:
    """Load under the record lock. Return whether the day changed or the record needs repair."""
    try:
        record = _load_launch_warning_record(path, day)
    except (ValueError, KeyError):
        _ = path.rename(path.with_name(f"{path.name}.{time_ns()}.corrupt"))
        return LaunchWarningRecord(day), True
    if record.day >= day:
        return record, False
    record.day = day
    record.warnings = {key: item for key, item in record.warnings.items() if key.legacy or not item.reported}
    return record, True


def _record_launch_warning(path: Path, kind: LaunchWarningKind, example: str, reason: str, seen_at: datetime,
                           counted: set[LaunchWarningReportKey]) -> None:
    seen_at = seen_at.astimezone(timezone.utc)
    day = seen_at.date()
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_suffix(".lock")):
        record, _ = _load_current_launch_warning_record(path, day)
        key = LaunchWarningReportKey(day.isoformat(), kind)
        prior = record.warnings.get(key)
        record.warnings[key] = (DailyLaunchWarning(example, seen_at, seen_at, 1, reason=reason) if prior is None else
                                prior.include_capture(example, reason, seen_at, first_in_read=key not in counted))
        _save_launch_warning_record(path, record)
        counted.add(key)


def _retry_launch_warning_reports(path: Path) -> None:
    try:
        if not path.exists():
            return
        with file_lock.exclusive(path.with_suffix(".lock")):
            day = _launch_warning_now().astimezone(timezone.utc).date()
            record, changed = _load_current_launch_warning_record(path, day)
            if changed:
                _save_launch_warning_record(path, record)
            pending = any(not item.reported for item in record.warnings.values())
    except OSError as error:
        _launch_warning_error("could not record observations", error)
        return
    if pending:
        try:
            _start_launch_warning_report(path)
        except OSError as error:
            _launch_warning_error("could not start report", error)


@role_map.role_map_command
def read_status(*, source: UsageSource = REFRESH_STALE_USAGE, detail: bool = False, include_models: bool = False,
                include_upcoming_move_lines: bool = True,
                account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> StatusReading:
    """Read each account once; retain diagnostics before any later failure."""
    account_config = read_account_settings(account_config)
    enclosing = _status_diagnostics.get()
    diagnostics = enclosing if isinstance(enclosing, StatusDiagnostics) else StatusDiagnostics()
    token = _status_diagnostics.set(diagnostics)
    tty = sys.stderr.isatty()
    held = LaunchWarningStream(sys.stderr)
    try:
        with (redirect_stderr(held), role_map.observe_map_reads(_observe_map_provenance),
              role_map.stored_role_map() if isinstance(source, StoredUsageOnly) else nullcontext()):
            reading = _with_upcoming_moves(_read_status(
                source, detail=detail, include_models=include_models, account_config=account_config),
                include_lines=include_upcoming_move_lines)
    except BaseException:
        diagnostics.retain_raw(held.getvalue(), delivered=tty)
        if not isinstance(enclosing, StatusDiagnostics):
            diagnostics.replay()
        raise
    finally:
        _status_diagnostics.reset(token)
        held.finish(report=not isinstance(source, AccountsPageUsage))
    diagnostics.retain_raw(held.getvalue(), delivered=tty)
    for problem in _map_provenance_problem(role_map.observed_map_provenance()):
        diagnostics.observe(problem)
    represented = set(reading.represented_stderr) | diagnostics.recovered
    represented.update(raw for raw_lines in diagnostics.counterparts.values() for raw in raw_lines)
    represented.update(raw for raw_lines in diagnostics.included_raw.values() for raw in raw_lines)
    notes = list(reading.notes)
    warning_groups: dict[tuple[str, str], list[str]] = {}
    warnings = tuple(dict.fromkeys(held.getvalue().splitlines()))
    for line in warnings:
        if not line.strip() or line in represented or line in diagnostics.delivered or line in held.launch_lines:
            continue
        mcp = re.fullmatch(r"~/(\.claude[0-9]+): mcpServers: .*", line)
        if mcp and any(note.startswith(mcp[1][1:] + " turns ") and " where ~/.claude does not: " in note for note in notes):
            continue
        session_warning = re.fullmatch(r"anomaly: [A-Za-z0-9_.-]+: (.+)", line)
        key = ("session", session_warning[1]) if session_warning else ("line", line)
        warning_groups.setdefault(key, []).append(line)
    for (kind, cause), lines in warning_groups.items():
        warning = f"{cause} ({len(lines)} sessions)" if kind == "session" and len(lines) > 1 else lines[0]
        rendered = render_status_problem(StatusProblem("accounts", "read warning",
            ProblemCause("warning", warning), NoUserStep()))
        notes.append(rendered)
    return replace(reading, notes=tuple(dict.fromkeys(notes)))


def _read_upcoming_moves(*, include_lines: bool = True) -> UpcomingMoves:
    try:
        if not role_map.is_role_map_host():
            lines = role_map.read_role_map().upcoming_moves or (
                f"Upcoming moves: unavailable; {role_map.ROLE_MAP_HOST} unreachable",)
            return UpcomingMoves(lines, NextMovesUnavailable("First targets require the role-map host."))
        entries = next_moves.read_next_moves()
        first_entries: dict[next_moves.NextMoveGroup, next_moves.NextMove] = {}
        for entry in entries:
            _ = first_entries.setdefault(entry.group, entry)
        if not include_lines:
            return UpcomingMoves((), FirstNextMoveEntries(first_entries))
        upcoming = next_moves.render_next_moves(entries)
        lines = ("Upcoming moves: none",) if upcoming == "nothing set up" else ("Upcoming moves:", *upcoming.splitlines())
        return UpcomingMoves(lines, FirstNextMoveEntries(first_entries))
    except role_map.RoleMapUnavailable:
        reason = f"{role_map.ROLE_MAP_HOST} unreachable"
        return UpcomingMoves((f"Upcoming moves: unavailable; {reason}",), NextMovesUnavailable(reason))
    except (next_moves.NextMoveError, ValueError) as error:
        reason = str(error).splitlines()[0]
        return UpcomingMoves((f"Upcoming moves: unavailable from {role_map.ROLE_MAP_HOST}; {reason}",), NextMovesUnavailable(reason))


def _upcoming_move_lines() -> tuple[str, ...]:
    return _read_upcoming_moves().lines


def _with_upcoming_moves(reading: StatusReading, *, include_lines: bool = True) -> StatusReading:
    upcoming = _read_upcoming_moves(include_lines=include_lines)
    return replace(reading, upcoming_moves=upcoming.lines, first_next_moves=upcoming.first)


def status_report(*, detail: bool = False, source: UsageSource = REFRESH_STALE_USAGE, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> str:
    """Show upcoming moves between the account table and its problems."""
    account_config = read_account_settings(account_config)
    reading = read_status(source=source, detail=detail, account_config=account_config)
    return render_status_table(reading, account_config=account_config)


# Run folders under unit/, and under delegate/ for a run started before the rename.


@dataclass(frozen=True)
class DocumentJobSession:
    role: Literal["designer", "reviewer"]
    name: str


@dataclass(frozen=True)
class LocalRoleSessions:
    """One local observation supplies counts and detail output."""

    counts: dict[tuple[Path, str], dict[str, session_state.SessionState]]
    members: dict[ClaudeGroup, list[LiveGroupMember]]
    inputs: tuple[str, ...]
    session_lines: tuple[str, ...]
    continuation_lines: tuple[str, ...]
    claude_registry_unreadable: bool
    running_claude_sessions: frozenset[str]
    models: dict[tuple[Path, str], CountedSessionModel] = field(default_factory=dict)
    model_session_names: dict[tuple[Path, str], str] = field(default_factory=dict)
    running_claude_folders: frozenset[Path] = frozenset()
    live_claude_accounts: frozenset[tuple[str, str]] = frozenset()
    running_since: dict[Path, datetime] = field(default_factory=dict)
    native_account_problems: tuple[str, ...] = ()
    staff_unreadable: bool = False
    document_workers: dict[str, DocumentJobSession] = field(default_factory=dict)
    live_code_mode_sessions: frozenset[tuple[Path, str]] = frozenset()


@dataclass(frozen=True)
class AccountsPageObservation:
    claude: tuple[AccountStatus, ...]
    codex: tuple[CodexStatus, ...]
    sessions: LocalRoleSessions
    default_claude_login: str = ""
    default_codex_login: str = ""
    workers: CodexWorkersAccount | None = None
    workers_problem: str = ""
    workers_cause: ObservedStateCause | NoObservedStateCause = NO_OBSERVED_STATE_CAUSE
    mapped_workers_label: str = ""
    available: bool = True

    def workers_account(self) -> CodexWorkersAccount:
        label = read_role_map().workers
        if not label:
            raise AccountsError("accounts: workers has no mapped account; run accounts.py set-role workers <codexN>")
        if self.workers is not None and self.mapped_workers_label == label:
            return self.workers
        for status in self.codex:
            if status.label == label and status.login and status.account_is_safe_to_inspect:
                return CodexWorkersAccount(label, status.home)
        if self.workers_problem and self.mapped_workers_label == label:
            raise AccountsError(self.workers_problem, source=self.workers_cause)
        raise AccountsError(f"accounts: {label} has no saved workers sign-in")

    def codex_statuses(self, selected: CodexWorkersAccount) -> list[CodexStatus]:
        if selected == self.workers:
            return list(self.codex)
        return [replace(status, role=CODEX_ROLE if status.label == selected.label else "spare")
                if status.role in (CODEX_ROLE, "spare") else status for status in self.codex]

    def legacy_workers_target(self, home: agent_accounts.ClaudeConfigHome | None,
                              directories: Mapping[ClaudeGroup, Path]) -> str:
        if home is None:
            if self.default_claude_login:
                return account.label_for("claude", self.default_claude_login)
            directory = directories.get("showrunners")
            return claude_config_label(directory) if directory is not None else ""
        login = next((status.login for status in self.claude if status.config_dir == home.directory), "")
        label = account.label_for("claude", login) if login else ""
        return label if _label_is(label, "claude") else ""


def _accounts_page_observation_path() -> Path:
    return _accounts_state_dir() / "accounts_page_observation.json"


def _default_claude_login() -> str:
    identity = account.claude_account(main_config_dir())
    return identity.login if identity is not None else ""


def _encode_page_cause(cause: ObservedStateCause | NoObservedStateCause) -> dict[str, str] | None:
    if isinstance(cause, NoObservedStateCause):
        return None
    key = cause.key
    assert isinstance(key.account, CauseAccount) and isinstance(key.location, CauseFile)
    return {"diagnostic": cause.diagnostic, "kind": key.kind, "account": key.account.label, "path": key.location.path}


def _page_text(fields: Mapping[str, object], key: str) -> str:
    value = fields[key]
    if not isinstance(value, str):
        raise ValueError(f"invalid Accounts observation field {key}")
    return value


def _page_flag(fields: Mapping[str, object], key: str) -> bool:
    value = fields[key]
    if not isinstance(value, bool):
        raise ValueError(f"invalid Accounts observation field {key}")
    return value


def _page_list(value: object) -> list[object]:
    if not isinstance(value, list):
        raise ValueError("invalid Accounts observation list")
    return cast(list[object], value)


def _page_texts(value: object) -> tuple[str, ...]:
    values = _page_list(value)
    if not all(isinstance(item, str) for item in values):
        raise ValueError("invalid Accounts observation text")
    return tuple(cast(list[str], values))


def _decode_page_cause(value: object) -> ObservedStateCause | NoObservedStateCause:
    if value is None:
        return NO_OBSERVED_STATE_CAUSE
    fields = _model_fields(value)
    kind = _page_text(fields, "kind")
    if kind not in get_args(ProblemKind):
        raise ValueError("invalid Accounts observation fault kind")
    return ObservedStateCause(_page_text(fields, "diagnostic"), ProblemCauseKey(cast(ProblemKind, kind),
        CauseAccount(_page_text(fields, "account")), CauseFile(_page_text(fields, "path"))))


def _encode_page_status(status: AccountStatus | CodexStatus) -> dict[str, object]:
    # Select the observed fields. MCP settings and credential contents stay in their source files.
    fields: dict[str, object] = {
        "folder": status.folder, "label": status.label, "login": status.login, "role": status.role,
        "set_up": status.is_set_up, "safe": status.account_is_safe_to_inspect, "problems": status.problems,
        "unclassified": status.unclassified, "state_source": _encode_page_cause(status.state_source),
        "note_source": _encode_page_cause(status.note_source),
    }
    if isinstance(status, AccountStatus):
        fields.update(directory=str(status.config_dir), named=status.is_named_account,
            mcp=[asdict(entry) for entry in status.mcp_differences.entries],
            mcp_problems=[{"path": str(problem.path), "reason": problem.reason} for problem in status.mcp_baseline_problems])
    else:
        fields.update(directory=str(status.home), same_login=[str(home) for home in status.homes_with_same_login])
    return fields


def _decode_page_status(value: object, *, claude: bool) -> AccountStatus | CodexStatus:
    fields = _model_fields(value)
    folder, directory = _page_text(fields, "folder"), Path(_page_text(fields, "directory"))
    label, login, role = (_page_text(fields, key) for key in ("label", "login", "role"))
    set_up, safe = _page_flag(fields, "set_up"), _page_flag(fields, "safe")
    problems, unclassified = (_page_texts(fields[key]) for key in ("problems", "unclassified"))
    state, note = (_decode_page_cause(fields[key]) for key in ("state_source", "note_source"))
    if not claude:
        return CodexStatus(folder, directory, set_up, safe, label, login, role, problems, unclassified,
                           note_source=note, state_source=state,
                           homes_with_same_login=tuple(map(Path, _page_texts(fields["same_login"]))))
    differences: list[McpServerDifference] = []
    for item in _page_list(fields["mcp"]):
        scope = _model_fields(item)
        direction = _page_text(scope, "direction")
        if direction not in {"on", "off"}:
            raise ValueError("invalid Accounts observation MCP direction")
        differences.append(McpServerDifference(_page_text(scope, "server"), cast(McpDirection, direction),
                                               _page_texts(scope["projects"])))
    baseline = tuple(UnreadableMcpConfiguration(Path(_page_text(problem, "path")), _page_text(problem, "reason"))
                     for item in _page_list(fields["mcp_problems"]) if (problem := _model_fields(item)))
    return AccountStatus(folder, directory, _page_flag(fields, "named"), set_up, safe, label, login, role, problems,
                         unclassified, McpServerDifferences(tuple(differences)), state, note, baseline)


def _encode_page_sessions(observed: LocalRoleSessions) -> dict[str, object]:
    entries: list[dict[str, object]] = []
    for (home, role), states in observed.counts.items():
        for identity, state in states.items():
            key = home, identity
            entry: dict[str, object] = {"home": str(home), "role": role, "id": identity, "state": state,
                                       "name": observed.model_session_names.get(key, "")}
            model = observed.models.get(key)
            if isinstance(model, ObservedSessionModel):
                entry.update(model=model.model, effort=model.effort)
            elif isinstance(model, SavedSessionExit):
                entry["saved_exit"] = True
            if key in observed.live_code_mode_sessions:
                entry["code_mode"] = True
            if job := observed.document_workers.get(identity):
                entry["job"] = asdict(job)
            entries.append(entry)
    return {
        "entries": entries, "inputs": observed.inputs, "unreadable": observed.claude_registry_unreadable,
        "running_homes": [str(home) for home in sorted(observed.running_claude_folders)],
        "live": sorted(observed.live_claude_accounts), "problems": observed.native_account_problems,
        "starts": {str(home): started.isoformat() for home, started in observed.running_since.items()},
        "staff_unreadable": observed.staff_unreadable,
    }


def _decode_page_sessions(value: object) -> LocalRoleSessions:
    from scripts.production.development_roles import TEST_KINDS

    fields = _model_fields(value)
    counts: dict[tuple[Path, str], dict[str, session_state.SessionState]] = {}
    models: dict[tuple[Path, str], CountedSessionModel] = {}
    names: dict[tuple[Path, str], str] = {}
    jobs: dict[str, DocumentJobSession] = {}
    code_mode: set[tuple[Path, str]] = set()
    for item in _page_list(fields["entries"]):
        entry = _model_fields(item)
        home = Path(_page_text(entry, "home"))
        identity, role, state, name = (_page_text(entry, key) for key in ("id", "role", "state", "name"))
        if state not in get_args(session_state.SessionState) or role not in (*CLAUDE_GROUPS, CODEX_ROLE, *DOCUMENT_ROLES, *TEST_KINDS):
            raise ValueError("invalid Accounts observation session state")
        counts.setdefault((home, role), {})[identity] = cast(session_state.SessionState, state)
        key = home, identity
        if name:
            names[key] = name
        if "model" in entry:
            model, effort = _page_text(entry, "model"), _page_text(entry, "effort")
            if not _full_session_model(model) or effort not in MODEL_EFFORTS:
                raise ValueError("invalid Accounts observation model")
            models[key] = ObservedSessionModel(model, effort)
        elif entry.get("saved_exit") is True:
            models[key] = SavedSessionExit()
        if entry.get("code_mode") is True:
            code_mode.add(key)
        if "job" in entry:
            job = _model_fields(entry["job"])
            job_role = _page_text(job, "role")
            if job_role not in {"designer", "reviewer"}:
                raise ValueError("invalid Accounts observation job")
            jobs[identity] = DocumentJobSession(cast(Literal["designer", "reviewer"], job_role), _page_text(job, "name"))
    live: set[tuple[str, str]] = set()
    for item in _page_list(fields["live"]):
        identity, label = _page_texts(item)
        live.add((identity, label))
    starts = {Path(home): started for home, value in _model_fields(fields["starts"]).items()
              if isinstance(value, str) and (started := _stored_time(value)) is not None}
    return LocalRoleSessions(counts, {}, _page_texts(fields["inputs"]), (), (), _page_flag(fields, "unreadable"),
        frozenset(identity for identity, _ in live), models, names, frozenset(map(Path, _page_texts(fields["running_homes"]))),
        frozenset(live), starts, native_account_problems=_page_texts(fields["problems"]),
        staff_unreadable=_page_flag(fields, "staff_unreadable"), document_workers=jobs, live_code_mode_sessions=frozenset(code_mode))


def _read_accounts_page_observation() -> AccountsPageObservation:
    path = _accounts_page_observation_path()
    try:
        fields = read_json_object(path)
        if fields["version"] != 1 or fields["boot"] != _worker_models_boot():
            raise ValueError("obsolete Accounts observation")
        claude = tuple(status for item in _page_list(fields["claude"])
                       if isinstance(status := _decode_page_status(item, claude=True), AccountStatus))
        codex = tuple(status for item in _page_list(fields["codex"])
                      if isinstance(status := _decode_page_status(item, claude=False), CodexStatus))
        workers = (CodexWorkersAccount(_page_text(fields, "workers_label"), Path(_page_text(fields, "workers_home")))
                   if fields["workers_label"] else None)
        return AccountsPageObservation(claude, codex, _decode_page_sessions(fields["sessions"]),
            _page_text(fields, "default_claude_login"), _page_text(fields, "default_codex_login"),
            workers, _page_text(fields, "workers_problem"), _decode_page_cause(fields["workers_cause"]),
            _page_text(fields, "mapped_workers_label") if "mapped_workers_label" in fields else _page_text(fields, "workers_label"))
    except (KeyError, OSError, OverflowError, RecursionError, ValueError):
        return AccountsPageObservation((), (), LocalRoleSessions({}, {}, (str(path),), (), (), True, frozenset()),
                                       available=False)


def _observed_document_job(membership: staff.StaffSnapshot, identity: str) -> DocumentJobSession | None:
    from scripts.production import staff

    active = staff.resolve_document_job(membership, identity)
    if not isinstance(active, staff.ActiveDocumentJob) or active.owner.row.kind != "test_worker":
        return None
    from scripts.astra import astra_work

    job_id = active.binding.job_id
    try:
        # The pending record also locates reviews stored outside the standard job folder.
        pending = astra_work.job_folder(job_id).parent / "pending" / job_id
        folder = Path(pending.read_text(encoding="utf-8").strip())
        job = astra_work.read_document_job(folder)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if job.id == job_id and isinstance(job.outcome, astra_work.JobStillRunning):
        return DocumentJobSession(active.binding.role, membership.name_with_runner(active.owner.row))
    return None


def _model_fields(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _full_session_model(model: str) -> bool:
    return bool(re.fullmatch(r"(?:claude-[a-z][a-z0-9-]*-[0-9][a-z0-9-]*|gpt-[0-9][a-z0-9.-]*)", model))


@dataclass(frozen=True)
class WorkerModelLaunch:
    arguments: list[str]
    pid: int
    started: str


@dataclass(frozen=True)
class WorkerModelKey:
    """Keep strict Codex proof separate from worker display data."""

    home: str
    identity: str
    family: Literal["claude", "codex"]
    pid: int
    started: str
    strict_codex: bool = False


def _worker_models_path() -> Path:
    return _accounts_state_dir() / "worker_models.json"


def _worker_models_boot() -> str:
    return boot_identity.boot_identity() if sys.platform == "linux" else process_start.process_start_format()


def _read_worker_models(path: Path) -> dict[WorkerModelKey, ObservedSessionModel]:
    """Read the complete pairs that upkeep saved for current process generations."""
    try:
        document = _model_fields(cast(object, json.loads(path.read_text(encoding="utf-8"))))
        if document.get("boot") != _worker_models_boot():
            return {}
    except (OSError, ValueError, RecursionError):
        return {}
    values = document.get("models")
    if not isinstance(values, list):
        return {}
    models: dict[WorkerModelKey, ObservedSessionModel] = {}
    for value in cast(list[object], values):
        fields = _model_fields(value)
        home, identity, family = fields.get("home"), fields.get("identity"), fields.get("family")
        pid, started = fields.get("pid"), fields.get("started")
        model, effort = fields.get("model"), fields.get("effort")
        if (isinstance(home, str) and isinstance(identity, str) and isinstance(family, str)
                and family in {"claude", "codex"}
                and type(pid) is int and pid > 0 and isinstance(started, str) and started
                and isinstance(model, str) and _full_session_model(model)
                and isinstance(effort, str) and effort in MODEL_EFFORTS):
            kind: Literal["claude", "codex"] = "claude" if family == "claude" else "codex"
            strict_codex = kind == "codex" and fields.get("strict_codex") is True
            key = WorkerModelKey(home, identity, kind, pid, started, strict_codex=strict_codex)
            models[key] = ObservedSessionModel(model, effort)
    return models


def _worker_transcript_records(source: Path, started: datetime, *, thread: str = ""
                               ) -> Generator[tuple[datetime, dict[str, object]]]:
    """Read complete records from the end of this launch."""
    from scripts.herdr import herdr
    from scripts.lib.transcripts import open_transcript

    timeout = operation_deadline.remaining()
    with open_transcript(source, decode_timeout=timeout if math.isfinite(timeout) else None) as stream:
        if thread:
            first_line = stream.readline()
            if not first_line.endswith(b"\n"):
                raise _CodexRolloutPending("the Codex rollout has an incomplete header")
            header = _model_fields(cast(object, json.loads(first_line)))
            if header.get("type") != "session_meta" or _model_fields(header.get("payload")).get("id") != thread:
                raise ValueError("the Codex rollout belongs to another conversation")
            end = herdr.complete_transcript_offset(stream)
            if stream.seek(0, os.SEEK_END) != end:
                raise _CodexRolloutPending("the Codex rollout has an incomplete record")
        for line in herdr.complete_transcript_lines_from_end(stream):
            operation_deadline.check()
            try:
                row = _model_fields(cast(object, json.loads(line)))
            except (ValueError, RecursionError):
                if thread:
                    raise ValueError("the Codex rollout has a malformed record") from None
                continue
            timestamp = row.get("timestamp")
            stamp = _stored_time(timestamp) if isinstance(timestamp, str) else None
            if stamp is not None:
                if stamp < started:
                    break
                yield stamp, row
            elif thread:
                raise ValueError("the Codex rollout has an undated record")


class SessionModelReader:
    """Read a live footer, a saved pair, or the launch arguments."""

    def __init__(self, recorder: WorkerModelRecorder | None = None) -> None:
        self._codex_catalogs: dict[Path, dict[str, set[str]]] = {}
        self._recorder: WorkerModelRecorder | None = recorder

    @cached_property
    def _saved_worker_models(self) -> dict[WorkerModelKey, ObservedSessionModel]:
        return _read_worker_models(_worker_models_path())

    @cached_property
    def _panes(self) -> dict[str, str]:
        """Map each native session to its pane in the shared herdr session."""
        from scripts.herdr import herdr

        try:
            return {session: row["pane_id"] for row in herdr.Herdr(herdr.shared_session()).panes()
                    if (session := row["session_id"])}
        except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
            return {}

    def _footer(self, identity: str, *, codex: bool, staff_pane: str = "") -> tuple[str, ...]:
        """A session with no pane or no readable screen has no footer."""
        from scripts.herdr import herdr

        pane = self._panes.get(identity, staff_pane)
        if not pane:
            return ()
        try:
            return herdr.Herdr(herdr.shared_session()).footer(pane, codex=codex)
        except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
            return ()

    def claude(self, identity: str, *, staff_pane: str = "", home: Path | None = None,
               pid: int = 0, started: str = "") -> SessionModel:
        key = WorkerModelKey(str(home), identity, "claude", pid, started) if home and pid and started else None
        if key and self._recorder is not None:
            self._recorder.observe(key)
            if not self._recorder.read_footers:
                return self._recorder.models.get(key) or SessionModelUnknown()
        shown = session_footer.current_claude_model(self._footer(identity, codex=False, staff_pane=staff_pane))
        model = f"claude-{shown.model}"
        if _full_session_model(model) and shown.effort in MODEL_EFFORTS:
            return ObservedSessionModel(model, shown.effort)
        if key:
            saved = self._saved_worker_models if self._recorder is None else self._recorder.models
            return saved.get(key) or SessionModelUnknown()
        return SessionModelUnknown()

    def codex(self, home: Path, identity: str, *, staff_pane: str = "",
              process: CodexRoleProcess | None = None) -> SessionModel:
        launch = None
        if process is not None and process.started and not staff_pane and identity not in self._panes:
            pane = self._codex_process_pane(identity, process)
            if pane:
                launch = self._worker_launch(identity, "codex", pane, None)
                if launch is None or launch.pid != process.pid or launch.started != process.started:
                    return SessionModelUnknown()
                staff_pane = pane
        footer = self._footer(identity, codex=True, staff_pane=staff_pane)
        if footer:
            if home not in self._codex_catalogs:
                self._codex_catalogs[home] = session_footer.codex_models(home)
            shown = session_footer.current_codex_models(footer, self._codex_catalogs[home])
            if len(shown) == 1:
                current = next(iter(shown))
                if _full_session_model(current.model) and current.effort in MODEL_EFFORTS:
                    return ObservedSessionModel(current.model, current.effort)
            if shown:
                return SessionModelUnknown()
        if process is not None and process.started:
            key = WorkerModelKey(str(home), identity, "codex", process.pid, process.started, strict_codex=True)
            if self._recorder is not None:
                self._recorder.observe(key)
            saved = self._saved_worker_models if self._recorder is None else self._recorder.models
            if (model := saved.get(key)) and _full_session_model(model.model) and model.effort in MODEL_EFFORTS:
                return model
            if launch is None:
                pane = self._panes.get(identity, staff_pane)
                launch = self._worker_launch(identity, "codex", pane, None if pane else process.pid)
            if launch is not None and launch.pid == process.pid and launch.started == process.started:
                return self._launch_model("codex", launch)
        return SessionModelUnknown()

    @staticmethod
    def _codex_process_pane(identity: str, process: CodexRoleProcess) -> str:
        from scripts.herdr import pane_reader

        try:
            native = pane_reader.native_process(process.pid, "codex")
            if native.started == process.started and native.current_identity == identity:
                return native.environment.get("HERDR_PANE_ID", "")
        except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
            pass
        return ""

    def worker(self, home: Path, identity: str, kind: Literal["claude", "codex"], *,
               staff_pane: str = "", pid: int | None = None) -> SessionModel:
        shown: SessionModel = SessionModelUnknown()
        if self._recorder is None or self._recorder.read_footers:
            shown = (self.codex(home, identity, staff_pane=staff_pane) if kind == "codex"
                     else self.claude(identity, staff_pane=staff_pane))
            if isinstance(shown, ObservedSessionModel) and self._recorder is None:
                return shown

        pane = staff_pane or self._panes.get(identity, "")
        launch = self._worker_launch(identity, kind, pane, pid)
        if launch is None:
            return shown
        key = WorkerModelKey(str(home), identity, kind, launch.pid, launch.started)
        if self._recorder is not None:
            self._recorder.observe(key)
            if isinstance(shown, ObservedSessionModel):
                return shown
        saved = (self._saved_worker_models if self._recorder is None else self._recorder.models).get(key)
        if saved:
            return saved
        return self._launch_model(kind, launch)

    @staticmethod
    def _launch_model(kind: Literal["claude", "codex"], launch: WorkerModelLaunch) -> SessionModel:
        worker_panes = cast(AccountPaneReader, cast(object, import_module("scripts.herdr.worker_panes")))
        settings = worker_panes.kept_settings(models_registry.LaunchSettings(kind, "", "", ""), launch.arguments)
        if _full_session_model(settings.model) and settings.effort in MODEL_EFFORTS:
            return ObservedSessionModel(settings.model, settings.effort)
        return SessionModelUnknown()

    @staticmethod
    def _worker_launch(identity: str, kind: Literal["claude", "codex"], pane: str,
                       pid: int | None) -> WorkerModelLaunch | None:
        from scripts.agents import pane_record
        from scripts.herdr import pane_reader, herdr

        if pane:
            try:
                launch = herdr.Herdr(herdr.shared_session()).foreground_launch(pane, kind)
                if launch.process.current_identity == identity:
                    return WorkerModelLaunch(launch.arguments, launch.pid, launch.process.started)
            except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
                pass
        if pid is not None:
            try:
                process = pane_reader.native_process(pid, kind)
                if process.current_identity == identity:
                    arguments = pane_record.process_arguments(pid)
                    if process_start.process_start(pid) == process_start.Started(process.started):
                        return WorkerModelLaunch(arguments, pid, process.started)
            except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
                pass
        return None


class WorkerModelRecorder:
    """Collect confirmed pairs during Herdr upkeep."""

    def __init__(self, *, read_footers: bool = False) -> None:
        self.models: dict[WorkerModelKey, ObservedSessionModel] = {}
        self.read_footers: bool = read_footers
        self._codex_transcripts: dict[Path, list[tuple[str, Path]]] = {}

    def observe(self, key: WorkerModelKey) -> None:
        operation_deadline.check()
        started = session_started_at(key.pid, key.started)
        if isinstance(started, datetime):
            home = Path(key.home)
            model = (self.codex_transcript_model(home, key.identity, started, live=key.strict_codex) if key.family == "codex"
                     else self._claude_transcript_model(home, key.identity, started))
            if isinstance(model, ObservedSessionModel):
                self.models[key] = model
            else:
                _ = self.models.pop(key, None)

    @staticmethod
    def _claude_transcript_model(home: Path, identity: str, started: datetime) -> SessionModel:
        """Read the model and effort from the latest assistant turn of this launch."""
        from scripts.lib.transcripts import transcript_paths

        if not re.fullmatch(r"[A-Za-z0-9_-]+", identity):
            return SessionModelUnknown()
        latest: tuple[datetime, str, object] | None = None
        try:
            for source in transcript_paths(home / "projects", f"*/{identity}.jsonl"):
                with closing(_worker_transcript_records(source, started)) as records:
                    for at, row in records:
                        if row.get("type") != "assistant" or row.get("sessionId", identity) != identity:
                            continue
                        model = _model_fields(row.get("message")).get("model")
                        if not isinstance(model, str) or not _full_session_model(model):
                            continue
                        if latest is None or at > latest[0]:
                            latest = at, model, row.get("effort")
                        break
            if latest is not None:
                _, model, effort = latest
                if isinstance(effort, str) and effort in MODEL_EFFORTS:
                    return ObservedSessionModel(model, effort)
        except TimeoutError:
            raise
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        return SessionModelUnknown()

    @staticmethod
    def _codex_transcript_paths(root: Path) -> list[tuple[str, Path]]:
        """Walk once and prefer plain transcripts over compressed copies."""
        found: dict[str, str] = {}
        for directory, folders, files in os.walk(root):
            operation_deadline.check()
            for name in (*folders, *files):
                logical = name.removesuffix(".zst")
                if logical.endswith(".jsonl"):
                    path = os.path.join(directory, name)
                    key = os.path.join(directory, logical)
                    if name == logical:
                        found[key] = path
                    else:
                        _ = found.setdefault(key, path)
        return [(os.path.basename(key), Path(path)) for key, path in sorted(found.items(), key=lambda item: item[1])]

    def codex_transcript_model(self, home: Path, identity: str, started: datetime, *, live: bool = False,
                               report_change: bool = False) -> SessionModel:
        """Find a model pair that agrees with later records from this launch."""
        later_model, later_effort = "", ""
        try:
            if home not in self._codex_transcripts:
                self._codex_transcripts[home] = [entry for folder in ("sessions", "archived_sessions")
                                                 for entry in self._codex_transcript_paths(home / folder)]
            suffix = f"-{identity}.jsonl" if live else f"{identity}.jsonl"
            sources = [path for name, path in self._codex_transcripts[home] if name.endswith(suffix)]
            if live and len(sources) != 1:
                return SessionModelUnknown()
            source = max(sources, key=lambda path: path.stat().st_mtime)
            with (_stable_codex_rollout(source) if live else nullcontext(),
                  closing(_worker_transcript_records(source, started, thread=identity if live else "")) as records):
                for _, row in records:
                    payload = _model_fields(row.get("payload"))
                    if row.get("type") == "turn_context":
                        model, effort = payload.get("model"), payload.get("effort")
                    elif (row.get("type") == "event_msg" and payload.get("type") == "thread_settings_applied"
                          and payload.get("thread_id") == identity):
                        settings = _model_fields(payload.get("thread_settings"))
                        model, effort = settings.get("model"), settings.get("reasoning_effort")
                    else:
                        continue
                    if model is None:
                        model = ""
                    if effort is None:
                        effort = ""
                    if (not isinstance(model, str) or not isinstance(effort, str)
                            or model and later_model and model != later_model
                            or effort and later_effort and effort != later_effort):
                        break
                    if live:
                        if re.fullmatch(r"[a-z0-9][a-z0-9._-]*", model) and _live_codex_effort(model, effort):
                            return ObservedSessionModel(model, effort)
                        break
                    if _full_session_model(model) and effort in MODEL_EFFORTS:
                        return ObservedSessionModel(model, effort)
                    later_model = later_model or model
                    later_effort = later_effort or effort
                else:
                    if live:
                        return CodexBeforeFirstTurn()
        except TimeoutError:
            raise
        except _CodexRolloutPending:
            if report_change:
                raise
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
            pass
        return SessionModelUnknown()


def _live_codex_effort(model: str, effort: str) -> bool:
    if effort in ("none", "minimal", *MODEL_EFFORTS):
        return True
    return bool(effort) and any(row.section == "codex.agents" and row.key == model
                                and effort in map(str.strip, row.value.split(","))
                                for row in models_registry.current_launch_snapshot().rows)


class _CodexRolloutPending(OSError):
    """The rollout changed or has a partial record."""


@contextmanager
def _stable_codex_rollout(source: Path) -> Generator[None]:
    def revision() -> tuple[int, int, int, int]:
        observed = source.stat()
        return observed.st_dev, observed.st_ino, observed.st_size, observed.st_mtime_ns

    before = revision()
    try:
        yield
    except TimeoutError:
        raise
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        if revision() != before:
            raise _CodexRolloutPending() from None
        raise
    if revision() != before:
        raise _CodexRolloutPending()


@contextmanager
def live_codex_profile(home: Path, identity: str, started: datetime, *, retry_rollout: bool) -> Generator[SessionModel]:
    """Retry a changing rollout within the deadline for the pane check."""
    from scripts.herdr import pane_reader, herdr

    deadline = time.monotonic() + operation_deadline.remaining(pane_reader.PROGRAM_TIMEOUT_SECONDS) if retry_rollout else 0.0
    with operation_deadline.within(deadline) if retry_rollout else nullcontext():
        while True:
            try:
                profile = WorkerModelRecorder().codex_transcript_model(
                    home, identity, started, live=True, report_change=retry_rollout)
                break
            except _CodexRolloutPending:
                remaining = deadline - time.monotonic()
                if remaining <= herdr.PANE_POLL_SECONDS:
                    profile = SessionModelUnknown()
                    break
                time.sleep(herdr.PANE_POLL_SECONDS)
        yield profile


def codex_pane_models(client: herdr.Herdr, pane: str, terminal: str, identity: str, home: Path,
                      footer: tuple[str, ...], *, retry_rollout: bool = False,
                      owner_kind: staff.Kind | None = None) -> set[session_footer.ScreenModel]:
    """Read the checked footer. Use the Codex rollout if the footer shows no model."""
    from scripts.production import staff
    from scripts.production.development_roles import is_test_kind

    shown = session_footer.current_codex_models(footer, session_footer.codex_models(home))
    if shown:
        return shown

    if retry_rollout and owner_kind is None:
        try:
            member = staff.local_by_current_session(identity)
        except (OSError, ValueError):
            member = None
        if member is not None:
            owner_kind = member.kind
    retry_rollout = retry_rollout and owner_kind is not None and is_test_kind(owner_kind)

    def owner() -> herdr.ForegroundLaunch:
        launch = client.foreground_launch(pane, "codex")
        env = launch.process.environment
        account_home = Path(env["CODEX_HOME"]) if env.get("CODEX_HOME") else Path(env.get("HOME", "")) / ".codex"
        if (launch.process.current_identity != identity or not account_home.is_absolute()
                or account_home.resolve() != home.resolve() or not launch.process.started
                or client.command_terminal(pane) != terminal):
            raise herdr_types.HerdrFailure(f"{pane}: the Codex profile owner changed", "wrong_target")
        return launch

    launch = owner()
    started = session_started_at(launch.pid, launch.process.started)
    if not isinstance(started, datetime):
        return set()
    with live_codex_profile(home, identity, started, retry_rollout=retry_rollout) as profile:
        if not isinstance(profile, ObservedSessionModel):
            return set()
        current = owner()
        if (current.pid, current.process.started) != (launch.pid, launch.process.started):
            raise herdr_types.HerdrFailure(f"{pane}: the Codex profile owner changed", "wrong_target")
    return {session_footer.ScreenModel(profile.model, profile.effort)}


@dataclass(frozen=True)
class CodexRoleProcess:
    pid: int
    activity: Literal["busy", "idle", "starting"]
    started: str = ""


class CodexRoleProcesses(dict[str | int, CodexRoleProcess]):
    """Keep the proved processes and the PIDs with incomplete evidence."""

    unreadable: set[int]
    duplicates: set[str]
    unproved_launch_ids: set[str]
    complete: bool

    def __init__(self) -> None:
        super().__init__()
        self.unreadable = set()
        self.duplicates = set()
        self.unproved_launch_ids = set()
        self.complete = True


def _local_codex_processes() -> dict[str | int, CodexRoleProcess]:
    """Read native Codex activity by conversation ID or PID."""
    from scripts.agents import pane_record
    from scripts.herdr import pane_reader, herdr
    from scripts.message import process_table

    try:
        agents = herdr.Herdr(herdr.shared_session()).agents()
    except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
        agents = []
    activities: dict[str, Literal["busy", "idle", "starting"]] = {
        agent["agent_session"].session_id: ("busy" if agent["agent_status"] == herdr.AgentStatus.WORKING
            else "starting" if agent["agent_status"] == herdr.AgentStatus.STARTING else "idle")
        for agent in agents if agent.get("agent") == "codex"
        and isinstance(agent["agent_session"], herdr.ReportedAgentSession)
    }
    observed = CodexRoleProcesses()
    try:
        processes = process_table.snapshot()
    except (OSError, ValueError, subprocess.SubprocessError):
        observed.complete = False
        return observed
    candidates: list[tuple[int, list[str], process_start.ProcessStart]] = []
    for process in processes.values():
        command = Path(process.command).name
        codex_candidate = command == "codex" or herdr.is_codex_process(process.arguments.split())
        if not codex_candidate and command not in {"node", "nodejs"}:
            continue
        started = process_start.process_start(process.pid)
        try:
            arguments = pane_record.process_arguments(process.pid)
        except (OSError, ValueError, subprocess.SubprocessError):
            arguments = []
        if not arguments:
            if codex_candidate or not process.arguments:
                observed.unreadable.add(process.pid)
            continue
        if not herdr.is_codex_process(arguments) or herdr.codex_managed_daemon(arguments):
            continue
        candidates.append((process.pid, arguments, started))
    with herdr.observed_process_candidates(frozenset(pid for pid, _, _ in candidates)):
        for pid, arguments, started in candidates:
            observed.unreadable.add(pid)
            try:
                native = pane_reader.native_process(pid, "codex")
                if not isinstance(native.identity, pane_reader.LaunchArgument):
                    observed.unreadable.remove(pid)
                    identity = native.current_identity
                    current = CodexRoleProcess(pid, activities.get(identity, "idle"), native.started)
                    if observed.setdefault(identity, current) != current:
                        observed.duplicates.add(identity)
                    continue
                observed.unproved_launch_ids.add(native.identity.id)
            except pane_reader.CodexPaneStarting:
                pass
            except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
                try:
                    launch = pane_reader.codex_launch_identity(pid, "")
                except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
                    continue
                if isinstance(launch, pane_reader.CodexLaunchIdentityUnknown):
                    offset = 2 if Path(arguments[0]).name in {"node", "nodejs"} else 1
                    if (launch.reason.endswith(": unsupported subcommand")
                            or arguments[offset:] in (["--help"], ["-h"], ["--version"], ["-V"])):
                        observed.unreadable.remove(pid)
                if isinstance(launch, pane_reader.LaunchArgument):
                    observed.unproved_launch_ids.add(launch.id)
                elif not isinstance(launch, pane_reader.StartingCodexPane):
                    continue
            if isinstance(started, process_start.Started):
                observed[pid] = CodexRoleProcess(pid, "idle", started.start)
    return observed


def session_started_at(pid: int, identity: str) -> datetime | NoRunningSessionStart:
    """Convert the live process start to the clock used by quota readings."""
    if not identity:
        process = process_start.process_start(pid)
        if not isinstance(process, process_start.Started):
            return NoRunningSessionStart()
        identity = process.start
    try:
        if sys.platform == "darwin":
            return datetime.strptime(identity, "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
        boot_time = time.clock_gettime(time.CLOCK_BOOTTIME)
        age = boot_time - int(identity) / os.sysconf("SC_CLK_TCK")
        if age >= 0:
            return datetime.now(timezone.utc) - timedelta(seconds=age)
    except (OSError, OverflowError, ValueError):
        pass
    return NoRunningSessionStart()


class CodexLoadedStarts:
    """Use the first live observation when a daemon gives no load time."""

    def __init__(self) -> None:
        self._lock: Lock = Lock()
        self._checked_at: datetime | None = None
        self._starts: dict[tuple[Path, str], datetime] = {}

    def read(self) -> dict[tuple[Path, str], datetime]:
        from scripts.message import codex_daemon

        checked_at = datetime.now(timezone.utc)
        try:
            reads = codex_daemon.read_daemons(os.environ)
        except conf.Unusable:
            reads = []
        seen_at = datetime.now(timezone.utc)
        readable = {read.owner.home: read.sessions for read in reads
                    if not isinstance(read.sessions, codex_daemon.DaemonUnreadable)}
        with self._lock:
            starts = {(home, session.thread_id): self._starts.get((home, session.thread_id), seen_at)
                      for home, sessions in readable.items() for session in sessions}
            if self._checked_at is None or checked_at >= self._checked_at:
                self._checked_at = checked_at
                self._starts = {key: at for key, at in self._starts.items() if key[0] not in readable} | starts
            return starts


_codex_loaded_starts = CodexLoadedStarts()


def _session_config_dir(pid: int) -> account.ConfiguredClaudeFolder | account.NoAccountSetting | account.ProcessEnvironmentUnread:
    """Read the account setting without a subprocess for each Mac member."""
    if sys.platform != "darwin":
        return account.process_config_dir(pid)
    try:
        parts = account.procargs2_parts(account.kern_procargs2(pid), lambda name: name == "CLAUDE_CONFIG_DIR")
    except (OSError, ValueError):
        return account.ProcessEnvironmentUnread("process account could not be read")
    directory = parts.environment.get("CLAUDE_CONFIG_DIR", "")
    return account.ConfiguredClaudeFolder(Path(directory)) if directory else account.NoAccountSetting()


def _moving_role_suffix(role: str, label: str, groups: GroupAccounts) -> str:
    if role in CLAUDE_GROUPS and (role != "producers" or role in groups):
        selected = group_label(groups, role)
        if isinstance(selected, str) and selected != label:
            return f"; moving to {selected}"
    return ""


@settings_report_scope()
def _read_local_role_sessions(groups: GroupAccounts, *, include_workers: bool = True,
                              include_models: bool = False, include_session_starts: bool = False,
                              include_activity: bool = True,
                              worker_models: WorkerModelRecorder | None = None) -> LocalRoleSessions:
    """Read local membership, processes, and activity for counts and moves."""
    from scripts.herdr import herdr

    # One pane and process read serves every member in this read.
    with herdr.observation_snapshot():
        return _observed_role_sessions(groups, include_workers=include_workers, include_models=include_models,
                                       include_session_starts=include_session_starts, include_activity=include_activity,
                                       model_reader=SessionModelReader(worker_models))


def record_worker_models() -> None:
    """Save model pairs for the local Accounts page during Herdr upkeep."""
    path = _worker_models_path()
    try:
        boot = _worker_models_boot()
        recorder = WorkerModelRecorder()
        with role_map.stored_role_map():
            _ = _read_local_role_sessions(GroupAccounts(), include_models=True, worker_models=recorder)
        operation_deadline.check()
        rows = [asdict(key) | asdict(model) for key, model in recorder.models.items()]
        atomic_file.write_text_atomic(path, json.dumps({"boot": boot, "models": rows}) + "\n", new_file_mode=0o600)
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        print(f"accounts: worker models not saved: {error}", file=sys.stderr)


def record_accounts_page_observation() -> None:
    """Publish account and session facts during Herdr upkeep."""
    warnings = LaunchWarningStream(sys.stderr)
    try:
        boot = _worker_models_boot()
        recorder = WorkerModelRecorder(read_footers=True)
        with role_map.stored_role_map(), redirect_stderr(warnings):
            workers_problem = ""
            workers_cause: ObservedStateCause | NoObservedStateCause = NO_OBSERVED_STATE_CAUSE
            try:
                workers = _status_workers_account()
            except AccountsError as error:
                workers = CodexWorkersAccount("", accounts_home() / ".codex")
                workers_problem, workers_cause = str(error), error.source
            try:
                groups = group_accounts()
                mapped_workers = read_role_map().workers
            except AccountsError:
                groups = GroupAccounts()
                mapped_workers = ""
            claude, codex = account_statuses(), codex_statuses(workers.home)
            observed = _read_local_role_sessions(groups, include_models=True, include_session_starts=True,
                                                 worker_models=recorder)
            document = {
                "version": 1, "boot": boot, "claude": [_encode_page_status(status) for status in claude],
                "codex": [_encode_page_status(status) for status in codex], "sessions": _encode_page_sessions(observed),
                "default_claude_login": _default_claude_login(), "default_codex_login": _codex_home_login(accounts_home() / ".codex"),
                "workers_label": workers.label, "workers_home": str(workers.home), "workers_problem": workers_problem,
                "workers_cause": _encode_page_cause(workers_cause), "mapped_workers_label": mapped_workers,
            }
        path = _accounts_page_observation_path()
        atomic_file.write_text_atomic(path, json.dumps(document) + "\n", new_file_mode=0o600,
                                      before_replace=operation_deadline.check)
        rows = [asdict(key) | asdict(model) for key, model in recorder.models.items()]
        atomic_file.write_text_atomic(_worker_models_path(), json.dumps({"boot": boot, "models": rows}) + "\n",
                                      new_file_mode=0o600, before_replace=operation_deadline.check)
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        print(f"accounts: page observation not saved: {type(error).__name__}", file=sys.stderr)
    finally:
        warnings.finish()


def _observe_worker_panes(reader: AccountPaneReader, parents: Sequence[staff.StaffRow],
                          membership: staff.StaffSnapshot) -> dict[staff.StaffId, list[AccountWorkerActivity]]:
    warnings = sys.stderr
    with warnings.pane_scan() if isinstance(warnings, LaunchWarningStream) else nullcontext():
        return reader.observe_parents(parents, membership)


def _observed_role_sessions(groups: GroupAccounts, *, include_workers: bool, include_models: bool,
                            model_reader: SessionModelReader, include_session_starts: bool = False,
                            include_activity: bool = True) -> LocalRoleSessions:
    from scripts.agents import code_mode
    from scripts.message import sessions
    from scripts.herdr import pane_reader, pane_launch
    from scripts.production import development_roles, session_staff, staff

    checked_at = datetime.now(timezone.utc)
    inputs = {sessions.sessions_dir(), pane_launch.record_directory()}
    if include_models:
        inputs.add(_worker_models_path())
    counts: dict[tuple[Path, str], dict[str, session_state.SessionState]] = {}
    models: dict[tuple[Path, str], CountedSessionModel] = {}
    names: dict[tuple[Path, str], str] = {}
    live_code_mode_sessions: set[tuple[Path, str]] = set()
    running_since: dict[Path, datetime] = {}
    launches: dict[str, pane_launch.PaneLaunch] = {}
    session_lines: list[str] = []
    staff_unreadable = False
    try:
        membership = staff.local_snapshot()
    except staff.StaffUnreadable as error:
        staff_unreadable = True
        if not isinstance(error.__cause__, FileNotFoundError):
            print(f"accounts: unit counts are incomplete: {error}", file=sys.stderr)
        membership = staff.StaffSnapshot(())
    detached = session_state.running_detached_work(membership) if include_activity else session_state.NO_DETACHED_WORK
    inputs.update(detached.inputs)
    for path in pane_launch.record_directory().glob("*.json"):
        inputs.add(path)
        try:
            entries = pane_launch.read_valid_entries(path, record=membership)
        except (OSError, ValueError):
            continue
        for launch in entries.values():
            previous = launches.get(pane_launch.reference_id(launch))
            if previous is None or previous["written_at"] < launch["written_at"]:
                launches[pane_launch.reference_id(launch)] = launch
    inputs.update(Path(path) for path in membership.inputs)
    machine = _session_counts_machine()

    def local_host(host: str) -> bool:
        return host == machine or staff.worktree_host(host) == staff.worktree_host(machine)

    def local_member(member: staff.StaffRow) -> bool:
        owner = (membership.parent_of(member) or member) if base_kind(member.kind) == "worker" else member
        if isinstance(owner.doc, staff.LiveDoc):
            return owner.doc.machine == machine
        location = owner.worktree
        return not isinstance(location, staff.PresentWorktree) or location.machine == machine

    def record_claude_model(directory: Path, identity: str) -> None:
        if not include_models:
            return
        record = live[identity]
        model = model_reader.claude(identity, home=directory, pid=record["pid"], started=record.get("procStart", ""))
        if isinstance(model, ObservedSessionModel):
            models[directory, identity] = model

    worker_pane_ids: dict[str, str] = {}
    document_workers: dict[str, DocumentJobSession] = {}

    @cache
    def document_job(identity: str) -> DocumentJobSession | None:
        return _observed_document_job(membership, identity)

    def record_worker_model(directory: Path, identity: str, kind: Literal["claude", "codex"], *,
                            pid: int | None = None) -> None:
        if include_models and isinstance(model := model_reader.worker(
                directory, identity, kind, staff_pane=worker_pane_ids.get(identity, ""), pid=pid), ObservedSessionModel):
            models[directory, identity] = model

    def record_name(directory: Path, identity: str, name: str) -> None:
        if include_models:
            names[directory, identity] = " ".join(name.splitlines()).strip() or identity[:8]

    def record_saved_exit(member: staff.StaffRow, directory: Path, state: session_state.SessionState) -> bool:
        if state != "exited" or not isinstance(member.exited, staff.Exited):
            return False
        if include_models:
            models[directory, member.current_session] = SavedSessionExit()
        return True

    def record_worker_activity(member: staff.StaffRow, directory: Path, status: str,
                               family: Literal["claude", "codex"], *, pid: int | None = None) -> None:
        identity = member.current_session
        role = "workers"
        if member.kind == "test_worker":
            if not native_owner(member, family):
                return
            role = member.kind
            if (job := document_job(identity)) is not None:
                document_workers[identity] = job
        counts.setdefault((directory, role), {})[identity] = session_state.classify(
            member, session_state.LiveActivity(status), detached=detached)
        record_name(directory, identity, membership.name_with_runner(member))
        record_worker_model(directory, identity, family, pid=pid)

    def record_start(directory: Path, start: datetime | NoRunningSessionStart) -> None:
        at = start if isinstance(start, datetime) else checked_at
        running_since[directory] = min(running_since.get(directory, at), at)

    registry = sessions.read_registry(dependencies=inputs.add)
    running = sessions.running_sessions(registry=registry)
    settings_by_pid = {pid: _session_config_dir(pid) for pid in dict.fromkeys(session["pid"] for session in running)}
    live = {session["sessionId"]: session for session in running}
    producers = [member for member in staff.active(membership, "producer") if local_member(member)]

    producer_profile = producer_settings() if producers else InvalidProducerSettings()
    producer_family = producer_profile.kind if isinstance(producer_profile, models_registry.LaunchSettings) else ""

    @cache
    def read_codex_processes() -> dict[str | int, CodexRoleProcess]:
        return _local_codex_processes()

    default_codex_home = accounts_home() / ".codex"

    @cache
    def codex_directory(process: CodexRoleProcess) -> Path | account.ProcessEnvironmentUnread:
        setting = account.process_codex_home(process.pid)
        if isinstance(setting, account.ProcessEnvironmentUnread):
            return setting
        return setting.home if isinstance(setting, account.ProcessCodexHome) else default_codex_home

    def native_owner(member: staff.StaffRow, family: staff.NativeFamily) -> bool:
        proof = member.ownership
        if isinstance(proof, staff.RecordedOwnership):
            return not proof.fenced and proof.family == family and local_host(proof.host)
        return local_member(member)

    def codex_process_verified(identity: str, process: CodexRoleProcess) -> bool:
        codex_processes = read_codex_processes()
        return (not isinstance(codex_processes, CodexRoleProcesses) or identity not in codex_processes.duplicates) and (
            not process.started or process_start.process_start(process.pid) == process_start.Started(process.started))

    live_claude_accounts = frozenset((session["sessionId"], claude_config_label(setting.path)) for session in running
                                    if isinstance(setting := settings_by_pid[session["pid"]], account.ConfiguredClaudeFolder))
    running_claude_folders: set[Path] = set()
    claude_workers: dict[str, Path] = {}
    members: dict[ClaudeGroup, list[LiveGroupMember]] = {group: [] for group in CLAUDE_GROUPS}
    for identity, session in live.items():
        setting = settings_by_pid[session["pid"]]
        directory = setting.path if isinstance(setting, account.ConfiguredClaudeFolder) else None
        if directory is not None:
            running_claude_folders.add(directory)
            if include_session_starts:
                record_start(directory, session_started_at(session["pid"], session.get("procStart", "")))
        owner = membership.by_current_session(identity)
        if owner is not None and development_roles.is_test_kind(owner.kind):
            if include_activity and directory is not None:
                status = session.get("status", "")
                if owner.kind == "test_worker" and include_workers:
                    record_worker_activity(owner, directory, status, "claude", pid=session["pid"])
                elif owner.kind != "test_worker" and native_owner(owner, "claude"):
                    counts.setdefault((directory, owner.kind), {})[identity] = session_state.classify(
                        owner, session_state.LiveActivity(status), detached=detached)
                    record_name(directory, identity, owner.name)
                    record_claude_model(directory, identity)
            continue
        candidates = [launch for reference, launch in launches.items()
                      if owner is not None and reference in (owner.id, owner.current_session)]
        launch = max(candidates, key=lambda launch: launch["written_at"]) if candidates else launches.get(identity)
        role = ""
        try:
            member = session_staff.unit_match(session_staff.ObservedUnit(""), membership,
                                             session_staff.LiveSession(identity))
            if isinstance(member, session_staff.NoSuchMember) and launch is not None:
                member = session_staff.unit_match(session_staff.ObservedUnit(""), membership,
                                                 session_staff.StoredReference(pane_launch.reference_id(launch)))
        except (staff.StaffUnreadable, ValueError) as error:
            print(f"accounts: unit {identity}: {error}", file=sys.stderr)
            continue
        if isinstance(member, session_staff.MemberFound):
            if member.row.kind != "unit":
                continue
            role = "units"
        if owner is not None and owner.kind in ("showrunner", "worker"):
            role = "showrunners" if owner.kind == "showrunner" else "workers"
        if owner is not None and owner.kind == "producer":
            role = "producers"
        label = claude_config_label(directory) if directory is not None else "account unreadable"
        suffix = _moving_role_suffix(role, label, groups)
        session_lines.append(f"session {identity} ({session['name']}): {label}{suffix}")
        member_row = member.row if isinstance(member, session_staff.MemberFound) else owner
        if role in CLAUDE_GROUPS and directory is not None:
            members[role].append(LiveGroupMember(identity, session["name"], role, directory,
                                                 member_row.id if member_row is not None else ""))
        if include_activity and role and directory is not None:
            if role == "workers":
                state = session_state.classify(owner if owner is not None else session_state.UnrecordedStaff(),
                    session_state.LiveActivity(session.get("status", "")), detached=detached)
            else:
                state = session_state.classify(
                    member_row if member_row is not None else session_state.UnrecordedStaff(),
                    session_state.LiveActivity(session.get("status", "")), detached=detached)
            counts.setdefault((directory, role), {})[identity] = state
            named_staff = owner or member_row
            record_name(directory, identity, (membership.name_with_runner(named_staff) if named_staff else "") or session["name"])
            if include_models:
                try:
                    environment = pane_reader.process_environment(session["pid"])
                except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError):
                    environment = (launch["environment"] if launch is not None
                                   and pane_launch.reference_id(launch) == identity else {})
                # The staff mark and the role setting give the mode of the next start, not of this conversation.
                if isinstance(code_mode.live_mode(None, environment), staff.CodeMode):
                    live_code_mode_sessions.add((directory, identity))
            if role == "workers":
                claude_workers[identity] = directory
            else:
                record_claude_model(directory, identity)
    if not include_activity:
        return LocalRoleSessions({}, members, (), tuple(session_lines), (), bool(registry.unreadable), frozenset(live),
                                 live_claude_accounts=live_claude_accounts, staff_unreadable=staff_unreadable)

    observed_workers = set(live)
    if include_workers and (parents := session_staff.pane_parents(membership)):
        worker_panes = cast(AccountPaneReader, cast(object, import_module("scripts.herdr.worker_panes")))

        for states in _observe_worker_panes(worker_panes, parents, membership).values():
            for state in states:
                if state.row.kind not in ("worker", "test_worker"):
                    continue
                if isinstance(state, worker_panes.OpenWorker):
                    worker_pane_ids[state.row.current_session] = state.pane
                evidence = session_staff.worker_backend(membership, state.row.id)
                if not isinstance(evidence, session_staff.RecordedWorker):
                    session_lines.append(f"worker {state.row.name}: {evidence.reason}")
                    continue
                status = ("starting" if isinstance(state, worker_panes.OpenWorker) and state.status == "starting"
                          else worker_panes.worker_state(state))
                if status == "unknown":
                    reason = cast(object, getattr(state, "reason", "pane status is unknown"))
                    session_lines.append(f"worker {state.row.name}: {reason}")
                    continue
                if isinstance(state, worker_panes.OpenWorker) and isinstance(evidence.backend, staff.CodexBackend):
                    record_worker_activity(state.row, evidence.backend.codex_home, status, "codex")
                    observed_workers.add(state.row.current_session)
    for identity, directory in claude_workers.items():
        record_worker_model(directory, identity, "claude", pid=live[identity]["pid"])
    unobserved_workers = [
        member for member in (*staff.active(membership, "worker"), *staff.active(membership, "test_worker"))
        if include_workers and member.current_session not in observed_workers
        and isinstance(membership.backends.get(member.id), staff.CodexBackend) and local_member(member)]
    if include_session_starts:
        for (directory, _), start in _codex_loaded_starts.read().items():
            record_start(directory, start)
        for identity, process in read_codex_processes().items():
            directory = codex_directory(process)
            if (isinstance(directory, Path) and (isinstance(identity, str)
                    or process_start.process_start(process.pid) == process_start.Started(process.started))):
                record_start(directory, session_started_at(process.pid, process.started))
    for member in unobserved_workers:
        if process := read_codex_processes().get(member.current_session):
            if member.kind == "test_worker" and not codex_process_verified(member.current_session, process):
                continue
            directory = codex_directory(process)
            if isinstance(directory, account.ProcessEnvironmentUnread):
                continue
            record_worker_activity(member, directory, process.activity, "codex", pid=process.pid)

    directors = (*staff.active(membership, "unit"), *staff.active(membership, "showrunner"), *producers)
    test_directors = (*staff.active(membership, "test_unit"), *staff.active(membership, "test_showrunner"),
                      *staff.active(membership, "test_producer"))
    for member in (*directors, *test_directors):
        identity = member.current_session
        if identity in live:
            continue
        test = development_roles.is_test_kind(member.kind)
        if test:
            if not native_owner(member, "codex"):
                continue
        elif not local_member(member):
            continue
        kind = base_kind(member.kind)
        group: ClaudeGroup = "units" if kind == "unit" else "producers" if kind == "producer" else "showrunners"
        codex_processes = read_codex_processes()
        process = codex_processes.get(identity)
        program = models_registry.member_family(member)
        if member.kind == "producer" and program == "assigned":
            program = producer_family
        if process is not None:
            if test and not codex_process_verified(identity, process):
                continue
            directory = codex_directory(process)
            if isinstance(directory, account.ProcessEnvironmentUnread):
                continue
        elif test or (isinstance(codex_processes, CodexRoleProcesses) and identity in codex_processes.unproved_launch_ids):
            continue
        elif program == "codex":
            home = member.home.path if isinstance(member.home, staff.SessionHome) else agent_accounts.observe_workers_home()
            if isinstance(home, agent_accounts.NoWorkersHome):
                session_lines.append(f"{member.kind} {member.name}: {home.reason}")
                continue
            directory = home
        else:
            if member.kind == "producer" and program != "claude":
                continue
            selected = group_label(groups, group)
            if not isinstance(selected, str):
                continue
            if registry.unreadable:
                session_lines.append(f"session {identity} ({member.name}): {selected}; unknown")
                continue
            directory = account_dir(selected)
            state = session_state.classify(member, session_state.NoLiveSession(), detached=detached)
            counts.setdefault((directory, group), {})[identity] = state
            record_name(directory, identity, member.name)
            _ = record_saved_exit(member, directory, state)
            session_lines.append(f"session {identity} ({member.name}): {selected}; {state}")
            continue
        activity = session_state.LiveActivity(process.activity) if process else session_state.NoLiveSession()
        state = session_state.classify(member, activity, detached=detached)
        counts.setdefault((directory, member.kind if test else group), {})[identity] = state
        record_name(directory, identity, member.name)
        if record_saved_exit(member, directory, state):
            continue
        if include_models and isinstance(model := model_reader.codex(directory, identity, process=process), ObservedSessionModel):
            models[directory, identity] = model
    return LocalRoleSessions(counts, members, tuple(str(path) for path in sorted(inputs)),
                             tuple(session_lines), (), bool(registry.unreadable), frozenset(live), models, names,
                             frozenset(running_claude_folders), live_claude_accounts, running_since,
                             staff_unreadable=staff_unreadable,
                             document_workers=document_workers,
                             live_code_mode_sessions=frozenset(live_code_mode_sessions))


def _count_role_sessions(rows: tuple[StatusRow, ...], observed: LocalRoleSessions, *,
                         include_test: bool = False) -> tuple[tuple[StatusRow, ...], tuple[str, ...]]:
    """Keep selected roles and each role observed on this account."""
    from scripts.production.development_roles import TEST_KINDS

    counts = {key: states for key, states in observed.counts.items() if include_test or key[1] not in TEST_KINDS}
    for key, states in observed.counts.items():
        if key[1] not in DOCUMENT_ROLES or not states.keys() & observed.document_workers.keys():
            continue
        remaining: dict[str, session_state.SessionState] = {
            identity: state for identity, state in states.items() if identity not in observed.document_workers}
        if remaining:
            counts[key] = remaining
        else:
            del counts[key]
    local = _session_counts_machine()
    counted: list[StatusRow] = []
    for row in rows:
        directory = Path(row.folder).expanduser()
        roles = tuple(dict.fromkeys((*row.roles, *(role for folder, role in counts if folder == directory))))
        if any(role != "spare" and (row.tool != "codex" or role not in TEST_KINDS) for role in roles):
            roles = tuple(role for role in roles if role != "spare")
        members: dict[str, session_state.SessionState] = {}
        models: dict[str, Counter[CountedSessionModel]] = {}
        model_names: dict[str, dict[SessionModel, ModelSessionNames]] = {}
        named: dict[str, tuple[NamedSession, ...]] = {}
        for role in roles:
            role_models: Counter[CountedSessionModel] = Counter()
            role_named: list[NamedSession] = []
            for identity, state in counts.get((directory, role), {}).items():
                members[identity] = state
                key = (directory, identity)
                model = observed.models.get(key, SessionModelUnknown())
                if not isinstance(model, SessionModelUnknown):
                    role_models[model] += 1
                if name := observed.model_session_names.get(key):
                    model_names.setdefault(role, {}).setdefault(model, ModelSessionNames()).names.append(name)
                    role_named.append(NamedSession(name, state, in_code_mode=key in observed.live_code_mode_sessions))
            models[role] = role_models
            if role_named:
                named[role] = tuple(role_named)
        homes = row.codex_homes_with_same_login or (directory,)
        start = min((observed.running_since[home] for home in homes if home in observed.running_since), default=None)
        local_counts = {role: _role_session_counts(tuple(counts.get((directory, role), {}).values()), row.tool)
                        for role in roles if role != "spare"}
        by_role = {role: RoleSessionCountsDocument(busy=count.busy, idle=count.idle, paused=count.paused,
                                                   exited=count.exited, total=count.total)
                   for role, count in local_counts.items()}
        counted.append(replace(row, roles=roles,
            has_running_claude_session=row.tool == "claude" and directory in observed.running_claude_folders,
            running_since=start if start is not None else NoRunningSessionStart(),
            sessions=tuple(AccountSessionDocument(session=identity, state=state) for identity, state in sorted(members.items())),
            selected_roles=tuple(role for role in row.roles if role != "spare"),
            models_by_role=models,
            model_names_by_role=model_names,
            named_sessions_by_role=named,
            role_counts_by_machine={local: by_role},
            role_counts=tuple(NoRoleCount() if role == "spare" else local_counts[role] for role in roles)))
    return tuple(counted), observed.inputs


def _session_counts_machine() -> str:
    return "mac" if sys.platform == "darwin" else "natedev"


def _role_count_text(row: StatusRow, role: str) -> str:
    """Render the same role counts in the table and detail output."""
    selected = " ✓" if role in row.selected_roles else ""
    if role in row.inherited_roles:
        selected += " (from showrunners)"
    if role == "spare":
        return role
    index = row.roles.index(role)
    count = row.role_counts[index] if index < len(row.role_counts) else NoRoleCount()
    if isinstance(count, UnknownRoleCounts):
        return f"{role}{selected} unknown"
    if not isinstance(count, RoleSessionCounts):
        return role + selected
    activity = f"busy {count.busy}, idle {count.idle}, paused {count.paused}, exited {count.exited}"
    return f"{role}{selected} {count.total} ({activity})"


def _role_session_counts(states: tuple[str, ...], _tool: Literal["claude", "codex"]) -> RoleSessionCounts:
    """Treat unknown live activity as idle without changing role membership."""
    busy, paused, exited = (states.count(state) for state in ("busy", "paused", "exited"))
    return RoleSessionCounts(busy, len(states) - busy - paused - exited, paused, exited)


def _workers_status_lines(now: datetime, selected: CodexWorkersAccount, continuation_lines: tuple[str, ...], *, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> list[str]:
    account_config = read_account_settings(account_config)
    exclude = frozenset({selected.label}) if _label_is(selected.label, "codex") else _NO_EXCLUSIONS
    chosen = pick("codex", now, exclude=exclude, keep=NoKeep(), account_config=account_config)
    destination = chosen.label if isinstance(chosen, PickedAccount) else no_room_line("codex", chosen)
    lines = [f"Codex workers: {selected.label}; on refusal: {destination}"] if selected.label else []
    lines.extend(continuation_lines)
    return lines


def _unmoved_text(confirmed: moves.ConfirmedMove) -> str:
    unmoved = confirmed.get("unmoved")
    return "; not moved: " + "; ".join(f"{name} ({reason})" for name, reason in unmoved.items()) if unmoved else ""


def _move_status_lines(entries: list[moves.MoveEntry], zone: tzinfo, *, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> list[str]:
    account_config = read_account_settings(account_config)
    lines: list[str] = []
    for entry in entries[-account_config.whole("move.status_count"):]:
        at = datetime.fromisoformat(entry["at"]).astimezone(zone).strftime("%Y-%m-%d %H:%M:%S %Z")
        detail: str = entry["kind"]
        if entry["kind"] == "requested":
            outcomes: list[str] = []
            for outcome in entries:
                if outcome["move_id"] != entry["move_id"] or outcome["subject"] != entry["subject"]:
                    continue
                if outcome["kind"] == "confirmed":
                    worker = outcome.get("worker", entry["subject"])
                    outcomes.append(f"confirmed {worker} on {outcome.get('home', outcome.get('config_dir', ''))}" + _unmoved_text(outcome))
                elif outcome["kind"] == "failed":
                    outcomes.append("failed: " + outcome["reason"])
            cause = f" ({entry.get('cause', 'refusal')})"
            detail = f"requested {entry['from']} → {entry['to']}: {entry['why']}{cause} — " + ("; ".join(outcomes) or "pending")
        elif entry["kind"] == "confirmed":
            detail = f"confirmed {entry.get('worker', entry['subject'])}: {entry.get('home', entry.get('config_dir', ''))}" + _unmoved_text(entry)
        elif entry["kind"] == "failed":
            detail = "failed: " + entry["reason"]
        elif entry["kind"] == "waited":
            detail = "waited until " + datetime.fromisoformat(entry["reset"]).astimezone(zone).isoformat()
        elif entry["kind"] == "no room":
            reset = entry["earliest_reset"]
            detail = "no room until " + (datetime.fromisoformat(reset).astimezone(zone).isoformat() if reset else "unknown reset")
        elif entry["kind"] == "room again":
            detail = "room again: " + str(entry["label"])
        lines.append(f"{at} {entry['tool']} {entry['subject']}: {detail}")
    return lines


def _routing_status_lines(entries: list[moves.JournalEntry], zone: tzinfo) -> list[str]:
    routings: dict[str, list[moves.RoutingEntry]] = {}
    for entry in entries:
        match entry["kind"]:
            case "routed to claude" | "routed back" | "routing not restored":
                routings.setdefault(entry["fallback_at"], []).append(entry)
            case "requested" | "confirmed" | "failed" | "waited" | "wait ended" | "no room" | "room again":
                continue
    lines: list[str] = []
    for fallback_at, trail in routings.items():
        opening = next((entry for entry in trail if entry["kind"] == "routed to claude"), None)
        owner = trail[0]["owner"]
        started = datetime.fromisoformat(fallback_at).astimezone(zone).isoformat()
        if opening is not None:
            text = f"routed to claude {started} ({owner}, {opening['cause']}): {', '.join(opening['moved'])}"
        else:
            text = f"routed to claude {started} ({owner}; opening entry not recorded)"
        ending = next((entry for entry in reversed(trail) if entry["kind"] != "routed to claude"), None)
        if ending is None:
            text += " — open"
        else:
            at = datetime.fromisoformat(ending["at"]).astimezone(zone).isoformat()
            if ending["kind"] == "routed back":
                text += f" — routed back {at}"
            else:
                text += f" — not restored ({ending['outcome']}) {at}: {', '.join(ending['failed'])}"
        lines.append(text)
    return ["Codex work routing:", *lines] if lines else []


@cache
def _parser() -> tuple[argparse.ArgumentParser, argparse.ArgumentParser]:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action")
    _ = commands.add_parser("trust", help="trust configured folders in every Claude home")
    _ = commands.add_parser("migrate-accounts-state", help="move the local account document to the state folder")
    _ = commands.add_parser("role-map-read")
    stop_move = commands.add_parser("stop-move", help="stop admission to a group move")
    _ = stop_move.add_argument("group", choices=CLAUDE_GROUPS)
    for action in ("group-completion-paused", "group-move-check", "group-move-stopped",
                   "group-move-register", "group-move-close", "group-move-report", "group-move-recover"):
        control = commands.add_parser(action, help=argparse.SUPPRESS)
        _ = control.add_argument("group", choices=CLAUDE_GROUPS)
        if action not in ("group-completion-paused", "group-move-recover"):
            _ = control.add_argument("batch")
            _ = control.add_argument("selection_id")
        if action in ("group-move-register", "group-move-close", "group-move-report"):
            _ = control.add_argument("change")
    writer = commands.add_parser("role-map-write")
    _ = writer.add_argument("change")
    _ = writer.add_argument("--check-move-capacity", action="store_true", help=argparse.SUPPRESS)
    _ = writer.add_argument("--reuse-move-selection", help=argparse.SUPPRESS)
    test_route = commands.add_parser("test-accounts", help="preview or submit the test account route")
    _ = test_route.add_argument("test_route_action", choices=("preview", "submit"))
    _ = test_route.add_argument("test_claude", metavar="CLAUDE")
    _ = test_route.add_argument("test_codex", metavar="CODEX")
    _ = commands.add_parser("next-read")
    next_writer = commands.add_parser("next-write")
    _ = next_writer.add_argument("entries")
    def insertion(text: str) -> next_moves.InsertAt:
        return next_moves.InsertAt(next_moves.GroupPosition(int(text)))
    next_write_mode = next_writer.add_mutually_exclusive_group()
    _ = next_write_mode.add_argument("--at", dest="insertion", type=insertion, default=next_moves.AppendToGroup())
    _ = next_write_mode.add_argument("--replace-first", action="store_true")
    next_command = commands.add_parser("next")
    next_verbs = next_command.add_subparsers(dest="next_action", required=True)
    next_add = next_verbs.add_parser("add")
    _ = next_add.add_argument("group", choices=(*CLAUDE_GROUPS, "workers"))
    _ = next_add.add_argument("percent", type=float)
    _ = next_add.add_argument("label")
    _ = next_add.add_argument("--measure", type=next_moves.parse_quota_measure, metavar="{all-models,fable}",
                              default=next_moves.QuotaMeasure.ALL_MODELS)
    _ = next_add.add_argument("--else", dest="fallback_targets", action="append", default=[])
    hold_options = next_add.add_mutually_exclusive_group()
    _ = hold_options.add_argument("--hold-minutes", dest="hold_mode",
                                  type=lambda text: next_moves.FixedHold(float(text)), default=next_moves.FixedHold(0))
    def half_point_hold(text: str) -> next_moves.HalfPointHold:
        if text != "half-point":
            raise argparse.ArgumentTypeError("hold must be half-point")
        return next_moves.HalfPointHold()
    _ = hold_options.add_argument("--hold", dest="hold_mode", type=half_point_hold)
    _ = next_add.add_argument("--at", dest="insertion", type=insertion, default=next_moves.AppendToGroup())
    _ = next_verbs.add_parser("list")
    next_remove = next_verbs.add_parser("remove")
    _ = next_remove.add_argument("next_remove_group", metavar="GROUP",
                                 choices=(*CLAUDE_GROUPS, "workers", "profile-moves"))
    def position(text: str) -> next_moves.GroupPosition:
        return next_moves.GroupPosition(int(text))
    _ = next_remove.add_argument("next_remove_key", metavar="POSITION_OR_KEY")
    next_move = next_verbs.add_parser("move")
    _ = next_move.add_argument("group", choices=(*CLAUDE_GROUPS, "workers"))
    _ = next_move.add_argument("next_position", type=position)
    _ = next_move.add_argument("next_destination", type=position)
    next_hold = next_verbs.add_parser("hold")
    _ = next_hold.add_argument("group", choices=(*CLAUDE_GROUPS, "workers"))
    _ = next_hold.add_argument("next_position", type=position)
    _ = next_hold.add_argument("hold_mode", type=next_moves.parse_hold_mode)
    _ = next_hold.add_argument("--expect", dest="next_expect", nargs=2, default=[], metavar=("PERCENT", "TARGET"))
    parser.set_defaults(action="status", as_json=False, stored=False)
    _ = parser.add_argument("--detail", action="store_true")
    for action in ("setup", "check"):
        command = commands.add_parser(action)
        _ = command.add_argument("label")
    mcp_command = commands.add_parser("mcp-projects", help="list projects where an account's MCP server differs")
    _ = mcp_command.add_argument("label")
    _ = mcp_command.add_argument("server")
    _ = mcp_command.add_argument("direction", choices=("off", "on"))
    mcp_fix = commands.add_parser("mcp-repair", help="match one account MCP server to ~/.claude")
    _ = mcp_fix.add_argument("label")
    _ = mcp_fix.add_argument("server")
    status = commands.add_parser("status")
    _ = status.add_argument("--json", dest="as_json", action="store_true")
    _ = status.add_argument("--stored", action="store_true")
    _ = status.add_argument("--detail", action="store_true", default=argparse.SUPPRESS)
    placer = commands.add_parser("placement")
    _ = placer.add_argument("--explain", action="store_true")
    exec_command = commands.add_parser("exec")
    _ = exec_command.add_argument("--probe", action="store_true", help="mark the session as a throwaway probe: no shutdown, restart or move for it ever pushes to the phone")
    _ = exec_command.add_argument("--bare", action="store_true", help="launch claude or codex with the current account")
    _ = exec_command.add_argument("label")
    _ = exec_command.add_argument("claude_args", nargs=argparse.REMAINDER)
    for action in ("role-swap-plan", "role-swap-hold", "role-swap-select"):
        role_swap = commands.add_parser(action, help=argparse.SUPPRESS)
        _ = role_swap.add_argument("change")
        if action == "role-swap-select":
            _ = role_swap.add_argument("--hold-swap", action="store_true", help=argparse.SUPPRESS)
            _ = role_swap.add_argument("--resume-swap", action="store_true", help=argparse.SUPPRESS)
    move_command = commands.add_parser("move")
    _ = move_command.add_argument("session")
    _ = move_command.add_argument("label", nargs="?", default="")
    _ = move_command.add_argument("--from", dest="source", default="")
    _ = move_command.add_argument("--to", dest="target", default="")
    _ = move_command.add_argument("--dry-run", action="store_true")
    _ = move_command.add_argument("--follow-role", action="store_true", help=argparse.SUPPRESS)
    _ = move_command.add_argument("--cause", choices=("by hand", "refusal", "auto", "credits off"), default=None,
                                  help=argparse.SUPPRESS)
    _ = move_command.add_argument("--user-command", action="store_true", help=argparse.SUPPRESS)
    _ = move_command.add_argument("--no-alert", dest="alerts", action="store_const", const="none", default="user")
    _ = move_command.add_argument("--why", default="")
    detached_group = commands.add_parser("console-group-move", help=argparse.SUPPRESS)
    _ = detached_group.add_argument("--log", dest="move_log", type=Path, required=True)
    _ = detached_group.add_argument("--requester", default="", help=argparse.SUPPRESS)
    _ = detached_group.add_argument("group", choices=CLAUDE_GROUPS)
    _ = detached_group.add_argument("label")
    move_back = commands.add_parser("console-move-back", help=argparse.SUPPRESS)
    _ = move_back.add_argument("--log", dest="move_log", type=Path, required=True)
    _ = move_back.add_argument("--requester", default="", help=argparse.SUPPRESS)
    _ = move_back.add_argument("batch")
    retry_worker = commands.add_parser("console-move-worker", help=argparse.SUPPRESS)
    _ = retry_worker.add_argument("--log", dest="move_log", type=Path, required=True)
    _ = retry_worker.add_argument("--requester", default="", help=argparse.SUPPRESS)
    _ = retry_worker.add_argument("--why", default="")
    _ = retry_worker.add_argument("batch")
    _ = retry_worker.add_argument("session", metavar="MEMBER")
    _ = retry_worker.add_argument("label")
    remote_back = commands.add_parser("group-move-back-start", help=argparse.SUPPRESS)
    _ = remote_back.add_argument("batch")
    remote_retry = commands.add_parser("group-move-retry-start", help=argparse.SUPPRESS)
    _ = remote_retry.add_argument("batch")
    _ = remote_retry.add_argument("session", metavar="MEMBER")
    for action in ("role", "env"):
        command = commands.add_parser(action)
        _ = command.add_argument("role")
    set_role_command = commands.add_parser("set-role")
    _ = set_role_command.add_argument("role")
    _ = set_role_command.add_argument("label")
    swap_command = commands.add_parser("swap")
    _ = swap_command.add_argument("role")
    _ = swap_command.add_argument("label")
    _ = swap_command.add_argument("--dry-run", action="store_true")
    burn_command = commands.add_parser("burn")
    _ = burn_command.add_argument("--since", required=True)
    _ = burn_command.add_argument("--until", default="")
    return parser, next_remove


def group_half_point_hold(group: ClaudeGroup, now: datetime, *, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS) -> next_moves.ResolvedHold:
    account_config = read_account_settings(account_config)
    label = group_label(group_accounts(), group)
    return (next_moves.resolve_hold(next_moves.HalfPointHold(), label, now, account_config=account_config) if isinstance(label, str)
            else next_moves.ResolvedHold(account_config.whole("hold_default_minutes"), next_moves.NoUsablePace()))


def validate_next_move_target(entry: next_moves.NextMove) -> None:
    if isinstance(entry, next_moves.ClaudeGroupMove):
        for target in (entry.to, *entry.fallback_targets):
            _ = claude_account_dir(target)
    elif isinstance(entry.to, next_moves.CodexWorkersTarget):
        validate_workers_move_target(entry.to.label)
    elif isinstance(entry.to.account, next_moves.ClaudeWorkersTarget):
        validate_workers_move_target(entry.to.account.label)


def validate_workers_move_target(label: str) -> None:
    """Check a numbered workers destination without changing its folder."""
    if _label_is(label, "codex"):
        _ = check_codex_target(label, accounts_home() / ".codex", repair=False)
    else:
        _ = claude_workers_account(label)


def has_move_target(label: str, family: Literal["claude", "codex"]) -> bool:
    """Check if the account has a numbered label and a readable login note."""
    return _label_is(label, family) and isinstance(_account_note(label), ExpectedAccountLogin)


def recorded_move_route(machine: str) -> machines.MachineAlias | None:
    """Resolve the route to the machine that ran the batch."""
    if not machine or machine == _move_machine():
        return None
    route = machines.machine_alias(machine)
    if isinstance(route, machines.MachineNameRefused):
        raise AccountsError(route.reason)
    return route if route.alias != machines.this_machine() else None


def _move_back(batch_id: str, account_config: conf.ConfigRead) -> int:
    from scripts.production import staff

    record = moves.read_tracked_move(batch_id)
    route = recorded_move_route(record.progress.machine)
    if route is not None:
        _ = role_map.ssh_role_map(("group-move-back-start", batch_id), machine=route.alias)
        return 0
    stopped = record.progress.stopped
    if stopped is None or not _label_is(stopped.source, "claude"):
        raise AccountsError("This move has no account to move back to.")
    members = tuple(row for row in record.progress.members if isinstance(row.state, moves.MemberMoved))
    if not members:
        raise AccountsError("No members moved.")
    staff_record = staff.initial_snapshot()
    rows: list[staff.StaffRow] = []
    ids: list[str] = []
    names: dict[str, str] = {}
    for member in members:
        identity = member.member.reference
        if member.kind is moves.MoveMemberKind.STAFF:
            row = staff_record.by_id(staff.StaffId(identity))
            if row is None:
                continue
            rows.append(row)
        ids.append(identity)
        names[identity] = member.member.name
    results = move_sessions(tuple(ids), stopped.source, why="move back after a stopped group move",
                            user_command=True, staff_members=tuple(rows), account_config=account_config,
                            initiator=moves.MoveInitiator.CONSOLE)
    stdout, stderr, code = _move_output(results, (), names=names)
    _ = sys.stdout.write(stdout)
    _ = sys.stderr.write(stderr)
    return code


def _retry_worker_move(options: CommandLine, account_config: conf.ConfigRead) -> int:
    """Move the worker of a failed row again, as the move of one worker does."""
    row = pane_move_worker(options.session, options.label)
    moved = (move(options.session, options.label, why=options.why, account_config=account_config) if row is None else
             _move_pane_worker(row, options.label, dry_run=False, why=options.why, account_config=account_config,
                               retry_of=options.batch))
    if isinstance(moved, MoveRefused):
        print(moved.reason, file=sys.stderr)
        return 1
    assert not isinstance(moved, MoveDryRun)
    _ = sys.stdout.write(moved.stdout)
    _ = sys.stderr.write(moved.stderr)
    return moved.returncode


class ConsoleMoveLauncher(Protocol):
    def __call__(self, arguments: list[str], task: str, *, program: Path, initiator: moves.MoveInitiator) -> Path: ...


class ConsoleWorkersMove(Protocol):
    def __call__(self, target: str, *, initiator: str) -> None: ...


_GROUP_MOVE_COMMANDS = ("stop-move", "group-completion-paused",
                        "group-move-check", "group-move-stopped", "group-move-register",
                        "group-move-close", "group-move-report", "group-move-recover",
                        "console-move-back", "group-move-back-start", "group-move-retry-start")


def _group_move_command(options: CommandLine, account_config: conf.ConfigRead) -> int:
    action = options.action
    if action == "console-move-back":
        with (options.move_log.open("a", encoding="utf-8") as output,
              redirect_stdout(output), redirect_stderr(output)):
            return _move_back(options.batch, account_config)
    if action == "group-move-back-start":
        detach = cast(ConsoleMoveLauncher, import_module("scripts.agents.stop_resume").detach)
        _ = detach(["console-move-back", options.batch], "move", program=Path(__file__),
                   initiator=moves.MoveInitiator.CONSOLE)
        return 0
    if action == "group-move-retry-start":
        observed = _read_local_role_sessions(GroupAccounts(), include_workers=False, include_activity=False)
        if observed.claude_registry_unreadable:
            raise AccountsError(moves.MoveRetryRefusal.STATE_UNAVAILABLE.value)
        checks = moves.local_move_retry_checks(moves.read_move_progress(), observed.live_claude_accounts, {options.batch})
        check = checks.get((options.batch, options.session), moves.MoveRetryRefusal.NO_FAILED_MEMBER)
        if isinstance(check, moves.MoveRetryRefusal):
            raise AccountsError(check.value)
        retry = cast(Callable[[str, str], None], import_module("scripts.agents.stop_resume").accept_console_retry)
        retry(options.batch, options.session)
        return 0
    if action == "stop-move":
        print(stop_group_move(cast(ClaudeGroup, options.group)))
        return 0
    if action == "group-move-recover":
        recover_local_group_batches(cast(ClaudeGroup, options.group))
        return 0
    if not role_map.is_role_map_host():
        raise AccountsError(f"accounts: the group move authority is {role_map.ROLE_MAP_HOST}")
    group = cast(ClaudeGroup, options.group)
    if action == "group-completion-paused":
        print("yes" if group_completion_paused(group) else "no")
    elif action == "group-move-check":
        try:
            _check_group_admission(group, options.batch, options.selection_id)
        except moves.GroupAdmissionClosed as error:
            print(error)
    elif action == "group-move-stopped":
        print("yes" if group_batch_stop_requested(group, options.batch, options.selection_id) else "no")
    elif action == "group-move-register":
        with moves.group_admission_lock(group):
            batch_stop = moves.group_stop_request(group, options.batch, "")
            stopped = batch_stop is not None or moves.group_stop_request(group, "", options.selection_id) is not None
            if not stopped or batch_stop is not None:
                moves.register_remote_group_batch(group, options.batch, options.selection_id, options.change)
            if stopped:
                print("stopped")
    elif action == "group-move-report":
        with moves.group_admission_lock(group):
            moves.publish_remote_group_result(group, options.batch, options.selection_id, options.change)
    elif action == "group-move-close":
        with moves.group_admission_lock(group):
            _ = _recover_group_stop(group)
            request = moves.group_stop_request(group, options.batch, options.selection_id)
            if request is None:
                moves.publish_remote_group_result(group, options.batch, options.selection_id, options.change)
            else:
                try:
                    previous = moves.read_tracked_move(options.batch).progress.previous_selection
                except FileNotFoundError:
                    previous = None
                if previous is not None:
                    request = replace(request, source=previous.source)
        print(json.dumps(None if request is None else
                         (request.source, request.revision, request.requested.isoformat(), request.restored_account)))
    return 0


def _member_pin_command(arguments: list[str]) -> int:
    from scripts.production import development_roles, staff

    if not role_map.is_role_map_host():
        raise AccountsError(f"member pins belong on {role_map.ROLE_MAP_HOST}")
    match arguments:
        case ["member-pin-write", "clear-claude-workers"]:
            moves.clear_claude_worker_pins()
        case ["member-pin-read", identity, "units" | "showrunners" | "producers" | "workers" as group, *mode] if mode in ([], ["test-role"]):
            row = moves.move_member(identity) if mode else None
            if mode and row is None:
                raise AccountsError("invalid member pin request")
            pin = moves.member_pin(staff.StaffId(identity), group,
                                   test_member=row is not None and development_roles.is_test_kind(row.kind))
            if isinstance(pin, note_file.NumberedAccountLabel):
                print(pin.label)
        case ["member-pin-read", identity, "units" | "showrunners" | "producers" | "workers" as group,
              "test-role", "paused-profile"] if moves.move_member(identity) is not None:
            print(moves.paused_profile_operation(staff.StaffId(identity), group))
        case ["member-pin-read", identity, "units" | "showrunners" | "producers" | "workers" as group,
              "test-role", "paused-profile-route"] if moves.move_member(identity) is not None:
            pending = moves.paused_profile_publication(staff.StaffId(identity), group)
            if pending is not None:
                print(json.dumps({"operation": pending.operation, "registry_host": pending.registry_host,
                                  "action": pending.action.value if pending.action is not None else None}))
        case ["member-pin-write", identity, "units" | "showrunners" | "producers" | "workers" as group, label, *mode] if mode in ([], ["rollback"]):
            action = moves.MemberPinAction.ROLLBACK if mode else moves.MemberPinAction.MOVE
            _ = moves.pin_member(staff.StaffId(identity), group, label, action=action, test_member=False)
        case ["member-pin-write", identity, "units" | "showrunners" | "producers" | "workers" as group, label,
              "test-role", "admit", operation, revision, source, native] if (row := moves.move_member(identity)) is not None:
            member = staff.StaffId(identity)
            driver = moves.NativeGroupMove(identity, native) if native else moves.PaneWorkerMove.PANE
            requested = moves.MemberMoveRequest(operation, revision, label, driver)
            print(moves.admit_authority_member_move(member, moves.AccountSelectionAdmission(
                group, test_member=development_roles.is_test_kind(row.kind)), requested, source))
        case ["member-pin-write", identity, "units" | "showrunners" | "producers" | "workers" as group, label,
              "test-role", "move" | "rollback" | "profile" | "unpin" as action, revision] if (
                  row := moves.move_member(identity)) is not None:
            if not moves.pin_member(staff.StaffId(identity), group, label, action=moves.MemberPinAction(action),
                                    expected_revision=revision, test_member=development_roles.is_test_kind(row.kind)):
                print("changed")
        case ["member-pin-write", identity, "units" | "showrunners" | "producers" | "workers" as group, label,
              "test-role", "paused-profile", "move" | "profile" as action, "stage" | "publish" as phase,
              operation, *host] if len(host) <= 1 and (row := moves.move_member(identity)) is not None:
            if not moves.pin_member(staff.StaffId(identity), group, label, action=moves.MemberPinAction(action),
                                    paused_profile=moves.PausedProfilePin(operation, phase == "stage", next(iter(host), "")),
                                    test_member=development_roles.is_test_kind(row.kind)):
                print("changed")
        case ["member-pin-write", "test-role", "units" | "showrunners" | "producers" as group, "expire" | "expire-stale" as verb,
              selection_id, *members]:
            before, members = _pin_expiry_arguments(members)
            moves.expire_test_group_pins(group, selection_id,
                tuple(staff.StaffId(member) for member in members if moves.development_move_member(member)),
                mode=moves.TestPinExpiryMode.STALE if verb == "expire-stale" else moves.TestPinExpiryMode.CURRENT,
                before=before)
        case ["member-pin-read", identity, "units" | "showrunners" | "producers" | "workers" as group,
              "test-role", "revision", *target] if len(target) <= 1 and (row := moves.move_member(identity)) is not None:
            print(moves.member_move_revision(group, member=identity, target=target[0] if target else "",
                                             test_member=development_roles.is_test_kind(row.kind)))
        case ["member-pins-current", "units" | "showrunners" | "producers" as group]:
            if moves.group_has_member_pins(group):
                print("yes")
        case _:
            raise AccountsError("invalid member pin request")
    return 0


def _pin_expiry_arguments(members: list[str]) -> tuple[int, list[str]]:
    if members[:1] != ["--before"]:
        return 0, members
    if len(members) < 2 or not members[1].isdecimal():
        raise AccountsError("invalid test pin cleanup time")
    return int(members[1]), members[2:]


def _recovery_move_fields(member: staff.StaffId, identity: str) -> tuple[str, str, str] | None:
    claim = moves.native_group_claim(member, identity)
    if isinstance(claim, moves.MemberMoveClaim):
        return claim.request.operation, claim.request.account, claim.source_account
    return None


def shared_recovery_move(row: staff.StaffRow) -> moves.PendingMoveRequest | moves.NoLatestMoveRequest:
    """Read the admitted operation for this native session from the Accounts authority."""
    if role_map.is_role_map_host():
        fields = _recovery_move_fields(row.id, row.current_session)
    else:
        response = role_map.ssh_role_map(("member-move-claim", "recover", row.id, row.current_session))
        raw = cast(object, json.loads(response))
        match raw:
            case None:
                fields = None
            case [str(operation), str(target), str(source)] if operation and target:
                fields = operation, target, source
            case _:
                raise ValueError("invalid shared move request")
    if fields is None:
        return moves.NoLatestMoveRequest()
    operation, target, source = fields
    return moves.PendingMoveRequest(moves.MoveMember(row.current_session, row.name),
        moves.LatestMoveRequest(operation, target, explicit_group_scope=True, source_account=source))


def _profile_queue_command(argv: list[str]) -> int:
    if not role_map.is_role_map_host():
        return 2
    try:
        if argv == ["next-profile-read"]:
            print(json.dumps([next_moves.encode_profile_next_move(entry) for entry in next_moves.profile_next_move_status()]))
        elif argv[0] == "next-profile-write" and len(argv) == 2:
            next_moves.add_profile_next_move(next_moves.decode_profile_next_move(argv[1]))
        elif argv[0] == "next-profile-cancel" and len(argv) in (3, 4):
            host = argv[3] if len(argv) == 4 else role_map.ROLE_MAP_HOST
            next_moves.cancel_profile_next_move(Path(argv[1]), argv[2], registry_host=host)
        elif argv[0] == "next-profile-admit" and len(argv) == 3:
            next_moves.admit_remote_profile_next_move(argv[1], argv[2])
        else:
            raise next_moves.NextMoveError("Select one queued profile move.")
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 1
    except OSError as error:
        print(str(error), file=sys.stderr)
        return 255
    return 0


def _run_one_queued_profile(argv: list[str]) -> int:
    from scripts.production import staff

    if len(argv) != 2:
        return 2
    entry = None
    try:
        host = next_moves.profile_registry_host()
        entry = next_moves.find_profile_next_move(
            (candidate for candidate in next_moves.read_profile_next_moves() if candidate.registry_host == host), argv[1])
        if entry is None:
            return 1
        if argv[0] == "next-profile-run":
            result = _run_profile_with_registry(entry)
            print(result.stdout, end="")
            print(result.stderr, end="", file=sys.stderr)
            return result.returncode
        return 0 if _apply_queued_profile_move(entry) else 1
    except (AccountNoteReadFailed, staff.StaffSlotBusy) as error:
        print(str(error), file=sys.stderr)
        return 1
    except (ValueError, staff.StaffRefused) as error:
        print(str(error), file=sys.stderr)
        if entry is not None and not entry.started and moves.profile_submission_for_request(entry.controller_request) is None:
            return 3
        return 1
    except OSError as error:
        print(str(error), file=sys.stderr)
        return 1


def _member_move_claim(argv: list[str]) -> int:
    from scripts.production import staff

    if not role_map.is_role_map_host():
        return 2
    match argv[1:]:
        case ["finish", member, operation, generation] if generation.isdecimal() and moves.move_member(member) is not None:
            if moves.finish_authority_member_move(staff.StaffId(member), operation, int(generation)):
                print("finished")
            return 0
        case ["read", member, operation] if moves.move_member(member) is not None:
            claim = moves.read_authority_group_claim(staff.StaffId(member), operation)
            if claim is not None:
                print(json.dumps({**asdict(claim.admission), "generation": claim.generation, "revision": claim.revision}))
            return 0
        case ["recover", member, identity] if moves.move_member(member) is not None:
            print(json.dumps(_recovery_move_fields(staff.StaffId(member), identity)))
            return 0
        case _:
            print("accounts: invalid member move claim request", file=sys.stderr)
            return 2


def _expire_test_group_pins(argv: list[str]) -> int:
    from scripts.production import staff

    match argv[1:]:
        case ["units" | "showrunners" | "producers" as group, selection_id, *members]:
            record_failure = members[:1] == ["--record-failure"]
            if record_failure:
                members = members[1:]
            arguments = members
            mode = moves.TestPinExpiryMode.CURRENT
            if members[:1] == ["--stale"]:
                mode = moves.TestPinExpiryMode.STALE
                members = members[1:]
            try:
                before, members = _pin_expiry_arguments(members)
                moves.expire_test_group_pins(group, selection_id,
                    tuple(staff.StaffId(member) for member in members if moves.development_move_member(member)),
                    mode=mode, before=before)
                _test_pin_cleanup_log(selection_id).unlink(missing_ok=True)
            except (OSError, ValueError, RecursionError, subprocess.SubprocessError) as error:
                message = (_test_pin_cleanup_failure(selection_id, [*argv[:3], *arguments], error) if record_failure
                           else f"Test pin cleanup pending: {error}")
                print(message, file=sys.stderr)
                return 1
            if mode is moves.TestPinExpiryMode.STALE:
                print("Test pin cleanup complete.")
            return 0
        case _:
            return 2


def _test_account_route_command(options: CommandLine) -> int:
    try:
        change = role_map.TestAccountRouteChange(options.test_claude, options.test_codex)
    except ValueError as error:
        raise AccountsError(str(error)) from error
    if options.test_route_action == "preview":
        if not role_map.is_role_map_host():
            try:
                output = role_map.ssh_role_map(("test-accounts", "preview", change.claude, change.codex), record_timeout=False)
            except (OSError, subprocess.SubprocessError) as error:
                raise AccountsError(str(error)) from error
            print(output, end="")
            return 0
        routes = role_map.preview_test_account_route(change)
        current = routes.test
        if isinstance(current, role_map.MalformedTestAccounts):
            print("Test accounts before change · invalid test account route")
        else:
            print(f"Test accounts before change · Claude {current.claude or 'unset'} · Codex {current.codex or 'unset'}")
        print(f"Proposed test accounts · Claude {change.claude} · Codex {change.codex}")
    else:
        write_role_map(change)
        print(f"Saved test accounts · Claude {change.claude} · Codex {change.codex}")
    return 0


@role_map.role_map_command
def main(argv: list[str], *, account_config: conf.ConfigRead | ReadCurrentAccountSettings = CURRENT_ACCOUNT_SETTINGS,
         move_initiator: moves.MoveInitiator = moves.MoveInitiator.HAND) -> int:
    if argv[:1] in (["next-profile-read"], ["next-profile-write"], ["next-profile-cancel"], ["next-profile-admit"]):
        return _profile_queue_command(argv)
    if argv[:1] == ["run-queued-profiles"]:
        for line in _run_due_profile_moves(tuple(argv[1:])):
            print(line)
        return 0
    if argv[:1] in (["run-queued-profile"], ["next-profile-run"]):
        return _run_one_queued_profile(argv)
    if argv[:1] == ["expire-test-group-pins"]:
        return _expire_test_group_pins(argv)
    if argv and argv[0] in {"member-pin-read", "member-pin-write", "member-pins-current", "member-move-claim"}:
        try:
            return _member_move_claim(argv) if argv[0] == "member-move-claim" else _member_pin_command(argv)
        except (OSError, ValueError) as error:
            print(f"accounts: {' '.join(str(error).splitlines())}", file=sys.stderr)
            return 2
    if argv[:1] == ["exec-prepared-worker"]:
        from scripts.production import staff

        match argv[1:]:
            case [role, ("worker" | "test_worker") as kind, program, "--bg", *arguments] if not role or role in staff.WORKER_ROLES:
                worker_role = staff.KnownWorkerRole(role) if role in staff.WORKER_ROLES else staff.WorkerRoleUnknown()
                try:
                    return _exec_program("claude", _launch_program("claude", os.environ, override=program),
                                         ["--bg", *arguments], dict(os.environ), source=BackgroundClaudeWorker(worker_role, kind))
                except (OSError, ValueError) as error:
                    print(" ".join(str(error).splitlines()), file=sys.stderr)
            case _:
                print("accounts: exec-prepared-worker requires the role, worker kind, program and --bg", file=sys.stderr)
        return 2
    if argv[:1] == ["exec-prepared"]:
        match argv[1:]:
            case ["claude" | "codex" as tool, program, *arguments]:
                try:
                    return exec_prepared_agent(tool, _launch_program(tool, os.environ, override=program),
                                               arguments, dict(os.environ))
                except (OSError, ValueError) as error:
                    print(" ".join(str(error).splitlines()), file=sys.stderr)
                    return 2
            case _:
                print("accounts: exec-prepared requires the agent family and program", file=sys.stderr)
                return 2
    account_config = read_account_settings(account_config)
    parser, next_remove_parser = _parser()
    options = cast(CommandLine, parser.parse_args(argv))
    if options.as_json and options.detail:
        parser.error("--json and --detail cannot be used together")
    if hasattr(options, "label"):
        options.label = note_file.canonical_label(options.label)
    try:
        if options.action == "trust":
            return trust_accounts()
        if options.action == "migrate-accounts-state":
            try:
                state = worker_names.migrate_accounts_state()
            except OSError as error:
                raise AccountsError(f"accounts: cannot migrate account state: {error}") from error
            print(state.file)
            return 0
        if options.action in ("next-read", "next-write"):
            if not role_map.is_role_map_host():
                raise AccountsError("accounts: account moves belong on natedev")
            if options.action == "next-read":
                print(next_moves.read_next_move_log_text(), end="")
            else:
                entries = next_moves.decode_next_moves(options.entries)
                if len(entries) != 1:
                    raise AccountsError("accounts: next-write requires one entry")
                entry = entries[0]
                if options.replace_first:
                    if isinstance(entry, next_moves.ClaudeGroupMove):
                        _ = claude_account_dir(entry.to)
                        entry = next_moves.set_first_next_move(entry.group, entry.at_percent, entry.to,
                                                               measure=entry.measure, at_reset=entry.at_reset)
                    else:
                        validate_next_move_target(entry)
                        entry = next_moves.set_first_next_move("workers", entry.at_percent, next_moves.target_label(entry))
                else:
                    validate_next_move_target(entry)
                    next_moves.insert_next_move(entry, options.insertion)
                print(next_moves.encode_next_moves((entry,)))
            return 0
        if options.action == "next":
            if options.next_action == "add":
                if role_map.is_role_map_host():
                    candidate = next_moves.new_next_move(options.group, options.percent, options.label, options.hold_mode,
                                                        fallback_targets=tuple(options.fallback_targets), measure=options.measure)
                    validate_next_move_target(candidate)
                _ = next_moves.add_next_move(options.group, options.percent, options.label,
                                             options.hold_mode, fallback_targets=tuple(options.fallback_targets),
                                             insertion=options.insertion, measure=options.measure)
                print(next_moves.list_next_moves(include_set_aside=False) if role_map.is_role_map_host()
                      else f"added {options.group} account move")
            elif options.next_action == "remove":
                group = options.next_remove_group
                key = options.next_remove_key
                if group == "profile-moves":
                    if not re.fullmatch(r"[0-9a-f]{64}", key):
                        next_remove_parser.error("use a profile row key from next list")
                    next_moves.remove_set_aside_profile(key)
                else:
                    try:
                        position = next_moves.GroupPosition(int(key))
                    except ValueError:
                        next_remove_parser.error("position must be a positive integer")
                    next_moves.remove_next_move(group, position)
                    key = str(position.value)
                print(f"removed {group} {key}")
            elif options.next_action == "move":
                next_moves.move_next_move(options.group, options.next_position, options.next_destination)
                print(f"moved {options.group} {options.next_position.value} to {options.next_destination.value}")
            elif options.next_action == "hold":
                expected: next_moves.ExpectedNextMove | next_moves.UncheckedNextMove = next_moves.UncheckedNextMove()
                if options.next_expect:
                    try:
                        percent = float(options.next_expect[0])
                    except ValueError as error:
                        raise next_moves.NextMoveError("next: expected percent must be from 0 to 100") from error
                    if not math.isfinite(percent) or not 0 <= percent <= 100:
                        raise next_moves.NextMoveError("next: expected percent must be from 0 to 100")
                    expected = next_moves.ExpectedNextMove(percent, options.next_expect[1])
                print(next_moves.update_next_move_hold(options.group, options.next_position, options.hold_mode, expected))
            else:
                print(next_moves.list_next_moves())
            return 0
        if options.action in _GROUP_MOVE_COMMANDS:
            return _group_move_command(options, account_config)
        if options.action in ("role-swap-plan", "role-swap-hold", "role-swap-select"):
            return _accept_role_swap(options)
        if options.action == "test-accounts":
            return _test_account_route_command(options)
        if options.action in ("role-map-read", "role-map-write"):
            if not role_map.is_role_map_host():
                raise AccountsError(f"accounts: role map belongs on {role_map.ROLE_MAP_HOST}")
            if options.action == "role-map-read":
                print(role_map.encode_role_map(replace(read_role_map(), upcoming_moves=_upcoming_move_lines())))
            else:
                change = role_map.decode_role_map_change(options.change)
                if isinstance(change, RoleMapChange) and change.role in CLAUDE_GROUPS:
                    # A move by hand from the other machine waits there while the quota check holds the group here.
                    forwarded = moves.ForwardedHandMove(change.move_id) if change.cause == "by hand" else None
                    try:
                        with claim_group_selection(change.role, wait=forwarded):
                            if options.check_move_capacity or options.reuse_move_selection is not None:
                                refusal = stored_hand_move_capacity_refusal(
                                    change.role, change.label, claude_account_dir(change.label))
                                if refusal is not None:
                                    print(refusal.reason)
                                    return 0
                            if options.reuse_move_selection is not None:
                                transition = _reusable_group_transition(change.role, change.label)
                                if transition is None or transition.move_id != options.reuse_move_selection:
                                    print(f"The selected account for the {change.role} changed. Try the move again.")
                                return 0
                            write_role_map(change)
                    except moves.QuotaCheckHolds:
                        raise GroupHeldByQuotaCheck() from None
                else:
                    write_role_map(change)
            return 0
        if options.detail and options.action != "status":
            raise AccountsError("--detail goes only with no action")
        if options.action == "mcp-repair":
            try:
                mcp_repair(options.label, options.server)
            except (OSError, ValueError) as error:
                raise AccountsError(f"accounts: MCP repair failed: {error}") from error
            return 0
        if options.action == "mcp-projects":
            for path in mcp_projects(options.label, options.server, options.direction):
                print(path)
            return 0
        if options.action == "placement":
            try:
                print(placement_report(account_config=account_config))
            except registry_rows.ObsoleteRoleSection as error:
                raise AccountsError(str(error)) from error
            return 0
        if options.action == "exec":
            if options.bare:
                if options.probe:
                    raise AccountsError("accounts: --bare cannot be used with --probe")
                if options.label == "claude" or options.label == "codex":
                    return _exec_bare(options.label, argv[argv.index(options.label) + 1:]) or 0
                raise AccountsError("accounts: --bare requires claude or codex without an account label")
            return exec_account(options.label, options.claude_args, probe=options.probe, account_config=account_config) or 0
        if options.action == "console-group-move":
            group, label = options.group, options.label
            with (options.move_log.open("a", encoding="utf-8") as output,
                  redirect_stdout(output), redirect_stderr(output)):
                return main(["move", group, label], account_config=account_config,
                            move_initiator=moves.MoveInitiator.CONSOLE)
        if options.action == "console-move-worker":
            with (options.move_log.open("a", encoding="utf-8") as output,
                  redirect_stdout(output), redirect_stderr(output)):
                return _retry_worker_move(options, account_config)
        if options.action == "move":
            if options.session == "workers":
                if not options.label or options.source or options.target:
                    raise AccountsError("move workers requires <claudeN|codexN>")
                # A detached --follow-role run carries the cause and the user flag of the swap that started it.
                moved = move_workers(options.label, dry_run=options.dry_run, why=options.why,
                                     follow_role=options.follow_role, cause=options.cause or "by hand",
                                     user_command=options.user_command or not options.follow_role,
                                     account_config=account_config)
            elif options.session in CLAUDE_GROUPS:
                # Only the workers branch reads the hidden --cause and --user-command.
                if not options.label or options.source or options.target or options.cause or options.user_command:
                    raise AccountsError(f"move {'|'.join(CLAUDE_GROUPS)} requires <claudeN>")
                other = moves.claude_move_group(options.label)
                if other is not None and other != options.session:
                    return _swap_roles(options.session, other, dry_run=options.dry_run, why=options.why,
                                       account_config=account_config, initiator=move_initiator)
                moved = move_group(options.session, options.label, dry_run=options.dry_run, why=options.why,
                                   alerts=options.alerts, account_config=account_config, initiator=move_initiator)
            else:
                if not options.label or options.source or options.target or options.cause or options.user_command:
                    raise AccountsError("move requires <session-id|name> <account>")
                moved = move(options.session, options.label, dry_run=options.dry_run, why=options.why, alerts=options.alerts, account_config=account_config)
            if isinstance(moved, MoveRefused):
                print(moved.reason, file=sys.stderr)
                return 1
            if isinstance(moved, (GroupMoveDryRun, MoveDryRun)):
                print("\n".join(moved.lines))
                return 0
            _ = sys.stdout.write(moved.stdout)
            _ = sys.stderr.write(moved.stderr)
            return moved.returncode
        if options.action == "setup":
            problems = setup(options.label)
            for problem in problems:
                print(problem, file=sys.stderr)
            if _label_is(options.label, "codex"):
                home = codex_setup_home(options.label)
                if not problems and home.is_dir() and not home.is_symlink():
                    print(_codex_login_command(home))
                    print("Keep CODEX_HOME on that command: codex login without it signs ~/.codex out and in; workers always use their mapped account.")
                return 1 if problems else 0
            destination = account_dir(options.label)
            print(_claude_login_command(destination))
            print("/login")
            return 1 if problems else 0
        if options.action == "check":
            problems = check(options.label)
            for problem in problems:
                print(problem)
            return 1 if problems else 0
        if options.action == "status":
            source: UsageSource = StoredUsageOnly() if options.stored else RefreshStaleUsage()
            diagnostics = StatusDiagnostics()
            diagnostic_scope = _status_diagnostics.set(diagnostics)
            tty = sys.stderr.isatty()
            held = DiagnosticStream(sys.stderr)
            try:
                with redirect_stderr(held):
                    rendered = (render_status_json(read_status(source=source, detail=options.detail, account_config=account_config), account_config=account_config)
                                if options.as_json else status_report(source=source, detail=options.detail, account_config=account_config))
                print(rendered)
            except BaseException as error:
                diagnostics.retain_raw(held.getvalue(), delivered=tty)
                final_error = (render_status_problem(status_check_problem(str(error), "accounts",
                    setup="check the account folders and role map", login="check the selected account"))
                    if isinstance(error, (AccountsError, next_moves.NextMoveError, role_map.RoleMapUnavailable,
                                          role_map.RoleMapWriteRefused)) else "")
                diagnostics.replay(final_error=final_error)
                raise
            finally:
                _status_diagnostics.reset(diagnostic_scope)
            if not tty:
                _ = sys.stderr.write(held.getvalue())
            return 0
        if options.action == "role":
            selected = role_account(options.role)
            print(selected.label)
            return 0
        if options.action == "env":
            print(launch_prefix(options.role))
            return 0
        if options.action == "set-role":
            set_role(options.role, options.label)
            return 0
        if options.action == "swap":
            result = swap(options.role, options.label, dry_run=options.dry_run, user_command=True)
            if isinstance(result, (WorkersSwapDryRun, WorkersSwapStarted)):
                print("\n".join(result.lines))
                return result.returncode if isinstance(result, WorkersSwapStarted) else 0
            if isinstance(result, SwapDryRun):
                print(shlex.join(result.role_command))
                print(shlex.join(result.down_command))
                return 0
            _ = sys.stdout.write(result.stdout)
            _ = sys.stderr.write(result.stderr)
            if result.stdout and not result.stdout.endswith("\n"):
                print()
            if isinstance(result, SwapRolledBack):
                print(f"unit account unchanged: still {result.old_label}")
                return result.returncode
            print(f"units come back on {result.target_label} when {result.old_label} is down")
            return 0
        if options.action == "burn":
            since = _iso_time(options.since, "--since")
            until = _iso_time(options.until, "--until") if options.until else datetime.now(timezone.utc)
            results = burn(since, until)
            for result in results:
                roles = f" ({', '.join(result.roles)})" if result.roles else ""
                print(
                    f"{result.label}{roles}: {result.points_per_day:g} points/day "
                    + f"({result.points:g} points over {result.observed_days:g} observed days)"
                )
            if not results:
                print("No paired quota readings in this window.")
            return 0
        raise AccountsError(f"accounts: unknown action {options.action}")
    except LaunchShellError as error:
        print(error, file=sys.stderr)
        return 1
    except (AccountsError, next_moves.NextMoveError, role_map.RoleMapUnavailable, role_map.RoleMapWriteRefused) as error:
        if options.action == "status":
            problem = status_check_problem(str(error), "accounts", setup="check the account folders and role map", login="check the selected account")
            print(render_status_problem(problem), file=sys.stderr)
        else:
            print(error, file=sys.stderr)
        return 2 if options.action == "exec" else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["launch-warning-report"]:
        path, = sys.argv[2:]
        raise SystemExit(_deliver_launch_warnings(Path(path)))
    raise SystemExit(main(sys.argv[1:]))
