"""End a unit that has unsaved work: keep a hidden copy of its files, then remove exactly the approved files."""

import os
import re
import shlex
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
    if os.path.lexists(unit.worktree) or _registered(unit, second_name(unit.worktree), settings=settings):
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


def save_files(unit: RetiringUnit, approval: DiscardApproval, *, settings: conf.ConfigRead) -> DiscardApproval:
    """Keep the files and the HEAD commit under a hidden ref. git_rescue reads the copy back."""
    ignored = unit_retirement.retirement_run(
        ["git", "-C", str(unit.worktree), "check-ignore", "--quiet", str(BUILD_OUTPUT)], settings=settings)
    try:
        saved = git_rescue.rescue(unit.worktree, f"retired/{unit.name}/{approval.state}", retain_head=True,
                                  generated=() if ignored.returncode else (BUILD_OUTPUT,))
    except git_rescue.RescueError as error:
        raise OSError(f"cannot save the files of {unit.name}: {error}") from error
    assert isinstance(saved, git_rescue.Saved)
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


def _move(unit: RetiringUnit, source: Path, target: Path, *, settings: conf.ConfigRead) -> None:
    # Git moves a folder into a target that exists.
    if os.path.lexists(target):
        raise OSError(f"cannot move {source}: {target} exists")
    result = unit_retirement.retirement_git(unit, "worktree", "move", str(source), str(target), settings=settings)
    if result.returncode:
        raise OSError(f"cannot move {source} to {target}: {unit_retirement.retirement_failure(result)}")


def _registered(unit: RetiringUnit, folder: Path, *, settings: conf.ConfigRead) -> bool:
    if not os.path.lexists(folder):
        return False
    result = unit_retirement.retirement_git(unit, "worktree", "list", "--porcelain", "-z", settings=settings)
    if result.returncode:
        raise OSError(unit_retirement.retirement_failure(result))
    listed = {Path(field.removeprefix("worktree ")).resolve() for field in result.stdout.split("\0") if field.startswith("worktree ")}
    return folder.resolve() in listed


def return_folder(unit: RetiringUnit, *, settings: conf.ConfigRead) -> None:
    """Give the folder its name back after a removal that stopped."""
    moved = second_name(unit.worktree)
    if _registered(unit, moved, settings=settings):
        _move(unit, moved, unit.worktree, settings=settings)
    elif os.path.lexists(moved):
        # Git ended the worktree but could not delete each file. The hidden copy has the files.
        print(f"Kept {moved}: Git could not delete all of its files.")


def remove_folder(unit: RetiringUnit, approval: DiscardApproval, *, own_shell: Callable[[int], bool],
                  settings: conf.ConfigRead) -> list[str]:
    """Compare the files under a second name, then remove them.

    A program that uses the old path cannot write to the folder after the move.
    own_shell permits the idle shell of the unit's pane, which closes after the removal."""
    moved = second_name(unit.worktree)
    _move(unit, unit.worktree, moved, settings=settings)
    try:
        if any(not own_shell(pid) for pid in unit_move.processes_inside(moved)):
            return [f"live processes remain in {unit.worktree}"]
        if folder_state(moved) != approval.state:
            raise FolderChanged
        result = unit_retirement.retirement_git(unit, "worktree", "remove", "--force", str(moved), settings=settings)
        if result.returncode and _registered(unit, moved, settings=settings):
            return [unit_retirement.retirement_failure(result)]
        return []
    finally:
        return_folder(unit, settings=settings)
