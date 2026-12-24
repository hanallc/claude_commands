"""End a unit that has unsaved work: keep a hidden copy of its files, then remove exactly the approved files."""

import os
import re
import shlex
import shutil
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from scripts.agents import remote, unit_retirement
from scripts.agents.unit_retirement import DiscardApproval, RetiringUnit
from scripts.lib import conf, git_rescue
from scripts.production import staff, unit_move
from scripts.production.development_roles import base_kind
from scripts.worktree import worktrees

JOURNAL_FIELDS = frozenset({"discard_state", "discard_by", "discard_copy"})
# Build output. A build makes it again, and it can have many gigabytes.
BUILD_OUTPUT = Path("target")


class FolderChanged(Exception):
    """The files or the HEAD commit are not the ones that the producer approved."""


def request(state: str, record: staff.StaffSnapshot) -> DiscardApproval:
    """Read the yes of the calling producer."""
    if not re.fullmatch(r"[0-9a-f]{12}-[0-9a-f]{12}", state):
        raise ValueError(f"--discard: {state!r} is not a state. Use the state that agents retire prints.")
    session = staff.lead_identity(record=record)
    caller = record.by_current_session(session) if session else None
    if caller is None or base_kind(caller.kind) != "producer":
        raise ValueError("refused: only a producer can use --discard")
    return DiscardApproval(state, f"{caller.name} ({caller.id})", remote.local_machine())


def to_json(approval: DiscardApproval | None) -> dict[str, str] | None:
    return None if approval is None else {"state": approval.state, "producer": approval.producer, "machine": approval.machine}


def from_json(value: object) -> DiscardApproval | None:
    match value:
        case None:
            return None
        case {"state": str(state), "producer": str(producer), "machine": str(machine)}:
            return DiscardApproval(state, producer, machine)
        case _:
            raise ValueError("invalid --discard approval")


def with_journal(unit: RetiringUnit, saved: Mapping[str, object], *, settings: conf.ConfigRead) -> RetiringUnit:
    """Use the approval in the journal again, so the same files need no second yes.

    A folder that is present gets a new copy, because the state does not name the ignored files."""
    match saved:
        case {"discard_state": str(state), "discard_by": str(producer), "discard_copy": str(copy)}:
            approval = DiscardApproval(state, producer, remote.local_machine())
        case _:
            return unit
    if os.path.lexists(unit.worktree) or os.path.lexists(second_name(unit.worktree)):
        return unit if unit.discard is not None else replace(unit, discard=approval)
    found = unit_retirement.retirement_git(unit, "rev-parse", "--verify", "--quiet", f"{copy}^{{commit}}", settings=settings)
    # With no folder and no copy, the usual checks protect the commits of the branch.
    return replace(unit, discard=None if found.returncode else replace(approval, copy=copy))


def journal_facts(approval: DiscardApproval) -> dict[str, object]:
    return {"discard_state": approval.state, "discard_by": approval.producer, "discard_copy": approval.copy}


def folder_state(folder: Path) -> str:
    try:
        return git_rescue.folder_state(folder)
    except git_rescue.RescueError as error:
        raise OSError(error.stderr.strip()) from error


def save_files(unit: RetiringUnit, approval: DiscardApproval, folder: Path, *, settings: conf.ConfigRead) -> DiscardApproval:
    """Keep the files and the HEAD commit under a hidden ref. git_rescue reads the copy back.

    An approval that has a copy gets a new one only when the content is different."""
    ignored = unit_retirement.retirement_run(
        ["git", "-C", str(folder), "check-ignore", "--quiet", str(BUILD_OUTPUT)], settings=settings)
    try:
        saved = git_rescue.rescue(folder, f"retired/{unit.name}/{approval.state}", retain_head=True, earlier=approval.copy,
                                  generated=() if ignored.returncode else (BUILD_OUTPUT,))
    except git_rescue.RescueError as error:
        raise OSError(f"cannot save the files of {unit.name}: {error}") from error
    assert isinstance(saved, git_rescue.Saved)
    if saved.ref == approval.copy:
        return approval
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    worktrees.write_discard_line(
        f"{stamp} retired={unit.name} state={approval.state} producer={approval.producer} copy={saved.ref} commit={saved.commit}")
    print(saved_text(unit, approval, saved.ref))
    return replace(approval, copy=saved.ref)


def saved_text(unit: RetiringUnit, approval: DiscardApproval, ref: str) -> str:
    location = unit.staff_member.worktree
    assert not isinstance(location, staff.WorktreeUnfilled)
    route = remote.machine_alias(location.machine)
    machine = route.alias if isinstance(route, remote.MachineAlias) else location.machine
    checkout = unit.production.checkout
    home = Path.home()
    folder = f"~/{shlex.quote(str(checkout.relative_to(home)))}" if checkout.is_relative_to(home) else shlex.quote(str(checkout))
    show = f"git -C {folder} show {ref}:<file>"
    if not unit_retirement.unit_machine_is_local(approval.machine):
        show = f"ssh {machine} {shlex.quote(show)}"
    return f"Saved the files of {unit.name} on {machine}: {ref}\nOne file back: {show} > <new file>"


def offer_text(reference: str, state: str) -> str:
    return (f"State of these files: {state}\nA producer can end the team and keep a hidden copy of the files:\n"
            f"agents retire {reference} --discard {state}")


def changed_text(unit: RetiringUnit, approval: DiscardApproval, reference: str, files: list[str], state: str) -> str:
    return (f"refused: the files in {unit.worktree} changed after the yes for {approval.state}. Nothing was removed.\n"
            f"Changed files now: {', '.join(files) or 'none'}\nState of these files: {state}\n"
            f"A producer can approve the new state:\nagents retire {reference} --discard {state}")


def second_name(folder: Path) -> Path:
    return folder.with_name(f"{folder.name}.retiring")


def last_name(folder: Path) -> Path:
    """Only a folder that passed the last comparison gets this name, so each run can delete it."""
    return folder.with_name(f"{folder.name}.removing")


def _move(unit: RetiringUnit, source: Path, target: Path, *, settings: conf.ConfigRead) -> None:
    # Git moves a folder into a target that exists.
    if os.path.lexists(target):
        raise OSError(f"cannot move {source}: {target} exists")
    result = unit_retirement.retirement_git(unit, "worktree", "move", str(source), str(target), settings=settings)
    if result.returncode:
        raise OSError(f"cannot move {source} to {target}: {unit_retirement.retirement_failure(result)}")


def _registered(unit: RetiringUnit, folder: Path, *, settings: conf.ConfigRead) -> bool:
    result = unit_retirement.retirement_git(unit, "worktree", "list", "--porcelain", "-z", settings=settings)
    if result.returncode:
        raise OSError(unit_retirement.retirement_failure(result))
    listed = {Path(field.removeprefix("worktree ")).resolve() for field in result.stdout.split("\0") if field.startswith("worktree ")}
    return folder.resolve() in listed


def _delete(unit: RetiringUnit, *, settings: conf.ConfigRead) -> None:
    """End the Git worktree, then delete the files. A run that stops in between leaves work that the next run completes."""
    moved, last = second_name(unit.worktree), last_name(unit.worktree)
    if _registered(unit, moved, settings=settings):
        result = unit_retirement.retirement_git(unit, "worktree", "remove", "--force", str(moved), settings=settings)
        if result.returncode:
            raise OSError(unit_retirement.retirement_failure(result))
    shutil.rmtree(last, ignore_errors=True)
    if os.path.lexists(last):
        print(f"Kept {last}: retire could not delete all of its files.")


def return_folder(unit: RetiringUnit, *, settings: conf.ConfigRead) -> None:
    """After a removal that stopped, complete it, or give the folder its name back when the last comparison did not pass."""
    moved = second_name(unit.worktree)
    if os.path.lexists(last_name(unit.worktree)):
        _delete(unit, settings=settings)
    elif os.path.lexists(moved):
        _move(unit, moved, unit.worktree, settings=settings)


def remove_folder(unit: RetiringUnit, approval: DiscardApproval, *, own_shell: Callable[[int], bool],
                  settings: conf.ConfigRead) -> list[str]:
    """Compare the files under a second name, then remove them.

    A program that uses the old path cannot write to the folder after the move.
    own_shell permits the idle shell of the unit's pane, which closes after the removal."""
    moved, last = second_name(unit.worktree), last_name(unit.worktree)
    if os.path.lexists(last):
        return [f"cannot remove {unit.worktree}: {last} exists"]
    _move(unit, unit.worktree, moved, settings=settings)
    try:
        if any(not own_shell(pid) for pid in unit_move.processes_inside(moved)):
            return [f"live processes remain in {unit.worktree}"]
        # The sessions could write ignored files after the first copy.
        _ = save_files(unit, approval, moved, settings=settings)
        if folder_state(moved) != approval.state:
            raise FolderChanged
        os.rename(moved, last)
        _delete(unit, settings=settings)
        return []
    finally:
        if os.path.lexists(moved):
            return_folder(unit, settings=settings)
