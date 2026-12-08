"""Select the Claude resume mode and prepare the account for Code Mode."""
from __future__ import annotations

import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast

from scripts.herdr.pane_launch import CODE_MODE_ENV as CODE_MODE_ENV
from scripts.lib import atomic_file, file_lock
from scripts.lib.operation_environment import PROMPT_DELIVERY_ENV
from scripts.lib.transcripts import config_dirs, transcript_lines, transcript_paths
from scripts.production import development_roles, staff

if TYPE_CHECKING:
    from scripts.herdr import herdr
    from scripts.lib.models_registry import LaunchModelConfiguration

START_SCREEN_KEYS = ("codeModeCaveatsAcceptedV1", "codeModeAutoModeCaveatAcceptedV1")
DEFAULT_MODE = staff.NoCodeMode()


def role_mode(role: str, instance: tuple[str, ...], configuration: LaunchModelConfiguration, *,
              unique_name: bool = False) -> staff.CodeMode | staff.NoCodeMode:
    """Read the Code Mode setting for a Claude director."""
    return _role_mode_setting(role, instance, configuration, unique_name=unique_name) or DEFAULT_MODE


def _role_mode_setting(role: str, instance: tuple[str, ...], configuration: LaunchModelConfiguration, *,
                       unique_name: bool = False) -> staff.CodeMode | staff.NoCodeMode | None:
    if role not in ("unit", "showrunner"):
        return None
    from scripts.lib import models_registry

    setting = models_registry.role_setting(configuration, role, instance, "code_mode", unique_name=unique_name)
    if isinstance(setting, models_registry.RoleSettingAbsent):
        return None
    return staff.CodeMode() if setting.value == "true" else DEFAULT_MODE


def member_mode(row: staff.StaffRow, record: staff.StaffSnapshot, configuration: LaunchModelConfiguration
                ) -> staff.CodeMode | staff.NoCodeMode:
    """Read the setting for a staff row at its role address."""
    return member_mode_setting(row, record, configuration) or DEFAULT_MODE


def member_mode_setting(row: staff.StaffRow, record: staff.StaffSnapshot, configuration: LaunchModelConfiguration
                        ) -> staff.CodeMode | staff.NoCodeMode | None:
    """Keep an absent setting distinct from an explicit false value."""
    if row.kind == "unit":
        from scripts.lib import models_registry

        parent = record.parent_of(row)
        if parent is None or parent.kind != "showrunner":
            return _role_mode_setting("unit", (), configuration)
        if not development_roles.is_test_role(row.name):
            record = staff.StaffSnapshot((parent, *staff.active(record, "unit")))
        keys = models_registry.member_profile_keys(record, row)
        return _role_mode_setting("unit", (parent.name, row.name), configuration, unique_name=len(keys) == 2)
    return _role_mode_setting(row.kind, (row.name,), configuration)


def unit_mode(name: str, parent: staff.StaffRow, record: staff.StaffSnapshot,
              configuration: LaunchModelConfiguration) -> staff.CodeMode | staff.NoCodeMode:
    """Use the model addresses for an enrolled or prospective unit."""
    reports_to = staff.ReportsTo(parent.id)
    units = staff.active(record, "unit")
    for row in units:
        if row.name == name and row.parent == reports_to:
            return member_mode(row, record, configuration)
    # Include the proposed unit in the address lookup before it has a native ID.
    unassigned = staff.StaffId("")
    proposed = staff.StaffRow(unassigned, "unit", name, reports_to, current_session=unassigned)
    return member_mode(proposed, staff.StaffSnapshot((parent, *units, proposed)), configuration)


@dataclass(frozen=True)
class TranscriptUnavailable:
    """Claude's transcript cannot supply the resume mode."""

    reason: str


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
                return TranscriptUnavailable(f"invalid JSON on line {number}: {error}")
            if entry.get("type") == "repl-mode" and isinstance(enabled := entry.get("replMode"), bool):
                mode = staff.CodeMode() if enabled else staff.NoCodeMode()
            elif entry.get("type") == "assistant":
                content = _object(entry.get("message")).get("content")
                if isinstance(content, list):
                    for item in cast(list[object], content):
                        tool = _object(item)
                        if tool.get("type") == "tool_use":
                            last_tool = str(tool.get("name", ""))
    except OSError as error:
        return TranscriptUnavailable(str(error))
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
class TakeoverLaunch:
    options: list[str]
    directory: Path | None
    unit_opening: Path | None
    caller_options: list[str] | None = None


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

    def saved_launch(self) -> TakeoverLaunch | None:
        """Read the launch details saved for this replacement."""
        path = self.path.with_suffix(".options")
        try:
            fields = _object(cast(object, json.loads(path.read_text(encoding="utf-8"))))
        except FileNotFoundError:
            return None
        if fields.get("session") != self.session:
            return None
        options = fields.get("options")
        caller_options = fields.get("caller_options")
        directory = fields.get("directory")
        unit_opening = fields.get("unit_opening")
        if (not isinstance(options, list) or not all(isinstance(item, str) for item in cast(list[object], options))
                or (caller_options is not None and (not isinstance(caller_options, list)
                    or not all(isinstance(item, str) for item in cast(list[object], caller_options))))
                or (directory is not None and (not isinstance(directory, str) or not Path(directory).is_absolute()))
                or (unit_opening is not None and (not isinstance(unit_opening, str) or not Path(unit_opening).is_absolute()))):
            raise ValueError(f"{path}: invalid takeover launch details")
        return TakeoverLaunch(cast(list[str], options), Path(directory) if directory else None,
                              Path(unit_opening) if unit_opening else None, cast(list[str] | None, caller_options))

    def confirm(self) -> None:
        self.path.unlink(missing_ok=True)
        self.path.with_suffix(".options").unlink(missing_ok=True)


def record_takeover_launch(opening: herdr.OpeningPrompt, row: staff.StaffRow, directory: Path,
                           options: Sequence[str], *, unit_opening: Path | None = None,
                           caller_options: Sequence[str] | None = None) -> herdr.OpeningPrompt:
    """Save launch details before the opening receipt can bind the replacement."""
    from scripts.agents.stop_results import shutdown_state_root

    path = shutdown_state_root() / "code-mode-openings" / f"{row.id}.options"

    def publish(transcript: herdr.SessionTranscript) -> None:
        identity = staff.native_id(transcript.session_id)
        if identity == row.current_session:
            raise ValueError("Claude returned the old conversation ID")
        fields = {"session": identity, "options": list(options), "directory": str(directory.absolute()),
                  "unit_opening": str(unit_opening.resolve()) if unit_opening is not None else None,
                  "caller_options": list(caller_options) if caller_options is not None else None}
        atomic_file.write_text_atomic(path, json.dumps(fields) + "\n", new_file_mode=0o600)
        _ = opening.before_prompt(transcript)

    return replace(opening, before_prompt=publish)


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


def switch_for(row: staff.StaffRow, home: staff.SessionHome | staff.HomeUnknown,
               mode: staff.CodeMode | staff.NoCodeMode, saved: Mapping[str, str] | None = None
               ) -> CodeModeSwitch | ResumeConversation | TranscriptUnavailable:
    """Convert a director in Code Mode with a proved ordinary transcript."""
    if not isinstance(mode, staff.CodeMode) or row.kind not in ("unit", "showrunner"):
        return ResumeConversation.CURRENT
    return session_switch(row.current_session, home, saved=saved)


def session_switch(session: str, home: staff.SessionHome | staff.HomeUnknown, *,
                   saved: Mapping[str, str] | None = None
                   ) -> CodeModeSwitch | ResumeConversation | TranscriptUnavailable:
    """Check if a Code Mode launch must replace the source conversation."""
    if isinstance(saved_mode(saved), staff.CodeMode):
        return ResumeConversation.CURRENT
    try:
        path = _saved_transcript(session, (home.path,) if isinstance(home, staff.SessionHome) else ())
    except OSError as error:
        return TranscriptUnavailable(str(error))
    if path is None:
        return TranscriptUnavailable(f"no transcript for {session}")
    if saved is not None:
        return CodeModeSwitch(path)
    mode = transcript_mode(path)
    if isinstance(mode, TranscriptUnavailable):
        return TranscriptUnavailable(f"{path}: {mode.reason}")
    return CodeModeSwitch(path) if isinstance(mode, staff.NoCodeMode) else ResumeConversation.CURRENT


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


def saved_mode(saved: Mapping[str, str] | None) -> staff.CodeMode | staff.NoCodeMode | None:
    """Read the Code Mode value from the saved environment."""
    if saved is None:
        return None
    return staff.CodeMode() if saved.get(CODE_MODE_ENV) == "1" else DEFAULT_MODE


def resume_mode(row: staff.StaffRow | None, session: str, saved: Mapping[str, str] | None, *homes: Path,
                inspect_transcript: bool = True) -> staff.CodeMode | staff.NoCodeMode:
    """Read the transcript only when there is no saved launch."""
    mode = saved_mode(saved)
    if mode is not None:
        return mode
    if not inspect_transcript:
        return DEFAULT_MODE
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


def restore_prepared_mode(prepared: herdr.PreparedAgentEnvironment, selected: Mapping[str, str]
                          ) -> herdr.PreparedAgentEnvironment:
    """Apply the selected mode after the shell loads."""
    environment = dict(prepared.env)
    unset = prepared.unset_environment
    for key in (CODE_MODE_ENV, PROMPT_DELIVERY_ENV):
        if key in selected:
            environment[key] = selected[key]
            unset -= {key}
        elif key in environment:
            del environment[key]
            unset |= {key}
    return replace(prepared, env=environment, unset_environment=unset)


def launch_form(mode: staff.CodeMode | staff.NoCodeMode, name: str, *, remote_control: bool) -> list[str]:
    """Build Claude's name and Remote Control arguments."""
    arguments = ["-n", name] if name else []
    if isinstance(mode, staff.NoCodeMode) and remote_control:
        arguments.extend(("--remote-control", name) if name else ("--remote-control",))
    return arguments


def print_command(arguments: Sequence[str]) -> bool:
    """Check whether Claude must print its reply and exit."""
    end = arguments.index("--") if "--" in arguments else len(arguments)
    return any(argument in ("--print", "-p") for argument in arguments[:end])


def continue_command(arguments: Sequence[str]) -> bool:
    """Check whether Claude must continue the current conversation."""
    end = arguments.index("--") if "--" in arguments else len(arguments)
    return any(argument in ("--continue", "-c") for argument in arguments[:end])


def director_arguments(arguments: Sequence[str], name: str, *, resume: str = "") -> list[str]:
    """Use the staff name and remove Claude's Remote Control option."""
    from scripts.lib import claude_flags

    options = {"--remote-control", "-n", "--name"}
    kept = ["-n", name] if name else []
    if resume:
        options.update(claude_flags.RESUME_FLAGS)
        kept[:0] = ["--resume", resume]
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        index += 1
        if argument == "--":
            return [*kept, argument, *arguments[index:]]
        option, equals, _ = argument.partition("=")
        if option in claude_flags.CLAUDE_VALUE_FLAGS:
            end = (index + 1 if not equals and index < len(arguments) and not arguments[index].startswith("-")
                   else index)
            if option not in options:
                kept.extend(arguments[index - 1:end])
            index = end
        elif not resume or option not in {"--continue", "-c"}:
            kept.append(argument)
    return kept


@dataclass(frozen=True)
class DirectorTakeoverStarted:
    """Herdr confirmed the replacement and its opening."""

    session: str
    pane: str


class DirectorCommands(Protocol):
    def resume_owner(self, reference: str, record: staff.StaffSnapshot) -> staff.StaffRow | None: ...

    def director_command(self, row: staff.StaffRow, record: staff.StaffSnapshot, arguments: list[str],
                         environment: dict[str, str], folder: Path
                         ) -> tuple[list[str], dict[str, str]] | DirectorTakeoverStarted: ...


def director_commands() -> DirectorCommands:
    """Load Herdr's director commands for a direct Claude launch."""
    return cast(DirectorCommands, cast(object, import_module("scripts.herdr.herdr_sessions")))


def _invalid_constant(value: str) -> object:
    raise ValueError(f"invalid JSON value {value}")


def _settings(path: Path) -> dict[str, object]:
    value = cast(object, json.loads(path.read_text(encoding="utf-8"), parse_constant=_invalid_constant))
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return cast(dict[str, object], value)


def ensure_start_screen_keys(path: Path, *, wait_for_lock: bool = True) -> None:
    """Set both keys under Claude's lock and keep the other settings."""
    try:
        settings = _settings(path)
        if all(settings.get(key) is True for key in START_SCREEN_KEYS):
            return
        with file_lock.exclusive(path.with_name(path.name + ".lock"), wait=wait_for_lock) as lock:
            if lock is file_lock.LockResult.BUSY:
                return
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


def prepare_move(environment: Mapping[str, str]) -> None:
    """Prepare Code Mode without refusing an account move."""
    try:
        ensure_launch(environment, wait_for_lock=False)
    except OSError as error:
        print(f"anomaly: {error}", file=sys.stderr)


def ensure_launch(environment: Mapping[str, str], *, wait_for_lock: bool = True) -> None:
    """Prepare the selected account before a Code Mode launch."""
    if environment.get(CODE_MODE_ENV) == "1":
        ensure_start_screen_keys(launch_settings_file(environment), wait_for_lock=wait_for_lock)
