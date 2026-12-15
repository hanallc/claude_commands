#!/usr/bin/env python3
"""Load the recorded unit command after compaction of an active run."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import sys
from pathlib import Path
from typing import Literal, TypedDict, cast

from scripts.production.development_roles import base_kind
from scripts.hooks.direct_run import active_run
from scripts.production import staff


class SessionStartInput(TypedDict, total=False):
    session_id: str
    transcript_path: str
    cwd: str
    hook_event_name: str
    # startup | resume | clear | compact
    source: str
    model: str
    native_family: str


CONTEXT = """\
An active {command} run continues after compaction.

Before any further workflow action:

1. Read ~/.claude/commands/{command_file}.md in full.
2. Read each stub file whose moment is live.
3. Read the handoff document named in the summary.
4. Restore live dispatch state without waiting for completion.
5. Read the authorization state from the handoff document.
6. Delete the handoff document after its phase commits and any reservation release succeeds.

Unit session directory: {session_dir}
Status on demand (single read, never a wait loop): {session_dir}/heartbeat.log

Continue the run. Do not repeat completed work."""


def main() -> None:
    payload = cast(SessionStartInput, json.loads(sys.stdin.read()))
    codex = payload.get("native_family") == "codex"
    restore_role = sys.argv[1:] == ["--restore-role"]
    source = payload.get("source", "")
    session_id = payload.get("session_id")
    if not session_id:
        return
    if not codex and not restore_role:
        if source != "compact" or (session_dir := active_run(session_id)) is None:
            return
        row = staff.local_by_current_session(session_id)
        if row is not None and base_kind(row.kind) == "unit":
            emit_context(compact_unit_context(row, session_dir))
        return
    row = staff.local_by_current_session(session_id)
    if row is None:
        role = os.environ.get("HELD_DESIGN_ROLE")
        if role in ("designer", "reviewer"):
            emit_context(design_context(role))
        return
    if row.awaits_legacy_removal:
        return
    if isinstance(row.paused, staff.Paused):
        from scripts.hooks.conversation_pause import DIRECTOR_HOLD_CONTEXT

        emit_context(DIRECTOR_HOLD_CONTEXT)
    elif base_kind(row.kind) == "unit":
        emit_context(unit_context(row, source))
    else:
        emit_context(role_context(row, source))


def emit_context(context: str) -> None:
    if not context:
        return
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": context,
                }
            }
        )
    )


def compact_unit_context(row: staff.StaffRow, session_dir: Path) -> str:
    command = staff.unit_command(row)
    command_file = command.removeprefix("/").replace(":", "/")
    return CONTEXT.format(session_dir=session_dir, command=command, command_file=command_file)


def unit_context(row: staff.StaffRow, source: str) -> str:
    command = staff.unit_command(row)
    command_file = command.removeprefix("/").replace(":", "/") + ".md"
    session_dir = row.run.path if isinstance(row.run, staff.OpenRun) else None
    if source == "compact" and session_dir is not None:
        return compact_unit_context(row, session_dir)
    context = f"Read ~/.claude/commands/{command_file} in full."
    if source == "resume" and session_dir is not None:
        context += ("\nRestore the current run and authorization from "
                    f"{session_dir}. Continue the assigned work.")
    return context


def role_context(row: staff.StaffRow, source: str) -> str:
    if base_kind(row.kind) == "producer":
        return ("Read ~/.claude/commands/producer/produce.md in full. "
                f"Use the producer instructions for {row.name}.")
    if base_kind(row.kind) == "showrunner" and source in ("startup", "clear"):
        return "Read ~/.claude/commands/showrunner/produce.md in full."
    if base_kind(row.kind) == "worker" and isinstance(row.role, staff.KnownWorkerRole):
        if row.role.value == "astra-designer":
            return design_context("designer")
        if row.role.value == "astra-reviewer":
            return design_context("reviewer")
        from scripts.direct import pass_record, progress_history

        run = progress_history.recorded_dispatch_run(row.id)
        if isinstance(run, progress_history.RecordedDispatchRun):
            return (f"Read your assignment in {pass_record.state_path(run.directory)}.\n"
                    "Follow its file limits, checks and completion instructions.")
    return ""


def design_context(role: Literal["designer", "reviewer"]) -> str:
    read = "Read the assigned document and brief."
    if role == "designer":
        return f"{read} Edit only the plan files named in the brief."
    return f"{read} Use read-only access. Return the requested findings."


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # A hook must never break the session it is resuming.
        pass
    sys.exit(0)
