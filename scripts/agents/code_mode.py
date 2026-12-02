"""Select the Claude resume mode and prepare the account for Code Mode."""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from importlib import import_module
from pathlib import Path
from typing import Protocol, cast, override

from scripts.lib import atomic_file, file_lock
from scripts.lib.transcripts import config_dirs, transcript_lines, transcript_paths
from scripts.production import staff


CODE_MODE_ENV = "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"
START_SCREEN_KEYS = ("codeModeCaveatsAcceptedV1", "codeModeAutoModeCaveatAcceptedV1")
REMOTE_CONTROL_FLAG = "--remote-control"


@dataclass(frozen=True)
class TranscriptUnavailable:
    """The saved conversation's mode could not be determined."""

    path: Path
    reason: str

    @override
    def __str__(self) -> str:
        return f"{self.path}: {self.reason}"


def _object(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def transcript_mode(path: Path) -> staff.CodeMode | staff.NoCodeMode | TranscriptUnavailable:
    """Read the last mode entry or use Claude's last tool."""
    mode: staff.CodeMode | staff.NoCodeMode | None = None
    last_tool = ""
    try:
        for number, line in enumerate(transcript_lines(path), 1):
            if not line.strip():
                continue
            try:
                entry = _object(cast(object, json.loads(line)))
            except (ValueError, RecursionError) as error:
                return TranscriptUnavailable(path, f"invalid JSON on line {number}: {error}")
            if entry.get("type") == "repl-mode" and isinstance(enabled := entry.get("replMode"), bool):
                mode = staff.CodeMode() if enabled else staff.NoCodeMode()
            elif entry.get("type") == "assistant":
                content = _object(entry.get("message")).get("content")
                if isinstance(content, list):
                    for item in cast(list[object], content):
                        tool = _object(item)
                        if tool.get("type") == "tool_use":
                            last_tool = str(tool.get("name", ""))
    except (OSError, UnicodeError) as error:
        return TranscriptUnavailable(path, str(error))
    if mode is None:
        return staff.CodeMode() if last_tool == "REPL" else staff.NoCodeMode()
    return mode


@dataclass(frozen=True)
class CodeModeSwitch:
    """The ordinary transcript that the new session takes over."""

    transcript: Path


class ResumeConversation(Enum):
    CURRENT = "resume the existing conversation"


@dataclass(frozen=True)
class TakeoverSourcePane:
    """The retained pane publication from before the switch."""

    server: str
    pane: str
    terminal: str
    written_at: str


class NoTakeoverSourcePane(Enum):
    CURRENT = "no proved source pane to retire"


@dataclass(frozen=True)
class PendingDirectorOpening:
    """The new session and its opening prompt until delivery is proved."""

    path: Path
    session: staff.StaffId
    home: Path
    text: str
    since: datetime
    source: staff.StaffId
    source_pane: TakeoverSourcePane | NoTakeoverSourcePane = NoTakeoverSourcePane.CURRENT

    def confirm(self) -> None:
        self.path.unlink(missing_ok=True)


class DirectorOpeningDelivery(Enum):
    COMPLETE = "no takeover prompt is pending"


def _saved_transcript(session: str, homes: Sequence[Path]) -> Path | None:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", session):
        return None
    for home in dict.fromkeys((*homes, *config_dirs())):
        paths = transcript_paths(home / "projects", f"*/{session}.jsonl")
        if paths:
            return max(paths, key=lambda candidate: candidate.stat().st_mtime_ns)
    return None


def switch_for(row: staff.StaffRow, home: staff.SessionHome | staff.HomeUnknown
               ) -> CodeModeSwitch | ResumeConversation | TranscriptUnavailable:
    """Convert only a marked director with a proved ordinary transcript."""
    if not isinstance(row.code_mode, staff.CodeMode) or row.kind not in ("unit", "showrunner"):
        return ResumeConversation.CURRENT
    return switch_for_transcript(row.current_session, home)


def switch_for_transcript(session: str, home: staff.SessionHome | staff.HomeUnknown
                          ) -> CodeModeSwitch | ResumeConversation | TranscriptUnavailable:
    """Find the transcript that a requested Code Mode launch must take over."""
    source = home.path if isinstance(home, staff.SessionHome) else Path.home() / ".claude"
    try:
        path = _saved_transcript(session, (source,))
    except OSError as error:
        return TranscriptUnavailable(source / "projects", str(error))
    if path is None:
        return TranscriptUnavailable(source / "projects", f"no transcript for {session}")
    mode = transcript_mode(path)
    if isinstance(mode, TranscriptUnavailable):
        return mode
    return CodeModeSwitch(path) if isinstance(mode, staff.NoCodeMode) else ResumeConversation.CURRENT


def takeover_line(session: str, switch: CodeModeSwitch, run: staff.OpenRun | staff.NoRun) -> str:
    folder = str(run.path) if isinstance(run, staff.OpenRun) else "none"
    return (f"Take over session {session}. Transcript {switch.transcript}. Run folder {folder}. "
            "Continue as after compaction. Follow ~/.claude/docs/direct/restart_takeover.md.")


def fresh_arguments(arguments: Sequence[str]) -> list[str]:
    """Remove options that select another Claude conversation or name."""
    valued = {"--resume", "-r", "--session-id", "--remote-control", "-n", "--name"}
    kept: list[str] = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--":
            break
        index += 1
        option, equals, _value = argument.partition("=")
        if option in valued:
            if not equals and index < len(arguments) and not arguments[index].startswith("-"):
                index += 1
        elif option not in {"--continue", "-c", "--fork-session"}:
            kept.append(argument)
    return kept


def resume_mode(row: staff.StaffRow | None, session: str, saved: Mapping[str, str], *homes: Path
                ) -> staff.CodeMode | staff.NoCodeMode:
    """Use the staff setting, the saved environment, or the transcript."""
    if row is not None and isinstance(row.code_mode, staff.CodeMode):
        return row.code_mode
    if CODE_MODE_ENV in saved:
        return staff.CodeMode() if saved[CODE_MODE_ENV] == "1" else staff.NoCodeMode()
    staff_home = (row.home.path,) if row is not None and isinstance(row.home, staff.SessionHome) else ()
    try:
        path = _saved_transcript(session, (*staff_home, *homes))
        if path is not None:
            mode = transcript_mode(path)
            if not isinstance(mode, TranscriptUnavailable):
                return mode
            print(f"anomaly: {session}: Code Mode transcript {path}: {' '.join(mode.reason.splitlines())}",
                  file=sys.stderr)
    except OSError as error:
        print(f"anomaly: {session}: Code Mode transcript: {' '.join(str(error).splitlines())}", file=sys.stderr)
    return staff.NoCodeMode()


def launch_environment(mode: staff.CodeMode | staff.NoCodeMode, environment: Mapping[str, str]) -> dict[str, str]:
    """Apply the selected mode to the launch environment."""
    selected = dict(environment)
    if isinstance(mode, staff.CodeMode):
        selected[CODE_MODE_ENV] = "1"
    else:
        _ = selected.pop(CODE_MODE_ENV, None)
    return selected


@dataclass(frozen=True)
class ClaudeLaunchForm:
    arguments: list[str]
    environment: dict[str, str]


def launch_form(mode: staff.CodeMode | staff.NoCodeMode, name: str, *,
                remote_control: bool = True, name_first: bool = True) -> ClaudeLaunchForm:
    """Build the arguments and environment for the selected mode."""
    naming = ["-n", name] if name else []
    environment = launch_environment(mode, {})
    if environment or not remote_control:
        return ClaudeLaunchForm(naming, environment)
    remote = [REMOTE_CONTROL_FLAG, name] if name else [REMOTE_CONTROL_FLAG]
    return ClaudeLaunchForm([*naming, *remote] if name_first else [*remote, *naming], environment)


def _without_options(arguments: Sequence[str], options: frozenset[str]) -> list[str]:
    kept: list[str] = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--":
            kept.extend(arguments[index:])
            break
        index += 1
        option, equals, _value = argument.partition("=")
        if option not in options:
            kept.append(argument)
        elif not equals and index < len(arguments) and not arguments[index].startswith("-"):
            index += 1
    return kept


def without_remote_control(arguments: Sequence[str]) -> list[str]:
    """Remove the Remote Control option and its value."""
    return _without_options(arguments, frozenset({REMOTE_CONTROL_FLAG}))


def apply_resume_form(row: staff.StaffRow, arguments: list[str],
                      environment: Mapping[str, str]) -> tuple[list[str], dict[str, str]]:
    """Use the staff row's mode for a plain resume."""
    selected = launch_environment(row.code_mode, environment)
    if isinstance(row.code_mode, staff.NoCodeMode):
        return arguments, selected
    naming = launch_form(row.code_mode, row.name, remote_control=False).arguments
    kept = _without_options(arguments, frozenset({"-n", "--name", REMOTE_CONTROL_FLAG}))
    return [*naming, *kept], selected


@dataclass(frozen=True)
class ClaudeSettingsFile:
    """The settings file for one local Claude account."""

    label: str
    home: Path
    path: Path


class LocalClaudeAccountInventory(Protocol):
    def claude_settings_files(self) -> list[ClaudeSettingsFile]: ...


class KeyStatus(Enum):
    WRITTEN = "written"
    ALREADY_SET = "already set"
    WOULD_WRITE = "would write"


class CodeModeRefused(OSError):
    """The selected account cannot start Claude in Code Mode."""


def _invalid_constant(value: str) -> object:
    raise ValueError(f"invalid JSON value {value}")


def _settings(path: Path) -> dict[str, object]:
    value = cast(object, json.loads(path.read_text(encoding="utf-8"), parse_constant=_invalid_constant))
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return cast(dict[str, object], value)


def _keys_are_true(settings: Mapping[str, object]) -> bool:
    return all(settings.get(key) is True for key in START_SCREEN_KEYS)


def ensure_start_screen_keys(path: Path, *, dry_run: bool = False) -> KeyStatus:
    """Set both keys under Claude's lock and keep all other settings."""
    try:
        if _keys_are_true(_settings(path)):
            return KeyStatus.ALREADY_SET
        if dry_run:
            return KeyStatus.WOULD_WRITE
        with file_lock.claude_config_lock(path):
            settings = _settings(path)
            if _keys_are_true(settings):
                return KeyStatus.ALREADY_SET
            settings.update(dict.fromkeys(START_SCREEN_KEYS, True))
            atomic_file.write_locked_atomic(path, json.dumps(settings, indent=2, allow_nan=False) + "\n", mode=0o600)
        return KeyStatus.WRITTEN
    except (OSError, ValueError, RecursionError) as error:
        detail = " ".join(str(error).splitlines())
        raise CodeModeRefused(f"{path.parent}: cannot prepare Code Mode: {detail}") from error


def launch_settings_file(environment: Mapping[str, str]) -> Path:
    """Find the settings file that Claude reads for this launch environment."""
    from scripts.whoami import agent_accounts

    if configured := environment.get("CLAUDE_CONFIG_DIR"):
        return agent_accounts.ClaudeConfigHome(Path(configured), agent_accounts.ClaudeConfigLayout.EXPLICIT).settings_file()
    home = Path(environment.get("HOME") or Path.home())
    return agent_accounts.ClaudeConfigHome(home / ".claude", agent_accounts.ClaudeConfigLayout.IMPLICIT).settings_file()


def ensure_launch(environment: Mapping[str, str]) -> None:
    """Prepare the account before a Code Mode process starts."""
    if environment.get(CODE_MODE_ENV) == "1":
        _ = ensure_start_screen_keys(launch_settings_file(environment))


def main(argv: list[str] | None = None) -> int:
    """Prepare the Code Mode keys for each local Claude account."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    keys = commands.add_parser("keys", help="prepare the start screen keys on each local account")
    _ = keys.add_argument("--dry-run", action="store_true", help="report which account files need a write")
    options = parser.parse_args(argv)
    accounts = cast(LocalClaudeAccountInventory, cast(object, import_module("scripts.accounts.accounts")))
    failed = False
    for account in accounts.claude_settings_files():
        label = f"{account.label} {account.path}"
        try:
            status = ensure_start_screen_keys(account.path, dry_run=cast(bool, options.dry_run))
            if status is KeyStatus.WRITTEN and not _keys_are_true(_settings(account.path)):
                raise ValueError("read back did not find both keys true")
        except (OSError, ValueError, RecursionError) as error:
            detail = " ".join(str(error).splitlines())
            print(f"{label}: refused: {detail}")
            failed = True
            continue
        print(f"{label}: {status.value}")
        if status is KeyStatus.WRITTEN:
            print("read back: both keys true")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
