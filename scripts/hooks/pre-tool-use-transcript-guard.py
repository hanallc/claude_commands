#!/usr/bin/env python3
"""Deny a tool call that writes, edits, moves or removes a conversation file.

A conversation file is a .jsonl file under a ~/.claude*/projects folder. Other files
there, such as memory files, stay writable. Reads stay allowed.
List 922: no agent can write or edit a conversation file. The check reads the command
text only, so a script that builds the path at run time, or a link made first, still
gets past it; the permission deny rules and the typed-prompt record cover more.
"""
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import sys

from scripts.hooks.transcript_guard import refusal


def main() -> None:
    reason = refusal(sys.stdin.read())
    if reason:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": (f"Refused: {reason}. No agent writes, edits, moves or removes a conversation file. "
                                         "To save a result read from one, print it and redirect the output to another file."),
        }}))


if __name__ == "__main__":
    main()
