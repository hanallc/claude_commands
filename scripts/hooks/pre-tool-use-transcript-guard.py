#!/usr/bin/env python3
"""Deny a tool call that writes, edits, moves or removes a conversation file.

A conversation file is a .jsonl file under a ~/.claude*/projects folder. Other files
there, such as memory files, stay writable. Reads stay allowed.
List 922: no agent can write or edit a conversation file. The check reads the command
text only, so a script that builds the path at run time, or a link made first, still
gets past it; the permission deny rules and the typed-prompt record cover more.
List 3192 and List 5689: a unit director, a worker or a showrunner also gets a refusal for a write
to a memory file (~/.claude*/projects/*/memory). Producers and sessions with no staff row still write.
Each refusal adds one line to ~/.local/state/transcript-guard/refusals.log.
config/transcript_guard.conf enabled=off turns the guard off; the settings.json deny rules stay.
"""
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import sys

from scripts.hooks.transcript_guard import guard_on, memory_refusal, record_path, record_refusal, refusal


def main() -> None:
    raw = sys.stdin.read()
    reason = refusal(raw)
    memory = None if reason else memory_refusal(raw)
    # The switch is read only for a refusal, so an allowed call pays nothing for it.
    if not (reason or memory) or not guard_on():
        return
    fault = record_refusal(raw, memory.form if memory else reason)
    note = f" The refusal record {record_path()} was not written: {fault}." if fault else ""
    if memory:
        text = f"Refused: {memory.form}. {memory.advice}"
    else:
        text = (f"Refused: {reason}. No agent writes, edits, moves or removes a conversation file. "
                + "To save a result read from one, print it and redirect the output to another file. "
                + "To print a message again that this Claude session read, run "
                + "~/.claude/scripts/lib/py ~/.claude/scripts/message/send.py received NAME HH:MM. "
                + "NAME is the sender. HH:MM is the time that the message shows.")
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": text + note,
    }}))


if __name__ == "__main__":
    main()
