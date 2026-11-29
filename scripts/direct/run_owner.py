"""Resolve a run's owner without loading the recorder command."""
from __future__ import annotations

from pathlib import Path

from scripts.direct import recorder_state
from scripts.lib import unit_runs
from scripts.production import staff


def resolve_run_owner(session_dir: Path, state: dict[str, object], record: staff.StaffSnapshot, *,
                      starting_director: str = "") -> staff.StaffRow | unit_runs.RunOwnerUnrecorded:
    folder = session_dir.resolve()
    owners = [row for row in record.rows if row.kind in ("unit", "showrunner")
              and isinstance(row.run, staff.OpenRun) and row.run.path.resolve() == folder]
    if len(owners) > 1:
        raise ValueError(f"{session_dir}: more than one staff member owns the run")
    saved = unit_runs.run_owner(state, record)
    if owners:
        if isinstance(saved, staff.StaffRow) and saved.id != owners[0].id:
            raise ValueError(f"{session_dir}: saved owner {saved.name} conflicts with the run pointer of {owners[0].name}")
        return owners[0]
    if isinstance(saved, staff.StaffRow) or not starting_director:
        return saved
    caller = record.owner_of(starting_director)
    return caller if caller is not None and caller.kind in ("unit", "showrunner") else saved


def read_run_owner(session_dir: Path, *, starting_director: str = "") -> staff.StaffRow | unit_runs.RunOwnerUnrecorded:
    """Resolve the run owner before either caller writes an artifact."""
    try:
        state = recorder_state.read_state(session_dir / recorder_state.STATE_FILENAME)
    except FileNotFoundError:
        state = {}
    owner = resolve_run_owner(session_dir, state, staff.initial_snapshot(), starting_director=starting_director)
    if isinstance(owner, staff.StaffRow) and owner.kind == "showrunner" and isinstance(
            owner.doc, (staff.LiveDoc, staff.WrappedDoc)):
        from scripts.agents import remote

        if owner.doc.machine != remote.local_machine():
            raise ValueError(f"{owner.name}: the staff document is on {owner.doc.machine}")
    return owner


def require_ordinary_review_run(session_dir: Path) -> None:
    """Refuse the alternate launcher before any artifacts exist."""
    owner = read_run_owner(session_dir)
    if isinstance(owner, staff.StaffRow) and owner.kind == "showrunner" and isinstance(
            owner.doc, (staff.LiveDoc, staff.WrappedDoc)):
        if staff.declares_merge_checkout(owner.doc.path.read_text(encoding="utf-8").splitlines()):
            raise ValueError(f"{owner.name}: enrolled showrunners must use the assigned review launcher")
