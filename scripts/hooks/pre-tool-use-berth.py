#!/usr/bin/env python3
"""Check a unit's Codex worker edits against cargo-berth before `apply_patch` writes them.

Claude Code edits reach `cargo-berth hook pre-tool-use` through `berth_pre_edit.sh`; a Codex
worker's `apply_patch` had no berth check at all, so its first touch never turned the phase's
`enrolled_awaiting_first_touch` state `Active`, and an `Active` record never followed a new
reservation of its phase. This hook runs for Codex `PreToolUse` on
`apply_patch`. It acts only for a worker of a running unit: the app-server a unit director starts
carries the director's `CLAUDE_CODE_SESSION_ID`. A native worker receives its run
as `UNIT_RUN_DIR`. The run named there is the session directory; when it is unset or
names a folder that is gone, the director's run marker names it. Any other Codex session is left
alone.

Workers continue across phases. Each edited path goes to the open
phase that owns it (`phase_reservation.attribute`): the only open phase, else the one whose
`files` list covers it. A path no single open phase owns refuses the edit. A recorder-open phase
with no state file and no berth mapping of its own was never enrolled (FinalGate's `final`) and owns
nothing; an unreadable recorder state leaves the phases whose directories hold a state file.

For a worker it runs `cargo-berth check <paths> --json` from the repository root once per owning
phase, as that phase's berth session `<director session id>.phase-<phase>`, so two open phases
hold separate reservations. A phase whose session berth's map already names, as a reservation
the board shows active, skips that check (`phase_reservation.phase_check`): its claim covered the
whole files list, and a check over many paths can outlast Codex's 30 s limit on this hook.
A path a sibling phase already holds is allowed and records nothing:
the engine leaves the session unmapped and names the sibling's reservation. A clear answer allows the edit and, when it carries the acquired reservation,
writes `Active` into that phase's state file. An unenrolled repository is allowed, and so is a
ledger the engine cannot read (`ledger_unreadable`, as in a scratch clone with no ledger): the
engine's own edit hook lets those edits through, because ledger loss fails open. Every other
answer, a missing engine or a timeout refuses the edit with the engine's reason: an unchecked
edit can collide with a foreign reservation, where a refused one only costs the worker a retry.

The check itself is `berth_edit_check.check_edit`, which `post-tool-use-berth.py` also calls for the
files that a shell command changed.

Codex accepts only a refusal from a PreToolUse hook: an allow is an exit 0 with no output.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import sys
from typing import cast

from scripts.direct import phase_reservation  # noqa: E402
from scripts.hooks import berth_edit_check  # noqa: E402
from scripts.lib.berth_bound import BOUND_PHASE_ENVIRONMENT  # noqa: E402


def _refuse(reason: str) -> int:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": f"cargo-berth refused this edit: {reason} Do not retry around it; "
                                    + "tell your unit director, who answers berth overlaps.",
    }}))
    return 0


def decide(raw: str) -> int:
    try:
        payload = cast(object, json.loads(raw))
    except ValueError:
        return 0
    fields = cast(dict[str, object], payload) if isinstance(payload, dict) else {}
    if os.environ.get("DOCUMENT_JOB"):
        from scripts.astra import astra_work

        try:
            folder = astra_work.job_from_environment()
            if folder is not None:
                family = astra_work.read_document_job(folder).profile.family
                reason = astra_work.document_job_tool_denial(folder, fields, family)
                return _refuse(reason) if reason else 0
        except Exception as error:
            return _refuse(f"the document job check failed ({type(error).__name__})")
    tool_input = fields.get("tool_input")
    inputs = cast(dict[str, object], tool_input) if isinstance(tool_input, dict) else {}
    cwd = fields.get("cwd")
    tool = fields.get("tool_name")
    if not isinstance(cwd, str):
        return 0
    if tool == "apply_patch" and isinstance(patch := inputs.get("command"), str):
        paths = phase_reservation.patch_paths(patch)
    elif os.environ.get(BOUND_PHASE_ENVIRONMENT) == "1" and tool in ("Edit", "Write", "NotebookEdit"):
        path = inputs.get("notebook_path" if tool == "NotebookEdit" else "file_path")
        if not isinstance(path, str) or not path:
            return _refuse("the edit has no path")
        paths = [path]
    else:
        return 0
    reason = berth_edit_check.check_edit(fields, cwd, paths).reason
    return _refuse(reason) if reason else 0


def main() -> int:
    return decide(sys.stdin.read())


if __name__ == "__main__":
    raise SystemExit(main())
