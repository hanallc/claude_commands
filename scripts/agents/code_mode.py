"""Select the Claude resume mode and prepare the account for Code Mode."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Literal, cast, get_args

from scripts.production.development_roles import base_kind
from scripts.herdr.pane_launch import CODE_MODE_ENV as CODE_MODE_ENV
from scripts.lib import atomic_file, file_lock, models_registry
from scripts.lib.transcripts import config_dirs, transcript_lines_from_end, transcript_paths
from scripts.production import staff

SECTION = "code_mode"
StartRole = Literal["unit", "showrunner"]
START_ROLES: tuple[StartRole, ...] = get_args(StartRole)
# Only a line with one of these marks can show the mode of a conversation.
_MODE_MARKS = (b'"repl-mode"', b'"tool_use"')
START_SCREEN_KEYS = ("codeModeCaveatsAcceptedV1", "codeModeAutoModeCaveatAcceptedV1")


@dataclass(frozen=True)
class TranscriptUnavailable:
    """Claude's transcript cannot supply the resume mode."""

    reason: str


def _object(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def transcript_mode(path: Path) -> staff.CodeMode | staff.NoCodeMode | TranscriptUnavailable:
    """Read the last mode entry or use Claude's last tool. Start at the end, because the last entry decides.

    A conversation that left Code Mode keeps replMode true and adds left. Claude never puts it back in Code Mode."""
    last_tool = ""
    try:
        for line in transcript_lines_from_end(path):
            if not any(mark in line for mark in _MODE_MARKS):
                continue
            try:
                entry = _object(cast(object, json.loads(line)))
            except (ValueError, RecursionError):
                continue
            if entry.get("type") == "repl-mode" and isinstance(enabled := entry.get("replMode"), bool):
                return staff.CodeMode() if enabled and entry.get("left") is not True else staff.NoCodeMode()
            if not last_tool and entry.get("type") == "assistant":
                content = _object(entry.get("message")).get("content")
                if isinstance(content, list):
                    for item in cast(list[object], content):
                        tool = _object(item)
                        if tool.get("type") == "tool_use":
                            last_tool = str(tool.get("name", ""))
    except (OSError, subprocess.SubprocessError) as error:
        return TranscriptUnavailable(str(error))
    return staff.CodeMode() if last_tool == "REPL" else staff.NoCodeMode()


def _left_code_mode(path: Path) -> bool:
    """Only the last mode entry tells that Claude keeps this conversation on the ordinary tools."""
    for line in transcript_lines_from_end(path):
        if _MODE_MARKS[0] not in line:
            continue
        try:
            entry = _object(cast(object, json.loads(line)))
        except (ValueError, RecursionError):
            continue
        if entry.get("type") == "repl-mode":
            return entry.get("left") is True
    return False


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


def role_mode(row: staff.StaffRow) -> staff.CodeMode | staff.NoCodeMode:
    """Give the mode that a unit or a showrunner must have. A marked row has Code Mode when its role does not."""
    if isinstance(row.code_mode, staff.CodeMode):
        return row.code_mode
    role = base_kind(row.kind)
    if role not in START_ROLES:
        return staff.NoCodeMode()
    return role_setting(role, models_registry.optional_launch_snapshot())


def switch_for(row: staff.StaffRow, home: staff.SessionHome | staff.HomeUnknown
               ) -> CodeModeSwitch | ResumeConversation:
    """Convert a Claude director that must have Code Mode and has an ordinary conversation."""
    if (base_kind(row.kind) not in START_ROLES or models_registry.member_family(row) == "codex"
            or isinstance(role_mode(row), staff.NoCodeMode)):
        return ResumeConversation.CURRENT
    session = str(row.current_session)
    try:
        path = _saved_transcript(session, (home.path,) if isinstance(home, staff.SessionHome) else ())
    except OSError as error:
        return _keep_conversation(session, str(error))
    if path is None:
        return _keep_conversation(session, "no transcript")
    mode = transcript_mode(path)
    if isinstance(mode, TranscriptUnavailable):
        return _keep_conversation(session, f"{path}: {mode.reason}")
    return CodeModeSwitch(path) if isinstance(mode, staff.NoCodeMode) else ResumeConversation.CURRENT


def _keep_conversation(session: str, reason: str) -> ResumeConversation:
    """An unreadable transcript never stops a start."""
    print(f"anomaly: {session}: Code Mode transcript: {' '.join(reason.splitlines())}", file=sys.stderr)
    return ResumeConversation.CURRENT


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


def start_mode(role: StartRole, configuration: models_registry.LaunchModelConfiguration
               ) -> staff.CodeMode | staff.NoCodeMode:
    """Read the mode for a new Claude session of this role."""
    values = {row.key: row.value for row in configuration.rows if row.section == SECTION and row.key}
    for key, value in values.items():
        if key not in START_ROLES:
            raise ValueError(f"{configuration.path}: [{SECTION}] {key}: use {' or '.join(START_ROLES)}")
        if value not in ("true", "false"):
            raise ValueError(f"{configuration.path}: [{SECTION}] {key}: use true or false, not {value!r}")
    return role_setting(role, configuration)


def role_setting(role: str, configuration: models_registry.LaunchModelConfiguration) -> staff.CodeMode | staff.NoCodeMode:
    """Code Mode is the default. Only `false` turns it off."""
    off = any(row.section == SECTION and row.key == role and row.value == "false" for row in configuration.rows)
    return staff.NoCodeMode() if off else staff.CodeMode()


def live_mode(row: staff.StaffRow | None, environment: Mapping[str, str]) -> staff.CodeMode | staff.NoCodeMode:
    """Use the staff setting or the launch environment of a live session, with no transcript read."""
    if row is not None and isinstance(row.code_mode, staff.CodeMode):
        return row.code_mode
    return staff.CodeMode() if environment.get(CODE_MODE_ENV) == "1" else staff.NoCodeMode()


def observed_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """Save the mode of a live Claude process. A process without the variable runs without Code Mode."""
    return {CODE_MODE_ENV: "0", **environment}


def resume_mode(row: staff.StaffRow | None, session: str, saved: Mapping[str, str], *homes: Path
                ) -> staff.CodeMode | staff.NoCodeMode:
    """Give the mode of this conversation: the staff mark, the saved environment, or the transcript.

    A resume never changes the mode of a conversation. switch_for() finds a conversation that must change.
    A conversation that left Code Mode starts without it, so the environment of its process gives its real mode."""
    known = (row is not None and isinstance(row.code_mode, staff.CodeMode)) or CODE_MODE_ENV in saved
    mode = live_mode(row, saved)
    if known and isinstance(mode, staff.NoCodeMode):
        return mode
    staff_home = (row.home.path,) if row is not None and isinstance(row.home, staff.SessionHome) else ()
    try:
        path = _saved_transcript(session, (*staff_home, *homes))
        if path is not None and known:
            return staff.NoCodeMode() if _left_code_mode(path) else mode
        if path is not None:
            found = transcript_mode(path)
            if not isinstance(found, TranscriptUnavailable):
                return found
            print(f"anomaly: {session}: Code Mode transcript {path}: {' '.join(found.reason.splitlines())}",
                  file=sys.stderr)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"anomaly: {session}: Code Mode transcript: {' '.join(str(error).splitlines())}", file=sys.stderr)
    return mode


def launch_environment(mode: staff.CodeMode | staff.NoCodeMode, environment: Mapping[str, str]) -> dict[str, str]:
    """Apply the selected mode to the launch environment."""
    selected = dict(environment)
    if isinstance(mode, staff.CodeMode):
        selected[CODE_MODE_ENV] = "1"
    else:
        _ = selected.pop(CODE_MODE_ENV, None)
    return selected


def launch_form(mode: staff.CodeMode | staff.NoCodeMode, name: str, *, remote_control: bool) -> list[str]:
    """Build Claude's name and Remote Control arguments. Code Mode always has Remote Control."""
    arguments = ["-n", name] if name else []
    if isinstance(mode, staff.CodeMode) or remote_control:
        arguments.extend(("--remote-control", name) if name else ("--remote-control",))
    return arguments


def _invalid_constant(value: str) -> object:
    raise ValueError(f"invalid JSON value {value}")


def _settings(path: Path) -> dict[str, object]:
    value = cast(object, json.loads(path.read_text(encoding="utf-8"), parse_constant=_invalid_constant))
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return cast(dict[str, object], value)


def ensure_start_screen_keys(path: Path) -> None:
    """Set both keys under Claude's lock and keep the other settings."""
    try:
        settings = _settings(path)
        if all(settings.get(key) is True for key in START_SCREEN_KEYS):
            return
        with file_lock.claude_config_lock(path):
            settings = _settings(path)
            if all(settings.get(key) is True for key in START_SCREEN_KEYS):
                return
            settings.update(dict.fromkeys(START_SCREEN_KEYS, True))
            atomic_file.write_locked_atomic(path, json.dumps(settings, indent=2, allow_nan=False) + "\n", mode=0o600)
    except (OSError, ValueError, RecursionError) as error:
        detail = " ".join(str(error).splitlines())
        raise OSError(f"{path.parent}: cannot prepare Code Mode: {detail}") from error


def launch_settings_file(environment: Mapping[str, str]) -> Path:
    """Find the settings file Claude reads for this launch."""
    from scripts.whoami import agent_accounts

    if configured := environment.get("CLAUDE_CONFIG_DIR"):
        return agent_accounts.ClaudeConfigHome(Path(configured), agent_accounts.ClaudeConfigLayout.EXPLICIT).settings_file()
    home = Path(environment.get("HOME") or Path.home())
    return agent_accounts.ClaudeConfigHome(home / ".claude", agent_accounts.ClaudeConfigLayout.IMPLICIT).settings_file()


def ensure_launch(environment: Mapping[str, str]) -> None:
    """Prepare the selected account before a Code Mode launch."""
    if environment.get(CODE_MODE_ENV) == "1":
        ensure_start_screen_keys(launch_settings_file(environment))
