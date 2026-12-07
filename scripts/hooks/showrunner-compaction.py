#!/usr/bin/env python3
"""Tell a resumed showrunner to read its current next list.

SessionStart compact or resume adds the production resume command to the context.
Only a session named by a production update timer receives this text.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import sys

from typing import TypedDict, cast

from scripts.production import showrunners  # noqa: E402


class HookInput(TypedDict, total=False):
    session_id: str
    hook_event_name: str
    source: str
    native_family: str


CONTEXT = """\
You are the showrunner of {doc}, and this session was just {event}. Before any \
other action, run `/showrunner:produce {doc} resume`. Skip this command if the \
resuming prompt already runs it. This command prints the current `next` list from \
the state file. Act on it first. Do not stop to announce the compaction."""

CODEX_CONTEXT = """\
You are the showrunner of {doc}, and this session was just {event}.
Read ~/.claude/commands/showrunner/produce.md. Follow its resume procedure for {doc}.
Continue from the current `next` list."""


def main() -> None:
    payload = cast(HookInput, json.loads(sys.stdin.read()))
    session_id = payload.get("session_id", "")
    codex = payload.get("native_family") == "codex"
    if session_id and (codex or sys.argv[1:] == ["--restore-role"]):
        from scripts.hooks.conversation_pause import DirectorTurn, director_turn

        if director_turn(session_id) is DirectorTurn.HOLD:
            return
    doc = showrunners.production_of(session_id) if session_id else None
    if doc is None:
        return
    source = payload.get("source")
    if payload.get("hook_event_name") != "SessionStart" or source not in ("compact", "resume"):
        return
    context = CODEX_CONTEXT if codex else CONTEXT
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "SessionStart",
        "additionalContext": context.format(doc=doc, event="compacted" if source == "compact" else "resumed"),
    }}))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # A hook must never break the session it serves.
        pass
    sys.exit(0)
