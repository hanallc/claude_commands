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
from pathlib import Path
from typing import cast

from scripts.direct import phase_reservation  # noqa: E402
from scripts.lib import unit_runs  # noqa: E402


def _seat_session_dir() -> Path | None:
    """Read the worker's run from its environment, then the director's staff row."""
    session_id = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if not session_id and os.environ.get(phase_reservation.BOUND_PHASE_ENVIRONMENT) != "1":
        return None
    board = unit_runs.environ("RUN_DIR")
    if board and Path(board).is_dir():
        return Path(board)
    if not session_id:
        return None
    try:
        run = unit_runs.open_run(session_id)
    except (OSError, UnicodeError):
        return None
    return run if run is not None and run.is_dir() else None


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
    if os.environ.get("PUGSLEY_DOCUMENT_JOB"):
        from scripts.astra import astra_work

        try:
            folder = astra_work.job_from_environment()
            if folder is not None:
                family = "codex" if fields.get("tool_name") == "apply_patch" else "claude"
                reason = astra_work.document_job_tool_denial(folder, fields, family)
                return _refuse(reason) if reason else 0
        except Exception as error:
            return _refuse(f"the document job check failed ({type(error).__name__})")
    tool_input = fields.get("tool_input")
    inputs = cast(dict[str, object], tool_input) if isinstance(tool_input, dict) else {}
    cwd = fields.get("cwd")
    bound = os.environ.get(phase_reservation.BOUND_PHASE_ENVIRONMENT) == "1"
    tool = fields.get("tool_name")
    if not isinstance(cwd, str):
        return 0
    if tool == "apply_patch" and isinstance(patch := inputs.get("command"), str):
        paths = phase_reservation.patch_paths(patch)
    elif bound and tool in ("Edit", "Write", "NotebookEdit"):
        path = inputs.get("notebook_path" if tool == "NotebookEdit" else "file_path")
        if not isinstance(path, str) or not path:
            return _refuse("the edit has no path")
        paths = [path]
    else:
        return 0
    session_dir = _seat_session_dir()
    held = os.environ.get("HELD_DESIGN_ID", "")
    if held:
        # Only a held design needs this import, and it is the largest one of the hook.
        from scripts.astra import design_roles
        try:
            binding = design_roles.check_patch(held, int(os.environ.get("DESIGN_BINDING_GENERATION", "0")), Path(cwd), paths)
            session_dir = Path(binding.run_directory)
        except (OSError, ValueError) as error:
            return _refuse(str(error))
    if session_dir is None:
        return _refuse("the Berth run is missing") if bound else 0
    if not paths:
        return 0
    root = phase_reservation.repository_root(Path(cwd))
    scopes = phase_reservation.repository_paths(root, Path(cwd), paths) if root is not None else []
    if root is None or not scopes:
        return 0
    session_id = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if bound:
        payload_session = fields.get("session_id")
        session_id = payload_session if isinstance(payload_session, str) else os.environ.get("CODEX_THREAD_ID", session_id)
    try:
        phases = phase_reservation.open_phases(session_dir)
    except ValueError:
        # An unreadable recorder state gives no recorder list; check as before the recorder listed phases.
        phases = phase_reservation.held_phases(session_dir)
    try:
        phases = phase_reservation.enrolled_phases(phases, root, session_id)
    except phase_reservation.StateRefused as error:
        return _refuse(str(error))
    missing = phase_reservation.missing_record_phases(phases, scopes, root)
    if missing:
        commands = "; ".join(phase_reservation.repair_command(session_dir, phase.phase, root) for phase in missing)
        return _refuse(f"phase reservation record missing; restore it from berth's ledger: {commands}.")
    attribution = phase_reservation.attribute(phases, scopes, root)
    if isinstance(attribution, phase_reservation.Attribution) and attribution.refused:
        return _refuse(phase_reservation.refusal_reason(phases, attribution.refused))
    groups = list(attribution.by_phase.items()) if isinstance(attribution, phase_reservation.Attribution) else [(None, scopes)]
    for phase, phase_scopes in groups:
        if phase is None and not bound:
            answer = phase_reservation.check(root, phase_scopes, session_id)
        else:
            try:
                if phase is None:
                    key = phase_reservation.phase_berth_session(session_dir, session_id)
                    answer = phase_reservation.check(root, phase_scopes, key)
                else:
                    answer = phase_reservation.check_phase_edit(root, phase_scopes, session_id, phase, phases)
            except (OSError, phase_reservation.StateRefused) as error:
                return _refuse(str(error))
        if bound and not held and answer.status == phase_reservation.UNCONFIGURED:
            continue
        if answer.status in phase_reservation.FAILS_OPEN:
            return _refuse("binding reservation ledger is unreadable") if held or bound else 0
        if answer.status != phase_reservation.CLEAR:
            return _refuse(f"{answer.status}: {answer.message or 'no detail'}.")
    return 0


def main() -> int:
    return decide(sys.stdin.read())


if __name__ == "__main__":
    raise SystemExit(main())
