#!/usr/bin/env python3
"""Run a command detached. Send its result once to the staff ID in the record.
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

from collections.abc import Callable, Collection, Generator, Mapping, Sequence

import argparse
import contextlib
import errno
import fcntl
import hashlib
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
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum, StrEnum
from functools import cache, partial
from importlib import import_module
from pathlib import Path
from typing import IO, TYPE_CHECKING, Final, Literal, TypedDict, TypeGuard, cast, override

from scripts.production.development_roles import base_kind
from scripts.agents import detached_run_process, worker_lifecycle
from scripts.agents.detached_run_record import (
    CONFIRMED_STOP_SUFFIX, RunRecord as CommandRunRecord,
    clear_committed_stop, is_detached_run_record, read_detached_record_if_present, stop_committed,
    read_detached_stop_fields as _read_stop_fields, with_confirmed_detached_stop,
)
from scripts.lib import (atomic_file, cancellation, conf, process_group, process_start, process_stop, unit_runs,
                         verify_script_pin)
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.process_stop import run_file_lock
from scripts.lib.run_number import RUN_ID
from scripts.lib.cancellation import CANCELLATION_SIGNALS, defer_cleanup_signals
from scripts.production import staff

if TYPE_CHECKING:
    from scripts.accounts.session_state import RunEvidence
    from scripts.build_queue.admission_records import ItemPayload, ItemRecord
    from scripts.herdr import worker_panes

GIB: Final = 1 << 30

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
    "scripts.agents", "scripts.agents.catch_up", "scripts.agents.code_mode", "scripts.agents.codex_status_line",
    "scripts.agents.codex_trust",
    "scripts.agents.detached_run_process", "scripts.agents.detached_run_record", "scripts.agents.detached_runs",
    "scripts.agents.member_launch",
    "scripts.agents.pane_record", "scripts.agents.remote", "scripts.agents.shutdown_record",
    "scripts.agents.staff_record", "scripts.agents.stop_results", "scripts.agents.worker_lifecycle",
    "scripts.alerts", "scripts.alerts.registry", "scripts.alerts.switch", "scripts.astra",
    "scripts.astra.astra_work", "scripts.berth", "scripts.berth.work_order",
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
    "scripts.lib.operation_environment", "scripts.lib.patch_text", "scripts.lib.path_within", "scripts.lib.peer_reach", "scripts.lib.probe_session",
    "scripts.lib.proc_text", "scripts.lib.process_failure", "scripts.lib.process_group",
    "scripts.lib.process_start", "scripts.lib.process_stop", "scripts.lib.python_startup",
    "scripts.lib.python_startup.runtime_test_proof", "scripts.lib.python_startup.sitecustomize",
    "scripts.lib.recorder_snapshot", "scripts.lib.registry_rows", "scripts.lib.removal_guard",
    "scripts.lib.resume_message", "scripts.lib.run_number", "scripts.lib.scratch", "scripts.lib.script_envelope",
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
    "scripts.production.display_cells", "scripts.production.document_callers", "scripts.production.duty_alert",
    "scripts.production.hold_registry", "scripts.production.hold_words", "scripts.production.issues", "scripts.production.nate_turns",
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
    "scripts.mac_test", "scripts.mac_test.claim_scope", "scripts.mac_test.claim_state", "scripts.mac_test.mirror_root",
})
FINISH_MODULES: Final = _ENTRY_MODULES | {
    "scripts.build_hold.override_guard", "scripts.build_hold.shared_state_defaults",
    "scripts.lint.style_review", "scripts.lib.process_stat", "scripts.lib.run_result",
}


# Exit status of `start` when no worker or director owns the run: run the command attached.
NOT_A_DETACHED_WORKER = 3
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
ORPHAN_VERDICT = ("FAIL (no exit status): the run program died, so it did not save the exit status of the command. "
                  + "Read the log. Start the run again only if the log does not show the result.")
# Preserve the stop reason in records from the pipe watcher.
SUPERVISOR_GONE_REASON = "the supervisor ended before the command, so its watcher stopped the command"
WAITER_LOSS_NOTE = "Recovery: the waiter ended before it finished the run."
from scripts.agents.worker_lifecycle import DETACHED_RUNS_DIR as DETACHED_RUNS_DIR, DETACHED_RUN_START_GRACE_SECS
# Each run slice is a child of builds-detached.slice, which is under builds.slice.
# The launcher publishes the slice identity before it starts the command.
# A missing slice identity after launch means that the command did not start there.
# Only an unlimited command can retry without a scope. BUILDLOG_SCOPE=0 disables scopes for tests.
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

STAGED_STOP_SUFFIX = ".stop-staged"


class DetachedRunKind(StrEnum):
    DETECT = "detect"
    PYTHON_TESTS = "python-tests"
    OTHER = "other"


class RunRecord(CommandRunRecord, TypedDict, total=False):
    completion_pending: bool
    after_stop: Literal[True]
    shell_waiter: Literal[True]
    finish_source_root: str
    waiter_pin: dict[str, str]
    waiter_stop_requested: Literal[True]
    waiter_signaled: Literal[True]
    scope_attempted: Literal[True]
    copies_source_released: Literal[True]
    late_notice: Literal[True]
    item: ItemPayload
    temp_owner: str
    temp_folder: str
    temp_root: str
    temp_name: str


def _recorded_item(raw: object) -> ItemRecord:
    from scripts.build_queue.admission_records import ItemRecord

    match raw:
        case {"item": str(item), "source": str(source)}:
            return ItemRecord.from_source(item or "MISSING", source)
        case _:
            raise ValueError("A detached run item must contain its item and source.")


def _valid_waiter_fields(fields: Mapping[str, object]) -> bool:
    return (all(key not in fields or fields[key] is True
                for key in ("after_stop", "shell_waiter", "scope_attempted", "waiter_stop_requested", "waiter_signaled",
                            "late_notice"))
            and isinstance(fields.get("finish_source_root", ""), str)
            and isinstance(fields.get("temp_owner", ""), str)
            and isinstance(fields.get("temp_folder", ""), str)
            and isinstance(fields.get("temp_root", ""), str)
            and isinstance(fields.get("temp_name", ""), str))


def _is_run_record(fields: dict[str, object]) -> TypeGuard[RunRecord]:
    return _valid_waiter_fields(fields) and is_detached_run_record(fields)


def _read_record_if_present(path: Path) -> RunRecord | None:
    record = read_detached_record_if_present(path)
    if record is None:
        return None
    if not _valid_waiter_fields(record):
        raise SystemExit(f"detached_runs: {path} has invalid waiter fields")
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


def director_run_folder(staff_id: staff.StaffId) -> Path:
    """The director's open run from its staff row; without one, its own folder by staff ID."""
    member = staff.local_snapshot().by_id(staff_id)
    if member is not None and isinstance(member.run, staff.OpenRun) and not _start_refusal(member.run.path):
        return member.run.path
    return unit_runs.staff_run_folder(staff_id)


def _runs_dir(session_dir: str) -> Path:
    return Path(session_dir) / DETACHED_RUNS_DIR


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
    # Verify can inherit a lease while it runs scripts outside the leased checkout.
    if _copy_source(source):
        return PrivateRunRoot(source, "a numbered copy source")
    return None


@cache
def _copy_source(source: Path) -> bool:
    from scripts.lib import copy_record

    return copy_record.is_numbered_copy_path(source)


def _run_environment() -> dict[str, str]:
    """Keep the same private folder when a child uses the installed scripts."""
    environment = dict(os.environ)
    if root := _private_run_root():
        environment["XDG_STATE_HOME"] = str(root.path / "state")
        environment["DEVTOOLS_TEST_RUN_FOLDER"] = str(root.path)
    return environment


def _run_state() -> Path:
    if root := _private_run_root():
        return root.path / "state"
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")


def _local_run_path(path: Path, *, report: bool = False) -> bool:
    root = _private_run_root()
    if root is None or path.resolve().is_relative_to(root.path.resolve()):
        return True
    if report:
        print(f"detached_runs: {path} is outside the private run root {root.path} "
              + f"(set by {root.source}). Started nothing.", file=sys.stderr)
    return False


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


@dataclass(frozen=True)
class _ScopeWrapper:
    scope_index: int
    user: bool
    has_slice: bool
    command_start: int
    options_end: int
    memory_max: str


def _scope_wrapper(command: Sequence[str]) -> _ScopeWrapper | None:
    """Read only the systemd-run options before the child command."""
    if not command or Path(command[0]).name != "systemd-run":
        return None
    scope_index = None
    user = False
    has_slice = False
    start = end = len(command)
    memory_max = ""
    options = iter(enumerate(command[1:], start=1))
    for index, option in options:
        if option in ("-", "--") or not option.startswith("-"):
            end = index
            start = index + 1 if option == "--" else index
            break
        prop = ""
        if option.startswith("--"):
            name, equals, value = option.partition("=")
            if option == "--scope":
                scope_index = index
            elif option == "--user":
                user = True
            elif name in ("--slice", "--slice-inherit"):
                has_slice = True
            if not equals and name in _SYSTEMD_RUN_VALUE_OPTIONS:
                _, value = next(options, (0, ""))
            elif not equals and any(value.startswith(name) for value in _SYSTEMD_RUN_VALUE_OPTIONS):
                # An abbreviated option can consume --scope as its value.
                return None
            if name == "--property":
                prop = value
        else:
            for position, flag in enumerate(option[1:], start=2):
                if flag in "HMupE":
                    value = option[position:]
                    if not value:
                        _, value = next(options, (0, ""))
                    if flag == "p":
                        prop = value
                    break
        if prop.startswith("MemoryMax="):
            memory_max = prop.removeprefix("MemoryMax=")
    return None if scope_index is None else _ScopeWrapper(scope_index, user, has_slice, start, end, memory_max)


def _scope_command_tail(command: Sequence[str]) -> list[str] | None:
    wrapper = _scope_wrapper(command)
    return None if wrapper is None else list(command[wrapper.command_start:])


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
_RUN_INDEX_SUFFIXES = (PENDING_STOP_SUFFIX, process_stop.RUN_SLICE_RECORD_SUFFIX, COMMAND_ACTIVE_SUFFIX)


def _write_record(path: Path, record: RunRecord) -> RunRecord:
    with record_lock(path):
        return _write_record_locked(path, record)


def _write_record_locked(path: Path, record: RunRecord) -> RunRecord:
    """Merge and save the update while the caller holds the record lock."""
    current = _read_record(path)
    if current["run_id"] != record["run_id"]:
        raise SystemExit(f"detached_runs: {path} no longer holds run {record['run_id']}")
    # A stale update must neither add nor remove a saved stop.
    update = record.copy()
    clear_committed_stop(update)
    fields: dict[str, object] = {**current, **update}
    if current["status"] == "finished" and record["status"] == "running":
        fields.update(current)
    saved_fields = ("stop_reason", "hold_stop_requests")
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
        _ = fields.pop("temp_owner", None)
        _ = fields.pop("temp_folder", None)
        _ = fields.pop("temp_root", None)
        _ = fields.pop("temp_name", None)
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
        _remove_command_marker(path.with_suffix(COMMAND_ACTIVE_SUFFIX))
        if stop_committed(fields):
            _remove_command_marker(path.with_suffix(PENDING_STOP_SUFFIX))
        if _has_saved_cgroup(current):
            _remove_command_marker(path.with_suffix(process_stop.RUN_SLICE_RECORD_SUFFIX))
            if current["status"] == "running":
                _release_run_slice(current)
    return fields


def _remove_command_marker(marker: Path) -> None:
    try:
        marker.unlink(missing_ok=True)
    except OSError as error:
        print(f"detached_runs: cannot remove {marker}: {error}", file=sys.stderr)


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
    if stop_committed(record) or not path.with_suffix(PENDING_STOP_SUFFIX).exists():
        return record
    staged = path.with_suffix(STAGED_STOP_SUFFIX)
    fields = _read_stop_fields(staged, record["run_id"])
    if not stop_committed(fields):
        return record
    _ = staged.replace(path.with_suffix(CONFIRMED_STOP_SUFFIX))
    atomic_file.sync_folder(path.parent)
    return {**record, **fields}


def _write_staged_stop(path: Path, stopping: Mapping[str, object]) -> None:
    write_text_atomic(path.with_suffix(STAGED_STOP_SUFFIX), json.dumps(stopping, indent=2, sort_keys=True),
                      new_file_mode=path.stat().st_mode & 0o777)


def stop_with_reason(
    path: Path, reason: str, *, verify_group: Callable[[], CommandGroup | CommandGroupUnverified],
    signal_group: Callable[[int, int], None], index_stop: bool = False,
    unconfirmed: str = "",
    hold_request_id: str = "",
) -> bool:
    """Publish the stop reason after signaling the verified group."""
    with record_lock(path):
        try:
            record = _read_record(path)
        except SystemExit:
            return False
        if stop_committed(record):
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
        if index_stop:
            # Index the run before it can outlive its supervisor.
            pending_stop.touch(exist_ok=True)
            stopping["run_stop_committed"] = True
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
                if index_stop and not signaled:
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
                clear_committed_stop(record)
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
            clear_committed_stop(record)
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
        cleanup = allow_cleanup and bool(record.get("slice_cleanup_pending")) and not stop_committed(record)
        if stop_committed(record) or cleanup:
            grace, kill_grace = _scope_stop_graces()
            _finish_slice_stop(path, run_slice, ended=False, grace=grace, kill_grace=kill_grace, cleanup=cleanup)


def _waiter_left_an_empty_slice(record: RunRecord, run_slice: process_stop.RunSliceIdentity) -> bool:
    """A shell waiter that died with no stop and no cleanup request leaves only its gate controllers."""
    return (record.get("shell_waiter") is True and not stop_committed(record)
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
            refused = record.get("scope_error") == BUILDS_SLICE_STOP_REFUSAL
            if refused and (not stop_notice_id or record.get("stop_notice_id")):
                return False
            recovered_commit = stop_committed(record) and not refused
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
                record.update(stop_reason=reason, run_stop_committed=True)
                if stop_notice_id:
                    record["stop_notice_id"] = stop_notice_id
            if new_hold_request:
                record["pending_hold_stop_requests"] = [*pending_requests, hold_request_id]
            commit_synced = not recovered_commit or new_hold_request
            if commit_synced:
                write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))
        _finish_slice_stop(path, run_slice, ended=ended, grace=grace, kill_grace=kill_grace, commit_synced=commit_synced)
    return True


def stop_command(
    path: Path, reason: str, *, check: Callable[[], bool] = lambda: True,
    verify_waiter: bool = True, signal_group: Callable[[int, int], None] | None = None,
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
        return _stop_slice_command(path, run_slice, reason, check=check,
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
                or (verify_waiter and not _waiter_matches_record(path, record)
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

    try:
        sent = stop_with_reason(
            path, reason, verify_group=verify_group, signal_group=signal_command, index_stop=verify_waiter and not use_pidfd,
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
    """Use the record modification time if the run has no end time."""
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
    if _has_saved_cgroup(raw) or "temp_owner" in raw:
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


class CompletionPaneWait(StrEnum):
    ALLOW = "allow the completion event to wait for input readiness"
    READY_NOW = "submit only when the pane can accept input now"


@dataclass
class OrphanReapResult:
    """Keep reaped run IDs and the completion events that must follow the admission lock."""

    run_ids: list[str] = field(default_factory=list)
    pending_completions: list[Path] = field(default_factory=list)

    def complete(self) -> None:
        for path in self.pending_completions:
            try:
                record = _read_record_if_present(path)
                if record:
                    try:
                        _send_result(path, record)
                    finally:
                        _remove_waiter_pin(record.get("waiter_pin", {}))
            except WaiterPinCleanupInterrupted:
                raise
            except (Exception, SystemExit) as error:
                if isinstance(error, WorkerLockTimeout):
                    _request_result_delivery(path, error.worker)
                print(f"detached_runs: {path.stem}: cannot send the result: {error}", file=sys.stderr)

def reap_orphan(path: Path) -> None:
    """Recover one run while keeping other records available for comparison."""
    if not _local_run_path(path):
        return
    record = worker_lifecycle.read_json_object(path)
    if not _is_run_record(record):
        return
    if record["status"] == "running" and _supervisor_alive(path, record):
        return
    with (path.parent / ".start.lock").open("a") as admission:
        fcntl.flock(admission, fcntl.LOCK_EX)
        result = _reap_orphans_locked(path.parent, only=path)
    result.complete()


def recover_lost_runs(run: Path) -> None:
    """Act on each run whose waiter died. Deliver an ended run, or say once that a running one is late."""
    runs = _runs_dir(str(run))
    if not _local_run_path(runs):
        return
    for marker in sorted(runs.glob("*" + COMMAND_ACTIVE_SUFFIX)):
        path = marker.with_suffix(".json")
        try:
            record = _read_record_if_present(path)
            if (record is None or record["status"] != "running" or record["pid"] <= 0
                    or _supervisor_alive(path, record) or _finish_can_run(path)):
                continue
            if _command_has_ended(record, record["pid"]):
                reap_orphan(path)
            elif "late_notice" not in record and not stop_committed(record):
                _send_late_notice(path, record)
        except (Exception, SystemExit) as error:
            print(f"detached_runs: {path.stem}: lost run recovery failed: {' '.join(str(error).splitlines())}",
                  file=sys.stderr)


def _finish_can_run(path: Path) -> bool:
    """The waiter saves the exit status, ends, and starts the finish step. Give that step time to end."""
    try:
        saved_at = path.with_suffix(".exit").stat().st_mtime
    except FileNotFoundError:
        return False
    return time.time() - saved_at < DETACHED_RUN_START_GRACE_SECS


def _send_late_notice(path: Path, record: RunRecord) -> None:
    """Tell the session that waits for the run. A parked worker does not wait, so its director hears it."""
    from scripts.message import send, session_send

    membership = staff.local_snapshot()
    reader = membership.by_id(staff.StaffId(record["staff_id"]))
    if reader is not None and base_kind(reader.kind) == "worker":
        reader = membership.parent_of(reader)
    if reader is None:
        return
    text = (f"The run program of {send.one_line(record['label'])} died. The result is late.\n"
            f"The command still runs. Its result arrives after the command ends, possibly with no exit status.\n"
            f"Run: {record['run_id']}\nLog: {record['log']}")
    result = send.send(send.parse(session_send.send_arguments(
        "--to", f"staff:{reader.id}", "--from", "detached-runs", "--summary", "Late result",
        "--key", f"late-result:{record['run_id']}", "--once-per-key", "--text", text, urgent=False)))
    if result.outcome not in ("sent", "queued", "kept", "skipped"):
        raise ValueError(f"late notice {result.outcome}: {result.detail}")
    with record_lock(path):
        current = _read_record(path)
        current["late_notice"] = True
        write_text_atomic(path, json.dumps(current, indent=2, sort_keys=True))


def reap_orphans(session_dir: str, worker: str = "") -> list[str]:
    """Recover results after the command and owned group processes end.

    Deliver the saved command status when available.
    The start lock serializes orphan scans.
    """
    runs = _runs_dir(session_dir)
    if not _local_run_path(runs):
        return []
    result = OrphanReapResult()
    if runs.is_dir():
        with (runs / ".start.lock").open("a") as admission:
            fcntl.flock(admission, fcntl.LOCK_EX)
            result = _reap_orphans_locked(runs, worker)
        result.complete()
    run = runs.parent
    if next(run.glob(".*.pending-done.json"), None) is not None:
        retry_done = cast(Callable[[Path, str], None], import_module("scripts.herdr.turn_end").retry_pending_done)
        retry_done(run, worker)
    if next(run.glob(".*.pass-notices.jsonseq"), None) is not None:
        retry_notices = cast(Callable[[Path, str], None], import_module("scripts.herdr.pass_notices").retry)
        retry_notices(run, worker)
    return result.run_ids


@contextlib.contextmanager
def _directory(name: str, parent: int | None = None) -> Generator[int]:
    descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _directory_identity(info: os.stat_result) -> str:
    return f"{info.st_dev}:{info.st_ino}"


def _restore_owner_access(directory: int) -> None:
    from scripts.lib import removal_guard

    device = os.fstat(directory).st_dev

    def needs_access(name: str, info: os.stat_result, child_mount: str) -> bool:
        if info.st_dev != device or child_mount != mount:
            raise OSError(errno.EXDEV, os.strerror(errno.EXDEV), name)
        return info.st_uid == os.geteuid() and info.st_mode & 0o700 != 0o700

    def restore(parent: int, name: str) -> None:
        cancellation.check()
        if sys.platform == "linux":
            # O_PATH opens even a mode 000 folder. Keep its identity through chmod.
            try:
                child = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)
            except (FileNotFoundError, NotADirectoryError):
                return
            try:
                info = os.fstat(child)
                if needs_access(name, info, removal_guard.mount_id(child)):
                    os.chmod(f"/proc/self/fd/{child}", stat.S_IMODE(info.st_mode) | 0o700)
            finally:
                os.close(child)
        else:
            with contextlib.suppress(FileNotFoundError):
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode) and needs_access(name, info, ""):
                    os.chmod(name, stat.S_IMODE(info.st_mode) | 0o700, dir_fd=parent, follow_symlinks=False)

    try:
        mount = removal_guard.mount_id(directory)
        with cancellation.deferred_stops():
            restore(directory, ".")
            for _, children, _, folder in os.fwalk(".", dir_fd=directory, follow_symlinks=False):
                cancellation.check()
                for name in children:
                    restore(folder, name)
    except removal_guard.Refused as error:
        raise OSError(str(error)) from error


def _remove_owned_directory(parent: int, name: str, identity: str, *, contents: bool) -> None:
    import shutil

    with _directory(name, parent) as directory:
        if _directory_identity(os.fstat(directory)) != identity:
            raise OSError(f"temporary directory identity changed: {name}")
        if contents:
            _restore_owner_access(directory)
            for entry in os.listdir(directory):
                if stat.S_ISDIR(os.stat(entry, dir_fd=directory, follow_symlinks=False).st_mode):
                    shutil.rmtree(entry, dir_fd=directory)
                else:
                    os.unlink(entry, dir_fd=directory)
        if _directory_identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != identity:
            raise OSError(f"temporary directory moved: {name}")
        os.rmdir(name, dir_fd=parent)


SHORT_TEMP_ROOT = "t"


def _command_temp_place(path: Path, record: RunRecord) -> tuple[Path, str]:
    """The parent and name of the command's temporary folder owner.

    A Unix socket path has a limit of 108 bytes. So the owner is a short name in the session folder,
    not the run record path. A record from before this rule keeps the owner beside the record.
    """
    from scripts.lib.session_folder import RUN

    if "temp_root" in record:
        return Path(record["temp_root"]), record.get("temp_name", "")
    if "temp_owner" in record:
        return path.parent, path.stem
    session = Path(record["session_dir"]).absolute()
    base = session.parent.parent if session.parent.name == RUN else session
    return base / SHORT_TEMP_ROOT, hashlib.sha256(record["run_id"].encode()).hexdigest()[:12]


def command_temp_folder(path: Path, record: RunRecord) -> Path:
    """The TMPDIR of the detached command."""
    root, name = _command_temp_place(path, record)
    return root / name / "tmp"


def _remove_command_temp(path: Path, record: RunRecord) -> None:
    """Use only the two directories that the launcher reserved under the record lock."""
    if "temp_owner" not in record:
        return
    root, name = _command_temp_place(path, record)
    if name in ("", ".", "..") or "/" in name or path.name != record["run_id"] + ".json":
        raise OSError("invalid temporary directory owner")
    with _directory(str(root)) as parent:
        try:
            with _directory(name, parent) as owner:
                if _directory_identity(os.fstat(owner)) != record["temp_owner"]:
                    raise OSError(f"temporary directory owner changed: {name}")
                if "temp_folder" in record:
                    with contextlib.suppress(FileNotFoundError):
                        _remove_owned_directory(owner, "tmp", record["temp_folder"], contents=True)
            _remove_owned_directory(parent, name, record["temp_owner"], contents=False)
        except FileNotFoundError:
            if os.path.lexists(root / name):
                raise


def prepare_command_temp(path: Path, record: RunRecord) -> None:
    """Reserve the command folder before admission. The caller holds the record lock."""
    if path.stem in (".", "..") or path.name != record["run_id"] + ".json":
        raise ValueError("invalid temporary directory owner")
    if "temp_owner" in record:
        raise FileExistsError(f"{path.stem} already owns a temporary directory")
    root, name = _command_temp_place(path, record)
    root.mkdir(0o700, parents=True, exist_ok=True)
    with _directory(str(root)) as parent:
        os.mkdir(name, 0o700, dir_fd=parent)
        try:
            record["temp_root"] = str(root)
            record["temp_name"] = name
            with _directory(name, parent) as owner:
                record["temp_owner"] = _directory_identity(os.fstat(owner))
                os.mkdir("tmp", 0o700, dir_fd=owner)
                with _directory("tmp", owner) as folder:
                    record["temp_folder"] = _directory_identity(os.fstat(folder))
                    os.fchmod(folder, 0o700)
            atomic_file.write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))
        except BaseException:
            _remove_command_temp(path, record)
            raise


def _finish_record_locked(path: Path, record: RunRecord, text: str) -> RunRecord:
    """The queue must own the result before the run can finish."""
    from scripts.direct import progress_history
    from scripts.message import send

    _remove_command_temp(path, record)
    identity = staff.StaffId(record["staff_id"])
    dispatch = record.get("pane_dispatch_id")
    if isinstance(dispatch, str) and dispatch and progress_history.worker_pass_stopped(path.parent.parent, identity, dispatch):
        record["after_stop"] = True
    queue_result = (partial(send.queue_run_result, run_stopped=True) if run_was_stopped(record)
                    else send.queue_run_result)
    with send.result_origin(path.parent.parent):
        if (dispatch or record.get("done_message_file")) and not record.get("after_stop"):
            link: send.LinkedResultPass | send.ResultWithoutLink = send.ResultWithoutLink.OUTSIDE_PASS
            if dispatch:
                link = send.LinkedResultPass(dispatch) if isinstance(dispatch, str) else send.ResultWithoutLink.UNKNOWN
            # A custom completion message can omit the exit status and log path.
            queue_result(identity, record["run_id"], text, result_pass=link,
                         result_details=resume_details(record) if record.get("done_message_file") else "")
        elif record.get("done_message_file"):
            verdict = result_verdict(record, command_result(record))
            queue_result(identity, record["run_id"], text, after_stop=True,
                         result_details=f"Result: {verdict}\nLog: {record['log']}")
        else:
            queue_result(identity, record["run_id"], text, after_stop=record.get("after_stop", False))
    record["status"] = "finished"
    return _write_record_locked(path, record)


def _reap_orphans_locked(runs: Path, worker: str = "", *, only: Path | None = None) -> OrphanReapResult:
    """Reap orphan records while the caller holds the runs-folder admission lock."""
    now = time.time()
    records: list[tuple[Path, RunRecord]] = []
    for path in sorted(runs.glob("*.json")):
        try:
            records.append((path, _read_record(path)))
        except (SystemExit, worker_lifecycle.WorkerStateUnreadable) as error:
            print(" ".join(str(error).splitlines()), file=sys.stderr)
    result = OrphanReapResult()
    queue = _run_state() / "detached-run-results"
    for path, raw in records:
        if (only is not None and path != only) or (worker and raw.get("worker") != worker):
            continue
        if raw["status"] == "finished":
            # Remove the old jobs so the folder finisher can exit.
            for suffix in (".delivery-job", ".json", ".signaled"):
                _remove_command_marker(queue / path.with_suffix(suffix).name)
            if raw.get("completion_pending") is True:
                try:
                    with record_lock(path):
                        record = _read_record(path)
                        if record.get("completion_pending") is True:
                            del record["completion_pending"]
                            write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))
                            print(f"detached_runs: {record['run_id']}: old pending result dropped", file=sys.stderr)
                except (OSError, ValueError, SystemExit) as error:
                    print(f"detached_runs: {path.stem}: cannot read or update the pending result: {error}", file=sys.stderr)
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
                stop_committed(raw) or raw.get("pending_hold_stop_requests")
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
                if not record.get("memory_limit_hit") and (exit_code := _saved_exit_status(path)) is not None:
                    record["exit_code"] = exit_code
                record["ended"] = "supervisor gone"
                text = _final_result(path, record)
                record = _finish_record_locked(path, record, text)
            result.pending_completions.append(path)
            result.run_ids.append(record["run_id"])
            path.with_suffix(".exit").unlink(missing_ok=True)
        except (OSError, ValueError, SystemExit) as error:
            print(" ".join(str(error).splitlines()), file=sys.stderr)
    return result


class CompletionReplay(StrEnum):
    HANDLED = "the completion event needs no replay"
    RETRY = "the completion event needs another read"
    CLOSE_PENDING = "the result is saved and the pane still needs to close"


_RUN_FILES = ("{}.log", "{}.supervisor", "{}.stop-staged", "{}.exit", "{}.command-active", "{}.signaled",
              "{}" + CONFIRMED_STOP_SUFFIX, "{}" + PENDING_STOP_SUFFIX,
              "{}" + process_stop.RUN_SLICE_RECORD_SUFFIX, "{}.json")
_RUN_LOCKS = (".{}.delivery.lock", ".{}.transport.lock", "{}.scope-stop.lock", "{}.finish-record.lock")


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
        reaped.complete()
    except OSError as error:
        print(f"detached_runs: could not finish old run results in {runs}: {error}", file=sys.stderr)
    if prune:
        try:
            _ = prune_finished(runs)
        except (OSError, ValueError, recorder_state.OldRecorderState) as error:
            print(f"detached_runs: could not prune finished runs in {runs}: {error}", file=sys.stderr)


def _prune_finished_locked(runs: Path) -> list[str]:
    from scripts.build_hold.override_guard import SharedStateWriteRefused

    pending: dict[staff.StaffId, set[str]] = {}
    removed: list[str] = []
    for pattern in ("*.supervisor", "*.log"):
        for log in runs.glob(pattern):
            if not log.with_suffix(".json").exists() and not _finished_within(log, {}):
                log.unlink(missing_ok=True)
    for path in sorted(runs.glob("*.json")):
        run_id = path.stem
        with record_lock(path):
            current = worker_lifecycle.read_json_object(path)
            if (current.get("run_id") != run_id or current.get("status") != "finished"
                    or current.get("stop_notice_id") or _finished_within(path, current)):
                continue
            if (_has_saved_cgroup(current) or "temp_owner" in current) and not _command_has_ended(
                    current, _integer(current.get("pid"))):
                continue
            if _is_run_record(current):
                record = cast(RunRecord, with_confirmed_detached_stop(path, current))
                if record.get("pane_dispatch_id"):
                    from scripts.message import send

                    identity = staff.StaffId(record["staff_id"])
                    if identity not in pending:
                        queue = send.queue_path(send.staff_queue_key(identity))
                        pending[identity] = {item["key"] for item in send.read_queue(queue) if item["key"]}
                    if "detached-run:" + run_id in pending[identity]:
                        continue
                if requests := record.get("hold_stop_requests"):
                    try:
                        _preserve_hold_stop_confirmations(requests)
                    except (OSError, SharedStateWriteRefused) as error:
                        print(f"detached_runs: kept {path}: could not copy hold stop confirmations: {error}",
                              file=sys.stderr)
                        continue
                try:
                    _remove_command_temp(path, record)
                except OSError as error:
                    print(f"detached_runs: kept {path}: {error}", file=sys.stderr)
                    continue
            elif "temp_owner" in current:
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


def _run_candidates(runs: Path, *, scan_records: bool, slice_units: Collection[str] = ()) -> set[Path]:
    """Find records that the reader must check.

    Read a record without an index when the live slice list names its unit.
    """
    paths: set[Path] = set()
    suffixes = _RUN_INDEX_SUFFIXES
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


def _command_can_still_run(path: Path, raw: dict[str, object]) -> bool:
    """Check whether the supervisor or its command can still run."""
    if raw.get("status") != "running":
        return False
    pid = _integer(raw.get("pid"))
    return (_run_is_pending(path, raw, lambda owner: detached_run_process.supervises(owner, path))
            or (pid > 0 and not _command_has_ended(raw, pid)))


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


class RunFinishTimeUnknown(Enum):
    UNRECORDED = "the run has no recorded finish time"


@dataclass(frozen=True)
class RunFinishedBefore:
    exclusive_bound: float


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
            argv = command if scope is None else scope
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


def _start_ended_before_its_run(path: Path) -> bool:
    """Tell if the start of an empty record ended and left no run. Return False without a full proof.

    The proof has three parts. No live supervisor names the record. No process holds the record lock.
    The start process in the file name is gone, or its number belongs to a process that started after the record.
    """
    name = RUN_ID.fullmatch(path.stem)
    supervisors = detached_run_process.supervisor_records()
    if (name is None or isinstance(supervisors, detached_run_process.ProcessTableUnavailable)
            or path.resolve() in supervisors):
        return False
    lock = path.with_suffix(".record.lock")
    with run_file_lock(path, lock, blocking=False, create=False) as claimed:
        if not claimed and lock.exists():
            return False
        starter = process_start.process_start(int(name["pid"]))
        if isinstance(starter, process_start.Started):
            return staff.session_started_at(starter.start).timestamp() > path.stat().st_mtime
        return isinstance(starter, (process_start.Gone, process_start.Zombie))


def _detached_execution_blocker(runs: Path) -> unit_runs.RunExecutionBlocker | unit_runs.NoRunExecutionBlocker:
    for path in _run_record_paths(runs):
        raw = worker_lifecycle.read_json_object(path)
        if not raw and not path.exists():
            continue
        if not raw and _start_ended_before_its_run(path):
            continue
        status = raw.get("status")
        if status not in ("running", "finished"):
            return unit_runs.RunExecutionBlocker(f"{path.name}: the detached command state is unavailable")
        pid = _integer(raw.get("pid"))
        if ((status == "running" and not _orphaned(path, raw, time.time()))
                or (stop_committed(raw) and not _command_has_ended(raw, pid))):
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
                                 ) -> LiveRunEvidence:
    """Read each live record once and identify the workers affected by read errors."""
    if not folders:
        return LiveRunEvidence((), ())
    supervisors = detached_run_process.supervisor_records()
    named: dict[Path, set[Path]] = {}
    found: list[RunRecord] = []
    errors: list[LiveRunReadError] = []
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
                directory, scan_records=scan_records, slice_units=slice_units)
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
    if not stop_committed(raw) and path.with_suffix(PENDING_STOP_SUFFIX).exists():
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
    return ((stop_committed(raw) or raw.get("waiter_stop_requested") is True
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
            owned = owns(raw)
            pending = (bool(legacy_owners) or owned) and _run_is_pending(path, raw, lambda pid: supervises(pid, path))
            if pending:
                if legacy_owners:
                    found.extend(cast(RunRecord, cast(object, {**raw, "staff_id": member})) for member in legacy_owners)
                else:
                    found.append(cast(RunRecord, cast(object, raw)))
        except (OSError, ValueError) as error:
            errors.append(LiveRunReadError(path, error, affected))
    return LiveRunEvidence(tuple(found), tuple(errors))


def resume_context(runs: Path, worker: str) -> str:
    """Name live commands and saved exits for a resumed worker."""
    return "\n".join(_resume_run_context(runs, record) for record in live_runs(runs, worker))


def resume_context_for_staff(runs: Path, worker: staff.StaffId) -> tuple[str, ...]:
    """Include saved exits whose waiter can no longer finish them."""
    pending = {record["run_id"]: record for record in live_runs_for_staff(runs, frozenset({worker}))}
    for record in _registered_runs(runs, worker):
        if (record["staff_id"] == worker and record["status"] == "running"
                and (runs / f"{record['run_id']}.exit").exists()):
            _ = pending.setdefault(record["run_id"], record)
    return tuple(_resume_run_context(runs, record) for record in pending.values())


def _resume_run_context(runs: Path, record: RunRecord) -> str:
    """Report a saved exit even when finish cannot load."""
    path = runs / f"{record['run_id']}.json"
    log = record["log"]
    command = shlex.join(["cat", "--", str(path), log])
    if record.get("memory_limit_hit"):
        result = command_result(record)
        return (f"Detached run {record['run_id']} saved {_exit_words(result)}. "
                f"Result: {result_verdict(record, result)}. Log: {log}. Read it with: `{command}`.")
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


SCOPE_REFUSAL = "detached_runs: Use systemd-run with --scope before the command. Use full option names."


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
    """Require a scope when systemd-run is the program."""
    index = _command_program_index(command)
    if index < len(command) and command[index].startswith("-"):
        return any("systemd-run" in argument for argument in command[index:])
    return (index < len(command) and Path(command[index]).name == "systemd-run"
            and _scope_wrapper(command[index:]) is None)


def command_memory_max(command: list[str]) -> int:
    """Only the queue entry points in this checkout own their memory budget."""
    scripts = Path(__file__).resolve().parents[1]
    python = command[0] == str(scripts / "lib/py") or re.fullmatch(r"python(?:[0-9.]+)?", Path(command[0]).name)
    if (command[:2] == ["bash", str(scripts / "direct/verify.sh")]
            or (python and command[1:3] == [str(scripts / "copies/copies.py"), "run"])
            or (python and command[1:2] == [str(scripts / "production/hand_made.py")])):
        return 0
    ceiling = conf.read("detached_runs").whole("command.memory_max_gib") * GIB
    wrapper = _scope_wrapper(command[_command_program_index(command):])
    return _scope_bytes(wrapper.memory_max, ceiling) if wrapper else ceiling


def _scope_bytes(value: str, ceiling: int) -> int:
    match = re.fullmatch(r"([0-9]+(?:[.][0-9]+)?)([KMGT]?)", value)
    if not match:
        return ceiling
    shift = 10 * ("", "K", "M", "G", "T").index(match.group(2))
    size = Decimal(match.group(1)) * (1 << shift)
    return max(1, min(ceiling, int(size)))


def _place_command_in_run_slice(command: list[str], memory_max: int = 0) -> list[str]:
    """Keep a direct systemd-run scope wrapper inside the caller's run slice."""
    index = _command_program_index(command)
    wrapper = _scope_wrapper(command[index:])
    if wrapper is None:
        return command
    scope = index + wrapper.scope_index
    user = [] if wrapper.user else ["--user"]
    inherit = [] if wrapper.has_slice else ["--slice-inherit"]
    end = index + wrapper.options_end
    return [*command[:scope], *user, "--scope", *inherit, *command[scope + 1:end],
            *process_stop.scope_memory_args(memory_max), *command[end:]]


def _verify_command_pin(command: list[str]) -> verify_script_pin.VerifyScriptPin | verify_script_pin.UnpinnedVerify:
    pin = verify_script_pin.from_code_root(Path(__file__).resolve().parents[2])
    if isinstance(pin, verify_script_pin.VerifyScriptPin):
        if command[:2] == ["bash", str(pin.repository / verify_script_pin.VERIFY_ENTRY)]:
            return pin
    return verify_script_pin.UnpinnedVerify.NO_PIN


def _waiter_entry(source: Path) -> list[str]:
    return [str(source / "scripts/lib/py"), str(source / "scripts/agents/detached_runs.py")]


# List 3091: old waiters import this function before they start the current finisher.
def _finish_launch_arguments(source: Path, record: Path | None = None, *, watch: bool = False) -> list[str]:
    del watch
    if record is None:
        return [sys.executable, "-c", "pass"]
    return [*_waiter_entry(source), "finish", str(record)]


def _launch_supervisor(record: Path, log: IO[str], cwd: str, *,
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
    policy = command_scope(current, environment)
    prefix = scope_prefix(Path(current["log"]), policy, kind=DetachedRunKind(current.get("kind", "detect")))
    plain = command_to_exec(current, record, environment, [], pin=pin)
    scoped = _place_command_in_run_slice(plain, policy.memory_max)
    launch_args = [str(script.with_name("detached_wait.sh")), str(record), "0.05"]
    environment["DETACHED_WAIT_SIGNAL"] = str(record.with_suffix(".signaled"))
    # The waiter and the admission stub load no locale. Each gives the caller's LC_ALL back before its exec.
    environment[WAIT_LOCALE] = f"set:{environment['LC_ALL']}" if "LC_ALL" in environment else "unset"
    environment["LC_ALL"] = "C"
    # The workload waits for admission before it can exec the requested command.
    if isinstance(policy, LimitedScope):
        # If systemd refuses a property, the waiter can only report the failure.
        plain = ["/bin/sh", "-c", "echo 'detached_runs: cannot start the limited scope' >&2; exit 125"]
    return _start_waiter(record, log, cwd, environment, launch_args, source, prefix, plain, scoped, scope, pin)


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
export TMPDIR="$UNIT_DETACHED_TEMP"
export TEMP="$TMPDIR" TMP="$TMPDIR"
unset UNIT_DETACHED_TEMP
shift 3
exec "$@" </dev/null >>"$log" 2>&1
"""


def _start_waiter(record: Path, log: IO[str], cwd: str, environment: dict[str, str], launch_args: list[str],
                  source: Path, prefix: list[str], plain: list[str], scoped: list[str],
                  scope: process_stop.ScopeUnit, pin: verify_script_pin.VerifyScriptPin | None) -> subprocess.Popen[bytes]:
    with contextlib.ExitStack() as stack:
        observed, report = os.pipe()
        release, admit = os.pipe()
        watch, done = os.pipe()
        reader = stack.enter_context(os.fdopen(observed, "rb", buffering=0))
        writer = stack.enter_context(os.fdopen(admit, "wb", buffering=0))
        watch_end = stack.enter_context(os.fdopen(watch, "rb"))
        with (os.fdopen(report, "wb") as report_end, os.fdopen(release, "rb") as release_end,
              os.fdopen(done, "wb") as done_end):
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
            environment["DETACHED_FINISH_COMMAND"] = shlex.join(
                ["/bin/sh", "-c", 'cd / && exec "$@"', "finish", *_finish_launch_arguments(source, record)])
            process = subprocess.Popen(launch_args, stdin=subprocess.DEVNULL,
                                       stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                                       cwd=cwd, env=environment,
                                       pass_fds=(report_end.fileno(), release_end.fileno(),
                                                 watch_end.fileno(), done_end.fileno()))
        try:
            if _admit_waiter(record, process.pid, scope, pin, reader, writer):
                # The waiter closes the pipe on exit. A signal creates an empty file while the command still runs.
                from threading import Thread

                monitor = subprocess.Popen(
                    ["/bin/sh", "-c", STOP_WATCH, "stop-watch", environment["DETACHED_WAIT_SIGNAL"], *_waiter_entry(source),
                     "stop-waiter-command", str(record)], stdin=watch, stdout=log, stderr=subprocess.STDOUT,
                    cwd="/", env=_run_environment(), start_new_session=True)
                Thread(target=monitor.wait, daemon=True).start()
                with record_lock(record):
                    current = _read_record(record)
                    prepare_command_temp(record, current)
                    try:
                        _ = writer.write(b"go\n")
                    except OSError:
                        _remove_command_temp(record, current)
                        raise
                return process
            if pin:
                raise PinnedSupervisorStartFailed("the waiter did not accept the Verify script copy")
            return process
        except (OSError, PinnedSupervisorStartFailed):
            try:
                if command_group(record) is not None:
                    _ = stop_command(record, "the supervisor could not start", verify_waiter=False)
            finally:
                # The waiter writes its exit file before it exits. Remove the file only after that write.
                writer.close()
                _ = process.wait(timeout=DETACHED_RUN_START_GRACE_SECS)
            raise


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
        return True
    return False


class PinnedSupervisorStartFailed(RuntimeError):
    """The launcher did not confirm that it owns the script copy."""


def _launch_pinned_supervisor(record: Path, log: IO[str], cwd: str,
                              pin: verify_script_pin.VerifyScriptPin) -> subprocess.Popen[bytes]:
    """Accept the script copy before the workload can start."""
    return _launch_supervisor(record, log, cwd, pin=pin)


def _launch_start_cleanup(runs: Path, reaped: OrphanReapResult, stream: IO[str], source: Path) -> None:
    """Send orphan results outside admission. Prune old records in a separate process."""
    from threading import Thread

    with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
        _complete_start_cleanup(runs, reaped, prune=False)
    try:
        run_id = Path(cast(str, stream.name)).stem
        if not any(path.stem != run_id for path in runs.iterdir() if path.suffix in {".json", ".supervisor", ".log"}):
            return
        script = source / "scripts/agents/detached_runs.py"
        command = [str(script.parents[1] / "lib/py"), str(script), "reap", "--session-dir", str(runs.parent),
                   "--start-cleanup", "prune"]
        environment = {key: value for key, value in _run_environment().items()
                       if key not in verify_script_pin.PIN_ENV and key != "VERIFY_PY_ENTRY"}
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


def _new_supervisor_log(runs: Path, owner: str) -> IO[str]:
    """Create the supervisor log of a new run ID in the form of RUN_ID.

    The ID of an earlier run would replace the record of that run.
    """
    while True:
        run_id = f"{time.strftime('%Y%m%dT%H%M%S')}-{os.getpid()}-{secrets.token_hex(2)}{owner}"
        with contextlib.suppress(FileExistsError):
            return (runs / f"{run_id}.supervisor").open("x", encoding="utf-8")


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
    reaped = OrphanReapResult()
    cleanup_log: IO[str] | None = None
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
            cleanup_log = _new_supervisor_log(runs, f"@{identity}" if isinstance(target, PaneRunSeat) else "")
            supervisor_log = Path(cleanup_log.name)
            run_id = supervisor_log.stem
            record_path = runs / f"{run_id}.json"
            log_path = runs / f"{run_id}.log"
            reaped = _reap_orphans_locked(runs)
            pin = _verify_command_pin(command)
            if isinstance(pin, verify_script_pin.VerifyScriptPin):
                finish_source = pin.repository
            record: RunRecord = {
                "run_id": run_id, "status": "running", "session_dir": session_dir, "worker": name,
                "staff_id": identity, "label": label, "command": command,
                "kind": kind.value,
                "log": str(log_path), "started_at": time.time(), "pid": 0,
                "director_dir": director_dir, "done_message_file": done_file,
                "shell_waiter": True, "finish_source_root": str(finish_source),
            }
            if process_stop.user_scope_available(environment):
                record["command_memory_max"] = 0 if isinstance(pin, verify_script_pin.VerifyScriptPin) else command_memory_max(command)
            else:
                record["command_memory_max"] = "off"
            if item is not None:
                record["item"] = item.payload()
            if isinstance(target, DirectorCaller):
                record["pane_dispatch_id"] = ""
            else:
                from scripts.direct import progress_history

                dispatch = progress_history.active_dispatch(identity, Path(session_dir))
                if isinstance(dispatch, progress_history.ActiveDispatchUnavailable):
                    record["pane_dispatch_id"] = {"unavailable": dispatch.reason}
                elif dispatch.after_stop:
                    record["pane_dispatch_id"] = ""
                    record["after_stop"] = True
                elif isinstance(dispatch, progress_history.ActiveDispatch):
                    record["pane_dispatch_id"] = dispatch.instance_id
                else:
                    record["pane_dispatch_id"] = ""
            with record_lock(record_path):
                write_text_atomic(record_path, json.dumps(record, indent=2, sort_keys=True))
            try:
                log_path.touch()
                if isinstance(pin, verify_script_pin.VerifyScriptPin):
                    supervisor = _launch_pinned_supervisor(record_path, cleanup_log, cwd, pin)
                else:
                    supervisor = _launch_supervisor(record_path, cleanup_log, cwd)
            except (OSError, PinnedSupervisorStartFailed, subprocess.TimeoutExpired) as error:
                with record_lock(record_path), cancellation.deferred_stops():
                    for pattern in _RUN_FILES:
                        cancellation.check()
                        path = runs / pattern.format(run_id)
                        if path != supervisor_log:
                            path.unlink(missing_ok=True)
                    for pattern in _RUN_LOCKS:
                        cancellation.check()
                        process_stop.remove_idle_run_lock(runs / pattern.format(run_id))
                print(error, file=cleanup_log)
                print(f"detached_runs: {error}; see {supervisor_log}", file=sys.stderr)
                if isinstance(pin, verify_script_pin.VerifyScriptPin):
                    return PINNED_SUPERVISOR_START_FAILED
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
                print(f"detached_runs: the supervisor accepted Verify, but its PID could not be saved: {error}; see {supervisor_log}",
                      file=sys.stderr)
                return PINNED_SUPERVISOR_PID_WRITE_FAILED
        if isinstance(target, DirectorCaller):
            from scripts.lib import build_steps

            try:
                argv = command[_command_program_index(command):]
                tail = _scope_command_tail(argv) or argv
                if build_steps.runs_tests(tail):
                    from scripts.direct import item_steps

                    phase = str(getattr(args, "phase_id", "") or environment.get("UNIT_PHASE_ID", ""))
                    item_steps.gate_started(Path(session_dir), tail, phase, run_id, record["started_at"], name,
                                            item=item.item if item is not None else "")
            except (Exception, SystemExit) as error:
                print(f"detached_runs: {run_id}: {' '.join(str(error).splitlines())}", file=sys.stderr)
        destination = ("the result goes directly to the director" if record.get("after_stop")
                       else "its result arrives as your next message")
        print(f"run {run_id} started detached for {name} (pid {supervisor.pid}, log {log_path}); {destination}", flush=True)
    finally:
        if cleanup_log is not None:
            with cleanup_log:
                _launch_start_cleanup(runs, reaped, cleanup_log, finish_source)
    return 0


def _cut_line(line: str) -> str:
    limit = conf.read("detached_runs").whole("result_line_chars")
    if len(line) <= limit:
        return line
    return f"{line[:limit]} [cut: {len(line) - limit} more characters]"


def _tail(path: Path, count: int, budget: int) -> list[str]:
    """Keep the latest lines within the message budget. Collapse repeated queue waits."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    collapsed: list[str] = []
    for line in lines:
        if (collapsed and line.startswith("still waiting for ")
                and collapsed[-1].startswith("still waiting for ")):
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


def _last_log_line(log: str) -> str:
    """Read the last line with text in the run log, or '' when the log is unreadable."""
    try:
        text = Path(log).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = [line for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


class RunEnd(Enum):
    STOPPED = "a stop reason is saved"
    MEMORY_LIMIT = "the command reached its memory limit"
    CLEANUP_FAILED = "the cleanup of the run failed"
    REPLACED = "a newer call replaced the run"
    ENDED = "the exit status tells the result"


def run_end(record: CommandRunRecord, result: CommandResult) -> RunEnd:
    """The first cause that applies tells how the run ended."""
    if record.get("stop_reason"):
        return RunEnd.STOPPED
    if record.get("memory_limit_hit"):
        return RunEnd.MEMORY_LIMIT
    if record.get("scope_error"):
        return RunEnd.CLEANUP_FAILED
    if isinstance(result, CompletedCommand) and result.code == SUPERSEDED_STATUS:
        return RunEnd.REPLACED
    return RunEnd.ENDED


def run_was_stopped(record: RunRecord) -> bool:
    """A person or a program stopped the run, or a newer call replaced it. A signal to the waiter is no such stop."""
    return (run_end(record, command_result(record)) in (RunEnd.STOPPED, RunEnd.REPLACED)
            and not record.get("waiter_signaled"))


def result_verdict(record: CommandRunRecord, result: CommandResult) -> str:
    from scripts.lib import run_result

    exit_code = result.code if isinstance(result, CompletedCommand) else result
    end = run_end(record, result)
    if end is RunEnd.STOPPED:
        verdict = f"STOPPED ({_exit_words(result)})"
    elif end is RunEnd.MEMORY_LIMIT:
        verdict = f"FAIL (stopped at the memory limit of {_integer(record.get('command_memory_max')) / GIB:g} GiB)"
    elif end is RunEnd.CLEANUP_FAILED:
        verdict = f"FAIL (cleanup; {_exit_words(result)})"
    elif end is RunEnd.REPLACED:
        verdict = "SUPERSEDED (exit 76)"
    elif isinstance(exit_code, SupervisorLost):
        verdict = ORPHAN_VERDICT
    elif exit_code == 0 and _last_log_line(record['log']).startswith(run_result.NO_TESTS_PREFIX):
        verdict = "NO TESTS (exit 0; no test ran, not a pass)"
    elif exit_code == 0:
        verdict = "PASS (exit 0)"
    elif exit_code == TREE_CHANGED_STATUS:
        verdict = "CANCELLED (exit 77)"
    else:
        verdict = f"FAIL (exit {exit_code})"
    return verdict


def result_text(record: CommandRunRecord, result: CommandResult) -> str:
    verdict = result_verdict(record, result)
    exit_code = result.code if isinstance(result, CompletedCommand) else result
    stop_reason = record.get("stop_reason", "")
    heading = "Run ended with no result" if isinstance(exit_code, SupervisorLost) else "Run finished"
    lines = [f"{heading}: ", f"Result: {verdict}", f"Log: {record['log']}"]
    memory_stop = record.get("memory_limit_hit") and not stop_reason
    if memory_stop:
        lines.insert(2, "A command that needs more memory goes through the build queue: /build:hand_made.")
    if stop_reason:
        lines.append(f"Stop reason: {stop_reason}")
    if record.get("ended") == "supervisor gone":
        lines.append(WAITER_LOSS_NOTE)
    if record.get("slice_leftovers"):
        lines.append("Cleanup stopped the processes that remained in the run slice.")
    if error := record.get("scope_error"):
        lines.append(f"Cleanup error: {error}")
    if not memory_stop and exit_code == SUPERSEDED_STATUS:
        lines.append(SUPERSEDED_INSTRUCTION)
    cancellation = ""
    if not memory_stop and exit_code == TREE_CHANGED_STATUS:
        lines.append(TREE_CHANGED_INSTRUCTION)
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


class ResultPassOwnership(Enum):
    CURRENT = "the result belongs to the current pass"
    OTHER_PASS = "the result belongs to another pass or run folder"
    OUTSIDE_PASS = "the result does not belong to a pass"
    UNKNOWN = "the result's pass ownership is unknown"


def result_pass_ownership(record: CommandRunRecord, worker: staff.StaffRow, run: Path,
                          passed: dict[str, object]) -> ResultPassOwnership:
    """Use the same ownership decision for submission and restore."""
    if record["staff_id"] != worker.id:
        return ResultPassOwnership.OTHER_PASS
    instance = passed.get("instance_id")
    linked = record.get("pane_dispatch_id")
    if Path(record["session_dir"]).resolve() != run.resolve():
        from scripts.direct import progress_history
        from scripts.herdr import worker_panes

        current = progress_history.recorded_dispatch_run(worker.id)
        if (not isinstance(linked, str) or not linked or linked != instance
                or not isinstance(current, progress_history.RecordedDispatchRun)
                or current.directory.resolve() != run.resolve()
                or worker_panes.worker_pass(worker, run).get("instance_id") != linked):
            return ResultPassOwnership.OTHER_PASS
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


def matching_finished_result(worker: staff.StaffRow, run: Path, passed: dict[str, object],
                             run_id: str) -> CommandRunRecord | None:
    """Check the saved result against the worker and its current pass under the worker lock."""
    if not run_id or Path(run_id).name != run_id:
        return None
    try:
        record = read_detached_record_if_present(run / DETACHED_RUNS_DIR / (run_id + ".json"))
    except SystemExit:
        return None
    if (record is None or record["status"] != "finished" or not record.get("pane_dispatch_id")
            or record.get("pane_dispatch_id") != passed.get("instance_id")
            or result_pass_ownership(record, worker, run, passed) is not ResultPassOwnership.CURRENT):
        return None
    return record


def waiting_worker_result(worker: staff.StaffRow, run: Path, passed: dict[str, object], *, run_id: str = "") -> bool:
    from scripts.direct import progress_history
    from scripts.message import send

    current = progress_history.recorded_dispatch_run(worker.id)
    if not isinstance(current, progress_history.RecordedDispatchRun) or current.directory.resolve() != run.resolve():
        return False
    owner = send.staff_queue_key(worker.id)
    for entry in send.read_queue(send.queue_path(owner)):
        key = entry["key"] or ""
        if (send.worker_result_unread(entry) and entry["to"] == owner and key.startswith("detached-run:")
                and (not run_id or key == f"detached-run:{run_id}")
                and ("result_pass" not in entry or entry["result_pass"] == passed.get("instance_id"))
                and matching_finished_result(worker, run, passed, key.removeprefix("detached-run:")) is not None):
            return True
    return False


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


class WorkerLockTimeout(TimeoutError):
    """The parked result needs another attempt after the worker lock opens."""

    def __init__(self, worker: staff.StaffId) -> None:
        super().__init__("worker lock timed out")
        self.worker: staff.StaffId = worker


class ResultWake(Enum):
    AFTER_UNLOCK = "The worker lock owns the delivery request."


def _restore_result_pane(path: Path, record: RunRecord, member: staff.StaffRow, membership: staff.StaffSnapshot,
                         locks: contextlib.ExitStack) -> str | ResultWake:
    """Resume only a worker that parked for this pass."""
    from scripts.direct import progress_history
    from scripts.herdr import worker_panes

    run = path.parent.parent
    parent = membership.parent_of(member)
    if parent is None:
        return "the worker has no parent"
    if not progress_history.parked_worker_pass(
            worker_panes.worker_pass(member, run, record=membership)):
        return ""
    # The park guard only tries the transport lock. It releases it before the turn hook releases the worker lock.
    deadline = time.monotonic() + conf.read("staff").number("operation_lock_seconds")
    hold = locks.enter_context(worker_panes.worker_lock(
        parent.id, staff.WorkerName.parse(member.name), blocking=True, deadline=deadline))
    if isinstance(hold, worker_panes.Kept):
        raise WorkerLockTimeout(member.id)
    passed = worker_panes.worker_pass(member, run)
    if not progress_history.parked_worker_pass(passed):
        return ""
    if not waiting_worker_result(member, run, passed, run_id=record["run_id"]):
        return ""
    stage = result_submission_pass(passed)
    if (not isinstance(stage, ResultSubmissionPass)
            or result_pass_ownership(record, member, run, passed) is not ResultPassOwnership.CURRENT):
        return "the parked pass changed"
    if failure := resume_result_worker(member, hold, run, stage):
        return failure
    worker_panes.wake_worker_results(hold, member.id)
    return ResultWake.AFTER_UNLOCK


def resume_result_worker(member: staff.StaffRow, hold: worker_panes.WorkerLockHold, run: Path,
                         stage: ResultSubmissionPass) -> str:
    """Resume the verified pass under the worker lock. Return the failure reason or an empty string."""
    from scripts.herdr import worker_panes

    worker = import_module("scripts.production.worker")
    restore = cast(Callable[[staff.StaffRow, staff.StaffId, worker_panes.WorkerLockHold], Literal[True] | str],
                   worker.restore_parked_worker)
    clear = cast(Callable[[staff.StaffRow, worker_panes.ParkWaitingPass], bool], worker.clear_result_park)
    restored = restore(member, hold.parent, hold)
    if isinstance(restored, str):
        return restored
    if not clear(member, worker_panes.ParkWaitingPass(run, stage.instance, stage.completion)):
        return "the parked pass changed"
    return ""


def result_message(record: CommandRunRecord, result: CommandResult) -> str:
    done_file = record["done_message_file"]
    if done_file and result == CompletedCommand(0) and not record.get("stop_reason") and not record.get("memory_limit_hit"):
        recovery = f"\n{WAITER_LOSS_NOTE}" if record.get("ended") == "supervisor gone" else ""
        try:
            text = Path(done_file).read_text(encoding="utf-8", errors="replace")
            return text.rstrip("\n") + recovery if recovery else text
        except OSError as error:
            return (f"Run finished: {record['label']}\nResult: PASS (exit 0)\n"
                    + f"(done message {done_file} unreadable: {error})" + recovery)
    return result_text(record, result)


def _worker_result_message(record: RunRecord, result: CommandResult) -> str:
    return f"Detached run: {record['run_id']}\n" + result_message(record, result)


def _request_result_delivery(path: Path, worker: staff.StaffId) -> None:
    from scripts.message import send

    try:
        _ = send.request_result_delivery(worker, run_id=path.stem)
    except (Exception, SystemExit) as error:
        print(f"detached_runs: {path.stem}: result queued but wake failed: {error}", file=sys.stderr)


def retry_pane_change(reason: str, start: float) -> bool:
    """Give a changing pane two seconds to settle. The caller must release the worker lock first."""
    from scripts.herdr import worker_panes

    remaining = start + 2.0 - time.monotonic()
    if remaining <= 0 or not isinstance(reason, worker_panes.PaneTransition):
        return False
    time.sleep(min(0.2, remaining))
    return True


def resume_details(record: CommandRunRecord) -> str:
    return f"{_exit_words(command_result(record))}\nLog: {record['log']}"


def _send_result(path: Path, record: RunRecord, *, retry: bool = False) -> None:
    wake_after_unlock = False
    start = time.monotonic()
    while True:
        failure = ""
        with contextlib.ExitStack() as locks:
            if record.get("pane_dispatch_id") and not record.get("after_stop"):
                try:
                    _ = locks.enter_context(run_file_lock(path, path.with_name(f".{path.stem}.transport.lock")))
                    membership = staff.snapshot()
                    member = membership.by_id(staff.StaffId(record["staff_id"]))
                    if member is not None and base_kind(member.kind) == "worker":
                        reason = _restore_result_pane(path, record, member, membership, locks)
                        if reason is ResultWake.AFTER_UNLOCK:
                            wake_after_unlock = True
                        else:
                            failure = reason
                except WorkerLockTimeout:
                    raise
                except (Exception, SystemExit) as error:
                    failure = f"cannot restore the parked worker: {error}"
        if wake_after_unlock or not retry_pane_change(failure, start):
            break
    if failure:
        from scripts.message import send

        failure = " ".join(failure.splitlines())
        print(f"detached_runs: {path.stem}: {failure}", file=sys.stderr)
        try:
            _ = send.report_resume_failure(staff.StaffId(record["staff_id"]), record["run_id"], failure,
                                           resume_details(record))
        except (Exception, SystemExit) as error:
            print(f"detached_runs: {path.stem}: director notice failed: {error}", file=sys.stderr)
    if wake_after_unlock:
        return
    if retry and not failure:
        from scripts.message import send

        send.request_queued_run_result(staff.StaffId(record["staff_id"]), record["run_id"])
    else:
        _request_result_delivery(path, staff.StaffId(record["staff_id"]))


def _command_slice_unit(run_id: str) -> str:
    slice_id = run_id.partition("@")[0].replace("-", "")
    return f"builds-detached-{slice_id}.slice"


def _command_scope_unit(kind: str, run_id: str) -> process_stop.ScopeUnit:
    scope_id = run_id.partition("@")[0]
    return process_stop.ScopeUnit(_command_slice_unit(run_id), f"detached-{kind}-{scope_id}.scope")


class UnrestrictedCommand(Enum):
    NO_SCOPE = "off"
    QUEUE_SCOPE = "queue"

    @property
    def memory_max(self) -> int:
        return 0


@dataclass(frozen=True)
class LimitedScope:
    memory_max: int


type CommandScope = UnrestrictedCommand | LimitedScope


def command_scope(record: CommandRunRecord, environment: Mapping[str, str]) -> CommandScope:
    """A waiter without a saved decision uses the host scope without a limit."""
    if "command_memory_max" not in record:
        return host_scope(environment)
    maximum = record["command_memory_max"]
    if maximum == "off":
        return UnrestrictedCommand.NO_SCOPE
    return LimitedScope(maximum) if maximum else UnrestrictedCommand.QUEUE_SCOPE


def host_scope(environment: Mapping[str, str]) -> UnrestrictedCommand:
    return UnrestrictedCommand.QUEUE_SCOPE if process_stop.user_scope_available(environment) else UnrestrictedCommand.NO_SCOPE


def scope_prefix(log: Path, policy: CommandScope | Mapping[str, str], *,
                 kind: DetachedRunKind = DetachedRunKind.DETECT) -> list[str]:
    """Start the command in its own slice when a scope is available."""
    if isinstance(policy, Mapping):
        policy = host_scope(policy)
    if policy is UnrestrictedCommand.NO_SCOPE:
        return []
    memory_max = policy.memory_max
    scope = _command_scope_unit(kind, log.stem)
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--expand-environment=no",
            *process_stop.scope_memory_args(memory_max), *process_stop.scope_slice_args(scope.slice, environment={}),
            f"--unit={scope.unit}",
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
            policy = command_scope(record, environment)
            prefix = [] if unscoped and not isinstance(policy, LimitedScope) else scope_prefix(
                Path(record["log"]), policy, kind=kind)
            _ = record.pop("copies_source_released", None)
            _ = record.pop("scope_attempted", None)
            if prefix:
                record["scope_attempted"] = True
            record.update(pid=waiter, supervisor_started=owner.start, completion_after_slice_cleanup=True,
                          command_pid=os.getpid(), command_group=os.getpgrp(), command_started=started.start)
            _ = atomic_file.create_text_atomic(path.with_suffix(COMMAND_ACTIVE_SUFFIX), "")
            if "temp_owner" not in record:
                prepare_command_temp(path, record)
            else:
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
        command = prefix + _place_command_in_run_slice(command, _integer(record.get("command_memory_max")))
    _ = environment.pop(process_stop.DETACHED_SLICE_ENV, None)
    environment["PYTHONPATH"] = startup_pythonpath(environment.get("PYTHONPATH", ""))
    environment.update({
        "UNIT_DETACHED_RUN": "1",
        "UNIT_RUN_DIR": record["session_dir"],
        "UNIT_TEAM_ROLE": record["worker"].rsplit("-", 1)[-1],
        "UNIT_DETACHED_RECORD": str(path.resolve()),
        "BUILDLOG_OWNER_STAFF_ID": record["staff_id"],
    })
    folder = str(command_temp_folder(path.resolve(), record))
    _ = environment.setdefault(process_stop.DETACHED_OUTER_TEMP_ENV, environment.get("TMPDIR", ""))
    if "temp_owner" in record:
        environment.update(TMPDIR=folder, TEMP=folder, TMP=folder)
    else:
        environment["UNIT_DETACHED_TEMP"] = folder
    if "item" in record:
        from scripts.copies.copies import item_environment

        environment.update(item_environment(_recorded_item(record["item"])))
    return command


def _saved_exit_status(path: Path) -> int | None:
    try:
        text = path.with_suffix(".exit").read_text().strip()
    except FileNotFoundError:
        return None
    if not text:
        # The waiter creates the file before it writes the status.
        return None
    if not text.isascii() or not text.isdecimal() or len(text) > 3 or int(text) > 255:
        raise ValueError(f"{path.stem}: invalid command exit status")
    return int(text)


def _final_result(path: Path, record: RunRecord) -> str:
    """Both finish paths hold the record lock and have confirmed that the slice is empty."""
    if _integer(record.get("command_memory_max")) and not record.get("memory_limit_hit") and (scope := record.get("command_slice")):
        try:
            hit = process_stop.slice_memory_kill(scope)
        except (OSError, ValueError) as error:
            print(f"detached_runs: {path.stem}: cannot read memory.events: {error}", file=sys.stderr)
        else:
            if hit:
                record["memory_limit_hit"] = True
                if record.get("exit_code") == 0:
                    record["exit_code"] = 137
                write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))
    return _worker_result_message(record, command_result(record))


def _checkpoint_command_exit(path: Path, exit_code: int) -> RunRecord:
    """Save the exit status and any cleanup that must finish before delivery."""
    with record_lock(path):
        record = _read_record(path)
        if record["status"] == "finished" or "finished_at" in record:
            return record
        updated = record.copy()
        if not record.get("memory_limit_hit"):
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
        committed = stop_committed(record)
        if not (committed or record.get("slice_cleanup_pending")):
            return
        ended = (process_stop.slice_has_ended(run_slice) if committed
                 else process_stop.slice_ends_by(run_slice, time.monotonic() + grace))
        _finish_slice_stop(path, run_slice, ended=ended, grace=grace, kill_grace=kill_grace, cleanup=not committed)


def _finish_command_group(record: RunRecord) -> bool:
    """Give the command group time to end after its leader exits."""
    if not record.get("stop_reason") and "temp_owner" not in record:
        return True
    if not record.get("command_group"):
        return "temp_owner" not in record or "command_pid" not in record
    if _stopped_group_has_ended(record):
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


def _scope_fallback_pending(record: RunRecord) -> bool:
    return bool(record.get("scope_attempted") and not record.get("command_memory_max")
                and not _has_saved_cgroup(record) and not record.get("stop_reason"))


def _finish_command(path: Path, *, first: bool, signaled: bool) -> int:
    """Finish the saved command or request one more attempt from the waiter."""
    with record_lock(path):
        record = _read_record_if_present(path)
        if record is None:
            return 0
        record = _recover_staged_pane_stop(path, record)
        if signaled and not record.get("waiter_stop_requested"):
            if not record.get("stop_reason"):
                record["stop_reason"] = "the waiter received a signal"
                record["waiter_signaled"] = True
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
        elif not _finish_command_group(record):
            return FINISH_RETRY
        _ = _save_finish_time(path)
    with record_lock(path):
        record = _read_record(path)
        if record["status"] == "running" and _has_saved_cgroup(record) and not _command_has_ended(record, record["pid"]):
            return FINISH_RETRY
        retry = record["status"] == "finished"
        if not retry:
            try:
                text = _final_result(path, record)
                record = _finish_record_locked(path, record, text)
            except (OSError, ValueError, staff.StaffRefused) as error:
                print(f"detached_runs: {path.stem}: cannot save the result: {error}", file=sys.stderr)
                return FINISH_RETRY
    # A previous finisher can exit after the queue and record writes but before the pane opens.
    _send_result(path, record, retry=retry)
    return 0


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
        # Only the main thread can set a signal handler.
        if threading.current_thread() is threading.main_thread():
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
    """Finish one command and send its result."""
    path = Path(cast(str, args.record)).resolve()
    with (contextlib.ExitStack() as after_unlock,
          run_file_lock(path, path.with_suffix(".finish-record.lock"), blocking=False) as claimed):
        if not claimed:
            return FINISH_RETRY
        try:
            status = _finish_command(path, first=cast(bool, args.first_attempt), signaled=cast(bool, args.signaled) or path.with_suffix(".signaled").exists())
            if status != 0:
                return status
        except conf.Unusable:
            raise
        except WorkerLockTimeout as error:
            # The result is durable. The launcher repeats finish from the source repository.
            _ = after_unlock.callback(_request_result_delivery, path, error.worker)
            print(f"detached_runs: {path.stem}: {error}", file=sys.stderr)
            status = FINISH_RETRY
        except (OSError, ValueError, SystemExit) as error:
            print(f"detached_runs: {path.stem}: result completion failed: {error}", file=sys.stderr)
            return FINISH_RETRY
        path.with_suffix(".exit").unlink(missing_ok=True)
        path.with_suffix(".signaled").unlink(missing_ok=True)
        saved = _read_record_if_present(path)
        _remove_waiter_pin((saved.get("waiter_pin") or os.environ) if saved else os.environ)
    return status


STOP_WATCH = """while [ ! -f "$1" ]; do
    read -r -t 0.2 unused
    [ "$?" -gt 128 ] || exit 0
done
shift
exec "$@"
"""


def command_stop_waiter_command(args: argparse.Namespace) -> int:
    """Stop the command group when the shell receives a signal."""
    path = Path(cast(str, args.record))
    record = _read_record(path)
    group = _recorded_group(record)
    child = record.get("command_pid")
    if group is None or child is None:
        return 0
    try:
        _signal_stopped_command(group, signal.SIGTERM)
    except ProcessLookupError:
        return 0
    grace, _ = _scope_stop_graces()
    time.sleep(grace)
    while command_escalate_stop(argparse.Namespace(record=str(path), child=child)) == FINISH_RETRY:
        time.sleep(0.2)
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
    if stop_committed(raw):
        print(f"{path.stem} already has a stop request", file=sys.stderr)
        return 1
    print(f"{path.stem} is not running or its process identity changed; nothing stopped", file=sys.stderr)
    return 1


def command_reap(args: argparse.Namespace) -> int:
    session_dir = str(getattr(args, "session_dir", ""))
    cleanup = str(getattr(args, "start_cleanup", ""))
    if cleanup:
        runs = _runs_dir(session_dir)
        _finish_start_cleanup(runs, OrphanReapResult(), prune=True)
        return 0
    for run_id in reap_orphans(session_dir, str(getattr(args, "worker", "") or "")):
        print(f"run {run_id} ended: its supervisor is gone")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    verbs = parser.add_subparsers(dest="verb", required=True)
    start = verbs.add_parser("start", help="run a command detached and deliver its result when it finishes")
    _ = start.add_argument("--session-dir", default="")
    _ = start.add_argument("--to", default="")
    _ = start.add_argument("--phase-id", default="")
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
    stop_waiter = verbs.add_parser("stop-waiter-command", help=argparse.SUPPRESS)
    _ = stop_waiter.add_argument("record")
    stop_waiter.set_defaults(handler=command_stop_waiter_command)
    # Processes from the previous version can still start these commands.
    for name in ("deliver-finished", "deliver", "deliver-deferred", "finish-folder", "finish-pending", "drain-results"):
        legacy = verbs.add_parser(name, help=argparse.SUPPRESS)
        legacy.set_defaults(handler=None)
        if name.startswith("deliver"):
            _ = legacy.add_argument("record")
            if name == "deliver-finished":
                _ = legacy.add_argument("--automatic", action="store_true")
            elif name == "deliver-deferred":
                _ = legacy.add_argument("--complete", action="store_true")
        elif name == "finish-folder":
            _ = legacy.add_argument("folder")
            _ = legacy.add_argument("lock", type=int)
        elif name == "finish-pending":
            _ = legacy.add_argument("lock", type=int, nargs="?")
    finish = verbs.add_parser("finish", help="save the end of one command")
    _ = finish.add_argument("record")
    _ = finish.add_argument("--first-attempt", action="store_true")
    _ = finish.add_argument("--signaled", action="store_true")
    _ = finish.add_argument("--save-only", action="store_true", help=argparse.SUPPRESS)
    finish.set_defaults(handler=command_finish)
    record_exit = verbs.add_parser("record-exit", help="save a command status without completing its run")
    _ = record_exit.add_argument("--pid", type=int, default=0)
    _ = record_exit.add_argument("record")
    _ = record_exit.add_argument("exit_code", type=int, choices=range(256))
    record_exit.set_defaults(handler=command_record_exit)
    stop = verbs.add_parser("stop", help="stop a running command; its supervisor delivers the stopped result")
    _ = stop.add_argument("--reason", required=True, help="the Stop reason line of the result")
    _ = stop.add_argument("record", help="the run record path, or a bare run id of an open run in the staff file")
    stop.set_defaults(handler=command_stop)
    reap = verbs.add_parser("reap", help="end the running records whose supervisor is gone")
    _ = reap.add_argument("--session-dir", required=True)
    _ = reap.add_argument("--worker", default="")
    _ = reap.add_argument("--start-cleanup", choices=("complete", "prune"), default="", help=argparse.SUPPRESS)
    _ = reap.add_argument("--completion", action="append", help=argparse.SUPPRESS)
    reap.set_defaults(handler=command_reap)
    args = parser.parse_args(argv)
    handler = cast("Callable[[argparse.Namespace], int] | None", getattr(args, "handler"))
    if handler is None:
        return 0
    verb = cast(str, args.verb)
    for field_name in ("folder", "record", "session_dir"):
        target = str(getattr(args, field_name, ""))
        if target and not (verb == "stop" and "/" not in target) and not _local_run_path(Path(target), report=True):
            return 1 if verb == "stop" else 2
    try:
        return handler(args)
    except conf.Unusable as error:
        print(f"detached_runs: {' '.join(str(error).splitlines())}", file=sys.stderr)
        return os.EX_CONFIG


if __name__ == "__main__":
    status = main()
    if len(sys.argv) > 1 and sys.argv[1] == "finish" and status == 1:
        status = FINISH_FAILED
    sys.exit(status)
