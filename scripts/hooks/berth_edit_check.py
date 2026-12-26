"""Check paths from the edit and shell hooks under the same saved work name."""
from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

from scripts.berth import work_name
from scripts.berth.holders import DefaultOrder, KnownHolders, UncountedHolders, default_order_notice, default_orders
from scripts.direct import phase_reservation
from scripts.lib import berth_board, session_folder, unit_runs
from scripts.lib.berth_bound import BOUND_PHASE_ENVIRONMENT
from scripts.production import staff
from scripts.production.development_roles import base_kind


@dataclass(frozen=True)
class Unclaimed:
    """Free paths beside an overlap whose own check was not clear, so they need a new check. Empty when it was clear."""

    paths: tuple[str, ...] = ()
    refusal: str = ""


@dataclass(frozen=True)
class Overlap:
    """Changed paths that another holder has. No claim and no order were recorded for them."""

    paths: tuple[str, ...]
    holders: KnownHolders | UncountedHolders
    unclaimed: Unclaimed = Unclaimed()


def _overlap(root: Path, scopes: list[str], message: str) -> Overlap:
    """Name only the paths that another worktree blocks. With no answer from the board, name each path."""
    board = berth_board.read_board(root) if len(scopes) > 1 else None
    entries = board.reservations() if isinstance(board, berth_board.Board) else ()
    foreign = [entry for entry in entries if entry.holder_worktree_root.resolve() != root.resolve()]
    blocked = tuple(scope for scope in scopes if any(entry.blocks_foreign(scope) for entry in foreign)) or tuple(scopes)
    return Overlap(blocked, UncountedHolders(message))


def _refusal(answer: phase_reservation.CheckAnswer) -> str:
    message = answer.message.strip() or "no detail"
    suffix = "" if message.endswith((".", "!", "?")) else "."
    return f"{answer.status}: {message}{suffix}"


@dataclass(frozen=True)
class EditCheck:
    """Return the refusal or the action for an allowed edit."""

    reason: str = ""
    ledger_unread: bool = False
    native_claude: bool = False
    overlaps: tuple[Overlap, ...] = ()
    # A refusal has these in its reason.
    default_orders: tuple[DefaultOrder, ...] = ()


def _refused(reason: str, orders: list[DefaultOrder]) -> EditCheck:
    """Refuse the edit. cargo-berth names a recorded order one time, so the reason keeps it."""
    recorded = default_order_notice(orders, "")
    return EditCheck(f"{reason.rstrip('.')}. {recorded}" if recorded else reason)


def _seat_session_dir(session_id: str) -> Path | None:
    """Find the dispatch run, then try the director's run."""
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


def _pre_edit_paths(fields: dict[str, object], *, unit_edit: bool, claude: bool) -> tuple[str, list[str]] | EditCheck:
    if os.environ.get("DOCUMENT_JOB"):
        from scripts.astra import astra_work

        try:
            folder = astra_work.job_from_environment()
            if folder is not None:
                family = astra_work.read_document_job(folder).profile.family
                return EditCheck(astra_work.document_job_tool_denial(folder, fields, family))
        except Exception as error:
            return EditCheck(f"the document job check failed ({type(error).__name__})")
    tool_input = fields.get("tool_input")
    inputs = cast(dict[str, object], tool_input) if isinstance(tool_input, dict) else {}
    cwd = fields.get("cwd")
    tool = fields.get("tool_name")
    if claude and (cwd is None or cwd == ""):
        cwd = os.getcwd()
    if not isinstance(cwd, str):
        return EditCheck(native_claude=claude)
    if tool == "apply_patch" and isinstance(patch := inputs.get("command"), str):
        return cwd, phase_reservation.patch_paths(patch)
    if unit_edit and tool in ("Edit", "Write", "NotebookEdit"):
        path = inputs.get("notebook_path" if tool == "NotebookEdit" else "file_path")
        if isinstance(path, str) and path:
            return cwd, [path]
        return EditCheck(native_claude=True) if claude else EditCheck("the edit has no path")
    return EditCheck(native_claude=claude)


def _claude_scope(root: Path, path: Path) -> list[str]:
    # Keep the repository path if its symlink points outside the repository.
    try:
        scope = path.resolve().relative_to(root.resolve())
    except ValueError:
        try:
            scope = path.relative_to(root)
        except ValueError:
            return []
        if ".." in scope.parts:
            return []
    return [scope.as_posix()] if scope != Path(".") else []


def _edits(cwd: Path, paths: list[str], *, claude: bool) -> dict[Path, list[str]]:
    edits: dict[Path, list[str]] = {}
    for value in paths:
        path = cwd / value
        parent = path.parent
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        root = phase_reservation.repository_root(parent)
        if root is None:
            continue
        scopes = (_claude_scope(root, path) if claude
                  else phase_reservation.repository_paths(root, cwd, [value]))
        if scopes:
            edits.setdefault(root, []).extend(scopes)
    return edits


def _verify_without_claim(root: Path, session_dir: Path, session_id: str, phase: phase_reservation.OpenPhase | None, *,
                          unit_owner: bool, bound: bool) -> None:
    """Raise the refusals of the edit check that need no call to `cargo-berth check` or `cargo-berth claim`."""
    if phase is not None:
        phase_reservation.verify_phase_edit(root, session_id, phase)
        return
    if bound or not unit_owner:
        _ = phase_reservation.phase_berth_session(session_dir, session_id)
    if unit_owner:
        phase_reservation.verify_adhoc_edit(session_dir, root)


def _check_checkout(root: Path, scopes: list[str], session_dir: Path, session_id: str,
                    phases: list[phase_reservation.OpenPhase], owner: staff.StaffRow | None, *,
                    claude: bool, bound: bool, asked: set[str] | None, may_order: bool,
                    orders: list[DefaultOrder]) -> EditCheck:
    """Check the paths of one checkout. Add each order that nobody asked for to `orders`."""
    enrolled = phase_reservation.enrolled_phases(phases, root, session_id)
    missing = phase_reservation.missing_record_phases(enrolled, scopes, root)
    if missing:
        commands = "; ".join(phase_reservation.repair_command(session_dir, phase.phase, root) for phase in missing)
        return EditCheck(f"phase reservation record missing; restore it from berth's ledger: {commands}.")
    attribution = phase_reservation.attribute(enrolled, scopes, root)
    if isinstance(attribution, phase_reservation.Attribution) and attribution.refused:
        return EditCheck(phase_reservation.refusal_reason(enrolled, attribution.refused))
    groups = list(attribution.by_phase.items()) if isinstance(attribution, phase_reservation.Attribution) else [(None, scopes)]
    ledger_unread = False
    overlaps: list[Overlap] = []
    unit_owner = owner is not None and base_kind(owner.kind) == "unit"

    def ask(phase: phase_reservation.OpenPhase | None, paths: list[str]) -> phase_reservation.CheckAnswer:
        if phase is not None:
            exact = claude or phase.phase.startswith(phase_reservation.EDIT_WORK_PREFIX)
            return phase_reservation.check_phase_edit(root, paths, session_id, phase, enrolled,
                                                      exact=exact, owner=owner, may_order=may_order)
        if unit_owner:
            if bound:
                _ = phase_reservation.phase_berth_session(session_dir, session_id)
            return phase_reservation.check_adhoc_edit(session_dir, root, paths, session_id, owner=owner,
                                                      may_order=may_order)
        return phase_reservation.check(root, paths, phase_reservation.phase_berth_session(session_dir, session_id))

    def check_group(phase: phase_reservation.OpenPhase | None, paths: list[str]) -> phase_reservation.CheckAnswer:
        answer = ask(phase, paths)
        orders.extend(default_orders(root, paths, answered=answer.answered, after=answer.after))
        return answer

    for phase, phase_scopes in groups:
        if asked is not None:
            _verify_without_claim(root, session_dir, session_id, phase, unit_owner=unit_owner, bound=bound)
            phase_scopes = [scope for scope in phase_scopes if scope in asked]
            if not phase_scopes:
                continue
        answer = check_group(phase, phase_scopes)
        if bound and answer.status == phase_reservation.UNCONFIGURED:
            continue
        if answer.status == phase_reservation.ORDER_NEEDED or (not may_order and answer.status == "blocked_by_overlap"):
            overlap = _overlap(root, phase_scopes, answer.message)
            # cargo-berth refuses the group as a whole, so its free paths get one more check without the blocked ones.
            if free := [scope for scope in phase_scopes if scope not in overlap.paths]:
                answer = check_group(phase, free)
                if answer.status != phase_reservation.CLEAR:
                    overlap = replace(overlap, unclaimed=Unclaimed(tuple(free), _refusal(answer)))
            overlaps.append(overlap)
            continue
        if answer.status in phase_reservation.FAILS_OPEN:
            if bound:
                return EditCheck("binding reservation ledger is unreadable")
            ledger_unread |= answer.status == phase_reservation.LEDGER_UNREADABLE
            continue
        if answer.status != phase_reservation.CLEAR:
            return EditCheck(_refusal(answer))
    return EditCheck(ledger_unread=ledger_unread, overlaps=tuple(overlaps))


def check_edit(fields: dict[str, object], cwd: str = "", paths: list[str] | None = None, *,
               asked: list[str] | None = None, claude: bool = False, may_order: bool = True) -> EditCheck:
    """Check paths from the hook payload or from the shell status scan.

    With `asked`, only those paths go to cargo-berth, which claims a path that it finds free. The other paths
    get the refusals that need no claim. Without `may_order`, an overlap with another holder is no refusal:
    the claim records nothing, and `overlaps` names its paths, relative to their checkout. The free paths of the same
    group get one more check, which claims them. When it is not clear, the overlap names them too.
    When a check or a claim records an order that nobody asked for, `default_orders` or the refusal names it.
    """
    bound = os.environ.get(BOUND_PHASE_ENVIRONMENT) == "1"
    director = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    payload_session = fields.get("session_id")
    caller = (payload_session if isinstance(payload_session, str) and payload_session
              else staff.caller_identity())
    session_id = director if director and not (bound or claude) else caller
    member = owner = None
    if session_id or director:
        try:
            record = staff.local_snapshot()
            reference = caller if record.by_member_reference(caller) is not None else session_id
            member = record.by_member_reference(reference)
            owner = record.owner_of(reference)
        except (OSError, ValueError):
            if bound and not claude:
                return EditCheck("the staff record is unreadable")
    if claude and not bound:
        if owner is None or base_kind(owner.kind) != "unit":
            return EditCheck(native_claude=True)
        session_id = owner.current_session or session_id
    if paths is None:
        edit = _pre_edit_paths(fields, unit_edit=claude or bound, claude=claude)
        if isinstance(edit, EditCheck):
            return edit
        cwd, paths = edit

    session_dir = _seat_session_dir((director or session_id) if not claude else session_id)
    if member is not None and base_kind(member.kind) == "unit" and (claude or session_dir is None):
        if isinstance(member.run, staff.OpenRun):
            session_dir = member.run.path
        elif (folder := session_folder.session_folder(member.current_session, cwd)) is not None:
            session_dir = folder / "berth-work"
    if session_dir is None:
        return EditCheck("the Berth run is missing" if bound else "", native_claude=claude and not bound)
    if not paths:
        return EditCheck(native_claude=claude)

    exact_claude = claude and not bound
    orders: list[DefaultOrder] = []
    try:
        edits = _edits(Path(cwd), paths, claude=exact_claude)
        if not edits:
            return EditCheck(native_claude=claude)
        asked_edits = None if asked is None else _edits(Path(cwd), asked, claude=exact_claude)
        work_name.require_native_session(session_id)
        try:
            phases = phase_reservation.open_phases(session_dir)
        except ValueError:
            phases = phase_reservation.held_phases(session_dir)
        ledger_unread = False
        overlaps: tuple[Overlap, ...] = ()
        for root, scopes in edits.items():
            answer = _check_checkout(root, scopes, session_dir, session_id, phases, owner,
                                     claude=exact_claude, bound=bound,
                                     asked=None if asked_edits is None else set(asked_edits.get(root, [])),
                                     may_order=may_order, orders=orders)
            if answer.reason:
                return _refused(answer.reason, orders)
            ledger_unread |= answer.ledger_unread
            overlaps += answer.overlaps
        return EditCheck(ledger_unread=ledger_unread, overlaps=overlaps, default_orders=tuple(orders))
    except (OSError, ValueError) as error:
        return _refused(str(error), orders)
