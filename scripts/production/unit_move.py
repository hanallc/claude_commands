"""Move unit folders with exact rename recovery records.

Folder moves defer while workers or detached commands run.
Idle moves preserve the director's session through a restart.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import fcntl
import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import partial
from importlib import import_module
from pathlib import Path
from typing import Literal, NamedTuple, Protocol, cast

from scripts.accounts import accounts
from scripts.direct import progress_history  # noqa: E402
from scripts.herdr import herdr_types  # noqa: E402
from scripts.production import tidy_wrapped  # noqa: E402
from scripts.production import unit_lookup  # noqa: E402
from scripts.herdr import pane_launch
from scripts.herdr import pane_reader, herdr  # noqa: E402
from scripts.agents import pane_record, detached_run_process  # noqa: E402
from scripts.lib.process_failure import failure_detail  # noqa: E402
from scripts.lib.atomic_file import write_bytes_atomic, write_text_atomic
from scripts.lib import build_folders, conf, copy_record, git_files, limit_stops, process_start, unit_runs  # noqa: E402
from scripts.lib.file_lock import LockResult, exclusive
from scripts.agents import worker_lifecycle  # noqa: E402
from scripts.production.development_roles import base_kind
from scripts.production import staff  # noqa: E402
from scripts.production import production_admission, production_doc, session_staff
from scripts.production.production_names import MERGE_CHECKOUT_FIELD
from scripts.agents import remote  # noqa: E402
from scripts.whoami import agent_accounts
from scripts.worktree import worktree_links
from scripts.worktree.worktree_records import FolderIdentity


class RenameRefused(ValueError):
    """A rename or folder move cannot safely complete the requested operation."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason: str = reason


def read_json(path: Path) -> object:
    try:
        return cast(object, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeError, ValueError) as error:
        raise RenameRefused(f"cannot parse {path}: {error}") from error


def write_json(path: Path, value: object) -> None:
    """Publish folder move state or delivery state atomically."""
    write_text_atomic(path, json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n")


@contextmanager
def production_lock() -> Generator[None]:
    """The one lock every production and unit rename holds; it lives outside each renamed folder."""
    tidy_wrapped.STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (tidy_wrapped.STATE_DIR / "rename.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def git(checkout: Path, *arguments: str) -> str:
    command = ["git", "-C", str(checkout), *arguments]
    timeout = _move_timeout("rename_command_timeout_seconds")
    if arguments[:2] in (("worktree", "lock"), ("worktree", "unlock")):
        result = _write_git(checkout, command, timeout)
    else:
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=timeout)
    _check_move_deadline()
    if result.returncode:
        raise RenameRefused(f"git {' '.join(arguments)}: {failure_detail(result)}")
    return result.stdout.rstrip("\n")


def _write_git(checkout: Path, command: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    from scripts.lib import process_supervisor

    stores = (git_files.locate(checkout).git_dir,)
    with build_folders.child_publication_descriptors((), repository=checkout, git_changes=stores) as descriptors:
        return process_supervisor.run(command, timeout=timeout, pass_fds=descriptors)


def checkout_folders(folder: Path) -> git_files.Checkout:
    """Read the checkout's Git folders from its files, with no Git start."""
    try:
        return git_files.locate(folder)
    except git_files.GitFilesError as error:
        raise RenameRefused(str(error)) from error


def checked_out_branch(folder: Path) -> str:
    """Read the checked-out branch from Git's files; "" for a detached HEAD."""
    try:
        return git_files.current_branch(folder)
    except git_files.GitFilesError as error:
        raise RenameRefused(str(error)) from error


def exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def json_object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise RenameRefused("expected a JSON object")
    return cast(dict[str, object], value)


def branch_tip(checkout: Path, branch: str) -> str:
    return git(checkout, "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}")


def remote_tip(checkout: Path, branch: str) -> str:
    listed = git(checkout, "ls-remote", "--heads", "origin", f"refs/heads/{branch}")
    return listed.split("\t", 1)[0] if listed else ""


def _events(path: Path) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            event = cast(object, json.loads(line))
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(cast(dict[str, object], event))
    return events


class NoMatchingRun(Enum):
    """The worktree has no saved run."""

    ABSENT = "no matching run"


def matching_run(worktree: Path) -> unit_lookup.RunRecord | NoMatchingRun:
    """Find the run by its saved path or by its unique source alias."""
    records = unit_lookup.read_run_states().records
    if str(worktree) in records:
        return records[str(worktree)]
    canonical = worktree.resolve()
    matches = [run for path, run in records.items() if Path(path).resolve() == canonical]
    if len(matches) > 1:
        raise RenameRefused(f"{worktree}: more than one run matches the worktree")
    return next(iter(matches), NoMatchingRun.ABSENT)


def newest_run(worktree: Path) -> Path | None:
    """Find the newest run for the worktree."""
    run = matching_run(worktree)
    return run.path if isinstance(run, unit_lookup.RunRecord) else None


def open_run(worktree: Path) -> Path | None:
    """Find the newest run when it is still running."""
    run = matching_run(worktree)
    return run.path if isinstance(run, unit_lookup.RunRecord) and run.state is unit_lookup.UnitState.RUNNING else None


def open_phase(path: Path) -> str:
    """The id of a phase the run started and has not finished, or nothing."""
    started: dict[str, str] = {}
    for event in _events(path):
        instance = str(event.get("phase_instance_id", ""))
        if event.get("event_type") == "phase_started":
            started[instance] = str(event.get("phase_id", "?"))
        elif event.get("event_type") == "phase_finished":
            _ = started.pop(instance, None)
    return next(iter(started.values()), "")


def move_run(path: Path, old: Path, new: Path, new_branch: str) -> None:
    """Point a run, its record and its recorder state, at the moved worktree and new branch."""
    _ = progress_history.move_run(path, old, new, new_branch)


def merge_into(worktree: Path, ref: str, message: str) -> str:
    """Merge `ref` into the worktree's branch while its unit is stopped; a conflict leaves it untouched."""
    if subprocess.run(["git", "-C", str(worktree), "merge-base", "--is-ancestor", ref, "HEAD"],
                      capture_output=True, check=False).returncode == 0:
        return git(worktree, "rev-parse", "HEAD")
    with build_folders.child_publication_descriptors((worktree,), repository=worktree) as descriptors:
        merged = subprocess.run(["git", "-C", str(worktree), "merge", "--no-ff", "-m", message, ref],
                                capture_output=True, text=True, check=False, pass_fds=descriptors)
        if merged.returncode:
            _ = subprocess.run(["git", "-C", str(worktree), "merge", "--abort"], capture_output=True,
                               check=False, pass_fds=descriptors)
            raise RenameRefused(f"merging {ref} into {worktree} conflicts; resolve it there, then rerun")
    return git(worktree, "rev-parse", "HEAD")


def processes_inside(worktree: Path) -> list[int]:
    """Pids on this machine whose working directory is the worktree or inside it."""
    if sys.platform == "darwin":
        return _darwin_processes_inside(worktree)
    found: list[int] = []
    root = worktree.resolve()
    for entry in pane_reader.proc_root().iterdir():
        if not entry.name.isdigit():
            continue
        try:
            # A working directory that was removed reads "<path> (deleted)".
            cwd = os.readlink(entry / "cwd").removesuffix(" (deleted)")
        except OSError:
            continue
        if Path(cwd).resolve().is_relative_to(root):
            found.append(int(entry.name))
    return sorted(found)


class UnitConversation(NamedTuple):
    """The conversation and account saved at the unit's Claude launch."""
    session_id: str
    account: str


class NoUnitConversation(NamedTuple):
    """No launch entry identifies this unit's conversation."""


def unit_conversation(found: unit_lookup.LabeledSession | None, *, session_id: str = "") -> UnitConversation | NoUnitConversation:
    """Use the live director's id, then its pane launch; retained launches survive a stop."""
    from scripts.accounts import accounts

    if found is not None and isinstance(found.claude, unit_lookup.LiveClaude):
        session_id = found.claude.session_id
    if not session_id:
        return NoUnitConversation()
    entry = pane_record.read(found.place.session).get(found.place.pane) if found is not None else None
    if entry is None or pane_launch.reference_id(entry) != session_id:
        try:
            entry = pane_record.launch_for_session(session_id)
        except ValueError as error:
            raise RenameRefused(str(error)) from error
    if entry is None:
        return NoUnitConversation()
    home = pane_launch.config_home(entry)
    if isinstance(home, staff.HomeUnknown):
        print(f"anomaly: {session_id}: session home is unknown; select the normal account", file=sys.stderr)
        return UnitConversation(session_id, accounts.role_account("unit").label)
    return UnitConversation(session_id, accounts.claude_config_label(home.path))



class UnitPane(NamedTuple):
    unit: str
    place: herdr.HerdrPlace
    shell: int


def unit_pane(found: unit_lookup.LabeledSession | None, _production: str) -> UnitPane | None:
    """Find the unit's exact pane; an exec-launched Claude leaves no shell to close."""
    if found is None:
        return None
    try:
        shell = pane_record.pane_shell_pid(found.place)
    except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
        raise RenameRefused(f"{found.unit}: cannot find its pane shell: {error}") from error
    if isinstance(found.claude, unit_lookup.LiveClaude) and shell == found.claude.pid:
        return None
    return UnitPane(found.unit, found.place, shell)


def close_unit_pane(pane: UnitPane | None) -> None:
    """Close the unit's exact session-qualified pane after the caller stops the unit."""
    if pane is None:
        return
    try:
        _ = herdr.Herdr(pane.place.session).close_retained_pane(pane.place.pane)
    except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
        raise RenameRefused(f"{pane.unit}: pane close failed: {error}") from error


def _darwin_processes_inside(worktree: Path) -> list[int]:
    """The Mac has no /proc: lsof names every process's working directory, resolved, so /tmp reads as /private/tmp."""
    listed = subprocess.run(["lsof", "-w", "-d", "cwd", "-Fpn"], capture_output=True, text=True, check=False)
    if listed.returncode and not listed.stdout:
        raise RenameRefused(f"cannot list working directories: {listed.stderr.strip() or 'lsof failed'}")
    root = str(worktree.resolve())
    found: set[int] = set()
    pid = 0
    for field in listed.stdout.splitlines():
        if field.startswith("p"):
            pid = int(field[1:])
        elif field.startswith("n") and (field[1:] == root or field[1:].startswith(f"{root}/")):
            found.add(pid)
    return sorted(found)


class KeepBranch(Enum):
    """Keep the branch that Git reports for the worktree."""

    CURRENT = "keep current branch"


class PendingRename(NamedTuple):
    source: Path
    destination: Path
    source_branch: str
    branch: str
    name: str
    branch_change: bool = False
    director_live_at_move: bool = False


def rename_move_path(unit: staff.StaffId) -> Path:
    """Use the existing pending move directory beside the staff record."""
    return staff.record_path().parent / "folder_moves" / f"{staff.native_id(unit)}.json"


def pending_rename(unit: staff.StaffId) -> PendingRename | None:
    path = rename_move_path(unit)
    if not path.exists():
        return None
    fields = json_object(read_json(path))
    values = [fields.get(key) for key in ("source", "destination", "source_branch", "branch", "name")]
    if (fields.get("kind") != "rename" or any(not isinstance(value, str) for value in values)
            or not fields.get("name")):
        raise RenameRefused(f"{path}: the pending rename record is invalid")
    source, destination, source_branch, branch, name = cast(list[str], values)
    if not Path(source).is_absolute() or not Path(destination).is_absolute():
        raise RenameRefused(f"{path}: the pending rename paths must be absolute")
    # Older records keep exact branch names but have no intent field.
    branch_change = fields.get("branch_change", source_branch != branch)
    if (not isinstance(branch_change, bool) or branch_change != (source_branch != branch)
            or branch_change and not branch):
        raise RenameRefused(f"{path}: the pending rename branch intent is invalid")
    live = fields.get("director_live_at_move", False)
    if not isinstance(live, bool):
        raise RenameRefused(f"{path}: the director state is invalid")
    return PendingRename(Path(source), Path(destination), source_branch, branch, name, branch_change, live)


def prepare_rename(row: staff.StaffRow, destination: Path, branch: str | KeepBranch, name: str) -> PendingRename:
    """Record exact source and destination values before the staff rename."""
    if isinstance(row.worktree, staff.WorktreeUnfilled):
        raise RenameRefused(f"{row.id}: no unit worktree")
    if (pending := pending_rename(row.id)) is not None:
        raise RenameRefused(f"{row.name}: finish the pending rename to {pending.name}")
    source = row.worktree.path.expanduser().resolve()
    destination = destination.expanduser().resolve()
    if isinstance(managed := worktree_destination(source, source), ManagedWorktreeDestination):
        destination = build_folders.worktree_path(managed.repo, name, managed.short_name).resolve()
        require_move_destination(staff.snapshot(), row, destination)
        if source.parent != destination.parent:
            unit_folder_rename(source, destination).check_available()
    checkout = move_checkout(staff.snapshot(), row)
    source_branch = checked_out_branch(checkout) if checkout.exists() else ""
    target_branch = branch if isinstance(branch, str) else source_branch
    branch_change = isinstance(branch, str) and branch != source_branch
    pending = PendingRename(source, destination, source_branch, target_branch, name, branch_change)
    save_rename(row.id, pending)
    return pending


def save_rename(unit: staff.StaffId, pending: PendingRename) -> None:
    write_json(rename_move_path(unit), {
        "kind": "rename", "name": pending.name, "source": str(pending.source), "destination": str(pending.destination),
        "source_branch": pending.source_branch, "branch": pending.branch, "branch_change": pending.branch_change,
        "director_live_at_move": pending.director_live_at_move})


def current_rename(row: staff.StaffRow, pending: PendingRename) -> PendingRename:
    """Use the current staff path after a separate folder move."""
    if (not isinstance(row.worktree, staff.PresentWorktree) or row.name != pending.name
            or row.worktree.machine != remote.local_machine()):
        return pending
    folder = row.worktree.path.expanduser().resolve()
    if folder in (pending.source, pending.destination) or not folder.is_dir():
        return pending
    return pending._replace(source=folder, destination=folder)


def rename_unstarted(record: staff.StaffSnapshot, row: staff.StaffRow, pending: PendingRename,
                     *, relocated: bool = False) -> bool:
    """Check the original request or its remaining branch change after a folder move."""
    if (isinstance(row.worktree, staff.WorktreeUnfilled)
            or row.worktree.path.expanduser().resolve() != pending.source
            or not relocated and exists(pending.destination)):
        return False
    checkout = move_checkout(record, row)
    return (checkout == pending.source and checkout.exists()
            and checked_out_branch(checkout) == pending.source_branch
            and not _worktree_lock(checkout).exists())


def rename_observation(record: staff.StaffSnapshot, row: staff.StaffRow,
                       pending: PendingRename) -> tuple[Path, str]:
    """Accept only the recorded folder paths and branch names."""
    if isinstance(row.worktree, staff.WorktreeUnfilled):
        raise RenameRefused(f"{row.name}: the pending rename has no staff worktree")
    location = row.worktree.path.expanduser().resolve()
    if location not in (pending.source, pending.destination):
        raise RenameRefused(f"{row.name}: pending rename to {pending.name} found staff path {location}")
    checkout = move_checkout(record, row)
    if checkout not in (pending.source, pending.destination):
        raise RenameRefused(f"{row.name}: pending rename to {pending.name} found folder {checkout}")
    branch = checked_out_branch(checkout) if checkout.exists() else ""
    # Records made without a checkout leave both branch values empty.
    if (not checkout.exists() and isinstance(row.worktree, staff.RemovedWorktree)
            and isinstance(row.worktree.branch, staff.ParkedBranch) and (pending.source_branch or pending.branch)):
        branch = row.worktree.branch.value
    if branch not in (pending.source_branch, pending.branch):
        raise RenameRefused(f"{row.name}: pending rename to {pending.name} found branch {branch!r} at {checkout}")
    if not checkout.exists() and not isinstance(row.worktree, staff.RemovedWorktree):
        raise RenameRefused(f"{row.name}: pending rename to {pending.name} found no folder at {checkout}")
    return checkout, branch


def rename_complete(record: staff.StaffSnapshot, row: staff.StaffRow, pending: PendingRename) -> bool:
    checkout, branch = rename_observation(record, row, pending)
    if (isinstance(row.worktree, staff.WorktreeUnfilled)
            or row.worktree.path.expanduser().absolute() != pending.destination
            or checkout != pending.destination or branch != pending.branch):
        return False
    if not checkout.exists():
        return isinstance(row.worktree, staff.RemovedWorktree)
    return not move_locked(row.id, checkout)


def rename_notice_path(identity: staff.StaffId) -> Path:
    """Select the delivery state for one unit."""
    root = Path(os.environ.get("SHOWRUNNER_STATE_DIR") or Path.home() / ".local/state/showrunner")
    return root / identity / "rename-notices.json"


def _report_live_move(row: staff.StaffRow, source: Path, destination: Path) -> None:
    """Print the restart command and prepare one delivery for each member."""
    print(f"{row.name}: the folder moved while its session runs; when it is idle, run agents restart --all --only {row.id}", flush=True)
    path = rename_notice_path(row.id)
    if not path.exists():
        return
    fields = json_object(read_json(path))
    if "moved_text" in fields:
        return
    members = [row, *staff.snapshot().children(row.id, "worker")]
    fields["key"] = f"{fields['key']}:move"
    fields["pending"] = [str(member.id) for member in members]
    fields["moved_text"] = (
        f"The unit director is now named {row.name}. "
        f"The unit folder moved from {source} to {destination}. "
        "The old path is gone. Use the new path for each command and each file. "
        "Do not create the old folder again. "
        "Continue your work in the new folder. "
        f"Only the director needs a restart, one time. Run agents restart --all --only {row.id} to restart it. "
        "If the director's session already started in the new folder, the restart is complete: ask for no restart. "
        "The agent that ran the rename runs it while the director is idle. No member restarts its own session. "
        "If the director ran the rename, or has no restart when its current work ends, "
        "the director asks its showrunner to run that command.")
    write_json(path, fields)


def _stopped_or_restarted(row: staff.StaffRow, destination: Path) -> bool:
    """Only a complete observation can cancel the saved restart request."""
    from scripts.agents import restart

    try:
        observed = herdr.read_conversation(str(row.current_session))
        if isinstance(observed, herdr.StoppedConversation):
            return not restart.live_members([row], staff.snapshot())
        if isinstance(observed, herdr.LiveConversation) and len(observed.pids) == 1:
            starts = worktree_links.live_session_starts()
            if not starts.unreadable and any(
                    start.pid == observed.pids[0] and start.identity == row.current_session
                    and start.paths == (destination,) for start in starts.sessions):
                return True
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError):
        pass
    return False


def finish_rename(row: staff.StaffRow, pending: PendingRename) -> bool:
    """Clear recovery after the recorded move and any required push."""
    record = staff.snapshot()
    if not rename_complete(record, row, pending):
        return False
    _finish_rename_push(record, row, pending, pending.destination)
    if (isinstance(row.worktree, staff.RemovedWorktree) and pending.branch
            and row.worktree.branch != staff.ParkedBranch(pending.branch)):
        _ = staff.set_worktree(row.id, replace(row.worktree, branch=staff.ParkedBranch(pending.branch)),
                              expected=row.worktree)
    if pending.destination.is_dir():
        _sync_worktree_branch(pending.destination, pending.branch)
    rename_move_path(row.id).unlink()
    return True


def _owner_git_checkout(doc: staff.LiveDoc | staff.WrappedDoc) -> Path:
    from scripts.production.production_doc import EnrolledPaths, ProductionPathsError, resolve_production_paths

    try:
        paths = resolve_production_paths(doc.path)
    except ProductionPathsError as error:
        raise RenameRefused(str(error)) from error
    return paths.integration if isinstance(paths, EnrolledPaths) else doc.path.parent

def continue_rename(row: staff.StaffRow, pending: PendingRename) -> bool:
    """Keep the old unit allocation lock until the rename record is cleared."""
    names = folder_publication_names(pending.source, pending.destination)
    with build_folders.hold_publication_names(names, wait=True), ExitStack() as allocation_locks:
        if (pending.director_live_at_move and pending.source != pending.destination
                and not (pending.source / ".git").exists() and pending.destination.is_dir()):
            if _stopped_or_restarted(row, pending.destination):
                notice = rename_notice_path(row.id)
                if notice.exists():
                    fields = json_object(read_json(notice))
                    recipients = fields.get("pending")
                    if "moved_text" in fields and isinstance(recipients, list) and str(row.id) in recipients:
                        fields["pending"] = [member for member in cast(list[object], recipients) if member != str(row.id)]
                        write_json(notice, fields)
            else:
                _report_live_move(row, pending.source, pending.destination)
        if rename_complete(staff.snapshot(), row, pending):
            if _renames_unit_folder(pending.source, pending.destination):
                transaction = unit_folder_rename(pending.source, pending.destination)
                _ = allocation_locks.enter_context(transaction.hold_copy_allocations())
            return finish_rename(row, pending)
        changed = move_idle_folder(row.id, pending.destination, branch=pending.branch,
                                   allocation_locks=allocation_locks)
        if (current := staff.snapshot().by_id(row.id)) is None:
            raise RenameRefused(f"{row.id}: the staff row is unavailable after the rename")
        return finish_rename(current, pending) or changed


def _finish_rename_push(record: staff.StaffSnapshot, row: staff.StaffRow,
                        pending: PendingRename, checkout: Path) -> None:
    """Push only when the recorded request changes the branch name."""
    if not pending.branch_change:
        return
    try:
        if not checkout.exists():
            owner = record.parent_of(row)
            if (owner is None or not isinstance(owner.doc, (staff.LiveDoc, staff.WrappedDoc))
                    or owner.doc.machine != remote.local_machine()):
                raise RenameRefused("the owner's repository is unavailable")
            checkout = _owner_git_checkout(owner.doc)
        tip = branch_tip(checkout, pending.branch)
        if not tip:
            raise RenameRefused("the local destination branch is unavailable")
        _push_moved_branch(checkout, pending.branch)
        if remote_tip(checkout, pending.branch) != tip or branch_tip(checkout, pending.branch) != tip:
            raise RenameRefused("origin does not have the destination tip")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        detail = " ".join(str(error).splitlines())
        raise RenameRefused(f"branch {pending.branch}: push is unfinished: {detail}") from error


def _report_stopped_members(members: Iterable[staff.StaffRow], live: set[staff.StaffId]) -> None:
    """Report members that were not running before the move; the move starts and stops none."""
    idle = 0
    for member in members:
        if member.id in live:
            continue
        if base_kind(member.kind) == "worker":
            idle += 1
        else:
            print(f"info: {member.name}: was already stopped; agents restart --only {member.id}")
    if idle:
        noun = "worker" if idle == 1 else "workers"
        print(f"info: {idle} idle {noun} not running; a dispatch starts them")


def _check_move_deadline() -> None:
    """Start no operation after the shared deadline."""
    if time.monotonic() >= worker_lifecycle.effective_deadline():
        raise worker_lifecycle.OperationDeadlineExpired("folder move deadline expired")


def _move_timeout(key: str) -> float:
    """Use the configured limit within the current operation deadline."""
    limit = conf.read("production").number(key)
    remaining = worker_lifecycle.effective_deadline() - time.monotonic()
    if remaining <= 0:
        raise worker_lifecycle.OperationDeadlineExpired("folder move deadline expired")
    return min(limit, remaining)


def _wait_folder_rows(observe: Callable[[], set[staff.StaffId]], wanted: set[staff.StaffId], *, running: bool) -> bool:
    """Accept observations only within the configured operation limit."""
    key = "rename_live_wait_seconds" if running else "rename_run_stop_wait_seconds"
    try:
        deadline = min(worker_lifecycle.effective_deadline(), time.monotonic() + _move_timeout(key))
    except worker_lifecycle.OperationDeadlineExpired:
        return False
    with worker_lifecycle.operation_deadline(deadline=deadline):
        while True:
            if time.monotonic() >= deadline:
                return False
            if not wanted:
                return True
            live = observe()
            if time.monotonic() >= deadline:
                return False
            settled = wanted <= live if running else wanted.isdisjoint(live)
            if settled:
                return True
            poll = _move_timeout("rename_poll_seconds")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(poll, remaining))


def _worktree_lock(folder: Path) -> Path:
    """Locate the native Git lock without copying a worktree path."""
    return checkout_folders(folder).git_dir / "locked"


def _recoverable_folder(record: staff.StaffSnapshot, row: staff.StaffRow, destination: Path) -> bool:
    """Require the owner's repository and the fixed staff identity in Git."""
    owner = record.parent_of(row)
    if (owner is None or not isinstance(owner.doc, (staff.LiveDoc, staff.WrappedDoc))
            or owner.doc.machine != remote.local_machine() or not (destination / ".git").is_file()):
        return False
    try:
        repository = checkout_folders(_owner_git_checkout(owner.doc)).common_dir
        target = checkout_folders(destination)
        identity = target.git_dir / "locked"
        return (repository == target.common_dir and identity.parent.parent == repository / "worktrees"
                and identity.read_text().strip() == f"staff:{row.id}" and target.toplevel == destination)
    except (RenameRefused, OSError):
        return False


def move_checkout(record: staff.StaffSnapshot, row: staff.StaffRow) -> Path:
    """Find an interrupted move through its native Git lock."""
    if isinstance(row.worktree, staff.WorktreeUnfilled):
        raise ValueError(f"{row.id}: no unit worktree")
    folder = row.worktree.path.expanduser().resolve()
    if folder.exists():
        return folder
    owner = record.parent_of(row)
    if (owner is not None and isinstance(owner.doc, (staff.LiveDoc, staff.WrappedDoc))
            and owner.doc.machine == remote.local_machine()):
        found = [Path(line.removeprefix("worktree ")).resolve()
                 for line in git(_owner_git_checkout(owner.doc), "worktree", "list", "--porcelain").splitlines()
                 if line.startswith("worktree ")]
        matching = [path for path in found if _recoverable_folder(record, row, path)]
        if len(matching) == 1:
            return matching[0]
    return folder


@dataclass(frozen=True)
class ManagedWorktreeDestination:
    """A destination in the configured source layout."""

    repo: str
    unit: str
    short_name: str
    path: Path


class LegacyWorktreeDestination(Enum):
    """A pre-switch worktree keeps its legacy move path."""

    LEGACY = "legacy destination"


def worktree_destination(source: Path, destination: Path) -> ManagedWorktreeDestination | LegacyWorktreeDestination:
    """Validate the new source path for a move into or within the managed layout."""
    root = copy_record.worktree_root()
    source_parts = source.relative_to(root).parts if source.is_relative_to(root) else ()
    parts = destination.relative_to(root).parts if destination.is_relative_to(root) else ()
    if len(parts) == 3:
        repo, unit, short_name = parts
        if len(source_parts) == 3 and source_parts[0] != repo:
            raise RenameRefused(f"{destination}: the repository folder must be {source_parts[0]}")
        try:
            expected = build_folders.worktree_path(repo, unit, short_name)
            if expected.resolve() == destination:
                return ManagedWorktreeDestination(repo, unit, short_name, destination)
        except build_folders.InvalidFolderForm as error:
            raise RenameRefused(str(error)) from error
    if len(source_parts) == 3:
        raise RenameRefused(f"{destination}: expected a managed worktree path under {root}")
    return LegacyWorktreeDestination.LEGACY


class NoCheckoutMove(Enum):
    """A branch or staff update needs no folder move."""

    STAYS = "same checkout"


WorktreeMove = Callable[[Path, str, str, str], Path]


class UnitFolderRename(Protocol):
    """Move every checkout and build folder for one unit."""

    def check_available(self) -> None: ...

    def hold_copy_allocations(self) -> AbstractContextManager[None]: ...

    def hold_outputs(self, *, journal: Path | None = None) -> AbstractContextManager[None]: ...

    def finish(self, *, director_pids: frozenset[int] = worktree_links.NO_LIVE_DIRECTOR) -> None: ...


def unit_folder_rename(old: Path, new: Path) -> UnitFolderRename:
    """Load the whole-unit transaction at the Track A API boundary."""
    module = import_module("scripts.worktree.worktrees")
    try:
        make_rename = cast(Callable[[Path, Path], UnitFolderRename | None], module.unit_folder_rename)
    except AttributeError as error:
        raise RenameRefused("managed unit renames require worktrees.py unit_folder_rename") from error
    transaction = make_rename(old, new)
    if transaction is None:
        raise RenameRefused(f"{old}: cannot rename its unit folder to {new}")
    return transaction


def managed_move_api() -> WorktreeMove:
    """Load the Track A move entry point before changing a checkout."""
    module = import_module("scripts.worktree.worktrees")
    try:
        return cast(WorktreeMove, module.move_worktree)
    except AttributeError as error:
        raise RenameRefused("managed worktree moves require worktrees.py move_worktree") from error


def move_managed_checkout(move_worktree: WorktreeMove, source: Path, checkout: Path,
                          destination: ManagedWorktreeDestination) -> Path:
    """Move the checkout and confirm that Git keeps the same worktree entry."""
    git_dir = checkout_folders(checkout).git_dir
    moved = move_worktree(source, destination.repo, destination.unit, destination.short_name).resolve()
    if moved != destination.path or checkout_folders(moved).git_dir != git_dir:
        raise RenameRefused(f"{moved}: the moved checkout has a different Git entry or path")
    return moved


def prepare_checkout_move(source: Path, checkout: Path, destination: Path,
                          layout: ManagedWorktreeDestination | LegacyWorktreeDestination) -> Callable[[], Path]:
    """Prepare the move before changing sessions or worktree locks."""
    if isinstance(layout, ManagedWorktreeDestination):
        if build_folders.repo_word(checkout) != layout.repo:
            raise RenameRefused(f"{destination}: the repository folder differs from the origin")
        move_worktree = managed_move_api()
        return lambda: move_managed_checkout(move_worktree, source, checkout, layout)

    identity = FolderIdentity.read(checkout)
    return lambda: relocate_linked_checkout(checkout, destination, identity)


def relocate_linked_checkout(checkout: Path, destination: Path, identity: FolderIdentity) -> Path:
    """Move the checked folder only."""
    from scripts.worktree import worktrees

    with build_folders.hold_checkout_publication(checkout, destination):
        try:
            worktrees.relocate_linked_checkout(checkout, destination, identity,
                                               timeout=_move_timeout("rename_command_timeout_seconds"))
        except worktrees.Refused as error:
            raise RenameRefused(str(error)) from error
    return destination


def repair_interrupted_move(unit: staff.StaffId, source: Path, destination: Path) -> None:
    """Repair Git after a stopped move, so that the rerun can read the checkout. The caller holds both names."""
    from scripts.worktree import worktrees

    try:
        worktrees.repair_interrupted_move(source, destination, f"staff:{unit}",
                                          timeout=_move_timeout("rename_command_timeout_seconds"))
    except worktrees.Refused as error:
        raise RenameRefused(str(error)) from error


def require_move_destination(record: staff.StaffSnapshot, row: staff.StaffRow, destination: Path) -> None:
    """Refuse an occupied destination before a caller changes displays or sessions."""
    if isinstance(row.worktree, staff.WorktreeUnfilled):
        raise ValueError(f"{row.id}: no unit worktree")
    old = row.worktree.path.expanduser().resolve()
    _ = worktree_destination(old, destination)
    if old != destination and exists(destination):
        if exists(old) or not _recoverable_folder(record, row, destination):
            raise RenameRefused(f"destination already exists: {destination}")


def move_locked(unit: staff.StaffId, folder: Path) -> bool:
    """Read the fixed unit identity from the native Git worktree lock."""
    lock = _worktree_lock(folder)
    return lock.exists() and lock.read_text().strip() == f"staff:{unit}"


def _lock_move(folder: Path, unit: staff.StaffId) -> bool:
    """Keep only the fixed unit identity in Git during a folder move."""
    lock = _worktree_lock(folder)
    if lock.exists():
        if lock.read_text().strip() != f"staff:{unit}":
            raise RenameRefused(f"worktree is locked: {folder}")
        return False
    _ = git(folder, "worktree", "lock", "--reason", f"staff:{unit}", str(folder))
    return True


def _unlock_move(folder: Path, unit: staff.StaffId) -> bool:
    """Release only this unit's native lock after a move or an early refusal."""
    lock = _worktree_lock(folder)
    if not lock.exists() or lock.read_text().strip() != f"staff:{unit}":
        return False
    _ = git(folder, "worktree", "unlock", str(folder))
    return True


def _unlock_ended_move(folder: Path, unit: staff.StaffId) -> None:
    """Release the lock without hiding the error that ended the move. The next run accepts a lock that stays."""
    try:
        _ = _unlock_move(folder, unit)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"unit_move: anomaly: {folder}: the Git lock stays. Run the same move again to remove it: {error}",
              file=sys.stderr)


def move_folder(unit: staff.StaffId, destination: Path, *, branch: str | KeepBranch = KeepBranch.CURRENT) -> bool:
    """Move a unit through the existing command API."""
    return _move_folder(unit, destination, branch=branch)


class FolderMoveRuns(NamedTuple):
    """The saved paths that a folder move must preserve."""
    run_folders: tuple[Path, ...]
    dispatch_records: tuple[Path, ...]
    supervisor_records: tuple[Path, ...]
    unit_run_folders: tuple[Path, ...]


def folder_move_runs(row: staff.StaffRow, record: staff.StaffSnapshot) -> FolderMoveRuns:
    members = {row.id, *(member.id for member in record.children(row.id, "worker"))}
    runs: set[Path] = set()
    unit_runs_owned: set[Path] = set()
    dispatches: set[Path] = set()
    for member in record.rows:
        if isinstance(member.run, staff.OpenRun):
            runs.add(member.run.path.resolve())
            if member.id in members:
                unit_runs_owned.add(member.run.path.resolve())
        link = staff.record_path().parent / "dispatches" / str(member.id)
        if exists(link):
            path = link.resolve()
            dispatches.add(path)
            if member.id in members:
                unit_runs_owned.add(path.parent)
    runs.update(path.parent for path in dispatches)
    paths = {path for run in unit_runs.run_folders()
             for path in (run / worker_lifecycle.DETACHED_RUNS_DIR).glob("*.json")}
    paths.update(path for run in runs for path in (run / worker_lifecycle.DETACHED_RUNS_DIR).glob("*.json"))
    return FolderMoveRuns(tuple(sorted(runs)), tuple(sorted(dispatches)), tuple(sorted(paths)), tuple(sorted(unit_runs_owned)))


def require_outside_run_paths(runs: FolderMoveRuns, folder: Path) -> None:
    """Refuse a move before it makes saved run paths unreachable."""
    for path in (*runs.dispatch_records, *runs.run_folders, *runs.supervisor_records):
        if path.resolve().is_relative_to(folder):
            raise RenameRefused(f"run path is inside the worktree: {path.resolve()}")


class DirectorMoveProcesses(NamedTuple):
    """Keep the proved director and its pane ancestors through one folder move."""
    roots: frozenset[int]
    pane_ancestors: frozenset[int]


class DirectorMoveRead(Enum):
    CURRENT = "read the director processes"


def _director_move_processes(row: staff.StaffRow) -> DirectorMoveProcesses:
    roots: frozenset[int] = frozenset()
    try:
        observed = herdr.read_conversation(str(row.current_session))
        if isinstance(observed, herdr.LiveConversation) and len(observed.pids) == 1:
            pid = observed.pids[0]
            if pane_reader.native_process(pid, observed.kind).current_identity == row.current_session:
                roots = frozenset({pid})
                place = pane_reader.herdr_place_of(pid)
                if isinstance(place, herdr.HerdrPlace):
                    shell = pane_record.pane_shell_pid(place)
                    ancestors: set[int] = set()
                    while pid > 1 and pid not in ancestors:
                        ancestors.add(pid)
                        if pid == shell:
                            return DirectorMoveProcesses(roots, frozenset(ancestors))
                        pid = pane_record.process_parent(pid)
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError):
        pass
    return DirectorMoveProcesses(roots, frozenset())


def _has_children(pid: int) -> bool:
    if sys.platform == "darwin":
        return any(process.parent == pid for process in pane_reader.darwin_processes())
    tasks = pane_reader.proc_root() / str(pid) / "task"
    return any((task / "children").read_text().split() for task in tasks.iterdir())


def _retained_worker_panes(row: staff.StaffRow) -> frozenset[str]:
    """Read the panes that keep a stopped worker of this unit."""
    from scripts.herdr import worker_panes

    states = worker_panes.observe_parents([row], staff.snapshot())
    return frozenset(state.pane for state in states.get(row.id, []) if isinstance(state, worker_panes.StoppedWorker))


def _idle_retained_pane_shell(pid: int, row: staff.StaffRow, worker_panes: Callable[[], frozenset[str]]) -> bool:
    """Accept only the idle shell of this director or a retained worker."""
    try:
        place = pane_reader.herdr_place_of(pid)
        if not isinstance(place, herdr.HerdrPlace) or pane_record.pane_shell_pid(place) != pid or _has_children(pid):
            return False
        if place.pane in worker_panes():
            return True
        entry = pane_record.read(place.session).get(place.pane)
        return entry is not None and pane_launch.reference_id(entry) in (row.id, row.current_session)
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError):
        return False


def _process_name(pid: int) -> str:
    """Name a process and, when it is known, its pane."""
    try:
        place = pane_reader.herdr_place_of(pid)
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError):
        return f"process {pid}"
    return f"process {pid} in pane {place.pane}" if isinstance(place, herdr.HerdrPlace) else f"process {pid}"


def move_processes_inside(row: staff.StaffRow, folder: Path, *,
                          preserved_workers: Iterable[staff.StaffRow] = (),
                          director: DirectorMoveProcesses | DirectorMoveRead = DirectorMoveRead.CURRENT) -> list[int]:
    """Keep worker trees blocking while excluding the caller, the proved director pane chain and idle retained pane shells."""
    processes = processes_inside(folder)
    if not processes:
        return []
    parents: dict[int, int] = {}

    def ancestors(pid: int) -> set[int]:
        found: set[int] = set()
        while pid > 1 and pid not in found:
            found.add(pid)
            try:
                if pid not in parents:
                    parents[pid] = pane_record.process_parent(pid)
                pid = parents[pid]
            except (OSError, ValueError, subprocess.SubprocessError):
                break
        return found

    caller = ancestors(os.getpid())
    director = _director_move_processes(row) if isinstance(director, DirectorMoveRead) else director
    workers: set[int] = set()
    for member in preserved_workers:
        try:
            observed = herdr.read_conversation(str(member.current_session))
        except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError):
            continue
        if isinstance(observed, herdr.UnknownConversation):
            continue
        if isinstance(observed, herdr.LiveConversation):
            for pid in observed.pids:
                try:
                    if pane_reader.native_process(pid, observed.kind).current_identity != member.current_session:
                        continue
                except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError):
                    pass
                workers.add(pid)
    retained: list[frozenset[str]] = []

    def retained_panes() -> frozenset[str]:
        if not retained:
            retained.append(_retained_worker_panes(row))
        return retained[0]

    blocking: list[int] = []
    for pid in processes:
        lineage = ancestors(pid)
        if workers.intersection(lineage):
            blocking.append(pid)
            continue
        if pid in caller or pid in director.pane_ancestors:
            continue
        if not director.roots.intersection(lineage) and not _idle_retained_pane_shell(pid, row, retained_panes):
            blocking.append(pid)
    return blocking


def running_work(row: staff.StaffRow, record: staff.StaffSnapshot, folder: Path,
                 runs: FolderMoveRuns, processes: Iterable[int]) -> tuple[str, ...]:
    """Name running processes and detached commands for moves and renames."""
    from scripts.worktree.worktree_records import resolve_saved_path

    workers = record.children(row.id, "worker")
    names: list[str] = []
    released_launchers: set[int] = set()
    processes = tuple(processes)
    members = {row.id, *(member.id for member in workers)}
    canonical = folder.resolve()
    spellings = [str(canonical)]
    if not isinstance(row.worktree, staff.WorktreeUnfilled):
        recorded = row.worktree.path.expanduser()
        if recorded.resolve() == canonical and recorded != canonical:
            spellings.append(str(recorded))
    names_pattern = "|".join(map(re.escape, spellings))
    folder_path = re.compile(r"(?<![\w./-])(?:" + names_pattern + r")(?=$|[/\s'\";|&<>])")
    for path in runs.supervisor_records:
        try:
            fields = worker_lifecycle.read_json_object(path)
        except (OSError, ValueError):
            continue
        pid = fields.get("pid")
        member = fields.get("staff_id")
        command = fields.get("command")
        command_inside = (isinstance(command, list)
            and any(isinstance(argument, str) and folder_path.search(argument) is not None
                    for argument in cast(list[object], command)))
        cwd = fields.get("cwd")
        cwd_inside = (isinstance(cwd, str) and bool(cwd)
                      and resolve_saved_path(Path(cwd).expanduser()).resolve().is_relative_to(canonical))
        if (isinstance(pid, int)
                and (path.parent.parent.resolve() in runs.unit_run_folders
                     or isinstance(member, str) and member in members or command_inside or cwd_inside)
                and detached_run_process.supervises(pid, path)):
            if fields.get("copies_source_released") is True:
                released_launchers.add(pid)
                command_pid = fields.get("command_pid")
                if isinstance(command_pid, int) and command_pid in processes:
                    started = process_start.process_start(command_pid)
                    if isinstance(started, process_start.Started) and started.start == fields.get("command_started"):
                        released_launchers.add(command_pid)
                continue
            label = str(fields.get("label") or path.stem)
            names.append(" ".join(label.splitlines()))
    names.extend(_process_name(pid) for pid in processes if pid not in released_launchers)
    return tuple(names)


def worktree_busy(row: staff.StaffRow, record: staff.StaffSnapshot, folder: Path,
                  director: DirectorMoveProcesses) -> bool:
    """Require live process evidence before a rename defers its move."""
    processes = move_processes_inside(row, folder, director=director, preserved_workers=record.children(row.id, "worker"))
    return bool(running_work(row, record, folder, folder_move_runs(row, record), processes))


def hold_snapshot_inputs(paths: Iterable[Path], locks: ExitStack) -> bool:
    """Keep new source snapshots out of the checkouts during a rename."""
    held: set[Path] = set()
    for path in paths:
        if path.is_symlink() or not os.path.lexists(path / ".git"):
            continue
        git_dir = checkout_folders(path).git_dir
        if git_dir in held:
            continue
        if not locks.enter_context(build_folders.checkout_snapshot_lock(git_dir, moving=True)):
            return False
        held.add(git_dir)
    return True


class AllocationLockScope(Enum):
    MOVE_ONLY = "release after the folder move"


class NoUnitFolderRename(Enum):
    NOT_REQUIRED = "keep the unit folder"


def _renames_unit_folder(source: Path, destination: Path) -> bool:
    return (source.parent != destination.parent
            and isinstance(worktree_destination(source, source), ManagedWorktreeDestination))


def folder_publication_names(source: Path, destination: Path) -> tuple[build_folders.PublicationName, ...]:
    registrations: list[Path] = []
    if (moved := git_files.moved_checkout(source, destination)) is not None:
        registrations.append(moved.registration)
    else:
        for path in (source, destination):
            if path.is_dir():
                with suppress(git_files.NotACheckout):
                    registrations.append(git_files.locate(path).git_dir)
    names = (*build_folders.checkout_publication_names(source), *build_folders.checkout_publication_names(destination),
             *build_folders.path_change_names((source, destination)))
    stores = build_folders.path_change_names(registrations)
    if _renames_unit_folder(source, destination):
        parents = tuple(build_folders.PublicationName(name.root, name.path.parent) for name in names
                        if name.path.parent != name.root)
        return tuple(dict.fromkeys((*names, *parents, *stores)))
    return tuple(dict.fromkeys((*names, *stores)))


def _showrunner_move_source(row: staff.StaffRow) -> Path:
    doc = row.doc
    if not isinstance(doc, staff.LiveDoc):
        raise RenameRefused(f"{row.name}: move-folder requires a live production document")
    if doc.machine != remote.local_machine():
        raise RenameRefused(f"{row.name}: run move-folder on {doc.machine}")
    absent = next((folder for folder in reversed(doc.path.parents) if not folder.exists()), None)
    if absent is not None:
        # A stopped move took the checkout away. The highest absent folder is its former path.
        return absent
    try:
        return session_staff.showrunner_folder(doc.path)
    except production_doc.Refusal as error:
        raise RenameRefused(str(error)) from error


def _unit_move_source(row: staff.StaffRow | None, pending: PendingRename | None) -> Path | None:
    if pending is not None:
        return pending.source
    if row is not None:
        if base_kind(row.kind) == "showrunner":
            return _showrunner_move_source(row)
        if isinstance(row.worktree, (staff.PresentWorktree, staff.RemovedWorktree)):
            return row.worktree.path
    return None


def _unit_move_publication_names(source: Path | None, destination: Path) -> frozenset[build_folders.PublicationName]:
    if source is None:
        return frozenset(build_folders.checkout_publication_names(destination))
    return frozenset(folder_publication_names(source, destination))


def move_idle_folder(
    unit: staff.StaffId, destination: Path, *, branch: str | KeepBranch,
    allocation_locks: ExitStack | AllocationLockScope = AllocationLockScope.MOVE_ONLY,
) -> bool:
    """Move the folder and branch without changes to the session."""
    destination = destination.expanduser().resolve()
    held_source = _unit_move_source(staff.snapshot().by_id(unit), pending_rename(unit))
    names = _unit_move_publication_names(held_source, destination)
    with (build_folders.hold_publication_names(names, wait=True),
          worker_lifecycle.operation_deadline(timeout=_move_timeout("rename_command_timeout_seconds")),
          staff.row_operation(str(unit)), ExitStack() as move_locks):
        _check_move_deadline()
        record = staff.snapshot()
        row = record.by_id(unit)
        if row is None or base_kind(row.kind) != "unit" or isinstance(row.worktree, staff.WorktreeUnfilled):
            raise ValueError(f"{unit}: rename requires a unit with a worktree")
        location = row.worktree
        if location.machine != remote.local_machine():
            raise ValueError(f"{unit}: run rename on {location.machine}")
        pending = pending_rename(unit)
        current_source = _unit_move_source(row, pending)
        if current_source != held_source or _unit_move_publication_names(current_source, destination) != names:
            raise RenameRefused(f"{row.name}: the unit location changed during move lock acquisition")
        if pending is not None:
            if destination != pending.destination or branch != pending.branch or row.name != pending.name:
                raise RenameRefused(f"{row.name}: finish the pending rename to {pending.name}")
        source = pending.source if pending is not None else location.path.expanduser().absolute()
        old = source.resolve()
        repair_interrupted_move(unit, old, destination)
        folder = rename_observation(record, row, pending)[0] if pending is not None else old if old.exists() else destination
        require_move_destination(record, row, destination)
        managed = worktree_destination(old, destination)
        if isinstance(managed, ManagedWorktreeDestination) and managed.unit != row.name:
            raise RenameRefused(f"{destination}: the unit folder must be {row.name}")
        transaction = (unit_folder_rename(source, destination) if _renames_unit_folder(source, destination)
                       else NoUnitFolderRename.NOT_REQUIRED)
        rename_unit = not isinstance(transaction, NoUnitFolderRename)
        if not isinstance(transaction, NoUnitFolderRename):
            scope = move_locks if isinstance(allocation_locks, AllocationLockScope) else allocation_locks
            _ = scope.enter_context(transaction.hold_copy_allocations())
        use_paths = (source.parent, destination.parent) if rename_unit else (folder,)
        inputs = (tuple(child for path in use_paths if path.is_dir() for child in path.iterdir())
                  if rename_unit else use_paths)
        director = _director_move_processes(row)
        if (not hold_snapshot_inputs(inputs, move_locks)
                or any(worktree_busy(row, record, path, director) for path in use_paths)):
            print(f"{row.name}: folder and branch kept while work runs in the worktree; rerun rename when idle")
            return False

        def scan_members() -> set[staff.StaffId]:
            from scripts.agents import restart

            live = {member.id for member in restart.live_members(members, record)}
            if director.roots:
                live.add(row.id)
            return live

        members = [row, *record.children(row.id, "worker")]
        moving_checkout = source != destination and folder == source and folder.is_dir()
        before_move = scan_members() if moving_checkout else None
        if (pending is not None and before_move is not None
                and pending.director_live_at_move != (row.id in before_move)):
            # Keep the output identities that the managed move adds to this record.
            journal = rename_move_path(unit)
            fields = json_object(read_json(journal))
            fields["director_live_at_move"] = row.id in before_move
            write_json(journal, fields)

        @contextmanager
        def report_move() -> Generator[None]:
            succeeded = False
            try:
                yield
                succeeded = True
            finally:
                if (before_move is not None and row.id in before_move and destination.is_dir()
                        and not (source / ".git").exists()):
                    try:
                        _report_live_move(row, source, destination)
                    except Exception as error:
                        if succeeded:
                            raise
                        detail = " ".join(str(error).splitlines())
                        print(f"anomaly: rename notice: {detail}", file=sys.stderr)

        if not isinstance(transaction, NoUnitFolderRename):
            with transaction.hold_outputs(journal=rename_move_path(unit) if pending is not None else None):
                if folder.exists():
                    git_dir = checkout_folders(folder).git_dir
                    _ = _lock_move(folder, unit)
                    with report_move():
                        transaction.finish(director_pids=director.roots)
                    if checkout_folders(destination).git_dir != git_dir:
                        raise RenameRefused(f"{destination}: the unit rename changed the Git worktree entry")
                else:
                    transaction.finish(director_pids=director.roots)
            folder = destination
            current = staff.authority_snapshot().by_id(unit)
            if current is None or current.worktree not in (location, replace(location, path=destination)):
                raise RenameRefused(f"{row.name}: the staff worktree changed during the unit rename")
            location = current.worktree
        if not folder.exists():
            updated = location
            if isinstance(location, staff.RemovedWorktree):
                updated = replace(location, path=destination)
                if pending is not None and pending.branch:
                    _finish_rename_push(record, row, pending, folder)
                    updated = replace(updated, branch=staff.ParkedBranch(pending.branch))
            changed = updated != location
            if changed:
                _ = staff.set_worktree(unit, updated, expected=location)
            if pending is not None and pending.branch and old == destination:
                return changed
            missing = destination if isinstance(location, staff.RemovedWorktree) else old
            print(f"anomaly: folder is absent: {missing}", file=sys.stderr)
            return changed
        current_branch = checked_out_branch(folder)
        move_source = not rename_unit and (
            source != destination if isinstance(managed, ManagedWorktreeDestination) else folder != destination)
        complete = not move_source and old == destination and (isinstance(branch, KeepBranch) or current_branch == branch)
        if complete and not move_locked(unit, folder):
            if pending is not None:
                _finish_rename_push(record, row, pending, folder)
            elif isinstance(branch, str):
                _sync_and_push_moved_branch(folder, branch)
            return False
        live = before_move if before_move is not None else scan_members()
        if before_move is None and pending is not None and pending.director_live_at_move and folder == destination:
            live.add(row.id)
        _report_stopped_members(members, live)
        changed = rename_unit
        push_finished = False
        apply_move = (prepare_checkout_move(source, folder, destination, managed)
                      if move_source else NoCheckoutMove.STAYS)
        _ = _lock_move(folder, unit)
        moved_source = not move_source
        try:
            if not isinstance(apply_move, NoCheckoutMove):
                _check_move_deadline()
                with report_move():
                    folder = apply_move()
                moved_source = True
                changed = True
            current_branch = checked_out_branch(folder)
            if pending is not None and current_branch not in (pending.source_branch, pending.branch):
                raise RenameRefused(f"{row.name}: pending rename to {pending.name} found branch {current_branch!r} at {folder}")
            if isinstance(branch, str) and current_branch != branch:
                _ = git(folder, "branch", "-m", branch)
                changed = True
            if pending is not None:
                _finish_rename_push(record, row, pending, folder)
            elif isinstance(branch, str):
                _sync_and_push_moved_branch(folder, branch)
            push_finished = True
        finally:
            if isinstance(managed, LegacyWorktreeDestination) and not old.exists() and destination.exists():
                folder = destination
                moved_source = True
            if moved_source and folder == destination:
                updated = replace(location, path=destination)
                if isinstance(updated, staff.RemovedWorktree) and isinstance(branch, str) and branch and push_finished:
                    updated = replace(updated, branch=staff.ParkedBranch(checked_out_branch(folder)))
                if updated != location:
                    _check_move_deadline()
                    _ = staff.set_worktree(unit, updated, expected=location)
                    changed = True
        return _unlock_move(folder, unit) or changed


def _sync_worktree_branch(checkout: Path, branch: str) -> None:
    module = import_module("scripts.worktree.worktrees")
    sync_branch = cast(Callable[[Path, str], None], module.sync_worktree_branch)
    sync_branch(checkout, branch)


def _sync_and_push_moved_branch(checkout: Path, branch: str) -> None:
    _sync_worktree_branch(checkout, branch)
    _push_moved_branch(checkout, branch)


def _push_moved_branch(checkout: Path, branch: str) -> None:
    upstream = git(checkout, "for-each-ref", "--format=%(upstream:short)", f"refs/heads/{branch}")
    if upstream != f"origin/{branch}" or remote_tip(checkout, branch) != branch_tip(checkout, branch):
        _ = git(checkout, "push", "--set-upstream", "origin", f"{branch}:refs/heads/{branch}")


@dataclass(frozen=True)
class ShowrunnerTimerStop:
    path: Path
    enabled: bytes
    disabled: bytes

    def apply(self) -> None:
        actual = self.path.read_bytes()
        if actual == self.disabled:
            return
        if actual != self.enabled:
            raise RenameRefused(f"{self.path}: changed during the folder move")
        write_bytes_atomic(self.path, self.disabled)

    def restore(self, *, report: bool) -> None:
        actual = self.path.read_bytes()
        if actual == self.enabled:
            return
        if actual != self.disabled:
            raise RenameRefused(f"{self.path}: changed during rollback")
        write_bytes_atomic(self.path, self.enabled)
        if report:
            print(f"restored {self.path}")


class CheckoutPathRewrite(NamedTuple):
    old: Path
    new: Path

    def rebase(self, path: Path) -> Path:
        return self.new / path.relative_to(self.old) if path.is_relative_to(self.old) else path


def _timer_fields(content: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in content.splitlines() if "=" in line)


def showrunner_timer_folders(row: staff.StaffRow) -> Generator[Path]:
    root = Path(os.environ.get("NOTIFIER_STATE_DIR") or Path.home() / ".local/state/notifier")
    names = {f"showrunner-{row.id}", f"bevy-upgrade-{row.id}"}
    targets = {f"session:{row.id}", f"session:{row.current_session}"}
    for config in sorted(root.glob("*/conf")):
        _check_move_deadline()
        if config.is_symlink() or config.parent.is_symlink():
            continue
        content = config.read_text(encoding="utf-8")
        if config.parent.name in names or _timer_fields(content).get("TARGET") in targets:
            yield config.parent


def _report_interrupted_showrunner_move(row: staff.StaffRow) -> None:
    """Give the commands for a session and timers that an earlier move could leave stopped."""
    message = (f"unit_move: anomaly: {row.name}: an earlier move stopped before its end. "
               + f"If the session is stopped, run agents restart --only {row.id}.")
    disabled: list[str] = []
    for folder in showrunner_timer_folders(row):
        state = folder / "state"
        fields = _timer_fields(state.read_text(encoding="utf-8")) if state.is_file() else {}
        if fields.get("ENABLED") == "0" and fields.get("PAUSED") != "1":
            disabled.append(folder.name)
    if disabled:
        message += " The move can have disabled these timers. To enable them, run " + "; ".join(
            f"~/.claude/scripts/message/notifier.sh resume {name}" for name in disabled)
    print(message, file=sys.stderr)


def stop_showrunner_timer(folder: Path, locks: ExitStack) -> Generator[ShowrunnerTimerStop]:
    """Hold the notifier's lock until the session resumes."""
    _check_move_deadline()
    lock = folder / "lock"
    if lock.is_symlink():
        raise RenameRefused(f"{lock}: expected a regular timer lock")
    handle = locks.enter_context(lock.open("a"))
    try:
        fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        raise RenameRefused(f"{folder.name}: the timer is busy; rerun when idle") from error
    state = folder / "state"
    if state.is_symlink():
        raise RenameRefused(f"{state}: expected a regular timer state file")
    before = state.read_bytes()
    enabled = _timer_fields(before.decode()).get("ENABLED")
    if enabled not in ("0", "1"):
        raise RenameRefused(f"{state}: the timer has no enabled state")
    if enabled == "1":
        after = re.sub(rb"(?m)^ENABLED=1(?=\r?$)", b"ENABLED=0", before)
        yield ShowrunnerTimerStop(state, before, after)


@dataclass(frozen=True)
class ShowrunnerFolderMove:
    source_doc: staff.LiveDoc
    destination_doc: staff.LiveDoc
    paths: CheckoutPathRewrite

    @classmethod
    def read(cls, row: staff.StaffRow, old: Path, destination: Path) -> ShowrunnerFolderMove:
        doc = row.doc
        if not isinstance(doc, staff.LiveDoc):
            raise RenameRefused(f"{row.name}: move-folder requires a live production document")
        if doc.machine != remote.local_machine():
            raise RenameRefused(f"{row.name}: run move-folder on {doc.machine}")
        interrupted = not exists(old) and exists(destination) and move_locked(row.id, destination)
        if not interrupted and not exists(old):
            raise RenameRefused(f"{doc.path}: absent, and {destination} holds no stopped move of {row.name}")
        folder = destination if interrupted else old
        document = CheckoutPathRewrite(old, folder).rebase(doc.path)
        lines = document.read_text(encoding="utf-8").splitlines()
        if isinstance(production_doc.optional_field(lines, MERGE_CHECKOUT_FIELD), production_doc.FieldPresent):
            raise RenameRefused(f"{row.name}: move-folder cannot move an enrolled showrunner's main checkout")
        if document.resolve(strict=True) != document:
            raise RenameRefused(f"{document}: use the production document's real path")
        checkout = checkout_folders(folder)
        if checkout.git_dir == checkout.common_dir:
            raise RenameRefused(f"{row.name}: move-folder requires a linked showrunner checkout")
        paths = CheckoutPathRewrite(old, destination)
        if folder != destination and exists(destination):
            raise RenameRefused(f"destination already exists: {destination}")
        return cls(doc, replace(doc, path=paths.rebase(doc.path)), paths)


@dataclass(frozen=True)
class ShowrunnerAdmissionReceipt:
    path: Path
    original: bytes

    def restore(self) -> None:
        with exclusive(self.path.with_suffix(".lock"), wait=False) as lock:
            if lock is not LockResult.ACQUIRED:
                raise RenameRefused(f"{self.path}: the admission receipt is busy")
            if self.path.read_bytes() != self.original:
                write_bytes_atomic(self.path, self.original)
                print(f"restored {self.path}")


class NoShowrunnerAdmissionReceipt(Enum):
    ABSENT = "no admission receipt"


@dataclass
class ShowrunnerMoveChanges:
    plan: ShowrunnerFolderMove
    row: staff.StaffRow
    git_dir: Path
    identity: FolderIdentity
    transcripts: worktree_links.TranscriptMoves
    timer_states: list[ShowrunnerTimerStop] = field(default_factory=list)
    receipt: ShowrunnerAdmissionReceipt | NoShowrunnerAdmissionReceipt = NoShowrunnerAdmissionReceipt.ABSENT

    def publish_doc(self) -> None:
        row = staff.set_doc(self.row.id, self.plan.destination_doc, expected=self.plan.source_doc)
        if isinstance(self.receipt, ShowrunnerAdmissionReceipt):
            self.finish_receipt(row, self.plan.destination_doc)

    def finish_receipt(self, row: staff.StaffRow, binding: staff.LiveDoc) -> None:
        try:
            document = production_doc.read_new_production(binding.path, row.name, log=row.showrunner_log)
            production_admission.require_admission(document.for_owner(row))
        except production_doc.Refusal as error:
            raise RenameRefused(str(error)) from error

    def restore(self) -> None:
        paths = self.plan.paths
        row = staff.snapshot().by_id(self.row.id)
        if row is None:
            raise RenameRefused(f"{self.row.name}: the staff row disappeared during rollback")
        if row.doc not in (self.plan.source_doc, self.plan.destination_doc):
            raise RenameRefused(f"{row.name}: the staff document changed during rollback")
        published = row.doc == self.plan.destination_doc
        if published and isinstance(self.receipt, ShowrunnerAdmissionReceipt):
            self.finish_receipt(row, self.plan.destination_doc)
            production_admission.prepare_document_rebind(row, self.plan.source_doc)
        if not paths.old.exists():
            if checkout_folders(paths.new).git_dir != self.git_dir:
                raise RenameRefused(f"{paths.new}: the Git worktree entry changed during rollback")
            _ = relocate_linked_checkout(paths.new, paths.old, self.identity)
            print(f"restored checkout {paths.old}")
        if checkout_folders(paths.old).git_dir != self.git_dir:
            raise RenameRefused(f"{paths.old}: the restored Git worktree entry differs")
        if published:
            row = staff.set_doc(row.id, self.plan.source_doc, expected=self.plan.destination_doc)
            if isinstance(self.receipt, ShowrunnerAdmissionReceipt):
                self.finish_receipt(row, self.plan.source_doc)
            print(f"restored staff doc {self.plan.source_doc.path}")
        if isinstance(self.receipt, ShowrunnerAdmissionReceipt):
            self.receipt.restore()

    def stop_timers(self, locks: ExitStack) -> None:
        for folder in showrunner_timer_folders(self.row):
            for state in stop_showrunner_timer(folder, locks):
                self.timer_states.append(state)
                state.apply()

    def resume_timers(self, *, rollback: bool = False) -> None:
        for state in self.timer_states:
            state.restore(report=rollback)

    def prepare(self) -> None:
        self.transcripts.apply()
        receipt = production_admission.admission_folder() / f"{self.row.id}.json"
        if receipt.exists():
            self.receipt = ShowrunnerAdmissionReceipt(receipt, receipt.read_bytes())
            production_admission.prepare_document_rebind(self.row, self.plan.destination_doc)


class UseRestartAccount(Enum):
    CURRENT = "use the shared restart account selection"


class StartMovedRow(Protocol):
    def __call__(self, row: staff.StaffRow, record: staff.StaffSnapshot, client: herdr.Herdr, *,
                 target_account: str | accounts.AccountSelection = "",
                 opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt = ...) -> str: ...


def ended_jobs_message(jobs: tuple[worktree_links.BackgroundJob, ...]) -> herdr.OpeningPrompt:
    """Tell a moved session which background tasks the move ended."""
    names = ", ".join(job.task for job in jobs)
    return herdr.OpeningPrompt(f"The folder move stopped this session and ended its background tasks {names}. "
                               + "Start each one again that you still need.")


SessionLaunch = Callable[[str, str], tuple[Literal["claude", "codex"], dict[str, str], list[str]]]


def showrunner_resume_account(row: staff.StaffRow, kind: Literal["claude", "codex"],
                              environment: dict[str, str]) -> accounts.AccountSelection:
    key = "CLAUDE_CONFIG_DIR" if kind == "claude" else "CODEX_HOME"
    if isinstance(row.home, staff.SessionHome):
        home = row.home.path
    elif saved := environment.get(key):
        home = Path(saved)
    else:
        raise RenameRefused(f"{row.name}: the native session's account is unavailable")
    if kind == "codex":
        return accounts.CodexWorkersAccount(agent_accounts.codex_home_role_label(home), home)
    return accounts.NamedAccount(accounts.claude_config_label(home), home)


def read_showrunner_account(row: staff.StaffRow, launch: SessionLaunch) -> accounts.AccountSelection:
    live = herdr.read_conversation(row.current_session)
    if isinstance(live, herdr.LiveConversation) and len(live.pids) == 1:
        process = pane_reader.native_process(live.pids[0], live.kind)
        if process.current_identity != row.current_session:
            raise RenameRefused(f"{row.name}: the native session changed before the move")
        key = "CLAUDE_CONFIG_DIR" if live.kind == "claude" else "CODEX_HOME"
        folder = process.environment.get(key)
        if not folder and (home := process.environment.get("HOME")):
            folder = str(Path(home) / (".claude" if live.kind == "claude" else ".codex"))
        if folder:
            row = replace(row, home=staff.SessionHome(Path(folder)))
        return showrunner_resume_account(row, live.kind, {})
    kind, environment, _arguments = launch(row.current_session, row.name)
    return showrunner_resume_account(row, kind, environment)


def _move_folder(unit: staff.StaffId, destination: Path, *, branch: str | KeepBranch = KeepBranch.CURRENT) -> bool:
    """Defer running work, then move the idle worktree and resume the director."""
    destination = destination.expanduser().resolve()
    held_source = _unit_move_source(staff.snapshot().by_id(unit), None)
    names = _unit_move_publication_names(held_source, destination)
    with ExitStack() as locks, ExitStack() as timing:
        _ = timing.enter_context(worker_lifecycle.operation_deadline(timeout=_move_timeout("rename_command_timeout_seconds")))
        _ = locks.enter_context(build_folders.hold_publication_names(names, wait=True))
        _ = locks.enter_context(staff.row_operation(str(unit)))
        _check_move_deadline()
        record = staff.snapshot()
        row = record.by_id(unit)
        if row is None or base_kind(row.kind) not in ("unit", "showrunner"):
            raise ValueError(f"{unit}: move-folder requires a unit or showrunner")
        pending = pending_rename(unit)
        current_source = _unit_move_source(row, None)
        if current_source != held_source or _unit_move_publication_names(current_source, destination) != names:
            raise RenameRefused(f"{row.name}: the unit location changed during move lock acquisition")
        if pending is not None and (base_kind(row.kind) != "unit" or row.name != pending.name):
            raise RenameRefused(f"{row.name}: finish the pending rename to {pending.name}")
        location = row.worktree
        if current_source is not None:
            repair_interrupted_move(unit, current_source, destination)
        showrunner = None
        if base_kind(row.kind) == "showrunner":
            assert current_source is not None
            showrunner = ShowrunnerFolderMove.read(row, current_source, destination)
        if showrunner is not None:
            source = showrunner.paths.old
            if isinstance(branch, str):
                raise RenameRefused(f"{row.name}: move-folder cannot change a showrunner's branch")
        else:
            if isinstance(location, staff.WorktreeUnfilled):
                raise ValueError(f"{unit}: move-folder requires a unit with a worktree")
            if location.machine != remote.local_machine():
                raise ValueError(f"{unit}: run move-folder on {location.machine}")
            source = location.path.expanduser().absolute()
            require_move_destination(record, row, destination)
        if pending is not None:
            pending = current_rename(row, pending)
            if isinstance(branch, str) and branch not in (pending.source_branch, pending.branch):
                raise RenameRefused(f"{row.name}: finish the pending rename to {pending.name}")
            if pending.source != pending.destination and not rename_unstarted(record, row, pending):
                raise RenameRefused(f"{row.name}: finish the pending rename to {pending.name}")
            if not source.exists() and destination.exists():
                # require_move_destination verified the staff lock at the new path.
                pending = pending._replace(destination=destination)
            _ = rename_observation(record, row, pending)
        old = source.resolve()
        managed = worktree_destination(old, destination)
        if isinstance(managed, ManagedWorktreeDestination) and managed.unit != row.name:
            raise RenameRefused(f"{destination}: the unit folder must be {row.name}")
        folder = old if old.exists() else destination
        if showrunner is not None:
            expected = build_folders.worktree_path(build_folders.repo_word(folder), row.name, "worktree").resolve()
            if destination != expected:
                raise RenameRefused(f"{row.name}: move-folder requires {expected}")
        runs = folder_move_runs(row, record)
        require_outside_run_paths(runs, old)
        if folder != old:
            require_outside_run_paths(runs, folder)
        director = _director_move_processes(row)
        if work := running_work(row, record, folder, runs, move_processes_inside(row, folder, director=director)):
            print(f"{row.name}: folder move deferred while {', '.join(work)} runs; rerun when idle")
            return False
        if not folder.exists():
            if isinstance(location, staff.RemovedWorktree) and location.path != destination:
                _check_move_deadline()
                _ = staff.set_worktree(unit, replace(location, path=destination), expected=location)
                if pending is not None:
                    save_rename(unit, pending._replace(source=destination, destination=destination))
                _check_move_deadline()
                print(f"anomaly: folder is absent: {destination}", file=sys.stderr)
                return True
            missing = destination if isinstance(location, staff.RemovedWorktree) else old
            print(f"anomaly: folder is absent: {missing}", file=sys.stderr)
            return False
        current_branch = checked_out_branch(folder)
        # Only a managed unit move has a journal that a rerun must finish from the former path.
        journaled = showrunner is None and isinstance(managed, ManagedWorktreeDestination)
        move_source = (source if journaled else folder) != destination
        move_complete = not move_source and old == destination and (isinstance(branch, KeepBranch) or current_branch == branch)
        if isinstance(managed, ManagedWorktreeDestination) and not current_branch and not move_complete:
            raise RenameRefused(f"{folder}: the checkout has no branch (detached HEAD)")
        apply_move: Callable[[], Path] | NoCheckoutMove
        if not move_source:
            apply_move = NoCheckoutMove.STAYS
        elif showrunner is not None:
            apply_move = partial(relocate_linked_checkout, folder, destination, FolderIdentity.read(folder))
        else:
            apply_move = prepare_checkout_move(source, folder, destination, managed)
        if move_complete:
            if not move_locked(unit, folder):
                if isinstance(branch, str):
                    _sync_and_push_moved_branch(folder, branch)
                return False
        members = [row, *record.children(row.id, "worker")]
        for member in members[1:]:
            _check_move_deadline()
            _ = locks.enter_context(staff.row_operation(str(member.id)))
        # The delayed import avoids the restart module's dependency on unit_move.
        restart = import_module("scripts.agents.restart")
        live_members = cast(Callable[[Iterable[staff.StaffRow], staff.StaffSnapshot], list[staff.StaffRow]], restart.live_members)
        stop_row = cast(Callable[[staff.StaffRow, herdr.Herdr], bool], restart.stop_row)
        start_row = cast(StartMovedRow, restart.start_row)
        client = herdr.Herdr(herdr.shared_session())
        observed_live = set[staff.StaffId]()

        def observe() -> set[staff.StaffId]:
            nonlocal observed_live
            _check_move_deadline()
            # Read staff now: a moved showrunner document makes the first record's paths stale.
            latest = staff.snapshot()
            rows = [latest.by_id(member.id) or member for member in members]
            found = {member.id for member in live_members(rows, latest)}
            _check_move_deadline()
            observed_live = found
            return found

        live = observe().copy()
        if workers := [member.name for member in members if base_kind(member.kind) == "worker" and member.id in live]:
            print(f"{row.name}: folder move deferred while {', '.join(workers)} runs; rerun when idle")
            return False
        _report_stopped_members(members, live)
        if showrunner is not None and not move_source:
            # A failed report must not start the rollback below.
            _report_interrupted_showrunner_move(row)
        if move_complete:
            if isinstance(branch, str):
                _sync_and_push_moved_branch(folder, branch)
            _ = _unlock_move(folder, unit)
            return True
        changed = False
        reported = set[staff.StaffId]()
        ended: dict[staff.StaffId, tuple[worktree_links.BackgroundJob, ...]] = {}

        def restart_notice(member: staff.StaffRow, error: object) -> None:
            if member.id not in reported:
                reason = str(error).splitlines()
                detail = reason[0] if reason else "restart is incomplete"
                print(f"unit_move: anomaly: {member.name}: {detail}; agents restart --only {member.id}", file=sys.stderr)
                reported.add(member.id)

        panes = client.panes() if live else []
        retained = {member.id: (pane["pane_id"], pane.get("terminal_id", ""))
                    for member in members if member.id in live
                    for pane in panes if pane["session_id"] == member.current_session}
        move_lock_created = False
        moved_source = not move_source
        selection: accounts.AccountSelection | UseRestartAccount = UseRestartAccount.CURRENT
        if showrunner is not None and row.id in live:
            selection = read_showrunner_account(row, cast(SessionLaunch, restart.session_launch))

        def resume_rows(current: staff.StaffSnapshot, *, strict: bool = False) -> None:
            start_deadline = time.monotonic() + _move_timeout("rename_live_wait_seconds")
            with worker_lifecycle.operation_deadline(deadline=start_deadline):
                still_live = observe()
                for member in members:
                    if member.id not in live or member.id in still_live:
                        continue
                    latest = current.by_id(member.id)
                    if latest is None:
                        if strict:
                            raise RenameRefused(f"{member.name}: staff row is missing")
                        continue
                    if strict and latest.current_session != member.current_session:
                        raise RenameRefused(f"{member.name}: the native session changed during the move")
                    try:
                        _check_move_deadline()
                        start = (partial(start_row, opening=ended_jobs_message(jobs))
                                 if (jobs := ended.get(member.id)) else start_row)
                        resumed = (start(latest, current, client) if isinstance(selection, UseRestartAccount)
                                   else start(latest, current, client, target_account=selection))
                        _check_move_deadline()
                        if resumed and member.id in retained:
                            pane, terminal = retained[member.id]
                            if resumed != pane:
                                _ = client.close_retained_pane(pane, terminal=terminal)
                    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
                        if strict:
                            raise
                        restart_notice(latest, error)
                # Worker restore proves active starts and leaves idle workers closed.
                expected = {member.id for member in members if base_kind(member.kind) != "worker"} & (live - reported)
                if not _wait_folder_rows(observe, expected, running=True):
                    if strict:
                        raise RenameRefused(f"{row.name}: restart is incomplete")
                    for member in members:
                        if member.id in expected - observed_live:
                            restart_notice(member, "restart is incomplete")

        showrunner_changes = (ShowrunnerMoveChanges(showrunner, row, checkout_folders(folder).git_dir, FolderIdentity.read(folder),
                                                   worktree_links.transcript_moves(
                                                       old, destination, session=str(row.current_session)))
                              if showrunner is not None else None)
        showrunner_finished = False
        resumed_at_destination = False
        try:
            if move_source:
                move_lock_created = _lock_move(folder, unit)
            stop_limit = conf.read("production").number("rename_run_stop_wait_seconds")
            stop_seconds = _move_timeout("rename_run_stop_wait_seconds")
            stop_deadline = time.monotonic() + stop_seconds
            with worker_lifecycle.operation_deadline(deadline=stop_deadline):
                for member in members:
                    if member.id in live:
                        _check_move_deadline()
                        jobs = worktree_links.session_background_jobs(str(member.current_session))
                        if isinstance(jobs, worktree_links.BackgroundJobsUnknown):
                            print(f"unit_move: anomaly: {member.name}: {jobs.reason}; background tasks unknown",
                                  file=sys.stderr)
                        elif jobs:
                            ended[member.id] = jobs
                            for job in jobs:
                                print(f"info: {member.name}: the move ends background task {job.task}: {job.command}")
                        observed_live.discard(member.id)
                        stopped = stop_row(member, client)
                        _check_move_deadline()
                        if not stopped:
                            print(f"unit_move: anomaly: {member.name}: stop is incomplete", file=sys.stderr)
                            return False
                if not _wait_folder_rows(observe, live, running=False):
                    if stop_seconds == stop_limit:
                        limit_stops.record(limit_stops.ConfigLimit("production", "rename_run_stop_wait_seconds"),
                                           stop_limit, f"folder move of {row.name}: its sessions did not stop")
                    print(f"unit_move: anomaly: {row.name}: stop is incomplete", file=sys.stderr)
                    return False
            if showrunner_changes is not None:
                showrunner_changes.stop_timers(locks)
            current = staff.snapshot()
            runs = folder_move_runs(row, current)
            require_outside_run_paths(runs, folder)
            work = list(running_work(row, current, folder, runs, move_processes_inside(row, folder, director=director)))
            work.extend(member.name for member in live_members(current.children(unit, "worker"), current))
            if work:
                print(f"{row.name}: folder move deferred while {', '.join(work)} runs; rerun when idle")
                return False
            if showrunner_changes is not None:
                _ = locks.enter_context(build_folders.hold_publication_names(
                    showrunner_changes.transcripts.publication_names(), extend=True))
                showrunner_changes.prepare()
            if not isinstance(apply_move, NoCheckoutMove):
                _check_move_deadline()
                folder = apply_move()
                moved_source = True
                changed = True
            if showrunner_changes is not None:
                if checkout_folders(folder).git_dir != showrunner_changes.git_dir:
                    raise RenameRefused(f"{folder}: the Git worktree entry changed during the move")
                showrunner_changes.publish_doc()
                current = staff.snapshot()
                resumed_at_destination = True
                resume_rows(current, strict=True)
                showrunner_changes.resume_timers()
                _ = _unlock_move(folder, unit)
                showrunner_finished = True
                return True
            if isinstance(branch, str) and checked_out_branch(folder) != branch:
                _ = git(folder, "branch", "-m", branch)
                changed = True
            if isinstance(branch, str):
                _sync_and_push_moved_branch(folder, branch)
        except BaseException as error:
            if showrunner_changes is not None:
                timing.close()
                try:
                    with worker_lifecycle.operation_deadline(timeout=_move_timeout("rename_command_timeout_seconds")):
                        if resumed_at_destination and row.id in observe():
                            latest = staff.snapshot().by_id(row.id)
                            refusal = f"{row.name}: the session did not stop for rollback"
                            if latest is None or not stop_row(latest, client):
                                raise RenameRefused(refusal)
                            stop_limit = conf.read("production").number("rename_run_stop_wait_seconds")
                            remaining = worker_lifecycle.effective_deadline() - time.monotonic()
                            if not _wait_folder_rows(observe, {row.id}, running=False):
                                if remaining >= stop_limit:
                                    limit_stops.record(limit_stops.ConfigLimit("production", "rename_run_stop_wait_seconds"),
                                                       stop_limit, f"Rollback could not stop {row.name}")
                                raise RenameRefused(refusal)
                        try:
                            showrunner_changes.restore()
                        finally:
                            showrunner_changes.transcripts.restore()
                        if move_lock_created:
                            _unlock_ended_move(old, unit)
                        try:
                            resume_rows(staff.snapshot(), strict=True)
                            if row.id in live:
                                print(f"resumed {row.name} in {old}")
                        finally:
                            showrunner_changes.resume_timers(rollback=True)
                except Exception as rollback_error:
                    raise RenameRefused(f"{error}; rollback incomplete: {rollback_error}") from error
                finally:
                    showrunner_finished = True
            raise
        finally:
            if showrunner_changes is not None:
                if not showrunner_finished:
                    if move_lock_created:
                        _unlock_ended_move(old, unit)
                    try:
                        resume_rows(staff.snapshot(), strict=True)
                    finally:
                        showrunner_changes.resume_timers(rollback=True)
            elif not isinstance(location, staff.WorktreeUnfilled):
                if isinstance(managed, LegacyWorktreeDestination) and not old.exists() and destination.exists():
                    folder = destination
                    moved_source = True
                current = record
                try:
                    if folder == old and move_lock_created and folder.exists() and folder.resolve() == folder:
                        _unlock_ended_move(folder, unit)
                    _check_move_deadline()
                    current = staff.snapshot()
                    _check_move_deadline()
                    latest_unit = current.by_id(unit)
                    updated = replace(location, path=destination)
                    if moved_source and folder == destination and isinstance(updated, staff.RemovedWorktree) and isinstance(branch, str):
                        updated = replace(updated, branch=staff.ParkedBranch(checked_out_branch(folder)))
                    if moved_source and folder == destination and latest_unit is not None and latest_unit.worktree != updated:
                        latest_unit = replace(latest_unit, worktree=updated)
                        current = staff.StaffSnapshot(tuple(latest_unit if item.id == unit else item for item in current.rows))
                        try:
                            _check_move_deadline()
                            _ = staff.set_worktree(unit, updated, expected=location)
                            changed = True
                            _check_move_deadline()
                        except (OSError, ValueError, staff.StaffRefused) as error:
                            raise OSError(f"staff worktree write failed for {row.name}: {error}") from error
                    if moved_source and folder == destination:
                        if pending is not None:
                            save_rename(unit, pending._replace(source=destination, destination=destination))
                        _unlock_ended_move(folder, unit)
                finally:
                    try:
                        resume_rows(current)
                    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
                        for member in members:
                            if member.id in live - observed_live:
                                restart_notice(member, error)
        _check_move_deadline()
        return changed


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Move a unit or showrunner folder without a rename.")
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("move-folder")
    _ = command.add_argument("--unit", required=True)
    _ = command.add_argument("--to", required=True, type=Path)
    arguments = parser.parse_args(argv)
    try:
        changed = _move_folder(staff.native_id(cast(str, arguments.unit)), cast(Path, arguments.to))
        print("done" if changed else "unchanged")
        return 0
    except (subprocess.TimeoutExpired, worker_lifecycle.OperationDeadlineExpired) as error:
        print(f"unit_move: anomaly: {error}", file=sys.stderr)
        return 0
    except (RenameRefused, staff.StaffRefused, staff.StaffNotFound, OSError, ValueError, herdr_types.HerdrFailure) as error:
        print(f"unit_move: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
