#!/usr/bin/env python3
"""Direct showrunner stop and move commands through agents.

Refuse manual pane exits, process kills, and Claude resumes with a configuration directory.
A broken hook does not block a call.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import re
import shlex
import sys
from pathlib import Path

from typing import TypedDict, cast

SKILL = "Use /agents move to move a session. Use /agents stop to stop it. "
EXIT_REFUSAL = SKILL + "Sending /exit into another session's pane stops it in the middle of its turn."
KILL_REFUSAL = SKILL + "Killing a Claude process ends its turn and leaves no record to bring it back."
RESUME_REFUSAL = SKILL + "A hand-launched claude --resume with CLAUDE_CONFIG_DIR is never checked for its account."
SEGMENT_BREAK = re.compile(r"&&|\|\||[;|&\n]")
KILLERS = frozenset({"kill", "pkill", "killall"})
RESUME_FLAGS = frozenset({"--resume", "-r", "--continue", "-c"})
PROC = Path("/proc")


class HookPayload(TypedDict):
    session_id: str
    tool_name: str
    tool_input: dict[str, object]


class HookDecision(TypedDict):
    hookEventName: str
    permissionDecision: str
    permissionDecisionReason: str


class HookResponse(TypedDict):
    hookSpecificOutput: HookDecision


def _words(segment: str) -> list[str]:
    try:
        return shlex.split(segment, comments=True)
    except ValueError:
        return segment.split()


def _command_words(words: list[str]) -> list[str]:
    """The words from the program on, past leading `VAR=value`, `env`, `sudo` and `exec`."""
    index = 0
    while index < len(words) and (re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[index])
                                  or words[index] in {"env", "sudo", "exec", "command", "nohup"}):
        index += 1
    return words[index:]


def _is_claude(pid: int, proc: Path) -> bool:
    try:
        if (proc / str(pid) / "comm").read_text(encoding="utf-8").strip() == "claude":
            return True
        argv = (proc / str(pid) / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    return bool(argv) and Path(argv[0].decode(errors="replace")).name == "claude"


def _kills_claude(words: list[str], segment: str, proc: Path) -> bool:
    if not words or Path(words[0]).name not in KILLERS:
        return False
    if "claude" in segment:
        return True
    pids = (word.lstrip("-") for word in words[1:])
    return any(_is_claude(int(pid), proc) for pid in pids if pid.isdigit())


def refusal(command: str, proc: Path | None = None) -> str:
    """The reason a showrunner's Bash command is refused, or empty when it passes."""
    proc = proc or PROC
    setting_dir = "CLAUDE_CONFIG_DIR=" in command
    for segment in SEGMENT_BREAK.split(command):
        everything = _words(segment)
        words = _command_words(everything)
        if not words:
            continue
        program = Path(words[0]).name
        if program in {"tmux", "herdr"} and any(word.strip().startswith("/exit") for word in words[1:]):
            return EXIT_REFUSAL
        if _kills_claude(words, segment, proc):
            return KILL_REFUSAL
        if program == "claude" and setting_dir and RESUME_FLAGS.intersection(words[1:]):
            return RESUME_REFUSAL
    return ""


def decide(raw: str, state_dir: Path | None = None, proc: Path | None = None) -> str:
    payload = cast(HookPayload, json.loads(raw))
    if payload.get("tool_name") != "Bash":
        return ""
    command = payload.get("tool_input", {}).get("command")
    if not isinstance(command, str):
        return ""
    reason = refusal(command, proc)
    if not reason:
        return ""
    # Each Bash call starts this hook cold. Import the staff reader only for a refused command.
    from scripts.production.showrunners import production_of

    if production_of(payload.get("session_id", ""), state_dir) is None:
        return ""
    return reason


def main() -> None:
    try:
        reason = decide(sys.stdin.read())
    except Exception as error:
        print(f"showrunner move guard: {type(error).__name__}: {error}", file=sys.stderr)
        return
    if reason:
        response: HookResponse = {"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}
        print(json.dumps(response))


if __name__ == "__main__":
    main()
