#!/usr/bin/env python3
"""Check each unit edit under the name in its work record.

The hook assigns each path to the open work in its checkout.
If several pieces of work use the checkout, exactly one files list must cover the path.
The first edit in a checkout without open work claims ad hoc work there.
An acquired reservation updates the phase state.
A path a sibling holds does not update that state.

Non-unit Claude sessions keep their own session ID through cargo-berth's native hook.
Codex sessions outside a unit keep their existing behavior.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import cast

from scripts.berth import work_name  # noqa: E402
from scripts.direct import phase_reservation  # noqa: E402
from scripts.lib import session_folder, unit_runs  # noqa: E402
from scripts.production import staff  # noqa: E402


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


def _native_claude_hook(raw: str) -> int:
    return subprocess.run(["cargo-berth", "hook", "pre-tool-use"], input=raw, text=True, check=False).returncode


def _claude_scopes(root: Path, cwd: Path, path: Path) -> list[str]:
    # Keep an in-repository name when its symlink points outside the repository.
    try:
        scope = path.resolve().relative_to(root.resolve())
    except ValueError:
        try:
            relative = path.relative_to(cwd)
        except ValueError:
            return []
        if ".." in relative.parts:
            return []
        scope = cwd.resolve().relative_to(root.resolve()) / relative
    return [scope.as_posix()] if scope != Path(".") else []


def _edited_checkout(path: Path) -> Path | None:
    """Find the checkout from the nearest existing parent of the edited file."""
    parent = path.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    return phase_reservation.repository_root(parent)


def decide(raw: str, *, claude: bool = False) -> int:
    try:
        payload = cast(object, json.loads(raw))
    except ValueError:
        return _native_claude_hook(raw) if claude else 0
    fields = cast(dict[str, object], payload) if isinstance(payload, dict) else {}
    bound = os.environ.get(phase_reservation.BOUND_PHASE_ENVIRONMENT) == "1"
    payload_session = fields.get("session_id")
    claude_owner = None
    if claude and isinstance(payload_session, str) and payload_session:
        try:
            record = staff.local_snapshot()
            claude_owner = record.owner_of(payload_session)
        except (OSError, ValueError):
            if not bound:
                return _native_claude_hook(raw)
    if claude and not bound and (claude_owner is None or claude_owner.kind != "unit"):
        return _native_claude_hook(raw)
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
    if claude and (cwd is None or cwd == ""):
        cwd = os.getcwd()
    if not isinstance(cwd, str):
        return _native_claude_hook(raw) if claude else 0
    if tool == "apply_patch" and isinstance(patch := inputs.get("command"), str):
        paths = phase_reservation.patch_paths(patch)
    elif (claude or bound) and tool in ("Edit", "Write", "NotebookEdit"):
        path = inputs.get("notebook_path" if tool == "NotebookEdit" else "file_path")
        if not isinstance(path, str) or not path:
            return _native_claude_hook(raw) if claude else _refuse("the edit has no path")
        if claude and not Path(path).is_absolute():
            return _native_claude_hook(raw)
        paths = [path]
    else:
        return _native_claude_hook(raw) if claude else 0
    session_dir = _seat_session_dir()
    if claude_owner is not None and claude_owner.kind == "unit":
        if isinstance(claude_owner.run, staff.OpenRun):
            session_dir = claude_owner.run.path
        elif (folder := session_folder.session_folder(claude_owner.current_session, cwd)) is not None:
            session_dir = folder / "berth-work"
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
        return _refuse("the Berth work folder is missing") if bound or claude else 0
    if not paths:
        return 0
    try:
        edits: dict[Path, list[str]] = {}
        for value in paths:
            path = Path(cwd) / value
            if (root := _edited_checkout(path)) is not None:
                scopes = (_claude_scopes(root, root, path) if claude and not bound
                          else phase_reservation.repository_paths(root, Path(cwd), [value]))
                if scopes:
                    edits.setdefault(root, []).extend(scopes)
    except (OSError, ValueError) as error:
        return _refuse(str(error))
    if not edits and phase_reservation.repository_root(Path(cwd)) is None:
        return _native_claude_hook(raw) if claude and not bound else 0
    if not edits:
        return 0
    session_id = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if claude and isinstance(payload_session, str):
        session_id = payload_session
    if bound and not claude:
        session_id = payload_session if isinstance(payload_session, str) else os.environ.get("CODEX_THREAD_ID", session_id)
    try:
        work_name.require_native_session(session_id)
    except ValueError as error:
        return _refuse(str(error))
    try:
        phases = phase_reservation.open_phases(session_dir)
    except ValueError:
        # An unreadable recorder state gives no recorder list; check as before the recorder listed phases.
        phases = phase_reservation.held_phases(session_dir)
    for root, scopes in edits.items():
        try:
            enrolled = phase_reservation.enrolled_phases(phases, root, session_id)
            missing = phase_reservation.missing_record_phases(enrolled, scopes, root)
            if missing:
                commands = "; ".join(phase_reservation.repair_command(session_dir, phase.phase, root) for phase in missing)
                return _refuse(f"phase reservation record missing; restore it from berth's ledger: {commands}.")
            attribution = phase_reservation.attribute(enrolled, scopes, root)
            if isinstance(attribution, phase_reservation.Attribution) and attribution.refused:
                return _refuse(phase_reservation.refusal_reason(enrolled, attribution.refused))
            groups = (list(attribution.by_phase.items()) if isinstance(attribution, phase_reservation.Attribution)
                      else [(None, scopes)])
            for phase, phase_scopes in groups:
                if phase is not None:
                    exact = (claude and not bound) or phase.phase.startswith(phase_reservation.EDIT_WORK_PREFIX)
                    answer = phase_reservation.check_phase_edit(root, phase_scopes, session_id, phase, enrolled,
                                                               exact=exact, owner=claude_owner)
                else:
                    key = phase_reservation.phase_berth_session(session_dir, session_id)
                    owner = (staff.local_snapshot().owner_of(session_id) if bound and claude_owner is None
                             else claude_owner)
                    if owner is not None and owner.kind == "unit":
                        answer = phase_reservation.check_adhoc_edit(session_dir, root, phase_scopes, session_id,
                                                                   owner=owner)
                    else:
                        answer = phase_reservation.check(root, phase_scopes, key)
                if bound and not held and answer.status == phase_reservation.UNCONFIGURED:
                    continue
                if answer.status in phase_reservation.FAILS_OPEN:
                    if held or bound:
                        return _refuse("binding reservation ledger is unreadable")
                    continue
                if answer.status != phase_reservation.CLEAR:
                    return _refuse(f"{answer.status}: {answer.message or 'no detail'}.")
        except (OSError, ValueError) as error:
            return _refuse(str(error))
    return 0


def main() -> int:
    return decide(sys.stdin.read(), claude=sys.argv[1:] == ["--claude"])


if __name__ == "__main__":
    raise SystemExit(main())
