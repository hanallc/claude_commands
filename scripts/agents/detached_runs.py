#!/usr/bin/env python3
"""Run a worker command detached and deliver its result through the native worker route.

Start writes a run record and returns after it starts the supervisor.
The supervisor runs the command and delivers its result to the current worker.
A unit director or showrunner names its run folder and receives its result through send.py.
Reap finishes records whose supervisor disappeared and delivers their results.
The command runs in its own session; the record names its process group.
`stop` uses the run's slice on Linux and the saved group on systems without pidfds.
The supervisor records and delivers the result.
A watcher in the command group holds the supervisor pipe. If the supervisor ends first, the watcher
stops the command group and delivers the STOPPED result.
Exit 3 means that the caller is neither a registered worker nor a director with a run folder.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Callable, Collection, Generator, Mapping, Sequence

import argparse
import contextlib
import fcntl
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum, StrEnum
from functools import cache
from importlib import import_module
from importlib.abc import MetaPathFinder
from importlib.machinery import ModuleSpec, SourceFileLoader
from importlib.util import spec_from_file_location
from pathlib import Path
from types import CodeType, ModuleType
from typing import IO, TYPE_CHECKING, Literal, NotRequired, TypedDict, TypeGuard, cast, override

from scripts.agents import detached_run_process, worker_lifecycle
from scripts.buildlog import treekey
from scripts.lib import atomic_file, conf, process_group, process_start, process_stop, unit_runs
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.cancellation import CANCELLATION_SIGNALS
from scripts.message import send_budget
from scripts.production import staff, worker_admission

if TYPE_CHECKING:
    from scripts.accounts.session_state import RunEvidence
    from scripts.message import send

# Exit status of `start` when no worker or director owns the run: run the command attached.
NOT_A_DETACHED_WORKER = 3
# A worker at its live-run limit must keep its command pending, never run it attached.
LIVE_RUN_LIMIT_REACHED = 4
# Lines of the log the result message carries.
RESULT_TAIL_LINES = 20
# verify.sh's VERIFY_SUPERSEDED_STATUS: a newer call of the same verb from the same worker in the
# same worktree replaced this one while it waited for the cargo token. It ran nothing, so it is
# neither a pass nor a failure, and the newer call's result answers instead.
SUPERSEDED_STATUS = 76
TREE_CHANGED_STATUS = 77
TREE_CHANGED_INSTRUCTION = "Resubmit after your edits."
SUPERSEDED_INSTRUCTION = ("A newer call of the same verb replaced this one before it built. "
                          + "Nothing failed and nothing needs a repair. Read the newer call's result.")
# The verdict of a run whose supervisor is gone: it reported no exit status.
ORPHAN_VERDICT = ("FAIL (no exit status): the run's supervisor process is gone, so the command was killed or "
                  + "crashed before it reported. Start the run again if you still need its result.")
from scripts.agents.worker_lifecycle import DETACHED_RUNS_DIR as DETACHED_RUNS_DIR, DETACHED_RUN_START_GRACE_SECS
# Each run slice is a child of builds-detached.slice, which is under builds.slice.
# The launcher publishes the slice identity before it starts the command.
# A missing slice identity after launch means that the command did not start there.
# The command then runs without a scope. BUILDLOG_SCOPE=0 disables the scope, as it does for invoke.sh.
SCOPE_SCRIPT = """import os, sys
from pathlib import Path
root, slice_name, unit, *command = sys.argv[1:]
sys.path.insert(0, root)
from scripts.lib.process_stop import ScopeUnit, launch_in_slice
sys.exit(launch_in_slice(Path(os.environ["UNIT_DETACHED_RECORD"]), ScopeUnit(slice_name, unit), command))
"""
# The gate shell keeps its PID across exec and waits for identity publication.
# Its watcher reads the supervisor pipe. An end of input without "done" means that the supervisor ended
# before the command: a kill of any kind or a crash. The watcher then runs `supervisor-gone`.
COMMAND_GATE = ('read -r ready || exit 125; watcher_python=$1 watcher_script=$2; shift 2; '
                + '(read -r end; [ "$end" = done ] || exec "$watcher_python" "$watcher_script" supervisor-gone '
                + '"$UNIT_DETACHED_RECORD") <&0 & exec 0</dev/null; exec "$@"')
SUPERVISOR_GONE_REASON = "the supervisor ended before the command, so its watcher stopped the command"
CONFIRMED_STOP_SUFFIX = ".stop-confirmed"
STAGED_STOP_SUFFIX = ".stop-staged"


class PaneDispatchUnavailable(TypedDict):
    unavailable: str


class StopFields(TypedDict, total=False):
    stop_reason: str
    scope_error: str
    hold_stop_requests: list[str]
    stop_pass_requested: Literal[True]
    self_stop: Literal[True]


class DetachedRunKind(StrEnum):
    DETECT = "detect"
    PYTHON_TESTS = "python-tests"
    OTHER = "other"


class RunRecord(StopFields):
    pending_hold_stop_requests: NotRequired[list[str]]
    run_id: str
    status: Literal["running", "finished"]
    session_dir: str
    worker: str
    staff_id: str
    label: str
    command: list[str]
    # Older records have no kind.
    kind: NotRequired[Literal["detect", "python-tests", "other"]]
    log: str
    started_at: float
    pid: int
    supervisor_started: NotRequired[str]
    command_pid: NotRequired[int]
    # The command leads its own session, so this group is the command's process group.
    command_group: NotRequired[int]
    command_started: NotRequired[str]
    command_slice: NotRequired[process_stop.RunSliceIdentity]
    stop_notice_id: NotRequired[str]
    slice_cleanup_pending: NotRequired[Literal[True]]
    slice_leftovers: NotRequired[Literal[True]]
    director_dir: str
    done_message_file: str
    # The tree key of cwd at start, "" when unknown; records before 2026-10-21 have none.
    tree_key: NotRequired[str]
    exit_code: NotRequired[int]
    finished_at: NotRequired[str]
    delivery: NotRequired[str]
    delivered_at: NotRequired[float]
    worker_received: NotRequired[Literal[True]]
    worker_input_unconfirmed: NotRequired[bool]
    delivery_failed: NotRequired[bool]
    director_input_unconfirmed: NotRequired[bool]
    result_suppressed: NotRequired[Literal[True]]
    director_delivery: NotRequired[str]
    director_result_delivery: NotRequired[str]
    push_retries: NotRequired[int]
    # Set when the run ended without its supervisor: "supervisor gone".
    completion_pending: NotRequired[bool]
    ended: NotRequired[str]
    # An empty id records a worker run outside a pass. Older records omit the field.
    pane_dispatch_id: NotRequired[str | PaneDispatchUnavailable]
    orphan_result_superseded: NotRequired[Literal[True]]


@dataclass(frozen=True)
class NotDetachedWorker:
    """The caller is not a registered worker, so its command runs attached."""


@dataclass(frozen=True)
class PaneCaller:
    """A worker with a published staff parent."""

    session_dir: str
    name: str
    staff_id: staff.StaffId


@dataclass(frozen=True)
class DirectorCaller:
    """A unit director or showrunner that owns a run in its own folder."""

    name: str
    staff_id: staff.StaffId


Caller = PaneCaller | DirectorCaller | NotDetachedWorker


def caller_from_environment(environment: dict[str, str]) -> Caller:
    """Find the worker, unit director, or showrunner through its current session."""
    membership = staff.local_snapshot()
    member = membership.by_current_session(staff.runtime_id())
    if member is None or member.kind != "worker":
        identity = environment.get("CODEX_THREAD_ID") or environment.get("CLAUDE_CODE_SESSION_ID", "")
        member = membership.by_current_session(identity) or member
    if member is not None and member.kind == "worker":
        from scripts.herdr import worker_panes

        parent = membership.parent_of(member)
        if parent is not None:
            return PaneCaller(str(worker_panes.worker_run(member, record=membership)), member.name, member.id)
    if member is not None and member.kind in ("unit", "showrunner"):
        return DirectorCaller(member.name, member.id)
    return NotDetachedWorker()


def _worker_reference(session_dir: str, name: str) -> str:
    member = worker_admission.member(Path(session_dir), name)
    return str(member.id) if member is not None else ""


@dataclass(frozen=True)
class RunOwnerUnavailable:
    reason: str


def _run_owner(record: RunRecord, membership: staff.StaffSnapshot) -> staff.StaffRow | RunOwnerUnavailable:
    """The worker, unit director, or showrunner that owns the run."""
    member = membership.by_id(staff.StaffId(record.get("staff_id", "")))
    if member is None or member.kind not in ("worker", "unit", "showrunner"):
        reason = f"{record['worker']}: detached run has no worker or director staff row"
        return RunOwnerUnavailable(reason)
    return member


def _runs_dir(session_dir: str) -> Path:
    return Path(session_dir) / DETACHED_RUNS_DIR


def _director_alert_list() -> Path:
    return staff.record_path().parent / "detached-director-alerts.json"


def due_director_alert_paths() -> list[Path]:
    """Read only the record paths of pending director alerts."""
    path = _director_alert_list()
    try:
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{path}: expected a list of record paths")
    entries = cast(list[object], value)
    if not all(isinstance(entry, str) and Path(entry).is_absolute() for entry in entries):
        raise ValueError(f"{path}: expected absolute record paths")
    return [Path(entry) for entry in cast(list[str], entries)]


def _set_director_alert_due(path: Path, due: bool) -> None:
    """Update one entry under the list lock."""
    listing = _director_alert_list()
    try:
        if not due and not listing.exists():
            return
        listing.parent.mkdir(parents=True, exist_ok=True)
        with record_lock(listing):
            paths = due_director_alert_paths()
            if due and path not in paths:
                paths.append(path)
            elif not due and path in paths:
                paths = [entry for entry in paths if entry != path]
            else:
                return
            write_text_atomic(listing, json.dumps([str(entry) for entry in paths]) + "\n")
    except (OSError, ValueError) as error:
        print(f"detached_runs: {listing}: {error}", file=sys.stderr)


@contextlib.contextmanager
def record_lock(path: Path) -> Generator[None]:
    """Serialize supervisor updates and drain stop reasons for one record."""
    with path.with_suffix(".record.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


PENDING_STOP_SUFFIX = ".stop-pending"
_DELIVERY_FIELDS = ("delivery", "delivered_at", "worker_received", "worker_input_unconfirmed",
                    "delivery_failed", "director_input_unconfirmed", "director_delivery", "director_result_delivery",
                    "result_suppressed", "push_retries")
_RUN_INDEX_SUFFIXES = (PENDING_STOP_SUFFIX, process_stop.RUN_SLICE_RECORD_SUFFIX)


def _write_record(path: Path, record: RunRecord) -> RunRecord:
    with record_lock(path):
        current = _read_record(path)
        if current["run_id"] != record["run_id"]:
            raise SystemExit(f"detached_runs: {path} no longer holds run {record['run_id']}")
        fields: dict[str, object] = {**current, **record}
        if current["status"] == "finished" and record["status"] == "running":
            fields.update(current)
        for key in _DELIVERY_FIELDS:
            if key in current:
                fields[key] = current.get(key)
        stop_fields = ("stop_reason", "hold_stop_requests", "stop_pass_requested", "self_stop")
        if _has_saved_cgroup(current):
            stop_fields += ("scope_error", "slice_leftovers", "slice_cleanup_pending", "stop_notice_id",
                            "pending_hold_stop_requests")
        saved = cast(Mapping[str, object], current)
        for key in stop_fields:
            if key in saved:
                fields[key] = saved[key]
            else:
                _ = fields.pop(key, None)
        if fields["status"] == "finished":
            _ = fields.pop("slice_cleanup_pending", None)
            if fields.get("scope_error"):
                _ = fields.pop("finished_at", None)
            elif current["status"] == "running":
                stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
                if _has_saved_cgroup(current):
                    fields["finished_at"] = stamp
                else:
                    _ = fields.setdefault("finished_at", stamp)
        if not _is_run_record(fields):
            raise SystemExit(f"detached_runs: {path} update is not a run record")
        write_text_atomic(path, json.dumps(fields, indent=2, sort_keys=True))
        if fields["status"] == "finished":
            if fields.get("stop_pass_requested"):
                path.with_suffix(PENDING_STOP_SUFFIX).unlink(missing_ok=True)
            if _has_saved_cgroup(current):
                path.with_suffix(process_stop.RUN_SLICE_RECORD_SUFFIX).unlink(missing_ok=True)
        return fields


def _is_hold_stop_requests(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(
        isinstance(item, str) and re.fullmatch(r"[0-9a-f]{32}", item) is not None
        for item in cast(list[object], value)
    )


def _is_run_record(raw: dict[str, object]) -> TypeGuard[RunRecord]:
    pane_dispatch = raw.get("pane_dispatch_id")
    match raw:
        case {
            "run_id": str(run_id), "status": "running" | "finished", "session_dir": str(),
            "worker": str(), "staff_id": str(), "label": str(), "command": list(),
            "log": str(), "started_at": int() | float(), "pid": int(),
            "director_dir": str(), "done_message_file": str(),
        }:
            return (bool(run_id) and not isinstance(raw["started_at"], bool)
                    and not isinstance(raw["pid"], bool)
                    and all(isinstance(arg, str) for arg in cast(list[object], raw["command"]))
                    and all(key not in raw or type(raw[key]) is int
                            for key in ("command_pid", "command_group", "exit_code", "push_retries"))
                    and all(key not in raw or isinstance(raw[key], str)
                            for key in ("supervisor_started", "command_started", "tree_key", "finished_at",
                                        "delivery", "director_delivery", "director_result_delivery", "ended",
                                        "stop_reason", "scope_error", "stop_notice_id"))
                    and ("hold_stop_requests" not in raw or _is_hold_stop_requests(raw["hold_stop_requests"]))
                    and ("pending_hold_stop_requests" not in raw or (
                        raw.get("stop_pass_requested") is True and "command_slice" in raw
                        and _is_hold_stop_requests(raw["pending_hold_stop_requests"])))
                    and ("delivered_at" not in raw or type(raw["delivered_at"]) in (int, float))
                    and all(key not in raw or isinstance(raw[key], bool)
                            for key in ("completion_pending", "worker_input_unconfirmed", "director_input_unconfirmed",
                                        "delivery_failed"))
                    and ("command_slice" not in raw or process_stop.is_slice_identity(raw["command_slice"]))
                    and all(key not in raw or raw[key] is True for key in (
                        "stop_pass_requested", "self_stop", "orphan_result_superseded", "worker_received",
                        "result_suppressed", "slice_cleanup_pending", "slice_leftovers"))
                    and ("pane_dispatch_id" not in raw or isinstance(pane_dispatch, str)
                         or (isinstance(pane_dispatch, dict)
                             and isinstance(cast(dict[str, object], pane_dispatch).get("unavailable"), str))))
        case _:
            return False


def _read_stop_fields(path: Path, run_id: object) -> StopFields:
    saved = worker_lifecycle.read_json_object(path)
    if not saved:
        return {}
    reason = saved.get("stop_reason")
    requests = saved.get("hold_stop_requests", [])
    if (not isinstance(run_id, str) or saved.get("run_id") != run_id or not isinstance(reason, str)
            or not _is_hold_stop_requests(requests)
            or any(key in saved and saved[key] is not True for key in ("stop_pass_requested", "self_stop"))):
        raise worker_lifecycle.WorkerStateUnreadable(path, "invalid stop fields")
    fields: StopFields = {"stop_reason": reason}
    if isinstance(error := saved.get("scope_error"), str):
        fields["scope_error"] = error
    if requests:
        fields["hold_stop_requests"] = requests
    if saved.get("stop_pass_requested") is True:
        fields["stop_pass_requested"] = True
    if saved.get("self_stop") is True:
        fields["self_stop"] = True
    return fields


def _read_record_if_present(path: Path) -> RunRecord | None:
    raw = worker_lifecycle.read_json_object(path)
    if not raw and not path.exists():
        return None
    if not _is_run_record(raw):
        raise SystemExit(f"detached_runs: {path} is not a run record")
    if path.name != f"{raw['run_id']}.json":
        raise SystemExit(f"detached_runs: {path} does not match run ID {raw['run_id']}")
    return _with_confirmed_stop(path, raw)


def _with_confirmed_stop(path: Path, record: RunRecord) -> RunRecord:
    confirmed = _read_stop_fields(path.with_suffix(CONFIRMED_STOP_SUFFIX), record["run_id"])
    requests = confirmed.get("hold_stop_requests")
    if requests:
        confirmed["hold_stop_requests"] = list(dict.fromkeys([*record.get("hold_stop_requests", []), *requests]))
    return {**record, **confirmed} if confirmed else record


def confirms_hold_stop(path: Path, run_id: str, request_id: str) -> bool:
    """Check the published confirmation of this hold request."""
    try:
        record = _read_record(path)
    except (SystemExit, worker_lifecycle.WorkerStateUnreadable):
        return False
    return record["run_id"] == run_id and request_id in record.get("hold_stop_requests", [])


def _read_record(path: Path) -> RunRecord:
    record = _read_record_if_present(path)
    if record is None:
        raise SystemExit(f"detached_runs: {path} is not a run record")
    return record


def _recover_staged_pane_stop(path: Path, record: RunRecord) -> RunRecord:
    """Recover the pane request under the record lock after the command exits."""
    if record.get("stop_pass_requested") or not path.with_suffix(PENDING_STOP_SUFFIX).exists():
        return record
    staged = path.with_suffix(STAGED_STOP_SUFFIX)
    fields = _read_stop_fields(staged, record["run_id"])
    if not fields.get("stop_pass_requested"):
        return record
    _ = staged.replace(path.with_suffix(CONFIRMED_STOP_SUFFIX))
    atomic_file.sync_folder(path.parent)
    return {**record, **fields}


def _write_staged_stop(path: Path, stopping: Mapping[str, object]) -> None:
    write_text_atomic(path.with_suffix(STAGED_STOP_SUFFIX), json.dumps(stopping, indent=2, sort_keys=True),
                      new_file_mode=path.stat().st_mode & 0o777)


def stop_with_reason(
    path: Path, reason: str, *, verify_group: Callable[[], CommandGroup | CommandGroupUnverified],
    signal_group: Callable[[int, int], None], stop_pass: bool = False, self_stop: bool = False,
    unconfirmed: str = "",
    hold_request_id: str = "",
) -> bool:
    """Publish the stop reason after signaling the verified group."""
    with record_lock(path):
        try:
            record = _read_record(path)
        except SystemExit:
            return False
        if record.get("stop_pass_requested") is True:
            return False
        if isinstance(verify_group(), CommandGroupUnverified):
            return False
        staged = path.with_suffix(STAGED_STOP_SUFFIX)
        confirmed = path.with_suffix(CONFIRMED_STOP_SUFFIX)
        stopping = {**record, "stop_reason": reason}
        if unconfirmed:
            stopping["scope_error"] = unconfirmed
        if hold_request_id:
            stopping["hold_stop_requests"] = [*record.get("hold_stop_requests", []), hold_request_id]
        pending_stop = path.with_suffix(PENDING_STOP_SUFFIX)
        if stop_pass:
            # Index the run before it can outlive its supervisor.
            pending_stop.touch(exist_ok=True)
            stopping["stop_pass_requested"] = True
            if self_stop:
                stopping["self_stop"] = True
        signaled = False
        try:
            try:
                _write_staged_stop(path, stopping)
                command = verify_group()
                if isinstance(command, CommandGroupUnverified):
                    return False
                signal_group(command.group, signal.SIGTERM)
                signaled = True
                try:
                    _ = staged.replace(path)
                except OSError:
                    # Publish the staged content only after the signal succeeds.
                    _ = staged.replace(confirmed)
                    atomic_file.sync_folder(path.parent)
                    raise
                confirmed.unlink(missing_ok=True)
                atomic_file.sync_folder(path.parent)
            finally:
                if stop_pass and not signaled:
                    pending_stop.unlink(missing_ok=True)
                staged.unlink(missing_ok=True)
        except OSError as error:
            if not signaled:
                raise
            print(f"detached_runs: {path}: sent SIGTERM but could not finalize the stop record: {error}",
                  file=sys.stderr)
        return True


@dataclass(frozen=True)
class CommandGroup:
    """The recorded process group of a running command and the start identity of its leader."""
    group: int
    started: str


@dataclass(frozen=True)
class CommandGroupUnverified:
    """The current command group could not be confirmed."""


def command_group(path: Path) -> CommandGroup | None:
    """Read the command group of a running record, or None before the supervisor publishes it."""
    record = worker_lifecycle.read_json_object(path)
    return _recorded_group(record) if record.get("status") == "running" else None


def _recorded_group(record: Mapping[str, object]) -> CommandGroup | None:
    group, started = record.get("command_group"), record.get("command_started")
    if isinstance(group, int) and group > 0 and isinstance(started, str) and started:
        return CommandGroup(group, started)
    return None


def _signal_stopped_command(command: CommandGroup, number: int) -> None:
    process_stop.stop_group(process_stop.ProcessLifetime(command.group, command.started), number)


@contextlib.contextmanager
def _scope_stop_lock(path: Path, *, blocking: bool) -> Generator[bool]:
    """Serialize scope stops and completion without holding the record lock."""
    with path.with_suffix(".scope-stop.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if blocking:
                raise
            yield False
        else:
            yield True


def _scope_stop_graces() -> tuple[float, float]:
    settings = conf.read("shutdown")
    return float(settings.text("STOP_GRACE_SECONDS")), float(settings.text("KILL_GRACE_SECONDS"))


def _finish_slice_stop(
    path: Path, run_slice: process_stop.RunSliceIdentity, *, ended: bool,
    grace: float, kill_grace: float, cleanup: bool = False, commit_synced: bool = False,
) -> None:
    """Confirm the end of an authorized stop under the stop lock."""
    if not ended:
        if cleanup:
            with record_lock(path):
                record = _read_record(path)
                if not record.get("slice_leftovers"):
                    record["slice_leftovers"] = True
                    write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))
        elif not commit_synced:
            atomic_file.sync_folder(path.parent)
        process_stop.stop_slice(run_slice, grace, kill_grace)
    _confirm_slice_end(path, run_slice)


def _confirm_slice_end(path: Path, run_slice: process_stop.RunSliceIdentity) -> None:
    """Confirm pending hold requests after the caller verifies the slice ended."""
    with record_lock(path):
        record = _read_record(path)
        if record.get("command_slice") != run_slice:
            raise process_stop.SliceStopFailed("the saved run slice changed during the stop")
        cleanup_pending = record.pop("slice_cleanup_pending", False)
        pending_requests = record.pop("pending_hold_stop_requests", [])
        if pending_requests:
            record["hold_stop_requests"] = list(dict.fromkeys([*record.get("hold_stop_requests", []), *pending_requests]))
        if cleanup_pending or pending_requests:
            write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))


def _resume_slice_stop(path: Path, run_slice: process_stop.RunSliceIdentity, *, allow_cleanup: bool) -> None:
    with _scope_stop_lock(path, blocking=False) as acquired:
        if not acquired:
            return
        record = _read_record(path)
        if record.get("command_slice") != run_slice or record["status"] != "running":
            return
        cleanup = allow_cleanup and bool(record.get("slice_cleanup_pending")) and not record.get("stop_pass_requested")
        if not (record.get("stop_pass_requested") or cleanup):
            return
        grace, kill_grace = _scope_stop_graces()
        ended = process_stop.slice_has_ended(run_slice)
        _finish_slice_stop(path, run_slice, ended=ended, grace=grace, kill_grace=kill_grace, cleanup=cleanup)


def _read_slice_end(run_slice: process_stop.RunSliceIdentity, *, retry_seconds: float) -> bool:
    deadline = time.monotonic() + retry_seconds
    while True:
        try:
            return process_stop.slice_has_ended(run_slice)
        except process_stop.SliceStopFailed:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(0.05, remaining))


def _stop_slice_command(
    path: Path, run_slice: process_stop.RunSliceIdentity, reason: str, *,
    check: Callable[[], bool], retry_slice_read: bool, stop_notice_id: str, hold_request_id: str,
) -> bool:
    grace, kill_grace = _scope_stop_graces()
    with _scope_stop_lock(path, blocking=True):
        record = _read_record_if_present(path)
        if record is None or record.get("command_slice") != run_slice or record["status"] != "running":
            return False
        ended = _read_slice_end(run_slice, retry_seconds=grace if retry_slice_read else 0.0)
        with record_lock(path):
            record = _read_record_if_present(path)
            if record is None or record.get("command_slice") != run_slice or record["status"] != "running" or not check():
                return False
            recovered_commit = bool(record.get("stop_pass_requested"))
            pending_requests = record.get("pending_hold_stop_requests", [])
            new_hold_request = (bool(hold_request_id) and hold_request_id not in pending_requests
                                and hold_request_id not in record.get("hold_stop_requests", []))
            if ended and (not recovered_commit or new_hold_request):
                return False
            if not recovered_commit:
                record.update(stop_reason=reason, stop_pass_requested=True)
                if stop_notice_id:
                    record["stop_notice_id"] = stop_notice_id
            if new_hold_request:
                record["pending_hold_stop_requests"] = [*pending_requests, hold_request_id]
            commit_synced = not recovered_commit or new_hold_request
            if commit_synced:
                write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))
        _finish_slice_stop(path, run_slice, ended=ended, grace=grace, kill_grace=kill_grace, commit_synced=commit_synced)
    return True


def _stop_caller_is_owner(owner: object, environment: Mapping[str, str]) -> bool:
    """Match the caller's native process to the run's worker staff ID."""
    from scripts.agents import pane_record
    from scripts.herdr import herdr, herdr_types
    from scripts.message import session_records

    pid = os.getpid()
    sessions = session_records.sessions_dir()
    try:
        for _ in range(pane_record.ANCESTOR_LIMIT):
            try:
                _ = (sessions / f"{pid}.json").stat()
            except FileNotFoundError:
                arguments = pane_record.process_arguments(pid)
                if herdr.is_claude_process(arguments):
                    return False
                if herdr.is_codex_process(arguments):
                    native = herdr.native_process(pid, "codex")
                    current = native.identity.id if isinstance(native.identity, herdr.PaneSessionReport) else ""
                    break
            else:
                current = staff.runtime_id(pid)
                break
            if pid <= 1:
                return False
            pid = pane_record.process_parent(pid)
        else:
            return False
        identities = {identity for identity in (environment.get("CODEX_THREAD_ID"),
                                               environment.get("CLAUDE_CODE_SESSION_ID")) if identity}
        if not current or identities - {current}:
            return False
        member = staff.local_snapshot().by_current_session(current)
    except (OSError, ValueError, IndexError, staff.StaffRefused, herdr_types.HerdrFailure, subprocess.SubprocessError):
        return False
    return member is not None and member.kind == "worker" and member.id == owner


def stop_command(
    path: Path, reason: str, *, check: Callable[[], bool] = lambda: True,
    stop_pass: bool = True, signal_group: Callable[[int, int], None] | None = None,
    retry_slice_read: bool = False, stop_notice_id: str = "", hold_request_id: str = "",
) -> bool:
    """Stop the saved run slice or signal the verified command group."""
    if not reason:
        return False
    use_pidfd = process_stop.supported()
    record = worker_lifecycle.read_json_object(path)
    supervisor = _integer(record.get("pid"))
    if "command_slice" in record:
        if not use_pidfd:
            return False
        run_slice = record["command_slice"]
        if not process_stop.is_slice_identity(run_slice):
            raise process_stop.SliceStopFailed("the saved run slice is invalid")
        return _stop_slice_command(path, run_slice, reason, check=check, retry_slice_read=retry_slice_read,
                                   stop_notice_id=stop_notice_id, hold_request_id=hold_request_id)
    if stop_notice_id:
        return False
    starting_command = _recorded_group(record)
    if starting_command is None or record.get("status") != "running":
        return False

    def verify_group() -> CommandGroup | CommandGroupUnverified:
        command = command_group(path)
        if (command is None or command != starting_command
                or _has_saved_cgroup(worker_lifecycle.read_json_object(path))
                or not check()
                or (stop_pass and detached_run_process.supervisor_match(supervisor, path) is not True
                    and not isinstance(process_start.process_start(supervisor), (process_start.Gone, process_start.Zombie)))
                or ((signal_group is None or not use_pidfd) and process_start.process_start(command.group)
                    != process_start.Started(command.started))):
            return CommandGroupUnverified()
        return command

    def signal_command(group: int, number: int) -> None:
        if group != starting_command.group:
            raise ProcessLookupError("the command changed")
        if signal_group is not None:
            signal_group(group, number)
        elif use_pidfd:
            _signal_stopped_command(starting_command, number)
        else:
            process_group.send_process_group(group, number)

    cancel_pass = stop_pass and not use_pidfd
    try:
        sent = stop_with_reason(
            path, reason, verify_group=verify_group, signal_group=signal_command, stop_pass=cancel_pass,
            self_stop=cancel_pass and _stop_caller_is_owner(record.get("staff_id"), os.environ),
            unconfirmed="the command group received TERM without a verified scope" if use_pidfd else "",
            hold_request_id=hold_request_id if not use_pidfd else "",
        )
        return sent and not use_pidfd
    except (ProcessLookupError, PermissionError):
        return False


def acknowledge_stop_notice(path: Path, notice_id: str) -> None:
    """Release notice evidence after a saved notice or confirmed abandonment."""
    if notice_id and worker_lifecycle.read_json_object(path).get("stop_notice_id") == notice_id:
        with record_lock(path):
            record = _read_record_if_present(path)
            if record is not None and record.get("stop_notice_id") == notice_id:
                del record["stop_notice_id"]
                write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))
                return
    atomic_file.sync_folder(path.parent)


def seat_name(session_dir: str, name: str) -> str:
    """Resolve the current staff worker through its active recorder slot."""
    run = Path(session_dir)
    membership = staff.local_snapshot()
    owner = worker_admission.parent(membership, run=run)
    state = worker_lifecycle.read_json_object(run / unit_runs.STATE_FILE)
    passes = state.get("pass")
    current = cast(dict[str, object], passes).get(name) if isinstance(passes, dict) else None
    member = None
    if isinstance(current, dict):
        dispatch = cast(dict[str, object], current)
        if dispatch.get("status") == "active":
            name = str(dispatch.get("worker_name", "")) or name
            member = membership.by_id(staff.StaffId(str(dispatch.get("worker_id", ""))))
    if member is None:
        member = worker_admission.find_worker(membership, owner.id, name)
    return member.name if member is not None and member.kind == "worker" and member.reports_to(owner.id) else name


def _integer(value: object) -> int:
    return value if type(value) is int else 0


def _number(value: object, default: float) -> float:
    return float(value) if isinstance(value, (int, float)) else default


def _group_is_live(
    group: int, *, budget: process_start.ProcessReadBudget = process_start.STANDARD_PROCESS_READ_BUDGET,
) -> bool:
    """Keep the run pending while its group has live processes or cannot be read."""
    timeout = process_start.ps_read_timeout(budget)
    if timeout <= 0:
        return True
    try:
        result = subprocess.run(["ps", "-A", "-o", "pgid=", "-o", "stat="],
                                capture_output=True, text=True, check=True, timeout=timeout)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return True
    if result.stderr or not result.stdout.strip():
        return True
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) != 2 or not fields[0].isdigit():
            return True
        if int(fields[0]) == group and not fields[1].startswith("Z"):
            return True
    return False


@dataclass(frozen=True)
class SavedProcessIdReused:
    """A different process now owns the saved PID."""


def _saved_process(
    pid: object, started: object,
    *, budget: process_start.ProcessReadBudget = process_start.STANDARD_PROCESS_READ_BUDGET,
) -> process_start.ProcessStart | SavedProcessIdReused:
    """Read the saved process identity and identify a reused PID."""
    if not isinstance(started, str) or not started or _integer(pid) <= 0:
        return process_start.Gone()
    observed = process_start.process_start(_integer(pid), budget=budget)
    if isinstance(observed, (process_start.Started, process_start.Zombie)) and observed.start != started:
        return SavedProcessIdReused()
    return observed


def _orphaned(path: Path, raw: Mapping[str, object], now: float) -> bool:
    """Recover a running record after its command and owned group processes end."""
    if raw.get("status") != "running":
        return False
    pid = _integer(raw.get("pid"))
    if pid > 0:
        return not detached_run_process.supervises(pid, path) and _command_has_ended(raw, pid)
    if _has_saved_cgroup(raw):
        return _command_has_ended(raw, pid)
    started = _number(raw.get("started_at"), now)
    return now - started >= DETACHED_RUN_START_GRACE_SECS


def _has_saved_cgroup(raw: Mapping[str, object]) -> bool:
    return "command_slice" in raw


def _command_has_ended(
    raw: Mapping[str, object], pid: int,
    *, budget: process_start.ProcessReadBudget = process_start.STANDARD_PROCESS_READ_BUDGET,
) -> bool:
    if "command_slice" in raw:
        run_slice = raw["command_slice"]
        try:
            return process_stop.is_slice_identity(run_slice) and process_stop.slice_has_ended(run_slice)
        except process_stop.SliceStopFailed:
            return False
    command = _saved_process(raw.get("command_pid"), raw.get("command_started"), budget=budget)
    if isinstance(command, (process_start.Started, process_start.Unreadable)):
        return False
    group = _integer(raw.get("command_group"))
    if group > 0:
        leader = group == _integer(raw.get("command_pid"))
        if leader and isinstance(command, SavedProcessIdReused):
            return True
        if not _group_is_live(group, budget=budget):
            return True
        # The group ID can be reused after the last member exits.
        return leader and isinstance(
            _saved_process(group, raw.get("command_started"), budget=budget), SavedProcessIdReused)
    supervisor = _saved_process(pid, raw.get("supervisor_started"), budget=budget)
    owns_group = isinstance(supervisor, (process_start.Started, process_start.Zombie))
    if not owns_group and isinstance(command, process_start.Zombie):
        try:
            owns_group = os.getpgid(_integer(raw.get("command_pid"))) == pid
        except ProcessLookupError:
            pass
        except OSError:
            return False
    return not owns_group or not _group_is_live(pid, budget=budget)


def _stopped_group_has_ended(record: RunRecord) -> bool:
    return (_has_saved_cgroup(record) or _integer(record.get("command_group")) > 0) and _command_has_ended(
        record, record["pid"])


def _cancels_pass(record: RunRecord) -> bool:
    return bool(record.get("stop_pass_requested") and not record.get("self_stop") and not record.get("scope_error"))


def _retired_worker_result(record: RunRecord) -> bool:
    if record.get("self_stop") and not record.get("director_delivery"):
        with contextlib.suppress(staff.StaffUnreadable):
            return staff.local_snapshot().by_id(staff.StaffId(record["staff_id"])) is None
    return False


SUPERSEDED_ORPHAN_DELIVERY = "nothing delivered: the supervisor is gone and a newer run of the same command answers"


@dataclass
class OrphanReapResult:
    """Keep reaped run IDs and the completion events that must follow the admission lock."""

    run_ids: list[str] = field(default_factory=list)
    pending_completions: list[tuple[Path, RunRecord]] = field(default_factory=list)

    def queue_completion(self, path: Path, record: RunRecord) -> None:
        """Create the claim file while the caller holds the admission lock."""
        path.with_suffix(".completion.lock").touch(exist_ok=True)
        self.pending_completions.append((path, record))

    def complete(self) -> None:
        for path, _ in self.pending_completions:
            # Pruning can remove the claim file after collection. Do not create it here.
            try:
                claim = path.with_suffix(".completion.lock").open("r")
            except FileNotFoundError:
                continue
            try:
                with claim:
                    try:
                        fcntl.flock(claim, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    current = _read_record(path)
                    if current.get("completion_pending"):
                        _ = _replay_completion(path, current)
                    elif worker_result_pending(current) and _retired_worker_result(current):
                        _ = deliver(current, command_result(current))
                _alert_director(path)
            except (SystemExit, worker_lifecycle.WorkerStateUnreadable) as error:
                print(" ".join(str(error).splitlines()), file=sys.stderr)


def reap_orphans(session_dir: str, worker: str = "") -> list[str]:
    """Recover results after the command and owned group processes end.

    Deliver the saved command status when available.
    The start lock serializes orphan scans.
    """
    runs = _runs_dir(session_dir)
    if runs.is_dir():
        with (runs / ".start.lock").open("a") as admission:
            fcntl.flock(admission, fcntl.LOCK_EX)
            result = _reap_orphans_locked(runs, worker)
        result.complete()
        run_ids = result.run_ids
    else:
        run_ids = []
    run = runs.parent
    if next(run.glob(".*.pass-notices.jsonseq"), None) is not None:
        retry = cast(Callable[[Path, str], None],
                     import_module("scripts.herdr.pass_notices").retry)
        retry(run, worker)
    return run_ids


def _reap_orphans_locked(runs: Path, worker: str = "") -> OrphanReapResult:
    """Reap orphan records while the caller holds the runs-folder admission lock."""
    now = time.time()
    records: list[tuple[Path, RunRecord]] = []
    for path in sorted(runs.glob("*.json")):
        try:
            records.append((path, _read_record(path)))
        except (SystemExit, worker_lifecycle.WorkerStateUnreadable) as error:
            print(" ".join(str(error).splitlines()), file=sys.stderr)
    result = OrphanReapResult()
    for path, raw in records:
        if worker and raw.get("worker") != worker:
            continue
        if raw["status"] == "finished":
            if (raw.get("completion_pending") or worker_result_pending(raw)) and not (
                    detached_run_process.supervises(raw["pid"], path)):
                result.queue_completion(path, raw)
            continue
        if raw["status"] != "running":
            continue
        supervisor_alive = raw["pid"] > 0 and detached_run_process.supervises(raw["pid"], path)
        if (run_slice := raw.get("command_slice")) and (
                raw.get("stop_pass_requested") or (raw.get("slice_cleanup_pending") and not supervisor_alive)):
            try:
                _resume_slice_stop(path, run_slice, allow_cleanup=not supervisor_alive)
            except OSError as error:
                print(f"detached_runs: {path.stem}: stop recovery failed: {error}", file=sys.stderr)
                continue
        if supervisor_alive:
            continue
        try:
            with record_lock(path), contextlib.ExitStack() as scope_lock:
                record = _read_record(path)
                if _has_saved_cgroup(record) and not scope_lock.enter_context(_scope_stop_lock(path, blocking=False)):
                    continue
                if record.get("pending_hold_stop_requests") or not _orphaned(path, record, now):
                    continue
                record = _recover_staged_pane_stop(path, record)
            newer = any(other.get("worker") == record["worker"] and other.get("command") == record["command"]
                        and other.get("staff_id") == record["staff_id"]
                        and _number(other.get("started_at"), 0.0) > record["started_at"]
                        for _, other in records)
            if newer:
                if _cancels_pass(record):
                    record["orphan_result_superseded"] = True
                elif worker_result_pending(record) and not record.get("self_stop"):
                    record.update(delivery=SUPERSEDED_ORPHAN_DELIVERY, result_suppressed=True)
            record.update(status="finished", ended="supervisor gone", completion_pending=True)
            record = _write_record(path, record)
            result.queue_completion(path, record)
            result.run_ids.append(record["run_id"])
        except (SystemExit, worker_lifecycle.WorkerStateUnreadable) as error:
            print(" ".join(str(error).splitlines()), file=sys.stderr)
    return result


class CompletionReplay(StrEnum):
    HANDLED = "the completion event needs no replay"
    RETRY = "the completion event needs another read"


def _finish_record(path: Path, record: RunRecord) -> CompletionReplay:
    """Publish the finished run and claim its pending completion."""
    with path.with_suffix(".completion.lock").open("a") as claim:
        fcntl.flock(claim, fcntl.LOCK_EX)
        current = _read_record(path)
        if current["status"] == "finished" and current.get("completion_pending") is True:
            record = current
        else:
            if current["status"] == "finished" and current.get("completion_pending") is False:
                return CompletionReplay.HANDLED
            if _has_saved_cgroup(current) and not _command_has_ended(current, current["pid"]):
                return CompletionReplay.RETRY
            record.update(status="finished", completion_pending=True)
            record = _write_record(path, record)
        return _replay_completion(path, record)


def _replay_completion(path: Path, record: RunRecord) -> CompletionReplay:
    """Keep an unresolved completion available for the next event."""
    read_membership = cache(staff.snapshot)
    try:
        if record.get("completion_pending") and _cancels_pass(record) and worker_result_pending(record):
            _ = _complete_stopped_run(path, record, read_membership)
            if _worker_result_can_replay(_read_record(path), read_membership):
                return CompletionReplay.RETRY
        else:
            if "ended" in record and worker_result_pending(record):
                _ = deliver(record, command_result(record), read_membership=read_membership)
                if _worker_result_can_replay(_read_record(path), read_membership):
                    return CompletionReplay.RETRY
            if _complete_worker_dispatch(record) == CompletionReplay.RETRY:
                return CompletionReplay.RETRY
    except (Exception, SystemExit) as error:
        detail = " ".join(str(error).splitlines())
        print(f"anomaly: {record['run_id']}: completion event failed: {detail}", file=sys.stderr)
        return CompletionReplay.RETRY
    _clear_completion_pending(path)
    return CompletionReplay.HANDLED


def _complete_stopped_run(path: Path, record: RunRecord, read_membership: Callable[[], staff.StaffSnapshot]) -> str:
    """End the proved pane pass or deliver the ordinary stopped result."""
    from scripts.herdr import worker_panes

    run = Path(record["session_dir"])
    runs = _runs_dir(record["session_dir"])

    @contextlib.contextmanager
    def guard_ended() -> Generator[worker_panes.CloseAllowed | worker_panes.Kept]:
        # The caller holds the worker lock before it takes admission and the recorder lock.
        with (runs / ".start.lock").open("a") as admission:
            fcntl.flock(admission, fcntl.LOCK_EX)
            if not _stopped_group_has_ended(record):
                yield worker_panes.Kept("the command group has no confirmed end")
                return
            now = time.time()
            for other in _run_record_paths(runs):
                if other == path:
                    continue
                raw = worker_lifecycle.read_json_object(other)
                if raw.get("staff_id") != record["staff_id"]:
                    continue
                if raw.get("status") == "running" and not _orphaned(other, raw, now) or (
                        raw.get("status") == "finished"
                        and (_has_saved_cgroup(raw) or raw.get("stop_pass_requested") is True)
                        and not _command_has_ended(raw, _integer(raw.get("pid")))):
                    yield worker_panes.Kept(f"another detached run can still be live: {other.stem}")
                    return
            yield worker_panes.CloseAllowed()

    stop_pass = cast(Callable[[Path, RunRecord, Callable[
        [], contextlib.AbstractContextManager[worker_panes.CloseAllowed | worker_panes.Kept]]],
        worker_panes.StoppedRunPassCompletion | worker_panes.Kept | worker_panes.NoOwningPanePass],
        import_module("scripts.herdr.turn_end").stop_pass)
    result = stop_pass(run, record, guard_ended)
    if isinstance(result, worker_panes.StoppedRunPassCompletion):
        from scripts.direct import progress_history
        from scripts.herdr import pass_notices

        _ = result.send_notice()
        notice = progress_history.stopped_run_notice(run, record["run_id"])
        # The stopped notice key is turn_end.TurnOutcome.STOPPED.
        receipt = ("sent: stopped pass notice" if isinstance(notice, progress_history.StoppedPassNotice)
                   and pass_notices.is_settled(run, notice.instance_id, "stopped") else "")
        return _save_delivery(path, f"finished: the pane pass {result.outcome}", suppressed=True,
                              director_delivery=receipt)
    if isinstance(result, worker_panes.Kept):
        print(f"detached_runs: {record['run_id']}: kept the pane pass: {result.blocker}", file=sys.stderr)
    if record.get("orphan_result_superseded"):
        return _save_delivery(path, SUPERSEDED_ORPHAN_DELIVERY, suppressed=True)
    return deliver(record, command_result(record), read_membership=read_membership)


def _clear_completion_pending(path: Path) -> None:
    try:
        lock = path.with_suffix(".record.lock").open("r")
    except FileNotFoundError:
        return
    with lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record = worker_lifecycle.read_json_object(path)
        if (_is_run_record(record) and path.name == f"{record['run_id']}.json"
                and record.get("completion_pending") is True):
            record["completion_pending"] = False
            write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))


def _complete_worker_dispatch(record: RunRecord) -> CompletionReplay:
    """Offer the finished run to the pass that started it."""
    member = _run_owner(record, staff.local_snapshot())
    if isinstance(member, staff.StaffRow) and member.kind == "worker":
        complete = cast(Callable[[staff.StaffId, RunRecord], CompletionReplay],
                        import_module("scripts.herdr.turn_end").run_finished)
        return complete(member.id, record)
    return CompletionReplay.HANDLED


# Keep the record lock at its path until the record is gone.
_RUN_FILES = ("{}.log", "{}.completion.lock", ".{}.delivery.lock", "{}.stop-staged",
              "{}" + CONFIRMED_STOP_SUFFIX, "{}" + PENDING_STOP_SUFFIX,
              "{}" + process_stop.RUN_SLICE_RECORD_SUFFIX, "{}.json", "{}.record.lock", "{}.scope-stop.lock")


def prune_finished(runs: Path) -> list[str]:
    """Delete received results when no reader needs the run files."""
    if not runs.is_dir():
        return []
    with (runs / ".start.lock").open("a") as admission:
        fcntl.flock(admission, fcntl.LOCK_EX)
        return _prune_finished_locked(runs)


def _prune_finished_locked(runs: Path) -> list[str]:
    """Delete received results while the caller holds the admission lock.

    Keep a worker result until the saved stage and reply prove completion.
    Keep another owner's result until that owner starts again.
    Keep stop notice evidence until the caller acknowledges the notice ID.
    """
    from scripts.build_hold.override_guard import SharedStateWriteRefused
    from scripts.direct import progress_history
    from scripts.herdr import worker_panes

    membership = staff.local_snapshot()
    records = [(path, raw) for path in sorted(runs.glob("*.json"))
               if (raw := worker_lifecycle.read_json_object(path)).get("run_id")]
    newest: dict[str, float] = {}
    for _, raw in records:
        owner = str(raw.get("worker", ""))
        newest[owner] = max(newest.get(owner, 0.0), _number(raw.get("started_at"), 0.0))
    passes: dict[staff.StaffId, dict[str, object]] = {}
    settled: dict[staff.StaffId, bool] = {}
    removed: list[str] = []
    for path, raw in records:
        run_id = raw.get("run_id")
        if (raw.get("status") != "finished" or raw.get("completion_pending")
                or not isinstance(run_id, str) or path.name != f"{run_id}.json"):
            continue
        started = _number(raw.get("started_at"), 0.0)
        staff_id = str(raw.get("staff_id", ""))
        member = membership.by_id(staff.StaffId(staff_id)) if staff_id else None
        director_owned = member is not None and member.kind in ("unit", "showrunner")
        if not _result_has_receipt(raw, director_owned=director_owned):
            continue
        if member is not None and member.kind == "worker":
            if member.id not in passes:
                passes[member.id] = worker_panes.worker_pass(member, runs.parent, record=membership)
            passed = passes[member.id]
            if passed and result_in_pass(raw, passed.get("instance_id"), since=passed.get("started_at") or 0):
                if member.id not in settled:
                    completion = progress_history.hook_completion(passed)
                    settled[member.id] = (
                        passed.get("status") == "completed"
                        and (not isinstance(completion, progress_history.HookCompletion) or completion.pane_closed)
                        and isinstance(worker_panes.recorded_completion_close(member, runs.parent, passed),
                                       worker_panes.CloseAllowed))
                if not settled[member.id]:
                    continue
        elif (member is not None or not staff_id) and started >= newest[str(raw.get("worker", ""))]:
            continue
        with record_lock(path):
            current = worker_lifecycle.read_json_object(path)
            if (current.get("run_id") != run_id or current.get("status") != "finished"
                    or current.get("stop_notice_id") or current.get("completion_pending")
                    or not _result_has_receipt(current, director_owned=director_owned)):
                continue
            if _has_saved_cgroup(current) and not _command_has_ended(current, _integer(current.get("pid"))):
                continue
            if _is_run_record(current):
                record = _with_confirmed_stop(path, current)
                if requests := record.get("hold_stop_requests"):
                    try:
                        _preserve_hold_stop_confirmations(requests)
                    except (OSError, SharedStateWriteRefused) as error:
                        print(f"detached_runs: kept {path}: could not copy hold stop confirmations: {error}",
                              file=sys.stderr)
                        continue
            for name in _RUN_FILES:
                (runs / name.format(run_id)).unlink(missing_ok=True)
        removed.append(run_id)
    return removed


def _preserve_hold_stop_confirmations(request_ids: Sequence[str]) -> None:
    """Copy confirmed signals before the runner deletes their source record."""
    from scripts.build_hold import override_guard, shared_state_defaults

    # The enforcer takes the release lock before the record lock.
    # Each marker has a unique request ID and can record the same signal twice.
    for request_id in request_ids:
        if shared_state_defaults.read_stop_confirmation(request_id) == "stopped":
            continue
        path = shared_state_defaults.stop_confirmation_path(request_id)
        override_guard.require_hold_write(path)
        shared_state_defaults.write_stop_confirmation(path, "stopped")


def _run_record_paths(runs: Path) -> list[Path]:
    """List run records; only an absent folder counts as empty."""
    try:
        with os.scandir(runs) as entries:
            return sorted(runs / entry.name for entry in entries if entry.name.endswith(".json"))
    except FileNotFoundError:
        return []


def _user_run_slice_directory() -> Path:
    uid = os.getuid()
    return (process_stop.CGROUP_ROOT / "user.slice" / f"user-{uid}.slice" / f"user@{uid}.service"
            / "builds.slice" / "builds-detached.slice")


def _run_candidates(runs: Path, *, scan_records: bool, slice_units: Collection[str] = ()) -> set[Path]:
    """Find records that the reader must check."""
    paths: set[Path] = set()
    try:
        with os.scandir(runs) as entries:
            for entry in entries:
                if entry.name.endswith(_RUN_INDEX_SUFFIXES):
                    paths.add(Path(entry.path).with_suffix(".json"))
                elif entry.name.endswith(".json") and (scan_records or
                        (slice_units and _command_slice_unit(entry.name.removesuffix(".json")) in slice_units)):
                    paths.add(Path(entry.path))
    except FileNotFoundError:
        pass
    return paths


def live_twin(runs: Path, worker: str, command: list[str], tree_key: str) -> RunRecord | None:
    """A pending run for the same worker, command, folder and tree key.
    After an interrupt on 2026-10-21, hana_catalyst-inspectors started its lint run three times
    on one tree; each run took memory, the cargo token and build time."""
    if not tree_key:
        return None
    for path in _run_record_paths(runs):
        raw = worker_lifecycle.read_json_object(path)
        if (raw.get("worker") == worker and raw.get("command") == command and raw.get("tree_key") == tree_key
                and _run_is_pending(path, raw, lambda pid: detached_run_process.supervises(pid, path))):
            return cast(RunRecord, cast(object, raw))
    return None


def worker_runs(runs: Path, worker: str, *, since: float = 0) -> list[RunRecord]:
    """Read this worker's runs that started during the selected dispatch."""
    found: list[RunRecord] = []
    for path in _run_record_paths(runs):
        raw = worker_lifecycle.read_json_object(path)
        if raw.get("worker") == worker and _number(raw.get("started_at"), 0) >= since:
            found.append(cast(RunRecord, cast(object, raw)))
    return found


def _record_owner(path: Path) -> str:
    """Read the fixed staff id from a new run name."""
    return path.stem.partition("@")[2]


def _registered_runs(runs: Path, identity: staff.StaffId) -> Generator[RunRecord]:
    for path in _run_record_paths(runs):
        if (owner := _record_owner(path)) and owner != identity:
            continue
        raw = worker_lifecycle.read_json_object(path)
        if _is_run_record(raw) and path.name == f"{raw['run_id']}.json":
            yield raw


class DeliveryTimeUnknown(Enum):
    UNRECORDED = "the run does not record when the worker received the result"


class WorkerResultDeferred(Enum):
    PENDING = "a finished run result still needs delivery"


DEFERRED_WORKER_RESULT = "deferred: "
FAILED_WORKER_SUBMISSION = "submission failed: "
UNCONFIRMED_WORKER_RESULT = "unconfirmed: "
FAILED_RESULT_PUSH = "result push failed: "
UNCONFIRMED_RESULT_PUSH = UNCONFIRMED_WORKER_RESULT + "result push: "
OUT_OF_PASS_RESULT = FAILED_RESULT_PUSH + "the result belongs to a different pane pass"


class UnboundWorkerResult(Enum):
    ONLY = "the worker has no active pass"


def result_in_pass(record: Mapping[str, object], pane_dispatch_id: object = "", *, since: object = 0) -> bool:
    """Check the pass ID, start time, or explicit unbound scope."""
    linked = record.get("pane_dispatch_id")
    if pane_dispatch_id is UnboundWorkerResult.ONLY:
        return linked in ("", None)
    if isinstance(pane_dispatch_id, str) and pane_dispatch_id and isinstance(linked, str) and linked:
        return linked == pane_dispatch_id
    return since is not None and _number(record.get("started_at"), 0) >= _number(since, 0)


def worker_result_pending(record: Mapping[str, object], pane_dispatch_id: object = "", *, since: object = 0,
                          transcript_received: bool = False) -> bool:
    """Check the scope and the saved or current worker receipt."""
    return (not transcript_received and not record.get("worker_received") and not record.get("director_result_delivery")
            and not record.get("result_suppressed")
            and result_in_pass(record, pane_dispatch_id, since=since))


def _legacy_delivery_unconfirmed(record: RunRecord) -> bool:
    """Identify a saved attempt that lacks the delivery fields."""
    return "delivery" in record and "delivery_failed" not in record


def _result_has_receipt(record: Mapping[str, object], *, director_owned: bool) -> bool:
    return bool(record.get("worker_received") or record.get("director_result_delivery")
                or record.get("director_delivery") and (not director_owned or record.get("result_suppressed")))


def director_alert_due(record: RunRecord, *, membership: staff.StaffSnapshot | None = None) -> bool:
    """Check whether a pending result needs the director."""
    if (record["status"] != "finished" or not worker_result_pending(record)
            or record.get("director_delivery") or _awaits_stop_completion(record)):
        return False
    if record.get("delivery_failed") or _worker_input_unconfirmed(record) or _deferred_retries_exhausted(record):
        return True
    membership = staff.snapshot() if membership is None else membership
    member = _run_owner(record, membership)
    if isinstance(member, RunOwnerUnavailable):
        return True
    return member.kind == "worker" and not _worker_pass_current(record, member, membership)


def _deferred_retries_exhausted(record: RunRecord) -> bool:
    retries = record.get("push_retries", 0)
    return (retries > 0 and record.get("delivery", "").startswith(DEFERRED_WORKER_RESULT)
            and retries >= conf.read("detached_runs").whole("RESULT_PUSH_RETRIES"))


def _awaits_stop_completion(record: RunRecord) -> bool:
    return (_cancels_pass(record) and record.get("completion_pending") is True
            and "delivery_failed" not in record and not record.get("worker_received"))


def worker_results(runs: Path, worker: staff.StaffRow, *, since: object, pane_dispatch_id: object = "",
                   received_runs: Collection[str] = (),
                   ) -> tuple[dict[str, float | DeliveryTimeUnknown | WorkerResultDeferred], set[str]]:
    """Find finished results and identify results from other passes."""
    results: dict[str, float | DeliveryTimeUnknown | WorkerResultDeferred] = {}
    other_passes: set[str] = set()
    for record in _registered_runs(runs, worker.id):
        if record.get("staff_id") != worker.id:
            continue
        if not result_in_pass(record, pane_dispatch_id, since=since):
            other_passes.add(record["run_id"])
            continue
        if record["status"] != "finished" or _awaits_stop_completion(record):
            continue
        if (not _worker_input_unconfirmed(record)
                and worker_result_pending(record, pane_dispatch_id, since=since,
                                          transcript_received=record["run_id"] in received_runs)):
            results[record["run_id"]] = WorkerResultDeferred.PENDING
        elif record.get("worker_received") or record["run_id"] in received_runs:
            results[record["run_id"]] = record.get("delivered_at", DeliveryTimeUnknown.UNRECORDED)
    return results, other_passes


@dataclass(frozen=True)
class LiveRunReadError:
    path: Path
    error: OSError | ValueError
    staff_ids: frozenset[staff.StaffId] = frozenset()

    @override
    def __str__(self) -> str:
        return f"{self.path}: {self.error}"


@dataclass(frozen=True)
class LiveRunEvidence:
    runs: tuple[RunRecord, ...]
    read_errors: tuple[LiveRunReadError, ...]

    def require_readable(self) -> list[RunRecord]:
        if self.read_errors:
            raise self.read_errors[0].error
        return list(self.runs)

    def report_errors(self) -> None:
        for error in self.read_errors:
            unit_runs.report_anomaly(" ".join(f"anomaly: {error}".splitlines()))


def live_runs(runs: Path, worker: str, *, identity: str = "") -> list[RunRecord]:
    """Return runs that still block completion."""
    def owns(raw: dict[str, object]) -> bool:
        return raw.get("staff_id") == identity if identity and raw.get("staff_id") else raw.get("worker") == worker

    evidence = _live_runs(runs, owns, frozenset({staff.StaffId(identity)}) if identity else frozenset())
    return evidence.require_readable()


def live_runs_for_staff(runs: Path, identities: frozenset[staff.StaffId]) -> list[RunRecord]:
    """Read live records for fixed staff identities, including renamed members."""
    evidence = live_run_evidence_for_staff(runs, identities)
    return evidence.require_readable()


def live_run_evidence_for_staff(runs: Path, identities: frozenset[staff.StaffId]) -> LiveRunEvidence:
    """Retain live runs and read errors so callers can distinguish idle from unknown."""
    return _live_runs(runs, lambda raw: isinstance(identity := raw.get("staff_id"), str) and identity in identities,
                      identities)


def live_runs_in_folders(folders: Mapping[Path, frozenset[staff.StaffId]]) -> list[RunRecord]:
    """Read runs that still block completion in the selected folders."""
    return live_run_evidence_in_folders(folders).require_readable()


def live_run_evidence_in_folders(folders: Mapping[Path, frozenset[staff.StaffId]], *,
                                 staff_names: Mapping[staff.StaffId, str] | None = None) -> LiveRunEvidence:
    """Read each live record once and identify the workers affected by read errors."""
    if not folders:
        return LiveRunEvidence((), ())
    supervisors = detached_run_process.supervisor_records()
    named: dict[Path, set[Path]] = {}
    found: list[RunRecord] = []
    errors: list[LiveRunReadError] = []
    slice_units: set[str] = set()
    if not isinstance(supervisors, detached_run_process.ProcessTableUnavailable):
        for path in supervisors:
            if path.parent.name == DETACHED_RUNS_DIR and path.parent.parent in folders:
                named.setdefault(path.parent.parent, set()).add(path)
    if sys.platform == "linux" and not isinstance(supervisors, detached_run_process.ProcessTableUnavailable):
        # Older launchers saved the slice identity before they wrote an index.
        directory = _user_run_slice_directory()
        try:
            with os.scandir(directory) as entries:
                slice_units = {entry.name for entry in entries if entry.name.endswith(".slice")}
        except FileNotFoundError:
            pass
        except OSError as error:
            affected = frozenset(member for identities in folders.values() for member in identities)
            errors.append(LiveRunReadError(directory, error, affected))
    for folder, identities in folders.items():
        directory = folder / DETACHED_RUNS_DIR
        try:
            paths = named.get(folder, set()) | _run_candidates(
                directory, scan_records=isinstance(supervisors, detached_run_process.ProcessTableUnavailable),
                slice_units=slice_units)
            evidence = _read_live_runs(
                sorted(paths), lambda raw: isinstance(identity := raw.get("staff_id"), str) and identity in identities,
                detached_run_process.supervises if isinstance(supervisors, detached_run_process.ProcessTableUnavailable)
                else lambda pid, path: pid in supervisors.get(path, ()),
                identities, staff_names=staff_names, supervised_paths=named.get(folder, set()))
        except OSError as error:
            errors.append(LiveRunReadError(directory, error, identities))
            continue
        found.extend(evidence.runs)
        errors.extend(evidence.read_errors)
    return LiveRunEvidence(tuple(found), tuple(errors))


if TYPE_CHECKING:
    _accounts_run_evidence: Callable[..., RunEvidence] = live_run_evidence_in_folders


def _recover_indexed_stop(path: Path, raw: dict[str, object]) -> None:
    if raw.get("stop_pass_requested") is not True and path.with_suffix(PENDING_STOP_SUFFIX).exists():
        raw.update(_read_stop_fields(path.with_suffix(CONFIRMED_STOP_SUFFIX), raw.get("run_id")))


def _run_is_pending(path: Path, raw: dict[str, object], supervisor_owns: Callable[[int], bool]) -> bool:
    # A stop can outlive its supervisor. The delivery process or reaper proves that its group ended.
    if _has_saved_cgroup(raw) and not _command_has_ended(raw, _integer(raw.get("pid"))):
        return True
    if raw.get("status") != "running":
        return False
    if raw.get("stop_pass_requested") is True or supervisor_owns(_integer(raw.get("pid"))):
        return True
    _recover_indexed_stop(path, raw)
    return raw.get("stop_pass_requested") is True


def _live_runs(runs: Path, owns: Callable[[dict[str, object]], bool],
               identities: frozenset[staff.StaffId]) -> LiveRunEvidence:
    try:
        paths = _run_candidates(runs, scan_records=True)
    except OSError as error:
        return LiveRunEvidence((), (LiveRunReadError(runs, error, identities),))
    return _read_live_runs(sorted(paths), owns, detached_run_process.supervises, identities)


def _read_live_runs(paths: Sequence[Path], owns: Callable[[dict[str, object]], bool],
                    supervises: Callable[[int, Path], bool], identities: frozenset[staff.StaffId], *,
                    staff_names: Mapping[staff.StaffId, str] | None = None,
                    supervised_paths: Collection[Path] = ()) -> LiveRunEvidence:
    found: list[RunRecord] = []
    errors: list[LiveRunReadError] = []
    for path in paths:
        identity = staff.StaffId(_record_owner(path))
        if identity and identities and identity not in identities:
            continue
        affected = frozenset({identity}) if identity else identities
        try:
            raw = worker_lifecycle.read_json_object(path)
            if not raw and not path.exists():
                if any(path.with_suffix(suffix).exists() for suffix in _RUN_INDEX_SUFFIXES):
                    raise worker_lifecycle.WorkerStateUnreadable(path, "the indexed run record is missing")
                if staff_names is not None and path in supervised_paths:
                    raise worker_lifecycle.WorkerStateUnreadable(path, "the live supervisor record is missing")
                continue
        except (OSError, ValueError) as error:
            errors.append(LiveRunReadError(path, error,
                                           identities if staff_names is not None and path in supervised_paths else affected))
            continue
        owner = raw.get("staff_id")
        name = raw.get("worker")
        legacy_owners: tuple[staff.StaffId, ...] = ()
        if staff_names is not None and not identity and owner in (None, "") and isinstance(name, str) and name:
            legacy_owners = tuple(member for member in identities if staff_names.get(member) == name)
            if not legacy_owners:
                continue
        if isinstance(owner, str) and owner and not identity:
            affected = frozenset({staff.StaffId(owner)})
        try:
            if staff_names is not None and (identity or not owner or not isinstance(owner, str) or owner in identities):
                if (not (isinstance(owner, str) and owner or legacy_owners)
                        or raw.get("status") not in ("running", "finished") or type(raw.get("pid")) is not int
                        or identity and (owner != identity or not _is_run_record(dict(raw)) or f"{raw.get('run_id')}.json" != path.name)):
                    raise worker_lifecycle.WorkerStateUnreadable(path, "invalid detached run record")
            if (legacy_owners or owns(raw)) and _run_is_pending(path, raw, lambda pid: supervises(pid, path)):
                if legacy_owners:
                    found.extend(cast(RunRecord, cast(object, {**raw, "staff_id": member})) for member in legacy_owners)
                else:
                    found.append(cast(RunRecord, cast(object, raw)))
        except (OSError, ValueError) as error:
            errors.append(LiveRunReadError(path, error, affected))
    return LiveRunEvidence(tuple(found), tuple(errors))


def resume_context(runs: Path, worker: str) -> str:
    """Name live runs and their persistent result files for a resumed worker."""
    lines: list[str] = []
    for record in live_runs(runs, worker):
        result = runs / f"{record['run_id']}.json"
        command = shlex.join(["cat", "--", str(result), record["log"]])
        lines.append(f"Detached run {record['run_id']} remains live. "
                     + f"Result: {result}; log: {record['log']}. Read it with: `{command}`. "
                     + "Its result follows this worker after the move.")
    return "\n".join(lines)


SCOPE_REFUSAL = ("detached_runs: Start with systemd-run --scope or systemd-run --user --scope. "
                 + "Use the exact option names in that order.")


def _command_program_index(command: list[str]) -> int:
    index = 0
    while index < len(command) and Path(command[index]).name == "env":
        index += 1
        while index < len(command) and command[index] in ("-u", "--unset"):
            index += 2
        if index < len(command) and command[index].startswith("-"):
            break
        while index < len(command) and "=" in command[index]:
            index += 1
    return index


def _uses_unsupported_systemd_run(command: list[str]) -> bool:
    """Require an exact scope prefix when systemd-run is the program."""
    index = _command_program_index(command)
    if index < len(command) and command[index].startswith("-"):
        return any("systemd-run" in argument for argument in command[index:])
    return (index < len(command) and Path(command[index]).name == "systemd-run"
            and command[index + 1:index + 2] != ["--scope"]
            and command[index + 1:index + 3] != ["--user", "--scope"])


def _place_command_in_run_slice(command: list[str]) -> list[str]:
    """Keep a direct systemd-run scope wrapper inside the caller's run slice."""
    index = _command_program_index(command)
    if index >= len(command) or Path(command[index]).name != "systemd-run":
        return command
    args = command[index + 1:]
    if args[:1] == ["--scope"]:
        args = ["--user", *args]
    if args[:2] != ["--user", "--scope"]:
        return command
    return [*command[:index + 1], *args[:2], "--slice-inherit", *args[2:]]


def command_start(args: argparse.Namespace) -> int:
    command = [str(part) for part in cast(list[object], getattr(args, "command", []) or [])]
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print("detached_runs: start needs a command after --", file=sys.stderr)
        return 2
    if _uses_unsupported_systemd_run(command):
        print(SCOPE_REFUSAL, file=sys.stderr)
        return 2
    session_dir = str(getattr(args, "session_dir", "") or "")
    name = str(getattr(args, "to", "") or "")
    caller = caller_from_environment(dict(os.environ))
    reference = ""
    if isinstance(caller, PaneCaller):
        if name and name != caller.name:
            print(f"detached_runs: --to {name} ignored; run belongs to worker {caller.name}", file=sys.stderr)
        session_dir, name = caller.session_dir, caller.name
        reference = caller.staff_id
    elif isinstance(caller, DirectorCaller) and session_dir and not name:
        name, reference = caller.name, caller.staff_id
    else:
        if bool(session_dir) != bool(name):
            print("detached_runs: --session-dir and --to go together", file=sys.stderr)
            return 2
        if not session_dir:
            return NOT_A_DETACHED_WORKER
        name = seat_name(session_dir, name)
    session_dir = str(Path(session_dir).resolve())
    label = str(getattr(args, "label", "") or "") or " ".join(command)
    kind = cast(DetachedRunKind, args.kind)
    done_file = str(getattr(args, "done_message_file", "") or "")
    director_dir = str(getattr(args, "director_dir", "") or "") or session_dir
    runs = _runs_dir(session_dir).resolve()
    runs.mkdir(parents=True, exist_ok=True)
    cwd = os.getcwd()
    tree_key = treekey.tree_key(cwd) or ""
    reaped = OrphanReapResult()
    try:
        with (runs / ".start.lock").open("a") as admission:
            fcntl.flock(admission, fcntl.LOCK_EX)
            reaped = _reap_orphans_locked(runs)
            if twin := live_twin(runs, name, command, tree_key):
                started = time.strftime("%H:%M:%S", time.localtime(twin["started_at"]))
                print(f"run {twin['run_id']} is already running for {name} on these files (started {started}, "
                      + f"log {twin['log']}); started nothing; its result arrives as your next message")
                return 0
            try:
                limit = conf.read("detached_runs").whole("LIVE_RUN_LIMIT")
            except conf.Unusable as error:
                print(f"detached_runs: {error}", file=sys.stderr)
                return 2
            active = live_runs(runs, name)
            if len(active) >= limit:
                details = "\n".join(f"  {run['run_id']}: {run['label']}" for run in active)
                print(f"detached_runs: live-run limit {limit} reached for {name}; started nothing.\n"
                      + f"Live runs:\n{details}\n"
                      + "Wait for a run's result; it arrives as your next message. "
                      + "Or put more files in one run.", file=sys.stderr)
                return LIVE_RUN_LIMIT_REACHED
            run_id = f"{time.strftime('%Y%m%dT%H%M%S')}-{os.getpid()}-{secrets.token_hex(2)}"
            identity = reference or _worker_reference(session_dir, name)
            if identity and not isinstance(caller, DirectorCaller):
                run_id += f"@{identity}"
            record_path = runs / f"{run_id}.json"
            log_path = runs / f"{run_id}.log"
            record: RunRecord = {
                "run_id": run_id, "status": "running", "session_dir": session_dir, "worker": name,
                "staff_id": identity, "label": label, "command": command,
                "kind": kind.value,
                "log": str(log_path), "started_at": time.time(), "pid": 0,
                "director_dir": director_dir, "done_message_file": done_file, "tree_key": tree_key,
            }
            from scripts.direct import progress_history

            if isinstance(caller, DirectorCaller) and reference:
                record["pane_dispatch_id"] = ""
            elif record["staff_id"]:
                dispatch = progress_history.active_dispatch(staff.StaffId(record["staff_id"]), Path(session_dir))
                if isinstance(dispatch, progress_history.ActiveDispatch):
                    record["pane_dispatch_id"] = dispatch.instance_id
                elif isinstance(dispatch, progress_history.NoActiveDispatch):
                    record["pane_dispatch_id"] = ""
                else:
                    record["pane_dispatch_id"] = {"unavailable": dispatch.reason}
            else:
                record["pane_dispatch_id"] = {"unavailable": "the worker staff row is unavailable"}
            with record_lock(record_path):
                write_text_atomic(record_path, json.dumps(record, indent=2, sort_keys=True))
            with log_path.open("ab") as log:
                supervisor = subprocess.Popen(
                    [str(Path(__file__).resolve().parents[1] / "lib/py"), str(Path(__file__).resolve()), "supervise", str(record_path)],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    start_new_session=True, cwd=cwd,
                )
            record["pid"] = supervisor.pid
            _ = _write_record(record_path, record)
    finally:
        reaped.complete()
    _ = prune_finished(runs)
    print(f"run {run_id} started detached for {name} (pid {supervisor.pid}, log {log_path}); "
          + "its result arrives as your next message")
    return 0


def _exit_status(returncode: int) -> int:
    return 128 - returncode if returncode < 0 else returncode


def _cut_line(line: str) -> str:
    limit = conf.read("detached_runs").whole("RESULT_LINE_CHARS")
    if len(line) <= limit:
        return line
    return f"{line[:limit]} [cut: {len(line) - limit} more characters]"


def _tail(path: Path, count: int, budget: int) -> list[str]:
    """Keep the latest lines within the message budget. Collapse repeated memory waits."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    collapsed: list[str] = []
    for line in lines:
        if (collapsed and line.startswith("still waiting for memory")
                and collapsed[-1].startswith("still waiting for memory")):
            collapsed[-1] = line
        else:
            collapsed.append(line)
    kept: list[str] = []
    total = 0
    for line in map(_cut_line, reversed(collapsed[-count:])):
        total += len(line) + 1
        if total > budget:
            break
        kept.append(line)
    return kept[::-1]


@dataclass(frozen=True)
class CompletedCommand:
    code: int


@dataclass(frozen=True)
class SupervisorLost:
    """The supervisor disappeared before it reported an exit status."""


CommandResult = CompletedCommand | SupervisorLost


def command_result(record: RunRecord) -> CommandResult:
    code = record.get("exit_code")
    return CompletedCommand(code) if isinstance(code, int) else SupervisorLost()


def _exit_words(result: CommandResult) -> str:
    return f"exit {result.code}" if isinstance(result, CompletedCommand) else "no exit status"


def result_text(record: RunRecord, result: CommandResult) -> str:
    exit_code = result.code if isinstance(result, CompletedCommand) else result
    stop_reason = record.get("stop_reason", "")
    if record.get("scope_error"):
        verdict = f"FAIL (cleanup; {_exit_words(result)})"
    elif stop_reason:
        verdict = f"STOPPED ({_exit_words(result)})"
    elif isinstance(exit_code, SupervisorLost):
        verdict = ORPHAN_VERDICT
    elif exit_code == 0:
        verdict = "PASS (exit 0)"
    elif exit_code == SUPERSEDED_STATUS:
        verdict = "SUPERSEDED (exit 76)"
    elif exit_code == TREE_CHANGED_STATUS:
        verdict = "CANCELLED (exit 77)"
    else:
        verdict = f"FAIL (exit {exit_code})"
    heading = "Run ended with no result" if isinstance(exit_code, SupervisorLost) else "Run finished"
    lines = [f"{heading}: ", f"Result: {verdict}", f"Log: {record['log']}"]
    if stop_reason:
        lines.append(f"Stop reason: {stop_reason}")
    if record.get("slice_leftovers"):
        lines.append("Cleanup stopped the processes that remained in the run slice.")
    if error := record.get("scope_error"):
        lines.append(f"Cleanup error: {error}")
    if exit_code == SUPERSEDED_STATUS:
        lines.append(SUPERSEDED_INSTRUCTION)
    elif exit_code == TREE_CHANGED_STATUS:
        lines.append(TREE_CHANGED_INSTRUCTION)
    cancellation = ""
    if exit_code == TREE_CHANGED_STATUS:
        # Keep the cancellation instruction when cleanup moves it outside the tail.
        try:
            with Path(record["log"]).open(encoding="utf-8", errors="replace") as log:
                cancellation = next((line.rstrip("\n") for line in log
                                     if line.startswith("verify.sh: cancelled — ")), "")
        except OSError:
            cancellation = ""
        if cancellation:
            lines.extend(["", cancellation])
    header = "\n".join(lines)
    limits = conf.read("detached_runs")
    tail_heading = f"\n\nLast log lines (lines over {limits.whole('RESULT_LINE_CHARS')} characters are cut):\n"
    tail = _tail(Path(record["log"]), RESULT_TAIL_LINES,
                 limits.whole("RESULT_TEXT_CHARS") - len(header) - len(tail_heading))
    if cancellation:
        tail = [line for line in tail if line != _cut_line(cancellation)]
    body = tail_heading + "\n".join(tail) if tail else ""
    label_budget = max(0, limits.whole("RESULT_TEXT_CHARS") - len(header) - len(body))
    lines[0] += record["label"][:label_budget]
    header = "\n".join(lines)
    return header + body


@contextlib.contextmanager
def _delivery_lock(path: Path) -> Generator[None]:
    with path.with_name(f".{path.stem}.delivery.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


class _WorkerPassDeliveryBlocked(RuntimeError):
    """Stop pane input when the pass cannot accept the result."""

    def __init__(self, detail: str, *, out_of_pass: bool = False) -> None:
        super().__init__(detail)
        self.out_of_pass: bool = out_of_pass


def _result_received(member: staff.StaffRow, membership: staff.StaffSnapshot, marker: str) -> bool:
    from scripts.message import send

    return send.WorkerResultReceipt(marker).received(member, membership)


def _worker_input_unconfirmed(record: RunRecord) -> bool:
    return record.get("worker_input_unconfirmed") is True or _legacy_delivery_unconfirmed(record)


def _worker_pass_current(record: RunRecord, member: staff.StaffRow, membership: staff.StaffSnapshot, *,
                         allow_unbound: bool = False, save_origin: bool = False) -> bool:
    from scripts.direct import progress_history
    from scripts.herdr import worker_panes

    result_run = Path(record["session_dir"])
    if allow_unbound:
        run = worker_panes.worker_run(member, record=membership)
    else:
        # The dispatch link identifies the current run without a search.
        dispatch = progress_history.recorded_dispatch_run(member.id)
        run = dispatch.directory if isinstance(dispatch, progress_history.RecordedDispatchRun) else result_run
        if run != result_run:
            return False
    passed = worker_panes.worker_pass(member, run, record=membership)
    linked = record.get("pane_dispatch_id")
    if allow_unbound and (not passed or (linked == "" and passed.get("status") != "active")):
        if (save_origin and passed.get("status") in ("completed", "error")
                and isinstance(instance := passed.get("instance_id"), str) and instance
                and (source := result_run.resolve()) != run.resolve()):
            worker_panes.record_replayed_result(member, run, instance, record["run_id"], source, record=membership)
        return linked is None or linked == ""
    return (passed.get("status") == "active" and run == result_run
            and result_in_pass(record, passed.get("instance_id"), since=passed.get("started_at") or 0))


class WorkerResultInput(Enum):
    TYPE = "submit the result to an idle worker"
    TURN_ENDED = "wait for the pane to become idle after the turn ends"


def deliver(record: RunRecord, result: CommandResult, *,
            worker_input: WorkerResultInput = WorkerResultInput.TYPE,
            read_membership: Callable[[], staff.StaffSnapshot] | None = None,
            on_submission: Callable[[], object] = lambda: None) -> str:
    """Deliver the command result to its current worker or director."""
    runs = _runs_dir(record["session_dir"])
    path = runs / f"{record['run_id']}.json"
    self_stop = record.get("self_stop") is True
    exit_code = result.code if isinstance(result, CompletedCommand) else result
    done_file = "" if record.get("slice_leftovers") or record.get("scope_error") else record["done_message_file"]
    if done_file and exit_code not in (0, SUPERSEDED_STATUS, TREE_CHANGED_STATUS) and not record.get("stop_reason"):
        return _save_delivery(path, f"nothing delivered: {_exit_words(result)} with a done message", suppressed=True)
    if done_file and exit_code == 0 and not record.get("stop_reason"):
        try:
            text = Path(done_file).read_text(encoding="utf-8")
        except OSError as exc:
            text = f"Run finished: {record['label']}\nResult: PASS (exit 0)\n(done message {done_file} unreadable: {exc})"
    else:
        text = result_text(record, result)
    from scripts.agents import shutdown_record
    from scripts.message import send

    marker = f"Detached run: {record['run_id']}"

    with _delivery_lock(path):
        current = _read_record(path)
        saved = current.get("delivery", "")
        if not worker_result_pending(current):
            return saved
        try:
            membership = (staff.snapshot if read_membership is None else read_membership)()
        except staff.StaffUnreadable as error:
            return _save_delivery(path, FAILED_RESULT_PUSH + str(error), failed=True)
        member = _run_owner(current, membership)
        if isinstance(member, RunOwnerUnavailable):
            if not self_stop or membership.by_id(staff.StaffId(current["staff_id"])) is not None:
                print(f"anomaly: {member.reason}", file=sys.stderr)
                return _save_delivery(path, "finished: worker retired", failed=True)
            try:
                member = worker_admission.parent(membership, run=Path(current["director_dir"] or current["session_dir"]))
            except (worker_admission.RunOwnerUnavailable, staff.StaffUnreadable) as error:
                return _save_delivery(path, FAILED_RESULT_PUSH + f"director unavailable: {error}", failed=True)

        if member.kind != "worker":
            director_unconfirmed = current.get("director_input_unconfirmed") or _worker_input_unconfirmed(current)
            if director_unconfirmed:
                with contextlib.suppress(OSError, ValueError):
                    if _result_received(member, membership, marker):
                        detail = f"already delivered: {current['run_id']}"
                        return _save_delivery(path, detail, director_result_delivery=detail, failed=False,
                                              director_unconfirmed=False)
                return saved
            options = send.parse(["--to", str(member.id), "--from", "detached-runs",
                                  "--timeout", str(send_budget.seconds()), "--text", marker + "\n" + text,
                                  *send.detached_result_notice_arguments(marker, direct_result=True)])
            _ = _save_delivery(path, UNCONFIRMED_RESULT_PUSH + "the send has no recorded outcome",
                               failed=True, director_unconfirmed=True)
            try:
                with staff.supplied_snapshot(membership):
                    sent = send.send(options)
            except (Exception, SystemExit) as error:
                detail = " ".join(str(error).splitlines()) or type(error).__name__
                _ = _save_delivery(path, UNCONFIRMED_RESULT_PUSH + detail, failed=True)
                raise
            return _save_director_delivery(path, sent)

        reason = ""
        try:
            if _result_received(member, membership, marker):
                return _save_delivery(path, f"already delivered: {current['run_id']}", worker_received=True)
        except (OSError, ValueError) as error:
            reason = f"worker transcript is unavailable: {error}"
        if _worker_input_unconfirmed(current):
            if not self_stop and not current.get("director_delivery"):
                holder = membership.parent_of(member)
                with contextlib.suppress(OSError, ValueError):
                    if holder is not None and _result_received(holder, membership, marker):
                        _ = _save_delivery(path, director_delivery=f"already delivered: {current['run_id']}")
            return saved

        from scripts.direct import recorder_state

        def check_pass(*, save_origin: bool = False) -> None:
            try:
                in_pass = _worker_pass_current(current, member, membership, allow_unbound=True,
                                               save_origin=save_origin)
            except (OSError, ValueError, recorder_state.OldRecorderState) as error:
                raise _WorkerPassDeliveryBlocked(
                    DEFERRED_WORKER_RESULT + f"worker pass is unavailable: {error}") from error
            if not in_pass:
                raise _WorkerPassDeliveryBlocked(OUT_OF_PASS_RESULT, out_of_pass=True)

        def before_input() -> None:
            check_pass(save_origin=True)
            _ = _save_delivery(path, UNCONFIRMED_WORKER_RESULT + "the prompt may have sent input",
                               failed=True, input_unconfirmed=True)
            _ = on_submission()

        def before_holder() -> None:
            check_pass()
            _ = _save_delivery(path, FAILED_RESULT_PUSH + "the director notice has no recorded outcome",
                               failed=True, input_unconfirmed=False)

        receipt = send.WorkerResultReceipt(marker, wait_for_idle=worker_input == WorkerResultInput.TURN_ENDED,
            worker_only=self_stop or bool(current.get("director_delivery")) or str(member.id) in shutdown_record.read(),
            before_input=before_input, before_holder=before_holder)
        try:
            check_pass()
            delivery = send.deliver_worker_text(member, membership, marker + "\n" + text,
                sender="detached-runs", timeout=send_budget.seconds(), reason=reason, receipt=receipt)
        except _WorkerPassDeliveryBlocked as blocked:
            return _save_delivery(path, str(blocked), failed=True if blocked.out_of_pass else None,
                                  input_unconfirmed=False)
        except (Exception, SystemExit) as error:
            detail = " ".join(str(error).splitlines()) or type(error).__name__
            uncertain = _read_record(path).get("worker_input_unconfirmed") is True
            prefix = UNCONFIRMED_WORKER_RESULT if uncertain else FAILED_RESULT_PUSH
            _ = _save_delivery(path, prefix + detail, failed=True, input_unconfirmed=uncertain)
            raise
        if isinstance(delivery, (send.WorkerResultHolderDelivery, send.RefusedRelayRequest, send.UncertainRelayDelivery)):
            return _save_director_delivery(path, delivery, holder=True)
        if isinstance(delivery, send.PaneTextDelivered):
            return _save_delivery(path, f"{delivery.outcome}: {delivery.detail}", worker_received=True)
        if isinstance(delivery, send.WorkerResultNotSubmitted):
            return _save_delivery(path, FAILED_WORKER_SUBMISSION + delivery.detail, failed=True, input_unconfirmed=False)
        if isinstance(delivery, send.WorkerResultUnconfirmed):
            return _save_delivery(path, UNCONFIRMED_WORKER_RESULT + delivery.detail, failed=True, input_unconfirmed=True)
        if delivery.outcome == "retry":
            if current.get("delivery_failed"):
                return saved
            return _save_delivery(path, DEFERRED_WORKER_RESULT + delivery.detail, failed=False, input_unconfirmed=False)
        detail = f"{delivery.outcome}: {delivery.detail}"
        return _save_delivery(path, FAILED_RESULT_PUSH + detail, failed=True, input_unconfirmed=False)


def _save_director_delivery(path: Path, result: send.Result, *, holder: bool = False) -> str:
    from scripts.message import send

    detail = f"{result.outcome}: {result.detail}"
    if result.outcome in send.DIRECTOR_RESULT_ACCEPTED:
        if holder:
            return _save_delivery(path, DEFERRED_WORKER_RESULT + "the director notice is recorded",
                                  director_delivery=detail, failed=False, director_unconfirmed=False)
        return _save_delivery(path, detail, director_result_delivery=detail, failed=False, director_unconfirmed=False)
    unconfirmed = (isinstance(result, send.UncertainRelayDelivery)
                   or result.outcome in ("failed", "retry", "pending", "held")
                   and not isinstance(result, send.RefusedRelayRequest))
    prefix = UNCONFIRMED_RESULT_PUSH if unconfirmed else FAILED_RESULT_PUSH
    return _save_delivery(path, prefix + detail, failed=True, director_unconfirmed=unconfirmed)


def _save_delivery(path: Path, delivery: str | None = None, *, failed: bool | None = None,
                   input_unconfirmed: bool | None = None, worker_received: bool = False, suppressed: bool = False,
                   director_delivery: str = "", director_result_delivery: str = "", director_unconfirmed: bool | None = None,
                   if_unattempted: bool = False) -> str:
    with record_lock(path):
        record = _read_record(path)
        if if_unattempted and ("delivery_failed" in record or not worker_result_pending(record)):
            return record.get("delivery", "")
        legacy = _legacy_delivery_unconfirmed(record)
        if delivery is not None:
            if "worker_input_unconfirmed" not in record:
                record["worker_input_unconfirmed"] = _worker_input_unconfirmed(record)
            record["delivery"] = delivery
            if not legacy:
                _ = record.setdefault("delivery_failed", False)
        if failed is not None and not legacy:
            record["delivery_failed"] = failed
        if input_unconfirmed is not None:
            record["worker_input_unconfirmed"] = input_unconfirmed
        if worker_received and not record.get("worker_received"):
            record.update(worker_received=True, delivered_at=time.time(), worker_input_unconfirmed=False,
                          delivery_failed=False)
        if suppressed:
            record["result_suppressed"] = True
        if director_unconfirmed is not None:
            record["director_input_unconfirmed"] = director_unconfirmed
        if director_delivery:
            record["director_delivery"] = director_delivery
        if director_result_delivery:
            record["director_result_delivery"] = director_result_delivery
        write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))
    return record.get("delivery", "")


def _worker_result_can_replay(record: RunRecord, read_membership: Callable[[], staff.StaffSnapshot]) -> bool:
    if not worker_result_pending(record) or _worker_input_unconfirmed(record):
        return False
    membership = read_membership()
    member = _run_owner(record, membership)
    return (isinstance(member, staff.StaffRow) and member.kind == "worker"
            and _worker_pass_current(record, member, membership, allow_unbound=True))


class WorkerResultReplay(Enum):
    NONE = "no result needs submission"
    SUBMITTED = "the worker accepted the result"
    RETRY = "the result can be sent to the worker again"


def submit_finished_worker_result(run: Path, worker: staff.StaffRow, *,
                                  worker_input: WorkerResultInput, pane_dispatch_id: object = "",
                                  since: object = 0,
                                  read_membership: Callable[[], staff.StaffSnapshot] | None = None,
                                  alerts_after_unlock: contextlib.ExitStack | None = None,
                                  on_submission: Callable[[], object] = lambda: None) -> WorkerResultReplay:
    """Submit one result and report pending results for the selected pass."""
    runs = run / DETACHED_RUNS_DIR
    cached_membership = cache(staff.snapshot if read_membership is None else read_membership)
    pending = False
    submitted = False

    def mark_submission() -> None:
        nonlocal submitted
        submitted = True
        _ = on_submission()

    for record in _pending_worker_results(runs, worker, pane_dispatch_id, since=since):
        submitted = False
        _ = deliver(record, command_result(record), worker_input=worker_input, read_membership=cached_membership,
                    on_submission=mark_submission)
        path = runs / f"{record['run_id']}.json"
        current = _read_record(path)
        if current.get("worker_received") and submitted:
            return WorkerResultReplay.SUBMITTED
        if worker_result_pending(current, pane_dispatch_id, since=since):
            if alerts_after_unlock is not None and not current.get("director_delivery"):
                _ = alerts_after_unlock.callback(_alert_director, path)
            if _worker_result_can_replay(current, cached_membership):
                pending = True
    return WorkerResultReplay.RETRY if pending else WorkerResultReplay.NONE


def _pending_worker_results(runs: Path, worker: staff.StaffRow, pane_dispatch_id: object = "", *,
                            since: object = 0) -> Generator[RunRecord]:
    for record in _registered_runs(runs, worker.id):
        if (record["status"] == "finished" and record.get("staff_id") == worker.id
                and not _awaits_stop_completion(record) and worker_result_pending(record, pane_dispatch_id, since=since)):
            yield record


def has_unbound_worker_result(run: Path, worker: staff.StaffRow) -> bool:
    """Check for a result that can resume a worker without an active pass."""
    return any(not _worker_input_unconfirmed(record)
               for record in _pending_worker_results(run / DETACHED_RUNS_DIR, worker, UnboundWorkerResult.ONLY))


def finished_unbound_worker_result_ids(run: Path, worker_id: staff.StaffId,
                                      candidate_ids: Collection[str]) -> Generator[str]:
    """Validate source records for the requested transcript markers."""
    run = run.resolve()
    session_dir = str(run)
    for run_id in candidate_ids:
        if not run_id or "/" in run_id or "\0" in run_id:
            continue
        path = run / DETACHED_RUNS_DIR / f"{run_id}.json"
        if (owner := _record_owner(path)) and owner != worker_id:
            continue
        try:
            record = worker_lifecycle.read_json_object(path)
        except worker_lifecycle.WorkerStateUnreadable:
            continue
        if (_is_run_record(record) and record["run_id"] == run_id and record["staff_id"] == worker_id
                and record["status"] == "finished" and not record.get("result_suppressed")
                and not _awaits_stop_completion(record)
                and result_in_pass(record, UnboundWorkerResult.ONLY)
                and record["session_dir"] == session_dir):
            yield run_id


def _alert_director(path: Path) -> None:
    """Save the director receipt after the sender accepts the alert."""
    from scripts.message import send

    path = path.resolve()
    try:
        with _delivery_lock(path):
            _ = path.stat()
            record = _read_record(path)
            if not worker_result_pending(record) or _awaits_stop_completion(record):
                _set_director_alert_due(path, False)
                return
            membership = staff.snapshot()
            member = _run_owner(record, membership)
            marker = f"Detached run: {record['run_id']}"
            unconfirmed = record.get("director_input_unconfirmed") or _worker_input_unconfirmed(record)
            if isinstance(member, staff.StaffRow):
                if member.kind == "worker":
                    with contextlib.suppress(OSError, ValueError):
                        if _result_received(member, membership, marker):
                            _ = _save_delivery(path, f"already delivered: {record['run_id']}", worker_received=True)
                            _set_director_alert_due(path, False)
                            return
                elif unconfirmed:
                    with contextlib.suppress(OSError, ValueError):
                        if _result_received(member, membership, marker):
                            detail = f"already delivered: {record['run_id']}"
                            _ = _save_delivery(path, detail, director_result_delivery=detail, failed=False,
                                               director_unconfirmed=False)
                            _set_director_alert_due(path, False)
                            return
            due = director_alert_due(record, membership=membership)
            _set_director_alert_due(path, due)
            if not due:
                return

            state_path = Path(record["director_dir"] or record["session_dir"]) / unit_runs.STATE_FILE
            lookup_error = ""
            try:
                fields = worker_lifecycle.read_json_object(state_path)
            except worker_lifecycle.WorkerStateUnreadable as error:
                fields = {}
                lookup_error = str(error)
            owner = unit_runs.run_owner(fields, membership)
            director = owner if isinstance(owner, staff.StaffRow) else membership.owner_of(record["staff_id"])
            if director is None or director.kind not in ("unit", "showrunner"):
                raise worker_admission.RunOwnerUnavailable(lookup_error or f"{state_path}: no director staff row")
            with contextlib.suppress(OSError, ValueError):
                if send.WorkerResultReceipt(marker).director_alert_received(director, membership):
                    _ = _save_delivery(path, director_delivery=f"already delivered: {record['run_id']}")
                    _set_director_alert_due(path, False)
                    return
            if record.get("delivery_failed"):
                state = "Result delivery failed."
            elif _deferred_retries_exhausted(record):
                state = "Result delivery reached the retry limit."
            else:
                state = "The run has no active pass."
            if _worker_input_unconfirmed(record) or record.get("director_input_unconfirmed"):
                state += " Result delivery is unconfirmed. The result may have arrived."
            text = (f"Detached run {record['run_id']}. {state}\n"
                    f"Run: {record['label']}\n"
                    f"Worker: {record['worker']}\n"
                    f"Result: {_exit_words(command_result(record))}\n"
                    f"Delivery: {record.get('delivery', '')}")
            with staff.supplied_snapshot(membership):
                alert = send.send(send.parse(["--to", str(director.id), "--from", "detached-runs",
                                              "--timeout", str(send_budget.seconds()), "--text", text,
                                              *send.detached_result_notice_arguments(marker)]))
            if alert.outcome not in send.DIRECTOR_RESULT_ACCEPTED:
                raise RuntimeError(f"{alert.outcome}: {alert.detail}")
            _ = _save_delivery(path, director_delivery=f"{alert.outcome}: {alert.detail}")
            _set_director_alert_due(path, False)
    except (Exception, SystemExit) as error:
        if isinstance(error, (FileNotFoundError, SystemExit)) and not path.exists():
            _set_director_alert_due(path, False)
            return
        detail = " ".join(str(error).splitlines())
        print(f"anomaly: {path.stem}: could not alert the director: {detail}", file=sys.stderr, flush=True)


def _retry_pending_result(path: Path) -> None:
    """Retry a pending result after the supervisor releases the completion lock."""
    from scripts.direct import recorder_state

    settings = conf.read("detached_runs")
    limit = settings.whole("RESULT_PUSH_RETRIES")
    delay = settings.number("RESULT_PUSH_RETRY_SECONDS")
    while True:
        record = _read_record(path)
        if not worker_result_pending(record) or record.get("push_retries", 0) >= limit:
            break
        try:
            membership = staff.local_snapshot()
            member = _run_owner(record, membership)
            if (isinstance(member, staff.StaffRow) and member.kind == "worker"
                    and not _worker_pass_current(record, member, membership, allow_unbound=True)):
                break
        except (OSError, ValueError, recorder_state.OldRecorderState):
            pass
        with record_lock(path):
            record = _read_record(path)
            if not worker_result_pending(record):
                break
            record["push_retries"] = record.get("push_retries", 0) + 1
            write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))
        time.sleep(delay)
        try:
            _ = deliver(record, command_result(record))
        except (Exception, SystemExit) as error:
            detail = " ".join(str(error).splitlines())
            print(f"detached_runs: {record['run_id']}: result retry failed: {detail}", file=sys.stderr)
    _alert_director(path)


def command_alert_director(args: argparse.Namespace) -> int:
    _alert_director(Path(str(getattr(args, "record", ""))).resolve())
    return 0


def command_deliver(args: argparse.Namespace) -> int:
    record_path = Path(str(getattr(args, "record", ""))).resolve()
    record = _read_record(record_path)
    has_slice = _has_saved_cgroup(record)
    if has_slice:
        with _scope_stop_lock(record_path, blocking=True):
            record = _read_record(record_path)
            if not _command_has_ended(record, record["pid"]):
                print(f"detached_runs: {record['run_id']}: the run slice has no confirmed end", file=sys.stderr)
                return 1
            if record.get("pending_hold_stop_requests") and (run_slice := record.get("command_slice")):
                _confirm_slice_end(record_path, run_slice)
                record = _read_record(record_path)
    if record.get("stop_pass_requested") and record["status"] != "finished" and not record.get("scope_error"):
        if "exit_code" not in record:
            print(f"detached_runs: {record['run_id']}: the stopped command has no confirmed exit", file=sys.stderr)
            return 1
        if not has_slice and not _stopped_group_has_ended(record):
            print(f"detached_runs: {record['run_id']}: the command group has no confirmed end", file=sys.stderr)
            return 1
    if _cancels_pass(record):
        completion = _finish_record(record_path, record)
        _alert_director(record_path)
        return 0 if completion == CompletionReplay.HANDLED else 1
    delivery = deliver(record, command_result(record))
    if _read_record(record_path).get("delivery_failed"):
        print(f"detached_runs: {record['run_id']}: {delivery}", file=sys.stderr)
        return 1
    return 0


def deliver_in_fresh_process(record_path: Path) -> int:
    """Import delivery code after the recorded command ends."""
    script = Path(__file__).resolve()
    launcher = str(script.parents[1] / "lib/py")
    try:
        completed = subprocess.run(
            [launcher, str(script), "deliver", str(record_path)],
            stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace", check=False,
        )
    except OSError as error:
        if cast(object, error.filename) == launcher and not _cancels_pass(_read_record(record_path)):
            _ = _save_delivery(record_path, FAILED_RESULT_PUSH + str(error), failed=True, if_unattempted=True)
        print(f"detached_runs: delivery process did not start: {error}", file=sys.stderr)
        return 1
    if completed.stderr:
        _ = sys.stderr.write(completed.stderr)
        if completed.returncode and not _cancels_pass(_read_record(record_path)):
            detail = completed.stderr.strip().splitlines()
            if detail:
                _ = _save_delivery(record_path, FAILED_RESULT_PUSH + detail[-1], failed=True, if_unattempted=True)
    return completed.returncode


def _command_slice_unit(run_id: str) -> str:
    slice_id = run_id.partition("@")[0].replace("-", "")
    return f"builds-detached-{slice_id}.slice"


def _command_scope_unit(kind: str, run_id: str) -> process_stop.ScopeUnit:
    scope_id = run_id.partition("@")[0]
    return process_stop.ScopeUnit(_command_slice_unit(run_id), f"detached-{kind}-{scope_id}.scope")


def scope_prefix(log: Path, environment: dict[str, str], *,
                 kind: DetachedRunKind = DetachedRunKind.DETECT) -> list[str]:
    """Start the command in its own slice when a scope is available."""
    runtime = environment.get("XDG_RUNTIME_DIR", "")
    if (not process_stop.supported() or environment.get("BUILDLOG_SCOPE", "1") == "0" or not runtime
            or not Path(runtime, "systemd", "private").is_socket() or shutil.which("systemd-run") is None):
        return []
    scope = _command_scope_unit(kind, log.stem)
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--expand-environment=no",
            *process_stop.scope_slice_args(scope.slice, environment={}), f"--unit={scope.unit}",
            "--", sys.executable, "-IS", "-c", SCOPE_SCRIPT, str(Path(__file__).resolve().parents[2]),
            scope.slice, scope.unit]


def _run(command: list[str], environment: dict[str, str], log: Path) -> int:
    """Publish the command identity and group, then run the command in its own session.

    A stop leaves the supervisor alive to record and deliver the result.
    The gate input stays open until the command ends.
    The supervisor saves the slice cleanup intent before it releases the watcher.
    """
    script = Path(__file__).resolve()
    try:
        with log.open("ab") as output:
            child = subprocess.Popen(["/bin/sh", "-c", COMMAND_GATE, "detached-command",
                                      str(script.parents[1] / "lib/py"), str(script), *command],
                                     env=environment, start_new_session=True, bufsize=0,
                                     stdin=subprocess.PIPE, stdout=output, stderr=subprocess.STDOUT)
    except OSError as exc:
        with log.open("a", encoding="utf-8") as output:
            _ = output.write(f"detached_runs: command did not start: {exc}\n")
        return 127

    assert child.stdin is not None
    path = Path(environment["UNIT_DETACHED_RECORD"])
    with child.stdin as gate:
        started = process_start.process_start(child.pid)
        if not isinstance(started, process_start.Started):
            with log.open("a", encoding="utf-8") as output:
                _ = output.write("detached_runs: command identity is unavailable; command did not start\n")
            # The gate shell reads the end of its input and exits 125.
            gate.close()
        else:
            with record_lock(path):
                record = _read_record(path)
                record.update(command_pid=child.pid, command_group=os.getpgid(child.pid),
                              command_started=started.start)
                supervisor = process_start.process_start(os.getpid())
                if isinstance(supervisor, process_start.Started):
                    record["supervisor_started"] = supervisor.start
                write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))
            _send_gate_line(gate, b"start\n")
        exit_code = _exit_status(child.wait())
        if not gate.closed:
            _ = _checkpoint_command_exit(path, exit_code, scoped_only=True)
            _send_gate_line(gate, b"done\n")
    return exit_code


def _checkpoint_command_exit(path: Path, exit_code: int, *, scoped_only: bool = False) -> RunRecord:
    """Save the exit status and any cleanup that must finish before delivery."""
    with record_lock(path):
        record = _read_record(path)
        if record["status"] == "finished" or (scoped_only and not _has_saved_cgroup(record)):
            return record
        updated = record.copy()
        updated["exit_code"] = exit_code
        if _has_saved_cgroup(record):
            updated["slice_cleanup_pending"] = True
            _ = updated.pop("finished_at", None)
        if updated != record:
            write_text_atomic(path, json.dumps(updated, indent=2, sort_keys=True))
        return updated


def _send_gate_line(gate: IO[bytes], line: bytes) -> None:
    """A group stop can end the gate shell and its watcher before they read."""
    with contextlib.suppress(BrokenPipeError):
        _ = gate.write(line)


class CompletionSourceLoader(SourceFileLoader):
    """Load the source that existed before the command ran."""

    def __init__(self, name: str, path: Path, source: bytes) -> None:
        super().__init__(name, str(path))
        self.source: bytes = source

    @override
    def get_code(self, fullname: str) -> CodeType:
        return compile(self.source, self.get_filename(fullname), "exec", dont_inherit=True)


class CompletionSources(MetaPathFinder):
    """Keep deferred imports on the same source as the completion handler."""

    def __init__(self, root: Path) -> None:
        self.modules: dict[str, CompletionSourceLoader] = {}
        for path in root.rglob("*.py"):
            parts = path.relative_to(root).with_suffix("").parts
            module = ".".join(("scripts", *(parts[:-1] if path.stem == "__init__" else parts)))
            if module not in sys.modules and not path.stem.startswith("test_"):
                self.modules[module] = CompletionSourceLoader(module, path, path.read_bytes())

    @override
    def find_spec(self, fullname: str, path: Sequence[str] | None = None,
                  target: ModuleType | None = None) -> ModuleSpec | None:
        loader = self.modules.get(fullname)
        return spec_from_file_location(fullname, loader.path, loader=loader) if loader is not None else None


@contextlib.contextmanager
def _completion_sources(root: Path) -> Generator[None]:
    # Keep module paths intact for code that uses __file__ to find data.
    sources = CompletionSources(root)
    sys.meta_path.insert(0, sources)
    try:
        for module in ("scripts.herdr.turn_end", "scripts.direct.assign", "scripts.message.send"):
            _ = import_module(module)
        yield
    finally:
        sys.meta_path.remove(sources)


def _finish_command_slice(path: Path, run_slice: process_stop.RunSliceIdentity) -> None:
    grace, kill_grace = _scope_stop_graces()
    with _scope_stop_lock(path, blocking=True):
        record = _read_record(path)
        if record.get("command_slice") != run_slice:
            raise process_stop.SliceStopFailed("the saved run slice changed during cleanup")
        committed = bool(record.get("stop_pass_requested"))
        if not (committed or record.get("slice_cleanup_pending")):
            return
        ended = (process_stop.slice_has_ended(run_slice) if committed
                 else process_stop.slice_ends_by(run_slice, time.monotonic() + grace))
        _finish_slice_stop(path, run_slice, ended=ended, grace=grace, kill_grace=kill_grace, cleanup=not committed)


def command_supervise(args: argparse.Namespace) -> int:
    record_path = Path(str(getattr(args, "record", "")))
    with (record_path.parent / ".start.lock").open("a") as admission:
        fcntl.flock(admission, fcntl.LOCK_EX)
        record = _read_record(record_path)
        if record["pid"] == 0:
            record["pid"] = os.getpid()
            record = _write_record(record_path, record)
    environment = dict(os.environ)
    _ = environment.pop(process_stop.DETACHED_SLICE_ENV, None)
    from scripts.lib.python_startup.sitecustomize import inherited_paths

    paths = inherited_paths(environment.get("PYTHONPATH", ""))
    if paths:
        environment["PYTHONPATH"] = os.pathsep.join(paths)
    else:
        _ = environment.pop("PYTHONPATH", None)
    environment.update({
        "UNIT_DETACHED_RUN": "1",
        "UNIT_RUN_DIR": record["session_dir"],
        "UNIT_TEAM_ROLE": record["worker"].rsplit("-", 1)[-1],
        "UNIT_DETACHED_RECORD": str(record_path.resolve()),
        "BUILDLOG_OWNER_STAFF_ID": record["staff_id"],
    })
    log = Path(record["log"])
    try:
        kind = DetachedRunKind(record.get("kind", DetachedRunKind.DETECT))
    except ValueError:
        kind = DetachedRunKind.DETECT
    prefix = scope_prefix(log, environment, kind=kind)
    with _completion_sources(Path(__file__).resolve().parents[1]):
        command = _place_command_in_run_slice(record["command"]) if prefix else record["command"]
        exit_code = _run(prefix + command, environment, log)
        with record_lock(record_path):
            record = _recover_staged_pane_stop(record_path, _read_record(record_path))
            retry_without_scope = bool(prefix) and "command_slice" not in record and not record.get("stop_reason")
        if retry_without_scope:
            exit_code = _run(record["command"], environment, log)
            with record_lock(record_path):
                record = _recover_staged_pane_stop(record_path, _read_record(record_path))
        # Deliver before marking finished: a launcher that reads the run as finished closes its inbox
        # unless the result is already held.
        record = _checkpoint_command_exit(record_path, exit_code)
        if run_slice := record.get("command_slice"):
            try:
                _finish_command_slice(record_path, run_slice)
            except (OSError, ValueError) as error:
                print(f"detached_runs: {record['run_id']}: slice cleanup failed: {error}", file=sys.stderr)
                return 1
        elif record.get("stop_pass_requested") and not _stopped_group_has_ended(record):
            grace, kill_grace = _scope_stop_graces()
            deadline = time.monotonic() + grace + kill_grace
            while not _stopped_group_has_ended(record):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    record["scope_error"] = "the command group did not end within the stop grace"
                    record = _write_record(record_path, record)
                    break
                time.sleep(min(0.25, remaining))
        delivery_exit = deliver_in_fresh_process(record_path)
        record = _read_record(record_path)
        cancelled = _cancels_pass(record)
        if cancelled:
            if delivery_exit == 0 and record["status"] == "finished":
                return 0
            if record["status"] == "running" and not _stopped_group_has_ended(record):
                return 1
        elif delivery_exit != 0:
            # The delivery process saves a checkpoint before it starts a send.
            _ = _save_delivery(
                record_path, FAILED_RESULT_PUSH + f"delivery process exited {delivery_exit}", failed=True, if_unattempted=True)
        completion = _finish_record(record_path, record)
        saved = worker_lifecycle.read_json_object(record_path)
        if _is_run_record(saved) and worker_result_pending(saved) and not _awaits_stop_completion(saved):
            if (saved.get("delivery_failed") or _worker_input_unconfirmed(saved) or saved.get("director_input_unconfirmed")
                    or saved.get("delivery", "").startswith(DEFERRED_WORKER_RESULT)):
                _retry_pending_result(record_path)
                saved = worker_lifecycle.read_json_object(record_path)
                if _is_run_record(saved) and saved.get("completion_pending"):
                    completion = _finish_record(record_path, saved)
            else:
                _alert_director(record_path)
        if saved.get("delivery_failed"):
            return 1
        if record.get("scope_error"):
            return 1
        if cancelled and completion != CompletionReplay.HANDLED:
            return 1
    return 0


def _wait_for_group(command: CommandGroup, deadline: float) -> None:
    """Wait for the saved command group within the stop grace."""
    budget = process_start.ProcessReadDeadline(deadline)
    while time.monotonic() < deadline:
        leader = _saved_process(command.group, command.started, budget=budget)
        if isinstance(leader, SavedProcessIdReused):
            return
        if isinstance(leader, (process_start.Gone, process_start.Zombie)):
            if not _group_is_live(command.group, budget=budget):
                return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.05, remaining))


def _stop_watched_group(path: Path, watched: CommandGroup) -> None:
    """Send TERM to the group that the watcher just left."""
    group_is_live = _group_is_live(watched.group)

    def verify_group() -> CommandGroup | CommandGroupUnverified:
        record = worker_lifecycle.read_json_object(path)
        if record.get("status") != "running" or _has_saved_cgroup(record) or _recorded_group(record) != watched:
            return CommandGroupUnverified()
        leader = _saved_process(watched.group, watched.started)
        if isinstance(leader, SavedProcessIdReused):
            return CommandGroupUnverified()
        if isinstance(leader, process_start.Unreadable) and not group_is_live:
            return CommandGroupUnverified()
        return watched

    with contextlib.suppress(ProcessLookupError):
        _ = stop_with_reason(path, SUPERVISOR_GONE_REASON, verify_group=verify_group,
                             signal_group=process_group.send_process_group)


def command_supervisor_gone(args: argparse.Namespace) -> int:
    """Stop the saved scope or command group after the supervisor pipe closes."""
    path = Path(str(getattr(args, "record", "")))
    use_pidfd = process_stop.supported()
    watched_group = None
    # The watcher inherits the group when the command starts.
    # Its membership proves the group even if the leader has exited.
    if not use_pidfd and (command := command_group(path)) is not None and os.getpgrp() == command.group:
        watched_group = command
    # Leave the group before TERM.
    os.setsid()

    def supervisor_is_gone() -> bool:
        record = _read_record(path)
        return not _has_saved_cgroup(record) or not detached_run_process.supervises(record["pid"], path)

    try:
        if use_pidfd:
            _ = stop_command(path, SUPERVISOR_GONE_REASON, check=supervisor_is_gone,
                             stop_pass=False, retry_slice_read=True)
        elif watched_group is not None:
            _stop_watched_group(path, watched_group)
    except OSError as error:
        print(f"detached_runs: {path.stem}: stop failed: {error}", file=sys.stderr)
        return 1
    record = _read_record(path)
    group_stop = not use_pidfd and bool(record.get("stop_reason"))
    if group_stop and not _has_saved_cgroup(record) and (command := _recorded_group(record)) is not None:
        grace, _ = _scope_stop_graces()
        _wait_for_group(command, time.monotonic() + grace)
    elif record.get("scope_error") and not _has_saved_cgroup(record):
        grace, _ = _scope_stop_graces()
        deadline = time.monotonic() + grace
        budget = process_start.ProcessReadDeadline(deadline)
        while time.monotonic() < deadline and not _command_has_ended(record, record["pid"], budget=budget):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.05, remaining))
    _ = reap_orphans(str(path.resolve().parent.parent))
    return 0


def command_record_exit(args: argparse.Namespace) -> int:
    """Save the command status before its orphan record is completed."""
    path = Path(str(getattr(args, "record", "")))
    caller = int(getattr(args, "pid", 0)) or os.getppid()
    with record_lock(path):
        record = _read_record(path)
        if record["status"] != "running" or record.get("command_pid") != caller:
            return 0
        started = _saved_process(caller, record.get("command_started"))
        if not isinstance(started, process_start.Started):
            return 0
        record["exit_code"] = int(getattr(args, "exit_code", 0))
        write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))
    return 0


def command_stop(args: argparse.Namespace) -> int:
    path = Path(str(getattr(args, "record", ""))).resolve()
    try:
        if stop_command(path, str(getattr(args, "reason", ""))):
            print(f"stopped {path.stem}: its result comes from the supervisor")
            return 0
    except OSError as error:
        print(f"detached_runs: {path.stem}: stop failed: {error}", file=sys.stderr)
        return 1
    raw = worker_lifecycle.read_json_object(path)
    if error := raw.get("scope_error"):
        print(f"detached_runs: {path.stem}: stop unconfirmed: {error}", file=sys.stderr)
        return 1
    _recover_indexed_stop(path, raw)
    if raw.get("stop_pass_requested") is True:
        print(f"{path.stem} already has a stop request", file=sys.stderr)
        return 1
    print(f"{path.stem} is not running or its process identity changed; nothing stopped", file=sys.stderr)
    return 1


def command_reap(args: argparse.Namespace) -> int:
    for run_id in reap_orphans(str(getattr(args, "session_dir", "")), str(getattr(args, "worker", "") or "")):
        print(f"run {run_id} ended: its supervisor is gone")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    verbs = parser.add_subparsers(dest="verb", required=True)
    start = verbs.add_parser("start", help="run a command detached unless the caller already has the same run live")
    _ = start.add_argument("--session-dir", default="")
    _ = start.add_argument("--to", default="")
    _ = start.add_argument("--director-dir", default="", help="the run folder whose director hears results")
    _ = start.add_argument("--label", default="")
    _ = start.add_argument("--kind", type=DetachedRunKind, choices=list(DetachedRunKind), default=DetachedRunKind.DETECT)
    _ = start.add_argument("--done-message-file", default="")
    _ = start.add_argument("command", nargs=argparse.REMAINDER)
    start.set_defaults(handler=command_start)
    supervise = verbs.add_parser("supervise", help="run one recorded command and deliver its result")
    _ = supervise.add_argument("record")
    supervise.set_defaults(handler=command_supervise)
    gone = verbs.add_parser("supervisor-gone", help="stop and report a run whose supervisor ended first")
    _ = gone.add_argument("record")
    gone.set_defaults(handler=command_supervisor_gone)
    record_exit = verbs.add_parser("record-exit", help="save a command status without completing its run")
    _ = record_exit.add_argument("--pid", type=int, default=0)
    _ = record_exit.add_argument("record")
    _ = record_exit.add_argument("exit_code", type=int, choices=range(256))
    record_exit.set_defaults(handler=command_record_exit)
    delivery = verbs.add_parser("deliver", help="deliver one recorded result from the current code tree")
    _ = delivery.add_argument("record")
    delivery.set_defaults(handler=command_deliver)
    alert = verbs.add_parser("alert-director", help="alert the director if a result still needs attention")
    _ = alert.add_argument("record")
    alert.set_defaults(handler=command_alert_director)
    stop = verbs.add_parser("stop", help="stop a running command; its supervisor delivers the stopped result")
    _ = stop.add_argument("--reason", required=True, help="the Stop reason line of the result")
    _ = stop.add_argument("record")
    stop.set_defaults(handler=command_stop)
    reap = verbs.add_parser("reap", help="end the running records whose supervisor is gone")
    _ = reap.add_argument("--session-dir", required=True)
    _ = reap.add_argument("--worker", default="")
    reap.set_defaults(handler=command_reap)
    args = parser.parse_args(argv)
    handler = cast("Callable[[argparse.Namespace], int]", getattr(args, "handler"))
    return handler(args)


if __name__ == "__main__":
    if sys.argv[1:2] == ["supervise"]:
        for number in CANCELLATION_SIGNALS:
            _ = signal.signal(number, signal.SIG_DFL)
    sys.exit(main())
