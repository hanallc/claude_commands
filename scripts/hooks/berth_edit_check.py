"""Check one edit of a unit's worker against cargo-berth: the one check of the edit hook and the shell hook.

`pre-tool-use-berth.py` calls it before `apply_patch` or a bound Edit/Write writes, with the paths of the
edit. `post-tool-use-berth.py` calls it after a shell command, with the changed paths that it has not
checked before. Both get the same answer for the same paths, so a shell write and a patch write meet the
same claims, the same refusals and the same fail-open statuses.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from scripts.direct import phase_reservation
from scripts.lib import unit_runs
from scripts.lib.berth_bound import BOUND_PHASE_ENVIRONMENT


@dataclass(frozen=True)
class EditCheck:
    """The answer for one edit: a refusal reason, or "" to allow it."""

    reason: str = ""
    # The ledger could not be read, so the edit was allowed unchecked; a later edit must ask again.
    ledger_unread: bool = False


def seat_session_dir() -> Path | None:
    """Read the worker's run from its environment, then the director's staff row."""
    session_id = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if not session_id and os.environ.get(BOUND_PHASE_ENVIRONMENT) != "1":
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


def check_edit(fields: dict[str, object], cwd: str, paths: list[str]) -> EditCheck:
    """Check the paths of one edit and claim them for the open work that owns them."""
    bound = os.environ.get(BOUND_PHASE_ENVIRONMENT) == "1"
    session_dir = seat_session_dir()
    held = os.environ.get("HELD_DESIGN_ID", "")
    if held:
        # Only a held design needs this import, and it is the largest one of the hook.
        from scripts.astra import design_roles
        try:
            binding = design_roles.check_patch(held, int(os.environ.get("DESIGN_BINDING_GENERATION", "0")), Path(cwd), paths)
            session_dir = Path(binding.run_directory)
        except (OSError, ValueError) as error:
            return EditCheck(str(error))
    if session_dir is None:
        return EditCheck("the Berth run is missing" if bound else "")
    if not paths:
        return EditCheck()
    root = phase_reservation.repository_root(Path(cwd))
    scopes = phase_reservation.repository_paths(root, Path(cwd), paths) if root is not None else []
    if root is None or not scopes:
        return EditCheck()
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
        return EditCheck(str(error))
    missing = phase_reservation.missing_record_phases(phases, scopes, root)
    if missing:
        commands = "; ".join(phase_reservation.repair_command(session_dir, phase.phase, root) for phase in missing)
        return EditCheck(f"phase reservation record missing; restore it from berth's ledger: {commands}.")
    attribution = phase_reservation.attribute(phases, scopes, root)
    if isinstance(attribution, phase_reservation.Attribution) and attribution.refused:
        return EditCheck(phase_reservation.refusal_reason(phases, attribution.refused))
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
                return EditCheck(str(error))
        if bound and not held and answer.status == phase_reservation.UNCONFIGURED:
            continue
        if answer.status in phase_reservation.FAILS_OPEN:
            if held or bound:
                return EditCheck("binding reservation ledger is unreadable")
            return EditCheck(ledger_unread=answer.status == phase_reservation.LEDGER_UNREADABLE)
        if answer.status != phase_reservation.CLEAR:
            return EditCheck(f"{answer.status}: {answer.message or 'no detail'}.")
    return EditCheck()
