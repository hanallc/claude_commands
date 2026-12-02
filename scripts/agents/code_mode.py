"""Select the Claude resume mode and prepare the account for Code Mode."""
from __future__ import annotations

import json
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from scripts.herdr.pane_launch import CODE_MODE_ENV as CODE_MODE_ENV
from scripts.lib import atomic_file, file_lock
from scripts.lib.transcripts import config_dirs, transcript_lines, transcript_paths
from scripts.production import staff

START_SCREEN_KEYS = ("codeModeCaveatsAcceptedV1", "codeModeAutoModeCaveatAcceptedV1")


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


def resume_mode(row: staff.StaffRow | None, session: str, saved: Mapping[str, str], *homes: Path
                ) -> staff.CodeMode | staff.NoCodeMode:
    """Use the staff setting, the saved environment, or the transcript."""
    if row is not None and isinstance(row.code_mode, staff.CodeMode):
        return row.code_mode
    if CODE_MODE_ENV in saved:
        return staff.CodeMode() if saved[CODE_MODE_ENV] == "1" else staff.NoCodeMode()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", session):
        return staff.NoCodeMode()
    staff_home = (row.home.path,) if row is not None and isinstance(row.home, staff.SessionHome) else ()
    try:
        for home in dict.fromkeys((*staff_home, *homes, *config_dirs())):
            paths = transcript_paths(home / "projects", f"*/{session}.jsonl")
            if paths:
                path = max(paths, key=lambda candidate: candidate.stat().st_mtime_ns)
                mode = transcript_mode(path)
                if not isinstance(mode, TranscriptUnavailable):
                    return mode
                print(f"anomaly: {session}: Code Mode transcript {path}: {' '.join(mode.reason.splitlines())}",
                      file=sys.stderr)
                return staff.NoCodeMode()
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


def launch_form(mode: staff.CodeMode | staff.NoCodeMode, name: str, *, remote_control: bool) -> list[str]:
    """Build Claude's name and Remote Control arguments."""
    arguments = ["-n", name] if name else []
    if isinstance(mode, staff.NoCodeMode) and remote_control:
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
