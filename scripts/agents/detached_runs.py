#!/usr/bin/env python3
"""Run a worker command detached and deliver its result through the native worker route.

Start writes a run record and launches the shell waiter.
The shell waits for the command. Finish saves its exit. A separate process delivers the result.
A unit director or showrunner names its run folder and receives its result through send.py.
Reap finishes records whose supervisor disappeared and delivers their results.
The command runs in its own session; the record names its process group.
`stop` uses the run's slice on Linux and the saved group on systems without pidfds.
If the shell dies, reap uses the saved command identity to check whether the command ended.
Exit 3 means that the caller is neither a registered worker nor a director with a run folder.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Callable, Collection, Generator, Hashable, Mapping, Sequence

import argparse
import contextlib
import errno
import fcntl
import json
import math
import os
import re
import secrets
import select
import shlex
import signal
import stat
import subprocess
import sys
import time
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum, StrEnum
from functools import cache, partial
from importlib import import_module
from itertools import islice
from pathlib import Path
from typing import IO, TYPE_CHECKING, BinaryIO, Final, Literal, Protocol, TypedDict, TypeGuard, cast, override

from scripts.production.development_roles import base_kind
from scripts.agents import detached_run_process, worker_lifecycle
from scripts.agents.detached_run_record import (
    CONFIRMED_STOP_SUFFIX, RunRecord as CommandRunRecord,
    is_detached_run_record, read_detached_record_if_present,
    read_detached_stop_fields as _read_stop_fields, with_confirmed_detached_stop,
)
from scripts.buildlog import treekey
from scripts.lib import (atomic_file, cancellation, conf, process_group, process_start, process_stop, unit_runs,
                         verify_script_pin)
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.process_stop import run_file_lock
from scripts.lib.cancellation import CANCELLATION_SIGNALS, defer_cleanup_signals
from scripts.production import staff

if TYPE_CHECKING:
    from scripts.lib.release_waiter import IntervalReleasePolling, LocalReleaseEvents
    from scripts.accounts.session_state import RunEvidence
    from scripts.build_queue.admission_records import ItemPayload, ItemRecord
    from scripts.herdr import worker_panes
    from scripts.message import send
    from scripts.production import worker_admission

# The budget covers direct and deferred imports, including orphan recovery during start.
_ENTRY_MODULES: Final = frozenset({
    "__future__", "_abc", "_ast", "_bisect", "_blake2", "_bz2", "_codecs", "_collections", "_collections_abc",
    "_colorize", "_compression", "_contextvars", "_ctypes", "_datetime", "_decimal", "_frozen_importlib_external",
    "_functools", "_hashlib", "_heapq", "_io", "_json", "_locale", "_lzma", "_opcode", "_opcode_metadata",
    "_operator", "_posixshmem", "_posixsubprocess", "_queue", "_random", "_scproxy", "_signal", "_sitebuiltins",
    "_socket", "_sre", "_stat", "_statistics", "_string", "_struct", "_sysconfigdata__darwin_darwin",
    "_sysconfigdata__darwin_darwin_darwin", "_sysconfigdata__linux_x86_64-linux-gnu", "_tokenize", "_typing",
    "_uuid", "_weakrefset", "_winapi", "_wmi", "_zoneinfo", "abc", "argparse", "array", "ast", "atexit", "base64",
    "binascii", "bisect", "bz2", "codecs", "collections", "collections.abc", "concurrent", "concurrent.futures",
    "concurrent.futures._base", "concurrent.futures.thread", "contextlib", "contextvars", "copy", "copyreg",
    "ctypes", "ctypes._endian", "dataclasses", "datetime", "decimal", "dis", "encodings", "encodings.aliases",
    "encodings.utf_8", "enum", "errno", "fcntl", "fnmatch", "fractions", "functools", "genericpath", "gettext",
    "glob", "grp", "gzip", "hashlib", "heapq", "hmac", "importlib", "importlib._abc", "importlib.machinery",
    "importlib.util", "inspect", "io", "ipaddress", "itertools", "json", "json.decoder", "json.encoder",
    "json.scanner", "keyword", "linecache", "locale", "logging", "lzma", "marshal", "math", "mmap", "msvcrt", "nt",
    "ntpath", "numbers", "opcode", "operator", "os", "pathlib", "pathlib._abc", "pathlib._local", "pkgutil", "platform",
    "posix", "posixpath", "pwd", "queue", "random", "re", "re._casefix", "re._compiler", "re._constants",
    "re._parser", "reprlib", "scripts", "scripts.accounts", "scripts.accounts.account_colors", "scripts.accounts.account_faults",
    "scripts.accounts.accounts", "scripts.accounts.claude_login", "scripts.accounts.moves",
    "scripts.accounts.next_moves", "scripts.accounts.refusals", "scripts.accounts.role_map",
    "scripts.accounts.session_state", "scripts.accounts.status_note", "scripts.accounts.worker_names",
    "scripts.agents", "scripts.agents.catch_up", "scripts.agents.code_mode", "scripts.agents.codex_trust",
    "scripts.agents.detached_run_process", "scripts.agents.detached_run_record", "scripts.agents.detached_runs",
    "scripts.agents.member_launch",
    "scripts.agents.pane_record", "scripts.agents.remote", "scripts.agents.shutdown_record",
    "scripts.agents.staff_record", "scripts.agents.stop_results", "scripts.agents.worker_lifecycle",
    "scripts.alerts", "scripts.alerts.registry", "scripts.alerts.switch", "scripts.astra",
    "scripts.astra.astra_work", "scripts.astra.design_roles", "scripts.berth", "scripts.berth.work_order",
    "scripts.build_queue", "scripts.build_queue.admission_jobs", "scripts.build_queue.snapshot_codec",
    "scripts.buildlog", "scripts.buildlog.parse", "scripts.buildlog.repository", "scripts.buildlog.store",
    "scripts.buildlog.treekey", "scripts.direct", "scripts.direct.assign", "scripts.direct.assign_gate",
    "scripts.direct.pass_record", "scripts.direct.phase_reservation", "scripts.direct.phase_table",
    "scripts.direct.plan_history", "scripts.direct.progress_history", "scripts.direct.recorder_state",
    "scripts.direct.turn_wait", "scripts.herdr", "scripts.herdr.herdr", "scripts.herdr.herdr_types",
    "scripts.herdr.launch_records", "scripts.herdr.message_proof", "scripts.herdr.pane_env",
    "scripts.herdr.pane_launch", "scripts.herdr.pane_reader", "scripts.herdr.pass_notices", "scripts.herdr.place", "scripts.herdr.turn_end",
    "scripts.herdr.worker_panes", "scripts.lib", "scripts.lib.agent_program", "scripts.lib.agent_scope", "scripts.lib.atomic_file",
    "scripts.lib.autocompact", "scripts.lib.berth_board", "scripts.lib.berth_bound", "scripts.lib.boot_identity",
    "scripts.lib.build_folder_lock", "scripts.lib.build_folder_names", "scripts.lib.build_folders",
    "scripts.lib.build_steps", "scripts.lib.cancellation", "scripts.lib.cargo_output",
    "scripts.lib.cargo_target_config", "scripts.lib.claude_flags", "scripts.lib.codex_models_cache",
    "scripts.lib.conf", "scripts.lib.conf_reads", "scripts.lib.copy_record", "scripts.lib.display_text",
    "scripts.lib.file_lock", "scripts.lib.folder_publication", "scripts.lib.gate_state_paths",
    "scripts.lib.git_exclude", "scripts.lib.git_files", "scripts.lib.installed_tools", "scripts.lib.intervals",
    "scripts.lib.legacy_identity", "scripts.lib.limit_stops", "scripts.lib.lock_holder", "scripts.lib.machines",
    "scripts.lib.models_registry", "scripts.lib.nix_env", "scripts.lib.operation_deadline",
    "scripts.lib.operation_environment", "scripts.lib.path_within", "scripts.lib.peer_reach", "scripts.lib.probe_session",
    "scripts.lib.proc_text", "scripts.lib.process_failure", "scripts.lib.process_group",
    "scripts.lib.process_start", "scripts.lib.process_stop", "scripts.lib.python_startup",
    "scripts.lib.python_startup.runtime_test_proof", "scripts.lib.python_startup.sitecustomize",
    "scripts.lib.recorder_snapshot", "scripts.lib.registry_rows", "scripts.lib.removal_guard",
    "scripts.lib.resume_message", "scripts.lib.scratch", "scripts.lib.script_envelope",
    "scripts.lib.script_prompts", "scripts.lib.session_folder", "scripts.lib.session_footer",
    "scripts.lib.session_paths", "scripts.lib.showrunner_state", "scripts.lib.ssh_command", "scripts.lib.ssh_text",
    "scripts.lib.terminal_cells", "scripts.lib.testing_marker", "scripts.lib.time_limit",
    "scripts.lib.transcripts", "scripts.lib.unit_runs", "scripts.lib.user_zone", "scripts.lib.verify_script_pin",
    "scripts.maintenance", "scripts.maintenance.schedule", "scripts.message", "scripts.message.address",
    "scripts.message.codex_daemon", "scripts.message.postmaster", "scripts.message.process_identity",
    "scripts.message.rca", "scripts.message.relay_identity", "scripts.message.repeat_guard",
    "scripts.message.review_hold", "scripts.message.send", "scripts.message.send_budget",
    "scripts.message.send_result", "scripts.message.session_records", "scripts.message.session_send",
    "scripts.message.sessions", "scripts.notify", "scripts.notify.decision_priority", "scripts.notify.gpu_xid",
    "scripts.notify.push_catalog", "scripts.notify.push_reference", "scripts.notify.push_texts",
    "scripts.notify.question_pushes", "scripts.notify.silence", "scripts.notify.user_action", "scripts.production",
    "scripts.production.claude_table_layout", "scripts.production.development_roles",
    "scripts.production.display_cells", "scripts.production.duty_alert", "scripts.production.hold_registry",
    "scripts.production.hold_words", "scripts.production.issues", "scripts.production.nate_turns",
    "scripts.production.nightly_schedule", "scripts.production.production_doc",
    "scripts.production.production_names", "scripts.production.record_store", "scripts.production.session_staff",
    "scripts.production.showrunners", "scripts.production.staff", "scripts.production.stall_watch_config",
    "scripts.production.unit_config", "scripts.production.unit_lookup", "scripts.production.unit_names",
    "scripts.production.worker", "scripts.production.worker_admission", "scripts.usage",
    "scripts.usage.agents_log", "scripts.usage.rollouts", "scripts.whoami", "scripts.whoami.account",
    "scripts.whoami.agent_accounts", "scripts.whoami.mac_fallback_token", "scripts.whoami.note_file",
    "scripts.whoami.quota_state", "scripts.whoami.run_out", "scripts.whoami.usage_store", "scripts.worktree",
    "scripts.worktree.worktree_records", "secrets", "select", "selectors", "shlex", "shutil", "signal", "site",
    "sitecustomize", "socket", "stat", "statistics", "string", "struct", "subprocess", "sysconfig", "tempfile",
    "termios", "textwrap", "threading", "time", "token", "tokenize", "tomllib", "tomllib._parser", "tomllib._re",
    "tomllib._types", "traceback", "types", "typing", "unicodedata", "urllib", "urllib.parse", "usercustomize",
    "uuid", "warnings", "weakref", "zipimport", "zlib", "zoneinfo", "zoneinfo._common", "zoneinfo._tzpath",
})

START_MODULES: Final = (_ENTRY_MODULES - {"scripts.direct.progress_history"}) | frozenset({
    "scripts.aws_target", "scripts.aws_target.gate_pin", "scripts.build_hold", "scripts.build_hold.override_guard",
    "scripts.build_hold.owning_session", "scripts.build_hold.shared_state_defaults",
    "scripts.build_queue.admission_records", "scripts.build_queue.execution_identity",
    "scripts.build_queue.placement", "scripts.build_queue.progress_profile", "scripts.build_queue.remote_use",
    "scripts.build_queue.scope_activity", "scripts.build_targets", "scripts.build_targets.execution_transport",
    "scripts.build_targets.target_config", "scripts.copies", "scripts.copies.copies",
    "scripts.direct.runner_result", "scripts.lib.command_locks", "scripts.lib.process_lineage",
    "scripts.lib.process_stat", "scripts.lib.session_call", "scripts.lib.suite_runners", "scripts.lib.test_phase",
    "scripts.mac_test", "scripts.mac_test.claim_state", "scripts.mac_test.mirror_root",
})
FINISH_MODULES: Final = _ENTRY_MODULES | {
    "scripts.astra.astra_roles", "scripts.build_hold.override_guard", "scripts.build_hold.shared_state_defaults",
    "scripts.lint.style_review", "scripts.lib.process_stat", "scripts.lib.run_result",
}
# result_text reads the no-tests prefix from run_result.
DELIVER_MODULES: Final = _ENTRY_MODULES | {"scripts.lib.process_stat", "scripts.lib.run_result"}


# Exit status of `start` when no worker or director owns the run: run the command attached.
NOT_A_DETACHED_WORKER = 3
# A worker at its live-run limit must keep its command pending, never run it attached.
LIVE_RUN_LIMIT_REACHED = 4
# The attached Verify owner removes its copy after this refusal.
PINNED_SUPERVISOR_START_FAILED = 125
PINNED_SUPERVISOR_PID_WRITE_FAILED = 126
PIN_READY_FD = "VERIFY_SUPERVISOR_READY_FD"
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
# Preserve the stop reason in records from the pipe watcher.
SUPERVISOR_GONE_REASON = "the supervisor ended before the command, so its watcher stopped the command"
WAITER_LOSS_NOTE = "Recovery: the waiter ended before it finished the run."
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
FINISH_RETRY = os.EX_TEMPFAIL
FINISH_WITHOUT_SCOPE = 79
FINISH_FAILED = 80
FINISH_RETRY_NOW = 81

STAGED_STOP_SUFFIX = ".stop-staged"


class DetachedRunKind(StrEnum):
    DETECT = "detect"
    PYTHON_TESTS = "python-tests"
    OTHER = "other"


class PaneResultAttempt(TypedDict):
    session: str
    submitted_at: float
    transcript_path: str
    transcript_identity: str


class RunRecord(CommandRunRecord, TypedDict, total=False):
    shell_waiter: Literal[True]
    machine_finisher: Literal[True]
    finish_source_root: str
    waiter_pin: dict[str, str]
    waiter_stop_requested: Literal[True]
    scope_attempted: Literal[True]
    worker_result_attempt: PaneResultAttempt
    worker_park_confirmed: Literal[True]
    pane_submit_failure_counted: Literal[True]
    push_alert_delivery: str
    push_alert_missing_director_reported: Literal[True]
    push_alert_reported_causes: list[str]
    push_alert_failed_sends: int | Literal["exhausted"]
    copies_source_released: Literal[True]
    item: ItemPayload


def _recorded_item(raw: object) -> ItemRecord:
    from scripts.build_queue.admission_records import ItemRecord

    match raw:
        case {"item": str(item), "source": str(source)}:
            return ItemRecord.from_source(item or "MISSING", source)
        case _:
            raise ValueError("A detached run item must contain its item and source.")


def _valid_delivery_fields(fields: Mapping[str, object]) -> bool:
    attempt = fields.get("worker_result_attempt")
    if attempt is not None and not isinstance(attempt, dict):
        return False
    causes = fields.get("push_alert_reported_causes", [])
    failed_sends = fields.get("push_alert_failed_sends", 0)
    return (isinstance(causes, list)
            and all(isinstance(cause, str) for cause in cast(list[object], causes))
            and (failed_sends == "exhausted"
                 or isinstance(failed_sends, int) and not isinstance(failed_sends, bool) and failed_sends >= 0)
            and isinstance(fields.get("push_alert_delivery", ""), str)
            and all(key not in fields or fields[key] is True
                    for key in ("pane_submit_failure_counted", "push_alert_missing_director_reported",
                                "worker_park_confirmed", "shell_waiter", "machine_finisher", "scope_attempted",
                                "waiter_stop_requested"))
            and isinstance(fields.get("finish_source_root", ""), str))


def _is_run_record(fields: dict[str, object]) -> TypeGuard[RunRecord]:
    return _valid_delivery_fields(fields) and is_detached_run_record(fields)


def _read_record_if_present(path: Path) -> RunRecord | None:
    record = read_detached_record_if_present(path)
    if record is None:
        return None
    if not _valid_delivery_fields(record):
        raise SystemExit(f"detached_runs: {path} has invalid delivery fields")
    run = cast(RunRecord, record)
    if "item" in run:
        _ = _recorded_item(run["item"])
    return run


def _read_record(path: Path) -> RunRecord:
    record = _read_record_if_present(path)
    if record is None:
        raise SystemExit(f"detached_runs: {path} is not a run record")
    return record


@dataclass(frozen=True)
class NotDetachedWorker:
    """The caller is not a registered worker, so its command runs attached."""


@dataclass(frozen=True)
class ReadOnlyReviewerCaller:
    """A registered reviewer whose seat cannot start a detached run."""

    name: str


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


Caller = ReadOnlyReviewerCaller | PaneCaller | DirectorCaller | NotDetachedWorker


def caller_from_environment(environment: dict[str, str]) -> Caller:
    """Find the worker, unit director, or showrunner through its current session."""
    membership = staff.local_snapshot()
    member = membership.by_current_session(staff.runtime_id())
    if member is None or base_kind(member.kind) != "worker":
        identity = environment.get("CODEX_THREAD_ID") or environment.get("CLAUDE_CODE_SESSION_ID", "")
        member = membership.by_current_session(identity) or member
    if member is not None and base_kind(member.kind) == "worker":
        from scripts.herdr import worker_panes

        if isinstance(member.role, staff.KnownWorkerRole) and member.role.value in worker_panes.REVIEW_ROLES:
            return ReadOnlyReviewerCaller(member.name)
        parent = membership.parent_of(member)
        if parent is not None:
            return PaneCaller(str(worker_panes.worker_run(member, record=membership)), member.name, member.id)
    if member is not None and base_kind(member.kind) in ("unit", "showrunner"):
        return DirectorCaller(member.name, member.id)
    return NotDetachedWorker()


@dataclass(frozen=True)
class RunOwnerUnavailable:
    reason: str


@dataclass(frozen=True)
class ResultDirectorUnconfirmed:
    reason: str


def director_run_folder(staff_id: staff.StaffId) -> Path:
    """The director's open run from its staff row; without one, its own folder by staff ID."""
    member = staff.local_snapshot().by_id(staff_id)
    if member is not None and isinstance(member.run, staff.OpenRun) and not _start_refusal(member.run.path):
        return member.run.path
    return unit_runs.staff_run_folder(staff_id)


def _run_owner(record: RunRecord, membership: staff.StaffSnapshot) -> staff.StaffRow | RunOwnerUnavailable:
    """The worker, unit director, or showrunner that owns the run."""
    member = membership.by_id(staff.StaffId(record.get("staff_id", "")))
    if member is None or base_kind(member.kind) not in ("worker", "unit", "showrunner"):
        reason = f"{record['worker']}: detached run has no worker or director staff row"
        return RunOwnerUnavailable(reason)
    return member


def _runs_dir(session_dir: str) -> Path:
    return Path(session_dir) / DETACHED_RUNS_DIR


FINISH_QUEUE_NAME = "detached-run-results"
FOLDER_FINISH_LOCK = ".finish-results.lock"
DELIVERY_JOB_SUFFIX = ".delivery-job"


@dataclass(frozen=True)
class PrivateRunRoot:
    path: Path
    source: str


def _private_run_root() -> PrivateRunRoot | None:
    from scripts.lib import testing_marker

    for variable in ("DEVTOOLS_TEST_RUN_FOLDER", "GATE_MODULE_TEMP_DIR"):
        if root := os.environ.get(variable):
            return PrivateRunRoot(Path(root), variable)
    if active := testing_marker.active_test_run_folder():
        return PrivateRunRoot(active, "the active test marker")
    source = Path(__file__).resolve().parents[2]
    for variable in ("COPIES_COMMAND_LEASE_FDS", "NUMBERED_COPY_LOCK_FD"):
        if os.environ.get(variable):
            return PrivateRunRoot(source, variable)
    if _copy_source(source):
        return PrivateRunRoot(source, "a numbered copy source")
    return None


@cache
def _copy_source(source: Path) -> bool:
    from scripts.lib import copy_record

    return copy_record.is_numbered_copy_path(source)


def _run_environment() -> dict[str, str]:
    """Keep the same private queue when a child uses the installed scripts."""
    environment = dict(os.environ)
    if root := _private_run_root():
        environment["XDG_STATE_HOME"] = str(root.path / "state")
        environment["DEVTOOLS_TEST_RUN_FOLDER"] = str(root.path)
    return environment


def _run_state() -> Path:
    if root := _private_run_root():
        return root.path / "state"
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")


def _finish_queue() -> Path:
    return _run_state() / FINISH_QUEUE_NAME


def _local_run_path(path: Path, *, report: bool = False) -> bool:
    root = _private_run_root()
    if root is None or path.resolve().is_relative_to(root.path.resolve()):
        return True
    if report:
        print(f"detached_runs: {path} is outside the private run root {root.path} "
              + f"(set by {root.source}). Started nothing.", file=sys.stderr)
    return False


def _finish_source_queue(source: Path) -> Path:
    queue = _finish_queue()
    script = source / "scripts/agents/detached_runs.py"
    if (source / "scripts/lib/package_root.py").is_file():
        try:
            if b'def _move_finish_queue()' not in script.read_bytes():
                return queue.with_name("detached-runs")
        except FileNotFoundError:
            pass
    return queue


def _move_finish_queue() -> None:
    """Move result entries before a finisher reads the new queue."""
    queue = _finish_queue()
    old = queue.with_name("detached-runs")
    if not old.is_dir():
        return
    queue.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (queue / ".move.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for entry in old.iterdir():
            # The failed slice stop index shares the old folder. Only queue links and signal notes move.
            if entry.suffix != ".signaled" and not (entry.suffix in (".json", DELIVERY_JOB_SUFFIX) and entry.is_symlink()):
                continue
            try:
                if entry.is_symlink() and not _local_run_path(entry):
                    continue
                destination = queue / entry.name
                if destination.is_symlink() and destination.readlink() != entry.readlink():
                    raise FileExistsError(f"detached_runs: different records use the queue entry {entry.name}")
                os.rename(entry, destination)
            except FileNotFoundError:
                # An older finisher can remove an entry before the move.
                continue


def _queue_finish(path: Path, source: Path) -> None:
    queue = _finish_source_queue(source)
    queue.mkdir(mode=0o700, parents=True, exist_ok=True)
    (queue / f"{path.stem}.json").symlink_to(path)


def _finish_is_queued(path: Path) -> bool:
    queue = _finish_queue()
    return (queue / path.name).is_symlink() or (queue.with_name("detached-runs") / path.name).is_symlink()


# Take the folder lock before loading the finisher. One standby covers an exit during shutdown.
FINISH_LAUNCH = """import fcntl, os, sys
python, script, record, watch = sys.argv[1:]
os.chdir('/')
if os.getsid(0) != os.getpid():
    if os.getpgrp() == os.getpid() and os.fork():
        sys.exit(0)
    os.setsid()
for name in ('VERIFY_PY_ENTRY', 'VERIFY_SCRIPT_PIN', 'VERIFY_SCRIPT_REPO',
             'VERIFY_SCRIPT_COMMIT', 'VERIFY_SCRIPT_PIN_IDENTITY'):
    os.environ.pop(name, None)
# A work tree can launch commands before the installed source has List 2965.
if os.path.isfile(os.path.join(os.path.dirname(script), '../lib/package_root.py')):
    with open(script, 'rb') as entry:
        folder_finishing = b'def _move_finish_queue()' in entry.read()
    if not folder_finishing:
        from pathlib import Path
        source = Path(script).parents[2]
        sys.path.insert(0, str(source))
        from scripts.agents.detached_runs import _finish_launch_arguments
        arguments = _finish_launch_arguments(source, Path(record) if record else None, watch=bool(watch))
        os.execv(arguments[0], arguments)
if not record:
    os.execv(python, [python, script, 'finish-pending'])
folder = os.path.dirname(record)
try:
    lock = open(os.path.join(folder, '.finish-results.lock'), 'a')
except FileNotFoundError:
    sys.exit(0)
with lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        if watch:
            sys.exit(0)
        with open(os.path.join(folder, '.finish-results.standby.lock'), 'a') as standby:
            try:
                fcntl.flock(standby, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                sys.exit(0)
            fcntl.flock(lock, fcntl.LOCK_EX)
    os.set_inheritable(lock.fileno(), True)
    command = [python, script, 'finish-folder', folder, str(lock.fileno())]
    while True:
        child = os.posix_spawn(python, command, os.environ)
        _, status = os.waitpid(child, 0)
        if not os.WIFSIGNALED(status):
            sys.exit(os.WEXITSTATUS(status))
"""


def _finish_launch_arguments(source: Path, record: Path | None = None, *, watch: bool = False) -> list[str]:
    return [sys.executable, "-IS", "-c", FINISH_LAUNCH, str(source / "scripts/lib/py"),
            str(source / "scripts/agents/detached_runs.py"), str(record) if record is not None else "",
            "watch" if watch else ""]


def _main_checkout(tree: Path) -> Path:
    """The main checkout of a Git work tree, so the code that a work tree changes never finishes a run."""
    try:
        marker = (tree / ".git").read_text() if (tree / ".git").is_file() else ""
        if not marker.startswith("gitdir: "):
            return tree
        private = Path(marker.removeprefix("gitdir: ").strip())
        common = (private / (private / "commondir").read_text().strip()).resolve()
    except OSError:
        return tree
    main = common.parent
    return main if common.name == ".git" and (main / "scripts/agents/detached_runs.py").is_file() else tree


def _delivery_job(path: Path) -> Path:
    return _finish_queue() / path.with_suffix(DELIVERY_JOB_SUFFIX).name


def _queue_delivery(path: Path) -> None:
    job = _delivery_job(path)
    job.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        job.symlink_to(path)
    except FileExistsError:
        if job.readlink() != path:
            raise


def _waiting_job(path: Path) -> Path:
    return path.with_suffix(".delivery-wait")


def _wake_delivery(path: Path, *, queued_only: bool = False) -> bool:
    """Publish a new job generation under the same lock that retires the old one."""
    with record_lock(path):
        job = _delivery_job(path)
        waiting = _waiting_job(path)
        if queued_only and not (job.is_symlink() or waiting.exists()):
            return False
        if job.is_symlink():
            if job.readlink() != path:
                raise FileExistsError(job)
            replacement = job.with_suffix(".wake")
            replacement.unlink(missing_ok=True)
            replacement.symlink_to(path)
            _ = replacement.replace(job)
        else:
            _queue_delivery(path)
        return True


def _finish_records() -> list[Path]:
    pending: set[Path] = set()
    queue = _finish_queue()
    for entry in (*queue.glob("*.json"), *queue.glob(f"*{DELIVERY_JOB_SUFFIX}")):
        try:
            path = entry.readlink()
        except OSError:
            continue
        if not path.is_absolute() or not _local_run_path(path):
            continue
        if path.exists() or path.with_suffix(".exit").is_file():
            pending.add(path)
        else:
            entry.unlink(missing_ok=True)
    return sorted(pending)


def _wake_finisher(source: Path | None = None, *, record: Path | None = None,
                   watch: bool = False) -> subprocess.Popen[bytes] | None:
    if record is not None and not _local_run_path(record):
        return None
    if record is None and not any(path.with_suffix(".exit").is_file() or _delivery_job(path).is_symlink()
                                  for path in _finish_records()):
        return None
    environment = _run_environment()
    if source is None:
        source = Path(environment.pop("DETACHED_FINISH_SOURCE_ROOT", "") or
                      _main_checkout(Path(__file__).resolve().parents[2]))
    for key in (*verify_script_pin.PIN_ENV, "VERIFY_PY_ENTRY"):
        _ = environment.pop(key, None)
    try:
        return subprocess.Popen(_finish_launch_arguments(source, record, watch=watch), env=environment, cwd=source,
                                start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
    except OSError as error:
        print(f"detached_runs: could not start the finisher: {error}", file=sys.stderr)
        return None


@contextlib.contextmanager
def record_lock(path: Path) -> Generator[None]:
    """Serialize supervisor updates and drain stop reasons for one record."""
    with run_file_lock(path, path.with_suffix(".record.lock")):
        yield


_SYSTEMD_RUN_VALUE_OPTIONS = frozenset({
    "--host", "--machine", "--unit", "--property", "--description", "--slice", "--expand-environment",
    "--service-type", "--uid", "--gid", "--nice", "--working-directory", "--root-directory", "--setenv",
    "--json", "--job-mode", "--background", "--path-property", "--socket-property", "--on-active", "--on-boot",
    "--on-startup", "--on-unit-active", "--on-unit-inactive", "--on-calendar", "--timer-property",
})


def _scope_command_tail(command: Sequence[str]) -> list[str] | None:
    """Read the command after a systemd-run scope wrapper."""
    if not command or Path(command[0]).name != "systemd-run":
        return None
    scope = False
    options = iter(enumerate(command[1:], start=1))
    for index, option in options:
        if option in ("-", "--") or not option.startswith("-"):
            start = index + 1 if option == "--" else index
            return list(command[start:]) if scope else None
        if option.startswith("--"):
            name, equals, _ = option.partition("=")
            scope |= option == "--scope"
            if not equals and name in _SYSTEMD_RUN_VALUE_OPTIONS:
                _ = next(options, None)
        else:
            for position, flag in enumerate(option[1:], start=2):
                if flag in "HMupE":
                    if position == len(option):
                        _ = next(options, None)
                    break
    return None


def release_copies_source() -> None:
    """Save source release for the current copies command generation."""
    from scripts.lib.build_steps import OtherCommand, parse_command_program

    if not (record_name := os.environ.get("UNIT_DETACHED_RECORD")):
        return
    path = Path(record_name)
    with record_lock(path):
        record = _read_record(path)
        leader = record.get("command_pid", 0)
        if (record["status"] != "running" or os.getpgrp() != record.get("command_group")
                or not isinstance(_saved_process(leader, record.get("command_started")), process_start.Started)):
            return
        command = record["command"]
        with cancellation.deferred_stops():
            while command:
                cancellation.check()
                launcher = Path(command[0]).name
                if launcher == "env":
                    command = command[1:]
                    while command and command[0] in ("-C", "--chdir", "-u", "--unset"):
                        cancellation.check()
                        command = command[2:]
                    while command and ("=" in command[0] or command[0] == "--"):
                        cancellation.check()
                        command = command[1:]
                elif (inner := _scope_command_tail(command)) is not None:
                    command = inner
                else:
                    break
        program = parse_command_program(command)
        if isinstance(program, OtherCommand) or program[0] != "copies.py" or program[1][:1] != ["run"]:
            return
        record["copies_source_released"] = True
        write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))


PENDING_STOP_SUFFIX = ".stop-pending"
COMMAND_ACTIVE_SUFFIX = ".command-active"
HELD_RESULT_SUFFIX = ".result-held"
_RUN_INDEX_SUFFIXES = (PENDING_STOP_SUFFIX, process_stop.RUN_SLICE_RECORD_SUFFIX, COMMAND_ACTIVE_SUFFIX)


def _write_record(path: Path, record: RunRecord) -> RunRecord:
    with record_lock(path):
        return _write_record_locked(path, record)


def _write_record_locked(path: Path, record: RunRecord, *, finalize_ownerless_delivery: bool = False) -> RunRecord:
    """Merge and save the update while the caller holds the record lock."""
    current = _read_record(path)
    if current["run_id"] != record["run_id"]:
        raise SystemExit(f"detached_runs: {path} no longer holds run {record['run_id']}")
    fields: dict[str, object] = {**current, **record}
    if current["status"] == "finished" and record["status"] == "running":
        fields.update(current)
    if finalize_ownerless_delivery:
        _ = fields.pop("push_alert_delivery", None)
    else:
        if delivery := current.get("delivery"):
            fields["delivery"] = delivery
        if alert := current.get("push_alert_delivery"):
            fields["push_alert_delivery"] = alert
        else:
            _ = fields.pop("push_alert_delivery", None)
    saved_fields = ("stop_reason", "hold_stop_requests", "stop_pass_requested", "self_stop", "push_alert_failed_sends")
    if attempt := current.get("worker_result_attempt"):
        fields["worker_result_attempt"] = attempt
    else:
        _ = fields.pop("worker_result_attempt", None)
    if _has_saved_cgroup(current):
        saved_fields += ("scope_error", "slice_leftovers", "slice_cleanup_pending", "stop_notice_id",
                         "pending_hold_stop_requests")
    saved = cast(Mapping[str, object], current)
    for key in saved_fields:
        if key in saved:
            fields[key] = saved[key]
        else:
            _ = fields.pop(key, None)
    if fields["status"] == "finished":
        _ = fields.pop("slice_cleanup_pending", None)
        if fields.get("scope_error"):
            _ = fields.pop("finished_at", None)
        elif current["status"] == "running":
            stamp = datetime.now(timezone.utc).isoformat(timespec="microseconds")
            if _has_saved_cgroup(current):
                # Only a stamp saved after the slice cleanup counts.
                fields["finished_at"] = current.get("finished_at", stamp)
            else:
                _ = fields.setdefault("finished_at", stamp)
    if not _is_run_record(fields):
        raise SystemExit(f"detached_runs: {path} update is not a run record")
    write_text_atomic(path, json.dumps(fields, indent=2, sort_keys=True))
    if fields["status"] == "finished":
        path.with_suffix(COMMAND_ACTIVE_SUFFIX).unlink(missing_ok=True)
        if fields.get("stop_pass_requested"):
            path.with_suffix(PENDING_STOP_SUFFIX).unlink(missing_ok=True)
        if _has_saved_cgroup(current):
            path.with_suffix(process_stop.RUN_SLICE_RECORD_SUFFIX).unlink(missing_ok=True)
            if current["status"] == "running":
                _release_run_slice(current)
    return fields


def _release_run_slice(record: RunRecord) -> None:
    """Stop the unit of the ended run slice. Every end path finishes its record in the writer."""
    run_slice = record.get("command_slice")
    if not process_stop.is_slice_identity(run_slice):
        return
    try:
        _ = process_stop.release_slice(run_slice)
    except OSError as error:
        print(f"detached_runs: {record['run_id']}: the run slice unit did not stop: {error}", file=sys.stderr)
        path = _failed_slice_stop_index()
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with record_lock(path):
                pending = _read_failed_slice_stops(path)
                if run_slice not in pending:
                    _write_failed_slice_stops(path, [*pending, run_slice])
        except (OSError, ValueError) as index_error:
            print(f"detached_runs: cannot save the failed slice stop in {path}: {index_error}", file=sys.stderr)


def _failed_slice_stop_index() -> Path:
    return _run_state() / "detached-runs" / "failed-slice-stops.json"


def _read_failed_slice_stops(path: Path) -> list[process_stop.RunSliceIdentity]:
    try:
        saved = cast(object, json.loads(path.read_text(encoding="utf-8")))
        if isinstance(saved, list):
            entries = cast(list[object], saved)
            if all(process_stop.is_slice_identity(entry) and len(entry) == 4 for entry in entries):
                return cast(list[process_stop.RunSliceIdentity], entries)
        raise ValueError("expected a list of run slice identities")
    except FileNotFoundError:
        return []
    except (ValueError, RecursionError) as error:
        print(f"detached_runs: invalid failed slice stop index {path}: {error}", file=sys.stderr)
        return []


def _write_failed_slice_stops(path: Path, pending: list[process_stop.RunSliceIdentity]) -> None:
    atomic_file.write_locked_atomic(path, json.dumps(pending) + "\n", mode=0o600)


def _retry_failed_slice_stops() -> None:
    if sys.platform != "linux":
        return
    path = _failed_slice_stop_index()
    try:
        with record_lock(path):
            saved = _read_failed_slice_stops(path)
        ended: list[process_stop.RunSliceIdentity] = []
        for run_slice in saved:
            try:
                if process_stop.release_slice(run_slice) is process_stop.SliceRelease.COMPLETE:
                    ended.append(run_slice)
            except OSError as error:
                print(f"detached_runs: {run_slice['unit']}: the run slice unit did not stop: {error}", file=sys.stderr)
        if ended:
            with record_lock(path):
                current = _read_failed_slice_stops(path)
                pending = [entry for entry in current if entry not in ended]
                if pending != current:
                    _write_failed_slice_stops(path, pending)
    except FileNotFoundError:
        pass  # The state folder does not exist before the first failed stop.
    except (OSError, ValueError) as error:
        print(f"detached_runs: cannot retry slice stops from {path}: {error}", file=sys.stderr)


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


def _scope_stop_lock(path: Path, *, blocking: bool) -> contextlib.AbstractContextManager[bool]:
    """Serialize scope stops and completion without holding the record lock."""
    return run_file_lock(path, path.with_suffix(".scope-stop.lock"), blocking=blocking)


def _scope_stop_graces() -> tuple[float, float]:
    settings = conf.read("shutdown")
    return float(settings.text("stop_grace_seconds")), float(settings.text("kill_grace_seconds"))


class BuildsSliceStopRefused(process_stop.SliceStopFailed):
    """The freezer or the member check could not authorize the Builds stop."""


class BuildsSliceProcessSurvived(process_stop.SliceStopFailed):
    """A process outside the checked set kept the run slice populated."""


def command_requires_own_stop(arguments: Sequence[str]) -> bool:
    """Protect gates and the copies that require their own cleanup."""
    from scripts.lib.build_steps import OtherCommand, parse_command_program

    command = parse_command_program(arguments)
    if isinstance(command, OtherCommand):
        return False
    name, words = command
    return name == "gate.py" or (name == "copies.py" and bool(words) and words[0] in {"run", "gate-step"})


def _slice_member_pids(directory: int) -> set[int]:
    flags = os.O_RDONLY | os.O_NOFOLLOW
    with os.fdopen(os.open("cgroup.procs", flags, dir_fd=directory), "rb") as stream:
        pids = {int(pid) for pid in stream.read().split()}
    with os.scandir(directory) as entries:
        children = [entry.name for entry in entries if entry.is_dir(follow_symlinks=False)]
    for name in children:
        child = os.open(name, flags | os.O_DIRECTORY, dir_fd=directory)
        try:
            pids.update(_slice_member_pids(child))
        finally:
            os.close(child)
    return pids


def _write_slice_control(descriptor: int, value: bytes) -> None:
    _ = os.lseek(descriptor, 0, os.SEEK_SET)
    if os.write(descriptor, value) != len(value):
        raise OSError("the cgroup control write was incomplete")


def _frozen_slice_events(events: int, deadline: float) -> None:
    changes = select.poll()
    changes.register(events, select.POLLPRI | select.POLLERR)
    while True:
        if b"frozen 1" in os.pread(events, 4096, 0).splitlines():
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BuildsSliceStopRefused("The run slice did not freeze.")
        _ = changes.poll(math.ceil(remaining * 1000))


def _signal_frozen_builds_slice(
    directory: int, number: signal.Signals, grace: float,
) -> set[int]:
    from scripts.lib.build_steps import live_process_arguments

    with contextlib.ExitStack() as descriptors:
        flags = os.O_NOFOLLOW
        try:
            freezer = os.open("cgroup.freeze", os.O_WRONLY | flags, dir_fd=directory)
            _ = descriptors.callback(os.close, freezer)
            events = os.open("cgroup.events", os.O_RDONLY | flags, dir_fd=directory)
            _ = descriptors.callback(os.close, events)
        except OSError as error:
            raise BuildsSliceStopRefused(f"Cannot freeze the run slice: {error}") from error
        try:
            _write_slice_control(freezer, b"1\n")
            _frozen_slice_events(events, time.monotonic() + grace)
            pids = _slice_member_pids(directory)
            members: dict[int, int] = {}
            with cancellation.deferred_stops():
                for pid in pids:
                    cancellation.check()
                    started = process_start.proc_table_start(pid, process_stop.PROC)
                    if isinstance(started, (process_start.Gone, process_start.Zombie)):
                        continue
                    if not isinstance(started, process_start.Started):
                        raise BuildsSliceStopRefused(f"Cannot verify run slice PID {pid}.")
                    process = process_stop.ProcessLifetime(pid, started.start)
                    members[pid] = descriptors.enter_context(process_stop.pin_process(process))
                    arguments = live_process_arguments(process_stop.PROC / str(pid), process.start)
                    if not isinstance(arguments, list) or not arguments or command_requires_own_stop(arguments):
                        raise BuildsSliceStopRefused(f"Run slice PID {pid} requires its own stop path.")
            if members.keys() - _slice_member_pids(directory):
                raise BuildsSliceStopRefused("A checked process left the run slice.")
            if b"frozen 1" not in os.pread(events, 4096, 0).splitlines():
                raise BuildsSliceStopRefused("The run slice did not stay frozen.")
        except (OSError, ValueError) as error:
            if isinstance(error, BuildsSliceStopRefused):
                raise
            raise BuildsSliceStopRefused(f"Cannot verify the frozen run slice: {error}") from error
        else:
            for descriptor in members.values():
                with contextlib.suppress(ProcessLookupError):
                    signal.pidfd_send_signal(descriptor, number)
        finally:
            _write_slice_control(freezer, b"0\n")
        return set(members)


def stop_builds_slice(run_slice: process_stop.RunSliceIdentity, grace: float, kill_grace: float) -> None:
    """Stop a Builds run through its verified slice and refuse protected work."""
    _stop_builds_slice_processes(run_slice, grace, kill_grace)
    process_stop.stop_gate_controllers(run_slice)


def _stop_builds_slice_processes(run_slice: process_stop.RunSliceIdentity, grace: float, kill_grace: float) -> None:
    from scripts.lib import limit_stops

    if process_stop.slice_processes_end_by(run_slice, time.monotonic()):
        return
    path = process_stop.CGROUP_ROOT / Path(run_slice["path"]).relative_to("/")
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        identity = os.fstat(directory)
        if (identity.st_dev, identity.st_ino) != (run_slice["device"], run_slice["inode"]):
            raise process_stop.SliceStopFailed("the run slice identity changed")
        _ = _signal_frozen_builds_slice(directory, signal.SIGTERM, grace)
        if process_stop.slice_processes_end_by(run_slice, time.monotonic() + grace):
            return
        limit_stops.record(limit_stops.ConfigLimit("shutdown", "stop_grace_seconds"), grace,
                           f"run slice {run_slice['unit']} still ran after SIGTERM")
        checked = _signal_frozen_builds_slice(directory, signal.SIGKILL, kill_grace)
        if process_stop.slice_processes_end_by(run_slice, time.monotonic() + kill_grace):
            return
        if late_members := _slice_member_pids(directory) - checked:
            raise BuildsSliceProcessSurvived(f"Still running after Kill: pid {min(late_members)}")
        raise process_stop.SliceStopFailed("the slice remains populated after KILL")
    finally:
        os.close(directory)


BUILDS_STOP_REASON_PREFIX = 'nate killed your run "'
BUILDS_SLICE_STOP_REFUSAL = "Kill is not available for this run yet"


def _is_builds_stop(record: RunRecord) -> bool:
    # Acknowledge can remove the notice ID while a committed stop still needs recovery.
    return (bool(record.get("stop_notice_id"))
            or record.get("stop_reason", "").startswith(BUILDS_STOP_REASON_PREFIX)
            or record.get("scope_error") == BUILDS_SLICE_STOP_REFUSAL)


def _refuse_builds_slice_stop(path: Path) -> None:
    with record_lock(path):
        record = _read_record(path)
        if record["status"] == "running" and _is_builds_stop(record):
            # The record reader requires the flag while a hold request is pending.
            if not record.get("pending_hold_stop_requests"):
                _ = record.pop("stop_pass_requested", None)
                _ = record.pop("self_stop", None)
            _ = record.pop("stop_reason", None)
            # Supervisor cleanup must keep the member check after notice acknowledgment.
            record["scope_error"] = BUILDS_SLICE_STOP_REFUSAL
            write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))


def _finish_slice_stop(
    path: Path, run_slice: process_stop.RunSliceIdentity, *, ended: bool,
    grace: float, kill_grace: float, cleanup: bool = False, commit_synced: bool = False,
) -> None:
    """Confirm the end of an authorized stop under the stop lock."""
    if not ended:
        record = _read_record(path)
        if record.get("scope_error") == BUILDS_SLICE_STOP_REFUSAL:
            raise BuildsSliceStopRefused(BUILDS_SLICE_STOP_REFUSAL)
        if cleanup:
            with record_lock(path):
                record = _read_record(path)
                if not record.get("slice_leftovers"):
                    record["slice_leftovers"] = True
                    write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))
        elif not commit_synced:
            atomic_file.sync_folder(path.parent)
        if _is_builds_stop(record):
            try:
                stop_builds_slice(run_slice, grace, kill_grace)
            except (BuildsSliceStopRefused, BuildsSliceProcessSurvived):
                _refuse_builds_slice_stop(path)
                raise
        else:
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
        builds_refused = record.get("scope_error") == BUILDS_SLICE_STOP_REFUSAL
        if builds_refused:
            del record["scope_error"]
            _ = record.pop("stop_pass_requested", None)
            _ = record.pop("self_stop", None)
        if pending_requests:
            record["hold_stop_requests"] = list(dict.fromkeys([*record.get("hold_stop_requests", []), *pending_requests]))
        if cleanup_pending or pending_requests or builds_refused:
            write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))


def _resume_slice_stop(path: Path, run_slice: process_stop.RunSliceIdentity, *, allow_cleanup: bool) -> None:
    with _scope_stop_lock(path, blocking=False) as acquired:
        if not acquired:
            return
        record = _read_record(path)
        if record.get("command_slice") != run_slice or record["status"] != "running":
            return
        if process_stop.slice_has_ended(run_slice):
            _confirm_slice_end(path, run_slice)
            return
        if record.get("scope_error") == BUILDS_SLICE_STOP_REFUSAL:
            return
        if allow_cleanup and _waiter_left_an_empty_slice(record, run_slice):
            # A restart killed the waiter before its finish step. Run the controller cleanup of that step.
            process_stop.stop_gate_controllers(run_slice)
            if process_stop.slice_has_ended(run_slice):
                _confirm_slice_end(path, run_slice)
            return
        cleanup = allow_cleanup and bool(record.get("slice_cleanup_pending")) and not record.get("stop_pass_requested")
        if record.get("stop_pass_requested") or cleanup:
            grace, kill_grace = _scope_stop_graces()
            _finish_slice_stop(path, run_slice, ended=False, grace=grace, kill_grace=kill_grace, cleanup=cleanup)


def _waiter_left_an_empty_slice(record: RunRecord, run_slice: process_stop.RunSliceIdentity) -> bool:
    """A shell waiter that died with no stop and no cleanup request leaves only its gate controllers."""
    return (record.get("shell_waiter") is True and not record.get("stop_pass_requested")
            and not record.get("slice_cleanup_pending")
            and process_stop.slice_processes_end_by(run_slice, time.monotonic()))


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
    check: Callable[[], bool], self_stop: bool, retry_slice_read: bool, stop_notice_id: str, hold_request_id: str,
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
            refused = record.get("scope_error") == BUILDS_SLICE_STOP_REFUSAL
            if refused and (not stop_notice_id or record.get("stop_notice_id")):
                return False
            recovered_commit = bool(record.get("stop_pass_requested")) and not refused
            if stop_notice_id and recovered_commit and record.get("stop_notice_id") != stop_notice_id:
                return False
            if not recovered_commit and record.get("stop_notice_id"):
                return False
            pending_requests = record.get("pending_hold_stop_requests", [])
            new_hold_request = (bool(hold_request_id) and hold_request_id not in pending_requests
                                and hold_request_id not in record.get("hold_stop_requests", []))
            if ended and (not recovered_commit or new_hold_request):
                return False
            if not recovered_commit:
                if refused:
                    del record["scope_error"]
                record.update(stop_reason=reason, stop_pass_requested=True)
                if self_stop:
                    record["self_stop"] = True
                else:
                    _ = record.pop("self_stop", None)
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
    from scripts.herdr import pane_reader, herdr, herdr_types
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
                    native = pane_reader.native_process(pid, "codex")
                    current = native.identity.id if isinstance(native.identity, pane_reader.PaneSessionReport) else ""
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
    return member is not None and base_kind(member.kind) == "worker" and member.id == owner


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
        self_stop = (stop_pass and not stop_notice_id and not hold_request_id
                     and _stop_caller_is_owner(record.get("staff_id"), os.environ))
        return _stop_slice_command(path, run_slice, reason, check=check, self_stop=self_stop,
                                   retry_slice_read=retry_slice_read, stop_notice_id=stop_notice_id,
                                   hold_request_id=hold_request_id)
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
                or (stop_pass and not _waiter_matches_record(path, record)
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


@dataclass(frozen=True)
class PaneRunSeat:
    name: str
    staff_id: staff.StaffId


@dataclass(frozen=True)
class UnregisteredRunSeat:
    name: str


def _run_seat(session_dir: str, name: str) -> PaneRunSeat | UnregisteredRunSeat:
    """Resolve the current staff worker through its active recorder slot."""
    from scripts.production import worker_admission

    run = Path(session_dir)
    membership = staff.local_snapshot()
    try:
        owner = worker_admission.parent(membership, run=run)
    except worker_admission.RunOwnerUnavailable:
        return UnregisteredRunSeat(name)
    state = worker_lifecycle.read_json_object(run / unit_runs.STATE_FILE)
    passes = state.get("pass")
    current = cast(dict[str, object], passes).get(name) if isinstance(passes, dict) else None
    member = None
    if isinstance(current, dict):
        dispatch = cast(dict[str, object], current)
        if dispatch.get("status") == "active":
            name = str(dispatch.get("worker_name", "")) or name
            member = membership.by_id(staff.StaffId(str(dispatch.get("worker_id", ""))))
    if member is None or base_kind(member.kind) != "worker" or not member.reports_to(owner.id):
        member = worker_admission.find_worker(membership, owner.id, name)
    if member is not None:
        return PaneRunSeat(member.name, member.id)
    return UnregisteredRunSeat(name)


def _integer(value: object) -> int:
    return value if type(value) is int else 0


def _number(value: object, default: float) -> float:
    return float(value) if isinstance(value, (int, float)) else default


def _finished_within(path: Path, record: Mapping[str, object]) -> bool:
    """Keep a director's finished run for the configured age: no receipt proves that the director read it.

    Read the end time, or the record's last write when the end time is absent.
    """
    stamp = record.get("finished_at")
    try:
        finished = datetime.fromisoformat(stamp).timestamp() if isinstance(stamp, str) else path.stat().st_mtime
    except ValueError:
        finished = path.stat().st_mtime
    return time.time() - finished < conf.read("detached_runs").whole("finished_director_run_keep_seconds")


def _group_is_live(
    group: int, *, budget: process_start.ProcessReadBudget = process_start.STANDARD_PROCESS_READ_BUDGET,
) -> bool:
    """Keep the run pending while its group has live processes or cannot be read."""
    timeout = process_start.ps_read_timeout(budget)
    if timeout <= 0:
        return True
    try:
        result = cancellation.interruptible(partial(subprocess.run, ["ps", "-A", "-o", "pgid=", "-o", "stat="],
                                                   capture_output=True, text=True, check=True, timeout=timeout))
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
    observed = cancellation.interruptible(partial(process_start.process_start, _integer(pid), budget=budget))
    if isinstance(observed, (process_start.Started, process_start.Zombie)) and observed.start != started:
        return SavedProcessIdReused()
    return observed


_SUPERVISED_RECORD: ContextVar[Path | None] = ContextVar("_SUPERVISED_RECORD", default=None)


def _waiter_matches_record(path: Path, record: Mapping[str, object]) -> bool:
    pid = _integer(record.get("pid"))
    if record.get("shell_waiter") is True and not isinstance(
            _saved_process(pid, record.get("supervisor_started")), process_start.Started):
        return False
    return detached_run_process.supervisor_match(pid, path) is True


def _supervisor_alive(path: Path, record: Mapping[str, object]) -> bool:
    pid = _integer(record.get("pid"))
    if pid <= 0:
        return False
    identity = _saved_process(pid, record.get("supervisor_started"))
    if (record.get("shell_waiter") is True and record.get("supervisor_started")
            and isinstance(identity, (process_start.Gone, process_start.Zombie))):
        return False
    return not isinstance(identity, SavedProcessIdReused) and detached_run_process.supervises(pid, path)


def _orphaned(path: Path, raw: Mapping[str, object], now: float) -> bool:
    """Recover a running record after its command and owned group processes end."""
    if raw.get("status") != "running":
        return False
    pid = _integer(raw.get("pid"))
    if pid > 0:
        return not _supervisor_alive(path, raw) and _command_has_ended(raw, pid)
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
    if record.get("self_stop") and _worker_result_pending(record.get("delivery", "")):
        with contextlib.suppress(staff.StaffUnreadable):
            return staff.local_snapshot().by_id(staff.StaffId(record["staff_id"])) is None
    return False


SUPERSEDED_ORPHAN_DELIVERY = "nothing delivered: the supervisor is gone and a newer run of the same command answers"
OTHER_PASS_DELIVERY = "nothing delivered: the result belongs to a different pane pass"
COVERED_BY_DONE = "finished: the pass DONE covers the result"
ENDED_PASS_RESULT_QUEUED = "queued: the director has a notice for the ended pass result"
INTERRUPTED_PASS_DELIVERY = "interrupted pass result: "


def _confirmed_orphan_was_superseded(record: Mapping[str, object]) -> bool:
    return type(record.get("exit_code")) is int and record.get("delivery") == SUPERSEDED_ORPHAN_DELIVERY


class CompletionPaneWait(StrEnum):
    ALLOW = "allow the completion event to wait for input readiness"
    READY_NOW = "submit only when the pane can accept input now"


@dataclass
class OrphanReapResult:
    """Keep reaped run IDs and the completion events that must follow the admission lock."""

    run_ids: list[str] = field(default_factory=list)
    pending_completions: list[Path] = field(default_factory=list)

    def queue_completion(self, path: Path) -> None:
        """Create the claim file while the caller holds the admission lock."""
        path.with_suffix(".completion.lock").touch(exist_ok=True)
        self.pending_completions.append(path)

    def complete(self, *, pane_wait: CompletionPaneWait = CompletionPaneWait.ALLOW) -> None:
        restoring = _parked_restore_workers.get()
        for path in self.pending_completions:
            # Pruning can remove the claim file after collection. Do not create it here.
            try:
                with run_file_lock(path, path.with_suffix(".completion.lock"), blocking=False, create=False) as claimed:
                    if not claimed:
                        continue
                    current = _read_record(path)
                    if (pane_wait == CompletionPaneWait.READY_NOW and _waits_for_worker(current)
                            and current.get("delivery") != ORPHAN_RESULT_PENDING):
                        if current.get("push_alert_attempted") or staff.local_snapshot().by_id(staff.StaffId(current["staff_id"])):
                            continue
                    restore_park = (staff.StaffId(current["staff_id"]) in restoring
                                    and _held_park(current.get("delivery", "")))
                    completion_wait = CompletionPaneWait.ALLOW
                    if (_needs_pane_input_retry(current) and not _cancels_pass(current)
                            and not current.get("self_stop") and not _stop_canceled_before_receipt(current)):
                        completion_wait = pane_wait
                    if restore_park or _needs_completion(current):
                        _ = _replay_completion(path, current, pane_wait=completion_wait, restore_park=restore_park)
                current = _read_record_if_present(path)
                if current is None:
                    continue
                if pane_wait == CompletionPaneWait.READY_NOW:
                    if _needs_push_retry(current):
                        _stage_push_alert(path)
                elif current.get("push_alert_delivery") or _needs_push_retry(current):
                    _alert_failed_push(path, check_receipt=True)
                replay = completion_wait == CompletionPaneWait.READY_NOW and _needs_completion(current)
                if replay or _waiter_result_retry_pending(current):
                    _resume_orphan_result(path, replay_completion=replay)
            except (SystemExit, worker_lifecycle.WorkerStateUnreadable) as error:
                print(" ".join(str(error).splitlines()), file=sys.stderr)


def reap_orphan(path: Path) -> None:
    """Recover one run while keeping other records available for comparison."""
    if not _local_run_path(path):
        return
    record = worker_lifecycle.read_json_object(path)
    if not _is_run_record(record):
        return
    if _delivery_job(path).is_symlink() or (
            record.get("machine_finisher") and path.with_suffix(".exit").is_file() and _finish_is_queued(path)):
        _ = _wake_finisher(record=path)
        return
    if record["status"] == "finished" and not (_needs_completion(record) or _result_retry_pending(record)):
        return
    if _supervisor_alive(path, record):
        return
    with (path.parent / ".start.lock").open("a") as admission:
        fcntl.flock(admission, fcntl.LOCK_EX)
        result = _reap_orphans_locked(path.parent, only=path)
    result.complete()


def reap_orphans(session_dir: str, worker: str = "") -> list[str]:
    """Recover results after the command and owned group processes end.

    Deliver the saved command status when available.
    The start lock serializes orphan scans.
    """
    runs = _runs_dir(session_dir)
    if not _local_run_path(runs):
        return []
    _ = _wake_finisher()
    result = OrphanReapResult()
    if runs.is_dir():
        restoring = _parked_restore_workers.get()
        with (runs / ".start.lock").open("a") as admission:
            fcntl.flock(admission, fcntl.LOCK_EX)
            result = _reap_orphans_locked(runs, worker, restoring=restoring)
        result.complete()
    run = runs.parent
    if next(run.glob(".*.pending-done.json"), None) is not None:
        retry_done = cast(Callable[[Path, str], None], import_module("scripts.herdr.turn_end").retry_pending_done)
        retry_done(run, worker)
    if next(run.glob(".*.pass-notices.jsonseq"), None) is not None:
        retry_notices = cast(Callable[[Path, str], None], import_module("scripts.herdr.pass_notices").retry)
        retry_notices(run, worker)
    return result.run_ids


_NO_PARKED_RESTORE_WORKERS: frozenset[staff.StaffId] = frozenset()
_parked_restore_workers: ContextVar[frozenset[staff.StaffId]] = ContextVar(
    "parked_restore_workers", default=_NO_PARKED_RESTORE_WORKERS)


@contextlib.contextmanager
def restore_parked_results(workers: frozenset[staff.StaffId]) -> Generator[None]:
    token = _parked_restore_workers.set(workers)
    try:
        yield
    finally:
        _parked_restore_workers.reset(token)


def _reap_orphans_locked(runs: Path, worker: str = "", *, only: Path | None = None,
                         restoring: frozenset[staff.StaffId] = _NO_PARKED_RESTORE_WORKERS) -> OrphanReapResult:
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
        if (only is not None and path != only) or (worker and raw.get("worker") != worker):
            continue
        # The folder finisher delivers its saved results in order (List 2965).
        if _delivery_job(path).is_symlink():
            continue
        if raw.get("machine_finisher"):
            if path.with_suffix(".exit").is_file() and _finish_is_queued(path):
                continue
            if (path.with_suffix(f".exit.{raw['pid']}").is_file()
                    and isinstance(_saved_process(raw["pid"], raw.get("supervisor_started")), process_start.Started)):
                continue
        restore_park = staff.StaffId(raw["staff_id"]) in restoring and _held_park(raw.get("delivery", ""))
        if raw["status"] == "finished" and (restore_park or _needs_completion(raw) or _result_retry_pending(raw)):
            if not _supervisor_alive(path, raw):
                result.queue_completion(path)
            continue
        if raw["status"] != "running":
            continue
        supervisor_alive = _supervisor_alive(path, raw)
        try:
            exit_code = None if supervisor_alive else _saved_exit_status(path)
            if exit_code is not None and raw.get("command_slice") and not raw.get("finished_at"):
                raw = _checkpoint_command_exit(path, exit_code)
        except (OSError, ValueError, SystemExit) as error:
            print(f"detached_runs: {path.stem}: cannot recover the command exit: {error}", file=sys.stderr)
            continue
        if (run_slice := raw.get("command_slice")) and (
                raw.get("stop_pass_requested") or raw.get("pending_hold_stop_requests")
                or raw.get("scope_error") == BUILDS_SLICE_STOP_REFUSAL
                or (not supervisor_alive and (raw.get("slice_cleanup_pending") or raw.get("shell_waiter") is True))):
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
                if (exit_code := _saved_exit_status(path)) is not None:
                    record["exit_code"] = exit_code
                newer = "exit_code" not in record and any(
                    other.get("worker") == record["worker"] and other.get("command") == record["command"]
                    and other.get("staff_id") == record["staff_id"]
                    and _number(other.get("started_at"), 0.0) > record["started_at"]
                    for _, other in records)
                if not record.get("delivery"):
                    if _cancels_pass(record):
                        if newer:
                            record["orphan_result_superseded"] = True
                    else:
                        record["delivery"] = (SUPERSEDED_ORPHAN_DELIVERY if newer and not record.get("self_stop")
                                              else ORPHAN_RESULT_PENDING)
                record.update(status="finished", ended="supervisor gone", completion_pending=True)
                record = _write_record_locked(path, record)
            result.queue_completion(path)
            result.run_ids.append(record["run_id"])
            path.with_suffix(".exit").unlink(missing_ok=True)
        except (OSError, ValueError, SystemExit) as error:
            print(" ".join(str(error).splitlines()), file=sys.stderr)
    return result


class CompletionReplay(StrEnum):
    HANDLED = "the completion event needs no replay"
    RETRY = "the completion event needs another read"
    CLOSE_PENDING = "the result is saved and the pane still needs to close"


def _finish_record(path: Path, record: RunRecord) -> CompletionReplay:
    """Publish the finished run and claim its pending completion."""
    with run_file_lock(path, path.with_suffix(".completion.lock")):
        current = _read_record(path)
        if current["status"] == "finished" and (
                current.get("completion_pending") is True or _stop_canceled_before_receipt(current)):
            return _replay_completion(path, current)
        if (current["status"] != "finished"
                or not (current.get("completion_pending") is False or current.get("delivery"))):
            if _has_saved_cgroup(current) and not _command_has_ended(current, current["pid"]):
                return CompletionReplay.RETRY
            record.update(status="finished", completion_pending=True)
            record = _write_record(path, record)
            return _replay_completion(path, record)
        if not _cancels_pass(current):
            return CompletionReplay.HANDLED
        current["completion_pending"] = True
        current = _write_record(path, current)
        return _settle_completion_diagnostics(path, current)


def _replay_completion(path: Path, record: RunRecord, *,
                       pane_wait: CompletionPaneWait = CompletionPaneWait.ALLOW,
                       restore_park: bool = False) -> CompletionReplay:
    """Keep an unresolved completion available for the next event."""
    delivery = record.get("delivery", "")
    try:
        _send_turn_failed_notice(path, record)
        if _confirmed_orphan_was_superseded(record):
            _ = _save_delivery(path, ORPHAN_RESULT_PENDING, if_current=delivery)
            record = _read_record(path)
            delivery = record.get("delivery", "")
        release_undelivered = _stop_canceled_before_receipt(record)
        if _held_worker_result(delivery) and not (release_undelivered or restore_park):
            return CompletionReplay.HANDLED
        if (_result_push_failed(delivery) and not _pane_submission_not_started(delivery)
                and not release_undelivered):
            if _result_pass_changed(record):
                return CompletionReplay.HANDLED
            if not _unconfirmed_pass_result(record):
                return CompletionReplay.RETRY
        if (_cancels_pass(record) and delivery in ("", ORPHAN_RESULT_PENDING)) or release_undelivered:
            delivery = _complete_stopped_run(path, record, release_undelivered=release_undelivered)
            if delivery is CompletionReplay.RETRY:
                return CompletionReplay.RETRY
            parked = delivery == PARKED_WORKER_RESULT
            if ((parked or _stop_fallback_delivered(record, delivery))
                    and _complete_worker_dispatch(record, pane_wait) == CompletionReplay.RETRY):
                return CompletionReplay.RETRY
            if parked:
                delivery = _read_record(path).get("delivery", "")
            if _worker_result_pending(delivery):
                return CompletionReplay.RETRY
            if delivery.startswith("finished: the pane pass "):
                pending_close = cast(Callable[[staff.StaffId, Path], bool],
                    import_module("scripts.herdr.turn_end").completion_close_pending)
                if pending_close(staff.StaffId(record["staff_id"]), Path(record["session_dir"])):
                    return CompletionReplay.CLOSE_PENDING
        elif _retired_worker_result(record):
            if _result_push_failed(deliver(record, command_result(record))):
                return CompletionReplay.RETRY
        else:
            if delivery == ORPHAN_RESULT_PENDING:
                if pane_wait == CompletionPaneWait.READY_NOW:
                    submitted = _deliver(record, command_result(record), pane_wait=pane_wait)
                    delivery = submitted.delivery if isinstance(submitted, ConfirmedPaneResult) else submitted
                else:
                    delivery = deliver(record, command_result(record))
                if _held_draft(delivery):
                    return CompletionReplay.HANDLED
                if _worker_result_pending(delivery) and delivery not in (PARKED_WORKER_RESULT, WORKER_READINESS_PENDING):
                    return CompletionReplay.RETRY
                if not _worker_result_pending(delivery):
                    delivery = _save_delivery(path, delivery, if_current=ORPHAN_RESULT_PENDING)
            if (not record.get("ended_pass_result_released")
                    and delivery not in (OTHER_PASS_DELIVERY, ENDED_PASS_RESULT_QUEUED)
                    and _complete_worker_dispatch(record, pane_wait) == CompletionReplay.RETRY):
                return CompletionReplay.RETRY
            if delivery == PARKED_WORKER_RESULT and _worker_result_pending(_read_record(path).get("delivery", "")):
                return CompletionReplay.RETRY
        current = _read_record(path)
        if _needs_pane_input_retry(current) or (
                current.get("completion_pending") is True
                and current.get("delivery", "").startswith(UNCONFIRMED_WORKER_RESULT)):
            return CompletionReplay.RETRY
    except conf.Unusable:
        raise
    except (Exception, SystemExit) as error:
        detail = " ".join(str(error).splitlines())
        print(f"anomaly: {record['run_id']}: completion event failed: {detail}", file=sys.stderr)
        return CompletionReplay.RETRY
    return _settle_completion_diagnostics(path, current)


def _settle_completion_diagnostics(path: Path, record: RunRecord) -> CompletionReplay:
    if record.get("pane_dispatch_id") != "":
        from scripts.herdr.worker_panes import StoppedDiagnosticRecovery

        retry = cast(Callable[[Path, staff.StaffId], StoppedDiagnosticRecovery],
                     import_module("scripts.herdr.turn_end").retry_stopped_diagnostics)
        if retry(Path(record["session_dir"]), staff.StaffId(record["staff_id"])) is not StoppedDiagnosticRecovery.SETTLED:
            return CompletionReplay.RETRY
    _clear_completion_pending(path)
    return CompletionReplay.HANDLED


def _complete_stopped_run(path: Path, record: RunRecord, *,
                          release_undelivered: bool = False) -> str | Literal[CompletionReplay.RETRY]:
    """End the proved pane pass or deliver the ordinary stopped result."""
    from scripts.herdr import worker_panes

    run = Path(record["session_dir"])
    runs = _runs_dir(record["session_dir"])
    parked_pass = worker_panes.Kept("the worker parked for this result")

    @contextlib.contextmanager
    def guard_ended() -> Generator[worker_panes.CloseAllowed | worker_panes.Kept]:
        # The caller holds the worker lock before it takes admission and the recorder lock.
        with (runs / ".start.lock").open("a") as admission:
            cancellation.interruptible(partial(fcntl.flock, admission, fcntl.LOCK_EX))
            current = _read_record(path)
            if not _stopped_group_has_ended(current):
                yield worker_panes.Kept("the command group has no confirmed end")
                return
            if not release_undelivered and current.get("worker_park_confirmed"):
                yield parked_pass
                return
            if release_undelivered and not _stop_canceled_before_receipt(current):
                yield worker_panes.Kept("the result delivery still needs a worker reply")
                return
            now = time.time()
            paths = _run_record_paths(runs)
            with cancellation.deferred_stops():
                for other in paths:
                    cancellation.check()
                    if other == path:
                        continue
                    raw = worker_lifecycle.read_json_object(other)
                    if raw.get("staff_id") != record["staff_id"]:
                        continue
                    if raw.get("status") == "running" and not _orphaned(other, raw, now) or (
                            raw.get("status") == "finished"
                            and (_has_saved_cgroup(raw) or raw.get("stop_pass_requested") is True)
                            and not _command_has_ended(raw, _integer(raw.get("pid")))):
                        outcome = worker_panes.Kept(f"another detached run can still be live: {other.stem}")
                        break
                else:
                    outcome = worker_panes.CloseAllowed()
            yield outcome

    stop_pass = cast(Callable[[Path, RunRecord, Callable[
        [], contextlib.AbstractContextManager[worker_panes.CloseAllowed | worker_panes.Kept]]],
        worker_panes.StoppedRunPassCompletion | worker_panes.Kept | worker_panes.NoOwningPanePass],
        import_module("scripts.herdr.turn_end").stop_pass)
    result = stop_pass(run, record, guard_ended)
    if result is parked_pass:
        # The run-finished event restores the worker if it still needs a pane.
        return _save_delivery(path, PARKED_WORKER_RESULT, if_current=record.get("delivery", ""))
    if isinstance(result, worker_panes.StoppedRunPassCompletion):
        _stage_results_released_by_stop(run, record)
        if result.send_notice() is worker_panes.StoppedPassCleanup.RETRY:
            return CompletionReplay.RETRY
        return _save_delivery(path, f"finished: the pane pass {result.outcome}")
    if isinstance(result, worker_panes.Kept):
        print(f"detached_runs: {record['run_id']}: kept the pane pass: {result.blocker}", file=sys.stderr)
    if release_undelivered:
        return CompletionReplay.RETRY
    if record.get("orphan_result_superseded") and "exit_code" not in record:
        return _save_delivery(path, SUPERSEDED_ORPHAN_DELIVERY)
    return deliver(record, command_result(record))


def _stage_results_released_by_stop(run: Path, stopped: RunRecord) -> None:
    """Stage one result notice for each undelivered result released by this stop."""
    instance = stopped.get("pane_dispatch_id")
    if not isinstance(instance, str) or not instance:
        return
    directory = run / DETACHED_RUNS_DIR
    for record in _registered_runs(directory, staff.StaffId(stopped["staff_id"])):
        if (record["staff_id"] != stopped["staff_id"] or record.get("pane_dispatch_id") != instance
                or Path(record["session_dir"]).resolve() != run.resolve()
                or not _stop_canceled_before_receipt(record)):
            continue
        _stage_stop_result_notice(run, instance, record)
        run_id = record["run_id"]
        if run_id != stopped["run_id"]:
            _ = _save_delivery(directory / f"{run_id}.json", ENDED_PASS_RESULT_QUEUED, if_current=record.get("delivery", ""))


def _stage_stop_result_notice(run: Path, instance: str, record: RunRecord) -> None:
    from scripts.herdr import pass_notices

    notices = pass_notices.read(run, instance)
    notice = (next((item for item in notices.notices.values() if item.kind == pass_notices.NoticeKind.RESULT), None)
              if notices is not None else None)
    if notices is None or notice is None:
        raise ValueError("the pass result notice is unavailable")
    message = _worker_result_message(record, command_result(record))
    _ = pass_notices.stage_ended_run_result(run, notices.route, notice.sender_native_id, record["run_id"], message)


def _clear_completion_pending(path: Path) -> None:
    with run_file_lock(path, path.with_suffix(".record.lock"), create=False) as claimed:
        if not claimed:
            return
        record = worker_lifecycle.read_json_object(path)
        if (_is_run_record(record) and path.name == f"{record['run_id']}.json"
                and record.get("completion_pending") is True):
            record["completion_pending"] = False
            write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))


def stage_worker_stop_results(run: Path, row: staff.StaffRow, instance: str) -> None:
    """Save undelivered stop results before the worker completion is final."""
    runs = run / DETACHED_RUNS_DIR
    for record in _registered_runs(runs, row.id):
        delivery = record.get("delivery", "")
        if (record["staff_id"] == row.id and record.get("pane_dispatch_id") == instance
                and Path(record["session_dir"]).resolve() == run.resolve()
                and _stop_canceled_before_receipt(record, row)):
            _stage_stop_result_notice(run, instance, record)
            path = runs / f"{record['run_id']}.json"
            if _save_delivery(path, ENDED_PASS_RESULT_QUEUED, if_current=delivery) == ENDED_PASS_RESULT_QUEUED:
                _clear_completion_pending(path)


def acknowledge_worker_completion(run: Path, row: staff.StaffRow, passed: dict[str, object]) -> CompletionReplay:
    """Clear covered result flags after the worker pane closes."""
    instance = passed.get("instance_id")
    started = passed.get("started_at")
    if not isinstance(instance, str) or not instance or not isinstance(started, (int, float)):
        return CompletionReplay.HANDLED
    runs = run / DETACHED_RUNS_DIR
    completion = CompletionReplay.HANDLED
    evidence: ResultDoneEvidence | ResultTranscriptUnknown | Literal[ResultDoneCoverage.NEEDS_DELIVERY] | None = None
    for record in _registered_runs(runs, row.id):
        delivery = record.get("delivery", "")
        if (record["staff_id"] != row.id or record["status"] != "finished"
                or record.get("completion_pending") is not True or not delivery):
            continue
        if result_is_from_another_pass(record, instance):
            if (record.get("self_stop") and record.get("stop_pass_requested")
                    and delivery.startswith(DEFERRED_WORKER_RESULT)
                    and _save_delivery(runs / f"{record['run_id']}.json", OTHER_PASS_DELIVERY,
                                       if_current=delivery) == OTHER_PASS_DELIVERY):
                _clear_completion_pending(runs / f"{record['run_id']}.json")
            continue
        if not (record.get("pane_dispatch_id") == instance
                or "pane_dispatch_id" not in record and record["started_at"] >= started):
            continue
        if _worker_result_pending(delivery):
            if evidence is None:
                read_evidence = cast(Callable[[Path, staff.StaffRow, dict[str, object]],
                    ResultDoneEvidence | ResultTranscriptUnknown | Literal[ResultDoneCoverage.NEEDS_DELIVERY]],
                    import_module("scripts.production.worker").read_result_done_evidence)
                evidence = read_evidence(run, row, passed)
            if isinstance(evidence, ResultTranscriptUnknown):
                completion = CompletionReplay.RETRY
                continue
            if evidence is ResultDoneCoverage.NEEDS_DELIVERY:
                continue
            coverage = evidence.covers_run(record, run_finish_time(record))
            if isinstance(coverage, ResultTranscriptUnknown):
                completion = CompletionReplay.RETRY
            if coverage != ResultDoneCoverage.COVERED:
                continue
            if not _result_push_failed(delivery) or _pane_submission_not_started(delivery):
                path = runs / f"{record['run_id']}.json"
                if _save_delivery(path, COVERED_BY_DONE, if_current=delivery) != COVERED_BY_DONE:
                    continue
        _clear_completion_pending(runs / f"{record['run_id']}.json")
    return completion


def _result_pass_changed(record: RunRecord) -> bool:
    """Check whether a different pass is current."""
    from scripts.herdr import worker_panes

    linked = record.get("pane_dispatch_id")
    if not isinstance(linked, str) or not linked:
        return False
    membership = staff.local_snapshot()
    member = _run_owner(record, membership)
    if not isinstance(member, staff.StaffRow) or base_kind(member.kind) != "worker":
        return False
    run = worker_panes.worker_run(member, record=membership)
    passed = worker_panes.worker_pass(member, run, record=membership)
    return result_is_from_another_pass(record, passed.get("instance_id"))


def _complete_worker_dispatch(record: RunRecord, pane_wait: CompletionPaneWait) -> CompletionReplay:
    """Recheck the pass after the finished record becomes visible."""
    if not record["staff_id"] or _result_pass_changed(record):
        return CompletionReplay.HANDLED
    member = _run_owner(record, staff.local_snapshot())
    if isinstance(member, staff.StaffRow) and base_kind(member.kind) == "worker":
        module = import_module("scripts.herdr.turn_end")
        link = record.get("pane_dispatch_id", "")
        if pane_wait == CompletionPaneWait.READY_NOW:
            return cast(Callable[[staff.StaffId, str, CompletionPaneWait], CompletionReplay],
                        module.run_finished)(member.id, link if isinstance(link, str) else "", pane_wait)
        if isinstance(link, str) and link:
            return cast(Callable[[staff.StaffId, str], CompletionReplay], module.run_finished)(member.id, link)
        return cast(Callable[[staff.StaffId], CompletionReplay], module.run_finished)(member.id)
    return CompletionReplay.HANDLED


_RUN_FILES = ("{}.log", "{}.delivery-wait", "{}.stop-staged", "{}.exit", "{}.command-active", "{}" + HELD_RESULT_SUFFIX,
              "{}" + CONFIRMED_STOP_SUFFIX, "{}" + PENDING_STOP_SUFFIX,
              "{}" + process_stop.RUN_SLICE_RECORD_SUFFIX, "{}.json")
_RUN_LOCKS = ("{}.completion.lock", ".{}.delivery.lock", ".{}.transport.lock", ".{}.alert.lock", ".{}.retry.lock",
              ".{}.blocked-notice.lock", "{}.scope-stop.lock", "{}.finish-record.lock")


def prune_finished(runs: Path) -> list[str]:
    """Delete the folder's finished runs that no reader needs; the user keeps no old run files."""
    if not _local_run_path(runs) or not runs.is_dir():
        return []
    with (runs / ".start.lock").open("a") as admission:
        fcntl.flock(admission, fcntl.LOCK_EX)
        return _prune_finished_locked(runs)


def _finish_start_cleanup(runs: Path, reaped: OrphanReapResult, *, prune: bool) -> None:
    with run_file_lock(runs, runs / ".start-cleanup.lock", blocking=False) as claimed:
        if claimed:
            _complete_start_cleanup(runs, reaped, prune=prune)


def _complete_start_cleanup(runs: Path, reaped: OrphanReapResult, *, prune: bool) -> None:
    from scripts.direct import recorder_state

    try:
        reaped.complete(pane_wait=CompletionPaneWait.READY_NOW)
    except OSError as error:
        print(f"detached_runs: could not finish old run results in {runs}: {error}", file=sys.stderr)
    if prune:
        try:
            _ = prune_finished(runs)
        except (OSError, ValueError, recorder_state.OldRecorderState) as error:
            print(f"detached_runs: could not prune finished runs in {runs}: {error}", file=sys.stderr)


def _keeps_finished_result(record: Mapping[str, object], *, owner_gone: bool) -> bool:
    if record.get("push_alert_delivery"):
        return True
    if owner_gone and record.get("push_alert_attempted") is True:
        return False
    return (bool(record.get("completion_pending")) or _worker_result_pending(str(record.get("delivery", "")))
            or _confirmed_orphan_was_superseded(record))


def _register_pane_receipt(record: Mapping[str, object], receipt: WorkerResultReceipt,
                           transcripts: dict[Path, list[WorkerResultReceipt]]) -> None:
    from scripts.agents import catch_up
    from scripts.lib.transcripts import transcript_source

    directory = record.get("session_dir")
    if (receipt.run_id != record.get("run_id") or receipt.worker != record.get("staff_id")
            or not isinstance(directory, str)):
        return
    session, _, saved_file = receipt.cursor.stream.partition(":")
    saved = Path(saved_file)
    if (session != receipt.session or not saved.is_absolute()
            or not (saved.name == f"{session}.jsonl" or saved.name.endswith(f"-{session}.jsonl"))):
        return
    try:
        if receipt.session_dir != Path(directory).resolve():
            return
        source = transcript_source(saved)
        if not source.is_file():
            source = catch_up.find_transcript(receipt.session)
        transcripts.setdefault(source.resolve(), []).append(receipt)
    except (catch_up.NoSavedTranscript, OSError, ValueError, RuntimeError):
        return


def _decode_prune_transcript_line(line: bytes) -> object:
    try:
        return cast(object, json.loads(line))
    except (ValueError, RecursionError):
        from scripts.production import worker_admission

        return worker_admission.TornTranscriptRecord()


def _prune_transcript_records(transcript: BinaryIO, update: Callable[[bytes], None],
                              ) -> Generator[dict[str, object] | worker_admission.TornTranscriptRecord]:
    """Read complete records with the same positions as the delivery cursor."""
    from scripts.production import worker_admission

    read_line = partial(cancellation.interruptible, transcript.readline)
    for line in iter(read_line, b""):
        if not line.endswith(b"\n"):
            _ = transcript.seek(-len(line), os.SEEK_CUR)
            break
        update(line)
        fields = _decode_prune_transcript_line(line)
        if isinstance(fields, worker_admission.TornTranscriptRecord):
            yield fields
        elif isinstance(fields, dict):
            yield cast(dict[str, object], fields)


def _is_final_reply(entry: dict[str, object] | worker_admission.TornTranscriptRecord) -> bool:
    from scripts.production import worker_admission

    return (isinstance(entry, dict) and entry.get("isSidechain") is not True
            and worker_admission.transcript_entry(entry, set()).startswith("assistant:\n"))


_PRUNE_WINDOW = 4096


def _read_pane_results(runs: Path, source: Path, receipts: list[WorkerResultReceipt]) -> set[str]:
    """Check the saved prefixes and later replies in one transcript read."""
    from hashlib import sha256
    from scripts.lib.transcripts import open_transcript

    mark = runs / (".prune-" + sha256(os.fsencode(source)).hexdigest())
    keys = {item.run_id: [item.cursor.stream, item.cursor.position, item.cursor.prefix] for item in receipts}
    try:
        info = source.stat()
        saved = worker_lifecycle.read_json_object(mark)
        size = saved.get("size")
        offset = saved.get("offset")
        same = saved.get("file") == [info.st_dev, info.st_ino] and saved.get("receipts") == keys
        if same and size == info.st_size and saved.get("mtime") == info.st_mtime_ns:
            return set()
        with open_transcript(source) as transcript:
            window = bytearray()

            def remember(line: bytes) -> None:
                window.extend(line[-_PRUNE_WINDOW:])
                del window[:-_PRUNE_WINDOW]

            verified = False
            if (same and isinstance(offset, int) and 0 <= offset <= info.st_size and source.suffix != ".zst"):
                length = min(offset, _PRUNE_WINDOW)
                _ = transcript.seek(offset - length)
                window.extend(transcript.read(length))
                verified = saved.get("window") == sha256(window).hexdigest()
            if verified:
                pending = set(keys)
                replied: set[str] = set()
            else:
                window.clear()
                _ = transcript.seek(0)
                pending, replied = _verify_pane_prefixes(transcript, receipts, remember)
            if pending and any(_is_final_reply(entry) for entry in _prune_transcript_records(transcript, remember)):
                replied.update(pending)
                pending.clear()
            if pending:
                data = {"file": [info.st_dev, info.st_ino], "size": info.st_size, "mtime": info.st_mtime_ns,
                        "offset": transcript.tell(), "window": sha256(window).hexdigest(),
                        "receipts": {key: keys[key] for key in pending}}
                write_text_atomic(mark, json.dumps(data))
            else:
                mark.unlink(missing_ok=True)
            return replied
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return set()


def _verify_pane_prefixes(transcript: BinaryIO, receipts: list[WorkerResultReceipt],
                          update: Callable[[bytes], None]) -> tuple[set[str], set[str]]:
    """Check new receipts against the transcript before saving a byte mark."""
    from scripts.herdr import worker_panes

    at_position: dict[int, list[WorkerResultReceipt]] = {}
    for receipt in receipts:
        at_position.setdefault(receipt.cursor.position, []).append(receipt)
    verified: dict[str, int] = {}
    last_reply = 0
    records = _prune_transcript_records(transcript, update)
    prefix_records = islice(records, max(at_position))
    with cancellation.deferred_stops():
        for entry, cursor in worker_panes.transcript_record_cursors(prefix_records, receipts[0].cursor.stream):
            cancellation.check()
            if verified and _is_final_reply(entry):
                last_reply = cursor.position
            for receipt in at_position.get(cursor.position, ()):
                cancellation.check()
                if cursor.prefix == receipt.cursor.prefix:
                    verified[receipt.run_id] = cursor.position
    replied = {run_id for run_id, position in verified.items() if last_reply > position}
    return set(verified) - replied, replied


def _prune_finished_locked(runs: Path) -> list[str]:
    """Delete settled finished runs while the caller holds the admission lock.

    Keep a worker result until the saved stage and reply prove completion.
    An accepted alert settles the result for a retired worker.
    Keep a pane result until its saved transcript prefix matches and a later reply exists.
    Keep stop notice evidence until the caller acknowledges the notice ID.
    """
    from scripts.build_hold.override_guard import SharedStateWriteRefused

    try:
        membership = staff.local_snapshot()
    except staff.StaffAbsent:
        membership = None
    records = [(path, raw) for path in sorted(runs.glob("*.json"))
               if (raw := worker_lifecycle.read_json_object(path)).get("run_id")]
    newest: dict[str, float] = {}
    for _, raw in records:
        owner = str(raw.get("worker", ""))
        newest[owner] = max(newest.get(owner, 0.0), _number(raw.get("started_at"), 0.0))
    passes: dict[staff.StaffId, dict[str, object]] = {}
    settled: dict[staff.StaffId, bool] = {}
    transcripts: dict[Path, list[WorkerResultReceipt]] = {}
    unread_pane_runs: set[str] = set()
    candidates: list[tuple[Path, Mapping[str, object], str, bool]] = []
    for path, raw in records:
        run_id = raw.get("run_id")
        if raw.get("status") != "finished" or not isinstance(run_id, str) or path.name != f"{run_id}.json":
            continue
        started = _number(raw.get("started_at"), 0.0)
        staff_id = str(raw.get("staff_id", ""))
        if staff_id and membership is None:
            continue
        member = membership.by_id(staff.StaffId(staff_id)) if staff_id and membership is not None else None
        owner_gone = bool(staff_id) and member is None
        if _keeps_finished_result(raw, owner_gone=owner_gone):
            continue
        if member is not None and base_kind(member.kind) == "worker":
            from scripts.direct import progress_history
            from scripts.herdr import worker_panes

            if member.id not in passes:
                passes[member.id] = worker_panes.worker_pass(member, runs.parent, record=membership)
            passed = passes[member.id]
            if passed and started >= _number(passed.get("started_at"), 0.0):
                if member.id not in settled:
                    completion = progress_history.hook_completion(passed)
                    settled[member.id] = False
                    if (passed.get("status") == "completed"
                            and (not isinstance(completion, progress_history.HookCompletion) or completion.pane_closed)):
                        with contextlib.suppress(OSError, ValueError, RecursionError, subprocess.SubprocessError):
                            settled[member.id] = isinstance(
                                worker_panes.recorded_completion_close(member, runs.parent, passed),
                                worker_panes.CloseAllowed)
                if not settled[member.id]:
                    continue
        elif (member is not None or not staff_id) and (started >= newest[str(raw.get("worker", ""))]
                                                       or _finished_within(path, raw)):
            continue
        if not owner_gone and "worker_result_receipt" in raw:
            from scripts.herdr import worker_panes

            receipt = read_worker_result_receipt(raw)
            if isinstance(receipt, WorkerResultReceipt):
                unread_pane_runs.add(run_id)
                _register_pane_receipt(raw, receipt, transcripts)
            elif isinstance(saved_receipt := raw["worker_result_receipt"], dict) and isinstance(
                    worker_panes.TranscriptCursor.from_json(cast(dict[str, object], saved_receipt).get("cursor")),
                    worker_panes.TranscriptCursor):
                # Keep a pane result if the receipt cannot identify its transcript.
                continue
        candidates.append((path, raw, staff_id, owner_gone))
    for source, receipts in transcripts.items():
        unread_pane_runs.difference_update(_read_pane_results(runs, source, receipts))
    removed: list[str] = []
    for path, raw, staff_id, owner_gone in candidates:
        run_id = path.stem
        if run_id in unread_pane_runs:
            continue
        with record_lock(path):
            current = worker_lifecycle.read_json_object(path)
            if (current.get("run_id") != run_id or current.get("status") != "finished"
                    or current.get("staff_id", "") != staff_id or current.get("stop_notice_id")
                    or _keeps_finished_result(current, owner_gone=owner_gone)):
                continue
            # A new receipt needs its own transcript check.
            if (not owner_gone
                    and current.get("worker_result_receipt", MissingWorkerResultReceipt.ABSENT)
                    != raw.get("worker_result_receipt", MissingWorkerResultReceipt.ABSENT)):
                continue
            if _has_saved_cgroup(current) and not _command_has_ended(current, _integer(current.get("pid"))):
                continue
            if _is_run_record(current):
                record = cast(RunRecord, with_confirmed_detached_stop(path, current))
                if requests := record.get("hold_stop_requests"):
                    try:
                        _preserve_hold_stop_confirmations(requests)
                    except (OSError, SharedStateWriteRefused) as error:
                        print(f"detached_runs: kept {path}: could not copy hold stop confirmations: {error}",
                              file=sys.stderr)
                        continue
            # Remove the record first so each holder can detect pruning and remove its lock.
            for name in _RUN_FILES:
                (runs / name.format(run_id)).unlink(missing_ok=True)
            for name in _RUN_LOCKS:
                process_stop.remove_idle_run_lock(runs / name.format(run_id))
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


def _run_candidates(runs: Path, *, scan_records: bool, slice_units: Collection[str] = (),
                    include_held: bool = False) -> set[Path]:
    """Find records that the reader must check.

    Read a record without an index when the live slice list names its unit.
    """
    paths: set[Path] = set()
    suffixes = (*_RUN_INDEX_SUFFIXES, HELD_RESULT_SUFFIX) if include_held else _RUN_INDEX_SUFFIXES
    try:
        with os.scandir(runs) as entries:
            with cancellation.deferred_stops():
                for entry in entries:
                    cancellation.check()
                    if entry.name.endswith(suffixes):
                        paths.add(Path(entry.path).with_suffix(".json"))
                    elif entry.name.endswith(".json") and (scan_records or (slice_units and
                            _command_slice_unit(entry.name.removesuffix(".json")) in slice_units)):
                        paths.add(Path(entry.path))
    except FileNotFoundError:
        pass
    return paths


def live_twin(runs: Path, identity: staff.StaffId, command: list[str], tree_key: str, *,
              item: ItemRecord | None = None) -> RunRecord | None:
    """A pending run for the same worker, command, folder and tree key.
    After an interrupt on 2026-10-21, hana_catalyst-inspectors started its lint run three times
    on one tree; each run took memory, the cargo token and build time."""
    if not identity or not tree_key:
        return None
    for path in _run_record_paths(runs):
        raw = worker_lifecycle.read_json_object(path)
        if (raw.get("staff_id") == identity and raw.get("command") == command and raw.get("tree_key") == tree_key
                and (item is None or raw.get("item") in (None, item.payload()))
                and _command_can_still_run(path, raw)):
            return cast(RunRecord, cast(object, raw))
    return None


def _command_can_still_run(path: Path, raw: dict[str, object]) -> bool:
    """Protect a duplicate start while the command can still run."""
    if raw.get("status") != "running":
        return False
    pid = _integer(raw.get("pid"))
    return (_run_is_pending(path, raw, lambda owner: detached_run_process.supervises(owner, path))
            or (pid > 0 and not _command_has_ended(raw, pid)))


def _ambiguous_legacy_twin(runs: Path, name: str, command: list[str], tree_key: str) -> Path | None:
    if not tree_key:
        return None
    for path in _run_record_paths(runs):
        raw = worker_lifecycle.read_json_object(path)
        if (not raw.get("staff_id") and raw.get("worker") == name and raw.get("command") == command
                and raw.get("tree_key") == tree_key and _command_can_still_run(path, raw)):
            return path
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


def _staff_run_objects(runs: Path, identities: Collection[staff.StaffId]
                       ) -> Generator[tuple[Path, dict[str, object]]]:
    for path in _run_record_paths(runs):
        if (owner := _record_owner(path)) and staff.StaffId(owner) not in identities:
            continue
        yield path, worker_lifecycle.read_json_object(path)


def _worker_run_objects(runs: Path, identity: staff.StaffId) -> Generator[tuple[Path, dict[str, object]]]:
    return _staff_run_objects(runs, (identity,))


def _registered_runs(runs: Path, identity: staff.StaffId) -> Generator[RunRecord]:
    for path, record in _worker_run_objects(runs, identity):
        if _is_run_record(record) and path.name == f"{record['run_id']}.json":
            yield record


class DeliveryTimeUnknown(Enum):
    UNRECORDED = "the run does not record when the worker received the result"


class WorkerResultDeferred(Enum):
    PENDING = "the run still needs a finished result or delivery"
    REAP_REQUIRED = "reap must record the run result"


class WorkerResultDeliverySuppressed(Enum):
    SUCCESS_ONLY = "the worker requested pane delivery only on success"
    STOP_CANCELED = "a stop canceled the run before the worker received its result"
    ALERTED_NOT_TAKEN = "the director has the alert, and the idle worker never took the result"
    TURN_FAILED = "the worker took the result, and its turn ended with an error"


class RunFinishTimeUnknown(Enum):
    UNRECORDED = "the run has no recorded finish time"


@dataclass(frozen=True)
class RunFinishedBefore:
    exclusive_bound: float


class WorkerResultCovered(Enum):
    BY_DONE = "the pass DONE covers the run result"


class ResultDoneCoverage(StrEnum):
    COVERED = "DONE covers the result"
    NEEDS_DELIVERY = "DONE does not cover the result"
    NO_MATCHING_DONE = "the pass has no matching DONE"


@dataclass(frozen=True)
class ResultTranscriptUnknown:
    reason: str


class ResultDoneEvidence(Protocol):
    """Use one selected DONE to check each eligible result."""

    def covers_run(self, record: RunRecord, finished_at: float | RunFinishedBefore | RunFinishTimeUnknown,
                   ) -> ResultDoneCoverage | ResultTranscriptUnknown: ...


def run_finish_time(record: RunRecord) -> float | RunFinishedBefore | RunFinishTimeUnknown:
    """Read the finish time without assuming precision in old records."""
    value = record.get("finished_at", "")
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return RunFinishTimeUnknown.UNRECORDED
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    # Old records truncate to seconds.
    return at.timestamp() if value[19:20] == "." else RunFinishedBefore(at.timestamp() + 1)


@dataclass(frozen=True)
class GateActivity:
    live: bool = False
    finished_at: float | None = None


def _unit_gate_run_folders(identity: staff.StaffId) -> dict[Path, set[staff.StaffId]]:
    membership = staff.local_snapshot()
    workers = membership.children(identity, "worker")
    director_folder = director_run_folder(identity)
    owners = {director_folder: {identity, *(worker.id for worker in workers)}}
    if workers:
        from scripts.herdr import worker_panes

        directories = worker_panes.worker_detached_directories(membership)
        for worker in workers:
            for folder in directories.by_worker.get(worker.id, ()):
                owners.setdefault(folder, set()).add(worker.id)
    return owners


def unit_gate_activity(identity: staff.StaffId) -> GateActivity:
    """Read live gates and the latest gate end evidence for the unit."""
    from scripts.lib.build_steps import CopiesRunCommand, command_program, copies_run_command

    live = False
    finished: list[float] = []
    for folder, owners in _unit_gate_run_folders(identity).items():
        for path, raw in _staff_run_objects(folder / DETACHED_RUNS_DIR, owners):
            if not _is_run_record(raw) or staff.StaffId(raw["staff_id"]) not in owners:
                continue
            command = raw["command"]
            scope = _scope_command_tail(command[_command_program_index(command):])
            argv = command if scope is None or _uses_unsupported_systemd_run(command) else scope
            copied = copies_run_command(argv)
            if command_program(copied.arguments if isinstance(copied, CopiesRunCommand) else argv) not in ("gate.py", "verify.sh"):
                continue
            end = run_finish_time(raw)
            if raw["status"] == "running" and isinstance(end, RunFinishTimeUnknown):
                if raw.get("command_pid") or raw.get("command_group") or _has_saved_cgroup(raw):
                    running = not _command_has_ended(raw, raw["pid"])
                else:
                    running = _command_can_still_run(path, dict(raw))
                if running:
                    live = True
                    continue
            if isinstance(end, RunFinishTimeUnknown):
                try:
                    finished.append(Path(raw["log"]).stat().st_mtime)
                except OSError:
                    with contextlib.suppress(OSError):
                        finished.append(path.stat().st_mtime)
            else:
                finished.append(end.exclusive_bound if isinstance(end, RunFinishedBefore) else end)
    return GateActivity(live=live, finished_at=max(finished, default=None))


@dataclass(frozen=True)
class WorkerRunReceipt:
    run: RunRecord
    finished_at: float | RunFinishedBefore | RunFinishTimeUnknown
    delivered_at: float | DeliveryTimeUnknown | WorkerResultDeferred | WorkerResultCovered | WorkerResultDeliverySuppressed
    requires_done_after_finish: bool = False


DEFERRED_WORKER_RESULT = "deferred: "
ORPHAN_RESULT_PENDING = DEFERRED_WORKER_RESULT + "the supervisor ended before delivery"
PARKED_WORKER_RESULT = DEFERRED_WORKER_RESULT + "the worker is parked"
PARKED_RESULT_HELD = DEFERRED_WORKER_RESULT + "the result waits for a park end"
DRAFT_WORKER_RESULT = DEFERRED_WORKER_RESULT + "a draft is in the input box"
BUSY_WORKER_RESULT = DEFERRED_WORKER_RESULT + "worker is working"
WORKER_INPUT_NOT_READY = "worker is not ready for input"
WORKER_READINESS_PENDING = DEFERRED_WORKER_RESULT + WORKER_INPUT_NOT_READY
WORKER_INPUT_LOCK_HELD = DEFERRED_WORKER_RESULT + "the worker lock is held"
WORKER_CLOSED_RESULT = DEFERRED_WORKER_RESULT + "worker pane is closed"
WORKER_BLOCKED_RESULT = DEFERRED_WORKER_RESULT + "worker is blocked"
RESULT_RELAY_PENDING = DEFERRED_WORKER_RESULT + "the result needs a relay"
FAILED_WORKER_SUBMISSION = "submission failed: "
LEGACY_WORKER_READINESS_FAILURE = FAILED_WORKER_SUBMISSION + WORKER_INPUT_NOT_READY
UNCONFIRMED_WORKER_RESULT = "unconfirmed: "
WORKER_INPUT_CHECKPOINT = UNCONFIRMED_WORKER_RESULT + "the prompt may have sent input"
FAILED_RESULT_PUSH = "result push failed: "
UNCONFIRMED_RESULT_PUSH = UNCONFIRMED_WORKER_RESULT + "result push: "


def _stop_canceled_before_receipt(record: RunRecord, worker: staff.StaffRow | None = None) -> bool:
    linked = record.get("pane_dispatch_id")
    if (record["status"] != "finished" or record.get("self_stop") or record.get("scope_error")
            or "worker_result_receipt" in record or "delivered_at" in record
            or not record.get("stop_reason") or not isinstance(linked, str) or not linked):
        return False
    delivery = record.get("delivery", "")
    if delivery.startswith((DEFERRED_WORKER_RESULT, FAILED_WORKER_SUBMISSION)) and delivery != ORPHAN_RESULT_PENDING:
        return not record.get("worker_park_confirmed", False)
    if not delivery.startswith(UNCONFIRMED_WORKER_RESULT) or delivery.startswith(UNCONFIRMED_RESULT_PUSH):
        return False
    attempt: object = record.get("worker_result_attempt")
    match attempt:
        case {"session": str(session), "submitted_at": int() | float() as submitted_at, "transcript_path": str(source),
              "transcript_identity": str(identity)}:
            if isinstance(submitted_at, bool) or not 0 < submitted_at < math.inf:
                return False
        case _:
            return False
    from scripts.herdr import worker_panes

    if worker is None:
        try:
            worker = staff.local_snapshot().by_id(staff.StaffId(record["staff_id"]))
        except staff.StaffUnreadable:
            return False
    return (worker is not None and worker.current_session == session
            and worker_panes.transcript_shows_turn_end_without_result(Path(source), identity, record["run_id"], submitted_at))


def _alerted_result_not_taken(record: RunRecord, worker: staff.StaffRow) -> bool:
    """An unconfirmed result stops holding the pass once its alert is sent and the idle or stopped worker took no input."""
    if (record["status"] != "finished" or record.get("push_alert_attempted") is not True
            or not _awaits_pane_receipt(record) or "worker_result_receipt" in record):
        return False
    attempt: object = record.get("worker_result_attempt")
    match attempt:
        case {"session": str(session), "submitted_at": int() | float() as submitted_at, "transcript_path": str(source),
              "transcript_identity": str(identity)}:
            if isinstance(submitted_at, bool) or not 0 < submitted_at < math.inf:
                return False
        case _:
            return False
    if session != worker.current_session:
        return False
    from scripts.herdr import herdr_types, worker_panes

    try:
        membership = staff.local_snapshot()
        holder = membership.parent_of(worker)
        if holder is None:
            return False
        state = worker_panes.observe_worker(holder.id, worker, membership)
    except (OSError, ValueError, subprocess.SubprocessError, staff.StaffUnreadable, herdr_types.HerdrFailure):
        return False
    # The send never resends, so a late arrival still reaches the worker once. A stopped or closed pane takes no input.
    return ((isinstance(state, (worker_panes.StoppedWorker, worker_panes.ClosedWorker))
             or isinstance(state, worker_panes.OpenWorker) and state.status.idle)
            and worker_panes.transcript_quiet_since(Path(source), identity, submitted_at))


class _TurnErrors:
    """Read each transcript one time, and give the turn error after the first submit of each result (List 2840)."""

    def __init__(self) -> None:
        self._events: dict[tuple[Path, str], tuple[worker_panes.TranscriptTurnEvent, ...] | None] = {}

    def after(self, attempt: _DeliveredResultAttempt) -> str:
        from scripts.herdr import worker_panes

        key = (attempt.source, attempt.identity)
        if key not in self._events:
            # The read cost is the same for any start time, so one read serves every result.
            self._events[key] = worker_panes.transcript_turn_events(attempt.source, attempt.identity, 0)
        events = self._events[key]
        return worker_panes.turn_error_after(events, attempt.submitted_at) if events is not None else ""


def _delivered_result_turn_failed(record: RunRecord, worker: staff.StaffRow, errors: _TurnErrors) -> bool:
    """A delivered result needs no DONE when the turn that took it ended with an error, because no DONE follows."""
    return bool(_delivered_result_turn_error(record, worker, errors))


@dataclass(frozen=True)
class _DeliveredResultAttempt:
    source: Path
    identity: str
    submitted_at: float


def _delivered_result_attempt(record: RunRecord, worker: staff.StaffRow) -> _DeliveredResultAttempt | None:
    """Give the transcript and first submit time of a result the worker's current session took."""
    if record["status"] != "finished" or not record.get("delivery", "").startswith("already delivered: "):
        return None
    attempt: object = record.get("worker_result_attempt")
    match attempt:
        case {"session": str(session), "submitted_at": int() | float() as submitted_at, "transcript_path": str(source),
              "transcript_identity": str(identity)}:
            if isinstance(submitted_at, bool) or not 0 < submitted_at < math.inf or session != worker.current_session:
                return None
            return _DeliveredResultAttempt(Path(source), identity, float(submitted_at))
        case _:
            return None


def _delivered_result_turn_error(record: RunRecord, worker: staff.StaffRow, errors: _TurnErrors) -> str:
    """Read the error that ended the turn after the first submit of a delivered result; "" for none."""
    attempt = _delivered_result_attempt(record, worker)
    return errors.after(attempt) if attempt is not None else ""


def recover_stop_canceled_worker_pass(run: Path, worker: staff.StaffRow, instance: str) -> None:
    """Retry the saved stop before admitting another assignment to the worker."""
    runs = run / DETACHED_RUNS_DIR
    for record in _registered_runs(runs, worker.id):
        if (record["staff_id"] == worker.id and record.get("pane_dispatch_id") == instance
                and Path(record["session_dir"]).resolve() == run.resolve()
                and _stop_canceled_before_receipt(record, worker)):
            _ = _finish_record(runs / f"{record['run_id']}.json", record)
            return


def _worker_result_pending(delivery: str) -> bool:
    return delivery.startswith((DEFERRED_WORKER_RESULT, FAILED_WORKER_SUBMISSION, UNCONFIRMED_WORKER_RESULT,
                                FAILED_RESULT_PUSH))


def _held_worker_result(delivery: str) -> bool:
    return _held_park(delivery) or _held_draft(delivery)


def _lists_result_hold(delivery: str) -> bool:
    return delivery == PARKED_WORKER_RESULT or _held_worker_result(delivery)


def _held_park(delivery: str) -> bool:
    return delivery == PARKED_RESULT_HELD


def _held_draft(delivery: str) -> bool:
    return delivery == DRAFT_WORKER_RESULT


def result_not_sent(delivery: str) -> bool:
    """Read whether the result delivery is still waiting and typed nothing into the worker's conversation."""
    return delivery.startswith((DEFERRED_WORKER_RESULT, FAILED_WORKER_SUBMISSION))


def _result_delivery_accepted(delivery: str) -> bool:
    return delivery.startswith(("sent: ", "queued: ", "skipped: ", "kept: ", "already delivered: "))


def _result_push_failed(delivery: str) -> bool:
    return delivery != LEGACY_WORKER_READINESS_FAILURE and delivery.startswith((
        FAILED_RESULT_PUSH, FAILED_WORKER_SUBMISSION, UNCONFIRMED_WORKER_RESULT))


def _needs_push_retry(record: RunRecord) -> bool:
    return (record["status"] == "finished" and _has_unreported_push_failure(record)
            and not _pane_submission_not_started(record.get("delivery", "")))


def _has_unreported_push_failure(record: RunRecord) -> bool:
    return (not record.get("push_alert_attempted") and record.get("push_alert_failed_sends") != "exhausted"
            and _result_push_failed(record.get("delivery", "")))


def _pane_submission_not_started(delivery: str) -> bool:
    return delivery.startswith(FAILED_WORKER_SUBMISSION)


def _awaits_pane_receipt(record: RunRecord) -> bool:
    delivery = record.get("delivery", "")
    return (record["status"] == "finished" and delivery.startswith(UNCONFIRMED_WORKER_RESULT)
            and not delivery.startswith(UNCONFIRMED_RESULT_PUSH))


def _failed_pane_attempt(record: RunRecord) -> bool:
    delivery = record.get("delivery", "")
    return (record["status"] == "finished" and _pane_submission_not_started(delivery)
            and delivery != LEGACY_WORKER_READINESS_FAILURE)


def _needs_pane_input_retry(record: RunRecord) -> bool:
    delivery = record.get("delivery", "")
    return record["status"] == "finished" and not _held_worker_result(delivery) and (
        _pane_submission_not_started(delivery) or delivery.startswith(DEFERRED_WORKER_RESULT))


def _needs_stopped_result_completion(record: RunRecord) -> bool:
    delivery = record.get("delivery", "")
    return record["status"] == "finished" and _cancels_pass(record) and (
        delivery == ORPHAN_RESULT_PENDING or (not delivery and record.get("completion_pending") is True))


def _result_send_not_started(record: RunRecord, detail: str) -> str:
    if (record["run_id"].endswith(f"@{record['staff_id']}") or record.get("pane_dispatch_id")
            or record.get("self_stop")):
        return WORKER_READINESS_PENDING
    with contextlib.suppress(staff.StaffUnreadable):
        member = _run_owner(record, staff.local_snapshot())
        if isinstance(member, staff.StaffRow) and base_kind(member.kind) == "worker":
            return WORKER_READINESS_PENDING
    return FAILED_RESULT_PUSH + detail


def _unconfirmed_pass_result(record: RunRecord) -> bool:
    link = record.get("pane_dispatch_id")
    return (isinstance(link, str) and bool(link)
            and record.get("delivery", "").startswith(UNCONFIRMED_WORKER_RESULT))


def _needs_completion(record: RunRecord) -> bool:
    if _confirmed_orphan_was_superseded(record) or _stop_canceled_before_receipt(record):
        return True
    if _held_worker_result(record.get("delivery", "")):
        return False
    return ((not _result_push_failed(record.get("delivery", "")) or _needs_pane_input_retry(record)
             or _unconfirmed_pass_result(record))
            and bool(record.get("completion_pending") or _retired_worker_result(record)))


def _stop_fallback_delivered(record: RunRecord, delivery: str) -> bool:
    return (_cancels_pass(record) and record.get("pane_dispatch_id") != ""
            and delivery.startswith(("sent: ", "queued: ", "skipped: ", "already delivered: ")))


def result_is_from_another_pass(record: Mapping[str, object], instance: object) -> bool:
    """Require two known pass IDs before rejecting a result."""
    linked = record.get("pane_dispatch_id")
    return (isinstance(linked, str) and bool(linked)
            and isinstance(instance, str) and bool(instance) and linked != instance)


def later_results_from_other_passes(runs: Path, worker: staff.StaffRow, *, pane_dispatch_id: str,
                                   result_ids: Collection[str]) -> bool:
    """Require a readable record from another pass for each result ID."""
    wanted = frozenset(result_ids)
    verified: set[str] = set()
    for path in _run_record_paths(runs):
        if (owner := _record_owner(path)) and owner != worker.id:
            continue
        try:
            record = worker_lifecycle.read_json_object(path)
        except worker_lifecycle.WorkerStateUnreadable as error:
            unit_runs.report_anomaly(" ".join(f"anomaly: {error}".splitlines()))
            continue
        run_id = path.name.removesuffix(".json")
        if (run_id in wanted and _is_run_record(record)
                and record["run_id"] == run_id and record["staff_id"] == worker.id
                and result_is_from_another_pass(record, pane_dispatch_id)):
            verified.add(run_id)
    return verified >= wanted


class ResultPassOwnership(Enum):
    CURRENT = "the result belongs to the current pass"
    OTHER_PASS = "the result belongs to another pass or run folder"
    OUTSIDE_PASS = "the result does not belong to a pass"
    UNKNOWN = "the result's pass ownership is unknown"


def result_pass_ownership(record: RunRecord, worker: staff.StaffRow, run: Path,
                          passed: dict[str, object]) -> ResultPassOwnership:
    """Use the same ownership decision for submission and restore."""
    if record["staff_id"] != worker.id or Path(record["session_dir"]).resolve() != run.resolve():
        return ResultPassOwnership.OTHER_PASS
    instance = passed.get("instance_id")
    linked = record.get("pane_dispatch_id")
    if isinstance(linked, str):
        if linked == "":
            return ResultPassOwnership.OUTSIDE_PASS
        if isinstance(instance, str) and instance:
            return ResultPassOwnership.CURRENT if linked == instance else ResultPassOwnership.OTHER_PASS
        return ResultPassOwnership.UNKNOWN
    if "pane_dispatch_id" in record:
        return ResultPassOwnership.UNKNOWN
    active = passed.get("status") in ("active", "refused")
    if not instance and not active:
        return ResultPassOwnership.OUTSIDE_PASS
    started = passed.get("started_at")
    if (isinstance(instance, str) and instance and active
            and isinstance(started, (int, float)) and not isinstance(started, bool)
            and 0 <= started <= record["started_at"] < math.inf):
        return ResultPassOwnership.CURRENT
    return ResultPassOwnership.UNKNOWN


@dataclass(frozen=True)
class ResultSubmissionPass:
    """The assignment and stage checked before input."""

    instance: str
    completion: str

    def __post_init__(self) -> None:
        if not self.instance or not self.completion:
            raise ValueError("result receipt requires a pass and completion id")


class UnknownResultStage(Enum):
    UNKNOWN = "the worker stage is unknown"


class ResultWithoutPass(Enum):
    OUTSIDE = "the result was submitted outside a pass"


def result_submission_pass(passed: dict[str, object]) -> ResultSubmissionPass | ResultWithoutPass | UnknownResultStage:
    from scripts.direct import pass_record

    instance = passed.get("instance_id")
    if not isinstance(instance, str) or not instance:
        return ResultWithoutPass.OUTSIDE
    completion = pass_record.dispatch_delivery(passed).completion_id
    return ResultSubmissionPass(instance, completion) if completion else UnknownResultStage.UNKNOWN


class ParkedAssignmentAcceptance(Enum):
    VERIFIED = "the park record proves assignment acceptance"
    UNRECORDED = "check the assignment transcript"


class MissingWorkerResultReceipt(Enum):
    ABSENT = "the record has no receipt"
    MALFORMED = "the record has an invalid receipt"


@dataclass(frozen=True)
class WorkerResultReceipt:
    """A detached result input confirmed in the selected worker transcript."""

    run_id: str
    session_dir: Path
    worker: staff.StaffId
    session: staff.StaffId
    pane: str
    terminal: str
    assignment: ResultSubmissionPass | ResultWithoutPass
    cursor: worker_panes.TranscriptCursor
    input_digest: str
    park_acceptance: ParkedAssignmentAcceptance

    def to_json(self) -> dict[str, object]:
        assignment = self.assignment
        return {
            "run_id": self.run_id, "session_dir": str(self.session_dir),
            "worker": self.worker, "session": self.session, "pane": self.pane, "terminal": self.terminal,
            "pass_id": assignment.instance if isinstance(assignment, ResultSubmissionPass) else "",
            "completion_id": assignment.completion if isinstance(assignment, ResultSubmissionPass) else "",
            "cursor": asdict(self.cursor), "input_digest": self.input_digest,
            "park_accepted": self.park_acceptance is ParkedAssignmentAcceptance.VERIFIED,
        }

    def identifies(self, record: RunRecord, worker: staff.StaffRow, run: Path) -> bool:
        link = record.get("pane_dispatch_id")
        instance = self.assignment.instance if isinstance(self.assignment, ResultSubmissionPass) else ""
        return (
            self.run_id == record["run_id"] and self.worker == record["staff_id"] == worker.id
            and self.session_dir == Path(record["session_dir"]).resolve() == run.resolve()
            and self.session == worker.current_session
            and ("pane_dispatch_id" not in record or link == instance)
        )


def read_worker_result_receipt(record: Mapping[str, object]) -> WorkerResultReceipt | MissingWorkerResultReceipt:
    from scripts.herdr import worker_panes

    if "worker_result_receipt" not in record:
        return MissingWorkerResultReceipt.ABSENT
    raw = record["worker_result_receipt"]
    if not isinstance(raw, dict):
        return MissingWorkerResultReceipt.MALFORMED
    match cast(dict[str, object], raw):
        case {
            "run_id": str(run_id), "session_dir": str(directory), "worker": str(worker),
            "session": str(session), "pane": str(pane), "terminal": str(terminal), "pass_id": str(instance),
            "completion_id": str(completion), "cursor": cursor_fields, "input_digest": str(digest),
            "park_accepted": bool(parked),
        } if all((run_id, directory, worker, session, pane, terminal)) and bool(instance) == bool(completion) and re.fullmatch(r"[a-f0-9]{64}", digest):
            cursor = worker_panes.TranscriptCursor.from_json(cursor_fields)
            if isinstance(cursor, worker_panes.TranscriptCursor) and Path(directory).is_absolute():
                assignment = ResultSubmissionPass(instance, completion) if instance else ResultWithoutPass.OUTSIDE
                acceptance = ParkedAssignmentAcceptance.VERIFIED if parked else ParkedAssignmentAcceptance.UNRECORDED
                return WorkerResultReceipt(run_id, Path(directory), staff.StaffId(worker),
                                           staff.StaffId(session), pane, terminal, assignment, cursor, digest, acceptance)
        case _:
            pass
    return MissingWorkerResultReceipt.MALFORMED


class NoCurrentResultDelivery(Enum):
    NONE = "no relevant result delivery"


@dataclass(frozen=True)
class UncertainResultDelivery:
    reason: str


def restore_result_evidence(
    run: Path, pane: worker_panes.OpenWorker | worker_panes.ClosedWorker | worker_panes.StoppedWorker,
    passed: dict[str, object], membership: staff.StaffSnapshot,
) -> WorkerResultReceipt | UncertainResultDelivery | NoCurrentResultDelivery:
    """Read current result evidence while restore holds the worker lock."""
    from scripts.herdr import herdr_types, worker_panes
    from scripts.message import send

    instance = passed.get("instance_id")
    if not isinstance(instance, str) or not instance or passed.get("status") not in ("active", "refused"):
        return NoCurrentResultDelivery.NONE
    current = result_submission_pass(passed)
    worker = pane.row
    confirmed: WorkerResultReceipt | NoCurrentResultDelivery = NoCurrentResultDelivery.NONE
    for path, record in _worker_run_objects(run / DETACHED_RUNS_DIR, worker.id):
        receipt = read_worker_result_receipt(record)
        if (record.get("staff_id") != worker.id and _record_owner(path) != worker.id
                and not (isinstance(receipt, WorkerResultReceipt) and receipt.worker == worker.id)):
            continue
        delivery = record.get("delivery", "")
        link = record.get("pane_dispatch_id")
        claims_input = (receipt is not MissingWorkerResultReceipt.ABSENT
                        or isinstance(delivery, str) and delivery.startswith(
                            ("sent: worker ", "already delivered: ", UNCONFIRMED_WORKER_RESULT)))
        uncertain = UncertainResultDelivery(f"Detached run {path.stem}: the result delivery is uncertain")
        if not _is_run_record(record):
            if claims_input and (not isinstance(link, str) or link == instance
                                 or isinstance(receipt, WorkerResultReceipt)
                                 and isinstance(receipt.assignment, ResultSubmissionPass)
                                 and receipt.assignment.instance == instance):
                return uncertain
            continue
        if record["status"] != "finished":
            continue
        delivery = record.get("delivery", "")
        # The transcript proved this delivery; with no receipt, no pane input remains to confirm.
        if receipt is MissingWorkerResultReceipt.ABSENT and delivery.startswith("already delivered: "):
            continue
        saved_pass = receipt.assignment if isinstance(receipt, WorkerResultReceipt) else ResultWithoutPass.OUTSIDE
        if isinstance(link, str) and link != instance:
            linked_to_saved_pass = link == (saved_pass.instance if isinstance(saved_pass, ResultSubmissionPass) else "")
            if linked_to_saved_pass or not isinstance(receipt, WorkerResultReceipt):
                continue
        if isinstance(receipt, WorkerResultReceipt):
            if "pane_dispatch_id" not in record and (
                not isinstance(saved_pass, ResultSubmissionPass) or saved_pass.instance != instance
            ):
                continue
            if (isinstance(current, ResultSubmissionPass) and isinstance(saved_pass, ResultSubmissionPass)
                    and saved_pass.instance == instance and saved_pass != current):
                continue
        has_pane = isinstance(pane, (worker_panes.OpenWorker, worker_panes.StoppedWorker))
        if (isinstance(receipt, WorkerResultReceipt) and saved_pass == current
                and path.name == f"{record['run_id']}.json" and receipt.identifies(record, worker, run)
                and delivery.startswith("sent: worker ")):
            try:
                same_input = send.worker_result_input_matches(worker, membership, receipt.run_id,
                                                              receipt.cursor, receipt.input_digest)
                if same_input and (not has_pane or (receipt.pane, receipt.terminal) == (pane.pane, pane.terminal)):
                    confirmed = receipt
                    continue
                # A receipt from a former pane of this pass: the worker got this input and ended its turn after it,
                # so the delivery is settled (a long pass can outlive many panes).
                if same_input and send.worker_result_turn_ended(worker, membership, receipt.cursor):
                    continue
            except (OSError, ValueError, subprocess.SubprocessError, herdr_types.HerdrFailure):
                pass
        ownership = result_pass_ownership(record, worker, run, passed)
        if (claims_input or ownership is ResultPassOwnership.UNKNOWN and (
                _worker_result_pending(delivery) or not delivery and record.get("completion_pending"))):
            return uncertain
    return confirmed


def worker_results(runs: Path, worker: staff.StaffRow, *, since: float, pane_dispatch_id: str = "",
                   include_legacy_pass: bool = False,
                   ) -> tuple[dict[str, WorkerRunReceipt], set[str]]:
    """Find results and pending recoveries for this pass."""
    results: dict[str, WorkerRunReceipt] = {}
    other_passes: set[str] = set()
    errors = _TurnErrors()
    for record in _registered_runs(runs, worker.id):
        if record.get("staff_id") != worker.id:
            continue
        if (record.get("ended_pass_result_released") or record.get("delivery") == ENDED_PASS_RESULT_QUEUED
                or result_is_from_another_pass(record, pane_dispatch_id)):
            other_passes.add(record["run_id"])
            continue
        link = record.get("pane_dispatch_id")
        linked = bool(pane_dispatch_id) and link == pane_dispatch_id
        legacy = include_legacy_pass and not isinstance(link, str) and record["started_at"] >= since
        if not (linked or legacy):
            continue
        if record["status"] == "running":
            path = runs / f"{record['run_id']}.json"
            if not _run_is_pending(path, dict(record), lambda pid: detached_run_process.supervises(pid, path)):
                results[record["run_id"]] = WorkerRunReceipt(
                    record, RunFinishTimeUnknown.UNRECORDED, WorkerResultDeferred.REAP_REQUIRED)
            continue
        finished = run_finish_time(record)
        delivery = record.get("delivery", "")
        stop_fallback = _stop_fallback_delivered(record, delivery)
        if delivery == COVERED_BY_DONE:
            results[record["run_id"]] = WorkerRunReceipt(record, finished, WorkerResultCovered.BY_DONE)
        elif _stop_canceled_before_receipt(record, worker):
            results[record["run_id"]] = WorkerRunReceipt(record, finished, WorkerResultDeliverySuppressed.STOP_CANCELED)
        elif _alerted_result_not_taken(record, worker):
            results[record["run_id"]] = WorkerRunReceipt(record, finished, WorkerResultDeliverySuppressed.ALERTED_NOT_TAKEN)
        elif _delivered_result_turn_failed(record, worker, errors):
            results[record["run_id"]] = WorkerRunReceipt(record, finished, WorkerResultDeliverySuppressed.TURN_FAILED)
        elif not delivery or _worker_result_pending(delivery):
            results[record["run_id"]] = WorkerRunReceipt(record, finished, WorkerResultDeferred.PENDING)
        elif record["done_message_file"] and delivery == _success_only_delivery(command_result(record)):
            results[record["run_id"]] = WorkerRunReceipt(record, finished, WorkerResultDeliverySuppressed.SUCCESS_ONLY)
        elif stop_fallback or delivery.startswith((
                f"sent: worker {record['worker']} at ", f"sent: worker {worker.name} at ", "already delivered: ")):
            results[record["run_id"]] = WorkerRunReceipt(
                record, finished, record.get("delivered_at", DeliveryTimeUnknown.UNRECORDED),
                requires_done_after_finish=stop_fallback)
    return results, other_passes


@dataclass(frozen=True)
class EndedPassResults:
    count: int
    notice_keys: tuple[str, ...]


def stage_restart_done_results(run: Path, row: staff.StaffRow, director: staff.StaffRow, *,
                               instance: str, started: float, ids: Collection[str]) -> tuple[str, ...]:
    """Save finished results on the pass notice route while restore holds the worker lock."""
    from scripts.herdr import pass_notices

    route = pass_notices.Route(instance, director.id, row.name)
    notices = pass_notices.read(run, instance)
    if notices is not None and notices.route.director_id != director.id:
        raise ValueError("The pass notice recipient changed")
    results, _ = worker_results(run / DETACHED_RUNS_DIR, row, since=started,
                                pane_dispatch_id=instance, include_legacy_pass=True)
    eligible: list[RunRecord] = []
    for run_id in sorted(set(ids)):
        receipt = results.get(run_id)
        if (receipt is None or receipt.run["status"] != "finished"
                or Path(receipt.run["session_dir"]).resolve() != run.resolve()
                or receipt.delivered_at in (WorkerResultDeliverySuppressed.SUCCESS_ONLY,
                                            WorkerResultDeliverySuppressed.STOP_CANCELED,
                                            WorkerResultDeliverySuppressed.ALERTED_NOT_TAKEN)):
            raise ValueError(f"Detached run {run_id}: The finished result is unavailable")
        eligible.append(receipt.run)

    prefix = "session:" if isinstance(staff.backend(row), staff.ClaudeBackend) else "codex:"
    sender = prefix + str(row.current_session)
    keys: list[str] = []
    for record in eligible:
        if record.get("delivery") == COVERED_BY_DONE:
            continue
        run_id = record["run_id"]
        key = f"detached-result:{run_id}"
        message = f"{row.name}: done; pass {instance}\n" + _worker_result_message(record, command_result(record))
        pass_notices.stage_result(run, route, key, pass_notices.Notice(message, sender, pass_notices.NoticeKind.RESULT),
                                  legacy=pass_notices.LegacyNoticeStamp("", ""))
        keys.append(key)
    return tuple(keys)


def stage_ended_pass_results(run: Path, row: staff.StaffRow, director: staff.StaffRow, *,
                             instance: str, started: float, ids: Collection[str], membership: staff.StaffSnapshot,
                             ) -> EndedPassResults:
    """Queue pending results before releasing the DONE wait. The caller holds the worker lock."""
    from scripts.herdr import pass_notices

    route = pass_notices.Route(instance, director.id, row.name)
    notices = pass_notices.read(run, instance)
    if notices is not None and notices.route.director_id != director.id:
        raise ValueError("the pass notice recipient changed")
    prefix = "session:" if isinstance(staff.backend(row), staff.ClaudeBackend) else "codex:"
    sender = prefix + str(row.current_session)
    keys: list[str] = []
    count = 0
    directory = run / DETACHED_RUNS_DIR
    for saved in _registered_runs(directory, row.id):
        if saved["run_id"] not in ids:
            continue
        path = directory / f"{saved['run_id']}.json"
        with _delivery_lock(path), _result_transport_claim(path) as claimed:
            if not claimed:
                continue
            record = _read_record(path)
            if (record["staff_id"] != row.id or record["status"] != "finished"
                    or Path(record["session_dir"]).resolve() != run.resolve()
                    or (record.get("pane_dispatch_id") != instance
                        and ("pane_dispatch_id" in record or record["started_at"] < started))):
                continue
            result = command_result(record)
            delivery = record.get("delivery", "")
            if (record.get("ended_pass_result_released") or delivery in (COVERED_BY_DONE, ENDED_PASS_RESULT_QUEUED)
                    or (record["done_message_file"] and delivery == _success_only_delivery(result))):
                continue
            received = delivery.startswith(UNCONFIRMED_WORKER_RESULT) and _unconfirmed_result_received(
                record, membership, delivery)
            if received:
                record["delivery"] = _save_delivery(path, f"already delivered: {record['run_id']}", if_current=delivery)
            if received or delivery and not _worker_result_pending(delivery):
                record["ended_pass_result_released"] = True
                _ = _write_record(path, record)
            else:
                message = _worker_result_message(record, result)
                keys.append(pass_notices.stage_ended_run_result(run, route, sender, record["run_id"], message))
                _ = _save_delivery(path, ENDED_PASS_RESULT_QUEUED)
            count += 1
    return EndedPassResults(count, tuple(keys))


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
    held_results: tuple[tuple[staff.StaffId, str], ...] = ()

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


def live_runs_for_owners(runs: Path, worker_names: frozenset[str],
                         staff_ids: frozenset[staff.StaffId]) -> list[RunRecord]:
    """Read runs whose owner matches by name or by staff ID."""
    def owns(raw: dict[str, object]) -> bool:
        return ((isinstance(name := raw.get("worker"), str) and name in worker_names)
                or (isinstance(identity := raw.get("staff_id"), str) and identity in staff_ids))

    # A name match can have a different staff ID in its file name.
    return _live_runs(runs, owns, frozenset()).require_readable()


@contextlib.contextmanager
def prepared_run_admission(run: Path) -> Generator[bool]:
    """Exclude detached starts while a prepared run's pointer is cleared."""
    runs = run / DETACHED_RUNS_DIR
    runs.mkdir(exist_ok=True)
    directory = os.open(runs, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        descriptor = os.open(".start.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                             0o666, dir_fd=directory)
        with os.fdopen(descriptor, "a") as admission:
            try:
                fcntl.flock(admission, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True
    finally:
        os.close(directory)


def run_execution_blocker(run: Path, *, admission_lock_held: bool = False) -> unit_runs.RunExecutionState:
    """Read command execution after dispatch admission ends."""
    runs = run / DETACHED_RUNS_DIR
    if admission_lock_held:
        return _detached_execution_blocker(runs)
    try:
        with (runs / ".start.lock").open("r") as admission:
            try:
                fcntl.flock(admission, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return unit_runs.RunExecutionBlocker("a detached command is starting")
            return _detached_execution_blocker(runs)
    except FileNotFoundError:
        return _detached_execution_blocker(runs)


def _detached_execution_blocker(runs: Path) -> unit_runs.RunExecutionBlocker | unit_runs.NoRunExecutionBlocker:
    for path in _run_record_paths(runs):
        raw = worker_lifecycle.read_json_object(path)
        if not raw and not path.exists():
            continue
        status = raw.get("status")
        if status not in ("running", "finished"):
            return unit_runs.RunExecutionBlocker(f"{path.name}: the detached command state is unavailable")
        pid = _integer(raw.get("pid"))
        if ((status == "running" and not _orphaned(path, raw, time.time()))
                or (raw.get("stop_pass_requested") and not _command_has_ended(raw, pid))):
            return unit_runs.RunExecutionBlocker(f"detached run {path.stem} can still be running")
    return unit_runs.NoRunExecutionBlocker.IDLE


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
                                 staff_names: Mapping[staff.StaffId, str] | None = None,
                                 include_held: bool = False) -> LiveRunEvidence:
    """Read each live record once and identify the workers affected by read errors."""
    if not folders:
        return LiveRunEvidence((), ())
    supervisors = detached_run_process.supervisor_records()
    named: dict[Path, set[Path]] = {}
    found: list[RunRecord] = []
    errors: list[LiveRunReadError] = []
    held: list[tuple[staff.StaffId, str]] = []
    slice_units: set[str] = set()
    scan_records = isinstance(supervisors, detached_run_process.ProcessTableUnavailable)
    if not isinstance(supervisors, detached_run_process.ProcessTableUnavailable):
        for path in supervisors:
            if path.parent.name == DETACHED_RUNS_DIR and path.parent.parent in folders:
                named.setdefault(path.parent.parent, set()).add(path)
    if sys.platform == "linux" and not isinstance(supervisors, detached_run_process.ProcessTableUnavailable):
        # Older launchers saved the slice identity before they wrote an index.
        directory = _user_run_slice_directory()
        try:
            mode = os.stat(directory).st_mode
            if not stat.S_ISDIR(mode):
                raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(directory))
            slice_units.update(os.listdir(directory))
        except FileNotFoundError:
            pass
        except OSError as error:
            affected = frozenset(member for identities in folders.values() for member in identities)
            errors.append(LiveRunReadError(directory, error, affected))
    for folder, identities in folders.items():
        directory = folder / DETACHED_RUNS_DIR
        try:
            paths = named.get(folder, set()) | _run_candidates(
                directory, scan_records=scan_records, slice_units=slice_units, include_held=include_held)
            evidence = _read_live_runs(
                sorted(paths), lambda raw: isinstance(identity := raw.get("staff_id"), str) and identity in identities,
                detached_run_process.supervises if isinstance(supervisors, detached_run_process.ProcessTableUnavailable)
                else lambda pid, path: pid in supervisors.get(path, ()),
                identities, staff_names=staff_names, supervised_paths=named.get(folder, set()), include_held=include_held)
        except OSError as error:
            errors.append(LiveRunReadError(directory, error, identities))
            continue
        found.extend(evidence.runs)
        errors.extend(evidence.read_errors)
        held.extend(evidence.held_results)
    return LiveRunEvidence(tuple(found), tuple(errors), tuple(held))


if TYPE_CHECKING:
    _accounts_run_evidence: Callable[..., RunEvidence] = live_run_evidence_in_folders


def _recover_indexed_stop(path: Path, raw: dict[str, object]) -> None:
    if raw.get("stop_pass_requested") is not True and path.with_suffix(PENDING_STOP_SUFFIX).exists():
        raw.update(_read_stop_fields(path.with_suffix(CONFIRMED_STOP_SUFFIX), raw.get("run_id")))


def _run_is_pending(path: Path, raw: dict[str, object], supervisor_owns: Callable[[int], bool]) -> bool:
    pid = _integer(raw.get("pid"))
    # A saved slice stays pending until its processes end, also after the record finishes.
    if _has_saved_cgroup(raw) and not _command_has_ended(raw, pid):
        return True
    if raw.get("status") != "running":
        return False
    if (_supervisor_alive(path, raw) if raw.get("shell_waiter") is True else supervisor_owns(pid)):
        return True
    _recover_indexed_stop(path, raw)
    return ((raw.get("stop_pass_requested") is True or raw.get("waiter_stop_requested") is True
             or path.with_suffix(COMMAND_ACTIVE_SUFFIX).exists()) and not _command_has_ended(raw, pid))


def recorded_command_in_use(path: Path, record: dict[str, object]) -> bool:
    """Keep the command's checkout while its waiter or saved process group lives."""
    return (_run_is_pending(path, record, lambda pid: detached_run_process.supervises(pid, path))
            or (record.get("status") == "running" and _recorded_group(record) is not None
                and not _command_has_ended(record, _integer(record.get("pid")))))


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
                    supervised_paths: Collection[Path] = (), include_held: bool = False) -> LiveRunEvidence:
    found: list[RunRecord] = []
    errors: list[LiveRunReadError] = []
    held: list[tuple[staff.StaffId, str]] = []
    for path in paths:
        identity = staff.StaffId(_record_owner(path))
        if identity and identities and identity not in identities:
            continue
        affected = frozenset({identity}) if identity else identities
        try:
            raw = worker_lifecycle.read_json_object(path)
            if not raw and not path.exists():
                if (any(path.with_suffix(suffix).exists() for suffix in _RUN_INDEX_SUFFIXES)
                        or include_held and path.with_suffix(HELD_RESULT_SUFFIX).exists()):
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
            owned = owns(raw)
            pending = (bool(legacy_owners) or owned) and _run_is_pending(path, raw, lambda pid: supervises(pid, path))
            if (include_held and owned and _is_run_record(raw) and raw["status"] == "finished"
                    and f"{raw['run_id']}.json" == path.name
                    and _lists_result_hold(delivery := raw.get("delivery", ""))):
                reason = "a draft is in the input box" if _held_draft(delivery) else "the worker is parked"
                held.append((staff.StaffId(raw["staff_id"]), f"{raw['label']} (result held: {reason})"))
            if pending:
                if legacy_owners:
                    found.extend(cast(RunRecord, cast(object, {**raw, "staff_id": member})) for member in legacy_owners)
                else:
                    found.append(cast(RunRecord, cast(object, raw)))
        except (OSError, ValueError) as error:
            errors.append(LiveRunReadError(path, error, affected))
    return LiveRunEvidence(tuple(found), tuple(errors), tuple(held))


def resume_context(runs: Path, worker: str) -> str:
    """Name live commands and saved exits for a resumed worker."""
    return "\n".join(_resume_run_context(runs, record) for record in live_runs(runs, worker))


def resume_context_for_staff(runs: Path, worker: staff.StaffId) -> tuple[str, ...]:
    """Include saved exits whose waiter can no longer finish them."""
    pending = {record["run_id"]: record for record in live_runs_for_staff(runs, frozenset({worker}))}
    for record in _registered_runs(runs, worker):
        if (record["staff_id"] == worker and (record["status"] == "running" or _result_retry_pending(record))
                and (runs / f"{record['run_id']}.exit").exists()):
            _ = pending.setdefault(record["run_id"], record)
    return tuple(_resume_run_context(runs, record) for record in pending.values())


def _resume_run_context(runs: Path, record: RunRecord) -> str:
    """Report a saved exit even when finish cannot load."""
    path = runs / f"{record['run_id']}.json"
    log = record["log"]
    command = shlex.join(["cat", "--", str(path), log])
    try:
        status = _saved_exit_status(path)
    except (OSError, ValueError) as error:
        return f"Detached run {record['run_id']} has an unreadable exit status. Log: {log}. {error}"
    if status is not None:
        if _scope_fallback_pending(record):
            return (f"Detached run {record['run_id']} is pending a launch without a scope. Log: {log}. "
                    + f"Read it with: `{command}`.")
        return f"Detached run {record['run_id']} saved exit {status}. Log: {log}. Read it with: `{command}`."
    return (f"Detached run {record['run_id']} remains live. Result: {path}; log: {log}. "
            + f"Read it with: `{command}`. Its result follows this worker after the move.")


def _start_refusal(run: Path) -> str:
    from scripts.direct import recorder_state

    path = run / unit_runs.STATE_FILE
    try:
        state = recorder_state.read_state(path)
    except FileNotFoundError:
        if path.exists(follow_symlinks=False):
            return "the recorder state is unavailable"
    except (OSError, ValueError, recorder_state.OldRecorderState) as error:
        return str(error)
    else:
        if unit_runs.terminal_run(state):
            return "the run has ended dispatch admission"
    return ""


SCOPE_REFUSAL = ("detached_runs: Start with systemd-run --scope --collect or systemd-run --user --scope --collect. "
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


def _verify_command_pin(command: list[str]) -> verify_script_pin.VerifyScriptPin | verify_script_pin.UnpinnedVerify:
    pin = verify_script_pin.from_code_root(Path(__file__).resolve().parents[2])
    if isinstance(pin, verify_script_pin.VerifyScriptPin):
        if command[:2] == ["bash", str(pin.repository / verify_script_pin.VERIFY_ENTRY)]:
            return pin
    return verify_script_pin.UnpinnedVerify.NO_PIN


def _launch_supervisor(record: Path, log: IO[bytes], cwd: str, retry_delay: float, *,
                       pin: verify_script_pin.VerifyScriptPin | None = None) -> subprocess.Popen[bytes]:
    script = Path(__file__).resolve()
    environment = _run_environment()
    _ = environment.pop(PIN_READY_FD, None)
    for key in verify_script_pin.PIN_ENV:
        _ = environment.pop(key, None)
    current = _read_record(record)
    if pin:
        environment.update(pin.environment())
    # The record names the main checkout, so a removed work tree cannot stop the finish.
    source = Path(current.get("finish_source_root") or (pin.repository if pin else script.parents[2]))
    scope = _command_scope_unit(current.get("kind", DetachedRunKind.DETECT), record.stem)
    prefix = scope_prefix(Path(current["log"]), environment, kind=DetachedRunKind(current.get("kind", "detect")))
    plain = command_to_exec(current, record, environment, [], pin=pin)
    scoped = _place_command_in_run_slice(plain)
    launch_args = [str(script.with_name("detached_wait.sh")), str(record), str(retry_delay)]
    wake = _finish_launch_arguments(source, record)
    environment["DETACHED_WAIT_SIGNAL"] = str(_finish_source_queue(source) / f"{record.stem}.signaled")
    # The waiter and the admission stub load no locale. Each gives the caller's LC_ALL back before its exec.
    environment[WAIT_LOCALE] = f"set:{environment['LC_ALL']}" if "LC_ALL" in environment else "unset"
    environment["LC_ALL"] = "C"
    # The workload waits for admission before it can exec the requested command.
    return _start_waiter(record, log, cwd, environment, launch_args, wake, prefix, plain, scoped, scope, pin)


WAIT_LOCALE = "DETACHED_WAIT_LOCALE"
WAIT_COMMAND = """printf '%s %s\\n' "$1" "$$"
IFS= read -r ready && [ "$ready" = go ] || exit 125
if [ "$1" = scope ]; then export DETACHED_RUN_SLICE=$2; fi
case $DETACHED_WAIT_LOCALE in
    unset) unset LC_ALL ;;
    set:*) LC_ALL=${DETACHED_WAIT_LOCALE#set:} ;;
esac
unset DETACHED_WAIT_LOCALE
log=$3
shift 3
exec "$@" </dev/null >>"$log"
"""


def _start_waiter(record: Path, log: IO[bytes], cwd: str, environment: dict[str, str], launch_args: list[str],
                  wake: list[str], prefix: list[str], plain: list[str], scoped: list[str],
                  scope: process_stop.ScopeUnit, pin: verify_script_pin.VerifyScriptPin | None) -> subprocess.Popen[bytes]:
    with contextlib.ExitStack() as stack:
        observed, report = os.pipe()
        release, admit = os.pipe()
        watch, done = os.pipe()
        reader = stack.enter_context(os.fdopen(observed, "rb", buffering=0))
        writer = stack.enter_context(os.fdopen(admit, "wb", buffering=0))
        with (os.fdopen(report, "wb") as report_end, os.fdopen(release, "rb") as release_end,
              os.fdopen(watch, "rb") as watch_end, os.fdopen(done, "wb") as done_end):
            stub = ["/bin/sh", "-c", WAIT_COMMAND, "detached-command"]
            direct = [*stub, "plain", "", str(record.with_suffix(".log")), *plain]
            scoped_args = ([*prefix[:prefix.index("--") + 1], *stub, "scope", scope.slice,
                            str(record.with_suffix(".log")), *scoped] if prefix else [])
            environment["DETACHED_WAIT_REPORT"] = str(report)
            environment["DETACHED_WAIT_RELEASE"] = str(release)
            environment["DETACHED_WAIT_WATCH"] = str(watch)
            environment["DETACHED_WAIT_DONE"] = str(done)
            environment["DETACHED_WAIT_COMMAND"] = shlex.join(direct)
            environment["DETACHED_SCOPED_COMMAND"] = shlex.join(scoped_args)
            environment["DETACHED_FINISH_COMMAND"] = shlex.join(wake)
            process = subprocess.Popen(launch_args, stdin=subprocess.DEVNULL,
                                       stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                                       cwd=cwd, env=environment,
                                       pass_fds=(report_end.fileno(), release_end.fileno(),
                                                 watch_end.fileno(), done_end.fileno()))
        if _admit_waiter(record, process.pid, scope, pin, reader, writer):
            return process
        if pin:
            raise PinnedSupervisorStartFailed("the waiter did not accept the Verify script copy")
        return process


def _admit_waiter(record: Path, waiter: int, scope: process_stop.ScopeUnit,
                  pin: verify_script_pin.VerifyScriptPin | None, reader: IO[bytes], writer: IO[bytes]) -> bool:
    deadline = time.monotonic() + DETACHED_RUN_START_GRACE_SECS
    # The scope can fail once before an unscoped command starts.
    for _ in range(2):
        if not select.select([reader], [], [], max(0, deadline - time.monotonic()))[0]:
            return False
        line = reader.readline(80).split()
        if len(line) != 2 or not line[1].isdigit() or line[0] not in (b"scope", b"plain"):
            return False
        command = int(line[1])
        scoped = line[0] == b"scope"
        try:
            run_slice = process_stop.command_slice(command, scope) if scoped else None
        except (OSError, ValueError) as error:
            print(f"detached_runs: command scope did not start: {error}", file=sys.stderr)
            _ = writer.write(b"retry\n")
            continue
        started = process_start.process_start(command)
        owner = process_start.process_start(waiter)
        if not isinstance(started, process_start.Started) or not isinstance(owner, process_start.Started):
            return False
        group = os.getpgid(command)
        with record_lock(record):
            current = _read_record(record)
            if current["status"] != "running" or current.get("stop_reason"):
                return False
            current.update(pid=waiter, supervisor_started=owner.start, completion_after_slice_cleanup=True,
                           command_pid=command, command_group=group, command_started=started.start)
            if run_slice is not None:
                current["command_slice"] = run_slice
                _ = atomic_file.create_text_atomic(record.with_suffix(process_stop.RUN_SLICE_RECORD_SUFFIX), "")
            if pin:
                current["waiter_pin"] = pin.environment()
            _ = atomic_file.create_text_atomic(record.with_suffix(COMMAND_ACTIVE_SUFFIX), "")
            atomic_file.write_text_atomic(record, json.dumps(current, indent=2, sort_keys=True))
            if pin:
                pin.take_detached_ownership()
        source = Path(current.get("finish_source_root") or Path(__file__).resolve().parents[2])
        _ = _wake_finisher(source, record=record, watch=True)
        _ = writer.write(b"go\n")
        return True
    return False


class PinnedSupervisorStartFailed(RuntimeError):
    """The launcher did not confirm that it owns the script copy."""


def _launch_pinned_supervisor(record: Path, log: IO[bytes], cwd: str, retry_delay: float,
                              pin: verify_script_pin.VerifyScriptPin) -> subprocess.Popen[bytes]:
    """Accept the script copy before the workload can start."""
    return _launch_supervisor(record, log, cwd, retry_delay, pin=pin)


def _launch_start_cleanup(runs: Path, reaped: OrphanReapResult, log: Path | None, source: Path) -> None:
    """Release the launcher before old results take locks or contact a pane."""
    from threading import Thread

    script = source / "scripts/agents/detached_runs.py"
    command = [str(script.parents[1] / "lib/py"), str(script), "reap", "--session-dir", str(runs.parent),
               "--start-cleanup", "prune" if log is not None else "complete"]
    try:
        if not reaped.pending_completions:
            if log is None or not any(path.stem != log.stem for path in runs.glob("*.json")):
                return
        output = log if log is not None else reaped.pending_completions[0].with_suffix(".log")
        for path in reaped.pending_completions:
            command.extend(("--completion", path.stem))
        environment = {key: value for key, value in _run_environment().items()
                       if key not in verify_script_pin.PIN_ENV and key != "VERIFY_PY_ENTRY"}
        with output.open("ab") as stream:
            cleanup = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                                       start_new_session=True, env=environment)
        Thread(target=cleanup.wait, daemon=True).start()
    except OSError as error:
        print(f"detached_runs: could not launch old run cleanup in {runs}: {error}", file=sys.stderr)


def _build_item(value: str | None, command: list[str], kind: DetachedRunKind, run: Path) -> ItemRecord | None:
    from scripts.lib.build_steps import (
        OtherCommand, StepJob, VerifyCommand, build_call_arguments, command_job, parse_command_program, verify_command,
    )

    program = parse_command_program(command)
    name, arguments = ("", ()) if isinstance(program, OtherCommand) else program
    if (value is None and kind is not DetachedRunKind.PYTHON_TESTS
            and name not in {"copies.py", "verify.sh", "unittest.py", "pytest.py", "pytest", "basedpyright"}
            and not isinstance(command_job(command), StepJob) and not build_call_arguments(command)):
        return None

    from scripts.copies import copies

    if name == "copies.py" and next(iter(arguments), "") in {"run", "gate-step", "basedpyright"}:
        options = copies.parse_copy_arguments(list(arguments))
        inner, _ = copies.supervised_command(options.command)
        if options.action == "basedpyright":
            from scripts.lib.build_steps import type_check_command

            inner = list(type_check_command(options.branch, options.production))
        value = options.item if options.item is not None else value
        item_run = None if options.owner else run
        if isinstance(verification := verify_command(inner), VerifyCommand):
            value, item_run = copies.verify_item_options(verification.arguments, value, item_run)
        source = Path(options.repo).expanduser() if options.repo else None
        revision = "HEAD" if options.action == "gate-step" else options.commit
        return copies.resolve_item(value, inner, owner=options.owner, run=item_run,
                                   merge_source=source, commit=revision, merge=options.merge or "")
    if value is None and name == "copies.py":
        return None
    if name == "verify.sh":
        value, verify_run = copies.verify_item_options(arguments, value, run)
        return copies.resolve_item(value, command, run=verify_run)
    return copies.resolve_item(value, command, run=run)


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
    _retry_failed_slice_stops()
    session_dir = str(getattr(args, "session_dir", "") or "")
    requested_name = str(getattr(args, "to", "") or "")
    environment = dict(os.environ)
    call = int(getattr(args, "session_call", 0) or 0)
    if call and not environment.get("CODEX_THREAD_ID"):
        from scripts.lib import session_call

        if not session_call.typed_by_session(call):
            return NOT_A_DETACHED_WORKER
    caller = caller_from_environment(environment)
    if isinstance(caller, ReadOnlyReviewerCaller):
        print(f"detached_runs: {caller.name} is a read-only worker. Send run work to a worker with write access.",
              file=sys.stderr)
        return 2
    target: PaneRunSeat | DirectorCaller | UnregisteredRunSeat
    if isinstance(caller, PaneCaller):
        if requested_name and requested_name != caller.name:
            print(f"detached_runs: --to {requested_name} ignored; run belongs to worker {caller.name}", file=sys.stderr)
        session_dir = caller.session_dir
        target = PaneRunSeat(caller.name, caller.staff_id)
    elif isinstance(caller, DirectorCaller) and not requested_name:
        session_dir = session_dir or str(director_run_folder(caller.staff_id))
        target = caller
    else:
        if bool(session_dir) != bool(requested_name):
            print("detached_runs: --session-dir and --to go together", file=sys.stderr)
            return 2
        if not session_dir:
            return NOT_A_DETACHED_WORKER
        target = _run_seat(session_dir, requested_name)
        if isinstance(target, UnregisteredRunSeat):
            print(f"detached_runs: {target.name}: worker is not registered; started nothing", file=sys.stderr)
            return 2
    name = target.name
    identity = target.staff_id
    session_dir = str(Path(session_dir).resolve())
    label = str(getattr(args, "label", "") or "") or " ".join(command)
    kind = cast(DetachedRunKind, args.kind)
    from scripts.build_queue.admission_records import CopyError
    try:
        item = _build_item(cast(str | None, getattr(args, "item", None)), command, kind, Path(session_dir))
    except CopyError as error:
        print(f"detached_runs: {error}", file=sys.stderr)
        return 2
    done_file = str(getattr(args, "done_message_file", "") or "")
    director_dir = str(getattr(args, "director_dir", "") or "") or session_dir
    runs = _runs_dir(session_dir).resolve()
    if not _local_run_path(runs, report=True):
        return 2
    runs.mkdir(parents=True, exist_ok=True)
    cwd = os.getcwd()
    tree_key = treekey.tree_key(cwd) or ""
    reaped = OrphanReapResult()
    cleanup_log: Path | None = None
    finish_source = _main_checkout(Path(__file__).resolve().parents[2])
    try:
        with contextlib.ExitStack() as locks:
            if isinstance(target, PaneRunSeat):
                from scripts.herdr import worker_panes

                locks.enter_context(worker_panes.worker_id_lock(target.staff_id, blocking=True))
                if isinstance(caller, PaneCaller):
                    current = caller_from_environment(environment)
                    unchanged = (isinstance(current, PaneCaller) and current.staff_id == identity
                                 and Path(current.session_dir).resolve() == Path(session_dir))
                else:
                    from scripts.production import worker_admission

                    membership = staff.local_snapshot()
                    try:
                        owner = worker_admission.parent(membership, run=Path(session_dir))
                    except worker_admission.RunOwnerUnavailable as error:
                        print(f"detached_runs: {error}; started nothing", file=sys.stderr)
                        return 2
                    member = membership.by_id(identity)
                    unchanged = member is not None and base_kind(member.kind) == "worker" and member.reports_to(owner.id)
                if not unchanged:
                    print(f"detached_runs: {name}: worker changed before admission; started nothing", file=sys.stderr)
                    return 2
            admission = locks.enter_context((runs / ".start.lock").open("a"))
            fcntl.flock(admission, fcntl.LOCK_EX)
            if refusal := _start_refusal(Path(session_dir)):
                print(f"detached_runs: {session_dir}: {refusal}", file=sys.stderr)
                return 2
            reaped = _reap_orphans_locked(runs)
            if twin := live_twin(runs, identity, command, tree_key, item=item):
                started = time.strftime("%H:%M:%S", time.localtime(twin["started_at"]))
                print(f"run {twin['run_id']} is already running for {name} on these files (started {started}, "
                      + f"log {twin['log']}); started nothing; its result arrives as your next message")
                return 0
            if legacy := _ambiguous_legacy_twin(runs, name, command, tree_key):
                print(f"detached_runs: {legacy}: a matching run has no owner staff ID; started nothing", file=sys.stderr)
                return 2
            try:
                settings = conf.read("detached_runs")
                limit = settings.whole("live_run_limit")
            except conf.Unusable as error:
                print(f"detached_runs: {error}", file=sys.stderr)
                return 2
            active = live_runs(runs, name, identity=identity)
            if len(active) >= limit:
                details = "\n".join(f"  {run['run_id']}: {run['label']}" for run in active)
                print(f"detached_runs: live-run limit {limit} reached for {name}; started nothing.\n"
                      + f"Live runs:\n{details}\n"
                      + "Wait for a run's result; it arrives as your next message. "
                      + "Or put more files in one run.", file=sys.stderr)
                return LIVE_RUN_LIMIT_REACHED
            try:
                retry_delay = settings.number("result_push_retry_seconds")
            except conf.Unusable as error:
                print(f"detached_runs: {error}", file=sys.stderr)
                return 2
            run_id = f"{time.strftime('%Y%m%dT%H%M%S')}-{os.getpid()}-{secrets.token_hex(2)}"
            if isinstance(target, PaneRunSeat):
                run_id += f"@{identity}"
            record_path = runs / f"{run_id}.json"
            log_path = runs / f"{run_id}.log"
            pin = _verify_command_pin(command)
            if isinstance(pin, verify_script_pin.VerifyScriptPin):
                finish_source = pin.repository
            record: RunRecord = {
                "run_id": run_id, "status": "running", "session_dir": session_dir, "worker": name,
                "staff_id": identity, "label": label, "command": command,
                "kind": kind.value,
                "log": str(log_path), "started_at": time.time(), "pid": 0,
                "director_dir": director_dir, "done_message_file": done_file, "tree_key": tree_key,
                "shell_waiter": True, "machine_finisher": True, "finish_source_root": str(finish_source),
            }
            if item is not None:
                record["item"] = item.payload()
            if isinstance(target, DirectorCaller):
                record["pane_dispatch_id"] = ""
            else:
                from scripts.direct import progress_history

                dispatch = progress_history.active_dispatch(identity, Path(session_dir))
                if isinstance(dispatch, progress_history.ActiveDispatch):
                    record["pane_dispatch_id"] = dispatch.instance_id
                elif isinstance(dispatch, progress_history.NoActiveDispatch):
                    record["pane_dispatch_id"] = ""
                else:
                    record["pane_dispatch_id"] = {"unavailable": dispatch.reason}
            with record_lock(record_path):
                write_text_atomic(record_path, json.dumps(record, indent=2, sort_keys=True))
            _queue_finish(record_path, finish_source)
            with log_path.open("ab") as log:
                if isinstance(pin, verify_script_pin.VerifyScriptPin):
                    try:
                        supervisor = _launch_pinned_supervisor(record_path, log, cwd, retry_delay, pin)
                    except (OSError, PinnedSupervisorStartFailed) as error:
                        record_path.unlink(missing_ok=True)
                        print(f"detached_runs: {error}; see {log_path}", file=sys.stderr)
                        return PINNED_SUPERVISOR_START_FAILED
                else:
                    try:
                        supervisor = _launch_supervisor(record_path, log, cwd, retry_delay)
                    except OSError:
                        record_path.unlink(missing_ok=True)
                        raise
            record["pid"] = supervisor.pid
            started = process_start.process_start(supervisor.pid)
            if isinstance(started, process_start.Started):
                record["supervisor_started"] = started.start
            try:
                _ = _write_record(record_path, record)
            except (OSError, SystemExit) as error:
                if not isinstance(pin, verify_script_pin.VerifyScriptPin):
                    raise
                print(f"detached_runs: the supervisor accepted Verify, but its PID could not be saved: {error}; see {log_path}",
                      file=sys.stderr)
                return PINNED_SUPERVISOR_PID_WRITE_FAILED
        print(f"run {run_id} started detached for {name} (pid {supervisor.pid}, log {log_path}); "
              + "its result arrives as your next message", flush=True)
        cleanup_log = log_path
    finally:
        _launch_start_cleanup(runs, reaped, cleanup_log, finish_source)
    return 0


def _cut_line(line: str) -> str:
    limit = conf.read("detached_runs").whole("result_line_chars")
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


def command_result(record: CommandRunRecord) -> CommandResult:
    code = record.get("exit_code")
    return CompletedCommand(code) if isinstance(code, int) else SupervisorLost()


def _exit_words(result: CommandResult) -> str:
    return f"exit {result.code}" if isinstance(result, CompletedCommand) else "no exit status"


def _success_only_delivery(result: CommandResult) -> str:
    return f"nothing delivered: {_exit_words(result)} with a done message"


def _last_log_line(log: str) -> str:
    """Read the last line with text in the run log, or '' when the log is unreadable."""
    try:
        text = Path(log).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = [line for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def result_text(record: CommandRunRecord, result: CommandResult) -> str:
    from scripts.lib import run_result

    exit_code = result.code if isinstance(result, CompletedCommand) else result
    stop_reason = record.get("stop_reason", "")
    if record.get("scope_error"):
        verdict = f"FAIL (cleanup; {_exit_words(result)})"
    elif stop_reason:
        verdict = f"STOPPED ({_exit_words(result)})"
    elif isinstance(exit_code, SupervisorLost):
        verdict = ORPHAN_VERDICT
    elif exit_code == 0 and _last_log_line(record['log']).startswith(run_result.NO_TESTS_PREFIX):
        verdict = "NO TESTS (exit 0; no test ran, not a pass)"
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
    if record.get("ended") == "supervisor gone":
        lines.append(WAITER_LOSS_NOTE)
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
    tail_heading = f"\n\nLast log lines (lines over {limits.whole('result_line_chars')} characters are cut):\n"
    tail = _tail(Path(record["log"]), RESULT_TAIL_LINES,
                 limits.whole("result_text_chars") - len(header) - len(tail_heading))
    if cancellation:
        tail = [line for line in tail if line != _cut_line(cancellation)]
    body = tail_heading + "\n".join(tail) if tail else ""
    label_budget = max(0, limits.whole("result_text_chars") - len(header) - len(body))
    lines[0] += record["label"][:label_budget]
    header = "\n".join(lines)
    return header + body


def _delivery_lock(path: Path) -> contextlib.AbstractContextManager[bool]:
    return run_file_lock(path, _delivery_lock_path(path.parent, path.stem))


class _WorkerPassDeliveryBlocked(RuntimeError):
    """Stop pane input and save the delivery status."""


def _result_received(member: staff.StaffRow, membership: staff.StaffSnapshot, marker: str) -> bool:
    from scripts.message import send

    return send.WorkerResultProbe(marker).received(member, membership)


def _unconfirmed_result_received(record: RunRecord, membership: staff.StaffSnapshot, delivery: str) -> bool:
    member = _run_owner(record, membership)
    if isinstance(member, RunOwnerUnavailable):
        if not record.get("self_stop") or membership.by_id(staff.StaffId(record["staff_id"])) is not None:
            return False
        state_path = Path(record["director_dir"] or record["session_dir"]) / unit_runs.STATE_FILE
        with contextlib.suppress(OSError, ValueError):
            director = unit_runs.run_owner(worker_lifecycle.read_json_object(state_path), membership)
            if isinstance(director, staff.StaffRow):
                member = director
        if isinstance(member, RunOwnerUnavailable):
            return False
    marker = f"Detached run: {record['run_id']}"
    with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
        if _result_received(member, membership, marker):
            return True
    if base_kind(member.kind) == "worker" and delivery.startswith(UNCONFIRMED_RESULT_PUSH):
        holder = membership.parent_of(member)
        with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
            return holder is not None and _result_received(holder, membership, marker)
    return False


@contextlib.contextmanager
def _keep_send_error(path: Path) -> Generator[None]:
    """Save the error if the send may have started."""
    try:
        yield
    except _WorkerPassDeliveryBlocked:
        raise
    except (Exception, SystemExit) as error:
        saved = _read_record(path).get("delivery", "")
        detail = " ".join(str(error).splitlines()) or type(error).__name__
        if saved.startswith(UNCONFIRMED_WORKER_RESULT):
            _ = _save_delivery(path, f"{saved}: {detail}", if_current=saved)
        raise


class WorkerResultInput(Enum):
    TYPE = "submit the result to an idle worker"
    WAIT_FOR_READINESS = "allow a wait for input readiness on an idle pane"
    TURN_ENDED = "allow a wait for a busy pane after a Stop"


class WorkerResultTarget(Enum):
    PANE = "the worker pane can receive the result"
    PARKED = "the worker must resume before delivery"
    DIRECTOR = "the phase interrupted the owning pass"


@dataclass(frozen=True)
class RequestNewDone:
    completion_id: str


class SendResultAlone(Enum):
    SEND = "send the result without a DONE instruction"


class ParkedWorkerDelivery(Enum):
    DEFER = "leave pane restore to the worker event"


class AcquireWorkerInputLock(Enum):
    ACQUIRE = "acquire the worker lock before recording input"


class HeldWorkerInputLock(Protocol):
    def owns(self, row: staff.StaffRow) -> bool: ...
    def defer_until_unlock(self, key: Hashable, action: Callable[[], None]) -> None: ...


def _delivery_lock_path(runs: Path, run_id: str) -> Path:
    return runs / f".{run_id}.delivery.lock"


def _result_transport_claim(path: Path) -> contextlib.AbstractContextManager[bool]:
    """Claim transport without blocking the worker or the delivery lock."""
    return run_file_lock(path, path.with_name(f".{path.stem}.transport.lock"), blocking=False)


@contextlib.contextmanager
def guard_worker_park(run: Path, run_ids: tuple[str, ...]) -> Generator[bool]:
    """Keep results from reaching the pane while it closes."""
    runs = run / DETACHED_RUNS_DIR
    with contextlib.ExitStack() as locks:
        guarded = False
        with cancellation.deferred_stops():
            for run_id in run_ids:
                cancellation.check()
                if not run_id or Path(run_id).name != run_id:
                    break
                path = runs / f"{run_id}.json"
                if not locks.enter_context(run_file_lock(path, _delivery_lock_path(runs, run_id), blocking=False)):
                    break
                if not locks.enter_context(_result_transport_claim(path)):
                    break
            else:
                guarded = True
        yield guarded


def confirm_worker_park(run: Path, worker: staff.StaffRow, passed: dict[str, object]) -> None:
    """Save the confirmed close for each pending run under the worker lock."""
    runs = run / DETACHED_RUNS_DIR
    for saved in _registered_runs(runs, worker.id):
        if (saved.get("worker_park_confirmed") or _result_delivery_accepted(saved.get("delivery", ""))
                or result_pass_ownership(saved, worker, run, passed) is not ResultPassOwnership.CURRENT):
            continue
        path = runs / f"{saved['run_id']}.json"
        with record_lock(path):
            record = _read_record_if_present(path)
            if (record is None or record["run_id"] != saved["run_id"] or record.get("worker_park_confirmed")
                    or "worker_result_receipt" in record or "delivered_at" in record
                    or _result_delivery_accepted(record.get("delivery", ""))
                    or result_pass_ownership(record, worker, run, passed) is not ResultPassOwnership.CURRENT):
                continue
            record["worker_park_confirmed"] = True
            write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))


def result_message(record: CommandRunRecord, result: CommandResult) -> str:
    done_file = record["done_message_file"]
    if done_file and result == CompletedCommand(0) and not record.get("stop_reason"):
        recovery = f"\n{WAITER_LOSS_NOTE}" if record.get("ended") == "supervisor gone" else ""
        try:
            text = Path(done_file).read_text(encoding="utf-8")
            return text.rstrip("\n") + recovery if recovery else text
        except OSError as error:
            return (f"Run finished: {record['label']}\nResult: PASS (exit 0)\n"
                    + f"(done message {done_file} unreadable: {error})" + recovery)
    return result_text(record, result)


def _worker_result_message(record: RunRecord, result: CommandResult) -> str:
    return f"Detached run: {record['run_id']}\n" + result_message(record, result)


def confirmed_worker_results(runs: Path, worker: staff.StaffRow, ids: Collection[str]) -> Generator[RunRecord]:
    """Read finished results with a receipt for a pane submission."""
    for run_id in ids:
        if not run_id or Path(run_id).name != run_id:
            continue
        record = worker_lifecycle.read_json_object(runs / f"{run_id}.json")
        if (_is_run_record(record) and record["run_id"] == run_id and record["staff_id"] == worker.id
                and record["status"] == "finished" and Path(record["session_dir"]).resolve() == runs.parent.resolve()
                and "worker_result_receipt" in record):
            yield record


def deliver(record: RunRecord, result: CommandResult, *, manual: bool = False) -> str:
    delivery = _deliver(record, result, manual=manual)
    return delivery.delivery if isinstance(delivery, ConfirmedPaneResult) else delivery


def _deliver(record: RunRecord, result: CommandResult, *, pane_wait: CompletionPaneWait = CompletionPaneWait.ALLOW,
             manual: bool = False,
             ) -> str | ConfirmedPaneResult:
    delivery = _prepare_result_delivery(record, result, pane_wait=pane_wait, manual=manual)
    if isinstance(delivery, PreparedResultRelay):
        if pane_wait == CompletionPaneWait.READY_NOW:
            return _save_delivery(delivery.path, RESULT_RELAY_PENDING, if_current=record.get("delivery", ""))
        return delivery.complete()
    return delivery


@dataclass(frozen=True)
class PreparedResultRelay:
    path: Path
    transport: Callable[[], str]

    def complete(self) -> str:
        with _result_transport_claim(self.path) as claimed:
            if not claimed:
                return DEFERRED_WORKER_RESULT + "a result submission is active"
            return self.transport()


def _prepare_result_delivery(record: RunRecord, result: CommandResult, *,
                             resume_parked: Callable[[], bool] | ParkedWorkerDelivery = ParkedWorkerDelivery.DEFER,
                             input_lock: HeldWorkerInputLock | AcquireWorkerInputLock = AcquireWorkerInputLock.ACQUIRE,
                             pane_wait: CompletionPaneWait = CompletionPaneWait.ALLOW,
                             manual: bool = False,
                             ) -> str | ConfirmedPaneResult | PreparedResultRelay:
    """Submit pane input under the worker lock and prepare relays for later."""
    runs = _runs_dir(record["session_dir"])
    path = runs / f"{record['run_id']}.json"
    self_stop = record.get("self_stop") is True
    exit_code = result.code if isinstance(result, CompletedCommand) else result
    done_file = "" if record.get("slice_leftovers") or record.get("scope_error") else record["done_message_file"]
    if done_file and exit_code not in (0, SUPERSEDED_STATUS, TREE_CHANGED_STATUS) and not record.get("stop_reason"):
        return _save_delivery(path, _success_only_delivery(result))
    from scripts.herdr import worker_panes
    from scripts.direct import recorder_state
    from scripts.message import send, send_budget, session_send
    from scripts.production import worker_admission
    from scripts.production.production_doc import EnrolledPaths, ProductionPathsError

    marker = f"Detached run: {record['run_id']}"
    sender_staff_id = staff.StaffId(record["staff_id"])

    def save_push(sent: send.Result, *, expected: str, interrupted: bool = False) -> str:
        detail = f"{sent.outcome}: {sent.detail}"
        if isinstance(sent, (send.UncertainRelayDelivery, send.WorkerMessageUnconfirmed)):
            detail = UNCONFIRMED_RESULT_PUSH + detail
        elif sent.outcome == "refused" or isinstance(sent, send.RefusedRelayRequest):
            detail = FAILED_RESULT_PUSH + detail
        elif sent.outcome in ("failed", "retry", "pending", "held"):
            detail = UNCONFIRMED_RESULT_PUSH + detail
        elif interrupted:
            detail = INTERRUPTED_PASS_DELIVERY + detail
        return _save_delivery(path, detail, if_current=expected)

    with contextlib.ExitStack() as after_unlock, _result_transport_claim(path) as claimed, contextlib.ExitStack() as lock:
        if not claimed:
            return DEFERRED_WORKER_RESULT + "a result submission is active"
        with _delivery_lock(path), record_lock(path):
            current_record = _read_record(path)
            saved = current_record.get("delivery", "")
            if "worker_result_receipt" in current_record and saved and not _worker_result_pending(saved):
                return f"already delivered: {record['run_id']}"
            if _held_draft(saved) and not manual:
                return saved
        unconfirmed = saved.startswith(UNCONFIRMED_WORKER_RESULT)
        failed_pane_attempt = _failed_pane_attempt(current_record)
        try:
            membership = staff.snapshot()
        except staff.StaffUnreadable as error:
            if unconfirmed or (saved and not _worker_result_pending(saved)):
                return saved
            if _needs_pane_input_retry(current_record):
                return saved
            return _save_delivery(path, _result_send_not_started(record, str(error)))
        member = _run_owner(record, membership)
        if (unconfirmed and (isinstance(member, RunOwnerUnavailable) or base_kind(member.kind) != "worker")
                and _unconfirmed_result_received(record, membership, saved)):
            return _save_delivery(path, f"already delivered: {record['run_id']}")
        if isinstance(member, RunOwnerUnavailable) and (
                not self_stop or membership.by_id(staff.StaffId(record["staff_id"])) is not None):
            if saved and not _worker_result_pending(saved):
                return saved
            failed_push = _result_push_failed(saved) and not _pane_submission_not_started(saved)
            if not self_stop and isinstance(result, CompletedCommand):
                failure = saved if failed_push else FAILED_RESULT_PUSH + member.reason
                return _save_delivery(path, failure, if_current=saved, stage_push_alert=True)
            if failed_push:
                return saved
            print(f"anomaly: {member.reason}", file=sys.stderr)
            delivery = ("finished: worker retired" if self_stop
                        else "nothing delivered: the supervisor ended before it reported an exit status")
            return _save_delivery(path, delivery, if_current=saved)
        checkpoint = UNCONFIRMED_RESULT_PUSH + "the send did not record an outcome"
        if _result_push_failed(saved):
            checkpoint += f" after {saved}"
        if isinstance(member, RunOwnerUnavailable) or base_kind(member.kind) != "worker":
            if unconfirmed or (saved and not _worker_result_pending(saved)):
                return saved
            if isinstance(member, RunOwnerUnavailable):
                try:
                    member = worker_admission.parent(membership, run=Path(record["director_dir"] or record["session_dir"]))
                except (worker_admission.RunOwnerUnavailable, staff.StaffUnreadable) as error:
                    if isinstance(error, staff.StaffUnreadable) or record.get("ended") == "supervisor gone":
                        return _save_delivery(path, FAILED_RESULT_PUSH + f"director unavailable: {error}")
                    return _save_delivery(path, DEFERRED_WORKER_RESULT + f"director unavailable: {error}")
            options = send.parse(session_send.send_arguments(
                "--to", str(member.id), "--from", "detached-runs", "--timeout", str(send_budget.seconds()),
                "--text", _worker_result_message(record, result), urgent=False,
            ))
            def relay_to_director() -> str:
                with _delivery_lock(path):
                    current = _save_delivery(path, checkpoint, if_current=saved)
                    if current != checkpoint:
                        return current
                with _keep_send_error(path), staff.supplied_snapshot(membership), send.relay_from_staff(sender_staff_id):
                    sent = send.send(options)
                return save_push(sent, expected=checkpoint)

            return PreparedResultRelay(path, relay_to_director)
        if saved and not _worker_result_pending(saved):
            return saved
        worker = member

        manual_park: worker_panes.WorkerLockHold | None = None
        holder = membership.parent_of(worker)
        if manual and holder is not None and (saved == PARKED_WORKER_RESULT or _held_park(saved)):
            taken = lock.enter_context(worker_panes.worker_lock(holder.id, staff.WorkerName.parse(worker.name)))
            if not isinstance(taken, worker_panes.WorkerLockHold) or not taken.owns(worker):
                return WORKER_INPUT_LOCK_HELD
            manual_park = taken
        elif isinstance(input_lock, AcquireWorkerInputLock):
            try:
                _ = lock.enter_context(worker_panes.worker_id_lock(worker.id))
            except BlockingIOError:
                _ = _save_delivery(path, WORKER_INPUT_LOCK_HELD, if_current="")
                return WORKER_INPUT_LOCK_HELD
        elif not input_lock.owns(worker):
            return WORKER_INPUT_LOCK_HELD

        def read_pass(selected: staff.StaffRow, selected_membership: staff.StaffSnapshot
                      ) -> tuple[ResultPassOwnership, dict[str, object]]:
            if record.get("pane_dispatch_id") == "":
                return ResultPassOwnership.OUTSIDE_PASS, {}
            try:
                run = worker_panes.worker_run(selected, record=selected_membership)
                passed = worker_panes.worker_pass(selected, run, record=selected_membership)
                ownership = result_pass_ownership(record, selected, run, passed)
            except (OSError, ValueError, recorder_state.OldRecorderState) as error:
                raise _WorkerPassDeliveryBlocked(
                    DEFERRED_WORKER_RESULT + f"worker pass is unavailable: {error}") from error
            return ownership, passed

        def require_owned_pass(ownership: ResultPassOwnership) -> None:
            if ownership is ResultPassOwnership.OTHER_PASS:
                raise _WorkerPassDeliveryBlocked(OTHER_PASS_DELIVERY)
            if ownership is ResultPassOwnership.UNKNOWN:
                raise _WorkerPassDeliveryBlocked(DEFERRED_WORKER_RESULT + ownership.value)

        def check_done_coverage(selected: staff.StaffRow, passed: dict[str, object], *,
                                allow_unreadable_transcript: bool = False) -> ResultDoneCoverage:
            read_coverage = cast(Callable[[staff.StaffRow, dict[str, object], RunRecord],
                ResultDoneCoverage | ResultTranscriptUnknown],
                import_module("scripts.production.worker").result_done_coverage)
            try:
                coverage = read_coverage(selected, passed, record)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                if allow_unreadable_transcript:
                    return ResultDoneCoverage.NO_MATCHING_DONE
                raise _WorkerPassDeliveryBlocked(WORKER_READINESS_PENDING) from error
            if isinstance(coverage, ResultTranscriptUnknown):
                if allow_unreadable_transcript:
                    return ResultDoneCoverage.NO_MATCHING_DONE
                raise _WorkerPassDeliveryBlocked(
                    DEFERRED_WORKER_RESULT + f"worker transcript is unavailable: {coverage.reason}")
            if coverage == ResultDoneCoverage.COVERED:
                raise _WorkerPassDeliveryBlocked(COVERED_BY_DONE)
            return coverage

        def check_pass(selected: staff.StaffRow, ownership: ResultPassOwnership,
                       passed: dict[str, object],
                       stage: ResultSubmissionPass | ResultWithoutPass | UnknownResultStage,
                       ) -> tuple[WorkerResultTarget, RequestNewDone | SendResultAlone]:
            from scripts.direct import progress_history

            if ownership is ResultPassOwnership.OUTSIDE_PASS:
                return WorkerResultTarget.PANE, SendResultAlone.SEND
            coverage = check_done_coverage(selected, passed)
            if isinstance(stage, UnknownResultStage):
                raise _WorkerPassDeliveryBlocked(DEFERRED_WORKER_RESULT + stage.value)
            if (_cancels_pass(record) and record.get("pane_dispatch_id") == passed.get("instance_id")
                    and passed.get("status") == "interrupted"):
                return WorkerResultTarget.DIRECTOR, SendResultAlone.SEND
            parked = progress_history.parked_worker_pass(passed)
            target = WorkerResultTarget.PARKED if parked else WorkerResultTarget.PANE
            if (coverage is ResultDoneCoverage.NEEDS_DELIVERY and isinstance(stage, ResultSubmissionPass)
                    and passed.get("status") in ("active", "refused")):
                return target, RequestNewDone(stage.completion)
            return target, SendResultAlone.SEND

        park_acceptance = ParkedAssignmentAcceptance.UNRECORDED
        pane_checkpoint_saved = False
        expected_delivery = saved

        def save_outcome(status: str) -> str:
            if (_held_draft(saved) and not pane_checkpoint_saved
                    and status.startswith(DEFERRED_WORKER_RESULT) and status != DRAFT_WORKER_RESULT):
                return saved
            return _save_delivery(path, status, if_current=expected_delivery)

        def validate_transport(*, pane_input: bool = False) -> dict[str, object]:
            try:
                current_membership = staff.local_snapshot()
            except staff.StaffUnreadable as error:
                raise _WorkerPassDeliveryBlocked(DEFERRED_WORKER_RESULT + str(error)) from error
            current = current_membership.by_id(worker.id)
            if (current is None or base_kind(current.kind) != "worker" or current.current_session != worker.current_session
                    or current.parent != worker.parent or current.name != worker.name):
                raise _WorkerPassDeliveryBlocked(DEFERRED_WORKER_RESULT + "the worker session changed")
            holder = membership.parent_of(worker)
            current_holder = current_membership.parent_of(current)
            if holder is None or current_holder is None or current_holder.current_session != holder.current_session:
                raise _WorkerPassDeliveryBlocked(DEFERRED_WORKER_RESULT + "the worker holder changed")
            current_ownership, current_pass = read_pass(current, current_membership)
            if current_ownership is not ownership or current_pass.get("instance_id") != passed.get("instance_id"):
                raise _WorkerPassDeliveryBlocked(DEFERRED_WORKER_RESULT + "the worker pass changed")
            if current_ownership is ResultPassOwnership.OUTSIDE_PASS:
                return current_pass
            current_stage = result_submission_pass(current_pass)
            if current_stage != assignment:
                raise _WorkerPassDeliveryBlocked(DEFERRED_WORKER_RESULT + "the worker stage changed")
            if pass_target is None:
                _ = check_done_coverage(current, current_pass, allow_unreadable_transcript=True)
                return current_pass
            current_target, current_instruction = check_pass(current, current_ownership, current_pass, current_stage)
            if (current_target is WorkerResultTarget.PARKED and manual_park is None
                    and isinstance(resume_parked, ParkedWorkerDelivery)):
                raise _WorkerPassDeliveryBlocked(PARKED_WORKER_RESULT)
            if (current_target is WorkerResultTarget.DIRECTOR) != (pass_target is WorkerResultTarget.DIRECTOR):
                raise _WorkerPassDeliveryBlocked(DEFERRED_WORKER_RESULT + "the result destination changed")
            if pane_input and current_instruction != reply_instruction:
                raise _WorkerPassDeliveryBlocked(DEFERRED_WORKER_RESULT + "the worker DONE requirement changed")
            return current_pass

        def before_input() -> None:
            nonlocal park_acceptance, pane_checkpoint_saved, expected_delivery
            from scripts.direct import progress_history

            current_pass = validate_transport(pane_input=True)
            parked_launch = progress_history.parked_worker_launch(current_pass)
            if (isinstance(assignment, ResultSubmissionPass)
                    and current_pass.get("worker_id") == worker.id
                    and isinstance(parked_launch, progress_history.ParkedWorkerLaunch)
                    and parked_launch.thread == worker.current_session):
                park_acceptance = ParkedAssignmentAcceptance.VERIFIED
            current = save_outcome(WORKER_INPUT_CHECKPOINT)
            if current != WORKER_INPUT_CHECKPOINT:
                raise _WorkerPassDeliveryBlocked(current)
            expected_delivery = current
            pane_checkpoint_saved = True

        def at_boundary(submitted_at: float,
                        transcript: send.WorkerResultTranscript | send.UnverifiedWorkerResultTranscript) -> None:
            if isinstance(transcript, send.UnverifiedWorkerResultTranscript):
                return
            with record_lock(path):
                current_record = _read_record(path)
                if current_record.get("delivery") != WORKER_INPUT_CHECKPOINT:
                    return
                current_record["worker_result_attempt"] = {
                    "session": worker.current_session, "submitted_at": submitted_at,
                    "transcript_path": str(transcript.path), "transcript_identity": transcript.identity,
                }
                write_text_atomic(path, json.dumps(current_record, indent=2, sort_keys=True))

        request = send.WorkerResultSubmission(worker_only=self_stop or pane_wait == CompletionPaneWait.READY_NOW,
                                              before_input=before_input, at_boundary=at_boundary)
        try:
            ownership, passed = read_pass(worker, membership)
            require_owned_pass(ownership)
            assignment = (result_submission_pass(passed) if ownership is ResultPassOwnership.CURRENT
                          else ResultWithoutPass.OUTSIDE)
            review_refusal = ""
            holder = membership.parent_of(worker)
            if not unconfirmed and holder is not None and base_kind(holder.kind) == "showrunner":
                try:
                    if isinstance(worker_panes.enrolled_worker_owner(holder), EnrolledPaths):
                        require_review_delivery = cast(Callable[[staff.StaffRow, staff.StaffRow, Path,
                            dict[str, object]], None], import_module("scripts.production.worker")._require_review_delivery)
                        require_review_delivery(holder, worker, runs.parent, passed)
                except (OSError, ValueError, ProductionPathsError) as error:
                    review_refusal = str(error) or type(error).__name__
            if unconfirmed:
                if _unconfirmed_result_received(record, membership, saved):
                    return save_outcome(f"already delivered: {record['run_id']}")
            else:
                try:
                    if _result_received(worker, membership, marker):
                        return save_outcome(f"already delivered: {record['run_id']}")
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    if not review_refusal:
                        if failed_pane_attempt:
                            return WORKER_READINESS_PENDING
                        target, _ = check_pass(worker, ownership, passed, assignment)
                        if (target is WorkerResultTarget.PARKED and manual_park is None
                                and isinstance(resume_parked, ParkedWorkerDelivery)):
                            raise _WorkerPassDeliveryBlocked(PARKED_WORKER_RESULT) from error
                        if self_stop:
                            return save_outcome(DEFERRED_WORKER_RESULT + f"worker transcript is unavailable: {error}")
                        return save_outcome(WORKER_READINESS_PENDING)
            if review_refusal:
                if ownership is ResultPassOwnership.CURRENT:
                    _ = check_done_coverage(worker, passed, allow_unreadable_transcript=True)
                pass_target = None
                target, reply_instruction = WorkerResultTarget.DIRECTOR, SendResultAlone.SEND
                reason = review_refusal
                request = replace(request, worker_only=False)
            else:
                pass_target, reply_instruction = check_pass(worker, ownership, passed, assignment)
                if unconfirmed:
                    return saved
                target = pass_target
                reason = target.value if target is WorkerResultTarget.DIRECTOR else ""
            if target is WorkerResultTarget.PARKED:
                if manual_park is not None:
                    restore = cast(Callable[[staff.StaffRow, staff.StaffId, worker_panes.WorkerLockHold], bool],
                                   import_module("scripts.production.worker").restore_parked_worker)
                    restored = restore(worker, manual_park.parent, manual_park)
                elif isinstance(resume_parked, ParkedWorkerDelivery):
                    raise _WorkerPassDeliveryBlocked(PARKED_WORKER_RESULT)
                else:
                    restored = resume_parked()
                latest = _read_record(path).get("delivery", "")
                if latest != expected_delivery:
                    return latest
                if not restored:
                    return save_outcome(PARKED_RESULT_HELD)
                membership = staff.local_snapshot()
                resumed = membership.by_id(worker.id)
                if resumed is None:
                    return save_outcome(PARKED_RESULT_HELD)
                worker = resumed
                request = replace(request, worker_only=True)
            text = _worker_result_message(record, result)
            pane_text = ""
            if isinstance(reply_instruction, RequestNewDone):
                separator = "" if text.endswith("\n") else "\n"
                pane_text = (f"{text}{separator}End your final reply with this line alone: "
                             f"DONE {reply_instruction.completion_id}")
        except _WorkerPassDeliveryBlocked as blocked:
            status = str(blocked)
            if unconfirmed:
                # DONE can settle the pass. Keep the uncertain delivery for the alert.
                return COVERED_BY_DONE if status == COVERED_BY_DONE else saved
            if failed_pane_attempt and status.startswith(DEFERRED_WORKER_RESULT):
                return status
            return save_outcome(status)

        def relay_to_holder(relay: send.WorkerResultHolderRelay) -> str:
            try:
                with worker_panes.worker_id_lock(worker.id):
                    try:
                        _ = validate_transport()
                    except _WorkerPassDeliveryBlocked as blocked:
                        return save_outcome(str(blocked))
                    current = save_outcome(checkpoint)
            except BlockingIOError:
                _ = _save_delivery(path, WORKER_INPUT_LOCK_HELD, if_current="")
                return WORKER_INPUT_LOCK_HELD
            if current != checkpoint:
                return current
            with _keep_send_error(path), send.relay_from_staff(sender_staff_id):
                delivery = relay.send_to_holder(relay.detail, text)
            return save_push(delivery, expected=checkpoint, interrupted=pass_target is WorkerResultTarget.DIRECTOR)

        try:
            if failed_pane_attempt and pass_target is not None:
                follow_up = _check_pane_attempt(path, current_record, membership)
                if _read_record(path).get("push_alert_delivery"):
                    if not isinstance(input_lock, AcquireWorkerInputLock):
                        _resume_result_after_unlock(input_lock, path)
                    elif pane_wait == CompletionPaneWait.ALLOW:
                        _ = after_unlock.callback(_send_staged_push_alert, path, check_receipt=True)
                if follow_up is PaneAttemptFollowUp.RECEIPT_FOUND:
                    return f"already delivered: {record['run_id']}"
                if follow_up is PaneAttemptFollowUp.BUSY:
                    return BUSY_WORKER_RESULT
                if follow_up is PaneAttemptFollowUp.CHECK_AGAIN:
                    return WORKER_READINESS_PENDING
            with _keep_send_error(path), send.relay_from_staff(sender_staff_id):
                delivery = send.deliver_worker_text(worker, membership, text, sender="detached-runs",
                    timeout=send_budget.seconds(), reason=reason, receipt=request, review_text=pane_text)
                if isinstance(delivery, send.WorkerResultHolderRelay):
                    if pane_checkpoint_saved:
                        return save_outcome(UNCONFIRMED_WORKER_RESULT + delivery.detail)
                    if isinstance(delivery, send.BlockedWorkerResult) and not _cancels_pass(record):
                        _ = validate_transport()
                        deferred = save_outcome(DEFERRED_WORKER_RESULT + delivery.detail)
                        notice = delivery
                        if isinstance(input_lock, AcquireWorkerInputLock):
                            _ = after_unlock.callback(_send_blocked_worker_notice, path, notice)
                        else:
                            _resume_result_after_unlock(input_lock, path)
                        return deferred
                    relay = delivery
                    return PreparedResultRelay(path, lambda: relay_to_holder(relay))
        except _WorkerPassDeliveryBlocked as blocked:
            status = str(blocked)
            if failed_pane_attempt and not pane_checkpoint_saved and status.startswith(DEFERRED_WORKER_RESULT):
                return status
            return save_outcome(status)
        if isinstance(delivery, send.WorkerInputDraft):
            deferred = save_outcome(DRAFT_WORKER_RESULT)
            if deferred == DRAFT_WORKER_RESULT and not _held_draft(saved):
                notice = partial(_send_draft_notice, current_record, worker)
                if isinstance(input_lock, AcquireWorkerInputLock):
                    _ = after_unlock.callback(notice)
                else:
                    input_lock.defer_until_unlock((path, "draft notice"), notice)
            return deferred
        if isinstance(delivery, send.WorkerInputBoxNotReady):
            deferred = save_outcome(DEFERRED_WORKER_RESULT + delivery.detail)
            if _input_box_notice_due(path):
                if isinstance(input_lock, AcquireWorkerInputLock):
                    _ = after_unlock.callback(_send_input_box_notice, path)
                else:
                    input_lock.defer_until_unlock((path, "input box notice"), partial(_send_input_box_notice, path))
            return deferred
        if isinstance(delivery, send.WorkerResultNotReady):
            return save_outcome(WORKER_READINESS_PENDING)
        if isinstance(delivery, send.WorkerResultNotSubmitted):
            return save_outcome(FAILED_WORKER_SUBMISSION + delivery.detail)
        if isinstance(delivery, send.WorkerResultSubmitted):
            if isinstance(assignment, UnknownResultStage):
                return save_outcome(UNCONFIRMED_WORKER_RESULT + assignment.value)
            receipt = WorkerResultReceipt(record["run_id"], Path(record["session_dir"]).resolve(),
                                          delivery.worker, delivery.session, delivery.pane, delivery.terminal,
                                          assignment, delivery.cursor, delivery.input_digest, park_acceptance)
            submission = ConfirmedPaneResult(ownership, receipt, delivery.detail)
            current = _save_delivery(path, submission.delivery, if_current=expected_delivery,
                                     worker_result_receipt=receipt)
            if (current == submission.delivery and manual_park is not None and target is WorkerResultTarget.PARKED
                    and isinstance(assignment, ResultSubmissionPass)):
                clear = cast(Callable[[staff.StaffRow, worker_panes.ParkWaitingPass], bool],
                             import_module("scripts.production.worker").clear_result_park)
                if not clear(worker, worker_panes.ParkWaitingPass(runs.parent, assignment.instance, assignment.completion)):
                    print(f"detached_runs: {record['run_id']}: the worker pass changed before park clearance", file=sys.stderr)
            return submission if current == submission.delivery else current
        if pane_checkpoint_saved or isinstance(delivery, send.WorkerResultUnconfirmed):
            return save_outcome(UNCONFIRMED_WORKER_RESULT + delivery.detail)
        if delivery.outcome == "retry":
            return save_outcome(DEFERRED_WORKER_RESULT + delivery.detail)
        return save_push(delivery, expected=expected_delivery, interrupted=pass_target is WorkerResultTarget.DIRECTOR)


def _send_blocked_worker_notice(path: Path, delivery: send.BlockedWorkerResult) -> None:
    """Send one pending notice without holding the worker or delivery lock."""
    from scripts.message import send

    with run_file_lock(path, path.with_name(f".{path.stem}.blocked-notice.lock"), blocking=False) as claimed:
        if not claimed:
            return
        record = _read_record(path)
        if record.get("blocked_notice_accepted") or record.get("delivery") != DEFERRED_WORKER_RESULT + delivery.detail:
            return
        label = send.one_line(record["label"], limit=80)
        with send.relay_from_staff(staff.StaffId(record["staff_id"])):
            sent = delivery.send_to_holder(f"needs input. The result for {label} waits.", str(path))
        if not isinstance(sent, send.RefusedRelayRequest) and sent.outcome in ("sent", "queued", "skipped", "kept"):
            with record_lock(path):
                record = _read_record(path)
                record["blocked_notice_accepted"] = True
                _ = _write_record_locked(path, record)
        else:
            print(f"detached_runs: {record['run_id']}: blocked worker notice {sent.outcome}: {sent.detail}", file=sys.stderr)

INPUT_BOX_WAIT = DEFERRED_WORKER_RESULT + "the Codex input box "


def _send_draft_notice(record: RunRecord, worker: staff.StaffRow) -> None:
    """Report the draft hold to the worker's director."""
    text = (f"Detached run {record['run_id']} waits for worker {worker.name} because a draft is in the input box.\n"
            f"Run: {record['label']}")
    _ = _send_director_notice(record, f"detached-draft:{record['run_id']}", text, worker=worker.id)


def _input_box_notice_due(path: Path) -> bool:
    """Count input box waits up to the result retry limit; the director notice is due at the limit."""
    limit = conf.read("detached_runs").whole("result_push_retries")
    record = _read_record(path)
    if record.get("input_box_waits", 0) < limit:
        with record_lock(path):
            record = _read_record(path)
            record["input_box_waits"] = min(record.get("input_box_waits", 0) + 1, limit)
            record = _write_record_locked(path, record)
    return record.get("input_box_waits", 0) >= limit and not record.get("input_box_notice_accepted")


def _send_input_box_notice(path: Path) -> None:
    """Tell the director once that the result waits for the Codex input box, with the reason and the screen."""
    record = _read_record(path)
    delivery = record.get("delivery", "")
    if record.get("input_box_notice_accepted") or not delivery.startswith(INPUT_BOX_WAIT):
        return
    text = (f"Detached run {record['run_id']}. The worker takes no input, so the result waits.\n"
            f"Run: {record['label']}\n"
            f"Worker: {record['worker']}\n"
            f"Result: {_exit_words(command_result(record))}\n"
            f"Reason: {delivery.removeprefix(DEFERRED_WORKER_RESULT)}")
    if _send_director_notice(record, f"detached-input-box:{record['run_id']}", text):
        with record_lock(path):
            record = _read_record(path)
            record["input_box_notice_accepted"] = True
            _ = _write_record_locked(path, record)


def report_failed_turns(run: Path, worker: staff.StaffRow, instance: str) -> None:
    """Tell the director about each result of the pass whose turn ended with an error.

    Call it after the worker lock is released: a turn end or worker end reads it in the usual order (List 2840).
    """
    if not instance:
        return
    runs = run / DETACHED_RUNS_DIR
    errors = _TurnErrors()
    try:
        with cancellation.deferred_stops():
            for record in _registered_runs(runs, worker.id):
                cancellation.check()
                if record.get("pane_dispatch_id") == instance:
                    _report_failed_turn(runs / f"{record['run_id']}.json", record, worker, errors)
    except conf.Unusable:
        raise
    except Exception as error:
        detail = " ".join(str(error).splitlines())
        print(f"anomaly: {worker.name}: failed turn notice: {detail}", file=sys.stderr)


def _send_turn_failed_notice(path: Path, record: RunRecord) -> None:
    """Tell the director once that the turn which took the result ended with an error."""
    try:
        worker = staff.local_snapshot().by_id(staff.StaffId(record["staff_id"]))
    except staff.StaffUnreadable:
        return
    if worker is not None:
        _report_failed_turn(path, record, worker, _TurnErrors())


def _report_failed_turn(path: Path, record: RunRecord, worker: staff.StaffRow, errors: _TurnErrors) -> None:
    if record.get("turn_failed_notice_accepted"):
        return
    if error := _delivered_result_turn_error(record, worker, errors):
        _send_turn_failed(path, record, error)


def _send_turn_failed(path: Path, record: RunRecord, error: str) -> None:
    from scripts.message import send

    # The error text can carry a long body, so the notice keeps one cut line.
    text = (f"Detached run {record['run_id']}. The worker took the result, and its turn ended with an error. "
            "No DONE follows.\n"
            f"Run: {record['label']}\n"
            f"Worker: {record['worker']}\n"
            f"Result: {_exit_words(command_result(record))}\n"
            f"Error: {send.one_line(error)}")
    if _send_director_notice(record, f"detached-turn-failed:{record['run_id']}", text):
        with record_lock(path):
            current = _read_record(path)
            current["turn_failed_notice_accepted"] = True
            _ = _write_record_locked(path, current)


def _send_director_notice(record: RunRecord, key: str, text: str, *, worker: staff.StaffId | None = None) -> bool:
    """Send one keyed notice to the run director; report a failure as an anomaly."""
    from scripts.message import send, send_budget, session_send

    try:
        membership = staff.snapshot()
        if worker is None:
            director = _result_director(record, membership)
        else:
            director = membership.owner_of(worker) or RunOwnerUnavailable(f"{worker}: worker director is unavailable")
        if not isinstance(director, staff.StaffRow):
            raise ValueError(director.reason)
        with staff.supplied_snapshot(membership), send.relay_from_staff(staff.StaffId(record["staff_id"])):
            options = send.parse(session_send.send_arguments(
                "--to", str(director.id), "--from", "detached-runs", "--key", key, "--once-per-key",
                "--timeout", str(send_budget.seconds()), "--text", text, urgent=False,
            ))
            sent = send.send(options)
    except conf.Unusable:
        raise
    except (Exception, SystemExit) as error:
        print(f"anomaly: {record['run_id']}: could not send the director notice {key}: {error}", file=sys.stderr)
        return False
    if sent.outcome in ("sent", "queued", "kept", "skipped"):
        return True
    print(f"anomaly: {record['run_id']}: director notice {key} {sent.outcome}: {sent.detail}", file=sys.stderr)
    return False


class KeepWorkerResultReceipt(Enum):
    EXISTING = "retain the saved receipt"


def _save_delivery(path: Path, delivery: str, *, if_current: str | None = None, stage_push_alert: bool = False,
                   worker_result_receipt: WorkerResultReceipt | KeepWorkerResultReceipt = KeepWorkerResultReceipt.EXISTING,
                   ) -> str:
    with record_lock(path):
        record = _read_record(path)
        current = record.get("delivery", "")
        if if_current is not None and if_current != current:
            return current
        if delivery == WORKER_INPUT_CHECKPOINT:
            _ = record.pop("worker_result_attempt", None)
            _ = record.pop("pane_submit_failure_counted", None)
        if _result_delivery_accepted(delivery):
            _ = record.pop("push_alert_delivery", None)
        record["delivery"] = delivery
        if stage_push_alert and _has_unreported_push_failure(record) and not record.get("push_alert_delivery"):
            record["push_alert_delivery"] = delivery
        if _held_worker_result(delivery) or _needs_pane_input_retry(record) or _awaits_pane_receipt(record):
            record["completion_pending"] = True
        if isinstance(worker_result_receipt, WorkerResultReceipt):
            record["worker_result_receipt"] = worker_result_receipt.to_json()
        if (delivery not in (COVERED_BY_DONE, OTHER_PASS_DELIVERY)
                and not _worker_result_pending(delivery) and "delivered_at" not in record):
            record["delivered_at"] = time.time()
        index = path.with_suffix(HELD_RESULT_SUFFIX)
        held = _lists_result_hold(delivery)
        if held:
            index.touch(exist_ok=True)
        write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))
        if not held:
            index.unlink(missing_ok=True)
        released = not _worker_result_pending(delivery) and _waiting_job(path).exists()
        if released:
            _waiting_job(path).unlink(missing_ok=True)
    if released and path != _SUPERVISED_RECORD.get():
        _ = _wake_finisher(record=path)
    return delivery


class WorkerResultReplay(Enum):
    NONE = "no result needs submission"
    RETRY = "result delivery is unresolved"
    DUPLICATE = "the transcript prevented duplicate input"
    WAIT_FOR_INPUT = "wait for the pane to accept input before retrying"


@dataclass(frozen=True)
class ConfirmedPaneResult:
    """The record contains a receipt for this pane submission."""

    ownership: ResultPassOwnership
    receipt: WorkerResultReceipt
    destination: str

    @property
    def delivery(self) -> str:
        return f"sent: {self.destination}"


def _finish_order(record: RunRecord) -> tuple[str, str]:
    return record.get("finished_at", ""), record["run_id"]


def submit_finished_worker_result(run: Path, worker: staff.StaffRow, *,
                                  worker_input: WorkerResultInput,
                                  resume_parked: Callable[[], bool] | ParkedWorkerDelivery = ParkedWorkerDelivery.DEFER,
                                  input_lock: HeldWorkerInputLock | AcquireWorkerInputLock = AcquireWorkerInputLock.ACQUIRE,
                                  pane_wait: CompletionPaneWait = CompletionPaneWait.ALLOW,
                                  ) -> WorkerResultReplay | ConfirmedPaneResult:
    """Submit one waiting result. The next turn can receive the next result."""
    from scripts.herdr import worker_panes

    if not isinstance(input_lock, AcquireWorkerInputLock) and not input_lock.owns(worker):
        return WorkerResultReplay.RETRY
    passed = worker_panes.worker_pass(worker, run)
    runs = run / DETACHED_RUNS_DIR
    for record in sorted(_registered_runs(runs, worker.id), key=_finish_order):
        if (record["status"] != "finished" or record["staff_id"] != worker.id
                or Path(record["session_dir"]).resolve() != run.resolve()
                or not _worker_result_pending(record.get("delivery", ""))):
            continue
        ownership = result_pass_ownership(record, worker, run, passed)
        saved = record.get("delivery", "")
        if _held_draft(saved):
            continue
        path = runs / f"{record['run_id']}.json"
        if _unconfirmed_pass_result(record) or (ownership is ResultPassOwnership.OTHER_PASS
                and _result_push_failed(saved) and not _pane_submission_not_started(saved)):
            if pane_wait == CompletionPaneWait.ALLOW and not isinstance(input_lock, AcquireWorkerInputLock):
                _resume_result_after_unlock(input_lock, path)
            continue
        try:
            delivery = _prepare_result_delivery(record, command_result(record), resume_parked=resume_parked,
                                                input_lock=input_lock, pane_wait=pane_wait)
            if isinstance(delivery, PreparedResultRelay):
                if not isinstance(input_lock, AcquireWorkerInputLock):
                    _ = _save_delivery(path, RESULT_RELAY_PENDING, if_current=saved)
                    _resume_result_after_unlock(input_lock, path)
                    return WorkerResultReplay.RETRY
                delivery = delivery.complete()
        except (Exception, SystemExit, KeyboardInterrupt):
            _handle_late_delivery_failure(input_lock, path)
            raise
        if ownership is ResultPassOwnership.OTHER_PASS:
            continue
        if isinstance(delivery, ConfirmedPaneResult):
            return delivery
        replay = _worker_delivery_replay(delivery, worker_input, resume_parked)
        if _result_push_failed(delivery) and not _pane_submission_not_started(delivery):
            _handle_late_delivery_failure(input_lock, path)
        if replay is not WorkerResultReplay.NONE:
            return replay
    return WorkerResultReplay.NONE


def _worker_delivery_replay(delivery: str, worker_input: WorkerResultInput,
                            resume_parked: Callable[[], bool] | ParkedWorkerDelivery,
                            ) -> WorkerResultReplay:
    if (delivery == BUSY_WORKER_RESULT and worker_input is WorkerResultInput.TURN_ENDED
            or delivery == WORKER_READINESS_PENDING and worker_input is not WorkerResultInput.TYPE):
        return WorkerResultReplay.WAIT_FOR_INPUT
    if _worker_result_pending(delivery):
        return WorkerResultReplay.RETRY
    if delivery.startswith("already delivered: ") and not isinstance(resume_parked, ParkedWorkerDelivery):
        return WorkerResultReplay.DUPLICATE
    return WorkerResultReplay.NONE


def _handle_late_delivery_failure(input_lock: HeldWorkerInputLock | AcquireWorkerInputLock, path: Path) -> None:
    """Keep the failed delivery with a retry owner."""
    if path == _SUPERVISED_RECORD.get() or _delivery_job(path).is_symlink():
        return
    record = _read_record(path)
    if not _result_retry_pending(record) or _supervisor_alive(path, record):
        return
    if _needs_push_retry(record):
        _stage_push_alert(path)
    if isinstance(input_lock, AcquireWorkerInputLock):
        _send_staged_push_alert(path, check_receipt=True)
        _resume_orphan_result(path)
    else:
        _resume_result_after_unlock(input_lock, path)


def _alert_failed_push(path: Path, *, check_receipt: bool = False) -> None:
    _stage_push_alert(path)
    _send_staged_push_alert(path, check_receipt=check_receipt)


def _resume_result_after_unlock(input_lock: HeldWorkerInputLock, path: Path) -> None:
    input_lock.defer_until_unlock((path, "resume result"), lambda: _resume_orphan_result(path))


def _needs_external_result_delivery(record: RunRecord) -> bool:
    delivery = record.get("delivery")
    return (delivery == RESULT_RELAY_PENDING
            or delivery == WORKER_BLOCKED_RESULT and not record.get("blocked_notice_accepted"))


def _result_retry_pending(record: RunRecord) -> bool:
    if _held_worker_result(record.get("delivery", "")):
        return False
    if (record.get("push_alert_delivery") or _needs_push_retry(record) or _awaits_pane_receipt(record)
            or _needs_stopped_result_completion(record)):
        return True
    return _needs_pane_input_retry(record) and not (_failed_pane_attempt(record) and record.get("push_alert_attempted"))


def _missing_result_attempt(record: RunRecord) -> PaneResultAttempt | None:
    """Only a missing result with a saved submission can use the timed retry."""
    if (record.get("delivery") != UNCONFIRMED_WORKER_RESULT + "the worker transcript has no result receipt"
            or record.get("self_stop") or record.get("stop_reason") or record.get("push_alert_attempted")
            or "worker_result_receipt" in record):
        return None
    attempt = record.get("worker_result_attempt")
    submitted: object = attempt.get("submitted_at") if attempt else None
    if isinstance(submitted, (int, float)) and not isinstance(submitted, bool) and 0 < submitted < math.inf:
        return attempt
    return None


def _waits_for_worker(record: RunRecord) -> bool:
    """Leave readiness checks to worker events. Keep a timer for missing result input."""
    if record.get("push_alert_delivery") or _needs_stopped_result_completion(record) or _missing_result_attempt(record):
        return False
    delivery = record.get("delivery", "")
    return (_awaits_pane_receipt(record) or delivery == LEGACY_WORKER_READINESS_FAILURE
            or delivery.startswith(DEFERRED_WORKER_RESULT)
            or bool(record.get("push_alert_attempted")) and _result_push_failed(delivery))


def _waiter_result_retry_pending(record: RunRecord) -> bool:
    if record.get("push_alert_failed_sends") == "exhausted":
        return False
    if record.get("delivery") == WORKER_BLOCKED_RESULT and record.get("blocked_notice_accepted"):
        return False
    return _result_retry_pending(record)


def resume_pending_worker_results(run: Path, identity: staff.StaffId) -> None:
    """Start a retry for each pending result after the worker lock is released."""
    runs = run / DETACHED_RUNS_DIR
    if not _local_run_path(runs):
        return
    pending = [record for record in _registered_runs(runs, identity)
               if record["staff_id"] == identity and (_result_retry_pending(record) or _can_resume_after_alert(record))]
    if len(pending) > 1:
        # Publish the oldest job first, even if the finisher already owns the folder.
        pending.sort(key=_finish_order)
        queued: list[Path] = []
        for record in pending:
            path = runs / f"{record['run_id']}.json"
            if path != _SUPERVISED_RECORD.get() and not _supervisor_alive(path, record):
                _ = _wake_delivery(path)
                queued.append(path)
        if queued:
            _ = _wake_finisher(record=queued[0])
    elif pending:
        record = pending[0]
        path = runs / f"{record['run_id']}.json"
        if _can_resume_after_alert(record):
            _resume_orphan_result(path, after_alert=True)
        else:
            _resume_orphan_result(path)


def _can_resume_after_alert(record: RunRecord) -> bool:
    return bool(record.get("push_alert_attempted") and record.get("delivery", "").startswith(
        (FAILED_WORKER_SUBMISSION, FAILED_RESULT_PUSH)))


def _resume_orphan_result(path: Path, *, replay_completion: bool = False, after_alert: bool = False) -> None:
    """Start a detached retry if the supervisor has ended."""
    if path == _SUPERVISED_RECORD.get() or not _local_run_path(path):
        return
    record = _read_record_if_present(path)
    if (record is None or record["status"] != "finished"
            or not (replay_completion or _result_retry_pending(record) or after_alert and _can_resume_after_alert(record))
            or _supervisor_alive(path, record)):
        return
    if _held_worker_result(record.get("delivery", "")) and not (replay_completion and _needs_completion(record)):
        return
    if _wake_delivery(path, queued_only=True):
        _ = _wake_finisher(record=path)
        return
    from threading import Thread

    script = Path(__file__).resolve()
    command = [str(script.parents[1] / "lib/py"), str(script), "deliver-deferred", str(path)]
    if replay_completion:
        command.append("--complete")
    if after_alert:
        command.append("--after-alert")
    try:
        with Path(record["log"]).open("ab") as log:
            retry = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                     start_new_session=True)
        Thread(target=retry.wait, daemon=True).start()
    except OSError as error:
        print(f"detached_runs: {path.stem}: could not start result delivery: {error}", file=sys.stderr)


def _stage_push_alert(path: Path, *, expected: str | None = None) -> None:
    with _delivery_lock(path), record_lock(path):
        current = _read_record(path)
        if (current["status"] == "finished" and (expected is None or current.get("delivery") == expected)
                and _has_unreported_push_failure(current) and not current.get("push_alert_delivery")):
            current["push_alert_delivery"] = current.get("delivery", "")
            write_text_atomic(path, json.dumps(current, indent=2, sort_keys=True))


def _send_staged_push_alert(path: Path, *, check_receipt: bool = False) -> None:
    record = _read_record_if_present(path)
    if record is None or not record.get("push_alert_delivery"):
        return
    failed_sends = record.get("push_alert_failed_sends", 0)
    if failed_sends:
        time.sleep(conf.read("detached_runs").number("result_push_retry_seconds"))
    with _result_transport_claim(path) as claimed:
        if not claimed:
            return
        record = _read_record_if_present(path)
        if record is not None and record.get("push_alert_delivery"):
            delivery = record.get("delivery", "")
            if _result_delivery_accepted(delivery):
                _ = _save_delivery(path, delivery, if_current=delivery)
            elif record.get("push_alert_failed_sends", 0) == failed_sends:
                _send_failed_push_alert(path, record, check_receipt=check_receipt)


def _result_director(record: RunRecord, membership: staff.StaffSnapshot
                     ) -> staff.StaffRow | RunOwnerUnavailable | ResultDirectorUnconfirmed:
    """Read the director route used for a failed worker result."""
    state_path = Path(record["director_dir"] or record["session_dir"]) / unit_runs.STATE_FILE
    lookup_error = ""
    try:
        fields = worker_lifecycle.read_json_object(state_path)
    except worker_lifecycle.WorkerStateUnreadable as error:
        fields = {}
        lookup_error = str(error)
    owner = unit_runs.recorded_run_owner(fields, membership)
    if isinstance(owner, unit_runs.RunOwnerRetired):
        return RunOwnerUnavailable(f"run owner {owner.owner}: unit staff row is unavailable")
    director = owner if isinstance(owner, staff.StaffRow) else membership.owner_of(record["staff_id"])
    if director is None or base_kind(director.kind) not in ("unit", "showrunner"):
        if lookup_error:
            return ResultDirectorUnconfirmed(lookup_error)
        return RunOwnerUnavailable(f"{state_path}: no director staff row")
    return director


def _send_failed_push_alert(path: Path, record: RunRecord, *, check_receipt: bool) -> None:
    """Send the staged alert without the worker or delivery lock."""
    from scripts.herdr import worker_panes
    from scripts.message import send, send_budget, session_send
    from scripts.production import worker_admission

    delivery = record.get("push_alert_delivery", "")
    state = ("Result delivery is unconfirmed. The result may have arrived."
             if delivery.startswith(UNCONFIRMED_WORKER_RESULT) else "Result delivery failed.")
    text = (f"Detached run {record['run_id']}. {state}\n"
            f"Run: {record['label']}\n"
            f"Worker: {record['worker']}\n"
            f"Result: {_exit_words(command_result(record))}\n"
            f"Delivery: {delivery}")
    if record.get("ended") == "supervisor gone":
        text += f"\n{WAITER_LOSS_NOTE}"
    checked_receipt = False
    try:
        membership = staff.snapshot()
        current_delivery = record.get("delivery", "")
        if check_receipt and current_delivery.startswith(UNCONFIRMED_WORKER_RESULT):
            member = _run_owner(record, membership)
            with contextlib.ExitStack() as lock:
                if isinstance(member, staff.StaffRow) and base_kind(member.kind) == "worker":
                    try:
                        _ = lock.enter_context(worker_panes.worker_id_lock(member.id))
                    except BlockingIOError:
                        return
                checked_receipt = _unconfirmed_result_received(record, membership, current_delivery)
                if checked_receipt:
                    _ = _save_delivery(path, f"already delivered: {record['run_id']}", if_current=current_delivery)
        if not checked_receipt:
            try:
                director = _result_director(record, membership)
            except staff.StaffUnreadable as error:
                raise worker_admission.RunOwnerUnavailable(str(error)) from error
            if not isinstance(director, staff.StaffRow):
                raise worker_admission.RunOwnerUnavailable(director.reason)
            with staff.supplied_snapshot(membership), send.relay_from_staff(staff.StaffId(record["staff_id"])):
                options = send.parse(session_send.send_arguments(
                    "--to", str(director.id), "--from", "detached-runs",
                    "--key", f"detached-result-alert:{record['run_id']}", "--once-per-key",
                    "--timeout", str(send_budget.seconds()), "--text", text, urgent=False,
                ))
                alert = send.send(options)
            if alert.outcome not in ("sent", "queued", "kept", "skipped"):
                raise RuntimeError(f"{alert.outcome}: {alert.detail}")
    except conf.Unusable:
        raise
    except (Exception, SystemExit) as error:
        _report_push_alert_failure(path, error)
        return
    with record_lock(path):
        record = _read_record(path)
        _ = record.pop("push_alert_delivery", None)
        if not checked_receipt:
            record["push_alert_attempted"] = True
        write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))


def _report_push_alert_failure(path: Path, error: Exception | SystemExit) -> None:
    from scripts.production import worker_admission

    detail = " ".join(str(error).splitlines())
    staff_absent = isinstance(error, staff.StaffAbsent)
    if staff_absent:
        cause = "staff record missing"
    elif isinstance(error, worker_admission.RunOwnerUnavailable):
        cause = "director missing"
    elif isinstance(error, staff.StaffUnreadable):
        cause = "staff snapshot unreadable"
    else:
        cause = f"{type(error).__name__}: {detail}"
    with record_lock(path):
        record = _read_record(path)
        if not record.get("push_alert_delivery"):
            return
        reported = record.get("push_alert_reported_causes", [])
        first_report = cause not in reported and not (
            cause == "director missing" and record.get("push_alert_missing_director_reported"))
        if first_report:
            record["push_alert_reported_causes"] = [*reported, cause]
        exhausted = False
        if staff_absent:
            _ = record.pop("push_alert_delivery", None)
            record["push_alert_attempted"] = True
        else:
            limit = conf.read("detached_runs").whole("result_push_retries")
            failed_sends = record.get("push_alert_failed_sends", 0)
            assert isinstance(failed_sends, int)
            failed_sends += 1
            exhausted = failed_sends >= limit
            record["push_alert_failed_sends"] = "exhausted" if exhausted else failed_sends
            if exhausted:
                _ = record.pop("push_alert_delivery", None)
        write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))
    if first_report:
        print(f"anomaly: {record['run_id']}: could not alert the director: {detail}", file=sys.stderr, flush=True)
    if exhausted:
        source = Path(saved_source) if (saved_source := record.get("finish_source_root")) else _main_checkout(
            Path(__file__).resolve().parents[2])
        command = shlex.join([str(source / "scripts/lib/py"), str(source / "scripts/agents/detached_runs.py"),
                              "deliver", str(path.resolve())])
        print(f"detached_runs: {record['run_id']}: director alert retry limit reached. Run {command}",
              file=sys.stderr, flush=True)


class PaneAttemptFollowUp(Enum):
    CHECK_AGAIN = "check the saved attempt again"
    BUSY = "wait for the worker to become idle"
    RECEIPT_FOUND = "the transcript contains the result receipt"
    RETRY_INPUT = "the previous attempt did not send input"
    WORKER_GONE = "the worker can no longer accept the result"


def _check_pane_attempt(path: Path, record: RunRecord, membership: staff.StaffSnapshot) -> PaneAttemptFollowUp:
    """Spend the budget only after an idle worker has no receipt."""
    from scripts.herdr import herdr, worker_panes

    may_have_sent_input = _awaits_pane_receipt(record)
    next_attempt = PaneAttemptFollowUp.CHECK_AGAIN if may_have_sent_input else PaneAttemptFollowUp.RETRY_INPUT
    member = _run_owner(record, membership)
    receipt_readable = True
    if isinstance(member, staff.StaffRow):
        try:
            if _result_received(member, membership, f"Detached run: {record['run_id']}"):
                confirmed = f"already delivered: {record['run_id']}"
                if _save_delivery(path, confirmed, if_current=record.get("delivery", "")) == confirmed:
                    return PaneAttemptFollowUp.RECEIPT_FOUND
                return PaneAttemptFollowUp.CHECK_AGAIN
        except conf.Unusable:
            raise
        except (OSError, ValueError, subprocess.SubprocessError):
            receipt_readable = False
    if isinstance(member, RunOwnerUnavailable) or base_kind(member.kind) != "worker" or _result_pass_changed(record):
        state = worker_panes.WorkerNotObserved.CURRENT
        worker_gone = True
    else:
        holder = membership.parent_of(member)
        if holder is None:
            return PaneAttemptFollowUp.CHECK_AGAIN
        selection = worker_panes.SelectedWorkerRows(frozenset({member.id}))
        states = worker_panes.observe_parents([holder], membership, selection=selection)[holder.id]
        state = next(iter(states), worker_panes.WorkerNotObserved.CURRENT)
        worker_gone = isinstance(state, (worker_panes.StoppedWorker, worker_panes.ClosedWorker))

    if worker_gone:
        if may_have_sent_input:
            _stage_push_alert(path, expected=record.get("delivery", ""))
            return PaneAttemptFollowUp.WORKER_GONE
        return next_attempt
    if not receipt_readable or not isinstance(state, worker_panes.OpenWorker):
        return PaneAttemptFollowUp.CHECK_AGAIN
    if state.status == herdr.AgentStatus.WORKING:
        return PaneAttemptFollowUp.BUSY
    if state.status == herdr.AgentStatus.BLOCKED:
        return next_attempt
    if not state.status.idle:
        return PaneAttemptFollowUp.CHECK_AGAIN
    limits = conf.read("detached_runs")
    limit = limits.whole("result_push_retries")
    if (may_have_sent_input and isinstance(member, staff.StaffRow) and record.get("push_retries", 0) < limit
            and (attempt := _missing_result_attempt(record))):
        from scripts.lib import file_lock
        from scripts.production import worker_admission

        backend = membership.backends.get(member.id)
        if (isinstance(backend, staff.CodexBackend) and member.current_session == attempt.get("session")
                and time.time() - attempt["submitted_at"] >= limits.number("result_push_retry_seconds")):
            source = worker_admission.transcript_source(member, backend).resolve(strict=True)
            if str(source) == attempt.get("transcript_path") and file_lock.device_key(source) == attempt.get("transcript_identity"):
                # The next attempt checks the transcript and the current pass again before it sends input.
                retry = FAILED_WORKER_SUBMISSION + "the idle worker did not record the result"
                if _save_delivery(path, retry, if_current=record.get("delivery", "")) == retry:
                    return PaneAttemptFollowUp.RETRY_INPUT
                return PaneAttemptFollowUp.CHECK_AGAIN
    with _delivery_lock(path), record_lock(path):
        current = _read_record(path)
        if current.get("delivery") != record.get("delivery"):
            return PaneAttemptFollowUp.CHECK_AGAIN
        if current.get("push_alert_attempted") or current.get("pane_submit_failure_counted"):
            return next_attempt
        if current.get("push_retries", 0) < limit:
            current["push_retries"] = current.get("push_retries", 0) + 1
            if not may_have_sent_input:
                current["pane_submit_failure_counted"] = True
            write_text_atomic(path, json.dumps(current, indent=2, sort_keys=True))
            return next_attempt
    _stage_push_alert(path, expected=record.get("delivery", ""))
    return next_attempt


class SupervisedResultPruned(Enum):
    REMOVED = "the run record was pruned"


class RetryResultDelivery(Enum):
    AGAIN = "retry after a delay"
    NOW = "start the next alert attempt"


def _relay_only_retry(record: RunRecord) -> bool:
    return not (_needs_pane_input_retry(record) or _awaits_pane_receipt(record)
                or _needs_stopped_result_completion(record))


def _alert_due(record: RunRecord, limit: int) -> bool:
    return _relay_only_retry(record) and bool(
        record.get("push_alert_delivery") or record.get("push_retries", 0) >= limit)


def _count_failed_push(path: Path, delivery: str, *, checking_receipt: bool = False) -> None:
    if not (delivery.startswith(FAILED_RESULT_PUSH) or checking_receipt and delivery.startswith(UNCONFIRMED_RESULT_PUSH)):
        return
    with record_lock(path):
        current = _read_record(path)
        if current.get("delivery") == delivery and not current.get("push_alert_delivery") and _needs_push_retry(current):
            current["push_retries"] = current.get("push_retries", 0) + 1
            write_text_atomic(path, json.dumps(current, indent=2, sort_keys=True))


def _retry_result_delivery_once(path: Path) -> RunRecord | SupervisedResultPruned | RetryResultDelivery:
    """Attempt one result retry after the completion lock is released."""
    limit = conf.read("detached_runs").whole("result_push_retries")
    record = _read_record_if_present(path)
    if record is None:
        return SupervisedResultPruned.REMOVED
    if not _waiter_result_retry_pending(record):
        return record
    alert_due = _alert_due(record, limit)
    try:
        if alert_due:
            _alert_failed_push(path, check_receipt=bool(record.get("push_alert_delivery")))
        elif _awaits_pane_receipt(record):
            from scripts.herdr import worker_panes

            with _result_transport_claim(path) as claimed:
                if not claimed:
                    return RetryResultDelivery.AGAIN
                try:
                    with worker_panes.worker_id_lock(staff.StaffId(record["staff_id"])):
                        follow_up = _check_pane_attempt(path, record, staff.snapshot())
                except BlockingIOError:
                    return RetryResultDelivery.AGAIN
            if follow_up is PaneAttemptFollowUp.RETRY_INPUT:
                _ = deliver(_read_record(path), command_result(record))
            _send_staged_push_alert(path, check_receipt=True)
            if follow_up is PaneAttemptFollowUp.WORKER_GONE:
                current = _read_record(path)
                if not current.get("push_alert_delivery"):
                    return current
        elif _needs_stopped_result_completion(record):
            _ = _finish_record(path, record)
            _send_staged_push_alert(path, check_receipt=True)
        else:
            delivery = deliver(record, command_result(record))
            if delivery == PARKED_WORKER_RESULT:
                _ = _finish_record(path, record)
            if _failed_pane_attempt(record) and delivery.startswith(DEFERRED_WORKER_RESULT):
                return _read_record(path)
            _count_failed_push(path, delivery, checking_receipt=record.get("delivery", "").startswith(UNCONFIRMED_RESULT_PUSH))
            _send_staged_push_alert(path, check_receipt=True)
        current = _read_record_if_present(path)
        if current is None:
            return SupervisedResultPruned.REMOVED
        if not _waiter_result_retry_pending(current):
            return current
        if _alert_due(current, limit) and (not alert_due or current.get("push_alert_failed_sends")):
            return RetryResultDelivery.NOW
        return RetryResultDelivery.AGAIN
    except conf.Unusable:
        raise
    except (Exception, SystemExit) as error:
        detail = " ".join(str(error).splitlines())
        print(f"detached_runs: {path.stem}: result retry failed: {detail}", file=sys.stderr)
        return RetryResultDelivery.AGAIN


def _end_automatic_retry(path: Path, current: RunRecord) -> bool:
    """Leave a worker wait or a failed submission at its limit for the next event."""
    if _waits_for_worker(current):
        return True
    if not _failed_pane_attempt(current):
        return False
    if current.get("push_retries", 0) < conf.read("detached_runs").whole("result_push_retries"):
        return False
    _alert_failed_push(path, check_receipt=True)
    return not _read_record(path).get("push_alert_delivery")


def _retry_result_delivery(path: Path) -> RunRecord | SupervisedResultPruned:
    """Make one attempt and give any delayed retry to the folder finisher."""
    result = _retry_result_delivery_once(path)
    if not isinstance(result, RetryResultDelivery):
        return result
    current = _read_record_if_present(path)
    if current is None:
        return SupervisedResultPruned.REMOVED
    if not _end_automatic_retry(path, current):
        _queue_delivery(path)
        _ = _wake_finisher(record=path)
    return current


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
    saved = record.get("delivery", "")
    manual = not bool(getattr(args, "automatic", False)) and _lists_result_hold(saved)
    if (_cancels_pass(record) and not _result_push_failed(saved)
            and (not manual or _stop_canceled_before_receipt(record))):
        return int(_finish_record(record_path, record) == CompletionReplay.RETRY)
    result = command_result(record)
    delivery = deliver(record, result, manual=True) if manual else deliver(record, result)
    if _result_push_failed(delivery):
        print(f"detached_runs: {record['run_id']}: {delivery}", file=sys.stderr)
        return 1
    if _cancels_pass(record):
        return int(_finish_record(record_path, record) == CompletionReplay.RETRY)
    if not _worker_result_pending(delivery):
        _ = _save_delivery(record_path, delivery, if_current="")
    current = _read_record_if_present(record_path)
    return int(current is not None and not current.get("delivery"))


def command_deliver_deferred(args: argparse.Namespace) -> int:
    """Continue delivery after the supervisor has ended."""
    path = Path(str(getattr(args, "record", "")))
    with run_file_lock(path, path.with_name(f".{path.stem}.retry.lock"), blocking=False) as claimed:
        if not claimed:
            if path.exists():
                _ = _wake_delivery(path)
                _ = _wake_finisher(record=path)
            return 0
        record = _read_record_if_present(path)
        if record is None or record["status"] != "finished" or _supervisor_alive(path, record):
            return 0
        if getattr(args, "after_alert", False):
            if _can_resume_after_alert(record):
                _ = deliver(record, command_result(record))
            return 0
        _continue_orphan_result(path, replay_completion=bool(getattr(args, "complete", False)))
    return 0


def _continue_orphan_result(path: Path, *, replay_completion: bool) -> None:
    try:
        record = _read_record_if_present(path)
        if record is None:
            return
        if replay_completion and _needs_completion(record):
            _ = _finish_record(path, record)
            record = _read_record_if_present(path)
            if record is None:
                return
        if _held_worker_result(record.get("delivery", "")):
            return
        if _needs_external_result_delivery(record):
            _ = deliver(record, command_result(record))
            outcome = _read_record(path)
            if _waits_for_worker(outcome):
                return
            if _waiter_result_retry_pending(outcome):
                _queue_delivery(path)
                _ = _wake_finisher(record=path)
                return
        _send_staged_push_alert(path, check_receipt=True)
        current = _read_record_if_present(path)
        # The director owns the result after accepting the alert for a failed prompt.
        if current is None or (_failed_pane_attempt(current) and current.get("push_alert_attempted")):
            return
    except conf.Unusable:
        raise
    except (Exception, SystemExit) as error:
        detail = " ".join(str(error).splitlines())
        print(f"detached_runs: {path.stem}: deferred result delivery failed: {detail}", file=sys.stderr)
    saved = _retry_result_delivery(path)
    if replay_completion and saved is not SupervisedResultPruned.REMOVED:
        delivery = saved.get("delivery", "")
        if delivery and not _worker_result_pending(delivery) and _needs_completion(saved):
            _ = _finish_record(path, saved)


def deliver_in_fresh_process(record_path: Path) -> int:
    """Import delivery code after the recorded command ends."""
    script = Path(__file__).resolve()
    launcher = str(script.parents[1] / "lib/py")
    try:
        completed = subprocess.run(
            [launcher, str(script), "deliver", "--automatic", str(record_path)],
            stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace", check=False,
        )
    except OSError as error:
        if cast(object, error.filename) == launcher:
            record = _read_record(record_path)
            if not _cancels_pass(record):
                _ = _save_delivery(record_path, _result_send_not_started(record, str(error)), if_current="")
        print(f"detached_runs: delivery process did not start: {error}", file=sys.stderr)
        return 1
    if completed.stderr:
        _ = sys.stderr.write(completed.stderr)
        if completed.returncode and completed.returncode != os.EX_CONFIG:
            record = _read_record(record_path)
            detail = completed.stderr.strip().splitlines()
            if detail and not _cancels_pass(record):
                _ = _save_delivery(record_path, _result_send_not_started(record, detail[-1]), if_current="")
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
    if not process_stop.user_scope_available(environment):
        return []
    scope = _command_scope_unit(kind, log.stem)
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--expand-environment=no",
            *process_stop.scope_slice_args(scope.slice, environment={}), f"--unit={scope.unit}",
            "--", sys.executable, "-IS", "-c", SCOPE_SCRIPT, str(Path(__file__).resolve().parents[2]),
            scope.slice, scope.unit]


def command_accept_pin(_args: argparse.Namespace) -> int:
    """Accept the Verify pin before start releases the attached owner."""
    ready_fd = int(os.environ[PIN_READY_FD])
    pin = verify_script_pin.from_code_root(Path(__file__).resolve().parents[2])
    with os.fdopen(ready_fd, "wb", buffering=0) as ready, defer_cleanup_signals():
        if not isinstance(pin, verify_script_pin.VerifyScriptPin):
            raise ValueError("The waiter has no Verify script copy")
        pin.take_detached_ownership()
        _ = ready.write(b"1")
    return 0


def command_launch(args: argparse.Namespace) -> int:
    """Publish the command session and exec the command in that session."""
    path = Path(cast(str, args.record))
    unscoped = cast(bool, args.unscoped)
    waiter = os.getppid()
    os.setsid()
    with (path.parent / ".start.lock").open("a") as admission:
        fcntl.flock(admission, fcntl.LOCK_EX)
        with record_lock(path):
            record = _read_record(path)
            if record["status"] != "running" or record["pid"] not in (0, waiter) or record.get("stop_reason"):
                return 125
            started = process_start.process_start(os.getpid())
            owner = process_start.process_start(waiter)
            if (os.getppid() != waiter or not isinstance(started, process_start.Started)
                    or not isinstance(owner, process_start.Started)
                    or record.get("supervisor_started", owner.start) != owner.start):
                print("detached_runs: the command or waiter identity is unavailable", file=sys.stderr)
                return 125
            try:
                kind = DetachedRunKind(record.get("kind", DetachedRunKind.DETECT))
            except ValueError:
                kind = DetachedRunKind.DETECT
            environment = dict(os.environ)
            prefix = [] if unscoped else scope_prefix(Path(record["log"]), environment, kind=kind)
            _ = record.pop("copies_source_released", None)
            _ = record.pop("scope_attempted", None)
            if prefix:
                record["scope_attempted"] = True
            record.update(pid=waiter, supervisor_started=owner.start, completion_after_slice_cleanup=True,
                          command_pid=os.getpid(), command_group=os.getpgrp(), command_started=started.start)
            _ = atomic_file.create_text_atomic(path.with_suffix(COMMAND_ACTIVE_SUFFIX), "")
            write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))

    command = command_to_exec(record, path, environment, prefix)
    for number in (*CANCELLATION_SIGNALS, signal.SIGPIPE):
        _ = signal.signal(number, signal.SIG_DFL)
    try:
        os.execvpe(command[0], command, environment)
    except OSError as error:
        print(f"detached_runs: command did not start: {error}", file=sys.stderr)
        return 127


def command_escalate_stop(args: argparse.Namespace) -> int:
    """Send KILL to the saved command group if it survives TERM."""
    path = Path(cast(str, args.record))
    child = cast(int, args.child)
    try:
        record = _read_record_if_present(path)
        if record is None or record.get("command_pid") != child:
            return 0
        group = _recorded_group(record)
        if group is None or group.group != child or not _group_is_live(child):
            return 0
        identity = _saved_process(child, group.started)
        if isinstance(identity, SavedProcessIdReused):
            return 0
        if isinstance(identity, process_start.Unreadable):
            raise ValueError(identity.reason)
        process_group.send_process_group(child, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except (OSError, ValueError) as error:
        print(f"detached_runs: {path.stem}: stop escalation needs another attempt: {error}", file=sys.stderr)
        return os.EX_TEMPFAIL
    return 0


def command_to_exec(record: RunRecord, path: Path, environment: dict[str, str], prefix: list[str], *,
                    pin: verify_script_pin.VerifyScriptPin | None = None) -> list[str]:
    """Prepare the command and its environment before exec."""
    from scripts.lib.python_startup.sitecustomize import startup_pythonpath

    command = record["command"]
    if pin is None:
        existing = verify_script_pin.from_code_root(Path(__file__).resolve().parents[2])
        if isinstance(existing, verify_script_pin.VerifyScriptPin) and (existing.folder / ".detached").is_file():
            pin = existing
    if pin is not None:
        if command[:2] != ["bash", str(pin.repository / verify_script_pin.VERIFY_ENTRY)]:
            raise ValueError("The detached command does not match its Verify script copy")
        command = [command[0], str(pin.folder / verify_script_pin.VERIFY_ENTRY), *command[2:]]
    if prefix:
        command = prefix + _place_command_in_run_slice(command)
    _ = environment.pop(process_stop.DETACHED_SLICE_ENV, None)
    environment["PYTHONPATH"] = startup_pythonpath(environment.get("PYTHONPATH", ""))
    environment.update({
        "UNIT_DETACHED_RUN": "1",
        "UNIT_RUN_DIR": record["session_dir"],
        "UNIT_TEAM_ROLE": record["worker"].rsplit("-", 1)[-1],
        "UNIT_DETACHED_RECORD": str(path.resolve()),
        "BUILDLOG_OWNER_STAFF_ID": record["staff_id"],
    })
    if "item" in record:
        from scripts.copies.copies import item_environment

        environment.update(item_environment(_recorded_item(record["item"])))
    return command


def _saved_exit_status(path: Path) -> int | None:
    try:
        text = path.with_suffix(".exit").read_text().strip()
    except FileNotFoundError:
        return None
    if not text.isascii() or not text.isdecimal() or len(text) > 3 or int(text) > 255:
        raise ValueError(f"{path.stem}: invalid command exit status")
    return int(text)


def _checkpoint_command_exit(path: Path, exit_code: int) -> RunRecord:
    """Save the exit status and any cleanup that must finish before delivery."""
    with record_lock(path):
        record = _read_record(path)
        if record["status"] == "finished" or "finished_at" in record:
            return record
        updated = record.copy()
        updated["exit_code"] = exit_code
        if _has_saved_cgroup(record):
            updated["slice_cleanup_pending"] = True
            _ = updated.pop("finished_at", None)
        if updated != record:
            write_text_atomic(path, json.dumps(updated, indent=2, sort_keys=True))
        return updated


def _save_finish_time(path: Path) -> RunRecord:
    """Save the finish time after cleanup and before delivery, so that a later DONE covers the run."""
    with record_lock(path):
        record = _read_record(path)
        if (record["status"] != "running" or "finished_at" in record
                or record.get("scope_error") or record.get("slice_cleanup_pending")):
            return record
        record["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))
        return record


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


def _finish_stopped_group(record: RunRecord) -> bool:
    """Give a stopped group time to end after its leader exits."""
    if not record.get("stop_reason") or not record.get("command_group") or _stopped_group_has_ended(record):
        return True
    grace, kill_grace = _scope_stop_graces()
    deadline = time.monotonic() + grace + kill_grace
    with cancellation.deferred_stops():
        while not _stopped_group_has_ended(record):
            cancellation.check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            cancellation.interruptible(partial(time.sleep, min(0.25, remaining)))
    return True


def _finish_without_owner(path: Path, record: RunRecord) -> bool:
    """Keep the result when the owner and its stop relay no longer exist."""
    try:
        membership = staff.snapshot()
        if (isinstance(_run_owner(record, membership), staff.StaffRow)
                or not isinstance(_result_director(record, membership), RunOwnerUnavailable)):
            return False
    except staff.StaffUnreadable:
        return False
    with record_lock(path):
        current = _read_record(path)
        current.update(status="finished", completion_pending=False)
        delivery = current.get("delivery", "")
        ownerless = not delivery or _worker_result_pending(delivery)
        if ownerless:
            current["delivery"] = "nothing delivered: the run has no staff row"
        _ = _write_record_locked(path, current, finalize_ownerless_delivery=ownerless)
    return True


def _scope_fallback_pending(record: RunRecord) -> bool:
    return bool(record.get("scope_attempted") and not _has_saved_cgroup(record) and not record.get("stop_reason"))


def _finish_command(path: Path, *, first: bool, signaled: bool) -> int:
    """Finish the saved command or request one more attempt from the waiter."""
    with record_lock(path):
        record = _read_record_if_present(path)
        if record is None:
            return 0
        record = _recover_staged_pane_stop(path, record)
        if signaled and not record.get("waiter_stop_requested"):
            _ = record.setdefault("stop_reason", "the waiter received a signal")
            record["waiter_stop_requested"] = True
            write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))
        if first and _scope_fallback_pending(record):
            # Do not record the failed scope as the command's exit.
            path.with_suffix(".exit").unlink(missing_ok=True)
            _ = record.pop("scope_attempted", None)
            write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))
            return FINISH_WITHOUT_SCOPE
    if record["status"] == "running":
        exit_code = _saved_exit_status(path)
        if exit_code is None:
            print(f"detached_runs: {path.stem}: the command has no saved exit status", file=sys.stderr)
            return 1
        record = _checkpoint_command_exit(path, exit_code)
        if run_slice := record.get("command_slice"):
            try:
                _finish_command_slice(path, run_slice)
            except (OSError, ValueError) as error:
                print(f"detached_runs: {record['run_id']}: slice cleanup failed: {error}", file=sys.stderr)
                return FINISH_RETRY
        elif not _finish_stopped_group(record):
            return FINISH_RETRY
        _ = _save_finish_time(path)
    with record_lock(path):
        record = _read_record(path)
        if record["status"] == "running" and _has_saved_cgroup(record) and not _command_has_ended(record, record["pid"]):
            return FINISH_RETRY
        if record["status"] == "finished" and _held_worker_result(record.get("delivery", "")) and not _needs_completion(record):
            return 0
        # Keep the delivery job before removing the saved exit. Either file can restart recovery.
        _queue_delivery(path)
        if record["status"] == "running":
            record.update(status="finished", completion_pending=True)
        _ = _write_record_locked(path, record)
    return 0


def _attempt_finished_delivery(path: Path, record: RunRecord) -> int:
    """Attempt delivery or completion for a run with a saved end."""
    delivery = record.get("delivery", "")
    initial = not delivery
    if (record.get("shell_waiter") and (initial or _waiter_result_retry_pending(record))
            and _finish_without_owner(path, record)):
        return 0
    if delivery == WORKER_BLOCKED_RESULT and record.get("blocked_notice_accepted"):
        return 0
    if initial:
        delivery_exit = deliver_in_fresh_process(path)
        if delivery_exit == os.EX_CONFIG:
            return delivery_exit
        current = _read_record_if_present(path)
        if current is None:
            return 0
        if not _cancels_pass(current) and not current.get("delivery"):
            detail = (f"delivery process exited {delivery_exit}" if delivery_exit
                      else "the delivery process saved no outcome")
            _ = _save_delivery(path, _result_send_not_started(current, detail), if_current="")
        record = _read_record(path)
        _count_failed_push(path, record.get("delivery", ""))
    elif _waiter_result_retry_pending(record):
        result = _retry_result_delivery_once(path)
        if result is SupervisedResultPruned.REMOVED:
            return 0
        if isinstance(result, RetryResultDelivery):
            return FINISH_RETRY_NOW if result is RetryResultDelivery.NOW else FINISH_RETRY
        record = result
    if initial or (not _worker_result_pending(record.get("delivery", "")) and _needs_completion(record)):
        completion = _finish_record(path, record)
        if completion == CompletionReplay.RETRY:
            current = _read_record_if_present(path)
            if current is not None and _needs_stopped_result_completion(current):
                return FINISH_RETRY if current.get("shell_waiter") else FINISH_FAILED
            if record.get("shell_waiter") and not (
                    current is not None and current.get("delivery") == WORKER_BLOCKED_RESULT
                    and current.get("blocked_notice_accepted")):
                return _waiter_completion_retry(path)
    current = _read_record_if_present(path)
    if initial and current is not None and _waiter_result_retry_pending(current):
        limit = conf.read("detached_runs").whole("result_push_retries")
        return FINISH_RETRY_NOW if _alert_due(current, limit) else FINISH_RETRY
    return 0


def command_deliver_finished(args: argparse.Namespace) -> int:
    """Make one attempt. The folder finisher owns the retry timer."""
    path = Path(cast(str, args.record)).resolve()
    job = _delivery_job(path)
    with run_file_lock(path, path.with_name(f".{path.stem}.retry.lock"), blocking=False) as claimed:
        if not claimed:
            return FINISH_RETRY
        generation = _queue_stamp(job)
        if generation == (0, 0):
            return 0
        owned = _SUPERVISED_RECORD.set(path)
        try:
            record = _read_record_if_present(path)
            if record is not None:
                if record["status"] != "finished" or path.with_suffix(".exit").exists():
                    return FINISH_RETRY
                held = _held_worker_result(record.get("delivery", "")) and not _needs_completion(record)
                if _can_resume_after_alert(record):
                    _ = deliver(record, command_result(record))
                    status = 0
                else:
                    status = 0 if held else _attempt_finished_delivery(path, record)
                if status == FINISH_RETRY:
                    current = _read_record_if_present(path)
                    if current is not None and not _end_automatic_retry(path, current):
                        return FINISH_RETRY
                elif status in (FINISH_RETRY_NOW, os.EX_CONFIG):
                    return status
                _remove_waiter_pin(record.get("waiter_pin", {}))
            with record_lock(path):
                current = _read_record_if_present(path)
                if generation != _queue_stamp(job):
                    return FINISH_RETRY_NOW
                if current is not None and (_waits_for_worker(current) or _failed_pane_attempt(current)):
                    _waiting_job(path).touch()
                else:
                    _waiting_job(path).unlink(missing_ok=True)
                job.unlink(missing_ok=True)
            return 0
        finally:
            _SUPERVISED_RECORD.reset(owned)


def _waiter_completion_retry(path: Path) -> int:
    """Request one more completion attempt, or end the waiter when no attempt can change the result."""
    current = _read_record_if_present(path)
    if current is not None and (_held_worker_result(current.get("delivery", "")) and not _needs_completion(current)
                                or _completion_waits_on_next_worker_turn(current)):
        # completion_pending stays. The next worker turn end or a reap completes the pass (List 2876).
        return 0
    return FINISH_RETRY


# A worker in these states takes no turn until a new prompt arrives, and that turn end completes the pass.
_WORKER_BETWEEN_TURNS = frozenset({"idle", "done"})


def _completion_waits_on_next_worker_turn(record: RunRecord) -> bool:
    """A delivered result whose worker is not in a turn: only the next worker turn can complete the pass."""
    if (_cancels_pass(record) or not _result_delivery_accepted(record.get("delivery", ""))
            or _waiter_result_retry_pending(record)):
        return False
    from scripts.herdr import herdr_types, worker_panes

    try:
        membership = staff.local_snapshot()
        member = _run_owner(record, membership)
        if isinstance(member, RunOwnerUnavailable) or base_kind(member.kind) != "worker":
            return False
        holder = membership.parent_of(member)
        if holder is None:
            return False
        state = worker_panes.observe_worker(holder.id, member, membership)
    except (OSError, ValueError, subprocess.SubprocessError, staff.StaffUnreadable, herdr_types.HerdrFailure):
        return False
    if isinstance(state, worker_panes.OpenWorker):
        return state.status.value in _WORKER_BETWEEN_TURNS
    return isinstance(state, (worker_panes.StoppedWorker, worker_panes.ClosedWorker))


class WaiterPinCleanupInterrupted(SystemExit):
    """A signal interrupted removal of the Verify pin."""


def _interrupt_waiter_pin_cleanup(number: int, _frame: object) -> None:
    raise WaiterPinCleanupInterrupted(128 + number)


def _remove_waiter_pin(environment: Mapping[str, str]) -> None:
    folder = environment.get("VERIFY_SCRIPT_PIN", "")
    if not folder:
        return
    pin = verify_script_pin.from_code_root(Path(folder), environment)
    if not isinstance(pin, verify_script_pin.VerifyScriptPin) or not (pin.folder / ".detached").is_file():
        return
    with contextlib.ExitStack() as signals:
        for number in CANCELLATION_SIGNALS:
            previous = signal.signal(number, _interrupt_waiter_pin_cleanup)
            _ = signals.callback(signal.signal, number, previous)
        try:
            pin.remove()
        except WaiterPinCleanupInterrupted as error:
            if pin.folder.exists():
                number = signal.Signals(cast(int, error.code) - 128)
                pin.report_retained(f"cleanup interrupted by {number.name}")
            raise


def command_finish(args: argparse.Namespace) -> int:
    """Save one command end without waiting for delivery."""
    path = Path(cast(str, args.record)).resolve()
    with run_file_lock(path, path.with_suffix(".finish-record.lock"), blocking=False) as claimed:
        if not claimed:
            return FINISH_RETRY
        try:
            status = _finish_command(path, first=cast(bool, args.first_attempt), signaled=cast(bool, args.signaled))
        except conf.Unusable:
            raise
        except (OSError, ValueError, SystemExit) as error:
            print(f"detached_runs: {path.stem}: result completion failed: {error}", file=sys.stderr)
            return FINISH_RETRY
        if status == 0:
            path.with_suffix(".exit").unlink(missing_ok=True)
    if status == 0 and _delivery_job(path).is_symlink() and not getattr(args, "save_only", False):
        _ = _wake_finisher(record=path)
    elif status == 0 and not path.exists():
        _remove_waiter_pin(os.environ)
    return status


def _finish_queued(path: Path) -> int:
    # The active finisher and its child use the same CLI. The saved source can predate List 2965.
    script = Path(__file__).resolve()
    command = [str(script.parents[1] / "lib/py"), str(script), "finish", str(path), "--save-only"]
    signaled = _finish_queue() / f"{path.stem}.signaled"
    if signaled.is_file():
        command.append("--signaled")
    with path.with_suffix(".log").open("ab") as log:
        status = subprocess.run(command, cwd=script.parents[2], stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT, check=False).returncode
    if status == 2:
        # The child rejected its arguments. Save the exit once with this loaded finisher.
        status = command_finish(argparse.Namespace(record=str(path), first_attempt=False,
                                                   signaled=signaled.is_file(), save_only=True))
    # Remove the automatic entry even if recovery failed.
    signaled.unlink(missing_ok=True)
    (_finish_queue() / path.name).unlink(missing_ok=True)
    return status


def _launch_finished_delivery(path: Path) -> subprocess.Popen[bytes]:
    script = Path(__file__).resolve()
    with path.with_suffix(".log").open("ab") as log:
        return subprocess.Popen([str(script.parents[1] / "lib/py"), str(script), "deliver-finished", str(path),
                                 "--automatic"],
                                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)


def _signal_waiter_command(path: Path, record: RunRecord, deadline: float | None, now: float) -> float:
    """Send TERM or finish the grace period for a signal received by the waiter."""
    group = _recorded_group(record)
    if group is None:
        return now
    if deadline is None:
        try:
            _signal_stopped_command(group, signal.SIGTERM)
        except ProcessLookupError:
            # A new finisher can find the note after the command ended. Finish the saved exit (List 2896).
            return 0
        grace, _ = _scope_stop_graces()
        return now + grace
    if deadline > now:
        return deadline
    child = record.get("command_pid")
    if child is not None and command_escalate_stop(argparse.Namespace(record=str(path), child=child)) == FINISH_RETRY:
        return now + conf.read("detached_runs").number("result_push_retry_seconds")
    return 0


def command_finish_pending(_args: argparse.Namespace) -> int:
    """Start the queue drain and release any inherited legacy machine lock."""
    _move_finish_queue()
    if not _finish_records():
        return 0
    script = Path(__file__).resolve()
    # The launcher exits after it starts the drain. Delivery does not hold the legacy machine lock.
    _ = subprocess.Popen([str(script.parents[1] / "lib/py"), str(script), "drain-results"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    return 0


def _drain_saved_exits(paths: Sequence[Path], blocked: set[Path]) -> None:
    queue = _finish_queue()
    for path in paths:
        if path.parent in blocked or not path.with_suffix(".exit").is_file() or (queue / f"{path.stem}.signaled").is_file():
            continue
        try:
            with run_file_lock(path.parent, path.parent / FOLDER_FINISH_LOCK, blocking=False) as claimed:
                if not claimed or not (queue / path.name).is_symlink():
                    continue
                record = _read_record_if_present(path)
                if record is None or not _supervisor_alive(path, record):
                    if _finish_queued(path) == os.EX_CONFIG:
                        blocked.add(path.parent)
        except (OSError, ValueError, SystemExit) as error:
            print(f"detached_runs: {path.stem}: result completion failed: {error}", file=sys.stderr)


def _wait_for_results(changes: LocalReleaseEvents | IntervalReleasePolling,
                      children: Collection[subprocess.Popen[bytes]], delay: float) -> None:
    """Wake when a child exits, even if its last queue change preceded its exit."""
    from scripts.lib.release_waiter import LocalReleaseEvents

    if not children or not isinstance(changes, LocalReleaseEvents) or not hasattr(os, "pidfd_open"):
        changes.wait(delay)
        return
    with contextlib.ExitStack() as handles:
        descriptors = [changes.descriptor]
        for child in children:
            try:
                descriptor = os.pidfd_open(child.pid)
            except ProcessLookupError:
                return
            except OSError:
                changes.wait(delay)
                return
            _ = handles.callback(os.close, descriptor)
            descriptors.append(descriptor)
        readable, _, _ = select.select(descriptors, [], [], delay)
        if changes.descriptor in readable:
            changes.wait(0)


def command_drain_results(_args: argparse.Namespace) -> int:
    """Save queued exits and bound the folders that deliver at one time."""
    from scripts.lib.release_waiter import local_release_waiter

    queue = _finish_queue()
    queue.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (queue / ".drain.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            with (queue / ".drain.standby.lock").open("a") as standby:
                try:
                    fcntl.flock(standby, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return 0
                fcntl.flock(lock, fcntl.LOCK_EX)
        settings = conf.read("detached_runs")
        limit = settings.whole("live_run_limit")
        delay = settings.number("result_push_retry_seconds")
        children: dict[Path, subprocess.Popen[bytes]] = {}
        launched: set[Path] = set()
        blocked: set[Path] = set()
        with local_release_waiter(queue, queue) as changes:
            while True:
                changes.arm()
                paths = _finish_records()
                with cancellation.deferred_stops():
                    for folder, child in list(children.items()):
                        cancellation.check()
                        status = child.poll()
                        if status is not None:
                            del children[folder]
                            if status == os.EX_CONFIG:
                                blocked.add(folder)
                _drain_saved_exits(paths, blocked)
                with cancellation.deferred_stops():
                    for path in paths:
                        cancellation.check()
                        if len(children) >= limit:
                            break
                        if path in launched or path.parent in children or path.parent in blocked:
                            continue
                        if not (_delivery_job(path).is_symlink() or (queue / f"{path.stem}.signaled").is_file()
                                or path.with_suffix(".exit").is_file() and (queue / path.name).is_symlink()):
                            continue
                        launched.add(path)
                        if (child := _wake_finisher(record=path)) is not None:
                            children[path.parent] = child
                if not children:
                    break
                _wait_for_results(changes, children.values(), delay)
    return 0


def _queue_stamp(path: Path) -> tuple[int, int]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return (0, 0)
    return info.st_ino, info.st_ctime_ns


def command_finish_folder(args: argparse.Namespace) -> int:
    """Run deliveries in parallel across workers and in finish order for each worker."""
    runs = Path(cast(str, args.folder))
    lock = cast(int, args.lock)
    try:
        current = (runs / FOLDER_FINISH_LOCK).stat()
    except FileNotFoundError:
        return 0
    if not os.path.samestat(os.fstat(lock), current):
        return 0
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    delay = conf.read("detached_runs").number("result_push_retry_seconds")
    stop_due: dict[Path, float] = {}
    blocked: set[Path] = set()
    # Pending results share a worker slot. Each accepted result retries completion in its own slot.
    deliveries: dict[str | Path, tuple[Path, subprocess.Popen[bytes]]] = {}
    delivery_due: dict[Path, float] = {}
    delivery_blocked = False
    records: dict[Path, tuple[tuple[tuple[int, int], ...], RunRecord]] = {}
    from scripts.lib.release_waiter import LocalReleaseEvents, local_release_waiter

    def cached_record(path: Path, files: tuple[Path, ...]) -> RunRecord | None:
        stamp = tuple(_queue_stamp(file) for file in files)
        cached = records.get(path)
        if cached and cached[0] == stamp:
            return cached[1]
        record = _read_record_if_present(path)
        if record is not None:
            records[path] = (stamp, record)
        return record

    queue = _finish_queue()
    with local_release_waiter(runs, queue) as changes:
        while True:
            changes.arm()
            with cancellation.deferred_stops():
                for slot, (path, child) in list(deliveries.items()):
                    cancellation.check()
                    status = child.poll()
                    if status is None:
                        continue
                    del deliveries[slot]
                    if status == os.EX_CONFIG:
                        delivery_blocked = True
                    elif status not in (0, FINISH_RETRY_NOW):
                        delivery_due[path] = time.monotonic() + delay
            now = time.monotonic()
            next_attempt = now + delay
            active = False
            ready: dict[str | Path, tuple[tuple[str, str], Path]] = {}
            paths = sorted(set(runs.glob("*.json")) | {exit_file.with_suffix(".json") for exit_file in runs.glob("*.exit")})
            if isinstance(changes, LocalReleaseEvents):
                changes.wake_files = tuple(file for path in paths for file in (
                    _delivery_job(path), queue / f"{path.stem}.signaled"))
            running = {item[0] for item in deliveries.values()}
            for path in paths:
                if delivery_blocked:
                    break
                if path in blocked:
                    continue
                exit_file = path.with_suffix(".exit")
                job = _delivery_job(path)
                queued = (queue / path.name).is_symlink()
                waiting = _waiting_job(path)
                if not (queued or job.is_symlink() or waiting.exists() or path in running):
                    _ = records.pop(path, None)
                    continue
                try:
                    signaled = queue / f"{path.stem}.signaled"
                    files = (path, job, waiting, exit_file, queue / path.name, signaled)
                    record = cached_record(path, files)
                    if record and signaled.is_file() and stop_due.get(path) != 0:
                        stopped = _signal_waiter_command(path, record, stop_due.get(path), now)
                        stop_due[path] = stopped
                        if stopped > now:
                            active = True
                            next_attempt = min(next_attempt, stopped)
                            continue
                    if exit_file.is_file() or (queued and record is not None and record["status"] == "running"):
                        if record is not None and _supervisor_alive(path, record):
                            active = True
                            continue
                        if exit_file.is_file():
                            status = _finish_queued(path)
                            if status == os.EX_CONFIG:
                                delivery_blocked = True
                                break
                            if status:
                                blocked.add(path)
                                continue
                            record = cached_record(path, files)
                    if record is not None and record["status"] == "finished":
                        if queued and not exit_file.is_file():
                            (queue / path.name).unlink(missing_ok=True)
                            signaled.unlink(missing_ok=True)
                        slot: str | Path = record["staff_id"] or record["worker"]
                        if (_result_delivery_accepted(record.get("delivery", ""))
                                and not _waiter_result_retry_pending(record)):
                            if slot in deliveries and deliveries[slot][0] == path:
                                deliveries[path] = deliveries.pop(slot)
                            slot = path
                        if job.is_symlink() or waiting.exists():
                            candidate = (_finish_order(record), path)
                            if slot not in ready or candidate < ready[slot]:
                                ready[slot] = candidate
                except (OSError, ValueError, SystemExit) as error:
                    print(f"detached_runs: {path.stem}: result completion failed: {error}", file=sys.stderr)
                    active = True
            # The oldest result keeps its place while it waits for a worker event.
            ready = {slot: item for slot, item in ready.items() if _delivery_job(item[1]).is_symlink()}
            if not delivery_blocked:
                for slot, (_, path) in ready.items():
                    if slot in deliveries or path in running:
                        continue
                    due = delivery_due.get(path, 0.0)
                    if due > now:
                        next_attempt = min(next_attempt, due)
                        continue
                    try:
                        deliveries[slot] = (path, _launch_finished_delivery(path))
                    except OSError as error:
                        print(f"detached_runs: could not start result delivery: {error}", file=sys.stderr)
                        delivery_due[path] = time.monotonic() + delay
            if delivery_blocked and not deliveries:
                return os.EX_CONFIG
            if not (active or deliveries or ready):
                return 0
            children = [item[1] for item in deliveries.values()]
            _wait_for_results(changes, children, max(0.0, next_attempt - time.monotonic()))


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


@dataclass(frozen=True)
class RunIdRecords:
    """The records of one bare run id in the open run folders of the local staff file."""

    searched: tuple[Path, ...]
    found: tuple[Path, ...]


def _run_id_records(run_id: str) -> RunIdRecords:
    """Look for `<run id>.json` in the detached runs folder of each open run in the staff file."""
    folders = sorted({row.run.path for row in staff.local_snapshot().rows if isinstance(row.run, staff.OpenRun)})
    searched = tuple(Path(folder) / DETACHED_RUNS_DIR for folder in folders)
    return RunIdRecords(searched, tuple(runs / f"{run_id}.json" for runs in searched
                                        if (runs / f"{run_id}.json").is_file()))


def _stop_record(argument: str) -> Path | None:
    """Resolve a record path or a bare run id; print the refusal when neither names one record."""
    path = Path(argument).resolve()
    run_id = Path(argument).name.removesuffix(".json")
    if path.is_file():
        return path
    if "/" in argument or not run_id:
        print(f"detached_runs: no run record at {path}", file=sys.stderr)
        return None
    try:
        records = _run_id_records(run_id)
    except (OSError, staff.StaffUnreadable) as error:
        print(f"detached_runs: cannot read the open runs to find run {run_id}: {error}", file=sys.stderr)
        return None
    if len(records.found) == 1:
        return records.found[0].resolve()
    if records.found:
        places = "\n".join(f"  {found}" for found in records.found)
        print(f"detached_runs: more than one record for run {run_id}; pass one record path:\n{places}", file=sys.stderr)
        return None
    places = "\n".join(f"  {runs}" for runs in records.searched) or "  (the staff file has no open run)"
    print(f"detached_runs: no record for run {run_id} in the open runs of the staff file; searched:\n{places}",
          file=sys.stderr)
    return None


def command_stop(args: argparse.Namespace) -> int:
    path = _stop_record(str(getattr(args, "record", "")))
    if path is None or not _local_run_path(path, report=True):
        return 1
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
    session_dir = str(getattr(args, "session_dir", ""))
    cleanup = str(getattr(args, "start_cleanup", ""))
    if cleanup:
        runs = _runs_dir(session_dir)
        ids = cast(list[str], args.completion)
        if any(not run_id or Path(run_id).name != run_id for run_id in ids):
            print("detached_runs: cleanup needs run IDs", file=sys.stderr)
            return 2
        reaped = OrphanReapResult(pending_completions=[runs / f"{run_id}.json" for run_id in ids])
        _finish_start_cleanup(runs, reaped, prune=cleanup == "prune")
        return 0
    for run_id in reap_orphans(session_dir, str(getattr(args, "worker", "") or "")):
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
    _ = start.add_argument("--item", metavar="LNNNN")
    _ = start.add_argument("--done-message-file", default="")
    _ = start.add_argument("--session-call", type=int, default=0,
                           help="a Claude call detaches only when its session typed it; else exit 3 (run attached)")
    _ = start.add_argument("command", nargs=argparse.REMAINDER)
    start.set_defaults(handler=command_start)
    pin = verbs.add_parser("accept-pin", help="accept the Verify script copy")
    pin.set_defaults(handler=command_accept_pin)
    launch = verbs.add_parser("launch-command", help="publish the command identity and exec it")
    _ = launch.add_argument("record")
    _ = launch.add_argument("--unscoped", action="store_true")
    launch.set_defaults(handler=command_launch)
    escalate = verbs.add_parser("escalate-stop", help="kill the saved group if it survives the stop grace")
    _ = escalate.add_argument("record")
    _ = escalate.add_argument("child", type=int)
    escalate.set_defaults(handler=command_escalate_stop)
    finish = verbs.add_parser("finish", help="save the end of one command")
    _ = finish.add_argument("record")
    _ = finish.add_argument("--first-attempt", action="store_true")
    _ = finish.add_argument("--signaled", action="store_true")
    _ = finish.add_argument("--save-only", action="store_true", help=argparse.SUPPRESS)
    finish.set_defaults(handler=command_finish)
    finisher = verbs.add_parser("finish-pending", help="wake the finishers for saved records")
    _ = finisher.add_argument("lock", type=int, nargs="?", help=argparse.SUPPRESS)
    finisher.set_defaults(handler=command_finish_pending)
    drain = verbs.add_parser("drain-results", help=argparse.SUPPRESS)
    drain.set_defaults(handler=command_drain_results)
    folder = verbs.add_parser("finish-folder", help="finish the exits of one run folder")
    _ = folder.add_argument("folder")
    _ = folder.add_argument("lock", type=int)
    folder.set_defaults(handler=command_finish_folder)
    finished_delivery = verbs.add_parser("deliver-finished", help="deliver and retry one finished result")
    _ = finished_delivery.add_argument("record")
    _ = finished_delivery.add_argument("--automatic", required=True, action="store_true", help=argparse.SUPPRESS)
    finished_delivery.set_defaults(handler=command_deliver_finished)
    record_exit = verbs.add_parser("record-exit", help="save a command status without completing its run")
    _ = record_exit.add_argument("--pid", type=int, default=0)
    _ = record_exit.add_argument("record")
    _ = record_exit.add_argument("exit_code", type=int, choices=range(256))
    record_exit.set_defaults(handler=command_record_exit)
    delivery = verbs.add_parser("deliver", help="deliver one recorded result from the current code tree")
    _ = delivery.add_argument("record")
    _ = delivery.add_argument("--automatic", action="store_true", help=argparse.SUPPRESS)
    delivery.set_defaults(handler=command_deliver)
    deferred = verbs.add_parser("deliver-deferred", help="continue delivery after the supervisor ends")
    _ = deferred.add_argument("record")
    _ = deferred.add_argument("--complete", action="store_true")
    _ = deferred.add_argument("--after-alert", action="store_true", help=argparse.SUPPRESS)
    deferred.set_defaults(handler=command_deliver_deferred)
    stop = verbs.add_parser("stop", help="stop a running command; its supervisor delivers the stopped result")
    _ = stop.add_argument("--reason", required=True, help="the Stop reason line of the result")
    _ = stop.add_argument("record", help="the run record path, or a bare run id of an open run in the staff file")
    stop.set_defaults(handler=command_stop)
    reap = verbs.add_parser("reap", help="end the running records whose supervisor is gone")
    _ = reap.add_argument("--session-dir", required=True)
    _ = reap.add_argument("--worker", default="")
    _ = reap.add_argument("--start-cleanup", choices=("complete", "prune"), default="", help=argparse.SUPPRESS)
    _ = reap.add_argument("--completion", action="append", default=[], help=argparse.SUPPRESS)
    reap.set_defaults(handler=command_reap)
    args = parser.parse_args(argv)
    handler = cast("Callable[[argparse.Namespace], int]", getattr(args, "handler"))
    verb = cast(str, args.verb)
    for field_name in ("folder", "record", "session_dir"):
        target = str(getattr(args, field_name, ""))
        if target and not (verb == "stop" and "/" not in target) and not _local_run_path(Path(target), report=True):
            return 1 if verb == "stop" else 2
    try:
        if (verb == "start"
                and _finish_source_queue(_main_checkout(Path(__file__).resolve().parents[2])) == _finish_queue()):
            _move_finish_queue()
        if verb in ("start", "stop"):
            _ = _wake_finisher()
        return handler(args)
    except conf.Unusable as error:
        print(f"detached_runs: {' '.join(str(error).splitlines())}", file=sys.stderr)
        return os.EX_CONFIG


if __name__ == "__main__":
    status = main()
    if len(sys.argv) > 1 and sys.argv[1] == "finish" and status == 1:
        status = FINISH_FAILED
    sys.exit(status)
